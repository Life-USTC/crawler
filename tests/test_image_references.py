import base64
import hashlib
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import httpx
import jwt
import pytest
from botocore.exceptions import ClientError

from ustc_crawler.sync import image_references as refs
from ustc_crawler.sync import r2_images as images

BODY = b"RIFF" + bytes(4) + b"WEBP" + bytes(300)
FIRST, SECOND, THIRD = (c * 64 for c in "abc")
META = {"original-sha256": "1" * 64, "stored-sha256": hashlib.sha256(BODY).hexdigest()}
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip6kAAAAASUVORK5CYII="
)
PNG_SHA = hashlib.sha256(PNG).hexdigest()
PNG_ETAG = hashlib.md5(PNG, usedforsecurity=False).hexdigest()
PNG_MIME = "image/png"


@pytest.fixture
def archive():
    bucket = object.__new__(images.ImageBucket)
    objects = {}
    bucket.s3 = Mock()
    bucket.content_s3 = Mock()

    def head(**kw):
        key = kw["Key"]
        if key not in objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return objects[key]

    def put(**kw):
        assert kw["IfNoneMatch"] == "*" and kw["Bucket"] == images.BUCKET
        if kw["Key"] in objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        assert len(kw["Body"]) == kw["ContentLength"]
        objects[kw["Key"]] = dict(
            kw, ETag='"' + hashlib.md5(kw["Body"], usedforsecurity=False).hexdigest() + '"'
        )

    bucket.s3.head_object.side_effect = head
    bucket.content_s3.head_object.side_effect = head
    bucket.s3.put_object.side_effect = put
    with closing(sqlite3.connect(":memory:")) as db:
        bucket.index = refs.ImageIndex(db)
        yield bucket, objects


def store(bucket, digest, meta=META):
    return bucket.put(digest, BODY, "image/webp", metadata=meta)


def test_same_payload_one_direct_copy_and_no_chains(archive):
    bucket, objects = archive
    assert store(bucket, FIRST) == "archived"
    assert store(bucket, SECOND) == "archived"
    assert store(bucket, THIRD) == "archived"
    for key in (SECOND, THIRD):
        obj = objects[images.PREFIX + key]
        assert obj["Body"] == FIRST.encode()
        assert obj["ContentType"] == refs.REFERENCE_TYPE
        assert obj["Metadata"]["image-ref"] == FIRST
        assert bucket.exists(key)
    assert store(bucket, SECOND) == "already_archived"
    assert bucket.shared_images == 2
    assert bucket.shared_bytes_saved == 2 * (len(BODY) - 64)
    bucket.index = None
    assert bucket.exists(THIRD)


@pytest.mark.parametrize(
    "change", ["missing", "etag", "digest", "chain", "size", "no_size", "no_etag", "no_metadata"]
)
def test_target_must_be_current_direct_identical_payload(archive, change):
    bucket, objects = archive
    store(bucket, FIRST)
    store(bucket, SECOND)
    first = objects[images.PREFIX + FIRST]
    if change == "missing":
        del objects[images.PREFIX + FIRST]
    elif change == "no_size":
        del first["ContentLength"]
    elif change == "no_etag":
        first["ETag"] = None
    elif change == "no_metadata":
        first["Metadata"] = None
    elif change == "etag":
        first["ETag"] = "2" * 32
    elif change == "digest":
        first["Metadata"] = {**META, "original-sha256": "b" * 64}
    elif change == "chain":
        first["ContentType"] = refs.REFERENCE_TYPE
    else:
        first["ContentLength"] = refs.MAX_SHARED + 1
    with pytest.raises(images.OriginError, match="existing_invalid"):
        bucket.exists(SECOND)
    assert store(bucket, THIRD) == "archived"
    assert objects[images.PREFIX + THIRD]["Body"] == BODY


