"""Hand off to the standard crawler writer. No HTTP, no source login, no second sender."""

from __future__ import annotations

import hashlib
import sqlite3
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path

from bs4 import BeautifulSoup

from ..markdown import html_to_markdown, image_source_hash, image_source_urls
from ..models import ArticleDocument, ImageRef
from ..store import Store
from ..sync.models import (
    PublicationItem,
    PublicationSourceDescriptor,
    TombstonePublication,
    build_publication,
)
from ..sync.outbox import IngestionOutbox, spool_article_objects, wire_manifest
from .archive import row_post
from .records import MP_HOST, Account, Post, date_string


def descriptor(account: Account) -> PublicationSourceDescriptor:
    return PublicationSourceDescriptor(
        id=account.source_id,
        name=account.name,
        organizationLevel="wechat",
        allowedHosts=[MP_HOST],
        aliases=list(account.aliases),
    )


def destination_id(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).encode()).hexdigest()


def reconcile(db: sqlite3.Connection, path: Path, accounts: list[Account]) -> list[dict]:
    """Compare current ledger revisions with their actual outbox events, ignoring older receipts."""
    reports = []
    db.execute("ATTACH DATABASE ? AS delivery", (path.resolve().as_uri() + "?mode=ro",))
    try:
        for account in accounts:
            row = db.execute(
                """
                SELECT count(*) AS expected,
                       count(*) FILTER (WHERE p.state!='available') AS withdrawals,
                       count(*) FILTER (WHERE q.seq=p.seq AND o.status='acked') AS acked,
                       count(*) FILTER (WHERE q.seq=p.seq AND o.status='failed') AS failed,
                       count(*) FILTER (WHERE q.seq IS NULL OR p.seq!=q.seq OR o.event_id IS NULL) AS missing
                FROM posts p
                LEFT JOIN queued q ON q.destination=? AND q.url=p.url
                LEFT JOIN delivery.sync_outbox o ON o.event_id=q.event_id AND o.entity_key=?||':'||p.url
                WHERE p.mp_id=? AND (p.state='available' OR q.url IS NOT NULL)
                """,
                (destination_id(path), account.source_id, account.mp_id),
            ).fetchone()
            counts = dict(row)
            pending = counts["expected"] - counts["acked"] - counts["failed"] - counts["missing"]
            reports.append(
                {
                    "source_id": account.source_id,
                    **counts,
                    "pending": pending,
                    "complete": counts["acked"] == counts["expected"],
                }
            )
    finally:
        db.execute("DETACH DATABASE delivery")
    return reports


def document(account: Account, post: Post, *, snapshot_date: bool = False) -> ArticleDocument:
    if post.mp_id != account.mp_id or post.state != "available":
        raise ValueError("unavailable article or wrong account")
    html = post.body
    if post.gallery_size:
        # Keep the original images in the body, including repeated slides.
        # A standalone first image would be promoted to a cropped page poster.
        intro = f"<p>{escape(post.summary)}</p>" if post.summary else ""
        html = intro + f"<p><strong>图集 · {post.gallery_size} 张</strong></p>" + html
    # Attribution for a body copied on an official campus site belongs in the
    # document. A standalone reference should not create a fake article body.
    if html and post.campus_url:
        html += f'<p><a href="{escape(post.campus_url, quote=True)}">校内转载来源</a></p>'
    urls = list(image_source_urls(html, base_url=post.url))
    if post.cover and post.cover not in urls:
        urls.insert(0, post.cover)
        # The server promotes an opening standalone image to the poster. A cover
        # alone is metadata, and must never imply that a body was recovered.
        if html:
            html = f'<p><img src="{escape(post.cover, quote=True)}"></p>' + html
    if len(urls) > 1000:
        raise ValueError("article exceeds image limit")
    images = [
        ImageRef(url, alt=post.title if url == post.cover else "", article_url=post.url)
        for url in urls
    ]
    markdown = html_to_markdown(
        html,
        base_url=post.url,
        image_sources={image_source_hash(url): url for url in urls},
        strict_image_sources=True,
    )
    category = " · ".join(post.albums) or "微信公众号"
    if snapshot_date:
        category += " · 日期取自历史订阅"
    return ArticleDocument(
        url=post.url,
        source_id=account.source_id,
        title=post.title,
        author=post.author,
        published_at=date_string(post.published),
        updated_at=date_string(post.updated) if post.updated > post.published else "",
        category=category,
        summary=post.summary,
        body_html=html,
        body_text=post.summary
        if post.gallery_size
        else BeautifulSoup(post.body, "html.parser").get_text("\n", strip=True)
        if post.body
        else "",
        body_markdown=markdown,
        images=images,
        extraction_method="wechat-gallery"
        if post.gallery_size
        else "wechat-article"
        if markdown
        else "wechat-metadata",
        source_page_url=post.url,
        raw_metadata={"campusReference": post.campus_url} if post.campus_url else {},
        publication_type="news",
    )


