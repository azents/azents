"""Official OpenAI SDK Responses adapter tests."""

import asyncio
import datetime
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import httpx2
import pytest
from openai import AsyncOpenAI, AuthenticationError, BadRequestError, OpenAIError, omit
from openai.resources.responses.responses import AsyncResponsesConnection
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCustomToolCall,
    ResponseCustomToolCallInputDeltaEvent,
    ResponseCustomToolCallInputDoneEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseFileSearchToolCall,
    ResponseFunctionToolCall,
    ResponseFunctionWebSearch,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseStreamEvent,
    ResponseTextDeltaEvent,
    ResponseUsage,
    ResponseWebSearchCallCompletedEvent,
    ResponseWebSearchCallInProgressEvent,
)
from openai.types.responses.response_error import ResponseError
from openai.types.responses.response_function_web_search import ActionSearch
from openai.types.responses.response_output_item import ImageGenerationCall
from openai.types.responses.response_usage import (
    InputTokensDetails,
    OutputTokensDetails,
)
from pydantic import JsonValue, TypeAdapter, ValidationError
from pydantic_ai.messages import ModelResponse, TextPart
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response as WebSocketHTTPResponse

from azents.core.builtin_tools import builtin_tool_configurable
from azents.core.chatgpt_oauth import CHATGPT_OAUTH_BACKEND_BASE_URL
from azents.core.enums import (
    AgentRunStatus,
    EventKind,
    ExternalChannelPrincipalAuthorType,
    ExternalChannelProvider,
    ExternalChannelResourceType,
    LLMProvider,
)
from azents.core.llm_catalog import (
    ModelCapabilities,
    ModelReasoningEffort,
    ModelToolCallingCapabilities,
)
from azents.core.model_capability_evidence import ProviderCapabilityEvidence
from azents.core.model_capability_projection import project_capabilities
from azents.core.model_catalog_source import CatalogFact
from azents.core.model_execution_options import ModelExecutionOptionId
from azents.core.model_pricing import CapturedModelPricing
from azents.core.openai_client_config import openai_responses_client_config
from azents.engine.events.file_parts import ModelFileLoweringContent
from azents.engine.events.native_replay import native_replay_schema_version
from azents.engine.events.openai_responses import (
    OpenAIResponsesLowerer,
    OpenAIResponsesModelAdapter,
    OpenAIResponsesOptions,
    OpenAIResponsesOutputNormalizer,
    OpenAIResponsesRequest,
    OpenAIResponsesWebSocketConnection,
    OpenAISDKResponsesClient,
    create_openai_responses_client,
    openai_responses_websocket_endpoint_eligible,
)
from azents.engine.events.protocols import (
    ProviderToolActivityProjection,
    ReasoningDeltaProjection,
)
from azents.engine.events.pydantic_ai_lowering import PydanticAILowerer
from azents.engine.events.responses_continuation import ResponsesContinuationPlanner
from azents.engine.events.system_reminders import format_compaction_summary_reminder
from azents.engine.events.types import (
    AgentMessagePayload,
    AssistantMessagePayload,
    ClientToolCallPayload,
    ClientToolResultPayload,
    CompactionSummaryPayload,
    Event,
    ExternalChannelMessagePayload,
    FileOutputPart,
    NativeArtifact,
    ProviderToolCallPayload,
    ProviderToolSemanticContent,
    UserMessagePayload,
    build_native_compat_key,
)
from azents.engine.model_stream import (
    ModelStreamCallContext,
    ModelStreamTimeoutPolicy,
    close_stream_response,
)
from azents.engine.run.errors import ModelStreamTimeoutError
from azents.engine.run.model_transport import (
    InMemoryModelTransportState,
    ModelTransportKey,
)
from azents.engine.run.provider_failure import (
    ModelProviderFailure,
    ModelProviderFailureCategory,
    UnclassifiedModelProviderError,
)
from azents.engine.run.types import BuiltinToolSpec
from azents.engine.tools.image_edit_references import RecentImageCapture
from azents.services.model_listing.data import NormalizedModelCandidate
from azents.services.model_listing.providers import (
    _candidate_from_chatgpt_model,
    _ChatGPTModelPayload,
)
from azents.services.model_metadata_projection import (
    project_integration_replacement_entries,
)
from azents.testing.model_metadata import make_test_model_pricing
from azents.testing.model_stream import make_test_model_stream_watchdog

_PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ"
    "/pLvAAAAAElFTkSuQmCC"
)


class _StaticModelFileResolver:
    """Return fixed request-local ModelFile content."""

    def resolve(self, part: FileOutputPart) -> ModelFileLoweringContent:
        """Resolve one generated image FilePart."""
        del part
        return ModelFileLoweringContent(
            data_url="data:image/jpeg;base64,cmVoeWRyYXRlZA=="
        )


def _event(content: str = "hello") -> Event:
    return Event(
        id="1" * 32,
        session_id="session-1",
        kind=EventKind.USER_MESSAGE,
        payload=UserMessagePayload(sender_user_id=None, content=content),
        created_at=datetime.datetime.now(datetime.UTC),
    )


@pytest.mark.parametrize(
    ("provider_id", "supported", "enabled", "expected_tier"),
    [
        (LLMProvider.OPENAI, [ModelExecutionOptionId.FAST], [], "default"),
        (
            LLMProvider.OPENAI,
            [ModelExecutionOptionId.FAST],
            [ModelExecutionOptionId.FAST],
            "priority",
        ),
        (LLMProvider.OPENAI, [], [], None),
        (LLMProvider.CHATGPT_OAUTH, [ModelExecutionOptionId.FAST], [], None),
        (
            LLMProvider.CHATGPT_OAUTH,
            [ModelExecutionOptionId.FAST],
            [ModelExecutionOptionId.FAST],
            "priority",
        ),
        (
            LLMProvider.OPENAI,
            [ModelExecutionOptionId.ULTRAFAST],
            [],
            "default",
        ),
        (
            LLMProvider.CHATGPT_OAUTH,
            [ModelExecutionOptionId.ULTRAFAST],
            [],
            None,
        ),
        (
            LLMProvider.OPENAI,
            [ModelExecutionOptionId.FAST, ModelExecutionOptionId.ULTRAFAST],
            [ModelExecutionOptionId.ULTRAFAST],
            "ultrafast",
        ),
        (
            LLMProvider.CHATGPT_OAUTH,
            [ModelExecutionOptionId.FAST, ModelExecutionOptionId.ULTRAFAST],
            [ModelExecutionOptionId.ULTRAFAST],
            "ultrafast",
        ),
    ],
)
def test_openai_lowerer_maps_bounded_fast_service_tier(
    provider_id: LLMProvider,
    supported: list[ModelExecutionOptionId],
    enabled: list[ModelExecutionOptionId],
    expected_tier: str | None,
) -> None:
    """Map Fast only for a supported OpenAI authentication path."""
    request = OpenAIResponsesLowerer(
        top_k=None,
        provider=provider_id.value,
        model="gpt-5.1",
        provider_id=provider_id,
        credential_kwargs={},
        supported_execution_options=supported,
        enabled_execution_options=enabled,
    ).lower([_event()], native_replay_context=None, model="gpt-5.1")

    if expected_tier is None:
        assert "service_tier" not in request.options
    else:
        assert request.options["service_tier"] == expected_tier


def test_openai_lowerer_rejects_unbounded_service_tier_kwarg() -> None:
    """Prevent lowerer kwargs from becoming a second tier authority."""
    with pytest.raises(
        ValueError,
        match="service_tier must be derived from model execution options",
    ):
        OpenAIResponsesLowerer(
            top_k=None,
            supported_execution_options=[],
            enabled_execution_options=[],
            provider="openai",
            model="gpt-5.1",
            provider_id=LLMProvider.OPENAI,
            kwargs={"service_tier": "priority"},
        )


@pytest.mark.parametrize("provider", [LLMProvider.OPENAI, LLMProvider.CHATGPT_OAUTH])
def test_responses_lowerers_reject_conflicting_speed_preferences(
    provider: LLMProvider,
) -> None:
    """Reject conflicts before either Responses adapter can invoke a provider."""
    options = [ModelExecutionOptionId.FAST, ModelExecutionOptionId.ULTRAFAST]
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        provider=provider.value,
        model="gpt-6-astra",
        provider_id=provider,
        supported_execution_options=options,
        enabled_execution_options=options,
    )
    with pytest.raises(ValueError):
        lowerer.lower([_event()], native_replay_context=None, model="gpt-6-astra")


