from __future__ import annotations

import posixpath
import re
from io import BytesIO
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zipfile import BadZipFile, ZipFile

from .rar import valid_rar

TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
}
ASSET_EXTENSIONS = {
    ".7z",
    ".avi",
    ".bmp",
    ".csv",
    ".doc",
    ".docx",
    ".gif",
    ".gz",
    ".jpeg",
    ".jpg",
    ".mp3",
    ".mp4",
    ".pdf",
    ".png",
    ".ppt",
    ".pptx",
    ".pps",
    ".ppsx",
    ".odt",
    ".ods",
    ".odp",
    ".rtf",
    ".rar",
    ".svg",
    ".tar",
    ".tgz",
    ".tif",
    ".tiff",
    ".webp",
    ".xls",
    ".xlsx",
    ".xml",
    ".zip",
    ".wps",
    ".et",
    ".dps",
    ".caj",
    ".epub",
    ".tex",
    ".txt",
    ".md",
    ".pages",
    ".numbers",
    ".key",
}

BINARY_SIGNATURES = (
    b"%PDF-",
    b"PK\x03\x04",
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    b"Rar!\x1a\x07",
    b"7z\xbc\xaf\x27\x1c",
    b"\x89PNG\r\n\x1a\n",
    b"GIF87a",
    b"GIF89a",
    b"\xff\xd8\xff",
)


def normalize_url(raw_url: str, base_url: str | None = None) -> str:
    if not raw_url:
        return ""
    raw_value = raw_url.strip()
    # Legacy CMS templates occasionally leave a JavaScript placeholder or an
    # embedded tag in an href.  Treat those as absent instead of persisting a
    # URL which can never identify a public page (for example
    # ``${v_link('%27/``).
    if (
        "${" in raw_value
        or "<a" in raw_value.lower()
        or re.search(r"%27|%22", raw_value[:120], re.IGNORECASE)
    ):
        return ""
    try:
        value = urljoin(base_url or "", raw_value)
        parts = urlsplit(value)
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            return ""
        hostname = (parts.hostname or "").lower().rstrip(".")
        if not hostname:
            return ""
        scheme = parts.scheme.lower()
        port = parts.port
    except (ValueError, UnicodeError):
        # Broken legacy links can contain non-numeric port text. Treat them
        # as undiscoverable rather than allowing one href to abort a worker.
        return ""
    is_ustc_host = hostname == "ustc.edu.cn" or hostname.endswith(".ustc.edu.cn")
    if is_ustc_host and scheme == "http" and port in (None, 80):
        # USTC hosts serve the same site over http and https; keep a single
        # canonical scheme so the two variants cannot both enter the archive.
        scheme = "https"
        port = None
    netloc = hostname
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{hostname}:{port}"
    path = parts.path or "/"
    path = re.sub(r"/{2,}", "/", path)
    path = posixpath.normpath(path)
    if not path.startswith("/"):
        path = "/" + path
    if parts.path.endswith("/") and not path.endswith("/"):
        path += "/"
    if is_ustc_host:
        # Visual SiteBuilder publishes template snapshots below /_t<N>/ that
        # mirror the same content at the unprefixed path.
        path = re.sub(r"/_t\d+(?=/|$)", "", path) or "/"
    query = []
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        lower_key = key.lower()
        if lower_key.startswith("utm_") or lower_key in TRACKING_QUERY_KEYS:
            continue
        query.append((key, val))
    query.sort()
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


def host_matches(url: str, allowed_hosts: list[str] | set[str]) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    for allowed in allowed_hosts:
        candidate = allowed.lower().rstrip(".")
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


_OFFICE_VIEWER_DOCUMENT_SUFFIXES = {
    "yz.ustc.edu.cn": r"\.doc",
    "gradschool.ustc.edu.cn": r"\.docx?",
}


