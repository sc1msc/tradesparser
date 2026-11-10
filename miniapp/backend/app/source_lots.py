# -*- coding: utf-8 -*-
r"""
Все листинги лотов в базе сервера (с 05.11.2026): то же, что лист "lots" Google-таблицы на ПК, -
лоты агрегатора и лоты, собранные прямо с площадок. Строка = один листинг (одни торги на одной
площадке), номер - как в листе: номер лота агрегатора или etp_lots.lot_id_for для лотов с площадок.

Зачем. Шаг 2 переезда сбора данных в базу сервера (TODO.md, «Сбор данных - прямо в базу сервера»):
сервер собирает лоты агрегатора сам (agg_collect.py), сначала в тени - рядом с ПК, ничего не меняя в
ленте. Лента (таблица lots) по-прежнему приходит выгрузкой с ПК (POST /api/import); строить её отсюда
начнём в шаге 5, после сверки: два дня подряд расхождение с листом меньше 1%.

КАК. Таблица source_lots:
  data     - строка листа lots одним JSON (те же имена колонок; лоты, найденные сервером, - то, что
             main.py записал бы в лист: collect_rules.new_lot_row, etp_lots.SHEET_FIELDS);
  details  - подробности для мини-аппа одним JSON: то же, что запись кэша карточек ПК
             (miniapp_details_cache.json; parse_lot.lot_details, etp_lots.cache_entry);
  found_by - sheet (перенесён с ПК: source_sync.py --to-server) или server (нашёл agg_collect.py);
  dup_of   - повтор: те же торги уже есть под другим номером (лот агрегатора, который уже пришёл с
             площадки, - как etp_duplicates.json на ПК, - или лот с площадки, уже известный от
             агрегатора). Повторы хранятся, чтобы не читать их карточки каждый проход.
Строки не удаляются: лот, у которого кончился приём заявок, остаётся - по нему потом цена продажи (TODO).
Подробности лотов агрегатора сервер перечитывает сам (agg_collect.refresh_details, как выгрузка на ПК): раз в
collect_rules.DETAILS_REFRESH_DAYS, лот-призрак (collect_rules.is_ghost) - с отметками проверок в details.
Фото агрегатора лоту с площадки без фото (borrowed_photos) - из подробностей его строки-повтора у агрегатора:
подробности самого лота с площадки каждый проход заново берутся из etp_lots, туда их не кладём.
  POST /api/source-lots  (ключ импорта) - перенос с ПК: {"lots": [{lot_id, source, data, details?,
                         dup_of?}]}. Строку, которую уже нашёл сервер, перенос не трогает; строку,
                         перенесённую раньше, заменяет (в листе статус и цена свежее).
  GET  /api/source-lots  (ключ импорта) - сводка строк для сверки с листом (source_sync.py --check).
"""
import datetime
import hashlib
import json