def test_openai_lowerer_rejects_enabled_unsupported_fast() -> None:
    """Fail before dispatch instead of silently dropping accepted Fast intent."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        provider="openai",
        model="gpt-5.1",
        provider_id=LLMProvider.OPENAI,
        supported_execution_options=[],
        enabled_execution_options=[ModelExecutionOptionId.FAST],
    )

    with pytest.raises(
        ValueError,
        match="Enabled execution option is not supported by the model",
    ):
        lowerer.lower([_event()], native_replay_context=None, model="gpt-5.1")


def _external_payload(
    message_id: str,
    batch_id: str,
    *,
    attachment_metadata: dict[str, object] | None = None,
) -> ExternalChannelMessagePayload:
    """Create one deterministic external message payload."""
    return ExternalChannelMessagePayload(
        provider=ExternalChannelProvider.SLACK,
        provider_tenant_id="tenant-1",
        resource_id="resource-1",
        resource_label="#incident / thread",
        resource_type=ExternalChannelResourceType.THREAD,
        binding_id="binding-1",
        invocation_batch_id=batch_id,
        external_message_id=message_id,
        projection_root_id=f"external-channel:binding-1:{message_id}",
        provider_message_key=f"slack:tenant-1:C1:{message_id}",
        provider_position=f"000000000000000000{message_id}.000001",
        principal_id="principal-1",
        provider_user_id="U1",
        sender_display_name="Alice",
        author_type=ExternalChannelPrincipalAuthorType.HUMAN,
        prompt_role="invocation",
        body=f"message-{message_id}",
        attachment_metadata=attachment_metadata or {},
        provider_created_at=datetime.datetime(2026, 7, 22, 12, 0, tzinfo=datetime.UTC),
        provider_updated_at=None,
        original_url=None,
        truncated_context_message_count=0,
        truncated_context_size=0,
    )


class _ResponseError(ResponseError):
    """Response error fixture with an optional transport status code."""

    status_code: int | None = None


def _response(*, text: str = "done") -> Response:
    return Response(
        id="resp_synthetic",
        created_at=1.0,
        model="gpt-5.1-codex",
        object="response",
        output=[
            ResponseOutputMessage(
                id="msg_synthetic",
                content=[
                    ResponseOutputText(
                        annotations=[],
                        text=text,
                        type="output_text",
                    )
                ],
                role="assistant",
                status="completed",
                type="message",
            )
        ],
        parallel_tool_calls=True,
        tool_choice="auto",
        tools=[],
        status="completed",
        usage=ResponseUsage(
            input_tokens=10,
            input_tokens_details=InputTokensDetails(
                cache_write_tokens=3,
                cached_tokens=2,
            ),
            output_tokens=5,
            output_tokens_details=OutputTokensDetails(reasoning_tokens=1),
            total_tokens=15,
        ),
    )


def _standard_openai_pricing() -> CapturedModelPricing:
    """Return deterministic standard token/cache rates from the fixture."""
    return make_test_model_pricing(
        provider=LLMProvider.OPENAI,
        model_identifier="gpt-5.1-codex",
    )


def _completed_event(response: Response | None = None) -> ResponseCompletedEvent:
    return ResponseCompletedEvent(
        response=response or _response(),
        sequence_number=2,
        type="response.completed",
    )


def _failed_event(
    *,
    code: str,
    message: str,
    status_code: int | None = None,
) -> ResponseFailedEvent:
    error = _ResponseError.model_construct(
        code=code,
        message=message,
        status_code=status_code,
    )
    response = _response().model_copy(
        update={
            "error": error,
            "output": [],
            "status": "failed",
            "usage": None,
        }
    )
    return ResponseFailedEvent(
        response=response,
        sequence_number=2,
        type="response.failed",
    )


class _FakeStream:
    def __init__(self, events: list[object]) -> None:
        self.events = events
        self.closed = False

    def __aiter__(self) -> AsyncIterator[object]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[object]:
        for event in self.events:
            yield event

    async def close(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self, stream: _FakeStream) -> None:
        self.stream = stream
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def create_response(self, **kwargs: object) -> _FakeStream:
        self.calls.append(kwargs)
        return self.stream

    async def connect_websocket(self) -> OpenAIResponsesWebSocketConnection:
        raise AssertionError("WebSocket was not expected")

    async def close(self) -> None:
        self.closed = True


class _SequencedFakeClient:
    def __init__(self, results: list[object]) -> None:
        self.results = results
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def create_response(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def connect_websocket(self) -> OpenAIResponsesWebSocketConnection:
        raise AssertionError("WebSocket was not expected")

    async def close(self) -> None:
        self.closed = True


class _FakeWebSocketConnection:
    def __init__(
        self,
        events: list[ResponseStreamEvent | Exception],
        *,
        create_error: Exception | None = None,
    ) -> None:
        self.events = events
        self.create_error = create_error
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def create_response(self, **kwargs: object) -> None:
        self.calls.append(kwargs)
        if self.create_error is not None:
            raise self.create_error

    async def receive_event(self) -> ResponseStreamEvent:
        result = self.events.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self) -> None:
        self.closed = True


class _BlockingWebSocketConnection(_FakeWebSocketConnection):
    def __init__(self) -> None:
        super().__init__([])
        self.receive_started = asyncio.Event()

    async def receive_event(self) -> ResponseStreamEvent:
        self.receive_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _TransportFakeClient:
    def __init__(
        self,
        *,
        connection_result: OpenAIResponsesWebSocketConnection | Exception,
        http_results: list[object],
    ) -> None:
        self.connection_result = connection_result
        self.http_results = http_results
        self.http_calls: list[dict[str, object]] = []
        self.connect_count = 0
        self.closed = False

    async def create_response(self, **kwargs: object) -> object:
        self.http_calls.append(kwargs)
        if not self.http_results:
            raise AssertionError("HTTP was not expected")
        result = self.http_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def connect_websocket(self) -> OpenAIResponsesWebSocketConnection:
        self.connect_count += 1
        if isinstance(self.connection_result, Exception):
            raise self.connection_result
        return self.connection_result

    async def close(self) -> None:
        self.closed = True


def _transport_key() -> ModelTransportKey:
    return ModelTransportKey(
        family="openai_responses",
        provider="openai",
        provider_integration_id="integration-1",
    )


def _sampling_context(
    model: str = "gpt-5.1-codex",
    *,
    attempt_number: int | None = None,
) -> ModelStreamCallContext:
    return ModelStreamCallContext(
        call_kind="sampling",
        provider="openai",
        provider_integration_id=None,
        model=model,
        session_id="session-1",
        run_id="run-1",
        attempt_number=attempt_number,
        check_stop=None,
    )


def test_openai_lowerer_omits_endpoint_credentials_and_store() -> None:
    """API-key logical requests retain semantics without client credentials."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1-codex",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
        prompt_cache_scope="session-1",
    )

    request = lowerer.lower(
        [_event()], native_replay_context=None, model="gpt-5.1-codex"
    )

    assert request.input == [{"role": "user", "content": "hello"}]
    assert "store" not in request.options
    assert "api_key" not in request.options
    assert "base_url" not in request.options
    assert request.options.get("instructions") == "You are a helpful assistant."
    assert request.options.get("prompt_cache_key") != "session-1"


def test_openai_lowerer_resumes_from_compaction_handoff() -> None:
    """Official SDK lowering uses the shared compaction continuation reminder."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1-codex",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
    )
    content = "## Active Objective\n- Ship the validated change"
    event = Event(
        id="2" * 32,
        session_id="session-1",
        kind=EventKind.COMPACTION_SUMMARY,
        payload=CompactionSummaryPayload(
            compaction_id="compaction-1",
            content=content,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.1-codex")

    assert request.input == [
        {
            "role": "user",
            "content": format_compaction_summary_reminder(content),
        }
    ]


def test_openai_lowerer_renders_agent_result_terminal_envelope() -> None:
    """Official SDK lowering shares terminal mailbox envelope semantics."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1-codex",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
    )
    event = Event(
        id="3" * 32,
        session_id="session-1",
        kind=EventKind.AGENT_MESSAGE,
        payload=AgentMessagePayload(
            message_kind="agent_result",
            source_session_agent_id="source-agent",
            source_path="/root/reviewer",
            target_session_agent_id="target-agent",
            target_path="/root",
            source_run_id="1" * 32,
            source_run_index=2,
            run_status=AgentRunStatus.FAILED,
            source_terminal_result_event_id=None,
            content="Review failed safely.",
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.1-codex")

    assert request.input == [
        {
            "role": "user",
            "content": (
                "Message Type: AGENT_RESULT\n"
                "Task name: /root\n"
                "Sender: /root/reviewer\n"
                "Run status: failed\n"
                "Payload:\n"
                "Review failed safely."
            ),
        }
    ]


def test_chatgpt_lowerer_uses_standard_full_context_request() -> None:
    """ChatGPT sampling uses standard tools and stateless encrypted replay."""
    tool: dict[str, object] = {
        "type": "function",
        "name": "lookup",
        "description": "Look up a value",
        "parameters": {"type": "object"},
    }
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="chatgpt_oauth",
        model="gpt-5.6-luna",
        provider_id=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={
            "api_key": "synthetic-token",
            "base_url": "https://chatgpt.example/backend-api/codex",
            "extra_headers": {
                "originator": "azents",
                "ChatGPT-Account-Id": "synthetic-account",
            },
        },
        tools=[tool],
    )

    request = lowerer.lower(
        [_event()],
        native_replay_context=None,
        model="gpt-5.6-luna",
        system_prompt="Be useful.",
    )

    assert request.input == [{"role": "user", "content": "hello"}]
    assert request.tools == [tool]
    assert request.options.get("instructions") == "Be useful."
    assert request.options.get("store") is False
    assert request.options.get("include") == ["reasoning.encrypted_content"]
    assert "extra_headers" not in request.options
    assert request.continuation_store_enabled() is False


def test_openai_sdk_lowerer_accepts_plaintext_custom_apply_patch_tool() -> None:
    """Validate the reviewed plaintext custom declaration through the pinned SDK."""
    tool: dict[str, object] = {
        "type": "custom",
        "name": "apply_patch",
        "description": "Apply one strict V4A patch.",
        "format": {"type": "text"},
    }
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
        tools=[tool],
    )

    request = lowerer.lower([_event()], native_replay_context=None, model="gpt-5.1")

    assert request.tools == [tool]


