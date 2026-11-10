# -*- coding: utf-8 -*-
r"""
Лента из базы сервера, в тени (с 10.11.2026, шаг 5а переезда сбора данных в базу сервера, TODO.md
«Сбор данных - прямо в базу сервера»). Сервер собирает ту же ленту, что ПК, но из своих таблиц, и после
каждой выгрузки ПК сверяет две ленты по каждому лоту. В приложении ничего не меняется: лента по-прежнему -
выгрузка ПК (POST /api/import), этот модуль только читает базу и пишет отчёт сверки.

Зачем. Шаг 5б - переключить приложение на ленту сервера (флаг HONESTLOT_FEED_SOURCE=db). До этого надо
убедиться, что сервер собирает то же самое: те же лоты, цены, сроки, оценки. Сверка - каждый день сама,
отчёт показывает, какие лоты расходятся и почему сервер не взял лот, который есть у ПК.

Из чего собирается (build), теми же правилами, что на ПК (feed_build.py - общий модуль):
  листинги     - source_lots: строки не-повторы (dup_of пуст), не призраки (collect_rules.is_ghost);
  статус, цена, график, срок - самое свежее из трёх: строка листинга (status_checked_at), подробности
                 карточки (details, перечитываются раз в 7 дней - agg_collect.py), проверка статусов
                 (live_* в таблице lots - status_refresh.py). Итог торгов на площадке (etp_state closed) -
                 статус лота, как только он известен, и насовсем. На ПК то же самое приходит в лист lots
                 (GET /api/lot-statuses и своя перепроверка публичных предложений);
  срез         - feed_build.slice_row + skip_reason: закрытые торги, права и доли, окно WINDOW_DAYS;
  пробег       - из листинга; пусто - показание из отчёта в справочнике cars, пересчитанное на день, когда
                 лот занесён (ПК пересчитывает на день запроса - разница в пределах MILEAGE_TOLERANCE_KM);
                 нет и его - пробег по году выпуска, если он записан в справочнике вместе с оценкой. VIN
                 сервер берёт и из текста лота (ПК отчёт по такому лоту не спрашивает, хотя он уже куплен);
  оценка       - справочник cars по VIN, пока она годится (feed_build.autoru_valid); у лота без VIN - оценка
                 по госномеру (plate_estimates.py, с шага 4);
  ДТП          - справочник cars (feed_build.dtp_payload внутри build_lot);
  подробности  - source_lots.details; лоту с площадки без фото - фото того же лота у агрегатора
                 (source_lots.borrowed_photos);
  вердикт проверки фото - из таблицы lots (его присылает ПК: check_damage_photos.py остаётся на ПК).

Оценки лотов без VIN (по госномеру) до шага 4 были только в листе среза ПК; теперь ПК отдаёт их серверу
(estimate_work.py, GET/POST /api/work/estimates). Пока у сервера оценки по госномеру нет, отчёт считает
такой лот отдельно (no_vin_estimate), а не расхождением.

Сверка (compare). Лента ПК - лоты таблицы lots с in_source = 1, как их прислала выгрузка. Лот ПК и лот
сервера - один и тот же, если совпал номер или это одни торги под разными номерами (ПК взял лот с
площадки, а сервер раньше увидел его у агрегатора, или наоборот: source_lots.dup_of). Расходящимся лот
считается по главным полям (KEY_FIELDS: цена, срок, VIN, оценка, пробег, тип лота, есть ли фото);
остальные поля отчёт показывает отдельно. Для каждого лота «только на ПК» отчёт пишет, почему его не взял
сервер (нет в базе, призрак, торги закрыты и откуда статус, срок прошёл, дальше окна).

Когда. После каждой выгрузки ПК (kick из POST /api/import; фоновый поток, сбой не мешает выгрузке) - если
HONESTLOT_FEED_SHADOW=1. Отчёт и история по дням - feed_shadow.json рядом с базой. Вручную, на сервере:
  docker compose exec api python -m app.feed_shadow            - собрать и сверить сейчас (без записи отчёта)
  docker compose exec api python -m app.feed_shadow --last     - последний записанный отчёт и история
  docker compose exec api python -m app.feed_shadow --lot <номер>  - один лот: что у ПК, что у сервера
  ... --all - без ограничения числа примеров; --save - записать отчёт; --at "2026-11-10 07:28" - сверка на
      этот момент (для копии базы: «сейчас» - время копии)
"""
import collections
import datetime
import json
import os
import threading

