"""Resolve a page's document links without changing the archived download rows."""

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import Text, column, func, literal, select, values
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import FromClause

from ..canonicalize import normalize_url
from ..routing import is_smile_word_form
from .models import ArticleAsset, Asset


@dataclass(frozen=True, slots=True)
class PublicAsset:
    url: str
    local_path: str | None
    mime_type: str | None
    size: int
    sha256: str | None = None


def _linked_assets(
    session: Session, links: FromClause, *, larger_than: int | None = None
) -> Iterator[tuple[str, PublicAsset]]:
    # Resolve by primary key before filtering access. Even a failed or private
    # current row takes precedence over a previously public HTTP download.
    current = aliased(Asset)
    http_url = literal("http:") + func.substr(links.c.url, len("https:") + 1)
    query = (
        select(
            links.c.owner,
            links.c.url,
            Asset.url,
            Asset.local_path,
            Asset.mime_type,
            Asset.size,
            Asset.sha256,
        )
        .select_from(links)
        .outerjoin(current, current.url == links.c.url)
        .join(Asset, Asset.url == func.coalesce(current.url, http_url))
        .where(Asset.status == "ok", Asset.access_mode == "public")
        .order_by(links.c.url)
    )
    if larger_than is not None:
        query = query.where(Asset.size > larger_than)
    for owner, url, stored_url, path, mime, size, digest in session.execute(query):
        # Only canonical campus upgrades are aliases. Preserve the exact path,
        # query and port, and always use the article's link on the wire.
        if stored_url != url and (
            is_smile_word_form(url)
            or not url.startswith("https://")
            or normalize_url(stored_url) != url
        ):
            continue
        yield owner, PublicAsset(url, path, mime, size, digest)


def downloaded_documents(session: Session, urls: set[str]) -> list[PublicAsset]:
    """Resolve links before their article and relationships have been saved."""
    result = []
    for chunk in batched(sorted(urls), 400):
        links = (
            values(column("owner", Text), column("url", Text))
            .data([("", url) for url in chunk])
            .cte()
        )
        result.extend(asset for _, asset in _linked_assets(session, links))
    return result


def article_assets(
    session: Session, article_url: str, source_page_url: str, document_link_count: int | None
) -> list[PublicAsset]:
    """An explicit empty link set must never fall back to the first downloader."""
    if document_link_count == 0:
        return []
    owners = {url for url in (article_url, source_page_url) if url}
    grouped = public_article_assets(
        session,
        owners if document_link_count is None else set(),
        {article_url} if document_link_count else set(),
    )
    return sorted(
        (asset for assets in grouped.values() for asset in assets), key=lambda asset: asset.url
    )


def public_article_assets(
    session: Session,
    legacy_urls: set[str],
    tracked_urls: set[str],
    *,
    larger_than: int | None = None,
) -> dict[tuple[bool, str], list[PublicAsset]]:
    """Read each kind of ownership in bulk, including shared documents."""
    result: dict[tuple[bool, str], list[PublicAsset]] = {}
    if legacy_urls:
        # Older archives only recorded the page that first fetched a file.
        query = (
            select(
                Asset.source_url,
                Asset.url,
                Asset.local_path,
                Asset.mime_type,
                Asset.size,
                Asset.sha256,
            )
            .where(
                Asset.source_url.in_(legacy_urls),
                Asset.status == "ok",
                Asset.access_mode == "public",
            )
            .order_by(Asset.url)
        )
        if larger_than is not None:
            query = query.where(Asset.size > larger_than)
        for owner, url, path, mime, size, digest in session.execute(query):
            result.setdefault((False, owner), []).append(PublicAsset(url, path, mime, size, digest))
    if tracked_urls:
        links = (
            select(ArticleAsset.article_url.label("owner"), ArticleAsset.asset_url.label("url"))
            .where(ArticleAsset.article_url.in_(tracked_urls))
            .subquery()
        )
        for owner, asset in _linked_assets(session, links, larger_than=larger_than):
            result.setdefault((True, owner), []).append(asset)
    return result