def test_openai_sdk_lowerer_projects_incompatible_custom_history() -> None:
    """Do not emit a historical custom call on a function-only SDK request."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
        historical_plaintext_custom_supported=True,
        tools=[
            {
                "type": "function",
                "name": "apply_patch",
                "description": "Apply a patch.",
                "parameters": {"type": "object"},
            }
        ],
    )
    historical_call = Event(
        id="2" * 32,
        session_id="session-1",
        kind=EventKind.CLIENT_TOOL_CALL,
        payload=ClientToolCallPayload(
            call_id="call-custom",
            name="apply_patch",
            arguments="opaque-custom-input",
            wire_dialect="plaintext_custom",
            native_artifact=NativeArtifact(
                compat_key=build_native_compat_key(
                    adapter="litellm",
                    native_format="responses",
                    provider="openai",
                    model="gpt-5.1",
                    schema_version=native_replay_schema_version(
                        "You are a helpful assistant.", native_replay_context=None
                    ),
                ),
                adapter="litellm",
                native_format="responses",
                provider="openai",
                model="gpt-5.1",
                schema_version=native_replay_schema_version(
                    "You are a helpful assistant.", native_replay_context=None
                ),
                item={
                    "type": "custom_tool_call",
                    "call_id": "call-custom",
                    "name": "apply_patch",
                    "input": "opaque-custom-input",
                },
            ),
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower(
        [historical_call], native_replay_context=None, model="gpt-5.1"
    )

    assert request.input == [
        {
            "role": "assistant",
            "content": (
                "[Historical custom tool call: apply_patch. "
                "Input omitted; non-executable history.]"
            ),
        }
    ]
    assert "opaque-custom-input" not in str(request.input)


def test_chatgpt_lowerer_uses_standard_hosted_web_search_tool() -> None:
    """ChatGPT hosted web search remains in the standard tools field."""
    capabilities = ModelCapabilities()
    capabilities.built_in_tools.supported = ["web_search"]
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="chatgpt_oauth",
        model="gpt-5.6-luna",
        provider_id=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={},
        hosted_tools=[BuiltinToolSpec(name="web_search", config={})],
        model_capabilities=capabilities,
    )

    request = lowerer.lower(
        [_event()], native_replay_context=None, model="gpt-5.6-luna"
    )

    assert request.tools == [{"type": "web_search"}]
    assert request.options.get("instructions") == "You are a helpful assistant."
    assert request.options.get("store") is False


@pytest.mark.parametrize(
    ("provider", "provider_id"),
    [
        ("openai", LLMProvider.OPENAI),
        ("chatgpt_oauth", LLMProvider.CHATGPT_OAUTH),
    ],
)
def test_openai_sdk_lowerer_uses_standard_image_generation_tool(
    provider: str,
    provider_id: LLMProvider,
) -> None:
    """Validate image generation through the official SDK tool contract."""
    capabilities = ModelCapabilities()
    capabilities.built_in_tools.supported = ["image_generation"]
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider=provider,
        model="gpt-5.6-luna",
        provider_id=provider_id,
        credential_kwargs={},
        hosted_tools=[
            BuiltinToolSpec(
                name="image_generation",
                config={"quality": "high", "size": "1024x1024"},
            )
        ],
        model_capabilities=capabilities,
    )

    request = lowerer.lower(
        [_event()], native_replay_context=None, model="gpt-5.6-luna"
    )

    assert request.tools == [
        {
            "type": "image_generation",
            "quality": "high",
            "size": "1024x1024",
        }
    ]
    assert request.options.get("store") is (
        False if provider_id == LLMProvider.CHATGPT_OAUTH else None
    )


def test_chatgpt_oauth_rehydrates_image_generation_with_store_false() -> None:
    """Complete legacy running image state when replaying stateless ChatGPT."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="chatgpt_oauth",
        model="gpt-5.1",
        provider_id=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={},
        model_file_resolver=_StaticModelFileResolver(),
    )
    artifact = NativeArtifact(
        compat_key=build_native_compat_key(
            adapter="openai",
            native_format="responses",
            provider="chatgpt_oauth",
            model="gpt-5.1",
            schema_version=native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            ),
        ),
        adapter="openai",
        native_format="responses",
        provider="chatgpt_oauth",
        model="gpt-5.1",
        schema_version=native_replay_schema_version(
            "You are a helpful assistant.", native_replay_context=None
        ),
        item={
            "type": "image_generation_call",
            "id": "image-call-1",
            "status": "generating",
            "action": "generate",
            "revised_prompt": "output-only prompt",
            "provider_extension": "output-only value",
        },
    )
    event = Event(
        id="2" * 32,
        session_id="session-1",
        kind=EventKind.PROVIDER_TOOL_CALL,
        payload=ProviderToolCallPayload(
            call_id="image-call-1",
            name="image_generation",
            status="running",
            semantic=ProviderToolSemanticContent(
                input=None,
                output=[
                    FileOutputPart(
                        model_file_id="model-file-1",
                        media_type="image/jpeg",
                        name="generated.jpg",
                        size=123,
                        kind="image",
                    )
                ],
                references=[],
            ),
            native_artifact=artifact,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.1")

    assert request.options.get("store") is False
    assert request.input == [
        {
            "type": "image_generation_call",
            "status": "completed",
            "result": "cmVoeWRyYXRlZA==",
        }
    ]


def test_chatgpt_oauth_degrades_failed_image_generation_without_result() -> None:
    """Keep failed image history without emitting an invalid stateless item."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="chatgpt_oauth",
        model="gpt-5.6-luna",
        provider_id=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={},
    )
    artifact = NativeArtifact(
        compat_key=build_native_compat_key(
            adapter="openai",
            native_format="responses",
            provider="chatgpt_oauth",
            model="gpt-5.6-luna",
            schema_version=native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            ),
        ),
        adapter="openai",
        native_format="responses",
        provider="chatgpt_oauth",
        model="gpt-5.6-luna",
        schema_version=native_replay_schema_version(
            "You are a helpful assistant.", native_replay_context=None
        ),
        item={
            "type": "image_generation_call",
            "id": "image-call-failed",
            "status": "failed",
        },
    )
    event = Event(
        id="4" * 32,
        session_id="session-1",
        kind=EventKind.PROVIDER_TOOL_CALL,
        payload=ProviderToolCallPayload(
            call_id="image-call-failed",
            name="image_generation",
            status="failed",
            semantic=ProviderToolSemanticContent(
                input='{"prompt":"draw a moon"}',
                output=[],
                references=[],
            ),
            native_artifact=artifact,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.6-luna")

    assert request.options.get("store") is False
    assert request.input == [
        {
            "role": "assistant",
            "content": (
                "[Provider tool call: image_generation failed]\n"
                "Input:\n"
                '{"prompt":"draw a moon"}'
            ),
        }
    ]


def test_openai_sdk_replays_failed_image_generation_by_retained_id() -> None:
    """Keep valid native failed-image replay when stored identity is available."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.6-luna",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
    )
    artifact = NativeArtifact(
        compat_key=build_native_compat_key(
            adapter="openai",
            native_format="responses",
            provider="openai",
            model="gpt-5.6-luna",
            schema_version=native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            ),
        ),
        adapter="openai",
        native_format="responses",
        provider="openai",
        model="gpt-5.6-luna",
        schema_version=native_replay_schema_version(
            "You are a helpful assistant.", native_replay_context=None
        ),
        item={
            "type": "image_generation_call",
            "id": "image-call-failed",
            "status": "failed",
        },
    )
    event = Event(
        id="5" * 32,
        session_id="session-1",
        kind=EventKind.PROVIDER_TOOL_CALL,
        payload=ProviderToolCallPayload(
            call_id="image-call-failed",
            name="image_generation",
            status="failed",
            semantic=ProviderToolSemanticContent(
                input='{"prompt":"draw a moon"}',
                output=[],
                references=[],
            ),
            native_artifact=artifact,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.6-luna")

    assert request.continuation_store_enabled()
    assert request.input == [
        {
            "type": "image_generation_call",
            "id": "image-call-failed",
            "status": "failed",
            "result": None,
        }
    ]


def test_openai_sdk_rehydrates_image_generation_call() -> None:
    """Replay a generated-image call through the SDK lowerer."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
        model_file_resolver=_StaticModelFileResolver(),
    )
    artifact = NativeArtifact(
        compat_key=build_native_compat_key(
            adapter="openai",
            native_format="responses",
            provider="openai",
            model="gpt-5.1",
            schema_version=native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            ),
        ),
        adapter="openai",
        native_format="responses",
        provider="openai",
        model="gpt-5.1",
        schema_version=native_replay_schema_version(
            "You are a helpful assistant.", native_replay_context=None
        ),
        item={
            "type": "image_generation_call",
            "id": "image-call-1",
            "status": "completed",
            "action": "generate",
            "revised_prompt": "output-only prompt",
            "provider_extension": "output-only value",
        },
    )
    event = Event(
        id="3" * 32,
        session_id="session-1",
        kind=EventKind.PROVIDER_TOOL_CALL,
        payload=ProviderToolCallPayload(
            call_id="image-call-1",
            name="image_generation",
            status="completed",
            semantic=ProviderToolSemanticContent(
                input=None,
                output=[
                    FileOutputPart(
                        model_file_id="model-file-1",
                        media_type="image/jpeg",
                        name="generated.jpg",
                        size=123,
                        kind="image",
                    )
                ],
                references=[],
            ),
            native_artifact=artifact,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.1")

    assert request.continuation_store_enabled()
    assert request.input == [
        {
            "type": "image_generation_call",
            "id": "image-call-1",
            "status": "completed",
            "result": "cmVoeWRyYXRlZA==",
        }
    ]


def test_openai_sdk_lowerer_rejects_invalid_image_generation_config() -> None:
    """Reject invalid provider configuration before dispatch."""
    capabilities = ModelCapabilities()
    capabilities.built_in_tools.supported = ["image_generation"]
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.6-luna",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
        hosted_tools=[
            BuiltinToolSpec(
                name="image_generation",
                config={"quality": "ultra"},
            )
        ],
        model_capabilities=capabilities,
    )

    with pytest.raises(ValidationError):
        lowerer.lower([_event()], native_replay_context=None, model="gpt-5.6-luna")


def test_client_config_keeps_endpoint_identity_outside_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client configuration preserves base URL and common identity headers."""
    for name in (
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "OPENAI_CUSTOM_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AZ_OPENAI_BASE_URL", "https://openai.example/v1")
    openai_config = openai_responses_client_config(
        session_id=None,
        provider=LLMProvider.OPENAI,
        credential_kwargs={"api_key": "key"},
    )
    chatgpt_config = openai_responses_client_config(
        session_id=None,
        provider=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={
            "api_key": "token",
            "base_url": "https://chatgpt.example/codex",
            "extra_headers": {
                "originator": "azents",
                "ChatGPT-Account-Id": "account",
            },
        },
    )

    assert openai_config.base_url == "https://openai.example/v1"
    assert chatgpt_config.base_url == "https://chatgpt.example/codex"
    assert chatgpt_config.default_headers == {
        "originator": "azents",
        "ChatGPT-Account-Id": "account",
    }
    assert (
        openai_responses_websocket_endpoint_eligible(
            provider=LLMProvider.OPENAI,
            config=openai_config,
        )
        is False
    )
    assert (
        openai_responses_websocket_endpoint_eligible(
            provider=LLMProvider.CHATGPT_OAUTH,
            config=chatgpt_config,
        )
        is False
    )

    monkeypatch.delenv("AZ_OPENAI_BASE_URL")
    official_openai_config = openai_responses_client_config(
        session_id=None,
        provider=LLMProvider.OPENAI,
        credential_kwargs={"api_key": "key"},
    )
    official_chatgpt_config = openai_responses_client_config(
        session_id=None,
        provider=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={
            "api_key": "token",
            "base_url": CHATGPT_OAUTH_BACKEND_BASE_URL,
        },
    )

    assert openai_responses_websocket_endpoint_eligible(
        provider=LLMProvider.OPENAI,
        config=official_openai_config,
    )
    assert openai_responses_websocket_endpoint_eligible(
        provider=LLMProvider.CHATGPT_OAUTH,
        config=official_chatgpt_config,
    )


async def test_client_config_resolves_sdk_environment_for_websocket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SDK environment routing is included in eligibility and handshake state."""
    monkeypatch.delenv("AZ_OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://environment.example/v1")
    monkeypatch.setenv("OPENAI_ORG_ID", "synthetic-organization")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "synthetic-project")
    monkeypatch.setenv(
        "OPENAI_CUSTOM_HEADERS",
        "X-Environment: environment\nX-Override: environment",
    )
    config = openai_responses_client_config(
        session_id=None,
        provider=LLMProvider.OPENAI,
        credential_kwargs={
            "api_key": "synthetic-test-key",
            "extra_headers": {"X-Override": "credential"},
        },
    )

    assert config.base_url == "https://environment.example/v1"
    assert config.organization == "synthetic-organization"
    assert config.project == "synthetic-project"
    assert config.default_headers == {
        "X-Environment": "environment",
        "X-Override": "credential",
    }
    assert not openai_responses_websocket_endpoint_eligible(
        provider=LLMProvider.OPENAI,
        config=config,
    )

    client = create_openai_responses_client(config=config)
    assert isinstance(client, OpenAISDKResponsesClient)
    assert client.sdk_client.max_retries == 0
    assert client.websocket_headers == {
        "OpenAI-Organization": "synthetic-organization",
        "OpenAI-Project": "synthetic-project",
        "X-Environment": "environment",
        "X-Override": "credential",
    }
    await client.close()


async def test_sdk_websocket_connect_forwards_bounded_receive_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK WebSocket receives identity headers and a bounded 32 MiB limit."""
    captured: dict[str, object] = {}
    connection = _FakeWebSocketConnection([_completed_event()])

    class Manager:
        async def enter(self) -> _FakeWebSocketConnection:
            return connection

    sdk_client = AsyncOpenAI(api_key="synthetic-test-key")

    def connect(**kwargs: object) -> Manager:
        captured.update(kwargs)
        return Manager()

    monkeypatch.setattr(sdk_client.responses, "connect", connect)
    client = OpenAISDKResponsesClient(
        sdk_client,
        websocket_headers={
            "originator": "azents",
            "ChatGPT-Account-Id": "synthetic-account",
        },
    )

    opened = await client.connect_websocket()

    assert captured["extra_headers"] == {
        "originator": "azents",
        "ChatGPT-Account-Id": "synthetic-account",
    }
    assert captured["websocket_connection_options"] == {
        "open_timeout": None,
        "max_size": 32 * 1024 * 1024,
    }
    await opened.close()
    assert connection.closed is True
    await client.close()


async def test_chatgpt_session_identity_reaches_http_and_websocket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Send stable identity through SDK HTTP and the actual WebSocket handshake."""
    monkeypatch.delenv("OPENAI_CUSTOM_HEADERS", raising=False)
    captured_http: list[dict[str, str]] = []
    captured_websocket: dict[str, object] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        captured_http.append(dict(request.headers))
        return httpx2.Response(
            200, request=request, json=_response().model_dump(mode="json")
        )

    config = openai_responses_client_config(
        provider=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={
            "api_key": "synthetic-test-key",
            "base_url": CHATGPT_OAUTH_BACKEND_BASE_URL,
            "extra_headers": {"ChatGPT-Account-Id": "synthetic-account"},
        },
        session_id="session-identity",
    )
    client = create_openai_responses_client(config=config)
    assert isinstance(client, OpenAISDKResponsesClient)
    assert openai_responses_websocket_endpoint_eligible(
        provider=LLMProvider.CHATGPT_OAUTH, config=config
    )
    connection = _FakeWebSocketConnection([_completed_event()])

    class Manager:
        async def enter(self) -> _FakeWebSocketConnection:
            return connection

    def connect(**kwargs: object) -> Manager:
        captured_websocket.update(kwargs)
        return Manager()

    monkeypatch.setattr(client.sdk_client.responses, "connect", connect)
    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    try:
        async with client.sdk_client.with_options(http_client=http_client) as sdk:
            for _ in range(2):
                await sdk.responses.create(model="gpt-6.1-sol", input="synthetic")
        opened = await client.connect_websocket()
        await opened.close()
    finally:
        await http_client.aclose()
        await client.close()

    expected = {
        "session-id": "session-identity",
        "thread-id": "session-identity",
        "x-client-request-id": "session-identity",
    }
    assert len(captured_http) == 2
    for headers in captured_http:
        assert {name: headers[name] for name in expected} == expected
        assert headers["chatgpt-account-id"] == "synthetic-account"
    assert captured_websocket["extra_headers"] == {
        "ChatGPT-Account-Id": "synthetic-account",
        **expected,
    }


async def test_pinned_sdk_http_serializes_and_parses_ultrafast() -> None:
    """Exercise the official SDK with synthetic HTTP bytes and no provider I/O."""
    captured: dict[str, object] = {}
    response = _response().model_dump(mode="json")
    response["service_tier"] = "ultrafast"

    def handle(request: httpx2.Request) -> httpx2.Response:
        captured.update(json.loads(request.content))
        return httpx2.Response(200, request=request, json=response)

    sdk = AsyncOpenAI(
        api_key="synthetic-test-key",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    )
    client = OpenAISDKResponsesClient(sdk, websocket_headers=None)
    parsed = await client.create_response(
        model="gpt-6-astra",
        input="synthetic",
        service_tier="ultrafast",
    )
    assert captured["service_tier"] == "ultrafast"
    assert isinstance(parsed, Response)
    assert parsed.service_tier == "ultrafast"
    await client.close()


async def test_pinned_sdk_websocket_serializes_and_parses_ultrafast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the SDK's real create resource and parser with a synthetic socket."""
    socket = AsyncMock()
    connection = AsyncResponsesConnection(socket, max_retries=0)

    class Manager:
        async def enter(self) -> AsyncResponsesConnection:
            return connection

    def connect(**kwargs: object) -> Manager:
        del kwargs
        return Manager()

    sdk = AsyncOpenAI(api_key="synthetic-test-key")
    monkeypatch.setattr(sdk.responses, "connect", connect)
    client = OpenAISDKResponsesClient(sdk, websocket_headers=None)
    wrapper = await client.connect_websocket()
    await wrapper.create_response(
        model="gpt-6-astra",
        input="synthetic",
        service_tier="ultrafast",
        store=False,
    )
    sent = json.loads(socket.send.call_args.args[0])
    assert sent["type"] == "response.create"
    assert sent["service_tier"] == "ultrafast"
    response = _response().model_dump(mode="json")
    response["service_tier"] = "ultrafast"
    parsed = connection.parse_event(
        json.dumps(
            {"type": "response.completed", "sequence_number": 1, "response": response}
        )
    )
    assert isinstance(parsed, ResponseCompletedEvent)
    assert parsed.response.service_tier == "ultrafast"
    await wrapper.close()
    await client.close()


@pytest.mark.parametrize("service_tier", ["priority", "ultrafast"])
async def test_adapter_preserves_omission_null_and_stop_extension(
    service_tier: str,
) -> None:
    """Dispatch sends SDK omission sentinels and preserves explicit null."""
    stream = _FakeStream([_completed_event()])
    client = _FakeClient(stream)
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model="gpt-5.1-codex",
        inference_profile=None,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={
            "instructions": None,
            "service_tier": service_tier,
            "stop": ["END"],
        },
    )

    received = [
        event
        async for event in adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=ModelStreamCallContext(
                call_kind="sampling",
                provider="openai",
                provider_integration_id=None,
                model=request.model,
                session_id="session-1",
                run_id="run-1",
                attempt_number=None,
                check_stop=None,
            ),
        )
    ]

    assert received == [_completed_event()]
    call = client.calls[0]
    assert call["instructions"] is None
    assert call["store"] is omit
    assert call["tools"] is omit
    assert call["previous_response_id"] is omit
    assert call["service_tier"] == service_tier
    assert call["extra_body"] == {"stop": ["END"]}
    assert stream.closed is True
    await adapter.close()
    assert client.closed is True


