# -*- coding: utf-8 -*-
r"""
ТоргГрупп через браузер на ПК (с 13.11.2026, решение владельца: полуручной режим).

Зачем. С 12.11.2026 bankrot.torggroup.org закрыт проверкой браузера DDoS-Guard: сервер и любой
скрипт получают 403 со страницей «Checking your browser» - и на список лотов, и на страницы лотов,
и на фото (/Picture/Show/<id>). Обычный браузер проходит проверку сам за несколько секунд. Поэтому
страницы площадки читает браузер на ПК (Playwright, как шаг оценки), а разбирает и решает всё
сервер теми же функциями, что раньше (miniapp/backend/app/browser_pages.py): новые лоты и
перечитывание (etp_collect.collect), статус, цена и фото лотов ленты (status_refresh.run_pass).
В утренний прогон шаг не встроен: владелец запускает его сам, когда нужно (решение 13.11.2026).
Владелец написал площадке с просьбой пустить адрес сервера; если пустит - HONESTLOT_BROWSER_HOSTS=
(пусто) в .env сервера, и этот шаг больше не нужен.

Запуск:
    python torggroup_browser.py               # проход, не дольше DEFAULT_MINUTES минут
    python torggroup_browser.py --minutes 90  # первый проход: перечитать всё и скачать фото
    python torggroup_browser.py --no-photos   # без фото
    python torggroup_browser.py --probe       # только проверить, пускает ли площадка браузер
Откроется окно браузера - его не трогать.

Что делает:
  1. листает список лотов площадки (Москва и МО, «Подтвержден» и «Прием заявок») и отправляет
     страницы на сервер;
  2. сервер отвечает, каких страниц не хватает: новые лоты (страница лота и торгов), статусы
     открытых публичных предложений и избранного, давно прочитанные лоты - в этом порядке;
  3. браузер читает их (пауза PAUSE_SECONDS между страницами) и отправляет; сервер проходит по ним;
  4. фото: сервер говорит, каких копий у него нет (сначала лотов без других фото), браузер скачивает
     их и отправляет - у пользователей фото открываются с нашего сервера (с площадки - уже нет).
Время делится: страницам - до (1 - PHOTO_SHARE) времени, остальное - фото. Что не успел - в
следующий запуск. Ничего не пишет в таблицу; новые лоты попадут в ленту утренним прогоном (шаг 1
забирает их с сервера).

Браузер - обычный Chromium с окном, без маскировки. Если вместо страницы площадка показывает капчу
или проверка не проходит за CHALLENGE_WAIT_SECONDS - проход останавливается (Challenge), уже
прочитанное сервер всё равно обработает. Капчу никто не решает.
"""
import argparse
import base64
import sys
import time

import requests

import etp_lots

CHALLENGE_WAIT_SECONDS = 30  # столько ждём, пока браузер сам пройдёт проверку DDoS-Guard
PAGE_TIMEOUT_MS = 60_000
PAUSE_SECONDS = 3.0          # пауза между страницами площадки
PHOTO_PAUSE_SECONDS = 1.0    # пауза между фото
DEFAULT_MINUTES = 40
PHOTO_SHARE = 0.3            # доля времени на фото
PAGES_PER_POST = 20
PHOTOS_PER_POST = 10
ERRORS_IN_ROW_STOP = 5       # столько страниц подряд не открылись - площадка сбоит, стоп
SERVER_TIMEOUT = 300


class Challenge(Exception):
    """Площадка показала проверку браузера, и браузер не прошёл её сам (капча или отказ)."""


def _challenge_shown(page):
    try:
        if "ddos-guard" in (page.title() or "").lower():
            return True
        return "ddos-guard/js-challenge" in page.content()
    except Exception:  # страница как раз перезагружается после проверки
        return True


def _is_challenge(resp, page):
    if resp is None:
        return _challenge_shown(page)
    server = (resp.headers.get("server") or "").lower()
    return resp.status in (403, 429, 503) and "ddos-guard" in server or _challenge_shown(page)


