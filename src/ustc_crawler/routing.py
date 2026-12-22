from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import unquote, urlsplit

from .canonicalize import DOCUMENT_RE, asset_path_for_suffix

_SHARED_UPLOAD_HOST = "wp.ustc.edu.cn"
_SHARED_UPLOAD_PREFIX = "/_upload/article/files/"
SMILE_SOURCE_ID = "supplemental-smile"
_SMILE_WORD_FORM = re.compile(
    r"https?://xgyth\.ustc\.edu\.cn/usp/home/uploadfile/[0-9]{18}/[0-9]{18}\.docx"
)


def is_smile_word_form(url: str, *, allow_http: bool = False) -> bool:
    """Recognize the student-affairs Word upload path used by Smile articles."""

    return (allow_http or url.startswith("https://")) and _SMILE_WORD_FORM.fullmatch(
        url
    ) is not None


def source_id_for_url(
    url: str,
    source_hosts: Mapping[str, tuple[list[str], list[str]]],
) -> str:
    """Resolve a URL to one configured source using deterministic host ownership."""

    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    candidates: list[tuple[int, str]] = []
    for source_id, (allowed_hosts, blocked_hosts) in source_hosts.items():
        blocked = any(
            host == value.lower().rstrip(".") or host.endswith("." + value.lower().rstrip("."))
            for value in blocked_hosts
        )
        if blocked:
            continue
        matches = [
            value.lower().rstrip(".")
            for value in allowed_hosts
            if host == value.lower().rstrip(".") or host.endswith("." + value.lower().rstrip("."))
        ]
        if matches:
            candidates.append((-max(map(len, matches)), source_id))
    return min(candidates)[1] if candidates else ""


def is_shared_campus_upload_document(url: str) -> bool:
    """Match direct documents in the shared USTC article upload directory."""

    if not url.startswith("https://wp.ustc.edu.cn/_upload/article/files/"):
        return False
    if any(ord(char) <= 0x1F or 0x7F <= ord(char) <= 0x9F for char in url):
        return False
    try:
        parts = urlsplit(url)
        if (
            parts.scheme.lower() != "https"
            or parts.hostname != _SHARED_UPLOAD_HOST
            or parts.username is not None
            or parts.password is not None
            or parts.port is not None
            or parts.query
            or parts.fragment
            or not parts.path.startswith(_SHARED_UPLOAD_PREFIX)
            or not DOCUMENT_RE.search(asset_path_for_suffix(parts.path))
            or any(value in parts.path.lower() for value in ("%2f", "%5c", "%2e"))
        ):
            return False
        path = unquote(parts.path, errors="strict")
    except (UnicodeError, ValueError):
        return False

    relative_path = path[len(_SHARED_UPLOAD_PREFIX) :]
    segments = relative_path.split("/")
    if (
        not relative_path
        or "%" in path
        or "\\" in path
        or any(ord(char) <= 0x1F or 0x7F <= ord(char) <= 0x9F for char in path)
        or any(segment in {"", ".", ".."} for segment in segments)
    ):
        return False
    return True
