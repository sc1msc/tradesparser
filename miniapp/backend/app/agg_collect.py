# -*- coding: utf-8 -*-
r"""
Сервер сам собирает новые лоты агрегатора (с 05.11.2026, шаг 2 переезда сбора данных в базу
сервера, TODO.md «Сбор данных - прямо в базу сервера»). Пока - в тени: пишет только в таблицу
source_lots (source_lots.py), лента и ПК работают, как раньше. Сверка с листом lots на ПК -
python source_sync.py --check; переключать ленту на эти данные - после двух дней расхождения < 1%.

Что делает (то же, что main.py на ПК, теми же функциями: parse_search, parse_lot, collect_rules,
etp_lots.Dedup - чтобы два сборщика находили одно и то же). Проход:
  1) лоты, собранные сервером с площадок (таблица etp_lots, etp_collect.py), -> в source_lots то, чего там
     нет (как main.pull_etp_lots): лот с закрытыми торгами или прошедшим сроком не заносится, повтор уже
     известного лота (тот же адрес на ЭТП, тот же VIN у открытого лота, то же название и цена) - строкой-
     повтором (dup_of); у известных - свежие подробности;
  2) поиск агрегатора «Легковой транспорт, Москва и область» (collect_rules.SEARCH_PARAMS, до MAX_PAGES
     страниц), затем машины без подкатегории (поиск «VIN» без категории, collect_rules.uncategorized_car);
     новый лот - карточка: строка листа (collect_rules.new_lot_row) и подробности для мини-аппа
     (parse_lot.lot_details) из ОДНОЙ страницы - на ПК выгрузка скачивает карточку второй раз. Лот, который
     уже пришёл с площадки, - строкой-повтором (как etp_duplicates.json на ПК). Лот, у которого приём заявок
     уже закончился, не заносится и запоминается в состоянии (expired), чтобы не читать его карточку каждый
     проход (агрегатор неделями держит такие лоты в выдаче).
Сбои: карточки не читаются подряд (collect_rules.CardFailures) - проход останавливается; агрегатор отказал
(403/429 три раза подряд) - status_refresh ставит его на паузу BLOCK_HOURS для всех запросов сервера, и проход
тоже останавливается. Сообщения администратору (как у status_refresh) - не чаще раза в ALERT_REPEAT_HOURS.

Без переноса листа (source_sync.py --to-server на ПК) проход не идёт: иначе сервер прочитал бы карточки всех
~2000 лотов поиска как новых. Состояние (первый проход, итоги, expired, сообщения) - STATE_FILE рядом с базой.

Расписание - RUN_HOURS по Москве: после утренней проверки статусов (05:00, около 40 минут, тоже читает
агрегатор) и до прогона на ПК в 07:00; днём - между проходами status_refresh. Включить поток:
HONESTLOT_AGG_COLLECT=1 в .env (по умолчанию выключен). Один проход вручную, на сервере:
  docker compose exec api python -m app.agg_collect [--pages N] [--extra-pages N]
"""
import collections
import datetime
import json
import os
import threading
import time
import urllib.error

import bidding_schedule
import collect_rules
import etp_lots
import parse_lot
import parse_search

from . import db, etp_collect, source_lots, status_refresh

MSK = status_refresh.MSK
RUN_HOURS = (6, 13, 19)
FETCH_RETRY_PAUSES = (5, 15)  # сетевой сбой или 5xx - повтор; 403/429 не повторяем (пауза хоста, status_refresh)
EXPIRED_KEEP_DAYS = 60
ALERT_REPEAT_HOURS = 24

_lock = threading.Lock()  # проход из потока и вручную не идут одновременно


def enabled():
    return os.environ.get("HONESTLOT_AGG_COLLECT", "0") == "1"


def state_file():
    return os.path.join(os.path.dirname(os.path.abspath(db.db_path())), "agg_collect_state.json")


