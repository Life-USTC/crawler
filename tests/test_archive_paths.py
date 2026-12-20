import hashlib
import json
import sqlite3
from contextlib import chdir, closing
from pathlib import Path

import pytest
from sqlalchemy import select

from ustc_crawler.db.models import Asset, SyncOutbox
from ustc_crawler.extract import extract_page
from ustc_crawler.models import ImageRef
from ustc_crawler.store import Store
from ustc_crawler.sync.backfill import sync_backfill
from ustc_crawler.sync.client import ImmutableObjectChangedError, IngestionSyncClient
from ustc_crawler.sync.image_archive import local_images
from ustc_crawler.sync.outbox import IngestionOutbox, spool_article_objects
from ustc_crawler.sync.r2_images import cached
from ustc_crawler.web import DashboardStore

URL = "https://news.example.test/info/1001/12345.htm"
DOCUMENT = "https://news.example.test/guide.pdf"
IMAGE = "https://news.example.test/cover.png"
HTML = f"""<html><body><article>
  <h1>校园开放日报名通知</h1>
  <p>请同学们查阅附件中的报名指南，按时参加本次活动并在结束后提交反馈。</p>
  <p>活动地点和具体时间请查阅附件，参加活动请携带学生证。</p>
  <a href="{DOCUMENT}">报名指南</a><img src="{IMAGE}" alt="海报" />
</article></body></html>"""
PDF = b"%PDF-example"
PNG = b"\x89PNG\r\n\x1a\nexample"


@pytest.fixture(params=["relative", "absolute"])
def moved_archive(tmp_path, make_source_config, request):
    original = tmp_path / "old" / "data"
    moved = tmp_path / "renamed"
    with chdir(tmp_path):
        root = original.relative_to(tmp_path) if request.param == "relative" else original
        with closing(Store(root / "crawler.sqlite", root)) as store:
            store.add_source(make_source_config())
            page = extract_page(URL, HTML, "text/html", "news")
            assert page.article
            store.save_page(page, "news", 1)
            asset = store.save_asset(
                url=DOCUMENT, source_url=URL, body=PDF, mime_type="application/pdf"
            )
            store.save_article_and_enqueue_for_sync(page.article)
            store.save_media(ImageRef(url=IMAGE), PNG, "image/png", URL, URL)
            relative_asset = asset.relative_to(root)
        original.rename(moved)
        # The former location must never supply bytes to an unrelated archive.
        asset.parent.mkdir(parents=True)
        asset.write_bytes(b"old root")
        with closing(Store(moved / "crawler.sqlite", moved)) as store:
            yield store, moved / relative_asset


@pytest.mark.parametrize(
    ("suffix", "part", "declared", "expected"),
    [
        ("docx", b"word/", "text/plain", "wordprocessingml.document"),
        ("xlsx", b"xl/", "text/plain; charset=utf-8", "spreadsheetml.sheet"),
        ("pptx", b"ppt/", "application/octet-stream", "presentationml.presentation"),
    ],
)
def test_office_document_label_survives_archive_move(
    tmp_path, make_source_config, suffix, part, declared, expected
):
    original = tmp_path / "first"
    moved = tmp_path / "renamed"
    url = f"https://news.example.test/notice.{suffix}?download=1"
    body = b"PK\x03\x04[Content_Types].xml" + part + b"document.xml"
    article = extract_page(URL, HTML.replace(DOCUMENT, url), source_id="news").article
    with closing(Store(original / "crawler.sqlite", original)) as store:
        store.add_source(make_source_config())
        path = store.save_asset(url=url, source_url=URL, body=body, mime_type=declared)
        store.save_article_and_enqueue_for_sync(article, document_urls={url})
    original.rename(moved)
    with closing(Store(moved / "crawler.sqlite", moved)) as store:
        assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 0}
        with store.database.session_factory() as session:
            row = session.scalars(select(SyncOutbox)).one()
        obj = next(o for o in json.loads(row.payload_json)["objects"] if o["kind"] == "asset")
        assert obj["contentType"] == "application/vnd.openxmlformats-officedocument." + expected
        assert obj["filename"] == f"{hashlib.sha256(body).hexdigest()}.{suffix}"
        assert obj["sourceUrl"] == url
        assert (moved / path.relative_to(original)).read_bytes() == body


