"""Keep the image registry of a saved publication across attachment refreshes."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0011_publication_images"
down_revision: str | Sequence[str] | None = "0010_article_assets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("articles")
    if not any(column["name"] == "publication_images_json" for column in columns):
        op.add_column("articles", sa.Column("publication_images_json", sa.Text))


def downgrade() -> None:
    op.drop_column("articles", "publication_images_json")
