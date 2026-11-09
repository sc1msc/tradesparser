# -*- coding: utf-8 -*-
r"""
Платные запросы TRONK с сервера (с 09.11.2026, шаг 3 переезда сбора в базу сервера, TODO.md): пробег по VIN
(probeg) и ДТП по VIN (dtp). Ключ, лимиты, месячный бюджет и учёт трат - здесь, а не на ПК.

Зачем. TRONK в каждый момент оплачивает только одна сторона. Пока лента приходит с ПК (до шага 5), ПК сам
решает, каким машинам нужен пробег (fill_missing_mileage.py, шаг 2) и ДТП (fill_dtp.py, шаг 7), и отдаёт
VIN сюда (config.TRONK_ON_SERVER, tronk_remote.py); порядок прогона не меняется - пробег нужен оценке в
шаге 5 того же прогона. После шага 5 сервер будет выбирать машины сам из своей ленты.

КАК (buy):
  - сначала справочник по VIN (cars.py): пробег уже запрошен (ok / no_data / suspicious) или ДТП моложе
    DTP_TTL_DAYS - отдаём бесплатно;
  - лимит запросов за день по методу (MAX_PER_DAY) и месячный бюджет (HONESTLOT_TRONK_BUDGET, по умолчанию
    1500 руб., траты месяца - из tronk_spend, туда же перенесён журнал ПК) - оплачиваем не больше остатка,
    остальное - deferred и stop (ПК присылает уведомление);
  - MAX_ERRORS_IN_ROW ошибок TRONK подряд (кончились деньги, нет доступа к методу) - стоп;
  - ответ разбирают общие с ПК функции (tronk_mileage.cache_record, tronk_dtp.cache_fields), результат -
    в cars, ошибка - только в ответе (в справочник не пишется, следующий прогон спросит снова);
  - списание - разница баланса из бесплатного метода profile (как expenses.record_tronk на ПК), строка в
    tronk_spend и при сбое посреди пачки.
Пачки идут по одной (_lock): две параллельные не оплатят один VIN дважды.

Таблица tronk_spend - учёт трат TRONK: origin "server" - запросы сервера, "pc" - журнал ПК
(expenses.py --to-server), чтобы месячный бюджет считался по всем тратам. ПК забирает серверные строки в
свой журнал в конце прогона (GET /api/tronk/spend, expenses.pull_server_tronk).

Выключено, пока HONESTLOT_TRONK не "1" или нет HONESTLOT_TRONK_KEY: эндпоинты отвечают 404.
Вручную: python -m app.tronk balance | spend
"""
import datetime
import json
import os
import threading
import time

import requests

import tronk_dtp
import tronk_mileage

from . import cars, db, status_refresh

