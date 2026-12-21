"""Recover publisher labels for otherwise anonymous article downloads."""

import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from ..canonicalize import normalize_url
from ..extract import VSB_APPENDIX_ORDER, VSB_APPENDIX_TITLES, vsb_appendix_title, vsb_appendix_url
from ..models import ArticleDocument
from .models import LocalObjectManifest

# Read the simple title record only. Never interpret a script, accept a path or
# take an extension from an editor field.
_STEM = re.compile(r"[\w +\-()（）【】《》，、]{1,60}")
_EDITOR_STEM = re.compile(r"[\w +\-()（）【】《》，、：“”]{1,60}")
_SCHEME_PREFIX = re.compile(r"^[a-z][a-z0-9+.-]*\s*:", re.I)
_TITLE = re.compile(
    r"\{\s*'title'\s*:\s*'([^']{1,100})\.(pdf|docx?|xlsx?|pptx?|zip|rar)'\s*\}", re.I
)
_GENERIC = re.compile(
    r"(?:附件|下载|点击下载|文件|download) *[0-9]*|con|prn|aux|nul|com\d|lpt\d", re.I
)
_GROUP = re.compile(r"[0-9]{3,4}(?: *[（(][0-9]{1,2}[）)])?")
_RAR_CAPTION = re.compile(r"/userfiles/files/([^/\\]{1,60})\.(rar)", re.I)
_FAMILIES = ({".pdf"}, {".doc", ".docx"}, {".xls", ".xlsx"}, {".ppt", ".pptx"}, {".zip"}, {".rar"})


def _filename(link: Tag, title: str, suffix: str) -> str | None:
    editor_title = link.has_attr("sudyfile-attr")
    explicit_title = link.get("title")
    # The MBA site displays the original upload path beside a UUID URL.
    # Take only a single safe name when the stored file is also a RAR.
    if not editor_title:
        match = _RAR_CAPTION.fullmatch(link.get_text(strip=True))
        if explicit_title or not match or suffix.lower() != ".rar":
            return None
        label = ""
    else:
        match = _TITLE.fullmatch(str(link.get("sudyfile-attr", "")).strip())
        # A nested editor link labels its own file. The wrapper's own
        # text can still take precedence over the wrapper's editor title.
        label = "".join(
            text.strip() for text in link.strings if text.find_parent("a", href=True) is link
        )
    if not match:
        return None
    # Empty anchors are omitted from Markdown. Only recover a title there
    # when the two editor fields on the same anchor agree exactly.
    if explicit_title and (label or link.find(True) or explicit_title != f"{match[1]}.{match[2]}"):
        return None
    # Legacy Office objects can have a .doc storage name and a .docx title.
    # Compare only within the same product family and retain the verified suffix.
    ext = "." + match[2].lower()
    if not any(ext in family and suffix.lower() in family for family in _FAMILIES):
        return None
    stem = match[1].strip()
    if (
        not (_EDITOR_STEM if editor_title else _STEM).fullmatch(stem)
        or _SCHEME_PREFIX.match(unicodedata.normalize("NFKC", stem))
        or _GENERIC.fullmatch(stem)
        or re.search(r"[a-fA-F0-9]{12}", stem)
    ):
        return None
    if _GROUP.fullmatch(stem) and _STEM.fullmatch(title) and len(title) + len(stem) + 3 <= 60:
        if label and label != f"{match[1]}.{match[2]}":
            return None
        return f"{title} - {stem}{suffix}"
    if not any(c.isalpha() for c in stem) or (label and not _GENERIC.fullmatch(label)):
        return None
    return stem + suffix


