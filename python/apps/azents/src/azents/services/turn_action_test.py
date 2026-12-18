"""TurnAction capability registry tests."""

from unittest.mock import create_autospec

import pytest
from pydantic import ValidationError

from azents.core.enums import AgentSessionRunState
from azents.core.inference_profile import RequestedInferenceProfile
from azents.core.skill_projection import (
    SkillProjectionItem,
    SkillProjectionSnapshot,
    SkillProjectionState,
)
from azents.core.vfs import IMAGEGEN_SKILL_URI
from azents.engine.events.action_messages import (
    AgentCreateGitWorktreeAction,
    AgentRemoveGitWorktreeAction,
    CleanupOrphanGitWorktreesAction,
    CreateGitWorktreeAction,
    CreateSessionWorkingFolderAction,
    GoalAction,
    OperationAction,
    PublicTurnAction,
    SkillAction,
    TurnAction,
)
from azents.repos.skill_state_store import SkillStateStore
from azents.repos.vfs_projection_operations import (
    VfsProjectionOperationProtocol,
    VfsRunSnapshot,
)

from .turn_action import (
    TurnActionAdmissionError,
    TurnActionCapabilityRegistry,
    TurnActionCatalogContext,
    TurnActionPreparationContext,
    TurnActionPreparationEffect,
)
from .vfs import ReleaseVfsCatalog, VfsProjectionService

_PROFILE = RequestedInferenceProfile(
    model_target_label="default",
    reasoning_effort=None,
    enabled_execution_options=[],
)


class _SkillStore(SkillStateStore):
    """Skill projection store test double."""

    def __init__(self, state: SkillProjectionState | None = None) -> None:
        self.state = state or SkillProjectionState()

    async def load(self, agent_id: str, session_id: str) -> SkillProjectionState:
        """Return the configured projection."""
        del agent_id, session_id
        return self.state


def _registry(
    skill_store: _SkillStore | None = None,
) -> TurnActionCapabilityRegistry:
    """Create a registry whose stateful dependencies are not used by policy tests."""
    return TurnActionCapabilityRegistry(
        skill_store=skill_store or _SkillStore(),
        vfs_projection_service=None,
    )


def _agent_create_action() -> AgentCreateGitWorktreeAction:
    return AgentCreateGitWorktreeAction(
        bridge_identity="bridge-create",
        originating_run_id="run-origin",
        client_tool_call_id="call-create",
        session_agent_context_id="context-1",
        originating_agent_session_id="session-1",
        source_project_id="project-1",
        source_project_path="/workspace/agent/source",
        starting_ref=None,
        branch_name=None,
    )


def _agent_remove_action() -> AgentRemoveGitWorktreeAction:
    return AgentRemoveGitWorktreeAction(
        bridge_identity="bridge-remove",
        originating_run_id="run-origin",
        client_tool_call_id="call-remove",
        session_agent_context_id="context-1",
        originating_agent_session_id="session-1",
        worktree_project_id="project-2",
        worktree_allocation_id="allocation-1",
        worktree_path="/workspace/agent/worktree",
        force=False,
    )


@pytest.mark.parametrize(
    ("action", "visibility", "inference_required", "operation"),
    [
        (GoalAction(), "composer", True, False),
        (SkillAction(skill_path="/skills/review/SKILL.md"), "composer", True, False),
        (
            CreateGitWorktreeAction(
                source_project_path="/workspace/agent/source",
                starting_ref="main",
            ),
            "direct",
            False,
            True,
        ),
        (CleanupOrphanGitWorktreesAction(), "composer", False, True),
        (CreateSessionWorkingFolderAction(), "internal", False, True),
        (_agent_create_action(), "internal", False, True),
        (_agent_remove_action(), "internal", False, True),
    ],
)
def test_policy_covers_every_turn_action(
    action: TurnAction,
    visibility: str,
    inference_required: bool,
    operation: bool,
) -> None:
    """Every closed action discriminator resolves one complete shared policy."""
    policy = _registry().policy_for(action)

    assert policy.action_type == action.type
    assert policy.visibility == visibility
    assert policy.preparation_inference_required is inference_required
    assert policy.operation is operation


@pytest.mark.parametrize(
    "action",
    [
        GoalAction(),
        SkillAction(skill_path="/skills/review/SKILL.md"),
        CreateGitWorktreeAction(
            source_project_path="/workspace/agent/source",
            starting_ref="main",
        ),
        CleanupOrphanGitWorktreesAction(),
    ],
)
def test_public_admission_uses_shared_policy(action: PublicTurnAction) -> None:
    """Public actions share profile and attachment admission behavior."""
    registry = _registry()

    assert (
        registry.validate_public_input(
            action=action,
            message="objective" if isinstance(action, GoalAction) else "",
            attachments=None,
            inference_profile=_PROFILE,
        )
        == _PROFILE
    )
    with pytest.raises(
        TurnActionAdmissionError,
        match="Run-producing input requires an inference profile",
    ):
        registry.validate_public_input(
            action=action,
            message="objective" if isinstance(action, GoalAction) else "",
            attachments=None,
            inference_profile=None,
        )
    with pytest.raises(
        TurnActionAdmissionError,
        match="does not support attachments",
    ):
        registry.validate_public_input(
            action=action,
            message="objective" if isinstance(action, GoalAction) else "",
            attachments=["exchange://file"],
            inference_profile=_PROFILE,
        )


