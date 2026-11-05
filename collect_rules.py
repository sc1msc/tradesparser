# -*- coding: utf-8 -*-
"""
Правила сбора лотов с агрегатора - общие для ПК (main.py) и сервера мини-аппа (miniapp/backend/app/
agg_collect.py, с 05.11.2026). Без секретов и без gspread: модуль копируется в образ сервера, как
etp_lots.py и parse_lot.py.

Зачем отдельно. Шаг 2 переезда сбора данных в базу сервера (TODO.md, «Сбор данных - прямо в базу
сервера»): сервер собирает лоты агрегатора сам, сначала в тени, рядом с ПК. Чтобы два сборщика
находили одно и то же, у них должны быть одни и те же фильтр поиска, паузы, лимиты страниц и правила
«какой лот брать». Раньше это жило в config.py (он тянет local_secrets.py) и в main.py (тянет
gspread и Google-таблицу) - сервер не может импортировать ни то, ни другое. Теперь значения здесь,
config.py берёт их отсюда (config.SEARCH_PARAMS и т.д. работают, как раньше), а функции main.py
(_final_deadline_passed, _uncategorized_car, CardFailures) - тонкие обёртки над этими. С 05.11.2026 здесь
же - когда перечитывать подробности лота и что такое лот-призрак (export_to_miniapp.py на ПК и agg_collect.py
на сервере).
"""
import datetime
import re

import bidding_schedule
import etp_lots

# --- Фильтр поиска на сайте торгов ---
# categorie_childs[0]=2 -> "Легковой транспорт" (взято из вашего примера ссылки)
# regions[0]=50 -> Московская область, regions[1]=77 -> г. Москва
SEARCH_PARAMS = {
    "categorie_childs[0]": 2,
    "regions[0]": 50,
    "regions[1]": 77,
    "trades-section[0]": "bankrupt",
    "history_only": 0,
}
MAX_PAGES = 20          # сколько страниц поиска обходить за один запуск (защита от бесконечного цикла)
# Второй поиск (main.search_uncategorized_cars, с 03.11.2026): машины, которые агрегатор не положил в
# «Легковой транспорт». Категорию убираем (None), ищем по тексту «VIN»; 03.11 - 2645 лотов, 24 на страницу
# (111 страниц, ~4 минуты). Читаем всю выдачу: из 33 таких машин 03.11 только 6 были среди 720 свежих.
EXTRA_SEARCH_PARAMS = {"categorie_childs[0]": None, "search": "VIN"}
# 0 - второй поиск выключен (включён 03.11.2026 вместе с выкладкой сборщиков Профита и АукционПРО).
EXTRA_SEARCH_MAX_PAGES = 150

# Новых лотов нет столько дней (по scraped_at самого свежего лота в "lots") -
# уведомление, каждый прогон, пока не появятся. С 11.10.2026 агрегатор перестал
# публиковать новые лоты: поиск отвечал как обычно, только всё в нём уже было
# в таблице, и прогоны с 14.10 шли без единого предупреждения. Обычно в день
# приходит 30-50 лотов, один пустой день (праздник) - ещё не повод.
NO_NEW_LOTS_ALERT_DAYS = 2

# --- Задержки между запросами (в секундах), чтобы не долбить сайты слишком часто ---
DELAY_BETWEEN_LOT_REQUESTS = 2.0
DELAY_BETWEEN_SEARCH_PAGES = 2.0

# --- Подробности лота для мини-аппа (фото, график, описание, статус: export_to_miniapp.py на ПК, agg_collect.py
# на сервере) ---
# Карточку лота перечитываем, если подробности старше стольких дней (на ПК - config.MINIAPP_DETAILS_REFRESH_DAYS).
# Так же часто - проверка фото агрегатора для лота с площадки без фото.
DETAILS_REFRESH_DAYS = 7
# Лоты-призраки. Агрегатор иногда создаёт страницу лота по ошибке и потом удаляет её (01.10.2026 - лот
# 7159530, дубль Renault Logan с другой ценой). Такая страница отдаётся с кодом 200, но без данных лота и с
# общим заголовком "Торги России" (parse_lot.LotNotFound). Если так было при двух проверках с разницей не
# меньше GHOST_CONFIRM_HOURS часов, лот - призрак: в ленту не идёт. Две проверки - чтобы кратковременный сбой
# сайта не скрыл живые лоты.
GHOST_CONFIRM_HOURS = 6
MSK = datetime.timezone(datetime.timedelta(hours=3))

