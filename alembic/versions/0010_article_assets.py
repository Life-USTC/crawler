"""Track current document links and unfinished publication refreshes."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010_article_assets"
down_revision: str | Sequence[str] | None = "0009_article_duplicate_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("articles")
    if not any(column["name"] == "document_link_count" for column in columns):
        op.add_column("articles", sa.Column("document_link_count", sa.Integer))
    op.create_table(
        "article_assets",
        sa.Column(
            "article_url",
            sa.Text,
            sa.ForeignKey("articles.url", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("asset_url", sa.Text, primary_key=True),
        sa.Column("pending", sa.Integer, nullable=False, server_default="0"),
        if_not_exists=True,
    )
    op.create_index("article_assets_url_idx", "article_assets", ["asset_url"], if_not_exists=True)
    op.create_index(
        "article_assets_pending_idx",
        "article_assets",
        ["article_url"],
        sqlite_where=sa.text("pending = 1"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("article_assets", if_exists=True)
    op.drop_column("articles", "document_link_count")
