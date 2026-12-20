"""Find the first same-source duplicate without scanning article bodies."""

from collections.abc import Sequence

from alembic import op

revision: str = "0009_article_duplicate_index"
down_revision: str | Sequence[str] | None = "0008_assets_source_url_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "articles_source_content_url_idx",
        "articles",
        ["source_id", "content_hash", "url"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("articles_source_content_url_idx", table_name="articles", if_exists=True)
