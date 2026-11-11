# -*- coding: utf-8 -*-
"""Настройки бота. Правьте под себя."""

# --- Секреты (ключи API, токены, ID таблицы) - в local_secrets.py, который не хранится в git ---
# Шаблон: local_secrets.example.py. Если файла нет - подставляются заглушки
# "ВСТАВЬТЕ...", на которые уже проверяют скрипты TRONK.
try:
    from local_secrets import TRONK_API_KEY, TELEGRAM_BOT_TOKEN, SPREADSHEET_ID
except ImportError:
    TRONK_API_KEY = "ВСТАВЬТЕ_КЛЮЧ_TRONK"
    TELEGRAM_BOT_TOKEN = "ВСТАВЬТЕ_ТОКЕН_БОТА"
    SPREADSHEET_ID = "ВСТАВЬТЕ_ID_ТАБЛИЦЫ"

# Мини-апп honestlot (export_to_miniapp.py): адрес сервера и ключ импорта.
# Необязательные - если их нет в local_secrets.py, выгрузка в мини-апп
# просто пропускается.
try:
    from local_secrets import MINIAPP_API_URL, MINIAPP_IMPORT_TOKEN
except ImportError:
    MINIAPP_API_URL = ""
    MINIAPP_IMPORT_TOKEN = ""

# Куда слать уведомления автоматического режима (automation.py): Telegram id
# получателя. Необязательный: без него уведомления только печатаются.
try:
    from local_secrets import NOTIFY_CHAT_ID
except ImportError:
    NOTIFY_CHAT_ID = None

# Ключ Claude API (check_damage_photos.py). Необязательный: без него в
# local_secrets.py SDK ищет ключ сам (переменная ANTHROPIC_API_KEY).
try:
    from local_secrets import ANTHROPIC_API_KEY
except ImportError:
    ANTHROPIC_API_KEY = ""

# --- Google Sheets ---
SERVICE_ACCOUNT_FILE = "service_account.json"   # путь к скачанному ключу
# SPREADSHEET_ID - в local_secrets.py (см. блок секретов выше)
WORKSHEET_NAME = "lots"                          # название листа (вкладки) внутри таблицы

# --- Правила сбора лотов агрегатора: фильтр поиска, лимиты страниц, паузы, сбои сайта ---
# С 05.11.2026 - в collect_rules.py (общий модуль ПК и сервера мини-аппа, без секретов: сервер собирает
# лоты агрегатора и сам, шаг 2 переезда в базу, TODO.md). Значения и пояснения - там; здесь они те же
# под старыми именами (config.SEARCH_PARAMS и т.д.).
from collect_rules import (SEARCH_PARAMS, MAX_PAGES, EXTRA_SEARCH_PARAMS, EXTRA_SEARCH_MAX_PAGES,  # noqa: E402
                           NO_NEW_LOTS_ALERT_DAYS, DELAY_BETWEEN_LOT_REQUESTS, DELAY_BETWEEN_SEARCH_PAGES,
                           SITE_MAX_ERRORS_IN_ROW, SITE_FAILED_SHARE_ALERT)

# Фото агрегатора лотам с площадок без фото (export_to_miniapp.borrow_aggregator_photos), с 03.11.2026.
BORROW_AGGREGATOR_PHOTOS = True

# Лоты, у которых приём заявок закончился этим числом дней назад (и раньше),
# удаляются из таблицы "lots" в начале каждого запуска main.py.
EXPIRED_LOT_DAYS = 3

# --- Обновление статуса и графика публичных предложений (main.py, шаг 4) ---
# Запросы к сайту бесплатные, но каждый - DELAY_BETWEEN_LOT_REQUESTS секунд
# (~700 идущих публичных предложений ~ 30 минут). Лимит - с запасом, чтобы
# каждое проверялось каждый день: при 300 (до 10.10.2026) лот перепроверялся
# раз в 2-3 дня, и закрывшиеся торги столько же висели как открытые.
# Не влезшие в лимит проверяются в следующий запуск (первыми - те, кого
# дольше всего не проверяли).
PUBLIC_OFFER_REFRESH_MAX_PER_RUN = 1000
# Лот перечитывается, если с прошлой проверки агрегатор сделал ночное
# обновление (AGGREGATOR_NIGHTLY_UPDATE - чуть позже, чем оно обычно
# заканчивается: по updated_at карточек это ~04:00-04:20) или прошло больше
# PUBLIC_OFFER_REFRESH_HOURS часов (днём агрегатор тоже закрывает отдельные
# торги). Итого: первый запуск за день проверяет всё, повторный через пару
# часов - ничего, вечерний - всё ещё раз. См. main._status_is_fresh.
AGGREGATOR_NIGHTLY_UPDATE = "04:30"
PUBLIC_OFFER_REFRESH_HOURS = 8

# --- Доливка photo_url для уже собранных лотов (backfill_photo_urls.py) ---
PHOTO_BACKFILL_MAX_PER_RUN = 200