import collect_rules

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_lots (
    lot_id           TEXT PRIMARY KEY,  -- номер листинга, как в листе lots
    source           TEXT NOT NULL,     -- aggregator | etp
    found_by         TEXT NOT NULL,     -- sheet (перенесён с ПК) | server (agg_collect.py)
    dup_of           TEXT,              -- повтор: те же торги уже есть под этим номером
    data             TEXT NOT NULL,     -- JSON: строка листа lots
    details          TEXT,              -- JSON: подробности для мини-аппа (как кэш карточек ПК)
    details_at       TEXT,
    applications_end TEXT,              -- как в листе (у публичного предложения - окончательный)
    first_seen_at    TEXT NOT NULL,     -- когда лот занесён (scraped_at листа)
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS source_lots_found ON source_lots (found_by, first_seen_at);
"""

SOURCES = ("aggregator", "etp")
MAX_BATCH = 1000
# Поля строки, которые отдаёт сводка (GET /api/source-lots) - для сверки с листом.
SUMMARY_FIELDS = ("url", "etp_url", "title", "vin", "plate", "price_start", "trade_kind", "platform", "region",
                  "applications_start", "applications_end", "bidding_start", "status", "scraped_at")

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


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _clean(data):
    """Строка без пустых значений (лист отдаёт пустые ячейки строками "")."""
    return {k: v for k, v in (data or {}).items() if v is not None and v != "" and k != "raw_lot"}


def ids():
    """Номера всех известных листингов - и повторов."""
    return {r[0] for r in conn().execute("SELECT lot_id FROM source_lots")}


def counts():
    """{found_by: число строк}."""
    return {r[0]: r[1] for r in conn().execute("SELECT found_by, COUNT(*) FROM source_lots GROUP BY found_by")}


def records(source=None):
    """Строки (не повторы) как строки листа: [dict data + lot_id; etp_url - и из подробностей, у старых строк
    листа он пуст] - для etp_lots.Dedup."""
    sql, args = "SELECT lot_id, data, details FROM source_lots WHERE dup_of IS NULL", ()
    if source:
        sql, args = sql + " AND source = ?", (source,)
    out = []
    for r in conn().execute(sql, args):
        row = json.loads(r["data"])
        row["lot_id"] = r["lot_id"]
        if not row.get("etp_url") and r["details"]:
            row["etp_url"] = json.loads(r["details"]).get("etp_url")
        out.append(row)
    return out


def all_rows():
    """Все строки и повторы: [{lot_id, source, found_by, dup_of, data, details, first_seen_at}] (data, details -
    разобранный JSON, details - None, если подробностей нет)."""
    out = []
    for r in conn().execute("SELECT lot_id, source, found_by, dup_of, data, details, first_seen_at FROM source_lots"):
        out.append({"lot_id": r["lot_id"], "source": r["source"], "found_by": r["found_by"], "dup_of": r["dup_of"],
                    "data": json.loads(r["data"]), "details": json.loads(r["details"]) if r["details"] else None,
                    "first_seen_at": r["first_seen_at"]})
    return out


def borrowed_photos(rows=None):
    """Лоты с площадок без своих фото -> фото того же лота у агрегатора: {номер лота с площадки: (номер лота
    агрегатора, [фото])}. Берётся самый свежий повтор агрегатора с фото (на ПК - export_to_miniapp.
    borrow_aggregator_photos: самый свежий повтор). Фото агрегатора - с его водяным знаком, но лучше, чем «Нет
    фото» (приоритет владельца)."""
    rows = all_rows() if rows is None else rows
    agg = {}
    for r in rows:
        photos = (r["details"] or {}).get("photos")
        if r["source"] == "aggregator" and r["dup_of"] and photos:
            have = agg.get(r["dup_of"])
            if have is None or int(r["lot_id"]) > int(have[0]):
                agg[r["dup_of"]] = (r["lot_id"], photos)
    return {r["lot_id"]: agg[r["lot_id"]] for r in rows
            if r["source"] == "etp" and not r["dup_of"] and r["lot_id"] in agg
            and not (r["details"] or {}).get("photos")}


def newest_seen(source):
    """Когда занесён самый свежий листинг источника (с повторами) - ISO по Москве без пояса или None."""
    r = conn().execute("SELECT MAX(first_seen_at) FROM source_lots WHERE source = ?", (source,)).fetchone()
    return r[0] if r else None


def insert(lot_id, source, found_by, data, now_iso, details=None, dup_of=None):
    """Новый листинг (уже известный не трогается). -> записан ли."""
    data = _clean(data)
    with db._lock:
        c = conn()
        with c:
            cur = c.execute(
                "INSERT OR IGNORE INTO source_lots (lot_id, source, found_by, dup_of, data, details, details_at, "
                "applications_end, first_seen_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(lot_id), source, found_by, str(dup_of) if dup_of else None, _dumps(data),
                 _dumps(details) if details else None, now_iso if details else None, data.get("applications_end"),
                 data.get("scraped_at") or now_iso, now_iso))
            return cur.rowcount == 1


def set_details(lot_id, details, now_iso):
    """Свежие подробности листинга (фото, график, описание) - если они изменились."""
    new = _dumps(details)
    with db._lock:
        c = conn()
        with c:
            row = c.execute("SELECT details FROM source_lots WHERE lot_id = ?", (str(lot_id),)).fetchone()
            if row is None or row["details"] == new:
                return False
            c.execute("UPDATE source_lots SET details = ?, details_at = ?, updated_at = ? WHERE lot_id = ?",
                      (new, now_iso, now_iso, str(lot_id)))
            return True


def set_dup(lot_id, dup_of, now_iso):
    """Пометить листинг повтором (dup_of - номер основного) или снять пометку (None): повтор закрытых торгов -
    это новые торги той же машины (agg_collect.recheck_dups)."""
    with db._lock:
        c = conn()
        with c:
            c.execute("UPDATE source_lots SET dup_of = ?, updated_at = ? WHERE lot_id = ?",
                      (str(dup_of) if dup_of else None, now_iso, str(lot_id)))


def import_rows(items, now_iso):
    """Перенос с ПК (found_by = sheet). -> {added, updated, kept, skipped}: kept - строку уже нашёл сервер
    (её не трогаем), skipped - нет номера или неизвестный источник."""
    st = {"added": 0, "updated": 0, "kept": 0, "skipped": 0}
    with db._lock:
        c = conn()
        with c:
            for it in items:
                lot_id = str(it.get("lot_id") or "").strip()
                source = it.get("source")
                if not lot_id.isdigit() or source not in SOURCES:
                    st["skipped"] += 1
                    continue
                data = _clean(it.get("data"))
                details = it.get("details") or None
                dup_of = str(it.get("dup_of") or "") or None
                row = c.execute("SELECT found_by FROM source_lots WHERE lot_id = ?", (lot_id,)).fetchone()
                if row is not None and row["found_by"] != "sheet":
                    st["kept"] += 1
                    continue
                values = (source, dup_of, _dumps(data), _dumps(details) if details else None,
                          (details or {}).get("fetched_at") or (now_iso if details else None),
                          data.get("applications_end"), now_iso)
                if row is None:
                    c.execute("INSERT INTO source_lots (lot_id, found_by, source, dup_of, data, details, details_at, "
                              "applications_end, updated_at, first_seen_at) VALUES (?, 'sheet', ?, ?, ?, ?, ?, ?, ?, ?)",
                              (lot_id, *values, data.get("scraped_at") or now_iso))
                    st["added"] += 1
                else:
                    c.execute("UPDATE source_lots SET source = ?, dup_of = ?, data = ?, details = ?, details_at = ?, "
                              "applications_end = ?, updated_at = ? WHERE lot_id = ?", (*values, lot_id))
                    st["updated"] += 1
    return st


def _text_key(text):
    """Описание для сверки: без различий в пробелах и переносах (лист хранит их по-своему)."""
    return hashlib.sha1(" ".join(str(text or "").split()).encode("utf-8")).hexdigest()[:12] if text else ""


def summary():
    """Для сверки с листом (GET /api/source-lots): по строке - номер, откуда, когда, ключевые поля и сколько
    подробностей (фото - с фото агрегатора у лотов с площадок без своих, как в кэше карточек ПК; периоды
    графика; призрак)."""
    rows = sorted(all_rows(), key=lambda r: r["first_seen_at"] or "")
    borrowed = borrowed_photos(rows)
    out = []
    for r in rows:
        data, details = r["data"], r["details"]
        item = {"lot_id": r["lot_id"], "source": r["source"], "found_by": r["found_by"], "dup_of": r["dup_of"],
                "first_seen_at": r["first_seen_at"], "description_key": _text_key(data.get("description"))}
        item.update({k: data.get(k) for k in SUMMARY_FIELDS if data.get(k) not in (None, "")})
        if details is not None:
            photos = details.get("photos") or (borrowed.get(r["lot_id"]) or (None, []))[1]
            item["details"] = {"photos": len(photos), "periods": len(details.get("periods") or []),
                               "trade_form": details.get("trade_form"), "fetched_at": details.get("fetched_at"),
                               "etp_url": details.get("etp_url")}
            if r["lot_id"] in borrowed:
                item["details"]["photos_from"] = "aggregator"
            if collect_rules.is_ghost(details, _now_naive()):
                item["details"]["ghost"] = True
        out.append(item)
    return out


def _now_naive():
    """Сейчас по Москве без пояса - как время в подробностях (collect_rules)."""
    return datetime.datetime.now(collect_rules.MSK).replace(tzinfo=None)
