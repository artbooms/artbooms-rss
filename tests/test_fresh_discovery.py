"""Source disagreement and failover; no live HTTP or notification calls."""
import copy
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

import article_parser as parser
import article_processor as processor
from cache_safety import article_hash, atomic_json

BASE = "https://www.artbooms.com"
OLD = BASE + "/blog/padiglione-india-biennale-2026"
NEW = BASE + "/blog/record-van-gogh"
ARCHIVE = ('<li class="archive-item"><a href="%s">India</a>'
           '<span class="archive-item-date-after">Nov 17, 2026</span></li>') % OLD
RECENT = ('<article class="hentry"><h1 class="entry-title">'
          '<a href="/blog/record-van-gogh" data-content-field="title">Van Gogh</a>'
          '</h1></article><article><h1 class="entry-title">'
          '<a href="%s">India</a></h1></article>') % OLD


class RecentLinkTests(unittest.TestCase):
    def test_native_headings_keep_order_without_reading_body_or_sidebar_links(self):
        html = RECENT + ('<aside><a href="/blog/sidebar">Sidebar</a></aside>'
                         '<article><p><a href="/blog/body">Body</a></p></article>')
        self.assertEqual(parser.extract_recent_article_links_from_blog_html(html, BASE),
                         [NEW, OLD])

    def test_reject_external_hosts_credentials_queries_and_non_article_headings(self):
        urls = ["https://example.org/blog/other", "https://www.artbooms.com.evil/blog/x",
                "https://name@www.artbooms.com/blog/x", "/blog/tag/arte",
                "/blog/category/arte", "/blog/x?offset=1", "/blog/x#section",
                "javascript:alert(1)", "https://www.artbooms.com:invalid/blog/x"]
        html = "".join('<article><h1 class="entry-title"><a href="%s">X</a></h1></article>'
                       % url for url in urls)
        self.assertEqual(parser.extract_recent_article_links_from_blog_html(html, BASE), [])

    def test_deduplicate_normalized_headings(self):
        html = RECENT + '<article><h1 class="entry-title"><a href="%s/">Copy</a></h1></article>' % NEW
        self.assertEqual(parser.extract_recent_article_links_from_blog_html(html, BASE), [NEW, OLD])