def test_different_original_or_opted_out_never_shares(archive):
    bucket, objects = archive
    store(bucket, FIRST)
    store(bucket, SECOND, {**META, "original-sha256": "3" * 64})
    bucket.index = None
    store(bucket, THIRD)
    assert all(obj["Body"] == BODY for obj in objects.values())


def test_reject_wrong_payload_hash_before_write(archive):
    bucket, objects = archive
    with pytest.raises(ValueError, match="Invalid shared"):
        store(bucket, FIRST, {**META, "stored-sha256": "0" * 64})
    assert not objects


def content_info(kind):
    return {
        "Body": PNG,
        "ContentLength": len(PNG),
        "ContentType": PNG_MIME,
        "ETag": f'"{PNG_ETAG}"',
        "Metadata": {"kind": kind, "sha256": PNG_SHA},
    }


def test_exact_url_images_share_a_canonical_payload_and_bind_the_marker(archive):
    bucket, objects = archive
    bucket.share_exact_images = True

    assert bucket.put(FIRST, PNG, PNG_MIME) == "archived"
    assert bucket.put(SECOND, PNG, PNG_MIME) == "archived"
    canonical = refs.content_target_key("image", PNG_SHA)
    assert set(objects) == {canonical, images.PREFIX + FIRST, images.PREFIX + SECOND}
    assert objects[canonical]["Body"] == PNG
    assert objects[canonical]["Metadata"] == {"kind": "image", "sha256": PNG_SHA}
    expected = {
        "image-ref": PNG_SHA,
        "original-sha256": PNG_SHA,
        "stored-sha256": PNG_SHA,
        "stored-size": str(len(PNG)),
        "stored-content-type": PNG_MIME,
        "target-etag": PNG_ETAG,
        "target-kind": "image",
    }
    for digest in (FIRST, SECOND):
        marker = objects[images.PREFIX + digest]
        assert marker["Body"] == PNG_SHA.encode()
        assert marker["Metadata"] == expected
        assert marker["ContentType"] == refs.REFERENCE_TYPE
    bucket.share_exact_images = False
    assert bucket.exists(FIRST)
    assert bucket.exists(SECOND)
    assert bucket.shared_images == 2
    assert bucket.shared_bytes_saved == len(PNG) - 2 * 64


@pytest.mark.parametrize("public", [False, True])
def test_media_reuse_requires_public_readback(archive, monkeypatch, public):
    bucket, objects = archive
    bucket.share_exact_images = True
    bucket.reuse_public_image_media = True
    media = refs.content_target_key("media", PNG_SHA)
    objects[media] = content_info("media")
    check = Mock(return_value=public)
    monkeypatch.setattr(refs, "public_media_matches", check)

    assert bucket.put(FIRST, PNG, PNG_MIME) == "archived"
    ref = objects[images.PREFIX + FIRST]["Metadata"]
    assert ref["target-kind"] == ("media" if public else "image")
    assert (refs.content_target_key("image", PNG_SHA) in objects) != public
    assert objects[media] == content_info("media")
    check.assert_called_once_with(
        images.SERVER,
        refs.content_reference_metadata(objects[media], PNG, PNG_MIME, "media", PNG_SHA),
    )
    assert bucket.exists(FIRST)
    assert check.call_count == (2 if public else 1)


def test_existing_media_reference_is_unconfirmed_after_withdrawal(archive, tmp_path, monkeypatch):
    bucket, objects = archive
    bucket.share_exact_images = True
    bucket.reuse_public_image_media = True
    objects[refs.content_target_key("media", PNG_SHA)] = content_info("media")
    check = Mock(side_effect=[True, False])
    monkeypatch.setattr(refs, "public_media_matches", check)
    fetch = Mock(side_effect=AssertionError("an existing marker must prevent an origin fetch"))
    monkeypatch.setattr(images, "prepare_spool", fetch)

    url = "https://example.org/news/photo.png"
    digest = hashlib.sha256(url.encode()).hexdigest()
    assert bucket.put(digest, PNG, PNG_MIME) == "archived"
    marker = objects[images.PREFIX + digest]
    bucket.s3.put_object.reset_mock()
    bucket.share_exact_images = False
    bucket.reuse_public_image_media = False

    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        job = (digest, url, "example.org", 0)
        assert images.archive_one(bucket, db, db, tmp_path, job) == "existing_invalid"
        assert db.execute("SELECT status FROM result").fetchone() == ("existing_invalid",)
    assert objects[images.PREFIX + digest] is marker
    fetch.assert_not_called()
    bucket.s3.put_object.assert_not_called()