def load_state():
    try:
        with open(state_file(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = state_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, state_file())


def _naive(now):
    """Москва без пояса - как пишет ПК (scraped_at) и как сравнивает collect_rules.final_deadline_passed."""
    return now.astimezone(MSK).replace(tzinfo=None)


def _stamp():
    return _naive(datetime.datetime.now(MSK)).isoformat(timespec="seconds")


def fetch_page(url, get=status_refresh.fetch, sleep=time.sleep):
    """Страница агрегатора: сетевой сбой или 5xx - до двух повторов (как main.fetch на ПК). 403/429 - сразу
    ошибка: три отказа подряд ставят агрегатор на паузу (status_refresh.note_response), повторы её только
    приближают. HostPaused - агрегатор на паузе, запроса нет."""
    for attempt in range(len(FETCH_RETRY_PAUSES) + 1):
        try:
            return get(url)
        except status_refresh.HostPaused:
            raise
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == len(FETCH_RETRY_PAUSES):
                raise
        except (urllib.error.URLError, OSError):  # таймаут, обрыв
            if attempt == len(FETCH_RETRY_PAUSES):
                raise
        sleep(FETCH_RETRY_PAUSES[attempt])


def merge_etp(now, stamp):
    """Шаг 1 прохода: лоты с площадок (etp_lots) -> source_lots. -> Counter итогов."""
    st = collections.Counter()
    known = source_lots.ids()
    dedup = etp_lots.Dedup(source_lots.records(), _naive(now))
    for it in etp_collect.export(now):
        lot_id = str(it.get("lot_id") or "")
        if not lot_id:
            continue
        details = etp_lots.cache_entry(it, it.get("read_at"))
        if lot_id in known:
            st["details" if source_lots.set_details(lot_id, details, stamp) else "known"] += 1
            continue
        if bidding_schedule.is_closed_status(it.get("status")) or collect_rules.final_deadline_passed(
                it.get("applications_end"), it.get("bidding_periods"), _naive(now)):
            st["expired"] += 1
            continue
        row = {k: it.get(k) for k in etp_lots.SHEET_FIELDS}
        row["scraped_at"] = stamp
        row["status_checked_at"] = row["etp_checked_at"] = it.get("read_at")
        same, _why = dedup.find(it)
        source_lots.insert(lot_id, "etp", "server", row, stamp, details=details, dup_of=same)
        known.add(lot_id)
        if same:
            st["dup"] += 1
        else:
            dedup.add(row)
            st["new"] += 1
    return st


class _Pass:
    """Состояние одного прохода по поиску агрегатора."""

    def __init__(self, now, state, get, sleep, alert):
        self.now = now
        self.get, self.sleep = get, sleep
        self.known = source_lots.ids()
        self.expired = state.setdefault("expired", {})
        self.from_etp = etp_lots.Dedup(source_lots.records("etp"), _naive(now))
        self.cards = collect_rules.CardFailures("Сбор агрегатора на сервере, новые лоты", alert)
        self.st = collections.Counter()
        self.new_ids = []
        self.paused = False

    def add(self, stub):
        """Лот из выдачи поиска -> "added" / "dup" / "skip" / "stop" (карточки не читаются или агрегатор на паузе)."""
        lot_id = stub["lot_id"]
        if lot_id in self.known or lot_id in self.expired:
            return "skip"
        self.sleep(collect_rules.DELAY_BETWEEN_LOT_REQUESTS)
        try:
            html = fetch_page(stub["url"], self.get, self.sleep)
        except status_refresh.HostPaused:
            self.paused = True
            return "stop"
        except Exception as e:  # сеть, 4xx/5xx
            self.st["card_fail"] += 1
            return "stop" if self.cards.fail(f"{type(e).__name__}: {e}") else "skip"
        lot_data = parse_lot.parse_lot_html(html, url=stub["url"])
        if lot_data.get("parse_error"):
            # страница-призрак или сбой сайта: не заносим, если лот настоящий - занесётся в следующий раз
            self.st["card_fail"] += 1
            return "stop" if self.cards.fail(lot_data["parse_error"]) else "skip"
        self.cards.ok()
        stamp = _stamp()
        if collect_rules.final_deadline_passed(lot_data.get("applications_end"), lot_data.get("bidding_periods"),
                                               _naive(self.now)):
            self.expired[lot_id] = stamp[:10]
            self.st["expired"] += 1
            return "skip"
        try:
            details = parse_lot.lot_details(html)
        except Exception:  # noqa: BLE001 - строка лота есть, подробности дочитаются потом
            details = None
        row = collect_rules.new_lot_row(lot_data, stub, _naive(datetime.datetime.now(MSK)))
        same, _why = self.from_etp.find(lot_data)
        source_lots.insert(lot_id, "aggregator", "server", row, stamp, details=details, dup_of=same)
        self.known.add(lot_id)
        if same:
            self.st["dup"] += 1
            return "dup"
        self.new_ids.append(lot_id)
        self.st["new"] += 1
        return "added"

    def search(self, params, max_pages, keep=None):
        """Страницы поиска. keep(stub) - какие лоты выдачи брать (None - все). -> (страниц, ошибка или None,
        лотов на первой странице)."""
        first = None
        for page in range(1, max_pages + 1):
            url = parse_search.build_search_url(page=page, params=params)
            try:
                html = fetch_page(url, self.get, self.sleep)
            except status_refresh.HostPaused as e:
                self.paused = True
                return page - 1, f"{type(e).__name__}: {e}", first
            except Exception as e:
                return page - 1, f"страница {page}: {type(e).__name__}: {str(e)[:150]}", first
            result = parse_search.parse_search_html(html)
            if page == 1:
                first = len(result["lots"])
                if not first:
                    return 1, "первая страница поиска пустая", first
            for stub in result["lots"]:
                if keep and not keep(stub):
                    continue
                if self.add(stub) == "stop":
                    return page, None, first
            if not result["has_next"]:
                return page, None, first
            self.sleep(collect_rules.DELAY_BETWEEN_SEARCH_PAGES)
        return max_pages, None, first


def run_pass(now=None, get=status_refresh.fetch, sleep=time.sleep, send=None, max_pages=None, extra_pages=None,
             from_scratch=False):
    """Один проход. -> сводка (dict) или None (не перенесён лист / идёт другой проход). get/sleep/send
    подменяются в проверках; max_pages/extra_pages - меньше страниц поиска (проверка вручную)."""
    if not from_scratch and not source_lots.counts().get("sheet"):
        print("[сбор агрегатора] в source_lots нет строк с ПК - сначала перенос листа lots: python source_sync.py "
              "--to-server (без него сервер прочитал бы карточки всех лотов поиска как новых)", flush=True)
        return None
    if not _lock.acquire(blocking=False):
        print("[сбор агрегатора] проход уже идёт", flush=True)
        return None
    try:
        return _run(now or datetime.datetime.now(MSK), get, sleep, send, max_pages, extra_pages)
    finally:
        _lock.release()


def _run(now, get, sleep, send, max_pages, extra_pages):
    started = time.monotonic()
    state = load_state()
    state.setdefault("first_pass_at", now.isoformat(timespec="seconds"))
    cutoff = (now - datetime.timedelta(days=EXPIRED_KEEP_DAYS)).date().isoformat()
    state["expired"] = {k: v for k, v in state.get("expired", {}).items() if v >= cutoff}

    def alert(text, key="cards"):
        status_refresh._alert(state, f"agg_collect:{key}", f"HonestLot, сбор агрегатора на сервере: {text}", now,
                              repeat_hours=ALERT_REPEAT_HOURS, send=send)

    etp = merge_etp(now, _stamp())
    p = _Pass(now, state, get, sleep, alert)
    pages, error, first = p.search(collect_rules.SEARCH_PARAMS, max_pages or collect_rules.MAX_PAGES)
    extra = (0, None, None)
    if error:
        alert(f"поиск «Легковой транспорт» не дочитан ({error}); новые лоты - в следующий проход.", "search")
    elif not p.cards.stopped and not p.paused and collect_rules.EXTRA_SEARCH_MAX_PAGES:
        extra = p.search(collect_rules.EXTRA_SEARCH_PARAMS, extra_pages or collect_rules.EXTRA_SEARCH_MAX_PAGES,
                         keep=collect_rules.uncategorized_car)
        if extra[1]:
            alert(f"поиск машин без категории не дочитан ({extra[1]}); новые лоты - в следующий проход.", "search")
    p.cards.report()
    if p.paused:
        alert("агрегатор не пускает сервер (403/429), запросы к нему на паузе "
              f"{status_refresh.BLOCK_HOURS} ч - заодно стоит и проверка статусов на агрегаторе. Новые лоты пока "
              "только с ПК.", "paused")
    stats = {"at": now.isoformat(timespec="seconds"), "minutes": round((time.monotonic() - started) / 60, 1),
             "etp": dict(etp), "pages": pages, "extra_pages": extra[0], "first_page_lots": first,
             "error": error or extra[1], "paused": p.paused, **dict(p.st), "new_ids": p.new_ids[:200]}
    state["last_pass"] = stats
    save_state(state)
    print(f"[сбор агрегатора] проход {now:%d.%m %H:%M}: с площадок новых {etp['new']}, повторов {etp['dup']}; "
          f"агрегатор - страниц {pages}+{extra[0]}, новых {p.st['new']}, повторов лотов с площадок {p.st['dup']}, "
          f"с прошедшим сроком {p.st['expired']}, сбоев карточек {p.st['card_fail']}"
          + (f", ошибка: {stats['error']}" if stats["error"] else "") + f" ({stats['minutes']} мин)", flush=True)
    return stats


def _next_run(now):
    for add_days in (0, 1):
        day = (now + datetime.timedelta(days=add_days)).date()
        for hour in RUN_HOURS:
            at = datetime.datetime(day.year, day.month, day.day, hour, 0, tzinfo=MSK)
            if at > now:
                return at
    return now + datetime.timedelta(hours=6)


def _loop():
    while True:
        now = datetime.datetime.now(MSK)
        time.sleep(max(1.0, (_next_run(now) - now).total_seconds()))
        try:
            run_pass()
        except Exception as e:  # поток не должен умирать из-за одного прохода
            print(f"[сбор агрегатора] проход упал: {type(e).__name__}: {e}", flush=True)


def start():
    if enabled():
        threading.Thread(target=_loop, name="agg-collect", daemon=True).start()


if __name__ == "__main__":
    import sys

    def _arg(name):
        return int(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else None

    print(run_pass(max_pages=_arg("--pages"), extra_pages=_arg("--extra-pages"), from_scratch="--from-scratch" in sys.argv))
