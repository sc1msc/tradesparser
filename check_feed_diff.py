# -*- coding: utf-8 -*-
r"""
Сверка двух лент: срез ПК (лист lots_current_month) против ленты сервера (лоты базы с in_source = 1).

Зачем. С 04.11.2026 сбор данных по шагам переезжает в базу сервера (TODO.md, «Сбор данных - прямо в
базу сервера»). Пока ПК и сервер работают параллельно, каждый шаг переключаем, только когда ленты
сходятся: те же лоты и те же цены, VIN, оценки. Сейчас лента сервера - это выгрузка с ПК, поэтому
расхождение показывает только то, что не доехало (упавший прогон, отказ импорта); после переезда
сбора (шаг 2) и сборки ленты на сервере (шаг 5) - разницу двух способов собрать ленту.

    python check_feed_diff.py               -> последний снимок snapshot.py (CSV листа + база)
    python check_feed_diff.py <папка снимка>
    python check_feed_diff.py --max-diff 1  -> код выхода 1, если расходится больше 1% лотов

Только чтение. Сравнивается то, что пользователь видит в карточке: есть ли лот, текущая цена, VIN,
рыночная оценка; срок - только у аукционов (у публичного предложения в листе конец текущего этапа,
а на сервере - окончательный срок, это разные числа по замыслу).
"""
import csv
import glob
import os
import sqlite3
import sys

import etp_lots
import sheets_writer

SNAPSHOT_DIR = "snapshots"
FIELDS = ("price_current", "vin", "est_low", "est_high", "deadline")
EXAMPLES = 8


def _num(value):
    n = sheets_writer.to_number(value) if value not in (None, "") else None
    return int(round(n)) if isinstance(n, (int, float)) else None


def _lot_id(row):
    lot_id = str(row.get("lot_id") or "").strip()
    if lot_id.isdigit():
        return lot_id
    url = row.get("url") or ""
    if "/lot/" in url:
        tail = url.split("/lot/", 1)[1].split("/")[0].split("?")[0]
        if tail.isdigit():
            return tail
    return etp_lots.lot_id_from_url(url)


def pc_feed(csv_path):
    with open(csv_path, encoding="utf-8-sig") as f:
        rows = list(csv.reader(f, delimiter=";"))
    header, out = rows[0], {}
    for r in rows[1:]:
        rec = dict(zip(header, r + [""] * (len(header) - len(r))))
        lot_id = _lot_id(rec)
        if not lot_id:
            continue
        public = bool((rec.get("bidding_periods") or "").strip())
        out[str(lot_id)] = {
            "price_current": _num(rec.get("price_current")),
            "vin": (rec.get("vin") or "").strip().upper() or None,
            "est_low": _num(rec.get("autoru_price_low")),
            "est_high": _num(rec.get("autoru_price_high")),
            "deadline": None if public else (rec.get("applications_end") or "")[:10] or None,
        }
    return out


def server_feed(db_path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT lot_id, price_current, vin, autoru_price_low, autoru_price_high, "
                           "applications_end, periods FROM lots WHERE in_source = 1").fetchall()
    finally:
        con.close()
    out = {}
    for r in rows:
        public = (r["periods"] or "[]") not in ("", "[]")
        out[str(r["lot_id"])] = {
            "price_current": _num(r["price_current"]),
            "vin": (r["vin"] or "").strip().upper() or None,
            "est_low": _num(r["autoru_price_low"]),
            "est_high": _num(r["autoru_price_high"]),
            "deadline": None if public else (r["applications_end"] or "")[:10] or None,
        }
    return out


def compare(pc, server):
    """-> (только на ПК, только на сервере, {поле: [(lot_id, ПК, сервер)]})."""
    only_pc = sorted(set(pc) - set(server))
    only_server = sorted(set(server) - set(pc))
    diffs = {f: [] for f in FIELDS}
    for lot_id in sorted(set(pc) & set(server)):
        a, b = pc[lot_id], server[lot_id]
        for f in FIELDS:
            if a[f] != b[f] and not (f == "deadline" and (a[f] is None or b[f] is None)):
                diffs[f].append((lot_id, a[f], b[f]))
    return only_pc, only_server, diffs


def run(folder=None, max_diff=None):
    folder = folder or max(glob.glob(os.path.join(SNAPSHOT_DIR, "*")), default=None)
    if not folder:
        print("Нет снимка - сначала python snapshot.py")
        return 2
    pc = pc_feed(os.path.join(folder, "lots_current_month.csv"))
    server = server_feed(os.path.join(folder, "honestlot.db"))
    only_pc, only_server, diffs = compare(pc, server)
    print(f"Снимок {folder}: срез ПК {len(pc)} лотов, лента сервера {len(server)}, общих {len(set(pc) & set(server))}")
    print(f"  только на ПК: {len(only_pc)}" + (f" (например {', '.join(only_pc[:EXAMPLES])})" if only_pc else ""))
    print(f"  только на сервере: {len(only_server)}" + (f" (например {', '.join(only_server[:EXAMPLES])})" if only_server else ""))
    for f, items in diffs.items():
        if items:
            sample = "; ".join(f"{i}: {a} / {b}" for i, a, b in items[:EXAMPLES])
            print(f"  {f} расходится у {len(items)}: {sample}")
    bad = len(only_pc) + len(only_server) + len({i for items in diffs.values() for i, _, _ in items})
    share = 100 * bad / max(len(set(pc) | set(server)), 1)
    print(f"Расходятся {bad} лотов ({share:.1f}%)")
    return 1 if max_diff is not None and share > max_diff else 0


if __name__ == "__main__":
    args = sys.argv[1:]
    limit = None
    if "--max-diff" in args:
        i = args.index("--max-diff")
        limit = float(args[i + 1])
        del args[i:i + 2]
    sys.exit(run(args[0] if args else None, limit))