def office_viewer_document_url(url: str) -> str:
    """Unwrap the exact Office web viewer form used for campus Word files."""
    # Inspect the original link before normalizing away credentials, ports,
    # tracking parameters or fragments.
    if not url[:64].lower().startswith("https://view.officeapps.live.com/op/view.aspx?"):
        return ""
    try:
        viewer = urlsplit(url)
        if (
            viewer.scheme.lower() != "https"
            or viewer.netloc.lower() != "view.officeapps.live.com"
            or viewer.path != "/op/view.aspx"
            or "#" in url
        ):
            return ""
        query = parse_qsl(
            viewer.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2
        )
        if len(query) != 2 or {key for key, _ in query} != {"src", "wdOrigin"}:
            return ""
        values = dict(query)
        if values["wdOrigin"] != "BROWSELINK" or any(
            ch.isspace() or ch in "?#" for ch in values["src"]
        ):
            return ""
        target = urlsplit(values["src"])
        target_host = target.netloc.lower()
        suffix = _OFFICE_VIEWER_DOCUMENT_SUFFIXES.get(target_host)
        if (
            target.scheme.lower() != "https"
            or suffix is None
            or not re.fullmatch(
                r"/{1,2}static/upload/article/(?:file|ueditor)/[A-Za-z0-9._/-]+" + suffix,
                target.path,
                re.IGNORECASE,
            )
            or any(part in {"", ".", ".."} for part in target.path.lstrip("/").split("/"))
        ):
            return ""
    except (ValueError, UnicodeError):
        return ""
    return urlunsplit(("https", target_host, "/" + target.path.lstrip("/"), "", ""))


def looks_like_uploaded_html_attachment(url: str) -> bool:
    """Identify static HTML attachments emitted by the USTC CMS.

    The CMS stores downloadable HTML tutorials and similar files below this
    path.  They are assets, not CMS detail pages, even though their extension
    is HTML and their response may be labelled ``text/html``.
    """

    path = urlsplit(url).path.lower()
    return "/_upload/article/files/" in path and path.endswith((".htm", ".html"))


def asset_path_for_suffix(path: str) -> str:
    """Ignore trailing encoded spaces only when checking a file extension."""
    if path.endswith("%20"):
        return re.sub(r"(?:%20)+\Z", "", path)
    return path


_OFFICE_DOCUMENTS = {
    ".docx": ("word/document.xml", "wordprocessingml.document"),
    ".xlsx": ("xl/workbook.xml", "spreadsheetml.sheet"),
    ".pptx": ("ppt/presentation.xml", "presentationml.presentation"),
}


_ARCHIVES = {".zip": "application/zip", ".rar": "application/vnd.rar"}


def archive_suffix(url: str) -> str:
    path = asset_path_for_suffix(urlsplit(url).path).lower()
    return next((ext for ext in _ARCHIVES if path.endswith(ext)), "")


def _package_members(body: bytes) -> set[str]:
    # ZipFile allocates one object per directory entry. Limit metadata parsing
    # even for packages with many tiny members. Never decompress any member.
    if not body.startswith(b"PK\x03\x04") or body.count(b"PK\x01\x02") > 8192:
        return set()
    try:
        with ZipFile(BytesIO(body)) as package:
            members: set[str] = set()
            for entry in package.infolist():
                offset = entry.header_offset
                if offset < 0 or not body.startswith(b"PK\x03\x04", offset):
                    return set()
                # ZipFile reads only the central directory. Check that the
                # local header, name, extra field and payload fit in the file.
                name_size = int.from_bytes(body[offset + 26 : offset + 28], "little")
                extra_size = int.from_bytes(body[offset + 28 : offset + 30], "little")
                end = offset + 30 + name_size + extra_size + entry.compress_size
                if not name_size or end > len(body):
                    return set()
                if entry.file_size and not entry.is_dir():
                    members.add(entry.filename)
            return members
    except (BadZipFile, ValueError, NotImplementedError, OSError):
        return set()


def document_download_error(url: str, body: bytes) -> str:
    if looks_like_document_error(body):
        return "document download returned an HTML error page"
    archive = archive_suffix(url)
    if archive == ".zip" and not _package_members(body):
        return "document download returned an invalid or empty ZIP package"
    if archive == ".rar" and not valid_rar(body):
        return "document download returned an invalid or empty RAR archive"
    return ""


