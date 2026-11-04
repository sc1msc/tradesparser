# -*- coding: utf-8 -*-
r"""
Ручной запуск разбора названия по листу "lots_processed": где пусто хотя бы одно из brand/name/year,
достаёт их из title (сам разбор - title_parse.py, общий с сервером мини-аппа с 04.11.2026).

Основной путь - title_parse.fill_rows(): её вызывает build_lots_processed.py прямо
при сборке листа, до записи. Раньше это был отдельный шаг пайплайна,
который обязан был идти строго после build_lots_processed.py: любой
отдельный запуск build_lots_processed.py молча стирал все доливки
(29.09 так и случилось - год пропал у 679 строк вместо 110). Разбор
текста ничего не скачивает и занимает доли секунды, поэтому отдельного
шага больше нет.

run() оставлен для ручного запуска: работает напрямую с листом
"lots_processed" через gspread (ищет колонки по именам в шапке) - "lots"
не трогает вообще. Пишет только в ПУСТЫЕ ячейки.
"""
import gspread
from google.oauth2.service_account import Credentials

import config
import sheets_writer
from title_parse import extract_brand_model, extract_year, fill_rows, print_stats  # noqa: F401 - старые вызовы

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
SHEET_NAME = "lots_processed"


def run():
    creds = Credentials.from_service_account_file(config.SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    client = gspread.authorize(creds)
    worksheet = client.open_by_key(config.SPREADSHEET_ID).worksheet(SHEET_NAME)

    values = worksheet.get_all_values()
    if not values:
        print(f"Лист '{SHEET_NAME}' пуст.")
        return

    header = values[0]
    data_rows = values[1:]
    stats = fill_rows(header, data_rows)
    if stats is None:
        return

    # Лист перезаписывается целиком из прочитанных СТРОК - без этого все
    # числа стали бы текстом (см. sheets_writer.NUMERIC_COLUMNS).
    sheets_writer.numify_rows(header, data_rows)
    out_rows = [header] + data_rows
    worksheet.update(range_name="A1", values=out_rows)

    print("Готово.")
    print_stats(stats)


if __name__ == "__main__":
    run()
