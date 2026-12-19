"""Event engine adapter assembly tests."""

import asyncio
import base64
import dataclasses
import datetime
import functools
import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import Annotated, Literal
from unittest.mock import AsyncMock

import httpx2
import pytest
from azcommon.result import Failure, Success
from fastapi import Depends
from fastapi.dependencies.utils import get_dependant
from openai import AsyncOpenAI
from PIL import Image
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

import azents.engine.events.engine_adapter as engine_adapter_module
from azents.core.agent import SelectableModelCandidate
from azents.core.agent_session_data import AgentSession, SessionAgent
from azents.core.chatgpt_oauth import CHATGPT_OAUTH_BACKEND_BASE_URL
from azents.core.credentials import XaiOAuthSecrets
from azents.core.engine_tool_state import ToolWorkingSetState
from azents.core.enums import (
    AgentRunPhase,
    AgentRunStatus,
    AgentSessionKind,
    AgentSessionProductMode,
    AgentSessionStartReason,
    AgentSessionStatus,
    EventKind,
    ExternalChannelPrincipalAuthorType,
    ExternalChannelProvider,
    ExternalChannelResourceType,
    LLMModelDeveloper,
    LLMProvider,
    SessionAgentKind,
)
from azents.core.inference_profile import SessionInferenceState
from azents.core.llm_catalog import (
    ModelBuiltInToolCapabilities,
    ModelCapabilities,
    ModelReasoningEffort,
    ModelToolCallingCapabilities,
)
from azents.core.model_capability_contract import (
    ModelCapabilityFeature,
    ModelFeatureCondition,
    ModelRequestConstraints,
)
from azents.core.model_capability_evidence import ProviderCapabilityEvidence
from azents.core.model_capability_projection import project_capabilities
from azents.core.model_catalog_source import CatalogFact
from azents.core.model_execution_options import ModelExecutionOptionId
from azents.core.openai_client_config import OpenAIResponsesClientConfig
from azents.core.openrouter import OPENROUTER_API_BASE_URL, OPENROUTER_APP_TITLE
from azents.core.session_execution_data import SessionExecutionRecord
from azents.core.session_resource_authority import SessionExecutionOwner
from azents.core.skill_projection import SkillProjectionState
from azents.core.system_setting_payload import SystemSettingPayloadResolver
from azents.core.tools import Toolkit, ToolkitState, ToolkitStatus, TurnContext
from azents.core.vfs import IMAGEGEN_SKILL_URI, make_vfs_projection
from azents.core.work_context import WorkContext
from azents.engine.context.compaction import (
    SummaryModelCall,
    compute_summary_budget,
    summarize_text_with_model,
)
from azents.engine.events.engine_adapter import (
    AgentEngineAdapter,
    EventEngineAdapterConfig,
    RunExecutionFactory,
    _HookedClientToolInvoker,  # Fix Hook wrapper cancellation contract.
    _WorkingSetClientToolInvoker,  # Verify deferred recency wrapper.
    _xai_imagine_client_factory,  # Test-only default dependency.
)
from azents.engine.events.engine_events import RunComplete
from azents.engine.events.execution import (
    AgentRunExecutionRequest,
    ModelCallPreparer,
    PreparedModelCall,
)
from azents.engine.events.filters import (
    EventAutoCompactionFilter,
    PostLowerFilterPipeline,
)
from azents.engine.events.openai_responses import (
    OpenAIResponsesModelAdapter,
    OpenAIResponsesRequest,
    OpenAISDKResponsesClient,
)
from azents.engine.events.protocols import (
    NativeRequestInspection,
    NormalizedAdapterOutput,
    OutputSink,
    SummaryEnricher,
    SummaryGenerator,
)
from azents.engine.events.pydantic_ai_adapter import PydanticAIModelAdapter
from azents.engine.events.pydantic_ai_types import PydanticAIRequest
from azents.engine.events.responses_continuation import ResponsesContinuationPlanner
from azents.engine.events.tool_invocation import (
    PreparedClientToolInvocation,
    UnboundedClientToolResult,
)
from azents.engine.events.types import (
    ActiveToolCall,
    AgentRunState,
    ClientToolCallPayload,
    CompactionSummaryPayload,
    Event,
    ExternalChannelMessagePayload,
    NativeArtifact,
    OutputTextPart,
    SystemErrorPayload,
    UserMessagePayload,
)
from azents.engine.hooks.dispatcher import (
    RuntimeHookDispatcher,
    RuntimeHookProviderRef,
)
from azents.engine.hooks.types import (
    BeforeToolCallHookContext,
    CompactionSummaryHookContext,
    CompactionSummaryReplace,
    RuntimeHooks,
    ToolCallDeny,
    TurnInjectedPrompt,
    TurnStartHookContext,
    TurnStartResult,
)
from azents.engine.model_factories import get_model_sdk_factories
from azents.engine.model_stream import ModelStreamCallContext, ModelStreamWatchdog
from azents.engine.run.client_tool_compatibility import ClientToolModelProfile
from azents.engine.run.contracts import RunContext, RunRequest, ToolkitBinding
from azents.engine.run.emit import Emit
from azents.engine.run.errors import CompactionFailedError, ModelCallError
from azents.engine.run.model_transport import (
    InMemoryModelTransportState,
    ModelTransportState,
)
from azents.engine.run.turn_action_bridge import TurnActionBridgeBoundary
from azents.engine.run.types import (
    USER_STOP_CANCEL_MESSAGE,
    BuiltinToolSpec,
    CheckStop,
    FunctionTool,
    FunctionToolError,
    FunctionToolSpec,
    FunctionToolWireVariant,
)
from azents.engine.tools.run_tool_to_file import (
    RUN_TOOL_TO_FILE_NAME,
    LateBoundClientToolInvoker,
)
from azents.engine.tools.skill import SkillToolkit
from azents.engine.tools.skill_test import _SkillStore, _VfsService
from azents.engine.tools.xai_image_generation import XaiImagineClientFactory
from azents.rdb.session import SessionManager
from azents.rdb.session_capabilities import ReadSession, ReadWriteSession, WriteSession
from azents.repos.agent import AgentRepository
from azents.repos.agent_execution import AgentRunRepository, EventTranscriptRepository
from azents.repos.agent_execution.data import AgentRunCreate, EventCreate
from azents.repos.agent_session import AgentSessionRepository
from azents.repos.agent_session_system_prompt_snapshot import (
    AgentSessionSystemPromptSnapshotRepository,
)
from azents.repos.compaction_operation import (
    CompactionCommitContext,
    CompactionOperationRepository,
)
from azents.repos.engine_event_repositories import EngineEventRepositoryFactory
from azents.repos.engine_input_projection import EngineInputProjectionRepository
from azents.repos.engine_model_input_operation import (
    EngineModelInputOperationRepository,
)
from azents.repos.engine_output_operation import EngineOutputOperationRepository
from azents.repos.engine_resolve import get_engine_resolve_repositories
from azents.repos.exchange_file import ExchangeFileRepository
from azents.repos.llm_provider_integration import LLMProviderIntegrationRepository
from azents.repos.model_candidate_health import ModelCandidateHealthRepository
from azents.repos.model_file import ModelFileRepository
from azents.repos.model_file_pin import ModelFilePinRepository
from azents.repos.model_operation_completion import ModelOperationCompletionRepository
from azents.repos.provider_output_operation import ProviderOutputOperationRepository
from azents.repos.session_execution import (
    CanonicalExecutionOwnerGenerationStaleError,
)
from azents.repos.session_execution_record import SessionExecutionRecordRepository
from azents.repos.terminal_finalization import TerminalRunFinalizationRepository
from azents.repos.toolkit import ToolkitRepository
from azents.repos.toolkit_state.engine import ToolWorkingSetStore
from azents.services.artifact import ArtifactService
from azents.services.exchange_file import ExchangeFileService
from azents.services.model_file import ModelFileService
from azents.services.model_listing.providers import _candidate_from_xai_api_key_model
from azents.services.model_metadata_projection import (
    project_integration_replacement_entries,
)
from azents.services.oauth_runtime_clients import create_runtime_oauth_client_factories
from azents.services.vfs import GLOBAL_RELEASE_SOURCE, ReleaseVfsCatalog
from azents.services.xai_imagine import (
    XaiImagineAuthenticationError,
    XaiImagineClient,
    XaiImagineRequest,
)
from azents.services.xai_oauth.data import (
    ProviderEntitlementDenied,
    ProviderRejected,
    ProviderUnavailable,
)
from azents.testing.model_metadata import (
    make_test_source,
    make_test_source_payload,
)
from azents.testing.model_selection import (
    make_test_model_candidate,
    make_test_model_selection,
    make_test_model_settings,
)
from azents.testing.model_stream import make_test_model_stream_watchdog
from azents.testing.types import require_instance


class _OpenToolAdmissionBarrier:
    """Admission barrier that remains open for adapter tests."""

    closed = False

    async def run_if_open(self, action: Callable[[], Awaitable[None]]) -> bool:
        """Run one admission action."""
        await action()
        return True

    async def close(self) -> None:
        """Close future foreground admissions."""
        self.closed = True


class _SessionContext:
    """AsyncSession context manager for tests."""

    def __init__(self, session: "_Session | None" = None) -> None:
        """Store fake session."""
        self.session = session or _Session()

    async def __aenter__(self) -> WriteSession:
        """Return fake session."""
        return ReadWriteSession(self.session)

    async def __aexit__(self, *exc: object) -> None:
        """No-op exit."""


