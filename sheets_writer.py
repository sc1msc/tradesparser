# -*- coding: utf-8 -*-
"""
Запись данных в Google Таблицу через service account.
Использует gspread (pip install gspread google-auth).

ВАЖНО: здесь принципиально НЕ используется append_row() / автоопределение
таблицы Google Sheets API - это давало сдвиг столбцов на каждой новой строке
(известный источник путаницы: append ищет "таблицу" эвристически и может
промахнуться). Вместо этого мы сами считаем номер строки для каждого лота
и пишем явным диапазоном (например "A5") - это однозначно и предсказуемо.
"""
import datetime
import time

import gspread
import requests
from google.oauth2.service_account import Credentials

import bidding_schedule

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Порядок колонок в таблице. Если добавите новое поле - допишите сюда,
# порядок важен (соответствует порядку столбцов в самой таблице).
COLUMNS = [
    "lot_id", "url", "title", "status", "vin", "plate", "mileage_km",
    "price_start", "price_current", "currency", "region",
    "trade_kind", "platform", "applications_start", "applications_end",
    "bidding_start", "organizer_name", "organizer_phone", "organizer_email",
    "manager_name", "manager_sro", "debtor_name",
    "avito_price_low", "avito_price_high", "scraped_at",
    "tronk_price_avg", "tronk_price_min", "tronk_price_max", "tronk_mileage_avg",
    "tronk_status", "tronk_checked_at",
    "avito_year", "avito_owners", "avito_accuracy_note",
    "avito_status", "avito_checked_at",
    "tronk_marka", "tronk_model", "tronk_year",
    "autoru_price_low", "autoru_price_high", "autoru_tradein_low", "autoru_tradein_high",
    "autoru_uncertainty_percent", "autoru_status", "autoru_checked_at",
    "autoru_mark", "autoru_model", "autoru_year", "autoru_owners_count",
    "autoru_accuracy_note",
    "description",
    "final_price_low", "final_price_high", "final_source",
    "photo_url",
    "mileage_probeg_status", "mileage_probeg_date", "mileage_probeg_source",
    "mileage_probeg_checked_at", "mileage_probeg_km",
    "bidding_periods", "status_checked_at",
    # статус торгов на самой ЭТП - его проверяет сервер мини-аппа (etp_status.py,
    # status_refresh.py), ПК забирает в шаге 1 (main.pull_server_statuses)
    "etp_url", "etp_status", "etp_checked_at",
]

HEADER_ROW = 1
FIRST_DATA_ROW = 2

# Колонки, в которых в ячейке должно лежать ЧИСЛО, а не текст - на всех
# листах (lots, lots_processed, lots_current_month, подборки).
#
# Почему это вообще надо делать руками: gspread 6 пишет с raw=True
# (valueInputOption=RAW) - Python-строка "450000" ложится в ячейку ТЕКСТОМ,
# число - числом. А все пересборки (build_lots_processed.py,
# fill_missing_from_title.py, build_lots_current_month.py,
# build_lot_selections.py) читают лист через get_all_values() - то есть
# строками - и пишут обратно. Итог: каждая пересборка превращала числа в
# текст, в том числе оценки Auto.ru, которые evaluate_autoru_browser.py
# пишет числами. Текст в числовой колонке ломает сортировку/фильтры и
# формулы в самой таблице.
#
# USER_ENTERED (как будто ввёл руками) здесь не подходит: Sheets тогда
# превратит и даты applications_end в свой формат даты (сломается
# strptime во всех скриптах), и телефоны "+7..." в числа. Поэтому
# приводим к числу только перечисленные колонки (см. numify_rows).
NUMERIC_COLUMNS = {
    "price_start", "price_current", "mileage_km", "year",
    "estimated_mileage", "mileage_probeg_km",
    "autoru_price_low", "autoru_price_high",
    "autoru_tradein_low", "autoru_tradein_high",
    "autoru_uncertainty_percent", "autoru_year", "autoru_owners_count",
    "autoru_displacement", "autoru_power",
    "dtp_count",
    "% below mkt",
}


