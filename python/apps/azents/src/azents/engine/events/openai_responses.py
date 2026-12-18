"""Official OpenAI SDK Responses HTTP and WebSocket adapter."""

import asyncio
import copy
import dataclasses
import json
import logging
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    Self,
    TypedDict,
    TypeGuard,
    TypeIs,
    runtime_checkable,
)

if TYPE_CHECKING:
    from azents.engine.model_factory_types import OpenAIResponsesClientFactory

import httpx2
from openai import (
    APIError,
    APIStatusError,
    AsyncOpenAI,
    Omit,
    OpenAIError,
    omit,
)
from openai.types.responses import (
    Response,
    ResponseCodeInterpreterCallCompletedEvent,
    ResponseCodeInterpreterCallInProgressEvent,
    ResponseCodeInterpreterCallInterpretingEvent,
    ResponseCompletedEvent,
    ResponseCustomToolCallInputDeltaEvent,
    ResponseCustomToolCallInputDoneEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseFileSearchCallCompletedEvent,
    ResponseFileSearchCallInProgressEvent,
    ResponseFileSearchCallSearchingEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseImageGenCallCompletedEvent,
    ResponseImageGenCallGeneratingEvent,
    ResponseImageGenCallInProgressEvent,
    ResponseIncompleteEvent,
    ResponseMcpCallCompletedEvent,
    ResponseMcpCallFailedEvent,
    ResponseMcpCallInProgressEvent,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseStreamEvent,
    ResponseTextDeltaEvent,
    ResponseWebSearchCallCompletedEvent,
    ResponseWebSearchCallInProgressEvent,
    ResponseWebSearchCallSearchingEvent,
)
from openai.types.responses.response_includable import ResponseIncludable
from openai.types.responses.response_input_param import ResponseInputParam
from openai.types.responses.response_text_config_param import ResponseTextConfigParam
from openai.types.responses.tool_param import ToolParam
from openai.types.shared_params.reasoning import Reasoning
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic_ai.output import OutputObjectDefinition
from websockets.exceptions import InvalidStatus, WebSocketException

from azents.core.chatgpt_oauth import CHATGPT_OAUTH_BACKEND_BASE_URL
from azents.core.enums import LLMModelDeveloper, LLMProvider
from azents.core.llm_catalog import ModelCapabilities
from azents.core.model_execution_options import ModelExecutionOptionId
from azents.core.model_pricing import CapturedModelPricing
from azents.core.openai_client_config import (
    OpenAIResponsesClientConfig,
    openai_credential_headers,
    openai_responses_client_config,
)
from azents.core.type_guards import is_string_object_dict
from azents.engine.events.file_parts import ModelFileResolver
from azents.engine.events.model_messages import (
    ModelMessageFactory,
    ModelTranscriptMessage,
    TransientModelMessage,
    transient_model_message,
)
from azents.engine.events.model_usage_pricing import apply_model_usage_pricing
from azents.engine.events.native_replay import responses_replay_schema_version
from azents.engine.events.protocols import (
    CompletedAdapterOutput,
    ContentDeltaProjection,
    FunctionCallDeltaProjection,
    NativeModelRequest,
    NormalizedAdapterOutput,
    ReasoningDeltaProjection,
    StreamProjection,
)
from azents.engine.events.provider_tool_activity import (
    ProviderToolActivityAccumulator,
    ProviderToolObservation,
)
from azents.engine.events.provider_tool_semantics import RESPONSES_PROVIDER_TOOL_SPECS
from azents.engine.events.responses_continuation import (
    ResponsesContinuationPlan,
    ResponsesContinuationPlanner,
)
from azents.engine.events.responses_lowering import ResponsesRequestLowerer
from azents.engine.events.responses_output import (
    ResponsesOutputNormalizer,
    durable_response_message_factory,
    responses_need_follow_up,
)
from azents.engine.events.types import (
    AssistantMessagePayload,
    Event,
    OutputTextPart,
    TokenUsagePayload,
)
from azents.engine.model_stream import (
    InternalModelStreamCallContext,
    ModelStreamCallContext,
    ModelStreamTimeoutPolicy,
    ModelStreamWatchdog,
    admit_model_dispatch,
    close_stream_response,
)
from azents.engine.run.errors import ModelStreamCallKind
from azents.engine.run.model_transport import ModelTransportKey, ModelTransportState
from azents.engine.run.provider_failure import (
    ModelProviderFailure,
    ModelProviderFailureCategory,
    classify_model_provider_failure,
    extract_provider_http_status_code,
    extract_provider_message_text,
    model_provider_failure,
    sanitize_provider_error_param,
    sanitize_provider_identifier,
    sanitize_provider_message,
)
from azents.engine.run.types import BuiltinToolSpec

logger = logging.getLogger(__name__)

_OPENAI_RESPONSES_WEBSOCKET_MAX_SIZE = 32 * 1024 * 1024
_RESPONSE_INPUT_ADAPTER: TypeAdapter[ResponseInputParam] = TypeAdapter(
    ResponseInputParam
)
_TOOLS_ADAPTER: TypeAdapter[list[ToolParam]] = TypeAdapter(list[ToolParam])
_REASONING_ADAPTER: TypeAdapter[Reasoning] = TypeAdapter(Reasoning)
_INCLUDE_ADAPTER: TypeAdapter[list[ResponseIncludable]] = TypeAdapter(
    list[ResponseIncludable]
)
_TEXT_ADAPTER: TypeAdapter[ResponseTextConfigParam] = TypeAdapter(
    ResponseTextConfigParam
)
_OPENAI_ENDPOINT_OPTION_KEYS = {
    "api_base",
    "api_key",
    "base_url",
    "custom_llm_provider",
}
_OPENAI_REQUEST_OPTION_KEYS = {
    "extra_headers",
    "include",
    "instructions",
    "max_output_tokens",
    "parallel_tool_calls",
    "prompt_cache_key",
    "reasoning",
    "service_tier",
    "stop",
    "store",
    "temperature",
    "text",
    "tool_choice",
    "top_p",
}
OpenAIResponsesPhysicalTransport = Literal["http", "websocket"]
OpenAIResponsesWebSocketFailureStage = Literal[
    "connect",
    "send",
    "receive",
    "decode",
    "terminal",
]


class OpenAIResponsesOptions(TypedDict, total=False):
    """Presence-preserving logical Responses request options."""

    instructions: str | None
    max_output_tokens: int | None
    reasoning: dict[str, object] | None
    store: bool | None
    temperature: float | None
    top_p: float | None
    include: list[str] | None
    prompt_cache_key: str | None
    parallel_tool_calls: bool | None
    text: dict[str, object] | None
    tool_choice: object
    service_tier: str | None
    stop: str | list[str] | None
    extra_headers: dict[str, str] | None


_OPTIONS_ADAPTER: TypeAdapter[OpenAIResponsesOptions] = TypeAdapter(
    OpenAIResponsesOptions
)


@dataclasses.dataclass(frozen=True)
class _OpenAIResponsesContinuationProperties:
    """Named non-input properties used for continuation comparison."""

    model: str
    tools: list[dict[str, object]]
    options: OpenAIResponsesOptions
    native_replay_schema_version: str


class OpenAIResponsesRequest(BaseModel):
    """Complete logical OpenAI Responses request before transport reduction."""

    model_config = ConfigDict(frozen=True)

    model: str = Field(min_length=1)
    input: list[dict[str, object]]
    tools: list[dict[str, object]]
    options: OpenAIResponsesOptions
    native_replay_context: str | None = Field(exclude=True, repr=False)

    def native_replay_schema_version(self) -> str:
        """Inspect actual prefix and out-of-band admitted selection compatibility."""
        return responses_replay_schema_version(
            self.input,
            self.options,
            native_replay_context=self.native_replay_context,
        )

    def native_request_input_chars(self) -> int:
        """Estimate the complete logical request size before continuation."""
        return len(str(self.input)) + len(str(self.tools)) + len(str(self.options))

    def native_request_input_bytes(self) -> int:
        """Measure UTF-8 logical request framing for source input fitting."""
        return sum(
            len(str(value).encode("utf-8"))
            for value in (self.input, self.tools, self.options)
        )

    def continuation_input_items(self) -> list[dict[str, object]]:
        """Return the complete logical input sequence."""
        return self.input

    def continuation_properties(self) -> _OpenAIResponsesContinuationProperties:
        """Return every non-input semantic request property with field presence."""
        return _OpenAIResponsesContinuationProperties(
            model=self.model,
            tools=self.tools,
            options=self.options,
            native_replay_schema_version=self.native_replay_schema_version(),
        )

    def continuation_store_enabled(self) -> bool:
        """Return whether stored-response continuation is allowed."""
        return self.options.get("store") is not False


