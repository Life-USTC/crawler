import base64
import gzip
import hashlib
import json
import sqlite3
from contextlib import closing, nullcontext
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.session import Session

from ustc_crawler.sync import image_archive
from ustc_crawler.sync import r2_images as images

URL = "https://news.example.org/Article/Image.png?x=1"
DIGEST = hashlib.sha256(URL.encode()).hexdigest()
PNG = b"\x89PNG\r\n\x1a\nexample"


def _mock_download_http(monkeypatch, handler):
    monkeypatch.setattr(
        images.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(None,) * 4 + (("1.1.1.1", 443),)],
    )
    sleeps = []
    monkeypatch.setattr(images.time, "sleep", lambda delay: sleeps.append(delay))
    client = httpx.Client
    monkeypatch.setattr(
        images.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs),
    )
    return sleeps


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


@pytest.mark.parametrize("blocked", ["org", "EXAMPLE.ORG.", "NEWS.example.org"])
def test_source_block_rules_include_single_label_suffixes(blocked):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        notice = {"publicationType": "notice", "imageSources": {DIGEST: URL}}
        db.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-19',?,?,'acked')",
            (json.dumps(notice), json.dumps({"blockedHosts": [blocked]})),
        )
        images.enqueue(db, db)
        assert not db.execute("SELECT 1 FROM r2_sources").fetchone()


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
        download = Mock(return_value=[PNG])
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


def test_single_bounded_gzip_image_before_upload(tmp_path):
    path = tmp_path / "origin"
    bucket = Mock()
    image = PNG + bytes(2000)
    compressed = gzip.compress(image)
    path.write_bytes(compressed)
    images.put_spool(bucket, path, DIGEST)
    bucket.put.assert_called_once_with(DIGEST, image, "image/png")
    bucket.reset_mock()
    for body in (compressed[:-1], compressed + compressed, gzip.compress(b"<html>")):
        path.write_bytes(body)
        with pytest.raises(images.OriginError, match="invalid_image"):
            images.put_spool(bucket, path, DIGEST)
    path.write_bytes(compressed)
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.put_spool(bucket, path, DIGEST, max_bytes=1000)
    bucket.put.assert_not_called()


def test_html_is_not_an_image():
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.raster_type(b"<html>Access denied</html>")


# Minimal marker sequences exercise framing, without claiming to decode pixels.
JPEG_FRAME = bytes.fromhex("ff c0 00 0b 08 00 01 00 01 01 01 11 00")
JPEG_SCAN = bytes.fromhex("ff da 00 08 01 01 00 00 3f 00")
JPEG_DATA = b"a\xff\x00b\xff\xd1c"
JPEG = b"\xff\xd8" + JPEG_FRAME + JPEG_SCAN + JPEG_DATA + b"\xff\xd9"


def test_jpeg_requires_the_main_end_marker_after_the_last_scan():
    # An APP thumbnail has its own EOI and can conceal a truncated main photo.
    app = b"\xff\xe1" + (len(JPEG) + 2).to_bytes(2) + JPEG
    progressive = JPEG_FRAME.replace(b"\xff\xc0", b"\xff\xc2")
    photo = b"\xff\xd8" + app + progressive + (JPEG_SCAN + JPEG_DATA) * 2 + b"\xff\xff\xd9"
    assert images.raster_type(JPEG) == "image/jpeg"
    assert images.raster_type(photo + b"trailer") == "image/jpeg"
    for stop in range(len(photo)):
        with pytest.raises(images.OriginError, match="invalid_image"):
            images.raster_type(photo[:stop])


@pytest.mark.parametrize(
    "segments",
    [
        JPEG_FRAME,  # no scan
        JPEG_SCAN,  # no frame
        JPEG_FRAME.replace(b"\x01\x01\x11", b"\x03\x01\x11") + JPEG_SCAN,
        JPEG_FRAME + JPEG_SCAN.replace(b"\x08\x01", b"\x08\x03"),
        b"\xff\xe1\x00\x01" + JPEG_FRAME + JPEG_SCAN,
        b"\xff\xd0" + JPEG_FRAME + JPEG_SCAN,  # restart outside the scan
    ],
)
def test_jpeg_rejects_inconsistent_segments_even_with_an_end_marker(segments):
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.raster_type(b"\xff\xd8" + segments + b"\xff\xd9")


def test_direct_head_normalizes_raster_type_and_rejects_incomplete_metadata():
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()
    valid = {"ContentLength": images.MAX_BYTES, "ContentType": " Image/PNG ; version=1"}
    bucket.s3.head_object.return_value = valid
    assert bucket.exists(DIGEST)
    for metadata in (
        {"ContentLength": 234},
        {"ContentType": "image/jpeg"},
        {**valid, "ContentLength": 0},
        {**valid, "ContentLength": None},
        {**valid, "ContentType": None},
        {**valid, "ContentLength": images.MAX_BYTES + 1},
        {**valid, "ContentType": "text/html"},
    ):
        bucket.s3.head_object.return_value = metadata
        with pytest.raises(images.OriginError, match="existing_invalid"):
            bucket.exists(DIGEST)
    bucket.s3.put_object.assert_not_called()


