"""Index the outbox lookup shared by batch delivery and replay."""

from collections.abc import Sequence

from alembic import op

revision: str = "0007_sync_outbox_batch_index"
down_revision: str | Sequence[str] | None = "0006_sync_revision_policy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("sync_outbox_batch_idx", "sync_outbox", ["batch_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("sync_outbox_batch_idx", table_name="sync_outbox", if_exists=True)
