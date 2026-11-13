# -*- coding: utf-8 -*-
r"""
Площадки, которые сервер сам не читает: их страницы приносит браузер на ПК (torggroup_browser.py), с 13.11.2026.

Зачем. ТоргГрупп 12.11.2026 закрылся проверкой браузера DDoS-Guard: сервер получает 403 на любую страницу - список
лотов, страницы лотов, фото. Браузер на ПК проверку проходит; проход по площадке владелец запускает сам, когда нужно
(решение 13.11.2026: полуручной режим, в утренний прогон не встроен). Владелец написал площадке с просьбой пустить
адрес сервера.

ПК только приносит страницы. Решают и пишут в базу те же функции, что в обычных проходах сервера:
  - etp_collect.collect - новые лоты площадки и перечитывание старых -> etp_lots (ПК заберёт их в шаге 1 прогона);
  - status_refresh.run_pass - статус, цена, график и фото лотов ленты -> live_* / etp_*.
Им подставляется get = PageCache: отдаёт принесённую страницу, а если её нет - status_refresh.NotFetched, и лот
просто ждёт следующего прохода (без ошибок и тревог). Фото площадки ПК кладёт в кэш /img (imgproxy): у
пользователей фото с самой площадки тоже не открываются.

Порядок запросов с ПК (ключ импорта):
  1. POST /api/browser/pages - страницы списка (ПК листает список сам, etp_lots.<площадка>.list_lots);
  2. POST /api/browser/run   - сервер прогоняет сбор и статусы по тому, что есть, и отвечает, каких страниц не
     хватило (need: новые лоты, статусы, перечитывание - в этом порядке);
  3. POST /api/browser/pages - эти страницы (лот - через read_lot ПК, так приходит и страница торгов);
  4. POST /api/browser/run   - то же, уже со страницами;
  5. POST /api/browser/photos/missing, /api/browser/photos - фото, которых нет в кэше /img.
Повторный run безвреден: это те же проходы, что сервер делал сам.

Хосты - hosts(): HONESTLOT_BROWSER_HOSTS в .env через запятую, по умолчанию ТоргГрупп. Сервер к ним сам не ходит:
сбор лотов (etp_collect.run_pass), проверка статусов (status_refresh.run_pass), добор фото (photo_pass) их
пропускают, /img отдаёт их фото только из кэша. Если площадка пустит сервер: HONESTLOT_BROWSER_HOSTS= (пусто) и
перезапуск - всё снова как до 12.11.
Страницы лежат в pages_dir() рядом с базой PAGE_MAX_AGE_HOURS часов.
"""
import base64
import datetime
import hashlib
import json
import os
import threading
import time

from . import db

DEFAULT_HOSTS = "bankrot.torggroup.org"
PAGE_MAX_AGE_HOURS = 12
MAX_PAGE_BYTES = 3 * 1024 * 1024
MAX_PAGES_PER_REQUEST = 50
MAX_PHOTOS_PER_REQUEST = 20
CHALLENGE_MARKERS = ("ddos-guard/js-challenge", "<title>DDoS-Guard</title>")
MSK = datetime.timezone(datetime.timedelta(hours=3))
_run_lock = threading.Lock()


def hosts():
    raw = os.environ.get("HONESTLOT_BROWSER_HOSTS")
    raw = DEFAULT_HOSTS if raw is None else raw
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def is_browser_host(host):
    return (host or "").lower() in hosts()


def pages_dir():
    return os.path.join(os.path.dirname(os.path.abspath(db.db_path())), "browser_pages")


def _path(url):
    return os.path.join(pages_dir(), hashlib.sha1(url.encode("utf-8")).hexdigest() + ".json")


def _host(url):
    import etp_status
    return etp_status.host(url)


class Rejected(ValueError):
    """Страница не принята: чужая площадка, слишком большая или это страница проверки браузера."""