@pytest.mark.parametrize("source", ["origin", "local", "spool"])
def test_direct_writer_never_uploads_a_partial_jpeg(tmp_path, monkeypatch, source):
    root = tmp_path / "data"
    spool = root / "r2-spool" / DIGEST
    spool.parent.mkdir(parents=True)
    partial = JPEG[:-2]
    bucket = Mock()
    bucket.exists.return_value = False
    download = Mock(return_value=[partial])
    monkeypatch.setattr(images, "download", download)
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        if source == "spool":
            spool.write_bytes(partial)
        if source == "local":
            (root / "photo.jpg").write_bytes(partial)
            db.execute(
                "INSERT INTO media VALUES (?, 'data/photo.jpg', ?, ?, 'ok')",
                (URL, len(partial), hashlib.sha256(partial).hexdigest()),
            )
        job = (DIGEST, URL, "news.example.org", 0)
        assert images.archive_one(bucket, db, db, root, job) == "invalid_image"
        assert db.execute("SELECT status FROM result").fetchone() == ("invalid_image",)
        bucket.put.assert_not_called()
        assert download.call_count == int(source == "origin")
        assert not spool.exists()
        if source == "local":
            assert (root / "photo.jpg").read_bytes() == partial
            db.execute("DELETE FROM media")
        download.return_value = [JPEG]
        bucket.put.return_value = "archived"
        assert images.archive_one(bucket, db, db, root, job) == "archived"
        bucket.put.assert_called_once_with(DIGEST, JPEG, "image/jpeg")
        assert not spool.exists()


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


def _seed_source(db, name, created, status=None, retry_at=0):
    url = f"https://{name}.example.org/image.png"
    digest = hashlib.sha256(url.encode()).hexdigest()
    db.execute(
        "INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,?)",
        (digest, url, f"{name}.example.org", created),
    )
    if status:
        db.execute(
            "INSERT INTO result VALUES (?,?,?,?,?)",
            (images.SERVER, digest, status, retry_at, f"{name}.example.org"),
        )
    return digest, url


def _create_process_fixtures(root):
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        crawler.execute("CREATE TABLE sync_outbox(created_at,payload_json,source_json,status)")
        crawler.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        images.initialize(db)
        db.execute("INSERT INTO r2_cursor VALUES (1,0)")


