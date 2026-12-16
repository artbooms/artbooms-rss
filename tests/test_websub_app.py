"""Offline integration of ingestion, atomic RSS publication and WebSub state."""
import copy
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if os.name == "nt" and "fcntl" not in sys.modules:
    shim = types.ModuleType("fcntl")
    shim.LOCK_EX, shim.LOCK_NB, shim.LOCK_UN = 2, 4, 8
    def no_native_leader(*args, **kwargs):
        raise AssertionError("Linux background leadership is not used by Flask tests")
    shim.flock = no_native_leader
    sys.modules["fcntl"] = shim

with patch.dict(os.environ, {"CACHE_BOOTSTRAP_REMOTE": "0", "POPULATOR_ENABLED": "0"}), \
     patch.object(requests.Session, "request", side_effect=AssertionError("Network during import")):
    import app
    import article_processor as processor
    import cache_safety
    import news_sitemap
    import websub
    from news_sitemap_retry import PendingNewsNotifications


def fresh_module(filename, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


class WebSubApplicationTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temporary = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.cache_path = Path(temporary) / "cache.json"
        self.feed_path = Path(temporary) / "feed.xml"
        self.state_path = str(self.cache_path) + ".websub.json"
        self.stack.enter_context(patch.dict(os.environ, {
            "CACHE_BOOTSTRAP_REMOTE": "0", "POPULATOR_ENABLED": "0", "WEBSUB_STATE_PATH": ""}))
        self.stack.enter_context(patch.object(app, "CACHE_PATH", str(self.cache_path)))
        self.stack.enter_context(patch.object(app, "FEED_PATH", str(self.feed_path)))
        self.stack.enter_context(patch.object(processor, "CACHE_PATH", str(self.cache_path)))
        self.stack.enter_context(patch.object(processor, "MAX_BATCH", 3))
        self.stack.enter_context(patch.object(news_sitemap, "LOCAL_CACHE_PATH", str(self.cache_path)))
        self.stack.enter_context(patch.object(news_sitemap, "LOCAL_FIRST", True))
        self.stack.enter_context(patch.object(requests.Session, "request",
                                             side_effect=AssertionError("Unexpected network")))
        self.now = 1000.0
        self.stack.enter_context(patch.object(websub.time, "time", side_effect=lambda: self.now))
        self.public_override = None
        self.public = self.stack.enter_context(patch.object(websub.requests, "get", side_effect=self.public_feed))
        self.hub = self.stack.enter_context(patch.object(websub.requests, "post", return_value=Mock(status_code=204, headers={})))
        app._snapshot = app._source_token = app._source_digest = None
        self.addCleanup(self.reset_application)
        instant = datetime.now(timezone.utc)
        self.old = dict(url="https://www.artbooms.com/blog/websub-old", title="Articolo precedente",
                        description="Archivio", author="natasha barbieri", image="https://example.org/old.jpg",
                        published=(instant - timedelta(days=3)).isoformat())
        self.old["_hash"] = cache_safety.article_hash(self.old)
        self.new = dict(url="https://www.artbooms.com/blog/websub-new", title="Nuovo articolo",
                        description="Nuova pubblicazione", author="natasha barbieri",
                        image="https://example.org/new.jpg", published=(instant - timedelta(hours=1)).isoformat())
        cache_safety.atomic_json(str(self.cache_path), {
            "items": {self.old["url"]: copy.deepcopy(self.old)}, "cursor": 7,
            "last_scan": (instant - timedelta(hours=3)).isoformat(), "links_hash": "baseline"})
        self.client = app.app.test_client()
        app.start_worker()
        self.baseline = self.client.get("/rss")
        self.assertEqual(self.baseline.status_code, 200)
        self.assertEqual(self.state()["pending"], [])
        self.public.assert_not_called()
        self.hub.assert_not_called()

    def test_rss_websub_retry_not_skipped_on_failed_rebuild(self):
        # The previous leader always allowed durable WebSub retries; the
        # publisher itself checks public GUIDs before contacting the hub.
        from queue import Queue
        calls = []
        with patch.object(app, "_notifications", Queue()), \
             patch.object(app, "rebuild_feed", return_value=False), \
             patch.object(app, "_feed_build_failed", True), \
             patch.object(app, "_notify_websub", side_effect=lambda: calls.append("rss")), \
             patch.object(app, "_notify_news_sitemap", side_effect=lambda *a, **k: calls.append("news")) as news:
            app._publish_notifications()
        self.assertEqual(calls, ["rss", "news"])
        news.assert_called_once_with([], False, saved_items={})

    def reset_application(self):
        app._snapshot = app._source_token = app._source_digest = None
        for name in ("_websub_fresh_app", "_websub_fresh_state"):
            sys.modules.pop(name, None)

    def state(self):
        return json.loads(Path(self.state_path).read_text(encoding="utf-8"))

    def public_feed(self, url, **kwargs):
        self.assertEqual(url, websub.FEED_SELF_URL)
        # Exercise the real RSS endpoint inside readiness: it must not deadlock
        # with a state transaction or accidentally publish from a request.
        result = self.client.get("/rss")
        self.assertEqual(result.status_code, 200)
        content = self.public_override if self.public_override is not None else result.data
        return Mock(status_code=200, content=content, headers={})

    def ingest(self, news_urls=None, *, notify_early=False):
        def parse(url, session=None):
            self.assertIn(url, (self.old["url"], self.new["url"]))
            return copy.deepcopy(self.new if url == self.new["url"] else self.old)
        with patch.object(processor, "_scan_archive", return_value=[self.old["url"], self.new["url"]]), \
             patch.object(processor, "parse_article", side_effect=parse), \
             patch.object(processor.time, "sleep"):
            return app._update_once(news_urls, notify_early=notify_early)

    def news_publication_context(self):
        self.now = datetime.now(timezone.utc).timestamp()
        self.tick = 100.0
        self.stack.enter_context(patch.object(app, "_news_publication_queue", PendingNewsNotifications()))
        self.stack.enter_context(patch.object(app.time, "monotonic", side_effect=lambda: self.tick))
        original_public = self.public_feed
        def both_public_documents(url, **kwargs):
            if url == news_sitemap.NEWS_SITEMAP_URL:
                result = self.client.get("/news-sitemap.xml")
                return Mock(status_code=result.status_code, content=result.data, headers={})
            return original_public(url, **kwargs)
        self.public.side_effect = both_public_documents

    def test_failed_xml_topic_recovers_on_idle_cycle_without_replaying_rss(self):
        self.news_publication_context()
        urls = []
        self.assertEqual(self.ingest(urls), (True, True))
        # First RSS ACK succeeds; XML hub failure must remain independently retryable.
        self.hub.side_effect = [Mock(status_code=204, headers={}), Mock(status_code=503, headers={}),
                                Mock(status_code=204, headers={})]
        app._notify_websub()
        app._notify_news_sitemap(urls, True)
        self.assertIn(self.new["url"], app._news_publication_queue.pending)
        self.assertEqual(self.state()["pending"], [])
        # Serving public documents never sends notifications from an HTTP request.
        self.client.get("/rss")
        self.client.get("/news-sitemap.xml")
        self.assertEqual(self.hub.call_count, 2)
        self.tick += 120
        self.assertEqual(self.ingest(), (False, False))
        app._notify_news_sitemap([], False)
        app._notify_websub()
        self.assertEqual(app._news_publication_queue.pending, {})
        topics = [call.kwargs["data"]["hub.url"] for call in self.hub.call_args_list]
        self.assertEqual(topics.count(websub.FEED_SELF_URL), 1)
        self.assertEqual(topics.count(news_sitemap.NEWS_SITEMAP_URL), 2)

    def test_new_story_is_published_before_archive_maintenance(self):
        self.news_publication_context()
        new_url, old_url = self.new["url"], self.old["url"]
        stop = app.threading.Event()
        archive_started = app.threading.Event()
        release_archive = app.threading.Event()
        xml_notified = app.threading.Event()

        def scan_archive(*, session, include_recent):
            self.assertFalse(include_recent)
            archive_started.set()
            release_archive.wait(5)
            return [old_url]

        def fetch(url, **kwargs):
            if url.startswith(processor.RECENT_URL + "?"):
                return f'<article><h1 class="entry-title"><a href="{new_url}">Nuovo</a></h1></article>'
            self.assertTrue(url.startswith((new_url + "?", old_url + "?")))
            return "Simulated article"

        def parse(url, html=None, session=None):
            return copy.deepcopy(self.new if url == new_url else self.old)

        def hub_response(*args, **kwargs):
            if kwargs["data"]["hub.url"] == news_sitemap.NEWS_SITEMAP_URL:
                xml_notified.set()
            return Mock(status_code=204, headers={})

        self.hub.side_effect = hub_response
        with patch.object(app, "_stop", stop), \
             patch.object(app, "_notifications", app.SimpleQueue()), \
             patch.object(app, "LEADER_RETRY_INTERVAL", .01), \
             patch.object(app, "LEADER_PATH", str(self.cache_path) + ".leader"), \
             patch.object(app, "WAKE_PATH", str(self.cache_path) + ".wake"), \
             patch.object(processor, "_scan_archive", side_effect=scan_archive), \
             patch.object(processor, "fetch_html", side_effect=fetch), \
             patch.object(processor, "parse_article", side_effect=parse), \
             patch.object(processor.time, "sleep"):
            leader = app.threading.Thread(target=app.background_populator)
            leader.start()
            try:
                self.assertTrue(archive_started.wait(2))
                self.assertTrue(xml_notified.wait(3))
                sitemap = self.client.get("/news-sitemap.xml").data
                self.assertIn(new_url.encode(), sitemap)
                self.assertIn(b"<news:news>", sitemap)
                rss = self.client.get("/rss").data
                self.assertIn(new_url.encode(), rss)
                self.assertIn(old_url.encode(), rss)
                self.assertEqual(self.client.get("/rss-recent").status_code, 404)
            finally:
                stop.set()
                release_archive.set()
                leader.join(5)
        topics = [call.kwargs["data"]["hub.url"] for call in self.hub.call_args_list]
        self.assertEqual(topics, [websub.FEED_SELF_URL, news_sitemap.NEWS_SITEMAP_URL])
        self.assertEqual(app._news_publication_queue.pending, {})

    def test_early_notice_retries_only_the_failed_sitemap_topic(self):
        self.news_publication_context()
        self.hub.side_effect = [Mock(status_code=status, headers={}) for status in (204, 503, 204)]
        urls = []
        self.assertEqual(self.ingest(urls, notify_early=True), (True, True))
        self.assertEqual(urls, [])
        self.assertIn(self.new["url"], app._news_publication_queue.pending)
        app._notify_websub()
        app._notify_news_sitemap(urls, True)
        self.assertEqual(self.hub.call_count, 2)
        self.tick += 120
        app._notify_news_sitemap([], False)
        self.assertEqual(app._news_publication_queue.pending, {})
        self.assertEqual([c.kwargs["data"]["hub.url"] for c in self.hub.call_args_list],
                         [websub.FEED_SELF_URL, news_sitemap.NEWS_SITEMAP_URL, news_sitemap.NEWS_SITEMAP_URL])

    def test_xml_notice_survives_initial_feed_build_failure_until_rss_is_ready(self):
        self.news_publication_context()
        urls = []
        with patch.object(app, "build_rss", return_value="<invalid"):
            self.assertEqual(self.ingest(urls), (True, False))
        app._notify_news_sitemap(urls, False)
        self.hub.assert_not_called()
        self.assertIn(self.new["url"], app._news_publication_queue.pending)
        self.assertIn(self.new["url"].encode(), self.client.get("/rss").data)
        app._notify_news_sitemap([], False)
        self.assertEqual(app._news_publication_queue.pending, {})
        self.assertEqual(self.hub.call_args.kwargs["data"]["hub.url"], news_sitemap.NEWS_SITEMAP_URL)

    def test_modification_only_refreshes_rss_without_new_publication_or_news_republication(self):
        first = self.client.get("/rss")
        data = json.loads(self.cache_path.read_text())
        published = data["items"][self.old["url"]]["published"]
        data["items"][self.old["url"]]["modified"] = datetime.now(timezone.utc).isoformat()
        cache_safety.atomic_json(self.cache_path, data)
        second = self.client.get("/rss")
        self.assertNotEqual(first.headers["ETag"], second.headers["ETag"])
        item = ET.fromstring(second.data).find("./channel/item")
        self.assertEqual(item.findtext("guid"), self.old["url"])
        self.assertEqual(item.findtext("pubDate"), ET.fromstring(first.data).findtext("./channel/item/pubDate"))
        self.assertIsNotNone(item.findtext("{http://purl.org/dc/terms/}modified"))
        self.assertEqual(data["items"][self.old["url"]]["published"], published)
        self.assertNotIn(b"<news:news>", self.client.get("/news-sitemap.xml").data)
        app._notify_websub()
        self.hub.assert_not_called()

    def restart(self):
        restarted_websub = fresh_module("websub.py", "_websub_fresh_state")
        restarted_app = fresh_module("app.py", "_websub_fresh_app")
        self.stack.enter_context(patch.object(restarted_app, "CACHE_PATH", str(self.cache_path)))
        self.stack.enter_context(patch.object(restarted_app, "FEED_PATH", str(self.feed_path)))
        self.stack.enter_context(patch.object(restarted_app, "observe_feed", restarted_websub.observe_feed))
        self.stack.enter_context(patch.object(restarted_app, "publish_pending", restarted_websub.publish_pending))
        restarted_app.start_worker()
        self.client = restarted_app.app.test_client()
        return restarted_app

    def test_real_acquisition_publishes_valid_feed_then_one_hub_notification(self):
        self.assertEqual(self.ingest(), (True, True))
        self.assertIn(self.new["url"], json.loads(self.cache_path.read_text(encoding="utf-8"))["items"])
        root = ET.fromstring(self.feed_path.read_bytes())
        self.assertEqual({node.findtext("guid") for node in root.findall("./channel/item")},
                         {self.old["url"], self.new["url"]})
        self.assertTrue(all([node.text for node in item.findall("category")] == ["arte"]
                            for item in root.findall("./channel/item")))
        self.public.assert_not_called()
        self.hub.assert_not_called()
        # The same locally accepted article appears immediately in the news
        # sitemap; no GitHub cache sync is needed.
        sitemap = self.client.get("/news-sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn(self.new["url"].encode(), sitemap.data)
        app._notify_websub()
        self.hub.assert_called_once()
        self.assertEqual(self.state()["pending"], [])
        app._notify_websub()
        self.assertEqual(self.ingest(), (False, False))
        app._notify_websub()
        self.hub.assert_called_once()

    def test_stale_archive_does_not_delay_new_post_rss_news_or_websub(self):
        # Reproduce 19 November: the archive still lists the old article,
        # while the collection page already links to the published new one.
        archive = ('<li class="archive-item"><a href="%s">Old</a>'
                   '<span class="archive-item-date">Nov 16, 2026</span></li>') % self.old["url"]
        recent = ('<article><h1 class="entry-title"><a href="%s">New</a>'
                  '</h1></article>') % self.new["url"]

        def source(url, **kwargs):
            return archive if url == processor.ARCHIVE_URL else recent

        def parse(url, session=None):
            return copy.deepcopy(self.new if url == self.new["url"] else self.old)

        with patch.object(processor, "fetch_html", side_effect=source), \
             patch.object(processor, "parse_article", side_effect=parse), \
             patch.object(processor.time, "sleep"):
            self.assertEqual(app._update_once(), (True, True))
            self.assertIn(self.new["url"].encode(), self.client.get("/rss").data)
            self.assertIn(self.new["url"].encode(), self.client.get("/news-sitemap.xml").data)
            app._notify_websub()
            self.hub.assert_called_once()
            # A later stale archive response must not undo discovery or replay.
            self.assertEqual(app._update_once(), (False, False))
            app._notify_websub()
            self.hub.assert_called_once()
            self.assertEqual(self.state()["pending"], [])

    def test_unchanged_periodic_rebuild_and_restart_do_not_notify(self):
        for _ in range(3):
            self.assertFalse(app.rebuild_feed())
            app._notify_websub()
        restarted = self.restart()
        restarted._notify_websub()
        self.assertEqual(self.client.get("/rss").data, self.baseline.data)
        self.public.assert_not_called()
        self.hub.assert_not_called()

    def test_hub_timeout_preserves_rss_200_and_cache_exact_bytes(self):
        self.ingest()
        cache_before, feed_before = self.cache_path.read_bytes(), self.feed_path.read_bytes()
        self.hub.side_effect = requests.Timeout("Hub unavailable")
        app._notify_websub()
        result = self.client.get("/rss")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data, feed_before)
        self.assertEqual(self.cache_path.read_bytes(), cache_before)
        self.assertEqual(self.feed_path.read_bytes(), feed_before)
        self.assertEqual(self.state()["pending"][0]["hub_attempts"], 1)
        self.assertEqual(self.state()["pending"][0]["feed_checks"], 1)

    def test_restart_does_not_duplicate_acknowledged_new_article(self):
        self.ingest()
        app._notify_websub()
        published = self.feed_path.read_bytes()
        restarted = self.restart()
        restarted._notify_websub()
        self.assertEqual(self.client.get("/rss").data, published)
        self.assertEqual(self.state()["pending"], [])
        self.hub.assert_called_once()

    def test_pending_retry_survives_app_and_websub_module_restart(self):
        self.ingest()
        self.hub.return_value = Mock(status_code=503, headers={})
        app._notify_websub()
        event_id = self.state()["pending"][0]["id"]
        restarted = self.restart()
        restarted._notify_websub()
        self.assertEqual(self.state()["pending"][0]["id"], event_id)
        self.assertEqual(self.state()["pending"][0]["hub_attempts"], 1)
        self.hub.assert_called_once()
        self.now = self.state()["pending"][0]["next_attempt_at"]
        self.hub.return_value = Mock(status_code=204, headers={})
        restarted._notify_websub()
        self.assertEqual(self.hub.call_count, 2)
        self.assertEqual(self.state()["pending"], [])
        restarted._notify_websub()
        self.assertEqual(self.hub.call_count, 2)

    def test_invalid_new_feed_keeps_previous_rss_and_never_notifies(self):
        with patch.object(app, "build_rss", return_value="<broken>"):
            self.assertEqual(self.ingest(), (True, False))
            app._notify_websub()
            result = self.client.get("/rss")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.data, self.baseline.data)
        self.assertEqual(self.state()["pending"], [])
        self.public.assert_not_called()
        self.hub.assert_not_called()

    def test_public_old_feed_delays_hub_until_new_guid_is_public(self):
        self.ingest()
        self.public_override = self.baseline.data
        app._notify_websub()
        self.hub.assert_not_called()
        self.assertEqual(self.state()["pending"][0]["hub_attempts"], 0)
        self.assertEqual(self.state()["pending"][0]["feed_checks"], 1)
        self.public_override = None
        self.now = self.state()["pending"][0]["next_attempt_at"]
        app._notify_websub()
        self.hub.assert_called_once()
        self.assertEqual(self.state()["pending"], [])

    def test_leader_hook_recovers_state_write_failure_with_unchanged_feed(self):
        with patch.object(websub, "atomic_json", side_effect=PermissionError("State unavailable")):
            self.assertEqual(self.ingest(), (True, True))
            result = self.client.get("/rss")
            self.assertEqual(result.status_code, 200)
        self.assertEqual(self.state()["observed_guids"], [self.old["url"]])
        self.assertFalse(app.rebuild_feed())
        app._notify_websub()
        self.hub.assert_called_once()
        self.assertEqual(set(self.state()["observed_guids"]), {self.old["url"], self.new["url"]})
        self.assertEqual(self.state()["pending"], [])

    def test_external_state_path_preserves_pending_and_observed_across_app_restart(self):
        fallback_path = Path(self.state_path)
        fallback_before = fallback_path.read_bytes()
        # The configured state directory is independent from the article
        # cache. A mounted persistent directory can keep this file on deploy.
        self.state_path = str(self.cache_path.parent / "persistent-state" / "notifications.json")
        self.stack.enter_context(patch.dict(os.environ, {"WEBSUB_STATE_PATH": self.state_path}))
        self.reset_application()
        self.assertEqual(self.client.get("/rss").status_code, 200)
        self.assertEqual(self.state()["observed_guids"], [self.old["url"]])
        self.assertEqual(self.state()["pending"], [])
        self.public.assert_not_called()
        self.hub.assert_not_called()
        self.assertEqual(self.ingest(), (True, True))
        cache_before, feed_before = self.cache_path.read_bytes(), self.feed_path.read_bytes()
        self.hub.return_value = Mock(status_code=503, headers={})
        app._notify_websub()
        pending = self.state()["pending"][0].copy()
        self.assertEqual(pending["hub_attempts"], 1)
        self.assertEqual(set(self.state()["observed_guids"]), {self.old["url"], self.new["url"]})
        restarted = self.restart()
        restarted._notify_websub()
        self.assertEqual(self.state()["pending"][0], pending)
        self.hub.assert_called_once()
        self.assertEqual(self.cache_path.read_bytes(), cache_before)
        self.assertEqual(self.feed_path.read_bytes(), feed_before)
        self.assertEqual(fallback_path.read_bytes(), fallback_before)
        self.now = pending["next_attempt_at"]
        self.hub.return_value = Mock(status_code=204, headers={})
        restarted._notify_websub()
        self.assertEqual(self.hub.call_count, 2)
        self.assertEqual(self.state()["pending"], [])
        self.assertEqual(self.cache_path.read_bytes(), cache_before)
        self.assertEqual(fallback_path.read_bytes(), fallback_before)
        restarted = self.restart()
        restarted._notify_websub()
        self.assertEqual(self.hub.call_count, 2)
        self.assertEqual(self.state()["observed_guids"], sorted((self.old["url"], self.new["url"])))

    def test_public_feed_temporarily_unavailable_does_not_exhaust_hub_or_change_cache(self):
        self.ingest()
        cache_before, feed_before = self.cache_path.read_bytes(), self.feed_path.read_bytes()
        self.public_override = self.baseline.data
        started = self.now
        while self.now - started < 6 * 3600:
            app._notify_websub()
            self.assertEqual(self.state()["pending"][0]["hub_attempts"], 0)
            self.assertEqual(self.client.get("/rss").status_code, 200)
            self.assertEqual(self.cache_path.read_bytes(), cache_before)
            self.assertEqual(self.feed_path.read_bytes(), feed_before)
            self.now = self.state()["pending"][0]["next_attempt_at"]
        self.assertGreater(self.state()["pending"][0]["feed_checks"], 3)
        self.hub.assert_not_called()
        restarted = self.restart()
        self.public_override = None
        restarted._notify_websub()
        self.hub.assert_called_once()
        self.assertEqual(self.state()["pending"], [])
        self.assertEqual(self.cache_path.read_bytes(), cache_before)
        self.assertEqual(self.feed_path.read_bytes(), feed_before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
