import asyncio
import hashlib
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

from ustc_crawler.http import USER_AGENT, Fetcher
from ustc_crawler.models import FetchResponse


def _fetcher(handler, **kwargs) -> Fetcher:
    kwargs.setdefault("delay", 0)
    return Fetcher(transport=httpx.MockTransport(handler), **kwargs)


class HttpClientTests(unittest.TestCase):
    def test_default_user_agent_looks_like_a_browser(self) -> None:
        self.assertIn("Mozilla/5.0", USER_AGENT)
        self.assertIn("Chrome/", USER_AGENT)

    def test_fetcher_sends_browser_headers(self) -> None:
        fetcher = Fetcher()
        try:
            headers = fetcher.client.headers
            self.assertIn("Mozilla/5.0", headers["User-Agent"])
            self.assertIn("zh-CN", headers["Accept-Language"])
        finally:
            import asyncio

            asyncio.run(fetcher.close())


class FetchBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_download_semaphore_caps_disk_spills(self) -> None:
        active = 0
        peak = 0
        release = asyncio.Event()

        async def fake_fetch(url: str, *, max_bytes: int) -> FetchResponse:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await release.wait()
            active -= 1
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="application/pdf",
                headers={},
                body=b"",
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(lambda request: httpx.Response(200), spill_directory=temp)
            fetcher._fetch = fake_fetch
            tasks = [
                asyncio.create_task(
                    fetcher.fetch(f"https://example.test/{index}.pdf", max_bytes=40 * 1024 * 1024)
                )
                for index in range(5)
            ]
            try:
                for _ in range(10):
                    await asyncio.sleep(0)
                self.assertEqual(peak, 2)
                release.set()
                await asyncio.gather(*tasks)
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
                await fetcher.close()

    async def test_cancelled_spill_download_closes_and_removes_temporary_file(self) -> None:
        ready = asyncio.Event()
        wait_forever = asyncio.Event()
        first = b"x" * (32 * 1024 * 1024)

        async def content():
            yield first
            yield b"y"
            ready.set()
            await wait_forever.wait()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=content())

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=0)
            task = asyncio.create_task(
                fetcher.fetch("https://example.test/video.mp4", max_bytes=40 * 1024 * 1024)
            )
            try:
                await asyncio.wait_for(ready.wait(), timeout=5)
                for _ in range(100):
                    if list(Path(temp).iterdir()):
                        break
                    await asyncio.sleep(0)
                self.assertEqual(len(list(Path(temp).iterdir())), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                wait_forever.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await fetcher.close()
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_redirected_spill_keeps_final_file_for_caller(self) -> None:
        total = 32 * 1024 * 1024 + 1
        chunk = b"z" * (1024 * 1024)

        async def content():
            remaining = total
            while remaining:
                value = chunk[: min(len(chunk), remaining)]
                remaining -= len(value)
                yield value

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/redirect":
                return httpx.Response(303, headers={"location": "/download.mp4"})
            return httpx.Response(200, content=content(), headers={"content-length": str(total)})

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=0)
            response = None
            try:
                response = await fetcher.fetch("https://example.test/redirect", max_bytes=total)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.final_url, "https://example.test/download.mp4")
                self.assertTrue(Path(response.body_path).is_file())
            finally:
                await fetcher.close()
                if response and response.body_path:
                    Path(response.body_path).unlink(missing_ok=True)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_explicit_large_limit_does_not_spill_small_ordinary_response(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"ordinary")

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            try:
                response = await fetcher.fetch("https://example.test/page", max_bytes=64)
            finally:
                await fetcher.close()
            self.assertEqual(response.body, b"ordinary")
            self.assertFalse(response.body_path)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_large_download_spills_to_disk_without_building_a_body_buffer(self) -> None:
        total = 32 * 1024 * 1024 + 1
        chunk = b"v" * (1024 * 1024)

        async def content():
            remaining = total
            while remaining:
                value = chunk[: min(len(chunk), remaining)]
                remaining -= len(value)
                yield value

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=content(), headers={"content-length": str(total)})

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            response = None
            try:
                response = await fetcher.fetch("https://example.test/video.mp4", max_bytes=total)
                self.assertEqual(response.body, b"")
                self.assertTrue(response.body_path)
                path = Path(response.body_path)
                self.assertEqual(path.stat().st_size, total)
                digest = hashlib.sha256()
                with path.open("rb") as handle:
                    while data := handle.read(1024 * 1024):
                        digest.update(data)
                self.assertEqual(digest.digest_size, 32)
                self.assertEqual(digest.hexdigest(), hashlib.sha256(chunk * 32 + b"v").hexdigest())
            finally:
                await fetcher.close()
                if response and response.body_path:
                    Path(response.body_path).unlink(missing_ok=True)

    async def test_oversized_spilled_download_is_removed(self) -> None:
        total = 34 * 1024 * 1024
        chunk = b"x" * (1024 * 1024)

        async def content():
            remaining = total
            while remaining:
                value = chunk[: min(len(chunk), remaining)]
                remaining -= len(value)
                yield value

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=content())

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            try:
                response = await fetcher.fetch(
                    "https://example.test/oversized.mp4", max_bytes=33 * 1024 * 1024 + 1
                )
            finally:
                await fetcher.close()
            self.assertIn("body exceeds", response.error)
            self.assertFalse(response.body_path)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_truncated_spilled_download_is_rejected_and_removed(self) -> None:
        total = 32 * 1024 * 1024 + 1
        chunk = b"x" * (1024 * 1024)

        async def content():
            remaining = total
            while remaining:
                value = chunk[: min(len(chunk), remaining)]
                remaining -= len(value)
                yield value

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, content=content(), headers={"content-length": str(total + 1)}
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            try:
                response = await fetcher.fetch(
                    "https://example.test/truncated.mp4", max_bytes=total + 1
                )
            finally:
                await fetcher.close()
            self.assertIn("incomplete body", response.error)
            self.assertFalse(response.body_path)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_retries_on_429_then_succeeds(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            calls += 1
            if calls == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, text="ok")

        fetcher = _fetcher(handler, retries=2)
        try:
            with mock.patch("ustc_crawler.http.asyncio.sleep") as sleep:

                async def instant(_seconds):
                    return None

                sleep.side_effect = instant
                response = await fetcher.fetch("https://example.test/page")
        finally:
            await fetcher.close()

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"ok")
        self.assertEqual(calls, 2)

    async def test_retry_after_http_date_is_parsed(self) -> None:
        future = format_datetime(datetime.now(UTC) + timedelta(seconds=20))
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            calls += 1
            if calls == 1:
                return httpx.Response(503, headers={"Retry-After": future})
            return httpx.Response(200, text="ok")

        waits: list[float] = []
        fetcher = _fetcher(handler, retries=1)
        try:
            with mock.patch("ustc_crawler.http.asyncio.sleep") as sleep:

                async def record(seconds):
                    waits.append(seconds)

                sleep.side_effect = record
                response = await fetcher.fetch("https://example.test/page")
        finally:
            await fetcher.close()

        self.assertEqual(response.status, 200)
        # The HTTP-date delay must be honored (clamped to 30s), not treated as
        # an unparseable header that falls back to the 2**0 = 1s backoff.
        self.assertTrue(waits)
        self.assertGreater(waits[0], 2.0)
        self.assertLessEqual(waits[0], 30.0)

    async def test_max_bytes_truncates_body_with_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, content=b"x" * 100)

        fetcher = _fetcher(handler)
        try:
            response = await fetcher.fetch("https://example.test/big", max_bytes=10)
        finally:
            await fetcher.close()

        self.assertEqual(response.status, 200)
        self.assertIn("body exceeds", response.error)

    async def test_fetches_target_without_requesting_robots(self) -> None:
        for robots_status in (200, 403, 503, None):
            with self.subTest(robots_status=robots_status):
                calls: list[str] = []

                def handler(request):
                    calls.append(request.url.path)
                    if request.url.path == "/robots.txt":
                        if robots_status is None:
                            raise httpx.ConnectError("robots unavailable", request=request)
                        return httpx.Response(robots_status, text="User-agent: *\nDisallow: /\n")
                    return httpx.Response(200, text="page")

                fetcher = _fetcher(handler)
                try:
                    response = await fetcher.fetch("https://example.test/page")
                finally:
                    await fetcher.close()
                self.assertEqual(calls, ["/page"])
                self.assertEqual(response.status, 200)
                self.assertEqual(response.body, b"page")
                self.assertFalse(response.blocked_by_robots)

    async def test_target_access_errors_are_preserved(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                calls: list[str] = []

                def handler(request):
                    calls.append(request.url.path)
                    return httpx.Response(status)

                fetcher = _fetcher(handler)
                try:
                    response = await fetcher.fetch("https://example.test/page")
                finally:
                    await fetcher.close()
                self.assertEqual(calls, ["/page"])
                self.assertEqual(response.status, status)

    async def test_transport_error_converges_to_status_zero(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            raise httpx.ConnectError("connection refused", request=request)

        fetcher = _fetcher(handler, retries=2)
        try:
            with mock.patch("ustc_crawler.http.asyncio.sleep") as sleep:

                async def instant(_seconds):
                    return None

                sleep.side_effect = instant
                response = await fetcher.fetch("https://example.test/page")
        finally:
            await fetcher.close()

        self.assertEqual(response.status, 0)
        self.assertIn("ConnectError", response.error)
        self.assertIsNone(response.robots_reason)
        self.assertIsNone(response.robots_status)


if __name__ == "__main__":
    unittest.main()