async def test_unclassified_sdk_error_is_safely_normalized() -> None:
    """Preserve safe provider diagnostics without raw SDK serialization."""
    original = OpenAIError("synthetic unclassified SDK failure")
    client = _SequencedFakeClient([original])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    with pytest.raises(UnclassifiedModelProviderError) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=_sampling_context(),
            )
        ]

    assert raised.value.provider_message == "synthetic unclassified SDK failure"
    assert raised.value.provider_error_type == "OpenAIError"
    assert raised.value.fingerprint
    await adapter.close()


async def test_adapter_logs_safe_typed_terminal_error_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Typed terminal events retain bounded diagnostics and Run correlation."""
    caplog.set_level(logging.WARNING)
    raw_message = "Rejected api_key=sk-abcdefghijk"
    stream = _FakeStream(
        [
            ResponseErrorEvent(
                code="future_error",
                message=raw_message,
                param="input[0].tools[1].function.arguments",
                sequence_number=42,
                type="error",
            )
        ]
    )
    client = _FakeClient(stream)
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    _ = [
        event
        async for event in adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(attempt_number=1),
        )
    ]

    record = next(
        record
        for record in caplog.records
        if record.message == "OpenAI Responses terminal provider error received"
    )
    fields = record.__dict__
    assert fields["openai_responses_transport"] == "http"
    assert fields["session_id"] == "session-1"
    assert fields["run_id"] == "run-1"
    assert fields["attempt_number"] == 1
    assert fields["provider_terminal_outcome"] == "error"
    assert fields["provider_terminal_event_type"] == "error"
    assert fields["provider_terminal_event_sequence_number"] == 42
    assert fields["provider_terminal_error_code"] == "future_error"
    assert (
        fields["provider_terminal_error_param"]
        == "input[0].tools[1].function.arguments"
    )
    assert fields["provider_terminal_error_message"] == "Rejected api_key=[REDACTED]"
    assert fields["provider_terminal_error_message_length"] == len(raw_message)
    assert "sk-abcdefghijk" not in caplog.text
    await adapter.close()


@pytest.mark.parametrize("scalar_body", [False, True])
async def test_adapter_maps_sdk_status_error_without_duplicate_adapter_log(
    caplog: pytest.LogCaptureFixture, scalar_body: bool
) -> None:
    """SDK status failures preserve their exception context for the error boundary."""
    caplog.set_level(logging.WARNING)
    request_handle = httpx2.Request("POST", "https://provider.example/responses")
    error = BadRequestError(
        "Error code: 400 - {'error': {'message': 'raw body'}}",
        response=httpx2.Response(
            400,
            headers={"x-request-id": "req_synthetic"},
            request=request_handle,
        ),
        body="Rejected api_key=sk-abcdefghijk"
        if scalar_body
        else {
            "error": {
                "code": "future_error",
                "message": "Rejected api_key=sk-abcdefghijk",
                "param": "input[0].tools[1]",
                "type": "future_error_type",
            }
        },
    )
    client = _SequencedFakeClient([error])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    with pytest.raises(ModelProviderFailure) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=_sampling_context(),
            )
        ]

    assert raised.value.category is ModelProviderFailureCategory.INVALID_REQUEST
    assert raised.value.status_code == 400
    assert raised.value.provider_code == (None if scalar_body else "future_error")
    assert raised.value.provider_error_type == (
        "BadRequestError" if scalar_body else "future_error_type"
    )
    assert raised.value.provider_error_param == (
        None if scalar_body else "input[0].tools[1]"
    )
    assert raised.value.provider_message == "Rejected api_key=[REDACTED]"
    assert raised.value.__cause__ is error
    assert "OpenAI Responses SDK request failed" not in caplog.text
    assert "sk-abcdefghijk" not in caplog.text
    await adapter.close()


@pytest.mark.parametrize("service_tier", ["priority", "ultrafast"])
async def test_websocket_reuses_one_connection_for_sequential_responses(
    service_tier: str,
) -> None:
    """Eligible sequential turns reuse one execution-owned WebSocket."""
    connection = _FakeWebSocketConnection(
        [_completed_event(_response(text="first")), _completed_event()]
    )
    client = _TransportFakeClient(
        connection_result=connection,
        http_results=[],
    )
    state = InMemoryModelTransportState(websocket_enabled=True)
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=_transport_key(),
        websocket_endpoint_eligible=True,
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model="gpt-5.1-codex",
        inference_profile=None,
    )
    first = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "first"}],
        tools=[],
        options={"service_tier": service_tier, "store": False},
    )
    second = first.model_copy(update={"input": [{"role": "user", "content": "second"}]})

    first_events = [
        event
        async for event in adapter.stream(
            first,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]
    second_events = [
        event
        async for event in adapter.stream(
            second,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]

    assert len(first_events) == 1
    assert len(second_events) == 1
    assert connection.calls[0]["service_tier"] == service_tier
    assert connection.calls[1]["service_tier"] == service_tier
    assert client.connect_count == 1
    assert client.http_calls == []
    assert len(connection.calls) == 2
    assert connection.calls[0]["input"] == first.input
    assert connection.calls[1]["input"] == second.input
    assert connection.calls[0]["store"] is False
    assert connection.calls[0]["previous_response_id"] is omit
    assert "extra_headers" not in connection.calls[0]
    assert connection.closed is False

    await adapter.close()

    assert connection.closed is True
    assert client.closed is True


async def test_websocket_reuse_preserves_strict_openai_continuation() -> None:
    """A healthy socket may use the existing exact continuation planner."""
    first_response = _response(text="first")
    connection = _FakeWebSocketConnection(
        [_completed_event(first_response), _completed_event()]
    )
    client = _TransportFakeClient(connection_result=connection, http_results=[])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=ResponsesContinuationPlanner(),
        transport_state=InMemoryModelTransportState(websocket_enabled=True),
        transport_key=_transport_key(),
        websocket_endpoint_eligible=True,
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model="gpt-5.1-codex",
        inference_profile=None,
    )
    first = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "first"}],
        tools=[],
        options={},
    )
    output_item = first_response.output[0].model_dump(
        mode="json",
        exclude_unset=True,
        warnings=False,
    )
    second = first.model_copy(
        update={
            "input": [
                *first.input,
                output_item,
                {"role": "user", "content": "second"},
            ]
        }
    )

    _ = [
        event
        async for event in adapter.stream(
            first,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]
    _ = [
        event
        async for event in adapter.stream(
            second,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]

    assert client.connect_count == 1
    assert connection.calls[1]["previous_response_id"] == first_response.id
    assert connection.calls[1]["input"] == [{"role": "user", "content": "second"}]
    await adapter.close()


@pytest.mark.parametrize(
    ("websocket_enabled", "endpoint_eligible", "options"),
    [
        (False, True, {}),
        (True, False, {}),
        (True, True, {"stop": ["END"]}),
        (True, True, {"extra_headers": {"X-Request": "value"}}),
    ],
    ids=["deployment-disabled", "custom-endpoint", "stop", "request-headers"],
)
async def test_http_only_conditions_preserve_existing_streaming_path(
    websocket_enabled: bool,
    endpoint_eligible: bool,
    options: OpenAIResponsesOptions,
) -> None:
    """Deployment, endpoint, and request restrictions select HTTP."""
    http_stream = _FakeStream([_completed_event()])
    client = _TransportFakeClient(
        connection_result=AssertionError("WebSocket was not expected"),
        http_results=[http_stream],
    )
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=InMemoryModelTransportState(
            websocket_enabled=websocket_enabled
        ),
        transport_key=_transport_key(),
        websocket_endpoint_eligible=endpoint_eligible,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options=options,
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    events = [
        event
        async for event in adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]

    assert len(events) == 1
    assert client.connect_count == 0
    assert len(client.http_calls) == 1
    assert http_stream.closed is True
    await adapter.close()


@pytest.mark.parametrize("failure_stage", ["connect", "send", "decode"])
async def test_websocket_transport_failure_stages_activate_http_fallback(
    failure_stage: str,
) -> None:
    """Connect, send, and decode failures consume the WebSocket attempt."""
    connection: _FakeWebSocketConnection | None
    if failure_stage == "connect":
        connection = None
        connection_result: OpenAIResponsesWebSocketConnection | Exception = (
            InvalidStatus(
                WebSocketHTTPResponse(
                    status_code=404,
                    reason_phrase="Not Found",
                    headers=Headers(),
                )
            )
        )
    elif failure_stage == "send":
        connection = _FakeWebSocketConnection(
            [],
            create_error=OSError("synthetic-send-failure"),
        )
        connection_result = connection
    else:
        connection = _FakeWebSocketConnection(
            [json.JSONDecodeError("synthetic-decode-failure", "", 0)]
        )
        connection_result = connection

    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    client = _TransportFakeClient(
        connection_result=connection_result,
        http_results=[],
    )
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    with pytest.raises(
        ModelProviderFailure,
        match="^Model provider error: The model WebSocket transport failed\\.$",
    ) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=_sampling_context(),
            )
        ]

    assert raised.value.category is ModelProviderFailureCategory.TRANSPORT
    assert raised.value.provider_code == f"websocket_{failure_stage}"
    assert raised.value.status_code == (404 if failure_stage == "connect" else None)
    assert state.websocket_allowed(key) is False
    if connection is not None:
        assert connection.closed is True
    await adapter.close()


async def test_websocket_transport_failure_marks_sticky_http_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A classified socket failure consumes the attempt and sticks to HTTP."""
    caplog.set_level(logging.INFO)
    forbidden_detail = "synthetic-provider-payload-must-not-log"
    connection = _FakeWebSocketConnection([OSError(forbidden_detail)])
    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    websocket_client = _TransportFakeClient(
        connection_result=connection,
        http_results=[],
    )
    adapter = OpenAIResponsesModelAdapter(
        client=websocket_client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    with pytest.raises(
        ModelProviderFailure,
        match="^Model provider error: The model WebSocket transport failed\\.$",
    ) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=_sampling_context(),
            )
        ]

    assert raised.value.category is ModelProviderFailureCategory.TRANSPORT
    assert raised.value.provider_code == "websocket_receive"
    assert state.websocket_allowed(key) is False
    assert connection.closed is True
    assert forbidden_detail not in caplog.text
    await adapter.close()

    http_stream = _FakeStream([_completed_event()])
    fallback_client = _TransportFakeClient(
        connection_result=AssertionError("sticky state must select HTTP"),
        http_results=[http_stream],
    )
    fallback_adapter = OpenAIResponsesModelAdapter(
        client=fallback_client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )

    events = [
        event
        async for event in fallback_adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]

    assert len(events) == 1
    assert fallback_client.connect_count == 0
    assert len(fallback_client.http_calls) == 1
    await fallback_adapter.close()


