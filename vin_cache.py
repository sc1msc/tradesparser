# -*- coding: utf-8 -*-
r"""
Справочник по VIN (лист "vin_cache") - купленные и посчитанные данные о
МАШИНЕ, которые не должны пропадать вместе с ЛОТОМ.

Зачем. Лот живёт в таблице недолго: строка в "lots" удаляется через
EXPIRED_LOT_DAYS после окончательного дедлайна (вместе с пробегом TRONK,
за который заплатили), а оценка Авто.ру живёт только в
"lots_current_month" и пропадает, как только лот выпал из окна среза (60 дней,
до 03.11.2026 - 30). Машина же возвращается: торги не состоялись - её выставляют снова
(новым лотом, дешевле), плюс одни и те же торги публикуются параллельно
на нескольких площадках. Без справочника каждое такое появление - новый
платный запрос TRONK и новая оценка в браузере.

Что хранится (строка на VIN):
  - пробег TRONK: mileage_probeg_status/km/date/source/checked_at -
    действует бессрочно (пересчёт показания на сегодня делает
    fill_missing_mileage.py при копировании);
  - оценка Авто.ру: autoru_* и estimated_mileage - действует
    config.AUTORU_ESTIMATE_TTL_DAYS дней (рынок меняется), потом лот
    оценивается заново;
  - ДТП TRONK (с 19.10.2026): dtp_status/count/accidents/as_of/checked_at -
    действует config.DTP_TTL_DAYS дней (у машины могут появиться новые записи).

Кто пишет и читает:
  - fill_missing_mileage.py (шаг 2): перед платным запросом ищет VIN здесь;
    после запроса - пишет сюда. Купленное раньше, но ещё не попавшее в
    справочник (строки "lots" до появления справочника), подбирает сам
    (absorb_mileage);
  - build_lots_current_month.py (шаг 4): подставляет в срез свежие оценки
    Авто.ру отсюда, а оценки, которые есть только в старой версии среза,
    сначала сохраняет сюда (absorb_autoru) - до пересборки;
  - evaluate_autoru_browser.py (шаг 5): после оценки пишет сюда;
  - fill_dtp.py (шаг 7): ДТП по VIN - запрашивает только VIN без свежего
    результата здесь, пишет сюда; export_to_miniapp.py (шаг 8) читает ДТП
    отсюда для мини-аппа.

Запись - пачкой (flush): квота Google - около 60 запросов записи в минуту,
а запись в справочник по одной строке удвоила бы число запросов шагов 2 и 5.

Где хранится (с 04.11.2026, шаг 1 переезда сбора в базу сервера - TODO.md): config.VIN_STORE.
  "sheet"  - лист vin_cache, как раньше;
  "server" - база сервера (miniapp/backend/app/cars.py, GET/POST /api/cars с ключом импорта): читаем
             оттуда, пишем туда и, пока config.VIN_STORE_MIRROR_SHEET, копией в лист (неделя двойной
             записи - на случай отката). Сервер не ответил при чтении - читаем лист (он полный, пока идёт
             копия) и сообщаем. Запись на сервер - с повторами (SERVER_RETRY_PAUSES: обрыв, таймаут, 5xx).
             Не ответил и после них (ревью 09.11.2026: до этого один таймаут ронял шаг 2, 4 или 5, а с ним
             оценку, ДТП и выгрузку - лента в тот день не обновлялась) - шаг НЕ падает: тревога, строки
             пишутся в лист (копию) и в очередь PENDING_FILE на ПК, до конца прогона сервер больше не
             дёргаем; следующий прогон досылает очередь первым делом. Сбой одной только копии в лист шаг
             не роняет.
Интерфейс VinCache от места хранения не зависит - шаги 2, 4, 5, 7 не меняются.

Разовый перенос уже купленного (при первом запуске):
  python vin_cache.py --backfill   (сначала печатает, что перенесёт)
Перенос листа в базу сервера и сверка (перед переключением VIN_STORE на "server"):
  python vin_cache.py --to-server  (переносит, потом сверяет каждую строку)
  python vin_cache.py --check      (только сверка листа и сервера)
"""
import datetime
import json
import os
import sys
import time

import gspread
import requests

