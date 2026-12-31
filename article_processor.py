import copy
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import requests
from article_parser import (
    extract_article_links_from_archive_html,
    extract_recent_article_links_from_blog_html, parse_article, fetch_html,
)
from cache_safety import (
    EDITORIAL_FIELDS, valid_article, preserve_optional, article_hash,
    merge_cache, cache_transaction, normalize, atomic_json, with_editorial_author, parsed_time, ordered_cache,
)
from news_sitemap_retry import NEWS_SECONDS

logger = logging.getLogger("article_processor")
ARCHIVE_URL = os.environ.get("ARCHIVE_URL", "https://www.artbooms.com/archivio-completo")
BASE_URL = os.environ.get("BASE_URL", "https://www.artbooms.com")
RECENT_URL = os.environ.get("RECENT_URL", BASE_URL.rstrip("/") + "/blog")
CACHE_PATH = os.environ.get("CACHE_PATH", "cache/articles_cache.json")
MAX_BATCH = max(1, int(os.environ.get("MAX_BATCH", "3")))
REQUEST_DELAY = max(0.0, float(os.environ.get("REQUEST_DELAY", "0.8")))
RECENT_MAX_LINKS = max(1, int(os.environ.get("RECENT_MAX_LINKS", "10")))
RECENT_TIMEOUT = 10
RECENT_REFRESH_INTERVAL = 600
# Existing articles outside the News window also need their new SEO fields.
# Bound the extra reads; never delay a new story or keep retrying a page with
# no explicit SEO description every two minutes.
LEGACY_SEO_BATCH = 2
LEGACY_SEO_REFRESH_INTERVAL = 6 * 3600
# In-memory only; never modify editorial timestamps or the persisted cache schema.
_recent_refresh_attempts = {}
FRESH_SOURCE_MAX_AGE = 120
ARCHIVE_FIELDS = ("cursor", "last_scan", "links_hash")


class RecentMetadataIncomplete(ValueError):
    """The listing responded, but one or more listed articles remain unresolved."""


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _load_cache(allow_missing=False):
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as handle:
            return copy.deepcopy(normalize(json.load(handle), "cache locale"))
    except FileNotFoundError:
        if allow_missing:
            return {"items": {}, "cursor": 0, "last_scan": None, "links_hash": None}
        raise
    # A malformed existing JSON is never treated as an empty archive.


def _commit_cache(candidate, *, archive_base=None):
    with cache_transaction(CACHE_PATH):
        current = _load_cache(allow_missing=True)
        if archive_base is not None:
            if archive_base == tuple(current.get(key) for key in ARCHIVE_FIELDS):
                # Include recent rows that arrived while archive network I/O
                # was in flight. They must not roll back or freeze the cursor.
                candidate = dict(candidate, items={**current["items"], **candidate["items"]})
            else:
                candidate = {"items": candidate["items"]}
            if not candidate["items"]:
                return current, current
        merged, stats = merge_cache(current, candidate, allow_empty_current=True)
        merged = ordered_cache(merged)
        if (merged != current or list(merged["items"]) != list(current["items"])
                or not os.path.exists(CACHE_PATH)):
            atomic_json(CACHE_PATH, merged)
        if stats["invalid"] or stats["stale"] or stats["conflict"]:
            logger.warning("Protezione cache: %s", stats)
        return current, merged


def _save_cache(candidate):
    return _commit_cache(candidate)[1]


def _hash_links(links):
    digest = hashlib.sha256()
    for url in links:
        digest.update(url.encode("utf-8"))
    return digest.hexdigest()


def _scan_archive(session=None, *, include_recent=True):
    # Archive blocks can return an older list long after a post is public.
    # Keep the full archive, but also discover native collection headings.
    archive_error = None
    try:
        html = fetch_html(ARCHIVE_URL, session=session)
        links = extract_article_links_from_archive_html(html, BASE_URL)
    except Exception as exc:
        if not include_recent:
            raise
        archive_error = exc
        links = []
        logger.warning("Archivio non disponibile; controllo le notizie recenti: %s",
                       type(exc).__name__)
    logger.info("Archivio scansionato: %d articoli", len(links))
    if not include_recent:
        return links

    recent = []
    if RECENT_URL:
        try:
            html = fetch_html(RECENT_URL, session=session, timeout=10)
            recent = extract_recent_article_links_from_blog_html(html, BASE_URL)
        except Exception as exc:
            logger.warning("Scoperta recente non disponibile; archivio conservato: %s",
                           type(exc).__name__)
    # Both parsers keep their native order. Only missing recent URLs are
    # appended, oldest first, matching the scheduler's newest-at-the-end rule.
    known = set(links)
    additions = [url for url in reversed(recent) if url not in known]
    if additions:
        logger.warning("Scoperta recente: %d URL assenti nell'archivio; priorità a %s",
                       len(additions), additions[-1])
        links.extend(additions)
    if not links and archive_error is not None:
        raise archive_error
    return links


