import hashlib
import json
import sqlite3
from contextlib import chdir, closing
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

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


def _package(*members):
    stream = BytesIO()
    with ZipFile(stream, "w") as package:
        # Office packages do not require the content type map to come first.
        package.writestr("media/padding", b"x" * 8192)
        for name in members:
            package.writestr(name, b"<xml/>")
    return stream.getvalue()


@pytest.mark.parametrize(
    ("suffix", "part", "declared", "expected"),
    [
        ("docx", "word/document.xml", "application/msword", "wordprocessingml.document"),
        ("xlsx", "xl/workbook.xml", "application/vnd.ms-excel", "spreadsheetml.sheet"),
        (
            "pptx",
            "ppt/presentation.xml",
            "application/vnd.ms-powerpoint",
            "presentationml.presentation",
        ),
        ("docx", "word/document.xml", "application/octet-stream", "wordprocessingml.document"),
    ],
)
def test_download_uses_office_directory_before_writing_the_archive(
    tmp_path, make_source_config, suffix, part, declared, expected
):
    root = tmp_path / "original"
    moved = tmp_path / "moved"
    url = f"https://news.example.test/file.{suffix.upper()}%20?download=1"
    article = extract_page(URL, HTML.replace(DOCUMENT, url), source_id="news").article
    body = _package(part, "[Content_Types].xml")
    with closing(Store(root / "crawler.sqlite", root)) as store:
        store.add_source(make_source_config())
        path = store.save_asset(
            url=url, source_url=URL, body=body, mime_type=declared + "; charset=utf-8"
        )
        assert path.suffix == "." + suffix
        store.save_article_and_enqueue_for_sync(article, document_urls={url})
    root.rename(moved)
    with closing(Store(moved / "crawler.sqlite", moved)) as store:
        assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 0}
        with store.database.session_factory() as session:
            row = session.scalars(select(SyncOutbox)).one()
        obj = next(o for o in json.loads(row.payload_json)["objects"] if o["kind"] == "asset")
        assert obj["sourceUrl"] == url and obj["filename"] == path.name
        assert obj["contentType"] == "application/vnd.openxmlformats-officedocument." + expected
        assert obj["sha256"] == hashlib.sha256(body).hexdigest()
        assert (moved / path.relative_to(root)).read_bytes() == body


@pytest.mark.parametrize(
    "body",
    [
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
        b"PK\x03\x04[Content_Types].xmlword/document.xml",
        _package("word/document.xml"),
        _package("[Content_Types].xml", "word/settings.xml"),
        _package("[Content_Types].xml", "xl/workbook.xml"),
        _package("[Content_Types].xml", "word/document.xml", "xl/workbook.xml"),
        _package("[Content_Types].xml", "word/document.xml")[:200],
    ],
    ids=["binary", "fake-prefix", "no-map", "no-main", "wrong-main", "mixed", "truncated"],
)
def test_unconfirmed_office_download_keeps_its_label(make_store, body):
    store = make_store()
    url = "https://news.example.test/guide.docx"
    path = store.save_asset(url=url, source_url=URL, body=body, mime_type="application/msword")
    assert path.suffix == ".doc"
    assert store.asset_paths_for_article(URL)[url] == (str(path), "application/msword")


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
        with cached(db, store.data_dir, IMAGE) as stream:
            assert stream.read() == PNG
    images = local_images(store.db_path, store.data_dir, "news")
    with images[hashlib.sha256(IMAGE.encode()).hexdigest()].open_verified() as stream:
        assert stream.read() == PNG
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


@pytest.mark.parametrize("tracked", [False, True])
def test_missing_public_bytes_never_queue_incomplete_repairs(make_store, tracked):
    store = make_store()
    page = extract_page(URL, HTML, "text/html", "news")
    asset = store.save_asset(url=DOCUMENT, source_url=URL, body=PDF, mime_type="application/pdf")
    links = {DOCUMENT} if tracked else None
    store.save_article_and_enqueue_for_sync(page.article, document_urls=links)
    outbox = IngestionOutbox(store.database)
    batch = outbox.build_batch(
        run_id="run", batch_id="original", producer_version="test", observed_at="2026-12-01"
    )
    outbox.mark_batch("original", status="acked")
    other = extract_page(URL + "?other=1", HTML.replace(DOCUMENT, "other.pdf"), "text/html", "news")
    store.save_article(other.article)
    snapshot = store.sync_article_snapshot_page(limit=1)[0]
    asset.unlink()
    with pytest.raises(FileNotFoundError):
        spool_article_objects(page.article, store.data_dir, asset_paths=snapshot.assets_for_sync())
    assert store.asset_paths_for_article(URL) == {}
    assert sync_backfill(store) == {"scanned": 2, "enqueued": 1, "errors": 1}
    assert store.rebuild_markdown()["errors"] == 1
    with pytest.raises(FileNotFoundError):
        store.enqueue_article_for_sync(page.article)
    with pytest.raises(FileNotFoundError):
        store.save_article_and_enqueue_for_sync(page.article)
    assert (
        outbox.build_batch(
            run_id="run", batch_id="original", producer_version="test", observed_at="2026-12-01"
        )
        == batch
    )
    with store.database.session_factory() as session:
        assert len(session.scalars(select(SyncOutbox)).all()) == 2
    asset.write_bytes(PDF)
    assert sync_backfill(store) == {"scanned": 2, "enqueued": 0, "errors": 0}


