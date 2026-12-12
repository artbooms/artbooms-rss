import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from queue import Empty, SimpleQueue

import requests
from flask import Flask, Response, jsonify, redirect, request, send_file
from article_processor import (
    CACHE_PATH, RECENT_URL, RecentMetadataIncomplete, generate_items, generate_recent_items,
)
from cache_safety import atomic_write, atomic_json, cache_entries, cache_transaction, merge_cache
from cache_safety import parsed_time, with_editorial_authors
from editorial_taxonomy import categories_for
from news_sitemap import NEWS_SITEMAP_URL, news_sitemap_view
from news_sitemap_websub import notify_news_sitemap_topic
from news_sitemap_retry import PendingNewsNotifications
from rss_generator import build_rss
from websub import observe_feed, publish_pending, resolve_state_path

RAW_CACHE_URL = os.environ.get("RAW_CACHE_URL", "https://raw.githubusercontent.com/artbooms/artbooms-rss/main/cache/articles_cache.json")
USER_AGENT = "ArtboomsRSS/1.0 (+https://www.artbooms.com)"
FEED_SELF_URL = "https://rss.artbooms.com/rss"
RECENT_FEED_URL = "https://rss.artbooms.com/rss-recent"
RECENT_FEED_ITEMS = 25
FEED_PATH = os.environ.get("FEED_PATH", "feed.xml")
POPULATE_INTERVAL = max(0.1, float(os.environ.get("POPULATE_INTERVAL", "120")))
ARCHIVE_INTERVAL = max(POPULATE_INTERVAL, float(os.environ.get("ARCHIVE_INTERVAL", "900")))
RECENT_MAX_AGE = max(POPULATE_INTERVAL * 2, float(os.environ.get("RECENT_MAX_AGE", "600")))
LEADER_RETRY_INTERVAL = min(2.0, POPULATE_INTERVAL)
LEADER_PATH = CACHE_PATH + ".populator.lock"
WAKE_PATH = CACHE_PATH + ".wake"

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("artbooms")
_snapshot = None  # (file token, validated bytes, ETag)
_source_token = None
_source_digest = None
_feed_build_failed = False
_recent_snapshot = None
_worker_started_at = None
_update_lock = threading.Lock()
_start_lock = threading.Lock()
_stop = threading.Event()
_background_thread = None
_news_publication_queue = PendingNewsNotifications()
_notifications = SimpleQueue()


def _file_token(path):
    try:
        s = os.stat(path)
        return (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size)
    except FileNotFoundError:
        return None


def _read_file(path):
    with open(path, "rb") as handle:
        content = handle.read()
        s = os.fstat(handle.fileno())
        return content, (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size)


def _cache_entries(data):
    entries = cache_entries(data)
    raw = data.get("items", {})
    if len(entries) != len(raw):
        logger.warning("Lettura cache: %d record inutilizzabili esclusi dal feed", len(raw) - len(entries))
    return entries


def _validate_rss(content):
    root = ET.fromstring(content)
    items = root.findall("./channel/item")
    if root.tag != "rss" or root.get("version") != "2.0" or not items:
        raise ValueError("RSS non valido o privo di articoli")
    guids = [item.findtext("guid") for item in items]
    if None in guids or len(guids) != len(set(guids)):
        raise ValueError("GUID mancanti o duplicati")


def _load_snapshot():
    global _snapshot
    token = _file_token(FEED_PATH)
    if _snapshot is not None and token == _snapshot[0]:
        return _snapshot
    if token is not None:
        try:
            content, token = _read_file(FEED_PATH)
            _validate_rss(content)
            _snapshot = (token, content, hashlib.sha256(content).hexdigest())
        except (OSError, ValueError, ET.ParseError):
            logger.exception("XML su disco non utilizzabile: conservo l'ultima copia in memoria")
    return _snapshot


