# -*- coding: utf-8 -*-
r"""
За сколько машины реально уходят с торгов (с 09.11.2026, задача владельца: «на сколько цена реализации ниже
(выше) рыночной оценки и цены, по которой изначально выставлен лот»).

Откуда. Агрегатор цену продажи не знает (у завершённого лота current_price = стартовой). Итог торгов публикуется
на ЕФРСБ (fedresurs.ru) - один формат на все площадки (проверено 03-09.11.2026 с ВМ):
  1) GET /backend/biddings?searchString=<VIN>   - все торги, в лоте которых есть этот VIN (первый аукцион,
     повторный, публичное предложение); у торгов - guid, вид, номер, площадка, статус, lotHighlights с номером
     лота. Поиск по VIN работает для всех площадок, номер торгов на площадке знать не нужно;
  2) GET /backend/biddings/<guid>                - guid объявления о торгах, период приёма заявок, дело о банкротстве;
  3) GET /backend/bankruptcy-messages/<guid объявления> - lotTable (startPrice лота) и linkedMessages: среди них
     «Сообщение о результатах торгов» (TradeResult);
  4) GET /backend/bankruptcy-messages/<guid TradeResult> - lotTable: lotStatus (TradeSuccessed / TradeFailed /
     ...единственному участнику), winner.auctionParticipant.priceOffer - цена победителя, participantType.
Результат публикуют через 1-5 дней после протокола: торги без него - outcome = pending, перепроверка через
RECHECK_DAYS, но не дольше GIVE_UP_DAYS после конца торгов.

Бережно. Федресурс на частые запросы отвечает 451 (защита, не запрет: через минуту тот же запрос проходит).
Ходим не чаще раза в status_refresh.HOST_MIN_INTERVAL["fedresurs.ru"] секунд, на 451 - пауза THROTTLE_PAUSE и
один повтор, второй 451 подряд - проход останавливается до следующего. Поток в api, ночью (RUN_HOURS - когда
нет сборов с площадок и проверки статусов), не больше MAX_VINS_PER_PASS машин за проход. Первые ночи догоняют
все закрытые лоты базы, дальше - по нескольку десятков в сутки.

Что храним (таблица sales, строка = один лот одних торгов на ЕФРСБ): VIN, вид торгов, площадка, дело о
банкротстве (guid - чтобы найти «первые торги машины в этом деле»), даты приёма заявок, начальная цена лота,
итог (sold / sold_single - единственному участнику / failed / cancelled / pending), цена продажи, тип покупателя
(company / person / ip) - без имён и ИНН (152-ФЗ), снимок нашей рыночной оценки на момент записи итога (est_low,
est_high из справочника cars, иначе из лотов). Сырые ответы не храним - в них ПДн должника.

Сводка (report): по проданным - цена продажи к середине рыночной оценки и к начальной цене (тех торгов, где
продана, и самых первых торгов машины в этом деле - «ушла за 28% от первой цены»), медиана и разброс, по видам
торгов; кто покупает. python -m app.sales report, GET /api/stats/sales (ключ импорта), строка в еженедельной
сводке с ПК. Выключить сбор: HONESTLOT_SALES=0 (run_local.py так и делает).
Вручную на сервере:
  docker compose exec api python -m app.sales                 - один проход
  docker compose exec api python -m app.sales --limit 5       - проход по 5 машинам
  docker compose exec api python -m app.sales <VIN>           - одна машина, с печатью найденного
  docker compose exec api python -m app.sales report          - сводка
"""
import datetime
import json
import os
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import db, lots, status_refresh

