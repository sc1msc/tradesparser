# -*- coding: utf-8 -*-
r"""
Сторож выгрузок: если с ПК давно не было выгрузки лотов (POST /api/import),
сервер сам пишет администратору в Telegram.

Зачем. Уведомления пайплайна (automation.py на ПК) шлёт сам прогон - и
только если прогон вообще запустился и дошёл до конца. ПК выключен, сломалось
окружение .venv, отключена задача Планировщика, Python упал до отправки -
сообщений нет, а мини-апп тихо показывает устаревшие лоты. Сервер это видит
по своей базе: время последней выгрузки - самое свежее updated_at лота (его
ставит только импорт).

Как. Фоновый поток в процессе api (как backup.py; у сервиса bot базы нет)
раз в CHECK_EVERY_SECONDS смотрит, сколько часов назад была выгрузка.
Больше STALE_HOURS (прогон раз в сутки: пропущен один и прошло ещё полдня) -
сообщение в HONESTLOT_ADMIN_CHAT_ID через бота уведомлений (telegram.py,
через релей; см. _send); пока выгрузки нет - напоминание раз в REPEAT_HOURS; выгрузка
пришла - одно сообщение об этом. Не отправилось (релей, Telegram) -
повтор при следующей проверке. Состояние - в памяти: после перезапуска
сервера напоминание может прийти раньше срока, это не страшно.

Тот же поток раз в месяц присылает сводку по справочнику марок и моделей (catalog.monthly_check).

Без HONESTLOT_ADMIN_CHAT_ID в .env сторож выключен (так и при локальном
запуске на ПК). Получатель должен хотя бы раз нажать "Старт" у бота уведомлений.
Пайплайн остановлен нарочно (отпуск) - убрать переменную из .env и
перезапустить api, иначе напоминания будут приходить каждый день.
"""
import datetime
import json
import os
import threading
import time

from . import db, telegram

STALE_HOURS = 36
REPEAT_HOURS = 24
CHECK_EVERY_SECONDS = 3600
MSK = datetime.timezone(datetime.timedelta(hours=3))

_state = {"alerted_at": None}  # когда последний раз писали "выгрузки нет"


def admin_chat_id():
    return os.environ.get("HONESTLOT_ADMIN_CHAT_ID", "").strip()


def last_import():
    """Время последней выгрузки (самое свежее updated_at лота) или None."""
    row = db.conn().execute("SELECT MAX(updated_at) FROM lots").fetchone()
    try:
        dt = datetime.datetime.fromisoformat(row[0])
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=MSK)


def _send(chat_id, text):
    """Сообщение администратору. Все уведомления - сторожа, проверки статусов, сбора лотов с
    площадок и пайплайна с ПК (POST /api/notify) - идут через отдельного бота уведомлений
    (HONESTLOT_NOTIFY_BOT_TOKEN, решение владельца 16.10.2026), чтобы не смешиваться с ботом
    пользователей. Без этой переменной - через @honestlot_bot, как раньше.
    Копия каждого сообщения - в журнал (log_message): бот не может прочитать то, что сам
    отправил, а журнал читают по ssh (python -m app.watchdog log)."""
    try:
        telegram.call("sendMessage", bot_token=os.environ.get("HONESTLOT_NOTIFY_BOT_TOKEN", "").strip() or None,
                      chat_id=chat_id, text=text, disable_web_page_preview=True)
    except Exception as e:
        log_message(text, error=str(e))
        raise
    log_message(text)


# Журнал уведомлений (с 03.12.2026, просьба владельца): копия всего, что ушло (или не ушло)
# администратору через _send, - файл JSON-строк рядом с базой. Зачем: бот уведомлений не может
# прочитать свои же отправленные сообщения (getUpdates отдаёт только входящие), а Claude и
# разработчику нужно видеть алерты без пересылки из Telegram. Только текст алерта и время; данных
# пользователей в алертах нет. Хранится LOG_KEEP_DAYS, старое отрезается раз в сутки при записи.
LOG_NAME = "notify_log.jsonl"
LOG_KEEP_DAYS = 60
_log_lock = threading.Lock()
_log_pruned = {"day": None}


def log_path():
    return os.path.join(os.path.dirname(os.path.abspath(db.db_path())), LOG_NAME)


def log_message(text, error=None, now=None):
    """Дописать сообщение в журнал. Сбой записи не мешает отправке (только печать)."""
    now = now or datetime.datetime.now(MSK)
    rec = {"at": now.isoformat(timespec="seconds"), "text": text}
    if error:
        rec["error"] = error[:300]
    try:
        with _log_lock:
            path = log_path()
            if _log_pruned["day"] != now.date():
                _prune(path, now)
                _log_pruned["day"] = now.date()
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"Журнал уведомлений: не записалось: {e}", flush=True)


