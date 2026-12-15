"""retire alternate browser engine

Revision ID: dbd8381fc8a3
Revises: e14d212e0841
Create Date: 2026-12-14 23:21:05.134797

"""

from typing import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "dbd8381fc8a3"
down_revision: str | Sequence[str] | None = "e14d212e0841"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Move retired choices to Patchright and fence their prior intent."""
    op.execute("LOCK TABLE agents IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        UPDATE agents
        SET browser_implementation = 'patchright',
            browser_configuration_intent_id = replace(gen_random_uuid()::text, '-', ''),
            browser_application_state = 'applying',
            browser_observed_runtime_id = NULL,
            browser_observed_runner_generation = NULL,
            browser_application_reason = NULL,
            browser_application_claim_id = NULL,
            browser_application_lease_until = NULL,
            browser_application_next_at = now()
        WHERE browser_implementation <> 'patchright'
        """
    )
    # PostgreSQL cannot rewrite the table while deferred triggers are pending.
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.execute("ALTER TYPE browser_implementation RENAME TO browser_implementation_old")
    op.execute("CREATE TYPE browser_implementation AS ENUM ('patchright')")
    op.execute("ALTER TABLE agents ALTER COLUMN browser_implementation DROP DEFAULT")
    op.execute(
        "ALTER TABLE agents ALTER COLUMN browser_implementation "
        "TYPE browser_implementation "
        "USING browser_implementation::text::browser_implementation"
    )
    op.execute(
        "ALTER TABLE agents ALTER COLUMN browser_implementation "
        "SET DEFAULT 'patchright'"
    )
    op.execute("DROP TYPE browser_implementation_old")


def downgrade() -> None:
    """Restore the old schema without resurrecting retired preferences."""
    op.execute("ALTER TYPE browser_implementation ADD VALUE 'camoufox'")
