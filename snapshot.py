# -*- coding: utf-8 -*-
r"""
Снимок «до переключения»: копия базы мини-аппа и все листы Google-таблицы в CSV.

Зачем. С 04.11.2026 сбор данных по шагам переезжает из Google-таблицы в базу сервера (план - TODO.md,
«Сбор данных - прямо в базу сервера»). Перед каждым переключением нужна точка, к которой можно
вернуться: ежедневные копии базы (backup.py на сервере, export_to_miniapp.download_backup на ПК)
перезаписываются и хранятся 7 дней, а листы таблицы не копируются вовсе.

    python snapshot.py            -> snapshots/<дата_время>/honestlot.db и <лист>.csv

Только чтение: ни база, ни таблица не меняются. Папка snapshots/ - в .gitignore (в листах телефоны и
почты организаторов, репозиторий публичный).
"""
import csv
import datetime
import os
import sqlite3

import gspread
import requests
from google.oauth2.service_account import Credentials

import config

OUT_DIR = "snapshots"


def save_db(folder):
    """База мини-аппа (GET /api/backup, ключ импорта) с проверкой целостности. -> (путь, пользователей)."""
    api_url = (config.MINIAPP_API_URL or "").rstrip("/")
    if not api_url or not config.MINIAPP_IMPORT_TOKEN:
        raise RuntimeError("нет MINIAPP_API_URL / MINIAPP_IMPORT_TOKEN в local_secrets.py")
    path = os.path.join(folder, "honestlot.db")
    with requests.get(f"{api_url}/api/backup", headers={"X-Import-Token": config.MINIAPP_IMPORT_TOKEN},
                      stream=True, timeout=180) as resp:
        resp.raise_for_status()
        with open(path, "wb") as f:
            for chunk in resp.iter_content(1 << 16):
                f.write(chunk)
    con = sqlite3.connect(path)
    try:
        check = con.execute("PRAGMA integrity_check").fetchone()[0]
        users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        lots = con.execute("SELECT COUNT(*) FROM lots").fetchone()[0]
    finally:
        con.close()
    if check != "ok":
        raise RuntimeError(f"копия базы повреждена: {check}")
    return path, users, lots


def save_sheets(folder):
    """Все листы таблицы - в CSV (значения как видны в таблице). -> {лист: строк}."""
    creds = Credentials.from_service_account_file(
        config.SERVICE_ACCOUNT_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    sh = gspread.authorize(creds).open_by_key(config.SPREADSHEET_ID)
    out = {}
    for ws in sh.worksheets():
        values = ws.get_all_values()
        with open(os.path.join(folder, f"{ws.title}.csv"), "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f, delimiter=";").writerows(values)
        out[ws.title] = max(len(values) - 1, 0)
    return out


def run():
    folder = os.path.join(OUT_DIR, datetime.datetime.now().strftime("%Y-%m-%d_%H%M"))
    os.makedirs(folder, exist_ok=True)
    path, users, lots = save_db(folder)
    print(f"База: {path} ({os.path.getsize(path) // 1024} КБ, пользователей {users}, лотов {lots})")
    for title, n in save_sheets(folder).items():
        print(f"Лист {title}: {n} строк")
    print(f"Снимок: {os.path.abspath(folder)}")


if __name__ == "__main__":
    run()