def test_reindex_tracks_shared_downloads_and_replaces_removed_links(make_store):
    store = make_store()
    old = "https://news.example.test/obsolete.pdf"
    original = extract_page(URL, HTML.replace(DOCUMENT, old), "text/html", "news")
    store.save_asset(url=old, source_url=URL, body=b"%PDF-old", mime_type="application/pdf")
    store.save_article_and_enqueue_for_sync(original.article, document_urls={old})
    path = store.save_asset(
        url=DOCUMENT, source_url=URL + "?first", body=PDF, mime_type="application/pdf"
    )
    page = extract_page(URL, HTML, "text/html", "news")
    store.save_page(page, "news", 1)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        store.reindex_extractions(page_urls={URL})
    assert set(store.asset_paths_for_article(URL)) == {old}
    path.write_bytes(PDF)
    assert store.reindex_extractions(page_urls={URL})["enqueued"] == 1
    assert set(store.asset_paths_for_article(URL)) == {DOCUMENT}
    assert not store.linked_document(old) and store.linked_document(DOCUMENT)
    assert not store.pending_article_assets()
    assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 0}
    assert store.reindex_extractions(page_urls={URL})["enqueued"] == 0
    page = extract_page(URL, HTML.replace(DOCUMENT, "about.htm"), "text/html", "news")
    store.save_page(page, "news", 1)
    assert store.reindex_extractions(page_urls={URL})["enqueued"] == 1
    assert not store.linked_document(DOCUMENT)
    assert not store.asset_paths_for_article(URL)
    assert not store.sync_article_snapshot_page()[0].asset_paths
    with store.database.session_factory() as session:
        assert len(session.scalars(select(SyncOutbox)).all()) == 3


def test_reindex_preserves_encoded_spaces_in_download_urls(make_store):
    store = make_store()
    url = "https://news.example.test/slides.PPTX%20%20?download=1"
    page = extract_page(URL, HTML.replace(DOCUMENT, url), "text/html", "news")
    store.save_page(page, "news", 1)
    body = b"PK\x03\x04[Content_Types].xmlppt/presentation.xml"
    store.save_asset(url=url, source_url=URL, body=body, mime_type="application/octet-stream")
    assert store.reindex_extractions(page_urls={URL})["enqueued"] == 1
    assert set(store.asset_paths_for_article(URL)) == {url}
    with store.database.session_factory() as session:
        row = session.scalars(select(SyncOutbox)).one()
    item = next(o for o in json.loads(row.payload_json)["objects"] if o["kind"] == "asset")
    assert item["sourceUrl"] == url
    assert item["filename"] == f"{hashlib.sha256(body).hexdigest()}.pptx"
    assert item["contentType"].endswith("presentationml.presentation")
    assert sync_backfill(store) == {"scanned": 1, "enqueued": 0, "errors": 0}


@pytest.mark.parametrize("repair", ["reindex_extractions", "rebuild_markdown"])
def test_offline_repairs_count_only_new_article_events(make_store, repair):
    store = make_store()
    page = extract_page(URL, HTML, "text/html", "news")
    store.save_page(page, "news", 1)
    store.save_article(page.article)
    store.save_asset(url=DOCUMENT, source_url=URL, body=PDF, mime_type="application/pdf")
    run = getattr(store, repair)
    assert run()["enqueued"] == 1
    assert run()["enqueued"] == 0
    outbox = IngestionOutbox(store.database)
    batch = outbox.build_batch(
        run_id="run", batch_id="original", producer_version="test", observed_at="2026-12-20"
    )
    assert len(batch.items) == 1
    outbox.mark_batch("original", status="acked")
    result = run()
    assert result["scanned"] == 1 and result["enqueued"] == 0
    assert not result.get("errors")
    with store.database.session_factory() as session:
        assert session.scalars(select(SyncOutbox)).one().status == "acked"


def test_reindex_keeps_discovery_only_articles_local(make_store, make_source_config):
    store = make_store(make_source_config(discovery_only=True))
    page = extract_page(URL, HTML, "text/html", "news")
    store.save_page(page, "news", 1)
    store.save_asset(url=DOCUMENT, source_url=URL, body=PDF, mime_type="application/pdf")
    result = store.reindex_extractions(page_urls={URL})
    assert result["articles"] == 1 and result["enqueued"] == 0
    assert store.article_exists(URL)
    assert store.rebuild_markdown()["enqueued"] == 0
    with store.database.session_factory() as session:
        assert not session.scalars(select(SyncOutbox)).all()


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