@pytest.fixture(autouse=True)
def _fake_execution_owner_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep assembly in memory; PostgreSQL tests verify exact mutation fencing."""

    async def get_owner(
        self: AgentSessionRepository,
        session: ReadSession,
        session_id: str,
    ) -> AgentSession | None:
        del self, session_id
        raw_session = session.read_session
        assert isinstance(raw_session, _Session)
        if raw_session.owner_generation is None:
            return None
        return _agent_session().model_copy(
            update={"owner_generation": raw_session.owner_generation}
        )

    async def fence_owner(
        session: WriteSession, owner: SessionExecutionOwner
    ) -> SessionExecutionRecord:
        current = await get_common_owner(
            SessionExecutionRecordRepository(), session, owner.session_id
        )
        if current is None:
            raise ValueError("AgentSession not found")
        if current.owner_generation != owner.owner_generation:
            raise CanonicalExecutionOwnerGenerationStaleError(
                "Session owner generation is stale"
            )
        return current

    async def get_common_owner(
        self: SessionExecutionRecordRepository,
        session: ReadSession,
        session_id: str,
    ) -> SessionExecutionRecord | None:
        del self
        public = await get_owner(AgentSessionRepository(), session, session_id)
        if public is None:
            return None
        return SessionExecutionRecord.model_validate(
            {
                **public.model_dump(),
                "lifecycle_root_session_id": None,
                "model_file_gc_updated_at": None,
            }
        )

    monkeypatch.setattr(AgentSessionRepository, "get_by_id", get_owner)
    monkeypatch.setattr(SessionExecutionRecordRepository, "get_by_id", get_common_owner)
    for module in (
        "engine_event_operation",
        "engine_execution_operation",
        "engine_model_input_operation",
        "engine_output_operation",
        "engine_tool_result_operation",
        "engine_run_finalization_operation",
        "compaction_operation",
    ):
        monkeypatch.setattr(
            f"azents.repos.{module}.fence_owned_session_mutation", fence_owner
        )


class _Session(AsyncSession):
    """AsyncSession for tests."""

    owner_generation: int | None = 1

    async def commit(self) -> None:
        """No-op commit."""

    async def scalar(self, *args: object, **kwargs: object) -> int | None:
        """Return durable owner generation for fenced test transactions."""
        del args, kwargs
        return self.owner_generation


class _ToolWorkingSetStore(ToolWorkingSetStore):
    """In-memory working-set store for adapter assembly tests."""

    def __init__(self) -> None:
        self.states: dict[tuple[str, str], ToolWorkingSetState] = {}

    def with_session_manager(
        self, session_manager: SessionManager[WriteSession]
    ) -> ToolWorkingSetStore:
        """Keep in-memory state while assembling an owner-bound execution."""
        del session_manager
        return self

    async def load(self, agent_id: str, session_id: str) -> ToolWorkingSetState:
        """Return current in-memory state."""
        return self.states.get((agent_id, session_id), ToolWorkingSetState())

    async def activate(
        self,
        agent_id: str,
        session_id: str,
        tool_names: Sequence[str],
    ) -> ToolWorkingSetState:
        """Move activated names to the in-memory recency front."""
        current = await self.load(agent_id, session_id)
        activated = list(dict.fromkeys(tool_names))
        state = ToolWorkingSetState(
            tool_names=[
                *activated,
                *(name for name in current.tool_names if name not in activated),
            ]
        )
        self.states[(agent_id, session_id)] = state
        return state

    async def touch(
        self,
        agent_id: str,
        session_id: str,
        tool_name: str,
    ) -> ToolWorkingSetState:
        """Move one invoked name to the in-memory recency front."""
        return await self.activate(agent_id, session_id, [tool_name])

    async def clear_in_session(
        self,
        session: ReadSession,
        agent_id: str,
        session_id: str,
    ) -> ToolWorkingSetState:
        """Clear one in-memory working set."""
        del session
        state = ToolWorkingSetState()
        self.states[(agent_id, session_id)] = state
        return state


class _ArtifactService(ArtifactService):
    """ArtifactService for tests."""

    def __init__(self) -> None:
        """Bypass base dataclass initialization."""


class _ExchangeFileService(ExchangeFileService):
    """ExchangeFileService for tests."""

    def __init__(self) -> None:
        """Bypass base dataclass initialization."""


class _ModelFileService(ModelFileService):
    """ModelFileService for tests."""

    def __init__(self) -> None:
        """Bypass base dataclass initialization."""


class _ModelFilePinRepo(ModelFilePinRepository):
    """ModelFile pin repo for tests."""

    def __init__(self) -> None:
        """Bypass base dataclass initialization."""


class _RunRepo:
    """Run repo for tests."""

    def __init__(self) -> None:
        self.created: AgentRunCreate | None = None
        self.terminal_status: AgentRunStatus | None = None
        self.retry_state_updates: list[object | None] = []
        now = datetime.datetime.now(datetime.UTC)
        self._state: AgentRunState | None = AgentRunState(
            id="0" * 32,
            session_id="session-1",
            work_context=WorkContext.empty(),
            run_index=1,
            phase=AgentRunPhase.IDLE,
            status=AgentRunStatus.RUNNING,
            parent_agent_run_id=None,
            requested_model_target_label=None,
            requested_reasoning_effort=None,
            requested_enabled_execution_options=[],
            active_tool_calls=[],
            parent_result_delivery_state=None,
            parent_result_mailbox_item_id=None,
            parent_result_enqueued_at=None,
            created_at=now,
            started_at=now,
            model_call_started_at=None,
            updated_at=now,
        )

    async def get_by_id(
        self,
        session: ReadSession,
        run_id: str,
    ) -> AgentRunState | None:
        """Return existing run state when retry reuses a run id."""
        del session, run_id
        return self._state

    async def lock_by_id(
        self, session: ReadSession, run_id: str
    ) -> AgentRunState | None:
        """Return the current Run for repository composition wiring."""
        return await self.get_by_id(session, run_id)

    async def update_phase(
        self,
        session: ReadSession,
        run_id: str,
        phase: AgentRunPhase,
        *,
        active_tool_calls: list[ActiveToolCall] | None = None,
    ) -> AgentRunState:
        """Apply typed phase changes when an adapter test uses actual execution."""
        current = await self.get_by_id(session, run_id)
        if current is None:
            raise ValueError("Agent run not found")
        self._state = current.model_copy(
            update={
                "phase": phase,
                "active_tool_calls": (
                    current.active_tool_calls
                    if active_tool_calls is None
                    else active_tool_calls
                ),
            }
        )
        return self._state

    async def mark_parent_result_suppressed(
        self, session: ReadSession, *, run_id: str, finalized_at: datetime.datetime
    ) -> AgentRunState:
        """Keep the detached Run contract for completed repository wiring."""
        del finalized_at
        current = await self.get_by_id(session, run_id)
        if current is None:
            raise ValueError("Agent run not found")
        return current

    async def create(
        self,
        session: ReadSession,
        create: AgentRunCreate,
    ) -> AgentRunState:
        """Record create call."""
        del session
        self.created = create
        self._state = AgentRunState(
            id=create.id or "0" * 32,
            session_id=create.session_id,
            work_context=WorkContext.empty(),
            run_index=1,
            phase=create.phase,
            status=create.status,
            parent_agent_run_id=None,
            requested_model_target_label=None,
            requested_reasoning_effort=None,
            requested_enabled_execution_options=[],
            active_tool_calls=[],
            parent_result_delivery_state=None,
            parent_result_mailbox_item_id=None,
            parent_result_enqueued_at=None,
            created_at=datetime.datetime.now(datetime.UTC),
            started_at=datetime.datetime.now(datetime.UTC),
            model_call_started_at=None,
            updated_at=datetime.datetime.now(datetime.UTC),
        )
        return self._state

    async def mark_terminal(
        self,
        session: ReadSession,
        run_id: str,
        status: AgentRunStatus,
        *,
        ended_at: datetime.datetime,
        last_completed_event_id: str | None = None,
        terminal_result_event_id: str | None = None,
        terminal_result_message: str | None = None,
    ) -> object:
        """Record terminal update call."""
        del (
            session,
            run_id,
            ended_at,
            last_completed_event_id,
            terminal_result_event_id,
            terminal_result_message,
        )
        self.terminal_status = status
        return object()

    async def update_retry_state(
        self,
        session: ReadSession,
        run_id: str,
        retry_state: object | None,
    ) -> object:
        """Record durable retry-state updates."""
        del session, run_id
        self.retry_state_updates.append(retry_state)
        return object()


class _AgentSessionRepo(AgentSessionRepository):
    """AgentSession repo for tests."""

    async def get_by_id(
        self,
        session: ReadSession,
        agent_session_id: str,
    ) -> AgentSession | None:
        """Handle session lookup call."""
        del session, agent_session_id
        return _agent_session()

    async def get_root_session_agent_by_session_id(
        self,
        session: ReadSession,
        agent_session_id: str,
    ) -> SessionAgent | None:
        """Return root SessionAgent without using an unbound test DB session."""
        del session, agent_session_id
        return _root_session_agent()


class _EventSessionHeadState:
    """Event session head state for tests."""

    def __init__(self, head_event_id: str | None) -> None:
        self.model_input_head_event_id = head_event_id


class _EventSessionHeadRepo:
    """Event session head repo for tests."""

    def __init__(self, head_event_id: str | None) -> None:
        self._state = _EventSessionHeadState(head_event_id)

    async def get_by_id(
        self,
        session: ReadSession,
        session_id: str,
    ) -> _EventSessionHeadState:
        """Return head state."""
        del session, session_id
        return self._state


class _TranscriptRepo:
    """Event transcript repo for tests."""

    def __init__(self, events: list[Event]) -> None:
        self._events = events
        self.head_event_id: str | None = None

    async def list_for_model_input(
        self,
        session: ReadSession,
        session_id: str,
        *,
        head_event_id: str | None = None,
    ) -> list[Event]:
        """Return model input event."""
        del session, session_id
        self.head_event_id = head_event_id
        return list(self._events)

    async def get_by_external_id(
        self,
        session: ReadSession,
        session_id: str,
        external_id: str,
    ) -> Event | None:
        """Find event by external ID."""
        del session
        return next(
            (
                event
                for event in self._events
                if event.session_id == session_id and event.external_id == external_id
            ),
            None,
        )

    async def append(
        self,
        session: ReadSession,
        create: EventCreate,
    ) -> Event:
        """Convert Event append call to test event."""
        del session
        if create.kind != EventKind.SYSTEM_ERROR:
            raise AssertionError("only system_error append is supported in this test")
        event = Event(
            id="3" * 32,
            session_id=create.session_id,
            kind=create.kind,
            payload=SystemErrorPayload.model_validate(create.payload),
            external_id=create.external_id,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self._events.append(event)
        return event


class _Compactor:
    """Manual compactor for tests."""

    def __init__(self) -> None:
        self.summary: str | None = None
        self.reason: str | None = None
        self.commit_context: CompactionCommitContext | None = None

    def with_operations(
        self, operations: CompactionOperationRepository
    ) -> "_Compactor":
        """Return the in-memory compactor for assembly tests."""
        del operations
        return self

    async def compact(
        self,
        *,
        session_id: str,
        transcript: Sequence[Event],
        compaction_id: str,
        summarize: SummaryGenerator,
        on_started: Callable[[], Awaitable[None]] | None = None,
        summary_context_window_tokens: int | Callable[[], int] | None = None,
        reason: str | None = None,
        summary_enricher: SummaryEnricher | None = None,
        commit_context: CompactionCommitContext | None = None,
    ) -> Event:
        """Call summary generator and return summary event."""
        self.reason = reason
        self.commit_context = commit_context
        if on_started is not None:
            await on_started()
        if summary_context_window_tokens is None or isinstance(
            summary_context_window_tokens,
            int,
        ):
            resolved_context_window_tokens = summary_context_window_tokens
        else:
            resolved_context_window_tokens = summary_context_window_tokens()
        summary = await summarize(
            transcript,
            compute_summary_budget(resolved_context_window_tokens),
        )
        if summary_enricher is not None:
            summary = await summary_enricher(
                summary=summary,
                continuity_history="## Recent User Messages\n1. recent request",
                compaction_id=compaction_id,
                reason=reason,
                covered_until_event_id=transcript[-1].id,
            )
        self.summary = summary
        return Event(
            id="2" * 32,
            session_id=session_id,
            kind=EventKind.COMPACTION_SUMMARY,
            payload=CompactionSummaryPayload(
                compaction_id="compact-1",
                content=summary,
                covered_until_event_id=transcript[-1].id,
                reason=reason,
            ),
            created_at=datetime.datetime.now(datetime.UTC),
        )


class _FailingCompactor:
    """Failing compactor for tests."""

    def with_operations(
        self, operations: CompactionOperationRepository
    ) -> "_FailingCompactor":
        """Return the failing compactor for assembly tests."""
        del operations
        return self

    async def compact(
        self,
        *,
        session_id: str,
        transcript: Sequence[Event],
        compaction_id: str,
        summarize: SummaryGenerator,
        on_started: Callable[[], Awaitable[None]] | None = None,
        summary_context_window_tokens: int | Callable[[], int] | None = None,
        reason: str | None = None,
        summary_enricher: SummaryEnricher | None = None,
        commit_context: CompactionCommitContext | None = None,
    ) -> Event | None:
        """Raise compaction failure."""
        del (
            session_id,
            transcript,
            compaction_id,
            summarize,
            on_started,
            summary_context_window_tokens,
            reason,
            summary_enricher,
            commit_context,
        )
        raise CompactionFailedError(
            "Compaction failed: summary model returned no text."
        )


class _Execution:
    """Execution for tests."""

    def __init__(self) -> None:
        self.request: AgentRunExecutionRequest | None = None
        self.model_call_preparer: ModelCallPreparer[NativeRequestInspection] | None = (
            None
        )
        self.prepared_model_call: PreparedModelCall[NativeRequestInspection] | None = (
            None
        )

    async def run(
        self,
        request: AgentRunExecutionRequest,
        *,
        check_stop: CheckStop | None = None,
        poll_input_events: object = None,
    ) -> AgentRunStatus:
        """Record run request and prepare a model call when wired."""
        del check_stop, poll_input_events
        self.request = request
        if self.model_call_preparer is not None:
            self.prepared_model_call = await self.model_call_preparer(
                transcript=[],
                model=request.model,
            )
        return AgentRunStatus.COMPLETED


def _capture_execution_factory(
    execution: _Execution,
) -> RunExecutionFactory:
    """Capture the typed model-call preparer on a test execution."""

    def factory(
        *,
        model_call_preparer: ModelCallPreparer[NativeRequestInspection],
        **kwargs: object,
    ) -> _Execution:
        del kwargs
        execution.model_call_preparer = model_call_preparer
        return execution

    return factory


class _FailingExecution:
    """Execution that raises user-visible runtime error."""

    async def run(
        self,
        request: AgentRunExecutionRequest,
        *,
        check_stop: CheckStop | None = None,
        poll_input_events: object = None,
    ) -> AgentRunStatus:
        """Propagate ModelCallError."""
        del request, check_stop, poll_input_events
        raise ModelCallError("Model call failed (401): Missing scopes")


class _StreamingExecution:
    """Execution that waits for completion after output sink call."""

    def __init__(self, done: asyncio.Event) -> None:
        self._done = done
        self.cancelled = asyncio.Event()
        self.cancel_args: tuple[object, ...] | None = None
        self.output_sink: OutputSink | None = None

    async def run(
        self,
        request: AgentRunExecutionRequest,
        *,
        check_stop: CheckStop | None = None,
        poll_input_events: object = None,
    ) -> AgentRunStatus:
        """Send tool call output to sink first, then wait for completion signal."""
        del request, check_stop, poll_input_events
        event = Event(
            id="1" * 32,
            session_id="session-1",
            kind=EventKind.CLIENT_TOOL_CALL,
            payload=ClientToolCallPayload(
                call_id="call-1",
                name="tool",
                arguments="{}",
                native_artifact=_artifact(
                    {"type": "function_call", "call_id": "call-1"}
                ),
                wire_dialect="json_function",
            ),
            created_at=datetime.datetime.now(datetime.UTC),
        )
        if self.output_sink is None:
            raise AssertionError("output sink was not injected")
        await self.output_sink(
            NormalizedAdapterOutput(needs_follow_up=False, events=[]),
            [event],
        )
        try:
            await self._done.wait()
        except asyncio.CancelledError as exc:
            self.cancel_args = exc.args
            self.cancelled.set()
            raise
        return AgentRunStatus.COMPLETED


class _RecordingToolInvoker:
    """Tool invoker that records request_cancel calls."""

    def __init__(self) -> None:
        self.cancelled: list[PreparedClientToolInvocation] = []

    async def invoke(
        self,
        call: PreparedClientToolInvocation,
    ) -> UnboundedClientToolResult:
        """Return completed result for tests."""
        return UnboundedClientToolResult(
            call_id=call.call_id,
            name=call.name,
            wire_dialect=call.wire_dialect,
            status="completed",
            execution_succeeded=True,
            output=[OutputTextPart(text="ok")],
            metadata={},
            pending_generated_files=(),
            terminal_run=False,
        )

    def request_cancel(self, call: PreparedClientToolInvocation) -> None:
        """Record cancellation request."""
        self.cancelled.append(call)


class _DeferredToolkit(Toolkit[BaseModel]):
    """Registered service Toolkit used for Tool Search integration tests."""

    display_name = "Deferred Service"

    def __init__(self, tool_names: Sequence[str]) -> None:
        self.tool_names = list(tool_names)

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Return the current deferred operation set."""
        del context
        tools: list[FunctionTool] = []
        for name in self.tool_names:

            async def handler(arguments: str, *, tool_name: str = name) -> str:
                return f"{tool_name}:{arguments}"

            tools.append(
                FunctionTool(
                    spec=FunctionToolSpec(
                        name=name,
                        description=f"Run the {name} deferred service operation.",
                        input_schema={"type": "object", "properties": {}},
                    ),
                    handler=handler,
                )
            )
        return ToolkitState(status=ToolkitStatus.ENABLED, tools=tools)