# --- Сбои сайта торгов (CardFailures: main.py, export_to_miniapp.py, agg_collect.py на сервере) ---
# Столько карточек лотов подряд не прочиталось - сайт лежит (или сменил
# вёрстку): проход останавливается с уведомлением, остальные - в следующий
# прогон. Без этого перепроверка ~700 публичных предложений при лежащем сайте
# шла бы часами: на каждую карточку - до двух минут повторов (main.fetch).
SITE_MAX_ERRORS_IN_ROW = 10
# Не прочиталось больше этой доли карточек за проход (и не меньше трёх) -
# уведомление. Единичные таймауты сайта - норма, о них не пишем.
SITE_FAILED_SHARE_ALERT = 0.33


class CardFailures:
    """
    Сбои чтения карточек лотов за один проход (новые лоты, перепроверка
    публичных предложений, карточки для мини-аппа). Единичные сбои сайта -
    норма. Уведомление (alert - функция с текстом: на ПК automation.alert, на
    сервере - сообщение администратору) - если не прочиталась заметная
    доля карточек (SITE_FAILED_SHARE_ALERT) или несколько подряд
    (SITE_MAX_ERRORS_IN_ROW): тогда сайт лежит, и проход надо
    остановить, а не ждать повторов по каждой из сотен карточек.
    """

    def __init__(self, what, alert=print):
        self.what = what  # начало текста уведомления: "Перепроверка публичных предложений"
        self.alert = alert
        self.total = 0    # карточек обработано - прочитанных и нет
        self.failed = 0
        self.in_row = 0
        self.last_error = ""

    @property
    def stopped(self):
        return self.in_row >= SITE_MAX_ERRORS_IN_ROW

    def ok(self):
        self.total += 1
        self.in_row = 0

    def fail(self, error):
        """Карточка не прочиталась. -> True, если проход пора остановить."""
        self.total += 1
        self.failed += 1
        self.in_row += 1
        self.last_error = str(error)[:150]
        return self.stopped

    def report(self, planned=None):
        """Уведомление в конце прохода, если было о чём. planned - сколько
        карточек собирались прочитать (для "не проверено N")."""
        if self.stopped:
            left = planned - self.total if planned else 0
            self.alert(
                f"{self.what}: {self.in_row} карточек лотов подряд не прочитались (последняя ошибка: "
                f"{self.last_error}) - сайт торгов не отвечает или изменилась вёрстка. Проход остановлен"
                + (f", не проверено {left} из {planned} - в следующий прогон." if left > 0 else "."))
        elif self.failed >= 3 and self.failed > self.total * SITE_FAILED_SHARE_ALERT:
            self.alert(
                f"{self.what}: не прочитались {self.failed} из {self.total} карточек лотов (последняя "
                f"ошибка: {self.last_error}) - сайт торгов сбоит или изменилась вёрстка карточки.")


def final_deadline_passed(applications_end, periods_text, now):
    """Окончательный дедлайн - позднейшее из applications_end и конца
    графика (bidding_schedule.final_deadline). Нераспознанная дата -
    считаем, что не прошёл: лучше лишний раз перечитать карточку, чем
    пропустить лот."""
    try:
        end_dt = datetime.datetime.strptime(
            bidding_schedule.final_deadline(applications_end, periods_text), bidding_schedule.DATE_FORMAT)
    except (ValueError, TypeError):
        return False
    return end_dt < now


# Не легковая машина, хотя в названии «автомобиль» и VIN: грузовики, фургоны, прицепы (в «Легковом
# транспорте» агрегатора их нет, а без категории и в «Коммерческом» - полно).
COMMERCIAL_RE = re.compile(r"грузов|фургон|прицеп|автобус|самосвал|тягач|бортов|спецтехник|эвакуатор|автокран", re.I)


