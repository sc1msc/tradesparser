# -*- coding: utf-8 -*-
r"""
Лист lots и база сервера: перенос и сверка (шаг 2 переезда сбора данных в базу сервера, TODO.md,
«Сбор данных - прямо в базу сервера»). С 05.11.2026 сервер собирает лоты агрегатора и сам
(miniapp/backend/app/agg_collect.py) - пока в тени, в таблицу source_lots; ПК работает, как раньше.

    python source_sync.py --to-server   -> перенос на сервер: лист lots (только чтение), повторы
                                           etp_duplicates.json, кэш карточек miniapp_details_cache.json
    python source_sync.py --check       -> сверка: что нашёл сервер и чего нет в листе, и наоборот
          [--grace-hours 8] [--max-diff 1]
    --api http://127.0.0.1:8000 --token dev  -> локальный сервер (miniapp/run_local.py) вместо боевого

Перенос - один раз, до первого прохода сервера: без него сервер принял бы за новые все ~2000 лотов поиска
(и сам не начнёт, agg_collect.run_pass). После первого прохода перенос отказывается (--force - всё равно):
строки, перенесённые позже, сверка считала бы найденными сервером, и расхождения не было бы видно. Строки,
которые нашёл сервер, перенос не трогает, перенесённые раньше - заменяет свежими из листа.

Сверка - только лоты, появившиеся после первого прохода сервера (first_pass_at): старое у обоих одно и то же
(перенос). «Только на ПК» - лот в листе (или в повторах ПК), которого сервер не знает; «только на сервере» -
строка, найденная сервером (не повтор), которой нет ни в листе, ни в повторах ПК. Лоты моложе --grace-hours
не считаются: сервер ходит в 06, 13 и 19, ПК - в 07, и свежий лот одна сторона видит раньше другой. Лоты
сервера с давно прошедшим сроком тоже не считаются - ПК удаляет их из листа (EXPIRED_LOT_DAYS). У общих лотов
сравниваются поля (название, VIN, номер, цены, форма торгов, площадка, сроки, описание) и подробности
(число фото и этапов графика). --max-diff N - код выхода 1, если расходится больше N% лотов.
"""
import argparse
import datetime
import sys

import requests

import config
import etp_lots
import export_to_miniapp
import main
import sheets_writer

BATCH = 500
EXAMPLES = 8
# Поля, которые сверяются у лотов, найденных обеими сторонами. applications_end - только у аукционов: у
# публичного предложения ПК обновляет срок перепроверкой, а у сервера он - с первого чтения карточки.
FIELDS = ("title", "vin", "plate", "price_start", "trade_kind", "platform", "region", "applications_start",
          "bidding_start", "url", "etp_url")


API = {"url": None, "token": None}  # --api / --token: локальный сервер для проверки


def _api():
    api_url = (API["url"] or config.MINIAPP_API_URL or "").rstrip("/")
    token = API["token"] or config.MINIAPP_IMPORT_TOKEN
    if not api_url or not token:
        sys.exit("Нет MINIAPP_API_URL / MINIAPP_IMPORT_TOKEN в local_secrets.py")
    return api_url, {"X-Import-Token": token}


def _row_data(row):
    """Строка листа -> данные для сервера: без пустых ячеек, числа - числами."""
    out = {}
    for k, v in row.items():
        if not k or v in (None, ""):
            continue
        out[k] = sheets_writer.to_number(v) if k in sheets_writer.NUMERIC_COLUMNS else v
    return out


def to_server(force=False):
    api_url, headers = _api()
    resp = requests.get(f"{api_url}/api/source-lots", headers=headers, timeout=180)
    resp.raise_for_status()
    first = (resp.json().get("collect") or {}).get("first_pass_at")
    if first and not force:
        sys.exit(f"Сервер уже собирает сам (первый проход {first}): перенос сейчас спрятал бы расхождения от "
                 f"сверки. Если всё же нужно - --force.")
    print("Читаю лист lots (только чтение)...")
    rows = export_to_miniapp.read_sheet(config.WORKSHEET_NAME)
    cache = export_to_miniapp._load_cache()
    dups = main._load_etp_duplicates()
    items, sheet_ids, bad = [], set(), 0
    for r in rows:
        lot_id = str(r.get("lot_id") or "").strip()
        if not lot_id.isdigit():
            bad += 1
            continue
        sheet_ids.add(lot_id)
        items.append({"lot_id": lot_id, "source": "etp" if etp_lots.is_etp_lot_id(lot_id) else "aggregator",
                      "data": _row_data(r), "details": cache.get(lot_id)})
    for agg_id, etp_id in dups.items():
        if str(agg_id) not in sheet_ids:
            items.append({"lot_id": str(agg_id), "source": "aggregator", "data": {}, "details": cache.get(str(agg_id)),
                          "dup_of": str(etp_id)})
    print(f"  строк листа: {len(sheet_ids)} (без номера: {bad}), повторов: {len(items) - len(sheet_ids)}, "
          f"с подробностями из кэша: {sum(1 for it in items if it['details'])}")
    total = {}
    for i in range(0, len(items), BATCH):
        resp = requests.post(f"{api_url}/api/source-lots", json={"lots": items[i:i + BATCH]}, headers=headers,
                             timeout=180)
        resp.raise_for_status()
        for k, v in resp.json().items():
            total[k] = total.get(k, 0) + v
        print(f"  отправлено {min(i + BATCH, len(items))} из {len(items)}: {resp.json()}")
    print(f"Итого: {total}")