class _OpenAIResponsesRequestLowerer(ResponsesRequestLowerer):
    """Lower canonical events to OpenAI-compatible Responses input."""

    adapter = "openai"


class OpenAIResponsesLowerer:
    """Lower canonical events to an OpenAI SDK-owned logical request."""

    adapter = "openai"
    native_format = "responses"
    schema_version = "1"

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        tools: Sequence[dict[str, object]] | None = None,
        kwargs: dict[str, object] | None = None,
        provider_id: LLMProvider | None = None,
        credential_kwargs: dict[str, object] | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        top_p: float | None = None,
        stop: list[str] | None = None,
        reasoning_effort: str | None = None,
        supported_execution_options: Sequence[ModelExecutionOptionId],
        enabled_execution_options: Sequence[ModelExecutionOptionId],
        top_k: int | None,
        hosted_tools: Sequence[BuiltinToolSpec] | None = None,
        prompt_cache_scope: str | None = None,
        model_developer: LLMModelDeveloper | None = None,
        model_capabilities: ModelCapabilities | None = None,
        model_file_resolver: ModelFileResolver | None = None,
        historical_plaintext_custom_supported: bool = False,
    ) -> None:
        """Configure shared event lowering and SDK-owned request validation."""
        self.request_extra_headers = openai_credential_headers(
            (kwargs or {}).get("extra_headers")
        )
        self._lowerer = _OpenAIResponsesRequestLowerer(
            provider=provider,
            model=model,
            tools=tools,
            kwargs=kwargs,
            provider_id=provider_id,
            credential_kwargs=credential_kwargs,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            top_p=top_p,
            top_k=top_k,
            stop=stop,
            reasoning_effort=reasoning_effort,
            supported_execution_options=supported_execution_options,
            enabled_execution_options=enabled_execution_options,
            hosted_tools=hosted_tools,
            prompt_cache_scope=prompt_cache_scope,
            model_developer=model_developer,
            model_capabilities=model_capabilities,
            model_file_resolver=model_file_resolver,
            historical_plaintext_custom_supported=(
                historical_plaintext_custom_supported
            ),
        )
        self.compat_key = self._lowerer.compat_key

    def lower_structured(
        self,
        transcript: Sequence[ModelTranscriptMessage],
        *,
        model: str,
        native_replay_context: str | None,
        system_prompt: str,
        output: OutputObjectDefinition,
    ) -> OpenAIResponsesRequest:
        """Expose schema-only canonical lowering through the official SDK envelope."""
        native = self._lowerer.lower_structured(
            transcript,
            model=model,
            native_replay_context=native_replay_context,
            system_prompt=system_prompt,
            output=output,
        )
        return self._from_native(native)

    def lower(
        self,
        transcript: Sequence[ModelTranscriptMessage],
        *,
        model: str,
        native_replay_context: str | None,
        system_prompt: str | None = None,
        observe_event_input: Callable[[bool], None] | None = None,
    ) -> OpenAIResponsesRequest:
        """Convert an Event transcript without retaining endpoint credentials."""
        native = self._lowerer.lower(
            transcript,
            model=model,
            native_replay_context=native_replay_context,
            system_prompt=system_prompt,
            observe_event_input=observe_event_input,
        )
        return self._from_native(native)

    def _from_native(self, native: NativeModelRequest) -> OpenAIResponsesRequest:
        """Retain the same option validation for ordinary and Structured requests."""
        self.compat_key = self._lowerer.compat_key
        self.schema_version = self._lowerer.schema_version
        unknown = set(native.kwargs) - (
            _OPENAI_REQUEST_OPTION_KEYS | _OPENAI_ENDPOINT_OPTION_KEYS
        )
        if unknown:
            names = ", ".join(sorted(unknown))
            raise ValueError(f"Unsupported OpenAI Responses options: {names}")
        request_options = {
            key: value
            for key, value in native.kwargs.items()
            if key in _OPENAI_REQUEST_OPTION_KEYS
        }
        if self.request_extra_headers is None:
            request_options.pop("extra_headers", None)
        options = _OPTIONS_ADAPTER.validate_python(request_options)
        _validate_openai_tools(native.tools)
        return OpenAIResponsesRequest(
            model=native.model,
            input=native.input,
            tools=native.tools,
            options=options,
            native_replay_context=native.native_replay_context,
        )


def _validate_openai_tools(tools: Sequence[dict[str, object]]) -> None:
    """Validate provider-specific OpenAI declarations through the pinned SDK."""
    for tool in tools:
        if tool.get("type") == "function":
            continue
        validated = _TOOLS_ADAPTER.validate_python([tool])
        normalized = dict(validated[0])
        if normalized.keys() != tool.keys():
            unsupported = ", ".join(sorted(set(tool) - set(normalized)))
            raise ValueError(f"Unsupported OpenAI tool options: {unsupported}")


class _OpenAIResponsesWebSocketFailure(Exception):
    """Internal classified WebSocket failure before public error conversion."""

    def __init__(
        self,
        *,
        stage: OpenAIResponsesWebSocketFailureStage,
        status_code: int | None = None,
    ) -> None:
        super().__init__(stage)
        self.stage: OpenAIResponsesWebSocketFailureStage = stage
        self.status_code = status_code


def openai_responses_websocket_endpoint_eligible(
    *,
    provider: LLMProvider,
    config: OpenAIResponsesClientConfig,
) -> bool:
    """Return whether the resolved endpoint is an official WebSocket target."""
    if provider == LLMProvider.OPENAI:
        return config.base_url is None
    if provider == LLMProvider.CHATGPT_OAUTH:
        return config.base_url == CHATGPT_OAUTH_BACKEND_BASE_URL
    return False


def _openai_responses_websocket_headers(
    config: OpenAIResponsesClientConfig,
) -> dict[str, str] | None:
    """Mirror stable SDK HTTP routing headers on the WebSocket handshake."""
    headers: dict[str, str] = {}
    if config.organization is not None:
        headers["OpenAI-Organization"] = config.organization
    if config.project is not None:
        headers["OpenAI-Project"] = config.project
    headers.update(config.default_headers or {})
    return headers or None


class OpenAIResponsesWebSocketConnection(Protocol):
    """Narrow persistent Responses WebSocket connection boundary."""

    async def create_response(self, **kwargs: object) -> None:
        """Send one standard response.create event."""
        ...

    async def receive_event(self) -> ResponseStreamEvent:
        """Receive one parsed official SDK Responses event."""
        ...

    async def close(self) -> None:
        """Close the physical WebSocket."""
        ...


class OpenAIResponsesClient(Protocol):
    """Narrow operation-scoped Responses client used by the adapter."""

    async def create_response(self, **kwargs: object) -> object:
        """Create one streaming HTTP response through the public SDK resource."""
        ...

    async def connect_websocket(self) -> OpenAIResponsesWebSocketConnection:
        """Open one persistent Responses WebSocket without SDK reconnect."""
        ...

    async def close(self) -> None:
        """Close the client transport."""
        ...


class _OpenAISDKResponsesResponseResource(Protocol):
    """Typed subset of the SDK response.create WebSocket resource."""

    async def create(self, **kwargs: object) -> None:
        """Send one response.create request."""
        ...


class _OpenAISDKResponsesConnection(Protocol):
    """Typed subset returned by the SDK Responses connection manager."""

    response: _OpenAISDKResponsesResponseResource

    async def recv(self) -> ResponseStreamEvent:
        """Receive one parsed response event."""
        ...

    async def close(self) -> None:
        """Close the SDK WebSocket connection."""
        ...


class OpenAISDKResponsesWebSocketConnection:
    """Public SDK Responses WebSocket connection wrapper."""

    def __init__(self, connection: _OpenAISDKResponsesConnection) -> None:
        self.connection = connection
        self._closed = False

    async def create_response(self, **kwargs: object) -> None:
        """Send one response.create event through the public SDK resource."""
        await self.connection.response.create(**kwargs)

    async def receive_event(self) -> ResponseStreamEvent:
        """Receive one parsed event through the public SDK connection."""
        return await self.connection.recv()

    async def close(self) -> None:
        """Close the connection once without surfacing transport close noise."""
        if self._closed:
            return
        self._closed = True
        try:
            await self.connection.close()
        except asyncio.CancelledError:
            raise
        except OSError, WebSocketException:
            return