def is_valid_article(item):
    return valid_article(item)


def _fresh_source_url(url):
    # Squarespace has returned multi-hour cached HTML to an explicit
    # Cache-Control: no-cache request. A minute-scoped key pulls a fresh copy
    # and is shared by all attempts in that minute. Never use it as a permalink.
    parts = urlsplit(url)
    nonce = f"_artbooms_recent={int(time.time() // 60)}"
    query = f"{parts.query}&{nonce}" if parts.query else nonce
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _fetch_current_html(url, session):
    return fetch_html(_fresh_source_url(url), session=session, timeout=RECENT_TIMEOUT,
                      maximum_age=FRESH_SOURCE_MAX_AGE)


def _process_one(url, existing_item=None, session=None, *, known_items=None):
    existing_item = with_editorial_author(existing_item)
    previous = existing_item if valid_article(existing_item) else None
    try:
        if known_items is None:
            parsed = parse_article(url, session=session)
        else:
            html = _fetch_current_html(url, session)
            parsed = parse_article(url, html=html, session=session)
        parsed = with_editorial_author(parsed)
    except Exception:
        logger.exception("Errore parsing: %s", url)
        return previous, False
    if not isinstance(parsed, dict):
        return previous, False
    canonical = parsed.get("url")
    if known_items is not None and isinstance(canonical, str) and canonical != url:
        existing_item = with_editorial_author(known_items.get(canonical))
        previous = existing_item if valid_article(existing_item) else None
    # Preserve the author and optional fields BEFORE validation and hashing.
    item = preserve_optional(parsed, previous)
    if not valid_article(item) or parsed_time(item["published"]) > datetime.now(timezone.utc):
        logger.warning("Parsing incompleto, scheda precedente conservata: %s", url)
        return previous, False
    if previous is not None:
        if previous.get("_hash") is not None and previous["_hash"] != article_hash(previous):
            logger.warning("Possibile correzione manuale, scheda conservata: %s", url)
            return previous, False
        if all((item.get(k) or "") == (previous.get(k) or "")
               for k in ("url",) + EDITORIAL_FIELDS):
            return previous, False
    item["_hash"] = article_hash(item)
    item["_fetched_at"] = _now_iso()
    return item, True


def _feed_meta():
    return {
        "self_url": os.environ.get("SELF_FEED_URL", ""),
        "title": os.environ.get("FEED_TITLE", "ARTBOOMS - Archivio completo"),
        "description": os.environ.get("FEED_DESCRIPTION", "Tutti gli articoli di Artbooms"),
        "language": os.environ.get("FEED_LANGUAGE", "it-IT"),
        "build_time": datetime.now(timezone.utc),
    }


def generate_recent_items(*, on_new_publication=None):
    if not RECENT_URL:
        return [], _feed_meta()
    with requests.Session() as session:
        listing = _fetch_current_html(RECENT_URL, session)
        links = extract_recent_article_links_from_blog_html(listing, BASE_URL)[:RECENT_MAX_LINKS]
        if not links:
            raise ValueError("La raccolta recente non contiene collegamenti agli articoli")

        with cache_transaction(CACHE_PATH):
            items = _load_cache(allow_missing=True)["items"]
        now = datetime.now(timezone.utc)
        missing, refresh, seo_backfill = [], [], []
        for url in links:
            item = items.get(url)
            if not valid_article(item) or parsed_time(item["published"]) > now:
                missing.append(url)
            elif (now - parsed_time(item["published"])).total_seconds() < NEWS_SECONDS:
                last_attempt = _recent_refresh_attempts.get(url)
                if last_attempt is None or time.monotonic() - last_attempt >= RECENT_REFRESH_INTERVAL:
                    refresh.append(url)
            elif any(not isinstance(item.get(key), str) or not item[key].strip()
                     for key in ("seo_title", "seo_description")):
                last_attempt = _recent_refresh_attempts.get(url)
                if last_attempt is None or time.monotonic() - last_attempt >= LEGACY_SEO_REFRESH_INTERVAL:
                    seo_backfill.append(url)

        changed_items, unresolved = [], []
        # Drop obsolete keys; new/unresolved articles are never throttled.
        for url in list(_recent_refresh_attempts):
            if url not in links:
                del _recent_refresh_attempts[url]
        # If any publication is new or still being refreshed, the backfill
        # waits for the next cycle instead of increasing the work on that cycle.
        for url in missing + refresh + (seo_backfill[:LEGACY_SEO_BATCH] if not missing and not refresh else []):
            _recent_refresh_attempts[url] = time.monotonic()
            item, changed = _process_one(url, items.get(url), session, known_items=items)
            if changed:
                previous, saved = _commit_cache({"items": {item["url"]: item}})
                before = previous["items"].get(item["url"])
                item = saved["items"].get(item["url"])
                if valid_article(item) and item != before:
                    items[item["url"]] = item
                    changed_items.append(item)
                    current_time = datetime.now(timezone.utc)
                    prior_publication = parsed_time(before["published"]) if valid_article(before) else None
                    age = (current_time - parsed_time(item["published"])).total_seconds()
                    if (on_new_publication is not None and 0 <= age < NEWS_SECONDS
                            and (prior_publication is None or prior_publication > current_time)):
                        on_new_publication(item)
            if not valid_article(item) or parsed_time(item["published"]) > datetime.now(timezone.utc):
                unresolved.append(url)
        if unresolved:
            raise RecentMetadataIncomplete(f"Articoli recenti senza metadati utilizzabili: {', '.join(unresolved)}")
    return changed_items, _feed_meta()


