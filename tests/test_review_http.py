"""Extra HTTP and sitemap checks absent from the original 67 tests.
The Windows fcntl shim fails if used: these do not exercise Linux leadership.
Actual cache transactions use real Windows locking.
"""
import copy
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if os.name == "nt" and "fcntl" not in sys.modules:
    shim = types.ModuleType("fcntl")
    shim.LOCK_EX, shim.LOCK_NB, shim.LOCK_UN = 2, 4, 8
    def unsupported_leader(*args, **kwargs):
        raise AssertionError("Linux leader invoked in an HTTP-only Windows test")
    shim.flock = unsupported_leader
    sys.modules["fcntl"] = shim
import app
import cache_safety as cs
import news_sitemap as news

logging.disable(logging.CRITICAL)
ITEM = dict(url="https://www.artbooms.com/blog/review-http", title="Arte & museo",
            description="Una descrizione", author="natasha barbieri",
            image="https://example.org/image.jpg", published="2026-10-01T10:00:00+02:00",
            modified="2026-10-01T10:00:00+02:00", _fetched_at="2026-10-02T08:00:00Z")
ITEM["_hash"] = cs.article_hash(ITEM)

def cache(*items):
    return {"items": {i["url"]: copy.deepcopy(i) for i in (items or (ITEM,))},
            "cursor": 0, "last_scan": "2026-10-02T08:00:00Z", "links_hash": "fixture"}

class HttpReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.cache, self.feed = self.folder / "articles_cache.json", self.folder / "feed.xml"
        self.patches = [patch.object(app, "CACHE_PATH", str(self.cache)),
                        patch.object(app, "FEED_PATH", str(self.feed)),
                        patch.dict(os.environ, {"CACHE_BOOTSTRAP_REMOTE": "0", "POPULATOR_ENABLED": "0"})]
        for p in self.patches: p.start()
        self.addCleanup(self.cleanup)
        app._snapshot = app._source_token = app._source_digest = None
        cs.atomic_json(self.cache, cache())
        self.client = app.app.test_client()

    def cleanup(self):
        app._snapshot = app._source_token = app._source_digest = None
        for p in reversed(self.patches): p.stop()
        self.tmp.cleanup()

    def test_weak_etag_list_and_wildcard_allow_revalidation(self):
        first = self.client.get("/rss")
        tag = first.headers["ETag"]
        for header in ("W/" + tag, '"unrelated", ' + tag, "*"):
            with self.subTest(header=header):
                response = self.client.get("/rss", headers={"If-None-Match": header})
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.data, b"")
                self.assertEqual(response.headers["ETag"], tag)
                self.assertIn("must-revalidate", response.headers["Cache-Control"])

    def test_changed_article_replaces_etag_and_preserves_guid_and_date(self):
        first = self.client.get("/rss")
        changed = dict(ITEM, title="Titolo corretto", _fetched_at="2026-10-03T10:00:00Z")
        changed["_hash"] = cs.article_hash(changed)
        cs.atomic_json(self.cache, cache(changed))
        response = self.client.get("/rss", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers["ETag"], first.headers["ETag"])
        self.assertIn(b"Titolo corretto", response.data)
        root, old = ET.fromstring(response.data), ET.fromstring(first.data)
        self.assertEqual(root.findtext("./channel/item/guid"), ITEM["url"])
        self.assertEqual(root.findtext("./channel/item/pubDate"), old.findtext("./channel/item/pubDate"))

    def test_warm_cache_update_and_cold_reload_produce_same_editorial_feed(self):
        import websub
        import article_processor
        first = self.client.get("/rss")
        # Use the same merge path as automatic discovery.
        new = dict(ITEM, url="https://www.artbooms.com/blog/new-revision-test",
                   title="Nuovo articolo", published="2026-10-02T10:00:00+02:00",
                   _fetched_at="2026-10-02T10:01:00+02:00")
        new["_hash"] = cs.article_hash(new)
        with patch.object(article_processor, "CACHE_PATH", str(self.cache)):
            article_processor._commit_cache({"items": {new["url"]: new}})
        warm = self.client.get("/rss", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(warm.status_code, 200)
        self.assertIn(new["url"].encode(), warm.data)
        self.assertEqual(self.client.get("/rss", headers={"If-None-Match": warm.headers["ETag"]}).status_code, 304)
        persisted = self.cache.read_bytes()
        # Emulate losing all RAM and the generated XML while preserving JSON.
        self.feed.unlink()
        app._snapshot = app._source_token = app._source_digest = None
        app.start_worker()
        cold = self.client.get("/rss")
        self.assertEqual(cold.status_code, 200)
        self.assertEqual(websub.feed_versions(warm.data), websub.feed_versions(cold.data))
        self.assertEqual(app._editorial_xml(warm.data), app._editorial_xml(cold.data))
        self.assertEqual(self.cache.read_bytes(), persisted)

    def test_last_modified_cannot_hide_changed_feed_when_etag_misses(self):
        self.client.get("/rss")
        cs.atomic_json(self.cache, cache(dict(ITEM, description="Testo cambiato")))
        response = self.client.get("/rss", headers={"If-Modified-Since": "Fri, 01 Jan 2100 00:00:00 GMT",
                                                    "If-None-Match": '"stale-validator"'})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Testo cambiato", response.data)

    def test_corrupt_feed_is_repaired_from_last_valid_snapshot(self):
        first = self.client.get("/rss")
        self.feed.write_bytes(b"<rss><broken>")
        response = self.client.get("/rss")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, first.data)
        self.assertEqual(response.headers["ETag"], first.headers["ETag"])
        self.assertEqual(self.feed.read_bytes(), first.data)

    def test_bad_cache_exposes_archival_fallback(self):
        first = self.client.get("/rss")
        self.cache.write_text("{", encoding="utf-8")
        history = self.client.get("/rss", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.data, first.data)
        self.assertEqual(history.headers["X-Artbooms-Feed-State"], "stale")
        self.assertEqual(history.headers["Cache-Control"], "no-store")
        self.assertNotIn("Link", history.headers)
        self.assertNotIn("Link", first.headers)
        self.assertNotIn("ETag", history.headers)

    def test_single_complete_feed_and_removed_short_feed(self):
        instant = datetime(2026, 10, 2, tzinfo=timezone.utc)
        items = [dict(ITEM, url=f'{ITEM["url"]}-{index}',
                      published=(instant + timedelta(minutes=index)).isoformat())
                 for index in range(40)]
        cs.atomic_json(self.cache, cache(*items))
        history = self.client.get("/rss")
        self.assertEqual(history.status_code, 200)
        root = ET.fromstring(history.data)
        self.assertEqual(root.findtext("./channel/title"), "ARTBOOMS")
        links = root.findall("./channel/{http://www.w3.org/2005/Atom}link")
        self.assertEqual([link.get("href") for link in links if link.get("rel") == "self"],
                         [app.FEED_SELF_URL])
        self.assertTrue(any(link.get("rel") == "hub" for link in links))
        self.assertEqual([guid.text for guid in root.findall("./channel/item/guid")],
                         [item["url"] for item in reversed(items)])
        for host in ("rss.artbooms.com", "artbooms-rss-x6pc.onrender.com"):
            for method in ("GET", "HEAD"):
                response = self.client.open("/rss-recent", method=method,
                                            base_url=f"https://{host}")
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response.headers)
        home = self.client.get("/").data
        self.assertIn(f'href="{app.FEED_SELF_URL}"'.encode(), home)
        self.assertNotIn(b"/rss-recent", home)

    def test_expired_discovery_cannot_revalidate_recent_endpoints(self):
        with patch.object(app, "_worker_started_at", 1.0), patch.object(app.time, "time", return_value=2000), \
             patch.object(news, "LOCAL_CACHE_PATH", str(self.cache)):
            cs.atomic_json(app._discovery_path(), {"at": 1000, "partial": False})
            for path in ("/news-sitemap.xml",):
                response = self.client.get(path, headers={"If-None-Match": "*"})
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("ETag", response.headers)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(self.client.get("/healthz").headers["X-Artbooms-Discovery"], "stale")
            self.assertEqual(self.client.get("/rss").status_code, 200)

    def test_expired_discovery_keeps_confirmed_news_on_public_route(self):
        publication = dict(ITEM, published=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
        cs.atomic_json(self.cache, cache(publication))
        with patch.object(app, "_worker_started_at", 1.0), patch.object(app.time, "time", return_value=2000), \
             patch.object(news, "LOCAL_CACHE_PATH", str(self.cache)):
            cs.atomic_json(app._discovery_path(), {"at": 1000, "partial": False})
            response = self.client.get("/news-sitemap.xml", headers={"If-None-Match": "*"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Artbooms-Discovery"], "stale")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("ETag", response.headers)
        self.assertIn(b"<news:news>", response.data)
        self.assertIn(publication["url"].encode(), response.data)

    def test_partial_discovery_preserves_available_content_and_reports_status(self):
        with patch.object(app, "_worker_started_at", 1.0), patch.object(app.time, "time", return_value=2000), \
             patch.object(app, "generate_recent_items", side_effect=app.RecentMetadataIncomplete("fixture")):
            app._discover_recent()
            history = self.client.get("/rss")
            self.assertEqual(history.status_code, 200)
            self.assertIn(ITEM["url"].encode(), history.data)
            self.assertEqual(self.client.get("/healthz").headers["X-Artbooms-Discovery"], "partial")

    def test_no_cache_and_no_xml_fail_startup_and_return_retryable_503(self):
        self.cache.unlink()
        with self.assertRaises(RuntimeError): app.start_worker()
        response = self.client.get("/rss")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Retry-After"], "120")
        self.assertNotIn("ETag", response.headers)

    def test_cache_download_serves_latest_complete_json_without_conditional_304(self):
        first = self.client.get("/cache/download")
        tag = first.headers["ETag"]
        first.close()
        cs.atomic_json(self.cache, cache(dict(ITEM, title="Cache corrente")))
        response = self.client.get("/cache/download", headers={"If-None-Match": tag})
        try:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.data)["items"][ITEM["url"]]["title"], "Cache corrente")
            self.assertIn("must-revalidate", response.headers["Cache-Control"])
        finally:
            response.close()

    def test_bootstrap_preserves_github_editorial_correction_and_render_only_article(self):
        render_only = dict(ITEM, url=ITEM["url"] + "-new")
        cs.atomic_json(self.cache, cache(ITEM, render_only))
        manual = dict(ITEM, title="Correzione editoriale GitHub")
        with patch.dict(os.environ, {"CACHE_BOOTSTRAP_REMOTE": "1"}), \
             patch.object(app.requests, "get", return_value=Mock(json=lambda: cache(manual))):
            app.bootstrap_cache()
        stored = json.loads(self.cache.read_text(encoding="utf-8"))["items"]
        self.assertEqual(stored[ITEM["url"]]["title"], manual["title"])
        self.assertIn(render_only["url"], stored)

    def test_news_route_uses_fresh_local_cache_before_github_persistence(self):
        fresh = dict(ITEM, published=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
        cs.atomic_json(self.cache, cache(fresh))
        with patch.object(news, "LOCAL_CACHE_PATH", str(self.cache)), \
             patch.object(news.requests, "get", side_effect=AssertionError("Unexpected GitHub read")) as remote:
            response = self.client.get("/news-sitemap.xml")
        self.assertEqual(response.status_code, 200)
        remote.assert_not_called()
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9",
              "n": "http://www.google.com/schemas/sitemap-news/0.9"}
        root = ET.fromstring(response.data)
        self.assertEqual([n.text for n in root.findall("s:url/s:loc", ns)], [fresh["url"]])
        self.assertEqual(root.findtext("s:url/n:news/n:publication_date", namespaces=ns),
                         datetime.fromisoformat(fresh["published"]).replace(microsecond=0).isoformat())

class SitemapReviewTests(unittest.TestCase):
    def render(self, items, instant, **request_options):
        class FixedDateTime(datetime):
            @classmethod
            def utcnow(cls): return instant.replace(tzinfo=None)
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)
        with (
            patch.object(news.datetime, "datetime", FixedDateTime),
            patch.object(news, "_load_local_items", return_value=items),
            patch.object(news, "_load_remote_items", return_value=items),
        ):
            return app.app.test_client().get("/news-sitemap.xml", **request_options)

    def test_robots_declares_the_public_news_sitemap_and_allows_crawling(self):
        response = app.app.test_client().get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/plain")
        self.assertEqual(response.get_data(as_text=True).splitlines(),
                         ["User-agent: *", "Disallow:", "", f"Sitemap: {news.NEWS_SITEMAP_URL}", f"Sitemap: {app.FEED_SELF_URL}"])

    def test_news_etag_tracks_new_publication_edits_and_expiry(self):
        published = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)
        item = dict(ITEM, published=published.isoformat())
        second_time = published + timedelta(hours=1)
        second = dict(item, url=item["url"] + "-new", published=second_time.isoformat())
        before = self.render([item], published)
        old_tag = before.headers["ETag"]

        stable = self.render([dict(item, author="Nuova firma")], second_time,
                             headers={"If-None-Match": old_tag})
        self.assertEqual(stable.status_code, 304)
        self.assertEqual(stable.data, b"")
        self.assertEqual(stable.headers["ETag"], old_tag)
        self.assertIn("must-revalidate", stable.headers["Cache-Control"])

        added = self.render([item, second], second_time, headers={"If-None-Match": old_tag})
        self.assertEqual(added.status_code, 200)
        self.assertNotEqual(added.headers["ETag"], old_tag)
        self.assertIn(second["url"].encode(), added.data)
        edited = dict(second, title="Titolo editoriale aggiornato")
        changed = self.render([item, edited], second_time,
                              headers={"If-None-Match": added.headers["ETag"]})
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed.headers["ETag"], added.headers["ETag"])
        self.assertIn(edited["title"].encode(), changed.data)

        expiry = second_time + timedelta(hours=48)
        warm = self.render([edited], expiry - timedelta(seconds=1))
        after = self.render([edited], expiry, headers={"If-None-Match": warm.headers["ETag"]})
        self.assertEqual(after.status_code, 200)
        self.assertNotEqual(after.headers["ETag"], warm.headers["ETag"])
        self.assertIn(second["url"].encode(), after.data)
        self.assertNotIn(b"<news:news>", after.data)
        cached = self.render([edited], expiry, headers={"If-None-Match": after.headers["ETag"]})
        self.assertEqual(cached.status_code, 304)

    def test_unavailable_sitemap_does_not_validate_a_cached_success(self):
        with patch.object(news, "_load_local_items", side_effect=ValueError()), \
             patch.object(news, "_load_remote_items", side_effect=ValueError()):
            response = app.app.test_client().get("/news-sitemap.xml", headers={"If-None-Match": "*"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("ETag", response.headers)

    def test_exact_48h_boundary_is_not_news_but_one_second_inside_is(self):
        instant = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)
        boundary = dict(ITEM, url=ITEM["url"] + "-old", published=(instant - timedelta(hours=48)).isoformat())
        inside = dict(ITEM, url=ITEM["url"] + "-recent",
                      published=(instant - timedelta(hours=48) + timedelta(seconds=1)).isoformat())
        root = ET.fromstring(self.render([boundary, inside], instant).data)
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9",
              "n": "http://www.google.com/schemas/sitemap-news/0.9"}
        self.assertEqual([n.text for n in root.findall("s:url/s:loc", ns)], [inside["url"]])
        self.assertEqual(len(root.findall("s:url/n:news", ns)), 1)

    def test_sitemap_limits_news_to_newest_1000_with_deterministic_ties(self):
        instant = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)
        items = [dict(ITEM, url=ITEM["url"] + f"-{i:04d}",
                      published=(instant - timedelta(minutes=i // 2 + 1)).isoformat()) for i in range(1005)]
        root = ET.fromstring(self.render(list(reversed(items)), instant).data)
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9",
              "n": "http://www.google.com/schemas/sitemap-news/0.9"}
        self.assertEqual(len(root.findall("s:url/n:news", ns)), 1000)
        self.assertEqual([n.text for n in root.findall("s:url/s:loc", ns)], [i["url"] for i in items[:1000]])

if __name__ == "__main__":
    unittest.main(verbosity=2)