import config
import sheets_writer

SHEET_NAME = "vin_cache"
SERVER_BATCH = 1000   # VIN за один POST /api/cars (сервер принимает до 5000)
SERVER_RETRY_PAUSES = (5, 30, 60)  # повторы записи на сервер (как sheets_writer.WRITE_RETRY_PAUSES у Google)
# Строки, не ушедшие на сервер, - дошлются следующим прогоном (в git не хранится, .gitignore)
PENDING_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vin_cache_pending.json")

MILEAGE_FIELDS = [
    "mileage_probeg_status", "mileage_probeg_km", "mileage_probeg_date",
    "mileage_probeg_source", "mileage_probeg_checked_at",
]
AUTORU_FIELDS = [
    "estimated_mileage",
    "autoru_price_low", "autoru_price_high",
    "autoru_tradein_low", "autoru_tradein_high",
    "autoru_uncertainty_percent", "autoru_mark", "autoru_model",
    "autoru_year", "autoru_owners_count", "autoru_accuracy_note",
    "autoru_status", "autoru_checked_at",
]
# Характеристики модификации от Авто.ру (autoru_valuation.parse_specs, с 13.10.2026):
# хранятся вместе с оценкой и живут столько же - при переоценке обновляются.
AUTORU_SPEC_FIELDS = [
    "autoru_engine_type", "autoru_displacement", "autoru_power",
    "autoru_drive", "autoru_transmission", "autoru_modification",
    # кузов (autoru_valuation.parse_body, с 24.10.2026): код Авто.ру и подпись «Внедорожник 5 дв.»
    "autoru_body_type", "autoru_body",
]
AUTORU_FIELDS = AUTORU_FIELDS + AUTORU_SPEC_FIELDS
# С этого дня оценка сохраняется вместе с характеристиками; более ранняя без них - устаревшая (autoru()).
SPECS_SINCE = datetime.datetime(2026, 10, 13)
# ДТП TRONK (fill_dtp.py, с 19.10.2026): статус ok / no_data / error: ..., число ДТП, список ДТП
# компактным JSON (tronk_dtp.parse), дата данных TRONK, когда спрашивали.
DTP_FIELDS = ["dtp_status", "dtp_count", "dtp_accidents", "dtp_as_of", "dtp_checked_at"]
HEADER = ["vin"] + MILEAGE_FIELDS + AUTORU_FIELDS + DTP_FIELDS + ["updated_at"]

# Результат TRONK, который повторять не нужно (см. fill_missing_mileage.SKIP_STATUSES).
MILEAGE_FINAL = {"ok", "no_data", "suspicious"}
# Оценка Авто.ру, которую можно переиспользовать (ошибки и no_mileage - нет).
# no_price - Авто.ру не знает машину (грузовик, автобус, спецтехника, американский
# рынок): ответ без цены. Повторять каждый день бессмысленно - как и ok/ambiguous,
# переоценивается по истечении AUTORU_ESTIMATE_TTL_DAYS. Если Авто.ру машину не опознал совсем (нет и
# марки), - раньше, через config.AUTORU_UNKNOWN_TTL_DAYS (VinCache.autoru).
AUTORU_FINAL = {"ok", "ambiguous", "no_price"}
# ДТП: ответ, который не нужно повторять до DTP_TTL_DAYS (ошибки - повторяются).
DTP_FINAL = {"ok", "no_data"}

FLUSH_EVERY = 25


def norm_vin(value):
    return (value or "").strip().upper()


def _parse_dt(value):
    try:
        return datetime.datetime.fromisoformat(str(value).strip()[:19])
    except ValueError:
        return None


def _retry_quota(call, attempts=4):
    """Запрос к Google с повтором при 429 - квота на запись (~60 запросов в
    минуту на пользователя): ждём минуту и повторяем."""
    for attempt in range(attempts):
        try:
            return call()
        except gspread.exceptions.APIError as e:
            if "429" not in str(e) or attempt == attempts - 1:
                raise
            print("  Google: лимит запросов в минуту, жду 60 с и повторяю...")
            time.sleep(60)