def to_number(value):
    """
    '450000' -> 450000, '355674,6' -> 355674.6 (десятичный разделитель в
    таблице - запятая, но точку тоже понимаем), '1 500 000' -> 1500000.
    '30000000%' -> 300000: так get_all_values() читает число 300000 из
    ячейки с процентным форматом (Google умножает на 100 и дописывает "%").
    Числа возвращает как есть. Пустое и всё, что числом не является
    ('нет данных'), возвращает БЕЗ изменений - лучше оставить текст,
    чем потерять значение.

    Процентный формат: ячейка помнит формат, даже когда пересборка листа
    кладёт в неё другое значение. Так у части ячеек estimated_mileage в
    lots_current_month остался процентный формат от старых ручных "% below
    mkt": пробег 300000 читался как "30000000%" и оставался текстом, а
    перенос vin_cache.py --backfill (01.10.2026) записал этот текст в
    справочник у 57 VIN - оттуда он возвращался в срез каждой пересборкой,
    и мини-апп не видел пробега. Ячейки и их формат чинит
    fix_numeric_cells.py, а это правило не даёт формату снова превратить
    число в текст.
    """
    if isinstance(value, (int, float)) or value is None:
        return value
    s = str(value).strip().replace(" ", "").replace(" ", "").replace(",", ".")
    percent = s.endswith("%")
    if percent:
        s = s[:-1]
    try:
        n = float(s)
    except ValueError:
        return value
    if s.lower() in ("nan", "inf", "-inf", "infinity", "-infinity"):
        return value
    if percent:
        n = round(n / 100, 10)  # 7% -> 0.07, а не 0.07000000000000001
    return int(n) if n.is_integer() else n


def numify_rows(header, rows):
    """Приводит к числу ячейки NUMERIC_COLUMNS во всех строках (на месте).
    Звать прямо перед записью листа - стоит доли секунды на весь лист."""
    idxs = [i for i, name in enumerate(header) if name in NUMERIC_COLUMNS]
    for row in rows:
        for i in idxs:
            if i < len(row):
                row[i] = to_number(row[i])
    return rows


def _col_letter(n):
    """1 -> 'A', 24 -> 'X', 27 -> 'AA' и т.д."""
    letters = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _safe_update(worksheet, range_name, values):
    """
    В разных версиях gspread аргументы update() шли в разном порядке
    (range_name, values) в старых vs (values, range_name) в новых.
    Пробуем современный вариант с явными keyword-аргументами; если версия
    совсем старая и ругается - откатываемся на позиционный вызов старого стиля.
    """
    try:
        worksheet.update(range_name=range_name, values=values)
    except TypeError:
        worksheet.update(range_name, values)


def connect(service_account_file, spreadsheet_id, worksheet_name):
    creds = Credentials.from_service_account_file(service_account_file, scopes=SCOPES)
    client = gspread.authorize(creds)
    sheet = client.open_by_key(spreadsheet_id)
    try:
        worksheet = sheet.worksheet(worksheet_name)
    except gspread.WorksheetNotFound:
        worksheet = sheet.add_worksheet(
            title=worksheet_name, rows=1000, cols=max(len(COLUMNS), 26)
        )
    ensure_header(worksheet)
    return worksheet


def ensure_header(worksheet):
    """
    Дописывает в шапку недостающие из COLUMNS колонки - СТРОГО в конец,
    не трогая уже существующие ячейки. Раньше при любом расхождении
    функция перезаписывала весь диапазон A1:{последняя_буква}1 - это
    ломало ситуацию, когда на листе после наших колонок дописаны ещё и
    колонки от другого скрипта (autodoc decoder): при добавлении новой
    колонки в COLUMNS диапазон сдвигался и затирал первую из чужих колонок.
    """
    current_header = worksheet.row_values(HEADER_ROW)
    missing = [c for c in COLUMNS if c not in current_header]
    if not missing:
        return
    new_header = current_header + missing
    start_col = len(current_header) + 1
    end_col = len(new_header)
    # Сетка листа не растёт сама: писать за её край Google не даёт ("exceeds grid limits")
    if end_col > worksheet.col_count:
        worksheet.add_cols(end_col - worksheet.col_count)
    range_str = f"{_col_letter(start_col)}{HEADER_ROW}:{_col_letter(end_col)}{HEADER_ROW}"
    _safe_update(worksheet, range_str, [missing])


