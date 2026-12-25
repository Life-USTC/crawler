"""Verify and compact a bounded group of archived URL images with identical bytes."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import ClientError

from . import image_references as refs
from .image_archive import HASH, RASTER_TYPES
from .r2_images import BUCKET, PREFIX, SERVER, raster_type


class Conflict(RuntimeError):
    """A precondition failed. Do not proceed to the next group."""


def require(condition, message):
    if not condition:
        raise Conflict(message)


@dataclass(frozen=True)
class Group:
    digest: str
    mime: str
    kind: str
    urls: tuple[str, ...]

    def __post_init__(self):
        require(self.kind in ("media", "image", "shared"), "unknown target kind")
        require(self.mime in RASTER_TYPES, "not a raster image")
        require(1 <= len(self.urls) <= 16, "expected between 1 and 16 URL hashes")
        require(len(set(self.urls)) == len(self.urls), "duplicate URL hash")
        require(all(HASH.fullmatch(s) for s in (*self.urls, self.digest)), "invalid hash")

    @property
    def target(self):
        return refs.content_target_key(self.target_kind, self.digest)

    @property
    def target_kind(self):
        return "image" if self.kind == "shared" else self.kind

    @property
    def sources(self):
        return (*self.urls, "media") if self.kind == "shared" else self.urls

    def key(self, url):
        if url == "media":
            require(self.kind == "shared", "unexpected media source")
            return refs.content_target_key("media", self.digest)
        return PREFIX + url

    def valid_meta(self, url, custom):
        if url == "media":
            return custom == {"kind": "media", "sha256": self.digest}
        return custom in ({}, {"verifiedRasterType": self.mime}, {"verifiedrastertype": self.mime})

    def verify(self, body):
        require(64 < len(body) <= refs.CONTENT_SHARED_MAX, "unexpected size")
        require(hashlib.sha256(body).hexdigest() == self.digest, "unexpected payload digest")
        require(raster_type(body) == self.mime, "unexpected raster type")


def etag(body):
    return '"' + hashlib.md5(body, usedforsecurity=False).hexdigest() + '"'


def read(s3, key):
    try:
        info = s3.get_object(Bucket=BUCKET, Key=key)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchKey":
            return None
        raise
    with closing(info.pop("Body")) as stream:
        size = info["ContentLength"]
        require(0 < size <= refs.CONTENT_SHARED_MAX, "object too large or empty")
        body = stream.read(size + 1)
    require(len(body) == size and info["ETag"] == etag(body), "incomplete or multipart object")
    require(not info.get("ContentEncoding"), "encoded payload")
    return info, body


def put(s3, key, data, mime, meta, **condition):
    s3.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=data,
        ContentLength=len(data),
        ContentMD5=base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode(),
        ContentType=mime,
        Metadata=meta,
        **condition,
    )


def marker(group, body):
    return {
        "image-ref": group.digest,
        "target-kind": group.target_kind,
        "stored-size": str(len(body)),
        "stored-content-type": group.mime,
        "original-sha256": group.digest,
        "stored-sha256": group.digest,
        "target-etag": etag(body).strip('"'),
    }


def source(s3, group, url, body=None, metadata=None):
    current = read(s3, group.key(url))
    require(current is not None, "missing URL image")
    info, data = current
    if body is not None and info["ContentType"] == refs.REFERENCE_TYPE:
        require(
            data == group.digest.encode() and info["Metadata"] == marker(group, body),
            "unrelated reference",
        )
        return None
    custom = info["Metadata"]
    require(
        info["ContentType"] == group.mime and group.valid_meta(url, custom),
        "not a plain URL image",
    )
    if metadata is not None:
        require(metadata.setdefault(url, custom) == custom, "URL metadata changed")
    require(
        not any(
            info.get(k)
            for k in (
                "CacheControl",
                "ContentDisposition",
                "ContentLanguage",
                "Expires",
                "WebsiteRedirectLocation",
            )
        ),
        "unsupported HTTP metadata",
    )
    group.verify(data)
    require(body is None or data == body, "URL image changed")
    return data


MEDIA_HEADER = "X-Publication-Media-Image-References"


def public(url, mime, body, *, after_write=False):
    media = url == "media"
    route = ("objects/media/" + hashlib.sha256(body).hexdigest()) if media else "images/" + url
    # Ask for a fresh authorized read, not a cached copy from before the migration.
    with httpx.stream(
        "GET",
        SERVER + "/api/publications/" + route,
        params={"verify": os.urandom(16).hex()},
        headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"},
        trust_env=False,
        timeout=30,
    ) as r:
        if after_write:
            require(
                r.headers.get(MEDIA_HEADER if media else refs.CONTENT_REFERENCE_HEADER)
                == refs.CONTENT_REFERENCE_VERSION,
                "reader changed during migration",
            )
        if media and r.status_code == 404:
            require(
                "no-store"
                in [v.strip() for v in r.headers.get("cache-control", "").lower().split(",")],
                "unexpected media cache policy",
            )
            return 404
        require(
            r.status_code == 200 and r.headers.get("content-type", "").split(";")[0] == mime,
            "public image unavailable",
        )
        offset = 0
        for chunk in r.iter_raw(65536):
            require(body[offset : offset + len(chunk)] == chunk, "public bytes differ")
            offset += len(chunk)
        require(offset == len(body), "short public response")
        return 200


def verify_target(s3, group, body):
    current = read(s3, group.target)
    if current is None:
        require(group.target_kind == "image", "missing media")
        return False
    info, data = current
    require(
        data == body
        and refs.content_reference_metadata(info, body, group.mime, group.target_kind, group.digest)
        == marker(group, body),
        "target mismatch",
    )
    if group.kind == "media":
        require(refs.public_media_matches(SERVER, marker(group, body)), "media no longer public")
    return True


def save(path, group, body, metadata, visibility):
    # Flush a single independent copy and the exact group before the first PUT.
    with tempfile.NamedTemporaryFile(dir=path.parent) as f:
        f.write(
            json.dumps([asdict(group), metadata, visibility], sort_keys=True).encode()
            + b"\n"
            + body
        )
        f.flush()
        os.fsync(f.fileno())
        os.link(f.name, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def load(path, group):
    require(
        path.is_file() and not path.is_symlink() and not path.stat().st_mode & 0o077,
        "expected private recovery file",
    )
    with path.open("rb") as f:
        saved, metadata, visibility = json.loads(f.readline(8192))
        require(
            saved == json.loads(json.dumps(asdict(group))) and set(metadata) == set(group.sources),
            "recovery group mismatch",
        )
        require(
            set(visibility) == set(group.sources)
            and all(v == 200 or (k == "media" and v == 404) for k, v in visibility.items()),
            "unexpected recovery visibility",
        )
        for url, custom in metadata.items():
            require(group.valid_meta(url, custom), "unexpected recovery metadata")
        data = f.read(refs.CONTENT_SHARED_MAX + 1)
    group.verify(data)
    return data, metadata, visibility


def restore(s3, group, body, metadata, urls):
    errors = []
    for url in urls:
        try:
            if source(s3, group, url, body, metadata) is None:
                put(
                    s3,
                    group.key(url),
                    body,
                    group.mime,
                    metadata[url],
                    IfMatch=etag(group.digest.encode()),
                )
                require(source(s3, group, url, body, metadata) == body, "restore failed")
        except Exception as error:
            errors.append(error)
    if errors:
        raise ExceptionGroup("incomplete recovery", errors)
    for url in urls:
        public(url, group.mime, body)


def media_reader_ready():
    r = httpx.get(
        SERVER + "/api/publications/objects/media/" + os.urandom(32).hex(),
        headers={"Cache-Control": "no-cache"},
        trust_env=False,
        timeout=10,
    )
    return (
        r.status_code == 404
        and r.headers.get(MEDIA_HEADER) == refs.CONTENT_REFERENCE_VERSION
        and "no-store" in [v.strip() for v in r.headers.get("cache-control", "").lower().split(",")]
    )


def inbound_media(s3, digests):
    # A valid URL marker has exactly 64 bytes. Direct media reuse must be paused
    # for the entire sweep; an S3 listing cannot exclude future concurrent writes.
    expected = {etag(d.encode()) for d in digests}
    protected = set()
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIX):
        for item in page.get("Contents", []):
            if item["Size"] != 64:
                continue
            tag = item.get("ETag", "")
            if re.fullmatch('"[a-f0-9]{32}"', tag) and tag not in expected:
                continue
            current = read(s3, item["Key"])
            if current is None:
                continue
            info, data = current
            if info["Metadata"].get("target-kind") == "media":
                protected.add(data.decode("ascii"))
    return protected


def compact(s3, group, *, apply=None, rollback=None, _protected=None):
    """Dry-run by default. Each action is scoped to one reviewed content digest."""
    require(apply is None or rollback is None, "conflicting operations")
    if rollback is not None:
        body, metadata, _ = load(rollback, group)
        restore(s3, group, body, metadata, group.sources)
        return {"restored": len(group.sources)}
    if apply is not None:
        require(
            refs.reader_supports_content_references(SERVER),
            "reader has not deployed content references",
        )
    resume = apply is not None and apply.exists()
    body, metadata, visibility = load(apply, group) if resume else (None, {}, {})
    direct = []
    for url in group.sources:
        data = source(s3, group, url, body, metadata)
        if data is None:
            require(resume, "unexpected prior marker")
        else:
            body = data
            direct.append(url)
        status = public(url, group.mime, body, after_write=data is None)
        require(visibility.setdefault(url, status) == status, "public visibility changed")
    exists = verify_target(s3, group, body)
    saving = (len(body) - 64) * len(direct) - (0 if exists else len(body))
    require(saving > 0 or (resume and exists and not direct), "no net saving")
    if group.kind == "shared":
        if apply is not None:
            require(media_reader_ready(), "media reader unavailable")
        if _protected is None:
            _protected = inbound_media(s3, [group.digest])
        require(group.digest not in _protected, "media already targeted by URL markers")
    if apply is None:
        return {"verified": len(direct), "candidate_bytes": saving}
    if not resume:
        save(apply, group, body, metadata, visibility)
    if not exists:
        put(
            s3,
            group.target,
            body,
            group.mime,
            {"kind": "image", "sha256": group.digest},
            IfNoneMatch="*",
        )
    require(verify_target(s3, group, body), "target unavailable")
    if group.kind == "shared":
        require(media_reader_ready(), "media reader changed during migration")
    require(refs.reader_supports_content_references(SERVER), "reader changed during migration")
    attempted = []
    try:
        for url in direct:
            require(source(s3, group, url, body, metadata) == body, "concurrent URL change")
            attempted.append(url)
            put(
                s3,
                group.key(url),
                group.digest.encode(),
                refs.REFERENCE_TYPE,
                marker(group, body),
                IfMatch=etag(body),
            )
            require(source(s3, group, url, body) is None, "marker not stored")
            require(
                public(url, group.mime, body, after_write=True) == visibility[url],
                "public visibility changed",
            )
    except Exception:
        restore(s3, group, body, metadata, attempted)
        raise
    return {"replaced": len(direct), "net_payload_bytes_saved": saving}


def run_batch(s3, groups, *, apply=None, rollback=None):
    """Bound the operator's recovery disk use and scan for inbound refs once."""
    require(1 <= len(groups) <= 128, "expected 1 to 128 content groups")
    require(len({g.kind for g in groups}) == 1, "mixed targets")
    digests = {g.digest for g in groups}
    urls = [u for g in groups for u in g.urls]
    require(len(digests) == len(groups) and len(urls) == len(set(urls)), "duplicate batch member")
    folder = apply or rollback
    if folder is not None:
        require(
            folder.is_dir() and not folder.is_symlink() and not folder.stat().st_mode & 0o077,
            "expected a private recovery directory",
        )
    protected = None
    if rollback is None and groups[0].kind == "shared":
        if apply is not None:
            require(
                media_reader_ready() and refs.reader_supports_content_references(SERVER),
                "readers unavailable",
            )
        protected = inbound_media(s3, digests)
        require(not protected.intersection(digests), "media already targeted by URL markers")
    for group in groups:
        if rollback and not (rollback / group.digest).exists():
            yield {"sha256": group.digest, "skipped": "no recovery file"}
            continue
        result = compact(
            s3,
            group,
            apply=apply / group.digest if apply else None,
            rollback=rollback / group.digest if rollback else None,
            _protected=protected,
        )
        yield {"sha256": group.digest, **result}


