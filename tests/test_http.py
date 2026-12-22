import asyncio
import hashlib
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

from ustc_crawler.canonicalize import LARGE_VIDEO_SOURCE_ONLY, MAX_ARCHIVED_VIDEO_BYTES
from ustc_crawler.http import INLINE_BODY_LIMIT, RANGE_SIZE, USER_AGENT, Fetcher, _RangeRecovery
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
    async def test_crawler_video_policy_stops_at_headers_or_a_bounded_probe(self) -> None:
        video_head = b"\0\0\0\x18ftypisom\0\0\0\0isomavc1"
        for url, media_type, body, expected_reads in (
            ("https://example.test/movie.mp4", "application/octet-stream", video_head, 0),
            ("https://example.test/opaque", "video/mp4", video_head, 0),
            ("https://example.test/mislabeled.pdf", "application/pdf", video_head, 1),
        ):
            read = []

            class Transfer(httpx.AsyncByteStream):
                async def __aiter__(self):
                    read.append(1)
                    yield body.ljust(65536, b"\0")
                    raise AssertionError("video bytes beyond the probe were requested")

            def handler(request: httpx.Request) -> httpx.Response:
                self.assertNotIn("range", request.headers)
                return httpx.Response(
                    200,
                    stream=Transfer(),
                    headers={
                        "Content-Type": media_type,
                        "Content-Length": str(MAX_ARCHIVED_VIDEO_BYTES + 1),
                        "ETag": '"stable"',
                    },
                )

            with self.subTest(url=url), TemporaryDirectory() as temp:
                fetcher = _fetcher(handler, spill_directory=temp, retain_large_videos=True)
                try:
                    result = await fetcher.fetch(url, max_bytes=2**31 - 1)
                    self.assertEqual(result.error, LARGE_VIDEO_SOURCE_ONLY)
                    self.assertEqual(result.body, b"")
                    self.assertFalse(result.body_path)
                    self.assertEqual(len(read), expected_reads)
                    self.assertFalse(list(Path(temp).iterdir()))
                finally:
                    await fetcher.close()

    async def test_unmeasured_video_limit_is_inclusive_and_large_pdf_still_spills(self) -> None:
        for url, head, size, expected in (
            ("/video.mp4", b"\0\0\0\x18ftypisom\0\0\0\0isomavc1", MAX_ARCHIVED_VIDEO_BYTES, ""),
            ("/opaque", b"RIFF\0\0\0\0AVI ", MAX_ARCHIVED_VIDEO_BYTES + 1, LARGE_VIDEO_SOURCE_ONLY),
            ("/opaque", b"%PDF-1.7\n", MAX_ARCHIVED_VIDEO_BYTES + 1, ""),
        ):

            class Transfer(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield head
                    block = b"\0" * 65536
                    for sent in range(len(head), size, len(block)):
                        yield block[: size - sent]

            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200, stream=Transfer(), headers={"Content-Type": "application/octet-stream"}
                )

            with self.subTest(url=url, size=size, expected=expected), TemporaryDirectory() as temp:
                fetcher = _fetcher(handler, spill_directory=temp, retain_large_videos=True)
                try:
                    result = await fetcher.fetch("https://example.test" + url, max_bytes=2**31 - 1)
                    self.assertEqual(result.error, expected)
                    if expected:
                        self.assertFalse(list(Path(temp).iterdir()))
                    elif size > MAX_ARCHIVED_VIDEO_BYTES:
                        self.assertEqual(Path(result.body_path).stat().st_size, size)
                    else:
                        self.assertEqual(len(result.body), size)
                finally:
                    await fetcher.close()

    async def test_range_recovery_stops_after_identifying_generic_large_video(self) -> None:
        total = MAX_ARCHIVED_VIDEO_BYTES + 1
        requests = []

        class Initial(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"\0\0"
                raise httpx.RemoteProtocolError("interrupted before the video probe")

        class FirstRange(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"\0\0\0\x18ftypisom\0\0\0\0isomavc1".ljust(65536, b"\0")
                raise AssertionError("the rest of the video range must not be read")

        def handler(request: httpx.Request) -> httpx.Response:
            requested_range = request.headers.get("range")
            requests.append(requested_range)
            headers = {"Content-Type": "application/pdf", "ETag": '"stable"'}
            if not requested_range:
                return httpx.Response(
                    200, stream=Initial(), headers={**headers, "Content-Length": str(total)}
                )
            return httpx.Response(
                206,
                stream=FirstRange(),
                headers={
                    **headers,
                    "Content-Length": str(RANGE_SIZE),
                    "Content-Range": f"bytes 0-{RANGE_SIZE - 1}/{total}",
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retain_large_videos=True, retries=0)
            try:
                result = await fetcher.fetch("https://example.test/mislabeled.pdf", max_bytes=total)
                self.assertEqual(result.error, LARGE_VIDEO_SOURCE_ONLY)
                self.assertEqual(requests, [None, f"bytes=0-{RANGE_SIZE - 1}"])
                self.assertFalse(list(Path(temp).iterdir()))
            finally:
                await fetcher.close()

    async def test_interrupted_large_identity_download_resumes_with_validated_ranges(self) -> None:
        total = INLINE_BODY_LIMIT + 512
        body = b"%PDF-1.7\n" + b"x" * (total - len(b"%PDF-1.7\n"))
        validator = '"mba-version-1"'
        full_requests = 0
        ranges: list[tuple[str, str]] = []
        part_attempts: dict[str, int] = {}

        class InterruptedBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield body[: INLINE_BODY_LIMIT + 128]
                raise httpx.RemoteProtocolError("simulated disconnect")

            async def aclose(self) -> None:
                return None

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal full_requests
            if "range" not in request.headers:
                full_requests += 1
                return httpx.Response(
                    200,
                    stream=InterruptedBody(),
                    headers={
                        "content-type": "application/pdf",
                        "content-length": str(total),
                        "etag": validator,
                    },
                )
            requested_range = request.headers["range"]
            ranges.append((requested_range, request.headers.get("if-range", "")))
            start, end = map(int, requested_range.removeprefix("bytes=").split("-"))
            part_attempts[requested_range] = part_attempts.get(requested_range, 0) + 1
            part_size = end - start + 1
            response_headers = {
                "content-type": "application/pdf",
                "content-length": str(part_size),
                "content-range": f"bytes {start}-{end}/{total}",
                "etag": validator,
            }
            if (
                requested_range == f"bytes=0-{RANGE_SIZE - 1}"
                and part_attempts[requested_range] == 1
            ):

                class InterruptedPart(httpx.AsyncByteStream):
                    async def __aiter__(self):
                        raise httpx.ReadError("simulated part interruption")
                        yield b""

                    async def aclose(self) -> None:
                        return None

                return httpx.Response(206, stream=InterruptedPart(), headers=response_headers)
            payload = body[start : end + 1]
            return httpx.Response(
                206,
                content=payload,
                headers=response_headers,
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=1)
            response = None
            try:
                response = await fetcher.fetch("https://example.test/mba.pdf", max_bytes=total)
                self.assertEqual(response.status, 200)
                self.assertFalse(response.error)
                self.assertEqual(full_requests, 2)
                expected_ranges = [
                    f"bytes={start}-{min(start + RANGE_SIZE, total) - 1}"
                    for start in range(0, total, RANGE_SIZE)
                ]
                self.assertEqual(
                    [item[0] for item in ranges], [expected_ranges[0], *expected_ranges]
                )
                self.assertTrue(all(item[1] == validator for item in ranges))
                recovered = Path(response.body_path)
                self.assertEqual(recovered.stat().st_size, total)
                digest = hashlib.sha256()
                with recovered.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
                self.assertEqual(digest.digest(), hashlib.sha256(body).digest())
            finally:
                await fetcher.close()
                if response and response.body_path:
                    Path(response.body_path).unlink(missing_ok=True)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_range_recovery_rejects_changed_or_untrusted_responses(self) -> None:
        total = INLINE_BODY_LIMIT + 8
        cases = (
            "wrong-range",
            "wrong-total",
            "wrong-part-length",
            "wrong-validator",
            "changed-type",
            "encoded",
            "ignored-range",
            "access-denied",
            "redirect",
            "huge-range-number",
        )
        for case in cases:
            with self.subTest(case=case), TemporaryDirectory() as temp:
                range_requests: list[httpx.Request] = []

                def handler(request: httpx.Request) -> httpx.Response:
                    if "range" not in request.headers:
                        return httpx.Response(
                            200,
                            content=b"short",
                            headers={
                                "content-type": "application/pdf",
                                "content-length": str(total),
                                "etag": '"stable"',
                            },
                        )
                    range_requests.append(request)
                    status = {
                        "ignored-range": 200,
                        "access-denied": 403,
                        "redirect": 302,
                    }.get(case, 206)
                    content_range = f"bytes 0-{RANGE_SIZE - 1}/{total}"
                    response_type = "application/pdf"
                    etag = '"stable"'
                    encoding = "identity"
                    if case == "wrong-range":
                        content_range = f"bytes 1-{RANGE_SIZE}/{total}"
                    elif case == "wrong-validator":
                        etag = '"other"'
                    elif case == "changed-type":
                        response_type = "application/octet-stream"
                    elif case == "encoded":
                        encoding = "gzip"
                    elif case == "huge-range-number":
                        content_range = f"bytes 0-{'9' * 5000}/{total}"
                    elif case == "wrong-total":
                        content_range = f"bytes 0-{RANGE_SIZE - 1}/{total + 1}"
                    part_length = (
                        str(RANGE_SIZE + 1) if case == "wrong-part-length" else str(RANGE_SIZE)
                    )
                    headers = {
                        "content-type": response_type,
                        "content-length": part_length,
                        "content-range": content_range,
                        "etag": etag,
                    }
                    if encoding != "identity":
                        headers["content-encoding"] = encoding
                    if status == 302:
                        headers["location"] = "/elsewhere.pdf"
                    return httpx.Response(status, content=b"x", headers=headers)

                fetcher = _fetcher(handler, spill_directory=temp, retries=0)
                try:
                    result = await fetcher.fetch(
                        "https://example.test/document.pdf", max_bytes=total
                    )
                    self.assertTrue(result.error)
                    self.assertEqual(len(range_requests), 1)
                    self.assertEqual(range_requests[0].url.host, "example.test")
                finally:
                    await fetcher.close()
                self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_cancellation_during_range_recovery_removes_partial_file(self) -> None:
        total = INLINE_BODY_LIMIT + 1
        range_started = asyncio.Event()
        release = asyncio.Event()

        class HangingRange(httpx.AsyncByteStream):
            async def __aiter__(self):
                range_started.set()
                await release.wait()
                yield b"x"

            async def aclose(self) -> None:
                return None

        def handler(request: httpx.Request) -> httpx.Response:
            if "range" not in request.headers:
                return httpx.Response(
                    200,
                    content=b"short",
                    headers={
                        "content-type": "application/pdf",
                        "content-length": str(total),
                        "etag": '"stable"',
                    },
                )
            return httpx.Response(
                206,
                stream=HangingRange(),
                headers={
                    "content-type": "application/pdf",
                    "content-length": str(RANGE_SIZE),
                    "content-range": f"bytes 0-{RANGE_SIZE - 1}/{total}",
                    "etag": '"stable"',
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=0)
            task = asyncio.create_task(
                fetcher.fetch("https://example.test/cancel.pdf", max_bytes=total)
            )
            try:
                await asyncio.wait_for(range_started.wait(), timeout=5)
                self.assertEqual(len(list(Path(temp).iterdir())), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await fetcher.close()
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_known_oversize_response_does_not_start_range_recovery(self) -> None:
        calls: list[httpx.Request] = []
        total = INLINE_BODY_LIMIT + 1

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/pdf",
                    "content-length": str(total),
                    "etag": '"stable"',
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=2)
            try:
                response = await fetcher.fetch(
                    "https://example.test/too-large.pdf", max_bytes=INLINE_BODY_LIMIT
                )
            finally:
                await fetcher.close()
            self.assertIn("body exceeds", response.error)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("range", calls[0].headers)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_huge_content_length_is_rejected_without_integer_conversion(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/pdf",
                    "content-length": "9" * 5000,
                    "etag": '"stable"',
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=2)
            try:
                response = await fetcher.fetch(
                    "https://example.test/huge-length.pdf",
                    max_bytes=INLINE_BODY_LIMIT * 64,
                )
            finally:
                await fetcher.close()
            self.assertIn("body exceeds", response.error)
            self.assertEqual(calls, 1)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_local_spill_write_error_does_not_retry_or_range_replay(self) -> None:
        total = INLINE_BODY_LIMIT + 1
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200,
                content=b"x" * total,
                headers={
                    "content-type": "application/pdf",
                    "content-length": str(total),
                    "etag": '"stable"',
                },
            )

        async def fail_write(stream, chunk):
            raise OSError("disk full")

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=2)
            with mock.patch("ustc_crawler.http._write_file", side_effect=fail_write):
                try:
                    response = await fetcher.fetch(
                        "https://example.test/disk-error.pdf", max_bytes=total
                    )
                finally:
                    await fetcher.close()
            self.assertIn("disk full", response.error)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("range", calls[0].headers)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_nontransport_http_errors_are_returned_without_retry(self) -> None:
        for error_type in (httpx.DecodingError, httpx.TooManyRedirects):
            with self.subTest(error_type=error_type.__name__):
                calls = 0

                def handler(request: httpx.Request) -> httpx.Response:
                    nonlocal calls
                    calls += 1
                    raise error_type("invalid response")

                fetcher = _fetcher(handler, retries=2)
                try:
                    response = await fetcher.fetch("https://example.test/file")
                finally:
                    await fetcher.close()
                self.assertEqual(response.status, 0)
                self.assertIn(error_type.__name__, response.error)
                self.assertEqual(calls, 1)

    async def test_nontransport_http_error_during_range_is_returned_without_retry(self) -> None:
        calls = 0

        class InvalidBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise httpx.DecodingError("invalid body")
                yield b""

            async def aclose(self) -> None:
                return None

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                206,
                stream=InvalidBody(),
                headers={
                    "content-type": "application/pdf",
                    "content-length": "1",
                    "content-range": "bytes 0-0/1",
                    "etag": '"stable"',
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            try:
                response = await fetcher._recover_ranges(
                    "https://example.test/file.pdf",
                    _RangeRecovery(
                        "https://example.test/file.pdf",
                        "application/pdf",
                        1,
                        "etag",
                        '"stable"',
                        {},
                    ),
                    1,
                )
                self.assertEqual(response.status, 206)
                self.assertIn("DecodingError", response.error)
                self.assertEqual(calls, 1)
            finally:
                await fetcher.close()
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_range_spill_setup_errors_return_fetch_responses(self) -> None:
        recovery = _RangeRecovery(
            "https://example.test/file.pdf", "application/pdf", 1, "etag", '"stable"', {}
        )
        with TemporaryDirectory() as temp:
            blocked_directory = Path(temp) / "file"
            blocked_directory.write_text("not a directory")
            fetcher = _fetcher(
                lambda request: httpx.Response(200), spill_directory=blocked_directory
            )
            try:
                response = await fetcher._recover_ranges(recovery.final_url, recovery, 1)
            finally:
                await fetcher.close()
            self.assertIn("FileExistsError", response.error)

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(lambda request: httpx.Response(200), spill_directory=temp)
            try:
                with mock.patch(
                    "ustc_crawler.http.tempfile.mkstemp", side_effect=OSError("no space")
                ):
                    response = await fetcher._recover_ranges(recovery.final_url, recovery, 1)
            finally:
                await fetcher.close()
            self.assertIn("no space", response.error)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_large_incomplete_response_without_validator_is_not_retried_by_range(
        self,
    ) -> None:
        total = INLINE_BODY_LIMIT + 1
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200,
                content=b"short",
                headers={"content-type": "application/pdf", "content-length": str(total)},
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=2)
            try:
                response = await fetcher.fetch(
                    "https://example.test/no-validator.pdf", max_bytes=total
                )
            finally:
                await fetcher.close()
            self.assertIn("incomplete body", response.error)
            self.assertEqual(len(calls), 1)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_range_429_honors_retry_after_without_retrying_the_denial(self) -> None:
        total = INLINE_BODY_LIMIT + 1
        range_requests = 0
        second_request_at = 0.0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal range_requests, second_request_at
            if request.url.path == "/next":
                second_request_at = asyncio.get_running_loop().time()
                return httpx.Response(200, text="ok")
            if "range" in request.headers:
                range_requests += 1
                return httpx.Response(429, headers={"retry-after": "0.02"})
            return httpx.Response(
                200,
                content=b"short",
                headers={
                    "content-type": "application/pdf",
                    "content-length": str(total),
                    "etag": '"stable"',
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp, retries=3)
            try:
                rejected = await fetcher.fetch("https://example.test/file.pdf", max_bytes=total)
                first_returned_at = asyncio.get_running_loop().time()
                self.assertEqual(rejected.status, 429)
                self.assertEqual(range_requests, 1)
                next_response = await fetcher.fetch("https://example.test/next")
                self.assertEqual(next_response.body, b"ok")
                self.assertGreaterEqual(second_request_at - first_returned_at, 0.015)
            finally:
                await fetcher.close()
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_last_modified_is_used_when_no_strong_etag_exists(self) -> None:
        total = INLINE_BODY_LIMIT + 1
        url = "https://example.test/file.pdf"
        validator = "Wed, 21 Oct 2015 07:28:00 GMT"
        with TemporaryDirectory() as temp:
            fetcher = _fetcher(lambda request: httpx.Response(200), spill_directory=temp)
            response = httpx.Response(
                200,
                request=httpx.Request("GET", url),
                headers={
                    "content-type": "application/pdf",
                    "content-length": str(total),
                    "last-modified": validator,
                },
            )
            candidate = fetcher._range_recovery_candidate(response, "application/pdf", total, total)
            await fetcher.close()
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.validator_name, "last-modified")
        self.assertEqual(candidate.validator, validator)

    async def test_last_modified_validator_is_sent_on_every_range_request(self) -> None:
        url = "https://example.test/file.pdf"
        validator = "Wed, 21 Oct 2015 07:28:00 GMT"
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("if-range", ""))
            return httpx.Response(
                206,
                content=b"x",
                headers={
                    "content-type": "application/pdf",
                    "content-length": "1",
                    "content-range": "bytes 0-0/1",
                    "last-modified": validator,
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            result = await fetcher._recover_ranges(
                url,
                _RangeRecovery(
                    url,
                    "application/pdf",
                    1,
                    "last-modified",
                    validator,
                    {"last-modified": validator},
                ),
                1,
            )
            try:
                self.assertEqual(result.status, 200)
                self.assertEqual(seen, [validator])
                self.assertEqual(Path(result.body_path).read_bytes(), b"x")
            finally:
                await fetcher.close()
                if result.body_path:
                    Path(result.body_path).unlink(missing_ok=True)

    async def test_range_5xx_uses_one_bounded_retry(self) -> None:
        url = "https://example.test/file.pdf"
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, headers={"retry-after": "0"})
            return httpx.Response(
                206,
                content=b"x",
                headers={
                    "content-type": "application/pdf",
                    "content-length": "1",
                    "content-range": "bytes 0-0/1",
                    "etag": '"stable"',
                },
            )

        with TemporaryDirectory() as temp:
            fetcher = _fetcher(handler, spill_directory=temp)
            result = await fetcher._recover_ranges(
                url,
                _RangeRecovery(url, "application/pdf", 1, "etag", '"stable"', {}),
                1,
            )
            try:
                self.assertEqual(result.status, 200)
                self.assertEqual(attempts, 2)
                self.assertEqual(Path(result.body_path).read_bytes(), b"x")
            finally:
                await fetcher.close()
                if result.body_path:
                    Path(result.body_path).unlink(missing_ok=True)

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
