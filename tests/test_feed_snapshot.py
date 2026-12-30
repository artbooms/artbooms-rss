import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
import xml.etree.ElementTree as ET

import app
import article_processor
import cache_safety as cs
import feed_snapshot as fs
import news_sitemap as news
from rss_generator import build_rss
from feed_config import FEED_META

def row(slug, published, **extra):
    item = dict(url="https://www.artbooms.com/blog/" + slug, title="Titolo visibile",
                author="Natascia Barbieri", published=published.isoformat(),
                modified=published.isoformat(), description="Descrizione",
                image="https://example.org/photo.jpg", _fetched_at=published.isoformat())
    item.update(extra)
    item["_hash"] = cs.article_hash(item)
    return item

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name) / "articles_cache.json"
        self.path = Path(self.temp.name) / "feed.xml"
        now = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.old = row("old", now-timedelta(days=1))
        self.new = row("new", now, seo_title="Titolo SEO — ARTBOOMS")
        self.data = {"items": {v["url"]: v for v in (self.old, self.new)}, "cursor": 2}
        cs.atomic_json(self.cache, self.data)

    def test_snapshot_matches_live_bytes_and_cursor_only_keeps_etag(self):
        items, digest = fs.input_version(self.data)
        live = build_rss(items, dict(FEED_META, build_time=datetime(2026,1,1,tzinfo=timezone.utc))).encode()
        self.assertEqual(fs.persist(self.cache, lambda: live), "public")
        self.assertEqual(fs.read_local(self.cache, items, digest), live)
        self.data["cursor"] = 3
        cs.atomic_json(self.cache, self.data)
        with patch("feed_snapshot.build_rss", side_effect=AssertionError("Unnecessary XML build")):
            self.assertEqual(fs.persist(self.cache), "unchanged")
        self.assertEqual(fs.read_local(self.cache, items, digest), live)

    def test_distinct_titles_and_publication_dates(self):
        items, _ = fs.input_version(self.data)
        xml = ET.fromstring(build_rss(items, FEED_META))
        self.assertEqual(xml.findtext("./channel/item/title"), self.new["seo_title"])
        self.assertEqual(xml.findtext("./channel/item[2]/title"), self.old["title"])
        with patch.object(news, "_load_local_items", return_value=items):
            response = news.news_sitemap_view()
        root = ET.fromstring(response.data)
        ns = {"s":"http://www.sitemaps.org/schemas/sitemap/0.9","n":"http://www.google.com/schemas/sitemap-news/0.9"}
        self.assertEqual(root.findtext("s:url/n:news/n:title", namespaces=ns), self.new["title"])

    def test_old_hash_and_manual_corrections_preserved(self):
        old_hash = self.old["_hash"]
        self.assertEqual(cs.article_hash(dict(self.old, seo_title="")), old_hash)
        self.assertNotEqual(cs.article_hash(dict(self.old, seo_title="new SEO")), old_hash)
        changed = copy.deepcopy(self.old)
        changed.update(seo_title="new SEO", _fetched_at=datetime.now(timezone.utc).isoformat())
        changed["_hash"] = cs.article_hash(changed)
        merged, stats = cs.merge_cache(self.data, {"items":{changed["url"]: changed}})
        self.assertEqual(merged["items"][changed["url"]]["seo_title"], "new SEO")
        self.assertEqual(stats["updated"], 1)
        manual = copy.deepcopy(self.data)
        manual["items"][changed["url"]]["title"] = "Manual edit"
        guarded, stats = cs.merge_cache(manual, {"items":{changed["url"]: changed}})
        self.assertEqual(guarded["items"][changed["url"]]["title"], "Manual edit")
        self.assertEqual(stats["conflict"], 1)

    def test_cache_already_sorted_and_bad_rows_retained(self):
        self.data["items"]["broken"] = {}
        sorted_data = cs.ordered_cache(self.data)
        self.assertEqual(list(sorted_data["items"]), [self.new["url"], self.old["url"], "broken"])
        self.assertEqual(sorted_data["items"], self.data["items"])
        self.assertEqual(sorted_data["cursor"], self.data["cursor"])

    def test_cold_restart_keeps_exact_xml_no_reconstruction(self):
        fs.persist(self.cache)
        items, digest = fs.input_version(self.data)
        original = fs.read_local(self.cache, items, digest)
        with patch.multiple(app, CACHE_PATH=str(self.cache), FEED_PATH=str(self.path),
                            _snapshot=None, _source_token=None, _source_digest=None,
                            _feed_build_failed=False):
            with patch.object(app, "build_rss", side_effect=AssertionError("Unnecessary reconstruction")), patch.object(app,"observe_feed"):
                self.assertTrue(app.rebuild_feed())
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(app._snapshot[2], fs.xml_hash(original))
                self.assertFalse(app.rebuild_feed())

    def test_corruption_and_new_title_never_restore_old_xml(self):
        fs.persist(self.cache)
        items, digest = fs.input_version(self.data)
        xml, manifest = fs.paths(self.cache)
        xml.write_bytes(b"<rss/>")
        self.assertIsNone(fs.read_local(self.cache, items, digest))
        fs.persist(self.cache)
        self.new["seo_title"] = "Titolo SEO corretto"
        self.new["_hash"] = cs.article_hash(self.new)
        cs.atomic_json(self.cache, self.data)
        items, digest = fs.input_version(self.data)
        self.assertIsNone(fs.read_local(self.cache, items, digest))
        self.assertEqual(fs.persist(self.cache), "generated")
        self.assertIn(b"Titolo SEO corretto", xml.read_bytes())

if __name__ == "__main__":
    unittest.main()
