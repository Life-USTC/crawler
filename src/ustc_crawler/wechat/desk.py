"""A loopback browser for reviewing per-account coverage and importing public exports."""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .archive import accounts_in, inventory, open_archive
from .feeds import LIMIT_BYTES
from .files import import_file, rss_bytes
from .records import account_id, date_string


class Desk(ThreadingHTTPServer):
    def __init__(self, archive: Path, port: int):
        self.archive = archive
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    server: Desk

    def log_message(self, *args) -> None:
        # The browser may send an article URL as a query or a referrer.
        pass

    def reply(self, code: int, body: bytes, kind: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def result(self, data: object, status: int = 200) -> None:
        self.reply(status, json.dumps(data, ensure_ascii=False).encode(), "application/json")

    def do_GET(self) -> None:
        if self.headers.get("Host") != self.server.host:
            return self.result({"error": "local_only"}, 403)
        try:
            url = urlsplit(self.path)
            if url.path == "/robots.txt":
                return self.reply(200, b"User-agent: *\nAllow: /\n", "text/plain")
            if url.path in {"/", "/desk.js"}:
                page = url.path == "/"
                file = "desk.html" if page else "desk.js"
                return self.reply(
                    200,
                    Path(__file__).with_name(file).read_bytes(),
                    "text/html" if page else "text/javascript",
                )
            with open_archive(self.server.archive, read_only=True) as db:
                if url.path == "/accounts":
                    return self.result(inventory(db, accounts_in(db, [])))
                match = re.fullmatch(r"/(posts|feed|feeds)/(MP_WXS_\d+)(\.rss)?", url.path)
                if not match or (match[1] == "posts") == bool(match[3]):
                    return self.result({"error": "not_found"}, 404)
                account = accounts_in(db, [account_id(match[2])])[0]
                query = parse_qs(url.query, max_num_fields=5)
                limit = max(1, min(int(query.get("limit", ["20"])[0]), 100))
                offset = max(0, int(query.get("offset", ["0"])[0]))
                if match[1] == "feeds":
                    offset = max(0, int(query.get("page", ["1"])[0]) - 1) * limit
                if match[1] != "posts":
                    link = f"http://{self.server.host}{url.path}"
                    return self.reply(
                        200, rss_bytes(db, account, link, limit, offset), "application/rss+xml"
                    )
                rows = db.execute(
                    """SELECT url,title,summary,published,campus_url,gallery_size,body!='' AND gallery_size=0 AS full,
                              origin='wechat-feeds' AS snapshot_date FROM posts
                          WHERE mp_id=? AND state='available' ORDER BY published DESC,url LIMIT ? OFFSET ?""",
                    (account.mp_id, limit, offset),
                )
                return self.result(
                    [{**dict(row), "published": date_string(row["published"])} for row in rows]
                )
        except (ValueError, OverflowError, sqlite3.Error):
            self.result({"error": "invalid_request"}, 400)

    def do_POST(self) -> None:
        if (
            self.headers.get("Host") != self.server.host
            or self.headers.get("Origin") != "http://" + self.server.host
            or self.headers.get("Content-Type") != "application/octet-stream"
        ):
            return self.result({"error": "local_only"}, 403)
        try:
            match = re.fullmatch(r"/import/(MP_WXS_\d+)/(rss|xml|html|htm|csv)", self.path)
            length = int(self.headers.get("Content-Length", "0"))
            if not match or not 0 < length <= LIMIT_BYTES:
                return self.result({"error": "invalid_upload"}, 400)
            self.connection.settimeout(15)
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("truncated import")
            with open_archive(self.server.archive) as db:
                account = accounts_in(db, [account_id(match[1])])[0]
                report = import_file(db, account, body, match[2])
            self.result(report)
        except (
            ValueError,
            LookupError,
            TypeError,
            OverflowError,
            csv.Error,
            ET.ParseError,
            sqlite3.Error,
            OSError,
        ):
            self.result({"error": "invalid_article_file"}, 400)


def serve(archive: Path, port: int) -> None:
    with open_archive(archive, read_only=True):
        pass
    with Desk(archive, port) as server:
        print("http://" + server.host + "/", flush=True)
        server.serve_forever()
