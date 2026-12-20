import os
import sqlite3
import unittest
from contextlib import chdir, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from alembic.config import Config

from alembic import command
from ustc_crawler.db import ALEMBIC_HEAD, upgrade_database
from ustc_crawler.db.migrations import _config
from ustc_crawler.store import Store
from ustc_crawler.web import DashboardStore


def _indexes(db_path: Path) -> dict[str, tuple[str, str | None]]:
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'"
        ).fetchall()
        return {name: (table, sql) for name, table, sql in rows}
    finally:
        connection.close()


class ArchivePathTests(unittest.TestCase):
    def test_crawler_uses_the_requested_file_despite_an_alembic_override(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            other = root / "other.sqlite"
            with patch.dict(os.environ, {"USTC_CRAWLER_DATABASE_URL": f"sqlite:///{other}"}):
                upgrade_database(root / "requested.sqlite")
            self.assertFalse(other.exists())
            with closing(sqlite3.connect(root / "requested.sqlite")) as db:
                self.assertEqual(
                    db.execute("SELECT version_num FROM alembic_version").fetchone(),
                    (ALEMBIC_HEAD,),
                )
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))

    def test_standalone_alembic_honors_its_environment_override(self) -> None:
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        with TemporaryDirectory() as temp, chdir(temp):
            target = Path(temp) / "standalone.sqlite"
            with patch.dict(os.environ, {"USTC_CRAWLER_DATABASE_URL": f"sqlite:///{target}"}):
                command.upgrade(config, "head")
            self.assertIn("assets_source_url_idx", _indexes(target))

    def test_archive_path_is_literal_outside_the_checkout(self) -> None:
        with TemporaryDirectory() as temp, chdir(temp):
            archive = Path("100% 归档 #1?.sqlite" if os.name == "posix" else "100% 归档 #1.sqlite")
            upgrade_database(archive)
            upgrade_database(archive)
            with closing(Store(archive, "data")), closing(DashboardStore(archive, "data")):
                self.assertEqual(list(Path().glob("*.sqlite")), [archive])


