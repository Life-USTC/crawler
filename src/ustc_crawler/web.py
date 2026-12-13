from __future__ import annotations

import html
import json
import mimetypes
from dataclasses import dataclass
from datetime import date, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfileobj
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import URL, create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from .canonicalize import normalize_url
from .db import ALEMBIC_HEAD
from .publication import publication_type_sql

_publication_type_sql = publication_type_sql


@dataclass(frozen=True, slots=True)
class ArticleAttachment:
    name: str
    href: str
    size: int


class DashboardStore:
    """Small read-only query layer for the local crawl dashboard."""

    def __init__(self, db_path: str | Path, data_dir: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.data_dir = Path(data_dir).resolve()
        if not self.db_path.is_file():
            raise FileNotFoundError(f"SQLite database does not exist: {self.db_path}")
        self.engine = create_engine(
            URL.create(
                "sqlite", database=self.db_path.as_uri(), query={"mode": "ro", "uri": "true"}
            ),
            connect_args={"check_same_thread": False, "timeout": 5, "uri": True},
            poolclass=NullPool,
        )
        event.listen(self.engine, "connect", self._configure_read_only)
        try:
            version = self._fetchone("SELECT version_num FROM alembic_version")
        except SQLAlchemyError as exc:
            self.engine.dispose()
            raise RuntimeError(
                "SQLite schema is not managed by Alembic; run ustc-crawler db-upgrade first"
            ) from exc
        if not version or version["version_num"] != ALEMBIC_HEAD:
            raise RuntimeError(
                f"SQLite schema revision {version.get('version_num') if version else None!r} "
                f"is not {ALEMBIC_HEAD!r}; run ustc-crawler db-upgrade first"
            )

    @staticmethod
    def _configure_read_only(dbapi_connection: object, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("PRAGMA query_only=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    def _fetchall(self, query: str, params: tuple[object, ...] = ()) -> list[dict[str, object]]:
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.exec_driver_sql(query, params).mappings().all()]

    def _fetchone(self, query: str, params: tuple[object, ...] = ()) -> dict[str, object] | None:
        rows = self._fetchall(query, params)
        return rows[0] if rows else None

    def close(self) -> None:
        self.engine.dispose()

    @staticmethod
    def cutoff() -> str:
        return (date.today() - timedelta(days=365)).isoformat()

    @staticmethod
    def today() -> str:
        return date.today().isoformat()

    def summary(self) -> dict[str, object]:
        cutoff = self.cutoff()
        today = self.today()
        queries = {
            "sources": ("SELECT COUNT(*) AS value FROM sources", ()),
            "frontier": ("SELECT COUNT(*) AS value FROM frontier", ()),
            "pending": ("SELECT COUNT(*) AS value FROM frontier WHERE status='pending'", ()),
            "filtered": ("SELECT COUNT(*) AS value FROM frontier WHERE status='filtered'", ()),
            "pages": ("SELECT COUNT(*) AS value FROM pages", ()),
            "pages_indexable": ("SELECT COUNT(*) AS value FROM pages WHERE value_score >= 16", ()),
            "news_pages": (
                "SELECT COUNT(*) AS value FROM pages WHERE page_kind='news_article'",
                (),
            ),
            "news_indexable": (
                """
                SELECT COUNT(*) AS value FROM pages
                WHERE page_kind='news_article' AND value_score >= 40
                  AND (duplicate_of IS NULL OR duplicate_of='')
            """,
                (),
            ),
            "recent_news": (
                """
                SELECT COUNT(*) AS value FROM pages
                WHERE page_kind='news_article' AND published_at >= ? AND published_at <= ?
                  AND value_score >= 40
                  AND (duplicate_of IS NULL OR duplicate_of='')
            """,
                (cutoff, today),
            ),
            "articles": ("SELECT COUNT(*) AS value FROM articles", ()),
            "recent_articles": (
                "SELECT COUNT(*) AS value FROM articles WHERE published_at >= ? AND published_at <= ?",
                (cutoff, today),
            ),
            "media": ("SELECT COUNT(*) AS value FROM media", ()),
            "media_ok": ("SELECT COUNT(*) AS value FROM media WHERE status='ok'", ()),
            "assets": ("SELECT COUNT(*) AS value FROM assets", ()),
            "article_media": ("SELECT COUNT(*) AS value FROM article_media", ()),
            "failures": ("SELECT COUNT(*) AS value FROM failures", ()),
            "last_fetched": ("SELECT MAX(fetched_at) AS value FROM pages", ()),
        }
        result: dict[str, object] = {"cutoff": cutoff, "as_of": today}
        for name, (query, params) in queries.items():
            row = self._fetchone(query, params)
            result[name] = row["value"] if row else 0
        result["tiers"] = self._fetchall(
            "SELECT value_tier AS tier, COUNT(*) AS count FROM pages GROUP BY value_tier ORDER BY count DESC",
        )
        result["kinds"] = self._fetchall(
            "SELECT page_kind AS kind, COUNT(*) AS count FROM pages GROUP BY page_kind ORDER BY count DESC LIMIT 12",
        )
        return result

    def sources(self, limit: int = 130) -> list[dict[str, object]]:
        cutoff = self.cutoff()
        today = self.today()
        query = """
            WITH page_stats AS (
              SELECT source_id, COUNT(*) AS pages,
                SUM(page_kind='news_article' AND value_score >= 40
                    AND (duplicate_of IS NULL OR duplicate_of='')) AS news_pages,
                SUM(page_kind='news_article' AND published_at >= ? AND published_at <= ? AND value_score >= 40
                    AND (duplicate_of IS NULL OR duplicate_of='')) AS recent_news
              FROM pages GROUP BY source_id
            ), article_stats AS (
              SELECT source_id, COUNT(*) AS articles,
                SUM(published_at >= ? AND published_at <= ?) AS recent_articles
              FROM articles GROUP BY source_id
            ), frontier_stats AS (
              SELECT source_id, COUNT(*) AS pending
              FROM frontier WHERE status='pending' GROUP BY source_id
            )
            SELECT s.id, s.name, s.organization_level,
              COALESCE(ps.pages, 0) AS pages, COALESCE(ps.news_pages, 0) AS news_pages,
              COALESCE(ps.recent_news, 0) AS recent_news, COALESCE(ast.articles, 0) AS articles,
              COALESCE(ast.recent_articles, 0) AS recent_articles,
              COALESCE(fs.pending, 0) AS pending
            FROM sources s
            LEFT JOIN page_stats ps ON ps.source_id=s.id
            LEFT JOIN article_stats ast ON ast.source_id=s.id
            LEFT JOIN frontier_stats fs ON fs.source_id=s.id
            ORDER BY news_pages DESC, recent_news DESC, pages DESC, s.name
            LIMIT ?
        """
        return self._fetchall(query, (cutoff, today, cutoff, today, max(1, min(limit, 500))))

    def news(
        self,
        query_text: str = "",
        source_id: str = "",
        page: int = 1,
        page_size: int = 30,
        publication_type: str = "",
    ) -> tuple[list[dict[str, object]], int, int]:
        page = max(1, page)
        page_size = max(1, min(page_size, 100))
        clauses = [
            "s.discovery_only = 0",
            "(p.url IS NULL OR (COALESCE(p.page_kind, '') IN ('news_article', 'article') "
            "AND (p.duplicate_of IS NULL OR p.duplicate_of='')))",
        ]
        params: list[object] = []
        if source_id:
            clauses.append("a.source_id = ?")
            params.append(source_id)
        if query_text:
            clauses.append("(a.title LIKE ? OR a.summary LIKE ? OR a.body_text LIKE ?)")
            needle = f"%{query_text}%"
            params.extend([needle, needle, needle])
        type_expression = _publication_type_sql()
        where = " AND ".join(clauses)
        from_clause = (
            "FROM articles a JOIN sources s ON s.id=a.source_id "
            "LEFT JOIN pages p ON p.url=COALESCE(NULLIF(a.source_page_url, ''), a.url)"
        )
        base_params = tuple(params)
        type_where = " AND publication_type=?" if publication_type in {"news", "notice"} else ""
        type_params: tuple[object, ...] = (publication_type,) if type_where else ()
        count_row = self._fetchone(
            f"""
            SELECT COUNT(*) AS value FROM (
              SELECT {type_expression} AS publication_type,
                     ROW_NUMBER() OVER (
                       PARTITION BY a.source_id, COALESCE(NULLIF(a.content_hash, ''), a.url)
                       ORDER BY a.url
                     ) AS dedupe_rank
              {from_clause}
              WHERE {where}
            ) visible
            WHERE dedupe_rank=1{type_where}
            """,
            base_params + type_params,
        )
        total = int(count_row["value"] if count_row else 0)
        rows = self._fetchall(
            f"""
            SELECT visible.url, visible.source_id, visible.source_name, visible.title, visible.author,
                   visible.published_at, visible.updated_at, visible.category, visible.summary,
                   visible.excerpt, visible.publication_type
            FROM (
              SELECT a.url, a.source_id, s.name AS source_name, a.title, a.author,
                     a.published_at, a.updated_at, a.category, a.summary,
                     substr(a.body_text, 1, 240) AS excerpt,
                     {type_expression} AS publication_type,
                     ROW_NUMBER() OVER (
                       PARTITION BY a.source_id, COALESCE(NULLIF(a.content_hash, ''), a.url)
                       ORDER BY a.url
                     ) AS dedupe_rank
              {from_clause}
              WHERE {where}
            ) visible
            WHERE visible.dedupe_rank=1{type_where}
            ORDER BY visible.published_at DESC, visible.url
            LIMIT ? OFFSET ?
            """,
            base_params + type_params + (page_size, (page - 1) * page_size),
        )
        return rows, total, page

    def article(self, url: str) -> dict[str, object] | None:
        type_expression = _publication_type_sql()
        row = self._fetchone(
            f"""
            SELECT a.*, s.name AS source_name, {type_expression} AS publication_type
            FROM articles a JOIN sources s ON s.id=a.source_id
            LEFT JOIN pages p ON p.url=COALESCE(NULLIF(a.source_page_url, ''), a.url)
            WHERE a.url=? AND s.discovery_only = 0
            """,
            (url,),
        )
        if row is None:
            return None
        images = self._fetchall(
            """
            SELECT am.image_url, am.local_path, am.alt, am.title, am.caption,
                   m.mime_type, m.status
            FROM article_media am LEFT JOIN media m ON m.url=am.image_url
            WHERE am.article_url=? ORDER BY am.image_url
            """,
            (url,),
        )
        row["images"] = images
        return row

    def article_attachments(self, article: dict[str, object]) -> dict[str, ArticleAttachment]:
        """Map source links to downloads only for a visible article in the HTML reader."""
        rows = self._fetchall(
            """
            SELECT url, local_path, size FROM assets
            WHERE source_url IN (?, ?) AND status='ok' AND access_mode='public'
              AND local_path <> ''
            ORDER BY url
            """,
            (article["url"], article.get("source_page_url") or article["url"]),
        )
        attachments: dict[str, ArticleAttachment] = {}
        root = (self.data_dir / "assets").resolve()
        for row in rows:
            path = self.local_path(str(row["local_path"]), "assets")
            if path is None:
                continue
            url = normalize_url(str(row["url"]))
            if not url:
                continue
            filename = Path(unquote(urlsplit(url).path).replace("\\", "/")).name
            if (
                not filename.isprintable()
                or not filename
                or Path(filename).suffix.lower() != path.suffix.lower()
            ):
                filename = f"附件 {len(attachments) + 1}{path.suffix}"
            relative = "assets/" + path.relative_to(root).as_posix()
            attachments[url] = ArticleAttachment(
                name=filename,
                href="/asset?path=" + quote(relative, safe="") + "&download=1",
                size=int(row["size"]),
            )
        return attachments

    def local_path(self, value: str, kind: str) -> Path | None:
        """Resolve only files inside data/media or data/assets."""
        raw = Path(unquote(value))
        root = self.data_dir / kind
        if raw.is_absolute():
            candidate = raw.resolve()
        elif raw.parts and raw.parts[0] == self.data_dir.name:
            candidate = (self.data_dir.parent / raw).resolve()
        else:
            candidate = (self.data_dir / raw).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None


def _escape(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _number(value: object) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _truncate(value: object, length: int = 180) -> str:
    text = "" if value is None else str(value).strip()
    return text if len(text) <= length else f"{text[: length - 1]}…"


def _layout(title: str, content: str, active: str = "/", *, reader: bool = False) -> str:
    def nav_link(path: str, label: str) -> str:
        class_name = ' class="active"' if active == path else ""
        return f'<a href="{path}"{class_name}>{label}</a>'

    brand = (
        '<a class="brand" href="/">USTC Crawl Explorer</a>'
        if reader
        else '<div><h1>USTC Crawl Explorer</h1><p class="subtitle">公开站点新闻、文章和文档的本地只读浏览器。</p></div>'
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{_escape(title)} · USTC Crawl Explorer</title>
  <style>
    :root {{
      color-scheme: light;
      --ink: #27272a;
      --muted: #71717a;
      --line: #d4d4d8;
      --wash: #f4f4f5;
      --blue: rgb(0 195 208);
      --blue-soft: #d8f5f7;
      --link: #0f6f78;
      --primary-ink: #07353a;
      --green: #198754;
      --radius: 8px;
      --shadow: 0 1px 2px rgba(24, 24, 27, .05);
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; color: var(--ink); background: white; font: 15px/1.55 Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
    a {{ color: var(--link); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .shell {{ max-width: 1440px; margin: 0 auto; padding: 28px 34px 64px; }}
    header {{ display: flex; justify-content: space-between; align-items: end; gap: 24px; padding-bottom: 22px; border-bottom: 1px solid var(--line); }}
    h1, h2, h3 {{ margin: 0; letter-spacing: -.025em; }}
    h1 {{ font-size: clamp(27px, 4vw, 44px); line-height: 1.08; }}
    h2 {{ font-size: 22px; }}
    h3 {{ font-size: 16px; }}
    .subtitle {{ margin: 9px 0 0; color: var(--muted); max-width: 720px; }}
    nav {{ display: flex; flex-wrap: wrap; gap: 16px; font-size: 14px; white-space: nowrap; }}
    nav a {{ color: var(--ink); }}
    nav a.active {{ color: var(--link); font-weight: 700; }}
    main {{ padding-top: 26px; }}
    .metrics {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 28px; }}
    .metric {{ padding: 18px 20px; background: var(--wash); border: 1px solid var(--line); border-radius: var(--radius); box-shadow: var(--shadow); }}
    .metric .label {{ color: var(--muted); font-size: 13px; }}
    .metric .value {{ margin-top: 4px; font-size: 30px; line-height: 1.1; font-weight: 750; }}
    .metric .hint {{ margin-top: 6px; color: var(--muted); font-size: 12px; }}
    .columns {{ display: grid; grid-template-columns: minmax(0, 1.08fr) minmax(0, .92fr); gap: 26px; align-items: start; }}
    .section {{ margin-top: 32px; }}
    .section-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 14px; margin-bottom: 12px; }}
    .section-head p {{ margin: 0; color: var(--muted); font-size: 13px; }}
    .table-wrap {{ overflow-x: auto; border: 1px solid var(--line); border-radius: var(--radius); box-shadow: var(--shadow); }}
    .table-wrap:focus-visible {{ outline: 3px solid color-mix(in srgb, var(--blue) 35%, transparent); outline-offset: 2px; }}
    table {{ width: 100%; border-collapse: collapse; min-width: 620px; font-size: 14px; }}
    th, td {{ height: 48px; padding: 10px 12px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: middle; }}
    th {{ color: var(--ink); font-size: 13px; font-weight: 500; white-space: nowrap; }}
    tbody tr {{ transition: background-color .12s ease; }}
    tbody tr:hover {{ background: color-mix(in srgb, var(--wash) 55%, white); }}
    tr:last-child td {{ border-bottom: 0; }}
    td.num, th.num {{ text-align: right; white-space: nowrap; }}
    .muted {{ color: var(--muted); }}
    .small {{ font-size: 13px; }}
    .tag {{ display: inline-flex; align-items: center; min-height: 24px; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 650; white-space: nowrap; }}
    .tag.news {{ color: var(--primary-ink); background: var(--blue-soft); }}
    .tag.notice {{ color: #713f12; background: #fef3c7; }}
    .news-table {{ min-width: 880px; table-layout: fixed; }}
    .news-table.compact {{ min-width: 560px; }}
    .news-table .type-column {{ width: 76px; }}
    .news-table .source-column {{ width: 190px; }}
    .news-table .date-column {{ width: 112px; white-space: nowrap; }}
    .news-table .author-column {{ width: 150px; }}
    .news-title {{ font-weight: 600; line-height: 1.4; }}
    .news-excerpt {{ display: -webkit-box; overflow: hidden; margin-top: 4px; color: var(--muted); font-size: 12px; font-weight: 400; line-height: 1.45; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }}
    .cell-secondary {{ display: block; margin-top: 2px; color: var(--muted); font-size: 12px; line-height: 1.4; }}
    .bar {{ display: flex; height: 10px; overflow: hidden; background: var(--line); }}
    .bar span {{ display: block; min-width: 2px; }}
    .bar .full {{ background: var(--blue); }} .bar .metadata {{ background: #6f9be7; }} .bar .audit {{ background: #a9bfe8; }} .bar .none {{ background: #d9e0ea; }}
    .legend {{ display: flex; flex-wrap: wrap; gap: 15px; margin-top: 8px; color: var(--muted); font-size: 12px; }}
    .legend i {{ display: inline-block; width: 9px; height: 9px; margin-right: 5px; vertical-align: -1px; }}
    .search {{ display: flex; flex-wrap: wrap; gap: 9px; margin-bottom: 18px; }}
    .search-field {{ display: flex; min-width: 0; }}
    .search-field select {{ width: 100%; min-width: 0; }}
    .search-grow {{ flex: 1 1 320px; }}
    input, select, button {{ min-height: 40px; border: 1px solid var(--line); border-radius: var(--radius); background: white; color: var(--ink); font: inherit; padding: 7px 11px; transition: border-color .12s ease, box-shadow .12s ease, background-color .12s ease; }}
    input:focus-visible, select:focus-visible, button:focus-visible {{ border-color: var(--blue); outline: none; box-shadow: 0 0 0 3px color-mix(in srgb, var(--blue) 25%, transparent); }}
    input[type=search] {{ width: 100%; }}
    button {{ background: var(--blue); color: var(--primary-ink); border-color: var(--blue); cursor: pointer; font-weight: 650; }}
    button:hover {{ background: color-mix(in srgb, var(--blue) 88%, black); }}
    .pager {{ display: flex; justify-content: space-between; gap: 12px; margin-top: 16px; color: var(--muted); font-size: 13px; }}
    .reader {{ max-width: 868px; --muted: #56565f; }}
    .reader header {{ align-items: center; flex-flow: row wrap; gap: 12px 20px; padding-bottom: 16px; }}
    .reader .brand {{ color: var(--ink); font-weight: 750; font-size: 18px; letter-spacing: -.025em; }}
    .reader a:focus-visible {{ outline: 2px solid var(--link); outline-offset: 3px; }}
    .article {{ overflow-wrap: anywhere; }}
    .article h1 {{ margin: 10px 0; font-size: clamp(25px, 4vw, 34px); line-height: 1.35; text-wrap: balance; }}
    .article-source, .article-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px 16px; color: var(--muted); font-size: 14px; }}
    .article-source strong {{ color: var(--ink); }}
    .article-meta {{ border-bottom: 1px solid var(--line); padding-bottom: 18px; margin-bottom: 22px; }}
    .article-meta a {{ margin-left: auto; }}
    .article-summary {{ margin: 0 0 20px; padding-left: 14px; border-left: 3px solid var(--link); color: var(--muted); font-size: 16px; line-height: 1.7; }}
    .article-body {{ font-size: 17px; line-height: 1.85; }}
    .article-body a {{ text-decoration: underline; text-underline-offset: .18em; }}
    .article-body p {{ margin: 0 0 1em; text-wrap: pretty; }} .article-body h2, .article-body h3, .article-body h4 {{ margin: 1.4em 0 .55em; }}
    .article-body figure {{ margin-inline: 0; }}
    .article-body img {{ display: block; max-width: 100%; height: auto; margin: 1em auto; }}
    .article-body table {{ min-width: 0; display: block; overflow-x: auto; margin: 1em 0; }}
    .article-body th, .article-body td {{ border: 1px solid var(--line); padding: 7px; text-align: left; vertical-align: top; }}
    .article-body blockquote {{ margin: 1em 0; padding: .6em 1em; border-left: 3px solid var(--line); color: var(--muted); }}
    .article-body pre {{ overflow-x: auto; padding: 12px; background: var(--wash); }}
    .attachments {{ margin-top: 28px; }}
    .attachments h2 {{ font-size: 17px; }}
    .attachments ul {{ margin: 10px 0 0; padding: 0; border: 1px solid var(--line); border-radius: var(--radius); list-style: none; }}
    .attachments li + li {{ border-top: 1px solid var(--line); }}
    .attachments a {{ display: flex; gap: 12px; align-items: center; padding: 14px 16px; font-weight: 600; }}
    .attachments a:hover {{ background: var(--wash); }}
    .attachments small {{ margin-left: auto; white-space: nowrap; color: var(--muted); font-weight: 400; }}
    .attachments svg {{ flex: none; }}
    .image-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 12px; margin: 26px 0; }}
    .image-grid figure {{ margin: 0; }} .image-grid img {{ display: block; width: 100%; max-height: 180px; object-fit: cover; background: var(--wash); }}
    figcaption {{ padding-top: 5px; color: var(--muted); font-size: 12px; }}
    .notice-panel {{ padding: 13px 15px; border: 1px solid color-mix(in srgb, var(--blue) 38%, var(--line)); border-radius: var(--radius); background: var(--blue-soft); color: var(--primary-ink); }}
    .empty-cell {{ height: 96px; text-align: center; }}
    .sr-only {{ position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }}
    code {{ padding: 1px 4px; background: var(--wash); font-size: .92em; }}
    footer {{ margin-top: 42px; padding-top: 14px; border-top: 1px solid var(--line); color: var(--muted); font-size: 12px; }}
    @media (max-width: 850px) {{ .shell {{ padding: 22px 18px 48px; }} header {{ align-items: start; flex-direction: column; }} .metrics {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} .columns {{ grid-template-columns: 1fr; gap: 10px; }} .search-field {{ flex: 1 1 calc(50% - 9px); }} .search-grow {{ flex-basis: 100%; }} }}
    @media (max-width: 460px) {{ .metrics {{ grid-template-columns: 1fr; }} nav {{ gap: 10px; white-space: normal; }} .search-field, .search button {{ flex: 1 1 100%; width: 100%; }} }}
  </style>
</head>
<body>
  <div class="shell{" reader" if reader else ""}">
    <header>
      {brand}
      <nav>
        {nav_link("/", "概览")}{nav_link("/news", "返回新闻与通知" if reader else "新闻与通知")}{nav_link("/sources", "来源")}
      </nav>
    </header>
    <main>{content}</main>
    <footer>本页面只读取本地 SQLite；不会向来源站点发起请求。</footer>
  </div>
</body>
</html>"""


def _metric(label: str, value: object, hint: str = "") -> str:
    return f'<div class="metric"><div class="label">{_escape(label)}</div><div class="value">{_number(value)}</div><div class="hint">{_escape(hint)}</div></div>'


def _source_rows(rows: list[dict[str, object]]) -> str:
    if not rows:
        return '<tr><td colspan="5" class="muted">没有来源数据。</td></tr>'
    return "".join(
        f"""<tr>
          <td><a href="/news?source={quote(str(row["id"]))}">{_escape(row["name"])}</a><div class="muted small">{_escape(row["organization_level"])}</div></td>
          <td class="num">{_number(row["news_pages"])}</td><td class="num">{_number(row["recent_news"])}</td>
          <td class="num">{_number(row["articles"])}</td><td class="num">{_number(row["pending"])}</td>
        </tr>"""
        for row in rows
    )


def _display_date(value: object) -> str:
    text = "" if value is None else str(value).strip()
    return text[:10] if len(text) >= 10 else text or "未记录"


def _news_table(rows: list[dict[str, object]], *, compact: bool = False) -> str:
    column_count = 3 if compact else 5
    if not rows:
        body = (
            f'<tr><td colspan="{column_count}" class="empty-cell muted">'
            "没有找到匹配的文章。</td></tr>"
        )
    else:
        rendered_rows = []
        for row in rows:
            publication_type = str(row.get("publication_type") or "news")
            type_label = "通知" if publication_type == "notice" else "新闻"
            title = row.get("title") or "未命名文章"
            article_url = "/article?url=" + quote(str(row["url"]), safe="")
            excerpt = (
                f'<span class="news-excerpt">{_escape(_truncate(row.get("excerpt")))}</span>'
                if row.get("excerpt")
                else ""
            )
            published_at = row.get("published_at") or ""
            date_cell = (
                f'<time datetime="{_escape(published_at)}" title="{_escape(published_at)}">'
                f"{_escape(_display_date(published_at))}</time>"
            )
            source = _escape(row.get("source_name"))
            category = (
                f'<span class="cell-secondary">{_escape(row.get("category"))}</span>'
                if row.get("category")
                else ""
            )
            if compact:
                title_cell = (
                    f'<a class="news-title" href="{article_url}">{_escape(title)}</a>'
                    f'<span class="cell-secondary">{source}</span>'
                )
                rendered_rows.append(
                    f'<tr><td><span class="tag {_escape(publication_type)}">{type_label}</span></td>'
                    f'<td>{title_cell}</td><td class="date-column">{date_cell}</td></tr>'
                )
                continue
            author = _escape(row.get("author")) if row.get("author") else "—"
            rendered_rows.append(
                f'<tr><td><span class="tag {_escape(publication_type)}">{type_label}</span></td>'
                f'<td><a class="news-title" href="{article_url}">{_escape(title)}</a>{excerpt}</td>'
                f'<td>{source}{category}</td><td class="date-column">{date_cell}</td>'
                f"<td>{author}</td></tr>"
            )
        body = "".join(rendered_rows)
    if compact:
        head = (
            '<tr><th class="type-column">类型</th><th>标题</th>'
            '<th class="date-column">发布日期</th></tr>'
        )
        table_class = "news-table compact"
        label = "最近新闻与通知"
    else:
        head = (
            '<tr><th class="type-column">类型</th><th>标题与摘要</th>'
            '<th class="source-column">来源与栏目</th><th class="date-column">发布日期</th>'
            '<th class="author-column">作者</th></tr>'
        )
        table_class = "news-table"
        label = "新闻与通知结果"
    return (
        f'<div class="table-wrap" role="region" aria-label="{label}" tabindex="0">'
        f'<table class="{table_class}"><thead>{head}</thead><tbody>{body}</tbody></table></div>'
    )


def render_home(store: DashboardStore) -> str:
    summary = store.summary()
    source_rows = store.sources(10)
    news_rows, _, _ = store.news(page=1, page_size=8)
    tiers = {str(row["tier"]): int(row["count"]) for row in summary["tiers"]}  # type: ignore[index]
    total = max(1, int(summary["pages"]))
    tier_html = (
        '<div class="bar">'
        f'<span class="full" style="width:{tiers.get("full_index", 0) / total * 100:.2f}%"></span>'
        f'<span class="metadata" style="width:{tiers.get("metadata_and_assets", 0) / total * 100:.2f}%"></span>'
        f'<span class="audit" style="width:{tiers.get("audit_only", 0) / total * 100:.2f}%"></span>'
        f'<span class="none" style="width:{tiers.get("not_indexed", 0) / total * 100:.2f}%"></span></div>'
        '<div class="legend"><span><i style="background:#2364d2"></i>完整索引</span><span><i style="background:#6f9be7"></i>元数据/附件</span><span><i style="background:#a9bfe8"></i>审计</span><span><i style="background:#d9e0ea"></i>未索引</span></div>'
    )
    content = f"""
      <section class="metrics">
        {_metric("来源站点", summary["sources"], "官方来源")}
        {_metric("已抓取页面", summary["pages"], "SQLite 页面记录")}
        {_metric("可索引新闻", summary["news_indexable"], f"近一年 {summary['recent_news']:,} 页")}
        {_metric("待处理 URL", summary["pending"], "可断点续跑")}
      </section>
      <div class="columns">
        <section>
          <div class="section-head"><h2>来源排行</h2><p><a href="/sources">查看全部来源 →</a></p></div>
          <div class="table-wrap" role="region" aria-label="来源排行" tabindex="0"><table><thead><tr><th>来源</th><th class="num">新闻页</th><th class="num">近一年</th><th class="num">文章</th><th class="num">待处理</th></tr></thead><tbody>{_source_rows(source_rows)}</tbody></table></div>
        </section>
        <section>
          <div class="section-head"><h2>最近文章</h2><p><a href="/news">检索全部 →</a></p></div>
          {_news_table(news_rows, compact=True)}
        </section>
      </div>
      <section class="section">
        <div class="section-head"><h2>页面价值分布</h2><p>按评分后的索引层级</p></div>
        {tier_html}
      </section>
      <section class="section">
        <div class="section-head"><h2>抓取说明</h2><p>更新时间 {_escape(summary.get("last_fetched") or "未知")}</p></div>
        <div class="notice-panel">文章正文、标题、作者、发布时间、图片关联和公开文档均来自本地结构化数据；页面不会自动重新抓取网络。</div>
      </section>
    """
    return _layout("概览", content)


def render_news(store: DashboardStore, params: dict[str, list[str]]) -> str:
    query_text = params.get("q", [""])[0].strip()
    source_id = params.get("source", [""])[0].strip()
    publication_type = params.get("type", [""])[0].strip()
    if publication_type not in {"news", "notice"}:
        publication_type = ""
    try:
        page = int(params.get("page", ["1"])[0])
    except ValueError:
        page = 1
    rows, total, page = store.news(query_text, source_id, page, 30, publication_type)
    sources = store.sources(200)
    source_name = next((str(row["name"]) for row in sources if row["id"] == source_id), "全部来源")
    max_page = max(1, (total + 29) // 30)

    def page_link(target: int) -> str:
        values = {
            "q": query_text,
            "source": source_id,
            "type": publication_type,
            "page": str(target),
        }
        return "/news?" + "&".join(f"{quote(k)}={quote(v)}" for k, v in values.items() if v)

    content = f"""
      <section class="section" style="margin-top:0">
        <div class="section-head"><div><h2>新闻与通知</h2><p>共 {_number(total)} 条匹配记录 · 当前来源：{_escape(source_name)}</p></div></div>
        <form class="search" method="get" action="/news">
          <label class="search-field search-grow"><span class="sr-only">关键词</span><input type="search" name="q" value="{_escape(query_text)}" placeholder="搜索标题、摘要或正文"></label>
          <label class="search-field"><span class="sr-only">来源</span><select name="source"><option value="">全部来源</option>{"".join(f'<option value="{_escape(row["id"])}"{" selected" if row["id"] == source_id else ""}>{_escape(row["name"])}</option>' for row in sources)}</select></label>
          <label class="search-field"><span class="sr-only">类型</span><select name="type"><option value="">新闻与通知</option><option value="news"{" selected" if publication_type == "news" else ""}>仅新闻</option><option value="notice"{" selected" if publication_type == "notice" else ""}>仅通知</option></select></label>
          <button type="submit">搜索</button>
        </form>
        {_news_table(rows)}
        <div class="pager"><span>第 {page} / {max_page} 页</span><span>{f'<a href="{page_link(page - 1)}">← 上一页</a>' if page > 1 else ""}{"　" if page > 1 and page < max_page else ""}{f'<a href="{page_link(page + 1)}">下一页 →</a>' if page < max_page else ""}</span></div>
      </section>
    """
    return _layout("新闻与通知", content, "/news")


def render_sources(store: DashboardStore) -> str:
    rows = store.sources(200)
    content = f"""
      <section class="section" style="margin-top:0">
        <div class="section-head"><div><h2>来源统计</h2><p>按可索引新闻页、近一年新闻页和抓取队列排序。</p></div><p>{_number(len(rows))} 个来源</p></div>
        <div class="table-wrap" role="region" aria-label="来源统计" tabindex="0"><table><thead><tr><th>来源</th><th class="num">页面</th><th class="num">可索引新闻</th><th class="num">近一年新闻</th><th class="num">文章</th><th class="num">待处理</th></tr></thead><tbody>{"".join(f'<tr><td><a href="/news?source={quote(str(row["id"]))}">{_escape(row["name"])}</a><div class="muted small">{_escape(row["organization_level"])}</div></td><td class="num">{_number(row["pages"])}</td><td class="num">{_number(row["news_pages"])}</td><td class="num">{_number(row["recent_news"])}</td><td class="num">{_number(row["articles"])}</td><td class="num">{_number(row["pending"])}</td></tr>' for row in rows)}</tbody></table></div>
      </section>
    """
    return _layout("来源", content, "/sources")


def _render_gallery(article: dict[str, object], inline_paths: set[str]) -> str:
    figures = []
    for image in article.get("images") or []:
        if not isinstance(image, dict) or not image.get("local_path"):
            continue
        path = str(image["local_path"])
        if path in inline_paths:
            continue
        caption = image.get("caption") or image.get("alt") or image.get("title") or ""
        figures.append(
            f'<figure><img loading="lazy" src="/media?path={quote(path, safe="")}" '
            f'alt="{_escape(image.get("alt"))}"><figcaption>{_escape(caption)}</figcaption></figure>'
        )
    return '<div class="image-grid">' + "".join(figures) + "</div>" if figures else ""


def _file_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024**2:
        return f"{size / 1024:.1f} KiB"
    return f"{size / 1024**2:.1f} MiB"


def _render_attachments(attachments: dict[str, ArticleAttachment]) -> str:
    if not attachments:
        return ""
    links = "".join(
        f'<li><a href="{_escape(file.href)}" download="{_escape(file.name)}">'
        f'<span><span class="sr-only">下载 </span>{_escape(file.name)}</span>'
        f"<small>{_file_size(file.size)}</small>"
        '<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/></svg></a></li>'
        for file in attachments.values()
    )
    return (
        '<section class="attachments" aria-labelledby="attachments-title">'
        f'<h2 id="attachments-title">本地附件（{len(attachments)}）</h2><ul>{links}</ul></section>'
    )


def render_article(
    article: dict[str, object], attachments: dict[str, ArticleAttachment] | None = None
) -> str:
    attachments = attachments or {}
    inline_paths: set[str] = set()
    body = _safe_article_html(article, inline_paths=inline_paths, attachments=attachments)
    summary = str(article.get("summary") or "").strip()
    text = str(article.get("body_text") or "").strip()
    if not body:
        text = text or summary
        body = f"<p>{_escape(text or '暂无正文。')}</p>"
    if text.startswith(summary):
        summary = ""
    title = str(article.get("title") or "未命名文章")
    published = (
        f"发布于 {article['published_at']}" if article.get("published_at") else "未记录发布时间"
    )
    notice = article.get("publication_type") == "notice"
    content = f"""
      <article class="article">
        <div class="article-source">
          <span class="tag {"notice" if notice else "news"}">{"通知" if notice else "新闻"}</span>
          <strong>{_escape(article.get("source_name"))}</strong>
          {f"<span>{_escape(article['category'])}</span>" if article.get("category") else ""}
        </div>
        <h1>{_escape(title)}</h1>
        <div class="article-meta">
          <span>{_escape(published)}</span>
          {f"<span>作者：{_escape(article['author'])}</span>" if article.get("author") else ""}
          <a href="{_escape(article.get("url"))}" target="_blank" rel="noreferrer">查看原文 ↗</a>
        </div>
        {f'<p class="article-summary">{_escape(summary)}</p>' if summary else ""}
        <div class="article-body">{body}</div>
        {_render_gallery(article, inline_paths)}
        {_render_attachments(attachments)}
      </article>
    """
    return _layout(title, content, "/news", reader=True)


def _safe_article_html(
    article: dict[str, object],
    *,
    inline_paths: set[str] | None = None,
    attachments: dict[str, ArticleAttachment] | None = None,
) -> str:
    """Render the stored content HTML without executing source-site markup."""

    raw = str(article.get("body_html") or "")
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    container = soup.body or soup
    allowed = {
        "a",
        "blockquote",
        "br",
        "code",
        "div",
        "em",
        "figcaption",
        "figure",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "i",
        "img",
        "li",
        "ol",
        "p",
        "pre",
        "span",
        "strong",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "u",
        "ul",
    }
    image_paths = {
        normalize_url(str(item.get("image_url"))): str(item.get("local_path"))
        for item in article.get("images") or []
        if isinstance(item, dict) and item.get("image_url") and item.get("local_path")
    }
    for node in list(container.find_all(True)):
        # Decomposing or unwrapping an ancestor can detach descendants that
        # were already present in the snapshot returned by ``find_all``.
        # Detached nodes cannot be unwrapped again and used to turn otherwise
        # valid article pages into a dashboard 500 response.
        if node.parent is None:
            continue
        name = str(node.name).lower()
        if name in {
            "script",
            "style",
            "noscript",
            "template",
            "iframe",
            "object",
            "embed",
            "form",
            "input",
            "button",
        }:
            node.decompose()
            continue
        if name not in allowed:
            node.unwrap()
            continue
        for attribute in list(node.attrs):
            if attribute not in {"alt", "title", "colspan", "rowspan", "class", "href", "src"}:
                del node.attrs[attribute]
        if name == "h1":
            node.name = "h2"
        elif name == "a":
            href = str(node.get("href") or "")
            try:
                absolute = urljoin(str(article.get("url") or ""), href)
                scheme = urlsplit(absolute).scheme.lower()
            except ValueError:
                node.unwrap()
                continue
            if not (absolute.startswith("#") or scheme in {"http", "https", "mailto"}):
                node.unwrap()
                continue
            if attachments and (file := attachments.get(normalize_url(absolute))):
                node["href"] = file.href
                node["download"] = file.name
                continue
            node["href"] = absolute
            node["target"] = "_blank"
            node["rel"] = "noreferrer"
        elif name == "img":
            source = normalize_url(str(node.get("src") or ""), str(article.get("url") or ""))
            local_path = image_paths.get(source) if source else None
            if not local_path:
                node.decompose()
                continue
            node.attrs = {
                key: value for key, value in node.attrs.items() if key in {"alt", "title"}
            }
            node["src"] = "/media?path=" + quote(local_path, safe="")
            if inline_paths is not None:
                inline_paths.add(local_path)
    return "".join(str(child) for child in container.contents).strip()


def _json_default(value: object) -> object:
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardHTTPServer

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if parsed.path == "/":
                self._html(render_home(self.server.store))
            elif parsed.path == "/news":
                self._html(render_news(self.server.store, params))
            elif parsed.path == "/sources":
                self._html(render_sources(self.server.store))
            elif parsed.path == "/article":
                self._article(params)
            elif parsed.path == "/media":
                self._file(params, "media")
            elif parsed.path == "/asset":
                self._file(params, "assets", attachment=True)
            elif parsed.path == "/api/summary":
                self._json(self.server.store.summary())
            elif parsed.path == "/api/news":
                self._api_news(params)
            elif parsed.path == "/api/sources":
                self._json({"sources": self.server.store.sources(500)})
            elif parsed.path == "/api/article":
                self._api_article(params)
            else:
                self._error(HTTPStatus.NOT_FOUND, "没有这个页面")
        except (SQLAlchemyError, OSError, ValueError) as error:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"读取本地数据失败：{error}")

    def _article(self, params: dict[str, list[str]]) -> None:
        url = params.get("url", [""])[0]
        article = self.server.store.article(url)
        if article is None:
            self._error(HTTPStatus.NOT_FOUND, "找不到这篇文章")
        else:
            self._html(render_article(article, self.server.store.article_attachments(article)))

    def _api_article(self, params: dict[str, list[str]]) -> None:
        url = params.get("url", [""])[0]
        article = self.server.store.article(url)
        if article is None:
            self._error(HTTPStatus.NOT_FOUND, "找不到这篇文章")
        else:
            self._json(article)

    def _api_news(self, params: dict[str, list[str]]) -> None:
        try:
            page = int(params.get("page", ["1"])[0])
        except ValueError:
            page = 1
        rows, total, page = self.server.store.news(
            params.get("q", [""])[0].strip(),
            params.get("source", [""])[0].strip(),
            page,
            30,
            params.get("type", [""])[0].strip(),
        )
        self._json({"items": rows, "total": total, "page": page})

    def _file(self, params: dict[str, list[str]], kind: str, attachment: bool = False) -> None:
        path = self.server.store.local_path(params.get("path", [""])[0], kind)
        if path is None:
            self._error(HTTPStatus.NOT_FOUND, "文件不存在或不在允许的目录中")
            return
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(path.stat().st_size))
        if attachment:
            # Let the reader's download attribute supply the original name instead of a digest.
            disposition = "attachment"
            if params.get("download") != ["1"]:
                disposition += f"; filename*=UTF-8''{quote(path.name, safe='')}"
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        with path.open("rb") as handle:
            copyfileobj(handle, self.wfile)

    def _html(self, content: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(value, ensure_ascii=False, default=_json_default).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._html(_layout("错误", f'<div class="notice">{_escape(message)}</div>'), status)

    def log_message(self, format: str, *args: object) -> None:
        return


class DashboardHTTPServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], store: DashboardStore) -> None:
        super().__init__(address, DashboardHandler)
        self.store = store


def serve_dashboard(
    db_path: str | Path = "data/crawler.sqlite",
    data_dir: str | Path = "data",
    host: str = "127.0.0.1",
    port: int = 8765,
) -> int:
    store = DashboardStore(db_path, data_dir)
    server = DashboardHTTPServer((host, port), store)
    print(f"USTC crawl explorer: http://{host}:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard")
    finally:
        server.server_close()
        store.close()
    return 0