def download_media_type(url: str, declared: str, body: bytes) -> str:
    """Normalize archive and Office labels after download validation."""
    if archive := archive_suffix(url):
        return _ARCHIVES[archive]
    if not body.startswith(b"PK\x03\x04") or declared.partition(";")[0].strip().lower() not in {
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/octet-stream",
        "application/zip",
        "text/plain",
    }:
        return declared
    suffix = posixpath.splitext(asset_path_for_suffix(urlsplit(url).path))[1].lower()
    if suffix not in _OFFICE_DOCUMENTS:
        return declared
    members = _package_members(body)
    main, subtype = _OFFICE_DOCUMENTS[suffix]
    parts = {part for part, _ in _OFFICE_DOCUMENTS.values() if part in members}
    if "[Content_Types].xml" not in members or parts != {main}:
        return declared
    return "application/vnd.openxmlformats-officedocument." + subtype


DOCUMENT_RE = re.compile(
    r"\.(?:pdf|docx?|pptx?|ppsx?|xlsx?|csv|odt|ods|odp|rtf|wps|et|dps|caj|epub|tex|txt|md|pages|numbers|key|"
    r"zip|rar|mp4|webm|mov|mkv|avi|mp3|m4a|wav|ogg)(?:$|[?#])",
    re.IGNORECASE,
)


def document_asset_url(url: str) -> bool:
    """Whether an asset URL is worth downloading as a document."""

    parts = urlsplit(url)
    path = parts.path.lower()
    if DOCUMENT_RE.search(asset_path_for_suffix(path)):
        return True
    # University CMS download handlers often hide the real extension behind
    # an id-only endpoint.  These query keys are stable public attachment
    # markers, unlike session/token parameters filtered elsewhere.
    if path.endswith(("/download", "/download/", "/download.jsp", "/download.aspx")):
        query = parts.query.lower()
        return any(
            key in query for key in ("attachment", "fileid", "wbfileid", "urltype", "download")
        )
    return False


def looks_like_asset(url: str) -> bool:
    path = asset_path_for_suffix(urlsplit(url).path).lower()
    return looks_like_uploaded_html_attachment(url) or any(
        path.endswith(ext) for ext in ASSET_EXTENSIONS
    )


def is_xml_media_type(content_type: str) -> bool:
    """Match XML subtypes without mistaking Office Open XML archives for feeds."""
    mime = content_type.partition(";")[0].strip().lower()
    return mime in {"application/xml", "text/xml"} or mime.endswith("+xml")


def looks_like_binary(body: bytes) -> bool:
    """Identify common document/archive/image payloads before text decoding."""

    sample = body[:16].lstrip()
    return any(sample.startswith(signature) for signature in BINARY_SIGNATURES)


DOCUMENT_HEADER_BYTES = 4096


def looks_like_document_error(body: bytes) -> bool:
    """Recognize HTML failure responses served with a download MIME and HTTP 200."""
    if looks_like_binary(body):
        return False
    head = body[:DOCUMENT_HEADER_BYTES].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if not head.startswith(b"<"):
        return False
    # Some real Word and Excel exports are HTML or XML. Require evidence
    # of an error in the heading, a framework error panel or a login form.
    return bool(
        re.search(
            rb"<(?:title|h1)\b[^>]*>\s*(?:[45]\d\d\s*(?:</|[-:]\s*)|"
            rb"(?:[45]\d\d\s+)?(?:forbidden|access denied|not found|unauthorized|"
            rb"bad request|bad gateway|service unavailable|internal server error)\b)",
            head,
        )
        or re.search(rb"""<div\b[^>]*\bid\s*=\s*['"]kohana_error['"]""", head)
        or (b"<form" in head and re.search(rb"""<input\b[^>]*\btype\s*=\s*['"]?password\b""", head))
    )


def same_origin(url_a: str, url_b: str) -> bool:
    a, b = urlsplit(url_a), urlsplit(url_b)
    return a.scheme.lower() == b.scheme.lower() and a.netloc.lower() == b.netloc.lower()