# --- Оценка через TRONK (data.tronk.info) - ПЛАТНЫЙ API ---
# Ключ доступа (TRONK_API_KEY) - в local_secrets.py, см. начало файла.
TRONK_REGION_ID = None   # необязательно; справочник регионов - метод offersregion
# Жёсткий лимит платных запросов за ОДИН запуск evaluate_tronk.py.
# Это единственная реальная защита от случайного слива бюджета - держите
# число небольшим и повышайте осознанно, когда убедитесь, что всё работает верно.
TRONK_MAX_PER_RUN = 10
DELAY_BETWEEN_TRONK_REQUESTS = 1.5

# --- Доливка пробега (fill_missing_mileage.py) - тоже ПЛАТНО, но методы ---
# --- специально под пробег и на порядок дешевле, чем полная оценка -------
# --- avgpricebyvin. См. tronk_mileage.py.
#   "probeg"  - ~1.10 руб/запрос, одно самое свежее показание
#   "probeg2" - ~2.10 руб/запрос, история из нескольких источников (точнее)
MILEAGE_METHOD = "probeg"
MILEAGE_MAX_PER_RUN = 1000
DELAY_BETWEEN_MILEAGE_REQUESTS = 0.5

# --- ДТП по VIN (fill_dtp.py, с 19.10.2026) - ПЛАТНО, TRONK dtp ~0.6 руб/запрос (09.11.2026) ---
# Вся лента разово ~1400 VIN (~560 руб.), дальше только новые машины (~20 руб/день).
DTP_MAX_PER_RUN = 1500
# Через столько дней VIN спрашиваем снова (новые ДТП); «нет данных» - тоже.
DTP_TTL_DAYS = 180
DELAY_BETWEEN_DTP_REQUESTS = 0.3

# Средний годовой пробег, км. Используется в двух местах:
#   1) досчитать показание TRONK (probeg/probeg2) от его даты до сегодня
#      (fill_missing_mileage.py);
#   2) грубая оценка по году выпуска - ТОЛЬКО если пробега нет ни с
#      карточки лота, ни из TRONK (evaluate_autoru_browser.py,
#      evaluate_avito_browser.py).
# Значение - в feed_build.py (общий модуль ПК и сервера: сервер собирает ленту и сам, шаг 5 переезда).
from feed_build import ANNUAL_MILEAGE_KM  # noqa: E402  (16600)

# --- Оценка на Авито через эмуляцию браузера (evaluate_avito_browser.py) ---
# Не деньги, но всё равно защита от бана: жёсткий лимит лотов за один запуск.
AVITO_BROWSER_MAX_PER_RUN = 15
DELAY_BETWEEN_AVITO_BROWSER_REQUESTS = 5.0
# headless=False настоятельно рекомендуется: реальное окно браузера выглядит
# заметно "человечнее" для антибота (Qrator), чем headless-режим. Держите
# False, пока не убедитесь, что headless тоже проходит без банов.
AVITO_BROWSER_HEADLESS = False

# --- Оценка на Авто.ру через эмуляцию браузера (evaluate_autoru_browser.py) ---
# Лотов немного, торопиться некуда - лучше медленнее, но надёжнее.
AUTORU_MAX_PER_RUN = 300
DELAY_BETWEEN_AUTORU_REQUESTS = 3.0
AUTORU_HEADLESS = False  # см. комментарий выше про Avito - та же логика
# Сколько дней оценка Авто.ру из справочника по VIN (vin_cache.py) годится
# для того же автомобиля в новом лоте. Старше - лот оценивается заново:
# рынок за несколько месяцев заметно меняется.
from feed_build import AUTORU_ESTIMATE_TTL_DAYS  # noqa: E402  (60; значение - в feed_build.py, общем с сервером)
# Авто.ру не опознал машину вовсе (no_price без марки) - спросить снова через столько дней, а не через
# AUTORU_ESTIMATE_TTL_DAYS: 11-12.10.2026 форма два дня отдавала пустой ответ на все машины, и около 40 лотов
# (Camry, Sorento, Logan...) остались без оценки до декабря. Машина, которую Авто.ру правда не знает, стоит
# один запрос раз в две недели.
from feed_build import AUTORU_UNKNOWN_TTL_DAYS  # noqa: E402  (14; значение - в feed_build.py)
# Где живёт справочник по VIN (vin_cache.py), шаг 1 переезда сбора в базу сервера (04.11.2026, TODO.md):
# "sheet" - лист vin_cache (как было); "server" - база сервера (GET/POST /api/cars), лист - копия, пока
# VIN_STORE_MIRROR_SHEET (неделя двойной записи, потом лист станет только отображением). Переключать на
# "server" - только после выкладки сервера и переноса: python vin_cache.py --to-server.
VIN_STORE = "server"  # 05.11.2026: перенесено и сверено (2812 VIN, ответы справочника совпали у всех)
VIN_STORE_MIRROR_SHEET = True
# После новых оценок шаг 5 дозаполняет характеристики (объём, мощность, коробка, привод) у стольких
# машин со старой оценкой без них (до 13.10.2026 характеристики не сохранялись); 0 - выключено.
AUTORU_SPECS_PER_RUN = 150  # 25.10.2026: 30 -> 150, чтобы быстрее добрать кузов (около 1300 машин)