def fetch_html(page, url):
    """Исходный HTML страницы площадки (ответ сервера, не перерисованная страница - разбор тот же,
    что у сервера). Проверка браузера - ждём, пока браузер пройдёт её сам; не прошёл - Challenge."""
    resp = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    if _is_challenge(resp, page):
        deadline = time.monotonic() + CHALLENGE_WAIT_SECONDS
        while time.monotonic() < deadline:
            page.wait_for_timeout(1000)
            if not _challenge_shown(page):
                break
        else:
            raise Challenge(f"проверка браузера не прошла за {CHALLENGE_WAIT_SECONDS} с: {url}")
        resp = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        if _is_challenge(resp, page):
            raise Challenge(f"после проверки браузера площадка снова показала её: {url}")
    if resp is None or resp.status >= 400:
        raise RuntimeError(f"HTTP {resp.status if resp else '-'}: {url}")
    return resp.text()


def fetch_image(context, page, url):
    """Фото площадки -> (байты, тип). Сначала запросом с куками браузера, не вышло - открыть в браузере."""
    try:
        r = context.request.get(url, timeout=PAGE_TIMEOUT_MS)
        ctype = (r.headers.get("content-type") or "").split(";")[0]
        if r.ok and ctype.startswith("image/"):
            return r.body(), ctype
    except Exception:
        pass
    resp = page.goto(url, wait_until="load", timeout=PAGE_TIMEOUT_MS)
    if _is_challenge(resp, page):
        raise Challenge(f"фото закрыто проверкой браузера: {url}")
    ctype = (resp.headers.get("content-type") or "").split(";")[0] if resp else ""
    if resp is None or resp.status >= 400 or not ctype.startswith("image/"):
        raise RuntimeError(f"не фото (HTTP {resp.status if resp else '-'}, {ctype}): {url}")
    return resp.body(), ctype


class Server:
    """Запросы к серверу мини-аппа (ключ импорта из local_secrets.py)."""

    def __init__(self):
        import vin_cache
        self.url, self.headers = vin_cache._server()

    def post(self, path, payload):
        for attempt in range(3):
            try:
                resp = requests.post(self.url + path, headers=self.headers, json=payload, timeout=SERVER_TIMEOUT)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 2:
                    raise
                time.sleep(10)
                continue
            if resp.status_code == 409 and attempt < 2:  # сервер сам собирает лоты - подождать
                print(f"  сервер занят ({resp.json().get('detail')}), жду минуту...")
                time.sleep(60)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"сервер ответил {resp.status_code} на {path}: {resp.text[:300]}")
            return resp.json()
        raise RuntimeError(f"сервер не ответил на {path}")