def test_process_fairly_interleaves_new_transient_and_due_historical_jobs(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        new = [_seed_source(db, f"new{i}", f"2026-12-0{5 - i}") for i in range(1, 5)]
        transient = [
            _seed_source(db, f"retry{i}", "2026-12-01", "retry", i)[0] for i in range(1, 3)
        ]
        historical = [
            _seed_source(db, "old-first", "2026-09-01", "invalid_image", 1)[0],
            _seed_source(db, "old-second", "2026-09-02", "not_published", 1)[0],
        ]

    seen = []
    sleep = Mock()
    monkeypatch.setattr(images, "ImageBucket", lambda _: object())
    monkeypatch.setattr(
        images, "archive_one", lambda _b, _d, _c, _r, job, **_: seen.append(job[0]) or "archived"
    )
    monkeypatch.setattr(images.time, "monotonic", lambda: 0)
    monkeypatch.setattr(images.time, "sleep", sleep)

    assert images.process(root, None, 8, 30) == {"archived": 8}
    assert seen == [
        new[0][0],
        transient[0],
        historical[0],
        new[1][0],
        new[2][0],
        transient[1],
        historical[1],
        new[3][0],
    ]
    assert sleep.call_count == 7
    assert all(call.args == (2,) for call in sleep.call_args_list)


@pytest.mark.parametrize(
    ("queue", "status"), [("new", None), ("transient", "retry"), ("historical", "invalid_image")]
)
def test_candidate_pages_preserve_ties_and_exclude_cooled_hosts(queue, status):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        groups = [
            sorted(_seed_source(db, f"item{day}-{i}", day, status, 1)[0] for i in range(74))
            for day in ("2026-11-01", "2026-11-02")
        ]
        _seed_source(db, "cooled", "2026-11-02", status, 1)
        db.execute(
            "INSERT INTO origin_cooldown VALUES (?,?,unixepoch()+3600)",
            (images.SERVER, "cooled.example.org"),
        )
        if status:
            _seed_source(db, "future", "2026-11-02", status, 11)
        jobs = images._candidates(db, queue, 10, images.time.monotonic() + 30, 64)
        order = groups[::-1] if queue == "new" else groups
        assert [job[0] for job in jobs] == order[0] + order[1]


def test_candidate_scan_stops_at_deadline_within_page(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        _seed_source(db, "older", "2026-11-01")
        newest, _ = _seed_source(db, "newer", "2026-11-02")
        monkeypatch.setattr(images.time, "monotonic", Mock(side_effect=[0, 1, 2]))
        assert [job[0] for job in images._candidates(db, "new", 10, 2, 64)] == [newest]


def test_fair_queue_borrows_empty_slots_without_losing_historical_work():
    new = [("new-1",), ("new-2",)]
    transient = [("retry-1",)]
    historical = [("old-1",), ("old-2",)]

    assert list(images._job_order(new, transient, historical, 5, lambda _: True)) == [
        ("new-1",),
        ("retry-1",),
        ("old-1",),
        ("new-2",),
        ("old-2",),
    ]
    assert list(images._job_order([], [], historical, 3, lambda _: True)) == historical


def test_small_limits_use_the_first_slots_of_the_weighted_cycle():
    new = [("new-1",), ("new-2",)]
    transient = [("retry-1",)]
    historical = [("old-1",)]
    ready = Mock(return_value=True)

    assert list(images._job_order(new, transient, historical, 1, ready)) == [("new-1",)]
    assert list(images._job_order(new, transient, historical, 2, ready)) == [
        ("new-1",),
        ("retry-1",),
    ]
    assert list(images._job_order(new, transient, historical, 3, ready)) == [
        ("new-1",),
        ("retry-1",),
        ("old-1",),
    ]


def test_archive_source_host_normalization_matches_public_service_rules():
    assert images._normalized_archive_host("NEWS.EXAMPLE.ORG.") == "news.example.org"
    assert images._valid_archive_source("https://news.example.org:443/icon.png", "news.example.org")
    assert not images._valid_archive_source(
        "https://news.example.org:8443/icon.png", "news.example.org"
    )
    for host in (
        "210.45.120.81",
        "210.45.120.81.",
        "210.45.120.81..",
        "images.local..",
        ".news.example.org",
        "news..example.org",
        "127.1",
        "localhost",
        "images.localhost",
        "media.internal",
        "home.arpa",
        "single-label",
    ):
        assert images._normalized_archive_host(host) is None
    assert not images._valid_archive_source(
        "https://other.example.org/image.png", "news.example.org"
    )


def test_process_skips_new_and_legacy_ip_hosts_without_blocking_dns_jobs(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    ip_url = "https://210.45.120.81/legacy.gif"
    ipv6_url = "https://[2001:4860:4860::8888]/legacy.gif"
    new_ip_url = "https://210.45.120.82/new.gif"
    mismatch_url = "https://other.example.org/mismatch.gif"
    valid_url = "https://news.example.org/image.png"
    ip_hash = hashlib.sha256(ip_url.encode()).hexdigest()
    ipv6_hash = hashlib.sha256(ipv6_url.encode()).hexdigest()
    new_ip_hash = hashlib.sha256(new_ip_url.encode()).hexdigest()
    mismatch_hash = hashlib.sha256(mismatch_url.encode()).hexdigest()
    valid_hash = hashlib.sha256(valid_url.encode()).hexdigest()
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        payload = {
            "publicationType": "notice",
            "imageSources": {new_ip_hash: new_ip_url, valid_hash: valid_url},
        }
        crawler.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-21', ?, '{}', 'acked')",
            (json.dumps(payload),),
        )
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        for digest, url, host in [
            (ip_hash, ip_url, "210.45.120.81"),
            (ipv6_hash, ipv6_url, "2001:4860:4860::8888"),
            (mismatch_hash, mismatch_url, "configured.example.org"),
        ]:
            db.execute(
                "INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,'2026-09-01')",
                (digest, url, host),
            )
            db.execute(
                "INSERT INTO result VALUES (?,?,?,?,?)",
                (images.SERVER, digest, "not_published", 0, host),
            )

    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    download = Mock(return_value=[PNG])
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)

    assert images.process(root, None, 1, 30) == {"archived": 1}
    bucket.exists.assert_called_once_with(valid_hash)
    bucket.put.assert_called_once_with(valid_hash, PNG, "image/png")
    download.assert_called_once_with(valid_url, "news.example.org")
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM r2_sources").fetchone() == (4,)
        assert (
            db.execute("SELECT 1 FROM r2_sources WHERE hash=?", (new_ip_hash,)).fetchone() is None
        )
        assert db.execute("SELECT status FROM result WHERE hash=?", (ip_hash,)).fetchone() == (
            "not_published",
        )
        assert db.execute("SELECT status FROM result WHERE hash=?", (ipv6_hash,)).fetchone() == (
            "not_published",
        )
        assert db.execute(
            "SELECT attempts FROM r2_sources WHERE hash=?", (ip_hash,)
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT attempts FROM r2_sources WHERE hash=?", (ipv6_hash,)
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT attempts FROM r2_sources WHERE hash=?", (mismatch_hash,)
        ).fetchone() == (0,)


def test_process_refills_after_429_cools_a_host(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    urls = [
        ("https://first.example.org/first.png", "2026-12-03"),
        ("https://first.example.org/second.png", "2026-12-02"),
        ("https://other.example.org/other.png", "2026-12-01"),
    ]
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        # More than two pages of the newly cooled host precede the other host.
        overflow = [(f"https://first.example.org/item-{i}.png", "2026-12-02") for i in range(140)]
        for url, created in urls + overflow:
            digest = hashlib.sha256(url.encode()).hexdigest()
            db.execute(
                "INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,?)",
                (digest, url, urlsplit(url).hostname, created),
            )

    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    deadline = images.time.time() + 3600
    download = Mock(side_effect=[images.OriginError("origin_http_429", deadline), [PNG]])
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)
    monkeypatch.setattr(images.time, "sleep", lambda _: None)

    assert images.process(root, None, 2, 30) == {"origin_http_429": 1, "archived": 1}
    assert [call.args for call in download.call_args_list] == [
        (urls[0][0], "first.example.org"),
        (urls[2][0], "other.example.org"),
    ]
    assert [call.args[0] for call in bucket.exists.call_args_list] == [
        hashlib.sha256(urls[0][0].encode()).hexdigest(),
        hashlib.sha256(urls[2][0].encode()).hexdigest(),
    ]
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db:
        cooled_hash = hashlib.sha256(urls[1][0].encode()).hexdigest()
        assert db.execute("SELECT 1 FROM result WHERE hash=?", (cooled_hash,)).fetchone() is None


def test_process_does_not_sleep_then_start_after_budget_expired(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    urls = [f"https://budget{i}.example.org/image.png" for i in range(2)]
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        payload = {
            "publicationType": "news",
            "imageSources": {hashlib.sha256(url.encode()).hexdigest(): url for url in urls},
        }
        crawler.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-21', ?, '{}', 'acked')",
            (json.dumps(payload),),
        )
    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    download = Mock(return_value=[PNG])
    sleep = Mock()
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)
    monkeypatch.setattr(images.time, "monotonic", lambda: 0)
    monkeypatch.setattr(images.time, "sleep", sleep)

    assert images.process(root, None, 2, 1) == {"archived": 1}
    assert bucket.put.call_count == 1
    assert download.call_count == 1
    sleep.assert_not_called()