class OpenAISDKResponsesClient:
    """Operation-scoped wrapper around the official SDK client."""

    def __init__(
        self,
        sdk_client: AsyncOpenAI,
        *,
        websocket_headers: Mapping[str, str] | None,
    ) -> None:
        self.sdk_client = sdk_client
        self.websocket_headers = dict(websocket_headers or {})

    async def create_response(self, **kwargs: object) -> object:
        """Call the SDK's public Responses HTTP create method."""
        create: Any = self.sdk_client.responses.create
        return await create(**kwargs)

    async def connect_websocket(self) -> OpenAIResponsesWebSocketConnection:
        """Open one SDK Responses WebSocket with stable identity headers."""
        connect: Any = self.sdk_client.responses.connect
        manager = connect(
            extra_headers=self.websocket_headers,
            websocket_connection_options={
                "open_timeout": None,
                "max_size": _OPENAI_RESPONSES_WEBSOCKET_MAX_SIZE,
            },
        )
        connection = await manager.enter()
        return OpenAISDKResponsesWebSocketConnection(connection)

    async def close(self) -> None:
        """Close the wrapped SDK client."""
        await self.sdk_client.close()


def create_openai_responses_client(
    *,
    config: OpenAIResponsesClientConfig,
) -> OpenAIResponsesClient:
    """Create one operation-scoped official SDK client."""
    _suppress_openai_wire_loggers()
    return OpenAISDKResponsesClient(
        AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            organization=config.organization,
            project=config.project,
            default_headers=config.default_headers,
            max_retries=0,
        ),
        websocket_headers=_openai_responses_websocket_headers(config),
    )


def _suppress_openai_wire_loggers() -> None:
    """Keep SDK and transport wire diagnostics below the application log boundary."""
    for name in ("openai", "httpx", "httpx2", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)


class _OpenAIResponsesWebSocketResponse:
    """Expose one finite response stream over a persistent WebSocket."""

    def __init__(
        self,
        *,
        connection: OpenAIResponsesWebSocketConnection,
        abandon: Callable[[], Awaitable[None]],
    ) -> None:
        self.connection = connection
        self.abandon = abandon
        self.terminal = False
        self.closed = False

    def __aiter__(self) -> "_OpenAIResponsesWebSocketResponse":
        return self

    async def __anext__(self) -> ResponseStreamEvent:
        if self.terminal or self.closed:
            raise StopAsyncIteration
        try:
            event = await self.connection.receive_event()
        except asyncio.CancelledError:
            raise
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise _OpenAIResponsesWebSocketFailure(stage="decode") from exc
        except (OSError, WebSocketException) as exc:
            raise _OpenAIResponsesWebSocketFailure(stage="receive") from exc
        if _is_websocket_response_terminal(event):
            self.terminal = True
        return event

    async def aclose(self) -> None:
        """Invalidate the shared socket when this response was abandoned."""
        if self.closed:
            return
        self.closed = True
        if not self.terminal:
            await self.abandon()


def _is_websocket_response_terminal(event: ResponseStreamEvent) -> bool:
    """Return whether one exact typed event terminates the active response."""
    return (
        (
            isinstance(event, ResponseCompletedEvent)
            and event.type == "response.completed"
        )
        or (isinstance(event, ResponseFailedEvent) and event.type == "response.failed")
        or (
            isinstance(event, ResponseIncompleteEvent)
            and event.type == "response.incomplete"
        )
        or (isinstance(event, ResponseErrorEvent) and event.type == "error")
    )


class OpenAIResponsesModelAdapter:
    """Official OpenAI SDK streaming Responses transport."""

    def __init__(
        self,
        *,
        client: OpenAIResponsesClient,
        continuation_planner: ResponsesContinuationPlanner | None,
        transport_state: ModelTransportState | None,
        transport_key: ModelTransportKey | None,
        websocket_endpoint_eligible: bool,
    ) -> None:
        """Own one client, optional continuation, and execution-local socket."""
        if (transport_state is None) != (transport_key is None):
            raise ValueError(
                "transport_state and transport_key must be provided together"
            )
        self.client = client
        self.continuation_planner = continuation_planner
        self.transport_state = transport_state
        self.transport_key = transport_key
        self.websocket_endpoint_eligible = websocket_endpoint_eligible
        self.websocket_connection: OpenAIResponsesWebSocketConnection | None = None
        self.websocket_lock = asyncio.Lock()
        self.last_transport: OpenAIResponsesPhysicalTransport | None = None
        self.closed = False

    async def close(self) -> None:
        """Close the execution-owned socket before the SDK client exactly once."""
        if self.closed:
            return
        self.closed = True
        await self._invalidate_websocket()
        await self.client.close()

    async def stream(
        self,
        request: OpenAIResponsesRequest,
        *,
        watchdog: ModelStreamWatchdog,
        timeout_policy: ModelStreamTimeoutPolicy,
        call_context: ModelStreamCallContext,
    ) -> AsyncIterator[ResponseStreamEvent]:
        """Return watched official SDK events over the selected transport."""
        transport = self._select_transport(request)
        if (
            self.last_transport is not None
            and self.last_transport != transport
            and self.continuation_planner is not None
        ):
            self.continuation_planner.reset()
        plan = self._plan(request)
        if self.continuation_planner is not None:
            self.continuation_planner.reset()
        self.last_transport = transport

        lock_acquired = False
        physical_response: object | None = None

        async def open_response() -> object:
            nonlocal lock_acquired, physical_response, plan
            if transport == "websocket":
                await self.websocket_lock.acquire()
                lock_acquired = True
            self._log_dispatch(
                call_context=call_context,
                transport=transport,
                plan=plan,
            )
            try:
                if transport == "websocket":
                    physical_response = await self._create_websocket_stream(
                        request,
                        plan=plan,
                        call_context=call_context,
                    )
                else:
                    physical_response = await self._create_http_stream(
                        request,
                        plan=plan,
                        call_context=call_context,
                        connect_timeout_seconds=(
                            timeout_policy.connect_timeout_seconds
                        ),
                    )
                return physical_response
            except asyncio.CancelledError:
                raise
            except OpenAIError as exc:
                if not (
                    transport == "http"
                    and plan.previous_response_id is not None
                    and _is_previous_response_not_found(exc)
                    and self.continuation_planner is not None
                ):
                    raise
                self.continuation_planner.disable()
                plan = ResponsesContinuationPlan(
                    input_items=request.input,
                    previous_response_id=None,
                )
                self._log_dispatch(
                    call_context=call_context,
                    transport="http",
                    plan=plan,
                )
                physical_response = await self._create_http_stream(
                    request,
                    plan=plan,
                    call_context=call_context,
                    connect_timeout_seconds=timeout_policy.connect_timeout_seconds,
                )
                return physical_response

        response: object | None = None
        completed_response: Response | None = None
        completed_output_items: list[dict[str, object]] = []
        terminal_failure = False
        try:
            response = await watchdog.open_response(
                open_response,
                policy=timeout_policy,
                context=call_context,
                parsed_event_activity=None,
            )
            if not _is_response_event_stream(response):
                raise RuntimeError("OpenAI Responses call returned a non-stream")
            async for event in response:
                if (
                    isinstance(event, ResponseOutputItemDoneEvent)
                    and event.type == "response.output_item.done"
                ):
                    completed_output_items.append(_sdk_model_dump(event.item))
                elif (
                    isinstance(event, ResponseCompletedEvent)
                    and event.type == "response.completed"
                ):
                    completed_response = event.response
                elif (
                    (
                        isinstance(event, ResponseFailedEvent)
                        and event.type == "response.failed"
                    )
                    or (
                        isinstance(event, ResponseIncompleteEvent)
                        and event.type == "response.incomplete"
                    )
                    or (isinstance(event, ResponseErrorEvent) and event.type == "error")
                ):
                    terminal_failure = True
                    _log_openai_terminal_error(
                        native_event=event,
                        transport=transport,
                        call_context=call_context,
                    )
                    if transport == "websocket" and _is_unstructured_response_error(
                        event
                    ):
                        raise _OpenAIResponsesWebSocketFailure(stage="terminal")
                yield event
            if completed_response is not None and not terminal_failure:
                self._record_completion(
                    request,
                    completed_response=completed_response,
                    completed_output_items=completed_output_items,
                )
        except asyncio.CancelledError:
            raise
        except _OpenAIResponsesWebSocketFailure as failure:
            await self._invalidate_websocket()
            if self.transport_state is None or self.transport_key is None:
                raise RuntimeError(
                    "WebSocket failure occurred without transport state"
                ) from None
            if _websocket_failure_activates_http_fallback(failure.status_code):
                self.transport_state.mark_http_only(self.transport_key)
            raise model_provider_failure(
                operation=call_context.call_kind,
                provider=call_context.provider,
                model=call_context.model,
                integration=self.transport_key.provider_integration_id,
                provider_message=_websocket_failure_message(failure.status_code),
                status_code=failure.status_code,
                provider_code=f"websocket_{failure.stage}",
                provider_error_type="websocket_transport",
                provider_error_param=None,
                category=_websocket_failure_category(failure.status_code),
            ) from None
        except OpenAIError as exc:
            failure = _map_openai_error(
                exc,
                call_context=call_context,
                integration=(
                    self.transport_key.provider_integration_id
                    if self.transport_key is not None
                    else call_context.provider_integration_id
                ),
            )
            raise failure from exc
        finally:
            await close_stream_response(response)
            if physical_response is not response:
                await close_stream_response(physical_response)
            if lock_acquired:
                self.websocket_lock.release()

    def _log_dispatch(
        self,
        *,
        call_context: ModelStreamCallContext,
        transport: OpenAIResponsesPhysicalTransport,
        plan: ResponsesContinuationPlan,
    ) -> None:
        """Record safe physical dispatch metadata without provider identifiers."""
        logger.info(
            "Dispatching OpenAI Responses request",
            extra={
                "provider": call_context.provider,
                "model": call_context.model,
                "openai_responses_transport": transport,
                "websocket_connection_reused": (
                    transport == "websocket" and self.websocket_connection is not None
                ),
                "previous_response_id_supplied": (
                    plan.previous_response_id is not None
                ),
            },
        )

    def _select_transport(
        self,
        request: OpenAIResponsesRequest,
    ) -> OpenAIResponsesPhysicalTransport:
        """Choose physical transport without changing the logical request."""
        if (
            self.transport_state is None
            or self.transport_key is None
            or not self.websocket_endpoint_eligible
            or not self.transport_state.websocket_allowed(self.transport_key)
            or "stop" in request.options
            or request.options.get("extra_headers") is not None
        ):
            return "http"
        return "websocket"

    def _plan(self, request: OpenAIResponsesRequest) -> ResponsesContinuationPlan:
        """Plan physical input only after the complete request was validated."""
        if self.continuation_planner is None:
            return ResponsesContinuationPlan(
                input_items=request.input,
                previous_response_id=None,
            )
        return self.continuation_planner.plan(request)

    async def _create_http_stream(
        self,
        request: OpenAIResponsesRequest,
        *,
        plan: ResponsesContinuationPlan,
        connect_timeout_seconds: float,
        call_context: ModelStreamCallContext,
    ) -> object:
        """Dispatch one HTTP streaming request through the public SDK surface."""
        options = request.options
        await admit_model_dispatch(call_context)
        return await self.client.create_response(
            **self._response_create_kwargs(request, plan=plan),
            extra_headers=_optional_headers(options, "extra_headers"),
            extra_body=_stop_extra_body(options),
            timeout=httpx2.Timeout(None, connect=connect_timeout_seconds),
        )

    async def _create_websocket_stream(
        self,
        request: OpenAIResponsesRequest,
        *,
        plan: ResponsesContinuationPlan,
        call_context: ModelStreamCallContext,
    ) -> object:
        """Lazily connect, send one request, and return a finite response stream."""
        try:
            if self.websocket_connection is None:
                self.websocket_connection = await self.client.connect_websocket()
            connection = self.websocket_connection
        except asyncio.CancelledError:
            await self._invalidate_websocket()
            raise
        except InvalidStatus as exc:
            raise _OpenAIResponsesWebSocketFailure(
                stage="connect",
                status_code=_websocket_status_code(exc),
            ) from None
        except (OSError, WebSocketException) as exc:
            raise _OpenAIResponsesWebSocketFailure(stage="connect") from exc

        try:
            await admit_model_dispatch(call_context)
            await connection.create_response(
                **self._response_create_kwargs(request, plan=plan)
            )
        except asyncio.CancelledError:
            await self._invalidate_websocket()
            raise
        except (OSError, WebSocketException) as exc:
            raise _OpenAIResponsesWebSocketFailure(stage="send") from exc

        return _OpenAIResponsesWebSocketResponse(
            connection=connection,
            abandon=self._invalidate_websocket,
        )

    def _response_create_kwargs(
        self,
        request: OpenAIResponsesRequest,
        *,
        plan: ResponsesContinuationPlan,
    ) -> dict[str, object]:
        """Map transport-independent request fields to public SDK arguments."""
        options = request.options
        return {
            "model": request.model,
            "input": plan.input_items,
            "tools": request.tools if request.tools else omit,
            "stream": True,
            "instructions": _optional_str(options, "instructions"),
            "max_output_tokens": _optional_int(options, "max_output_tokens"),
            "reasoning": _optional_reasoning(options, "reasoning"),
            "store": _optional_bool(options, "store"),
            "temperature": _optional_float(options, "temperature"),
            "top_p": _optional_float(options, "top_p"),
            "include": _optional_include(options, "include"),
            "prompt_cache_key": _optional_str(options, "prompt_cache_key"),
            "parallel_tool_calls": _optional_bool(
                options,
                "parallel_tool_calls",
            ),
            "text": _optional_text(options, "text"),
            "tool_choice": _optional_object(options, "tool_choice"),
            "service_tier": _optional_service_tier(options, "service_tier"),
            "previous_response_id": plan.previous_response_id or omit,
        }

    async def _invalidate_websocket(self) -> None:
        """Close and forget the execution-owned socket without marking fallback."""
        connection = self.websocket_connection
        self.websocket_connection = None
        if self.continuation_planner is not None:
            self.continuation_planner.reset()
        if connection is not None:
            try:
                await connection.close()
            except asyncio.CancelledError:
                raise
            except OSError, WebSocketException:
                return

    def _record_completion(
        self,
        request: OpenAIResponsesRequest,
        *,
        completed_response: Response,
        completed_output_items: list[dict[str, object]],
    ) -> None:
        """Commit only an explicitly completed provider boundary."""
        if self.continuation_planner is None or not completed_response.id:
            return
        output_items = [
            _sdk_model_dump(item) for item in completed_response.output
        ] or completed_output_items
        self.continuation_planner.record_completion(
            request,
            response_id=completed_response.id,
            output_items=output_items,
        )


