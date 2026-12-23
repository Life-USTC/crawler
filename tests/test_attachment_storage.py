import hashlib
import json

from ustc_crawler.cli import main
from ustc_crawler.db.models import Article, ArticleAsset, Asset
from ustc_crawler.sync.models import MAX_INLINE_OBJECT_SIZE


def test_report_counts_only_verified_linked_originals(make_store, capsys):
    store = make_store()
    root = "https://news.example.test/"
    folder = store.data_dir / "assets"
    size = MAX_INLINE_OBJECT_SIZE + 1
    original = folder / "large.pdf"
    with original.open("wb") as file:
        file.write(b"%PDF-1.7\n")
        file.truncate(size)
    with original.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()

    tracked, legacy, empty = (root + name for name in ("tracked.htm", "legacy.htm", "empty.htm"))
    legacy_source = root + "canonical.htm"
    http_twin = "http://news.ustc.edu.cn/document.pdf"
    https_twin = "https://news.ustc.edu.cn/document.pdf"
    stamp = "2026-12-23T00:00:00+00:00"

    def asset(url, **changes):
        values = {
            "url": url,
            "source_url": tracked,
            "local_path": str(original),
            "mime_type": "application/pdf",
            "size": size,
            "sha256": digest,
            "status": "ok",
            "access_mode": "public",
        }
        values.update(changes)
        return Asset(**values)

    with store.database.session_factory.begin() as session:
        session.add_all(
            Article(
                url=url,
                source_id="news",
                first_seen=stamp,
                last_seen=stamp,
                document_link_count=count,
                source_page_url=source_page,
            )
            for url, count, source_page in (
                (tracked, 8, None),
                (legacy, None, legacy_source),
                (empty, 0, None),
            )
        )
        session.flush()
        session.add_all(
            [
                asset(root + "original.pdf"),
                asset(http_twin, mime_type="application/octet-stream"),
                asset(root + "legacy.pdf", source_url=legacy_source),
                asset(root + "stale.pdf", source_url=empty),
                asset(root + "missing.pdf", local_path=str(folder / "missing.pdf")),
                asset(root + "changed.pdf", sha256="1" * 64),
                asset(root + "wrong-size.pdf", size=size + 2),
                asset(root + "at-limit.pdf", size=MAX_INLINE_OBJECT_SIZE),
                asset(root + "movie.mp4", mime_type="video/mp4"),
                asset(root + "private.pdf", access_mode="private"),
                asset(root + "unlinked.pdf"),
            ]
        )
        session.add_all(
            ArticleAsset(article_url=tracked, asset_url=url)
            for url in (
                https_twin,
                *(
                    root + name
                    for name in (
                        "original.pdf",
                        "missing.pdf",
                        "changed.pdf",
                        "wrong-size.pdf",
                        "at-limit.pdf",
                        "movie.mp4",
                        "private.pdf",
                    )
                ),
            )
        )

    db_before = store.db_path.read_bytes()
    files_before = list(store.data_dir.rglob("*"))
    assert (
        main(
            [
                "report-attachment-storage",
                "--db",
                str(store.db_path),
                "--data-dir",
                str(store.data_dir),
                "--limit",
                "1",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["read_only"] is True
    assert report["larger_than_bytes"] == MAX_INLINE_OBJECT_SIZE
    assert report["unique_originals"] == 1
    assert report["unique_original_bytes"] == size
    assert report["upload_parts_if_all_missing"] == 3
    assert report["article_attachment_references"] == 3
    assert report["by_content_type"] == {"application/pdf": {"objects": 1, "bytes": size}}
    assert report["skipped_references"] == {
        "digest_mismatch": 1,
        "missing_or_unusable_original": 1,
        "media": 1,
        "size_mismatch": 1,
    }
    assert len(report["skipped_examples"]) == 1
    assert report["largest_originals"] == [
        {
            "article_url": legacy,
            "attachment_url": root + "legacy.pdf",
            "content_type": "application/pdf",
            "bytes": size,
            "sha256": digest,
            "references": 3,
            "upload_parts": 3,
        }
    ]
    assert store.db_path.read_bytes() == db_before
    assert list(store.data_dir.rglob("*")) == files_before
