import hashlib
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from ustc_crawler.sync import r2_images as images

URL = "https://news.example.org/Article/Image.png?x=1"
DIGEST = hashlib.sha256(URL.encode()).hexdigest()
PNG = b"\x89PNG\r\n\x1a\nexample"


def test_revisit_pending_and_skip_unregistered_images():
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        item = json.dumps({"publicationType": "news", "imageSources": {DIGEST: URL, "a" * 64: URL}})
        db.execute("INSERT INTO sync_outbox VALUES ('2026-12-19',?,'{}','pending')", (item,))
        images.enqueue(db, db)
        assert not db.execute("SELECT 1 FROM r2_sources").fetchall()
        db.execute("UPDATE sync_outbox SET status='acked'")
        images.enqueue(db, db)
        images.enqueue(db, db)
        assert db.execute("SELECT hash,url FROM r2_sources").fetchall() == [(DIGEST, URL)]


def test_create_only_preserves_a_racing_writer():
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()
    bucket.s3.put_object.side_effect = ClientError(
        {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}},
        "PutObject",
    )
    bucket.s3.head_object.return_value = {"ContentLength": 42, "ContentType": "image/png"}
    assert bucket.put(DIGEST, PNG, "image/png") == "already_archived"
    sent = bucket.s3.put_object.call_args.kwargs
    assert sent["IfNoneMatch"] == "*"
    assert sent["Key"] == "publications/images/url-sha256/" + DIGEST


def test_retry_upload_keeps_bytes_and_skips_origin(tmp_path, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        (tmp_path / "r2-spool").mkdir()
        download = Mock(return_value=PNG)
        monkeypatch.setattr(images, "download", download)
        bucket = Mock()
        bucket.exists.return_value = False
        bucket.put.side_effect = [
            EndpointConnectionError(endpoint_url="https://example.org"),
            "archived",
        ]
        job = (DIGEST, URL, "news.example.org", 0)
        with pytest.raises(RuntimeError, match="R2 put failed"):
            images.archive_one(bucket, db, db, tmp_path, job)
        assert (tmp_path / "r2-spool" / DIGEST).read_bytes() == PNG
        assert images.archive_one(bucket, db, db, tmp_path, job) == "archived"
        download.assert_called_once()
        assert not (tmp_path / "r2-spool" / DIGEST).exists()
        assert db.execute("SELECT status FROM result").fetchone() == ("archived",)


def test_html_is_not_an_image():
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.raster_type(b"<html>Access denied</html>")


def test_direct_writer_uses_verified_local_image_and_skips_completed_work(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    (root / "article.png").write_bytes(PNG)
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        crawler.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        crawler.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        crawler.execute(
            "INSERT INTO media VALUES (?, 'data/article.png', ?, ?, 'ok')",
            (URL, len(PNG), hashlib.sha256(PNG).hexdigest()),
        )
        for kind, url, blocked in [
            ("notice", URL, []),
            ("news", URL + "2", ["example.org"]),
            ("other", URL + "3", []),
        ]:
            payload = {
                "publicationType": kind,
                "imageSources": {hashlib.sha256(url.encode()).hexdigest(): url},
            }
            crawler.execute(
                "INSERT INTO sync_outbox VALUES ('2026-12-19', ?, ?, 'acked')",
                (json.dumps(payload), json.dumps({"blockedHosts": blocked})),
            )

    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", Mock(side_effect=AssertionError("unexpected fetch")))
    assert images.process(root, None, 10, 30) == {"archived": 1}
    assert not images.process(root, None, 10, 30)
    bucket.exists.assert_called_once_with(DIGEST)
    bucket.put.assert_called_once_with(DIGEST, PNG, "image/png")


def test_cooldown_survives_restart_and_blocks_other_work_for_that_host(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / "crawler.sqlite")) as crawler, crawler:
        crawler.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        crawler.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        sources = {hashlib.sha256(url.encode()).hexdigest(): url for url in [URL, URL + "2"]}
        payload = json.dumps({"publicationType": "news", "imageSources": sources})
        crawler.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-19', ?, '{}', 'acked')", (payload,)
        )

    bucket = Mock()
    bucket.exists.return_value = False
    deadline = images.time.time() + 3600
    download = Mock(side_effect=images.OriginError("origin_http_429", deadline))
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)
    assert images.process(tmp_path, None, 10, 30) == {"origin_http_429": 1}
    assert not images.process(tmp_path, None, 10, 30)
    download.assert_called_once()
    bucket.put.assert_not_called()
    with closing(sqlite3.connect(tmp_path / "image-archive.sqlite")) as db:
        assert db.execute("SELECT retry_at FROM result").fetchone() == (deadline,)
        assert db.execute("SELECT host,retry_at FROM origin_cooldown").fetchone() == (
            "news.example.org",
            deadline,
        )