def _server():
    url = (config.MINIAPP_API_URL or "").rstrip("/")
    if not url or not config.MINIAPP_IMPORT_TOKEN:
        raise RuntimeError("нет MINIAPP_API_URL / MINIAPP_IMPORT_TOKEN в local_secrets.py")
    return url, {"X-Import-Token": config.MINIAPP_IMPORT_TOKEN}


def server_load():
    """Справочник из базы сервера: {vin: {поле: значение}}. Значения - строками, как их отдаёт лист
    (get_all_values): весь код справочника рассчитан на строки."""
    url, headers = _server()
    resp = requests.get(f"{url}/api/cars", headers=headers, timeout=120)
    resp.raise_for_status()
    out = {}
    for vin, rec in resp.json()["cars"].items():
        vin = norm_vin(vin)
        out[vin] = {"vin": vin, **{k: "" if v is None else str(v) for k, v in rec.items()}}
    return out


def _post_retry(url, headers, payload, sleep=time.sleep, timeout=120):
    """POST с повторами: обрыв, таймаут и 5xx (сервер перезапускается при выкладке ~15 с) - ещё раз через 5, 30,
    60 с; 4xx (неверный ключ, слишком большая пачка) - сразу ошибка, повтор не поможет."""
    for attempt in range(len(SERVER_RETRY_PAUSES) + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
            if resp.status_code < 500:
                resp.raise_for_status()
                return resp
            error = requests.HTTPError(f"{resp.status_code} {resp.text[:100]}", response=resp)
        except (requests.ConnectionError, requests.Timeout) as e:
            error = e
        if attempt == len(SERVER_RETRY_PAUSES):
            raise error
        print(f"  справочник: сервер не принял запись ({type(error).__name__}), повтор через "
              f"{SERVER_RETRY_PAUSES[attempt]} с...")
        sleep(SERVER_RETRY_PAUSES[attempt])


def server_save(recs, sleep=time.sleep):
    """{vin: строка справочника} - в базу сервера, пачками, с повторами. Ошибка после повторов - исключение."""
    url, headers = _server()
    items = list(recs.items())
    for i in range(0, len(items), SERVER_BATCH):
        _post_retry(f"{url}/api/cars", headers, {"cars": dict(items[i:i + SERVER_BATCH])}, sleep)


def _load_pending():
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_pending(recs):
    """Дописать строки в очередь на сервер (свежая версия строки VIN заменяет прежнюю)."""
    pending = _load_pending()
    pending.update(recs)
    tmp = PENDING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False)
    os.replace(tmp, PENDING_FILE)