import bidding_schedule
import collect_rules
import etp_status
import feed_build

from . import cars, db, plate_estimates, source_lots

MSK = collect_rules.MSK
HISTORY_DAYS = 30
EXAMPLES = 8
STORED_EXAMPLES = 60  # примеров на поле в записанном отчёте
# Пробег из отчёта ПК пересчитывает на день запроса, сервер - на день, когда лот занесён: до ~45 км в день.
MILEAGE_TOLERANCE_KM = 5000

# Поля лота, по которым лот считается расходящимся. photos - есть ли фото вообще.
KEY_FIELDS = ("price_current", "applications_end", "vin", "lot_kind", "is_public_offer", "autoru_price_low",
              "autoru_price_high", "mileage_km", "photos", "pending")
# Остальное, что уходит в приложение (db.LOT_FIELDS): отчёт показывает, но в долю расхождения не считает.
OTHER_FIELDS = ("url", "title", "brand", "model", "year", "plate", "mileage_estimated", "price_start", "region",
                "trade_form", "status", "platform", "bidding_start", "periods", "photos_count", "description",
                "autoru_owners", "estimate_uncertain", "model_source", "title_brand", "title_model",
                "photo_verdict", "engine_type", "displacement", "power", "drive", "transmission", "etp_url",
                "efrsb_url", "mileage_source", "mileage_record_date", "dtp", "body_type", "body")
# У «одних торгов под разными номерами» сравнивается только это: остальное у двух листингов своё.
TWIN_FIELDS = ("price_current", "applications_end", "vin", "is_public_offer", "autoru_price_low", "autoru_price_high")
# Что даёт лоту оценка: у лота без VIN она есть только у ПК (по госномеру), сервер получит её в шаге 4.
PLATE_ESTIMATE_FIELDS = ("autoru_price_low", "autoru_price_high", "autoru_owners", "brand", "model", "model_source",
                         "year", "estimate_uncertain", "engine_type", "displacement", "power", "drive",
                         "transmission", "body_type", "body", "mileage_km", "mileage_estimated", "mileage_source")
SKIP_TEXT = {
    "unknown": "сервер не знает этот листинг",
    "dup": "у сервера это повтор лота",
    "ghost": "лот пропал с агрегатора (призрак)",
    "closed": "торги закрыты",
    "kind": "право требования или доля",
    "no_date": "срок приёма заявок не распознан",
    "expired": "срок приёма заявок прошёл",
    "far": f"до срока больше {feed_build.WINDOW_DAYS} дней",
}

_lock = threading.Lock()


def enabled():
    return os.environ.get("HONESTLOT_FEED_SHADOW", "0") == "1"


def report_file():
    return os.path.join(os.path.dirname(os.path.abspath(db.db_path())), "feed_shadow.json")


def now_naive():
    """Сейчас по Москве без пояса - как даты листа и подробностей (часы контейнера - UTC)."""
    return datetime.datetime.now(MSK).replace(tzinfo=None)


# ---------- сборка ----------

def _feed_rows():
    """{lot_id: строка таблицы lots}: что о лоте узнал сервер сам (live_*, etp_*) и вердикт проверки фото."""
    sql = ("SELECT lot_id, in_source, live_status, live_price, live_periods, live_end, live_checked_at, "
           "etp_state, etp_outcome, etp_checked_at, photo_verdict, photo_signs FROM lots")
    return {r["lot_id"]: r for r in db.conn().execute(sql)}


