import logging
from unittest.mock import AsyncMock, create_autospec

import pytest
from pydantic import SecretStr

from azents.broker.broadcast import BaseWebSocketBroadcast
from azents.broker.types import SessionBroker
from azents.core.vault_request import VaultRequestSubmission, VaultRequestValue
from azents.repos.agent_vault import AgentVaultRepository, VaultManager
from azents.repos.agent_vault_requests import (
    AgentVaultRequestRepository,
    VaultRequestScope,
)
from azents.repos.mailbox.admission import MailboxAdmissionRepository
from azents.services.agent_vault_requests import (
    AgentVaultRequestService,
    VaultRequestInvalidation,
)


@pytest.mark.asyncio
async def test_post_commit_failures_log_origin_without_exception_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repository = create_autospec(AgentVaultRequestRepository, instance=True)
    broker = create_autospec(SessionBroker, instance=True)
    broadcast = create_autospec(BaseWebSocketBroadcast, instance=True)
    settled = False

    async def settle(*args: object, **kwargs: object) -> None:
        nonlocal settled
        settled = True

    async def fail_after_commit(*args: object, **kwargs: object) -> None:
        assert settled
        raise OSError("private-exception-value")

    repository.submit = AsyncMock(side_effect=settle)
    broker.send_message = AsyncMock(side_effect=fail_after_commit)
    broadcast.publish = AsyncMock(side_effect=fail_after_commit)
    service = AgentVaultRequestService(
        repository=repository,
        vault=create_autospec(AgentVaultRepository, instance=True),
        admission=create_autospec(MailboxAdmissionRepository, instance=True),
        broker=broker,
        invalidation=VaultRequestInvalidation(broadcast=broadcast),
    )

    await service.submit(
        VaultRequestScope("session", "agent", VaultManager("workspace", "manager")),
        "request",
        VaultRequestSubmission(
            values=(VaultRequestValue(name="token", value=SecretStr("test-value")),)
        ),
    )

    assert settled
    assert "private-exception-value" not in caplog.text
    assert "test-value" not in caplog.text
    records = [record for record in caplog.records if record.name == service.__module__]
    assert len(records) == 2
    allowed_fields = vars(logging.makeLogRecord({})).keys() | {
        "message",
        "asctime",
        "session_id",
        "request_id",
        "error_type",
        "error_frames",
    }
    for record in records:
        assert vars(record).keys() <= allowed_fields
        assert vars(record)["session_id"] == "session"
        assert vars(record)["request_id"] == "request"
        assert vars(record)["error_type"] == "OSError"
        frames = vars(record)["error_frames"]
        assert any(frame["function"] == "fail_after_commit" for frame in frames)
        assert "private-exception-value" not in repr(vars(record))