class VinCache:
    def __init__(self, spreadsheet, store=None):
        self.server = (store or config.VIN_STORE) == "server"
        self.mirror = not self.server or config.VIN_STORE_MIRROR_SHEET
        try:
            self.ws = spreadsheet.worksheet(SHEET_NAME)
        except gspread.WorksheetNotFound:
            self.ws = spreadsheet.add_worksheet(title=SHEET_NAME, rows=1000, cols=len(HEADER))
            self.ws.update(range_name="A1", values=[HEADER])
        values = self.ws.get_all_values()
        self.header = values[0] if values and values[0] else []
        missing = [c for c in HEADER if c not in self.header]
        if missing:  # новые поля справочника - дописываем в шапку
            self.header = self.header + missing
            if len(self.header) > self.ws.col_count:
                self.ws.add_cols(len(self.header) - self.ws.col_count)
            self.ws.update(range_name="A1", values=[self.header])
        self.rows = {}      # vin -> {поле: значение}
        self.row_num = {}   # vin -> номер строки в листе
        for i, row in enumerate(values[1:], start=2):
            rec = dict(zip(self.header, row + [""] * (len(self.header) - len(row))))
            vin = norm_vin(rec.get("vin"))
            if vin:
                self.rows[vin] = rec
                self.row_num[vin] = i
        self.next_row = len(values) + 1 if values else 2
        self._dirty = set()
        self.server_down = False  # сервер не ответил в этом прогоне - пишем в лист и в очередь PENDING_FILE
        if self.server:
            try:
                sheet_count = sum(len(v) == 17 for v in self.rows)  # без старого мусора "URL:..."
                self.rows = server_load()
                if sheet_count > len(self.rows) + 10:
                    print(f"  справочник: в листе {sheet_count} VIN, на сервере {len(self.rows)}")
            except Exception as e:
                import automation
                self.server_down = True
                automation.alert(f"Справочник по VIN: сервер не ответил ({e}) - прочитан лист vin_cache (копия), "
                                 f"новые записи - в лист и в очередь на сервер (дошлются следующим прогоном). "
                                 f"Если повторяется - config.VIN_STORE = 'sheet'.")
            else:
                self._send_pending()

    def _send_pending(self):
        """Очередь прошлого прогона (сервер тогда не ответил) - на сервер первым делом. Строки очереди новее
        серверных: они же и в памяти."""
        pending = _load_pending()
        if not pending:
            return
        try:
            server_save(pending)
        except Exception as e:  # noqa: BLE001 - не ушло снова: очередь остаётся, шаг идёт дальше
            print(f"  справочник: очередь на сервер ({len(pending)} VIN) снова не ушла: {e}")
            return
        for vin, rec in pending.items():
            self.rows[norm_vin(vin)] = rec
        os.remove(PENDING_FILE)
        print(f"  справочник: дослано на сервер из очереди прошлого прогона: {len(pending)} VIN")

    # ---------- чтение ----------

    def get(self, vin):
        return self.rows.get(norm_vin(vin))

    def mileage(self, vin):
        """Строка справочника, если пробег по этому VIN уже запрошен."""
        rec = self.get(vin)
        if rec and (rec.get("mileage_probeg_status") or "").strip() in MILEAGE_FINAL:
            return rec
        return None

    def autoru(self, vin, ttl_days, now=None):
        """Поля оценки Авто.ру, если она есть и моложе ttl_days, иначе None."""
        rec = self.get(vin)
        if not rec or (rec.get("autoru_status") or "").strip() not in AUTORU_FINAL:
            return None
        checked = _parse_dt(rec.get("autoru_checked_at"))
        if rec.get("autoru_status", "").strip() == "no_price" and not (rec.get("autoru_mark") or "").strip():
            ttl_days = min(ttl_days, config.AUTORU_UNKNOWN_TTL_DAYS)
        if checked is None or (now or datetime.datetime.now()) - checked > datetime.timedelta(days=ttl_days):
            return None
        return {f: rec.get(f, "") for f in AUTORU_FIELDS}

    @staticmethod
    def lacks_specs(estimate):
        """Оценка до SPECS_SINCE без характеристик (их тогда не сохраняли). Новый лот такую не наследует,
        а оценивается заново в шаге 5 - получит характеристики и свежую цену (build_lots_current_month;
        21.10.2026: Jetta 9100020963 пришла с ценой от 27.09 и без объёма, мощности и коробки)."""
        checked = _parse_dt(estimate.get("autoru_checked_at"))
        return (checked is not None and checked < SPECS_SINCE
                and not any(str(estimate.get(f) or "").strip() for f in AUTORU_SPEC_FIELDS))

    def dtp(self, vin, ttl_days, now=None):
        """Строка справочника, если ДТП по VIN уже запрошены и ответ моложе ttl_days, иначе None."""
        rec = self.get(vin)
        if not rec or (rec.get("dtp_status") or "").strip() not in DTP_FINAL:
            return None
        checked = _parse_dt(rec.get("dtp_checked_at"))
        if checked is None or (now or datetime.datetime.now()) - checked > datetime.timedelta(days=ttl_days):
            return None
        return rec

    # ---------- запись ----------

    def update(self, vin, fields, autoflush=True):
        """Обновляет поля VIN в памяти; на лист - при flush(). Пустые
        значения не затирают уже известные. autoflush - сбрасывать на лист
        каждые FLUSH_EVERY машин (для шагов, где запись идёт по одному лоту);
        массовый перенос (absorb_*) пишет одним flush() в конце."""
        vin = norm_vin(vin)
        if not vin:
            return
        rec = self.rows.setdefault(vin, {"vin": vin})
        changed = False
        for k, v in fields.items():
            if k not in HEADER or v is None or str(v).strip() == "":
                continue
            if str(rec.get(k, "")) != str(v):
                rec[k] = v
                changed = True
        if changed:
            rec["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
            self._dirty.add(vin)
            if autoflush and len(self._dirty) >= FLUSH_EVERY:
                self.flush()

    def flush(self):
        """Пишет изменённые строки: на сервер (VIN_STORE = "server") и/или в лист - одним batch_update
        на всё, новые строки в конец листа (лист расширяется при необходимости)."""
        if not self._dirty:
            return 0
        if self.server:
            recs = {vin: self.rows[vin] for vin in self._dirty}
            if not self.server_down:
                try:
                    server_save(recs)
                except Exception as e:  # noqa: BLE001 - после повторов: шаг не роняем (ревью 09.11.2026)
                    import automation
                    self.server_down = True
                    automation.alert(f"Справочник по VIN: сервер не принял запись и после повторов ({e}). "
                                     f"Записи - в лист vin_cache и в очередь, дошлются следующим прогоном.")
            if self.server_down:
                _save_pending(recs)
        if self.mirror or self.server_down:
            try:
                self._flush_sheet()
            except Exception as e:
                if not self.server:
                    raise
                print(f"  справочник: копия в лист vin_cache не записалась ({e}) - "
                      + ("записи в очереди на сервер" if self.server_down else "на сервере всё есть"))
        n = len(self._dirty)
        self._dirty.clear()
        return n

    def _flush_sheet(self):
        data = []
        for vin in sorted(self._dirty):
            if vin not in self.row_num:
                self.row_num[vin] = self.next_row
                self.next_row += 1
            row = [self.rows[vin].get(name, "") for name in self.header]
            sheets_writer.numify_rows(self.header, [row])
            last = gspread.utils.rowcol_to_a1(self.row_num[vin], len(self.header))
            data.append({"range": f"A{self.row_num[vin]}:{last}", "values": [row]})
        need_rows = max(self.row_num.values())
        if need_rows > self.ws.row_count:
            _retry_quota(lambda: self.ws.add_rows(max(sheets_writer.ROWS_GROW_STEP, need_rows - self.ws.row_count)))
        _retry_quota(lambda: self.ws.batch_update(data))

    # ---------- подбор уже купленного ----------

    def absorb_mileage(self, rows):
        """Строки "lots" с уже полученным ответом TRONK, которого нет в
        справочнике, - в справочник (без запросов к TRONK)."""
        n = 0
        for r in rows:
            vin = norm_vin(r.get("vin"))
            status = (r.get("mileage_probeg_status") or "").strip()
            if vin and status in MILEAGE_FINAL and not self.mileage(vin):
                self.update(vin, {f: r.get(f) for f in MILEAGE_FIELDS}, autoflush=False)
                n += 1
        return n

    def absorb_autoru(self, rows):
        """Строки среза с готовой оценкой Авто.ру - в справочник, если там
        её нет или она старше."""
        n = 0
        for r in rows:
            vin = norm_vin(r.get("vin"))
            status = (r.get("autoru_status") or "").strip()
            # только настоящий VIN: у лота без VIN срез передаёт ключ переноса "url:..."
            # (build_lots_current_month._carry_key) - до 04.11.2026 он попадал сюда мусором
            if len(vin) != 17 or status not in AUTORU_FINAL:
                continue
            have = self.get(vin) or {}
            new_dt = _parse_dt(r.get("autoru_checked_at"))
            old_dt = _parse_dt(have.get("autoru_checked_at")) if (have.get("autoru_status") or "") in AUTORU_FINAL else None
            if old_dt is None or (new_dt is not None and new_dt > old_dt):
                self.update(vin, {f: r.get(f) for f in AUTORU_FIELDS}, autoflush=False)
                n += 1
        return n


def _rows(ws):
    values = ws.get_all_values()
    if not values:
        return []
    h = values[0]
    return [dict(zip(h, r + [""] * (len(h) - len(r)))) for r in values[1:]]


def backfill():
    """Разовый перенос: пробег TRONK из "lots" и оценки Авто.ру из
    "lots_current_month" в справочник."""
    from google.oauth2.service_account import Credentials
    import config
    creds = Credentials.from_service_account_file(
        config.SERVICE_ACCOUNT_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    sh = gspread.authorize(creds).open_by_key(config.SPREADSHEET_ID)
    lots = _rows(sh.worksheet("lots"))
    cm = _rows(sh.worksheet("lots_current_month"))
    mil = sum(1 for r in lots if norm_vin(r.get("vin")) and (r.get("mileage_probeg_status") or "").strip() in MILEAGE_FINAL)
    aut = sum(1 for r in cm if norm_vin(r.get("vin")) and (r.get("autoru_status") or "").strip() in AUTORU_FINAL)
    print(f"Найдено: пробег TRONK у {mil} строк lots, оценка Авто.ру у {aut} строк lots_current_month.")
    if input("Перенести в лист vin_cache? (yes / нет): ").strip().lower() not in ("yes", "y", "да"):
        print("Отменено.")
        return
    cache = VinCache(sh)
    a = cache.absorb_mileage(lots)
    b = cache.absorb_autoru(cm)
    cache.flush()
    print(f"Готово: пробег {a} VIN, оценки Авто.ру {b} VIN. Всего в справочнике: {len(cache.rows)}.")


def _spreadsheet():
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_file(
        config.SERVICE_ACCOUNT_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return gspread.authorize(creds).open_by_key(config.SPREADSHEET_ID)


def _same(a, b):
    """Одно и то же значение в листе и на сервере: числа - по значению ("12,5" и "12.5"), остальное -
    строкой без пробелов по краям."""
    a, b = str(a or "").strip(), str(b or "").strip()
    if a == b:
        return True
    na, nb = sheets_writer.to_number(a), sheets_writer.to_number(b)
    return isinstance(na, (int, float)) and isinstance(nb, (int, float)) and abs(na - nb) < 1e-6


def compare(sheet_rows, server_rows):
    """-> (VIN только в листе, только на сервере, [(vin, поле, лист, сервер)] у общих). updated_at не
    сравниваем: сервер ставит своё время изменения."""
    sheet_rows = {v: r for v, r in sheet_rows.items() if len(v) == 17}  # старый мусор "URL:..." сервер не берёт
    only_sheet = sorted(set(sheet_rows) - set(server_rows))
    only_server = sorted(set(server_rows) - set(sheet_rows))
    diffs = []
    for vin in sorted(set(sheet_rows) & set(server_rows)):
        a, b = sheet_rows[vin], server_rows[vin]
        for f in HEADER:
            if f in ("vin", "updated_at"):
                continue
            if not _same(a.get(f), b.get(f)):
                diffs.append((vin, f, a.get(f), b.get(f)))
    return only_sheet, only_server, diffs


def check(sheet_rows=None):
    """Сверка листа vin_cache и базы сервера. -> True, если совпадают."""
    sheet_rows = sheet_rows if sheet_rows is not None else VinCache(_spreadsheet(), store="sheet").rows
    server_rows = server_load()
    only_sheet, only_server, diffs = compare(sheet_rows, server_rows)
    print(f"Лист: {sum(len(v) == 17 for v in sheet_rows)} VIN, сервер: {len(server_rows)} VIN")
    print(f"  только в листе: {len(only_sheet)} {only_sheet[:5]}")
    print(f"  только на сервере: {len(only_server)} {only_server[:5]}")
    print(f"  расходятся поля: {len(diffs)}")
    for vin, f, a, b in diffs[:15]:
        print(f"    {vin} {f}: лист {a!r}, сервер {b!r}")
    return not (only_sheet or only_server or diffs)


def to_server():
    """Перенос листа vin_cache в базу сервера (повторный запуск безопасен: пустые значения не затирают
    известные), потом сверка каждой строки."""
    cache = VinCache(_spreadsheet(), store="sheet")
    print(f"В листе {len(cache.rows)} VIN - переношу на сервер...")
    server_save(cache.rows)
    ok = check(cache.rows)
    print("Совпадает - можно ставить config.VIN_STORE = 'server'." if ok else
          "Есть расхождения - VIN_STORE не переключать, разобраться.")
    return ok


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        backfill()
    elif "--to-server" in sys.argv:
        sys.exit(0 if to_server() else 1)
    elif "--check" in sys.argv:
        sys.exit(0 if check() else 1)
    else:
        print(__doc__)
