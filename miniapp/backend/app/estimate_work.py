# -*- coding: utf-8 -*-
r"""
Задания на рыночную оценку для ПК (с 10.11.2026, шаг 4 переезда сбора данных в базу сервера, TODO.md
«Сбор данных - прямо в базу сервера»).

Зачем. Оценку даёт форма на сайте объявлений, а с ВМ там сразу капча - оценивает ПК
(evaluate_autoru_browser.py, браузер). До шага 4 ПК сам выбирал, что оценивать, по листу среза
lots_current_month. Когда лента будет из базы сервера (шаг 5б), листа среза не станет - выбирать должен
сервер, по своей ленте (feed_shadow.feed_slice), а ПК - только исполнять: взять задания, заполнить форму,
отдать результат. С config.AUTORU_TASKS_FROM_SERVER на ПК так и работает (estimate_tasks.py); до 5б ПК ещё
и пишет оценки в лист и дооценивает то, что есть в листе, но не в заданиях (лента в приложении пока с ПК).

Задание - одна машина: ключ (VIN, без него - госномер, feed_build.estimate_key), все её лоты в ленте,
год и пробег из лота (ПК считает из них пробег для формы так же, как раньше из листа: пробег лота или
показание отчёта, иначе по году). Машине нужна оценка, если её нет или она устарела (feed_build.
autoru_valid: справочник cars по VIN, plate_estimates по госномеру) - то же правило, что у ПК при пересборке
среза. Мультилоты не оцениваются (вилка одной машины к цене лота отношения не имеет); права и доли в ленту
не попадают. Порядок: сначала машины без оценки вовсе, потом устаревшие; внутри - ближайший срок приёма
заявок (у ПК лимит машин на прогон).

Результат (POST /api/work/estimates): [{key, fields, lot_id}] - VIN в справочник cars (cars.upsert:
пустое не затирает известное), госномер в plate_estimates. Принимается только годная к повтору оценка
(ok / ambiguous / no_price); ошибки и «нет пробега» не хранятся - задание придёт снова.

Вручную, на сервере: docker compose exec api python -m app.estimate_work [--list N]
"""
import collections
import datetime
import sys

import feed_build
import lot_metrics

from . import cars, feed_shadow, plate_estimates

MAX_RESULTS = 2000


def tasks(now=None):
    """Задания на оценку по ленте сервера. -> список {key, vin, plate, lot_ids, year, mileage_km, title,
    deadline, reason: new | expired}."""
    now = now or feed_shadow.now_naive()
    sl = feed_shadow.feed_slice(now)
    by_key = {}
    for lot_id, row, _, _ in sl["entries"]:
        if str(row.get("lot_kind") or "").strip() == lot_metrics.LOT_MULTILOT:
            continue
        key = feed_build.estimate_key(row)
        if not key:
            continue
        rec = sl["cars"].get(key) if len(key) == 17 else sl["plates"].get(key)
        if feed_build.autoru_valid(rec, now):
            continue
        task = by_key.get(key)
        if task is None:
            had = str((rec or {}).get("autoru_status") or "").strip() in feed_build.AUTORU_FINAL
            task = by_key[key] = {"key": key, "vin": key if len(key) == 17 else "",
                                  "plate": "" if len(key) == 17 else key, "lot_ids": [], "year": "",
                                  "mileage_km": "", "title": "", "deadline": "",
                                  "reason": "expired" if had else "new"}
        task["lot_ids"].append(str(lot_id))
        if not task["title"]:
            task["title"] = str(row.get("title") or "")[:200]
        if not task["year"] and str(row.get("year") or "").strip():
            task["year"] = str(row.get("year")).strip()
        if not task["mileage_km"] and lot_metrics.plausible_mileage(_int(row.get("mileage_km"))):
            task["mileage_km"] = str(_int(row.get("mileage_km")))
        end = feed_build.deadline_of(row)
        if end and (not task["deadline"] or end.isoformat(sep=" ") < task["deadline"]):
            task["deadline"] = end.isoformat(sep=" ")
    out = list(by_key.values())
    out.sort(key=lambda t: (t["reason"] != "new", t["deadline"] or "9999"))
    return out


def _int(value):
    """Пробег из строки среза (число из базы или строка листа: 123000, 123000.0, "123 000") -> int или None."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "").replace(" ", "").replace("\xa0", "").replace(",", ".")
    try:
        return int(float(text))
    except ValueError:
        digits = "".join(ch for ch in text if ch.isdigit())
        return int(digits) if digits else None


def save_results(results, now_iso):
    """[{key, fields, lot_id}] с ПК -> {"cars": (новых, изменённых, отброшено), "plates": (...), "skipped": N}."""
    by_vin, by_plate, skipped = {}, [], 0
    for item in results:
        key = str((item or {}).get("key") or "").strip().upper()
        fields = (item or {}).get("fields")
        if not isinstance(fields, dict) or \
                str(fields.get("autoru_status") or "").strip() not in feed_build.AUTORU_FINAL:
            skipped += 1
        elif cars.VIN_RE.match(key):
            by_vin[key] = {k: v for k, v in fields.items() if k.startswith("autoru_") or k == "estimated_mileage"}
        elif plate_estimates.norm_plate(key):
            by_plate.append((key, fields, item.get("lot_id")))
        else:
            skipped += 1
    return {"cars": cars.upsert(by_vin, now_iso) if by_vin else (0, 0, 0),
            "plates": plate_estimates.upsert(by_plate, now_iso) if by_plate else (0, 0, 0),
            "skipped": skipped}


def summary(items, limit=10):
    by = collections.Counter((t["reason"], "VIN" if t["vin"] else "госномер") for t in items)
    lines = [f"Заданий на оценку: {len(items)} машин, лотов {sum(len(t['lot_ids']) for t in items)}; "
             + ", ".join(f"{r} по {k}: {n}" for (r, k), n in sorted(by.items())),
             f"Оценок по госномеру на сервере: {len(plate_estimates.all_plates())}"]
    for t in items[:limit]:
        lines.append(f"  {t['reason']:7} {t['key']:17} лоты {','.join(t['lot_ids'])[:40]:40} год {t['year'] or '-':4} "
                     f"пробег {t['mileage_km'] or '-':>7} срок {t['deadline'][:10] or '-'} | {t['title'][:50]}")
    return "\n".join(lines)


if __name__ == "__main__":
    n = int(sys.argv[sys.argv.index("--list") + 1]) if "--list" in sys.argv else 10
    started = datetime.datetime.now()
    found = tasks()
    print(summary(found, n))
    print(f"({(datetime.datetime.now() - started).total_seconds():.1f} с)")