# --- Проверка фото подозрительно дешёвых лотов через Claude (check_damage_photos.py) ---
# Платно (Claude API). Проверяются только лоты "одна машина" с оценкой Авто.ру,
# у которых цена ниже середины рынка хотя бы на DAMAGE_CHECK_MIN_GAP процентов:
# огромный дисконт бывает от сгоревшей/разбитой машины (BAIC X35 2023 за 87 тыс.).
DAMAGE_CHECK_MIN_GAP = 40
DAMAGE_CHECK_PHOTOS = 4            # сколько фото лота смотреть (берутся по всей галерее)
DAMAGE_CHECK_MAX_PER_RUN = 200     # лимит лотов за запуск - защита бюджета
DAMAGE_CHECK_MODEL = "claude-opus-5-5"
# Цена модели, $ за 1 млн токенов (для оценки перед запуском и учёта расходов).
DAMAGE_CHECK_PRICE_USD = {"input": 4.0, "output": 20.0}
# Курс для учёта расходов в рублях - поправьте, если сильно ушёл.
USD_RUB = 85.0

# --- Автоматический режим: run_pipeline.py --auto (Планировщик заданий, automation.py) ---
# Месячный бюджет TRONK, руб.: платный шаг оплачивает не больше остатка
# (траты месяца - из expenses/ledger.csv). Кончился - шаг пропускается и
# приходит уведомление. Действует и при ручном запуске.
TRONK_MONTHLY_BUDGET_RUB = 1500  # 19.10.2026: было 1000, подняли под проверку ДТП всей ленты
# Кто платит TRONK за пробег (шаг 2) и ДТП (шаг 7) - шаг 3 переезда сбора в базу сервера (TODO.md, с 09.11.2026).
# False - ПК, как раньше (ключ в local_secrets.py, бюджет - строкой выше по журналу ПК). True - сервер
# мини-аппа (miniapp/backend/app/tronk.py): ПК отдаёт ему VIN, сервер сам смотрит справочник, лимит за день,
# месячный бюджет (HONESTLOT_TRONK_BUDGET в .env сервера) и платит; траты - в его таблице tronk_spend,
# в журнал ПК они приходят в конце прогона (expenses.pull_server_tronk). Откат - False.
TRONK_ON_SERVER = True  # 09.11.2026: включено, сервер выложен и проверен (запрос ДТП 0,6 ₽)
# Шаг 4 переезда (с 10.11.2026): что оценивать на Авто.ру, решает сервер по своей ленте
# (GET /api/work/estimates, estimate_tasks.py); лист среза только дополняет задания до шага 5б, оценки по
# госномеру уходят на сервер. False - отбор по листу, как раньше. Включать после выкладки сервера.
AUTORU_TASKS_FROM_SERVER = True  # 11.11.2026: сервер выложен, 25 оценок по госномеру из листа отданы (--sync)
# Авто.ру показал капчу: столько минут ждём, что её решат в окне браузера,
# потом шаг останавливается (оставшиеся лоты - в следующий прогон).
AUTORU_CAPTCHA_WAIT_MIN = 10
# Столько ошибок Авто.ру подряд - шаг останавливается (сайт лежит или блокирует).
AUTORU_MAX_ERRORS_IN_ROW = 5
PIPELINE_LOG_DAYS = 30          # сколько дней хранить логи прогонов (logs/)
PIPELINE_SUMMARY_DAYS = 7       # раз во сколько дней присылать сводку

# --- Учёт расходов (expenses.py): журнал и сводка в папке expenses/ на ПК ---
# Постоянные расходы - одна строка в журнал раз в месяц, при первом прогоне
# месяца. Формат ключа "Сервис: что". Сумма - по тарифу; если счёт пришёл
# другой - поправьте строку в expenses/ledger.csv.
FIXED_MONTHLY_COSTS = {
    "Yandex Cloud: ВМ + статический IP (мини-апп)": 1480,
}
# Предупреждать, если баланса TRONK хватит меньше чем на столько дней
# (по среднему расходу за 30 дней).
TRONK_LOW_BALANCE_DAYS = 5

# --- Дайджест в Telegram-канал (send_digest.py) ---
# TELEGRAM_BOT_TOKEN - в local_secrets.py, см. начало файла.
TELEGRAM_CHANNEL_ID = "@honestlot"
DIGEST_TEASER_COUNT = 3   # сколько лотов реально уйдёт в канал
DIGEST_PHOTO_POOL_SIZE = 7  # сколько лотов с фото набрать в пул для ручного отбора
DIGEST_FULL_COUNT = 100   # сколько лотов максимум положить в Telegraph-страницу (lots_top_gap сам по себе топ-50)

# --- Мини-апп honestlot (export_to_miniapp.py) ---
# Карточку лота на сайте торгов (все фото, график периодов публичного
# предложения, статус) перекачиваем, если кэш старше стольких дней. С 05.11.2026 -
# collect_rules.DETAILS_REFRESH_DAYS (то же правило у сервера, agg_collect.py).
from collect_rules import DETAILS_REFRESH_DAYS as MINIAPP_DETAILS_REFRESH_DAYS  # noqa: E402