MSK = status_refresh.MSK
HOST = "fedresurs.ru"
BASE = "https://fedresurs.ru"
RUN_HOURS = (0, 2)          # по Москве: ночью - не в сбор с площадок (4, 14, 20) и не в проверку статусов (5, 11...)
MAX_VINS_PER_PASS = 150     # машин за проход: ~5 запросов по 6 с - до 75 минут
RECHECK_DAYS = 3            # торги без итога на ЕФРСБ - спросить снова через столько дней
GIVE_UP_DAYS = 45           # ...но не дольше стольких дней после конца торгов
THROTTLE_PAUSE = 90         # 451 от Федресурса - пауза перед повтором, с
ALERT_REPEAT_HOURS = 24
FINAL = ("sold", "sold_single", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sales (
    bidding_guid  TEXT NOT NULL,    -- торги на ЕФРСБ
    lot_number    TEXT NOT NULL,    -- номер лота в торгах
    vin           TEXT NOT NULL,
    trade_type    TEXT,             -- auction / public_offer / код ЕФРСБ
    trade_number  TEXT,             -- номер торгов на площадке
    platform      TEXT,
    case_guid     TEXT,             -- дело о банкротстве: «первые торги машины в этом деле»
    app_start     TEXT,             -- приём заявок: начало / конец (Москва)
    app_end       TEXT,
    start_price   REAL,             -- начальная цена лота в этих торгах
    outcome       TEXT NOT NULL,    -- sold / sold_single / failed / cancelled / pending
    final_price   REAL,             -- цена продажи (предложение победителя)
    winner_type   TEXT,             -- company / person / ip - без имён и ИНН
    lot_status    TEXT,             -- как на ЕФРСБ (TradeSuccessed...)
    announce_guid TEXT,
    result_guid   TEXT,
    result_at     TEXT,             -- когда опубликован результат
    est_low       REAL,             -- рыночная оценка на момент записи итога
    est_high      REAL,
    est_at        TEXT,
    checked_at    TEXT NOT NULL,
    PRIMARY KEY (bidding_guid, lot_number)
);
CREATE INDEX IF NOT EXISTS sales_vin ON sales(vin);
CREATE TABLE IF NOT EXISTS sale_checks (
    vin         TEXT PRIMARY KEY,
    checked_at  TEXT NOT NULL,
    biddings    INTEGER,            -- сколько торгов нашлось
    open_left   INTEGER             -- сколько из них ещё без итога (pending) - 0: машина разобрана
);
"""

_lock = threading.Lock()
_schema_ready = False


class Throttled(Exception):
    """Федресурс ответил 451 и после паузы - проход останавливается."""


def enabled():
    return os.environ.get("HONESTLOT_SALES", "1") != "0"


def conn():
    global _schema_ready
    c = db.conn()
    if not _schema_ready:
        with db._lock:
            c.executescript(SCHEMA)
            c.commit()
        _schema_ready = True
    return c


def _stamp(now):
    return now.astimezone(MSK).replace(tzinfo=None).isoformat(timespec="seconds")


def _dt(value):
    try:
        dt = datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=MSK)


# ---------- запросы к Федресурсу ----------

def _get_json(path, referer, sleep=time.sleep):
    """JSON с Федресурса: пауза между запросами, на 451 - THROTTLE_PAUSE и повтор, второй 451 - Throttled."""
    url = BASE + path
    h = status_refresh.check_paused(url)
    for attempt in (1, 2):
        status_refresh._wait_interval(h)
        req = urllib.request.Request(url, headers={"User-Agent": status_refresh.USER_AGENT, "Accept": "application/json",
                                                   "Accept-Language": "ru-RU,ru;q=0.9", "Referer": referer})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 451:
                if attempt == 2:
                    raise Throttled(f"Федресурс отвечает 451 на {path[:60]}")
                sleep(THROTTLE_PAUSE)
                continue
            status_refresh.note_response(h, e.code)
            raise
        status_refresh.note_response(h, 200)
        return json.loads(data)


def search(vin, get=_get_json):
    """Торги на ЕФРСБ, в лотах которых есть VIN: [(guid, номер лота, вид, номер торгов, площадка, статус)]."""
    d = get(f"/backend/biddings?limit=15&offset=0&searchString={urllib.parse.quote(vin)}", f"{BASE}/")
    out = []
    for b in d.get("pageData") or []:
        lots_hit = [h.get("lotNumber") for h in b.get("lotHighlights") or []
                    if vin.upper() in " ".join(h.get("highlights") or []).upper().replace("<RES>", "").replace("</RES>", "")]
        if not lots_hit:
            continue  # VIN нашёлся не в описании лота (в тексте объявления о другом) - не наш лот
        out.append({"guid": b["guid"], "lot_number": str(lots_hit[0] or "1"), "type": b.get("type") or "",
                    "number": b.get("number") or "", "platform": (b.get("tradePlace") or {}).get("name") or "",
                    "status": (b.get("status") or {}).get("code") or ""})
    return out


def _lot_row(table, vin, lot_number):
    """Лот из lotTable по VIN в описании, иначе по номеру."""
    vin = vin.upper()
    for row in table or []:
        if vin in str(row.get("description") or "").upper():
            return row
    for row in table or []:
        if str(row.get("order")) == str(lot_number):
            return row
    return None


TRADE_TYPES = {"PublicOffer": "public_offer", "OpenedAuction": "auction", "OpenAuction": "auction",
               "ClosedAuction": "auction", "OpenedConcours": "contest", "ClosedConcours": "contest"}


def _outcome(lot_status, winner):
    s = str(lot_status or "")
    if s == "TradeSuccessed":
        return "sold"
    if "Only" in s or "Single" in s or "SoldTo" in s:
        return "sold_single"
    if "Fail" in s:
        return "failed" if not winner else "sold_single"
    if "Cancel" in s or "Annul" in s:
        return "cancelled"
    return "sold" if winner else "pending"


def _winner(row):
    """Покупатель из строки lotTable результата: (цена, тип) - без имени и ИНН."""
    for key in ("winner", "buyer"):
        w = row.get(key) or {}
        p = w.get("auctionParticipant") or w
        price = p.get("priceOffer") or p.get("price")
        if price:
            t = str(p.get("participantType") or "").lower()
            name = str(p.get("name") or "").upper()
            kind = "company" if t == "company" else "ip" if name.startswith(("ИП ", "ИНДИВИДУАЛЬН")) else "person"
            return float(price), kind
    return None, None


def check_vin(vin, now, get=_get_json):
    """Все торги VIN на ЕФРСБ -> строки sales. -> (найдено торгов, без итога)."""
    found = search(vin, get)
    c = conn()
    pending = 0
    for b in found:
        old = c.execute("SELECT outcome FROM sales WHERE bidding_guid = ? AND lot_number = ?",
                        (b["guid"], b["lot_number"])).fetchone()
        if old and old["outcome"] in FINAL:
            continue
        det = get(f"/backend/biddings/{b['guid']}", f"{BASE}/biddings/{b['guid']}")
        ann_guid = (det.get("message") or {}).get("guid")
        period = det.get("applicationPeriod") or {}
        row = {"bidding_guid": b["guid"], "lot_number": b["lot_number"], "vin": vin,
               "trade_type": TRADE_TYPES.get((det.get("type") or {}).get("code"), (det.get("type") or {}).get("code")),
               "trade_number": b["number"], "platform": b["platform"],
               "case_guid": (det.get("legalCase") or {}).get("guid"),
               "app_start": period.get("startDate"), "app_end": period.get("endDate"), "outcome": "pending",
               "announce_guid": ann_guid, "checked_at": _stamp(now)}
        if ann_guid:
            ann = get(f"/backend/bankruptcy-messages/{ann_guid}", f"{BASE}/bankruptmessages/{ann_guid}")
            lot = _lot_row((((ann.get("content") or {}).get("messageInfo") or {}).get("messageContent") or {})
                           .get("lotTable"), vin, b["lot_number"]) or {}
            row["start_price"] = lot.get("startPrice")
            linked = [m for m in ann.get("linkedMessages") or [] if not m.get("isAnnulled")]
            results = sorted((m for m in linked if m.get("type") == "TradeResult"), key=lambda m: m.get("datePublish") or "")
            if any("отмен" in str(m.get("typeName") or "").lower() for m in linked):
                row["outcome"] = "cancelled"
            if results:
                res_guid = results[-1]["guid"]
                res = get(f"/backend/bankruptcy-messages/{res_guid}", f"{BASE}/bankruptmessages/{res_guid}")
                rlot = _lot_row((((res.get("content") or {}).get("messageInfo") or {}).get("messageContent") or {})
                                .get("lotTable"), vin, b["lot_number"]) or {}
                price, kind = _winner(rlot)
                row.update(result_guid=res_guid, result_at=results[-1].get("datePublish"),
                           lot_status=rlot.get("lotStatus"), outcome=_outcome(rlot.get("lotStatus"), price),
                           final_price=price, winner_type=kind)
        if row["outcome"] in ("sold", "sold_single"):
            row.update(_estimate(vin, now))
        if row["outcome"] == "pending":
            pending += 1
        _save(row)
    with db._lock:
        with c:
            c.execute("INSERT INTO sale_checks (vin, checked_at, biddings, open_left) VALUES (?, ?, ?, ?) "
                      "ON CONFLICT(vin) DO UPDATE SET checked_at = excluded.checked_at, biddings = excluded.biddings, "
                      "open_left = excluded.open_left", (vin, _stamp(now), len(found), pending))
    return len(found), pending


def _estimate(vin, now):
    """Снимок нашей рыночной оценки машины: справочник cars (оценка живёт там и после ухода лота), иначе лоты."""
    c = conn()
    try:
        r = c.execute("SELECT data FROM cars WHERE vin = ?", (vin,)).fetchone()
        data = json.loads(r[0]) if r else {}
    except Exception:  # noqa: BLE001 - таблицы нет
        data = {}
    low, high = data.get("autoru_price_low"), data.get("autoru_price_high")
    if not (low and high):
        r = c.execute("SELECT autoru_price_low, autoru_price_high FROM lots WHERE vin = ? AND autoru_price_low IS NOT NULL "
                      "ORDER BY updated_at DESC LIMIT 1", (vin,)).fetchone()
        low, high = (r[0], r[1]) if r else (None, None)
    try:
        low, high = float(low), float(high)
    except (TypeError, ValueError):
        return {}
    return {"est_low": low, "est_high": high, "est_at": _stamp(now)}


def _save(row):
    cols = list(row)
    with db._lock:
        c = conn()
        with c:
            c.execute(f"INSERT INTO sales ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
                      f"ON CONFLICT(bidding_guid, lot_number) DO UPDATE SET "
                      + ", ".join(f"{k} = excluded.{k}" for k in cols if k not in ("bidding_guid", "lot_number")),
                      [row[k] for k in cols])


# ---------- кого проверять ----------

def candidates(now):
    """VIN машин, у которых торги закончились (закрыты на площадке или прошёл окончательный срок больше суток
    назад), ещё не разобранные: сначала не проверенные ни разу, потом с итогом «нет» не чаще RECHECK_DAYS."""
    checks = {r["vin"]: r for r in conn().execute("SELECT * FROM sale_checks")}
    ends = {}
    for lot in lots.load():
        vin = lot.get("car")
        if not vin:
            continue
        end = lot.get("_final_deadline")
        finished = lot.get("_closed_status") or (end is not None and end < now - datetime.timedelta(days=1))
        if finished:
            ends[vin] = max(ends.get(vin) or end or now, end or now)
        elif vin in ends:
            pass
    fresh, again = [], []
    for vin, end in ends.items():
        chk = checks.get(vin)
        if chk is None:
            fresh.append((end, vin))
            continue
        if chk["open_left"] == 0 and chk["biddings"]:
            continue  # все торги машины с итогом
        if end is not None and now - end > datetime.timedelta(days=GIVE_UP_DAYS):
            continue
        last = _dt(chk["checked_at"])
        if last is None or now - last >= datetime.timedelta(days=RECHECK_DAYS):
            again.append((end, vin))
    # свежие закрытия - первыми: по ним результат вот-вот появится, а старые - догоняются ночами
    return [v for _, v in sorted(fresh, reverse=True)] + [v for _, v in sorted(again, reverse=True)]


# ---------- проход и поток ----------

def run_pass(now=None, get=_get_json, limit=MAX_VINS_PER_PASS, send=None):
    now = now or datetime.datetime.now(MSK)
    if not _lock.acquire(blocking=False):
        return None
    try:
        todo = candidates(now)
        st = {"left": len(todo), "checked": 0, "biddings": 0, "pending": 0, "error": 0, "stopped": "", "last_error": ""}
        for vin in todo[:limit] if limit else todo:
            try:
                found, pending = check_vin(vin, now, get)
            except (Throttled, status_refresh.HostPaused) as e:
                st["stopped"] = str(e)
                break
            except Exception as e:  # noqa: BLE001 - одна машина не должна стопорить остальные
                st["error"] += 1
                st["last_error"] = f"{vin}: {type(e).__name__}: {str(e)[:120]}"
                continue
            st["checked"] += 1
            st["biddings"] += found
            st["pending"] += pending
        st["left"] -= st["checked"]
        state = {}
        if st["error"] >= 5 and st["error"] * 2 >= st["checked"] + st["error"]:
            status_refresh._alert(state, "sales_parse", f"HonestLot, итоги торгов с ЕФРСБ: не разобрались {st['error']} "
                                  f"машин ({st['last_error']}). Поменялся ответ Федресурса - правка sales.py.", now,
                                  repeat_hours=ALERT_REPEAT_HOURS, send=send)
        print(f"[цены продаж] проверено машин {st['checked']}, торгов на ЕФРСБ {st['biddings']}, без итога "
              f"{st['pending']}, сбоев {st['error']}, осталось {st['left']}"
              + (f"; остановлен: {st['stopped']}" if st["stopped"] else ""), flush=True)
        return st
    finally:
        _lock.release()


def _next_run(now):
    for add_days in (0, 1):
        day = (now + datetime.timedelta(days=add_days)).date()
        for hour in RUN_HOURS:
            at = datetime.datetime(day.year, day.month, day.day, hour, 15, tzinfo=MSK)
            if at > now:
                return at
    return now + datetime.timedelta(hours=6)


def _loop():
    while True:
        now = datetime.datetime.now(MSK)
        time.sleep(max(1.0, (_next_run(now) - now).total_seconds()))
        try:
            run_pass()
        except Exception as e:  # noqa: BLE001
            print(f"[цены продаж] проход упал: {type(e).__name__}: {e}", flush=True)


def start():
    if enabled():
        conn()
        threading.Thread(target=_loop, name="sales", daemon=True).start()


# ---------- сводка ----------

def _q(values, k):
    """Квантиль k (0..1) без numpy."""
    v = sorted(values)
    if not v:
        return None
    i = (len(v) - 1) * k
    lo, hi = int(i), min(int(i) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (i - lo)


def _pct(ratio):
    return None if ratio is None else round((ratio - 1) * 100, 1)


def _dist(ratios):
    """Отношения цен -> {n, median, q25, q75} в процентах к базе (−30 = на 30% ниже)."""
    if not ratios:
        return {"n": 0}
    return {"n": len(ratios), "median": _pct(statistics.median(ratios)), "q25": _pct(_q(ratios, 0.25)),
            "q75": _pct(_q(ratios, 0.75))}


def report():
    """Сводка по проданным машинам: цена продажи к рыночной оценке и к начальной цене (тех торгов и самых
    первых торгов машины в этом деле), по видам торгов; кто покупает; сколько торгов не состоялось."""
    rows = [dict(r) for r in conn().execute("SELECT * FROM sales")]
    first = {}  # (vin, дело) -> начальная цена самых первых торгов машины в этом деле
    for r in sorted(rows, key=lambda r: r["app_start"] or ""):
        key = (r["vin"], r["case_guid"])
        if r["start_price"] and key not in first:
            first[key] = r["start_price"]
    sold = [r for r in rows if r["outcome"] in ("sold", "sold_single") and r["final_price"]]
    out = {"lots": len(rows), "vins": len({r["vin"] for r in rows}),
           "outcomes": {k: sum(1 for r in rows if r["outcome"] == k) for k in FINAL + ("pending",)},
           "sold": len(sold), "by_type": {}, "winners": {}}

    def block(items):
        to_market = [r["final_price"] / ((r["est_low"] + r["est_high"]) / 2) for r in items if r["est_low"] and r["est_high"]]
        to_start = [r["final_price"] / r["start_price"] for r in items if r["start_price"]]
        to_first = [r["final_price"] / first[(r["vin"], r["case_guid"])] for r in items
                    if first.get((r["vin"], r["case_guid"]))]
        return {"to_market": _dist(to_market), "to_start": _dist(to_start), "to_first_start": _dist(to_first),
                "below_market_share": round(100 * sum(x < 1 for x in to_market) / len(to_market)) if to_market else None}

    out.update(block(sold))
    for t in sorted({r["trade_type"] or "?" for r in sold}):
        out["by_type"][t] = {"sold": sum(1 for r in sold if (r["trade_type"] or "?") == t),
                             **block([r for r in sold if (r["trade_type"] or "?") == t])}
    for r in sold:
        out["winners"][r["winner_type"] or "?"] = out["winners"].get(r["winner_type"] or "?", 0) + 1
    return out


TYPE_RU = {"auction": "аукцион", "public_offer": "публичное предложение", "contest": "конкурс", "?": "вид неизвестен"}


def _line(name, d):
    if not d.get("n"):
        return f"  {name}: нет данных"
    return (f"  {name}: медиана {d['median']:+.0f}% (половина продаж - от {d['q25']:+.0f}% до {d['q75']:+.0f}%), "
            f"продаж {d['n']}")


def report_text(r=None):
    r = r or report()
    o = r["outcomes"]
    lines = [f"Итоги торгов с ЕФРСБ: машин {r['vins']}, лотов {r['lots']} - продано {o['sold'] + o['sold_single']} "
             f"(из них единственному участнику {o['sold_single']}), не состоялось {o['failed']}, отменено "
             f"{o['cancelled']}, итог ещё не опубликован {o['pending']}.",
             "Цена продажи:"]
    lines.append(_line("к рыночной оценке (середина вилки)", r["to_market"])
                 + (f"; ниже рынка - {r['below_market_share']}% продаж" if r.get("below_market_share") is not None else ""))
    lines.append(_line("к начальной цене тех торгов, где продана", r["to_start"]))
    lines.append(_line("к начальной цене самых первых торгов машины в деле", r["to_first_start"]))
    for t, b in r["by_type"].items():
        lines.append(f"{TYPE_RU.get(t, t)} (продаж {b['sold']}):")
        lines.append(_line("к рынку", b["to_market"]))
        lines.append(_line("к начальной цене", b["to_start"]))
    if r["winners"]:
        kinds = {"company": "компании", "ip": "ИП", "person": "физлица", "?": "неизвестно"}
        lines.append("Покупатели: " + ", ".join(f"{kinds.get(k, k)} {v}" for k, v in sorted(r["winners"].items(), key=lambda x: -x[1])))
    return "\n".join(lines)


def summary_line():
    """Одна строка для еженедельной сводки с ПК."""
    r = report()
    if not r["sold"]:
        return f"Цены продаж (ЕФРСБ): продаж пока нет, лотов разобрано {r['lots']}."
    m = r["to_market"]
    s = r["to_first_start"]
    return (f"Цены продаж (ЕФРСБ): продано {r['sold']} машин; к рыночной оценке медиана "
            + (f"{m['median']:+.0f}%" if m.get("n") else "нет данных")
            + ", к первой начальной цене " + (f"{s['median']:+.0f}%" if s.get("n") else "нет данных") + ".")


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if args and args[0] == "report":
        print(report_text())
    elif args and len(args[0]) == 17:
        now = datetime.datetime.now(MSK)
        print(check_vin(args[0].upper(), now))
        for r in conn().execute("SELECT * FROM sales WHERE vin = ? ORDER BY app_start", (args[0].upper(),)):
            print({k: r[k] for k in r.keys() if k not in ("announce_guid", "result_guid", "case_guid")})
    else:
        limit = int(args[args.index("--limit") + 1]) if "--limit" in args else MAX_VINS_PER_PASS
        print(run_pass(limit=limit))