def attachment_titles(
    article: ArticleDocument, objects: list[LocalObjectManifest], aliases: dict[str, str]
) -> dict[str, str]:
    """Return unambiguous publisher labels for generated filenames in this snapshot."""
    appendices = article.raw_metadata.get(VSB_APPENDIX_TITLES)
    if not isinstance(appendices, dict):
        appendices = {}
    if (
        not appendices
        and "sudyfile-attr" not in article.body_html
        and "/userfiles/files/" not in article.body_html
    ):
        return {}
    by_url: dict[str, set[str]] = defaultdict(set)
    appendix_urls: set[str] = set()
    suffixes = {}
    base = article.source_page_url or article.url
    for obj in objects:
        if obj.kind == "asset" and obj.source_url and "@" not in obj.source_url:
            by_url[normalize_url(obj.source_url)].add(obj.sha256)
            if appendices and (url := vsb_appendix_url(obj.source_url, base)):
                appendix_urls.add(url)
            if obj.filename and Path(obj.filename).stem == obj.sha256:
                suffixes[obj.sha256] = Path(obj.filename).suffix
    if not suffixes:
        return {}
    for url, digest in aliases.items():
        if "@" not in url:
            by_url[normalize_url(url)].add(digest)
            if appendices and (target := vsb_appendix_url(url, base)):
                appendix_urls.add(target)

    # Competing file titles or descriptive labels on another link to these
    # same bytes take precedence over the editor's fallback.
    choices: dict[str, set[str | None]] = defaultdict(set)
    soup = BeautifulSoup(article.body_html, "html.parser")
    for link in soup.select("a[href]"):
        href = str(link["href"]).strip()
        if not href or href.startswith("#") or "@" in href:
            continue
        url = normalize_url(href, base)
        owners = by_url.get(url)
        if not url or not owners or len(owners) != 1:
            continue
        digest = next(iter(owners))
        if digest not in suffixes:
            continue
        if (
            link.get("title")
            or link.has_attr("sudyfile-attr")
            or link.get_text(strip=True).startswith("/userfiles/files/")
        ):
            choices[digest].add(_filename(link, article.title, suffixes[digest]))
        elif (label := link.get_text(strip=True)) and not _GENERIC.fullmatch(label):
            choices[digest].add(None)

    for url, labels in appendices.items():
        if url not in appendix_urls or not isinstance(labels, list) or len(by_url[url]) != 1:
            continue
        digest = next(iter(by_url[url]))
        if digest not in suffixes:
            continue
        for label in labels:
            title = vsb_appendix_title(url, label) if isinstance(label, str) else None
            choices[digest].add(
                title if title and Path(title).suffix.lower() == suffixes[digest].lower() else None
            )
    return {
        digest: name
        for digest, names in choices.items()
        if len(names) == 1 and (name := next(iter(names)))
    }


def vsb_appendix_sort_orders(
    article: ArticleDocument,
    objects: list[LocalObjectManifest],
    aliases: dict[str, str],
    names: dict[str, str],
) -> dict[str, int]:
    """Map a complete VSB appendix to its archived files in source order."""
    urls = article.raw_metadata.get(VSB_APPENDIX_ORDER)
    if aliases or not isinstance(urls, list) or len(urls) < 2:
        return {}
    titles = article.raw_metadata.get(VSB_APPENDIX_TITLES)
    assets = [item for item in objects if item.kind == "asset"]
    if len(assets) != len(urls) or len(names) != len(assets):
        return {}
    if any(not isinstance(url, str) for url in urls):
        return {}
    if not isinstance(titles, dict) or len(set(urls)) != len(urls) or set(urls) != titles.keys():
        return {}
    if len({Path(name).stem.strip().casefold() for name in names.values()}) != len(assets):
        return {}

    base = article.source_page_url or article.url
    digests = {}
    for item in assets:
        if item.sort_order is not None or not item.source_url:
            return {}
        url = vsb_appendix_url(item.source_url, base)
        title = names.get(item.sha256)
        if url in digests or title is None or titles.get(url) != [title]:
            return {}
        digests[url] = item.sha256

    return {digests[url]: index for index, url in enumerate(urls)}
