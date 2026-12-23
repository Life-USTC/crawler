"""One-hop references for identical direct publication image archives."""

import hashlib
import re
import secrets
import sqlite3

import httpx

from .image_archive import HASH, RASTER_TYPES

REFERENCE_TYPE = "application/vnd.life-ustc.image-reference"
MAX_SHARED = 8 * 1024**2
CONTENT_SHARED_MAX = 10 * 1024**2
CONTENT_PREFIXES = {
    "image": "publications/images/sha256/",
    "media": "publications/media/sha256/",
}
CONTENT_REFERENCE_HEADER = "X-Publication-Image-References"
CONTENT_REFERENCE_VERSION = "sha256-v2"
ETAG = re.compile(r"[0-9a-f]{32}")


class ImageIndex:
    """Index direct keys only. Local state never proves remote ownership."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.execute("""
            CREATE TABLE IF NOT EXISTS r2_image_payloads (
                original TEXT NOT NULL, stored TEXT NOT NULL, target TEXT NOT NULL,
                size INTEGER NOT NULL, PRIMARY KEY (original,stored)
            )
        """)

    def lookup(self, metadata):
        row = self.db.execute(
            "SELECT target FROM r2_image_payloads WHERE original=? AND stored=?",
            (metadata["original-sha256"], metadata["stored-sha256"]),
        ).fetchone()
        return row[0] if row and HASH.fullmatch(row[0]) else None

    def remember(self, metadata, digest, size):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO r2_image_payloads VALUES (?,?,?,?)",
                (metadata["original-sha256"], metadata["stored-sha256"], digest, size),
            )


def target_etag(info, metadata):
    if not info or info.get("ContentType") != "image/webp":
        return None
    size = info.get("ContentLength")
    etag = info.get("ETag")
    remote = info.get("Metadata")
    if type(size) is not int or not 0 < size <= MAX_SHARED:
        return None
    if not isinstance(etag, str) or not isinstance(remote, dict):
        return None
    for key in ("original-sha256", "stored-sha256"):
        digest = metadata.get(key, "")
        if not isinstance(digest, str) or not HASH.fullmatch(digest) or remote.get(key) != digest:
            return None
    etag = etag.strip('"')
    return etag if re.fullmatch("[0-9a-f]{32}", etag) else None


def reference_target(info):
    if info.get("ContentType") != REFERENCE_TYPE or info.get("ContentLength") != 64:
        return None
    meta = info.get("Metadata")
    target = meta.get("image-ref") if isinstance(meta, dict) else None
    return target if isinstance(target, str) and HASH.fullmatch(target) else None


def reference_metadata(info, metadata, body, target):
    """Bind the marker to the exact single-part object and both digests."""
    etag = target_etag(info, metadata)
    if not etag or info["ContentLength"] != len(body):
        return None
    if hashlib.md5(body, usedforsecurity=False).hexdigest() != etag:
        return None
    return {**metadata, "target-etag": etag, "image-ref": target}


def content_target_key(kind: str, digest: str) -> str:
    if kind not in CONTENT_PREFIXES or not HASH.fullmatch(digest):
        raise ValueError("Invalid content image target")
    return f"{CONTENT_PREFIXES[kind]}{digest[:2]}/{digest}"


def _single_part_etag(info):
    etag = info.get("ETag")
    if isinstance(etag, str):
        etag = etag[1:-1] if etag.startswith('"') and etag.endswith('"') else etag
        if ETAG.fullmatch(etag):
            return etag
    return None


def _content_target_etag(info, mime, kind, digest, size):
    if (
        not info
        or info.get("ContentType") != mime
        or info.get("ContentEncoding") not in (None, "identity")
        or type(info.get("ContentLength")) is not int
        or info["ContentLength"] != size
    ):
        return None
    metadata = info.get("Metadata")
    if (
        isinstance(metadata, dict)
        and metadata.get("kind") == kind
        and metadata.get("sha256") == digest
    ):
        return _single_part_etag(info)
    return None


def content_reference_metadata(info, body, mime, kind, digest):
    """Build a marker only for an exact, untransformed raster payload."""
    size = len(body)
    if (
        kind not in CONTENT_PREFIXES
        or mime not in RASTER_TYPES
        or not 0 < size <= CONTENT_SHARED_MAX
    ):
        return None
    etag = _content_target_etag(info, mime, kind, digest, size)
    if (
        etag is None
        or etag != hashlib.md5(body, usedforsecurity=False).hexdigest()
        or hashlib.sha256(body).hexdigest() != digest
    ):
        return None
    return {
        "image-ref": digest,
        "target-kind": kind,
        "target-etag": etag,
        "stored-sha256": digest,
        "original-sha256": digest,
        "stored-content-type": mime,
        "stored-size": str(size),
    }


def _content_fields(metadata):
    digest = metadata.get("image-ref")
    kind = metadata.get("target-kind")
    etag = metadata.get("target-etag")
    mime = metadata.get("stored-content-type")
    size = metadata.get("stored-size")
    if not (
        isinstance(digest, str)
        and HASH.fullmatch(digest)
        and metadata.get("stored-sha256") == metadata.get("original-sha256") == digest
        and isinstance(kind, str)
        and kind in CONTENT_PREFIXES
        and isinstance(etag, str)
        and ETAG.fullmatch(etag)
        and isinstance(mime, str)
        and mime in RASTER_TYPES
        and isinstance(size, str)
        and re.fullmatch(r"[1-9][0-9]{0,7}", size)
        and int(size) <= CONTENT_SHARED_MAX
    ):
        return None
    return digest, kind, etag, mime, int(size)


def content_reference_exists(info, head):
    """Check the marker and target using only the writer's scoped HEAD access."""
    if not reference_target(info):
        return False
    fields = _content_fields(info["Metadata"])
    if fields is None or info.get("ContentEncoding") not in (None, "identity"):
        return False
    digest, kind, etag, mime, size = fields
    if (
        _single_part_etag(info)
        != hashlib.md5(digest.encode("ascii"), usedforsecurity=False).hexdigest()
    ):
        return False
    target = head(content_target_key(kind, digest))
    return _content_target_etag(target, mime, kind, digest, size) == etag