def current_state(data, details, live):
    """Строка листинга со статусом, ценой, графиком и сроком из самого свежего источника. -> (строка, откуда
    статус: listing / details / live / etp). Пустое значение свежего источника известное не затирает (как
    запись статусов в лист на ПК)."""
    row = dict(data)
    at = collect_rules._naive_dt(data.get("status_checked_at")) or collect_rules._naive_dt(data.get("scraped_at"))
    source = "listing"
    details = details or {}
    fetched = collect_rules._naive_dt(details.get("fetched_at"))
    if fetched and (at is None or fetched > at) and not details.get("error"):
        periods = bidding_schedule.pack_periods(details.get("periods"))
        fresh = {"status": details.get("status"), "bidding_periods": periods,
                 "applications_end": details.get("applications_end")}
        row.update({k: v for k, v in fresh.items() if v not in (None, "")})
        if details.get("status"):
            at, source = fetched, "details"
    if live is not None:
        checked = collect_rules._naive_dt(live["live_checked_at"])
        if checked and (at is None or checked > at):
            fresh = {"status": live["live_status"], "price_current": live["live_price"],
                     "bidding_periods": live["live_periods"], "applications_end": live["live_end"]}
            row.update({k: v for k, v in fresh.items() if v not in (None, "")})
            if live["live_status"]:
                source = "live"
        if live["etp_state"] == "closed" and live["etp_outcome"] in etp_status.OUTCOME_TEXT:
            row["status"], source = etp_status.OUTCOME_TEXT[live["etp_outcome"]], "etp"
    return row, source


def current_records(source=None, rows=None):
    """Листинги-не-повторы как строки листа lots с текущим статусом и сроком (current_state) - для
    etp_lots.Dedup в agg_collect.py. На ПК статусы в лист дописываются каждый прогон, а source_lots.data -
    строка, как её прочитали в первый раз: без этого повторно выставленная машина считалась бы повтором
    своих же отменённых торгов (10.11.2026: Mercedes C230, лот 9300392813 - повтор отменённого 9300392186)."""
    feed_rows = _feed_rows()
    out = []
    for r in source_lots.all_rows() if rows is None else rows:
        if r["dup_of"] or (source and r["source"] != source):
            continue
        row, _ = current_state(r["data"], r["details"], feed_rows.get(r["lot_id"]))
        row["lot_id"] = r["lot_id"]
        if not row.get("etp_url") and r["details"]:
            row["etp_url"] = r["details"].get("etp_url")
        out.append(row)
    return out


def _car_fields(row, car, first_seen, now, plate_rec=None):
    """Данные машины из справочника cars в строку среза: пробег из отчёта и оценка с характеристиками и
    пробегом по году (estimated_mileage) - как пишут в лист шаги 2 и 5 на ПК. Пробег по году сервер сам не
    считает: на ПК он появляется только вместе с оценкой, у лота без VIN и госномера его нет. plate_rec -
    оценка по госномеру (лот без VIN, plate_estimates.py)."""
    car = car or {}
    if not str(row.get("mileage_km") or "").strip() and not str(row.get("mileage_probeg_status") or "").strip():
        status = str(car.get("mileage_probeg_status") or "").strip()
        if status:
            row["mileage_probeg_status"] = status
            row["mileage_probeg_date"] = car.get("mileage_probeg_date") or ""
            on_date = (collect_rules._naive_dt(first_seen) or now).date()
            row["mileage_km"] = feed_build.report_mileage(car, on_date) or ""
    for rec in (car, plate_rec):
        if feed_build.autoru_valid(rec, now):
            row.update({k: v for k, v in rec.items() if k.startswith("autoru_") or k == "estimated_mileage"})
            break