async def test_empty_websocket_terminal_error_marks_sticky_http_fallback() -> None:
    """Retry an unstructured WebSocket terminal error through HTTP."""
    terminal_error = ResponseErrorEvent.model_construct(
        code=None,
        message=None,
        param=None,
        sequence_number=None,
        type="error",
    )
    connection = _FakeWebSocketConnection([terminal_error])
    http_stream = _FakeStream([_completed_event()])
    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    client = _TransportFakeClient(
        connection_result=connection,
        http_results=[http_stream],
    )
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.6-luna",
        input=[{"role": "user", "content": "send the generated image"}],
        tools=[],
        options={"store": False},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="chatgpt_oauth",
        model=request.model,
        inference_profile=None,
    )
    call_context = ModelStreamCallContext(
        call_kind="sampling",
        provider="chatgpt_oauth",
        provider_integration_id="integration-1",
        model=request.model,
        session_id="session-1",
        run_id="run-1",
        attempt_number=1,
        check_stop=None,
    )

    with pytest.raises(
        ModelProviderFailure,
        match="^Model provider error: The model WebSocket transport failed\\.$",
    ) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=call_context,
            )
        ]

    assert raised.value.category is ModelProviderFailureCategory.TRANSPORT
    assert raised.value.provider_code == "websocket_terminal"
    assert state.websocket_allowed(key) is False
    assert connection.closed is True

    events = [
        event
        async for event in adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=call_context,
        )
    ]

    assert len(events) == 1
    assert client.connect_count == 1
    assert len(client.http_calls) == 1
    assert http_stream.closed is True
    await adapter.close()


async def test_structured_websocket_terminal_error_keeps_websocket_enabled() -> None:
    """Keep provider-authored terminal diagnostics on the provider error path."""
    terminal_error = ResponseErrorEvent(
        code="future_error",
        message="The provider rejected the request.",
        param=None,
        sequence_number=1,
        type="error",
    )
    connection = _FakeWebSocketConnection([terminal_error])
    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    client = _TransportFakeClient(
        connection_result=connection,
        http_results=[],
    )
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.6-luna",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={"store": False},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="chatgpt_oauth",
        model=request.model,
        inference_profile=None,
    )

    events = [
        event
        async for event in adapter.stream(
            request,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=_sampling_context(),
        )
    ]

    assert events == [terminal_error]
    assert state.websocket_allowed(key) is True
    assert client.http_calls == []
    await adapter.close()


async def test_abandoned_websocket_response_invalidates_without_sticky_fallback() -> (
    None
):
    """Caller abandonment closes unread events without disabling WebSocket."""
    delta = ResponseTextDeltaEvent(
        content_index=0,
        delta="partial",
        item_id="msg_synthetic",
        logprobs=[],
        output_index=0,
        sequence_number=1,
        type="response.output_text.delta",
    )
    connection = _FakeWebSocketConnection([delta])
    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    client = _TransportFakeClient(connection_result=connection, http_results=[])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )
    stream = adapter.stream(
        request,
        watchdog=watchdog,
        timeout_policy=policy,
        call_context=_sampling_context(),
    )

    received = await anext(stream)
    await close_stream_response(stream)

    assert received is delta
    assert connection.closed is True
    assert state.websocket_allowed(key) is True
    await adapter.close()


async def test_websocket_watchdog_timeout_invalidates_without_http_fallback() -> None:
    """Application timeout closes the active socket without proving incompatibility."""
    connection = _BlockingWebSocketConnection()
    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    client = _TransportFakeClient(connection_result=connection, http_results=[])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    timeout_policy = ModelStreamTimeoutPolicy(
        connect_timeout_seconds=1,
        parsed_event_idle_timeout_seconds=0.05,
        absolute_attempt_timeout_seconds=1,
    )
    watchdog = make_test_model_stream_watchdog(policy=timeout_policy)

    with pytest.raises(ModelStreamTimeoutError) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=timeout_policy,
                call_context=_sampling_context(),
            )
        ]

    assert raised.value.timeout_kind == "parsed_event_idle"
    assert connection.receive_started.is_set()
    assert connection.closed is True
    assert state.websocket_allowed(key) is True
    await adapter.close()


async def test_authentication_handshake_failure_does_not_activate_http_fallback() -> (
    None
):
    """Authentication status remains a provider failure instead of fallback proof."""
    handshake_error = InvalidStatus(
        WebSocketHTTPResponse(
            status_code=401,
            reason_phrase="Unauthorized",
            headers=Headers(),
        )
    )
    state = InMemoryModelTransportState(websocket_enabled=True)
    key = _transport_key()
    client = _TransportFakeClient(
        connection_result=handshake_error,
        http_results=[],
    )
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=state,
        transport_key=key,
        websocket_endpoint_eligible=True,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )

    with pytest.raises(
        ModelProviderFailure,
        match="^Model provider error: Model authentication failed\\.$",
    ) as raised:
        _ = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=_sampling_context(),
            )
        ]

    assert raised.value.category is ModelProviderFailureCategory.AUTHENTICATION
    assert raised.value.failure_code == "model_provider_authentication"
    assert raised.value.provider_code == "websocket_connect"
    assert raised.value.status_code == 401
    assert raised.value.integration == "integration-1"
    assert state.websocket_allowed(key) is True
    await adapter.close()


async def test_official_sdk_wire_request_preserves_presence_and_stop() -> None:
    """Public SDK serialization omits absent fields and merges the stop extension."""
    captured_body: dict[str, object] = {}

    async def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads((await request.aread()).decode())
        assert isinstance(body, dict)
        captured_body.update(body)
        event = _completed_event().model_dump_json(exclude_unset=True)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {event}\n\ndata: [DONE]\n\n",
            request=request,
        )

    sdk_client = AsyncOpenAI(
        api_key="synthetic-test-key",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    adapter = OpenAIResponsesModelAdapter(
        client=OpenAISDKResponsesClient(sdk_client, websocket_headers=None),
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "synthetic input"}],
        tools=[],
        options={"instructions": None, "stop": ["END"]},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=request.model,
        inference_profile=None,
    )
    try:
        events = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=ModelStreamCallContext(
                    call_kind="sampling",
                    provider="openai",
                    provider_integration_id=None,
                    model=request.model,
                    session_id="session-1",
                    run_id="run-1",
                    attempt_number=None,
                    check_stop=None,
                ),
            )
        ]
    finally:
        await adapter.close()

    assert len(events) == 1
    assert isinstance(events[0], ResponseCompletedEvent)
    assert captured_body["instructions"] is None
    assert captured_body["stop"] == ["END"]
    assert "store" not in captured_body
    assert "tools" not in captured_body
    assert "previous_response_id" not in captured_body


@pytest.mark.parametrize("model", ["gpt-5.5", "gpt-6-astra", "account-visible"])
async def test_projected_chatgpt_search_reaches_official_sdk_wire(model: str) -> None:
    """A final saved account catalog permits search without source-price facts."""
    candidate = _candidate_from_chatgpt_model(
        _ChatGPTModelPayload.model_validate(
            {"slug": model, "visibility": "list", "supported_in_api": True}
        ),
        fetched_at=datetime.datetime(2026, 10, 3, tzinfo=datetime.UTC),
    )
    assert candidate is not None
    candidate = NormalizedModelCandidate.model_validate_json(
        candidate.model_dump_json()
    )
    [entry] = project_integration_replacement_entries(
        integration_id="integration-chatgpt",
        provider=LLMProvider.CHATGPT_OAUTH,
        candidates=[candidate],
        source=None,
        provider_listing_source="chatgpt:codex_models",
    )
    capabilities = ModelCapabilities.model_validate_json(
        json.dumps(entry.normalized_capabilities)
    )
    saved = capabilities.model_dump_json()
    assert builtin_tool_configurable(capabilities, tool="web_search")
    request = OpenAIResponsesLowerer(
        top_k=None,
        provider="chatgpt_oauth",
        provider_id=LLMProvider.CHATGPT_OAUTH,
        model=model,
        supported_execution_options=[],
        enabled_execution_options=[],
        model_capabilities=capabilities,
        hosted_tools=[BuiltinToolSpec(name="web_search", config={})],
    ).lower(
        [],
        native_replay_context=None,
        model=model,
        system_prompt="Synthetic web-search regression",
    )
    bodies: list[dict[str, JsonValue]] = []
    decoder = TypeAdapter(dict[str, JsonValue])

    def respond(wire: httpx2.Request) -> httpx2.Response:
        bodies.append(decoder.validate_json(wire.content))
        event = _completed_event().model_dump_json(exclude_unset=True)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {event}\n\ndata: [DONE]\n\n",
            request=wire,
        )

    sdk = AsyncOpenAI(
        api_key="synthetic-test-key",
        base_url="https://provider.example/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    adapter = OpenAIResponsesModelAdapter(
        client=OpenAISDKResponsesClient(sdk, websocket_headers=None),
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    watchdog = make_test_model_stream_watchdog()
    try:
        events = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=watchdog.resolve_policy(
                    provider="chatgpt_oauth", model=model, inference_profile=None
                ),
                call_context=ModelStreamCallContext(
                    call_kind="sampling",
                    provider="chatgpt_oauth",
                    provider_integration_id="integration-chatgpt",
                    model=model,
                    session_id="session-1",
                    run_id="run-1",
                    attempt_number=None,
                    check_stop=None,
                ),
            )
        ]
    finally:
        await adapter.close()
    assert len(events) == 1
    assert len(bodies) == 1
    assert bodies[0]["model"] == model
    assert bodies[0]["tools"] == [{"type": "web_search"}]
    assert capabilities.model_dump_json() == saved