def reader_supports_content_references(server: str) -> bool:
    probe = secrets.token_hex(32)
    try:
        with httpx.stream(
            "GET",
            f"{server.rstrip('/')}/api/publications/images/{probe}",
            params={"probe": secrets.token_hex(8)},
            headers={"Cache-Control": "no-cache"},
            follow_redirects=False,
            timeout=5,
        ) as response:
            cache = response.headers.get("Cache-Control", "").lower().split(",")
            return (
                response.status_code == 404
                and any(value.strip() == "no-store" for value in cache)
                and response.headers.get(CONTENT_REFERENCE_HEADER) == CONTENT_REFERENCE_VERSION
            )
    except httpx.HTTPError:
        return False


def public_media_matches(server: str, reference: dict[str, str]) -> bool:
    """Verify the exact target is readable through the unauthenticated media route."""
    fields = _content_fields(reference)
    if fields is None or fields[1] != "media":
        return False
    digest, _, etag, mime, size = fields
    try:
        with httpx.stream(
            "GET",
            f"{server.rstrip('/')}/api/publications/objects/media/{digest}",
            headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"},
            follow_redirects=False,
            timeout=5,
        ) as response:
            if (
                response.status_code != 200
                or response.headers.get("Content-Type") != mime
                or response.headers.get("Content-Length") not in (None, str(size))
                or response.headers.get("Content-Encoding") not in (None, "identity")
                or response.headers.get("ETag") != f'"{etag}"'
            ):
                return False
            received = 0
            hashed = hashlib.sha256()
            for chunk in response.iter_raw(chunk_size=65536):
                received += len(chunk)
                if received > size:
                    return False
                hashed.update(chunk)
            return received == size and hashed.hexdigest() == digest
    except httpx.HTTPError:
        return False