def test_large_raster_at_limit_streams_to_one_conditional_upload(tmp_path, monkeypatch):
    # Minimal marker bytes at either end of a sparse file exercise the full scan.
    assert images.MAX_BYTES == 192 * 1024**2
    assert images.MAX_RANGE_REQUESTS == 12
    path = tmp_path / DIGEST
    with path.open("wb") as f:
        f.write(JPEG[:-2])
        f.seek(images.MAX_BYTES - 2)
        f.write(JPEG[-2:])
    requests = []

    def upload(request):
        requests.append(request.method)
        assert request.method == "PUT" and request.url.endswith(images.PREFIX + DIGEST)
        stream = request.body
        assert not isinstance(stream, bytes)
        assert stream.tell() == 0
        checksum = hashlib.md5(usedforsecurity=False)
        for block in iter(lambda: stream.read(65536), b""):
            checksum.update(block)
        assert stream.tell() == int(request.headers["Content-Length"]) == images.MAX_BYTES
        assert base64.b64encode(checksum.digest()) == request.headers["Content-MD5"]
        assert request.headers["If-None-Match"] == b"*"
        assert request.headers["Content-Type"] == b"image/jpeg"
        raw = Mock()
        raw.stream.return_value = iter(())
        return AWSResponse(request.url, 200, {"ETag": '"test"'}, raw)

    session = Session()
    session.set_config_variable("config_file", str(tmp_path / "aws-config"))
    session.set_config_variable("credentials_file", str(tmp_path / "aws-credentials"))
    with closing(
        session.create_client(
            "s3",
            endpoint_url="https://r2.example.org",
            region_name="auto",
            aws_access_key_id="test-access-key",
            aws_secret_access_key="test-secret-key",
            config=Config(request_checksum_calculation="when_required"),
        )
    ) as client:
        monkeypatch.setattr(client._endpoint.http_session, "send", upload)
        bucket = object.__new__(images.ImageBucket)
        bucket.s3 = client
        assert images.put_spool(bucket, path, DIGEST) == "archived"
        with path.open("r+b") as f:
            f.truncate(images.MAX_BYTES - 1)
        with pytest.raises(images.OriginError, match="invalid_image"):
            images.put_spool(bucket, path, DIGEST)
        with path.open("r+b") as f:
            f.truncate(images.MAX_BYTES + 1)
        with pytest.raises(images.OriginError, match="too_large"):
            images.put_spool(bucket, path, DIGEST)
    assert requests == ["PUT"]


