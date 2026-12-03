# -*- coding: utf-8 -*-
"""
Хук SessionStart (.claude/settings.local.json): раз в день, в первой сессии Claude за день, просит
Claude проверить алерты владельца (просьба владельца 03.12.2026: «раз в день при запуске claude проверяй
алерты»).

Сам хук ничего по сети не делает (ssh при старте сессии может висеть): он только добавляет в контекст
сессии задание с командами и окном «с прошлой проверки». Дата последней проверки - logs/alerts_check.txt
(logs/ в .gitignore). Уже проверяли сегодня - хук молчит.

Источники алертов:
- журнал бота уведомлений на сервере (miniapp/backend/app/watchdog.py, `python -m app.watchdog log`) - всё,
  что ушло владельцу в «honestlot notifications», и с сервера, и с ПК;
- logs/runs.jsonl на ПК - итог каждого прогона (на случай, если сервер был недоступен и ПК слал напрямую).
"""
import datetime
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STAMP = os.path.join(ROOT, "logs", "alerts_check.txt")
MAX_HOURS = 7 * 24
VM = "honestlot@84.201.144.182"


def main():
    now = datetime.datetime.now()
    last = None
    try:
        with open(STAMP, encoding="utf-8") as f:
            last = datetime.datetime.fromisoformat(f.read().strip())
    except (OSError, ValueError):
        pass
    if last and last.date() == now.date():
        return
    hours = MAX_HOURS if last is None else min(MAX_HOURS, int((now - last).total_seconds() // 3600) + 1)
    os.makedirs(os.path.dirname(STAMP), exist_ok=True)
    with open(STAMP, "w", encoding="utf-8") as f:
        f.write(now.isoformat(timespec="seconds"))
    since = f"с {last:%d.%m %H:%M}" if last else f"за последние {hours} ч"
    text = (
        f"Ежедневная проверка алертов (первая сессия за {now:%d.%m}, просьба владельца 03.12.2026). "
        f"До ответа на первое сообщение владельца, коротко и только чтением, проверь алерты {since}:\n"
        f"1) журнал бота уведомлений на сервере: ssh {VM} 'cd ~/honestlot/miniapp && docker compose exec -T api "
        f"python -m app.watchdog log --hours {hours}';\n"
        f"2) итоги прогонов на ПК: tail -n 8 logs/runs.jsonl; у упавшего прогона - traceback в его "
        f"logs/pipeline-*.log.\n"
        f"Разбери каждый алерт: разовый сбой, известное или новое; что сломано для пользователей; нужно ли "
        f"действие владельца (пополнить TRONK, включить ПК, ответить организатору...) или правка кода. Доложи "
        f"владельцу по-русски, в мужском роде, несколькими строками: что требует действий, что можно не трогать. "
        f"Алертов нет - одной строкой. Ничего не чини без его согласия, кроме очевидного по уже принятым решениям."
    )
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}},
                     ensure_ascii=True))


if __name__ == "__main__":
    main()
