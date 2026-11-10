# -*- coding: utf-8 -*-
r"""
Задания на рыночную оценку с сервера (с 10.11.2026, шаг 4 переезда сбора данных в базу сервера, TODO.md
«Сбор данных - прямо в базу сервера»). Включается config.AUTORU_TASKS_FROM_SERVER; выключено - шаг оценки
(evaluate_autoru_browser.py) работает по листу среза, как раньше.

Зачем. Когда лента будет из базы сервера (шаг 5б), листа среза lots_current_month не станет: что оценивать,
решает сервер по своей ленте (miniapp/backend/app/estimate_work.py, GET /api/work/estimates), а ПК только
заполняет форму оценки (с ВМ там сразу капча) и отдаёт результат. Оценка по VIN уходит в справочник cars
как и раньше (vin_cache.VinCache, config.VIN_STORE = "server"), оценка по госномеру - на сервер
(POST /api/work/estimates, таблица plate_estimates): до шага 4 она жила только в листе среза.

Пока приложение показывает ленту ПК (до 5б), план работы (plan) соединяет задания сервера с листом:
  - задание сервера + строки листа с той же машиной (VIN, без него - госномер, feed_build.estimate_key):
    оценка пишется и в эти строки, а год и пробег для формы берутся из листа, как раньше; строк нет (лот
    есть только в ленте сервера) - из задания;
  - у машины из задания в листе уже есть годная оценка (feed_build.autoru_valid) - форма не нужна, оценка
    уходит серверу как есть (так на сервер попадают и оценки по госномеру, сделанные до шага 4);
  - кандидаты листа (старое правило), о которых сервер не просил, оцениваются тоже: лента в приложении пока
    с ПК, и без оценки они бы остались. Их число - мера расхождения лент (печатается).
Одна машина - одна оценка на все её строки (раньше каждая строка листа оценивалась отдельно). Сервер не
ответил - шаг работает по листу, как без флага (automation.alert).

Вручную, без браузера и без записи в лист:
  python estimate_tasks.py          - план: задания сервера против кандидатов листа
  python estimate_tasks.py --sync   - то же и отдать серверу оценки, которые уже есть в листе
"""
import collections
import datetime
import sys
import time

import requests

import automation
import feed_build
import lot_metrics
import vin_cache

BATCH = 500
TIMEOUT = 300
# что из строки листа - оценка (то, что пишет шаг оценки; марка и модель - тоже оттуда)
ESTIMATE_FIELDS = ["estimated_mileage"] + vin_cache.AUTORU_FIELDS


def fetch():
    """Задания сервера: [{key, vin, plate, lot_ids, year, mileage_km, title, deadline, reason}]."""
    url, headers = vin_cache._server()
    last = None
    for attempt in range(3):
        try:
            resp = requests.get(f"{url}/api/work/estimates", headers=headers, timeout=TIMEOUT)
            resp.raise_for_status()
            return resp.json()["tasks"]
        except (requests.RequestException, ValueError, KeyError) as e:
            last = e
            if attempt < 2:
                print(f"  Задания на оценку: сервер не ответил ({str(e)[:100]}), повтор через 30 с")
                time.sleep(30)
    raise RuntimeError(f"сервер не отдал задания на оценку: {str(last)[:150]}")


def send(results):
    """[{key, fields, lot_id}] -> сколько принято сервером ({cars: [...], plates: [...], skipped})."""
    if not results:
        return {}
    url, headers = vin_cache._server()
    total = collections.Counter()
    for i in range(0, len(results), BATCH):
        resp = vin_cache._post_retry(f"{url}/api/work/estimates", headers, {"results": results[i:i + BATCH]},
                                     timeout=TIMEOUT)
        res = resp.json()
        for name in ("cars", "plates"):
            added, changed, skipped = res.get(name) or (0, 0, 0)
            total[f"{name}_added"] += added
            total[f"{name}_changed"] += changed
            total["skipped"] += skipped
        total["skipped"] += res.get("skipped") or 0
    return dict(total)


def estimate_of(row):
    """Строка листа (dict) -> {поле оценки: значение} без пустых."""
    return {f: row[f] for f in ESTIMATE_FIELDS if str(row.get(f) or "").strip()}