def test_goal_admission_enforces_objective_and_maximum_length() -> None:
    """Goal validation preserves the composer contract."""
    registry = _registry()

    with pytest.raises(TurnActionAdmissionError, match="Goal objective is required"):
        registry.validate_public_input(
            action=GoalAction(),
            message=" ",
            attachments=None,
            inference_profile=_PROFILE,
        )
    with pytest.raises(TurnActionAdmissionError, match="4000 characters or fewer"):
        registry.validate_public_input(
            action=GoalAction(),
            message="x" * 4001,
            attachments=None,
            inference_profile=_PROFILE,
        )


def test_decode_rejects_non_turn_and_unknown_actions() -> None:
    """Persisted decoding does not admit actions outside the closed TurnAction set."""
    registry = _registry()

    with pytest.raises(ValidationError):
        registry.decode({"type": "command", "name": "compact"})
    with pytest.raises(ValidationError):
        registry.decode({"type": "future_action"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        CreateGitWorktreeAction(
            source_project_path="/workspace/agent/source",
            starting_ref="main",
        ),
        CleanupOrphanGitWorktreesAction(),
        CreateSessionWorkingFolderAction(),
        _agent_create_action(),
        _agent_remove_action(),
    ],
)
async def test_operation_preparation_returns_neutral_handoff(
    action: OperationAction,
) -> None:
    """Operation actions remain neutral until the Worker executor boundary."""
    prepared = await _registry().prepare(
        action=action,
        context=TurnActionPreparationContext(
            agent_id="agent-1",
            session_id="session-1",
            workspace_id="workspace-1",
            active_run_id="run-1",
            mailbox_item_id="mailbox-1",
            content="",
        ),
    )

    assert prepared.events == []
    assert prepared.append_user_message is False
    assert prepared.effect is TurnActionPreparationEffect.NEUTRAL
    assert prepared.handled_failure is None
    assert prepared.operation_action == action


@pytest.mark.asyncio
async def test_catalog_combines_static_and_projection_owned_definitions() -> None:
    """Catalog discovery preserves ordering, policy, hints, and Skill metadata."""
    skill = SkillProjectionItem(
        id="skill-1",
        source_kind="project_claude",
        project_id="project-1",
        project_path="/workspace/agent/project",
        skill_dir_path="/workspace/agent/project/.claude/skills/review",
        skill_path="/workspace/agent/project/.claude/skills/review/SKILL.md",
        slug="review",
        name="Review",
        description="Review code.",
        body="Skill body",
        content_hash="hash",
        source_label="project",
        relative_hint=".claude/skills/review",
    )
    registry = _registry(
        _SkillStore(
            SkillProjectionState(
                latest=SkillProjectionSnapshot(items=[skill]),
                active=SkillProjectionSnapshot(),
            )
        )
    )

    definitions = await registry.list_definitions(
        TurnActionCatalogContext(
            agent_id="agent-1",
            session_id="session-1",
            workspace_id="workspace-1",
            run_state=AgentSessionRunState.IDLE,
            active_run_id=None,
            goal_in_progress=True,
        )
    )

    assert [definition.action.type for definition in definitions] == [
        "goal",
        "cleanup_orphan_git_worktrees",
        "skill",
    ]
    assert definitions[0].availability_hint is not None
    assert definitions[0].policy.message_max_length == 4000
    assert definitions[1].policy.operation is True
    assert definitions[2].source_label == "project"
    assert definitions[2].relative_hint == ".claude/skills/review"


@pytest.mark.asyncio
async def test_model_only_imagegen_is_not_a_composer_action() -> None:
    """Neither composer view nor exact action preparation can load imagegen."""
    operations = create_autospec(VfsProjectionOperationProtocol, instance=True)
    operations.list_effective_toolkits.return_value = ()
    service = VfsProjectionService(
        operations=operations,
        toolkit_registry={},
        catalog=ReleaseVfsCatalog(),
        required_provider_sources={},
    )
    projection = await service.build_preview(
        agent_id="agent-1", workspace_id="workspace-1"
    )
    assert projection.find(IMAGEGEN_SKILL_URI) is not None
    operations.read_run.return_value = VfsRunSnapshot(
        run_session_id="session-1",
        agent_id="agent-1",
        workspace_id="workspace-1",
        projection=projection,
    )
    registry = TurnActionCapabilityRegistry(
        skill_store=_SkillStore(), vfs_projection_service=service
    )
    ordinary_uri = "azents://skills/azents/skill-creator/SKILL.md"
    for state, run_id in (
        (AgentSessionRunState.IDLE, None),
        (AgentSessionRunState.RUNNING, "run-1"),
    ):
        definitions = await registry.list_definitions(
            TurnActionCatalogContext(
                agent_id="agent-1",
                session_id="session-1",
                workspace_id="workspace-1",
                run_state=state,
                active_run_id=run_id,
                goal_in_progress=False,
            )
        )
        paths = {
            definition.action.skill_path
            for definition in definitions
            if isinstance(definition.action, SkillAction)
        }
        assert IMAGEGEN_SKILL_URI not in paths
        assert ordinary_uri in paths

    context = TurnActionPreparationContext(
        agent_id="agent-1",
        session_id="session-1",
        workspace_id="workspace-1",
        active_run_id="run-1",
        mailbox_item_id="mailbox-1",
        content="",
    )
    denied = await registry.prepare(
        action=SkillAction(skill_path=IMAGEGEN_SKILL_URI), context=context
    )
    assert denied.effect == TurnActionPreparationEffect.FAILED
    assert denied.events == []

    allowed = await registry.prepare(
        action=SkillAction(skill_path=ordinary_uri), context=context
    )
    assert allowed.effect == TurnActionPreparationEffect.ELIGIBLE
    assert len(allowed.events) == 1