def test_exact_sharing_leaves_transforms_and_invalid_jpegs_on_their_existing_paths(archive):
    bucket, objects = archive
    bucket.share_exact_images = True
    assert store(bucket, FIRST) == "archived"
    assert store(bucket, SECOND) == "archived"
    assert objects[images.PREFIX + SECOND]["Metadata"]["image-ref"] == FIRST
    assert not any(key.startswith(refs.CONTENT_PREFIXES["image"]) for key in objects)
    with pytest.raises(images.OriginError, match="invalid_image"):
        bucket.put(THIRD, b"\xff\xd8\xff" + bytes(64), "image/jpeg")
    with pytest.raises(images.OriginError, match="invalid_image"):
        bucket.put(THIRD, PNG, "image/jpeg")
    assert images.PREFIX + THIRD not in objects


@pytest.mark.parametrize(
    ("side", "change"),
    [
        ("marker", {"ContentLength": 63}),
        ("marker", {"ETag": "0" * 32}),
        ("marker", {"ContentEncoding": "gzip"}),
        ("marker", {"Metadata": {"stored-size": "064"}}),
        ("marker", {"Metadata": {"original-sha256": "0" * 64}}),
        ("marker", {"Metadata": {"target-kind": "backup"}}),
        ("marker", {"Metadata": {"target-etag": "0" * 32}}),
        ("target", {"Metadata": {"kind": "media"}}),
        ("target", {"Metadata": {"sha256": "0" * 64}}),
        ("target", {"ContentLength": len(PNG) + 1}),
        ("target", {"ContentType": refs.REFERENCE_TYPE}),
        ("target", {"ContentType": "image/png; charset=utf-8"}),
        ("target", {"ETag": f"{PNG_ETAG}-2"}),
    ],
)
def test_existing_exact_marker_rejects_wrong_marker_or_target(archive, side, change):
    bucket, objects = archive
    bucket.share_exact_images = True
    bucket.put(FIRST, PNG, PNG_MIME)
    key = images.PREFIX + FIRST if side == "marker" else refs.content_target_key("image", PNG_SHA)
    obj = objects[key]
    for name, value in change.items():
        if name == "Metadata":
            obj[name].update(value)
        else:
            obj[name] = value
    with pytest.raises(images.OriginError, match="existing_invalid"):
        bucket.exists(FIRST)


@pytest.mark.parametrize("same", [True, False])
def test_canonical_create_race_validates_winner_before_writing_url(archive, same):
    bucket, objects = archive
    bucket.share_exact_images = True
    canonical = refs.content_target_key("image", PNG_SHA)
    original_put = bucket.s3.put_object.side_effect

    def put(**kw):
        if kw["Key"] == canonical:
            objects[canonical] = content_info("image")
            if not same:
                objects[canonical]["ETag"] = "0" * 32
        original_put(**kw)

    bucket.s3.put_object.side_effect = put
    assert bucket.put(FIRST, PNG, PNG_MIME) == "archived"
    assert bucket.exists(FIRST)
    assert objects[images.PREFIX + FIRST]["ContentType"] == (
        refs.REFERENCE_TYPE if same else PNG_MIME
    )
    assert bucket.shared_bytes_saved == (len(PNG) - 64 if same else 0)


