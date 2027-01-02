"""index bounded session history search

Revision ID: 5e823e68e436
Revises: dbd8381fc8a3
Create Date: 2027-01-02 10:41:46.378820

"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

_SEARCH_INDEX = "ix_events_history_search"
_ROUTINE_INDEX = "ix_events_routine_notification_execution"

revision: str = "5e823e68e436"
down_revision: str | Sequence[str] | None = "dbd8381fc8a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _drop_index(name: str) -> None:
    op.drop_index(
        name, table_name="events", postgresql_concurrently=True, if_exists=True
    )


def upgrade() -> None:
    """Upgrade schema."""
    with op.get_context().autocommit_block():
        # An interrupted concurrent build can leave an invalid index behind.
        _drop_index(_SEARCH_INDEX)
        op.create_index(
            _SEARCH_INDEX,
            "events",
            ["session_id", "created_at", "id"],
            postgresql_where=sa.text("reverted IS false"),
            postgresql_concurrently=True,
        )
        _drop_index(_ROUTINE_INDEX)
        op.create_index(
            _ROUTINE_INDEX,
            "events",
            ["session_id", sa.text("(payload ->> 'execution_id')")],
            postgresql_where=sa.text(
                "reverted IS false AND kind = 'routine_notification'"
            ),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.get_context().autocommit_block():
        _drop_index(_ROUTINE_INDEX)
        _drop_index(_SEARCH_INDEX)