def _websocket_status_code(exc: InvalidStatus) -> int | None:
    """Extract only the numeric handshake status from a WebSocket failure."""
    return exc.response.status_code


def _is_response_event_stream(
    response: object,
) -> TypeIs[AsyncIterable[ResponseStreamEvent]]:
    """Narrow the official SDK response handle to its streaming contract."""
    return isinstance(response, AsyncIterable)


def _websocket_failure_activates_http_fallback(status_code: int | None) -> bool:
    """Return whether a socket failure proves endpoint incompatibility."""
    if status_code in {401, 403, 429}:
        return False
    return status_code is None or status_code < 500


def _websocket_failure_message(status_code: int | None) -> str:
    """Return a user-safe classified WebSocket failure message."""
    if status_code == 401:
        return "Model authentication failed."
    if status_code == 403:
        return "Model access was denied."
    if status_code == 429:
        return "The model provider rate limit was exceeded."
    if status_code is not None and status_code >= 500:
        return "The model provider is temporarily unavailable."
    return "The model WebSocket transport failed."


def _websocket_failure_category(
    status_code: int | None,
) -> ModelProviderFailureCategory:
    """Classify handshake statuses while keeping endpoint failures transport-scoped."""
    if status_code == 401:
        return ModelProviderFailureCategory.AUTHENTICATION
    if status_code == 403:
        return ModelProviderFailureCategory.PERMISSION
    if status_code == 429:
        return ModelProviderFailureCategory.RATE_LIMIT
    if status_code is not None and status_code >= 500:
        return ModelProviderFailureCategory.PROVIDER_UNAVAILABLE
    return ModelProviderFailureCategory.TRANSPORT


def _log_openai_terminal_error(
    *,
    native_event: ResponseStreamEvent,
    transport: OpenAIResponsesPhysicalTransport,
    call_context: ModelStreamCallContext,
) -> None:
    """Record one safe typed terminal Responses event before normalization."""
    fields = _openai_terminal_error_log_fields(native_event)
    if fields is None:
        return
    logger.warning(
        "OpenAI Responses terminal provider error received",
        extra={
            **_openai_call_context_log_fields(call_context),
            "openai_responses_transport": transport,
            **fields,
        },
    )


def _is_unstructured_response_error(
    native_event: ResponseStreamEvent,
) -> bool:
    """Detect a terminal error event without actionable provider diagnostics."""
    if not (
        isinstance(native_event, ResponseErrorEvent) and native_event.type == "error"
    ):
        return False
    return (
        sanitize_provider_identifier(native_event.code) is None
        and extract_provider_message_text(native_event.message) is None
        and sanitize_provider_error_param(native_event.param) is None
        and extract_provider_http_status_code(native_event) is None
    )


