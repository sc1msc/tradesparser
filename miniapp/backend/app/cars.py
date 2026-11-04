# -*- coding: utf-8 -*-
r"""
Справочник по VIN в базе сервера (с 04.11.2026) - то же, что лист "vin_cache" на ПК (vin_cache.py):
купленный пробег TRONK, рыночная оценка с характеристиками, ДТП. Строка на VIN.

Зачем. Шаг 1 переезда сбора данных из Google-таблицы в базу сервера (TODO.md, «Сбор данных - прямо
в базу сервера»): справочник - то, за что уже заплачено, и то, что ПК пишет в Google чаще всего
(04.11.2026 прогон упал на квоте записи Google). Сначала он, потом сбор лотов и TRONK на сервере.

КАК. Таблица cars: vin + поля одним JSON (data) - набор полей справочника растёт (характеристики с
13.10, кузов с 24.10, ДТП с 19.10), а сервер их пока только хранит и отдаёт. Поля - те же имена, что
в листе (vin_cache.HEADER); принимаем только похожие на них (FIELD_RE), чужое отбрасываем.
  GET  /api/cars   (ключ импорта) - весь справочник: ПК читает его вместо листа (config.VIN_STORE);
  POST /api/cars   (ключ импорта) - {vin: {поле: значение}}: пустые значения не затирают известные
                   (как VinCache.update), остальные поля строки не трогаются - пробег, оценку и ДТП
                   могут писать разные шаги.
Значения хранятся как пришли (строки листа или числа), тип и смысл разбирает vin_cache.py.
"""
import json
import re

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS cars (
    vin         TEXT PRIMARY KEY,       -- 17 знаков, заглавными
    data        TEXT NOT NULL,          -- JSON {поле справочника: значение}
    updated_at  TEXT NOT NULL           -- когда строку меняли на сервере
);
"""

VIN_RE = re.compile(r"^[A-Z0-9]{17}$")
FIELD_RE = re.compile(r"^(estimated_mileage|updated_at|mileage_probeg_[a-z_]+|autoru_[a-z_]+|dtp_[a-z_]+)$")
MAX_BATCH = 5000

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


def _empty(value):
    return value is None or str(value).strip() == ""


def all_cars():
    """{vin: {поле: значение}} - весь справочник."""
    return {r["vin"]: json.loads(r["data"]) for r in conn().execute("SELECT vin, data FROM cars")}


def upsert(cars, now_iso):
    """{vin: {поле: значение}} -> (новых, изменённых, отброшено записей). Одна транзакция."""
    added = changed = skipped = 0
    c = conn()
    with db._lock:
        with c:
            for vin, fields in cars.items():
                vin = str(vin or "").strip().upper()
                if not VIN_RE.match(vin) or not isinstance(fields, dict):
                    skipped += 1
                    continue
                new = {k: v for k, v in fields.items() if FIELD_RE.match(str(k)) and not _empty(v)}
                row = c.execute("SELECT data FROM cars WHERE vin = ?", (vin,)).fetchone()
                if row is None:
                    if not new:
                        continue
                    c.execute("INSERT INTO cars (vin, data, updated_at) VALUES (?, ?, ?)",
                              (vin, json.dumps(new, ensure_ascii=False), now_iso))
                    added += 1
                    continue
                old = json.loads(row["data"])
                merged = {**old, **new}
                if merged != old:
                    c.execute("UPDATE cars SET data = ?, updated_at = ? WHERE vin = ?",
                              (json.dumps(merged, ensure_ascii=False), now_iso, vin))
                    changed += 1
    return added, changed, skipped
