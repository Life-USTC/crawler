import hashlib
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from ustc_crawler.sync import image_references as refs
from ustc_crawler.sync import r2_images as images

BODY = b"RIFF" + bytes(4) + b"WEBP" + bytes(300)
FIRST, SECOND, THIRD = (c * 64 for c in "abc")
META = {"original-sha256": "1" * 64, "stored-sha256": hashlib.sha256(BODY).hexdigest()}


@pytest.fixture
def archive():
    bucket = object.__new__(images.ImageBucket)
    objects = {}
    bucket.s3 = Mock()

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