def _openai_terminal_error_log_fields(
    native_event: ResponseStreamEvent,
) -> dict[str, object] | None:
    """Extract safe diagnostics from one typed terminal Responses event."""
    provider_code: object = None
    provider_message: object = None
    provider_param: object = None
    outcome: Literal["error", "failed", "incomplete"]
    if isinstance(native_event, ResponseErrorEvent) and native_event.type == "error":
        outcome = "error"
        provider_code = native_event.code
        provider_message = native_event.message
        provider_param = native_event.param
    elif (
        isinstance(native_event, ResponseFailedEvent)
        and native_event.type == "response.failed"
    ):
        outcome = "failed"
        response_error = native_event.response.error
        provider_code = response_error.code if response_error is not None else None
        provider_message = (
            response_error.message if response_error is not None else None
        )
    elif (
        isinstance(native_event, ResponseIncompleteEvent)
        and native_event.type == "response.incomplete"
    ):
        outcome = "incomplete"
        incomplete_details = native_event.response.incomplete_details
        provider_code = (
            incomplete_details.reason if incomplete_details is not None else None
        )
    else:
        return None
    return {
        "provider_terminal_outcome": outcome,
        "provider_terminal_event_type": native_event.type,
        "provider_terminal_event_sequence_number": native_event.sequence_number,
        "provider_terminal_error_code": sanitize_provider_identifier(provider_code),
        "provider_terminal_error_message": sanitize_provider_message(provider_message),
        "provider_terminal_error_message_length": _provider_message_length(
            provider_message
        ),
        "provider_terminal_error_param": sanitize_provider_error_param(provider_param),
    }


def _openai_call_context_log_fields(
    call_context: ModelStreamCallContext,
) -> dict[str, object]:
    """Return safe Run correlation fields for adapter-owned logs."""
    fields: dict[str, object] = {
        "provider": call_context.provider,
        "provider_integration_id": call_context.provider_integration_id,
        "model": call_context.model,
        "session_id": call_context.session_id,
        "run_id": call_context.run_id,
        "attempt_number": call_context.attempt_number,
    }
    if isinstance(call_context, InternalModelStreamCallContext):
        fields.update(call_context.identity.log_fields())
    return fields


def _provider_message_length(value: object) -> int | None:
    """Return scalar provider message length without retaining its contents."""
    return len(value) if isinstance(value, str) else None


class _OpenAIResponsesCanonicalNormalizer(ResponsesOutputNormalizer):
    """Normalize Responses output with OpenAI artifact ownership."""

    adapter = "openai"


class OpenAIResponsesOutputNormalizer:
    """Normalize official SDK typed Responses events to canonical events."""

    adapter = "openai"
    native_format = "responses"
    schema_version = "1"

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        pricing: CapturedModelPricing | None,
        operation: ModelStreamCallKind,
        integration: str | None,
        requested_service_tier: str | None,
    ) -> None:
        """Configure OpenAI-native artifact and failure ownership."""
        self.provider: str = provider
        self.model: str = model
        self.pricing: CapturedModelPricing | None = pricing
        self.service_tier: str | None = requested_service_tier
        self.operation: ModelStreamCallKind = operation
        self.integration: str | None = integration
        self._canonical = _OpenAIResponsesCanonicalNormalizer(
            provider=provider,
            model=model,
            pricing=None,
            operation=operation,
            integration=integration,
        )

    def start(self, session_id: str) -> "_OpenAIResponsesOutputStream[Event]":
        """Start typed normalization state for one SDK stream."""
        return _OpenAIResponsesOutputStream(
            self, durable_response_message_factory(session_id)
        )

    def for_native_replay(self, schema_version: str) -> Self:
        """Pair native artifact origin with the exact prepared request binding."""
        selected = copy.copy(self)
        selected.schema_version = schema_version
        selected._canonical = self._canonical.for_native_replay(schema_version)
        return selected

    def start_transient(self) -> "_OpenAIResponsesOutputStream[TransientModelMessage]":
        """Normalize internal messages with no fabricated durable identity."""
        return _OpenAIResponsesOutputStream(self, transient_model_message)

    def normalize_completed(
        self,
        session_id: str,
        response: dict[str, object],
        completed_output_items: Sequence[dict[str, object]],
    ) -> list[Event]:
        """Normalize completed plain output items with OpenAI artifacts."""
        return self._canonical.normalize_completed(
            session_id,
            response,
            completed_output_items,
        )

    def normalize_completed_output(
        self,
        session_id: str,
        response: dict[str, object],
        completed_output_items: Sequence[dict[str, object]],
    ) -> CompletedAdapterOutput:
        """Normalize completed SDK items including transient provider files."""
        return self._canonical.normalize_completed_output(
            session_id,
            response,
            completed_output_items,
        )

    def normalize_partial_assistant(self, session_id: str, text: str) -> Event:
        """Create a canonical fallback for interrupted partial text."""
        return self._canonical.normalize_partial_assistant(session_id, text)

    def normalize_completed_output_for[MessageT: Event | TransientModelMessage](
        self,
        make_message: ModelMessageFactory[MessageT],
        response: dict[str, object],
        completed_output_items: Sequence[dict[str, object]],
    ) -> CompletedAdapterOutput[MessageT]:
        return self._canonical.normalize_completed_output_for(
            make_message, response, completed_output_items
        )

    def normalize_partial_assistant_for[MessageT: Event | TransientModelMessage](
        self, make_message: ModelMessageFactory[MessageT], text: str
    ) -> MessageT:
        return self._canonical.normalize_partial_assistant_for(make_message, text)