@pytest.mark.parametrize(
    ("status", "changed", "matches"),
    [
        (200, {}, True),
        (200, {"content-length": None}, True),
        (302, {}, False),
        (404, {}, False),
        (200, {"etag": "0" * 32}, False),
        (200, {"content-type": "application/octet-stream"}, False),
        (200, {"content-length": "0"}, False),
        (200, {"content-encoding": "gzip"}, False),
        (200, {"body": b"x" * len(PNG)}, False),
        (200, {"body": PNG + b"trailing"}, False),
    ],
)
def test_public_media_check_validates_live_response(monkeypatch, status, changed, matches):
    def respond(request):
        assert str(request.url) == images.SERVER + "/api/publications/objects/media/" + PNG_SHA
        assert request.method == "GET"
        assert request.headers["Cache-Control"] == "no-cache"
        assert "Authorization" not in request.headers
        headers = {
            "content-type": PNG_MIME,
            "content-length": str(len(PNG)),
            "etag": f'"{PNG_ETAG}"',
            **{key: value for key, value in changed.items() if key != "body"},
        }
        return httpx.Response(
            status,
            headers={key: value for key, value in headers.items() if value is not None},
            stream=httpx.ByteStream(changed.get("body", PNG)),
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(refs.httpx, "stream", client.stream)
        ref = refs.content_reference_metadata(
            content_info("media"), PNG, PNG_MIME, "media", PNG_SHA
        )
        assert refs.public_media_matches(images.SERVER, ref) is matches


@pytest.mark.parametrize(
    ("status", "cache", "version", "supported"),
    [
        (404, "private, no-store", "sha256-v2", True),
        (404, "no-cache", "sha256-v2", False),
        (404, "no-store", "sha256-v1", False),
        (200, "no-store", "sha256-v2", False),
    ],
)
def test_reader_probe_requires_explicit_uncached_support(
    monkeypatch, status, cache, version, supported
):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path.startswith("/api/publications/images/")
        assert refs.HASH.fullmatch(request.url.path.rsplit("/", 1)[1])
        assert request.url.params["probe"]
        assert request.headers["Cache-Control"] == "no-cache"
        return httpx.Response(
            status,
            headers={"Cache-Control": cache, refs.CONTENT_REFERENCE_HEADER: version},
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(refs.httpx, "stream", client.stream)
        assert refs.reader_supports_content_references(images.SERVER) is supported


def test_process_cannot_write_exact_references_before_reader_release(tmp_path, monkeypatch):
    probe = Mock(return_value=False)
    bucket = Mock()
    monkeypatch.setattr(refs, "reader_supports_content_references", probe)
    monkeypatch.setattr(images, "ImageBucket", bucket)
    with pytest.raises(ValueError, match="did not confirm sha256-v2"):
        images.process(tmp_path, tmp_path / "creds", 1, 30, share_exact_images=True)
    probe.assert_called_once_with(images.SERVER)
    bucket.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("exact", [False, True])
def test_scoped_credentials_cannot_write_to_media_prefix(tmp_path, monkeypatch, exact):
    credentials = tmp_path / "creds"
    credentials.touch(mode=0o600)
    credentials.write_text(
        json.dumps(
            {"bucket": images.BUCKET, "account": "0" * 32, "access_key": "test", "secret": "0" * 32}
        )
    )
    client = Mock()
    monkeypatch.setattr(images.boto3, "client", client)
    images.ImageBucket(credentials, share_exact_images=exact)

    write, head = [
        jwt.decode(
            base64.b64decode(call.kwargs["aws_session_token"]).decode().removeprefix("jwt/"),
            options={"verify_signature": False},
        )
        for call in client.call_args_list
    ]
    assert write["actions"] == ["HeadObject", "PutObject"]
    assert write["paths"]["prefixPaths"] == (
        [images.PREFIX, refs.CONTENT_PREFIXES["image"]] if exact else [images.PREFIX]
    )
    assert head["actions"] == ["HeadObject"]
    assert head["paths"]["prefixPaths"] == list(refs.CONTENT_PREFIXES.values())
