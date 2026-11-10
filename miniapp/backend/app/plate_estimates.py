# -*- coding: utf-8 -*-
r"""
Рыночные оценки лотов без VIN - по госномеру (с 10.11.2026, шаг 4 переезда сбора данных в базу сервера,
TODO.md «Сбор данных - прямо в базу сервера»).

Зачем. Форма оценки принимает и VIN, и госномер; у ~2% лотов VIN нет, и ПК оценивает их по госномеру
(evaluate_autoru_browser.py). Оценка по VIN живёт в справочнике cars, а по госномеру до шага 4 была только
в листе среза ПК - лента сервера (feed_shadow.py) её не видела (22-23 лота на 10.11). Отдельная таблица, а
не cars: cars - справочник по VIN, его читает и пишет ПК (vin_cache.py), и госномер туда не идёт.

Строка на госномер (lot_metrics.find_plate: кириллицей, без пробелов) - те же поля, что оценка в cars
(autoru_*, estimated_mileage), и только годная к повтору оценка (ok / ambiguous / no_price,
feed_build.AUTORU_FINAL): ошибки и «нет пробега» не храним, их ПК повторит в следующий прогон. Срок
годности - тот же, что у оценки по VIN (feed_build.autoru_valid). Госномер оставляют себе и вешают на
другую машину - ПК это ловит по году (оценка другого года пишется как no_price с пояснением).
Пишет estimate_work.save_results (POST /api/work/estimates), читают feed_shadow и estimate_work.
"""
import json
import re

import feed_build
import lot_metrics

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS plate_estimates (
    plate       TEXT PRIMARY KEY,       -- госномер кириллицей, без пробелов
    data        TEXT NOT NULL,          -- JSON {autoru_*: значение, estimated_mileage}
    lot_id      TEXT,                   -- лот, по которому оценивали (для разбора)
    updated_at  TEXT NOT NULL
);
"""

FIELD_RE = re.compile(r"^(estimated_mileage|autoru_[a-z_]+)$")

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


def norm_plate(value):
    """Госномер в виде ключа таблицы (латиница -> кириллица, без пробелов) или None."""
    return lot_metrics.find_plate(str(value or ""))


def all_plates():
    """{госномер: {поле: значение}}."""
    return {r["plate"]: json.loads(r["data"]) for r in conn().execute("SELECT plate, data FROM plate_estimates")}


def upsert(items, now_iso):
    """[(госномер, {поле: значение}, lot_id)] -> (новых, изменённых, отброшено). Оценка заменяется целиком
    (новая оценка - новые цифры, старые поля не остаются), пустые значения не пишутся."""
    added = changed = skipped = 0
    c = conn()
    with db._lock:
        with c:
            for plate, fields, lot_id in items:
                plate = norm_plate(plate)
                fields = {k: v for k, v in (fields or {}).items()
                          if FIELD_RE.match(str(k)) and v is not None and str(v).strip() != ""}
                if not plate or str(fields.get("autoru_status") or "").strip() not in feed_build.AUTORU_FINAL:
                    skipped += 1
                    continue
                row = c.execute("SELECT data FROM plate_estimates WHERE plate = ?", (plate,)).fetchone()
                if row is not None and json.loads(row["data"]) == fields:
                    continue
                c.execute("INSERT INTO plate_estimates (plate, data, lot_id, updated_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(plate) DO UPDATE SET data = excluded.data, lot_id = excluded.lot_id, "
                          "updated_at = excluded.updated_at",
                          (plate, json.dumps(fields, ensure_ascii=False), str(lot_id or "") or None, now_iso))
                if row is None:
                    added += 1
                else:
                    changed += 1
    return added, changed, skipped