APPLICATIONS_END_FORMAT = "%Y-%m-%d %H:%M:%S"


def remove_expired_lots(worksheet, days):
    """
    Удаляет строки лотов, у которых приём заявок (applications_end)
    закончился `days` дней назад и раньше. Строки с пустой или
    нераспознанной датой не трогает - лучше оставить лишний лот, чем
    случайно снести что-то из-за сбоя парсинга.

    У публичного предложения дедлайн - позднейшее из applications_end и
    конца графика (bidding_schedule.final_deadline): у строк, записанных
    до того, как main.py стал так считать, в applications_end может
    лежать stages.end_bid_time, который раньше конца графика.

    Возвращает количество удалённых строк.
    """
    values = worksheet.get_all_values()
    if not values:
        return 0
    header = values[0]
    if "applications_end" not in header:
        return 0
    end_idx = header.index("applications_end")
    periods_idx = header.index("bidding_periods") if "bidding_periods" in header else None

    cutoff = datetime.datetime.now() - datetime.timedelta(days=days)

    rows_to_delete = []
    for offset, row in enumerate(values[1:]):
        row_num = FIRST_DATA_ROW + offset
        raw = row[end_idx] if end_idx < len(row) else ""
        if periods_idx is not None and periods_idx < len(row):
            raw = bidding_schedule.final_deadline(raw, row[periods_idx]) or ""
        if not raw:
            continue
        try:
            dt = datetime.datetime.strptime(raw, APPLICATIONS_END_FORMAT)
        except ValueError:
            continue
        if dt <= cutoff:
            rows_to_delete.append(row_num)

    if not rows_to_delete:
        return 0

    # ОДИН запрос на ВСЕ строки сразу. Раньше здесь был цикл с
    # worksheet.delete_rows() на каждую строку - отдельный write-запрос
    # к Sheets API на КАЖДЫЙ просроченный лот, что при заметном их числе
    # быстро упиралось в лимит 60 запросов/мин (429 Quota exceeded).
    # Вместо этого собираем deleteDimension-запросы на все строки и
    # отправляем одним batch_update(). Внутри одного batch Sheets API
    # применяет запросы по порядку и сдвигает индексы после каждого -
    # поэтому порядок СНИЗУ ВВЕРХ (по убыванию номера строки) всё ещё
    # обязателен, просто теперь это один HTTP-вызов, а не N.
    requests_body = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": worksheet.id,
                    "dimension": "ROWS",
                    "startIndex": row_num - 1,  # Sheets API - 0-based, включительно
                    "endIndex": row_num,        # 0-based, НЕ включительно
                }
            }
        }
        for row_num in sorted(rows_to_delete, reverse=True)
    ]
    worksheet.spreadsheet.batch_update({"requests": requests_body})

    return len(rows_to_delete)


# Повтор записи в Google при сетевом сбое (обрыв соединения, таймаут) и при
# 429/5xx: обычно следующая попытка через несколько секунд проходит. 429 -
# квота на запись (~60 запросов в минуту) - ждём минуту.
WRITE_RETRY_PAUSES = (5, 30, 60)


def retry_write(call):
    for attempt in range(len(WRITE_RETRY_PAUSES) + 1):
        try:
            return call()
        except (requests.ConnectionError, requests.Timeout, gspread.exceptions.APIError) as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            retryable = not isinstance(e, gspread.exceptions.APIError) or code == 429 or (code or 0) >= 500
            if not retryable or attempt == len(WRITE_RETRY_PAUSES):
                raise
            pause = 60 if code == 429 else WRITE_RETRY_PAUSES[attempt]
            print(f"  Google: запись не прошла ({type(e).__name__} {code or ''}), повтор через {pause} с...")
            time.sleep(pause)