def _prune(path, now):
    if not os.path.exists(path):
        return
    cut = now - datetime.timedelta(days=LOG_KEEP_DAYS)
    keep = [r for r in read_log(path) if r["_at"] >= cut]
    if len(keep) == _count_lines(path):
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in keep:
            f.write(json.dumps({k: v for k, v in r.items() if k != "_at"}, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _count_lines(path):
    with open(path, encoding="utf-8") as f:
        return sum(1 for _ in f)


def read_log(path=None):
    """Записи журнала по порядку, с разобранным временем в "_at"; битые строки пропускаются."""
    out = []
    try:
        with open(path or log_path(), encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    at = datetime.datetime.fromisoformat(rec["at"])
                except (ValueError, KeyError, TypeError):
                    continue
                rec["_at"] = at if at.tzinfo else at.replace(tzinfo=MSK)
                out.append(rec)
    except FileNotFoundError:
        pass
    return out


def print_log(hours=24, grep=None, now=None):
    now = now or datetime.datetime.now(MSK)
    cut = now - datetime.timedelta(hours=hours)
    recs = [r for r in read_log() if r["_at"] >= cut and (not grep or grep.lower() in r["text"].lower())]
    for r in recs:
        mark = f" [НЕ ОТПРАВЛЕНО: {r['error']}]" if r.get("error") else ""
        print(f"=== {r['_at'].astimezone(MSK).strftime('%d.%m %H:%M')} МСК{mark}\n{r['text']}\n")
    print(f"Сообщений за {hours:g} ч: {len(recs)}" + (f" (с «{grep}»)" if grep else ""))


def check(now=None, send=_send):
    """Одна проверка. -> текст отправленного сообщения или None. Ошибка
    отправки (TelegramError) пробрасывается, состояние не меняется -
    следующая проверка попробует снова."""
    chat_id = admin_chat_id()
    if not chat_id:
        return None
    last = last_import()
    if last is None:
        return None  # лотов в базе нет - выгрузок ещё не было, сторожить нечего
    now = now or datetime.datetime.now(MSK)
    hours = (now - last).total_seconds() / 3600
    alerted = _state["alerted_at"]
    when = last.astimezone(MSK).strftime("%d.%m %H:%M")
    if hours > STALE_HOURS:
        if alerted is not None and now - alerted < datetime.timedelta(hours=REPEAT_HOURS):
            return None
        text = (f"HonestLot: выгрузки лотов с ПК не было {hours:.0f} ч (последняя - {when} МСК), "
                f"мини-апп показывает устаревшие данные.\n\nПроверьте ПК: включён ли, работает ли задача "
                f"Планировщика \\HonestLot\\Pipeline, что в logs/ последнего прогона.")
        send(chat_id, text)
        _state["alerted_at"] = now
        return text
    if alerted is not None:
        text = f"HonestLot: выгрузка с ПК снова пришла ({when} МСК)."
        send(chat_id, text)
        _state["alerted_at"] = None
        return text
    return None


def _loop():
    from . import catalog  # здесь: catalog импортирует watchdog
    while True:
        try:
            if check():
                print("Сторож выгрузок: сообщение администратору отправлено", flush=True)
        except Exception as e:  # сторож не должен ронять приложение
            print(f"Сторож выгрузок: проверка не удалась: {e}", flush=True)
        try:  # раз в месяц - сводка по справочнику марок и моделей (catalog.py)
            if catalog.monthly_check():
                print("Проверка справочника: сводка администратору отправлена", flush=True)
        except Exception as e:
            print(f"Проверка справочника не удалась: {e}", flush=True)
        time.sleep(CHECK_EVERY_SECONDS)


def start():
    if not admin_chat_id():
        print("Сторож выгрузок выключен: нет HONESTLOT_ADMIN_CHAT_ID", flush=True)
        return
    threading.Thread(target=_loop, name="import-watchdog", daemon=True).start()


if __name__ == "__main__":
    # Журнал уведомлений администратору (только чтение):
    #   python -m app.watchdog log [--hours 24] [--grep текст]
    import argparse
    ap = argparse.ArgumentParser(description="Журнал уведомлений администратору")
    ap.add_argument("cmd", choices=["log"])
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--grep", default=None)
    a = ap.parse_args()
    print_log(hours=a.hours, grep=a.grep)