class _OpenAIResponsesOutputStream[MessageT: Event | TransientModelMessage]:
    """Typed normalization state for one official SDK Responses stream."""

    def __init__(
        self,
        normalizer: OpenAIResponsesOutputNormalizer,
        make_message: ModelMessageFactory[MessageT],
    ) -> None:
        self.normalizer = normalizer
        self.pricing = normalizer.pricing
        self.service_tier = normalizer.service_tier
        self.make_message = make_message
        self._tool_refs: dict[int, tuple[str, str]] = {}
        self._custom_tool_inputs: dict[int, _CustomToolInputStreamState] = {}
        self._rejected_custom_tool_call_ids: set[str] = set()
        self._completed_output_items: list[dict[str, object]] = []
        self._completed_response: Response | None = None
        self._completed_response_seen = False
        self._terminal_error: ModelProviderFailure | None = None
        self._partial_text: list[str] = []
        self._provider_tool_activity = ProviderToolActivityAccumulator()

    def process_event(
        self,
        native_event: ResponseStreamEvent,
    ) -> NormalizedAdapterOutput[MessageT]:
        """Consume one class-and-wire matched SDK event."""
        projections: list[StreamProjection] = []
        observation = _openai_provider_tool_observation(native_event)
        if observation is not None:
            activity = self._provider_tool_activity.observe(observation)
            if activity is not None:
                projections.append(activity)
        if (
            isinstance(native_event, ResponseTextDeltaEvent)
            and native_event.type == "response.output_text.delta"
        ):
            self._partial_text.append(native_event.delta)
            projections.append(ContentDeltaProjection(delta=native_event.delta))
        elif (
            isinstance(native_event, ResponseOutputItemAddedEvent)
            and native_event.type == "response.output_item.added"
        ):
            raw_item = _sdk_model_dump(native_event.item)
            if raw_item.get("type") == "function_call":
                call_id = _string_value(raw_item.get("call_id") or raw_item.get("id"))
                name = _string_value(raw_item.get("name"))
                self._tool_refs[native_event.output_index] = (call_id, name)
                projections.append(
                    FunctionCallDeltaProjection(
                        index=native_event.output_index,
                        call_id=call_id,
                        name=name,
                        delta="",
                    )
                )
            elif raw_item.get("type") == "custom_tool_call":
                self._custom_tool_inputs.setdefault(
                    native_event.output_index,
                    _CustomToolInputStreamState(
                        item_id=_string_value(raw_item.get("id")),
                    ),
                )
        elif (
            isinstance(native_event, ResponseOutputItemDoneEvent)
            and native_event.type == "response.output_item.done"
        ):
            raw_item = _sdk_model_dump(native_event.item)
            if isinstance(raw_item.get("type"), str):
                if raw_item.get(
                    "type"
                ) == "custom_tool_call" and not self._completed_custom_tool_input(
                    native_event.output_index,
                    raw_item,
                ):
                    self._reject_custom_tool_call(raw_item)
                    return NormalizedAdapterOutput[MessageT](
                        needs_follow_up=False,
                        projections=projections,
                    )
                self._completed_output_items.append(
                    {
                        **raw_item,
                        **(
                            {"output_index": native_event.output_index}
                            if raw_item.get("type") == "reasoning"
                            else {}
                        ),
                    }
                )
        elif (
            isinstance(native_event, ResponseCustomToolCallInputDeltaEvent)
            and native_event.type == "response.custom_tool_call_input.delta"
        ):
            state = self._custom_tool_inputs.setdefault(
                native_event.output_index,
                _CustomToolInputStreamState(item_id=native_event.item_id),
            )
            if state.item_id is not None and state.item_id != native_event.item_id:
                state.invalid = True
            state.item_id = native_event.item_id
            state.deltas.append(native_event.delta)
        elif (
            isinstance(native_event, ResponseCustomToolCallInputDoneEvent)
            and native_event.type == "response.custom_tool_call_input.done"
        ):
            state = self._custom_tool_inputs.setdefault(
                native_event.output_index,
                _CustomToolInputStreamState(item_id=native_event.item_id),
            )
            if state.item_id is not None and state.item_id != native_event.item_id:
                state.invalid = True
            state.item_id = native_event.item_id
            state.done_input = native_event.input
        elif (
            isinstance(native_event, ResponseFunctionCallArgumentsDeltaEvent)
            and native_event.type == "response.function_call_arguments.delta"
        ):
            call_id, name = self._tool_refs.get(native_event.output_index, (None, None))
            projections.append(
                FunctionCallDeltaProjection(
                    index=native_event.output_index,
                    call_id=call_id,
                    name=name,
                    delta=native_event.delta,
                )
            )
        elif (
            isinstance(native_event, ResponseReasoningSummaryTextDeltaEvent)
            and native_event.type == "response.reasoning_summary_text.delta"
        ):
            projections.append(
                ReasoningDeltaProjection(
                    delta=native_event.delta,
                    item_id=native_event.item_id,
                    output_index=native_event.output_index,
                    summary_index=native_event.summary_index,
                )
            )
        elif (
            isinstance(native_event, ResponseIncompleteEvent)
            and native_event.type == "response.incomplete"
        ):
            reason = native_event.response.incomplete_details
            provider_code = reason.reason if reason is not None else None
            self._terminal_error = _map_openai_terminal_error(
                outcome="incomplete",
                operation=self.normalizer.operation,
                provider=self.normalizer.provider,
                model=self.normalizer.model,
                integration=self.normalizer.integration,
                provider_message=None,
                provider_code=provider_code,
                provider_error_type="response_incomplete",
                provider_error_param=None,
                status_code=extract_provider_http_status_code(
                    reason,
                    native_event.response,
                    native_event,
                ),
            )
        elif (
            isinstance(native_event, ResponseFailedEvent)
            and native_event.type == "response.failed"
        ):
            response_error = native_event.response.error
            provider_code = response_error.code if response_error is not None else None
            provider_message = (
                response_error.message if response_error is not None else None
            )
            self._terminal_error = _map_openai_terminal_error(
                outcome="failed",
                operation=self.normalizer.operation,
                provider=self.normalizer.provider,
                model=self.normalizer.model,
                integration=self.normalizer.integration,
                provider_message=provider_message,
                provider_code=provider_code,
                provider_error_type="response_failed",
                provider_error_param=None,
                status_code=extract_provider_http_status_code(
                    response_error,
                    native_event.response,
                    native_event,
                ),
            )
        elif (
            isinstance(native_event, ResponseErrorEvent)
            and native_event.type == "error"
        ):
            self._terminal_error = _map_openai_terminal_error(
                outcome="error",
                operation=self.normalizer.operation,
                provider=self.normalizer.provider,
                model=self.normalizer.model,
                integration=self.normalizer.integration,
                provider_message=native_event.message,
                provider_code=native_event.code,
                provider_error_type="response_error",
                provider_error_param=native_event.param,
                status_code=extract_provider_http_status_code(native_event),
            )
        elif (
            isinstance(native_event, ResponseCompletedEvent)
            and native_event.type == "response.completed"
        ):
            self._completed_response_seen = True
            self._completed_response = native_event.response

        return NormalizedAdapterOutput[MessageT](
            needs_follow_up=False,
            projections=projections,
        )

    def complete(self) -> NormalizedAdapterOutput[MessageT]:
        """Build durable output only after typed explicit completion."""
        if self._terminal_error is not None:
            raise self._terminal_error
        if not self._completed_response_seen or self._completed_response is None:
            raise model_provider_failure(
                operation=self.normalizer.operation,
                provider=self.normalizer.provider,
                model=self.normalizer.model,
                integration=self.normalizer.integration,
                provider_message="The model response stream ended before completion.",
                status_code=None,
                provider_code="stream_ended_before_completion",
                provider_error_type="response_stream_transport",
                provider_error_param=None,
                category=ModelProviderFailureCategory.TRANSPORT,
            )
        return self._build_output()

    def interrupt(self) -> NormalizedAdapterOutput[MessageT]:
        """Preserve completed items and non-empty partial assistant text."""
        if self._terminal_error is not None:
            raise self._terminal_error
        completed = self._build_output().model_copy(update={"needs_follow_up": False})
        partial_text = "".join(self._partial_text)
        if not partial_text or _has_assistant_text(completed.events):
            return completed
        partial_event = self.normalizer.normalize_partial_assistant_for(
            self.make_message,
            partial_text,
        )
        return completed.model_copy(
            update={"events": [*completed.events, partial_event]}
        )

    def _build_output(self) -> NormalizedAdapterOutput[MessageT]:
        """Build canonical output from all currently completed SDK items."""
        response = self._completed_response
        response_dict = _sdk_model_dump(response) if response is not None else {}
        response_dict = _without_rejected_custom_tool_calls(
            response_dict,
            self._rejected_custom_tool_call_ids,
        )
        completed = self.normalizer.normalize_completed_output_for(
            self.make_message,
            response_dict,
            self._completed_output_items,
        )
        usage = (
            _normalize_openai_usage(
                response,
                provider=self.normalizer.provider,
                model=self.normalizer.model,
                pricing=self.pricing,
                requested_service_tier=self.service_tier,
                completed_output_items=self._completed_output_items,
            )
            if response is not None
            else None
        )
        return NormalizedAdapterOutput[MessageT](
            needs_follow_up=responses_need_follow_up(
                response_dict,
                completed.events,
            ),
            events=completed.events,
            usage=usage,
            pending_provider_files=completed.pending_provider_files,
        )

    def _completed_custom_tool_input(
        self,
        output_index: int,
        item: dict[str, object],
    ) -> bool:
        """Verify that every received custom input representation agrees."""
        input_value = item.get("input")
        if not isinstance(input_value, str):
            return False
        state = self._custom_tool_inputs.get(output_index)
        if state is None:
            return True
        raw_item_id = item.get("id")
        item_id = raw_item_id if isinstance(raw_item_id, str) else None
        item_id_mismatch = state.item_id is not None and state.item_id != item_id
        if state.invalid or item_id_mismatch:
            return False
        if state.deltas and "".join(state.deltas) != input_value:
            return False
        return state.done_input is None or state.done_input == input_value

    def _reject_custom_tool_call(self, item: dict[str, object]) -> None:
        """Suppress one inconsistent completed custom call without retaining input."""
        call_id = _string_value(item.get("call_id") or item.get("id"))
        if call_id:
            self._rejected_custom_tool_call_ids.add(call_id)


@dataclasses.dataclass
class _CustomToolInputStreamState:
    """Private streamed custom-tool input retained until item completion."""

    item_id: str | None
    deltas: list[str] = dataclasses.field(default_factory=list)
    done_input: str | None = None
    invalid: bool = False


def _without_rejected_custom_tool_calls(
    response: dict[str, object],
    rejected_call_ids: set[str],
) -> dict[str, object]:
    """Drop inconsistent custom calls from a completed response before admission."""
    if not rejected_call_ids:
        return response
    output = response.get("output")
    if not isinstance(output, list):
        return response
    filtered_output = [
        item
        for item in output
        if not (
            isinstance(item, dict)
            and item.get("type") == "custom_tool_call"
            and _string_value(item.get("call_id") or item.get("id"))
            in rejected_call_ids
        )
    ]
    return {**response, "output": filtered_output}


