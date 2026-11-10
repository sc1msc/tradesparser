#!/usr/bin/env bash
# Выкладка мини-аппа на сервер. Запуск из Git Bash в корне репозитория:
#   bash miniapp/deploy.sh
#
# Отправляет на сервер ЗАКОММИЧЕННОЕ состояние (git archive HEAD) - только общие модули
# (SHARED ниже) и папку miniapp/, без секретов и кэшей - и пересобирает
# контейнеры. Незакоммиченные правки на сервер не попадут: сначала commit.
# База (miniapp/data/) и настройки (miniapp/.env) на сервере не трогаются.
set -euo pipefail

HOST="${HONESTLOT_HOST:-honestlot@84.201.144.182}"
cd "$(git rev-parse --show-toplevel)"
# общие модули из корня репозитория - тот же список, что COPY в miniapp/backend/Dockerfile
SHARED="lot_metrics.py bidding_schedule.py etp_status.py etp_lots.py parse_lot.py nextjs_json.py parse_search.py collect_rules.py tronk_mileage.py tronk_dtp.py title_parse.py feed_build.py"

if ! git diff --quiet HEAD -- $SHARED miniapp; then
  echo "Внимание: есть незакоммиченные правки в miniapp/ или в общих модулях ($SHARED) - они НЕ будут выложены."
fi

echo "Отправляю $(git rev-parse --short HEAD) на $HOST ..."
git archive --format=tar HEAD $SHARED miniapp | ssh "$HOST" 'mkdir -p ~/honestlot && tar -x -C ~/honestlot'

ssh "$HOST" 'set -e
cd ~/honestlot/miniapp
if [ ! -f .env ]; then echo "На сервере нет ~/honestlot/miniapp/.env - см. miniapp/README.md"; exit 1; fi
docker compose up -d --build --remove-orphans
# Caddyfile подключён в контейнер отдельным файлом: после выкладки (новый файл) контейнер
# продолжает видеть старый, и даже caddy reload его не замечает. Изменился - перезапуск caddy.
if ! docker compose exec -T caddy cat /etc/caddy/Caddyfile | cmp -s - Caddyfile; then
  echo "Caddyfile изменился - перезапускаю caddy"
  docker compose restart caddy
fi
docker image prune -f >/dev/null
docker compose ps'