def feed_slice(now=None):
    """Срез ленты сервера - строки до сборки лотов для мини-аппа (их же берёт estimate_work.tasks). ->
    {"entries": [(lot_id, строка среза с данными машины, подробности, строка таблицы lots или None)],
    "skipped": {lot_id: (причина, пояснение)}, "dups": {номер повтора: номер основного листинга},
    "rows": все строки source_lots, "cars": справочник cars, "plates": оценки по госномеру}."""
    now = now or now_naive()
    rows = source_lots.all_rows()
    feed_rows = _feed_rows()
    all_cars = cars.all_cars()
    plates = plate_estimates.all_plates()
    entries, skipped, dups = [], {}, {}
    for r in rows:
        lot_id = r["lot_id"]
        if r["dup_of"]:
            dups[lot_id] = r["dup_of"]
            skipped[lot_id] = ("dup", r["dup_of"])
            continue
        details = r["details"]
        if collect_rules.is_ghost(details, now):
            skipped[lot_id] = ("ghost", "")
            continue
        live = feed_rows.get(lot_id)
        data, status_from = current_state(r["data"], details, live)
        row = feed_build.slice_row(data, now)
        why = feed_build.skip_reason(row, now)
        if why:
            note = f"{row.get('status')} ({status_from})" if why == "closed" else str(row.get("applications_end") or "")
            skipped[lot_id] = (why, note)
            continue
        row["lot_id"] = lot_id
        row["platform"], row["etp_url"] = data.get("platform"), data.get("etp_url")
        vin = str(row.get("vin") or "").strip().upper()
        key = feed_build.estimate_key(row)
        _car_fields(row, all_cars.get(vin), r["first_seen_at"], now, plates.get(key) if key != vin else None)
        entries.append((lot_id, row, details, live))
    return {"entries": entries, "skipped": skipped, "dups": dups, "rows": rows, "cars": all_cars, "plates": plates}


def build(now=None):
    """Лента из базы. -> {"lots": {lot_id: лот для мини-аппа}, "skipped": {lot_id: (причина, пояснение)},
    "dups": {номер повтора: номер основного листинга}}."""
    sl = feed_slice(now)
    borrowed = source_lots.borrowed_photos(sl["rows"])
    dtp = {vin: rec for vin, rec in sl["cars"].items() if str(rec.get("dtp_status") or "").strip() == "ok"}
    lots = {}
    for lot_id, row, details, live in sl["entries"]:
        if lot_id in borrowed:
            details = {**(details or {}), "photos": borrowed[lot_id][1], "photos_from": "aggregator"}
        damage = None
        if live is not None and live["photo_verdict"]:
            damage = {"verdict": live["photo_verdict"], "signs": json.loads(live["photo_signs"] or "[]")}
        lots[lot_id] = feed_build.build_lot(row, details, damage, dtp)
    return {"lots": lots, "skipped": sl["skipped"], "dups": sl["dups"]}


def pc_feed():
    """Лента ПК: {lot_id: лот}, как его прислала последняя выгрузка (таблица lots, in_source = 1)."""
    return {r["lot_id"]: db.row_to_lot(r) for r in db.conn().execute("SELECT * FROM lots WHERE in_source = 1")}


# ---------- сверка ----------

def _int(value):
    try:
        return int(round(float(str(value).replace(",", "."))))
    except (TypeError, ValueError):
        return None


def _str(value):
    return " ".join(str(value).split()) if value not in (None, "") else None


