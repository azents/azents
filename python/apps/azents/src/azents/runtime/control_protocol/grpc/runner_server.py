"""Agent Runtime Runner Control gRPC server bridge."""

# protobuf generated modules expose dynamic message/RPC attributes.

import asyncio
import base64
import contextlib
import dataclasses
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Protocol

import grpc
from azcommon.logging import bind_extra
from azents_runtime_control.browser_configuration import decode_browser_configuration
from azents_runtime_control.browser_contract import BrowserContractError
from azents_runtime_control.browser_runner_wire import (
    browser_command_to_wire,
    decode_configured_browser_command,
)
from azents_runtime_control.grpc_runner_client import (
    runner_event_from_message,
    runner_runtime_configuration_evidence_from_message,
    runner_runtime_configuration_evidence_to_message,
    runner_session_offer_to_message,
    runner_state_report_from_message,
    runner_system_metrics_from_message,
    runner_terminal_open_intent_to_message,
    runner_terminal_terminate_intent_to_message,
    runner_transfer_result_from_message,
)
from azents_runtime_control.proto import (
    runtime_runner_control_pb2,
    runtime_runner_control_pb2_grpc,
    runtime_runner_transfer_pb2,
)
from azents_runtime_control.runner import RunnerStateReport as SharedRunnerStateReport
from azents_runtime_control.runner import RuntimeRunnerState as SharedRunnerState
from azents_runtime_control.runner_terminal import (
    RUNNER_TERMINAL_CAPABILITY,
    RunnerTerminalIdentity,
    RunnerTerminalOpenIntent,
    RunnerTerminalTerminateIntent,
    RunnerTerminalTerminationReason,
)
from azents_runtime_control.runner_transfer import (
    RunnerTransferDirection,
    RunnerTransferSourceTransport,
    RunnerTransferUploadTransport,
)
from azents_runtime_control.runtime_configuration import (
    RuntimeConfigurationEvidence,
)
from azents_runtime_control.runtime_stream_session import RunnerSessionOffer
from azents_runtime_control.system_metrics import (
    RUNNER_SYSTEM_METRICS_MAX_MESSAGE_BYTES,
)
from azents_runtime_control.vault_contract import VAULT_FILE_READ, VAULT_PROCESS_START
from google.protobuf import timestamp_pb2

from azents.core.browser_configuration import (
    BrowserConfigurationIntentReader,
    BrowserConfigurationReconciler,
)
from azents.core.runtime_connection_registration import (
    RuntimeConnectionRegistrationUnavailable,
)
from azents.core.runtime_runner_credential import RuntimeRunnerCredential
from azents.runtime.control_protocol.data import (
    RuntimeProtocolCapabilities,
    RuntimeRunnerRegistration,
    RuntimeRunnerRegistrationAccepted,
    RuntimeSystemMetricsAppendResult,
)
from azents.runtime.control_protocol.grpc.auth import (
    RuntimeRunnerCredentialAuthenticator,
    RuntimeRunnerCredentialGrpcAuth,
)
from azents.runtime.control_protocol.service import (
    RuntimeControlProtocolService,
)
from azents.runtime.coordination.data import (
    JsonValue,
    RuntimeBodyChunkRecord,
    RuntimeConnectionKind,
    RuntimeCoordinationTarget,
    RuntimeFencedMutationStatus,
    RuntimeOperationMetadata,
    RuntimeOperationStatus,
    RuntimeReplyEvent,
    RuntimeReplyEventType,
    RuntimeRequestEnvelope,
)
from azents.runtime.coordination.store import RuntimeCoordinationStore
from azents.runtime.transfer.data import RuntimeTransferFailure
from azents.runtime.transfer.result_coordinator import RuntimeRunnerTransferResultSink
from azents.services.runtime_connection_registration.service import (
    RuntimeRunnerConnectionRegistrar,
)

_DEFAULT_OPERATION_BLOCK_MS = 500
_BODY_CHUNK_READ_LIMIT = 100
_MAX_TRANSFER_DISPATCH_TOMBSTONES = 4096
_MAX_CONFLICT_PRECONDITION_BYTES = 512
_STREAM_SESSION_OFFER_RETRY_SECONDS = 1.0
_TERMINAL_OPEN_OPERATION_TYPE = "terminal.open.v1"
_TERMINAL_TERMINATE_OPERATION_TYPE = "terminal.terminate.v1"
_LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class _RunnerOutboundItem:
    """Runner outbound message with optional request ack metadata."""

    message: runtime_runner_control_pb2.RunnerControlMessage
    ack_envelope: RuntimeRequestEnvelope | None = None


type _RunnerOutbound = (
    runtime_runner_control_pb2.RunnerControlMessage | _RunnerOutboundItem
)


class RuntimeRunnerStateSink(Protocol):
    """Durable Runner state sink used by the gRPC bridge."""

    async def record_runner_state(
        self,
        report: SharedRunnerStateReport,
    ) -> None:
        """Persist one Runner state report."""
        ...

    async def validate_runner_registration(
        self,
        registration: RuntimeRunnerRegistration,
    ) -> bool:
        """Validate Runner policy evidence before accepting its stream."""
        ...

    async def configuration_evidence_for_runner_heartbeat(
        self,
        *,
        runtime_id: str,
    ) -> RuntimeConfigurationEvidence | None:
        """Return exact pending evidence after Provider acknowledgement."""
        ...


class RuntimeStreamSessionOfferProvider(Protocol):
    """Acquire one exact Owner-session offer for a registered Runner."""

    async def offer_for_runner(
        self,
        *,
        runtime_id: str,
        runner_generation: int,
    ) -> RunnerSessionOffer | None: ...


@dataclasses.dataclass(frozen=True)
class _BrowserOperationFence:
    intent_id: str
    require_ready: bool