def save_pages(pages, now=None):
    """[{url, html}] -> сколько сохранено. Чужой хост, пустая страница, страница проверки - Rejected."""
    if len(pages) > MAX_PAGES_PER_REQUEST:
        raise Rejected(f"не больше {MAX_PAGES_PER_REQUEST} страниц за запрос")
    os.makedirs(pages_dir(), exist_ok=True)
    now = now or time.time()
    prune(now)
    saved = 0
    for p in pages:
        url, html = p.get("url") or "", p.get("html") or ""
        if not is_browser_host(_host(url)):
            raise Rejected(f"площадка не из HONESTLOT_BROWSER_HOSTS: {url[:100]}")
        if not html.strip() or len(html.encode("utf-8")) > MAX_PAGE_BYTES:
            raise Rejected(f"пустая или слишком большая страница: {url[:100]}")
        if any(m in html for m in CHALLENGE_MARKERS):
            raise Rejected(f"это страница проверки браузера, а не площадки: {url[:100]}")
        tmp = _path(url) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"url": url, "html": html, "at": now}, f, ensure_ascii=False)
        os.replace(tmp, _path(url))
        saved += 1
    return saved


def prune(now=None):
    """Удаляет страницы старше двух PAGE_MAX_AGE_HOURS. -> сколько удалено."""
    now = now or time.time()
    removed = 0
    try:
        names = os.listdir(pages_dir())
    except OSError:
        return 0
    for name in names:
        path = os.path.join(pages_dir(), name)
        try:
            if now - os.path.getmtime(path) > 2 * PAGE_MAX_AGE_HOURS * 3600:
                os.remove(path)
                removed += 1
        except OSError:
            pass
    return removed


class PageCache:
    """get для проходов сервера: принесённая с ПК страница (не старше max_age_hours), иначе NotFetched.
    needed - адреса, которых не хватило, по порядку."""

    def __init__(self, max_age_hours=PAGE_MAX_AGE_HOURS, now=None):
        self.max_age = max_age_hours * 3600
        self.now = now or time.time()
        self.needed = []

    def __call__(self, url):
        from . import status_refresh
        try:
            with open(_path(url), encoding="utf-8") as f:
                page = json.load(f)
            if self.now - page["at"] <= self.max_age and page.get("url") == url:
                return page["html"]
        except (OSError, ValueError, KeyError):
            pass
        if url not in self.needed:
            self.needed.append(url)
        raise status_refresh.NotFetched(url)


NEED_ORDER = {"new": 0, "status": 1, "reread": 2}


def run(host, now=None):
    """Сбор лотов и проверка статусов площадки host по принесённым страницам. -> {stats, status, need}.
    need - каких страниц не хватило, по порядку важности: [{url, full, kind}]; full - читать лот целиком (страница
    лота и торгов), иначе открыть одну страницу; kind - new (новый лот), status (статус лота ленты), reread (давно
    прочитанный лот)."""
    import etp_lots
    from . import etp_collect, status_refresh

    if not is_browser_host(host):
        raise Rejected(f"площадка не из HONESTLOT_BROWSER_HOSTS: {host}")
    collector = next((c for c in etp_lots.COLLECTORS if c.host == host), None)
    if collector is None:
        raise Rejected(f"нет сборщика для {host}")
    now = now or datetime.datetime.now(MSK)
    if not _run_lock.acquire(blocking=False):
        raise Busy("проход по этой площадке уже идёт")
    try:
        if not etp_collect._lock.acquire(timeout=5):
            raise Busy("сервер сейчас сам собирает лоты с площадок - повторите через несколько минут")
        try:
            known = db.etp_known(host)
            cache = PageCache(now=now.timestamp())
            stats = etp_collect.collect(collector, now, cache, lambda *_: None)
            collect_need = list(cache.needed)
        finally:
            etp_collect._lock.release()
        status_cache = PageCache(now=now.timestamp())
        status = status_refresh.run_pass(now, full=False, get=status_cache, sleep=lambda *_: None,
                                         only_hosts={host}, report=False)
        # список не принесён (или устарел) - collect остановился на первой его странице: сначала список
        list_missing = stats.get("list_error", "").startswith("NotFetched")
        # full - читать лот целиком (страница лота и торгов, read_lot ПК): его ждёт collect. Если страница лота уже
        # есть (принесена для статуса), collect спросит страницу торгов - её ПК просто открывает (full = False).
        items = {}
        if not list_missing:
            for url in collect_need:
                if collector.lot_id_from_url(url):
                    items[url] = {"url": url, "full": True,
                                  "kind": "reread" if etp_lots.listing_key(url) in known else "new"}
                else:
                    items[url] = {"url": url, "full": False, "kind": "new"}
        for url in status_cache.needed:
            if url in items:  # лот нужен и для статуса - читаем целиком, но в очереди раньше
                items[url]["kind"] = min(items[url]["kind"], "status", key=NEED_ORDER.get)
            else:
                items[url] = {"url": url, "full": False, "kind": "status"}
        need = sorted(items.values(), key=lambda x: NEED_ORDER[x["kind"]])
        state = etp_collect.load_state()
        state.setdefault("browser", {})[host] = {"at": now.isoformat(timespec="seconds"),
                                                 **{k: v for k, v in stats.items() if k != "error"},
                                                 "status": {k: v for k, v in status.items() if k != "etp"},
                                                 "need": len(need)}
        etp_collect.save_state(state)
        return {"stats": stats, "status": status, "need": need, "list_missing": list_missing}
    finally:
        _run_lock.release()