@pytest.mark.parametrize(
    ("provider", "effort"),
    [
        (LLMProvider.OPENAI, ModelReasoningEffort.XHIGH),
        (LLMProvider.OPENAI, ModelReasoningEffort.MAX),
        (LLMProvider.CHATGPT_OAUTH, ModelReasoningEffort.MAX),
    ],
)
async def test_official_sdk_preserves_final_declared_effort_wire(
    provider: LLMProvider,
    effort: ModelReasoningEffort,
) -> None:
    """The selected canonical scalar survives the complete official SDK boundary."""
    captured_body: dict[str, object] = {}

    async def respond(wire_request: httpx2.Request) -> httpx2.Response:
        body = json.loads((await wire_request.aread()).decode())
        assert isinstance(body, dict)
        captured_body.update(body)
        event = _completed_event().model_dump_json(exclude_unset=True)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {event}\n\ndata: [DONE]\n\n",
            request=wire_request,
        )

    capabilities = project_capabilities(
        provider=provider,
        exact_model="exact-supported-model",
        source_model=None,
        model_developer=None,
        evidence=ProviderCapabilityEvidence(
            reasoning=CatalogFact(state="value", value=True),
            reasoning_efforts=CatalogFact(state="value", value=(effort,)),
            reasoning_summaries=CatalogFact(state="value", value=False),
        ),
    )
    request = OpenAIResponsesLowerer(
        top_k=None,
        provider=provider,
        model="exact-supported-model",
        credential_kwargs={},
        tools=None,
        model_capabilities=capabilities,
        supported_execution_options=[],
        enabled_execution_options=[],
        reasoning_effort=effort.value,
    ).lower([_event()], native_replay_context=None, model="exact-supported-model")
    sdk_client = AsyncOpenAI(
        api_key="synthetic-test-key",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    adapter = OpenAIResponsesModelAdapter(
        client=OpenAISDKResponsesClient(sdk_client, websocket_headers=None),
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    watchdog = make_test_model_stream_watchdog()
    try:
        events = [
            event
            async for event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=watchdog.resolve_policy(
                    provider="openai", model=request.model, inference_profile=None
                ),
                call_context=_sampling_context(),
            )
        ]
    finally:
        await adapter.close()
    assert len(events) == 1
    assert captured_body["reasoning"] == {"effort": effort.value}


def test_recent_image_view_excludes_orphaned_tool_output() -> None:
    user_image = FileOutputPart(
        model_file_id="visible", media_type="image/jpeg", kind="image"
    )
    user_event = _event().model_copy(
        update={
            "payload": UserMessagePayload(sender_user_id=None, content=[user_image])
        }
    )
    orphan = _event().model_copy(
        update={
            "kind": EventKind.CLIENT_TOOL_RESULT,
            "payload": ClientToolResultPayload(
                call_id="orphan",
                name="read_image",
                status="completed",
                wire_dialect="json_function",
                output=[user_image.model_copy(update={"model_file_id": "pruned"})],
            ),
        }
    )
    capture = RecentImageCapture(_StaticModelFileResolver(), [user_event, orphan])
    lowerer = OpenAIResponsesLowerer(
        provider="openai",
        provider_id=LLMProvider.OPENAI,
        model="gpt-5.1",
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        model_capabilities=ModelCapabilities.model_validate(
            {"modalities": {"input": ["text", "image"]}}
        ),
        model_file_resolver=capture,
    )
    prepared = lowerer.lower(
        [user_event, orphan],
        model="gpt-5.1",
        native_replay_context=None,
        observe_event_input=capture.finish_event,
    )
    assert all(item.get("call_id") != "orphan" for item in prepared.input)
    assert [reference.model_file_id for reference in capture.seal()] == ["visible"]


async def test_official_sdk_wire_request_sanitizes_unstored_generated_image() -> None:
    """Send only the ChatGPT stateless generated-image input contract."""
    captured_body: dict[str, object] = {}

    async def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads((await request.aread()).decode())
        assert isinstance(body, dict)
        captured_body.update(body)
        event = _completed_event().model_dump_json(exclude_unset=True)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {event}\n\ndata: [DONE]\n\n",
            request=request,
        )

    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="chatgpt_oauth",
        model="gpt-5.1",
        provider_id=LLMProvider.CHATGPT_OAUTH,
        credential_kwargs={},
        model_file_resolver=_StaticModelFileResolver(),
    )
    artifact = NativeArtifact(
        compat_key=build_native_compat_key(
            adapter="openai",
            native_format="responses",
            provider="chatgpt_oauth",
            model="gpt-5.1",
            schema_version=native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            ),
        ),
        adapter="openai",
        native_format="responses",
        provider="chatgpt_oauth",
        model="gpt-5.1",
        schema_version=native_replay_schema_version(
            "You are a helpful assistant.", native_replay_context=None
        ),
        item={
            "type": "image_generation_call",
            "id": "image-call-1",
            "status": "completed",
            "action": "generate",
            "revised_prompt": "output-only prompt",
            "provider_extension": "output-only value",
        },
    )
    event = Event(
        id="4" * 32,
        session_id="session-1",
        kind=EventKind.PROVIDER_TOOL_CALL,
        payload=ProviderToolCallPayload(
            call_id="image-call-1",
            name="image_generation",
            status="completed",
            semantic=ProviderToolSemanticContent(
                input=None,
                output=[
                    FileOutputPart(
                        model_file_id="model-file-1",
                        media_type="image/jpeg",
                        name="generated.jpg",
                        size=123,
                        kind="image",
                    )
                ],
                references=[],
            ),
            native_artifact=artifact,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    request = lowerer.lower([event], native_replay_context=None, model="gpt-5.1")
    sdk_client = AsyncOpenAI(
        api_key="synthetic-test-key",
        base_url="https://provider.example/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    adapter = OpenAIResponsesModelAdapter(
        client=OpenAISDKResponsesClient(sdk_client, websocket_headers=None),
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="chatgpt_oauth",
        model=request.model,
        inference_profile=None,
    )
    try:
        _ = [
            response_event
            async for response_event in adapter.stream(
                request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=ModelStreamCallContext(
                    call_kind="sampling",
                    provider="chatgpt_oauth",
                    provider_integration_id="integration-chatgpt",
                    model=request.model,
                    session_id="session-1",
                    run_id="run-1",
                    attempt_number=None,
                    check_stop=None,
                ),
            )
        ]
    finally:
        await adapter.close()

    assert captured_body["store"] is False
    assert captured_body["input"] == [
        {
            "type": "image_generation_call",
            "status": "completed",
            "result": "cmVoeWRyYXRlZA==",
        }
    ]


def test_typed_normalizer_admits_completed_custom_tool_call() -> None:
    """Keep custom input private until a completed matching item is received."""
    custom_call = ResponseCustomToolCall(
        call_id="call-custom",
        id="item-custom",
        input="opaque-custom-input",
        name="apply_patch",
        type="custom_tool_call",
    )
    output = (
        OpenAIResponsesOutputNormalizer(
            pricing=None,
            provider="openai",
            model="gpt-5.1-codex",
            operation="sampling",
            integration=None,
            requested_service_tier=None,
        )
        .for_native_replay(
            native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            )
        )
        .start("session-1")
    )

    added = output.process_event(
        ResponseOutputItemAddedEvent(
            item=custom_call,
            output_index=0,
            sequence_number=1,
            type="response.output_item.added",
        )
    )
    delta = output.process_event(
        ResponseCustomToolCallInputDeltaEvent(
            delta="opaque-custom-input",
            item_id="item-custom",
            output_index=0,
            sequence_number=2,
            type="response.custom_tool_call_input.delta",
        )
    )
    input_done = output.process_event(
        ResponseCustomToolCallInputDoneEvent(
            input="opaque-custom-input",
            item_id="item-custom",
            output_index=0,
            sequence_number=3,
            type="response.custom_tool_call_input.done",
        )
    )
    item_done = output.process_event(
        ResponseOutputItemDoneEvent(
            item=custom_call,
            output_index=0,
            sequence_number=4,
            type="response.output_item.done",
        )
    )
    output.process_event(
        _completed_event(_response().model_copy(update={"output": [custom_call]}))
    )

    assert added.projections == []
    assert delta.projections == []
    assert input_done.projections == []
    assert item_done.projections == []
    completed = output.complete()
    assert completed.needs_follow_up is True
    assert len(completed.events) == 1
    payload = completed.events[0].payload
    assert isinstance(payload, ClientToolCallPayload)
    assert payload.call_id == "call-custom"
    assert payload.name == "apply_patch"
    assert payload.arguments == "opaque-custom-input"
    assert payload.wire_dialect == "plaintext_custom"

    result = Event(
        id="3" * 32,
        session_id="session-1",
        kind=EventKind.CLIENT_TOOL_RESULT,
        payload=ClientToolResultPayload(
            call_id="call-custom",
            name="apply_patch",
            wire_dialect="plaintext_custom",
            status="completed",
            output="completed",
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    request = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1-codex",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
        historical_plaintext_custom_supported=True,
    ).lower(
        [*completed.events, result], native_replay_context=None, model="gpt-5.1-codex"
    )

    assert request.input == [
        {
            "type": "custom_tool_call",
            "call_id": "call-custom",
            "id": "item-custom",
            "input": "opaque-custom-input",
            "name": "apply_patch",
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "call-custom",
            "output": "completed",
        },
    ]


def test_typed_normalizer_maps_end_turn_false_to_follow_up() -> None:
    """Preserve the OpenAI dialect continuation hint in normalized output."""
    response = _response().model_copy(update={"end_turn": False, "output": []})
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")

    output.process_event(_completed_event(response))
    completed = output.complete()

    assert completed.needs_follow_up is True
    assert completed.events == []


def test_typed_normalizer_allows_end_turn_true_with_function_call() -> None:
    """Keep a final client tool call while suppressing model follow-up."""
    function_call = ResponseFunctionToolCall(
        arguments='{"mode":"finish"}',
        call_id="call-final",
        name="channel_action",
        status="completed",
        type="function_call",
    )
    response = _response().model_copy(
        update={"end_turn": True, "output": [function_call]}
    )
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")

    output.process_event(_completed_event(response))
    completed = output.complete()

    assert completed.needs_follow_up is False
    assert [event.kind for event in completed.events] == [EventKind.CLIENT_TOOL_CALL]


def test_typed_normalizer_rejects_inconsistent_custom_tool_input() -> None:
    """Do not admit a custom call whose streamed and completed input disagree."""
    custom_call = ResponseCustomToolCall(
        call_id="call-custom",
        id="item-custom",
        input="final-input",
        name="apply_patch",
        type="custom_tool_call",
    )
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    output.process_event(
        ResponseCustomToolCallInputDoneEvent(
            input="different-input",
            item_id="item-custom",
            output_index=0,
            sequence_number=1,
            type="response.custom_tool_call_input.done",
        )
    )
    output.process_event(
        ResponseOutputItemDoneEvent(
            item=custom_call,
            output_index=0,
            sequence_number=2,
            type="response.output_item.done",
        )
    )
    output.process_event(
        _completed_event(_response().model_copy(update={"output": [custom_call]}))
    )

    assert output.complete().events == []


def test_typed_normalizer_preserves_reasoning_stream_identity() -> None:
    """Carry reasoning item and summary-part identity into live projection."""
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")

    projected = output.process_event(
        ResponseReasoningSummaryTextDeltaEvent(
            delta="thinking",
            item_id="rs_1",
            output_index=2,
            sequence_number=1,
            summary_index=1,
            type="response.reasoning_summary_text.delta",
        )
    )

    assert projected.projections == [
        ReasoningDeltaProjection(
            delta="thinking",
            item_id="rs_1",
            output_index=2,
            summary_index=1,
        )
    ]


def test_typed_completed_message_does_not_replay_output_index() -> None:
    """Keep reasoning handoff metadata out of non-reasoning replay items."""
    message = ResponseOutputMessage(
        id="msg_1",
        content=[
            ResponseOutputText(
                annotations=[],
                text="done",
                type="output_text",
            )
        ],
        role="assistant",
        status="completed",
        type="message",
    )
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    output.process_event(
        ResponseOutputItemDoneEvent(
            item=message,
            output_index=4,
            sequence_number=1,
            type="response.output_item.done",
        )
    )
    output.process_event(
        _completed_event(_response().model_copy(update={"output": []}))
    )

    completed = output.complete()

    assert len(completed.events) == 1
    payload = completed.events[0].payload
    assert isinstance(payload, AssistantMessagePayload)
    assert "output_index" not in payload.native_artifact.item
    request = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1-codex",
        provider_id=LLMProvider.OPENAI,
        credential_kwargs={},
    ).lower(completed.events, native_replay_context=None, model="gpt-5.1-codex")
    assert "output_index" not in request.input[0]


def test_typed_normalizer_requires_exact_completed_wire_type() -> None:
    """An incidental completed class cannot promote an unknown discriminator."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    output = normalizer.start("session-1")
    mismatched = ResponseCompletedEvent.model_construct(
        response=_response(),
        sequence_number=1,
        type="response.error",
    )

    output.process_event(mismatched)

    with pytest.raises(
        ModelProviderFailure,
        match="ended before completion",
    ) as raised:
        output.complete()

    assert raised.value.category is ModelProviderFailureCategory.TRANSPORT
    assert raised.value.provider_code == "stream_ended_before_completion"


def test_typed_normalizer_builds_openai_artifact_usage_and_cost() -> None:
    """Typed completion produces canonical output with SDK usage provenance."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    output = normalizer.start("session-1")
    output.process_event(
        ResponseTextDeltaEvent(
            content_index=0,
            delta="done",
            item_id="msg_synthetic",
            logprobs=[],
            output_index=0,
            sequence_number=1,
            type="response.output_text.delta",
        )
    )
    response = _response()
    assert response.usage is not None
    receipt = response.usage.model_dump(mode="json")
    receipt["attribution"] = {
        "items": {"private-item": {"input_tokens": 10, "cached_tokens": 2}}
    }
    provider_usage = ResponseUsage.model_validate(receipt)
    assert (
        provider_usage.model_dump(mode="json")["attribution"] == receipt["attribution"]
    )
    output.process_event(
        _completed_event(response.model_copy(update={"usage": provider_usage}))
    )

    completed = output.complete()

    assert len(completed.events) == 1
    payload = completed.events[0].payload
    assert isinstance(payload, AssistantMessagePayload)
    assert payload.content == "done"
    assert payload.native_artifact is not None
    assert payload.native_artifact.adapter == "openai"
    assert payload.native_artifact.compat_key.startswith("openai:responses:openai:")
    assert completed.usage is not None
    assert completed.usage.prompt_tokens == 10
    assert completed.usage.completion_tokens == 5
    assert completed.usage.cached_tokens == 2
    assert completed.usage.cache_creation_tokens == 3
    assert completed.usage.reasoning_tokens == 1
    assert completed.usage.cost_usd == pytest.approx(1.97)
    assert "raw" not in completed.usage.model_dump()
    assert "raw_hidden_params" not in completed.usage.model_dump()
    assert "attribution" not in completed.usage.model_dump_json()
    assert completed.usage.cost_provenance is not None
    assert completed.usage.cost_provenance.method == "estimated"
    assert completed.usage.cost_provenance.source_key == "litellm_catalog"


def test_typed_normalizer_omits_cost_without_priority_pricing() -> None:
    """Do not present standard-rate pricing for a premium response."""
    output = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    output.process_event(
        _completed_event(_response().model_copy(update={"service_tier": "priority"}))
    )

    completed = output.complete()

    assert completed.usage is not None
    assert completed.usage.cost_usd is None


def test_typed_normalizer_freezes_the_dispatch_price_view() -> None:
    """A later operation cannot mutate an already-started stream's prices."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    first = normalizer.start("session-1")
    normalizer.pricing = None
    second = normalizer.start("session-2")
    first.process_event(_completed_event())
    second.process_event(_completed_event())

    first_usage = first.complete().usage
    second_usage = second.complete().usage
    assert first_usage is not None
    assert second_usage is not None
    assert first_usage.cost_usd == pytest.approx(1.97)
    assert first_usage.cost_provenance is not None
    assert first_usage.cost_provenance.source_key == "litellm_catalog"
    assert second_usage.cost_usd is None


def test_missing_native_tier_uses_frozen_priority_request_or_unknown() -> None:
    """Missing priority rates cannot silently use standard after config changes."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    normalizer.service_tier = "priority"
    first = normalizer.start("session-1")
    normalizer.service_tier = None
    second = normalizer.start("session-2")
    first.process_event(_completed_event())
    second.process_event(_completed_event())

    first_usage = first.complete().usage
    second_usage = second.complete().usage
    assert first_usage is not None
    assert second_usage is not None
    assert first_usage.cost_usd is None
    assert second_usage.cost_usd == pytest.approx(1.97)


def test_typed_normalizer_projects_provider_tool_lifecycle() -> None:
    """Translate SDK-specific hosted-tool stages to canonical snapshots."""
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")

    running = output.process_event(
        ResponseWebSearchCallInProgressEvent(
            item_id="search-1",
            output_index=0,
            sequence_number=1,
            type="response.web_search_call.in_progress",
        )
    )
    completed = output.process_event(
        ResponseWebSearchCallCompletedEvent(
            item_id="search-1",
            output_index=0,
            sequence_number=2,
            type="response.web_search_call.completed",
        )
    )
    regressive = output.process_event(
        ResponseWebSearchCallInProgressEvent(
            item_id="search-1",
            output_index=0,
            sequence_number=3,
            type="response.web_search_call.in_progress",
        )
    )

    assert running.projections == [
        ProviderToolActivityProjection(
            call_id="search-1",
            name="web_search",
            status="running",
            arguments=None,
        )
    ]
    assert completed.projections == [
        ProviderToolActivityProjection(
            call_id="search-1",
            name="web_search",
            status="completed",
            arguments=None,
        )
    ]
    assert regressive.projections == []


def test_typed_normalizer_extracts_transient_generated_image() -> None:
    """Keep official SDK image bytes transient until Engine materialization."""
    completed = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).normalize_completed_output(
        "session-1",
        {
            "output": [
                {
                    "type": "image_generation_call",
                    "id": "image-call-1",
                    "status": "generating",
                    "result": _PNG_BASE64,
                }
            ]
        },
        [],
    )

    assert len(completed.events) == 1
    payload = completed.events[0].payload
    assert isinstance(payload, ProviderToolCallPayload)
    assert payload.status == "completed"
    assert payload.output == []
    assert "result" not in payload.native_artifact.item
    assert payload.native_artifact.item["status"] == "generating"
    assert len(completed.pending_provider_files) == 1
    pending = completed.pending_provider_files[0]
    assert pending.call_id == "image-call-1"
    assert pending.body.startswith(b"\x89PNG")
    assert "body" not in completed.model_dump(mode="json")