def test_direct_can_reuse_verified_local_image_above_worker_limit(tmp_path):
    assert image_archive.MAX_BYTES == 64 * 1024**2
    path = tmp_path / "large.png"
    size = image_archive.MAX_BYTES + 1
    with path.open("wb") as file:
        file.write(PNG)
        file.truncate(size)
    with path.open("rb") as file:
        sha256 = hashlib.file_digest(file, "sha256").hexdigest()

    local = image_archive.LocalImage(path, size, sha256, "image/png", tmp_path)
    with local.open_verified() as body:
        assert body is None

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        db.execute("INSERT INTO media VALUES (?,?,?,?,'ok')", (URL, str(path), size, sha256))
        with images.cached(db, tmp_path, URL) as body:
            assert body.tell() == 0 and body.read(len(PNG)) == PNG
        with path.open("r+b") as file:
            file.seek(-1, 2)
            file.write(b"x")
        with images.cached(db, tmp_path, URL) as body:
            assert body is None


@pytest.mark.parametrize("declared_length", [None, "0000000000000000065536"])
def test_complete_origin_spools_the_inclusive_limit(tmp_path, monkeypatch, declared_length):
    monkeypatch.setattr(images, "MAX_BYTES", 65536)
    monkeypatch.setattr(
        images.socket, "getaddrinfo", lambda *args, **kwargs: [(None,) * 4 + (("1.1.1.1", 443),)]
    )
    requested = []

    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            yield PNG
            yield b"\0" * (65536 - len(PNG))

    def handle(request):
        requested.append(request)
        headers = {"Content-Length": declared_length} if declared_length else {}
        return httpx.Response(200, headers=headers, stream=Chunks())

    client = httpx.Client
    monkeypatch.setattr(
        images.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    spool = tmp_path / DIGEST
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        images.prepare_spool(db, tmp_path, URL, "news.example.org", spool)
    assert spool.stat().st_size == images.MAX_BYTES
    with spool.open("rb") as body:
        assert body.read(len(PNG)) == PNG
    assert len(requested) == 1
    assert requested[0].headers["Host"] == "news.example.org"
    assert requested[0].headers["Accept-Encoding"] == "identity"
    assert not spool.with_suffix(".tmp").exists()


def test_interrupted_large_identity_download_resumes_contiguously_with_if_range(
    monkeypatch,
):
    payload = PNG + b"\0" * (200_000 - len(PNG))
    split = 65536
    requests = []

    class Interrupted(httpx.SyncByteStream):
        def __init__(self, prefix):
            self.prefix = prefix

        def __iter__(self):
            yield self.prefix
            raise httpx.ReadError("mock interrupted body")

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                    "ETag": '"stable"',
                },
                stream=Interrupted(payload[:split]),
            )
        assert request.url.host == "1.1.1.1"
        assert request.headers["Host"] == "news.example.org"
        assert request.headers["If-Range"] == '"stable"'
        start = split if len(requests) == 2 else split + 65536
        end = len(payload) - 1
        assert request.headers["Range"] == f"bytes={start}-{end}"
        response_headers = {
            "Content-Length": str(end - start + 1),
            "Content-Range": f"bytes {start}-{end}/{len(payload)}",
            "ETag": '"stable"',
        }
        if len(requests) == 2:
            return httpx.Response(
                206,
                headers=response_headers,
                stream=Interrupted(payload[split : split + 65536]),
            )
        return httpx.Response(
            206,
            headers=response_headers,
            stream=httpx.ByteStream(payload[start:]),
        )

    sleeps = _mock_download_http(monkeypatch, handle)
    assert b"".join(images.download(URL, "news.example.org", max_bytes=len(payload))) == payload
    assert len(requests) == 3
    assert all(request.headers["Accept-Encoding"] == "identity" for request in requests)
    assert sleeps == [2, 2]


@pytest.mark.parametrize(("total", "range_count"), [(181_868_499, 11), (192 * 1024**2, 12)])
def test_large_image_resumes_in_bounded_ranges(monkeypatch, total, range_count):
    ranges = []
    block = bytes(65_536)

    class Blocks(httpx.SyncByteStream):
        def __init__(self, size):
            self.size = size

        def __iter__(self):
            for offset in range(0, self.size, len(block)):
                yield block[: self.size - offset]

    def handle(request):
        etag = '"stable"'
        if "Range" not in request.headers:
            return httpx.Response(
                200,
                headers={"Content-Length": str(total), "Accept-Ranges": "bytes", "ETag": etag},
                stream=Blocks(0),
            )
        assert request.headers["If-Range"] == etag
        start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        ranges.append((start, end))
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
                "ETag": etag,
            },
            stream=Blocks(end - start + 1),
        )

    sleeps = _mock_download_http(monkeypatch, handle)
    assert sum(map(len, images.download(URL, "news.example.org"))) == total
    assert ranges == [
        (offset, min(total, offset + 16 * 1024**2) - 1) for offset in range(0, total, 16 * 1024**2)
    ]
    assert sleeps == [2] * range_count