class SchemaIndexTests(unittest.TestCase):
    def test_fresh_database_has_lookup_indexes(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            store = Store(db_path, Path(temp) / "data")
            store.close()
            indexes = _indexes(db_path)
            connection = sqlite3.connect(db_path)
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(sync_batches)")}
                default = connection.execute(
                    "SELECT dflt_value FROM pragma_table_info('sync_batches') WHERE name='revision_policy'"
                ).fetchone()
            finally:
                connection.close()

        self.assertIn("pages_sha256_idx", indexes)
        self.assertIn("articles_source_content_url_idx", indexes)
        self.assertIn("article_assets_url_idx", indexes)
        self.assertIn("article_assets_pending_idx", indexes)
        self.assertIn("media_article_url_idx", indexes)
        self.assertIn("article_media_image_idx", indexes)
        self.assertIn("assets_source_url_idx", indexes)
        self.assertIn("sync_batches_status_idx", indexes)
        self.assertIn("sync_outbox_batch_idx", indexes)
        self.assertIn("failures_url_idx", indexes)
        self.assertIn("revision_policy", columns)
        self.assertEqual(default, ("'observedAt'",))

    def test_document_tracking_distinguishes_legacy_articles_after_upgrade(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            upgrade_database(db_path)
            command.downgrade(_config(db_path), "0009_article_duplicate_index")
            self.assertNotIn("article_assets_pending_idx", _indexes(db_path))
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute(
                    "INSERT INTO sources(id,name,organization_level,allowed_hosts,seed_urls,created_at)"
                    " VALUES('news', 'Example', 'university', '[]', '[]', '2026-01-01')"
                )
                db.execute(
                    "INSERT INTO articles(url,source_id,first_seen,last_seen)"
                    " VALUES('https://example.test/1', 'news', '2026-01-01', '2026-01-01')"
                )
            upgrade_database(db_path)
            with closing(sqlite3.connect(db_path)) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT document_link_count, publication_images_json FROM articles"
                    ).fetchall(),
                    [(None, None)],
                )
                self.assertEqual(db.execute("SELECT * FROM article_assets").fetchall(), [])
                self.assertEqual(
                    db.execute(
                        "SELECT partial FROM pragma_index_list('article_assets') "
                        "WHERE name='article_assets_pending_idx'"
                    ).fetchone(),
                    (1,),
                )

    def test_article_duplicate_lookup_uses_a_covering_index_after_upgrade(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            upgrade_database(db_path)
            command.downgrade(_config(db_path), "0008_assets_source_url_index")
            self.assertNotIn("articles_source_content_url_idx", _indexes(db_path))
            with closing(sqlite3.connect(db_path)) as db, db:
                db.executemany(
                    "INSERT INTO sources(id,name,organization_level,allowed_hosts,seed_urls,created_at)"
                    " VALUES(?, 'Example', 'university', '[]', '[]', '2026-01-01')",
                    [("news",), ("other",)],
                )
                db.executemany(
                    "INSERT INTO articles(url,source_id,content_hash,first_seen,last_seen)"
                    " VALUES(?,?,?, '2026-01-01', '2026-01-01')",
                    [
                        ("https://example.test/0", "other", "a" * 64),
                        ("https://example.test/1", "news", "b" * 64),
                        ("https://example.test/4", "news", "a" * 64),
                        ("https://example.test/2", "news", "a" * 64),
                        ("https://example.test/3", "news", "a" * 64),
                    ],
                )

            upgrade_database(db_path)
            params = ("news", "a" * 64, "https://example.test/2")
            with closing(Store(db_path)) as store:
                self.assertEqual(store.article_content_duplicate(*params), "https://example.test/3")
                self.assertEqual(store.article_content_duplicate("news", "c" * 64, ""), "")
            with closing(sqlite3.connect(db_path)) as db:
                plan = db.execute(
                    "EXPLAIN QUERY PLAN SELECT url FROM articles "
                    "WHERE source_id=? AND content_hash=? AND url!=? ORDER BY url LIMIT 1",
                    params,
                ).fetchall()
            self.assertTrue(
                any(
                    "SEARCH articles USING COVERING INDEX articles_source_content_url_idx" in row[3]
                    for row in plan
                ),
                plan,
            )
            self.assertFalse(any("TEMP B-TREE" in row[3] for row in plan), plan)

    def test_attachment_index_preserves_an_existing_archive_and_supports_sync_pages(self) -> None:
        with TemporaryDirectory() as temp:
            data = Path(temp) / "data"
            db_path = data / "crawler.sqlite"
            article = "https://example.test/news/1"
            source = "https://example.test/notice/1"
            with closing(Store(db_path, data)) as store:
                for i, owner in enumerate([article, source, source, article + "0"]):
                    store.save_asset(
                        url=f"https://example.test/{i}.pdf",
                        source_url=owner,
                        body=f"file {i}".encode(),
                        mime_type="application/pdf",
                        error="unavailable" if i == 2 else "",
                    )
                expected = store.asset_paths_for_article(article, source)
                self.assertEqual(len(expected), 2)

            command.downgrade(_config(db_path), "0007_sync_outbox_batch_index")
            self.assertNotIn("assets_source_url_idx", _indexes(db_path))
            with self.assertRaisesRegex(RuntimeError, "db-upgrade"):
                DashboardStore(db_path, data)
            upgrade_database(db_path)
            with closing(Store(db_path, data)) as store:
                self.assertEqual(store.asset_paths_for_article(article, source), expected)
            with closing(DashboardStore(db_path, data)) as dashboard:
                downloads = dashboard.article_attachments(
                    {"url": article, "source_page_url": source}
                )
                self.assertEqual(list(downloads), list(expected))

            with closing(sqlite3.connect(db_path)) as connection:
                for count in (2, 200):  # One article or 100 articles plus source-page aliases.
                    owners = [article, source] + [
                        f"https://example.test/{i}" for i in range(count - 2)
                    ]
                    placeholders = ",".join("?" for _ in owners)
                    plan = connection.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM assets "
                        f"WHERE source_url IN ({placeholders}) AND status=? ORDER BY url",
                        (*owners, "ok"),
                    ).fetchall()
                    self.assertTrue(
                        any(
                            "SEARCH assets USING INDEX assets_source_url_idx" in row[3]
                            for row in plan
                        ),
                        plan,
                    )

    def test_upgrade_indexes_existing_outbox_batch_lookups(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            store = Store(db_path, Path(temp) / "data")
            store.close()
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("DROP INDEX IF EXISTS sync_outbox_batch_idx")
                connection.execute(
                    "UPDATE alembic_version SET version_num='0006_sync_revision_policy'"
                )
                connection.commit()
            finally:
                connection.close()

            upgrade_database(db_path)
            connection = sqlite3.connect(db_path)
            try:
                plan = connection.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM sync_outbox WHERE batch_id = ?",
                    ("existing-batch",),
                ).fetchall()
            finally:
                connection.close()

        self.assertTrue(
            any("SEARCH sync_outbox USING INDEX sync_outbox_batch_idx" in row[3] for row in plan),
            plan,
        )

    def test_frontier_pending_index_is_partial(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            store = Store(db_path, Path(temp) / "data")
            store.close()
            indexes = _indexes(db_path)

        sql = indexes["frontier_pending_idx"][1] or ""
        self.assertIn("WHERE", sql.upper())
        self.assertIn("pending", sql)

    def test_upgrade_is_reentrant_and_converts_legacy_pending_index(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            # Simulate a pre-0005 database: the legacy frontier_pending_idx is
            # a full duplicate of frontier_priority_idx without a WHERE clause.
            store = Store(db_path, Path(temp) / "data")
            store.close()
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("DROP INDEX frontier_pending_idx")
                connection.execute(
                    "CREATE INDEX frontier_pending_idx ON frontier(status, priority DESC, depth, discovered_at)"
                )
                connection.execute(
                    "UPDATE alembic_version SET version_num='0004_sync_snapshots_and_indexes'"
                )
                connection.commit()
            finally:
                connection.close()

            upgrade_database(db_path)
            upgrade_database(db_path)
            indexes = _indexes(db_path)

        sql = indexes["frontier_pending_idx"][1] or ""
        self.assertIn("WHERE", sql.upper())
        self.assertIn("pages_sha256_idx", indexes)

    def test_dedupe_failures_accumulates_attempts_on_surviving_row(self) -> None:
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "crawler.sqlite"
            store = Store(db_path, Path(temp) / "data")
            store.close()
            connection = sqlite3.connect(db_path)
            try:
                connection.execute(
                    "INSERT INTO sources(id,name,organization_level,allowed_hosts,blocked_hosts,seed_urls,aliases,discovery_only,max_images_per_page,created_at)"
                    " VALUES('news','n','university','[]','[]','[]','[]',0,NULL,'2026-01-01')"
                )
                connection.execute("DROP INDEX failures_url_idx")
                # Legacy pre-0005 history: one row per failure occurrence.
                for attempts, error in ((2, "http 503"), (3, "http 500")):
                    connection.execute(
                        "INSERT INTO failures(url,source_id,error,status,attempts,last_seen)"
                        " VALUES('https://example.test/x','news',?,500,?,'2026-01-01')",
                        (error, attempts),
                    )
                connection.execute(
                    "UPDATE alembic_version SET version_num='0004_sync_snapshots_and_indexes'"
                )
                connection.commit()
            finally:
                connection.close()

            upgrade_database(db_path)
            connection = sqlite3.connect(db_path)
            try:
                rows = connection.execute("SELECT url, error, attempts FROM failures").fetchall()
            finally:
                connection.close()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "http 500")
        self.assertEqual(rows[0][2], 5)


if __name__ == "__main__":
    unittest.main()
