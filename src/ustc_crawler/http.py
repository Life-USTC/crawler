from __future__ import annotations

import asyncio
import os
import re
import tempfile
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .canonicalize import (
    LARGE_VIDEO_SOURCE_ONLY,
    MAX_ARCHIVED_VIDEO_BYTES,
    VIDEO_HEADER_BYTES,
    is_video_asset,
    video_payload,
)
from .models import FetchResponse

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
INLINE_BODY_LIMIT = 32 * 1024 * 1024
MAX_LARGE_DOWNLOADS = 2
RANGE_SIZE = 8 * 1024 * 1024
MAX_RANGE_PARTS = 256
RANGE_PART_RETRIES = 1


@dataclass(frozen=True)
class _RangeRecovery:
    final_url: str
    content_type: str
    total: int
    validator_name: str
    validator: str
    headers: dict[str, str]


def _retry_after_seconds(value: str | None) -> float:
    """Parse a Retry-After header (delay-seconds or HTTP-date), clamped to 30s."""

    if not value:
        return 0.0
    try:
        return min(max(float(value), 0.0), 30.0)
    except ValueError:
        pass
    try:
        date = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 0.0
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return min(max((date - datetime.now(UTC)).total_seconds(), 0.0), 30.0)


def _bounded_content_length(value: str, limit: int) -> int | None:
    if not value.isascii() or not value.isdigit():
        return None
    digits = value.lstrip("0") or "0"
    maximum = str(limit)
    if len(digits) > len(maximum) or (len(digits) == len(maximum) and digits > maximum):
        return limit + 1
    return int(digits)


class HostRateLimiter:
    def __init__(self, delay: float) -> None:
        self.delay = max(0.0, delay)
        self._last_request: dict[str, float] = defaultdict(float)
        self._not_before: dict[str, float] = defaultdict(float)
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, host: str) -> None:
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            while True:
                now = time.monotonic()
                wait_for = max(
                    self.delay - (now - self._last_request[host]), self._not_before[host] - now
                )
                if wait_for <= 0:
                    self._last_request[host] = now
                    return
                await asyncio.sleep(wait_for)

    def defer(self, host: str, seconds: float) -> None:
        self._not_before[host] = max(self._not_before[host], time.monotonic() + seconds)