class RuntimeRunnerControlGrpcServicer(
    runtime_runner_control_pb2_grpc.RuntimeRunnerControlServicer
):
    """Bidirectional gRPC stream bridge for Runtime-internal Runners."""

    def __init__(
        self,
        *,
        control_protocol: RuntimeControlProtocolService,
        coordination_store: RuntimeCoordinationStore,
        state_sink: RuntimeRunnerStateSink,
        owner_replica_id: str,
        consumer_id: str,
        runner_authenticator: RuntimeRunnerCredentialAuthenticator,
        connection_registrar: RuntimeRunnerConnectionRegistrar,
        transfer_result_sink: RuntimeRunnerTransferResultSink,
        stream_session_offer_provider: RuntimeStreamSessionOfferProvider,
        browser_configuration: BrowserConfigurationIntentReader | None,
        browser_reconciler: BrowserConfigurationReconciler | None,
        operation_block_ms: int = _DEFAULT_OPERATION_BLOCK_MS,
    ) -> None:
        """Initialize the Runner Control gRPC servicer."""
        self.control_protocol = control_protocol
        self.coordination_store = coordination_store
        self.state_sink = state_sink
        self._owner_replica_id = owner_replica_id
        self._consumer_id = consumer_id
        self.runner_authenticator = runner_authenticator
        self.connection_registrar = connection_registrar
        self._auth = RuntimeRunnerCredentialGrpcAuth(runner_authenticator)
        self.transfer_result_sink = transfer_result_sink
        self.stream_session_offer_provider = stream_session_offer_provider
        self.browser_configuration = browser_configuration
        self.browser_reconciler = browser_reconciler
        self._operation_block_ms = operation_block_ms

    async def ConnectRunner(
        self,
        request_iterator: AsyncIterator[runtime_runner_control_pb2.RunnerMessage],
        context: grpc.aio.ServicerContext[
            runtime_runner_control_pb2.RunnerMessage,
            runtime_runner_control_pb2.RunnerControlMessage,
        ],
    ) -> AsyncIterator[runtime_runner_control_pb2.RunnerControlMessage]:
        """Register a Runner, then bridge heartbeat/state/operation messages."""
        authentication = await self._auth.authenticate(context)
        first_message = await _first_register_message(request_iterator, context)
        if (
            first_message.register.runtime_id != authentication.runtime_id
            or first_message.register.auth_credential_id != authentication.credential_id
        ):
            await context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                "Runner registration identity does not match its credential",
            )
            raise AssertionError("unreachable")
        if not await self.runner_authenticator.authorize_runner(authentication):
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "Runner credential is no longer authorized",
            )
            raise AssertionError("unreachable")
        registration = _registration(
            first_message,
            owner_replica_id=self._owner_replica_id,
            runtime_id=authentication.runtime_id,
            credential_id=authentication.credential_id,
        )
        if not await self.state_sink.validate_runner_registration(registration):
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "Runner configuration evidence does not match the current target",
            )
            raise AssertionError("unreachable")
        try:
            accepted = await self.connection_registrar.register_runner(
                registration,
                authentication=authentication,
                registered_at=datetime.now(UTC),
            )
        except asyncio.CancelledError:
            raise
        except ValueError as exc:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
            raise AssertionError("unreachable") from exc
        except RuntimeConnectionRegistrationUnavailable as error:
            await context.abort(
                grpc.StatusCode.ABORTED,
                f"Runner registration was not accepted: {error.code}",
            )
            raise AssertionError("unreachable") from None
        L = bind_extra(
            _LOGGER,
            {
                "runtime_id": accepted.runtime_id,
                "runner_id": accepted.runner_id,
                "connection_id": accepted.connection_id,
                "runner_generation": accepted.generation,
            },
        )
        L.info(
            "Runtime Runner stream registered",
            extra={"owner_replica_id": self._owner_replica_id},
        )
        outbound: asyncio.Queue[_RunnerOutbound] = asyncio.Queue(maxsize=1)
        browser_intents: dict[str, _BrowserOperationFence] = {}
        browser_reconcile_event = asyncio.Event()
        browser_task = asyncio.create_task(
            self._reconcile_browser(
                browser_reconcile_event,
                runtime_id=accepted.runtime_id,
                generation=accepted.generation,
            )
        )
        active_transfer_dispatches: dict[
            tuple[str, str, str, int],
            tuple[str, str, str, bytes],
        ] = {}
        inbound_task = asyncio.create_task(
            self._consume_runner_messages(
                request_iterator,
                outbound,
                authentication=authentication,
                runtime_id=accepted.runtime_id,
                generation=accepted.generation,
                active_transfer_dispatches=active_transfer_dispatches,
                browser_intents=browser_intents,
                browser_reconcile_event=browser_reconcile_event,
            )
        )
        operation_task = asyncio.create_task(
            self._relay_runner_operations(
                outbound,
                authentication=authentication,
                runtime_id=accepted.runtime_id,
                generation=accepted.generation,
                active_transfer_dispatches=active_transfer_dispatches,
                browser_intents=browser_intents,
            )
        )
        offer_task = asyncio.create_task(
            self._relay_stream_session_offers(
                outbound,
                runtime_id=accepted.runtime_id,
                generation=accepted.generation,
            )
        )
        try:
            yield runtime_runner_control_pb2.RunnerControlMessage(
                request_id=first_message.request_id,
                register_accepted=runtime_runner_control_pb2.RunnerRegisterAccepted(
                    runtime_id=accepted.runtime_id,
                    runner_id=accepted.runner_id,
                    connection_id=accepted.connection_id,
                    generation=accepted.generation,
                    heartbeat_interval_seconds=accepted.heartbeat_interval_seconds,
                ),
            )
            async for message in _outbound_messages(
                outbound,
                inbound_task,
                operation_task,
                offer_task,
                control_protocol=self.control_protocol,
                authorize=lambda: self.runner_authenticator.authorize_runner(
                    authentication
                ),
            ):
                yield message
        finally:
            L.info(
                "Runtime Runner stream closing",
            )
            for task in (inbound_task, operation_task, offer_task, browser_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            revoked = await self.control_protocol.revoke_runner(
                runtime_id=accepted.runtime_id,
                generation=accepted.generation,
            )
            if revoked:
                await self._record_runner_stream_closed(accepted, registration)
            else:
                L.info(
                    "Runtime Runner stream close ignored for stale generation",
                )

    async def _reconcile_browser(
        self, changed: asyncio.Event, *, runtime_id: str, generation: int
    ) -> None:
        if self.browser_reconciler is None:
            return
        while True:
            await changed.wait()
            changed.clear()
            try:
                await self.browser_reconciler.reconcile_runtime(runtime_id, generation)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The durable application lease can be reclaimed by the next
                # Runner report or scheduler pass without interrupting shells.
                _LOGGER.exception(
                    "Browser configuration reconciliation failed",
                    extra={"runtime_id": runtime_id, "runner_generation": generation},
                )

    async def _relay_stream_session_offers(
        self,
        outbound: asyncio.Queue[_RunnerOutbound],
        *,
        runtime_id: str,
        generation: int,
    ) -> None:
        """Reissue exact Web session offers while Runner control remains current."""
        while True:
            offer = await self.stream_session_offer_provider.offer_for_runner(
                runtime_id=runtime_id,
                runner_generation=generation,
            )
            if offer is not None:
                await outbound.put(
                    runtime_runner_control_pb2.RunnerControlMessage(
                        stream_session_offer=runner_session_offer_to_message(offer)
                    )
                )
            await asyncio.sleep(_STREAM_SESSION_OFFER_RETRY_SECONDS)

    async def _record_runner_stream_closed(
        self,
        accepted: RuntimeRunnerRegistrationAccepted,
        registration: RuntimeRunnerRegistration,
    ) -> None:
        try:
            await self.state_sink.record_runner_state(
                SharedRunnerStateReport(
                    runtime_id=accepted.runtime_id,
                    runner_id=accepted.runner_id,
                    runner_generation=accepted.generation,
                    runner_state=SharedRunnerState.UNKNOWN,
                    capabilities=registration.capabilities.values,
                    active_operation_ids=(),
                    health="stream_closed",
                    diagnostic={
                        "reason": "runner_stream_closed",
                        "connection_id": accepted.connection_id,
                    },
                    workspace_path=registration.workspace_path,
                    reported_at=datetime.now(UTC),
                    runtime_configuration=registration.runtime_configuration,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning(
                "Failed to persist Runtime Runner stream close state",
                exc_info=True,
                extra={
                    "runtime_id": accepted.runtime_id,
                    "runner_id": accepted.runner_id,
                    "runner_generation": accepted.generation,
                },
            )

    async def _consume_runner_messages(
        self,
        request_iterator: AsyncIterator[runtime_runner_control_pb2.RunnerMessage],
        outbound: asyncio.Queue[_RunnerOutbound],
        *,
        authentication: RuntimeRunnerCredential,
        runtime_id: str,
        generation: int,
        active_transfer_dispatches: dict[
            tuple[str, str, str, int],
            tuple[str, str, str, bytes],
        ],
        browser_intents: dict[str, _BrowserOperationFence],
        browser_reconcile_event: asyncio.Event | None,
    ) -> None:
        stream_logger = bind_extra(
            _LOGGER, {"runtime_id": runtime_id, "runner_generation": generation}
        )
        async for message in request_iterator:
            L = bind_extra(stream_logger, {"request_id": message.request_id})
            if not await self.runner_authenticator.authorize_runner(authentication):
                await outbound.put(_error(message.request_id, "STALE_RUNNER_AUTHORITY"))
                return
            payload = message.WhichOneof("payload")
            if message.generation != generation:
                L.warning(
                    "Runtime Runner message rejected",
                    extra={
                        "message_generation": message.generation,
                    },
                )
                if payload == "system_metrics":
                    continue
                await outbound.put(
                    _error(message.request_id, "STALE_RUNNER_GENERATION")
                )
                return
            if payload == "heartbeat":
                ok = await self.control_protocol.heartbeat_runner(
                    runtime_id=runtime_id,
                    generation=generation,
                    heartbeat_at=datetime.now(UTC),
                )
                if not ok:
                    L.warning(
                        "Runtime Runner heartbeat rejected",
                    )
                    await outbound.put(
                        _error(message.request_id, "STALE_RUNNER_GENERATION")
                    )
                    return
                heartbeat_ack = runtime_runner_control_pb2.RunnerHeartbeatAck(
                    monotonic_sequence=message.heartbeat.monotonic_sequence,
                )
                runtime_configuration = (
                    await self.state_sink.configuration_evidence_for_runner_heartbeat(
                        runtime_id=runtime_id,
                    )
                )
                if runtime_configuration is not None:
                    heartbeat_ack.runtime_configuration.CopyFrom(
                        runner_runtime_configuration_evidence_to_message(
                            runtime_configuration
                        )
                    )
                await outbound.put(
                    runtime_runner_control_pb2.RunnerControlMessage(
                        request_id=message.request_id,
                        heartbeat_ack=heartbeat_ack,
                    )
                )
                continue
            if payload == "state_report":
                if message.state_report.runtime_id != runtime_id:
                    await outbound.put(
                        _error(message.request_id, "RUNNER_IDENTITY_MISMATCH")
                    )
                    return
                if message.state_report.runner_generation != generation:
                    await outbound.put(
                        _error(message.request_id, "STALE_RUNNER_GENERATION")
                    )
                    return
                if not await self._runner_generation_current(
                    runtime_id=runtime_id,
                    generation=generation,
                    request_id=message.request_id,
                    outbound=outbound,
                ):
                    return
                report = runner_state_report_from_message(message.state_report)
                await self.state_sink.record_runner_state(report)
                if browser_reconcile_event is not None:
                    browser_reconcile_event.set()
                stream_logger.info(
                    "Runtime Runner state report persisted",
                    extra={
                        "runtime_id": report.runtime_id,
                        "runner_id": report.runner_id,
                        "runner_generation": report.runner_generation,
                        "runner_state": report.runner_state.value,
                        "active_operation_count": len(report.active_operation_ids),
                    },
                )
                continue
            if payload == "system_metrics":
                if (
                    message.system_metrics.ByteSize()
                    > RUNNER_SYSTEM_METRICS_MAX_MESSAGE_BYTES
                ):
                    L.warning(
                        "Runtime Runner system metrics rejected",
                        extra={
                            "reason": "message_too_large",
                        },
                    )
                    continue
                if message.system_metrics.runtime_id != runtime_id:
                    L.warning(
                        "Runtime Runner system metrics rejected",
                        extra={
                            "reason": "runtime_identity_mismatch",
                        },
                    )
                    continue
                try:
                    report = runner_system_metrics_from_message(message.system_metrics)
                except ValueError:
                    L.warning(
                        "Runtime Runner system metrics rejected",
                        exc_info=True,
                        extra={
                            "reason": "invalid_report",
                        },
                    )
                    continue
                try:
                    result = await self.control_protocol.append_runner_system_metrics(
                        report,
                        generation=generation,
                        accepted_at=datetime.now(UTC),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    L.exception(
                        "Runtime Runner system metrics store append failed",
                    )
                    continue
                if result is not RuntimeSystemMetricsAppendResult.ACCEPTED:
                    L.warning(
                        "Runtime Runner system metrics rejected",
                        extra={
                            "reason": result.value,
                        },
                    )
                continue
            if payload == "operation_event":
                if message.operation_event.final:
                    browser_intents.pop(f"operation:{message.request_id}", None)
                if message.operation_event.runtime_id != runtime_id:
                    await outbound.put(
                        _error(message.request_id, "RUNNER_IDENTITY_MISMATCH")
                    )
                    return
                if message.operation_event.generation != generation:
                    await outbound.put(
                        _error(message.request_id, "STALE_RUNNER_GENERATION")
                    )
                    return
                if not await self._runner_generation_current(
                    runtime_id=runtime_id,
                    generation=generation,
                    request_id=message.request_id,
                    outbound=outbound,
                ):
                    return
                await self._append_runner_event(message)
                continue
            if payload == "transfer_result":
                if message.transfer_result.identity.runtime_id != runtime_id:
                    await outbound.put(
                        _error(message.request_id, "RUNNER_IDENTITY_MISMATCH")
                    )
                    return
                if message.transfer_result.identity.runner_generation != generation:
                    await outbound.put(
                        _error(message.request_id, "STALE_RUNNER_GENERATION")
                    )
                    return
                if not await self._runner_generation_current(
                    runtime_id=runtime_id,
                    generation=generation,
                    request_id=message.request_id,
                    outbound=outbound,
                ):
                    return
                await self._append_transfer_result(message)
                continue
            if payload == "operation_start":
                if message.operation_start.runtime_id != runtime_id:
                    await outbound.put(
                        _error(message.request_id, "RUNNER_IDENTITY_MISMATCH")
                    )
                    return
                start_operation = (
                    self.coordination_store.try_start_operation_if_connection_current
                )
                operation_id = message.operation_start.operation_id
                metadata = await self.coordination_store.get_operation(operation_id)
                allowed = True
                if metadata is not None and metadata.operation_type.startswith(
                    "browser."
                ):
                    fence = browser_intents.pop(operation_id, None)
                    allowed = (
                        fence is not None
                        and self.browser_configuration is not None
                        and await self.browser_configuration.current_intent(
                            runtime_id, generation, require_ready=fence.require_ready
                        )
                        == fence.intent_id
                    )
                if allowed:
                    started = await start_operation(
                        connection_kind=RuntimeConnectionKind.RUNNER,
                        connection_subject_id=runtime_id,
                        connection_generation=generation,
                        operation_id=operation_id,
                        expected_runtime_id=runtime_id,
                        expected_target=RuntimeCoordinationTarget.RUNNER,
                        updated_at=datetime.now(UTC),
                    )
                    allowed = (
                        started.status is RuntimeFencedMutationStatus.APPLIED
                        and started.value is not None
                    )
                await outbound.put(
                    runtime_runner_control_pb2.RunnerControlMessage(
                        request_id=message.request_id,
                        operation_start_ack=(
                            runtime_runner_control_pb2.RunnerOperationStartAck(
                                allowed=allowed
                            )
                        ),
                    )
                )

    async def _runner_generation_current(
        self,
        *,
        runtime_id: str,
        generation: int,
        request_id: str,
        outbound: asyncio.Queue[_RunnerOutbound],
    ) -> bool:
        ok = await self.control_protocol.heartbeat_runner(
            runtime_id=runtime_id,
            generation=generation,
            heartbeat_at=datetime.now(UTC),
        )
        if ok:
            return True
        await outbound.put(_error(request_id, "STALE_RUNNER_GENERATION"))
        return False

    async def _relay_runner_operations(
        self,
        outbound: asyncio.Queue[_RunnerOutbound],
        *,
        authentication: RuntimeRunnerCredential,
        runtime_id: str,
        generation: int,
        active_transfer_dispatches: dict[
            tuple[str, str, str, int],
            tuple[str, str, str, bytes],
        ],
        browser_intents: dict[str, _BrowserOperationFence],
    ) -> None:
        stream_logger = bind_extra(
            _LOGGER, {"runtime_id": runtime_id, "runner_generation": generation}
        )
        while True:
            if not await self.runner_authenticator.authorize_runner(authentication):
                return
            envelope = await self.control_protocol.claim_next_runner_request(
                runtime_id=runtime_id,
                generation=generation,
                consumer_id=self._consumer_id,
                block_ms=self._operation_block_ms,
            )
            if envelope is None:
                await asyncio.sleep(max(self._operation_block_ms, 1) / 1000)
                continue
            L = bind_extra(stream_logger, {"request_id": envelope.request_id})
            if not await self.runner_authenticator.authorize_runner(authentication):
                return
            if envelope.operation_type == "operation.cancel":
                operation_id = envelope.payload.get("operation_id")
                if not isinstance(operation_id, str):
                    raise ValueError("Runner cancellation operation_id is required")
                await outbound.put(
                    _RunnerOutboundItem(
                        message=runtime_runner_control_pb2.RunnerControlMessage(
                            request_id=envelope.request_id,
                            operation_cancel=(
                                runtime_runner_control_pb2.RunnerOperationCancel(
                                    runtime_id=runtime_id,
                                    operation_id=operation_id,
                                )
                            ),
                        ),
                        ack_envelope=envelope,
                    )
                )
                continue
            if envelope.operation_type == "file.transfer.cancel.v1":
                cancellation = _runner_transfer_cancel(envelope)
                await outbound.put(
                    _RunnerOutboundItem(
                        message=runtime_runner_control_pb2.RunnerControlMessage(
                            request_id=envelope.request_id,
                            transfer_cancel=cancellation,
                        ),
                        ack_envelope=envelope,
                    )
                )
                continue
            if envelope.operation_type == "file.transfer.v1":
                intent = _runner_transfer_intent(envelope)
                dispatch_key = (
                    intent.identity.transfer_id,
                    intent.identity.attempt_id,
                    intent.dispatch_id,
                    intent.identity.runner_generation,
                )
                fingerprint = (
                    envelope.request_id,
                    envelope.operation_type,
                    envelope.reply_stream_id,
                    intent.SerializeToString(deterministic=True),
                )
                previous = active_transfer_dispatches.get(dispatch_key)
                if previous is not None:
                    if previous != fingerprint:
                        raise RuntimeError(
                            "Conflicting duplicate transfer intent detected"
                        )
                    await self.control_protocol.ack_claimed_request(envelope)
                    continue
                if len(active_transfer_dispatches) >= _MAX_TRANSFER_DISPATCH_TOMBSTONES:
                    raise RuntimeError(
                        "Runner transfer dispatch tombstone capacity exhausted"
                    )
                active_transfer_dispatches[dispatch_key] = fingerprint
                await outbound.put(
                    _RunnerOutboundItem(
                        message=runtime_runner_control_pb2.RunnerControlMessage(
                            request_id=envelope.request_id,
                            transfer_intent=intent,
                        ),
                        ack_envelope=envelope,
                    )
                )
                continue
            if envelope.operation_type == _TERMINAL_OPEN_OPERATION_TYPE:
                if not await self._runner_terminal_capable(
                    runtime_id=runtime_id,
                    generation=generation,
                ):
                    L.warning(
                        "Runtime Runner Terminal intent rejected",
                        extra={
                            "reason": "terminal_capability_missing",
                        },
                    )
                    await self.control_protocol.ack_claimed_request(envelope)
                    continue
                await outbound.put(
                    _RunnerOutboundItem(
                        message=runtime_runner_control_pb2.RunnerControlMessage(
                            request_id=envelope.request_id,
                            terminal_open_intent=(
                                runner_terminal_open_intent_to_message(
                                    _runner_terminal_open_intent(envelope)
                                )
                            ),
                        ),
                        ack_envelope=envelope,
                    )
                )
                continue
            if envelope.operation_type == _TERMINAL_TERMINATE_OPERATION_TYPE:
                if not await self._runner_terminal_capable(
                    runtime_id=runtime_id,
                    generation=generation,
                ):
                    await self.control_protocol.ack_claimed_request(envelope)
                    continue
                await outbound.put(
                    _RunnerOutboundItem(
                        message=runtime_runner_control_pb2.RunnerControlMessage(
                            request_id=envelope.request_id,
                            terminal_terminate_intent=(
                                runner_terminal_terminate_intent_to_message(
                                    _runner_terminal_terminate_intent(envelope)
                                )
                            ),
                        ),
                        ack_envelope=envelope,
                    )
                )
                continue
            if _deadline_expired(envelope, datetime.now(UTC)):
                await self._expire_runner_operation(
                    envelope,
                    runtime_id=runtime_id,
                )
                await self.control_protocol.ack_claimed_request(envelope)
                continue
            if envelope.operation_type.startswith("browser."):
                fence = await self._browser_fence(envelope)
                if fence is None:
                    await self._reject_browser_operation(envelope)
                    await self.control_protocol.ack_claimed_request(envelope)
                    continue
                if len(browser_intents) >= 4096:
                    raise RuntimeError(
                        "Runner pending browser admission capacity exhausted"
                    )
                browser_intents[f"operation:{envelope.request_id}"] = fence
            L.info(
                "Runtime Runner operation routed",
                extra={
                    "operation_type": envelope.operation_type,
                },
            )
            await outbound.put(
                _RunnerOutboundItem(
                    message=runtime_runner_control_pb2.RunnerControlMessage(
                        request_id=envelope.request_id,
                        operation_request=await self._runner_operation(envelope),
                    ),
                    ack_envelope=envelope,
                )
            )

    async def _browser_fence(
        self, envelope: RuntimeRequestEnvelope
    ) -> _BrowserOperationFence | None:
        if self.browser_configuration is None:
            return None
        control = envelope.operation_type in {
            "browser.configure",
            "browser.configuration_status",
        }
        intent = await self.browser_configuration.current_intent(
            envelope.runtime_id, envelope.generation, require_ready=not control
        )
        if intent is None:
            return None
        payload = envelope.payload.get("payload")
        if envelope.operation_type == "browser.configure":
            if envelope.payload.get("owner_session_id") is not None:
                return None
            try:
                request = decode_browser_configuration(payload)
            except BrowserContractError:
                # A queued request from an older controller may no longer decode.
                return None
            if request.intent_id != intent:
                return None
        elif envelope.operation_type == "browser.configuration_status":
            if payload != {} or envelope.payload.get("owner_session_id") is not None:
                return None
        elif (
            decode_configured_browser_command(
                envelope.operation_type, payload
            ).intent_id
            != intent
        ):
            return None
        return _BrowserOperationFence(intent, not control)

    async def _reject_browser_operation(self, envelope: RuntimeRequestEnvelope) -> None:
        await self.control_protocol.append_reply_event(
            RuntimeReplyEvent(
                request_id=envelope.request_id,
                runtime_id=envelope.runtime_id,
                generation=envelope.generation,
                event_type=RuntimeReplyEventType.FINAL_ERROR,
                payload={
                    "success": False,
                    "error_code": "browser_stale_configuration",
                    "error_message": "Browser configuration admission is stale",
                },
                created_at=datetime.now(UTC),
                final=True,
            ),
            reply_stream_id=envelope.reply_stream_id,
            operation_id=f"operation:{envelope.request_id}",
            expected_target=RuntimeCoordinationTarget.RUNNER,
            expected_subject_id=envelope.runtime_id,
        )

    async def _runner_terminal_capable(
        self,
        *,
        runtime_id: str,
        generation: int,
    ) -> bool:
        connection = await self.coordination_store.get_connection(
            kind=RuntimeConnectionKind.RUNNER,
            subject_id=runtime_id,
        )
        if connection is None or connection.generation != generation:
            return False
        capabilities = connection.metadata.get("capabilities")
        return (
            isinstance(capabilities, list)
            and RUNNER_TERMINAL_CAPABILITY in capabilities
        )

    async def _expire_runner_operation(
        self,
        envelope: RuntimeRequestEnvelope,
        *,
        runtime_id: str,
    ) -> None:
        _LOGGER.warning(
            "Runtime Runner operation expired before relay",
            extra={
                "runtime_id": runtime_id,
                "runner_generation": envelope.generation,
                "request_id": envelope.request_id,
                "operation_type": envelope.operation_type,
            },
        )
        await self.control_protocol.append_reply_event(
            RuntimeReplyEvent(
                request_id=envelope.request_id,
                runtime_id=envelope.runtime_id,
                generation=envelope.generation,
                event_type=RuntimeReplyEventType.FINAL_ERROR,
                payload={
                    "success": False,
                    "error_code": "RUNNER_OPERATION_EXPIRED",
                    "error_message": "Runner operation expired before relay",
                },
                created_at=datetime.now(UTC),
                final=True,
            ),
            reply_stream_id=envelope.reply_stream_id,
            operation_id=f"operation:{envelope.request_id}",
            expected_target=RuntimeCoordinationTarget.RUNNER,
            expected_subject_id=runtime_id,
        )

    async def _runner_operation(
        self,
        envelope: RuntimeRequestEnvelope,
    ) -> runtime_runner_control_pb2.RunnerOperationRequest:
        payload = envelope.payload.get("payload", {})
        if not isinstance(payload, dict):
            raise ValueError("Runner operation payload must be an object")
        message = runtime_runner_control_pb2.RunnerOperationRequest(
            runtime_id=envelope.runtime_id,
            runner_generation=envelope.generation,
            operation_type=envelope.operation_type,
            reply_stream_id=envelope.reply_stream_id,
            body_stream_id=envelope.body_stream_id or "",
        )
        owner_session_id = envelope.payload.get("owner_session_id")
        if isinstance(owner_session_id, str):
            message.owner_session_id = owner_session_id
        _copy_operation_payload(message, envelope.operation_type, payload)
        if envelope.deadline_at is not None:
            message.deadline_at.CopyFrom(_timestamp(envelope.deadline_at))
        if envelope.body_stream_id:
            message.body_chunks.extend(
                [
                    runtime_runner_control_pb2.RunnerBodyChunk(
                        chunk_id=record.chunk.chunk_id,
                        data=record.chunk.data,
                        final=record.chunk.final,
                    )
                    for record in await self._read_all_body_chunks(
                        envelope.body_stream_id
                    )
                ]
            )
        return message

    async def _read_all_body_chunks(
        self, body_stream_id: str
    ) -> list[RuntimeBodyChunkRecord]:
        records: list[RuntimeBodyChunkRecord] = []
        after_cursor: str | None = None
        while True:
            batch = await self.coordination_store.read_body_chunks(
                body_stream_id,
                after_cursor=after_cursor,
                limit=_BODY_CHUNK_READ_LIMIT,
            )
            if not batch:
                return records
            records.extend(batch)
            if any(record.chunk.final for record in batch):
                return records
            after_cursor = batch[-1].cursor

    async def _append_transfer_result(
        self,
        message: runtime_runner_control_pb2.RunnerMessage,
    ) -> None:
        result = message.transfer_result
        try:
            _validate_transfer_result_lookup(result)
        except ValueError:
            return
        operation = await self.coordination_store.get_operation(result.operation_id)
        if (
            operation is None
            or operation.status is RuntimeOperationStatus.FINAL
            or operation.transfer_id != result.identity.transfer_id
            or operation.transfer_attempt_id != result.identity.attempt_id
            or operation.transfer_dispatch_id != result.dispatch_id
            or operation.transfer_direction is None
            or operation.runtime_id != result.identity.runtime_id
            or operation.generation != result.identity.runner_generation
        ):
            return
        try:
            mapped = runner_transfer_result_from_message(
                result,
                direction=RunnerTransferDirection(operation.transfer_direction.value),
            )
        except KeyError, ValueError:
            await self._append_transfer_result_error(
                operation,
                message,
                error_code="RUNNER_TRANSFER_PROTOCOL_VIOLATION",
            )
            return
        await self.transfer_result_sink.handle(
            mapped,
            request_id=message.request_id,
        )

    async def _append_transfer_result_error(
        self,
        operation: RuntimeOperationMetadata,
        message: runtime_runner_control_pb2.RunnerMessage,
        *,
        error_code: str,
    ) -> None:
        """Settle Transfer State before finalizing an unusable transfer result."""
        await self.transfer_result_sink.handle_failure(
            operation,
            request_id=message.request_id,
            error_code=error_code,
            failure=(
                RuntimeTransferFailure.FENCED
                if error_code == "RUNNER_TRANSFER_PROTOCOL_VIOLATION"
                else RuntimeTransferFailure.STREAM
            ),
        )

    async def _append_runner_event(
        self,
        message: runtime_runner_control_pb2.RunnerMessage,
    ) -> None:
        event = runner_event_from_message(
            message.operation_event,
            request_id=message.request_id,
        )
        operation_id = f"operation:{event.request_id}"
        operation = await self.coordination_store.get_operation(operation_id)
        if operation is None or operation.status is RuntimeOperationStatus.FINAL:
            return
        await self.control_protocol.append_reply_event(
            RuntimeReplyEvent(
                request_id=event.request_id,
                runtime_id=event.runtime_id,
                generation=event.generation,
                event_type=RuntimeReplyEventType(event.event_type.value),
                payload=dict(event.payload),
                created_at=event.created_at,
                final=event.final,
            ),
            reply_stream_id=operation.reply_stream_id,
            operation_id=operation_id,
            expected_target=RuntimeCoordinationTarget.RUNNER,
            expected_subject_id=event.runtime_id,
        )


def add_runtime_runner_control_servicer(
    server: grpc.aio.Server,
    *,
    control_protocol: RuntimeControlProtocolService,
    coordination_store: RuntimeCoordinationStore,
    state_sink: RuntimeRunnerStateSink,
    owner_replica_id: str,
    consumer_id: str,
    runner_authenticator: RuntimeRunnerCredentialAuthenticator,
    connection_registrar: RuntimeRunnerConnectionRegistrar,
    transfer_result_sink: RuntimeRunnerTransferResultSink,
    stream_session_offer_provider: RuntimeStreamSessionOfferProvider,
    browser_configuration: BrowserConfigurationIntentReader | None,
    browser_reconciler: BrowserConfigurationReconciler | None,
    operation_block_ms: int = _DEFAULT_OPERATION_BLOCK_MS,
) -> None:
    """Add the Agent Runtime Runner Control servicer to a gRPC server."""
    runtime_runner_control_pb2_grpc.add_RuntimeRunnerControlServicer_to_server(
        RuntimeRunnerControlGrpcServicer(
            control_protocol=control_protocol,
            coordination_store=coordination_store,
            state_sink=state_sink,
            owner_replica_id=owner_replica_id,
            consumer_id=consumer_id,
            runner_authenticator=runner_authenticator,
            connection_registrar=connection_registrar,
            transfer_result_sink=transfer_result_sink,
            stream_session_offer_provider=stream_session_offer_provider,
            browser_configuration=browser_configuration,
            browser_reconciler=browser_reconciler,
            operation_block_ms=operation_block_ms,
        ),
        server,
    )


async def _first_register_message(
    request_iterator: AsyncIterator[runtime_runner_control_pb2.RunnerMessage],
    context: grpc.aio.ServicerContext[
        runtime_runner_control_pb2.RunnerMessage,
        runtime_runner_control_pb2.RunnerControlMessage,
    ],
) -> runtime_runner_control_pb2.RunnerMessage:
    try:
        first_message = await anext(request_iterator)
    except StopAsyncIteration:
        await context.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            "Runner register message required",
        )
        raise AssertionError("unreachable") from None
    if first_message.WhichOneof("payload") != "register":
        await context.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            "Runner register message required",
        )
        raise AssertionError("unreachable") from None
    return first_message


async def _outbound_messages(
    outbound: asyncio.Queue[_RunnerOutbound],
    inbound_task: asyncio.Task[None],
    operation_task: asyncio.Task[None],
    offer_task: asyncio.Task[None],
    *,
    control_protocol: RuntimeControlProtocolService,
    authorize: Callable[[], Awaitable[bool]],
) -> AsyncIterator[runtime_runner_control_pb2.RunnerControlMessage]:
    get_task = asyncio.create_task(outbound.get())
    try:
        while True:
            done, _pending = await asyncio.wait(
                {inbound_task, operation_task, offer_task, get_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if get_task in done:
                item = get_task.result()
                if not await authorize():
                    return
                if isinstance(item, _RunnerOutboundItem):
                    try:
                        yield item.message
                    finally:
                        await _ack_outbound_item(control_protocol, item)
                else:
                    yield item
                get_task = asyncio.create_task(outbound.get())
                continue
            for task in (inbound_task, operation_task, offer_task):
                if task in done:
                    await task
                    return
    finally:
        get_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await get_task


async def _ack_outbound_item(
    control_protocol: RuntimeControlProtocolService,
    item: _RunnerOutboundItem,
) -> None:
    if item.ack_envelope is None:
        return
    await control_protocol.ack_claimed_request(item.ack_envelope)


def _registration(
    message: runtime_runner_control_pb2.RunnerMessage,
    *,
    owner_replica_id: str,
    runtime_id: str,
    credential_id: str,
) -> RuntimeRunnerRegistration:
    register = message.register
    if not register.HasField("runtime_configuration"):
        raise ValueError("Runner registration configuration evidence is required.")
    return RuntimeRunnerRegistration(
        runtime_id=runtime_id,
        runner_id=register.runner_id,
        protocol_version=register.protocol_version,
        capabilities=RuntimeProtocolCapabilities(tuple(register.capabilities)),
        health=register.health,
        workspace_path=register.workspace_path,
        metadata=dict(register.metadata),
        auth_credential_id=credential_id,
        runtime_configuration=runner_runtime_configuration_evidence_from_message(
            register.runtime_configuration
        ),
        connection_id=message.connection_id,
        owner_replica_id=owner_replica_id,
    )


def _runner_transfer_intent(
    envelope: RuntimeRequestEnvelope,
) -> runtime_runner_control_pb2.RunnerTransferIntent:
    payload = envelope.payload
    transfer_id = _str_payload(payload, "transfer_id")
    attempt_id = _str_payload(payload, "attempt_id")
    runtime_id = _str_payload(payload, "runtime_id")
    _int_payload(payload, "desired_generation")
    direction = _str_payload(payload, "direction")
    operation_id = _str_payload(payload, "operation_id")
    dispatch_id = _str_payload(payload, "dispatch_id")
    source_transport_value = payload.get(
        "source_transport",
        RunnerTransferSourceTransport.TRANSFER_OBJECT.value,
    )
    if not isinstance(source_transport_value, str):
        raise ValueError("Transfer source transport must be a string")
    source_transports = {
        RunnerTransferSourceTransport.TRANSFER_OBJECT.value: (
            runtime_runner_control_pb2.RUNNER_TRANSFER_SOURCE_TRANSPORT_TRANSFER_OBJECT
        ),
        RunnerTransferSourceTransport.DIRECT_OBJECT.value: (
            runtime_runner_control_pb2.RUNNER_TRANSFER_SOURCE_TRANSPORT_DIRECT_OBJECT
        ),
    }
    try:
        source_transport = source_transports[source_transport_value]
    except KeyError:
        raise ValueError("Transfer source transport is invalid") from None
    upload_transport_value = payload.get(
        "upload_transport",
        RunnerTransferUploadTransport.CONTROL_STREAM.value,
    )
    if not isinstance(upload_transport_value, str):
        raise ValueError("Transfer upload transport must be a string")
    upload_transports = {
        RunnerTransferUploadTransport.CONTROL_STREAM.value: (
            runtime_runner_control_pb2.RUNNER_TRANSFER_UPLOAD_TRANSPORT_CONTROL_STREAM
        ),
        RunnerTransferUploadTransport.DIRECT_OBJECT.value: (
            runtime_runner_control_pb2.RUNNER_TRANSFER_UPLOAD_TRANSPORT_DIRECT_OBJECT
        ),
    }
    try:
        upload_transport = upload_transports[upload_transport_value]
    except KeyError:
        raise ValueError("Transfer upload transport is invalid") from None
    if (
        upload_transport
        == runtime_runner_control_pb2.RUNNER_TRANSFER_UPLOAD_TRANSPORT_DIRECT_OBJECT
        and direction != RunnerTransferDirection.UPLOAD.value
    ):
        raise ValueError("Direct object upload requires UPLOAD direction")
    deadline_at = envelope.deadline_at
    if deadline_at is None or envelope.body_stream_id is not None:
        raise ValueError("Transfer intent requires metadata-only deadline routing")
    message = runtime_runner_control_pb2.RunnerTransferIntent(
        identity=runtime_runner_transfer_pb2.TransferIdentity(
            transfer_id=transfer_id,
            attempt_id=attempt_id,
            runtime_id=runtime_id,
            runner_generation=envelope.generation,
        ),
        direction=(
            runtime_runner_transfer_pb2.TRANSFER_DIRECTION_DOWNLOAD
            if direction == "download"
            else runtime_runner_transfer_pb2.TRANSFER_DIRECTION_UPLOAD
        ),
        operation_id=operation_id,
        runtime_path=_str_payload(payload, "runtime_path"),
        deadline_at=_timestamp(deadline_at),
        protocol_version="2026-07-25",
        capability="file.transfer.v1",
        dispatch_id=dispatch_id,
        source_transport=source_transport,
        upload_transport=upload_transport,
    )
    owner_session_id = payload.get("owner_session_id")
    if isinstance(owner_session_id, str):
        message.owner_session_id = owner_session_id
    overwrite = payload.get("overwrite")
    if isinstance(overwrite, bool):
        message.overwrite = overwrite
    expected_size = payload.get("expected_size")
    if isinstance(expected_size, int):
        message.expected_size = expected_size
    expected_sha256 = payload.get("expected_sha256")
    if isinstance(expected_sha256, str):
        message.expected_sha256 = expected_sha256
    conflict_precondition = payload.get("conflict_precondition")
    if conflict_precondition is not None:
        if not isinstance(conflict_precondition, str):
            raise ValueError("Transfer conflict precondition must be a base64 string")
        try:
            decoded = base64.b64decode(
                conflict_precondition.encode("ascii"),
                altchars=b"-_",
                validate=True,
            )
        except UnicodeEncodeError, ValueError:
            raise ValueError(
                "Transfer conflict precondition must be URL-safe base64"
            ) from None
        if not 1 <= len(decoded) <= _MAX_CONFLICT_PRECONDITION_BYTES:
            raise ValueError("Transfer conflict precondition is outside bounds")
        if base64.urlsafe_b64encode(decoded).decode("ascii") != conflict_precondition:
            raise ValueError(
                "Transfer conflict precondition must use canonical URL-safe base64"
            )
        message.conflict_precondition = decoded
    return message


def _runner_transfer_cancel(
    envelope: RuntimeRequestEnvelope,
) -> runtime_runner_control_pb2.RunnerTransferCancel:
    payload = envelope.payload
    reason = _str_payload(payload, "reason")
    reasons = {
        "caller": (runtime_runner_control_pb2.RUNNER_TRANSFER_CANCEL_REASON_CALLER),
        "deadline": (runtime_runner_control_pb2.RUNNER_TRANSFER_CANCEL_REASON_DEADLINE),
        "superseded": (
            runtime_runner_control_pb2.RUNNER_TRANSFER_CANCEL_REASON_SUPERSEDED
        ),
        "shutdown": (runtime_runner_control_pb2.RUNNER_TRANSFER_CANCEL_REASON_SHUTDOWN),
    }
    if envelope.body_stream_id is not None or reason not in reasons:
        raise ValueError("Transfer cancellation requires bounded metadata routing")
    runner_generation = _int_payload(payload, "runner_generation")
    if runner_generation != envelope.generation:
        raise ValueError("Transfer cancellation generation does not match")
    return runtime_runner_control_pb2.RunnerTransferCancel(
        identity=runtime_runner_transfer_pb2.TransferIdentity(
            transfer_id=_str_payload(payload, "transfer_id"),
            attempt_id=_str_payload(payload, "attempt_id"),
            runtime_id=_str_payload(payload, "runtime_id"),
            runner_generation=runner_generation,
        ),
        operation_id=_str_payload(payload, "operation_id"),
        dispatch_id=_str_payload(payload, "dispatch_id"),
        reason=reasons[reason],
    )


def _copy_operation_payload(
    message: runtime_runner_control_pb2.RunnerOperationRequest,
    operation_type: str,
    payload: dict[str, JsonValue],
) -> None:
    if operation_type.startswith("browser."):
        message.browser.canonical_command = browser_command_to_wire(
            operation_type, payload
        )
        return
    if operation_type == "bash":
        message.bash.command = _str_payload(payload, "command")
        timeout_seconds = _optional_int_payload(payload, "timeout_seconds")
        if timeout_seconds is not None:
            message.bash.timeout_seconds = timeout_seconds
        env = payload.get("env")
        if isinstance(env, dict):
            message.bash.env.update(
                {
                    str(key): value
                    for key, value in env.items()
                    if isinstance(value, str)
                }
            )
        return
    if operation_type == VAULT_FILE_READ:
        message.vault_file_read.path = _str_payload(payload, "path")
        message.vault_file_read.recipient_public_key = _str_payload(
            payload, "recipient_public_key"
        )
        return
    if operation_type in {"file.read", "file.download"}:
        message.file_read.path = _str_payload(payload, "path")
        message.file_read.offset = _int_payload(payload, "offset")
        max_bytes = _optional_int_payload(payload, "max_bytes")
        if max_bytes is not None:
            message.file_read.max_bytes = max_bytes
        return
    if operation_type == "file.read_text":
        message.file_read_text.path = _str_payload(payload, "path")
        message.file_read_text.character_offset = _int_payload(
            payload,
            "character_offset",
        )
        message.file_read_text.max_characters = _int_payload(
            payload,
            "max_characters",
        )
        message.file_read_text.encoding = _str_payload(payload, "encoding")
        return
    if operation_type in {"file.write", "file.upload"}:
        message.file_write.path = _str_payload(payload, "path")
        message.file_write.total_bytes = _int_payload(payload, "total_bytes")
        return
    if operation_type == "file.apply_patch":
        message.file_apply_patch.base_path = _str_payload(payload, "base_path")
        message.file_apply_patch.total_bytes = _int_payload(payload, "total_bytes")
        message.file_apply_patch.schema_version = _int_payload(
            payload, "schema_version"
        )
        return
    if operation_type == "file.edit":
        message.file_edit.path = _str_payload(payload, "path")
        message.file_edit.old_string = _str_payload(payload, "old_string")
        message.file_edit.new_string = _str_payload(payload, "new_string")
        message.file_edit.replace_all = _bool_payload(payload, "replace_all")
        return
    if operation_type == "file.list":
        message.file_list.path = _str_payload(payload, "path")
        message.file_list.recursive = _bool_payload(payload, "recursive")
        message.file_list.exclude_patterns.extend(
            _str_list_payload(payload, "exclude_patterns")
        )
        return
    if operation_type == "file.glob":
        message.file_glob.pattern = _str_payload(payload, "pattern")
        message.file_glob.exclude_patterns.extend(
            _str_list_payload(payload, "exclude_patterns")
        )
        return
    if operation_type == "file.grep":
        message.file_grep.path = _str_payload(payload, "path")
        message.file_grep.pattern = _str_payload(payload, "pattern")
        recursive = _optional_bool_payload(payload, "recursive")
        if recursive is not None:
            message.file_grep.recursive = recursive
        message.file_grep.exclude_patterns.extend(
            _str_list_payload(payload, "exclude_patterns")
        )
        message.file_grep.max_matching_files = _int_payload(
            payload, "max_matching_files"
        )
        message.file_grep.max_lines_per_file = _int_payload(
            payload, "max_lines_per_file"
        )
        return
    if operation_type == "file.stat":
        message.file_stat.path = _str_payload(payload, "path")
        return
    if operation_type == "process.observe":
        message.process_observe.after_revision = _int_payload(payload, "after_revision")
        message.process_observe.timeout_ms = _int_payload(payload, "timeout_ms")
        return
    if operation_type in {"process.start", VAULT_PROCESS_START}:
        if operation_type == VAULT_PROCESS_START:
            message.vault_process_start.sealed_environment = _str_payload(
                payload, "sealed_environment"
            )
            launch = message.vault_process_start.launch
        else:
            launch = message.process_start
        launch.command = _str_payload(payload, "command")
        launch.fire_and_forget = payload.get("fire_and_forget") is True
        workdir = _optional_str_payload(payload, "workdir")
        if workdir is not None:
            launch.workdir = workdir
        launch.yield_time_ms = _int_payload(payload, "yield_time_ms")
        launch.max_output_bytes = _int_payload(payload, "max_output_bytes")
        env = payload.get("env")
        if isinstance(env, dict):
            launch.env.update(
                {
                    str(key): value
                    for key, value in env.items()
                    if isinstance(value, str)
                }
            )
        return
    if operation_type == "process.write":
        message.process_write.process_id = _str_payload(payload, "process_id")
        message.process_write.stdin = _str_payload(payload, "stdin")
        message.process_write.yield_time_ms = _int_payload(payload, "yield_time_ms")
        message.process_write.max_output_bytes = _int_payload(
            payload, "max_output_bytes"
        )
        return
    if operation_type == "file.delete":
        message.file_delete.path = _str_payload(payload, "path")
        message.file_delete.recursive = _bool_payload(payload, "recursive")
        return
    if operation_type == "file.mkdir":
        message.file_mkdir.path = _str_payload(payload, "path")
        message.file_mkdir.parents = _bool_payload(payload, "parents")
        return
    if operation_type == "file.move":
        message.file_move.source_path = _str_payload(payload, "source_path")
        message.file_move.destination_path = _str_payload(payload, "destination_path")
        message.file_move.overwrite = _bool_payload(payload, "overwrite")
        return
    if operation_type == "process.terminate_session":
        message.process_terminate_session.owner_session_id = _str_payload(
            payload, "owner_session_id"
        )
        return
    if operation_type == "file.bulk_delete":
        message.file_bulk_delete.paths.extend(_str_list_payload(payload, "paths"))
        message.file_bulk_delete.recursive = _bool_payload(payload, "recursive")
        return
    if operation_type == "file.bulk_move":
        message.file_bulk_move.source_paths.extend(
            _str_list_payload(payload, "source_paths")
        )
        message.file_bulk_move.destination_directory = _str_payload(
            payload, "destination_directory"
        )
        message.file_bulk_move.overwrite = _bool_payload(payload, "overwrite")
        return
    if operation_type == "list_git_refs":
        message.git_list_refs.source_project_path = _str_payload(
            payload, "source_project_path"
        )
        return
    if operation_type == "create_git_worktree":
        message.git_create_worktree.source_project_path = _str_payload(
            payload, "source_project_path"
        )
        message.git_create_worktree.worktree_path = _str_payload(
            payload, "worktree_path"
        )
        message.git_create_worktree.branch_name = _str_payload(payload, "branch_name")
        message.git_create_worktree.starting_ref = _str_payload(payload, "starting_ref")
        return
    if operation_type == "inspect_git_worktree":
        message.git_inspect_worktree.source_project_path = _str_payload(
            payload, "source_project_path"
        )
        message.git_inspect_worktree.worktree_path = _str_payload(
            payload, "worktree_path"
        )
        message.git_inspect_worktree.branch_name = _str_payload(payload, "branch_name")
        return
    if operation_type == "discover_managed_git_worktrees":
        message.git_discover_managed_worktrees.SetInParent()
        return
    if operation_type == "remove_discovered_git_worktree":
        message.git_remove_discovered_worktree.worktree_path = _str_payload(
            payload,
            "worktree_path",
        )
        message.git_remove_discovered_worktree.repository_anchor_path = _str_payload(
            payload,
            "repository_anchor_path",
        )
        message.git_remove_discovered_worktree.branch_name = _str_payload(
            payload,
            "branch_name",
        )
        message.git_remove_discovered_worktree.fingerprint = _str_payload(
            payload,
            "fingerprint",
        )
        message.git_remove_discovered_worktree.force = _bool_payload(payload, "force")
        return
    if operation_type == "remove_git_worktree":
        message.git_remove_worktree.source_project_path = _str_payload(
            payload, "source_project_path"
        )
        message.git_remove_worktree.worktree_path = _str_payload(
            payload, "worktree_path"
        )
        message.git_remove_worktree.force = _bool_payload(payload, "force")
        message.git_remove_worktree.branch_name = _str_payload(payload, "branch_name")
        return
    if operation_type == "delete_git_branch":
        message.git_delete_branch.source_project_path = _str_payload(
            payload, "source_project_path"
        )
        message.git_delete_branch.branch_name = _str_payload(payload, "branch_name")
        return


def _str_payload(payload: dict[str, JsonValue], key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _optional_str_payload(payload: dict[str, JsonValue], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None


def _int_payload(payload: dict[str, JsonValue], key: str) -> int:
    value = _optional_int_payload(payload, key)
    return value if value is not None else 0


def _optional_int_payload(payload: dict[str, JsonValue], key: str) -> int | None:
    value = payload.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _bool_payload(payload: dict[str, JsonValue], key: str) -> bool:
    value = payload.get(key)
    return value if isinstance(value, bool) else False


def _optional_bool_payload(payload: dict[str, JsonValue], key: str) -> bool | None:
    value = payload.get(key)
    return value if isinstance(value, bool) else None


def _str_list_payload(payload: dict[str, JsonValue], key: str) -> list[str]:
    value = payload.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _deadline_expired(envelope: RuntimeRequestEnvelope, now: datetime) -> bool:
    return envelope.deadline_at is not None and envelope.deadline_at <= now


def _runner_terminal_open_intent(
    envelope: RuntimeRequestEnvelope,
) -> RunnerTerminalOpenIntent:
    payload = _terminal_payload(
        envelope,
        required={
            "terminal_id",
            "working_directory",
            "columns",
            "rows",
            "idle_deadline_at",
            "maximum_deadline_at",
            "data_stream_grace_deadline_at",
            "stream_nonce",
            "initial_stream_generation",
        },
    )
    owner_session_id = envelope.payload.get("owner_session_id")
    if not isinstance(owner_session_id, str):
        raise ValueError("Terminal owner_session_id is required")
    return RunnerTerminalOpenIntent(
        identity=RunnerTerminalIdentity(
            terminal_id=_required_str(payload, "terminal_id"),
            runtime_id=envelope.runtime_id,
            runner_generation=envelope.generation,
        ),
        owner_session_id=owner_session_id,
        working_directory=_required_str(payload, "working_directory"),
        columns=_required_int(payload, "columns"),
        rows=_required_int(payload, "rows"),
        idle_deadline_at=_required_datetime(payload, "idle_deadline_at"),
        maximum_deadline_at=_required_datetime(payload, "maximum_deadline_at"),
        data_stream_grace_deadline_at=_required_datetime(
            payload,
            "data_stream_grace_deadline_at",
        ),
        stream_nonce=_required_str(payload, "stream_nonce"),
        initial_stream_generation=_required_int(
            payload,
            "initial_stream_generation",
        ),
    )


def _runner_terminal_terminate_intent(
    envelope: RuntimeRequestEnvelope,
) -> RunnerTerminalTerminateIntent:
    payload = _terminal_payload(
        envelope,
        required={"terminal_id", "reason"},
    )
    return RunnerTerminalTerminateIntent(
        identity=RunnerTerminalIdentity(
            terminal_id=_required_str(payload, "terminal_id"),
            runtime_id=envelope.runtime_id,
            runner_generation=envelope.generation,
        ),
        reason=RunnerTerminalTerminationReason(_required_str(payload, "reason")),
    )


def _terminal_payload(
    envelope: RuntimeRequestEnvelope,
    *,
    required: set[str],
) -> dict[str, JsonValue]:
    payload = envelope.payload.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Terminal intent payload must be an object")
    if set(payload) != required:
        raise ValueError("Terminal intent payload fields are invalid")
    return payload


def _required_str(payload: dict[str, JsonValue], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str):
        raise ValueError(f"Terminal intent {key} must be a string")
    return value


def _required_int(payload: dict[str, JsonValue], key: str) -> int:
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Terminal intent {key} must be an integer")
    return value


def _required_datetime(
    payload: dict[str, JsonValue],
    key: str,
) -> datetime:
    value = _required_str(payload, key)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Terminal intent {key} must be ISO 8601") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Terminal intent {key} must be timezone-aware")
    return parsed


def _validate_transfer_result_lookup(
    result: runtime_runner_control_pb2.RunnerTransferResult,
) -> None:
    """Bound untrusted transfer result fields before constructing store keys."""
    for name, value in (
        ("transfer_id", result.identity.transfer_id),
        ("attempt_id", result.identity.attempt_id),
        ("runtime_id", result.identity.runtime_id),
        ("operation_id", result.operation_id),
        ("dispatch_id", result.dispatch_id),
    ):
        size = len(value.encode())
        if size < 1 or size > 128:
            raise ValueError(f"{name} must be between 1 and 128 UTF-8 bytes")
    if result.identity.runner_generation <= 0:
        raise ValueError("runner_generation must be positive")
    if result.HasField("sha256") and (
        len(result.sha256) != 64
        or result.sha256.lower() != result.sha256
        or any(character not in "0123456789abcdef" for character in result.sha256)
    ):
        raise ValueError("sha256 must be lowercase hexadecimal")


def _timestamp(value: datetime) -> timestamp_pb2.Timestamp:
    timestamp = timestamp_pb2.Timestamp()
    timestamp.FromDatetime(value.astimezone(UTC))
    return timestamp


def _error(
    request_id: str,
    code: str,
    message: str | None = None,
) -> runtime_runner_control_pb2.RunnerControlMessage:
    return runtime_runner_control_pb2.RunnerControlMessage(
        request_id=request_id,
        error=runtime_runner_control_pb2.RunnerError(
            code=code,
            message=message or code,
        ),
    )