def bootstrap_cache():
    # Do not hold the write lock during a remote request.
    remote = None
    if os.environ.get("CACHE_BOOTSTRAP_REMOTE", "1") == "1":
        try:
            response = requests.get(RAW_CACHE_URL, headers={
                "User-Agent": USER_AGENT, "Cache-Control": "no-cache",
            }, timeout=15)
            response.raise_for_status()
            remote = response.json()
            _cache_entries(remote)
        except Exception:
            logger.warning("Cache GitHub non disponibile all'avvio", exc_info=True)
            remote = None
    with cache_transaction(CACHE_PATH):
        local = None
        try:
            with open(CACHE_PATH, encoding="utf-8") as handle:
                local = json.load(handle)
            _cache_entries(local)
        except (OSError, ValueError, TypeError):
            local = None
        if local is None and remote is None:
            raise RuntimeError("Nessuna cache utilizzabile disponibile")
        if remote is None:
            selected = local
        else:
            selected = remote if local is None else merge_cache(remote, local)[0]
        selected = with_editorial_authors(selected)
        if selected != local:
            atomic_json(CACHE_PATH, selected)


def _editorial_xml(content):
    return re.sub(br"<lastBuildDate>[^<]*</lastBuildDate>", b"", content)


def rebuild_feed():
    """Refresh from the cache; keep last valid bytes on every failure."""
    global _snapshot, _source_digest, _source_token, _feed_build_failed
    try:
        if (not _feed_build_failed and _snapshot is not None and _file_token(CACHE_PATH) == _source_token
                and _file_token(FEED_PATH) == _snapshot[0]):
            return False
        with cache_transaction(FEED_PATH):
            old = _load_snapshot()
            cache_bytes, cache_token = _read_file(CACHE_PATH)
            entries = _cache_entries(json.loads(cache_bytes))
            items = [i for i in entries.values() if "/blog/" in i["url"]]
            if not items:
                raise ValueError("Nessun articolo utilizzabile")
            fields = ("url", "title", "description", "author", "published", "modified", "image")
            editorial = [
                ({k: i.get(k) for k in fields}, categories_for(i))
                for i in sorted(items, key=lambda i: i["url"])
            ]
            digest = hashlib.sha256(json.dumps(editorial, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
            if (old is not None and digest == _source_digest
                    and _file_token(FEED_PATH) == old[0]):
                _source_token = cache_token
                _feed_build_failed = False
                return False
            xml = build_rss(items, {
                "title": "ARTBOOMS", "link": "https://www.artbooms.com",
                "description": "Archivio completo di ARTBOOMS", "language": "it-IT",
                "self": FEED_SELF_URL,
            })
            if isinstance(xml, tuple):
                xml = xml[0]
            content = xml.encode("utf-8") if isinstance(xml, str) else xml
            _validate_rss(content)
            changed = old is None or _editorial_xml(old[1]) != _editorial_xml(content)
            # Repair a missing/corrupt disk copy even if in-memory bytes survive.
            if changed:
                atomic_write(FEED_PATH, content)
            elif _file_token(FEED_PATH) != old[0]:
                atomic_write(FEED_PATH, old[1])
            _load_snapshot()
            _source_token, _source_digest = cache_token, digest
            _feed_build_failed = False
            if changed:
                logger.info("Feed pubblicato: %d articoli", len(items))
        # Separate notification state never participates in cache/feed writes.
        # Network publication runs only in the background after public readiness.
        observe_feed(_snapshot[1], state_path=resolve_state_path(CACHE_PATH))
        return changed
    except Exception:
        _feed_build_failed = True
        logger.exception("Ricostruzione fallita: conservo l'ultimo feed valido")
        _load_snapshot()
        return False


def _update_once(news_urls=None, *, notify_early=False):
    if not _update_lock.acquire(blocking=False):
        return False, False
    changed, rebuilt = False, False
    observed_early = set()

    def publish_new(item):
        nonlocal rebuilt
        rebuilt = rebuild_feed() or rebuilt
        _notify_websub()
        # The XML dispatcher independently checks the published RSS GUIDs and
        # the public sitemap. Keep its bounded retry even if rebuilding failed.
        url = item["url"]
        if _notify_news_sitemap([url], True, saved_items={url: item}):
            observed_early.add(url)

    try:
        try:
            items, _ = generate_items(on_new_publication=publish_new if notify_early else None)
            changed = bool(items)
            # Optional output for the independent sitemap-topic notification.
            # Keep the original two-value return contract for existing callers/tests.
            if changed and news_urls is not None:
                news_urls.extend(
                    item["url"] for item in items
                    if isinstance(item, dict) and isinstance(item.get("url"), str)
                    and item["url"] not in observed_early
                )
        finally:
            rebuilt = rebuild_feed() or rebuilt
    finally:
        _update_lock.release()
    return changed, rebuilt


def _notify_websub():
    # Retry observing unchanged bytes too if notification-state I/O recovered.
    # Network calls are confined to this leader hook, outside feed/cache locks.
    try:
        snapshot = _load_snapshot()
        if snapshot is not None:
            state_path = resolve_state_path(CACHE_PATH)
            observe_feed(snapshot[1], state_path=state_path)
            publish_pending(state_path=state_path)
    except Exception:
        logger.exception("WebSub non disponibile; feed conservato")


def _notify_news_sitemap(news_urls, feed_ready, *, saved_items=None):
    # Google documents WebSub discovery for RSS/Atom, not XML sitemaps.
    # Preserve the existing low-cost experiment; allow an explicit opt-out.
    # Never ping unchanged news on deploy.
    if os.environ.get("NEWS_SITEMAP_WEBSUB_ENABLED", "1") != "1":
        _news_publication_queue.clear()
        return True
    try:
        now, monotonic = time.time(), time.monotonic()
        if news_urls:
            if saved_items is None:
                with open(CACHE_PATH, encoding="utf-8") as handle:
                    saved_items = _cache_entries(json.load(handle))
            _news_publication_queue.observe(news_urls, saved_items, now=now, monotonic=monotonic)
        if not _news_publication_queue.pending or (news_urls and not feed_ready):
            return True
        snapshot = _load_snapshot()
        if snapshot is None:
            return True
        ready = {item.findtext("guid") for item in ET.fromstring(snapshot[1]).findall("./channel/item")}
        _news_publication_queue.dispatch(notify_news_sitemap_topic, ready, now=now, monotonic=monotonic)
        return True
    except Exception:
        logger.exception("News sitemap WebSub: errore isolato; RSS conservato")
        return False


def _discovery_path():
    return CACHE_PATH + ".discovery.json"


def _recent_status():
    if not RECENT_URL or _worker_started_at is None:
        return None
    now = time.time()
    try:
        with open(_discovery_path(), encoding="utf-8") as handle:
            status = json.load(handle)
        age = now - status["at"]
        if 0 <= age <= RECENT_MAX_AGE:
            return "partial" if status["partial"] else "current"
        return "stale"
    except (OSError, ValueError, TypeError, KeyError):
        return None if now - _worker_started_at <= RECENT_MAX_AGE else "stale"


def _discover_recent():
    published = set()

    def enqueue(item):
        _notifications.put(item)
        published.add(item["url"])

    try:
        changed, _ = generate_recent_items(on_new_publication=enqueue)
        for item in changed:
            if item["url"] not in published:
                _notifications.put(item)
        atomic_json(_discovery_path(), {"at": time.time(), "partial": False})
    except RecentMetadataIncomplete as exc:
        atomic_json(_discovery_path(), {"at": time.time(), "partial": True})
        logger.warning("%s", exc)
    except Exception:
        logger.exception("Scoperta recente fallita; nuovo tentativo al prossimo ciclo")


def _maintain_archive():
    try:
        items, _ = generate_items(include_recent=False)
        for item in items:
            _notifications.put(item)
    except Exception:
        logger.exception("Manutenzione archivio fallita; cache conservata")


def _publish_notifications():
    items = {}
    while True:
        try:
            item = _notifications.get_nowait()
        except Empty:
            break
        items[item["url"]] = item
    rebuild_feed()
    # Keep durable RSS delivery first and isolate network calls from ingestion.
    if not _feed_build_failed:
        _notify_websub()
    _notify_news_sitemap(list(items), not _feed_build_failed, saved_items=items)


def _lead_populator():
    intervals = {
        _discover_recent: POPULATE_INTERVAL,
        _maintain_archive: ARCHIVE_INTERVAL if RECENT_URL else POPULATE_INTERVAL,
        _publish_notifications: POPULATE_INTERVAL,
    }
    if not RECENT_URL:
        del intervals[_discover_recent]
    next_run = dict.fromkeys(intervals, 0.0)
    wake_task = _discover_recent if RECENT_URL else _maintain_archive
    wake_token = _file_token(WAKE_PATH)
    running = {}
    with ThreadPoolExecutor(max_workers=len(intervals), thread_name_prefix="ARTBOOMS") as pool:
        while not _stop.is_set():
            token = _file_token(WAKE_PATH)
            if token != wake_token:
                wake_token = token
                next_run[wake_task] = 0.0
            now = time.monotonic()
            for task, interval in intervals.items():
                if task in running:
                    if not running[task].done():
                        continue
                    try:
                        running.pop(task).result()
                    except Exception:
                        logger.exception("Ciclo %s fallito", task.__name__)
                queued = task is _publish_notifications and not _notifications.empty()
                if now >= next_run[task] or queued:
                    running[task] = pool.submit(task)
                    next_run[task] = now + interval
            _stop.wait(LEADER_RETRY_INTERVAL)


def background_populator():
    # This lock is independent of cache/feed write locks. Never delete it:
    # locks follow an inode, not the pathname. Kernel release covers worker death.
    os.makedirs(os.path.dirname(os.path.abspath(LEADER_PATH)), exist_ok=True)
    while not _stop.is_set():
        with open(LEADER_PATH, "a+b") as leader:
            try:
                fcntl.flock(leader.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                _stop.wait(LEADER_RETRY_INTERVAL)
                continue
            logger.info("Popolatore leader PID %s", os.getpid())
            try:
                leader.seek(0)
                leader.truncate()
                leader.write(str(os.getpid()).encode())
                leader.flush()
                _lead_populator()
            finally:
                fcntl.flock(leader.fileno(), fcntl.LOCK_UN)


def start_background():
    global _background_thread
    if os.environ.get("POPULATOR_ENABLED", "1") != "1":
        return
    with _start_lock:
        if _background_thread is None or not _background_thread.is_alive():
            _stop.clear()
            _background_thread = threading.Thread(
                target=background_populator, name="BackgroundPopulator", daemon=True)
            _background_thread.start()


def start_worker():
    # Called after fork by Gunicorn, including when --preload is used.
    global _worker_started_at
    if os.environ.get("POPULATOR_ENABLED", "1") == "1":
        _worker_started_at = time.time()
    try:
        bootstrap_cache()
    except RuntimeError:
        if _load_snapshot() is None:
            raise
        logger.exception("Avvio con l'ultimo XML valido; cache da ripristinare")
    rebuild_feed()
    if _load_snapshot() is None:
        raise RuntimeError("Avvio interrotto: nessun feed valido")
    start_background()


def stop_worker():
    _stop.set()


def _unavailable(message):
    response = Response(message, status=503, mimetype="text/plain")
    response.headers["Retry-After"] = str(max(1, int(POPULATE_INTERVAL)))
    response.headers["Cache-Control"] = "no-store"
    return response


def _with_discovery_status(response, status):
    if status is not None:
        response.headers["X-Artbooms-Discovery"] = status
    return response


def _rss_response(content, etag):
    response = Response(content, mimetype="application/rss+xml")
    response.set_etag(etag)
    response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    return response.make_conditional(request)


@app.route("/rss")
@app.route("/rss.xml")
@app.route("/feed.xml")
def rss():
    host = request.headers.get("Host", "").partition(":")[0].lower()
    if host == "artbooms-rss-x6pc.onrender.com":
        return redirect(FEED_SELF_URL, code=301)
    rebuild_feed()
    snapshot = _load_snapshot()
    if snapshot is None:
        return _unavailable("Feed temporaneamente non disponibile")
    if _feed_build_failed:
        response = Response(snapshot[1], mimetype="application/rss+xml")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Artbooms-Feed-State"] = "stale"
        return response
    return _rss_response(snapshot[1], snapshot[2])


@app.route("/rss-recent")
def rss_recent():
    global _recent_snapshot
    if request.host.partition(":")[0].lower() == "artbooms-rss-x6pc.onrender.com":
        return redirect(RECENT_FEED_URL, code=301)
    status = _recent_status()
    if status == "stale":
        return _with_discovery_status(
            _unavailable("Scoperta delle notizie temporaneamente non aggiornata"), status)
    try:
        snapshot = _recent_snapshot
        token = _file_token(CACHE_PATH)
        if snapshot is None or token != snapshot[0]:
            content, token = _read_file(CACHE_PATH)
            items = [item for item in _cache_entries(json.loads(content)).values()
                     if item["url"].startswith("https://www.artbooms.com/blog/")]
            if not items:
                raise ValueError("Cache senza articoli utilizzabili")
            items.sort(key=lambda item: item["url"])
            items.sort(key=lambda item: parsed_time(item["published"]), reverse=True)
            items = items[:RECENT_FEED_ITEMS]
            latest = max(
                parsed_time(item.get("modified")) or parsed_time(item["published"]) for item in items
            )
            latest = max(latest, parsed_time(items[0]["published"]))
            xml = build_rss(items, {
                "title": "ARTBOOMS", "description": "Ultime notizie di ARTBOOMS",
                "self": RECENT_FEED_URL, "language": "it-IT", "hub": None, "build_time": latest,
            }).encode("utf-8")
            _validate_rss(xml)
            snapshot = _recent_snapshot = (token, xml, hashlib.sha256(xml).hexdigest())
        return _with_discovery_status(_rss_response(snapshot[1], snapshot[2]), status)
    except Exception:
        logger.exception("RSS recente non disponibile")
        return _unavailable("Feed recente temporaneamente non disponibile")


@app.route("/debug/cache")
def debug_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
        return jsonify(articles_in_cache=len(data.get("items", {})), usable_articles=len(_cache_entries(data)))
    except (OSError, ValueError, TypeError):
        return jsonify(articles_in_cache=0, usable_articles=0)


@app.route("/cache/download")
def cache_download():
    response = send_file(os.path.abspath(CACHE_PATH), mimetype="application/json", conditional=False)
    response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    return response


@app.route("/healthz")
def healthz():
    response = jsonify(ok=True, service="artbooms-rss")
    _with_discovery_status(response, _recent_status())
    revision = os.environ.get("RENDER_GIT_COMMIT", "")
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        response.headers["X-Artbooms-Revision"] = revision
    return response


@app.route("/")
def home():
    return Response('''<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<title>ARTBOOMS</title>
<meta name="google-site-verification" content="kB6T4eVcha1nR3EBJ3VdvbgYYMQ-WwhxUwG45_5Af60">
<link rel="alternate" type="application/rss+xml" title="ARTBOOMS" href="https://rss.artbooms.com/rss-recent">
</head><body><h2>ARTBOOMS</h2><p><a href="/rss-recent">Ultime notizie</a></p>
<p><a href="/rss">RSS storico completo</a></p>
<p><a href="/news-sitemap.xml">News sitemap</a></p></body></html>''', mimetype="text/html")


@app.route("/news-sitemap.xml")
def news_sitemap():
    status = _recent_status()
    return _with_discovery_status(news_sitemap_view(recent_health=status != "stale"), status)


@app.route("/robots.txt")
def robots_txt():
    return Response(
        f"User-agent: *\nDisallow:\n\nSitemap: {NEWS_SITEMAP_URL}\n",
        mimetype="text/plain",
    )


@app.route("/wake")
def wake():
    start_background()
    atomic_write(WAKE_PATH, str(time.time_ns()).encode())
    return jsonify(status="ok", message="Aggiornamento richiesto al popolatore unico"), 200


# Importing app (including Gunicorn preload) has no network or thread side effects.
if __name__ == "__main__":
    start_worker()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), use_reloader=False)