def _norm(field, value):
    if value in (None, ""):
        return None
    if field in ("price_start", "price_current"):
        n = sheets_writer.to_number(value)
        return int(round(n)) if isinstance(n, (int, float)) else str(value).strip()
    if field in ("url", "etp_url"):
        return str(value).strip().rstrip("/")
    return " ".join(str(value).split())


def _ts(value):
    try:
        t = datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if t.tzinfo:  # сервер пишет Москву с поясом - к наивному московскому, как scraped_at листа
        t = t.astimezone(datetime.timezone(datetime.timedelta(hours=3))).replace(tzinfo=None)
    return t


def _deadline_passed(value, now):
    try:
        end = datetime.datetime.strptime(str(value)[:19], etp_lots.DATE_FORMAT)
    except ValueError:
        return False
    return end < now - datetime.timedelta(days=config.EXPIRED_LOT_DAYS)


def _show(title, ids, describe):
    print(f"\n{title}: {len(ids)}")
    for lot_id in sorted(ids)[:EXAMPLES]:
        print(f"  {lot_id}: {describe(lot_id)}")
    if len(ids) > EXAMPLES:
        print(f"  ... ещё {len(ids) - EXAMPLES}")


def check(grace_hours=8, max_diff=None):
    api_url, headers = _api()
    resp = requests.get(f"{api_url}/api/source-lots", headers=headers, timeout=180)
    resp.raise_for_status()
    answer = resp.json()
    server = {it["lot_id"]: it for it in answer["lots"]}
    collect = answer.get("collect") or {}
    print(f"На сервере: {len(server)} листингов {answer.get('counts')}; сбор агрегатора: "
          f"{'включён' if collect.get('enabled') else 'выключен (только вручную)'}, первый проход "
          f"{collect.get('first_pass_at') or '-'}")
    last = collect.get("last_pass")
    if last:
        print(f"  последний проход {last.get('at')}: новых {last.get('new', 0)}, повторов {last.get('dup', 0)}, "
              f"с прошедшим сроком {last.get('expired', 0)}, страниц {last.get('pages')}+{last.get('extra_pages')}, "
              f"с площадок {last.get('etp')}, подробности {last.get('details')}, {last.get('minutes')} мин"
              + (f", новых лотов нет {last['no_new_days']} дн." if last.get("no_new_days") else "")
              + (f", ошибка: {last['error']}" if last.get("error") else ""))
    t0 = _ts(collect.get("first_pass_at"))
    if not t0:
        print("Сервер ещё не делал проходов - сверять нечего.")
        return 0

    rows = export_to_miniapp.read_sheet(config.WORKSHEET_NAME)
    pc = {str(r.get("lot_id")).strip(): r for r in rows if str(r.get("lot_id") or "").strip().isdigit()}
    dups = {str(k): str(v) for k, v in main._load_etp_duplicates().items()}
    cache = export_to_miniapp._load_cache()
    pc_known = set(pc) | set(dups)
    now = datetime.datetime.now()
    ripe = now - datetime.timedelta(hours=grace_hours)

    pc_new = {i for i, r in pc.items() if (_ts(r.get("scraped_at")) or t0) >= t0}
    pc_new_dups = {a for a in dups if a not in server or server[a]["found_by"] == "server"} - set(pc)
    srv_new = {i for i, it in server.items() if it["found_by"] == "server"}
    srv_rows = {i for i in srv_new if not server[i].get("dup_of")}

    only_pc = {i for i in pc_new if i not in server and (_ts(pc[i].get("scraped_at")) or now) <= ripe}
    only_pc_dups = {a for a in pc_new_dups if a not in server}
    only_srv = {i for i in srv_rows if i not in pc_known and (_ts(server[i]["first_seen_at"]) or now) <= ripe
                and not _deadline_passed(server[i].get("applications_end"), now)}
    base = len(pc_new | srv_rows) or 1
    diff = (len(only_pc) + len(only_srv)) / base * 100

    print(f"\nПосле первого прохода сервера ({t0:%d.%m %H:%M}): на ПК новых строк {len(pc_new)} и повторов "
          f"{len(pc_new_dups)}; на сервере новых строк {len(srv_rows)} и повторов {len(srv_new) - len(srv_rows)}")
    _show("Только на ПК (сервер не нашёл)", only_pc,
          lambda i: f"{(pc[i].get('title') or '')[:80]} (занесён {pc[i].get('scraped_at')})")
    if only_pc_dups:
        _show("Повторы ПК (лот агрегатора уже с площадки), которых сервер не знает", only_pc_dups,
              lambda i: f"повтор лота {dups[i]}")
    _show("Только на сервере (нет ни в листе, ни в повторах ПК)", only_srv,
          lambda i: f"{(server[i].get('title') or '')[:80]} (найден {server[i]['first_seen_at']})")

    # поля и подробности у лотов, которые нашли обе стороны
    common = [i for i in srv_rows if i in pc]
    mismatch = {f: [] for f in FIELDS + ("applications_end", "description", "photos", "periods")}
    for i in common:
        s, p = server[i], pc[i]
        for f in FIELDS:
            if _norm(f, s.get(f)) != _norm(f, p.get(f)):
                mismatch[f].append(i)
        if not (p.get("bidding_periods") or "").strip() and _norm("d", s.get("applications_end")) != _norm(
                "d", p.get("applications_end")):
            mismatch["applications_end"].append(i)
        if s.get("description_key") != _desc_key(p.get("description")):
            mismatch["description"].append(i)
        sd, pd = s.get("details"), cache.get(i)
        if sd and pd:
            if sd["photos"] != len(pd.get("photos") or []):
                mismatch["photos"].append(i)
            if sd["periods"] != len(pd.get("periods") or []):
                mismatch["periods"].append(i)
    print(f"\nОбщих лотов (нашли обе стороны): {len(common)}, с подробностями у сервера: "
          f"{sum(1 for i in common if server[i].get('details'))}")
    for f, ids in mismatch.items():
        if ids:
            print(f"  {f}: расходится у {len(ids)}, например {', '.join(sorted(ids)[:5])}")
    if not any(mismatch.values()):
        print("  поля и подробности совпадают у всех")
    _check_details(server, pc, cache)
    print(f"\nРасхождение по составу: {len(only_pc) + len(only_srv)} из {base} ({diff:.1f}%)")
    if max_diff is not None and diff > max_diff:
        return 1
    return 0


