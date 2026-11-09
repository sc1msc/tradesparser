# -*- coding: utf-8 -*-
"""
Платные запросы TRONK через сервер мини-аппа (с 09.11.2026, шаг 3 переезда сбора в базу сервера, TODO.md).

Зачем. TRONK в каждый момент оплачивает только одна сторона. С config.TRONK_ON_SERVER ключ, лимиты, месячный
бюджет и учёт трат - на сервере (miniapp/backend/app/tronk.py), а шаги ПК (fill_missing_mileage.py - пробег,
fill_dtp.py - ДТП) только выбирают VIN и отдают их серверу. Сервер сначала смотрит справочник по VIN (cars):
что уже куплено, отдаёт бесплатно.

Пачками по BATCH VIN: запрос к TRONK - 1-2 с, пачка укладывается в минуту. Обрыв или таймаут - повтор той же
пачки (vin_cache._post_retry: 5, 30, 60 с): что сервер успел купить, уже лежит в cars и второй раз не
оплачивается. Ошибка после повторов - automation.alert и стоп шага (остальные VIN - в следующий прогон).
"""
import automation
import vin_cache

BATCH = 20
# пачка ждёт и чужую пачку (сервер платит по одной за раз) - с запасом
TIMEOUT = 600
KINDS = {"mileage": "пробег", "dtp": "ДТП"}


def buy(kind, vins):
    """kind - "mileage" | "dtp". -> {cars: {vin: строка справочника}, errors: {vin: статус}, deferred: [vin],
    paid: N, spent: руб.}. Уведомления о бюджете и сбоях - automation.alert (одно сообщение в конце прогона)."""
    out = {"cars": {}, "errors": {}, "deferred": [], "paid": 0, "spent": 0.0}
    url, headers = vin_cache._server()
    vins = list(dict.fromkeys(vin_cache.norm_vin(v) for v in vins if v))
    stop = ""
    for i in range(0, len(vins), BATCH):
        chunk = vins[i:i + BATCH]
        if stop:
            out["deferred"] += chunk
            continue
        try:
            resp = vin_cache._post_retry(f"{url}/api/tronk/{kind}", headers, {"vins": chunk}, timeout=TIMEOUT)
            res = resp.json()
        except Exception as e:  # noqa: BLE001 - сервер не ответил: стоп шага, VIN - в следующий прогон
            automation.alert(f"TRONK {KINDS[kind]} через сервер: сервер не ответил ({str(e)[:150]}). Оплачено в "
                             f"этом прогоне: {out['paid']}; {len(vins) - i} VIN - в следующий прогон. Если "
                             f"повторяется - config.TRONK_ON_SERVER = False.")
            out["deferred"] += chunk
            stop = "server"
            continue
        out["cars"].update(res.get("cars") or {})
        out["errors"].update(res.get("errors") or {})
        out["deferred"] += res.get("deferred") or []
        out["paid"] += res.get("paid") or 0
        out["spent"] += res.get("spent") or 0.0
        print(f"  [{min(i + BATCH, len(vins))}/{len(vins)}] оплачено {res.get('paid') or 0}, "
              f"из справочника {res.get('known') or 0}, ошибок {len(res.get('errors') or {})}")
        if res.get("stop"):  # лимит дня, бюджет месяца или ошибки TRONK подряд - сервер дальше не платит
            stop = res["stop"]
            automation.alert(f"TRONK {KINDS[kind]} (сервер): {res.get('stop_text') or stop}. Отложено VIN: "
                             f"{len(vins) - i - len(chunk) + len(res.get('deferred') or [])}.")
    return out