class Fetcher:
    def __init__(
        self,
        *,
        delay: float = 1.0,
        timeout: float = 30.0,
        retries: int = 2,
        max_body_bytes: int = INLINE_BODY_LIMIT,
        user_agent: str = USER_AGENT,
        max_connections: int = 64,
        transport: httpx.AsyncBaseTransport | None = None,
        spill_directory: str | Path | None = None,
        retain_large_videos: bool = False,
    ) -> None:
        connection_limit = max(1, max_connections)
        limits = httpx.Limits(
            max_connections=connection_limit,
            max_keepalive_connections=min(connection_limit, 64),
        )
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 15.0)),
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        self.rate_limiter = HostRateLimiter(delay)
        self.retries = max(0, retries)
        self.max_body_bytes = max_body_bytes
        self.spill_directory = Path(spill_directory) if spill_directory else None
        self.retain_large_videos = retain_large_videos
        self._large_downloads = asyncio.Semaphore(MAX_LARGE_DOWNLOADS)

    async def close(self) -> None:
        await self.client.aclose()

    async def fetch(
        self, url: str, *, max_bytes: int | None = None, anonymous_direct: bool = False
    ) -> FetchResponse:
        limit = self.max_body_bytes if max_bytes is None else max_bytes
        request_options = {"anonymous_direct": True} if anonymous_direct else {}
        if self.spill_directory is not None and limit > INLINE_BODY_LIMIT:
            async with self._large_downloads:
                return await self._fetch(url, max_bytes=limit, **request_options)
        return await self._fetch(url, max_bytes=limit, **request_options)

    @asynccontextmanager
    async def _get(self, url: str, *, anonymous_direct: bool) -> AsyncIterator[httpx.Response]:
        if not anonymous_direct:
            async with self.client.stream("GET", url) as response:
                yield response
            return

        request = self.client.build_request("GET", url)
        request.headers.pop("Cookie", None)
        request.headers.pop("Authorization", None)
        response = await self.client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            yield response
        finally:
            await response.aclose()

    async def _fetch(
        self, url: str, *, max_bytes: int, anonymous_direct: bool = False
    ) -> FetchResponse:
        host = (urlsplit(url).hostname or "").lower()
        last_error = ""
        for attempt in range(self.retries + 1):
            await self.rate_limiter.wait(host)
            temporary: Path | None = None
            stream = None
            keep_temporary = False
            recovery: _RangeRecovery | None = None
            retry_full = False
            recover_ranges = False
            failure: FetchResponse | None = None
            try:
                async with self._get(url, anonymous_direct=anonymous_direct) as response:
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if anonymous_direct and 300 <= response.status_code < 400:
                        return FetchResponse(
                            requested_url=url,
                            final_url=str(response.url),
                            status=response.status_code,
                            content_type=content_type,
                            headers={},
                            body=b"",
                            error="direct document request returned a redirect",
                        )
                    if response.status_code == 429:
                        cooldown = _retry_after_seconds(response.headers.get("retry-after"))
                        if cooldown:
                            self.rate_limiter.defer(host, cooldown)
                    if response.status_code in {429, 500, 502, 503, 504} and attempt < self.retries:
                        wait_for = _retry_after_seconds(response.headers.get("retry-after"))
                        await asyncio.sleep(wait_for or 2**attempt)
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    limit = max_bytes
                    video_policy = self.retain_large_videos and response.status_code == 200
                    video = video_policy and (
                        is_video_asset(url, content_type)
                        or is_video_asset(str(response.url), content_type)
                    )
                    if video:
                        limit = min(limit, MAX_ARCHIVED_VIDEO_BYTES)
                    content_length = response.headers.get("content-length", "")
                    content_encoded = response.headers.get("content-encoding", "identity").lower()
                    expected_size = (
                        _bounded_content_length(content_length, limit)
                        if content_encoded in {"", "identity"}
                        else None
                    )

                    def exceeded_limit() -> FetchResponse:
                        return FetchResponse(
                            requested_url=url,
                            final_url=str(response.url),
                            status=response.status_code,
                            content_type=content_type,
                            headers=dict(response.headers),
                            body=b"" if video or temporary else b"".join(chunks),
                            error=(
                                LARGE_VIDEO_SOURCE_ONLY
                                if video and limit == MAX_ARCHIVED_VIDEO_BYTES
                                else f"body exceeds {limit} bytes"
                            ),
                        )

                    if expected_size is not None and expected_size > limit:
                        return exceeded_limit()
                    probe_video = (
                        video_policy
                        and not video
                        and max_bytes >= MAX_ARCHIVED_VIDEO_BYTES
                        and (expected_size is None or expected_size > MAX_ARCHIVED_VIDEO_BYTES)
                    )
                    if not anonymous_direct:
                        recovery = self._range_recovery_candidate(
                            response, content_type, expected_size, limit
                        )
                    async for chunk in response.aiter_bytes(
                        chunk_size=VIDEO_HEADER_BYTES if probe_video else None
                    ):
                        if probe_video:
                            probe_video = False
                            if video_payload(chunk):
                                video = True
                                limit = min(limit, MAX_ARCHIVED_VIDEO_BYTES)
                                recovery = None
                        size += len(chunk)
                        if size > limit or (
                            video and expected_size is not None and expected_size > limit
                        ):
                            return exceeded_limit()
                        if stream is None and self.spill_directory and size > INLINE_BODY_LIMIT:
                            self.spill_directory.mkdir(parents=True, exist_ok=True)
                            fd, name = tempfile.mkstemp(
                                prefix="download-", dir=self.spill_directory
                            )
                            temporary = Path(name)
                            try:
                                stream = os.fdopen(fd, "wb")
                            except BaseException:
                                os.close(fd)
                                raise
                            for buffered_chunk in chunks:
                                await _write_file(stream, buffered_chunk)
                            chunks.clear()
                        if stream is None:
                            chunks.append(chunk)
                        else:
                            await _write_file(stream, chunk)
                    if expected_size is not None and size != expected_size:
                        if recovery is not None and attempt < self.retries:
                            retry_full = True
                        elif recovery is not None:
                            recover_ranges = True
                        else:
                            failure = FetchResponse(
                                requested_url=url,
                                final_url=str(response.url),
                                status=response.status_code,
                                content_type=content_type,
                                headers=dict(response.headers),
                                body=b"" if temporary else b"".join(chunks),
                                error=f"incomplete body: expected {expected_size}, received {size}",
                            )
                    else:
                        if stream is not None:
                            await _flush_file(stream)
                            keep_temporary = True
                        return FetchResponse(
                            requested_url=url,
                            final_url=str(response.url),
                            status=response.status_code,
                            content_type=content_type,
                            headers=dict(response.headers),
                            body=b"" if temporary else b"".join(chunks),
                            body_path=str(temporary) if temporary else "",
                        )
            except httpx.TransportError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                retry_full = attempt < self.retries
                recover_ranges = recovery is not None and not retry_full
            except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
                retry_full = recover_ranges = False
                last_error = f"{type(exc).__name__}: {exc}"
            finally:
                await _cleanup_download(stream, temporary, keep=keep_temporary)

            if recover_ranges and recovery is not None:
                return await self._recover_ranges(url, recovery, limit)
            if retry_full:
                await asyncio.sleep(2**attempt)
                continue
            if failure is not None:
                return failure
            if last_error:
                return FetchResponse(
                    requested_url=url,
                    final_url=recovery.final_url if recovery else url,
                    status=0,
                    content_type=recovery.content_type if recovery else "",
                    headers=recovery.headers if recovery else {},
                    body=b"",
                    error=last_error,
                )
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status=0,
            content_type="",
            headers={},
            body=b"",
            error=last_error or "request failed",
        )

    def _range_recovery_candidate(
        self,
        response: httpx.Response,
        content_type: str,
        expected_size: int | None,
        limit: int,
    ) -> _RangeRecovery | None:
        if (
            self.spill_directory is None
            or response.status_code != 200
            or expected_size is None
            or not INLINE_BODY_LIMIT < expected_size <= limit
        ):
            return None
        final_url = str(response.url)
        parts = urlsplit(final_url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or not content_type
        ):
            return None
        etag = response.headers.get("etag", "").strip()
        if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag):
            validator_name, validator = "etag", etag
        else:
            last_modified = response.headers.get("last-modified", "").strip()
            try:
                parsed = parsedate_to_datetime(last_modified)
            except (TypeError, ValueError, OverflowError):
                return None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            validator_name, validator = "last-modified", last_modified
        return _RangeRecovery(
            final_url=final_url,
            content_type=content_type,
            total=expected_size,
            validator_name=validator_name,
            validator=validator,
            headers=dict(response.headers),
        )

    async def _recover_ranges(
        self, requested_url: str, recovery: _RangeRecovery, limit: int
    ) -> FetchResponse:
        failure_status = 0
        failure = "range recovery failed"
        parts = (recovery.total + RANGE_SIZE - 1) // RANGE_SIZE
        host = (urlsplit(recovery.final_url).hostname or "").lower()
        if (
            not host
            or self.spill_directory is None
            or parts > MAX_RANGE_PARTS
            or recovery.total > limit
        ):
            return self._range_failure(
                requested_url, recovery, 0, "range recovery exceeds its bounded limits"
            )

        try:
            self.spill_directory.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="download-", dir=self.spill_directory)
            temporary = Path(name)
            try:
                stream = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                temporary.unlink(missing_ok=True)
                raise
        except OSError as exc:
            return self._range_failure(requested_url, recovery, 0, f"{type(exc).__name__}: {exc}")

        keep_temporary = False
        try:
            for start in range(0, recovery.total, RANGE_SIZE):
                end = min(start + RANGE_SIZE, recovery.total) - 1
                part_size = end - start + 1
                part_headers = {
                    "Range": f"bytes={start}-{end}",
                    "If-Range": recovery.validator,
                    "Accept-Encoding": "identity",
                }
                received = False
                probe_video = (
                    self.retain_large_videos
                    and start == 0
                    and recovery.total > MAX_ARCHIVED_VIDEO_BYTES
                )
                for part_attempt in range(RANGE_PART_RETRIES + 1):
                    await self.rate_limiter.wait(host)
                    payload = bytearray()
                    try:
                        async with self.client.stream(
                            "GET",
                            recovery.final_url,
                            headers=part_headers,
                            follow_redirects=False,
                        ) as response:
                            failure_status = response.status_code
                            if response.status_code == 429:
                                cooldown = _retry_after_seconds(response.headers.get("retry-after"))
                                if cooldown:
                                    self.rate_limiter.defer(host, cooldown)
                            if (
                                response.status_code in {500, 502, 503, 504}
                                and part_attempt < RANGE_PART_RETRIES
                            ):
                                cooldown = _retry_after_seconds(response.headers.get("retry-after"))
                                if cooldown:
                                    self.rate_limiter.defer(host, cooldown)
                                await asyncio.sleep(cooldown or 2**part_attempt)
                                continue
                            failure = _range_response_error(
                                response, recovery, start, end, part_size
                            )
                            if failure:
                                return self._range_failure(
                                    requested_url, recovery, failure_status, failure
                                )
                            async for chunk in response.aiter_bytes(
                                chunk_size=VIDEO_HEADER_BYTES if probe_video else None
                            ):
                                if len(payload) + len(chunk) > part_size:
                                    failure = "range recovery part exceeded its declared length"
                                    return self._range_failure(
                                        requested_url, recovery, failure_status, failure
                                    )
                                if probe_video and not payload and video_payload(chunk):
                                    return self._range_failure(
                                        requested_url,
                                        recovery,
                                        failure_status,
                                        LARGE_VIDEO_SOURCE_ONLY,
                                    )
                                payload.extend(chunk)
                        if len(payload) != part_size:
                            failure = "range recovery part was incomplete"
                            return self._range_failure(
                                requested_url, recovery, failure_status, failure
                            )
                        await _write_file(stream, bytes(payload))
                        received = True
                        break
                    except httpx.TransportError as exc:
                        failure = f"{type(exc).__name__}: {exc}"
                        if part_attempt < RANGE_PART_RETRIES:
                            await asyncio.sleep(2**part_attempt)
                    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
                        return self._range_failure(
                            requested_url,
                            recovery,
                            failure_status,
                            f"{type(exc).__name__}: {exc}",
                        )
                if not received:
                    return self._range_failure(requested_url, recovery, failure_status, failure)
            await _flush_file(stream)
            keep_temporary = True
            headers = dict(recovery.headers)
            headers["content-length"] = str(recovery.total)
            return FetchResponse(
                requested_url=requested_url,
                final_url=recovery.final_url,
                status=200,
                content_type=recovery.content_type,
                headers=headers,
                body=b"",
                body_path=str(temporary),
            )
        except OSError as exc:
            return self._range_failure(
                requested_url, recovery, failure_status, f"{type(exc).__name__}: {exc}"
            )
        finally:
            await _cleanup_download(stream, temporary, keep=keep_temporary)

    @staticmethod
    def _range_failure(
        requested_url: str, recovery: _RangeRecovery, status: int, error: str
    ) -> FetchResponse:
        return FetchResponse(
            requested_url=requested_url,
            final_url=recovery.final_url,
            status=status,
            content_type=recovery.content_type,
            headers=recovery.headers,
            body=b"",
            error=error,
        )


