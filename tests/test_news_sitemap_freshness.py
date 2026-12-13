import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from flask import Flask

import news_sitemap as news


SITEMAP_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


class NewsSitemapFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.item = {
            "url": "https://www.artbooms.com/blog/news-freshness-fixture",
            "title": "Notizia ARTBOOMS",
            "published": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        }

    def test_expired_discovery_cannot_validate_an_old_sitemap(self):
        old = dict(self.item, published=(datetime.now(timezone.utc) - timedelta(hours=49)).isoformat())
        with (
            self.app.test_request_context(headers={"If-None-Match": "*"}),
            patch.object(news, "_load_local_items", return_value=[old]),
            patch.object(news, "_load_remote_items") as remote,
        ):
            response = news.news_sitemap_view(recent_health=False)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Retry-After"], "120")
        self.assertNotIn("ETag", response.headers)
        remote.assert_not_called()

    def test_expired_discovery_still_serves_verified_local_news_without_revalidation(self):
        with (
            self.app.test_request_context(headers={"If-None-Match": "*"}),
            patch.object(news, "LOCAL_FIRST", False),
            patch.object(news, "_load_local_items", return_value=[self.item]),
            patch.object(news, "_load_remote_items") as remote,
        ):
            response = news.news_sitemap_view(recent_health=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Artbooms-Cache-Source"], "local")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("ETag", response.headers)
        self.assertIn(b"<news:news>", response.data)
        self.assertIn(self.item["url"].encode(), response.data)
        remote.assert_not_called()

    def test_expired_discovery_cannot_recover_from_github_alone(self):
        with (
            patch.object(news, "_load_local_items", side_effect=ValueError("indisponibile")),
            patch.object(news, "_load_remote_items") as remote,
        ):
            response = news.news_sitemap_view(recent_health=False)
        self.assertEqual(response.status_code, 503)
        remote.assert_not_called()

    def test_github_recovery_is_explicit_and_never_304(self):
        with (
            self.app.test_request_context(headers={"If-None-Match": "*"}),
            patch.object(news, "_load_local_items", side_effect=ValueError("indisponibile")),
            patch.object(news, "_load_remote_items", return_value=[self.item]),
        ):
            response = news.news_sitemap_view()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Artbooms-Cache-Source"], "github")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("ETag", response.headers)
        self.assertIn(self.item["url"].encode(), response.data)

    def test_sitemap_excludes_aliases_without_rewriting_article_urls(self):
        urls = (
            "http://www.artbooms.com/blog/alias",
            "https://artbooms.com/blog/alias",
            "https://www.artbooms.com.example.org/blog/alias",
            self.item["url"] + "?source=alias",
            self.item["url"] + "#alias",
        )
        items = [self.item, *(dict(self.item, url=url) for url in urls)]
        with patch.object(news, "_load_local_items", return_value=items):
            response = news.news_sitemap_view(recent_health=True)
        root = ET.fromstring(response.data)
        self.assertEqual([loc.text for loc in root.findall("s:url/s:loc", SITEMAP_NS)], [self.item["url"]])

    def test_off_window_placeholder_and_etag_are_order_independent(self):
        old = dict(self.item, published=(datetime.now(timezone.utc) - timedelta(days=3)).isoformat())
        first_url = "https://www.artbooms.com/blog/archive-first"
        items = [old, dict(old, url=first_url)]
        with patch.object(news, "_load_local_items", return_value=items):
            first = news.news_sitemap_view()
        with (
            self.app.test_request_context(headers={"If-None-Match": first.headers["ETag"]}),
            patch.object(news, "_load_local_items", return_value=list(reversed(items))),
        ):
            second = news.news_sitemap_view()
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.headers["ETag"], first.headers["ETag"])
        self.assertIn(first_url.encode(), first.data)
        self.assertNotIn(b"<news:news>", first.data)
