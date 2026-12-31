"""Portable, coherent RSS snapshot derived from one validated article cache.

The manifest binds the exact XML bytes to the version of the generator and to
the editorial data that produced them, not to the unrelated archive cursor.
A wrong or partially updated snapshot must NEVER become the published feed.
"""
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from email.utils import parsedate_to_datetime
from cache_safety import cache_entries, atomic_write, atomic_json, EDITORIAL_FIELDS
from editorial_taxonomy import categories_for
from feed_config import FEED_META
from rss_generator import build_rss

VERSION = 2  # RSS now prefers the explicit SEO description when present.
XML_NAME = "rss_snapshot.xml"
MANIFEST_NAME = "rss_snapshot.json"

def input_version(data):
    items = [item for item in cache_entries(data).values() if "/blog/" in item["url"]]
    if not items:
        raise ValueError("No RSS articles")
    fields = ("url",) + EDITORIAL_FIELDS
    editorial = [({key: item.get(key) for key in fields}, categories_for(item))
                 for item in sorted(items, key=lambda item: item["url"])]
    payload = [VERSION, FEED_META, editorial]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    return items, digest

def editorial_xml(content):
    return re.sub(br"<lastBuildDate>[^<]*</lastBuildDate>", b"", content)

def xml_hash(content):
    return hashlib.sha256(content).hexdigest()

def validate(content, manifest, items, digest):
    if (manifest.get("version") != VERSION or manifest.get("input_sha256") != digest
            or manifest.get("xml_sha256") != xml_hash(content)
            or manifest.get("count") != len(items)):
        raise ValueError("Snapshot out of sync")
    root = ET.fromstring(content)
    if root.tag != "rss" or root.get("version") != "2.0":
        raise ValueError("Invalid snapshot")
    actual = [item.findtext("guid") for item in root.findall("./channel/item")]
    expected = {item["url"] for item in items}
    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError("Snapshot GUID mismatch")
    build_date = parsedate_to_datetime(root.findtext("./channel/lastBuildDate") or "")
    if build_date.tzinfo is None:
        raise ValueError("Snapshot build date lacks timezone")
    return content

def paths(cache_path):
    directory = Path(cache_path).parent
    return directory / XML_NAME, directory / MANIFEST_NAME

def read_local(cache_path, items, digest):
    xml, metadata = paths(cache_path)
    try:
        # Metadata and XML may be changed in separate filesystem operations:
        # mismatch is rejected, never exposed, and regenerated as necessary.
        return validate(xml.read_bytes(), json.loads(metadata.read_text(encoding="utf-8")), items, digest)
    except (OSError, ValueError, TypeError, AttributeError, ET.ParseError):
        return None

def persist(cache_path, live_reader=None):
    """Reuse the previous exact bytes or a matching live feed; otherwise build once."""
    data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    items, digest = input_version(data)
    if read_local(cache_path, items, digest) is not None:
        return "unchanged"
    rendered = build_rss(items, FEED_META).encode("utf-8")
    source = "generated"
    if live_reader is not None:
        try:
            live = live_reader()
            if editorial_xml(live) == editorial_xml(rendered):
                rendered, source = live, "public"
        except (OSError, ValueError, TypeError):
            pass
    manifest = {"version": VERSION, "input_sha256": digest, "xml_sha256": xml_hash(rendered),
                "count": len(items), "source": source}
    validate(rendered, manifest, items, digest)
    xml, metadata = paths(cache_path)
    atomic_write(xml, rendered)
    atomic_json(metadata, manifest)
    return source

if __name__ == "__main__":
    import argparse
    from urllib.request import urlopen, Request
    cli = argparse.ArgumentParser()
    cli.add_argument("cache")
    cli.add_argument("--public", action="store_true")
    args = cli.parse_args()
    def read_public():
        with urlopen(Request(FEED_META["self"], headers={"Cache-Control": "no-cache",
                     "User-Agent": "ARTBOOMS snapshot persistence/1.0"}), timeout=20) as response:
            value = response.read(10_000_001)
            if len(value) > 10_000_000:
                raise ValueError("Public XML too large")
            return value
    print("RSS snapshot:", persist(args.cache, read_public if args.public else None))
