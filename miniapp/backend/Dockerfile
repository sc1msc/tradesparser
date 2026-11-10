# Образ мини-аппа: FastAPI-бэкенд + статика фронтенда в одном контейнере.
# Собирается из КОРНЯ репозитория (нужны общие lot_metrics.py и bidding_schedule.py):
#   docker compose -f miniapp/docker-compose.yml up -d --build
FROM python:3.13-slim

WORKDIR /app
COPY miniapp/backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# etp_status, parse_lot, nextjs_json - сервер сам читает статусы торгов (app/status_refresh.py);
# etp_lots - сервер сам собирает лоты с площадок (app/etp_collect.py);
# parse_search, collect_rules - и лоты агрегатора (app/agg_collect.py, с 05.11.2026)
COPY lot_metrics.py bidding_schedule.py etp_status.py etp_lots.py parse_lot.py nextjs_json.py parse_search.py collect_rules.py tronk_mileage.py tronk_dtp.py title_parse.py feed_build.py /app/
COPY miniapp/backend/app /app/app
COPY miniapp/frontend /app/frontend
# тексты рассылок (app/broadcast.py): python -m app.broadcast ... broadcasts/<файл>.txt
COPY miniapp/broadcasts /app/broadcasts

ENV HONESTLOT_DB=/data/honestlot.db \
    HONESTLOT_FRONTEND_DIR=/app/frontend \
    PYTHONUNBUFFERED=1

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