def test_typed_normalizer_skips_failed_image_before_success() -> None:
    """Preserve a failed image call without rejecting a later successful image."""
    completed = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.6-luna",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).normalize_completed_output(
        "session-1",
        {
            "output": [
                {
                    "type": "image_generation_call",
                    "id": "image-call-failed",
                    "status": "failed",
                },
                {
                    "type": "image_generation_call",
                    "id": "image-call-success",
                    "status": "completed",
                    "result": _PNG_BASE64,
                },
                {
                    "type": "reasoning",
                    "id": "reasoning-1",
                    "summary": [{"text": "Continue after the generated image."}],
                },
            ]
        },
        [],
    )

    assert len(completed.events) == 3
    failed = completed.events[0].payload
    assert isinstance(failed, ProviderToolCallPayload)
    assert failed.status == "failed"
    assert failed.output == []
    assert failed.native_artifact.item == {
        "type": "image_generation_call",
        "id": "image-call-failed",
        "status": "failed",
    }
    succeeded = completed.events[1].payload
    assert isinstance(succeeded, ProviderToolCallPayload)
    assert succeeded.status == "completed"
    assert succeeded.output == []
    assert len(completed.pending_provider_files) == 1
    pending = completed.pending_provider_files[0]
    assert pending.call_id == "image-call-success"
    assert pending.body.startswith(b"\x89PNG")


def test_typed_stream_extracts_transient_generated_image() -> None:
    """Preserve typed SDK image bytes until transient file extraction."""
    image = ImageGenerationCall(
        id="image-call-1",
        result=_PNG_BASE64,
        status="completed",
        type="image_generation_call",
    )
    response = _response().model_copy(update={"output": [image]})
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")

    output.process_event(
        ResponseOutputItemDoneEvent(
            item=image,
            output_index=0,
            sequence_number=1,
            type="response.output_item.done",
        )
    )
    output.process_event(_completed_event(response))

    completed = output.complete()

    assert len(completed.events) == 1
    payload = completed.events[0].payload
    assert isinstance(payload, ProviderToolCallPayload)
    assert "result" not in payload.native_artifact.item
    assert len(completed.pending_provider_files) == 1
    pending = completed.pending_provider_files[0]
    assert pending.call_id == "image-call-1"
    assert pending.body.startswith(b"\x89PNG")
    serialized = completed.model_dump(mode="json")
    assert "body" not in serialized
    assert _PNG_BASE64 not in str(serialized)


def test_typed_normalizer_projects_generic_provider_tool_output_items() -> None:
    """Treat generic output-item completion as a hosted-tool terminal state."""
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    action = ActionSearch(
        type="search",
        query="provider-neutral activity",
        queries=None,
        sources=None,
    )

    running = output.process_event(
        ResponseOutputItemAddedEvent(
            item=ResponseFunctionWebSearch(
                id="search-1",
                action=action,
                status="in_progress",
                type="web_search_call",
            ),
            output_index=0,
            sequence_number=1,
            type="response.output_item.added",
        )
    )
    completed = output.process_event(
        ResponseOutputItemDoneEvent(
            item=ResponseFunctionWebSearch(
                id="search-1",
                action=action,
                status="in_progress",
                type="web_search_call",
            ),
            output_index=0,
            sequence_number=2,
            type="response.output_item.done",
        )
    )
    incomplete = output.process_event(
        ResponseOutputItemDoneEvent(
            item=ResponseFileSearchToolCall(
                id="search-2",
                queries=["provider-neutral activity"],
                status="incomplete",
                type="file_search_call",
                results=None,
            ),
            output_index=1,
            sequence_number=3,
            type="response.output_item.done",
        )
    )

    assert running.projections == [
        ProviderToolActivityProjection(
            call_id="search-1",
            name="web_search",
            status="running",
            arguments=None,
        )
    ]
    assert completed.projections == [
        ProviderToolActivityProjection(
            call_id="search-1",
            name="web_search",
            status="completed",
            arguments=None,
        )
    ]
    assert incomplete.projections == [
        ProviderToolActivityProjection(
            call_id="search-2",
            name="file_search",
            status="failed",
            arguments=None,
        )
    ]


def test_typed_normalizer_accepts_omitted_usage_details() -> None:
    """Usage totals survive compatible providers that omit detail objects."""
    usage = ResponseUsage.model_construct(
        input_tokens=10,
        input_tokens_details=None,
        output_tokens=5,
        output_tokens_details=None,
        total_tokens=15,
    )
    response = _response().model_copy(update={"usage": usage})
    output = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    output.process_event(_completed_event(response))

    completed = output.complete()

    assert completed.usage is not None
    assert completed.usage.prompt_tokens == 10
    assert completed.usage.completion_tokens == 5
    assert completed.usage.total_tokens == 15
    assert completed.usage.cached_tokens is None
    assert completed.usage.cache_creation_tokens is None
    assert completed.usage.reasoning_tokens is None
    assert completed.usage.cost_usd == pytest.approx(2.0)


