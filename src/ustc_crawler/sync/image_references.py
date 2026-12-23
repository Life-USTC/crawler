"""One-hop references for identical direct publication image archives."""

import hashlib
import re
import sqlite3

from .image_archive import HASH

REFERENCE_TYPE = "application/vnd.life-ustc.image-reference"
MAX_SHARED = 8 * 1024**2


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
    if not 0 < info["ContentLength"] <= MAX_SHARED:
        return None
    for key in ("original-sha256", "stored-sha256"):
        digest = metadata.get(key, "")
        if not HASH.fullmatch(digest) or info.get("Metadata", {}).get(key) != digest:
            return None
    etag = info.get("ETag", "").strip('"')
    return etag if re.fullmatch("[0-9a-f]{32}", etag) else None


def reference_target(info):
    if info.get("ContentType") != REFERENCE_TYPE or info.get("ContentLength") != 64:
        return None
    target = info.get("Metadata", {}).get("image-ref", "")
    return target if HASH.fullmatch(target) else None


def reference_metadata(info, metadata, body, target):
    """Bind the marker to the exact single-part object and both digests."""
    etag = target_etag(info, metadata)
    if not etag or info["ContentLength"] != len(body):
        return None
    if hashlib.md5(body, usedforsecurity=False).hexdigest() != etag:
        return None
    return {**metadata, "target-etag": etag, "image-ref": target}