def batch_update_retry(worksheet, data):
    """worksheet.batch_update с повтором. Каждой попытке - свежая копия data: gspread
    дописывает имя листа прямо в переданные словари ("AJ888" -> "'лист'!AJ888"), и повтор
    с теми же словарями уходил с адресом "'лист'!'лист'!AJ888" - Google отвечал 400
    (так 14.10.2026 упало дозаполнение характеристик после обрыва связи)."""
    return retry_write(lambda: worksheet.batch_update([dict(d) for d in data]))


# На сколько строк расширять лист, когда новые лоты упираются в конец сетки
# (Google не расширяет лист сам при записи явных диапазонов вида A1566 -
# отвечает "exceeds grid limits"). Пачкой, а не по строке на лот: одно
# расширение на ~200 лотов вместо лишнего запроса к API на каждый.
ROWS_GROW_STEP = 200


class SheetState:
    """
    Держит в памяти соответствие lot_id -> номер строки и следующую
    свободную строку, чтобы не гадать/не спрашивать Google на каждый лот
    заново и не полагаться на автоопределение таблицы.

    ВАЖНО: позиция каждой колонки берётся из РЕАЛЬНОЙ шапки листа (по
    имени), а не по индексу в списке COLUMNS. Раньше upsert() писал
    фиксированный диапазон A:{последняя_буква_по_числу_COLUMNS} - это
    работало, только пока порядок колонок на листе совпадал с порядком в
    COLUMNS. Как только другой скрипт (autodoc decoder) дописал свои
    колонки (brand, name, date, model, market и т.д.) МЕЖДУ последней
    "нашей" колонкой и теми, что мы добавили позже (description,
    final_price_low/high/source, photo_url) - диапазон съехал, и upsert()
    стал затирать decoder-овские колонки, а photo_url писать не туда.
    """

    def __init__(self, worksheet):
        self.worksheet = worksheet
        self.lot_row = {}

        values = worksheet.get_all_values()
        header = values[0] if values else []
        # 1-based позиция каждой "нашей" колонки в РЕАЛЬНОЙ шапке. Колонка
        # может отсутствовать только если ensure_header() почему-то не
        # отработал перед этим - тогда просто не пишем в неё (не падаем).
        self.col_idx = {name: header.index(name) + 1 for name in COLUMNS if name in header}

        data_rows = values[HEADER_ROW:]  # всё, что после заголовка
        # Строки как словари - для поиска повторов лотов с площадок (main.pull_etp_lots,
        # etp_lots.Dedup), чтобы не читать лист второй раз. upsert/append_many дописывают сюда новые
        # лоты: иначе лоты, занесённые в этом же прогоне, повтором не узнаются.
        self.records = [dict(zip(header, row + [""] * (len(header) - len(row)))) for row in data_rows]
        for offset, row in enumerate(data_rows):
            row_num = FIRST_DATA_ROW + offset
            if row and row[0]:
                self.lot_row[row[0]] = row_num

        self.next_row = FIRST_DATA_ROW + len(data_rows)
        # Размер сетки листа (не число заполненных строк) - спрашиваем у
        # Google заново, а не берём worksheet.row_count: gspread запоминает
        # его при открытии листа и не обновляет после remove_expired_lots
        # (удаление идёт через spreadsheet.batch_update). Со старым числом
        # _ensure_row считал, что место ещё есть, и main.py падал на
        # "Range (lots!A1881) exceeds grid limits. Max rows: 1880" (02.10.2026).
        self.row_count = worksheet.spreadsheet.get_worksheet_by_id(worksheet.id).row_count

    def _ensure_row(self, row_num):
        """Расширяет сетку листа, если строка row_num за её пределами."""
        if row_num <= self.row_count:
            return
        grow = max(ROWS_GROW_STEP, row_num - self.row_count)
        self.worksheet.add_rows(grow)
        self.row_count += grow

    def __len__(self):
        return len(self.lot_row)

    def upsert(self, data):
        lot_id = str(data.get("lot_id", ""))
        if not lot_id:
            raise ValueError("data['lot_id'] обязателен")

        if lot_id in self.lot_row:
            row_num = self.lot_row[lot_id]
        else:
            row_num = self.next_row
            self.lot_row[lot_id] = row_num
            self.next_row += 1
            self._ensure_row(row_num)
            self.records.append({c: str(data.get(c, "") or "") for c in COLUMNS})

        # Пишем каждую колонку в её РЕАЛЬНУЮ позицию отдельным элементом
        # batch_update - но одним запросом к API на лот (как и раньше),
        # просто не диапазоном, а списком отдельных ячеек. Колонки, которых
        # нет в текущей шапке (не должно происходить после ensure_header),
        # молча пропускаем - лучше недописать одно поле, чем упасть.
        cell_updates = []
        for col in COLUMNS:
            col_num = self.col_idx.get(col)
            if col_num is None:
                continue
            text = str(data.get(col, "") or "")
            if col in NUMERIC_COLUMNS:
                text = to_number(text)  # число, а не текст - см. NUMERIC_COLUMNS
            cell_updates.append({
                "range": f"{_col_letter(col_num)}{row_num}",
                "values": [[text]],
            })

        if cell_updates:
            self.worksheet.batch_update(cell_updates)
        return row_num

    def _field_cells(self, lot_id, data):
        """Ячейки для update_fields: [{"range", "values"}] или None, если лота нет."""
        row_num = self.lot_row.get(str(lot_id))
        if row_num is None:
            return None
        cell_updates = []
        for col, value in data.items():
            col_num = self.col_idx.get(col)
            if col_num is None:
                continue
            text = str(value if value is not None else "")
            if col in NUMERIC_COLUMNS:
                text = to_number(text)
            cell_updates.append({
                "range": f"{_col_letter(col_num)}{row_num}",
                "values": [[text]],
            })
        return cell_updates

    def update_fields(self, lot_id, data):
        """
        Обновляет ТОЛЬКО переданные поля уже занесённого лота - одним
        запросом к API. В отличие от upsert(), который пишет все COLUMNS
        подряд и затёр бы пустыми строками всё, чего нет в data (оценки
        TRONK/Auto.ru, пробег и т.д.).
        Шапку повторно не читаем - позиции колонок уже есть в self.col_idx.
        """
        cell_updates = self._field_cells(lot_id, data)
        if cell_updates is None:
            return None
        if cell_updates:
            batch_update_retry(self.worksheet, cell_updates)
        return self.lot_row[str(lot_id)]

    def append_many(self, rows, per_request=50):
        """
        Новые лоты (которых в листе нет) - пачками по per_request лотов на запрос, а не
        запросом на лот, как upsert(): лоты с площадок приходят сотней за раз
        (main.pull_etp_lots), а квота Google - 60 запросов записи в минуту. Пишутся
        колонки COLUMNS, которые есть в data. Лот, который уже в листе, пропускается.
        Возвращает число записанных лотов.
        """
        written = 0
        batch, cells = [], []
        by_id = {str(d.get("lot_id") or ""): d for d in rows}

        def rows_of(ids):
            return [by_id[i] for i in ids]

        def send():
            try:
                batch_update_retry(self.worksheet, cells)
            except Exception:
                # пачка не записалась - её строки свободны (они последние), лоты - в следующий прогон
                for lot_id in batch:
                    del self.lot_row[lot_id]
                self.next_row -= len(batch)
                raise
            return len(batch)

        for data in rows:
            lot_id = str(data.get("lot_id") or "")
            if not lot_id or lot_id in self.lot_row:
                continue
            row_num = self.next_row
            self._ensure_row(row_num)
            self.lot_row[lot_id] = row_num
            self.next_row += 1
            cells.extend(self._field_cells(lot_id, {c: data.get(c) for c in COLUMNS if c in data}))
            batch.append(lot_id)
            if len(batch) >= per_request:
                written += send()
                self.records.extend({c: str(d.get(c, "") or "") for c in COLUMNS} for d in rows_of(batch))
                batch, cells = [], []
        if cells:
            written += send()
            self.records.extend({c: str(d.get(c, "") or "") for c in COLUMNS} for d in rows_of(batch))
        return written

    def update_fields_many(self, items):
        """
        То же, что update_fields, но для многих лотов ОДНИМ запросом:
        items - [(lot_id, data)]. Нужен main.refresh_public_offers(): раньше
        там был запрос на каждый перепроверенный лот (сотни в день), и
        10.10.2026 одна оборванная сетью запись уронила весь пайплайн.
        Возвращает число лотов, найденных в листе.
        """
        cell_updates, found = [], 0
        for lot_id, data in items:
            cells = self._field_cells(lot_id, data)
            if cells is not None:
                found += 1
                cell_updates.extend(cells)
        if cell_updates:
            batch_update_retry(self.worksheet, cell_updates)
        return found