def _check_details(server, pc, cache):
    """Подробности у всех лотов листа, которые знает и сервер (с 05.11.2026 сервер перечитывает их сам):
    призраки и фото агрегатора лотам с площадок без фото - как у выгрузки ПК."""
    both = [i for i in pc if i in server and not server[i].get("dup_of")]
    pc_ghosts = {i for i in both if export_to_miniapp.is_ghost(cache.get(i))}
    srv_ghosts = {i for i in both if (server[i].get("details") or {}).get("ghost")}
    print(f"\nПризраки (лот пропал с агрегатора): на ПК {len(pc_ghosts)}, на сервере {len(srv_ghosts)}"
          + (f"; только на ПК: {', '.join(sorted(pc_ghosts - srv_ghosts)[:8])}" if pc_ghosts - srv_ghosts else "")
          + (f"; только на сервере: {', '.join(sorted(srv_ghosts - pc_ghosts)[:8])}" if srv_ghosts - pc_ghosts else ""))
    etp = [i for i in both if server[i].get("source") == "etp"]
    pc_borrowed = {i for i in etp if (cache.get(i) or {}).get("photos_from") == "aggregator"}
    srv_borrowed = {i for i in etp if (server[i].get("details") or {}).get("photos_from") == "aggregator"}
    print(f"Фото агрегатора лотам с площадок без фото: на ПК {len(pc_borrowed)}, на сервере {len(srv_borrowed)}"
          + (f"; только на ПК {len(pc_borrowed - srv_borrowed)}, например "
             f"{', '.join(sorted(pc_borrowed - srv_borrowed)[:5])}" if pc_borrowed - srv_borrowed else ""))


def _desc_key(text):
    import hashlib
    return hashlib.sha1(" ".join(str(text or "").split()).encode("utf-8")).hexdigest()[:12] if text else ""


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to-server", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--grace-hours", type=float, default=8)
    ap.add_argument("--max-diff", type=float)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--api")
    ap.add_argument("--token")
    args = ap.parse_args()
    API.update(url=args.api, token=args.token)
    if args.to_server:
        to_server(args.force)
    elif args.check:
        sys.exit(check(args.grace_hours, args.max_diff))
    else:
        ap.print_help()