def test_video_labeled_as_pdf_needs_a_recognizable_mp4_header(tmp_path):
    article = extract_page(URL, HTML, source_id="news").article
    path = tmp_path / "report.pdf"

    def document(body, url=DOCUMENT, mime="application/pdf"):
        path.write_bytes(body)
        objects = spool_article_objects(article, tmp_path, asset_paths={url: (path, mime)})
        return next(o for o in objects if o.kind == "asset")

    movie = document(b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41")
    assert (movie.filename, movie.content_type) == ("report.mp4", "video/mp4")
    assert movie.source_url == DOCUMENT
    for body in (PDF, b"\x00\x00\x00\x20ftypheic", b"%PDF-ftypisom avc1", b"\0\0\0 ftypisom"):
        obj = document(body)
        assert (obj.filename, obj.content_type) == ("report.pdf", "application/pdf")
    unknown = document(b"PK\x03\x04[Content_Types].xmlxl/", DOCUMENT + ".docx", "text/plain")
    assert (unknown.filename, unknown.content_type) == ("report.pdf", "text/plain")


def test_backfill_and_replay_after_move_preserve_immutable_manifests(moved_archive):
    store, asset = moved_archive
    expected = {DOCUMENT: (str(asset), "application/pdf")}
    assert store.asset_paths_for_article(URL) == expected
    assert store.sync_article_snapshot_page()[0].asset_paths == expected
    with store.database.session_factory() as session:
        saved = session.scalars(select(SyncOutbox)).one()
    assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 0}
    with store.database.session_factory() as session:
        replay = session.scalars(select(SyncOutbox)).one()
        assert replay.payload_json == saved.payload_json
        assert replay.object_manifest_json == saved.object_manifest_json
    outbox = IngestionOutbox(store.database)
    outbox.build_batch(
        run_id="run", batch_id="batch", producer_version="test", observed_at="2026-12-01"
    )
    with closing(
        IngestionSyncClient(store.database, store.data_dir, "https://example.test", "test")
    ) as client:
        entries = outbox.batch_object_entries("batch")
        for entry in entries:
            body = client._object_bytes(entry, batch_id="batch")
            assert hashlib.sha256(body).hexdigest() == entry.manifest.sha256
        document = next(entry for entry in entries if entry.manifest.kind == "asset")
        asset.write_bytes(b"changed")
        with pytest.raises(ImmutableObjectChangedError):
            client._object_bytes(document, batch_id="batch")
    assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 1}


def test_reindex_and_image_archive_use_selected_directory(moved_archive):
    store, _ = moved_archive
    assert store.reindex_extractions(page_urls={URL})["scanned"] == 1
    assert Path(store.media_paths_for_article(URL)[IMAGE][0]).read_bytes() == PNG
    assert Path(store.media_snapshot(IMAGE)["local_path"]).read_bytes() == PNG
    with closing(sqlite3.connect(store.db_path)) as db:
        assert cached(db, store.data_dir, IMAGE) == PNG
    images = local_images(store.db_path, store.data_dir, "news")
    assert images[hashlib.sha256(IMAGE.encode()).hexdigest()].verified_body() == PNG
    with closing(DashboardStore(store.db_path, store.data_dir)) as dashboard:
        assert DOCUMENT in dashboard.article_attachments({"url": URL})


def test_missing_attachment_cannot_fall_back_to_other_archive(moved_archive):
    store, asset = moved_archive
    asset.unlink()
    assert store.asset_paths_for_article(URL) == {}
    assert store.sync_article_snapshot_page()[0].asset_paths == {}
    asset.symlink_to(store.db_path)
    assert store.asset_paths_for_article(URL) == {}
    assert store.sync_article_snapshot_page()[0].asset_paths == {}
    asset.unlink()
    other = asset.with_name("unrelated.pdf")
    other.write_bytes(b"unrelated")
    asset.symlink_to(other)
    assert store.asset_paths_for_article(URL) == {}


def test_reindex_does_not_apply_altered_page_bytes(moved_archive):
    store, _ = moved_archive
    raw = next((store.data_dir / "pages").glob("*.html"))
    raw.write_text("<html><body>missing article</body></html>", encoding="utf-8")
    store.reindex_extractions(page_urls={URL})
    assert store.sync_article_snapshot_page()[0].article.title == "校园开放日报名通知"


def test_moving_an_archive_does_not_bypass_publication_checks(moved_archive):
    store, _ = moved_archive
    with store.database.session_factory.begin() as session:
        saved = session.scalars(select(SyncOutbox)).one()
        objects = json.loads(saved.object_manifest_json)
        objects[-1]["size"] += 1
        saved.object_manifest_json = json.dumps(objects)
    assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 1}

    with store.database.session_factory.begin() as session:
        session.get(Asset, DOCUMENT).access_mode = "login_required"
    assert store.asset_paths_for_article(URL) == {}
    assert store.sync_article_snapshot_page()[0].asset_paths == {}