def col_index(worksheet, name):
    """
    Номер колонки (1-based) по имени - ищем в РЕАЛЬНОЙ шапке листа, а не
    по индексу в списке COLUMNS (см. докстринг SheetState - та же причина).
    """
    header = worksheet.row_values(HEADER_ROW)
    if name not in header:
        raise ValueError(f'Колонка "{name}" не найдена в шапке листа "{worksheet.title}"')
    return header.index(name) + 1


def batch_set_cells(worksheet, row_num, updates):
    """
    Пишет сразу НЕСКОЛЬКО полей одного лота ОДНИМ запросом к Sheets API -
    вместо отдельного set_cell() на каждое поле. Критично для квоты Google
    (60 write-запросов/мин на пользователя): например, evaluate_tronk.py
    раньше делал 9 отдельных запросов на лот подряд без паузы между ними.

    updates: {имя_колонки: значение}. Пустые/None значения пропускаем -
    незачем стирать то, чего не получили, пустой строкой.
    """
    batch_set_rows(worksheet, {row_num: updates})


def batch_set_rows(worksheet, updates_by_row, header=None, chunk=500):
    """
    То же, что batch_set_cells, но для многих строк сразу: {номер_строки: {колонка: значение}}
    уходит одним запросом (по chunk ячеек), шапка читается один раз. 04.11.2026 шаг 2 копировал
    уже купленный пробег в 300+ строк по запросу на строку (окно среза стало 60 дней) и упал
    на квоте Google - 60 записей в минуту. На 429 запись ждёт минуту и повторяется (retry_write).
    """
    header = header or worksheet.row_values(HEADER_ROW)
    cell_updates = []
    for row_num, updates in updates_by_row.items():
        for name, value in updates.items():
            if value is None:
                continue
            if name not in header:
                raise ValueError(f'Колонка "{name}" не найдена в шапке листа "{worksheet.title}"')
            cell_updates.append({
                "range": f"{_col_letter(header.index(name) + 1)}{row_num}",
                "values": [[value]],
            })
    for i in range(0, len(cell_updates), chunk):
        batch_update_retry(worksheet, cell_updates[i:i + chunk])


def read_rows(worksheet):
    """
    Читает все строки данных как список словарей {колонка: значение},
    плюс служебный ключ "_row_num" (номер строки в самой таблице).
    Нужно скриптам, которые ДОПОЛНЯЮТ уже существующие строки (например,
    отдельный скрипт оценки TRONK) - в отличие от SheetState, который
    рассчитан на первичную запись лотов.
    """
    values = worksheet.get_all_values()
    if not values:
        return []
    header = values[0]
    rows = []
    for offset, raw_row in enumerate(values[1:]):
        row_num = FIRST_DATA_ROW + offset
        d = {header[i]: (raw_row[i] if i < len(raw_row) else "") for i in range(len(header))}
        d["_row_num"] = row_num
        rows.append(d)
    return rows


if __name__ == "__main__":
    # Быстрая проверка подключения: python sheets_writer.py
    import config
    ws = connect(config.SERVICE_ACCOUNT_FILE, config.SPREADSHEET_ID, config.WORKSHEET_NAME)
    state = SheetState(ws)
    print("Подключение успешно. Заголовки записаны. Текущих лотов в таблице:", len(state))