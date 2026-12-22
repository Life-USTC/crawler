from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support import store_core
from ustc_crawler.models import PageDocument, SourceConfig
from ustc_crawler.store import Store


class VerifiedListingRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.store = Store(root / "crawler.sqlite", root / "data")
        self.addCleanup(self.store.close)
        self.store.add_source(
            SourceConfig(
                id="news",
                name="News",
                organization_level="office",
                seed_urls=["https://news.example.test/"],
                allowed_hosts=["news.example.test"],
            )
        )

    def _page(
        self,
        url: str,
        *,
        status: int,
        page_kind: str,
        access_mode: str,
        error: str = "",
        depth: int = 3,
        blocked_by_robots: bool = False,
    ) -> PageDocument:
        return PageDocument(
            requested_url=url,
            final_url=url,
            status=status,
            content_type="text/html",
            fetched_at="2026-12-22T12:00:00+08:00",
            title="",
            canonical_url=url,
            html="<html><body>listing</body></html>" if status == 200 else "",
            links=[],
            images=[],
            error=error,
            page_kind=page_kind,
            access_mode=access_mode,
            blocked_by_robots=blocked_by_robots,
        )

    def _verified_listing(self, url: str, *, kind: str = "news_listing", depth: int = 3) -> None:
        self.store.enqueue(url, "news", depth, "https://news.example.test/section/")
        self.store.save_page(
            self._page(url, status=200, page_kind=kind, access_mode="public", depth=depth),
            "news",
            depth,
            "https://news.example.test/section/",
        )
        self.store.mark_done(url)

    def _transport_failure(self, url: str, *, depth: int = 3) -> None:
        self.store.save_page(
            self._page(
                url,
                status=0,
                page_kind="error",
                access_mode="unavailable",
                error="ConnectError: connection refused",
                depth=depth,
            ),
            "news",
            depth,
            "https://news.example.test/section/",
        )
        self.store.mark_done(url, "ConnectError: connection refused")

    def test_one_transport_failure_requeues_verified_listing_despite_old_attempts(self) -> None:
        url = "https://news.example.test/column/41"
        self._verified_listing(url, kind="feed")
        core = store_core(self.store)
        core.execute("UPDATE frontier SET attempts=177 WHERE url=?", (url,))
        core.commit()
        self._transport_failure(url)

        page = core.execute(
            "SELECT status,page_kind,access_mode,error,blocked_by_robots FROM pages WHERE url=?",
            (url,),
        ).fetchone()
        frontier = core.execute(
            "SELECT status,attempts,last_error FROM frontier WHERE url=?", (url,)
        ).fetchone()
        self.assertEqual(
            (page["status"], page["page_kind"], page["access_mode"], page["blocked_by_robots"]),
            (0, "feed", "unavailable", 0),
        )
        self.assertIn("ConnectError", page["error"])
        self.assertEqual((frontier["status"], frontier["attempts"]), ("error", 177))
        self.assertIn("ConnectError", frontier["last_error"])

        self.store.reset_seeds_and_listings({"news": set()})

        self.assertEqual(
            core.execute("SELECT status FROM frontier WHERE url=?", (url,)).fetchone()["status"],
            "pending",
        )

    def test_second_transport_failure_returns_to_existing_retry_cooldown(self) -> None:
        url = "https://news.example.test/column/41"
        self._verified_listing(url)
        core = store_core(self.store)
        core.execute("UPDATE frontier SET attempts=177 WHERE url=?", (url,))
        core.commit()
        self._transport_failure(url)
        self.store.reset_seeds_and_listings({"news": set()})
        self.store.mark_processing(url)
        self._transport_failure(url)

        page = core.execute("SELECT status,page_kind FROM pages WHERE url=?", (url,)).fetchone()
        self.assertEqual((page["status"], page["page_kind"]), (0, "error"))
        self.assertEqual(
            core.execute("SELECT status FROM frontier WHERE url=?", (url,)).fetchone()["status"],
            "error",
        )

        self.store.reset_seeds_and_listings({"news": set()})

        self.assertEqual(
            core.execute("SELECT status FROM frontier WHERE url=?", (url,)).fetchone()["status"],
            "error",
        )
        self.assertFalse(self.store.enqueue(url, "news", 3, "https://news.example.test/section/"))

    def test_successful_retry_restores_normal_listing_refresh(self) -> None:
        url = "https://news.example.test/column/41"
        self._verified_listing(url)
        self._transport_failure(url)
        self.store.reset_seeds_and_listings({"news": set()})
        self.store.mark_processing(url)
        self.store.save_page(
            self._page(url, status=200, page_kind="news_listing", access_mode="public"),
            "news",
            3,
            "https://news.example.test/section/",
        )
        self.store.mark_done(url)

        page = (
            store_core(self.store)
            .execute("SELECT status,page_kind,access_mode,error FROM pages WHERE url=?", (url,))
            .fetchone()
        )
        self.assertEqual(
            (page["status"], page["page_kind"], page["access_mode"]),
            (200, "news_listing", "public"),
        )
        self.assertFalse(page["error"])
        self.store.reset_seeds_and_listings({"news": set()})
        self.assertEqual(
            store_core(self.store)
            .execute("SELECT status FROM frontier WHERE url=?", (url,))
            .fetchone()["status"],
            "pending",
        )

    def test_only_verified_shallow_public_listing_survives_transport_error(self) -> None:
        valid = "https://news.example.test/valid"
        permanent = "https://news.example.test/permanent"
        blocked = "https://news.example.test/blocked"
        private = "https://news.example.test/private"
        deep = "https://news.example.test/deep"
        unknown = "https://news.example.test/unknown"
        article = "https://news.example.test/article"
        wrong_owner = "https://news.example.test/other-owner"
        for url, depth, kind in (
            (valid, 3, "news_listing"),
            (permanent, 3, "news_listing"),
            (blocked, 3, "news_listing"),
            (private, 3, "news_listing"),
            (deep, 4, "news_listing"),
            (article, 3, "news_article"),
        ):
            self._verified_listing(url, depth=depth, kind=kind)

        self._transport_failure(valid)
        self.store.save_page(
            self._page(
                permanent,
                status=404,
                page_kind="error",
                access_mode="unavailable",
                error="http 404",
            ),
            "news",
            3,
        )
        self.store.mark_done(permanent, "http 404")
        self.store.save_page(
            self._page(
                blocked,
                status=0,
                page_kind="error",
                access_mode="blocked",
                error="ConnectError: robots unavailable",
                blocked_by_robots=True,
            ),
            "news",
            3,
        )
        self.store.mark_done(blocked, "ConnectError: robots unavailable")
        self.store.save_page(
            self._page(private, status=200, page_kind="login", access_mode="private"),
            "news",
            3,
        )
        self._transport_failure(deep, depth=4)
        self._transport_failure(article)
        self.store.enqueue(unknown, "news", 3, "https://news.example.test/section/")
        self._transport_failure(unknown)
        self.store.add_source(
            SourceConfig(
                id="other",
                name="Other",
                organization_level="office",
                seed_urls=["https://news.example.test/"],
                allowed_hosts=["news.example.test"],
            )
        )
        self.store.enqueue(wrong_owner, "other", 3, "https://news.example.test/section/")
        self.store.save_page(
            self._page(wrong_owner, status=200, page_kind="news_listing", access_mode="public"),
            "other",
            3,
        )
        self.store.save_page(
            self._page(
                wrong_owner,
                status=0,
                page_kind="error",
                access_mode="unavailable",
                error="ConnectError: connection refused",
            ),
            "news",
            3,
        )
        self.store.mark_done(wrong_owner, "ConnectError: connection refused")

        core = store_core(self.store)
        self.assertEqual(
            core.execute("SELECT page_kind FROM pages WHERE url=?", (valid,)).fetchone()[
                "page_kind"
            ],
            "news_listing",
        )
        for url in (permanent, blocked, private, deep, unknown, article, wrong_owner):
            self.assertEqual(
                core.execute("SELECT page_kind FROM pages WHERE url=?", (url,)).fetchone()[
                    "page_kind"
                ],
                "login" if url == private else "error",
            )
        self.store.reset_seeds_and_listings({"news": set()})
        statuses = {
            url: core.execute("SELECT status FROM frontier WHERE url=?", (url,)).fetchone()[
                "status"
            ]
            for url in (valid, permanent, blocked, private, deep, unknown, article, wrong_owner)
        }
        self.assertEqual(statuses[valid], "pending")
        self.assertEqual(statuses[permanent], "error")
        self.assertEqual(statuses[blocked], "error")
        self.assertEqual(statuses[private], "done")
        self.assertEqual(statuses[deep], "error")
        self.assertEqual(statuses[unknown], "error")
        self.assertEqual(statuses[article], "error")
        self.assertEqual(statuses[wrong_owner], "error")


if __name__ == "__main__":
    unittest.main()