def _openai_provider_tool_observation(
    native_event: ResponseStreamEvent,
) -> ProviderToolObservation | None:
    """Extract one provider-neutral hosted-tool observation from an SDK event."""
    if (
        isinstance(native_event, ResponseOutputItemAddedEvent)
        and native_event.type == "response.output_item.added"
    ):
        return _provider_tool_output_item_observation(
            _sdk_model_dump(native_event.item),
            default_status="running",
        )
    if (
        isinstance(native_event, ResponseOutputItemDoneEvent)
        and native_event.type == "response.output_item.done"
    ):
        return _provider_tool_output_item_observation(
            _sdk_model_dump(native_event.item),
            default_status="completed",
        )
    if isinstance(
        native_event,
        (
            ResponseWebSearchCallInProgressEvent,
            ResponseWebSearchCallSearchingEvent,
        ),
    ) and native_event.type in {
        "response.web_search_call.in_progress",
        "response.web_search_call.searching",
    }:
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="web_search",
            status="running",
        )
    if (
        isinstance(native_event, ResponseWebSearchCallCompletedEvent)
        and native_event.type == "response.web_search_call.completed"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="web_search",
            status="completed",
        )
    if isinstance(
        native_event,
        (
            ResponseFileSearchCallInProgressEvent,
            ResponseFileSearchCallSearchingEvent,
        ),
    ) and native_event.type in {
        "response.file_search_call.in_progress",
        "response.file_search_call.searching",
    }:
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="file_search",
            status="running",
        )
    if (
        isinstance(native_event, ResponseFileSearchCallCompletedEvent)
        and native_event.type == "response.file_search_call.completed"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="file_search",
            status="completed",
        )
    if isinstance(
        native_event,
        (
            ResponseCodeInterpreterCallInProgressEvent,
            ResponseCodeInterpreterCallInterpretingEvent,
        ),
    ) and native_event.type in {
        "response.code_interpreter_call.in_progress",
        "response.code_interpreter_call.interpreting",
    }:
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="code_interpreter",
            status="running",
        )
    if (
        isinstance(native_event, ResponseCodeInterpreterCallCompletedEvent)
        and native_event.type == "response.code_interpreter_call.completed"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="code_interpreter",
            status="completed",
        )
    if isinstance(
        native_event,
        (
            ResponseImageGenCallInProgressEvent,
            ResponseImageGenCallGeneratingEvent,
        ),
    ) and native_event.type in {
        "response.image_generation_call.in_progress",
        "response.image_generation_call.generating",
    }:
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="image_generation",
            status="running",
        )
    if (
        isinstance(native_event, ResponseImageGenCallCompletedEvent)
        and native_event.type == "response.image_generation_call.completed"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="image_generation",
            status="completed",
        )
    if (
        isinstance(native_event, ResponseMcpCallInProgressEvent)
        and native_event.type == "response.mcp_call.in_progress"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="mcp",
            status="running",
        )
    if (
        isinstance(native_event, ResponseMcpCallCompletedEvent)
        and native_event.type == "response.mcp_call.completed"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="mcp",
            status="completed",
        )
    if (
        isinstance(native_event, ResponseMcpCallFailedEvent)
        and native_event.type == "response.mcp_call.failed"
    ):
        return ProviderToolObservation(
            call_id=native_event.item_id,
            name="mcp",
            status="failed",
        )
    return None


def _provider_tool_output_item_observation(
    item: dict[str, object],
    *,
    default_status: Literal["running", "completed", "failed"],
) -> ProviderToolObservation | None:
    """Extract provider-tool activity from one native output item."""
    item_type = item.get("type")
    if not isinstance(item_type, str):
        return None
    spec = RESPONSES_PROVIDER_TOOL_SPECS.get(item_type)
    if spec is None:
        return None
    name = spec.resolve_name(item)
    call_id = _string_value(item.get("call_id") or item.get("id"))
    if not call_id:
        return None
    status = _provider_tool_output_item_status(
        item.get("status"),
        default_status=default_status,
    )
    return ProviderToolObservation(
        call_id=call_id,
        name=name,
        status=status,
    )


def _provider_tool_output_item_status(
    native_status: object,
    *,
    default_status: Literal["running", "completed", "failed"],
) -> Literal["running", "completed", "failed"]:
    """Resolve output-item status while respecting terminal done frames."""
    canonical = (
        _canonical_provider_tool_status(native_status)
        if isinstance(native_status, str)
        else None
    )
    if default_status != "completed":
        return canonical or default_status
    normalized = (
        native_status.lower().replace("-", "_")
        if isinstance(native_status, str)
        else None
    )
    if canonical == "failed" or normalized in {
        "incomplete",
        "cancelled",
        "canceled",
    }:
        return "failed"
    return "completed"


def _canonical_provider_tool_status(
    native_status: str,
) -> Literal["running", "completed", "failed"] | None:
    """Map one native provider-tool state to the canonical lifecycle."""
    normalized = native_status.lower().replace("-", "_")
    if normalized in {
        "added",
        "queued",
        "pending",
        "in_progress",
        "searching",
        "generating",
        "interpreting",
    }:
        return "running"
    if normalized in {"completed", "done", "succeeded"}:
        return "completed"
    if normalized in {"failed", "error"}:
        return "failed"
    return None


def _normalize_openai_usage(
    response: Response,
    *,
    provider: str,
    model: str,
    pricing: CapturedModelPricing | None,
    requested_service_tier: str | None,
    completed_output_items: Sequence[dict[str, object]],
) -> TokenUsagePayload | None:
    """Normalize SDK counters and apply the dispatch's captured source prices."""
    usage = response.usage
    if usage is None:
        return None
    raw_usage = _sdk_model_dump(usage)
    input_details = raw_usage.get("input_tokens_details")
    output_details = raw_usage.get("output_tokens_details")
    normalized = TokenUsagePayload(
        prompt_tokens=usage.input_tokens,
        completion_tokens=usage.output_tokens,
        total_tokens=usage.total_tokens,
        cached_tokens=_optional_usage_detail(input_details, "cached_tokens"),
        cache_creation_tokens=_optional_usage_detail(
            input_details,
            "cache_write_tokens",
        ),
        reasoning_tokens=_optional_usage_detail(
            output_details,
            "reasoning_tokens",
        ),
        cost_usd=None,
    )
    output_item_types = (
        [item.type for item in response.output]
        if response.output
        else [
            item_type
            for raw_item in completed_output_items
            if isinstance(item_type := raw_item.get("type"), str)
        ]
    )
    return apply_model_usage_pricing(
        normalized,
        raw_usage=raw_usage,
        provider=provider,
        model_identifier=model,
        pricing=pricing,
        service_tier=(
            response.service_tier
            if response.service_tier not in {None, "auto"}
            else requested_service_tier
        ),
        output_item_types=output_item_types,
        reported_charge=None,
    )


def _optional_usage_detail(details: object, field: str) -> int | None:
    """Read one optional integer from serialized SDK usage details."""
    if not is_string_object_dict(details):
        return None
    value = details.get(field)
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value


@dataclasses.dataclass(frozen=True)
class OpenAIResponsesTextResult:
    """Text and content-free usage returned by one bounded operation."""

    text: str
    usage: TokenUsagePayload | None


async def call_openai_responses_text_with_usage(
    *,
    client_factory: OpenAIResponsesClientFactory,
    provider: LLMProvider,
    model: str,
    credential_kwargs: Mapping[str, object],
    input_items: Sequence[dict[str, object]],
    instructions: str,
    text: ResponseTextConfigParam,
    watchdog: ModelStreamWatchdog,
    timeout_policy: ModelStreamTimeoutPolicy,
    call_context: ModelStreamCallContext,
) -> OpenAIResponsesTextResult:
    """Run one operation-scoped Responses text call with normalized usage."""
    client = client_factory(
        config=openai_responses_client_config(
            provider=provider,
            credential_kwargs=credential_kwargs,
            session_id=call_context.session_id,
        )
    )
    options: OpenAIResponsesOptions = {
        "instructions": instructions,
        "text": dict(text),
    }
    if provider == LLMProvider.CHATGPT_OAUTH:
        options["store"] = False
        options["include"] = ["reasoning.encrypted_content"]
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model=model,
        input=list(input_items),
        tools=[],
        options=options,
    )
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    normalizer = OpenAIResponsesOutputNormalizer(
        provider=provider.value,
        model=model,
        pricing=None,
        operation=call_context.call_kind,
        integration=call_context.provider_integration_id,
        requested_service_tier=None,
    )
    stream = normalizer.for_native_replay(request.native_replay_schema_version()).start(
        call_context.session_id or "bounded-operation"
    )
    try:
        async for event in adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=timeout_policy,
            call_context=call_context,
        ):
            stream.process_event(event)
        completed = stream.complete()
        return OpenAIResponsesTextResult(
            text=_assistant_text(completed.events),
            usage=completed.usage,
        )
    finally:
        await adapter.close()


async def call_openai_responses_text(
    *,
    client_factory: OpenAIResponsesClientFactory,
    provider: LLMProvider,
    model: str,
    credential_kwargs: Mapping[str, object],
    input_items: Sequence[dict[str, object]],
    instructions: str,
    text: ResponseTextConfigParam,
    watchdog: ModelStreamWatchdog,
    timeout_policy: ModelStreamTimeoutPolicy,
    call_context: ModelStreamCallContext,
) -> str:
    """Run one operation-scoped standard-dialect Responses text call."""
    result = await call_openai_responses_text_with_usage(
        client_factory=client_factory,
        provider=provider,
        model=model,
        credential_kwargs=credential_kwargs,
        input_items=input_items,
        instructions=instructions,
        text=text,
        watchdog=watchdog,
        timeout_policy=timeout_policy,
        call_context=call_context,
    )
    return result.text