MSK = status_refresh.MSK
PROFILE_URL = "https://data.tronk.info/profile.ashx"   # бесплатный: баланс и прайс
KINDS = ("mileage", "dtp")
MILEAGE_FINAL = {"ok", "no_data", "suspicious"}       # как vin_cache.MILEAGE_FINAL
DTP_FINAL = {"ok", "no_data"}                          # как vin_cache.DTP_FINAL
DTP_TTL_DAYS = 180                                     # как config.DTP_TTL_DAYS
MAX_PER_DAY = {"probeg": 1000, "probeg2": 1000, "dtp": 1500}  # как config.MILEAGE_MAX_PER_RUN / DTP_MAX_PER_RUN
DELAY = {"probeg": 0.5, "probeg2": 0.5, "dtp": 0.3}   # пауза между платными запросами, как на ПК
MAX_ERRORS_IN_ROW = 5
MAX_VINS_PER_CALL = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS tronk_spend (
    id             INTEGER PRIMARY KEY,
    at             TEXT NOT NULL,     -- по Москве, 'YYYY-MM-DDTHH:MM:SS'
    method         TEXT NOT NULL,     -- probeg / dtp / ...
    requests       INTEGER,
    price          REAL,
    amount         REAL NOT NULL,     -- руб.: разница баланса, иначе запросы x цена
    balance_before REAL,
    balance_after  REAL,
    origin         TEXT NOT NULL,     -- server | pc (перенесено из журнала ПК)
    note           TEXT
);
CREATE INDEX IF NOT EXISTS tronk_spend_at ON tronk_spend(at);
"""

_lock = threading.Lock()
_schema_ready = False


def conn():
    global _schema_ready
    c = db.conn()
    if not _schema_ready:
        with db._lock:
            c.executescript(SCHEMA)
            c.commit()
        _schema_ready = True
    return c


def key():
    return os.environ.get("HONESTLOT_TRONK_KEY", "").strip()


def enabled():
    return os.environ.get("HONESTLOT_TRONK", "").strip() == "1" and bool(key())


def mileage_method():
    return os.environ.get("HONESTLOT_MILEAGE_METHOD", "").strip() or "probeg"


def budget():
    try:
        return float(os.environ.get("HONESTLOT_TRONK_BUDGET", "") or 1500)
    except ValueError:
        return 1500.0


def now_msk():
    return datetime.datetime.now(MSK).replace(tzinfo=None)


def _iso(dt):
    return dt.isoformat(timespec="seconds")


# ---------- TRONK: баланс и прайс ----------

def profile():
    """result бесплатного метода profile (accountBalance, activeMethods {метод: цена}) или None."""
    try:
        r = requests.get(PROFILE_URL, params={"key": key()}, timeout=25)
        r.raise_for_status()
        return r.json().get("result") or None
    except (requests.RequestException, ValueError):
        return None


def _num(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def balance():
    p = profile()
    return _num(p.get("accountBalance")) if p else None


def price(method, default):
    p = profile()
    value = _num(((p or {}).get("activeMethods") or {}).get(method))
    return value if value else default


# ---------- учёт трат ----------

def record(method, n, price_rub, balance_before, balance_after, origin="server", note="", at=None):
    """Строка траты. Ничего не пишет, если запросов не было. -> сумма."""
    if not n:
        return 0.0
    if balance_before is not None and balance_after is not None and balance_before >= balance_after:
        amount = round(balance_before - balance_after, 2)
    else:
        amount = round(n * (price_rub or 0), 2)
        note = (note + ", " if note else "") + "расчёт: баланс не получен"
    c = conn()
    with db._lock:
        with c:
            c.execute("INSERT INTO tronk_spend (at, method, requests, price, amount, balance_before, balance_after, "
                      "origin, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (at or _iso(now_msk()), method, n, price_rub, amount, balance_before, balance_after, origin,
                       note))
    return amount


def month_spent(now=None):
    now = now or now_msk()
    since = _iso(datetime.datetime(now.year, now.month, 1))
    row = conn().execute("SELECT COALESCE(SUM(amount), 0) FROM tronk_spend WHERE at >= ?", (since,)).fetchone()
    return float(row[0] or 0)


def day_requests(method, now=None):
    now = now or now_msk()
    since = _iso(datetime.datetime(now.year, now.month, now.day))
    row = conn().execute("SELECT COALESCE(SUM(requests), 0) FROM tronk_spend WHERE origin = 'server' AND "
                         "method = ? AND at >= ?", (method, since)).fetchone()
    return int(row[0] or 0)


def spend_rows(since=None):
    q, args = "SELECT * FROM tronk_spend", []
    if since:
        q, args = q + " WHERE at >= ?", [since]
    return [dict(r) for r in conn().execute(q + " ORDER BY id", args)]


def import_pc_rows(rows):
    """Журнал TRONK с ПК (expenses.py --to-server): [{at, method, requests, price, amount, balance, note}].
    Повтор той же строки (время, метод, сумма) не добавляется. -> (добавлено, пропущено)."""
    added = skipped = 0
    c = conn()
    with db._lock:
        with c:
            for r in rows:
                at, method, amount = str(r.get("at") or "")[:19], str(r.get("method") or ""), _num(r.get("amount"))
                if not at or not method or amount is None:
                    skipped += 1
                    continue
                if c.execute("SELECT 1 FROM tronk_spend WHERE origin = 'pc' AND at = ? AND method = ? AND amount = ?",
                             (at, method, amount)).fetchone():
                    skipped += 1
                    continue
                c.execute("INSERT INTO tronk_spend (at, method, requests, price, amount, balance_after, origin, note) "
                          "VALUES (?, ?, ?, ?, ?, ?, 'pc', ?)",
                          (at, method, r.get("requests"), _num(r.get("price")), amount, _num(r.get("balance")),
                           str(r.get("note") or "")[:200]))
                added += 1
    return added, skipped


# ---------- справочник ----------

def _cars_of(vins):
    c = cars.conn()
    out = {}
    for i in range(0, len(vins), 500):
        part = vins[i:i + 500]
        q = f"SELECT vin, data FROM cars WHERE vin IN ({','.join('?' * len(part))})"
        for r in c.execute(q, part):
            out[r["vin"]] = json.loads(r["data"])
    return out


def _parse_dt(value):
    try:
        return datetime.datetime.fromisoformat(str(value or "").strip()[:19])
    except ValueError:
        return None


def known(kind, rec, now=None):
    """Купленное раньше, что повторно не оплачиваем (как VinCache.mileage / VinCache.dtp на ПК)."""
    if not rec:
        return False
    if kind == "mileage":
        return str(rec.get("mileage_probeg_status") or "").strip() in MILEAGE_FINAL
    if str(rec.get("dtp_status") or "").strip() not in DTP_FINAL:
        return False
    checked = _parse_dt(rec.get("dtp_checked_at"))
    return checked is not None and (now or now_msk()) - checked <= datetime.timedelta(days=DTP_TTL_DAYS)


def _ask(kind, method, vin):
    """Один платный запрос -> (поля справочника или None, статус)."""
    checked_at = _iso(now_msk())
    if kind == "mileage":
        try:
            fields = tronk_mileage.extract_latest_mileage(tronk_mileage.get_mileage_history(key(), vin, method))
        except Exception as e:  # noqa: BLE001 - сеть, 5xx, не JSON: ошибка этого VIN
            fields = {"status": f"error: {str(e)[:150]}", "mileage_km": None, "mileage_date": None,
                      "mileage_date_obj": None, "mileage_source": None}
        rec = tronk_mileage.cache_record(fields, checked_at)
        return (rec if rec["mileage_probeg_status"] in MILEAGE_FINAL else None), rec["mileage_probeg_status"]
    try:
        result = tronk_dtp.parse(tronk_dtp.get_dtp(key(), vin, timeout=30))
    except Exception as e:  # noqa: BLE001
        result = {"status": f"error: {str(e)[:150]}", "accidents": [], "as_of": None}
    if result["status"].startswith("error"):
        return None, result["status"]
    return tronk_dtp.cache_fields(result, checked_at), result["status"]


def buy(kind, vins, sleep=time.sleep):
    """kind "mileage" | "dtp", vins - до MAX_VINS_PER_CALL VIN. -> {cars: {vin: строка справочника},
    errors: {vin: статус}, deferred: [vin], known, paid, spent, stop, stop_text, month_spent, budget}."""
    if kind not in KINDS:
        raise ValueError(kind)
    method = mileage_method() if kind == "mileage" else tronk_dtp.METHOD
    default_price = (tronk_mileage.PRICE_PER_REQUEST_RUB.get(method, 2.1) if kind == "mileage"
                     else tronk_dtp.PRICE_PER_REQUEST_RUB)
    vins = list(dict.fromkeys(str(v or "").strip().upper() for v in vins))
    vins = [v for v in vins if cars.VIN_RE.match(v)]
    out = {"cars": {}, "errors": {}, "deferred": [], "known": 0, "paid": 0, "spent": 0.0, "stop": "",
           "stop_text": ""}
    with _lock:
        have = _cars_of(vins)
        todo = []
        for vin in vins:
            if known(kind, have.get(vin)):
                out["cars"][vin] = have[vin]
                out["known"] += 1
            else:
                todo.append(vin)
        if todo:
            unit = price(method, default_price)
            left_day = max(0, MAX_PER_DAY.get(method, 1000) - day_requests(method))
            left_money = budget() - month_spent()
            allowed = min(len(todo), left_day, max(0, int(left_money // unit)) if unit else len(todo))
            if allowed < len(todo):
                if allowed == left_day:
                    out["stop"] = "limit"
                    out["stop_text"] = f"лимит {MAX_PER_DAY.get(method)} запросов {method} за день исчерпан"
                else:
                    out["stop"] = "budget"
                    out["stop_text"] = (f"месячный бюджет {budget():.0f} руб. - осталось {max(left_money, 0):.0f} "
                                        f"руб. (HONESTLOT_TRONK_BUDGET в .env сервера)")
                out["deferred"] = todo[allowed:]
                todo = todo[:allowed]
            before = balance() if todo else None
            in_row = 0
            try:
                for vin in todo:
                    rec, status = _ask(kind, method, vin)
                    out["paid"] += 1  # запрос ушёл - деньги могли списаться
                    if rec is None:
                        out["errors"][vin] = status
                        in_row += 1
                        if in_row >= MAX_ERRORS_IN_ROW:
                            out["stop"] = "errors"
                            out["stop_text"] = (f"{in_row} ошибок TRONK подряд (последняя: {status}) - проверьте "
                                                f"баланс и доступ к методу {method}")
                            out["deferred"] = todo[todo.index(vin) + 1:] + out["deferred"]
                            break
                    else:
                        in_row = 0
                        cars.upsert({vin: rec}, datetime.datetime.now(MSK).isoformat(timespec="seconds"))
                        out["cars"][vin] = {**have.get(vin, {}), **{k: v for k, v in rec.items()
                                                                      if v not in (None, "")}}
                    sleep(DELAY.get(method, 0.5))
            finally:
                if out["paid"]:
                    out["spent"] = record(method, out["paid"], unit, before, balance(), note=f"tronk.buy {kind}")
    out["month_spent"] = round(month_spent(), 2)
    out["budget"] = budget()
    return out


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "spend"
    if cmd == "balance":
        p = profile() or {}
        print(f"баланс: {p.get('accountBalance')}, прайс: {p.get('activeMethods')}")
    elif cmd == "spend":
        now = now_msk()
        print(f"Траты TRONK за {now:%m.%Y}: {month_spent(now):.2f} из {budget():.0f} руб.; сегодня запросов "
              f"сервера: probeg {day_requests('probeg', now)}, dtp {day_requests('dtp', now)}")
        for r in spend_rows(_iso(now - datetime.timedelta(days=7))):
            print(f"  {r['at']}  {r['origin']:6}  {r['method']:8} {r['requests'] or '':>5}  {r['amount']:8.2f}  "
                  f"{r['note'] or ''}")
    else:
        print(__doc__)