def plan(server_tasks, sheet_rows, candidates, now=None):
    """Что оценивать в этом прогоне. server_tasks - fetch(); sheet_rows - [(номер строки, dict)] всего листа
    среза; candidates - номера строк-кандидатов по старому правилу (в порядке листа). -> {"jobs": [{key,
    rows: [номер строки], year, mileage_km, title, lot_ids, source: server | sheet}], "sync": [результат для
    send], "stats": Counter, "sheet_only": [(key, title)]}."""
    now = now or datetime.datetime.now()
    by_key = collections.defaultdict(list)
    rows_by_num = {}
    for num, row in sheet_rows:
        rows_by_num[num] = row
        if str(row.get("lot_kind") or "").strip() == lot_metrics.LOT_MULTILOT:
            continue  # мультилот не оценивается: оценка одной машины в его строку не пишется
        key = feed_build.estimate_key(row)
        if key:
            by_key[key].append((num, row))
    jobs, sync, seen = [], [], set()
    stats = collections.Counter()
    for task in server_tasks:
        key = task["key"]
        if key in seen:
            continue
        seen.add(key)
        stats[f"server_{task.get('reason') or 'new'}"] += 1
        rows = by_key.get(key, [])
        have = next((r for _, r in rows if feed_build.autoru_valid(r, now)), None)
        if have is not None:
            sync.append({"key": key, "fields": estimate_of(have), "lot_id": (task.get("lot_ids") or [""])[0]})
            stats["sync"] += 1
            continue
        first = rows[0][1] if rows else {}
        stats["server_in_sheet" if rows else "server_only"] += 1
        jobs.append({"key": key, "rows": [n for n, _ in rows], "source": "server",
                     "year": str(first.get("year") or "").strip() or task.get("year") or "",
                     "mileage_km": str(first.get("mileage_km") or "").strip() or task.get("mileage_km") or "",
                     "title": str(first.get("title") or "") or task.get("title") or "",
                     "lot_ids": list(task.get("lot_ids") or [])})
    sheet_only, cand = [], set(candidates)
    for num in candidates:
        row = rows_by_num[num]
        key = feed_build.estimate_key(row)
        if not key or key in seen:
            continue
        seen.add(key)
        rows = [n for n, r in by_key.get(key, []) if n in cand]
        stats["sheet_only"] += 1
        sheet_only.append((key, str(row.get("title") or "")[:60]))
        jobs.append({"key": key, "rows": rows or [num], "source": "sheet",
                     "year": str(row.get("year") or "").strip(), "mileage_km": str(row.get("mileage_km") or "").strip(),
                     "title": str(row.get("title") or ""), "lot_ids": []})
    return {"jobs": jobs, "sync": sync, "stats": stats, "sheet_only": sheet_only}


def describe(p, n_candidates):
    s = p["stats"]
    return (f"Задания сервера: {s['server_new'] + s['server_expired']} машин (без оценки {s['server_new']}, "
            f"устарела {s['server_expired']}); оценка уже есть в листе - отдать серверу: {s['sync']}; в листе "
            f"есть: {s['server_in_sheet']}, только у сервера: {s['server_only']}. Кандидатов листа "
            f"{n_candidates}, из них сервер не просил: {s['sheet_only']} машин.")


def sync_now(p):
    """Отдать серверу оценки, которые уже есть в листе (plan["sync"]). Сбой - alert, шаг продолжается."""
    if not p["sync"]:
        return
    try:
        res = send(p["sync"])
        print(f"  Оценки из листа - серверу: {len(p['sync'])} ({res})")
    except Exception as e:  # noqa: BLE001 - не отдали сейчас, отдадим в следующий прогон
        automation.alert(f"Оценка: не удалось отдать серверу {len(p['sync'])} оценок из листа ({str(e)[:150]}).")


def _sheet():
    """Лист среза для ручной проверки (только чтение): -> (header, [(номер строки, list)])."""
    import gspread
    from google.oauth2.service_account import Credentials

    import config
    import evaluate_autoru_browser as ev
    creds = Credentials.from_service_account_file(config.SERVICE_ACCOUNT_FILE, scopes=ev.SCOPES)
    values = gspread.authorize(creds).open_by_key(config.SPREADSHEET_ID).worksheet(ev.SHEET_NAME).get_all_values()
    header = values[0]
    return header, [(i, row + [""] * (len(header) - len(row))) for i, row in enumerate(values[1:], start=2)]


def main(do_sync=False):
    import evaluate_autoru_browser as ev
    header, rows = _sheet()
    col = {name: idx for idx, name in enumerate(header)}
    missing = [c for c in ev.NEW_COLUMNS if c not in col]
    if missing:
        sys.exit(f"В листе нет колонок {missing} - сначала обычный прогон шага оценки.")
    candidates = [num for num, row in rows if ev._candidate_key(row, col)]
    tasks = fetch()
    p = plan(tasks, [(num, dict(zip(header, row))) for num, row in rows], candidates)
    print(describe(p, len(candidates)))
    for job in p["jobs"][:15]:
        print(f"  {job['source']:6} {job['key']:17} строк листа {len(job['rows'])} год {job['year'] or '-':4} "
              f"пробег {job['mileage_km'] or '-':>7} | {job['title'][:60]}")
    if p["sheet_only"]:
        print("Сервер не просил (первые 15):")
        for key, title in p["sheet_only"][:15]:
            print(f"  {key:17} {title}")
    if do_sync:
        sync_now(p)
    elif p["sync"]:
        print(f"(--sync отдаст серверу {len(p['sync'])} оценок из листа)")


if __name__ == "__main__":
    main(do_sync="--sync" in sys.argv)