class DiscoverySourcesTests(unittest.TestCase):
    def setUp(self):
        self.block_network = patch.object(requests.Session, "request",
                                          side_effect=AssertionError("Unexpected live HTTP"))
        self.block_network.start()
        self.addCleanup(self.block_network.stop)

    def test_stale_archive_and_fresh_collection_are_united_oldest_first(self):
        def fetch(url, **kwargs):
            return ARCHIVE if url == processor.ARCHIVE_URL else RECENT
        with patch.object(processor, "fetch_html", side_effect=fetch) as source:
            self.assertEqual(processor._scan_archive(), [OLD, NEW])
        self.assertEqual(source.call_count, 2)

    def test_collection_timeout_keeps_archive(self):
        def fetch(url, **kwargs):
            if url != processor.ARCHIVE_URL:
                raise requests.Timeout("Collection timeout")
            return ARCHIVE
        with patch.object(processor, "fetch_html", side_effect=fetch):
            self.assertEqual(processor._scan_archive(), [OLD])

    def test_archive_timeout_still_discovers_recent_articles(self):
        def fetch(url, **kwargs):
            if url == processor.ARCHIVE_URL:
                raise requests.Timeout("Archive timeout")
            return RECENT
        with patch.object(processor, "fetch_html", side_effect=fetch):
            self.assertEqual(processor._scan_archive(), [OLD, NEW])

    def test_two_failed_sources_do_not_invent_an_empty_success(self):
        with patch.object(processor, "fetch_html", side_effect=requests.Timeout("Offline")):
            with self.assertRaises(requests.Timeout):
                processor._scan_archive()

    def test_archive_already_has_latest_does_not_duplicate_or_reorder_it(self):
        with patch.object(processor, "fetch_html", return_value=RECENT), \
             patch.object(processor, "extract_article_links_from_archive_html", return_value=[OLD, NEW]):
            self.assertEqual(processor._scan_archive(), [OLD, NEW])

    def test_recent_discovery_can_be_disabled_for_rollback(self):
        with patch.object(processor, "RECENT_URL", ""), \
             patch.object(processor, "fetch_html", return_value=ARCHIVE) as source:
            self.assertEqual(processor._scan_archive(), [OLD])
            source.assert_called_once()

    def test_archive_regression_never_drops_a_discovered_post_or_changes_dates(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = str(Path(temporary) / "cache.json")
            old = dict(url=OLD, title="India", author="natasha barbieri",
                       published="2026-11-17T10:54:00+01:00", modified=None,
                       description="India", image=None, _fetched_at="2026-11-17T09:57:00Z")
            new = dict(old, url=NEW, title="Van Gogh", published="2026-11-19T04:25:14+01:00")
            old["_hash"] = article_hash(old)
            atomic_json(path, dict(items={OLD: old}, cursor=0, links_hash="old",
                                   last_scan="2026-11-19T02:00:00Z"))
            def fetch(url, **kwargs):
                return ARCHIVE if url == processor.ARCHIVE_URL else RECENT
            def parse(url, **kwargs):
                return copy.deepcopy(new if url == NEW else old)
            with patch.object(processor, "CACHE_PATH", path), \
                 patch.object(processor, "fetch_html", side_effect=fetch), \
                 patch.object(processor, "parse_article", side_effect=parse), \
                 patch.object(processor.time, "sleep"):
                changed, _ = processor.generate_items()
                self.assertEqual([x["url"] for x in changed], [NEW])
                self.assertEqual(changed[0]["published"], new["published"])
                with patch.object(processor, "RECENT_URL", ""):
                    processor.generate_items()
                import json
                saved = json.loads(Path(path).read_text())
                self.assertEqual(set(saved["items"]), {OLD, NEW})
                self.assertEqual(saved["items"][NEW]["published"], new["published"])


class IndependentIngestionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "cache.json"
        self.now = datetime.now(timezone.utc)
        self.older = BASE + "/blog/older"
        self.old = self.item(OLD, self.now - timedelta(days=5))
        self.source_requests = []
        atomic_json(self.path, {"items": {OLD: self.old}, "cursor": 0,
                                "links_hash": "initial", "last_scan": self.old["published"]})
        for patcher in (
            patch.object(processor, "CACHE_PATH", str(self.path)),
            patch.object(processor, "REQUEST_DELAY", 0),
            patch.object(requests.Session, "request", side_effect=AssertionError("Unexpected live HTTP")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def item(self, url, published=None):
        item = {"url": url, "title": "Titolo", "description": "Excerpt", "author": "Autrice",
                "image": None, "published": (published or self.now - timedelta(minutes=5)).isoformat(),
                "modified": (self.now - timedelta(minutes=1)).isoformat(),
                "_fetched_at": (self.now - timedelta(seconds=5)).isoformat()}
        item["_hash"] = article_hash(item)
        return item

    def fetch(self, url, **kwargs):
        self.source_requests.append(url)
        source = urlsplit(url)
        self.assertIn("_artbooms_recent", parse_qs(source.query))
        self.assertLessEqual(kwargs["timeout"], 10)
        if source.path == "/blog":
            return RECENT
        if source.path in (urlsplit(NEW).path, urlsplit(OLD).path):
            return "mocks native article HTML"
        self.fail(f"Recent path unexpectedly fetched {url}")

    def test_recent_commits_immediately_without_fetching_archive_or_known_old_article(self):
        observed = []

        def published(item):
            observed.append(item["url"])
            self.assertEqual(processor.load_cache()["items"][item["url"]], item)

        with patch.object(processor, "fetch_html", side_effect=self.fetch), \
             patch.object(processor, "parse_article", return_value=self.item(NEW)) as parse:
            changed, _ = processor.generate_recent_items(on_new_publication=published)
        self.assertEqual(len(self.source_requests), 2)
        parse.assert_called_once()
        self.assertEqual(parse.call_args.args[0], NEW)
        self.assertEqual([item["url"] for item in changed], [NEW])
        self.assertEqual(observed, [NEW])
        self.assertEqual(processor.load_cache()["cursor"], 0)
        self.assertEqual(processor.load_cache()["items"][OLD], self.old)

    def test_older_success_commits_but_does_not_certify_an_unresolved_newest(self):
        listing = RECENT + f'<article><h1 class="entry-title"><a href="{self.older}">Older</a></h1></article>'

        def fetch(url, **kwargs):
            return listing if urlsplit(url).path == "/blog" else "article"

        def parse(url, **kwargs):
            return self.item(self.older) if url == self.older else None

        with patch.object(processor, "fetch_html", side_effect=fetch), \
             patch.object(processor, "parse_article", side_effect=parse):
            with self.assertRaisesRegex(ValueError, NEW):
                processor.generate_recent_items()
        self.assertEqual(set(processor.load_cache()["items"]), {OLD, self.older})

    def test_empty_recent_listing_does_not_report_success_or_touch_cache(self):
        previous = self.path.read_bytes()
        with patch.object(processor, "fetch_html", return_value="<html></html>"):
            with self.assertRaisesRegex(ValueError, "raccolta recente"):
                processor.generate_recent_items()
        self.assertEqual(self.path.read_bytes(), previous)

    def test_squarespace_200_with_stale_cache_age_is_rejected(self):
        previous = self.path.read_bytes()
        response = requests.Response()
        response.status_code = 200
        response.headers["Age"] = "26731"
        with patch.object(requests.Session, "get", return_value=response):
            with self.assertRaisesRegex(ValueError, "26731s"):
                processor.generate_recent_items()
        self.assertEqual(self.path.read_bytes(), previous)

    def test_scheduled_article_does_not_enter_the_cache_early(self):
        with patch.object(processor, "fetch_html", side_effect=self.fetch), \
             patch.object(processor, "parse_article", return_value=self.item(NEW, self.now + timedelta(hours=1))):
            with self.assertRaisesRegex(ValueError, NEW):
                processor.generate_recent_items()
        self.assertEqual(set(processor.load_cache()["items"]), {OLD})

    def test_new_recent_item_can_be_saved_while_archive_is_in_flight(self):
        def fetch(url, **kwargs):
            if url != processor.ARCHIVE_URL:
                return self.fetch(url, **kwargs)
            processor.generate_recent_items()
            return ARCHIVE

        def parse(url, **kwargs):
            return self.item(NEW) if url == NEW else self.old

        with patch.object(processor, "fetch_html", side_effect=fetch), \
             patch.object(processor, "parse_article", side_effect=parse):
            processor.generate_items(include_recent=False)
        saved = processor.load_cache()
        self.assertEqual([urlsplit(url).path for url in self.source_requests],
                         ["/blog", urlsplit(NEW).path, urlsplit(OLD).path])
        self.assertEqual(set(saved["items"]), {OLD, NEW})
        self.assertNotEqual(saved["links_hash"], "initial")

    def test_missing_article_modification_keeps_existing_dcterms_value(self):
        html = (f'<meta itemprop="name" content="Titolo aggiornato">'
                f'<meta itemprop="datePublished" content="{self.old["published"]}">')
        with patch.object(processor, "fetch_html", return_value=html):
            item, changed = processor._process_one(OLD, self.old, known_items={OLD: self.old})
        self.assertTrue(changed)
        self.assertEqual(item["modified"], self.old["modified"])

    def test_recent_valid_article_is_rechecked_only_every_ten_minutes(self):
        # Isolate the recent-entry throttle from the independent legacy SEO backfill.
        self.old.update(seo_title=self.old['title'], seo_description=self.old['description'])
        self.old['_hash'] = article_hash(self.old)
        atomic_json(self.path, {'items': {OLD: self.old}, 'cursor': 0,
                               'links_hash': 'initial', 'last_scan': self.old['published']})
        item = self.item(NEW)
        with patch.object(processor, "_recent_refresh_attempts", {}), \
             patch.object(processor, "fetch_html", side_effect=self.fetch), \
             patch.object(processor, "parse_article", return_value=item) as parse, \
             patch.object(processor.time, "monotonic", return_value=1000) as clock:
            processor.generate_recent_items()
            clock.return_value = 1120
            processor.generate_recent_items()
            self.assertEqual(parse.call_count, 1)
            clock.return_value = 1600
            processor.generate_recent_items()
            self.assertEqual(parse.call_count, 2)
            self.assertEqual([urlsplit(u).path for u in self.source_requests],
                             ["/blog", urlsplit(NEW).path, "/blog", "/blog", urlsplit(NEW).path])

    def test_unresolved_article_is_not_throttled(self):
        with patch.object(processor, "_recent_refresh_attempts", {NEW: 1000}), \
             patch.object(processor, "fetch_html", side_effect=self.fetch), \
             patch.object(processor, "parse_article", return_value=self.item(NEW)) as parse, \
             patch.object(processor.time, "monotonic", return_value=1120):
            processor.generate_recent_items()
            parse.assert_called_once()
            self.assertIn(NEW, processor.load_cache()["items"])


class SquarespaceResponseLoggingTests(unittest.TestCase):
    def test_http_error_records_actual_status_and_retry_after(self):
        # Other regression modules disable logging globally during discovery.
        # Restore their previous setting after checking actual log output.
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)
        response = requests.Response()
        response.status_code = 429
        response.url = BASE + "/blog"
        response.headers.update({"Retry-After": "120", "Age": "0", "X-Cache": "MISS"})
        with patch.object(requests.Session, "get", return_value=response) as get, \
             self.assertLogs("article_parser", level="WARNING") as logs:
            with self.assertRaises(requests.HTTPError):
                parser.fetch_html(response.url)
        self.assertIn("Chrome/159.0.0.0", get.call_args.kwargs["headers"]["User-Agent"])
        self.assertIn("status=429", logs.output[0])
        self.assertIn("retry_after=120", logs.output[0])

    def test_successful_response_remains_unchanged(self):
        response = requests.Response()
        response.status_code = 200
        response._content = b"native HTML"
        response.headers["Age"] = "0"
        with patch.object(requests.Session, "get", return_value=response):
            self.assertEqual(parser.fetch_html(BASE + "/blog"), "native HTML")