def uncategorized_car(lot_stub):
    """Лот поиска без подкатегории (category_ids: [1] «Транспорт и техника», [40] или пусто), а по названию -
    легковая машина: не грузовик, не фургон, не прицеп. Лоты «Коммерческого транспорта» ([1, 3, 51] и т.п.) не
    берём: там среди редких легковых (Opel Astra у ELECTRO-TORGI) - краны, прицепы, Газели и права требования
    (03.11.2026: 289 кандидатов с ними против 162 без них, из 36 машин сверки с tbankrot - 28 и 26)."""
    title = (lot_stub.get("title") or "").replace("*^^", "").replace("^^*", "")  # подсветка слова поиска
    return set(lot_stub.get("category_ids") or []) <= {1, 40} and etp_lots.is_vehicle(title) \
        and not COMMERCIAL_RE.search(title)


def _naive_dt(value):
    """ISO-время -> datetime без пояса, по Москве (ПК пишет так; время с поясом приводится к Москве). None - не
    разобралось."""
    try:
        dt = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt.astimezone(MSK).replace(tzinfo=None) if dt.tzinfo else dt


def hours_since(value, now=None):
    """Сколько часов прошло с ISO-времени value (now - без пояса, по Москве; по умолчанию - часы машины). None -
    время не разобралось."""
    dt = _naive_dt(value)
    return None if dt is None else ((now or datetime.datetime.now()) - dt).total_seconds() / 3600


def is_ghost(entry, now=None):
    """Подробности лота (запись кэша карточек ПК / source_lots.details на сервере): лот подтверждённо пропал с
    сайта - две проверки с разницей не меньше GHOST_CONFIRM_HOURS."""
    if not entry or entry.get("not_found_checks", 0) < 2:
        return False
    since = hours_since(entry.get("not_found_since"), now)
    return since is not None and since >= GHOST_CONFIRM_HOURS


def details_due(entry, now=None):
    """Подробности лота агрегатора пора перечитать: их нет, прошлое чтение упало, они старше
    DETAILS_REFRESH_DAYS или у лота «вне ЭТП» нет ссылки на ЕФРСБ (скачаны до 17.10.2026). Подозрение на призрак
    - перепроверка не чаще GHOST_CONFIRM_HOURS, подтверждённый призрак не перечитывается."""
    if entry and entry.get("not_found_checks"):
        if is_ghost(entry, now):
            return False
        last = hours_since(entry.get("not_found_checked_at"), now)
        return last is None or last >= GHOST_CONFIRM_HOURS
    if not entry or entry.get("error"):
        return True
    if "efrsb_url" not in entry and not entry.get("etp_url"):
        return True
    fetched = _naive_dt(entry.get("fetched_at"))
    if fetched is None:
        return True
    return (now or datetime.datetime.now()) - fetched > datetime.timedelta(days=DETAILS_REFRESH_DAYS)


def note_not_found(entry, now=None):
    """Карточка ответила, а лота на ней нет (parse_lot.LotNotFound) -> подробности с отметкой проверки (старые
    фото и описание остаются)."""
    now_iso = (now or datetime.datetime.now()).isoformat(timespec="seconds")
    entry = dict(entry or {})
    entry["not_found_checks"] = entry.get("not_found_checks", 0) + 1
    entry.setdefault("not_found_since", now_iso)
    entry["not_found_checked_at"] = now_iso
    return entry


def new_lot_row(lot_data, lot_stub, now):
    """Карточка нового лота агрегатора (parse_lot.parse_lot_html) + строка выдачи поиска -> строка листа lots
    (как её пишет main._add_new_lot): пробег - из карточки, иначе из названия в выдаче поиска."""
    row = dict(lot_data)
    row.pop("raw_lot", None)
    row["mileage_km"] = lot_data.get("mileage_km") or lot_stub.get("mileage_km")
    row["scraped_at"] = now.isoformat(timespec="seconds")
    row["status_checked_at"] = row["scraped_at"]
    return row
