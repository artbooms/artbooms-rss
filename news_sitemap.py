import datetime
import os
import re
from html import unescape
from cache_safety import cache_entries, xml_text
import json
import logging
import requests
from flask import Response, has_request_context, request

NEWS_CACHE_URL = os.environ.get("RAW_CACHE_URL", "https://raw.githubusercontent.com/artbooms/artbooms-rss/main/cache/articles_cache.json")
LOCAL_CACHE_PATH = os.environ.get("CACHE_PATH", "cache/articles_cache.json")
LOCAL_FIRST = True  # Cache locale aggiornata; GitHub resta il recupero.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)

# 🔹 finestra Google News: 2 giorni
DAYS_WINDOW = 2

SITE_NAME = "ARTBOOMS"
LANG = "it"
ARTICLE_URL_PREFIX = "https://www.artbooms.com/blog/"
NEWS_SITEMAP_URL = "https://rss.artbooms.com/news-sitemap.xml"
NEWS_SITEMAP_HUB = "https://pubsubhubbub.appspot.com/"


def _escape_xml(s: str) -> str:
    s = xml_text(s)
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
    )


def _xml_response(xml: str, *, source: str = "local", recent_health=None) -> Response:
    resp = Response(xml, mimetype="application/xml")
    # WebSub permits HTTP resources other than feeds; discovery is via Link.
    # Google hub support for a sitemap XML topic is not guaranteed.
    resp.headers.add("Link", f'<{NEWS_SITEMAP_URL}>; rel="self"')
    if os.environ.get("NEWS_SITEMAP_WEBSUB_ENABLED", "1") == "1":
        resp.headers.add("Link", f'<{NEWS_SITEMAP_HUB}>; rel="hub"')
    resp.headers["X-Artbooms-Cache-Source"] = source
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    if source == "github" or recent_health is False:
        # A GitHub snapshot or an interrupted discovery may miss recent URLs.
        # Keep known News available without validating an incomplete snapshot.
        resp.headers["Cache-Control"] = "no-store"
        return resp
    resp.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    # Hash the finished XML so publication, edits and 48-hour expiry are visible.
    # A weak tag also identifies equivalent compressed representations.
    resp.add_etag(weak=True)
    if has_request_context():
        resp.make_conditional(request)
    return resp


def _cache_items(data):
    entries = cache_entries(data)
    if len(entries) != len(data.get("items", {})):
        logging.warning("News sitemap: escluse singole voci inutilizzabili")
    return list(entries.values())


def _load_local_items():
    with open(LOCAL_CACHE_PATH, encoding="utf-8") as handle:
        return _cache_items(json.load(handle))


def _load_remote_items():
    response = requests.get(NEWS_CACHE_URL, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}, timeout=15)
    response.raise_for_status()
    return _cache_items(response.json())


def _unavailable_response():
    response = Response("Sitemap temporaneamente non disponibile", status=503, mimetype="text/plain")
    response.headers["Retry-After"] = "120"
    response.headers["Cache-Control"] = "no-store"
    return response


def news_sitemap_view(*, recent_health=None):
    """Publish the last 48 hours from live articles or a marked GitHub fallback."""
    sources = (("local", _load_local_items), ("github", _load_remote_items))
    if recent_health is False:
        sources = sources[:1]
    elif not LOCAL_FIRST:
        sources = reversed(sources)
    items = None
    for source, load in sources:
        try:
            items = load()
            break
        except Exception as exc:
            logging.warning("News sitemap, sorgente %s non disponibile: %s", source, exc)
    if items is None:
        return _unavailable_response()

    now = datetime.datetime.utcnow().replace(tzinfo=datetime.timezone.utc)
    window = datetime.timedelta(days=DAYS_WINDOW)

    recent = []
    newest = None
    for it in items:
        if not isinstance(it, dict):
            continue

        url = it.get("url")
        title = xml_text(it.get("title")).strip()
        pub_str = it.get("published")

        if (not isinstance(url, str) or not url.startswith(ARTICLE_URL_PREFIX)
                or url == ARTICLE_URL_PREFIX or "?" in url or "#" in url
                or xml_text(url) != url or any(character.isspace() for character in url)
                or not title or not isinstance(pub_str, str)):
            continue

        try:
            pub_dt = datetime.datetime.fromisoformat(pub_str.strip().replace("Z", "+00:00"))
        except ValueError:
            continue

        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=datetime.timezone.utc)

        if pub_dt > now:
            continue

        if newest is None or pub_dt > newest[0] or (pub_dt == newest[0] and url < newest[1]):
            newest = (pub_dt, url)

        if now - pub_dt >= window:
            continue

        it = dict(it)
        it["_pub_dt"] = pub_dt
        it["_url"] = url
        it["_title"] = title
        recent.append(it)

    recent.sort(key=lambda a: a["_url"])
    recent.sort(key=lambda a: a["_pub_dt"], reverse=True)
    recent = recent[:1000]
    if recent_health is False and not recent:
        return _unavailable_response()

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"',
        '        xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">',
    ]

    for it in recent:
        loc = _escape_xml(it["_url"])
        title = _escape_xml(re.sub(r"\s+[—–-]\s+ARTBOOMS\s*$", "", unescape(it["_title"]), flags=re.I))
        pub_iso = it["_pub_dt"].replace(microsecond=0).isoformat()

        parts.append("  <url>")
        parts.append(f"    <loc>{loc}</loc>")
        parts.append("    <news:news>")
        parts.append("      <news:publication>")
        parts.append(f"        <news:name>{_escape_xml(SITE_NAME)}</news:name>")
        parts.append(f"        <news:language>{LANG}</news:language>")
        parts.append("      </news:publication>")
        parts.append(f"      <news:publication_date>{pub_iso}</news:publication_date>")
        parts.append(f"      <news:title>{title}</news:title>")
        parts.append("    </news:news>")
        parts.append("  </url>")

    # Fuori dalle 48 ore resta un URL standard, senza metadati Google News.
    if not recent and newest is not None:
        parts.append("  <url>")
        parts.append(f"    <loc>{_escape_xml(newest[1])}</loc>")
        parts.append("  </url>")

    parts.append("</urlset>")
    return _xml_response("\n".join(parts), source=source, recent_health=recent_health)