def _view(lot):
    """Лот -> значения для сравнения: числа числами, пустое - None, текст без различий в пробелах."""
    out = {}
    for f in KEY_FIELDS + OTHER_FIELDS:
        v = lot.get(f)
        if f in ("price_current", "price_start", "autoru_price_low", "autoru_price_high", "mileage_km", "year",
                 "autoru_owners", "displacement", "power"):
            out[f] = _int(v)
        elif f in ("is_public_offer", "mileage_estimated", "estimate_uncertain"):
            out[f] = bool(v)
        elif f == "photos":
            out[f] = bool(lot.get("photos"))
        elif f == "photos_count":
            out[f] = len(lot.get("photos") or [])
        elif f == "pending":
            out[f] = bidding_schedule.is_pending_status(lot.get("status"))
        elif f == "periods":
            out[f] = json.dumps([[str(p[0])[:16], _int(p[1])] for p in lot.get("periods") or []]) \
                if lot.get("periods") else None
        elif f == "dtp":
            out[f] = (v or {}).get("count") if isinstance(v, dict) else None
        elif f in ("applications_end", "bidding_start"):
            out[f] = str(v)[:16] if v else None
        elif f == "vin":
            out[f] = (_str(v) or "").upper() or None
        else:
            out[f] = _str(v)
    return out


def _same(field, a, b, pc, srv):
    if a == b:
        return True
    if field == "mileage_km" and a is not None and b is not None and "report" in (
            pc.get("mileage_source"), srv.get("mileage_source")):
        return abs(a - b) <= MILEAGE_TOLERANCE_KM
    return False


def _short(value):
    text = str(value)
    return text if len(text) <= 60 else text[:57] + "..."


def compare(pc, built, now=None):
    """Лента ПК против ленты сервера. -> отчёт (dict, см. format_report)."""
    now = now or now_naive()
    server, skipped, dups = built["lots"], built["skipped"], built["dups"]
    pairs = [(i, i) for i in pc if i in server]
    # одни торги под разными номерами: номер ПК - повтор у сервера, или номер сервера - повтор номера ПК
    twins, used = [], set()
    by_primary = collections.defaultdict(list)
    for dup, primary in dups.items():
        by_primary[primary].append(dup)
    for i in pc:
        if i in server:
            continue
        other = dups.get(i)
        if other is None:
            other = next((d for d in by_primary.get(i, ()) if d in server), None)
        if other in server and other not in pc and other not in used:
            twins.append((i, other))
            used.add(other)
    paired_pc = {a for a, _ in pairs + twins}
    paired_srv = {b for _, b in pairs + twins}
    only_pc = sorted(set(pc) - paired_pc)
    only_server = sorted(set(server) - paired_srv)

    fields = {f: [] for f in KEY_FIELDS + OTHER_FIELDS}
    key_diff, no_vin_estimate = set(), []
    for a, b in pairs + twins:
        va, vb = _view(pc[a]), _view(server[b])
        # оценка лота без VIN есть только у ПК (по госномеру, хранится в листе среза) - до шага 4
        plate_only = va["vin"] is None and any(va[f] != vb[f] for f in PLATE_ESTIMATE_FIELDS) and \
            vb["autoru_price_low"] is None and vb["model_source"] != "autoru" and vb["body_type"] is None
        if plate_only:
            no_vin_estimate.append(a)
        for f in fields:
            if a != b and f not in TWIN_FIELDS:
                continue  # другой листинг тех же торгов: адрес, фото, текст и пробег из текста - свои
            if plate_only and f in PLATE_ESTIMATE_FIELDS:
                continue
            if not _same(f, va[f], vb[f], pc[a], server[b]):
                fields[f].append((a, va[f], vb[f]))
                if f in KEY_FIELDS:
                    key_diff.add(a)

    def pc_reason(lot_id):
        why, note = skipped.get(lot_id, ("unknown", ""))
        if why == "dup":
            twin_why, twin_note = skipped.get(note, (None, ""))
            if note in server:
                tail = "он в ленте сервера"
            else:
                tail = f"а его сервер не взял: {SKIP_TEXT.get(twin_why, 'причина неизвестна')} {twin_note}".strip()
            return why, f"{SKIP_TEXT[why]} {note}, {tail}"
        return why, f"{SKIP_TEXT[why]} {note}".strip()

    feed_rows = _feed_rows()

    def server_note(lot_id):
        row = feed_rows.get(lot_id)
        if row is None:
            return "new", "ПК этот лот не выгружал"
        return "left", "ПК выгружал его раньше, сейчас не выгружает"

    only_pc_items = [{"lot_id": i, "title": _short(pc[i].get("title") or ""), "why": pc_reason(i)[0],
                      "note": pc_reason(i)[1]} for i in only_pc]
    only_server_items = [{"lot_id": i, "title": _short(server[i].get("title") or ""), "why": server_note(i)[0],
                          "note": server_note(i)[1]} for i in only_server]
    total = len(pairs) + len(twins) + len(only_pc) + len(only_server)
    bad = len(only_pc) + len(only_server) + len(key_diff)
    return {
        "at": now.isoformat(timespec="seconds"),
        "pc": len(pc), "server": len(server), "common": len(pairs), "twins": len(twins),
        "twin_examples": [list(t) for t in twins[:EXAMPLES]],
        "only_pc": only_pc_items, "only_server": only_server_items,
        "only_pc_why": dict(collections.Counter(it["why"] for it in only_pc_items)),
        "only_server_why": dict(collections.Counter(it["why"] for it in only_server_items)),
        "key_diff": len(key_diff), "no_vin_estimate": len(no_vin_estimate),
        "fields": {f: {"count": len(items), "key": f in KEY_FIELDS,
                       "examples": [[i, _short(a), _short(b)] for i, a, b in items[:STORED_EXAMPLES]]}
                   for f, items in fields.items() if items},
        "skipped": dict(collections.Counter(why for why, _ in skipped.values())),
        "diff_lots": bad, "total": total, "share": round(100 * bad / max(total, 1), 2),
    }