def _assistant_text(events: Sequence[ModelTranscriptMessage]) -> str:
    """Extract completed assistant text from canonical message events."""
    texts: list[str] = []
    for event in events:
        payload = event.payload
        if not isinstance(payload, AssistantMessagePayload):
            continue
        if isinstance(payload.content, str):
            if payload.content:
                texts.append(payload.content)
            continue
        texts.extend(
            part.text
            for part in payload.content
            if isinstance(part, OutputTextPart) and part.text
        )
    return "\n".join(texts)


def _map_openai_terminal_error(
    *,
    outcome: Literal["error", "failed", "incomplete"],
    operation: ModelStreamCallKind,
    provider: str,
    model: str,
    integration: str | None,
    provider_message: str | None,
    provider_code: str | None,
    provider_error_type: str,
    provider_error_param: object,
    status_code: int | None = None,
) -> ModelProviderFailure:
    """Convert one typed terminal event into the common provider contract."""
    return model_provider_failure(
        operation=operation,
        provider=provider,
        model=model,
        integration=integration,
        provider_message=(
            provider_message
            or _openai_terminal_fallback_message(outcome, provider_code)
        ),
        status_code=status_code,
        provider_code=provider_code,
        provider_error_type=provider_error_type,
        provider_error_param=provider_error_param,
    )


def _openai_terminal_fallback_message(
    outcome: Literal["error", "failed", "incomplete"],
    provider_code: str | None,
) -> str:
    """Return a concise classified fallback when OpenAI omits a message."""
    if provider_code == "max_output_tokens":
        return "The model response reached its output token limit."
    if provider_code in {
        "content_filter",
        "bio_policy",
        "cyber_policy",
        "image_content_policy_violation",
    }:
        return "The model provider rejected the request due to policy."
    if provider_code == "context_length_exceeded":
        return "The model context window was exceeded."
    if provider_code in {
        "insufficient_quota",
        "usage_limit_reached",
        "usage_limit",
        "plan_limit",
    }:
        return "The model provider quota was exceeded."
    if provider_code == "rate_limit_exceeded":
        return "The model provider rate limit was exceeded."
    if provider_code == "server_error":
        return "The model provider is temporarily unavailable."
    if provider_code == "vector_store_timeout":
        return "The model vector store timed out."
    if outcome == "incomplete":
        return "The model response was incomplete."
    if outcome == "failed":
        return "The model response failed."
    return "The model provider could not process the request."


def _map_openai_error(
    exc: OpenAIError,
    *,
    call_context: ModelStreamCallContext,
    integration: str | None,
) -> ModelProviderFailure:
    """Map one SDK exception into a sanitized classified or internal error."""
    status_code = exc.status_code if isinstance(exc, APIStatusError) else None
    api_error = exc if isinstance(exc, APIError) else None
    error_body = _openai_error_body(exc)
    provider_code = sanitize_provider_identifier(
        error_body.get("code") or (api_error.code if api_error is not None else None)
    )
    provider_error_type = sanitize_provider_identifier(
        error_body.get("type") or exc.__class__.__name__
    )
    provider_error_param = sanitize_provider_error_param(error_body.get("param"))
    category = classify_model_provider_failure(
        status_code=status_code,
        provider_code=provider_code,
        provider_error_type=provider_error_type,
    )
    return model_provider_failure(
        operation=call_context.call_kind,
        provider=call_context.provider,
        model=call_context.model,
        integration=integration,
        provider_message=(
            extract_provider_message_text(error_body.get("message"))
            or extract_provider_message_text(
                api_error.body if api_error is not None else None
            )
            or extract_provider_message_text(
                api_error.message if api_error is not None else None
            )
            or extract_provider_message_text(str(exc))
        ),
        status_code=status_code,
        provider_code=provider_code,
        provider_error_type=provider_error_type,
        provider_error_param=provider_error_param,
        retry_hint_seconds=_openai_retry_after_seconds(exc),
        category=category,
    )


def _openai_error_body(exc: OpenAIError) -> dict[str, object]:
    """Return only the typed provider error object from an SDK status failure."""
    if not isinstance(exc, APIStatusError) or not is_string_object_dict(exc.body):
        return {}
    nested_error = exc.body.get("error")
    return nested_error if is_string_object_dict(nested_error) else exc.body


def _openai_retry_after_seconds(exc: OpenAIError) -> float | None:
    """Extract a numeric Retry-After hint without retaining headers."""
    if not isinstance(exc, APIStatusError):
        return None
    value = exc.response.headers.get("retry-after")
    if not isinstance(value, str):
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if 0 <= seconds <= 86_400 else None


def _safe_openai_error_code(exc: OpenAIError) -> str | None:
    """Extract one bounded scalar provider code for continuation handling."""
    error_body = _openai_error_body(exc)
    api_error = exc if isinstance(exc, APIError) else None
    return sanitize_provider_identifier(
        error_body.get("code") or (api_error.code if api_error is not None else None)
    )


def _is_previous_response_not_found(exc: OpenAIError) -> bool:
    """Match only the provider's missing stored response code."""
    return _safe_openai_error_code(exc) == "previous_response_not_found"


@runtime_checkable
class _SDKModel(Protocol):
    """Pydantic-compatible SDK model serialization surface."""

    def model_dump(
        self,
        *,
        mode: str,
        exclude_unset: bool,
        warnings: bool,
    ) -> dict[str, object]:
        """Serialize an SDK model to plain data."""
        ...


def _sdk_model_dump(value: object) -> dict[str, object]:
    """Serialize SDK models while preserving transient provider output fields."""
    if value is None:
        return {}
    if is_string_object_dict(value):
        return dict(value)
    if isinstance(value, _SDKModel):
        return value.model_dump(
            mode="json",
            exclude_unset=True,
            warnings=False,
        )
    return {}


def _optional_str(
    options: Mapping[str, object],
    key: str,
) -> str | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"OpenAI Responses option {key} must be a string")


def _optional_int(
    options: Mapping[str, object],
    key: str,
) -> int | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None or isinstance(value, int) and not isinstance(value, bool):
        return value
    raise TypeError(f"OpenAI Responses option {key} must be an int")


def _optional_bool(
    options: Mapping[str, object],
    key: str,
) -> bool | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None or isinstance(value, bool):
        return value
    raise TypeError(f"OpenAI Responses option {key} must be a bool")


def _optional_float(
    options: Mapping[str, object],
    key: str,
) -> float | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None:
        return None
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    raise TypeError(f"OpenAI Responses option {key} must be a float")


def _optional_reasoning(
    options: Mapping[str, object],
    key: str,
) -> Reasoning | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None:
        return None
    validated = _REASONING_ADAPTER.validate_python(value)
    if isinstance(value, dict) and value.get("context") == "all_turns":
        validated["context"] = "all_turns"
    return validated


def _optional_include(
    options: Mapping[str, object],
    key: str,
) -> list[ResponseIncludable] | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None:
        return None
    return _INCLUDE_ADAPTER.validate_python(value)


def _optional_text(
    options: Mapping[str, object],
    key: str,
) -> ResponseTextConfigParam | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None:
        return None
    return _TEXT_ADAPTER.validate_python(value)


def _optional_object(
    options: Mapping[str, object],
    key: str,
) -> object | Omit:
    if key not in options:
        return omit
    return options[key]


def _optional_service_tier(
    options: Mapping[str, object],
    key: str,
) -> str | None | Omit:
    if key not in options:
        return omit
    value = options[key]
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"OpenAI Responses option {key} must be a string")


def _optional_headers(
    options: Mapping[str, object],
    key: str,
) -> dict[str, str] | None:
    if key not in options:
        return None
    value = options[key]
    if value is None:
        return None
    if not _is_string_string_dict(value):
        raise TypeError("OpenAI Responses extra_headers must be dict[str, str]")
    return dict(value)


def _is_string_string_dict(value: object) -> TypeGuard[dict[str, str]]:
    """Return whether a value is a dictionary with string keys and values."""
    return isinstance(value, dict) and all(
        isinstance(name, str) and isinstance(item, str) for name, item in value.items()
    )


def _stop_extra_body(options: OpenAIResponsesOptions) -> dict[str, object] | None:
    if "stop" not in options:
        return None
    value = options["stop"]
    if (
        value is not None
        and not isinstance(value, str)
        and not (
            isinstance(value, list) and all(isinstance(item, str) for item in value)
        )
    ):
        raise TypeError("OpenAI Responses stop must be a string or list[str]")
    return {"stop": value}


def _string_value(value: object) -> str:
    return value if isinstance(value, str) else ""


def _has_assistant_text(events: Sequence[ModelTranscriptMessage]) -> bool:
    return bool(_assistant_text(events))
