import asyncio
import hashlib
import time
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from tests.support import store_core
from ustc_crawler.db.models import Media
from ustc_crawler.models import ArticleDocument, ImageRef, SourceConfig
from ustc_crawler.store import Store, _prepare_asset_file


class AssetStorageTests(unittest.TestCase):
    def test_large_asset_is_archived_from_disk_and_keeps_a_verified_hash(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            incoming = root / "download.tmp"
            size = 32 * 1024 * 1024 + 1
            with incoming.open("wb") as handle:
                handle.write(b"%PDF-1.7\n")
                handle.truncate(size)
            path = store.save_asset_file(
                url="https://example.ustc.edu.cn/large.pdf",
                source_url="https://example.ustc.edu.cn/article.htm",
                body_path=incoming,
                mime_type="application/pdf",
                refresh_publications=True,
            )
            row = (
                store_core(store)
                .execute(
                    "SELECT sha256,size,status,local_path FROM assets WHERE url=?",
                    ("https://example.ustc.edu.cn/large.pdf",),
                )
                .fetchone()
            )
            stored_exists = bool(path and path.is_file())
            archived_size = path.stat().st_size if path else 0
            digest = hashlib.sha256()
            if path:
                with path.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
            archived_digest = digest.hexdigest()
            store.close()

        self.assertFalse(incoming.exists())
        self.assertIsNotNone(path)
        self.assertTrue(stored_exists)
        self.assertEqual(row["size"], size)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(archived_size, size)
        self.assertEqual(row["sha256"], archived_digest)

    def test_spilled_generic_pptx_is_normalized_from_its_file_package(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            package = BytesIO()
            with ZipFile(package, "w") as archive:
                archive.writestr("[Content_Types].xml", "<Types/>")
                archive.writestr("ppt/presentation.xml", "<Presentation/>")
            incoming = root / "download.tmp"
            incoming.write_bytes(package.getvalue())

            archived = store.save_asset_file(
                url="https://example.ustc.edu.cn/slides.pptx",
                source_url="https://example.ustc.edu.cn/article.htm",
                body_path=incoming,
                mime_type="application/octet-stream",
            )
            row = (
                store_core(store)
                .execute(
                    "SELECT mime_type,local_path FROM assets WHERE url=?",
                    ("https://example.ustc.edu.cn/slides.pptx",),
                )
                .fetchone()
            )
            self.assertEqual(
                row["mime_type"],
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            )
            self.assertTrue(archived and archived.is_file())
            self.assertEqual(archived.suffix, ".pptx")
            store.close()

    def test_empty_asset_body_is_an_error(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            url = "https://example.ustc.edu.cn/empty.docx"

            path = store.save_asset(
                url=url,
                source_url="https://example.ustc.edu.cn/article.htm",
                body=b"",
                mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            row = (
                store_core(store)
                .execute("SELECT status,error,size,local_path FROM assets WHERE url=?", (url,))
                .fetchone()
            )
            store.close()

        self.assertIsNone(path)
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"], "empty response body")
        self.assertEqual(row["size"], 0)
        self.assertFalse(row["local_path"])


class AsyncAssetStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_file_hashing_runs_off_the_event_loop(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            incoming = root / "download.tmp"
            with incoming.open("wb") as handle:
                handle.write(b"%PDF-1.7\n")
                handle.truncate(32 * 1024 * 1024 + 1)

            def delayed(*args):
                time.sleep(0.05)
                return _prepare_asset_file(*args)

            with patch("ustc_crawler.store._prepare_asset_file", side_effect=delayed):
                task = asyncio.create_task(
                    store.save_asset_file_async(
                        url="https://example.ustc.edu.cn/async.pdf",
                        source_url="https://example.ustc.edu.cn/article.htm",
                        body_path=incoming,
                        mime_type="application/pdf",
                    )
                )
                await asyncio.sleep(0.005)
                self.assertFalse(task.done())
                archived = await task
            self.assertTrue(archived and archived.is_file())
            self.assertFalse(incoming.exists())
            store.close()

    async def test_cancellation_waits_for_archive_and_persists_its_result(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            incoming = root / "download.tmp"
            incoming.write_bytes(b"%PDF-1.7\nfile contents")

            def delayed(*args):
                time.sleep(0.05)
                return _prepare_asset_file(*args)

            with patch("ustc_crawler.store._prepare_asset_file", side_effect=delayed):
                task = asyncio.create_task(
                    store.save_asset_file_async(
                        url="https://example.ustc.edu.cn/cancelled.pdf",
                        source_url="https://example.ustc.edu.cn/article.htm",
                        body_path=incoming,
                        mime_type="application/pdf",
                    )
                )
                await asyncio.sleep(0.005)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            row = (
                store_core(store)
                .execute(
                    "SELECT status,local_path FROM assets WHERE url=?",
                    ("https://example.ustc.edu.cn/cancelled.pdf",),
                )
                .fetchone()
            )
            self.assertEqual(row["status"], "ok")
            self.assertTrue(Path(row["local_path"]).is_file())
            self.assertFalse(incoming.exists())
            store.close()

    async def test_database_failure_keeps_file_available_for_shared_reuse(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            incoming = root / "download.tmp"
            body = b"%PDF-1.7\nfile contents"
            incoming.write_bytes(body)
            with patch.object(store._core, "execute", side_effect=RuntimeError("database failure")):
                with self.assertRaisesRegex(RuntimeError, "database failure"):
                    await store.save_asset_file_async(
                        url="https://example.ustc.edu.cn/failure.pdf",
                        source_url="https://example.ustc.edu.cn/article.htm",
                        body_path=incoming,
                        mime_type="application/pdf",
                    )
            self.assertFalse(incoming.exists())
            [archived] = [path for path in (root / "data" / "assets").rglob("*") if path.is_file()]
            retry = root / "retry.tmp"
            retry.write_bytes(body)
            reused = store.save_asset_file(
                url="https://example.ustc.edu.cn/retry.pdf",
                source_url="https://example.ustc.edu.cn/another-article.htm",
                body_path=retry,
                mime_type="application/pdf",
            )
            self.assertEqual(reused, archived)
            self.assertTrue(reused and reused.is_file())
            store.close()

    def test_asset_source_can_already_be_its_content_addressed_path(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            body = b"%PDF-1.7\ncontent-addressed source"
            digest = hashlib.sha256(body).hexdigest()
            target = root / "data" / "assets" / digest[:2] / f"{digest}.pdf"
            target.parent.mkdir(parents=True)
            target.write_bytes(body)

            saved = store.save_asset_file(
                url="https://example.ustc.edu.cn/already-archived.pdf",
                source_url="https://example.ustc.edu.cn/article.htm",
                body_path=target,
                mime_type="application/pdf",
            )
            self.assertEqual(saved, target)
            self.assertTrue(target.is_file())
            row = (
                store_core(store)
                .execute(
                    "SELECT status,local_path FROM assets WHERE url=?",
                    ("https://example.ustc.edu.cn/already-archived.pdf",),
                )
                .fetchone()
            )
            self.assertEqual(row["status"], "ok")
            self.assertEqual(row["local_path"], str(target))
            store.close()

    def test_shared_media_is_selected_from_article_media_link(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            store.add_source(
                SourceConfig(
                    id="news",
                    name="新闻网",
                    organization_level="university",
                    seed_urls=["https://news.example.test/"],
                    allowed_hosts=["news.example.test"],
                )
            )
            article_url = "https://news.example.test/article/1"
            store.save_article(
                ArticleDocument(
                    url=article_url,
                    source_id="news",
                    title="标题",
                    author="",
                    published_at="2026-08-20",
                    updated_at="",
                    category="",
                    summary="",
                    body_html="<p>正文</p>",
                    body_text="正文",
                    body_markdown="正文",
                    extraction_method="test",
                    source_page_url=article_url,
                )
            )
            image = ImageRef(
                url="https://news.example.test/upload/shared.png",
                article_url=article_url,
            )
            path = store.save_media(
                image,
                b"shared image",
                "image/png",
                article_url,
                article_url,
            )
            assert path is not None
            # A reusable media object has no single owning article.  Its
            # article_media row remains the authoritative article link.
            with store.database.session_factory.begin() as session:
                session.get(Media, image.url).article_url = None

            self.assertEqual(
                store.media_paths_for_article(article_url),
                {image.url: (str(path), "image/png")},
            )
            store.close()


if __name__ == "__main__":
    unittest.main()