class Busy(RuntimeError):
    """Проход по площадке уже идёт (с ПК или сервером) - повторить позже."""


def photo_urls(host):
    """Адреса фото площадки, на которые ссылается лента и лоты с площадок, по порядку важности: сначала лоты, у
    которых других фото нет (собранные с площадки), потом остальные."""
    import etp_lots
    first, rest = [], []

    def add(group, items):
        for p in items or []:
            for u in (p.get("full"), p.get("thumb")):
                if u and etp_lots.photo_host(u) == host and u not in group:
                    group.append(u)

    for r in db.conn().execute("SELECT lot_id, photos, etp_photos FROM lots WHERE in_source = 1"):
        for col in ("photos", "etp_photos"):
            try:
                items = json.loads(r[col] or "[]")
            except ValueError:
                continue
            add(first if etp_lots.is_etp_lot_id(r["lot_id"]) and col == "photos" else rest, items)
    for r in db.conn().execute("SELECT data FROM etp_lots WHERE host = ?", (host,)):
        try:
            add(first, json.loads(r["data"]).get("photos"))
        except ValueError:
            continue
    seen = set()
    return [u for u in first + rest if not (u in seen or seen.add(u))]


def missing_photos(host, extra=(), limit=None):
    """Фото площадки без копии в кэше /img: сначала из extra (только что прочитанные страницы), потом лента."""
    from . import imgproxy
    out = []
    for u in list(extra) + photo_urls(host):
        if u not in out and imgproxy.allowed(u) and not imgproxy.cached(u):
            out.append(u)
            if limit and len(out) >= limit:
                break
    return out


def save_photos(photos):
    """[{url, data (base64), type}] -> сколько положено в кэш /img."""
    from . import imgproxy
    if len(photos) > MAX_PHOTOS_PER_REQUEST:
        raise Rejected(f"не больше {MAX_PHOTOS_PER_REQUEST} фото за запрос")
    saved = 0
    for p in photos:
        url = p.get("url") or ""
        if not is_browser_host(_host(url)):
            raise Rejected(f"площадка не из HONESTLOT_BROWSER_HOSTS: {url[:100]}")
        if not (p.get("type") or "").startswith("image/"):
            raise Rejected(f"не фото ({p.get('type')}): {url[:100]}")
        try:
            data = base64.b64decode(p.get("data") or "", validate=True)
        except ValueError:
            raise Rejected(f"фото не в base64: {url[:100]}")
        imgproxy.put(url, data)
        saved += 1
    return saved