def test_unclassified_typed_terminal_error_is_internal() -> None:
    """Unknown typed errors bypass provider-failure recovery immediately."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    output = normalizer.start("session-1")

    with pytest.raises(
        UnclassifiedModelProviderError,
        match=(
            "provider_code=synthetic_error, provider_error_type=response_error, "
            "provider_message=provider body must not be surfaced"
        ),
    ):
        output.process_event(
            ResponseErrorEvent(
                code="synthetic_error",
                message="provider body must not be surfaced",
                param=None,
                sequence_number=1,
                type="error",
            )
        )


def test_typed_failed_event_classifies_invalid_prompt() -> None:
    """Provider rejection preserves safe text and neutral classification."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="chatgpt_oauth",
        model="gpt-5.6-terra",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    output = normalizer.start("session-1")
    output.process_event(
        _failed_event(
            code="invalid_prompt",
            message="provider body must not be surfaced",
        )
    )

    with pytest.raises(
        ModelProviderFailure,
        match=("^Model provider error: provider body must not be surfaced$"),
    ) as raised:
        output.complete()

    assert raised.value.category is ModelProviderFailureCategory.INVALID_REQUEST
    assert raised.value.failure_code == "model_provider_invalid_request"
    assert raised.value.provider_code == "invalid_prompt"
    assert raised.value.provider_message == "provider body must not be surfaced"


def test_typed_failed_event_classifies_rate_limit() -> None:
    """Rate limits preserve safe text and neutral classification."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="chatgpt_oauth",
        model="gpt-5.6-terra",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    output = normalizer.start("session-1")
    output.process_event(
        _failed_event(
            code="rate_limit_exceeded",
            message="retry after provider-private detail",
        )
    )

    with pytest.raises(
        ModelProviderFailure,
        match=("^Model provider error: retry after provider-private detail$"),
    ) as raised:
        output.complete()

    assert raised.value.category is ModelProviderFailureCategory.RATE_LIMIT
    assert raised.value.failure_code == "model_provider_rate_limit"
    assert raised.value.provider_code == "rate_limit_exceeded"
    assert raised.value.provider_message == "retry after provider-private detail"
    assert raised.value.status_code is None


def test_typed_failed_event_preserves_http_status_code() -> None:
    """Terminal failed events keep a concrete HTTP status when the payload has one."""
    normalizer = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="chatgpt_oauth",
        model="gpt-5.6-terra",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    )
    output = normalizer.start("session-1")
    output.process_event(
        _failed_event(
            code="usage_limit_reached",
            message="The usage limit has been reached",
            status_code=429,
        )
    )

    with pytest.raises(ModelProviderFailure) as raised:
        output.complete()

    assert raised.value.category is ModelProviderFailureCategory.QUOTA_OR_BILLING
    assert raised.value.provider_code == "usage_limit_reached"
    assert raised.value.status_code == 429
    assert raised.value.provider_message == "The usage limit has been reached"


def test_cross_adapter_artifacts_use_canonical_fallback() -> None:
    """Native Responses and ModelMessages artifacts have exact compat boundaries."""
    openai_artifact = NativeArtifact(
        compat_key=build_native_compat_key(
            adapter="openai",
            native_format="responses",
            provider="openai",
            model="gpt-5.1-codex",
            schema_version=native_replay_schema_version(
                "You are a helpful assistant.", native_replay_context=None
            ),
        ),
        adapter="openai",
        native_format="responses",
        provider="openai",
        model="gpt-5.1-codex",
        schema_version=native_replay_schema_version(
            "You are a helpful assistant.", native_replay_context=None
        ),
        item={"type": "message", "id": "sdk-only", "content": []},
    )
    event = Event(
        id="2" * 32,
        session_id="session-1",
        kind=EventKind.ASSISTANT_MESSAGE,
        payload=AssistantMessagePayload(
            content="canonical text",
            attachments=[],
            native_artifact=openai_artifact,
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    model_request = PydanticAILowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1-codex",
        provider_id=LLMProvider.OPENAI,
        tools=None,
        model_capabilities=None,
    ).lower([event], native_replay_context=None, model="gpt-5.1-codex")

    responses = [
        message
        for message in model_request.messages
        if isinstance(message, ModelResponse)
    ]
    assert len(responses) == 1
    assert responses[0].parts == [TextPart("canonical text")]


@pytest.mark.parametrize(
    ("requested_tier", "actual_tier"),
    [
        (None, "ultrafast"),
        ("priority", "ultrafast"),
        ("ultrafast", "ultrafast"),
        ("ultrafast", None),
        ("ultrafast", ""),
        ("ultrafast", "auto"),
        ("ultrafast", "future-premium"),
        (None, "future-premium"),
    ],
)
def test_unknown_premium_pricing_never_uses_standard_rates(
    requested_tier: str | None,
    actual_tier: str | None,
) -> None:
    """Keep output and usage while bypassing unsupported or uncertain pricing."""
    output = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=requested_tier,
    ).start("session-1")
    output.process_event(
        _completed_event(_response().model_copy(update={"service_tier": actual_tier}))
    )
    completed = output.complete()
    assert completed.events
    assert completed.usage is not None
    assert completed.usage.total_tokens == 15
    assert completed.usage.cost_usd is None


def test_unmapped_pricing_preserves_unknown_cost() -> None:
    """Absent captured pricing cannot consult an installed calculator or map."""
    output = OpenAIResponsesOutputNormalizer(
        pricing=None,
        provider="openai",
        model="unmapped-openai-model",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    output.process_event(_completed_event())

    completed = output.complete()

    assert completed.usage is not None
    assert completed.usage.cost_usd is None


def test_unexpected_pricing_failure_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected calculator failures remain visible to monitoring."""

    def fail_pricing(**kwargs: object) -> float:
        del kwargs
        raise RuntimeError("synthetic calculator defect")

    monkeypatch.setattr(
        "azents.engine.events.model_usage_pricing.estimate_model_cost",
        fail_pricing,
    )
    output = OpenAIResponsesOutputNormalizer(
        pricing=_standard_openai_pricing(),
        provider="openai",
        model="gpt-5.1-codex",
        operation="sampling",
        integration=None,
        requested_service_tier=None,
    ).start("session-1")
    output.process_event(_completed_event())

    with pytest.raises(RuntimeError, match="synthetic calculator defect"):
        output.complete()


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": "invalid_api_key", "message": "raw body"}},
        {
            "code": "invalid_api_key",
            "message": "raw body",
            "type": "authentication_error",
        },
    ],
)
async def test_authentication_error_preserves_typed_provider_message(
    body: dict[str, object],
) -> None:
    """Final SDK status failures preserve bounded provider-authored text."""
    request_handle = httpx2.Request("POST", "https://provider.example/responses")
    error = AuthenticationError(
        "Error code: 401 - {'error': {'message': 'raw body'}}",
        response=httpx2.Response(401, request=request_handle),
        body=body,
    )
    client = _SequencedFakeClient([error])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=None,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    logical_request = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "hello"}],
        tools=[],
        options={},
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=logical_request.model,
        inference_profile=None,
    )

    with pytest.raises(
        ModelProviderFailure,
        match="^Model provider error: raw body$",
    ) as raised:
        _ = [
            event
            async for event in adapter.stream(
                logical_request,
                watchdog=watchdog,
                timeout_policy=policy,
                call_context=ModelStreamCallContext(
                    call_kind="sampling",
                    provider="openai",
                    provider_integration_id="integration-openai",
                    model=logical_request.model,
                    session_id="session-1",
                    run_id="run-1",
                    attempt_number=None,
                    check_stop=None,
                ),
            )
        ]

    assert raised.value.category is ModelProviderFailureCategory.AUTHENTICATION
    assert raised.value.failure_code == "model_provider_authentication"
    assert raised.value.provider_message == "raw body"
    assert raised.value.provider_code == "invalid_api_key"
    assert raised.value.status_code == 401


async def test_missing_previous_response_retries_full_input_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Missing stored state retries in full and logs only response-id presence."""
    caplog.set_level(logging.INFO)
    planner = ResponsesContinuationPlanner()
    base = OpenAIResponsesRequest(
        native_replay_context=None,
        model="gpt-5.1-codex",
        input=[{"role": "user", "content": "first"}],
        tools=[],
        options={},
    )
    output_item = (
        _response()
        .output[0]
        .model_dump(
            mode="json",
            exclude_unset=True,
            warnings=False,
        )
    )
    planner.record_completion(
        base,
        response_id="resp_previous",
        output_items=[output_item],
    )
    follow_up = base.model_copy(
        update={
            "input": [
                *base.input,
                output_item,
                {"role": "user", "content": "second"},
            ]
        }
    )
    request_handle = httpx2.Request("POST", "https://provider.example/responses")
    missing = BadRequestError(
        "stored response missing",
        response=httpx2.Response(400, request=request_handle),
        body={"error": {"code": "previous_response_not_found"}},
    )
    completed_stream = _FakeStream([_completed_event()])
    client = _SequencedFakeClient([missing, completed_stream])
    adapter = OpenAIResponsesModelAdapter(
        client=client,
        continuation_planner=planner,
        transport_state=None,
        transport_key=None,
        websocket_endpoint_eligible=False,
    )
    watchdog = make_test_model_stream_watchdog()
    policy = watchdog.resolve_policy(
        provider="openai",
        model=follow_up.model,
        inference_profile=None,
    )

    _ = [
        event
        async for event in adapter.stream(
            follow_up,
            watchdog=watchdog,
            timeout_policy=policy,
            call_context=ModelStreamCallContext(
                call_kind="sampling",
                provider="openai",
                provider_integration_id=None,
                model=follow_up.model,
                session_id="session-1",
                run_id="run-1",
                attempt_number=None,
                check_stop=None,
            ),
        )
    ]

    assert len(client.calls) == 2
    assert client.calls[0]["previous_response_id"] == "resp_previous"
    assert client.calls[0]["input"] == [{"role": "user", "content": "second"}]
    assert client.calls[1]["previous_response_id"] is omit
    assert client.calls[1]["input"] == follow_up.input
    records = [
        record
        for record in caplog.records
        if record.message == "Dispatching OpenAI Responses request"
    ]
    assert [record.__dict__["previous_response_id_supplied"] for record in records] == [
        True,
        False,
    ]
    assert "resp_previous" not in caplog.text


def test_openai_lowerer_groups_external_invocation_batch() -> None:
    """OpenAI lowerer uses the same explicit external-turn envelope."""
    lowerer = OpenAIResponsesLowerer(
        top_k=None,
        supported_execution_options=[],
        enabled_execution_options=[],
        provider="openai",
        model="gpt-5.1",
    )
    transcript = [
        Event(
            id="1" * 32,
            session_id="session-1",
            kind=EventKind.EXTERNAL_CHANNEL_MESSAGE,
            payload=_external_payload(
                "1",
                "batch-1",
                attachment_metadata={
                    "files": [
                        {
                            "name": "report.csv",
                            "title": "Report",
                            "media_type": "text/csv",
                            "declared_size": 1024,
                            "supported": True,
                            "unsupported_reason": None,
                            "file": "external-file:v1:slack:binding-1:::F123",
                        }
                    ]
                },
            ),
            created_at=datetime.datetime(2026, 7, 22, tzinfo=datetime.UTC),
        ),
        Event(
            id="2" * 32,
            session_id="session-1",
            kind=EventKind.EXTERNAL_CHANNEL_MESSAGE,
            payload=_external_payload("2", "batch-1"),
            created_at=datetime.datetime(2026, 7, 22, tzinfo=datetime.UTC),
        ),
    ]

    request = lowerer.lower(transcript, native_replay_context=None, model="gpt-5.1")
    content = request.input[-1]["content"]
    assert isinstance(content, str)
    assert content.startswith("Message Type: EXTERNAL_CHANNEL_TURN")
    assert "Body: message-1" in content
    assert "Body: message-2" in content
    assert "Files:" in content
    assert "File: external-file:v1:slack:binding-1:::F123" in content