def test_interrupted_range_requests_stop_at_the_configured_bound(tmp_path, monkeypatch):
    payload = PNG + b"\0" * (200_000 - len(PNG))
    monkeypatch.setattr(images, "MAX_BYTES", len(payload))
    split = 65536
    requests = []

    class Interrupted(httpx.SyncByteStream):
        def __init__(self, prefix):
            self.prefix = prefix

        def __iter__(self):
            if self.prefix:
                yield self.prefix
            raise httpx.ReadError("mock interrupted body")

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                    "ETag": '"stable"',
                },
                stream=Interrupted(payload[:split]),
            )
        start, end = (int(value) for value in request.headers["Range"][6:].split("-"))
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(end - start + 1),
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                "ETag": '"stable"',
            },
            stream=Interrupted(b""),
        )

    sleeps = _mock_download_http(monkeypatch, handle)
    root = tmp_path / "data"
    (root / "r2-spool").mkdir(parents=True)
    spool = root / "r2-spool" / DIGEST
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        with pytest.raises(images.OriginError, match="range_attempt_limit"):
            images.prepare_spool(db, root, URL, "news.example.org", spool)
    assert len(requests) == 1 + images.MAX_RANGE_REQUESTS
    assert sleeps == [2] * images.MAX_RANGE_REQUESTS
    assert not spool.exists()
    assert not spool.with_suffix(".tmp").exists()


@pytest.mark.parametrize(
    "scenario",
    [
        "missing-etag",
        "weak-etag",
        "missing-ranges",
        "http-origin",
        "range-ignored",
        "range-redirect",
        "changed-etag",
        "wrong-content-range",
        "encoded-range",
    ],
)
def test_invalid_or_unverifiable_resume_discards_partial_spool(tmp_path, monkeypatch, scenario):
    payload = PNG + b"\0" * (200_000 - len(PNG))
    monkeypatch.setattr(images, "MAX_BYTES", len(payload))
    split = 65536
    requests = []

    class Interrupted(httpx.SyncByteStream):
        def __init__(self, prefix):
            self.prefix = prefix

        def __iter__(self):
            yield self.prefix
            raise httpx.ReadError("mock interrupted body")

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            headers = {
                "Content-Length": str(len(payload)),
                "Accept-Ranges": "bytes",
                "ETag": '"stable"',
            }
            if scenario == "missing-etag":
                del headers["ETag"]
            elif scenario == "weak-etag":
                headers["ETag"] = 'W/"stable"'
            elif scenario == "missing-ranges":
                del headers["Accept-Ranges"]
            return httpx.Response(200, headers=headers, stream=Interrupted(payload[:split]))

        if scenario == "range-ignored":
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                stream=httpx.ByteStream(payload),
            )
        if scenario == "range-redirect":
            return httpx.Response(
                302,
                headers={"Location": "https://other.example.org/image.png"},
            )
        headers = {
            "Content-Length": str(len(payload) - split),
            "Content-Range": f"bytes {split}-{len(payload) - 1}/{len(payload)}",
            "ETag": '"stable"',
        }
        if scenario == "changed-etag":
            headers["ETag"] = '"changed"'
        elif scenario == "wrong-content-range":
            headers["Content-Range"] = f"bytes {split + 1}-{len(payload) - 1}/{len(payload)}"
        elif scenario == "encoded-range":
            headers["Content-Encoding"] = "gzip"
            return httpx.Response(
                206,
                headers=headers,
                stream=httpx.ByteStream(payload[split:]),
            )
        return httpx.Response(
            206,
            headers=headers,
            stream=httpx.ByteStream(payload[split:]),
        )

    sleeps = _mock_download_http(monkeypatch, handle)
    root = tmp_path / "data"
    spool_dir = root / "r2-spool"
    spool_dir.mkdir(parents=True)
    spool = spool_dir / DIGEST
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        url = URL.replace("https://", "http://") if scenario == "http-origin" else URL
        with pytest.raises(images.OriginError):
            images.prepare_spool(db, root, url, "news.example.org", spool)
    assert not spool.exists()
    assert not spool.with_suffix(".tmp").exists()
    assert len(requests) == (
        1 if scenario in {"missing-etag", "weak-etag", "missing-ranges", "http-origin"} else 2
    )
    assert sleeps == (
        [] if scenario in {"missing-etag", "weak-etag", "missing-ranges", "http-origin"} else [2]
    )