def format_report(rep, examples=EXAMPLES):
    lines = [
        f"Сверка лент {rep['at']}: ПК {rep['pc']} лотов, сервер {rep['server']}; общих {rep['common']}"
        + (f" и {rep['twins']} - одни торги под разными номерами" if rep["twins"] else ""),
        f"Расходятся {rep['diff_lots']} из {rep['total']} ({rep['share']}%): только на ПК {len(rep['only_pc'])}, "
        f"только на сервере {len(rep['only_server'])}, разные главные поля у {rep['key_diff']}",
    ]
    for title, key, why_key in (("Только на ПК", "only_pc", "only_pc_why"),
                                ("Только на сервере", "only_server", "only_server_why")):
        if not rep[key]:
            continue
        lines.append(f"\n{title}: {len(rep[key])} {rep[why_key]}")
        for it in rep[key][:examples]:
            lines.append(f"  {it['lot_id']}: {it['title']} - {it['note']}")
        if len(rep[key]) > examples:
            lines.append(f"  ... ещё {len(rep[key]) - examples}")
    for is_key, title in ((True, "Главные поля"), (False, "Остальные поля (в долю расхождения не входят)")):
        part = {f: v for f, v in rep["fields"].items() if v["key"] == is_key}
        if not part:
            continue
        lines.append(f"\n{title}, ПК / сервер:")
        for f, v in sorted(part.items(), key=lambda kv: -kv[1]["count"]):
            sample = "; ".join(f"{i}: {a} / {b}" for i, a, b in v["examples"][:examples])
            lines.append(f"  {f}: {v['count']} - {sample}")
    if rep["no_vin_estimate"]:
        lines.append(f"\nОценка лота без VIN есть только у ПК (по госномеру, до шага 4): {rep['no_vin_estimate']}")
    lines.append(f"\nСервер не взял в ленту листингов: {rep['skipped']}")
    return "\n".join(lines)


# ---------- отчёт: запись, история ----------