def generate_items(force=False, *, on_new_publication=None, include_recent=True):
    # Network work runs outside the write lock. Merge against the latest file
    # at save time so a concurrent valid correction cannot be blindly replaced.
    with cache_transaction(CACHE_PATH):
        cache = _load_cache(allow_missing=force)
    archive_base = tuple(cache.get(key) for key in ARCHIVE_FIELDS)
    with requests.Session() as session:
        links = (_scan_archive(session=session) if include_recent
                 else _scan_archive(session=session, include_recent=False))
        if not links:
            logger.warning("Nessun link trovato: cache conservata")
            return [], {}
        links_hash = _hash_links(links)
        archive_changed = links_hash != cache.get("links_hash")
        cache["links_hash"] = links_hash
        cache["last_scan"] = _now_iso()
        items = cache["items"]
        cursor = cache.get("cursor", 0)
        if type(cursor) is not int or cursor < 0:
            cursor = 0
        cursor %= len(links)
        missing = [u for u in links if not valid_article(items.get(u))]
        if missing:
            # Keep recent additions prompt without letting repeatedly bad pages
            # freeze every other addition and every existing-article refresh.
            if MAX_BATCH == 1 and archive_changed:
                batch = missing[-1:]
            else:
                batch = missing[-(MAX_BATCH - 1):] if MAX_BATCH > 1 else []
                visited = 0
                while len(batch) < MAX_BATCH and visited < len(links):
                    url = links[(cursor + visited) % len(links)]
                    visited += 1
                    if url not in batch:
                        batch.append(url)
                cache["cursor"] = (cursor + visited) % len(links)
        else:
            batch = links[cursor:min(cursor + MAX_BATCH, len(links))]
        changed_items = []
        process_options = {} if include_recent else {"known_items": items}
        for index, url in enumerate(batch):
            previous = items.get(url)
            item, changed = _process_one(url, previous, session, **process_options)
            if changed and item is not None:
                items[item["url"]] = item
                changed_items.append(item)
                # Expose an accepted new story before the next network fetch.
                # A partial merge leaves the scan cursor for the final commit.
                if on_new_publication is not None and index + 1 < len(batch) and not valid_article(previous):
                    age = (datetime.now(timezone.utc) - parsed_time(item["published"])).total_seconds()
                    if 0 <= age < NEWS_SECONDS:
                        saved = _save_cache({"items": {item["url"]: item}})
                        if saved["items"].get(item["url"]) == item:
                            on_new_publication(item)
            time.sleep(REQUEST_DELAY)
        if not missing:
            cache["cursor"] = (cursor + len(batch)) % len(links)
        if include_recent:
            merged = _save_cache(cache)
        else:
            candidate = {key: cache[key] for key in ARCHIVE_FIELDS}
            candidate["items"] = {item["url"]: item for item in changed_items}
            _, merged = _commit_cache(candidate, archive_base=archive_base)
        # Report only edits actually accepted by the conservative merge.
        changed_items = [i for i in changed_items
                         if merged["items"].get(i["url"]) == i]
    return changed_items, _feed_meta()


def load_cache():
    return _load_cache()