def test_range_429_preserves_retry_after_and_discards_partial_spool(tmp_path, monkeypatch):
    payload = PNG + b"\0" * (200_000 - len(PNG))
    monkeypatch.setattr(images, "MAX_BYTES", len(payload))
    monkeypatch.setattr(images.time, "time", lambda: 1_000)
    split = 65536
    requests = []

    class Interrupted(httpx.SyncByteStream):
        def __init__(self, prefix):
            self.prefix = prefix

        def __iter__(self):
            yield self.prefix
            raise httpx.ReadError("mock interrupted body")

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                    "ETag": '"stable"',
                },
                stream=Interrupted(payload[:split]),
            )
        return httpx.Response(429, headers={"Retry-After": "120"})

    sleeps = _mock_download_http(monkeypatch, handle)
    root = tmp_path / "data"
    (root / "r2-spool").mkdir(parents=True)
    bucket = Mock()
    bucket.exists.return_value = False
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        result = images.archive_one(bucket, db, db, root, (DIGEST, URL, "news.example.org", 0))
        assert result == "origin_http_429"
        assert db.execute("SELECT retry_at FROM origin_cooldown").fetchone() == (1120,)
    assert len(requests) == 2
    assert sleeps == [2]
    bucket.put.assert_not_called()
    assert not (root / "r2-spool" / DIGEST).exists()
    assert not (root / "r2-spool" / DIGEST).with_suffix(".tmp").exists()


@pytest.mark.parametrize(
    ("length", "reason"),
    [
        (None, "too_large"),
        ("65537", "too_large"),
        ("9999999999999999999999", "too_large"),
        ("missing", "invalid_length"),
        ("65536, 65536", "invalid_length"),
        ("18", "length_mismatch"),
        ("1", "length_mismatch"),
    ],
)
def test_incomplete_or_oversized_download_never_enters_spool(tmp_path, monkeypatch, length, reason):
    monkeypatch.setattr(
        images.socket, "getaddrinfo", lambda *args, **kwargs: [(None,) * 4 + (("1.1.1.1", 443),)]
    )
    headers = {"Content-Length": length} if length else {}
    if length and reason == "too_large":
        headers.update({"Accept-Ranges": "bytes", "ETag": '"stable"'})
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)

    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            if length not in (None, "18", "1"):
                pytest.fail("invalid or oversized headers should be rejected before reading")
            yield PNG
            if length is None:
                yield b"A" * 65536

    response = httpx.Response(200, headers=headers, stream=Chunks())
    client.stream.return_value = nullcontext(response)
    monkeypatch.setattr(images.httpx, "Client", lambda **kwargs: client)
    bucket = Mock()
    bucket.exists.return_value = False
    (tmp_path / "r2-spool").mkdir()
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        assert (
            images.archive_one(
                bucket,
                db,
                db,
                tmp_path,
                (DIGEST, URL, "news.example.org", 0),
                compress=True,
                max_origin_bytes=65536,
            )
            == reason
        )
        expected_status = "retry" if reason == "length_mismatch" else reason
        assert db.execute("SELECT status FROM result").fetchone() == (expected_status,)
    client.stream.assert_called_once()
    bucket.put.assert_not_called()
    assert not list((tmp_path / "r2-spool").iterdir())


def test_size_retry_is_once_scoped_and_honors_cooldown():
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("UPDATE r2_cursor SET last_row=? WHERE id=3", (160 * 1024**2,))
        host = "news.example.org"
        db.execute("INSERT INTO r2_sources VALUES(?,?,?,?,?)", (DIGEST, URL, host, "2025", 1))
        db.execute(
            "INSERT INTO origin_cooldown VALUES (?,?,unixepoch()+3600)", (images.SERVER, host)
        )
        for server, key, status in [
            (images.SERVER, DIGEST, "too_large"),
            (images.SERVER, "other", "origin_http_403"),
            (images.SERVER, "bad-length", "invalid_length"),
            (images.SERVER, "transient", "retry"),
            (images.SERVER, "archived", "archived"),
            ("other-server", DIGEST, "too_large"),
        ]:
            db.execute("INSERT INTO result VALUES(?,?,?,9999999999,?)", (server, key, status, host))
        images.initialize(db)
        assert db.execute("SELECT last_row FROM r2_cursor WHERE id=3").fetchone() == (
            images.MAX_BYTES,
        )
        assert db.execute("SELECT server,hash FROM result WHERE retry_at=0").fetchall() == [
            (images.SERVER, DIGEST)
        ]

        def due():
            return list(images._candidates(db, "historical", 1, float("inf"), 10))

        assert not due()
        db.execute("DELETE FROM origin_cooldown")
        assert due() == [(DIGEST, URL, host, 1)]
        db.execute("UPDATE result SET retry_at=9999999999")
        images.initialize(db)
        assert not due()