def load_state():
    try:
        with open(report_file(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_report(rep):
    """Последний отчёт целиком и строка истории на день (повторная сверка в тот же день заменяет строку)."""
    state = load_state()
    day = rep["at"][:10]
    history = [h for h in state.get("history", []) if h.get("day") != day]
    history.append({"day": day, "at": rep["at"], "pc": rep["pc"], "server": rep["server"],
                    "only_pc": len(rep["only_pc"]), "only_server": len(rep["only_server"]),
                    "key_diff": rep["key_diff"], "twins": rep["twins"], "share": rep["share"]})
    state = {"last": rep, "history": sorted(history, key=lambda h: h["day"])[-HISTORY_DAYS:]}
    tmp = report_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, report_file())


def format_history(state):
    lines = ["День        ПК    сервер  только ПК  только сервер  главные поля  расходится"]
    for h in state.get("history", []):
        lines.append(f"{h['day']}  {h['pc']:<5} {h['server']:<7} {h['only_pc']:<10} {h['only_server']:<14} "
                     f"{h['key_diff']:<13} {h['share']}%")
    return "\n".join(lines)


def run(save=False, now=None):
    """Собрать ленту из базы и сверить с лентой ПК. -> отчёт."""
    with _lock:
        now = now or now_naive()
        rep = compare(pc_feed(), build(now), now)
        if save:
            save_report(rep)
        return rep


def _after_import():
    try:
        rep = run(save=True)
        print(f"[лента сервера в тени] ПК {rep['pc']}, сервер {rep['server']}, расходятся {rep['diff_lots']} "
              f"({rep['share']}%): только на ПК {len(rep['only_pc'])}, только на сервере "
              f"{len(rep['only_server'])}, главные поля {rep['key_diff']}", flush=True)
    except Exception as e:  # noqa: BLE001 - сверка не должна мешать выгрузке
        print(f"[лента сервера в тени] сверка упала: {type(e).__name__}: {e}", flush=True)


def kick():
    """После выгрузки ПК (POST /api/import): сверка фоновым потоком, если включена."""
    if enabled():
        threading.Thread(target=_after_import, name="feed-shadow", daemon=True).start()


def lot_report(lot_id, now=None):
    """Один лот: что прислал ПК, что собрал сервер и почему (для разбора расхождения)."""
    now = now or now_naive()
    built, pc = build(now), pc_feed()
    lot_id = str(lot_id)
    lines = [f"Лот {lot_id}: у ПК {'есть' if lot_id in pc else 'нет'}, у сервера "
             f"{'есть' if lot_id in built['lots'] else 'нет'}"]
    if lot_id in built["skipped"]:
        why, note = built["skipped"][lot_id]
        lines.append(f"  сервер не взял: {SKIP_TEXT.get(why, why)} {note}".rstrip())
    a = _view(pc[lot_id]) if lot_id in pc else {}
    b = _view(built["lots"][lot_id]) if lot_id in built["lots"] else {}
    for f in KEY_FIELDS + OTHER_FIELDS:
        if f in a or f in b:
            same = not (a and b) or _same(f, a.get(f), b.get(f), pc[lot_id], built["lots"][lot_id])
            mark = "  " if same else "!="
            lines.append(f"  {mark} {f}: {_short(a.get(f))} / {_short(b.get(f))}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    args = sys.argv[1:]
    limit = 10 ** 6 if "--all" in args else EXAMPLES
    # --at "2026-11-10 07:28" - сверка на этот момент (разбор копии базы: «сейчас» - время копии)
    at = datetime.datetime.fromisoformat(args[args.index("--at") + 1]) if "--at" in args else None
    if "--lot" in args:
        print(lot_report(args[args.index("--lot") + 1], at))
    elif "--last" in args:
        saved = load_state()
        if not saved.get("last"):
            print("Сверок ещё не было (HONESTLOT_FEED_SHADOW=1 и выгрузка с ПК).")
        else:
            print(format_report(saved["last"], limit))
            print()
            print(format_history(saved))
    else:
        print(format_report(run(save="--save" in args, now=at), limit))