class _RunToolProviderToolkit(Toolkit[BaseModel]):
    """Toolkit double that supplies an Engine-assembled Runtime Tool."""

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Expose one ordinary target Tool."""
        del context

        async def target(arguments: str) -> str:
            return arguments

        return ToolkitState(
            status=ToolkitStatus.ENABLED,
            tools=[
                FunctionTool(
                    spec=FunctionToolSpec(
                        name="target",
                        description="Return target output.",
                        input_schema={"type": "object", "properties": {}},
                    ),
                    handler=target,
                )
            ],
        )

    def make_run_tool_to_file(
        self,
        binding: LateBoundClientToolInvoker,
    ) -> FunctionTool:
        """Return one Runtime-owned higher-order Tool declaration."""
        del binding

        async def run(arguments: str) -> str:
            return arguments

        return FunctionTool(
            spec=FunctionToolSpec(
                name=RUN_TOOL_TO_FILE_NAME,
                description="Run a visible Tool and store its output.",
                input_schema={"type": "object", "properties": {}},
            ),
            handler=run,
        )


class _ProfiledCandidateHandler:
    """Handler supporting both variants under a neutral tool name."""

    async def __call__(self, arguments: str) -> str:
        """Execute structured JSON-function input."""
        return arguments

    async def execute_plaintext_custom(self, arguments: str) -> str:
        """Execute plaintext-custom input."""
        return arguments


class _ProfiledCandidateToolkit(Toolkit[BaseModel]):
    """Toolkit exposing one profile-gated dual-variant tool."""

    display_name = "Profiled Service"

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Return one profile-gated candidate tool."""
        del context

        return ToolkitState(
            status=ToolkitStatus.ENABLED,
            tools=[
                FunctionTool(
                    spec=FunctionToolSpec(
                        name="batch_update",
                        description="Apply one batch update.",
                        input_schema={"type": "object", "properties": {}},
                    ),
                    handler=_ProfiledCandidateHandler(),
                    required_client_tool_model_profile=(
                        ClientToolModelProfile.V4A_PATCH
                    ),
                    wire_variants=(
                        FunctionToolWireVariant(
                            wire_dialect="json_function",
                            model_guidance=(
                                "Send structured arguments for batch updates."
                            ),
                        ),
                        FunctionToolWireVariant(
                            wire_dialect="plaintext_custom",
                            model_guidance=("Send one plaintext batch update request."),
                        ),
                    ),
                )
            ],
        )


class _DenyHookToolkit(Toolkit[BaseModel]):
    """Runtime hook provider that denies every tool call."""

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Return no tools; only the hook behavior is needed."""
        del context
        return ToolkitState(status=ToolkitStatus.ENABLED, tools=[])

    def hooks(self) -> RuntimeHooks:
        """Return the deny hook mapping."""
        return {"on_before_tool_call": self._deny}

    async def _deny(self, context: BeforeToolCallHookContext) -> ToolCallDeny:
        """Deny one tool call."""
        del context
        return ToolCallDeny(message="denied")


class _TakeoverBeforeToolToolkit(Toolkit[BaseModel]):
    """Move durable ownership during the before-tool hook."""

    def __init__(self, session: _Session) -> None:
        self.session = session
        self.handler_calls = 0

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Expose one externally executed probe."""
        del context

        async def handler(arguments: str) -> str:
            del arguments
            self.handler_calls += 1
            return "unexpected"

        return ToolkitState(
            status=ToolkitStatus.ENABLED,
            tools=[
                FunctionTool(
                    spec=FunctionToolSpec(
                        name="probe",
                        description="Probe stale tool admission.",
                        input_schema={"type": "object", "properties": {}},
                    ),
                    handler=handler,
                )
            ],
        )

    def hooks(self) -> RuntimeHooks:
        """Return the ownership-takeover barrier hook."""
        return {"on_before_tool_call": self._take_over}

    async def _take_over(self, context: BeforeToolCallHookContext) -> None:
        """Supersede the prepared execution before its handler is invoked."""
        del context
        self.session.owner_generation = 2


