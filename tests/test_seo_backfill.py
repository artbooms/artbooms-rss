"""SEO fields come from page metadata; migrate legacy records without republishing."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET

import article_processor as processor
import cache_safety as cs
from article_parser import parse_article
from feed_config import FEED_META
from rss_generator import build_rss
from scripts.audit_editorial_signals import extract_signals, compare


def item(slug, age=7, **extra):
    published = datetime.now(timezone.utc) - timedelta(days=age)
    value = dict(url="https://www.artbooms.com/blog/" + slug,
                 title="Titolo pubblico", author="Natasha Barbieri",
                 description="Descrizione editoriale", published=published.isoformat(),
                 modified=published.isoformat(), image="https://example.org/photo.jpg",
                 _fetched_at=published.isoformat(), **extra)
    value["_hash"] = cs.article_hash(value)
    return value


def html_for(value, seo_title="Titolo SEO — ARTBOOMS", seo_description="Descrizione SEO distinta"):
    return f'''<html><head><title>{seo_title}</title>
        <link rel="canonical" href="{value['url']}">
        <meta itemprop="name" content="{seo_title}">
        <meta itemprop="headline" content="{value['title']}">
        <meta itemprop="description" content="{value['description']}">
        <meta name="description" content="{seo_description}">
        <meta itemprop="author" content="{value['author']}">
        <meta itemprop="datePublished" content="{value['published']}">
        <meta itemprop="dateModified" content="{value['modified']}">
        <meta itemprop="thumbnailUrl" content="{value['image']}">
        </head><body><article><h1>{value['title']}</h1></article></body></html>'''


class SEOFields(unittest.TestCase):
    def test_explicit_seo_title_and_description_win_only_in_rss(self):
        old = item("old")
        parsed = parse_article(old["url"], html=html_for(old))
        self.assertEqual(parsed["title"], old["title"])
        self.assertEqual(parsed["description"], old["description"])
        self.assertEqual(parsed["seo_title"], "Titolo SEO — ARTBOOMS")
        self.assertEqual(parsed["seo_description"], "Descrizione SEO distinta")
        xml = ET.fromstring(build_rss([parsed], FEED_META))
        self.assertEqual(xml.findtext("./channel/item/title"), parsed["seo_title"])
        self.assertEqual(xml.findtext("./channel/item/description"), parsed["seo_description"])
        self.assertEqual(xml.findtext("./channel/item/guid"), old["url"])

    def test_missing_metadata_preserves_existing_value_and_historical_hash(self):
        old = item("old")
        old_hash = old["_hash"]
        self.assertEqual(cs.article_hash(dict(old, seo_description="")), old_hash)
        prior = dict(old, seo_title="Titolo SEO", seo_description="Descrizione SEO")
        prior["_hash"] = cs.article_hash(prior)
        self.assertNotEqual(prior["_hash"], old_hash)
        parsed = parse_article(old["url"], html=html_for(old, seo_description=""))
        self.assertEqual(cs.preserve_optional(parsed, prior)["seo_description"], prior["seo_description"])
        legacy = ET.fromstring(build_rss([old], FEED_META))
        self.assertEqual(legacy.findtext("./channel/item/description"), old["description"])

    def test_audit_identifies_old_editorial_title_and_description(self):
        old = item("old")
        page = extract_signals(html_for(old), old["url"])
        codes = {problem["code"] for problem in compare(page, old, old, sitemap={})}
        self.assertIn("seo_title_missing", codes)
        self.assertIn("derived_title_unrecognized", codes)
        self.assertIn("seo_description_mismatch", codes)
        parsed = parse_article(old["url"], html=html_for(old))
        rss = dict(parsed, title=parsed["seo_title"], description=parsed["seo_description"])
        self.assertEqual(compare(page, parsed, rss, sitemap={}), [])

    def test_bounded_backfill_preserves_archive_and_dates_without_news_notice(self):
        rows = [item(f"old-{n}") for n in range(4)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            original = {r["url"]: r for r in rows}
            cs.atomic_json(path, {"items": original, "cursor": 1})
            listing = "".join(f'<article><h1 class="entry-title"><a href="{r["url"]}">Articolo</a></h1></article>' for r in rows)
            fetched, notified = [], []
            def read(url, session):
                if url == processor.RECENT_URL:
                    return listing
                fetched.append(url)
                return html_for(original[url])
            with patch.object(processor, "CACHE_PATH", str(path)), \
                 patch.object(processor, "_recent_refresh_attempts", {}), \
                 patch.object(processor, "_fetch_current_html", side_effect=read):
                changed, _ = processor.generate_recent_items(on_new_publication=notified.append)
                self.assertEqual(len(changed), processor.LEGACY_SEO_BATCH)
                processor.generate_recent_items(on_new_publication=notified.append)
                processor.generate_recent_items(on_new_publication=notified.append)
            self.assertEqual(fetched, [r["url"] for r in rows])
            self.assertEqual(notified, [])
            saved = json.loads(path.read_text())["items"]
            self.assertEqual(set(saved), set(original))
            for url, value in saved.items():
                for field in ("title", "description", "published", "modified", "author", "image"):
                    self.assertEqual(value[field], original[url][field])
                self.assertEqual(value["seo_description"], "Descrizione SEO distinta")
                self.assertEqual(value["_hash"], cs.article_hash(value))

    def test_new_publication_is_not_delayed_by_backfill(self):
        old, fresh = item("legacy"), item("new", age=0.01)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            cs.atomic_json(path, {"items": {old["url"]:old}})
            listing = "".join(f'<article><h1 class="entry-title"><a href="{r["url"]}">Articolo</a></h1></article>' for r in (old,fresh))
            fetched, notices = [], []
            def read(url, session):
                if url == processor.RECENT_URL:
                    return listing
                fetched.append(url)
                return html_for(fresh if url == fresh["url"] else old)
            with patch.object(processor, "CACHE_PATH", str(path)), \
                 patch.object(processor, "_recent_refresh_attempts", {}), \
                 patch.object(processor, "_fetch_current_html", side_effect=read):
                processor.generate_recent_items(on_new_publication=notices.append)
            self.assertEqual(fetched, [fresh["url"]])
            self.assertEqual([r["url"] for r in notices], [fresh["url"]])


if __name__ == "__main__":
    unittest.main()