def run(minutes=DEFAULT_MINUTES, photos=True, host=etp_lots.TorgGroup.host, headless=False):
    """Проход по площадке host (её сборщик из etp_lots.COLLECTORS; движок ТоргГрупп). -> без остановок ли.
    host и headless меняются только в проверках (АукционПРО - тот же движок, без защиты)."""
    from playwright.sync_api import sync_playwright

    server = Server()
    tg = next(c for c in etp_lots.COLLECTORS if c.host == host)
    started = time.monotonic()
    pages_until = started + minutes * 60 * ((1 - PHOTO_SHARE) if photos else 1)
    photos_until = started + minutes * 60
    queue = []           # прочитанные, ещё не отправленные страницы
    page_photos = []     # фото со страниц лотов, прочитанных сейчас
    counts = {"pages": 0, "errors": 0, "photos": 0, "photo_errors": 0, "left": 0, "photos_left": 0}
    stopped = ""
    plan = None

    def flush(all_=False):
        while queue and (all_ or len(queue) >= PAGES_PER_POST):
            batch, queue[:] = queue[:PAGES_PER_POST], queue[PAGES_PER_POST:]
            server.post("/api/browser/pages", {"pages": batch})

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(locale="ru-RU", viewport={"width": 1440, "height": 900})
        page = context.new_page()
        last = [0.0]

        def get(url):
            wait = last[0] + PAUSE_SECONDS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                html = fetch_html(page, url)
            finally:
                last[0] = time.monotonic()
            queue.append({"url": url, "html": html})
            counts["pages"] += 1
            if "/TradeLot/View/" in url:
                page_photos.extend(ph["full"] for ph in (etp_lots.page_photos(url, html) or []) if ph.get("full"))
            flush()
            return html

        try:
            print(f"Список лотов {host}...")
            stubs = tg.list_lots(get)
            flush(all_=True)
            print(f"  в списке {len(stubs)} машин ({counts['pages']} страниц)")
            plan = server.post("/api/browser/run", {"host": host})
            if plan.get("list_missing"):
                raise RuntimeError("сервер не нашёл страниц списка - разбор списка сломался?")
            need = plan["need"]
            kinds = {}
            for item in need:
                kinds[item["kind"]] = kinds.get(item["kind"], 0) + 1
            print(f"  сервер просит страниц: {len(need)} (новые лоты {kinds.get('new', 0)}, статусы "
                  f"{kinds.get('status', 0)}, перечитать {kinds.get('reread', 0)})")
            in_row = 0
            for i, item in enumerate(need, 1):
                if time.monotonic() > pages_until:
                    counts["left"] = len(need) - i + 1
                    break
                try:
                    if item.get("full"):
                        tg.read_lot(get, item["url"])  # страница лота и страница торгов
                    else:
                        get(item["url"])
                    in_row = 0
                except Challenge:
                    raise
                except Exception as e:
                    counts["errors"] += 1
                    in_row += 1
                    print(f"  не открылась {item['url']}: {type(e).__name__}: {str(e)[:120]}")
                    if in_row >= ERRORS_IN_ROW_STOP:
                        stopped = f"{ERRORS_IN_ROW_STOP} страниц подряд не открылись - площадка сбоит"
                        counts["left"] = len(need) - i
                        break
                if i % 25 == 0:
                    print(f"  прочитано {i} из {len(need)}")
        except Challenge as e:
            stopped = f"площадка не пустила браузер: {e}"
        except Exception as e:
            stopped = f"{type(e).__name__}: {str(e)[:200]}"

        result = None
        try:
            flush(all_=True)
            result = server.post("/api/browser/run", {"host": host})
        except Exception as e:
            stopped = stopped or f"сервер не обработал страницы: {e}"

        if photos and not stopped:
            try:
                missing = server.post("/api/browser/photos/missing", {"host": host, "urls": page_photos})["urls"]
                print(f"Фото: на сервере нет копий {len(missing)}")
                batch = []
                for i, url in enumerate(missing, 1):
                    if time.monotonic() > photos_until:
                        counts["photos_left"] = len(missing) - i + 1
                        break
                    try:
                        data, ctype = fetch_image(context, page, url)
                        batch.append({"url": url, "type": ctype, "data": base64.b64encode(data).decode("ascii")})
                    except Challenge:
                        raise
                    except Exception as e:
                        counts["photo_errors"] += 1
                        print(f"  фото не скачалось {url}: {str(e)[:100]}")
                    if len(batch) >= PHOTOS_PER_POST:
                        counts["photos"] += server.post("/api/browser/photos", {"photos": batch})["saved"]
                        batch = []
                    if i % 100 == 0:
                        print(f"  фото {i} из {len(missing)}")
                    time.sleep(PHOTO_PAUSE_SECONDS)
                if batch:
                    counts["photos"] += server.post("/api/browser/photos", {"photos": batch})["saved"]
            except Challenge as e:
                stopped = f"площадка не пустила браузер к фото: {e}"
            except Exception as e:
                stopped = f"фото: {type(e).__name__}: {str(e)[:200]}"
        browser.close()

    _summary(plan, result, counts, stopped, started)
    return not stopped