class _PromptHookToolkit(Toolkit[BaseModel]):
    """Toolkit for turn start prompt injection tests."""

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Return Toolkit prompt."""
        del context
        return ToolkitState(
            status=ToolkitStatus.ENABLED,
            tools=[],
        )

    async def get_static_prompt(self, context: TurnContext) -> str:
        """Return static prompt."""
        del context
        return "tool prompt"

    def hooks(self) -> RuntimeHooks:
        """Return turn start hook."""
        return {"on_turn_start": self._on_turn_start}

    async def _on_turn_start(
        self,
        context: TurnStartHookContext,
    ) -> TurnStartResult:
        """Return visible/hidden injected prompt."""
        del context
        return TurnStartResult(
            injected_prompts=[
                TurnInjectedPrompt(
                    persistence="visible_user_input",
                    text="visible prompt",
                ),
                TurnInjectedPrompt(
                    persistence="hidden_internal_input",
                    text="hidden prompt",
                ),
            ]
        )


class _CompactionSummaryHookToolkit(Toolkit[BaseModel]):
    """Toolkit for compaction summary hook tests."""

    def __init__(self) -> None:
        self.context: CompactionSummaryHookContext | None = None

    async def update_context(self, context: TurnContext) -> ToolkitState:
        """Return active empty toolkit state."""
        del context
        return ToolkitState(status=ToolkitStatus.ENABLED, tools=[])

    def hooks(self) -> RuntimeHooks:
        """Return compaction summary hook."""
        return {"on_compaction_summary": self._on_compaction_summary}

    async def _on_compaction_summary(
        self,
        context: CompactionSummaryHookContext,
    ) -> CompactionSummaryReplace:
        """Append hook enrichment before continuity is reattached."""
        self.context = context
        return CompactionSummaryReplace(
            summary=context.summary + "\n\n## Toolkit Enrichment\n- extra"
        )


def test_agent_engine_adapter_dependency_graph_is_valid() -> None:
    """FastAPI can construct the complete adapter dependency graph."""

    def endpoint(
        adapter: Annotated[AgentEngineAdapter, Depends(AgentEngineAdapter)],
    ) -> None:
        del adapter

    assert get_dependant(path="/", call=endpoint).dependencies


def test_summary_renderer_omits_plaintext_custom_tool_input() -> None:
    """Do not send custom tool input to the compaction summary model."""
    omitted_input = "opaque-custom-input"
    event = Event(
        id="1" * 32,
        session_id="session-1",
        kind=EventKind.CLIENT_TOOL_CALL,
        payload=ClientToolCallPayload(
            call_id="call-custom",
            name="apply_patch",
            arguments=omitted_input,
            native_artifact=_artifact({"type": "custom_tool_call"}),
            wire_dialect="plaintext_custom",
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    # Verify compaction summary redaction.
    rendered = engine_adapter_module._render_events_for_summary([event])

    assert omitted_input not in rendered
    assert rendered == (
        "[Client tool call: apply_patch (plaintext custom input omitted)]"
    )


def test_summary_renderer_includes_only_external_channel_invocations() -> None:
    """Send invocation-role Channel messages to the compaction summary model."""
    context_event = Event(
        id="1" * 32,
        session_id="session-1",
        kind=EventKind.EXTERNAL_CHANNEL_MESSAGE,
        payload=_external_channel_payload(
            prompt_role="context",
            body="history context",
            message_id="context-message",
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    invocation_event = Event(
        id="2" * 32,
        session_id="session-1",
        kind=EventKind.EXTERNAL_CHANNEL_MESSAGE,
        payload=_external_channel_payload(
            prompt_role="invocation",
            body="perform the requested deployment",
            message_id="invocation-message",
        ),
        created_at=datetime.datetime.now(datetime.UTC),
    )

    rendered = engine_adapter_module._render_events_for_summary(
        [context_event, invocation_event]
    )

    assert "history context" not in rendered
    assert "External Channel Message:" in rendered
    assert "Prompt role: invocation" in rendered
    assert "perform the requested deployment" in rendered


def test_hooked_tool_executor_forwards_request_cancel() -> None:
    """Hook wrapper forwards cancellation request to inner executor."""
    inner = _RecordingToolInvoker()
    wrapper = _HookedClientToolInvoker(
        inner=inner,
        dispatcher=RuntimeHookDispatcher(),
        providers=[],
        toolkit_namespaces={},
        workspace_id="workspace-1",
        agent_id="agent-1",
        session_id="session-1",
        run_id="run-1",
    )
    call = PreparedClientToolInvocation(
        call_id="call-1",
        name="tool",
        arguments="{}",
        wire_dialect="json_function",
    )

    wrapper.request_cancel(call)

    assert inner.cancelled == [call]


async def test_working_set_recency_refreshes_before_hook_denial() -> None:
    """Treat a denied deferred invocation as current capability intent."""
    store = _ToolWorkingSetStore()
    await store.activate("agent-1", "session-1", ["service__other"])
    hooked = _HookedClientToolInvoker(
        inner=_RecordingToolInvoker(),
        dispatcher=RuntimeHookDispatcher(),
        providers=[RuntimeHookProviderRef(slug="deny", toolkit=_DenyHookToolkit())],
        toolkit_namespaces={"service__probe": "deny"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        session_id="session-1",
        run_id="run-1",
    )
    wrapper = _WorkingSetClientToolInvoker(
        inner=hooked,
        deferred_tool_names=frozenset({"service__probe"}),
        store=store,
        agent_id="agent-1",
        session_id="session-1",
    )

    result = await wrapper.invoke(
        PreparedClientToolInvocation(
            call_id="call-1",
            name="service__probe",
            arguments="{}",
            wire_dialect="json_function",
        )
    )
    state = await store.load("agent-1", "session-1")

    assert result.status == "failed"
    assert state.tool_names == ["service__probe", "service__other"]


async def test_assembled_tool_chain_rechecks_owner_after_before_hook() -> None:
    """Takeover in a before hook prevents the external handler invocation."""
    session = _Session()
    toolkit = _TakeoverBeforeToolToolkit(session)
    execution = _Execution()
    adapter = _agent_engine_adapter(
        session_manager=lambda: _SessionContext(session),
        execution_factory=_capture_execution_factory(execution),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[
            ToolkitBinding(
                toolkit=toolkit,
                slug="takeover",
                base_slug="takeover",
                use_prefix=True,
                toolkit_type="github",
            )
        ],
        model="gpt-5.1",
        credential_kwargs={"api_key": "test"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        inference_state=None,
        compaction_provider_integration_id=None,
    )

    _ = [emit async for emit in adapter.run(request, _run_context())]
    assert execution.prepared_model_call is not None

    with pytest.raises(CanonicalExecutionOwnerGenerationStaleError):
        await execution.prepared_model_call.tool_executor.execute(
            ClientToolCallPayload(
                call_id="probe-1",
                name="takeover__probe",
                arguments="{}",
                native_artifact=_artifact({"type": "function_call"}),
                wire_dialect="json_function",
            )
        )

    assert toolkit.handler_calls == 0


async def test_event_engine_adapter_runs_execution() -> None:
    """Adapter assembles AgentRunExecution and returns terminal emit."""
    run_repo = _RunRepo()
    execution = _Execution()
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=run_repo,
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=_capture_execution_factory(execution),
    )

    emits = [
        emit
        async for emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt="agent prompt",
                toolkits=[],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    assert run_repo.created is None
    assert run_repo.retry_state_updates == []
    assert execution.request is not None
    assert execution.prepared_model_call is not None
    prepared_request = execution.prepared_model_call.native_request
    assert isinstance(prepared_request, OpenAIResponsesRequest)
    assert prepared_request.options.get("instructions") == (
        "## Agent prompt\n\nagent prompt"
    )
    assert isinstance(prepared_request.options.get("prompt_cache_key"), str)
    assert isinstance(_events(emits)[0], RunComplete)


async def test_disabled_tool_search_exposes_complete_catalog() -> None:
    """Preserve the complete legacy tool catalog when Tool Search is disabled."""
    toolkit = _DeferredToolkit(["probe", "other"])
    store = _ToolWorkingSetStore()
    execution = _Execution()
    adapter = _agent_engine_adapter(
        tool_working_set_store=store,
        execution_factory=_capture_execution_factory(execution),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[
            ToolkitBinding(
                toolkit=toolkit,
                slug="service",
                base_slug="service",
                use_prefix=True,
                toolkit_type="github",
            )
        ],
        model="gpt-5.1",
        credential_kwargs={"api_key": "test"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        inference_state=None,
        compaction_provider_integration_id=None,
    )

    _ = [emit async for emit in adapter.run(request, _run_context())]

    assert execution.prepared_model_call is not None
    prepared = execution.prepared_model_call
    native_request = prepared.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in native_request.tools] == [
        "service__other",
        "service__probe",
    ]

    result = await prepared.tool_executor.execute(
        ClientToolCallPayload(
            call_id="probe-1",
            name="service__probe",
            arguments="{}",
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )

    assert result.status == "completed"
    assert (await store.load("agent-1", "session-1")).tool_names == []


@pytest.mark.parametrize(
    ("model_identifier", "model_developer", "model_family", "expected_tools"),
    [
        (
            "gpt-5.2",
            LLMModelDeveloper.OPENAI,
            "gpt-5",
            ["batch_update"],
        ),
        (
            "claude-sonnet-4",
            LLMModelDeveloper.ANTHROPIC,
            "claude-sonnet-4",
            [],
        ),
    ],
)
async def test_client_tool_profile_projects_before_search_and_lowering(
    model_identifier: str,
    model_developer: LLMModelDeveloper,
    model_family: str,
    expected_tools: list[str],
) -> None:
    """Project profile-gated candidates before search indexing and lowering."""
    prepared = await _prepare_profiled_model_call(
        model_identifier=model_identifier,
        model_developer=model_developer,
        model_family=model_family,
        request_model_developer=model_developer,
        provider=LLMProvider.OPENAI,
    )

    native_request = prepared.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in native_request.tools] == expected_tools
    instructions = native_request.options.get("instructions")
    if "batch_update" in expected_tools:
        assert isinstance(instructions, str)
        assert "Send one plaintext batch update request." in instructions
        assert native_request.tools[0]["type"] == "custom"
    else:
        assert isinstance(instructions, str)
        assert "Send one plaintext batch update request." not in instructions


async def test_client_tool_profile_uses_selected_snapshot_developer() -> None:
    """Prefer immutable selected-model identity over the request fallback field."""
    prepared = await _prepare_profiled_model_call(
        model_identifier="gpt-5.1",
        model_developer=LLMModelDeveloper.OPENAI,
        model_family="gpt-5",
        request_model_developer=LLMModelDeveloper.ANTHROPIC,
        provider=LLMProvider.OPENAI,
    )

    native_request = prepared.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in native_request.tools] == ["batch_update"]


async def test_client_tool_profile_re_evaluates_for_changed_model_snapshot() -> None:
    """Re-evaluate profile projection when the selected model snapshot changes."""
    gpt_prepared = await _prepare_profiled_model_call(
        model_identifier="gpt-5.1",
        model_developer=LLMModelDeveloper.OPENAI,
        model_family="gpt-5",
        request_model_developer=LLMModelDeveloper.OPENAI,
        provider=LLMProvider.OPENAI,
    )
    non_gpt_prepared = await _prepare_profiled_model_call(
        model_identifier="claude-sonnet-4",
        model_developer=LLMModelDeveloper.ANTHROPIC,
        model_family="claude-sonnet-4",
        request_model_developer=LLMModelDeveloper.ANTHROPIC,
        provider=LLMProvider.OPENAI,
    )

    gpt_request = gpt_prepared.native_request
    non_gpt_request = non_gpt_prepared.native_request
    assert isinstance(gpt_request, OpenAIResponsesRequest)
    assert isinstance(non_gpt_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in gpt_request.tools] == ["batch_update"]
    assert non_gpt_request.tools == []


async def test_client_tool_adapter_profile_selects_json_on_openrouter() -> None:
    """Use the selected JSON-function profile on the public model route."""
    prepared = await _prepare_profiled_model_call(
        model_identifier="gpt-5.1",
        model_developer=LLMModelDeveloper.OPENAI,
        model_family="gpt-5",
        request_model_developer=LLMModelDeveloper.OPENAI,
        provider=LLMProvider.OPENROUTER,
    )

    native_request = prepared.native_request
    assert isinstance(native_request, PydanticAIRequest)
    tools = native_request.parameters.function_tools
    assert len(tools) == 1
    assert tools[0].name == "batch_update"
    assert tools[0].description == "Apply one batch update."
    assert tools[0].parameters_json_schema == {"type": "object", "properties": {}}
    assert tools[0].strict is False
    instructions = str(native_request.messages[0])
    assert "Send structured arguments for batch updates." in instructions
    assert "Send one plaintext batch update request." not in instructions


@pytest.mark.parametrize(
    ("enabled", "service_tier"),
    [
        (ModelExecutionOptionId.FAST, "priority"),
        (ModelExecutionOptionId.ULTRAFAST, "ultrafast"),
    ],
)
@pytest.mark.parametrize("provider", [LLMProvider.OPENAI, LLMProvider.CHATGPT_OAUTH])
async def test_selected_model_execution_options_reach_openai_lowering(
    enabled: ModelExecutionOptionId,
    service_tier: str,
    provider: LLMProvider,
) -> None:
    """Lower prepared speed intent from each selected authentication snapshot."""
    prepared = await _prepare_profiled_model_call(
        model_identifier="gpt-5.5",
        model_developer=LLMModelDeveloper.OPENAI,
        model_family="gpt-5",
        request_model_developer=LLMModelDeveloper.OPENAI,
        provider=provider,
        supported_execution_options=[
            ModelExecutionOptionId.FAST,
            ModelExecutionOptionId.ULTRAFAST,
        ],
        enabled_execution_options=[enabled],
    )

    native_request = prepared.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert native_request.options["service_tier"] == service_tier


async def test_tool_search_activation_updates_the_next_prepared_call() -> None:
    """Hide deferred tools until search and retain immutable call snapshots."""
    toolkit = _DeferredToolkit(["probe", "other"])
    store = _ToolWorkingSetStore()
    execution = _Execution()
    adapter = _agent_engine_adapter(
        tool_working_set_store=store,
        execution_factory=_capture_execution_factory(execution),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[
            ToolkitBinding(
                toolkit=toolkit,
                slug="service",
                base_slug="service",
                use_prefix=True,
                toolkit_type="github",
            )
        ],
        model="gpt-5.1",
        credential_kwargs={"api_key": "test"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=True,
        auto_compaction_threshold_tokens=None,
        inference_state=None,
        compaction_provider_integration_id=None,
    )
    _ = [
        emit
        async for emit in adapter.run(
            request,
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    assert execution.prepared_model_call is not None
    first_prepared = execution.prepared_model_call
    first_request = first_prepared.native_request
    assert isinstance(first_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in first_request.tools] == ["tool_search"]

    hidden_result = await first_prepared.tool_executor.execute(
        ClientToolCallPayload(
            call_id="hidden-1",
            name="service__probe",
            arguments="{}",
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )
    assert hidden_result.status == "failed"
    assert (await store.load("agent-1", "session-1")).tool_names == []

    search_result = await first_prepared.tool_executor.execute(
        ClientToolCallPayload(
            call_id="search-1",
            name="tool_search",
            arguments='{"query":"probe operation","limit":1}',
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )
    assert search_result.status == "completed"

    toolkit.tool_names.append("new_operation")
    stale_result = await first_prepared.tool_executor.execute(
        ClientToolCallPayload(
            call_id="stale-1",
            name="service__new_operation",
            arguments="{}",
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )
    assert stale_result.status == "failed"

    assert execution.model_call_preparer is not None
    second_prepared = await execution.model_call_preparer(
        transcript=[],
        model="gpt-5.1",
    )
    second_request = second_prepared.native_request
    assert isinstance(second_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in second_request.tools] == [
        "service__probe",
        "tool_search",
    ]

    await store.activate("agent-1", "session-1", ["service__other"])
    invoked = await second_prepared.tool_executor.execute(
        ClientToolCallPayload(
            call_id="probe-1",
            name="service__probe",
            arguments="{}",
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )
    state = await store.load("agent-1", "session-1")

    assert invoked.status == "completed"
    assert state.tool_names[:2] == ["service__probe", "service__other"]


async def test_runtime_provider_adds_run_tool_to_file_as_direct_tool() -> None:
    """Add the Runtime-owned higher-order Tool to the prepared model call."""
    execution = _Execution()
    adapter = _agent_engine_adapter(
        execution_factory=_capture_execution_factory(execution),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[
            ToolkitBinding(
                toolkit=_RunToolProviderToolkit(),
                slug="runtime",
                base_slug="runtime",
                use_prefix=False,
                toolkit_type=None,
            )
        ],
        model="gpt-5.1",
        credential_kwargs={"api_key": "test"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        compaction_provider_integration_id=None,
        inference_state=None,
    )

    _ = [emit async for emit in adapter.run(request, _run_context())]

    prepared = execution.prepared_model_call
    assert prepared is not None
    native_request = prepared.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert [tool["name"] for tool in native_request.tools] == [
        RUN_TOOL_TO_FILE_NAME,
        "target",
    ]


async def _prepare_profiled_model_call(
    *,
    model_identifier: str,
    model_developer: LLMModelDeveloper,
    model_family: str,
    request_model_developer: LLMModelDeveloper | None,
    provider: LLMProvider,
    supported_execution_options: list[ModelExecutionOptionId] | None = None,
    enabled_execution_options: list[ModelExecutionOptionId] | None = None,
) -> PreparedModelCall[NativeRequestInspection]:
    """Prepare one call from a normalized selected-model snapshot."""
    execution = _Execution()
    adapter = _agent_engine_adapter(
        execution_factory=_capture_execution_factory(execution),
    )
    selection = make_test_model_selection(
        model_identifier=model_identifier,
        model_developer=model_developer,
    ).model_copy(
        update={
            "model_family": model_family,
            "supported_execution_options": supported_execution_options or [],
        }
    )
    inference_state = SessionInferenceState(
        enabled_execution_options=enabled_execution_options or [],
        model_target_label="default",
        model_selection=selection,
        model_settings=make_test_model_settings(),
        reasoning_effort=None,
        effective_context_window_tokens=128_000,
        effective_auto_compaction_threshold_tokens=102_400,
        resolved_at=datetime.datetime.now(datetime.UTC),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=enabled_execution_options or [],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[
            ToolkitBinding(
                toolkit=_ProfiledCandidateToolkit(),
                slug="profiled",
                base_slug="profiled",
                use_prefix=False,
                toolkit_type=None,
            )
        ],
        model=model_identifier,
        model_developer=request_model_developer,
        provider=provider,
        credential_kwargs={"api_key": "test"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=True,
        auto_compaction_threshold_tokens=None,
        inference_state=inference_state,
        compaction_provider_integration_id=None,
    )

    _ = [emit async for emit in adapter.run(request, _run_context())]

    if execution.prepared_model_call is None:
        raise AssertionError("model call was not prepared")
    return execution.prepared_model_call


def _valid_png_base64() -> str:
    """Return one deterministic valid PNG payload."""
    body = BytesIO()
    Image.new("RGB", (1, 1), color=(255, 0, 0)).save(body, format="PNG")
    return base64.b64encode(body.getvalue()).decode()


class _RefreshingImagineClient(XaiImagineClient):
    """Record credentials and reject the known stale token."""

    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens

    async def generate(
        self,
        request: XaiImagineRequest,
        *,
        access_token: str,
    ) -> str:
        """Reject the old token and return one deterministic image otherwise."""
        del request
        self.tokens.append(access_token)
        if access_token == "old-access-token":
            raise XaiImagineAuthenticationError(
                "xAI Imagine rejected the integration credential."
            )
        return _valid_png_base64()


def _refreshing_imagine_client_factory(tokens: list[str]) -> XaiImagineClientFactory:
    """Return a factory sharing one assertion-visible credential log."""

    @asynccontextmanager
    async def create() -> AsyncIterator[XaiImagineClient]:
        yield _RefreshingImagineClient(tokens)

    return create


def _xai_oauth_inference_state() -> SessionInferenceState:
    """Return xAI OAuth inference state with a selected integration identity."""
    return SessionInferenceState(
        enabled_execution_options=[],
        model_target_label="planning",
        model_selection=make_test_model_selection(
            integration_id="integration-1",
            provider=LLMProvider.XAI_OAUTH,
            model_identifier="grok-4",
            model_developer=LLMModelDeveloper.XAI,
        ),
        model_settings=make_test_model_settings(),
        reasoning_effort=None,
        effective_context_window_tokens=128_000,
        effective_auto_compaction_threshold_tokens=102_400,
        resolved_at=datetime.datetime.now(datetime.UTC),
    )


@pytest.mark.parametrize("image_enabled", [True, False])
@pytest.mark.parametrize(
    ("provider", "base_url", "model_config"),
    [
        (LLMProvider.OPENAI, None, {"model": "gpt-image-2.5-flare"}),
        (LLMProvider.CHATGPT_OAUTH, CHATGPT_OAUTH_BACKEND_BASE_URL, {}),
        (LLMProvider.GOOGLE_GEMINI, None, {}),
    ],
)
async def test_imagegen_skill_follows_prepared_image_capability(
    provider: LLMProvider,
    base_url: str | None,
    model_config: dict[str, str],
    image_enabled: bool,
) -> None:
    """Bind the managed Skill only to requests with the actual image tool."""
    snapshot = await ReleaseVfsCatalog().snapshot([GLOBAL_RELEASE_SOURCE])
    projection = make_vfs_projection(snapshot.revisions)
    toolkit = SkillToolkit(
        store=_SkillStore(SkillProjectionState()),
        projection_service=None,
        vfs_projection_service=_VfsService(projection),
        agent_id="agent-1",
        session_id="session-1",
    )
    execution = _Execution()
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        execution_factory=_capture_execution_factory(execution),
    )
    credential_kwargs: dict[str, object] = {"api_key": "private-key"}
    if base_url is not None:
        credential_kwargs["base_url"] = base_url
        credential_kwargs["extra_headers"] = {"ChatGPT-Account-Id": "account-1"}

    hosted = provider == LLMProvider.GOOGLE_GEMINI
    tool_specs = [
        *(
            [BuiltinToolSpec(name="image_generation", config=model_config)]
            if image_enabled
            else []
        ),
        *([] if hosted else [BuiltinToolSpec(name="web_search", config={})]),
    ]
    _ = [
        emit
        async for emit in adapter.run(
            RunRequest(
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[ToolkitBinding(toolkit, "skill", "skill", False)],
                provider=provider,
                model="gemini-3-pro-image-preview" if hosted else "gpt-5.6-luna",
                model_developer=LLMModelDeveloper.GOOGLE if hosted else None,
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True),
                    built_in_tools=ModelBuiltInToolCapabilities(
                        supported=["image_generation", "web_search"]
                    ),
                ),
                credential_kwargs=credential_kwargs,
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
                builtin_tools=tool_specs,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    assert execution.prepared_model_call is not None
    prepared_request = execution.prepared_model_call.native_request
    if hosted:
        assert isinstance(prepared_request, PydanticAIRequest)
        assert bool(prepared_request.parameters.native_tools) == image_enabled
        assert not any(
            tool.name == "image_generation"
            for tool in prepared_request.parameters.function_tools
        )
    else:
        assert isinstance(prepared_request, OpenAIResponsesRequest)
        assert image_enabled == any(
            tool.get("type") == "function" and tool.get("name") == "image_generation"
            for tool in prepared_request.tools
        )
        assert any(tool.get("type") == "web_search" for tool in prepared_request.tools)
        assert not any(
            tool.get("type") == "image_generation" for tool in prepared_request.tools
        )
    analysis = execution.prepared_model_call.system_prompt_analysis
    assert analysis is not None and analysis.final_prompt is not None
    assert (IMAGEGEN_SKILL_URI in analysis.final_prompt.content) == image_enabled
    call = ClientToolCallPayload(
        call_id="load-imagegen",
        name="load_skill",
        arguments=json.dumps({"skill_path": IMAGEGEN_SKILL_URI}),
        wire_dialect="json_function",
        native_artifact=_artifact({"type": "function_call"}),
    )
    loader_result = await execution.prepared_model_call.tool_executor.execute(call)
    assert loader_result.status == ("completed" if image_enabled else "failed")
    assert (
        "num_last_images_to_include" in loader_result.model_dump_json()
    ) == image_enabled
    if image_enabled:
        preparer = execution.model_call_preparer
        assert preparer is not None
        original = tool_specs[:]
        tool_specs[:] = [spec for spec in original if spec.name != "image_generation"]
        hidden = await preparer(transcript=[], model=prepared_request.model)
        hidden_analysis = hidden.system_prompt_analysis
        assert hidden_analysis is not None and hidden_analysis.final_prompt is not None
        assert IMAGEGEN_SKILL_URI not in hidden_analysis.final_prompt.content
        assert (await hidden.tool_executor.execute(call)).status == "failed"
        tool_specs[:] = original
        restored = await preparer(transcript=[], model=prepared_request.model)
        restored_analysis = restored.system_prompt_analysis
        assert (
            restored_analysis is not None and restored_analysis.final_prompt is not None
        )
        assert IMAGEGEN_SKILL_URI in restored_analysis.final_prompt.content
        assert (await restored.tool_executor.execute(call)).status == "completed"


class _SDKWireBuiltinExecution(_Execution):
    """Exercise EngineAdapter's actual preparer and its official SDK transport."""

    def __init__(
        self,
        *,
        adapter: OpenAIResponsesModelAdapter,
        watchdog: ModelStreamWatchdog,
    ) -> None:
        super().__init__()
        self.adapter = adapter
        self.watchdog = watchdog

    async def run(
        self,
        request: AgentRunExecutionRequest,
        *,
        check_stop: CheckStop | None = None,
        poll_input_events: object = None,
    ) -> AgentRunStatus:
        await super().run(
            request,
            check_stop=check_stop,
            poll_input_events=poll_input_events,
        )
        assert self.prepared_model_call is not None
        native = self.prepared_model_call.native_request
        assert isinstance(native, OpenAIResponsesRequest)
        events = [
            event
            async for event in self.adapter.stream(
                native,
                watchdog=self.watchdog,
                timeout_policy=self.watchdog.resolve_policy(
                    provider="openai",
                    model=native.model,
                    inference_profile=None,
                ),
                call_context=ModelStreamCallContext(
                    call_kind="sampling",
                    provider="openai",
                    provider_integration_id=None,
                    model=native.model,
                    session_id="session-1",
                    run_id=request.run_id,
                    attempt_number=None,
                    check_stop=check_stop,
                ),
            )
        ]
        assert len(events) == 1
        return AgentRunStatus.COMPLETED