@contextmanager
def writer_window(root):
    # Use the running archiver's existing lock, never accidentally create a
    # fresh lock in a misspelled directory.
    with (root / "r2-images.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True, type=str)
    parser.add_argument(
        "--profile", required=True, help="Dedicated S3 profile for the publication bucket"
    )
    parser.add_argument("manifest", type=Path, help="JSON array of sha256, mime and urls groups")
    parser.add_argument("--target", required=True, choices=("image", "media", "shared"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", type=Path, metavar="RECOVERY_DIR")
    action.add_argument("--rollback", type=Path, metavar="RECOVERY_DIR")
    parser.add_argument(
        "--data-dir", type=Path, help="Existing archiver data directory for exclusive writes"
    )
    args = parser.parse_args()
    writes = args.apply or args.rollback
    if writes and not args.data_dir:
        parser.error("writes require --data-dir")
    if not re.fullmatch("[0-9a-f]{32}", args.account):
        parser.error("invalid account")
    with args.manifest.open("rb") as f:
        rows = json.load(f)
    groups = [Group(r["sha256"], r["mime"], args.target, tuple(r["urls"])) for r in rows]
    s3 = boto3.Session(profile_name=args.profile).client(
        "s3",
        endpoint_url=f"https://{args.account}.r2.cloudflarestorage.com",
        region_name="auto",
        config=Config(
            connect_timeout=5,
            read_timeout=30,
            request_checksum_calculation="when_required",
            retries={"total_max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )
    with writer_window(args.data_dir) if writes else nullcontext():
        for result in run_batch(s3, groups, apply=args.apply, rollback=args.rollback):
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