def _range_response_error(
    response: httpx.Response,
    recovery: _RangeRecovery,
    start: int,
    end: int,
    part_size: int,
) -> str:
    if response.status_code != 206:
        return f"range recovery expected 206, got {response.status_code}"
    if str(response.url) != recovery.final_url:
        return "range recovery URL changed"
    if response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
        return "range recovery returned an encoded body"
    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != recovery.content_type:
        return "range recovery content type changed"
    if response.headers.get(recovery.validator_name, "").strip() != recovery.validator:
        return "range recovery validator changed"
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""))
    if not match or match.groups() != (str(start), str(end), str(recovery.total)):
        return "range recovery Content-Range did not match the requested part"
    if response.headers.get("content-length", "") != str(part_size):
        return "range recovery Content-Length did not match the requested part"
    return ""


async def _write_file(stream, chunk: bytes) -> None:
    task = asyncio.create_task(asyncio.to_thread(stream.write, chunk))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def _flush_file(stream) -> None:
    def flush_and_sync() -> None:
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()

    task = asyncio.create_task(asyncio.to_thread(flush_and_sync))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def _cleanup_download(stream, temporary: Path | None, *, keep: bool) -> None:
    def close_and_remove() -> None:
        try:
            if stream is not None and not stream.closed:
                stream.close()
        finally:
            if temporary is not None and not keep:
                temporary.unlink(missing_ok=True)

    task = asyncio.create_task(asyncio.to_thread(close_and_remove))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