def _summary(plan, result, counts, stopped, started):
    """Итог: сервер проходит по страницам дважды (после списка и после страниц лотов) - складываем оба."""
    print()
    print(f"Площадка через браузер: {(time.monotonic() - started) / 60:.0f} мин, страниц {counts['pages']}, "
          f"не открылись {counts['errors']}")
    if result:
        runs = [r for r in (plan, result) if r]
        st = dict(result["stats"])
        for k in ("new", "reread", "bad", "old"):
            st[k] = sum(r["stats"].get(k, 0) for r in runs)
        etps = [next(iter(r["status"].get("etp", {}).values()), {"ok": 0, "unknown": 0}) for r in runs]
        print(f"  лоты площадки: в списке {st['listed']}, новых {st['new']}, перечитано {st['reread']}, "
              f"уже в ленте от агрегатора {st['in_feed']}, не разобрались {st['bad']}"
              + (f", закончились давно {st['old']}" if st.get("old") else ""))
        print(f"  статусы лотов ленты: проверено {sum(e['ok'] for e in etps)} из {result['status']['lots']}, "
              f"торги закончились {sum(r['status']['closed'] for r in runs)}, подводятся итоги "
              f"{sum(r['status']['pending'] for r in runs)}, не распознано {sum(e['unknown'] for e in etps)}")
        if result["need"]:
            print(f"  не успел страниц: {len(result['need'])} - в следующий запуск")
        if st["new"]:
            print("  новые лоты попадут в ленту утренним прогоном")
    print(f"  фото загружено {counts['photos']}" + (f", не скачались {counts['photo_errors']}" if counts["photo_errors"]
                                                   else "")
          + (f", не успел {counts['photos_left']}" if counts["photos_left"] else ""))
    if stopped:
        print(f"ОСТАНОВЛЕНО: {stopped}")


def probe():
    from playwright.sync_api import sync_playwright

    tg = etp_lots.TorgGroup()
    ok = True
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(locale="ru-RU", viewport={"width": 1440, "height": 900})
        page = context.new_page()
        try:
            url = tg.list_url(77, 34, 1)
            t = time.monotonic()
            html = fetch_html(page, url)
            stubs = tg.parse_list(html)
            print(f"Список лотов: {len(stubs)} строк на первой странице ({time.monotonic() - t:.1f} с)")
            if not stubs:
                print("  Страница открылась, но лотов на ней нет - пришлите мне файл torggroup_probe.html")
                open("torggroup_probe.html", "w", encoding="utf-8").write(html)
                return False
            for s in stubs[:3]:
                print(f"  {s['lot_number']}: {s['title'][:70]} | {s['list_status']}")
            time.sleep(PAUSE_SECONDS)
            t = time.monotonic()

            def get(u):
                time.sleep(PAUSE_SECONDS)
                return fetch_html(page, u)

            lot = tg.read_lot(get, stubs[0]["url"])
            print(f"Страница лота и торгов ({time.monotonic() - t:.1f} с): {lot.get('parse_error') or 'разобралась'}")
            for k in ("title", "status", "price_start", "price_current", "applications_end", "vin",
                      "efrsb_number", "organizer_name", "debtor_name"):
                print(f"  {k}: {str(lot.get(k))[:80]}")
            print(f"  фото: {len(lot.get('photos') or [])}, график: {len(lot.get('periods') or [])} периодов")
            ok = not lot.get("parse_error") and bool(lot.get("title"))
            if lot.get("photos"):
                time.sleep(PAUSE_SECONDS)
                data, ctype = fetch_image(context, page, lot["photos"][0]["full"])
                print(f"Фото: {len(data) // 1024} КБ, {ctype}")
        except Challenge as e:
            print(f"НЕ ПУСКАЕТ: {e}")
            return False
        finally:
            browser.close()
    print("Итог: браузер пускают, разбор работает." if ok else "Итог: страницы открылись, но разбор не сработал.")
    return ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ТоргГрупп через браузер на ПК")
    ap.add_argument("--probe", action="store_true", help="только проверить, пускает ли площадка браузер")
    ap.add_argument("--minutes", type=float, default=DEFAULT_MINUTES, help="не дольше стольких минут")
    ap.add_argument("--no-photos", action="store_true", help="без фото")
    args = ap.parse_args()
    if args.probe:
        sys.exit(0 if probe() else 1)
    sys.exit(0 if run(args.minutes, photos=not args.no_photos) else 1)
