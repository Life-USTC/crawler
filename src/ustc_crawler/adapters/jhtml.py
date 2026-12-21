"""Adapter for the .jhtml CMS used by iat.ustc.edu.cn and friends."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from ..canonicalize import document_asset_url, normalize_url, same_origin
from .base import LABELED_DATE, ArticleFields, SiteAdapter, is_hidden, iso_date_text


def _append_documents(soup: BeautifulSoup, body: Tag, url: str) -> None:
    """IAT puts the download list next to the article, outside newsContent."""
    detail = body.find_parent("div", class_="News-detail-con")
    if detail is None:
        return
    origin = normalize_url(url)
    seen = {normalize_url(str(a["href"]), url) for a in body.select("a[href]")}
    for anchor in detail.select(":scope > div.appendices > div.appendices-fl > a[href]"):
        if is_hidden(anchor) or any(is_hidden(parent) for parent in anchor.parents):
            continue
        if any(is_hidden(child) for child in anchor.find_all(True)):
            continue
        raw = str(anchor["href"]).strip()
        if re.search(r'[\s\\<>"@]', raw):
            continue
        target = normalize_url(raw, url)
        if (
            not target
            or target in seen
            or not same_origin(target, origin)
            or not document_asset_url(target)
        ):
            continue
        label = anchor.get_text(" ", strip=True).removeprefix(">").strip()
        link = soup.new_tag("a", href=target)
        link.string = label or "附件"
        paragraph = soup.new_tag("p")
        paragraph.append(link)
        body.append(paragraph)
        seen.add(target)


class JhtmlAdapter(SiteAdapter):
    name = "jhtml"
    hosts = ("iat.ustc.edu.cn",)

    def extract(self, url: str, html: str) -> ArticleFields | None:
        soup = BeautifulSoup(html, "html.parser")
        title_node = soup.select_one("p.News-detail-title")
        body = soup.select_one("div.news-detail-news-con")
        if title_node is None or body is None:
            return None
        title = title_node.get_text(" ", strip=True)
        if not title:
            return None
        notes = soup.select_one("div.news-detail-notes")
        published = ""
        if notes is not None:
            match = LABELED_DATE.search(notes.get_text(" ", strip=True))
            if match:
                published = iso_date_text(match)
        _append_documents(soup, body, url)
        return ArticleFields(title=title, published_at=published, body_html=str(body))


from . import register  # noqa: E402

register(JhtmlAdapter())
