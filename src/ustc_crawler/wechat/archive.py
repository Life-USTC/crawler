"""Local account ledger. An input page and its checkpoint commit together."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from .records import Account, Post, date_string

SCHEMA = """
CREATE TABLE accounts(
    mp_id TEXT PRIMARY KEY, name TEXT NOT NULL, aliases TEXT NOT NULL
);
CREATE TABLE posts(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE NOT NULL, mp_id TEXT NOT NULL REFERENCES accounts,
    title TEXT NOT NULL, published INTEGER NOT NULL, updated INTEGER NOT NULL,
    author TEXT NOT NULL, summary TEXT NOT NULL, cover TEXT NOT NULL, body TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('available','deleted','restricted')),
    origin TEXT NOT NULL, aid TEXT NOT NULL, campus_url TEXT NOT NULL,
    gallery_size INTEGER NOT NULL DEFAULT 0, observed INTEGER NOT NULL DEFAULT 0,
    albums TEXT NOT NULL DEFAULT '[]'
);
CREATE UNIQUE INDEX article_identity ON posts(mp_id,aid) WHERE aid!='';
CREATE INDEX account_date ON posts(mp_id,published DESC,url);
CREATE INDEX changed ON posts(mp_id,seq);
CREATE TABLE queued(
    destination TEXT NOT NULL, url TEXT NOT NULL REFERENCES posts(url),
    seq INTEGER NOT NULL, event_id TEXT NOT NULL, supersedes TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(destination,url)
);
CREATE TABLE progress(
    mp_id TEXT NOT NULL REFERENCES accounts, origin TEXT NOT NULL, mode TEXT NOT NULL,
    cursor TEXT NOT NULL, complete INTEGER NOT NULL, error TEXT NOT NULL,
    PRIMARY KEY(mp_id,origin,mode)
);
PRAGMA user_version = 2;
"""


@contextmanager
def open_archive(path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if read_only else ""), uri=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if not tables and not read_only:
            db.executescript("BEGIN;\n" + SCHEMA + "\nCOMMIT;")
        elif not {"accounts", "posts", "progress", "queued"} <= tables or version not in (1, 2):
            raise ValueError("not a WeChat archive")
        elif version == 1 and not read_only:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                    db.execute("ALTER TABLE posts ADD COLUMN albums TEXT NOT NULL DEFAULT '[]'")
                    db.execute("ALTER TABLE queued ADD COLUMN supersedes TEXT NOT NULL DEFAULT ''")
                    db.execute("PRAGMA user_version = 2")
        yield db
    finally:
        db.close()


def register(db: sqlite3.Connection, accounts: Iterable[Account], *, curated: bool = False) -> None:
    with db:
        for account in accounts:
            row = db.execute(
                "SELECT name,aliases FROM accounts WHERE mp_id=?", (account.mp_id,)
            ).fetchone()
            name = account.name if curated or not row else row["name"]
            names = list(account.aliases)
            if row:
                names.extend([*json.loads(row["aliases"]), row["name"], account.name])
            aliases = [alias for alias in dict.fromkeys(names) if alias and alias != name]
            db.execute(
                """INSERT INTO accounts VALUES (?,?,?) ON CONFLICT(mp_id) DO UPDATE SET
                    name=excluded.name,aliases=excluded.aliases""",
                (account.mp_id, name, json.dumps(aliases, ensure_ascii=False)),
            )


def select_accounts(accounts: list[Account], selectors: list[str]) -> list[Account]:
    if not selectors:
        return accounts
    wanted = set()
    for selector in selectors:
        matches = [a.mp_id for a in accounts if a.matches(selector)]
        if len(matches) != 1:
            raise ValueError("account selector missing or ambiguous")
        wanted.add(matches[0])
    return [a for a in accounts if a.mp_id in wanted]


def accounts_in(db: sqlite3.Connection, selectors: list[str]) -> list[Account]:
    return select_accounts(
        [
            Account(r["mp_id"], r["name"], tuple(json.loads(r["aliases"])))
            for r in db.execute("SELECT * FROM accounts ORDER BY mp_id")
        ],
        selectors,
    )


def row_albums(row: sqlite3.Row) -> tuple[str, ...]:
    # A read-only v1 ledger is still usable before the first writer upgrades it.
    return tuple(json.loads(row["albums"])) if "albums" in row.keys() else ()


_POST_COLUMNS = tuple(k for k in Post.__dataclass_fields__ if k not in {"albums", "allow_undated"})


def row_post(row: sqlite3.Row) -> Post:
    fields = {k: row[k] for k in _POST_COLUMNS}
    return Post(
        **fields, albums=row_albums(row), allow_undated=row["origin"] in {"we-mp-rss", "export"}
    )


def save_post(db: sqlite3.Connection, item: Post, origin: str, *, observed: int = 0) -> str:
    if item.aid:
        known = db.execute(
            "SELECT url FROM posts WHERE mp_id=? AND aid=? AND aid!=''", (item.mp_id, item.aid)
        ).fetchone()
        if known and known[0] != item.url:
            # Keep the first published permalink stable across short and long links.
            if db.execute("SELECT 1 FROM posts WHERE url=?", (item.url,)).fetchone():
                raise ValueError("conflicting article permalink")
            item = replace(item, url=known[0])
    previous = db.execute("SELECT * FROM posts WHERE url=?", (item.url,)).fetchone()
    if previous:
        if previous["mp_id"] != item.mp_id:
            raise ValueError("conflicting article owner")
        if item.aid and previous["aid"] and previous["aid"] != item.aid:
            raise ValueError("conflicting article identity")
        if not item.aid and previous["aid"]:
            item = replace(item, aid=previous["aid"])
        old = row_post(previous)
        prior_seen = previous["observed"] if previous["origin"] == origin else 0
        # Local collection time breaks ties for edits without a publisher edit
        # time. It is never exposed to the reader as a publication timestamp.
        if observed and observed < prior_seen and item.updated <= old.updated:
            return "unchanged"
        # RSS entries do not prove that a withdrawn item has been reinstated.
        if old.state == "deleted" or (
            old.state == "restricted"
            and item.state == "available"
            and (
                origin not in {"wechatmp", "we-mp-rss"}
                or (item.updated, observed) <= (old.updated, prior_seen)
            )
        ):
            return "unchanged"
        if item.state == old.state == "available":
            # A campus citation never replaces a dated original. Resolve
            # equal-time edits deterministically across overlapping providers.
            # An old wechat-feeds timestamp may refer to delivery rather than
            # publication. Only use it until we have a dated original.
            if origin == "wechat-feeds" and old.published:
                return "unchanged"
            if origin == "export" and not item.published and old.published:
                # An export with no send date can fill a body, even if its edit
                # timestamp is newer. It cannot replace a dated original.
                prefer_item = False
            elif previous["origin"] == "export" and not old.published and item.published:
                prefer_item = True
            elif previous["origin"] == "wechat-feeds":
                prefer_item = bool(item.published)
            elif origin == "wechat-feeds":
                prefer_item = True
            elif origin == "wechatmp" and previous["origin"] in {"we-mp-rss", "wewe-rss"}:
                prefer_item = True
            elif previous["origin"] == "wechatmp" and origin in {"we-mp-rss", "wewe-rss"}:
                # A feed's publish_time can refer to a later edit. Add any
                # missing fields without relabeling the original send time.
                prefer_item = False
            else:
                rank = {"campus": 0, "wewe-rss": 1, "we-mp-rss": 2, "wechatmp": 3, "export": 4}
                prefer_item = (item.updated, rank[origin], observed) >= (
                    old.updated,
                    rank[previous["origin"]],
                    previous["observed"],
                )
            if (
                origin == "campus"
                and old.campus_url
                and old.campus_url != item.campus_url
                and (old.body or not item.body)
            ):
                return "unchanged"
            newer, older = (item, old) if prefer_item else (old, item)
            if not prefer_item:
                origin = previous["origin"]
                observed = previous["observed"]
            item = replace(
                newer,
                gallery_size=newer.gallery_size if newer.body else older.gallery_size,
                # A later native record may remove an album. A campus copy or
                # generic RSS item without album data cannot establish removal.
                albums=newer.albums if origin == "wechatmp" else newer.albums or older.albums,
                **{
                    k: getattr(newer, k) or getattr(older, k)
                    for k in ("author", "summary", "cover", "body", "campus_url", "aid")
                },
            )
            if (
                newer.body
                and not newer.campus_url
                and older.campus_url
                and newer.body != older.body
            ):
                item = replace(item, campus_url="")
        if (
            old == item
            and previous["origin"] == origin
            and all(previous[k] == getattr(item, k) for k in _POST_COLUMNS)
        ):
            if observed > prior_seen:
                db.execute("UPDATE posts SET observed=? WHERE url=?", (observed, item.url))
            return "unchanged"
    db.execute(
        """INSERT INTO posts (url,mp_id,title,published,updated,author,summary,cover,body,state,origin,aid,campus_url,gallery_size,observed,albums)
        VALUES (:url,:mp_id,:title,:published,:updated,:author,:summary,:cover,:body,:state,:origin,:aid,:campus_url,:gallery_size,:observed,:albums)
        ON CONFLICT(url) DO UPDATE SET seq=excluded.seq,title=excluded.title,published=excluded.published,
        updated=excluded.updated,author=excluded.author,summary=excluded.summary,cover=excluded.cover,
        body=excluded.body,state=excluded.state,origin=excluded.origin,aid=excluded.aid,
        campus_url=excluded.campus_url,gallery_size=excluded.gallery_size,observed=excluded.observed,
        albums=excluded.albums""",
        {
            **asdict(item),
            "origin": origin,
            "observed": observed,
            "albums": json.dumps(item.albums, ensure_ascii=False),
        },
    )
    return "updated" if previous else "inserted"


def progress(db: sqlite3.Connection, mp_id: str, origin: str, mode: str) -> tuple[dict, bool]:
    row = db.execute(
        "SELECT cursor,complete FROM progress WHERE mp_id=? AND origin=? AND mode=?",
        (mp_id, origin, mode),
    ).fetchone()
    return (json.loads(row[0]), bool(row[1])) if row else ({}, False)


def checkpoint(
    db: sqlite3.Connection,
    mp_id: str,
    origin: str,
    mode: str,
    cursor: dict,
    *,
    complete: bool = False,
    error: str = "",
) -> None:
    db.execute(
        """INSERT INTO progress VALUES (?,?,?,?,?,?) ON CONFLICT(mp_id,origin,mode)
                DO UPDATE SET cursor=excluded.cursor,complete=excluded.complete,error=excluded.error""",
        (mp_id, origin, mode, json.dumps(cursor), int(complete), error),
    )


def inventory(db: sqlite3.Connection, accounts: list[Account]) -> list[dict]:
    result = []
    for account in accounts:
        counts = dict(
            db.execute(
                """
            SELECT count(*) AS records, count(*) FILTER (WHERE state='available') AS available,
            count(*) FILTER (WHERE state='deleted') AS deleted,
            count(*) FILTER (WHERE state='restricted') AS restricted,
            count(*) FILTER (WHERE body!='' AND gallery_size=0) AS bodies,
            count(*) FILTER (WHERE gallery_size>0) AS galleries,
            coalesce(sum(gallery_size),0) AS gallery_images,
            count(*) FILTER (WHERE cover!='') AS covers,
            count(*) FILTER (WHERE summary!='') AS summaries,
            min(published) FILTER (WHERE state='available' AND published>0) AS earliest,
            max(published) FILTER (WHERE state='available') AS latest
            FROM posts WHERE mp_id=?""",
                (account.mp_id,),
            ).fetchone()
        )
        for name in ("earliest", "latest"):
            counts[name] = date_string(counts[name])
        scans = [
            dict(row)
            for row in db.execute(
                "SELECT origin,mode,complete,error FROM progress WHERE mp_id=? ORDER BY origin,mode",
                (account.mp_id,),
            )
        ]
        result.append({"source_id": account.source_id, **asdict(account), **counts, "scans": scans})
    return result
