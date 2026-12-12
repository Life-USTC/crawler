"""Index article attachment lookups for sync, repairs and local previews."""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_assets_source_url_index"
down_revision: str | Sequence[str] | None = "0007_sync_outbox_batch_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("assets_source_url_idx", "assets", ["source_url"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("assets_source_url_idx", table_name="assets", if_exists=True)