def test_direct_cli_writes_smaller_image_with_verified_bytes_and_source_metadata(
    tmp_path, monkeypatch
):
    import io
    import sys

    image = pytest.importorskip("PIL.Image")
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        digest, _ = _seed_source(db, "approved", "2026-12-01")
    with io.BytesIO() as file:
        image.new("RGB", (1024, 640), "orange").save(file, "PNG", compress_level=0)
        source = file.getvalue()
    original_sha = hashlib.sha256(source).hexdigest()
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({digest: original_sha}))
    download = Mock(return_value=[source])
    monkeypatch.setattr(images, "download", download)
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()
    bucket.s3.head_object.side_effect = ClientError({"Error": {"Code": "NotFound"}}, "HeadObject")
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images.os, "umask", Mock())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ustc-r2-images",
            "--data-dir",
            str(root),
            "--credentials",
            str(tmp_path / "credentials.json"),
            "--compress-images",
            "--max-origin-mib",
            "10",
            "--photo-approvals",
            str(approvals),
        ],
    )

    images.main()

    assert download.call_args.kwargs == {"max_bytes": 10 * 1024**2}
    request = bucket.s3.put_object.call_args.kwargs
    stored = request["Body"]
    assert request["Key"] == images.PREFIX + digest
    assert request["IfNoneMatch"] == "*"
    assert request["ContentType"] == images.raster_type(stored) == "image/webp"
    assert request["ContentLength"] == len(stored) < len(source)
    assert (
        request["ContentMD5"]
        == base64.b64encode(hashlib.md5(stored, usedforsecurity=False).digest()).decode()
    )
    assert request["Metadata"]["transform"] == images.image_encoding.PHOTO_POLICY
    assert request["Metadata"]["original-sha256"] == original_sha
    assert request["Metadata"]["stored-sha256"] == hashlib.sha256(stored).hexdigest()
    assert not list((root / "r2-spool").iterdir())
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db:
        assert db.execute("SELECT status FROM result WHERE hash=?", (digest,)).fetchone() == (
            "archived",
        )


def test_compression_defers_large_unchanged_object_without_retaining_spool(tmp_path, monkeypatch):
    source = b"GIF89a" + b"GIF payload"
    monkeypatch.setattr(images.image_encoding, "MAX_STORED_BYTES", len(source) - 1)
    monkeypatch.setattr(images, "download", lambda *_: [source])
    bucket = Mock()
    bucket.exists.return_value = False
    (tmp_path / "r2-spool").mkdir()
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        job = (DIGEST, URL, "news.example.org", 0)
        assert (
            images.archive_one(bucket, db, db, tmp_path, job, compress=True) == "compression_limit"
        )
        assert db.execute("SELECT status FROM result").fetchone() == ("compression_limit",)
        bucket.put.assert_not_called()
        assert not list((tmp_path / "r2-spool").iterdir())

        monkeypatch.setattr(images.image_encoding, "MAX_STORED_BYTES", len(source))
        bucket.put.return_value = "archived"
        assert images.archive_one(bucket, db, db, tmp_path, job, compress=True) == "archived"
        bucket.put.assert_called_once_with(DIGEST, source, "image/gif")


@pytest.mark.parametrize("previous_ceiling", [None, 10 * 1024**2])
def test_bounded_compression_keeps_existing_large_object_and_legacy_retry_schedule(
    tmp_path,
    monkeypatch,
    previous_ceiling,
):
    _create_process_fixtures(tmp_path)
    archive = tmp_path / "image-archive.sqlite"
    future = 9_999_999_999
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute("DELETE FROM r2_cursor WHERE id=3")
        if previous_ceiling is not None:
            db.execute("INSERT INTO r2_cursor VALUES (3,?)", (previous_ceiling,))
        oversized, _ = _seed_source(db, "oversized", "2026-11-01", "too_large", future)
        archived, _ = _seed_source(db, "already-in-r2", "2026-12-01")
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()
    bucket.s3.head_object.return_value = {
        "ContentLength": 24 * 1024**2,
        "ContentType": "image/jpeg",
    }
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    download = Mock(side_effect=AssertionError("origin must not be contacted"))
    monkeypatch.setattr(images, "download", download)

    assert images.process(tmp_path, None, 2, 30, compress=True, max_origin_bytes=10 * 1024**2) == {
        "already_archived": 1
    }

    download.assert_not_called()
    bucket.s3.put_object.assert_not_called()
    bucket.s3.head_object.assert_called_once_with(
        Bucket=images.BUCKET, Key=images.PREFIX + archived
    )
    with closing(sqlite3.connect(archive)) as db:
        assert db.execute("SELECT retry_at FROM result WHERE hash=?", (oversized,)).fetchone() == (
            future,
        )
        assert db.execute("SELECT last_row FROM r2_cursor WHERE id=3").fetchone() == (
            (previous_ceiling,) if previous_ceiling is not None else None
        )


def test_explicit_origin_cap_avoids_copying_an_oversized_local_image(tmp_path, monkeypatch):
    local = tmp_path / "original.png"
    source = PNG + b"local bytes"
    local.write_bytes(source)
    local_digest = hashlib.sha256(source).hexdigest()
    spool = tmp_path / DIGEST
    download = Mock(return_value=[PNG])
    monkeypatch.setattr(images, "download", download)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        db.execute(
            "INSERT INTO media VALUES (?,?,?,?,'ok')", (URL, str(local), len(source), local_digest)
        )
        images.prepare_spool(db, tmp_path, URL, "news.example.org", spool, max_bytes=len(PNG))
    download.assert_called_once_with(URL, "news.example.org", max_bytes=len(PNG))
    assert spool.read_bytes() == PNG
    assert local.read_bytes() == source
