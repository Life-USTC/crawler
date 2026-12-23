"""Archive acknowledged publication images directly to R2 from the crawler host."""

import argparse
import base64
import fcntl
import hashlib
import ipaddress
import json
import mmap
import os
import re
import socket
import sqlite3
import time
from collections import Counter
from contextlib import closing, nullcontext
from functools import lru_cache
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import httpx
import jwt
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ..archive_paths import archive_path
from ..http import USER_AGENT, _bounded_content_length
from . import image_encoding, image_references
from .image_archive import HASH, RASTER_TYPES, LocalImage, _origin_retry_at

MAX_BYTES = 192 * 1024**2
PREFIX = "publications/images/url-sha256/"
BUCKET = "life-ustc-publications"
HOST = re.compile(r"[a-z0-9.-]{1,253}\Z")
NUMERIC_HOST = re.compile(
    r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}\Z",
    re.IGNORECASE,
)
RANGE_BYTES = 16 * 1024**2
MAX_RANGE_REQUESTS = (MAX_BYTES + RANGE_BYTES - 1) // RANGE_BYTES
STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"\Z')


class ImageBucket:
    def __init__(
        self,
        credentials: Path,
        *,
        share_exact_images: bool = False,
        reuse_public_image_media: bool = False,
    ):
        if credentials.stat().st_mode & 0o077:
            raise ValueError("R2 credential file must be private")
        cfg = json.loads(credentials.read_text())
        if cfg["bucket"] != BUCKET or not re.fullmatch("[a-f0-9]{32}", cfg["account"]):
            raise ValueError("Unexpected image bucket")
        self.share_exact_images = share_exact_images
        self.reuse_public_image_media = reuse_public_image_media
        write_prefixes = [PREFIX]
        if share_exact_images:
            write_prefixes.append(image_references.CONTENT_PREFIXES["image"])
        self.s3 = self._client(cfg, ["HeadObject", "PutObject"], write_prefixes)
        # Existing content references may outlive activation of the writer.
        self.content_s3 = self._client(
            cfg, ["HeadObject"], list(image_references.CONTENT_PREFIXES.values())
        )

    @staticmethod
    def _client(cfg, actions, prefixes):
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
                actions=actions,
                paths=dict(prefixPaths=prefixes, objectPaths=[]),
            ),
            cfg["secret"],
            algorithm="HS256",
        )
        return boto3.client(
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

    index: image_references.ImageIndex | None = None
    share_exact_images = False
    reuse_public_image_media = False
    shared_bytes_saved = 0
    shared_images = 0

    def _head(self, digest: str):
        if not HASH.fullmatch(digest):
            raise ValueError("Invalid image id")
        return self._head_key(self.s3, PREFIX + digest)

    def _head_content(self, key: str):
        return self._head_key(self.content_s3, key)

    @staticmethod
    def _head_key(client, key):
        try:
            return client.head_object(Bucket=BUCKET, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def exists(self, digest: str) -> bool:
        info = self._head(digest)
        if info is None:
            return False
        if target := image_references.reference_target(info):
            meta = info["Metadata"]
            if "target-kind" in meta:
                present = image_references.content_reference_exists(info, self._head_content)
                if present and meta["target-kind"] == "media":
                    present = image_references.public_media_matches(SERVER, meta)
            else:
                etag = image_references.target_etag(self._head(target), meta)
                present = bool(etag and etag == meta.get("target-etag"))
            if present:
                return True
            raise OriginError("existing_invalid")
        size = info.get("ContentLength")
        mime = info.get("ContentType")
        if not (
            isinstance(size, int)
            and not isinstance(size, bool)
            and 0 < size <= MAX_BYTES
            and isinstance(mime, str)
            and mime.partition(";")[0].strip().lower() in RASTER_TYPES
        ):
            raise OriginError("existing_invalid")
        return True

    def put(
        self,
        digest: str,
        body: bytes | mmap.mmap,
        mime: str,
        *,
        metadata: dict[str, str] | None = None,
    ) -> str:
        if not HASH.fullmatch(digest) or not 0 < len(body) <= MAX_BYTES or mime not in RASTER_TYPES:
            raise ValueError("Invalid image upload")
        if (
            self.share_exact_images
            and metadata is None
            and 64 < len(body) <= image_references.CONTENT_SHARED_MAX
        ):
            if raster_type(body) != mime:
                raise OriginError("invalid_image")
            if ref := self._content_reference(body, mime):
                return self._put_reference(digest, ref, len(body))
        index = self.index
        if (
            index
            and metadata
            and mime == "image/webp"
            and 64 < len(body) <= image_references.MAX_SHARED
        ):
            if (
                not HASH.fullmatch(metadata.get("original-sha256", ""))
                or metadata.get("stored-sha256") != hashlib.sha256(body).hexdigest()
            ):
                raise ValueError("Invalid shared image metadata")
            target = index.lookup(metadata)
            if target and target != digest:
                ref = image_references.reference_metadata(
                    self._head(target), metadata, body, target
                )
                if ref:
                    return self._put_reference(digest, ref, len(body))
            status = self._put(digest, body, mime, metadata)
            if status == "archived":
                index.remember(metadata, digest, len(body))
            return status
        return self._put(digest, body, mime, metadata)

    def _content_reference(self, body, mime):
        sha = hashlib.sha256(body).hexdigest()
        if self.reuse_public_image_media:
            key = image_references.content_target_key("media", sha)
            ref = image_references.content_reference_metadata(
                self._head_content(key), body, mime, "media", sha
            )
            if ref and image_references.public_media_matches(SERVER, ref):
                return ref

        key = image_references.content_target_key("image", sha)
        info = self._head_content(key)
        if info is None:
            try:
                self._put_object(key, body, mime, {"kind": "image", "sha256": sha})
                self.shared_bytes_saved -= len(body)
            except ClientError as exc:
                if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                    raise
            # A concurrent writer may have created the canonical key first.
            info = self._head_content(key)
        return image_references.content_reference_metadata(info, body, mime, "image", sha)

    def _put_reference(self, digest, metadata, size):
        marker = metadata["image-ref"].encode("ascii")
        status = self._put(digest, marker, image_references.REFERENCE_TYPE, metadata)
        if status == "archived":
            self.shared_images += 1
            self.shared_bytes_saved += size - len(marker)
        return status

    def _put(self, digest, body, mime, metadata):
        try:
            self._put_object(PREFIX + digest, body, mime, metadata)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 412 and self.exists(digest):
                return "already_archived"
            raise
        return "archived"

    def _put_object(self, key, body, mime, metadata):
        if isinstance(body, mmap.mmap):
            body.seek(0)
        self.s3.put_object(
            Bucket=BUCKET,
            Key=key,
            Body=body,
            ContentLength=len(body),
            ContentType=mime,
            IfNoneMatch="*",
            Metadata=metadata or {},
            ContentMD5=base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode(),
        )


SERVER = "https://life-ustc.tiankaima.dev"


def initialize(db, *, requeue_oversized=True):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS result (
            server TEXT NOT NULL, hash TEXT NOT NULL, status TEXT NOT NULL,
            retry_at REAL NOT NULL, host TEXT NOT NULL, PRIMARY KEY(server,hash));
        CREATE INDEX IF NOT EXISTS r2_result_due ON result(server,retry_at,status,hash);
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

    # Restricted runs keep the schedule from the deployed writer, including
    # archives that predate the unrestricted size-ceiling cursor.
    if not requeue_oversized:
        return
    # A higher unrestricted ceiling makes prior oversized results eligible once.
    with db:
        raised = db.execute(
            """INSERT INTO r2_cursor VALUES (3, ?)
               ON CONFLICT(id) DO UPDATE SET last_row=excluded.last_row
               WHERE last_row < excluded.last_row""",
            (MAX_BYTES,),
        )
        if raised.rowcount:
            db.execute(
                "UPDATE result SET retry_at=0 WHERE server=? AND status='too_large'",
                (SERVER,),
            )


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
                # Block rules can be single DNS labels, unlike fetchable hosts.
                blocked = tuple(
                    rule.strip().lower().removesuffix(".")
                    for rule in json.loads(source).get("blockedHosts") or []
                )
                for digest, url in json.loads(entries).items():
                    if not isinstance(url, str):
                        continue
                    if hashlib.sha256(url.encode()).hexdigest() != digest:
                        continue
                    try:
                        host = _normalized_archive_host(urlsplit(url).hostname)
                    except ValueError:
                        continue
                    if host is None or any(
                        host == rule or host.endswith("." + rule) for rule in blocked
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


@lru_cache(maxsize=8192)
def _normalized_archive_host(value: str | None) -> str | None:
    """Match server host normalization and reject local or numeric address hosts."""
    if not value:
        return None
    host = value.strip().lower().removesuffix(".")
    if (
        not HOST.fullmatch(host)
        or "." not in host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or NUMERIC_HOST.fullmatch(host)
    ):
        return None
    for suffix in ("localhost", "local", "internal", "intranet", "home.arpa", "lan"):
        if host == suffix or host.endswith("." + suffix):
            return None
    return host


def _valid_archive_source(url: str | None, host: str | None) -> bool:
    expected_host = _normalized_archive_host(host)
    if not url or expected_host is None:
        return False
    try:
        target = urlsplit(url)
        return (
            target.scheme in ("http", "https")
            and target.username is None
            and target.password is None
            and target.port in (None, 443 if target.scheme == "https" else 80)
            and _normalized_archive_host(target.hostname) == expected_host
        )
    except ValueError:
        return False


def _candidates(db, queue, cutoff, deadline, page_size):
    """Page by immutable sort keys. A retry scheduled in this run cannot re-enter."""
    if queue == "new":
        query = """
            SELECT s.hash,s.url,s.host,s.attempts,s.created FROM r2_sources s
            LEFT JOIN result r ON r.server=? AND r.hash=s.hash WHERE r.hash IS NULL
        """
        params = (SERVER,)
        order = "s.created DESC,s.hash"
        cursor = "s.created<? OR (s.created=? AND s.hash>?)"
    else:
        query = """
            SELECT s.hash,s.url,s.host,s.attempts,r.retry_at,s.created FROM result r
            JOIN r2_sources s ON s.hash=r.hash WHERE r.server=? AND r.retry_at<=?
            AND r.status NOT IN ('archived','already_archived')
        """
        query += " AND r.status='retry'" if queue == "transient" else " AND r.status!='retry'"
        params = (SERVER, cutoff)
        order = "r.retry_at,s.created,s.hash"
        cursor = "(r.retry_at,s.created,s.hash)>(?,?,?)"
    query += """
        AND NOT EXISTS (SELECT 1 FROM origin_cooldown c
                        WHERE c.server=? AND c.host=s.host AND c.retry_at>unixepoch())
    """
    after = ()
    while time.monotonic() < deadline:
        where = f" AND ({cursor})" if after else ""
        rows = db.execute(
            f"{query}{where} ORDER BY {order} LIMIT ?", (*params, SERVER, *after, page_size)
        ).fetchall()
        for row in rows:
            if time.monotonic() >= deadline:
                return
            if _valid_archive_source(row[1], row[2]):
                yield row[:4]
        if len(rows) < page_size:
            return
        last = rows[-1]
        # New items compare the same timestamp twice in a mixed direction key.
        after = (last[4], last[4] if queue == "new" else last[5], last[0])


def _job_order(new_jobs, transient_jobs, historical_jobs, limit, is_ready):
    """Take turns without prefetching the next job before a possible HTTP 429."""
    fresh, transient, historical = (
        filter(is_ready, queue) for queue in (new_jobs, transient_jobs, historical_jobs)
    )

    def turns():
        while True:
            advanced = False
            for queue in (fresh, transient, historical, fresh):
                job = next(queue, None)
                if job is not None:
                    advanced = True
                    yield job
            if not advanced:
                return

    yield from islice(turns(), limit)


class OriginError(Exception):
    def __init__(self, reason, retry_at=None):
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


def raster_type(body: bytes | mmap.mmap) -> str:
    if body[:3] == b"\xff\xd8\xff":
        if image_encoding.jpeg_end(body) is None:
            raise OriginError("invalid_image")
        return "image/jpeg"
    signatures = {
        b"\x89PNG\r\n\x1a\n": "png",
        b"GIF87a": "gif",
        b"GIF89a": "gif",
        b"BM": "bmp",
        b"II*\0": "tiff",
        b"MM\0*": "tiff",
        b"II+\0\x08\0\0\0": "tiff",
        b"MM\0+\0\x08\0\0": "tiff",
    }
    for prefix, name in signatures.items():
        if body[: len(prefix)] == prefix:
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


def _raise_origin_status(response):
    if response.status_code == 429:
        raise OriginError(
            "origin_http_429",
            _origin_retry_at(response.headers.get("Retry-After"), time.time()),
        )
    raise OriginError(f"origin_http_{response.status_code}")


def _range_supported(response):
    return any(
        token.strip().lower() == "bytes"
        for token in response.headers.get("Accept-Ranges", "").split(",")
    )


def _resume_download(client, target, request_host, address, etag, total, offset):
    requests = 0
    pinned = target.copy_with(host=str(address))
    while offset < total:
        if requests >= MAX_RANGE_REQUESTS:
            raise OriginError("range_attempt_limit")
        time.sleep(2)
        end = min(total - 1, offset + RANGE_BYTES - 1)
        range_size = end - offset + 1
        requests += 1
        headers = {
            "Host": request_host,
            "Range": f"bytes={offset}-{end}",
            "If-Range": etag,
        }
        try:
            with client.stream(
                "GET",
                pinned,
                headers=headers,
                extensions={"sni_hostname": request_host},
            ) as response:
                if response.status_code == 429 or response.status_code in (403, 404, 410):
                    _raise_origin_status(response)
                if response.status_code != 206:
                    raise OriginError("range_response_invalid")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise OriginError("unexpected_encoding")
                if response.headers.get("ETag") != etag:
                    raise OriginError("range_validator_changed")
                expected_range = f"bytes {offset}-{end}/{total}"
                if response.headers.get("Content-Range") != expected_range:
                    raise OriginError("range_response_invalid")
                if response.headers.get("Content-Length") != str(range_size):
                    raise OriginError("range_response_invalid")

                received = 0
                try:
                    for piece in response.iter_raw(chunk_size=65536):
                        if received + len(piece) > range_size:
                            raise OriginError("length_mismatch")
                        received += len(piece)
                        offset += len(piece)
                        yield piece
                except httpx.TransportError:
                    # Re-request only the missing suffix using the same strong
                    # validator. A failed range never turns into a full GET.
                    pass
        except httpx.TransportError:
            # A connection failure before response headers is bounded by the
            # same request count and pinned target as a body interruption.
            continue
    return


def download(url, host, *, max_bytes=None):
    max_bytes = MAX_BYTES if max_bytes is None else max_bytes
    # Pin each validated target to a public address while retaining Host and SNI.
    with httpx.Client(
        trust_env=False,
        timeout=10,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
    ) as client:
        for _ in range(6):
            target = httpx.URL(url)
            request_host = _normalized_archive_host(host)
            target_host = _normalized_archive_host(target.host)
            if (
                target.scheme not in ("http", "https")
                or target.userinfo
                or target.port
                or request_host is None
                or target_host != request_host
            ):
                raise OriginError("origin_redirect_disallowed")
            addresses = socket.getaddrinfo(
                request_host,
                443 if target.scheme == "https" else 80,
                type=socket.SOCK_STREAM,
            )
            ips = [ipaddress.ip_address(a[4][0]) for a in addresses]
            if not ips or not all(ip.is_global and not ip.is_multicast for ip in ips):
                raise OriginError("origin_redirect_disallowed")
            address = min(ips, key=lambda ip: ip.version)
            pinned = target.copy_with(host=str(address))
            with client.stream(
                "GET",
                pinned,
                headers={"Host": request_host},
                extensions={"sni_hostname": request_host},
            ) as response:
                if response.is_redirect and response.has_redirect_location:
                    url = str(target.join(response.headers["location"]))
                    continue
                if response.status_code == 429 or response.status_code in (403, 404, 410):
                    _raise_origin_status(response)
                if response.status_code != 200:
                    raise OriginError(f"origin_http_{response.status_code}")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise OriginError("unexpected_encoding")
                length = response.headers.get("Content-Length")
                expected_size = None
                if length is not None:
                    expected_size = _bounded_content_length(length, max_bytes)
                    if expected_size is None:
                        raise OriginError("invalid_length")
                    if expected_size > max_bytes:
                        raise OriginError("too_large")

                etag = response.headers.get("ETag")
                resumable = (
                    target.scheme == "https"
                    and expected_size is not None
                    and expected_size > 0
                    and bool(etag and STRONG_ETAG.fullmatch(etag))
                    and _range_supported(response)
                )
                size = 0
                interrupted = False
                try:
                    for piece in response.iter_raw(chunk_size=65536):
                        size += len(piece)
                        if size > max_bytes:
                            raise OriginError("too_large")
                        if expected_size is not None and size > expected_size:
                            raise OriginError("length_mismatch")
                        yield piece
                except httpx.TransportError:
                    interrupted = True

                if expected_size is not None and size == expected_size:
                    return
                if expected_size is None and not interrupted:
                    return
                if not resumable or size >= expected_size:
                    if expected_size is not None and size != expected_size:
                        raise OriginError("length_mismatch")
                    raise OriginError("fetch_failed")
                resume = (target, request_host, address, etag, expected_size, size)
                break
        else:
            raise OriginError("origin_redirect_limit")

        yield from _resume_download(client, *resume)


def cached(crawler, root, url, *, max_bytes=None):
    max_bytes = MAX_BYTES if max_bytes is None else max_bytes
    row = crawler.execute(
        "SELECT local_path,size,sha256 FROM media WHERE url=? AND status='ok'", (url,)
    ).fetchone()
    if row and row[0] and row[1] and 0 < row[1] <= max_bytes and row[2]:
        local = LocalImage(archive_path(root, row[0]), row[1], row[2], "", root)
        return local.open_verified(max_bytes=max_bytes)
    return nullcontext()


def prepare_spool(crawler, root, url, host, spool, *, max_bytes=None):
    """Publish only complete transfers to the durable retry queue."""
    options = {"max_bytes": max_bytes} if max_bytes is not None else {}
    ceiling = MAX_BYTES if max_bytes is None else max_bytes
    tmp = spool.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    try:
        with tmp.open("xb") as output, cached(crawler, root, url, **options) as local:
            chunks = (
                iter(lambda: local.read(65536), b"") if local else download(url, host, **options)
            )
            size = 0
            for chunk in chunks:
                size += len(chunk)
                if size > ceiling:
                    raise OriginError("too_large")
                output.write(chunk)
        tmp.replace(spool)
    finally:
        tmp.unlink(missing_ok=True)


def _put_image(bucket, digest, body, *, compress, approved_photo_sha256):
    mime = raster_type(body)
    if compress:
        encoded = image_encoding.encode_for_archive(
            body, mime, approved_photo_sha256=approved_photo_sha256
        )
        if encoded is not None:
            return bucket.put(digest, encoded.body, encoded.mime, metadata=encoded.metadata)
        if len(body) > image_encoding.MAX_STORED_BYTES:
            raise OriginError("compression_limit")
    return bucket.put(digest, body, mime)


def put_spool(bucket, spool, digest, *, compress=False, approved_photo_sha256=None):
    # A file mapping supports the JPEG frame scan and S3's seekable reader
    # without a second copy of the complete image in the Python heap.
    if spool.is_symlink() or not spool.is_file():
        raise OriginError("invalid_image")
    with spool.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        if not size:
            raise OriginError("invalid_image")
        if size > MAX_BYTES:
            raise OriginError("too_large")
        options = {"compress": compress, "approved_photo_sha256": approved_photo_sha256}
        if size <= 1024 * 1024:
            return _put_image(bucket, digest, file.read(size), **options)
        with mmap.mmap(file.fileno(), size, access=mmap.ACCESS_READ) as mapped:
            return _put_image(bucket, digest, mapped, **options)


def record(db, digest, host, stage, outcome, status, retry_at=0):
    with db:
        db.execute("INSERT INTO r2_events VALUES (unixepoch(),?,?,?)", (host, stage, outcome))
        db.execute(
            "INSERT OR REPLACE INTO result VALUES (?,?,?,?,?)",
            (SERVER, digest, status, retry_at, host),
        )
        db.execute("UPDATE r2_sources SET attempts=attempts+1 WHERE hash=?", (digest,))


def archive_one(
    bucket,
    db,
    crawler,
    root,
    job,
    *,
    compress=False,
    approved_photo_sha256=None,
    max_origin_bytes=None,
):
    digest, url, host, attempts = job
    if not _valid_archive_source(url, host):
        return "origin_redirect_disallowed"
    spool = root / "r2-spool" / digest
    retry = time.time() + min(86400, 900 * 2 ** min(attempts, 7))
    stage = "head"
    try:
        if bucket.exists(digest):
            result = "already_archived"
        else:
            stage = "origin"
            if not spool.exists():
                prepare_spool(crawler, root, url, host, spool, max_bytes=max_origin_bytes)
            stage = "put"
            try:
                result = put_spool(
                    bucket,
                    spool,
                    digest,
                    compress=compress,
                    approved_photo_sha256=approved_photo_sha256,
                )
            except OriginError:
                spool.unlink(missing_ok=True)
                raise
    except (OriginError, httpx.HTTPError, httpx.InvalidURL, socket.gaierror, UnicodeError) as exc:
        reason = (
            exc.reason
            if isinstance(exc, OriginError)
            else ("timeout" if isinstance(exc, httpx.TimeoutException) else "fetch_failed")
        )
        status = "retry"
        if reason in {
            "compression_limit",
            "existing_invalid",
            "invalid_image",
            "invalid_length",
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


def process(
    root,
    credentials,
    limit,
    budget,
    *,
    compress=False,
    photo_approvals=None,
    share_images=False,
    share_exact_images=False,
    reuse_public_image_media=False,
    max_origin_bytes=None,
):
    if max_origin_bytes is not None and (not compress or not 0 < max_origin_bytes <= MAX_BYTES):
        raise ValueError(
            "The origin limit requires compression and must fit within the archive limit"
        )
    if share_images and not compress:
        raise ValueError("Sharing requires image compression")
    if reuse_public_image_media and not share_exact_images:
        raise ValueError("Media sharing requires exact image sharing")
    if share_exact_images and not image_references.reader_supports_content_references(SERVER):
        raise ValueError("Publication image reader did not confirm sha256-v2 support")
    photo_approvals = photo_approvals or {}
    start = time.monotonic()
    sharing = (
        {"share_exact_images": True, "reuse_public_image_media": reuse_public_image_media}
        if share_exact_images
        else {}
    )
    bucket = ImageBucket(credentials, **sharing)
    counts = Counter()
    (root / "r2-spool").mkdir(exist_ok=True, mode=0o700)
    with (
        closing(
            sqlite3.connect((root / "crawler.sqlite").as_uri() + "?mode=ro", uri=True, timeout=10)
        ) as crawler,
        closing(sqlite3.connect(root / "image-archive.sqlite", timeout=20)) as db,
    ):
        initialize(db, requeue_oversized=max_origin_bytes is None)
        if share_images:
            bucket.index = image_references.ImageIndex(db)
        enqueue(crawler, db)
        deadline = start + budget
        cutoff = int(time.time())
        queues = (
            _candidates(db, name, cutoff, deadline, max(64, limit))
            for name in ("new", "transient", "historical")
        )
        # SQL excludes cooled hosts from later pages. Check the current page
        # again after a 429, even when the next URL is in a different queue.
        cooled = {}

        def is_ready(job):
            host = job[2]
            if host not in cooled:
                row = db.execute(
                    "SELECT retry_at FROM origin_cooldown WHERE server=? AND host=?",
                    (SERVER, host),
                ).fetchone()
                cooled[host] = row[0] if row else 0
            return cooled[host] <= time.time()

        next_start = 0
        for job in _job_order(*queues, limit, is_ready):
            elapsed = time.monotonic() - start
            remaining = budget - elapsed
            if remaining <= 0:
                break
            delay = max(0, next_start - time.monotonic())
            if delay >= remaining:
                break
            if delay:
                time.sleep(delay)
            if time.monotonic() - start >= budget:
                break
            next_start = time.monotonic() + 2
            outcome = archive_one(
                bucket,
                db,
                crawler,
                root,
                job,
                compress=compress,
                approved_photo_sha256=photo_approvals.get(job[0]),
                max_origin_bytes=max_origin_bytes,
            )
            counts[outcome] += 1
            if outcome == "origin_http_429":
                cooled.pop(job[2], None)
        with db:
            db.execute("DELETE FROM r2_events WHERE ts<unixepoch()-30*86400")
            db.execute("REPLACE INTO r2_cursor VALUES (2,unixepoch())")
    if share_images or share_exact_images:
        counts["shared_images"] = bucket.shared_images
        counts["shared_bytes_saved"] = bucket.shared_bytes_saved
    return counts


def _read_photo_approvals(path: Path) -> dict[str, str]:
    limit = 2 * 1024**2
    with path.open("rb") as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Photo approvals must fit within 2 MiB")
    approvals = json.loads(raw)
    if not isinstance(approvals, dict) or any(
        not HASH.fullmatch(url_hash)
        or not isinstance(content_hash, str)
        or not HASH.fullmatch(content_hash)
        for url_hash, content_hash in approvals.items()
    ):
        raise ValueError("Photo approvals must map URL SHA-256 to original file SHA-256")
    return approvals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=60)
    parser.add_argument("--budget", type=int, default=210)
    parser.add_argument(
        "--compress-images",
        action="store_true",
        help="encode eligible images as WebP and limit new objects to 8 MiB",
    )
    parser.add_argument(
        "--photo-approvals", type=Path, help="JSON mapping of URL SHA-256 to file SHA-256"
    )
    parser.add_argument(
        "--share-images",
        action="store_true",
        help="reuse identical WebP archives after the reader supports one-hop image references",
    )
    parser.add_argument(
        "--share-exact-images",
        action="store_true",
        help="archive exact raster bytes up to 10 MiB at one content-addressed key",
    )
    parser.add_argument(
        "--reuse-public-image-media",
        action="store_true",
        help="prefer a confirmed public media object when sharing exact image bytes",
    )
    parser.add_argument(
        "--max-origin-mib",
        type=int,
        help="cap new source transfers for compression and preserve oversized retry times",
    )
    args = parser.parse_args()
    max_origin_bytes = None
    if args.max_origin_mib is not None:
        if not args.compress_images:
            parser.error("--max-origin-mib requires --compress-images")
        max_origin_bytes = args.max_origin_mib * 1024**2
        if not 0 < max_origin_bytes <= MAX_BYTES:
            parser.error(f"Use an origin ceiling of 1–{MAX_BYTES // 1024**2} MiB")
    if args.share_images and not args.compress_images:
        parser.error("--share-images requires --compress-images")
    if args.reuse_public_image_media and not args.share_exact_images:
        parser.error("--reuse-public-image-media requires --share-exact-images")
    if not 0 < args.budget <= 1500 or not 0 < args.limit <= 1000:
        parser.error("Use a 1–1500 second budget and a 1–1000 image limit")
    if args.photo_approvals and not args.compress_images:
        parser.error("--photo-approvals requires --compress-images")
    try:
        approvals = _read_photo_approvals(args.photo_approvals) if args.photo_approvals else {}
        if args.compress_images:
            image_encoding.require_webp()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    os.umask(0o077)
    root = args.data_dir.resolve()
    with (root / "r2-images.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        counts = process(
            root,
            args.credentials,
            args.limit,
            args.budget,
            compress=args.compress_images,
            photo_approvals=approvals,
            share_images=args.share_images,
            share_exact_images=args.share_exact_images,
            reuse_public_image_media=args.reuse_public_image_media,
            max_origin_bytes=max_origin_bytes,
        )
        print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