def _publication(account: Account, post: Post, data_dir: Path, *, snapshot_date: bool):
    if post.state != "available":
        digest = hashlib.sha256(
            f"withdrawn\n{account.source_id}\n{post.url}\n{post.updated}".encode()
        ).hexdigest()
        return TombstonePublication(
            sourceId=account.source_id,
            canonicalUrl=post.url,
            revisionHash=digest,
            observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
        ), ()
    article = document(account, post, snapshot_date=snapshot_date)
    manifests = spool_article_objects(article, data_dir)
    return build_publication(
        article,
        objects=[wire_manifest(obj) for obj in manifests],
        publication_type="news",
        classifier_version="wechat-v1",
    ), manifests


def _after(item: PublicationItem, predecessor: str) -> PublicationItem:
    """An edit can restore identical content, e.g. adding then removing an album.

    Bind edits to the event they replace so the first version's acknowledgement
    cannot satisfy a later restoration. The initial revision remains unchanged.
    """
    if not predecessor:
        return item
    digest = hashlib.sha256(
        f"wechat-edit\n{predecessor}\n{item.revision_hash}".encode()
    ).hexdigest()
    return item.model_copy(update={"revision_hash": digest})


def enqueue(
    db: sqlite3.Connection,
    store: Store,
    accounts: list[Account],
    *,
    limit: int = 0,
    replay: bool = False,
) -> list[dict]:
    """Persist events before advancing the local marker. A crash can only repeat a revision."""
    if limit < 0:
        raise ValueError("invalid enqueue limit")
    outbox = IngestionOutbox(store.database)
    destination = destination_id(store.db_path)
    results = []
    for account in accounts:
        source = descriptor(account)
        counts: Counter[str] = Counter()
        after = 0
        while True:
            size = min(100, limit - counts["scanned"]) if limit else 100
            # A record unavailable at the first import has never been public. Do
            # not send even its URL. A later withdrawal must hide the prior item.
            rows = db.execute(
                """
                SELECT p.*, q.event_id AS last_event, q.supersedes FROM posts p
                LEFT JOIN queued q ON q.url=p.url AND q.destination=?
                WHERE p.mp_id=? AND p.seq>? AND (p.state='available' OR q.url IS NOT NULL)
                   AND (? OR q.seq IS NULL OR p.seq!=q.seq) ORDER BY p.seq LIMIT ?
                """,
                (destination, account.mp_id, after, replay, size + 1),
            ).fetchall()
            if not rows or size == 0:
                results.append({"source_id": account.source_id, **counts, "complete": not rows})
                break
            markers = []
            with store.database.session_factory.begin() as session:
                for row in rows[:size]:
                    post = row_post(row)
                    content, objects = _publication(
                        account, post, store.data_dir, snapshot_date=row["origin"] == "wechat-feeds"
                    )
                    predecessor = row["supersedes"] or ""
                    item = _after(content, predecessor)
                    if row["last_event"] and outbox.event_id(item) != row["last_event"]:
                        predecessor = row["last_event"]
                        item = _after(content, predecessor)
                    # A directory update is independent of the immutable article.
                    # Keep the descriptor originally attached to the same revision.
                    snapshot = (
                        outbox.existing_source(session, item)
                        if replay or row["last_event"]
                        else None
                    )
                    event_id = outbox.enqueue_publication_in_session(
                        session,
                        item,
                        source=snapshot or source,
                        local_objects=objects,
                        created_at=datetime.now().astimezone().isoformat(timespec="microseconds"),
                    )
                    markers.append((destination, post.url, row["seq"], event_id, predecessor))
                    counts["withdrawals" if item.tombstone else "publications"] += 1
                    counts["scanned"] += 1
                    after = row["seq"]
            with db:
                db.executemany(
                    """INSERT INTO queued (destination,url,seq,event_id,supersedes) VALUES(?,?,?,?,?)
                    ON CONFLICT(destination,url) DO UPDATE SET
                    seq=excluded.seq,event_id=excluded.event_id,supersedes=excluded.supersedes""",
                    markers,
                )
            if len(rows) <= size:
                results.append({"source_id": account.source_id, **counts, "complete": True})
                break
    return results