@pytest.mark.parametrize(
    ("tool", "state", "effort", "default_none", "allowed"),
    [
        ("web_search", "conditional", "none", False, True),
        ("web_search", "conditional", "high", False, False),
        ("web_search", "conditional", None, False, False),
        ("web_search", "conditional", None, True, True),
        ("web_search", "unknown", "none", False, False),
        ("image_generation", "supported", None, False, True),
        ("image_generation", "conditional", "none", False, True),
        ("image_generation", "conditional", "high", False, False),
        ("image_generation", "unknown", "none", False, False),
    ],
)
async def test_actual_engine_builtin_admission_and_condition_gate_before_sdk_wire(
    tool: Literal["web_search", "image_generation"],
    state: Literal["supported", "conditional", "unknown"],
    effort: Literal["none", "high"] | None,
    default_none: bool,
    allowed: bool,
) -> None:
    """Configuration potential reaches ownership, then actual dispatch is gated."""
    bodies: list[dict[str, object]] = []

    async def respond(wire_request: httpx2.Request) -> httpx2.Response:
        body = json.loads((await wire_request.aread()).decode())
        assert isinstance(body, dict)
        bodies.append(body)
        response = {
            "id": "resp_synthetic",
            "object": "response",
            "created_at": 1.0,
            "status": "completed",
            "model": "exact-client-image-model",
            "output": [],
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
            "error": None,
            "incomplete_details": None,
        }
        event = {
            "type": "response.completed",
            "sequence_number": 1,
            "response": response,
        }
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
            request=wire_request,
        )

    def client_factory(
        *, config: OpenAIResponsesClientConfig
    ) -> OpenAISDKResponsesClient:
        del config
        return OpenAISDKResponsesClient(
            AsyncOpenAI(
                api_key="synthetic-test-key",
                base_url="https://provider.example/v1",
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            ),
            websocket_headers=None,
        )

    def execution_factory(
        *,
        model_call_preparer: ModelCallPreparer[NativeRequestInspection],
        model_adapter: object,
        model_stream_watchdog: ModelStreamWatchdog,
        **kwargs: object,
    ) -> _SDKWireBuiltinExecution:
        del kwargs
        assert isinstance(model_adapter, OpenAIResponsesModelAdapter)
        execution = _SDKWireBuiltinExecution(
            adapter=model_adapter,
            watchdog=model_stream_watchdog,
        )
        execution.model_call_preparer = model_call_preparer
        return execution

    caps = project_capabilities(
        provider=LLMProvider.OPENAI,
        exact_model="exact-client-image-model",
        source_model=None,
        model_developer=None,
        evidence=ProviderCapabilityEvidence(
            function_calling=CatalogFact(state="value", value=True),
            reasoning=CatalogFact(state="value", value=True),
            reasoning_efforts=CatalogFact(
                state="value",
                value=(ModelReasoningEffort.NONE, ModelReasoningEffort.HIGH),
            ),
            default_reasoning_effort=CatalogFact(
                state="value" if default_none else "absent",
                value=ModelReasoningEffort.NONE if default_none else None,
            ),
            client_image_generation=CatalogFact(state="value", value=True),
            hosted_image_generation=CatalogFact(state="value", value=False),
        ),
    )
    caps.built_in_tools.supported = [tool] if state != "unknown" else []
    caps.request_constraints = ModelRequestConstraints(
        known_default="none" if default_none else None,
        feature_conditions=(
            ModelFeatureCondition(
                feature=ModelCapabilityFeature.IMAGE_GENERATION
                if tool == "image_generation"
                else ModelCapabilityFeature.WEB_SEARCH,
                reasoning_efforts=("none",),
                function_tools=tool == "image_generation",
            ),
        )
        if state == "conditional"
        else (),
    )
    adapter = _agent_engine_adapter(execution_factory=execution_factory)
    adapter.sdk_factories = dataclasses.replace(
        adapter.sdk_factories,
        openai_responses=client_factory,
    )
    request = RunRequest(
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[
            ToolkitBinding(
                toolkit=_PromptHookToolkit(),
                slug="prompt",
                base_slug="prompt",
                use_prefix=False,
                toolkit_type=None,
            )
        ]
        if tool == "web_search"
        else [],
        provider=LLMProvider.OPENAI,
        model="exact-client-image-model",
        model_capabilities=caps,
        reasoning_effort=effort,
        credential_kwargs={"api_key": "synthetic-test-key"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        inference_state=None,
        compaction_provider_integration_id=None,
        builtin_tools=[BuiltinToolSpec(name=tool, config={})],
    )
    if not allowed:
        with pytest.raises(ValueError, match="Required builtin tool is not supported"):
            _ = [emit async for emit in adapter.run(request, _run_context())]
        assert bodies == []
        return
    _ = [emit async for emit in adapter.run(request, _run_context())]
    assert len(bodies) == 1
    tools = bodies[0]["tools"]
    assert isinstance(tools, list)
    if tool == "image_generation":
        assert any(
            isinstance(t, dict)
            and t.get("type") == "function"
            and t.get("name") == tool
            for t in tools
        )
        assert not any(
            isinstance(t, dict) and t.get("type") == "image_generation" for t in tools
        )
    else:
        assert any(isinstance(t, dict) and t.get("type") == "web_search" for t in tools)
    if effort is None:
        assert "reasoning" not in bodies[0]


async def test_xai_image_generation_is_bound_as_client_function_tool(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lower repaired catalog capabilities to client Imagine and native search."""
    caplog.set_level("INFO", logger=engine_adapter_module.__name__)
    execution = _Execution()
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        execution_factory=_capture_execution_factory(execution),
    )
    source = make_test_source(
        make_test_source_payload(
            {
                "xai/grok-4": {
                    "litellm_provider": "xai",
                    "supports_web_search": True,
                    "supports_function_calling": True,
                    "mode": "chat",
                }
            }
        )
    )
    [entry] = project_integration_replacement_entries(
        integration_id="integration",
        provider=LLMProvider.XAI,
        candidates=[
            _candidate_from_xai_api_key_model(
                model_id="grok-4",
                created=0,
                extra=None,
                fetched_at=datetime.datetime(2026, 10, 2, tzinfo=datetime.UTC),
            )
        ],
        source=source,
        provider_listing_source="xai:developer_models",
    )

    _ = [
        emit
        async for emit in adapter.run(
            RunRequest(
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                provider=LLMProvider.XAI,
                model="grok-4",
                model_capabilities=ModelCapabilities.model_validate(
                    entry.normalized_capabilities
                ),
                credential_kwargs={"api_key": "xai-api-key"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
                builtin_tools=[
                    BuiltinToolSpec(name="image_generation", config={}),
                    BuiltinToolSpec(name="web_search", config={}),
                ],
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    assert execution.prepared_model_call is not None
    prepared_request = execution.prepared_model_call.native_request
    assert isinstance(prepared_request, PydanticAIRequest)
    assert [tool.name for tool in prepared_request.parameters.function_tools] == [
        "image_generation"
    ]
    assert prepared_request.parameters.native_tools == []
    assert prepared_request.settings.get("openai_native_tools") == [
        {"type": "web_search"}
    ]
    projection_record = next(
        record
        for record in caplog.records
        if record.getMessage() == "Projected client tools for model compatibility"
    )
    projection_fields = vars(projection_record)
    assert projection_fields["candidate_tool_count"] == 1
    assert projection_fields["projected_tool_count"] == 1


async def test_xai_oauth_refresh_updates_later_model_turn_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reuse a forced-refresh token for later model calls and tool bindings."""
    tokens: list[str] = []
    execution = _Execution()
    integration_repository = AsyncMock(spec=LLMProviderIntegrationRepository)
    integration_repository.get_by_id_with_secrets.return_value = SimpleNamespace(
        workspace_id="workspace-1",
        provider=LLMProvider.XAI_OAUTH,
    )

    async def refresh_tokens(**_kwargs: object) -> object:
        return Success(
            SimpleNamespace(
                secrets=XaiOAuthSecrets(
                    access_token="new-access-token",
                    refresh_token="refresh-token",
                    id_token=None,
                    expires_at=datetime.datetime.now(datetime.UTC)
                    + datetime.timedelta(hours=1),
                )
            )
        )

    monkeypatch.setattr(
        engine_adapter_module,
        "refresh_runtime_tokens",
        refresh_tokens,
    )
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        execution_factory=_capture_execution_factory(execution),
        integration_repository=integration_repository,
        xai_imagine_client_factory=_refreshing_imagine_client_factory(tokens),
    )
    request = RunRequest(
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[],
        provider=LLMProvider.XAI_OAUTH,
        model="xai/grok-4",
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True),
            built_in_tools=ModelBuiltInToolCapabilities(supported=["image_generation"]),
        ),
        credential_kwargs={"api_key": "old-access-token"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        inference_state=_xai_oauth_inference_state(),
        compaction_provider_integration_id=None,
        builtin_tools=[BuiltinToolSpec(name="image_generation", config={})],
    )

    _ = [emit async for emit in adapter.run(request, _run_context())]

    assert execution.prepared_model_call is not None
    first_result = await execution.prepared_model_call.tool_executor.execute(
        ClientToolCallPayload(
            call_id="call-1",
            name="image_generation",
            arguments='{"prompt":"First image"}',
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )
    assert first_result.status == "completed"
    assert request.credential_kwargs["api_key"] == "new-access-token"
    assert execution.model_call_preparer is not None
    second_prepared = await execution.model_call_preparer(
        transcript=[],
        model="xai/grok-4",
    )
    second_request = second_prepared.native_request
    assert isinstance(second_request, PydanticAIRequest)
    assert "new-access-token" not in str(second_request)
    assert request.credential_kwargs["api_key"] == "new-access-token"

    second_result = await second_prepared.tool_executor.execute(
        ClientToolCallPayload(
            call_id="call-2",
            name="image_generation",
            arguments='{"prompt":"Second image"}',
            native_artifact=_artifact({"type": "function_call"}),
            wire_dialect="json_function",
        )
    )

    assert second_result.status == "completed"
    assert tokens == ["old-access-token", "new-access-token", "new-access-token"]


@pytest.mark.parametrize(
    ("refresh_error", "expected_message"),
    [
        (
            ProviderRejected(reason="rejected"),
            "xAI OAuth reconnect is required for image generation.",
        ),
        (
            ProviderEntitlementDenied(reason="denied"),
            "xAI Imagine access is not permitted for this account.",
        ),
        (
            ProviderUnavailable(reason="unavailable"),
            "xAI OAuth is temporarily unavailable. Try again later.",
        ),
    ],
)
async def test_xai_oauth_refresh_preserves_failure_classification(
    monkeypatch: pytest.MonkeyPatch,
    refresh_error: ProviderRejected | ProviderEntitlementDenied | ProviderUnavailable,
    expected_message: str,
) -> None:
    """Keep forced-refresh credential, entitlement, and outage errors distinct."""
    integration_repository = AsyncMock(spec=LLMProviderIntegrationRepository)
    integration_repository.get_by_id_with_secrets.return_value = SimpleNamespace(
        workspace_id="workspace-1",
        provider=LLMProvider.XAI_OAUTH,
    )

    async def refresh_tokens(**_kwargs: object) -> object:
        return Failure(refresh_error)

    monkeypatch.setattr(
        engine_adapter_module,
        "refresh_runtime_tokens",
        refresh_tokens,
    )
    adapter = _agent_engine_adapter(
        integration_repository=integration_repository,
        xai_imagine_client_factory=_refreshing_imagine_client_factory([]),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=None,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[],
        provider=LLMProvider.XAI_OAUTH,
        model="xai/grok-4",
        credential_kwargs={"api_key": "old-access-token"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        inference_state=_xai_oauth_inference_state(),
        compaction_provider_integration_id=None,
    )
    tool = adapter._xai_image_generation_tool(
        request
    )  # Verify forced-refresh error mapping.

    with pytest.raises(FunctionToolError, match=expected_message):
        await tool.handler('{"prompt":"Image"}')


async def test_adapter_yields_model_output_before_run_completion() -> None:
    """Adapter yields output sink emit even before execution completes."""
    done = asyncio.Event()
    execution = _StreamingExecution(done)
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=_StreamingExecutionFactory(execution),
    )

    stream = adapter.run(
        RunRequest(
            model_capabilities=ModelCapabilities(
                tool_calling=ModelToolCallingCapabilities(supported=True)
            ),
            top_k=None,
            model_assembly_metadata=None,
            compaction_candidate=make_test_model_candidate(),
            enabled_execution_options=[],
            session_id="session-1",
            user_messages=[],
            agent_prompt=None,
            toolkits=[],
            model="gpt-5.1",
            credential_kwargs={"api_key": "test"},
            workspace_id="workspace-1",
            agent_id="agent-1",
            tool_search_enabled=False,
            auto_compaction_threshold_tokens=None,
            inference_state=None,
            compaction_provider_integration_id=None,
        ),
        RunContext(
            model_operation_completion=None,
            owner_generation=1,
            tool_admission_barrier=_OpenToolAdmissionBarrier(),
            turn_action_bridge_boundary=TurnActionBridgeBoundary(),
            model_transport_state=InMemoryModelTransportState(websocket_enabled=False),
            run_id="0" * 32,
            publish_event=_noop_publish,
        ),
    )

    first = await asyncio.wait_for(anext(stream), timeout=1)
    assert isinstance(first.event, Event)
    assert first.event.kind == EventKind.CLIENT_TOOL_CALL
    done.set()
    rest = [emit async for emit in stream]
    assert isinstance(_events(rest)[-1], RunComplete)


async def test_adapter_forwards_user_stop_cancellation_to_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagate adapter consumer user stop cancellation to execution task."""
    second_get_started = asyncio.Event()
    second_get_finished = asyncio.Event()
    getter_tasks: list[asyncio.Task[object]] = []
    original_get = engine_adapter_module._AsyncEventEmitQueue.get

    async def observe_get(self: engine_adapter_module._AsyncEventEmitQueue) -> Emit:
        task = asyncio.current_task()
        assert task is not None
        getter_tasks.append(task)
        second = len(getter_tasks) == 2
        if second:
            second_get_started.set()
        try:
            return await original_get(self)
        finally:
            if second:
                second_get_finished.set()

    monkeypatch.setattr(engine_adapter_module._AsyncEventEmitQueue, "get", observe_get)
    done = asyncio.Event()
    execution = _StreamingExecution(done)
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=_StreamingExecutionFactory(execution),
    )
    emitted = asyncio.Event()

    async def consume() -> None:
        """Receive external cancellation while consuming adapter stream."""
        async for _emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt="agent prompt",
                toolkits=[],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        ):
            emitted.set()

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(second_get_started.wait(), timeout=1)
        assert len(getter_tasks) == 2
        assert not second_get_finished.is_set()
        task.cancel(USER_STOP_CANCEL_MESSAGE)
        with pytest.raises(asyncio.CancelledError) as raised:
            await task
        assert raised.value.args == (USER_STOP_CANCEL_MESSAGE,)
        assert execution.cancel_args == (USER_STOP_CANCEL_MESSAGE,)
        assert second_get_finished.is_set()
        assert all(getter.done() for getter in getter_tasks)
    finally:
        if not task.done():
            task.cancel(USER_STOP_CANCEL_MESSAGE)
        await asyncio.gather(task, return_exceptions=True)
        for getter in getter_tasks:
            if not getter.done():
                getter.cancel()
        await asyncio.gather(*getter_tasks, return_exceptions=True)


async def test_adapter_drains_run_task_on_stream_close() -> None:
    """When consumer closes stream, wait until execution task cancellation finishes."""
    done = asyncio.Event()
    execution = _StreamingExecution(done)
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=_StreamingExecutionFactory(execution),
    )

    stream = adapter.run(
        RunRequest(
            model_capabilities=ModelCapabilities(
                tool_calling=ModelToolCallingCapabilities(supported=True)
            ),
            top_k=None,
            model_assembly_metadata=None,
            compaction_candidate=make_test_model_candidate(),
            enabled_execution_options=[],
            session_id="session-1",
            user_messages=[],
            agent_prompt=None,
            toolkits=[],
            model="gpt-5.1",
            credential_kwargs={"api_key": "test"},
            workspace_id="workspace-1",
            agent_id="agent-1",
            tool_search_enabled=False,
            auto_compaction_threshold_tokens=None,
            inference_state=None,
            compaction_provider_integration_id=None,
        ),
        RunContext(
            model_operation_completion=None,
            owner_generation=1,
            tool_admission_barrier=_OpenToolAdmissionBarrier(),
            turn_action_bridge_boundary=TurnActionBridgeBoundary(),
            model_transport_state=InMemoryModelTransportState(websocket_enabled=False),
            run_id="0" * 32,
            publish_event=_noop_publish,
        ),
    )
    assert isinstance(stream, AsyncGenerator)

    _ = await asyncio.wait_for(anext(stream), timeout=1)
    await stream.aclose()

    assert execution.cancelled.is_set()


async def test_event_engine_adapter_includes_turn_start_injected_prompts() -> None:
    """Turn start hook prompt is included in system prompt."""
    execution = _Execution()
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=_capture_execution_factory(execution),
    )

    _ = [
        emit
        async for emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt="agent prompt",
                toolkits=[ToolkitBinding(_PromptHookToolkit(), "hooks", "hooks", True)],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    assert execution.prepared_model_call is not None
    native_request = execution.prepared_model_call.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert native_request.options.get("instructions") == (
        "## Agent prompt\n\nagent prompt\n\n"
        "## Static toolkit prompt: hooks\n\ntool prompt\n\n"
        "## Turn injected prompt from hooks\n\nvisible prompt\n\n"
        "## Turn injected prompt from hooks\n\nhidden prompt"
    )


async def test_adapter_propagates_user_visible_model_call_error() -> None:
    """User-visible model errors bubble to the worker retry boundary."""
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        transcript_repo=_TranscriptRepo([]),
        execution_factory=lambda **kwargs: _FailingExecution(),
    )

    emits: list[Emit] = []
    with pytest.raises(ModelCallError, match="Missing scopes"):
        async for emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        ):
            emits.append(emit)

    assert not any(
        isinstance(event, Event) and event.kind == EventKind.SYSTEM_ERROR
        for event in _events(emits)
    )


async def test_save_error_message_fences_stale_owner_generation() -> None:
    """A superseded worker cannot append a stale durable error Event."""
    session = _Session()
    session.owner_generation = 2
    transcript_repo = _TranscriptRepo([])
    adapter = _agent_engine_adapter(
        session_manager=lambda: _SessionContext(session),
        transcript_repo=transcript_repo,
    )

    with pytest.raises(CanonicalExecutionOwnerGenerationStaleError):
        await adapter.save_error_message(
            "session-1",
            "An internal error occurred.",
            owner_generation=1,
        )

    assert transcript_repo._events == []


async def test_save_error_message_appends_for_current_owner_generation() -> None:
    """The current worker persists its error Event through the owner-bound scope."""
    session = _Session()
    session.owner_generation = 2
    transcript_repo = _TranscriptRepo([])
    adapter = _agent_engine_adapter(
        session_manager=lambda: _SessionContext(session),
        transcript_repo=transcript_repo,
    )

    event = await adapter.save_error_message(
        "session-1",
        "An internal error occurred.",
        owner_generation=2,
    )

    assert event.kind is EventKind.SYSTEM_ERROR
    assert transcript_repo._events == [event]


async def test_model_kwargs_routes_chatgpt_oauth_to_backend_api() -> None:
    """ChatGPT OAuth calls chatgpt backend-api/codex endpoint."""
    execution = _Execution()
    captured: dict[str, object] = {}

    def factory(
        *,
        model_call_preparer: ModelCallPreparer[NativeRequestInspection],
        **kwargs: object,
    ) -> _Execution:
        captured.update(kwargs)
        execution.model_call_preparer = model_call_preparer
        return execution

    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=factory,
    )

    _ = [
        emit
        async for emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                provider=LLMProvider.CHATGPT_OAUTH,
                model="gpt-5.1-codex",
                credential_kwargs={
                    "api_key": "access-token",
                    "base_url": CHATGPT_OAUTH_BACKEND_BASE_URL,
                },
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]
    assert execution.prepared_model_call is not None
    native_request = execution.prepared_model_call.native_request
    assert isinstance(native_request, OpenAIResponsesRequest)
    assert native_request.options.get("store") is False
    assert native_request.options.get("instructions") == "You are a helpful assistant."
    assert "api_key" not in native_request.options
    assert "base_url" not in native_request.options
    model_adapter = captured["model_adapter"]
    assert isinstance(model_adapter, OpenAIResponsesModelAdapter)
    assert model_adapter.continuation_planner is None
    assert isinstance(model_adapter.client, OpenAISDKResponsesClient)
    assert model_adapter.client.websocket_headers == {
        "session-id": "session-1",
        "thread-id": "session-1",
        "x-client-request-id": "session-1",
    }
    assert "extra_headers" not in native_request.options


async def test_openrouter_model_binding_keeps_responses_and_exact_model_id() -> None:
    """Credentials belong to the Responses model factory, not logical messages."""
    execution = _Execution()
    captured: dict[str, object] = {}

    def factory(
        *,
        model_call_preparer: ModelCallPreparer[NativeRequestInspection],
        **kwargs: object,
    ) -> _Execution:
        captured.update(kwargs)
        execution.model_call_preparer = model_call_preparer
        return execution

    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        execution_factory=factory,
    )

    _ = [
        emit
        async for emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                provider=LLMProvider.OPENROUTER,
                model="anthropic/claude-sonnet-4.6",
                model_developer=LLMModelDeveloper.ANTHROPIC,
                credential_kwargs={
                    "api_key": "openrouter-test-key",
                    "base_url": OPENROUTER_API_BASE_URL,
                    "extra_headers": {
                        "X-OpenRouter-Title": OPENROUTER_APP_TITLE,
                    },
                },
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    assert execution.prepared_model_call is not None
    native_request = execution.prepared_model_call.native_request
    assert isinstance(native_request, PydanticAIRequest)
    assert native_request.model == "anthropic/claude-sonnet-4.6"
    assert "openrouter-test-key" not in str(native_request)
    model_adapter = captured["model_adapter"]
    assert isinstance(model_adapter, PydanticAIModelAdapter)
    assert model_adapter.factory.provider is LLMProvider.OPENROUTER
    assert model_adapter.factory.credential_kwargs == {
        "api_key": "openrouter-test-key",
        "base_url": OPENROUTER_API_BASE_URL,
        "extra_headers": {"X-OpenRouter-Title": OPENROUTER_APP_TITLE},
    }


async def test_adapter_wires_event_filters_and_session_head_repo() -> None:
    """Production assembly injects filters, head lookup, and compaction reset."""
    captured: dict[str, object] = {}
    store = _ToolWorkingSetStore()
    store.states[("agent-1", "session-1")] = ToolWorkingSetState(
        tool_names=["service__probe"]
    )

    def factory(**kwargs: object) -> _Execution:
        captured.update(kwargs)
        return _Execution()

    session_head_repo = _EventSessionHeadRepo(None)
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        tool_working_set_store=store,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        session_head_repo=session_head_repo,
        execution_factory=factory,
    )

    _ = [
        emit
        async for emit in adapter.run(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
                max_output_tokens=123,
                max_input_tokens=64_000,
                compaction_max_input_tokens=32_000,
            ),
            RunContext(
                model_operation_completion=None,
                owner_generation=1,
                tool_admission_barrier=_OpenToolAdmissionBarrier(),
                turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                model_transport_state=InMemoryModelTransportState(
                    websocket_enabled=False
                ),
                run_id="0" * 32,
                publish_event=_noop_publish,
            ),
        )
    ]

    input_operation_repository = captured["model_input_operation_repository"]
    assert isinstance(input_operation_repository, EngineModelInputOperationRepository)
    input_projection_repository = input_operation_repository.input_projection_repository
    auto_compaction_filter = captured["auto_compaction_filter"]
    post_lower_filter = captured["post_lower_filter"]
    assert isinstance(input_projection_repository, EngineInputProjectionRepository)
    assert isinstance(auto_compaction_filter, EventAutoCompactionFilter)
    assert isinstance(post_lower_filter, PostLowerFilterPipeline)
    assert isinstance(
        input_projection_repository.exchange_file_repository,
        ExchangeFileRepository,
    )
    assert isinstance(
        input_projection_repository.model_file_repository,
        ModelFileRepository,
    )
    assert isinstance(
        input_projection_repository.transcript_repository,
        EventTranscriptRepository,
    )
    assert [item.__class__.__name__ for item in post_lower_filter.filters] == [
        "NativeRequestSizeGuard",
    ]
    assert input_operation_repository.session_head_repository is session_head_repo
    output_operation_repository = captured["output_operation_repository"]
    assert isinstance(output_operation_repository, EngineOutputOperationRepository)
    assert isinstance(
        output_operation_repository.system_prompt_repository,
        AgentSessionSystemPromptSnapshotRepository,
    )
    model_adapter = captured["model_adapter"]
    assert isinstance(model_adapter, OpenAIResponsesModelAdapter)
    assert isinstance(
        model_adapter.continuation_planner,
        ResponsesContinuationPlanner,
    )
    assert auto_compaction_filter.commit_context == CompactionCommitContext(
        workspace_id="workspace-1",
        agent_id="agent-1",
        run_id="0" * 32,
        owner_generation=1,
        settle_model_operation=False,
    )


async def test_manual_compact_runs_append_only_event_compactor() -> None:
    """Manual compact runs event compactor from transcript head."""
    transcript_event = Event(
        id="1" * 32,
        session_id="session-1",
        kind=EventKind.USER_MESSAGE,
        payload=UserMessagePayload(sender_user_id=None, content="old request"),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    transcript_repo = _TranscriptRepo([transcript_event])
    compactor = _Compactor()
    store = _ToolWorkingSetStore()
    store.states[("agent-1", "session-1")] = ToolWorkingSetState(
        tool_names=["service__probe"]
    )
    captured_prompts: dict[str, str] = {}
    prepared_requests: list[RunRequest] = []
    summary_context = _run_context()

    async def prepare_compaction_request(request: RunRequest) -> RunRequest:
        """Replace the compaction route before summary dispatch."""
        prepared_requests.append(request)
        return dataclasses.replace(
            request,
            compaction_provider=LLMProvider.ANTHROPIC,
            compaction_provider_integration_id="integration-prepared",
            compaction_model="claude-prepared",
            compaction_credential_kwargs={"api_key": "prepared"},
            compaction_max_input_tokens=8_000,
            compaction_candidate=SelectableModelCandidate(
                model_selection=make_test_model_selection(
                    provider=LLMProvider.ANTHROPIC,
                    model_identifier="claude-prepared",
                    integration_id="integration-prepared",
                ),
                settings=make_test_model_settings().model_copy(
                    update={"max_output_tokens": 1600}
                ),
            ),
        )

    async def summarize(
        *,
        candidate: SelectableModelCandidate,
        transport_state: ModelTransportState,
        credential_kwargs: dict[str, object],
        effective_input_tokens: int,
        system_prompt: str,
        user_prompt: str,
        conversation_text: str,
        session_id: str | None = None,
    ) -> str:
        """Replace summary model call."""
        assert transport_state is summary_context.model_transport_state
        captured_prompts["provider"] = candidate.model_selection.provider.value
        captured_prompts["provider_integration_id"] = (
            candidate.model_selection.llm_provider_integration_id
        )
        captured_prompts["model"] = candidate.model_selection.model_identifier
        captured_prompts["api_key"] = str(credential_kwargs["api_key"])
        captured_prompts["max_output_tokens"] = str(
            candidate.settings.max_output_tokens
        )
        del session_id
        captured_prompts["system_prompt"] = system_prompt
        captured_prompts["user_prompt"] = user_prompt
        return f"summary::{conversation_text}"

    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        tool_working_set_store=store,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        session_head_repo=_EventSessionHeadRepo("1" * 32),
        transcript_repo=transcript_repo,
        compactor=compactor,
        summary_model_call=summarize,
    )

    emits = [
        emit
        async for emit in adapter.compact(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            dataclasses.replace(
                summary_context,
                prepare_compaction_request=prepare_compaction_request,
            ),
        )
    ]

    assert [emit.event.__class__.__name__ for emit in emits] == [
        "CompactionStarted",
        "CompactionComplete",
    ]
    assert transcript_repo.head_event_id == "1" * 32
    assert compactor.reason == "manual_command"
    assert compactor.summary == "summary::[User]: old request"
    assert "execution-ready handoff checkpoint" in captured_prompts["system_prompt"]
    assert "This is an internal handoff" in captured_prompts["system_prompt"]
    assert "## Relevant Files and Identifiers" in captured_prompts["user_prompt"]
    assert (
        "existing checkpoint as the previous state" in captured_prompts["user_prompt"]
    )
    assert len(prepared_requests) == 1
    assert captured_prompts["provider"] == "anthropic"
    assert captured_prompts["provider_integration_id"] == "integration-prepared"
    assert captured_prompts["model"] == "claude-prepared"
    assert captured_prompts["api_key"] == "prepared"
    assert captured_prompts["max_output_tokens"] == "1600"
    assert compactor.commit_context == CompactionCommitContext(
        workspace_id="workspace-1",
        agent_id="agent-1",
        run_id="0" * 32,
        owner_generation=1,
        settle_model_operation=False,
    )


async def test_manual_compact_runs_compaction_summary_hook() -> None:
    """Manual compaction passes summary and continuity history to hook pipeline."""
    transcript_event = Event(
        id="1" * 32,
        session_id="session-1",
        kind=EventKind.USER_MESSAGE,
        payload=UserMessagePayload(sender_user_id=None, content="old request"),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    transcript_repo = _TranscriptRepo([transcript_event])
    compactor = _Compactor()
    toolkit = _CompactionSummaryHookToolkit()

    async def summarize(
        *,
        candidate: SelectableModelCandidate,
        transport_state: ModelTransportState,
        credential_kwargs: dict[str, object],
        effective_input_tokens: int,
        system_prompt: str,
        user_prompt: str,
        conversation_text: str,
        session_id: str | None = None,
    ) -> str:
        """Return compact summary."""
        del (
            candidate,
            credential_kwargs,
            effective_input_tokens,
            system_prompt,
            user_prompt,
        )
        del conversation_text, session_id
        return "summary"

    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        session_head_repo=_EventSessionHeadRepo("1" * 32),
        transcript_repo=transcript_repo,
        compactor=compactor,
        summary_model_call=summarize,
    )

    _ = [
        emit
        async for emit in adapter.compact(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[ToolkitBinding(toolkit, "hookkit", "hookkit", True)],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
            ),
            _run_context(),
        )
    ]

    assert toolkit.context is not None
    assert toolkit.context.summary == "summary"
    assert (
        toolkit.context.continuity_history
        == "## Recent User Messages\n1. recent request"
    )
    assert toolkit.context.run_id == "0" * 32
    assert compactor.summary == "summary\n\n## Toolkit Enrichment\n- extra"


async def test_manual_compact_trims_summary_input_to_checkpoint_and_tail() -> None:
    """Manual compact limits summary input to latest checkpoint and recent tail."""
    now = datetime.datetime.now(datetime.UTC)
    transcript_events = [
        Event(
            id=f"{index:032d}",
            session_id="session-1",
            kind=kind,
            payload=payload,
            created_at=now,
        )
        for index, (kind, payload) in enumerate(
            [
                (
                    EventKind.USER_MESSAGE,
                    UserMessagePayload(
                        sender_user_id=None, content="old raw input " + ("A" * 30_000)
                    ),
                ),
                (
                    EventKind.COMPACTION_SUMMARY,
                    CompactionSummaryPayload(
                        compaction_id="checkpoint-1",
                        content="obsolete checkpoint",
                    ),
                ),
                (
                    EventKind.USER_MESSAGE,
                    UserMessagePayload(
                        sender_user_id=None,
                        content="middle raw input " + ("B" * 30_000),
                    ),
                ),
                (
                    EventKind.COMPACTION_SUMMARY,
                    CompactionSummaryPayload(
                        compaction_id="checkpoint-2",
                        content="latest checkpoint state",
                    ),
                ),
                (
                    EventKind.USER_MESSAGE,
                    UserMessagePayload(sender_user_id=None, content="recent tail one"),
                ),
                (
                    EventKind.USER_MESSAGE,
                    UserMessagePayload(sender_user_id=None, content="recent tail two"),
                ),
            ],
            start=1,
        )
    ]
    transcript_repo = _TranscriptRepo(transcript_events)
    compactor = _Compactor()
    captured: dict[str, str] = {}

    async def summarize(
        *,
        candidate: SelectableModelCandidate,
        transport_state: ModelTransportState,
        credential_kwargs: dict[str, object],
        effective_input_tokens: int,
        system_prompt: str,
        user_prompt: str,
        conversation_text: str,
        session_id: str | None = None,
    ) -> str:
        """Capture summary input."""
        del (
            candidate,
            credential_kwargs,
            effective_input_tokens,
            system_prompt,
            user_prompt,
        )
        del session_id
        captured["conversation_text"] = conversation_text
        return "summary"

    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        session_head_repo=_EventSessionHeadRepo("6" * 32),
        transcript_repo=transcript_repo,
        compactor=compactor,
        summary_model_call=summarize,
    )

    emits = [
        emit
        async for emit in adapter.compact(
            RunRequest(
                model_capabilities=ModelCapabilities(
                    tool_calling=ModelToolCallingCapabilities(supported=True)
                ),
                top_k=None,
                model_assembly_metadata=None,
                compaction_candidate=make_test_model_candidate(),
                enabled_execution_options=[],
                session_id="session-1",
                user_messages=[],
                agent_prompt=None,
                toolkits=[],
                model="gpt-5.1",
                credential_kwargs={"api_key": "test"},
                workspace_id="workspace-1",
                agent_id="agent-1",
                tool_search_enabled=False,
                auto_compaction_threshold_tokens=None,
                inference_state=None,
                compaction_provider_integration_id=None,
                max_input_tokens=12_000,
                compaction_max_input_tokens=12_000,
            ),
            _run_context(),
        )
    ]

    assert [emit.event.__class__.__name__ for emit in emits] == [
        "CompactionStarted",
        "CompactionComplete",
    ]
    rendered = captured["conversation_text"]
    assert "latest checkpoint state" in rendered
    assert "recent tail one" in rendered
    assert "recent tail two" in rendered
    assert "older raw events were omitted" in rendered
    assert "old raw input" not in rendered
    assert "obsolete checkpoint" not in rendered


async def test_manual_compact_propagates_compaction_failure() -> None:
    """Manual compact failure propagates instead of hidden as complete."""
    transcript_event = Event(
        id="1" * 32,
        session_id="session-1",
        kind=EventKind.USER_MESSAGE,
        payload=UserMessagePayload(sender_user_id=None, content="old request"),
        created_at=datetime.datetime.now(datetime.UTC),
    )
    transcript_repo = _TranscriptRepo([transcript_event])
    store = _ToolWorkingSetStore()
    store.states[("agent-1", "session-1")] = ToolWorkingSetState(
        tool_names=["service__probe"]
    )
    adapter = _agent_engine_adapter(
        session_manager=_session_context,
        tool_working_set_store=store,
        artifact_service=_ArtifactService(),
        exchange_file_service=_ExchangeFileService(),
        model_file_service=_ModelFileService(),
        run_repo=_RunRepo(),
        agent_session_repo=_AgentSessionRepo(),
        session_head_repo=_EventSessionHeadRepo("1" * 32),
        transcript_repo=transcript_repo,
        compactor=_FailingCompactor(),
    )

    iterator = adapter.compact(
        RunRequest(
            model_capabilities=ModelCapabilities(
                tool_calling=ModelToolCallingCapabilities(supported=True)
            ),
            top_k=None,
            model_assembly_metadata=None,
            compaction_candidate=make_test_model_candidate(),
            enabled_execution_options=[],
            session_id="session-1",
            user_messages=[],
            agent_prompt=None,
            toolkits=[],
            model="gpt-5.1",
            credential_kwargs={"api_key": "test"},
            workspace_id="workspace-1",
            agent_id="agent-1",
            tool_search_enabled=False,
            auto_compaction_threshold_tokens=None,
            inference_state=None,
            compaction_provider_integration_id=None,
        ),
        _run_context(),
    )

    first = await anext(iterator)
    assert first.event.__class__.__name__ == "CompactionStarted"
    with pytest.raises(CompactionFailedError, match="summary model returned no text"):
        await anext(iterator)
    assert (await store.load("agent-1", "session-1")).tool_names == ["service__probe"]


class _StreamingExecutionFactory:
    """Factory that injects output sink into streaming execution."""

    def __init__(self, execution: _StreamingExecution) -> None:
        """Store execution."""
        self._execution = execution

    def __call__(
        self,
        *,
        output_sink: OutputSink,
        **kwargs: object,
    ) -> _StreamingExecution:
        """Implement execution factory protocol."""
        del kwargs
        self._execution.output_sink = output_sink
        return self._execution


def _artifact(item: dict[str, object]) -> NativeArtifact:
    """Create native artifact for tests."""
    return NativeArtifact(
        compat_key="litellm:responses:openai:gpt-5.1:1",
        adapter="litellm",
        native_format="responses",
        provider="openai",
        model="gpt-5.1",
        schema_version="1",
        item=item,
    )


def _external_channel_payload(
    *,
    prompt_role: Literal["context", "invocation"],
    body: str,
    message_id: str,
) -> ExternalChannelMessagePayload:
    """Create one External Channel event payload."""
    return ExternalChannelMessagePayload(
        provider=ExternalChannelProvider.DISCORD,
        provider_tenant_id="guild-1",
        resource_id="channel-1",
        resource_label="#operations",
        resource_type=ExternalChannelResourceType.THREAD,
        binding_id="binding-1",
        invocation_batch_id="batch-1",
        external_message_id=message_id,
        projection_root_id=f"external-channel:binding-1:{message_id}",
        provider_message_key=f"discord:guild-1:channel-1:{message_id}",
        provider_position=message_id,
        principal_id="principal-1",
        provider_user_id="user-1",
        sender_display_name="Requester",
        author_type=ExternalChannelPrincipalAuthorType.HUMAN,
        prompt_role=prompt_role,
        body=body,
        attachment_metadata={},
        provider_created_at=datetime.datetime(
            2026,
            9,
            1,
            10,
            0,
            tzinfo=datetime.UTC,
        ),
        provider_updated_at=None,
        original_url=None,
        truncated_context_message_count=0,
        truncated_context_size=0,
    )


def _agent_session() -> AgentSession:
    """Return legacy agent session for tests."""
    now = datetime.datetime.now(datetime.UTC)
    return AgentSession(
        owner_generation=0,
        applied_profile_generation=0,
        inference_state=None,
        id="session-1",
        workspace_id="workspace-1",
        agent_id="agent-1",
        handle="test-session-handle",
        session_kind=AgentSessionKind.ROOT,
        status=AgentSessionStatus.ACTIVE,
        product_mode=AgentSessionProductMode.TEAM,
        associated_user_id=None,
        start_reason=AgentSessionStartReason.INITIAL,
        title=None,
        title_source=None,
        title_generated_at=None,
        title_generation_event_id=None,
        last_user_input_at=now,
        last_activity_at=now,
        pinned=False,
        created_at=now,
        updated_at=now,
        started_at=now,
    )


def _root_session_agent() -> SessionAgent:
    """Return root SessionAgent for adapter authority assembly tests."""
    now = datetime.datetime.now(datetime.UTC)
    return SessionAgent(
        id="root-session-agent-1",
        context_id="context-1",
        root_session_agent_id="root-session-agent-1",
        agent_session_id="session-1",
        kind=SessionAgentKind.ROOT,
        name="root",
        path="/",
        agent_type="default",
        parent_session_agent_id=None,
        last_task_message=None,
        last_message_at=None,
        parent_observed_run_index=None,
        parent_observed_event_id=None,
        created_at=now,
        updated_at=now,
    )


async def _noop_publish(_event: object) -> None:
    """No-op publish."""


def _run_context() -> RunContext:
    """Return manual compaction run context for tests."""
    return RunContext(
        model_operation_completion=None,
        owner_generation=1,
        tool_admission_barrier=_OpenToolAdmissionBarrier(),
        turn_action_bridge_boundary=TurnActionBridgeBoundary(),
        model_transport_state=InMemoryModelTransportState(websocket_enabled=False),
        run_id="0" * 32,
        publish_event=_noop_publish,
    )


def _session_context() -> _SessionContext:
    """Return fake session context."""
    return _SessionContext()


def _agent_engine_adapter(
    *,
    session_manager: Callable[[], _SessionContext] = _session_context,
    tool_working_set_store: ToolWorkingSetStore | None = None,
    artifact_service: ArtifactService | None = None,
    exchange_file_service: ExchangeFileService | None = None,
    model_file_service: ModelFileService | None = None,
    config: EventEngineAdapterConfig | None = None,
    execution_factory: RunExecutionFactory | None = None,
    run_repo: _RunRepo | None = None,
    agent_session_repo: _AgentSessionRepo | None = None,
    session_head_repo: _EventSessionHeadRepo | None = None,
    transcript_repo: _TranscriptRepo | None = None,
    compactor: _Compactor | _FailingCompactor | None = None,
    summary_model_call: SummaryModelCall | None = None,
    integration_repository: AsyncMock | None = None,
    xai_imagine_client_factory: XaiImagineClientFactory | None = None,
) -> AgentEngineAdapter:
    """Create AgentEngineAdapter for tests."""
    watchdog = make_test_model_stream_watchdog()
    store = tool_working_set_store or _ToolWorkingSetStore()
    runs = run_repo or _RunRepo()
    sessions = agent_session_repo or _AgentSessionRepo()
    heads = session_head_repo or _EventSessionHeadRepo(None)
    transcript = transcript_repo or _TranscriptRepo([])
    system_prompts = AgentSessionSystemPromptSnapshotRepository()
    file_pins = _ModelFilePinRepo()
    model_operations = ModelOperationCompletionRepository(
        agent_session_repository=AgentSessionRepository(),
        agent_run_repository=AgentRunRepository(),
        model_candidate_health_repository=ModelCandidateHealthRepository(
            session_manager=session_manager
        ),
    )
    terminal_operations = require_instance(
        AsyncMock(spec=TerminalRunFinalizationRepository),
        TerminalRunFinalizationRepository,
    )
    output_metadata = AsyncMock(spec=ProviderOutputOperationRepository)
    integration = require_instance(
        integration_repository or AsyncMock(spec=LLMProviderIntegrationRepository),
        LLMProviderIntegrationRepository,
    )
    repository_factory = EngineEventRepositoryFactory(
        session_manager=session_manager,
        run_repository=runs,
        agent_session_repository=sessions,
        session_head_repository=heads,
        transcript_repository=transcript,
        event_payload_repository=EventTranscriptRepository(),
        tool_working_set_repository=store,
        system_prompt_repository=system_prompts,
        model_file_pin_repository=file_pins,
        model_operation_repository=model_operations,
        terminal_repository=terminal_operations,
        output_metadata_repository=output_metadata,
        compaction_repository=CompactionOperationRepository(
            owner=None,
            session_manager=session_manager,
            transcript_repository=transcript,
            agent_session_repository=sessions,
            model_operation_completion_repository=model_operations,
            tool_working_set_store=store,
        ),
        exchange_file_repository=ExchangeFileRepository(),
        model_file_repository=ModelFileRepository(),
    )
    return AgentEngineAdapter(
        repository_factory=repository_factory,
        resolve_repositories=get_engine_resolve_repositories(
            setting_payloads=AsyncMock(spec=SystemSettingPayloadResolver),
            session_manager=session_manager,
            agent_repository=AgentRepository(),
            integration_repository=integration,
            toolkit_repository=ToolkitRepository(cipher=None),
        ),
        oauth_clients=create_runtime_oauth_client_factories(),
        sdk_factories=get_model_sdk_factories(),
        artifact_service=artifact_service or _ArtifactService(),
        exchange_file_service=exchange_file_service or _ExchangeFileService(),
        model_file_service=model_file_service or _ModelFileService(),
        provider_output_operation_repository=output_metadata,
        xai_imagine_client_factory=xai_imagine_client_factory
        or _xai_imagine_client_factory(),
        config=config or EventEngineAdapterConfig(),
        model_stream_watchdog=watchdog,
        execution_factory=execution_factory or (lambda **kwargs: _Execution()),
        compactor=compactor or _Compactor(),
        summary_model_call=summary_model_call
        or functools.partial(
            summarize_text_with_model,
            watchdog=watchdog,
            sdk_factories=get_model_sdk_factories(),
            websocket_enabled=False,
        ),
    )


def _events(emits: list[Emit]) -> list[object]:
    """Return emit event list."""
    return [emit.event for emit in emits]


async def test_engine_adapter_forwards_top_k_to_native_codec_denial() -> None:
    execution = _Execution()
    adapter = _agent_engine_adapter(
        execution_factory=_capture_execution_factory(execution),
    )
    request = RunRequest(
        model_capabilities=ModelCapabilities(
            tool_calling=ModelToolCallingCapabilities(supported=True)
        ),
        top_k=37,
        model_assembly_metadata=None,
        compaction_candidate=make_test_model_candidate(),
        enabled_execution_options=[],
        session_id="session-1",
        user_messages=[],
        agent_prompt=None,
        toolkits=[],
        model="gpt-5.1",
        credential_kwargs={"api_key": "synthetic-key"},
        workspace_id="workspace-1",
        agent_id="agent-1",
        tool_search_enabled=False,
        auto_compaction_threshold_tokens=None,
        inference_state=None,
        compaction_provider_integration_id=None,
    )
    with pytest.raises(ValueError, match="top-k has no mapping"):
        _ = [
            emit
            async for emit in adapter.run(
                request,
                RunContext(
                    model_operation_completion=None,
                    owner_generation=1,
                    tool_admission_barrier=_OpenToolAdmissionBarrier(),
                    turn_action_bridge_boundary=TurnActionBridgeBoundary(),
                    model_transport_state=InMemoryModelTransportState(
                        websocket_enabled=False
                    ),
                    run_id="0" * 32,
                    publish_event=_noop_publish,
                ),
            )
        ]
    assert execution.prepared_model_call is None
