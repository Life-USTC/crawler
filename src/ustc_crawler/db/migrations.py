from __future__ import annotations

from contextlib import closing
from pathlib import Path

from alembic.config import Config
from sqlalchemy import URL

from alembic import command

from .engine import Database

ALEMBIC_HEAD = "0009_article_duplicate_index"


def _config(database_path: Path) -> Config:
    # Wheels include the checkout's INI and revisions inside the package.
    package = Path(__file__).resolve().parents[1]
    config_path = package / "alembic.ini"
    if not config_path.is_file() and package.parent.name == "src":
        config_path = package.parents[1] / "alembic.ini"
    if not config_path.is_file():
        raise RuntimeError(f"Alembic configuration is missing: {config_path}")
    url = URL.create("sqlite", database=str(database_path))
    config = Config(str(config_path), attributes={"database_url": url})
    # Alembic injects the package directory into %(here)s without escaping
    # literal percent signs for ConfigParser interpolation.
    config.file_config["DEFAULT"]["here"] = str(config_path.parent).replace("%", "%%")
    return config


def upgrade_database(database_path: str | Path) -> None:
    """Upgrade a local database and fail if it cannot reach the known head."""

    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(_config(path), "head")
    # WAL is a database-level setting.  Initialize it once after an explicit
    # migration instead of changing journal mode on every pooled connection.
    with closing(Database(path, create_schema=False)) as database:
        database.assert_schema_head(ALEMBIC_HEAD)
        with database.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
