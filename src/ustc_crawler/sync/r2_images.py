"""Archive acknowledged publication images directly to R2 from the crawler host."""

import argparse
import base64
import fcntl
import hashlib
import ipaddress
import itertools
import json
import os
import re
import socket
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import httpx
import jwt
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ..archive_paths import archive_path
from ..http import USER_AGENT
from .image_archive import HASH, MAX_BYTES, RASTER_TYPES, LocalImage, _origin_retry_at

PREFIX = "publications/images/url-sha256/"
BUCKET = "life-ustc-publications"


class ImageBucket:
    def __init__(self, credentials: Path):
        if credentials.stat().st_mode & 0o077:
            raise ValueError("R2 credential file must be private")
        cfg = json.loads(credentials.read_text())
        if cfg["bucket"] != BUCKET or not re.fullmatch("[a-f0-9]{32}", cfg["account"]):
            raise ValueError("Unexpected image bucket")
        endpoint = f"{cfg['account']}.r2.cloudflarestorage.com"
        now = int(time.time())
        # Cloudflare R2 temporary credentials. The uploader never needs delete or list.
        token = jwt.encode(
            dict(
                sub=cfg["account"],
                iss=cfg["access_key"],
                aud=endpoint,
                iat=now,
                exp=now + 1800,
                bucket=BUCKET,
                actions=["HeadObject", "PutObject"],
                paths=dict(prefixPaths=[PREFIX], objectPaths=[]),
            ),
            cfg["secret"],
            algorithm="HS256",
        )
        self.s3 = boto3.client(
            "s3",
            endpoint_url=f"https://{endpoint}",
            region_name="auto",
            aws_access_key_id=cfg["access_key"],
            aws_secret_access_key=hashlib.sha256(token.encode()).hexdigest(),
            aws_session_token=base64.b64encode(f"jwt/{token}".encode()).decode(),
            config=Config(
                connect_timeout=5,
                read_timeout=20,
                retries={"total_max_attempts": 3},
                request_checksum_calculation="when_required",
                s3={"addressing_style": "path"},
            ),
        )

    def exists(self, digest: str) -> bool:
        if not HASH.fullmatch(digest):
            raise ValueError("Invalid image id")
        try:
            info = self.s3.head_object(Bucket=BUCKET, Key=PREFIX + digest)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        if not (
            0 < info["ContentLength"] <= MAX_BYTES
            and info["ContentType"].split(";")[0].lower() in RASTER_TYPES
        ):
            raise OriginError("existing_invalid")
        return True

    def put(self, digest: str, body: bytes, mime: str) -> str:
        if not HASH.fullmatch(digest) or not 0 < len(body) <= MAX_BYTES or mime not in RASTER_TYPES:
            raise ValueError("Invalid image upload")
        try:
            self.s3.put_object(
                Bucket=BUCKET,
                Key=PREFIX + digest,
                Body=body,
                ContentType=mime,
                IfNoneMatch="*",
                ContentMD5=base64.b64encode(
                    hashlib.md5(body, usedforsecurity=False).digest()
                ).decode(),
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 412 and self.exists(digest):
                return "already_archived"
            raise
        return "archived"


SERVER = "https://life-ustc.tiankaima.dev"


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS result (
            server TEXT NOT NULL, hash TEXT NOT NULL, status TEXT NOT NULL,
            retry_at REAL NOT NULL, host TEXT NOT NULL, PRIMARY KEY(server,hash));
        CREATE TABLE IF NOT EXISTS origin_cooldown (
            server TEXT NOT NULL, host TEXT NOT NULL, retry_at REAL NOT NULL,
            PRIMARY KEY(server,host));
        CREATE TABLE IF NOT EXISTS r2_sources (
            hash TEXT PRIMARY KEY, url TEXT NOT NULL, host TEXT NOT NULL,
            created TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS r2_sources_created ON r2_sources(created DESC);
        CREATE TABLE IF NOT EXISTS r2_cursor (id INTEGER PRIMARY KEY, last_row INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS r2_events (
            ts INTEGER NOT NULL, host TEXT NOT NULL, stage TEXT NOT NULL, outcome TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS r2_time ON r2_events(ts);
    """)


def enqueue(crawler, db):
    """Index acknowledged identities. Revisit unacknowledged rows on later passes."""
    cursor = db.execute("SELECT last_row FROM r2_cursor WHERE id=1").fetchone()
    last = cursor[0] if cursor else 0
    ceiling = crawler.execute("SELECT coalesce(max(rowid),0) FROM sync_outbox").fetchone()[0]
    if ceiling < last:
        raise ValueError("Outbox replaced, rebuild the image cursor")
    watermark = None
    while last < ceiling:
        end = min(ceiling, last + 5000)
        rows = crawler.execute(
            """
            SELECT created_at,json_extract(payload_json,'$.imageSources'),source_json
            FROM sync_outbox WHERE rowid>? AND rowid<=? AND status='acked'
            AND json_extract(payload_json,'$.publicationType') IN ('news','notice')
        """,
            (last, end),
        )
        pending = crawler.execute(
            """SELECT min(rowid) FROM sync_outbox
            WHERE rowid>? AND rowid<=? AND status NOT IN ('acked','failed','superseded')""",
            (last, end),
        ).fetchone()[0]
        with db:
            for created, entries, source in rows:
                if not entries or entries == "{}":
                    continue
                blocked = json.loads(source).get("blockedHosts") or []
                for digest, url in json.loads(entries).items():
                    if hashlib.sha256(url.encode()).hexdigest() != digest:
                        continue
                    host = urlsplit(url).hostname
                    if (
                        not host
                        or not re.fullmatch(r"[a-z0-9.-]{1,253}", host)
                        or any(host == h.lower() or host.endswith("." + h.lower()) for h in blocked)
                    ):
                        continue
                    db.execute(
                        """INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,?)
                        ON CONFLICT(hash) DO UPDATE SET created=max(created,excluded.created)""",
                        (digest, url, host, created),
                    )
            if pending and watermark is None:
                watermark = pending - 1
            db.execute(
                "REPLACE INTO r2_cursor VALUES (1,?)",
                (watermark if watermark is not None else end,),
            )
        last = end


class OriginError(Exception):
    def __init__(self, reason, retry_at=None):
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


def raster_type(body: bytes) -> str:
    signatures = {
        b"\x89PNG\r\n\x1a\n": "png",
        b"\xff\xd8\xff": "jpeg",
        b"GIF87a": "gif",
        b"GIF89a": "gif",
        b"BM": "bmp",
        b"II*\0": "tiff",
        b"MM\0*": "tiff",
        b"II+\0\x08\0\0\0": "tiff",
        b"MM\0+\0\x08\0\0": "tiff",
    }
    for prefix, name in signatures.items():
        if body.startswith(prefix):
            return "image/" + name
    if body[:4] == b"RIFF" and body[8:14] == b"WEBPVP":
        return "image/webp"
    if body[4:8] == b"ftyp":
        end = int.from_bytes(body[:4], "big")
        offset = 8
        if end == 1:
            end = int.from_bytes(body[8:16], "big")
            offset = 16
        if offset + 8 <= end <= len(body) and any(
            body[i : i + 4] in (b"avif", b"avis")
            for i in range(offset, end - 3, 4)
            if i != offset + 4
        ):
            return "image/avif"
    raise OriginError("invalid_image")


def download(url, host):
    # One isolated client per source. Pin the validated address for connection,
    # preserving the registered hostname for Host and TLS certificate checks.
    with httpx.Client(
        trust_env=False,
        timeout=10,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
    ) as client:
        for _ in range(6):
            target = httpx.URL(url)
            if (
                target.scheme not in ("http", "https")
                or target.userinfo
                or target.port
                or target.host != host
                or "." not in host
            ):
                raise OriginError("origin_redirect_disallowed")
            addresses = socket.getaddrinfo(
                host, 443 if target.scheme == "https" else 80, type=socket.SOCK_STREAM
            )
            ips = [ipaddress.ip_address(a[4][0]) for a in addresses]
            if not ips or not all(ip.is_global and not ip.is_multicast for ip in ips):
                raise OriginError("origin_redirect_disallowed")
            address = min(ips, key=lambda ip: ip.version)
            with client.stream(
                "GET",
                target.copy_with(host=str(address)),
                headers={"Host": host},
                extensions={"sni_hostname": host},
            ) as response:
                if response.is_redirect and response.has_redirect_location:
                    url = str(target.join(response.headers["location"]))
                    continue
                if response.status_code == 429:
                    raise OriginError(
                        "origin_http_429",
                        _origin_retry_at(response.headers.get("Retry-After"), time.time()),
                    )
                if response.status_code != 200:
                    raise OriginError(f"origin_http_{response.status_code}")
                length = response.headers.get("Content-Length", "0")
                if not length.isdecimal() or len(length) > 16 or int(length) > MAX_BYTES:
                    raise OriginError("too_large")
                data = bytearray()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise OriginError("unexpected_encoding")
                for piece in response.iter_raw(chunk_size=65536):
                    if len(data) + len(piece) > MAX_BYTES:
                        raise OriginError("too_large")
                    data.extend(piece)
                return bytes(data)
    raise OriginError("origin_redirect_limit")


def cached(crawler, root, url):
    row = crawler.execute(
        "SELECT local_path,size,sha256 FROM media WHERE url=? AND status='ok'", (url,)
    ).fetchone()
    if row and row[0] and row[1] and 0 < row[1] <= MAX_BYTES and row[2]:
        return LocalImage(archive_path(root, row[0]), row[1], row[2], "", root).verified_body()
    return None


def record(db, digest, host, stage, outcome, status, retry_at=0):
    with db:
        db.execute("INSERT INTO r2_events VALUES (unixepoch(),?,?,?)", (host, stage, outcome))
        db.execute(
            "INSERT OR REPLACE INTO result VALUES (?,?,?,?,?)",
            (SERVER, digest, status, retry_at, host),
        )
        db.execute("UPDATE r2_sources SET attempts=attempts+1 WHERE hash=?", (digest,))


def archive_one(bucket, db, crawler, root, job):
    digest, url, host, attempts = job
    spool = root / "r2-spool" / digest
    retry = time.time() + min(86400, 900 * 2 ** min(attempts, 7))
    stage = "head"
    try:
        if bucket.exists(digest):
            result = "already_archived"
        else:
            stage = "origin"
            body = spool.read_bytes() if spool.exists() else cached(crawler, root, url)
            if body is None:
                body = download(url, host)
            mime = raster_type(body)
            if not spool.exists():
                tmp = spool.with_suffix(".tmp")
                tmp.write_bytes(body)
                tmp.replace(spool)
            stage = "put"
            result = bucket.put(digest, body, mime)
    except (OriginError, httpx.HTTPError, httpx.InvalidURL, socket.gaierror, UnicodeError) as exc:
        reason = (
            exc.reason
            if isinstance(exc, OriginError)
            else ("timeout" if isinstance(exc, httpx.TimeoutException) else "fetch_failed")
        )
        status = "retry"
        if reason in {
            "existing_invalid",
            "invalid_image",
            "too_large",
            "origin_http_403",
            "origin_http_404",
            "origin_http_410",
            "origin_redirect_disallowed",
        }:
            status = reason
            retry = time.time() + 30 * 86400
        if isinstance(exc, OriginError) and exc.retry_at:
            retry = max(retry, exc.retry_at)
            db.execute("REPLACE INTO origin_cooldown VALUES (?,?,?)", (SERVER, host, exc.retry_at))
        record(db, digest, host, stage, reason, status, retry)
        return reason
    except (ClientError, BotoCoreError) as exc:
        record(db, digest, host, stage, "r2_error", "retry", retry)
        raise RuntimeError(f"R2 {stage} failed: {type(exc).__name__}") from None
    record(db, digest, host, stage, result, result)
    spool.unlink(missing_ok=True)
    return result


def process(root, credentials, limit, budget):
    start = time.monotonic()
    bucket = ImageBucket(credentials)
    counts = Counter()
    (root / "r2-spool").mkdir(exist_ok=True, mode=0o700)
    with (
        closing(
            sqlite3.connect((root / "crawler.sqlite").as_uri() + "?mode=ro", uri=True, timeout=10)
        ) as crawler,
        closing(sqlite3.connect(root / "image-archive.sqlite", timeout=20)) as db,
    ):
        initialize(db)
        enqueue(crawler, db)
        # Alternate new and retried work so historical failures cannot starve new publications.
        jobs = db.execute(
            """
            SELECT s.hash,s.url,s.host,s.attempts FROM r2_sources s
            LEFT JOIN result r ON r.server=? AND r.hash=s.hash
            WHERE NOT EXISTS (SELECT 1 FROM origin_cooldown c WHERE c.server=? AND c.host=s.host AND c.retry_at>unixepoch())
            AND (r.hash IS NULL OR (r.status NOT IN ('archived','already_archived')
                   AND r.retry_at<=unixepoch()))
            ORDER BY s.created DESC LIMIT ?
        """,
            (SERVER, SERVER, limit),
        ).fetchall()
        retries = db.execute(
            """
            SELECT s.hash,s.url,s.host,s.attempts FROM result r
            JOIN r2_sources s ON s.hash=r.hash WHERE r.server=? AND r.status='retry'
            AND NOT EXISTS (SELECT 1 FROM origin_cooldown c WHERE c.server=r.server AND c.host=s.host AND c.retry_at>unixepoch())
            AND r.retry_at<=unixepoch() ORDER BY r.retry_at LIMIT ?
        """,
            (SERVER, limit),
        ).fetchall()
        seen = set()
        next_start = 0
        for job in itertools.chain.from_iterable(itertools.zip_longest(jobs, retries)):
            if not job or job[0] in seen:
                continue
            if len(seen) >= limit or time.monotonic() - start >= budget:
                break
            if db.execute(
                "SELECT 1 FROM origin_cooldown WHERE server=? AND host=? AND retry_at>unixepoch()",
                (SERVER, job[2]),
            ).fetchone():
                continue
            time.sleep(max(0, next_start - time.monotonic()))
            next_start = time.monotonic() + 2
            seen.add(job[0])
            counts[archive_one(bucket, db, crawler, root, job)] += 1
        with db:
            db.execute("DELETE FROM r2_events WHERE ts<unixepoch()-30*86400")
            db.execute("REPLACE INTO r2_cursor VALUES (2,unixepoch())")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=60)
    parser.add_argument("--budget", type=int, default=210)
    args = parser.parse_args()
    if not 0 < args.budget <= 1500 or not 0 < args.limit <= 1000:
        parser.error("Use a 1–1500 second budget and a 1–1000 image limit")
    os.umask(0o077)
    root = args.data_dir.resolve()
    with (root / "r2-images.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(json.dumps(process(root, args.credentials, args.limit, args.budget), sort_keys=True))


if __name__ == "__main__":
    main()
