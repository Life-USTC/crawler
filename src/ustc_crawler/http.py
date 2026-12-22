from __future__ import annotations

import asyncio
import os
import tempfile
import time
from collections import defaultdict
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .models import FetchResponse

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
INLINE_BODY_LIMIT = 32 * 1024 * 1024
MAX_LARGE_DOWNLOADS = 2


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


class HostRateLimiter:
    def __init__(self, delay: float) -> None:
        self.delay = max(0.0, delay)
        self._last_request: dict[str, float] = defaultdict(float)
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, host: str) -> None:
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            wait_for = self.delay - (now - self._last_request[host])
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._last_request[host] = time.monotonic()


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
        self._large_downloads = asyncio.Semaphore(MAX_LARGE_DOWNLOADS)

    async def close(self) -> None:
        await self.client.aclose()

    async def fetch(self, url: str, *, max_bytes: int | None = None) -> FetchResponse:
        limit = self.max_body_bytes if max_bytes is None else max_bytes
        if self.spill_directory is not None and limit > INLINE_BODY_LIMIT:
            async with self._large_downloads:
                return await self._fetch(url, max_bytes=limit)
        return await self._fetch(url, max_bytes=limit)

    async def _fetch(self, url: str, *, max_bytes: int) -> FetchResponse:
        host = (urlsplit(url).hostname or "").lower()
        limit = max_bytes
        last_error = ""
        for attempt in range(self.retries + 1):
            await self.rate_limiter.wait(host)
            temporary: Path | None = None
            stream = None
            keep_temporary = False
            try:
                async with self.client.stream("GET", url) as response:
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if response.status_code in {429, 500, 502, 503, 504} and attempt < self.retries:
                        wait_for = _retry_after_seconds(response.headers.get("retry-after"))
                        await asyncio.sleep(wait_for or 2**attempt)
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    content_length = response.headers.get("content-length", "")
                    content_encoded = response.headers.get("content-encoding", "identity").lower()
                    expected_size = (
                        int(content_length)
                        if content_length.isdigit() and content_encoded in {"", "identity"}
                        else None
                    )
                    if expected_size is not None and expected_size > limit:
                        return FetchResponse(
                            requested_url=url,
                            final_url=str(response.url),
                            status=response.status_code,
                            content_type=content_type,
                            headers=dict(response.headers),
                            body=b"",
                            error=f"body exceeds {limit} bytes",
                        )
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > limit:
                            return FetchResponse(
                                requested_url=url,
                                final_url=str(response.url),
                                status=response.status_code,
                                content_type=content_type,
                                headers=dict(response.headers),
                                body=b"" if temporary else b"".join(chunks),
                                error=f"body exceeds {limit} bytes",
                            )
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
                        return FetchResponse(
                            requested_url=url,
                            final_url=str(response.url),
                            status=response.status_code,
                            content_type=content_type,
                            headers=dict(response.headers),
                            body=b"" if temporary else b"".join(chunks),
                            error=f"incomplete body: expected {expected_size}, received {size}",
                        )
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
            except (httpx.HTTPError, UnicodeError, OSError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < self.retries:
                    await asyncio.sleep(2**attempt)
            finally:
                await _cleanup_download(stream, temporary, keep=keep_temporary)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status=0,
            content_type="",
            headers={},
            body=b"",
            error=last_error or "request failed",
        )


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
