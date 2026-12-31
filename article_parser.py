import re
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
import requests
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger("article_parser")
SITE_TIMEZONE = ZoneInfo("Europe/Rome")

MONTHS_EN_SHORT = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12
}

def _parse_date(s: str):
    if not s:
        return None
    s = re.sub(r"[\xa0\u200b]+", " ", s).strip()
    s = re.sub(r"\s+", " ", s)
    if re.match(r"^[\d\-_/]+$", s):
        return None
    try:
        dt = dateparser.parse(s, fuzzy=True)
        if dt:
            if dt.tzinfo is None:
                # A timezone-free Squarespace date is local editorial time,
                # not UTC. Explicit offsets are always retained unchanged.
                dt = dt.replace(tzinfo=SITE_TIMEZONE)
            return dt
    except Exception:
        pass
    m = re.match(r"^([A-Za-z]{3})\s+(\d{1,2}),\s*(\d{4})$", s)
    if m:
        mon, day, year = m.groups()
        mon_num = MONTHS_EN_SHORT.get(mon.capitalize())
        if mon_num:
            try:
                return datetime(int(year), mon_num, int(day), tzinfo=SITE_TIMEZONE)
            except Exception:
                return None
    return None


def fetch_html(url, session=None, timeout=20, *, maximum_age=None):
    s = session or requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/159.0.0.0 Safari/537.36"
        )
    }
    started = time.monotonic()
    try:
        r = s.get(url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        logger.warning("Squarespace GET %s failed: %s duration=%.3fs",
                       url, type(exc).__name__, time.monotonic() - started)
        raise
    log = logger.warning if r.status_code >= 400 else logger.info
    log("Squarespace GET %s status=%s duration=%.3fs age=%s retry_after=%s cache=%s",
        url, r.status_code, time.monotonic() - started,
        r.headers.get("Age", "-"), r.headers.get("Retry-After", "-"),
        r.headers.get("X-Cache", r.headers.get("CF-Cache-Status", "-")))
    r.raise_for_status()
    age = r.headers.get("Age", "")
    if maximum_age is not None and age.isdecimal() and int(age) > maximum_age:
        raise ValueError(f"Risposta Squarespace in cache da {age}s: {urlsplit(url).path}")
    return r.text


def _first_meta(soup, attrs_list):
    for attrs in attrs_list:
        tag = soup.find("meta", attrs=attrs)
        if tag:
            val = tag.get("content") or tag.get("value")
            if val:
                return val.strip()
    return None


def _article_url(href, base_url):
    expected_host = urlsplit(base_url).hostname
    try:
        parts = urlsplit(urljoin(base_url, href.strip()))
        if (parts.scheme not in ("http", "https")
                or parts.hostname != expected_host
                or parts.username or parts.password
                or parts.port not in (None, 80, 443)
                or parts.query or parts.fragment):
            return None
        path = parts.path.rstrip("/")
        if (not path.startswith("/blog/")
                or "/tag/" in path or "/category/" in path):
            return None
        return urlunsplit(("https", expected_host, path, "", ""))
    except (AttributeError, ValueError, TypeError):
        return None


def extract_recent_article_links_from_blog_html(html: str, base_url: str):
    """Read only native collection headings, newest first; never body links."""
    soup = BeautifulSoup(html, "lxml")
    links, seen = [], set()
    for tag in soup.select("article h1.entry-title a[href]"):
        url = _article_url(tag["href"], base_url)
        if url is not None and url not in seen:
            seen.add(url)
            links.append(url)
    return links


def extract_article_links_from_archive_html(html: str, base_url: str):
    soup = BeautifulSoup(html, "lxml")

    items = list(reversed(soup.select("li.archive-item")))

    links_with_dates = []
    seen = set()
    debug_preview = []

    for idx, item in enumerate(items):
        date_tag = (
            item.find("span", class_=re.compile(r"archive-item-date-after"))
            or item.find("span", class_=re.compile(r"archive-item-date-before"))
            or item.find("span", class_=re.compile(r"archive-item-date"))
        )
        link_tag = item.find("a", href=True)
        if not date_tag or not link_tag:
            continue

        date_text = date_tag.get_text(" ", strip=True)
        dt = _parse_date(date_text)

        if len(debug_preview) < 5:
            debug_preview.append(
                f"[{idx}] raw='{date_text}' → parsed='{dt.isoformat() if dt else None}'"
            )

        if not dt:
            continue

        abs_url = _article_url(link_tag["href"], base_url)
        if abs_url is None or abs_url in seen:
            continue
        seen.add(abs_url)

        if dt.year < 2016:
            continue

        links_with_dates.append((dt, idx, abs_url))

    if debug_preview:
        logger.info("🧩 DEBUG date estratte (prime 5):\n%s", "\n".join(debug_preview))

    links_with_dates.sort(key=lambda x: (x[0], x[1]))
    links = [u for _, _, u in links_with_dates]

    if links:
        logger.info("Trovati %s articoli nell’archivio.", len(links))
        logger.info("Primo articolo: %s — Ultimo: %s", links[0], links[-1])
    else:
        logger.warning("Nessun articolo trovato nell’archivio.")
    return links


def _parse_metadata_date(value):
    # Archive labels are human-readable. Article metadata must supply its own
    # date and time so an incomplete value cannot become today's publication.
    if not value or not re.match(r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}", value):
        return None
    try:
        instant = dateparser.isoparse(value)
        return instant if instant.tzinfo else instant.replace(tzinfo=SITE_TIMEZONE)
    except (ValueError, OverflowError):
        return None


# ---------------------------------------------------------------
# 🔧 parse_article: estrae SOLO i meta itemprop richiesti
# ---------------------------------------------------------------
def parse_article(url, html=None, session=None):
    try:
        if html is None:
            html = fetch_html(url, session=session)
    except Exception as e:
        logger.exception("fetch_html failed for %s: %s", url, e)
        return {
            "url": url, "title": None, "seo_title": None, "description": None, "seo_description": None,
            "author": None, "published": None, "modified": None,
            "content_text": "", "image": None,
        }

    soup = BeautifulSoup(html, "lxml")

    # The public headline is distinct from the SEO title (itemprop=name).
    # News sitemap titles must be the title as it appears on the article.
    headline = soup.select_one("article h1.entry-title, h1.entry-title, article h1")
    title = headline.get_text(" ", strip=True) if headline else None
    if not title:
        title = _first_meta(soup, [{"itemprop": "headline"}, {"itemprop": "name"}])
    # Squarespace exposes the independently edited SEO title as itemprop=name.
    # Do not let the generic site header substitute for it.
    seo_title = _first_meta(soup, [{"itemprop": "name"}])
    if not seo_title and soup.title:
        seo_title = soup.title.get_text(" ", strip=True)
    canonical = soup.find("link", rel="canonical", href=True)
    canonical_url = (canonical["href"] if canonical is not None
                     else _first_meta(soup, [{"itemprop": "url"}]))
    description = _first_meta(soup, [{"itemprop": "description"}])
    # Keep the explicitly authored SEO description separate from the article
    # excerpt/description, even when Squarespace exposes identical text.
    seo_description = _first_meta(soup.head or soup, [{"name": "description"}])
    thumbnail   = _first_meta(soup, [{"itemprop": "thumbnailUrl"}])  # preferito
    author      = _first_meta(soup, [{"itemprop": "author"}])
    published   = _first_meta(soup, [{"itemprop": "datePublished"}])
    modified    = _first_meta(soup, [{"itemprop": "dateModified"}])

    # 🔧 fallback immagine se manca la miniatura
    if not thumbnail:
        alt_img = _first_meta(soup, [{"itemprop": "image"}])
        if alt_img:
            thumbnail = alt_img
        else:
            link_img = soup.find("link", rel="image_src")
            if link_img and link_img.get("href"):
                thumbnail = link_img["href"].strip()

    canonical = _article_url(canonical_url or url, url)

    # normalizza immagine
    image_url = thumbnail.replace("http://", "https://") if thumbnail else None

    # date
    pub_dt = _parse_metadata_date(published)
    mod_dt = _parse_metadata_date(modified)
    # Keep the real modification date; published alone controls feed order
    # and the 48-hour News window, so an edit never republishes an old URL.

    # log di verifica
    logger.info("Parsed articolo: %s | titolo=%s | autore=%s | img=%s",
                canonical, title, author, image_url)

    return {
        "url": canonical,
        "title": title,
        "seo_title": seo_title,
        "description": description or "",
        "seo_description": seo_description,
        "author": author,
        "published": pub_dt.isoformat() if pub_dt else None,
        "modified": mod_dt.isoformat() if mod_dt else None,
        "image": image_url,
    }

