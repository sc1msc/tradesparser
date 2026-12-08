# -*- coding: utf-8 -*-
r"""
Новые лоты прямо с электронных торговых площадок (ЭТП), без агрегатора.

Зачем. С 11.10.2026 агрегатор перестал публиковать новые лоты (поиск отвечал,
но всё в нём уже было в таблице), а и в обычное время пропускал часть лотов:
16.10.2026 на ТоргГрупп по Москве и области шёл приём заявок по 251 лоту, у нас
было 157, из недостающих 90 - машины (44 выставлены в октябре, 46 - в
июле-сентябре). Сбор с площадок идёт ВМЕСТЕ с агрегатором, а не вместо: для
площадок без своего сборщика агрегатор остаётся единственным источником.

Кто собирает. Сервер мини-аппа (miniapp/backend/app/etp_collect.py, фоновый
поток) несколько раз в сутки обходит площадки и складывает лоты в свою базу.
ПК забирает их в шаге 1 одним запросом (GET /api/etp-lots, main.pull_etp_lots)
и дописывает в лист lots то, чего там нет. В таблицу пишет только ПК: прогон
удаляет строки и держит номера строк в памяти, и запись с сервера посреди
прогона сдвинула бы их (решение владельца 16.10.2026).

Идентификатор. По 127-ФЗ (ст. 110, 139) машина проходит торги -> повторные
торги -> публичное предложение; каждые торги - своё сообщение в ЕФРСБ и свой
номер на площадке, в одних торгах может быть несколько лотов. Строка листа -
лот торгов (своя цена, срок, статус, итог); машина - VIN (мини-апп собирает
лоты одной машины, избранное следует за машиной). Ключ строки - лот на площадке
(listing_key: адрес страницы лота), а не номер ЕФРСБ: изменение объявления
публикуется в ЕФРСБ отдельным сообщением с новым номером, хотя торги те же, а
адрес лота на площадке не меняется. Номер ЕФРСБ хранится полем (efrsb_number).
lot_id - число (мини-апп и ссылки «Поделиться» вида lot<цифры>): лоты агрегатора
сохраняют его номера, лоты с площадок получают ETP_ID_BASE + код площадки *
10^8 + номер лота на площадке - всегда тот же для того же лота, без таблиц
соответствия (lot_id_for). У МЭТС лот - «<номер торгов>-<номер лота>», номер для
lot_id - номер торгов * 100 + номер лота.

Повторы (Dedup). Тот же лот у агрегатора узнаётся по адресу лота на ЭТП (у лотов
агрегатора он в etp_url), иначе - по VIN среди открытых лотов (одна машина
одновременно только в одних торгах) или по названию и начальной цене.

Что отдаёт сборщик (read_lot) - те же поля, что parse_lot.parse_lot_html у
карточки агрегатора (статусы - словами агрегатора, даты - "ГГГГ-ММ-ДД ЧЧ:ММ:СС"),
плюс то, чего у агрегатора нет: photos (все фото - оригиналы с площадки, без
водяных знаков агрегатора), periods (график для кэша мини-аппа), efrsb_number,
trade_number, lot_number, applications_count (число поданных заявок).

Площадки (ТоргГрупп, МЭТС, с 19.10.2026 ЦДТ и Lot-online, с 02.11.2026 площадки на движке Fogsoft - класс
Fogsoft, регион машины только по тексту лота, property_region) - классы с host, platform, list_lots(get) и read_lot(get, url);
cars_only - список уже отфильтрован категорией «легковой» самой площадки. Новая
площадка: класс + запись в COLLECTORS и в PLATFORM_CODES (код не менять, на нём
держатся номера лотов). get(url) -> текст страницы (на сервере - status_refresh.
fetch, в проверках - подмена). Модуль общий для ПК и сервера (Docker-образ
копирует его, как etp_status.py). Без зависимостей.
"""
import datetime
import html as html_lib
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import bidding_schedule
import etp_status
import lot_metrics
import nextjs_json

ETP_ID_BASE = 9_000_000_000
ETP_ID_PLATFORM_STEP = 100_000_000
# Код площадки в номере лота. Только дописывать: смена кода сменит номера лотов.
PLATFORM_CODES = {"bankrot.torggroup.org": 1, "m-ets.ru": 2, "torgi.cdtrf.ru": 3, "sales.lot-online.ru": 4,
                  # с 02.11.2026 - площадки на движке Fogsoft (класс Fogsoft)
                  "bankrupt.centerr.ru": 5, "torgi.arbbitlot.ru": 6, "bankrupt.etpu.ru": 7, "etpugra.ru": 8,
                  "utpl.ru": 9, "torgibankrot.ru": 10, "bankrupt.tender.one": 11, "www.meta-invest.ru": 12,
                  "utender.ru": 13,
                  # с 02.11.2026 - витрина Альфалота (класс Alfalot)
                  "ecosystem.alfalot.ru": 14,
                  # с 03.11.2026 - новый сайт Профита (класс Profit) и АукционПРО (класс AuPro)
                  "etp-profit.ru": 15, "au-pro.ru": 16,
                  # с 18.11.2026 - Фабрикант (класс Fabrikant): номер - процедура * 10 + лот
                  "www.fabrikant.ru": 17}

# Регионы сбора (как SEARCH_PARAMS агрегатора в config.py) - названия как у агрегатора.
REGIONS = {77: "г. Москва", 50: "Московская область"}

DATE_FORMAT = bidding_schedule.DATE_FORMAT


def lot_id_for(host, number):
    """Номер лота с площадки для листа и мини-аппа. Неизвестная площадка / не число - None."""
    code = PLATFORM_CODES.get((host or "").lower())
    try:
        number = int(number)
    except (TypeError, ValueError):
        return None
    if code is None or not 0 < number < ETP_ID_PLATFORM_STEP:
        return None
    return str(ETP_ID_BASE + code * ETP_ID_PLATFORM_STEP + number)


def is_etp_lot_id(lot_id):
    """Лот собран с площадки (а не с агрегатора, у которого номера ~7 млн)."""
    try:
        return int(str(lot_id).strip()) >= ETP_ID_BASE
    except (TypeError, ValueError):
        return False


def listing_key(url):
    """Адрес лота на ЭТП -> ключ для сравнения: без схемы, www, регистра хоста, якоря и
    завершающего "/". Пусто/ЕФРСБ/агрегатор - None (у торгов «вне ЭТП» лота на ЭТП нет)."""
    if not url or not url.startswith("http") or "fedresurs" in url or etp_status.AGGREGATOR_HOST in url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return None
    key = host + parts.path.rstrip("/")
    return key + ("?" + parts.query if parts.query else "")


# --- что считать машиной: как категория «легковые» у агрегатора (легковые и
# лёгкие фургоны; грузовиков, спецтехники и недвижимости в листе нет) ---
_VEHICLE_WORDS = re.compile(r"автомоб|легков|транспортн\w*\s+средств|\bтс\b|фургон|кроссовер|внедорожник", re.I)
_NOT_VEHICLE = re.compile(
    r"трактор|экскаватор|погрузчик|самосвал|автобус|мотоцикл|мототранспорт|мопед|скутер|полуприцеп|тягач|катер|"
    r"лодк|яхт|грузов\w*\s+бортов|\bК?АМАЗ\b|\bМАЗ\b|"
    r"квадроцикл|снегоход|комбайн|бульдозер|автокран|спецтехник|квартир|комнат[аы]\b|помещени|земельн|"
    r"жилой\s+дом|здани|сооружени|нежил|гараж|машино-?мест", re.I)


def is_vehicle(title, description=""):
    """Легковая машина (или лёгкий фургон) по названию лота: VIN или слова «автомобиль»,
    «легковой», «транспортное средство», и ничего из спецтехники и недвижимости."""
    title = title or ""
    if _NOT_VEHICLE.search(title):
        return False
    return bool(lot_metrics.find_vin(title) or _VEHICLE_WORDS.search(title)
                or (lot_metrics.find_vin(description or "") and _VEHICLE_WORDS.search(description or "")))


# --- общий разбор страниц ---

def text_of(fragment):
    """HTML-фрагмент -> текст в одну строку."""
    text = re.sub(r"<br\s*/?>", " ", fragment or "", flags=re.I)
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text, flags=re.S | re.I)
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def money(value):
    """«1 600 000,00» -> 1600000; пусто/мусор -> None."""
    s = re.sub(r"[^\d,.]", "", (value or "").replace("\xa0", "")).replace(",", ".")
    try:
        return int(round(float(s))) if s else None
    except ValueError:
        return None


def ru_datetime(value):
    """«21.01.2027 08:00» -> «2027-01-21 08:00:00» (формат дат листа); не дата - None."""
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})(?:\s+(\d{1,2}):(\d{2}))?", value or "")
    if not m:
        return None
    d, mo, y, hh, mm = m.groups()
    try:
        return datetime.datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0)).strftime(DATE_FORMAT)
    except ValueError:
        return None


def phone_digits(value):
    """«+7 (912) 323-03-56» -> «9123230356» (как телефоны агрегатора в листе)."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    return digits or None


# Статус лота на площадке -> подпись, как пишет агрегатор (их понимают
# bidding_schedule.is_closed_status, lots.py мини-аппа и подборки).
STATUS_ANNOUNCED = "Торги объявлены"
STATUS_OPEN = "Идёт приём заявок"
STATUS_PENDING = "Приём заявок завершён"


def aggregator_status(raw):
    """Статус площадки -> (подпись агрегатора, state etp_status). Лот, который ещё не
    опубликован или отклонён площадкой, - (None, None)."""
    t = etp_status._norm(raw)
    if not t or "отклонен" in t or "ожидание подтверждения" in t:
        return None, None
    if t.startswith("подтвержден") or "объявлен" in t or "извещение опубликовано" in t:  # последнее - Fogsoft
        return STATUS_ANNOUNCED, "open"
    if "ожидание начала" in t or "обработка заявок" in t or "идет торг" in t:  # ТоргГрупп: заявки уже не принимают
        return STATUS_PENDING, "pending"
    found = etp_status.classify(t)
    if found is None:
        return None, None
    state, outcome = found
    if state == "closed":
        return etp_status.OUTCOME_TEXT[outcome], state
    if state == "pending":
        return STATUS_PENDING, "pending"
    return STATUS_OPEN, "open"


# --- ТоргГрупп (bankrot.torggroup.org) ---

class TorgGroup:
    """Список лотов - /Trade/AllSearch (фильтры: регион, статус лота; 20 строк на
    страницу, свежие торги сверху), лот - /TradeLot/View/<id> (статус, цены, график,
    фото, номер ЕФРСБ), торги - /Trade/View/<id> (организатор, управляющий, должник).
    Всё - обычные страницы без скриптов и защиты от ботов (проверено 16.10.2026)."""

    host = "bankrot.torggroup.org"
    platform = "Электронная торговая площадка «ТоргГрупп»"
    base = "https://bankrot.torggroup.org"
    # Статусы лота в фильтре списка: 32 «Подтвержден» (торги объявлены, приём ещё не
    # начался), 34 «Прием заявок». Остальные новых лотов не дают.
    list_states = (32, 34)
    trade_types = "32,1,33,34"  # аукционы, публичные предложения, конкурсы
    page_size = 20
    max_pages = 30  # защита от бесконечного цикла (16.10.2026 - не больше 9 страниц)

    def lot_id_from_url(self, url):
        m = re.search(r"/TradeLot/View/(\d+)", url or "")
        return lot_id_for(self.host, m.group(1)) if m else None

    def list_url(self, region, state, page):
        return (f"{self.base}/Trade/AllSearch?pageSize={self.page_size}&currentPage={page}&sortBy=TradeId"
                f"&asc=False&types={self.trade_types}&RegionId={region}&LotStateId={state}")

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub]: url, key, lot_number, trade_number, title, price_start, applications_start,
        applications_end, list_status, region. Только машины (is_vehicle)."""
        out = {}
        for region in regions:
            for state in self.list_states:
                for page in range(1, self.max_pages + 1):
                    html = get(self.list_url(region, state, page))
                    rows = self.parse_list(html)
                    for stub in rows:
                        stub["region"] = REGIONS.get(region)
                        out.setdefault(stub["key"], stub)
                    if sleep:
                        sleep()
                    total = re.search(r"TotalPages=(\d+)", html)
                    if not rows or not total or page >= int(total.group(1)):
                        break
        return [s for s in out.values() if is_vehicle(s["title"])]

    def parse_list(self, html):
        stubs = []
        for tr in re.findall(r"<tr.*?</tr>", html or "", re.S):
            lot = re.search(r'href="/TradeLot/View/(\d+)"', tr)
            if not lot:
                continue
            cells = [text_of(c) for c in re.findall(r"<td.*?</td>", tr, re.S)]
            if len(cells) < 8:
                continue
            url = f"{self.base}/TradeLot/View/{lot.group(1)}"
            stubs.append({
                "url": url, "key": listing_key(url), "lot_number": lot.group(1), "trade_number": cells[0],
                "title": cells[2], "price_start": money(cells[3]), "applications_start": ru_datetime(cells[5]),
                "applications_end": ru_datetime(cells[6]), "list_status": cells[7],
            })
        return stubs

    @staticmethod
    def sections(html):
        """Пары «подпись: значение» страницы по разделам (<label> - заголовок раздела):
        {(раздел, подпись): значение}; без раздела - (\"\", подпись)."""
        out = {}
        section = ""
        token = re.compile(r'<label>(.*?)</label>|<div class="left_column">(.*?)</div>\s*'
                           r'<div class="right_column">(.*?)</div>', re.S)
        for m in token.finditer(html or ""):
            if m.group(1) is not None:
                section = text_of(m.group(1))
                continue
            label = text_of(m.group(2)).rstrip(":").strip()
            out.setdefault((section, label), text_of(m.group(3)))
        return out

    @staticmethod
    def field(sections, label, section=None):
        """Значение по началу подписи (подписи длинные: «Дата и время (МСК) окончания ...»)."""
        label = label.lower()
        for (sec, lab), value in sections.items():
            if lab.lower().startswith(label) and (section is None or sec.lower().startswith(section.lower())):
                return value
        return None

    def parse_periods(self, html):
        """Интервалы снижения цены -> [{begin, end, bid_end, price}] (как bidding_periods агрегатора)."""
        m = re.search(r'id="divLotIntervalViewTable".*?<tbody>(.*?)</tbody>', html or "", re.S)
        periods = []
        for tr in re.findall(r"<tr.*?</tr>", m.group(1) if m else "", re.S):
            cells = [text_of(c) for c in re.findall(r"<td.*?</td>", tr, re.S)]
            if len(cells) < 7:
                continue
            begin, _, bid_end, end = (ru_datetime(c) for c in cells[:4])
            price = money(cells[6])
            if bid_end and price:
                periods.append({"begin": begin, "end": end or bid_end, "bid_end": bid_end, "price": price})
        periods.sort(key=lambda p: p["bid_end"])
        return periods

    def read_lot(self, get, url, with_trade=True):
        """Страница лота (+ страница торгов, если with_trade) -> поля строки листа (как
        parse_lot.parse_lot_html) и данные для мини-аппа. Лот не опубликован - parse_error."""
        html = get(url)
        number = re.search(r"/TradeLot/View/(\d+)", url)
        s = self.sections(html)
        f = lambda label, section=None: self.field(s, label, section)  # noqa: E731
        title = f("Наименование", "Информация о лоте") or f("Наименование")
        raw_status = f("Статус", "Информация о лоте") or ""
        status, state = aggregator_status(raw_status)
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({raw_status or 'пусто'})"}
        head = re.search(r"Информация об?\s+(аукционе|публичном предложении|конкурсе)\s*№\s*(\d+)", text_of(html))
        kind = head.group(1) if head else ""
        trade_number = head.group(2) if head else None
        open_form = (f("Форма представления предложений") or "").lower().startswith("откр")
        if kind == "публичном предложении":
            trade_kind = ("Открытые" if (f("Форма проведения") or "").lower().startswith("откр") else "Закрытые") \
                + " торги посредством публичного предложения"
        elif kind == "конкурсе":
            trade_kind = "Открытый конкурс"
        else:
            trade_kind = "Открытый аукцион с " + ("открытой" if open_form else "закрытой") \
                + " формой представления предложений о цене"
        periods = self.parse_periods(html)
        packed = bidding_schedule.pack_periods(periods)
        price_start = money(f("Начальная цена продажи"))
        price_current = money(f("Текущая цена")) or price_start
        description = f("Сведения об имуществе") or title
        photos = page_photos(url, html) or []
        applications_end = ru_datetime(f("Дата и время (МСК) окончания представления заявок"))
        count = re.search(r"Количество предоставленных заявок[^:]*:\s*(\d+)", html)
        region = f("Регион местонахождения имущества")
        if region and region.replace(" ", "").lower() in ("г.москва", "москва"):
            region = REGIONS[77]
        data = {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title,
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": lot_metrics.find_vin(title) or lot_metrics.find_vin(description),
            "vins_all": lot_metrics.lot_vins((title + " " + description).upper()),
            "plate": lot_metrics.find_plate(title) or lot_metrics.find_plate(description),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": photos[0]["full"] if photos else None,
            "photos": photos,
            "region": region,
            "price_start": price_start,
            "price_current": price_current,
            "currency": "RUB",
            "trade_kind": trade_kind,
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": ru_datetime(f("Дата и время (МСК) начала представления заявок")),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": ru_datetime(f("Дата и время (МСК) начала представления предложений")),
            "description": description,
            "efrsb_number": f("Номер сообщения в ЕФРСБ"),
            "trade_number": trade_number,
            "lot_number": number.group(1) if number else None,
            "applications_count": int(count.group(1)) if count else None,
        }
        if with_trade and trade_number:
            data.update(self.read_trade(get, trade_number))
        return data

    def read_trade(self, get, trade_number):
        """Страница торгов: организатор, контакт, управляющий, должник."""
        return self.trade_fields(self.sections(get(f"{self.base}/Trade/View/{trade_number}")))

    @classmethod
    def trade_fields(cls, s):
        """Разделы страницы торгов (sections) -> организатор, контакт, управляющий, должник."""
        f = lambda label, section: cls.field(s, label, section)  # noqa: E731
        debtor = " ".join(x for x in (f("Фамилия", "Сведения о должнике"), f("Имя", "Сведения о должнике"),
                                      f("Отчество", "Сведения о должнике")) if x) \
            or f("Полное наименование", "Сведения о должнике") or f("Наименование", "Сведения о должнике")
        # в «Полном наименовании» бывает СНИЛС вместо имени («152-600-736 31», АукционПРО 03.11.2026)
        organizer = next((x for x in (f("Полное наименование", "Организатор торгов"), f("Сокращенное", "Организатор торгов"))
                          if x and re.search(r"[А-ЯЁA-Zа-яёa-z]", x)), None)
        return {
            "organizer_name": organizer,
            "organizer_phone": phone_digits(f("Телефон", "Контактное лицо")),
            "organizer_email": f("E-mail", "Контактное лицо"),
            "manager_name": f("ФИО", "Арбитражный управляющий"),
            "manager_sro": f("Наименование организации", "Арбитражный управляющий"),
            "debtor_name": debtor or None,
            "debtor_inn": f("ИНН", "Сведения о должнике"),
        }


# --- АукционПРО (au-pro.ru) ---

class AuPro(TorgGroup):
    """АукционПРО - движок ТоргГрупп (проверено 03.11.2026): те же /Trade/AllSearch, /TradeLot/View/<id>,
    /Trade/View/<id>, разделы страниц и график «Интервалы снижения цены» (parse_periods), фото /Picture/Show/<id>.
    Отличия: фильтры списка (регион, статус) площадка не применяет - список короткий (03.11.2026 - 280 лотов, 14
    страниц по 20, из них 109 машин), читаем его весь; в разделе торгов на странице лота подписи склеены («Форма
    торга ... Наименование: ... Дата начала ...»), поэтому вид торгов, сроки и должник - со страницы торгов;
    начальная цена - «Начальная цена, руб»; регион имущества площадка не указывает - место машины по тексту лота
    (property_region), иначе регион должника (ИНН, суд, номер дела -> debtor_region). Колонки строки списка:
    торги, должник, № лота, название, цена, организатор, начало и окончание приёма заявок, статус, победитель."""

    host = "au-pro.ru"
    hosts = {"au-pro.ru", "www.au-pro.ru"}
    platform = "Общество с ограниченной ответственностью «АУКЦИОНПРО»"  # как у агрегатора
    base = "https://au-pro.ru"
    max_pages = 40
    open_statuses = ("прием заявок", "подтвержден")

    def __init__(self):
        self._regions = {}   # ключ лота -> регион (по тексту или должнику; None)
        self._trades = {}    # номер торгов -> (регион должника, разделы страницы торгов)
        self._pages = {}     # адрес -> страница лота, прочитанная в этом обходе

    def list_url(self, page):
        return f"{self.base}/Trade/AllSearch?pageSize={self.page_size}&currentPage={page}&sortBy=TradeId&asc=False"

    def parse_list(self, html):
        stubs = []
        for tr in re.findall(r"<tr.*?</tr>", html or "", re.S):
            lot = re.search(r'href="/TradeLot/View/(\d+)"', tr)
            trade = re.search(r'href="/Trade/View/(\d+)"', tr)
            cells = [text_of(c) for c in re.findall(r"<td.*?</td>", tr, re.S)]
            if not lot or len(cells) < 9:
                continue
            url = f"{self.base}/TradeLot/View/{lot.group(1)}"
            stubs.append({
                "url": url, "key": listing_key(url), "lot_number": lot.group(1),
                "trade_number": trade.group(1) if trade else cells[0], "title": cells[3],
                "price_start": money(cells[4]), "applications_start": ru_datetime(cells[6]),
                "applications_end": ru_datetime(cells[7]), "list_status": cells[8],
            })
        return stubs

    def _trade(self, get, number, sleep=None):
        """Страница торгов (одна на все лоты торгов) -> (регион должника, разделы). Не прочиталась - (None, {})."""
        if number not in self._trades:
            try:
                html = get(f"{self.base}/Trade/View/{number}")
            except Exception as e:  # noqa: BLE001 - лот без должника возьмём в следующем обходе
                print(f"  АукционПРО: страница торгов {number} не прочиталась: {e}")
                return None, {}
            if sleep:
                sleep()
            s = self.sections(html)
            self._trades[number] = (debtor_region(None, self.field(s, "ИНН", "Сведения о должнике"),
                                                  self.field(s, "Наименование арбитражного суда"),
                                                  self.field(s, "Номер дела о банкротстве")), s)
        return self._trades[number]

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub] машин Москвы и области: url, key, lot_number, trade_number, title, price_start,
        applications_start, applications_end, list_status, region."""
        stubs, seen = [], set()
        for page in range(1, self.max_pages + 1):
            rows = self.parse_list(get(self.list_url(page)))
            new = [s for s in rows if s["key"] not in seen]
            seen.update(s["key"] for s in rows)
            stubs += new
            if sleep:
                sleep()
            if len(rows) < self.page_size or not new:
                break
        if not stubs:
            raise ValueError("АукционПРО: список лотов пуст")
        today = datetime.datetime.now().strftime(DATE_FORMAT)
        wanted = {REGIONS[r] for r in regions if r in REGIONS}
        self._pages = {}
        out = []
        for s in stubs:
            if not etp_status._norm(s["list_status"]).startswith(self.open_statuses) or not is_vehicle(s["title"]):
                continue
            if s["applications_end"] and s["applications_end"] < today:
                continue
            if s["key"] not in self._regions:
                try:
                    html = get(s["url"])
                except Exception as e:  # noqa: BLE001 - лот возьмём в следующем обходе
                    print(f"  АукционПРО: страница лота {s['url']} не прочиталась: {e}")
                    continue
                if sleep:
                    sleep()
                self._pages[s["url"]] = html
                sec = self.sections(html)
                region = property_region(" ".join(x for x in (s["title"], self.field(sec, "Сведения об имуществе")) if x))
                if region is None:  # место машины не названо - регион должника
                    region = self._trade(get, s["trade_number"], sleep)[0]
                self._regions[s["key"]] = region
            s["region"] = self._regions[s["key"]]
            if s["region"] in wanted:
                out.append(s)
        return out

    def read_lot(self, get, url, with_trade=True, now=None):
        """Страница лота + страница торгов -> поля строки листа и данные для мини-аппа."""
        html = self._pages.pop(url, None) or get(url)
        number = re.search(r"/TradeLot/View/(\d+)", url or "")
        s = self.sections(html)
        lot_sec = "Информация о лоте"
        f = lambda label: self.field(s, label, lot_sec)  # noqa: E731
        # подпись названия склеена с номером лота: «Номер № 1 Наименование»
        title = next((v for (sec, lab), v in s.items() if sec.startswith(lot_sec) and lab.endswith("Наименование")), None)
        raw_status = f("Статус") or ""
        status, state = aggregator_status(raw_status)
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({raw_status or 'пусто'})"}
        head = re.search(r"Информация об?\s+(аукционе|публичном предложении|конкурсе)\s*№\s*(\d+)", text_of(html))
        kind = head.group(1) if head else ""
        trade_number = head.group(2) if head else None
        trade_region, ts = self._trade(get, trade_number) if trade_number and with_trade else (None, {})
        t = lambda label: self.field(ts, label)  # noqa: E731
        if kind == "публичном предложении":
            trade_kind = ("Закрытые" if (t("Форма торга по составу") or "").lower().startswith("закр") else "Открытые") \
                + " торги посредством публичного предложения"
        elif kind == "конкурсе":
            trade_kind = "Открытый конкурс"
        else:
            trade_kind = "Открытый аукцион с " \
                + ("закрытой" if (t("Форма представления предложений") or "").lower().startswith("закр") else "открытой") \
                + " формой представления предложений о цене"
        periods = self.parse_periods(html)
        packed = bidding_schedule.pack_periods(periods)
        price_start = money(f("Начальная цена"))
        now_text = (now or datetime.datetime.now()).strftime(DATE_FORMAT)
        current = next((p["price"] for p in periods if p["bid_end"] > now_text), None)
        description = f("Сведения об имуществе") or title
        text = f"{title} {description}"
        photos = page_photos(url, html) or []
        applications_end = ru_datetime(t("Дата окончания представления заявок"))
        region = self._regions.get(listing_key(url)) or property_region(text) or trade_region
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title[:300],
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": lot_metrics.find_vin(text),
            "vins_all": lot_metrics.lot_vins(text.upper()),
            "plate": lot_metrics.find_plate(text),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": photos[0]["full"] if photos else None,
            "photos": photos,
            "region": region if region in REGIONS.values() else None,
            "price_start": price_start,
            "price_current": current or money(f("Текущая цена")) or price_start,
            "currency": "RUB",
            "trade_kind": trade_kind,
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": ru_datetime(t("Дата начала представления заявок")),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": ru_datetime(t("Дата проведения")) if kind == "аукционе" else None,
            "description": description,
            "efrsb_number": t("Номер сообщения в ЕФРСБ") or f("Номер сообщения в ЕФРСБ"),
            "trade_number": trade_number,
            "lot_number": number.group(1) if number else None,
            "applications_count": None,
            **(self.trade_fields(ts) if ts else {}),
        }


# --- МЭТС (m-ets.ru) ---

class Mets:
    """Список лотов - /search?q=<фильтры JSON-ом в base64> (категория «Легковой автомобиль»,
    регионы, «идёт приём заявок»; 20 лотов на страницу), лот - /<номер торгов>-<номер лота>:
    на одной странице всё - статус, цены, график снижения, сроки, характеристики машины (марка,
    модель, двигатель, мощность, пробег, привод, коробка, VIN), должник, управляющий, номер
    ЕФРСБ, организатор, фото (с водяным знаком самой МЭТС). Пускает только российские адреса:
    с ВМ открывается, с ПК под VPN - 403 (проверено 16.10.2026)."""

    host = "m-ets.ru"
    platform = "Межрегиональная электронная торговая система"
    base = "https://m-ets.ru"
    cars_only = True  # список уже отфильтрован категорией площадки, is_vehicle по названию не нужен
    max_pages = 40    # защита от бесконечного цикла (16.10.2026 - 16 страниц)

    def lot_id_from_url(self, url):
        """«/240658-1» -> номер торгов * 100 + номер лота (лотов в торгах меньше 100)."""
        m = re.search(r"/(\d+)-(\d+)/?$", url or "")
        if not m or int(m.group(2)) >= 100:
            return None
        return lot_id_for(self.host, int(m.group(1)) * 100 + int(m.group(2)))

    def list_url(self, page):
        import base64
        query = {"search_category": "1", "stat[]": ["1"], "xregion[]": sorted(str(r) for r in REGIONS)}
        q = base64.b64encode(json.dumps(query, separators=(",", ":")).encode()).decode().rstrip("=")
        return f"{self.base}/search?q={q}" + (f"&page={page}" if page > 1 else "")

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub]: url, key, lot_number, trade_number, title, price_start, region, list_status."""
        out = {}
        for page in range(1, self.max_pages + 1):
            html = get(self.list_url(page))
            rows = self.parse_list(html)
            for stub in rows:
                out.setdefault(stub["key"], stub)
            if sleep:
                sleep()
            last = re.search(r'class="end link"[^>]*>(\d+)<', html or "")
            if not rows or page >= (int(last.group(1)) if last else page):
                break
        return list(out.values())

    def parse_list(self, html):
        stubs = []
        for card in re.split(r'<div[^>]*class="card-so"', html or "")[1:]:
            link = re.search(r'href="(\d+)-(\d+)"', card)
            if not link:
                continue
            title = re.search(r'<div class="title">(.*?)</div>', card, re.S)
            place = re.search(r'search-item-location">\s*<span>(.*?)</span>', card, re.S)
            cost = re.search(r'<div class="cost[^"]*"[^>]*>(.*?)</div>', card, re.S)
            url = f"{self.base}/{link.group(1)}-{link.group(2)}"
            stubs.append({
                "url": url, "key": listing_key(url), "trade_number": link.group(1), "lot_number": link.group(2),
                "title": text_of(title.group(1)) if title else "", "price_start": money(text_of(cost.group(1)))
                if cost else None, "region": text_of(place.group(1)) if place else None, "list_status": "приём заявок",
            })
        return stubs

    @staticmethod
    def sections(html):
        """Поля страницы лота: {(раздел, подпись): значение}. Раздел - строка-заголовок
        (lot-info-item title: «Сведения о должнике», «Финансовый управляющий», «Организатор торгов»…)."""
        out = {}
        section = ""
        item = re.compile(r'<div class="lot-info-item( title)?[^"]*">\s*<div class="title">(.*?)</div>\s*'
                          r'(?:<div class="value">(.*?)</div>)?', re.S)
        for m in item.finditer(html or ""):
            label = text_of(m.group(2)).rstrip(":").strip()
            if m.group(1):
                section = label
                continue
            out.setdefault((section, label), text_of(m.group(3) or ""))
        return out

    @staticmethod
    def field(sections, label, section=None):
        """Значение по подписи (подпись содержит label; раздел - начинается с section)."""
        label = label.lower()
        for (sec, lab), value in sections.items():
            if label in lab.lower() and (section is None or section.lower() in sec.lower()):
                return value
        return None

    def parse_periods(self, html):
        """График снижения цены -> [{begin, end, bid_end, price}] и цена текущего периода
        (строка data-status='1')."""
        m = re.search(r"График снижения цены.*?<tbody>(.*?)</tbody>", html or "", re.S)
        periods, current = [], None
        for tr in re.findall(r"<tr[^>]*>.*?</tr>", m.group(1) if m else "", re.S):
            cells = [text_of(c) for c in re.findall(r"<td.*?</td>", tr, re.S)]
            if len(cells) < 4:
                continue
            begin, end, price = ru_datetime(cells[1]), ru_datetime(cells[2]), money(cells[3])
            if end and price:
                periods.append({"begin": begin, "end": end, "bid_end": end, "price": price})
                if "data-status='1'" in tr or 'data-status="1"' in tr:
                    current = price
        periods.sort(key=lambda p: p["bid_end"])
        return periods, current

    def read_lot(self, get, url, with_trade=True):
        """Страница лота -> поля строки листа и данные для мини-аппа (with_trade не нужен: всё на
        одной странице). Нет названия или статуса - parse_error. В торгах несколько лотов - разбираем
        только блок лота из адреса (etp_status.mets_lot_html)."""
        html = etp_status.mets_lot_html(url, get(url))
        number = re.search(r"/(\d+)-(\d+)$", url.rstrip("/"))
        s = self.sections(html)
        f = lambda label, section=None: self.field(s, label, section)  # noqa: E731
        head = re.search(r'<h2 class="lot-title[^"]*"[^>]*>(.*?)(?:<span ellipse|</h2>)', html or "", re.S)
        title = text_of(head.group(1)) if head else None
        raw = re.search(r'class="value lot-status-name"[^>]*>([^<]*)<', html or "")
        raw_status = raw.group(1).strip() if raw else ""
        status, state = aggregator_status(raw_status)
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({raw_status or 'пусто'})"}
        periods, current = self.parse_periods(html)
        packed = bidding_schedule.pack_periods(periods)
        price_start = money((f("Начальная цена продажи") or "").split("руб")[0])
        # описание имущества - в <span itemprop="description"> (в подписи поля - латинская «C» и значок
        # «Проверено модератором», общим разбором полей его не взять)
        desc = re.search(r'itemprop="description">(.*?)</div>', html or "", re.S)
        description = (text_of(desc.group(1)) if desc else "") or title
        vin = (f("Идентификационный номер (VIN)") or "").strip().upper()
        vin = vin if len(vin) == 17 else (lot_metrics.find_vin(title) or lot_metrics.find_vin(description))
        mileage = money(f("Пробег"))
        photos = page_photos(url, html) or []
        applications_end = ru_datetime(f("Окончание предоставления заявок"))
        count = re.search(r"Количество заявок:\s*(\d+)", html)
        region = f("Регион местонахождения имущества")
        if region and region.replace(" ", "").lower() in ("г.москва", "москва"):
            region = REGIONS[77]
        manager_section = next((sec for sec, _ in s if "управляющ" in sec.lower()), "управляющ")
        phone = f("Телефон", "Организатор торгов") or f("Номер контактного телефона")
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title,
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": vin or None,
            "vins_all": lot_metrics.lot_vins((title + " " + description).upper()),
            "plate": lot_metrics.find_plate(title) or lot_metrics.find_plate(description),
            "mileage_km": mileage or _mileage(description) or _mileage(title),
            "photo_url": photos[0]["full"] if photos else None,
            "photos": photos,
            "region": region,
            "price_start": price_start,
            "price_current": current or price_start,
            "currency": "RUB",
            "trade_kind": f("Форма проведения торгов"),
            "trade_section": f("Вид торгов"),
            "platform": self.platform,
            "etp_url": url,
            "applications_start": ru_datetime(f("Начало предоставления заявок")),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": ru_datetime(f("Начало подачи предложений о цене")),
            "description": description,
            "efrsb_number": f("Идентификационный номер торгов на ЕФРСБ"),
            "trade_number": number.group(1) if number else None,
            "lot_number": number.group(2) if number else None,
            "applications_count": int(count.group(1)) if count else None,
            # характеристики машины прямо со страницы (у ТоргГрупп их нет)
            "specs": {k: f(label) for k, label in (("brand", "Марка"), ("model", "Модель"), ("engine", "Двигатель"),
                                                     ("year", "Год выпуска"), ("power", "Мощность"),
                                                     ("drive", "Привод"), ("transmission", "Коробка передач"))},
            "organizer_name": f("Наименование", "Организатор торгов"),
            "organizer_phone": phone_digits(phone),
            "organizer_email": f("Адрес электронной почты", "Организатор торгов") or f("Адрес электронной почты"),
            "manager_name": f("ФИО", manager_section),
            "manager_sro": f("саморегулируемой", manager_section),
            "debtor_name": f("ФИО", "Сведения о должнике") or f("Наименование", "Сведения о должнике"),
            "debtor_inn": f("ИНН", "Сведения о должнике"),
        }


# --- Центр дистанционных торгов (torgi.cdtrf.ru) ---

def _region(code):
    """Код региона из API (число или строка) -> название, как у агрегатора."""
    try:
        return REGIONS.get(int(code))
    except (TypeError, ValueError):
        return None


class Cdt:
    """Сайт - Nuxt, данные - из его открытого API (webapi.torgi.cdtrf.ru, тот же, что у браузера):
    список - Trade/trades (категория 1 «Легковой транспорт», регионы через запятую - повтор параметра
    берёт только первый, «торги объявлены» и «приём заявок»; 19.10.2026 - 356 лотов, у нас из них было
    197), торги - Trade/public/<номер> (описание с VIN, график снижения цены, сроки, номер ЕФРСБ,
    организатор, управляющий, должник). Лот на странице - /trades/<номер торгов> (такую ссылку даёт и
    агрегатор - повторы узнаются по адресу); в торгах ЦДТ один лот, номер торгов - номер для lot_id.
    Фото в ответе торгов нет - их даёт список (запоминаем при обходе), иначе - со страницы торгов
    (page_photos). Защиты от ботов нет, пускает и зарубежные адреса (проверено 19.10.2026)."""

    host = "torgi.cdtrf.ru"
    platform = "Центр дистанционных торгов"
    base = "https://torgi.cdtrf.ru"
    api = "https://webapi.torgi.cdtrf.ru"
    cars_only = True    # список отфильтрован категорией «Легковой транспорт» самой площадки
    page_size = 50
    max_pages = 30      # защита от бесконечного цикла (19.10.2026 - 8 страниц)
    region_ids = {77: 77, 50: 50}  # наш код региона -> код ЦДТ (совпадают)

    def __init__(self):
        self._images = {}  # номер торгов -> фото из списка (в ответе торгов фото нет)

    def lot_id_from_url(self, url):
        m = re.search(r"torgi\.cdtrf\.ru/trades/(\d+)", url or "")
        return lot_id_for(self.host, m.group(1)) if m else None

    def list_url(self, page, regions=REGIONS):
        ids = ",".join(str(self.region_ids[r]) for r in regions if r in self.region_ids)
        return (f"{self.api}/Trade/trades?Declare=true&RecieveReq=true&PageSize={self.page_size}&PageNum={page}"
                f"&Categories=1&RegionIds={ids}")

    list_attempts = 3  # API списка бывает медленным (19.10.2026 в 14:00 - дольше 30 с): страница - до 3 попыток

    def _get_retry(self, get, url, sleep=None):
        for attempt in range(self.list_attempts):
            try:
                return get(url)
            except Exception:
                if attempt == self.list_attempts - 1:
                    raise
                if sleep:
                    sleep()

    def photo_urls(self, trade_id, lot_id, images):
        """Фото лота -> [{full, thumb}] (адреса - как у page_photos: те же фото и со страницы)."""
        out = []
        for img in sorted(images or [], key=lambda i: (not i.get("isMain"), i.get("position") or 0)):
            if not img.get("id"):
                continue
            q = f"ImageId={img['id']}&LotId={lot_id}&TradeId={trade_id}&_v={img.get('version') or ''}"
            out.append({"full": f"{self.api}/LotImage/public?LotImageSize=Large&{q}",
                        "thumb": f"{self.api}/LotImage/public?LotImageSize=Medium&{q}"})
        return out

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub]: url, key, lot_number, trade_number, title, price_start, applications_start,
        applications_end, list_status, region."""
        out = {}
        for page in range(1, self.max_pages + 1):
            data = json.loads(self._get_retry(get, self.list_url(page, regions), sleep) or "{}")
            items = data.get("items") or []
            for it in items:
                trade = it.get("tradeId")
                if not trade:
                    continue
                url = f"{self.base}/trades/{trade}"
                self._images[str(trade)] = self.photo_urls(trade, it.get("tradeLotId"), it.get("images"))
                out.setdefault(listing_key(url), {
                    "url": url, "key": listing_key(url), "trade_number": str(trade),
                    "lot_number": str(it.get("tradeLotId") or ""), "title": it.get("name") or "",
                    "price_start": money(str(it.get("actualPrice") or "")),
                    "applications_start": (it.get("requestTimeBegin") or "").replace("T", " ")[:19] or None,
                    "applications_end": (it.get("requestTimeEnd") or "").replace("T", " ")[:19] or None,
                    "list_status": it.get("tradeStatusDescription") or "", "region": _region(it.get("regionId")),
                })
            if sleep:
                sleep()
            total = data.get("totalCount") or 0
            if not items or page * self.page_size >= total:
                break
        return list(out.values())

    def read_lot(self, get, url, with_trade=True, now=None):
        """Торги (API) -> поля строки листа и данные для мини-аппа. Нет названия или статуса - parse_error."""
        m = re.search(r"/trades/(\d+)", url or "")
        if not m:
            return {"url": url, "lot_id": None, "title": None, "parse_error": "в адресе нет номера торгов"}
        trade_id = m.group(1)
        d = json.loads(get(f"{self.api}/Trade/public/{trade_id}") or "{}")
        lot = d.get("lot") or {}
        raw_status = d.get("tradeStatusDescription") or ""
        status, state = aggregator_status(raw_status)
        description = text_of(lot.get("lotInfo") or "") or text_of(lot.get("description") or "")
        name = text_of(lot.get("name") or d.get("name") or "")
        # название торгов часто общее («Торги по продаже имущества ООО …») - тогда название - начало описания
        title = name if is_vehicle(name) or not description else description[:250]
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"в ответе площадки нет названия или статуса ({raw_status or 'пусто'})"}
        periods = []
        if d.get("tradeType") == "PubProposal":
            for p in lot.get("lotScheduleItems") or []:
                end, price = ru_datetime(p.get("endTime")), money(str(p.get("price") or ""))
                if end and price:
                    periods.append({"begin": ru_datetime(p.get("startTime")), "end": end, "bid_end": end,
                                    "price": price})
            periods.sort(key=lambda p: p["bid_end"])
        packed = bidding_schedule.pack_periods(periods)
        price_start = money(str(lot.get("priceBegin") or ""))
        now_text = (now or datetime.datetime.now()).strftime(DATE_FORMAT)
        current = next((p["price"] for p in periods if p["bid_end"] > now_text), None)
        applications_end = ru_datetime(d.get("requestTimeEnd"))
        if d.get("tradeType") == "PubProposal":
            trade_kind = ("Открытые" if d.get("tradeForm") == "Open" else "Закрытые") \
                + " торги посредством публичного предложения"
        else:
            trade_kind = "Открытый аукцион с " + ("открытой" if d.get("priceType") == "Open" else "закрытой") \
                + " формой представления предложений о цене"
        photos = self._images.get(trade_id)
        if photos is None:  # лота не было в списке этого обхода (перечитка по адресу) - со страницы торгов
            photos = page_photos(url, get(url)) or []
        fio = lambda *parts: " ".join(x for x in parts if x) or None  # noqa: E731
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title,
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": lot_metrics.find_vin(description) or lot_metrics.find_vin(title),
            "vins_all": lot_metrics.lot_vins((title + " " + description).upper()),
            "plate": lot_metrics.find_plate(description) or lot_metrics.find_plate(title),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": photos[0]["full"] if photos else None,
            "photos": photos,
            "region": _region(lot.get("regionID")),
            "price_start": price_start,
            "price_current": current or price_start,
            "currency": "RUB",
            "trade_kind": trade_kind,
            "trade_section": "Банкротство" if d.get("tradeKind") == "Bankruptcy" else "Коммерческие торги",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": ru_datetime(d.get("requestTimeBegin")),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": ru_datetime(d.get("auctionTimeBegin")),
            "description": description or title,
            "efrsb_number": str(d.get("idEFRSB") or "") or None,
            "trade_number": trade_id,
            "lot_number": str(lot.get("tradeLotId") or "") or None,
            "applications_count": None,  # публично ЦДТ число заявок не показывает
            "organizer_name": d.get("orgName") or fio(d.get("orgLastName"), d.get("orgFirstName"), d.get("orgMiddleName")),
            "organizer_phone": phone_digits(d.get("orgPhone")),
            "organizer_email": d.get("orgEmail"),
            "manager_name": fio(d.get("arbManLastName"), d.get("arbManFirstName"), d.get("arbManMiddleName")),
            "manager_sro": d.get("arbManOrg"),
            "debtor_name": fio(d.get("debtLastName"), d.get("debtFirstName"), d.get("debtMiddleName"))
            or d.get("debtShortName") or d.get("debtFullName"),
            "debtor_inn": d.get("debtNatINN") or d.get("debtJurINN") or d.get("debtINN"),
        }


# --- Российский аукционный дом, Lot-online (sales.lot-online.ru) ---

class LotOnline:
    """Сама площадка (sales.lot-online.ru) - старое JSF-приложение: поиск - отправка формы с состоянием
    страницы. Список берём из каталога РАД (catalog.lot-online.ru, обычный интернет-магазин): категория
    44 «Легковые автомобили», фильтры features_hash: 171 - регион имущества (Москва, Московская обл),
    172 - направление продаж «Имущество должников» (банкротство), 174 - статус торгов: «Объявлена» и
    «Идет прием заявок». 19.10.2026 - 53 машины, через агрегатор у нас было 32 лота площадки. Фильтр
    статуса тогда в сочетании с остальными отвечал 404, и его не ставили; к 12.11.2026 каталог стал отдавать
    и завершённые торги - больше 960 машин (10 страниц, предел max_pages), и каждый проход сбора читал ~880
    давно закончившихся лотов целиком, а в конце удалял их как старые (утренний проход шёл 5 часов вместо
    двух и закончился после прогона ПК). С фильтром 174 - 41 машина на одной странице (12.11.2026).
    Точный статус лота - со страницы лота.
    Карточка каталога (products.view): ссылка на лот на площадке (lotUnid - по ней узнаём лоты агрегатора),
    регион и адрес имущества, код лота и процедуры, описание, начальная цена, фото (cdn/bkr - не больше
    480x360: любой размер в адресе отдаёт тот же файл). Карточку читаем один раз на лот (_products живёт
    в процессе сервера). Страница лота на площадке: статус (блок formMain:opStatus, etp_status), сроки,
    текущая цена, график снижения публичного предложения, номер объявления на ЕФРСБ.
    Номер лота площадки (lotUnid, 960000545623) в номер нашего лота входит без первых цифр - остаток от
    деления на 10^8 (lot_id_for)."""

    host = "sales.lot-online.ru"
    platform = "Российский аукционный дом"
    catalog = "https://catalog.lot-online.ru"
    cars_only = True    # каталог отфильтрован категорией «Легковые автомобили»
    max_pages = 10      # 96 карточек на странице; 19.10.2026 - одна страница
    region_variants = {77: "323380", 50: "24373"}  # варианты фильтра 171 «Регион»
    status_variants = ("31357", "31371")  # фильтр 174 «Статус»: «Объявлена», «Идет прием заявок»
    region_names = {"москва": REGIONS[77], "г. москва": REGIONS[77], "московская обл": REGIONS[50],
                    "московская область": REGIONS[50]}

    def __init__(self):
        self._products = {}  # lotUnid -> данные карточки каталога
        self._pid_unid = {}  # номер карточки каталога -> lotUnid

    @staticmethod
    def sales_url(unid):
        # такой же вид, как у ссылок агрегатора, - повторы узнаются по адресу (listing_key)
        return f"https://sales.lot-online.ru/e-auction/auctionLotProperty.xhtml?parm=lotUnid%3D{unid}%3Bmode%3Djust"

    def lot_id_from_url(self, url):
        m = re.search(r"lotUnid(?:%3D|=)(\d+)", url or "")
        return lot_id_for(self.host, int(m.group(1)) % ETP_ID_PLATFORM_STEP) if m else None

    def list_url(self, page, regions=REGIONS):
        variants = "-".join(self.region_variants[r] for r in regions if r in self.region_variants)
        return (f"{self.catalog}/index.php?dispatch=categories.view&category_id=44&items_per_page=96"
                f"&features_hash=171-{variants}_172-186359_174-{'-'.join(self.status_variants)}&page={page}")

    @staticmethod
    def _photos(html):
        """Фото cdn/bkr -> [{full, thumb}] в размере 480x360 (больше каталог не отдаёт)."""
        out, seen = [], set()
        for name, query in re.findall(r"https://catalog\.lot-online\.ru/cdn/bkr/(?:\d+x\d+/)?((?:img|ghallery)_\d+_\d+\.\w+)\?([^\"' ]+)",
                                      html or ""):
            if name in seen:
                continue
            seen.add(name)
            u = f"https://catalog.lot-online.ru/cdn/bkr/480x360/{name}?{html_lib.unescape(query)}"
            out.append({"full": u, "thumb": u})
        return out

    def parse_product(self, html):
        """Карточка каталога -> dict (unid, title, region, address, description, price_start, photos,
        lot_code, procedure, direction, kind) или None, если в ней нет ссылки на лот площадки."""
        unid = re.search(r"auctionLotProperty\.xhtml\?parm=lotUnid=(\d+)", html or "")
        if not unid:
            return None
        start = html.find("rad-product-block__main")
        end = html.find("ty-grid-list__item", start)  # дальше - чужие лоты («похожие»)
        main = html[start: end if end > start else start + 60000]
        fields = {text_of(dt).strip(): text_of(dd).strip()
                  for dt, dd in re.findall(r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", main, re.S)}
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
        desc = re.search(r'ty-product__full-description">(.*?)</div>', main, re.S)
        price = re.search(r'start_price">\s*<label[^>]*>[^<]*</label>\s*<span class="ty-control-group__item">(.*?)</span>\s*</span>',
                          main, re.S)
        region = fields.get("Регион") or ""
        return {
            "unid": unid.group(1),
            "title": text_of(h1.group(1)) if h1 else "",
            "region": self.region_names.get(region.lower().strip(), region),
            "address": fields.get("Адрес"),
            "description": text_of(desc.group(1)) if desc else "",
            "price_start": money(text_of(price.group(1)).replace("₽", "")) if price else None,
            "photos": self._photos(main),
            "lot_code": fields.get("Код лота"),
            "procedure": fields.get("Код процедуры"),
            "direction": fields.get("Направление продаж"),
            "kind": fields.get("Вид процедуры"),
        }

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub]: url, key, lot_number, trade_number, title, price_start, region, list_status.
        Читает карточки каталога, которых ещё не видел (одна на лот за жизнь процесса)."""
        pids = []
        for page in range(1, self.max_pages + 1):
            try:
                html = get(self.list_url(page, regions))
            except Exception:
                if page == 1:
                    raise
                break  # страница за последней - каталог отвечает 404
            new = [p for p in dict.fromkeys(re.findall(r"dispatch=products\.view&amp;product_id=(\d+)", html or ""))
                   if p not in pids]
            if sleep:
                sleep()
            if not new:
                break
            pids += new
        out = []
        for pid in pids:
            unid = self._pid_unid.get(pid)
            if unid is None:
                prod = self.parse_product(get(f"{self.catalog}/index.php?dispatch=products.view&product_id={pid}"))
                if sleep:
                    sleep()
                if not prod or prod.get("direction") not in (None, "", "Имущество должников"):
                    continue
                unid = self._pid_unid[pid] = prod["unid"]
                self._products[unid] = prod
            prod = self._products[unid]
            url = self.sales_url(unid)
            out.append({"url": url, "key": listing_key(url), "lot_number": unid, "trade_number": prod.get("procedure"),
                        # фото карточки каталога - и лотам агрегатора этой площадки (etp_collect.collect, 21.10.2026)
                        "photos": prod.get("photos") or [],
                        "title": prod.get("title") or "", "price_start": prod.get("price_start"),
                        "region": prod.get("region"), "list_status": ""})
        return out

    @staticmethod
    def _value(lines, label, n=1):
        """Строки после подписи на странице лота (текст страницы построчно)."""
        for i, line in enumerate(lines):
            if line == label:
                return lines[i + 1: i + 1 + n]
        return []

    def read_lot(self, get, url, with_trade=True):
        """Страница лота на площадке (+ карточка каталога из list_lots) -> поля строки листа и данные
        для мини-аппа. Нет названия или статуса - parse_error."""
        m = re.search(r"lotUnid(?:%3D|=)(\d+)", url or "")
        if not m:
            return {"url": url, "lot_id": None, "title": None, "parse_error": "в адресе нет номера лота"}
        unid = m.group(1)
        prod = self._products.get(unid) or {}
        html = get(url)
        res = etp_status.parse(url, html)
        raw_status = res.text or ""
        status, state = aggregator_status(raw_status)
        page = html_lib.unescape(re.sub(r"<script.*?</script>|<style.*?</style>", " ", html or "", flags=re.S))
        lines = [x.strip() for x in re.sub(r"<[^>]+>", "\n", page).split("\n") if x.strip()]
        description = prod.get("description") or ""
        title = prod.get("title") or ""
        if description and not is_vehicle(title):  # «Имущество Закопайло Д.Е. (авто)» - название по описанию
            title = description[:250]
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({raw_status or 'пусто'})"}
        public_offer = "Продажа посредством публичного предложения" in page
        periods = []
        for tb in re.findall(r"<table[^>]*>(.*?)</table>", html or "", re.S):
            if "Величина изменения" not in tb:  # таблица графика (в «Время начала периода» неразрывные пробелы)
                continue
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.S):
                cells = [text_of(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
                if len(cells) >= 5:
                    begin, bid_end, end, price = ru_datetime(cells[0]), ru_datetime(cells[1]), ru_datetime(cells[2]), money(cells[4])
                    if bid_end and price:
                        periods.append({"begin": begin, "end": end or bid_end, "bid_end": bid_end, "price": price})
        periods.sort(key=lambda p: p["bid_end"])
        packed = bidding_schedule.pack_periods(periods)
        span = self._value(lines, "Период проведения процедуры", 2) or self._value(lines, "Период приёма заявок", 2) \
            or self._value(lines, "Период приема заявок", 2)
        applications_start = ru_datetime(span[0]) if span else None
        applications_end = ru_datetime(span[1]) if len(span) > 1 else None
        auction = self._value(lines, "Время проведения процедуры", 2)
        bidding_start = ru_datetime(" ".join(auction).replace("c ", "")) if auction and not public_offer else None
        price_start = money((self._value(lines, "Начальная цена") or [""])[0]) or prod.get("price_start")
        price_current = money((self._value(lines, "Текущая цена лота") or [""])[0]) or price_start
        efrsb = (self._value(lines, "Номер объявления о проведении торгов в ЕФРСБ") or [""])[0]
        photos = prod.get("photos") or []
        text = f"{title} {description}"
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title,
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": lot_metrics.find_vin(text),
            "vins_all": lot_metrics.lot_vins(text.upper()),
            "plate": lot_metrics.find_plate(text),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": photos[0]["full"] if photos else None,
            "photos": photos,
            "region": prod.get("region") if prod.get("region") in REGIONS.values() else None,
            "price_start": price_start,
            "price_current": price_current,
            "currency": "RUB",
            "trade_kind": "Открытые торги посредством публичного предложения" if public_offer
            else "Открытый аукцион с открытой формой представления предложений о цене",
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": applications_start,
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": bidding_start,
            "description": description or title,
            "efrsb_number": efrsb if efrsb.isdigit() else None,
            "trade_number": prod.get("procedure"),
            "lot_number": unid,
            "applications_count": None,
        }


# --- регион лота: место машины по тексту, иначе регион должника ---
# У части площадок (Fogsoft, АУКЦИОН ПРО, ELECTRO-TORGI) поля «регион имущества» нет: ни на странице лота,
# ни в фильтрах поиска. Сначала - что организатор написал про место нахождения машины: «Адрес
# местонахождения: г. Москва, ул. Ухтомская», «Место хранения: Московская область, г. Подольск»,
# «находится по адресу: ...». Не написал (так у большинства лотов) или машина в другом регионе - берём
# регион должника (решение владельца 02.11.2026; так же считают агрегатор и ScanLot): поле «Регион
# должника», иначе ИНН должника, иначе арбитражный суд и номер дела (debtor_region).
_LOCATION_RE = re.compile(
    r"(?:мест[оа]\s*нахождени[ея]|местонахождени[ея]|мест[оа]\s+хранения|адрес\w*\s+(?:места\s+)?(?:нахождения|"
    r"хранения|местонахождения|стоянки|осмотра)|(?:находится|хранится|расположен\w*|стоит|осмотр\w*(?:\s+\w+){0,3})"
    r"\s+по\s+адресу)\s*(?:имущества|транспортного\s+средства|автомобиля|ТС|лота)?\s*[:\-–—]?\s*(.{3,140})", re.I | re.S)
_MO_RE = re.compile(r"московск\w*\s+обл|\bМ\.?\s?О\.?(?=[\s,.]|$)|подмосков", re.I)
_MSK_RE = re.compile(r"\bмоскв[аеуы]\b|\bг\.?\s*москв|\bмосква\b|\bзеленоград", re.I)


def property_region(text):
    """Регион машины из текста лота: REGIONS[77] / REGIONS[50] / "другой" (место названо, не Москва и не
    область) / None (место не названо). Первое упоминание места решает: дальше в тексте бывают адреса
    организатора и управляющего."""
    for m in _LOCATION_RE.finditer(text or ""):
        place = m.group(1)
        if _MO_RE.search(place):
            return REGIONS[50]
        if _MSK_RE.search(place):
            return REGIONS[77]
        if re.search(r"обл\.|област|край|республик|\bг\.\s*[А-ЯЁ]|город\s+[А-ЯЁ]|\bАО\b|округ", place):
            return "другой"
    return None


def debtor_region(region_text=None, inn=None, court=None, case_number=None):
    """Регион должника: REGIONS[77] / REGIONS[50] / "другой" / None (данных нет). «Регион должника»
    площадки («Москва [7700000000000]», «Московская область [5000000000000]») решает, если заполнен;
    иначе ИНН (первые две цифры - регион налоговой: 77 и 97 - Москва, 50 - область); иначе суд
    («Арбитражный суд города Москвы», дело А40-… / «… Московской области», дело А41-…)."""
    if region_text:
        code = re.search(r"\[(\d\d)\d{9,11}\]", region_text)
        if code:
            return {"77": REGIONS[77], "97": REGIONS[77], "50": REGIONS[50]}.get(code.group(1), "другой")
        if _MO_RE.search(region_text):
            return REGIONS[50]
        if _MSK_RE.search(region_text):
            return REGIONS[77]
        return "другой"
    digits = re.sub(r"\D", "", inn or "")
    if len(digits) in (10, 12):
        return {"77": REGIONS[77], "97": REGIONS[77], "50": REGIONS[50]}.get(digits[:2], "другой")
    case = re.match(r"\s*А(\d\d)-", (case_number or "").replace("A", "А"))
    if case:
        return {"40": REGIONS[77], "41": REGIONS[50]}.get(case.group(1), "другой")
    if court:
        if _MO_RE.search(court):
            return REGIONS[50]
        return REGIONS[77] if re.search(r"москв", court, re.I) else "другой"
    return None


# --- Fogsoft iTender (Центр реализации, АРБбитЛот, Уральская ЭТП, ЮГРА, ОТП, СОПТ-ЮЭТП, Тендер.Один,
# МЕТА-ИНВЕСТ, uTender) ---

def legacy_tls_context(verify=True):
    """TLS для старых серверов (IIS 7.5 у ЮГРЫ): в образе Python с OpenSSL 3.5, уровень защиты по умолчанию
    (SECLEVEL=2) отбрасывает их шифры, и сервер рвёт соединение («Connection reset by peer»), хотя с хоста ВМ
    (OpenSSL 3.0) и из браузера страница открывается (04.11.2026). SECLEVEL=1 - только повтор после разрыва,
    страницы мы лишь читаем."""
    import ssl
    ctx = ssl.create_default_context() if verify else ssl._create_unverified_context()
    ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    return ctx


def is_connection_reset(e):
    """URLError из-за разрыва соединения сервером - кандидат на повтор с legacy_tls_context."""
    return isinstance(getattr(e, "reason", None), ConnectionResetError) or isinstance(e, ConnectionResetError)


class _FormSession:
    """Сессия для поиска на ASP.NET WebForms: куки и отправка формы (POST). Общий get модуля (на сервере -
    status_refresh.fetch) умеет только GET, а выдача Fogsoft - postback формы поиска со скрытым
    состоянием страницы. Площадки с российским корневым сертификатом - повтор без проверки сертификата
    (страницы только читаем, как status_refresh.fetch)."""

    user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
    timeout = 60
    retries = 2          # сетевой сбой (таймаут, разрыв соединения) - повтор через retry_pause секунд:
    retry_pause = 10     # 03.11.2026 centerr и etpugra по разу не ответили, а через час отвечали за 0,2 с

    def __init__(self):
        import http.cookiejar
        import ssl
        import urllib.request
        self._ul = urllib.request
        jar = http.cookiejar.CookieJar()
        self._open = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)).open
        self._open_unverified = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            urllib.request.HTTPSHandler(context=ssl._create_unverified_context())).open
        self._open_legacy = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar), urllib.request.HTTPSHandler(context=legacy_tls_context())).open

    def request(self, url, form=None):
        import time
        for attempt in range(self.retries + 1):
            try:
                return self._request(url, form)
            except (self._ul.URLError, TimeoutError, ConnectionError) as e:
                if isinstance(e, self._ul.HTTPError) or attempt == self.retries:
                    raise
                time.sleep(self.retry_pause)

    def _request(self, url, form=None):
        from urllib.parse import urlencode
        data = urlencode(form).encode() if form is not None else None
        req = self._ul.Request(url, data=data, headers={"User-Agent": self.user_agent,
                                                        "Accept-Language": "ru-RU,ru;q=0.9"})
        try:
            resp = self._open(req, timeout=self.timeout)
        except self._ul.URLError as e:
            if isinstance(e, self._ul.HTTPError):
                raise
            if is_connection_reset(e):
                resp = self._open_legacy(req, timeout=self.timeout)
            elif "CERTIFICATE" in str(e.reason).upper():
                resp = self._open_unverified(req, timeout=self.timeout)
            else:
                raise
        with resp:
            raw = resp.read()
        return raw.decode(resp.headers.get_content_charset() or "utf-8", errors="replace")


def _form_fields(html):
    """Поля формы страницы для postback: скрытые и текстовые input, выбранные значения select."""
    out = {}
    for tag in re.findall(r"<input[^>]*>", html or ""):
        name = re.search(r'name="([^"]+)"', tag)
        kind = re.search(r'type="([^"]+)"', tag)
        if not name or (kind and kind.group(1).lower() in ("submit", "image", "checkbox", "button", "radio")):
            continue
        value = re.search(r'value="([^"]*)"', tag)
        out[html_lib.unescape(name.group(1))] = html_lib.unescape(value.group(1)) if value else ""
    for name, body in re.findall(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', html or "", re.S):
        chosen = re.search(r'<option[^>]*selected[^>]*>', body)
        value = re.search(r'value="([^"]*)"', chosen.group(0)) if chosen else None
        out[html_lib.unescape(name)] = html_lib.unescape(value.group(1)) if value else ""
    return out


class Fogsoft:
    """Площадки на движке iTender компании Fogsoft (ASP.NET WebForms, проверено 02.11.2026). Список - форма
    поиска /public/purchases-all/ (postback, 20 строк на страницу, листание - postback по ссылке пейджера,
    критерии поиска при каждом переходе - заново, иначе часть площадок сбрасывает фильтр). Фильтра по
    региону нет (фильтр «Регион должника» пропускает должников, у которых поле не заполнено), категория
    лота почти всегда «Не определена» - поэтому берём ВСЕ открытые лоты (статусы «Приём заявок», «Приём
    заявок на интервале не активен», «Извещение опубликовано»; 02.11.2026 у площадок от 20 до 200 лотов
    по всей России), машины отбираем по названию (is_vehicle), а регион - по месту нахождения из текста
    лота (property_region), иначе по должнику со страницы торгов (блок «Информация о должнике»: регион,
    ИНН, суд, номер дела -> debtor_region; одна страница на торги, без куки сессии площадка отвечает 403).
    Регион каждой машины считаем один раз за жизнь процесса (_regions), страницу лота в этом же обходе
    отдаём read_lot из памяти (_pages).
    Страница лота /public/<auctions|public-offers|contests>/lots/view/<номер>/: разделы <legend> «Информация
    об аукционе №… / о публичном предложении №…» (номер ЕФРСБ, сроки, форма торгов) и «Информация о лоте
    №N» (название, статус, цены, сведения об имуществе, классификатор ЕФРСБ), у публичного предложения -
    таблица «Интервалы снижения цены» (srPublicOfferReductionPeriod). Поля - пары tdTitle/tdContent.
    Организатор - из строки выдачи (контактов на странице лота нет). Фото - в «Документах» (PDF), их
    достаёт docphotos (Центр реализации), остальным пока нет."""

    cars_only = False
    statuses = ("7", "14", "5")   # приём заявок, интервал не активен, извещение опубликовано
    max_pages = 60                # 20 строк на страницу; 02.11.2026 - не больше 10
    status_suffix = "vPurchaseLot_purchaseStatusID_Статус"  # без учёта регистра: в начале 12.2026 УЭТП стала
                                                            # писать PurchaseStatusID, и список 14 проходов был пуст
    lot_re = re.compile(r"/public/(?:auctions|public-offers|contests)/lots/view/(\d+)")

    def __init__(self, host, platform, base, hosts=()):
        self.host = host                       # как в PLATFORM_CODES (код площадки в номере лота)
        self.hosts = {host, *hosts}            # тот же сайт под другим именем (www., http)
        self.platform = platform
        self.base = base.rstrip("/")           # http - у площадок с российским шифрованием (ГОСТ TLS)
        self._regions = {}                     # ключ лота -> регион (по тексту или должнику; None) - читали
        self._debtors = {}                     # путь торгов -> регион должника
        self._pages = {}                       # адрес -> страница лота, прочитанная в этом обходе
        self._organizers = {}                  # адрес -> организатор из строки выдачи
        self.seen = None                       # строк в выдаче последнего обхода (всех регионов) - etp_collect

    def lot_id_from_url(self, url):
        m = self.lot_re.search(url or "")
        return lot_id_for(self.host, m.group(1)) if m else None

    def lot_url(self, path):
        return self.base + path

    # --- выдача ---

    @staticmethod
    def _rows(html):
        """Строки выдачи -> [(путь к лоту, текст ссылки, ячейки, путь к торгам или None)]."""
        out = []
        for tr in re.findall(r'<tr[^>]*class="[^"]*\bgrid(?:Alt)?Row\b[^"]*"[^>]*>(.*?)</tr>', html or "", re.S):
            # ссылок на лот в строке может быть две: с начала 12.2026 у УЭТП первая - номер лота («1»), вторая -
            # название; берём самую длинную подпись (у остальных площадок ссылка одна - название)
            links = re.findall(r'href="(?:https?://[^/"]+)?(/public/(?:auctions|public-offers|contests)/lots/view/\d+/?)"[^>]*>(.*?)</a>',
                               tr, re.S)
            if not links:
                continue
            path, title = max(((p, text_of(t)) for p, t in links), key=lambda x: len(x[1]))
            cells = [text_of(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            trade = re.search(r"""href=["'](/public/(?:auctions|public-offers|contests)/view/\d+/?)["']""", tr)
            out.append((path, title, cells, trade.group(1) if trade else None))
        return out

    @staticmethod
    def _pager(html):
        """Ссылки пейджера выдачи -> {подпись: цель postback} (подписи - номера страниц, «...», «>>»)."""
        out = {}
        for target, label in re.findall(r"__doPostBack\(&#39;([^&]+?)&#39;,&#39;&#39;\)\">([^<]{1,6})</a>", html or ""):
            label = html_lib.unescape(label).strip()
            if label.isdigit() or label in ("...", ">>", "»"):
                out[label] = target  # у страницы два пейджера (сверху и снизу) - цели одинаковы по смыслу
        return out

    def _search(self, session, status, sleep=None):
        """Все строки выдачи по статусу -> {путь: (текст ссылки, ячейки, путь к торгам)}."""
        url = self.base + "/public/purchases-all/"
        page_html = session.request(url)
        form = _form_fields(page_html)
        status_field = next((k for k in form if k.lower().endswith(self.status_suffix.lower())), None)
        button = next((html_lib.unescape(n) for n in re.findall(r'name="([^"]*(?:btnSearch|SearchButton))"', page_html)), None)
        if not status_field or not button:
            raise ValueError(f"{self.host}: на странице поиска нет поля статуса или кнопки поиска")
        form[status_field] = status
        form[button] = "Поиск"
        page_html = session.request(url, form)
        found, page = {}, 1
        while True:
            rows = self._rows(page_html)
            new = [r for r in rows if r[0] not in found]
            for path, title, cells, trade in rows:
                found.setdefault(path, (title, cells, trade))
            if sleep:
                sleep()
            pager = self._pager(page_html)
            target = pager.get(str(page + 1)) or pager.get(">>") or pager.get("»") or (
                pager.get("...") if str(page + 1) not in pager and page % 10 == 0 else None)
            if not rows or not new or not target or page >= self.max_pages:
                break
            form = _form_fields(page_html)
            form[status_field] = status
            form["__EVENTTARGET"], form["__EVENTARGUMENT"] = target, ""
            page_html = session.request(url, form)
            page += 1
        return found

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub] машин Москвы и области: url, key, lot_number, trade_number, title, price_start,
        applications_end, list_status, region. Регион - по тексту страницы лота (property_region), иначе
        по должнику (debtor_region со страницы торгов)."""
        session = _FormSession()
        rows = {}
        for status in self.statuses:
            rows.update(self._search(session, status, sleep))
        # список прочитан, даже если машин Москвы и области в нём нет (utpl.ru 03.11.2026) - это не сбой
        self.seen = len(rows)
        today = datetime.datetime.now().strftime(DATE_FORMAT)
        wanted = {REGIONS[r] for r in regions if r in REGIONS}
        self._pages = {}
        out = []
        for path, (title, cells, trade_path) in rows.items():
            if not is_vehicle(title):
                continue
            url = self.lot_url(path)
            key = listing_key(url)
            ends = [d for d in (ru_datetime(c) for c in cells) if d]
            end = max(ends) if ends else None
            if end and end < today:
                continue  # «Извещение опубликовано» у давно прошедших торгов (uTender: лоты 2012 года)
            if key not in self._regions:
                try:
                    html = get(url)
                except Exception as e:  # noqa: BLE001 - одна страница не открылась: лот возьмём в следующем обходе
                    print(f"  {self.host}: страница лота {url} не прочиталась: {e}")
                    continue
                if sleep:
                    sleep()
                self._pages[url] = html
                lot = self.parse_page(url, html)
                region = property_region(lot.get("place_text"))
                if region not in wanted and trade_path:
                    region = self._debtor_region(session, trade_path, sleep) or region
                self._regions[key] = region
            region = self._regions[key]
            if region not in wanted:
                continue
            trade = re.match(r"\d+", cells[0]) if cells else None
            # организатор - только в строке выдачи (на странице лота его нет); read_lot добавит его к лоту
            self._organizers[url] = cells[5] if len(cells) > 5 and not ru_datetime(cells[5]) else None
            out.append({"url": url, "key": key, "lot_number": self.lot_re.search(path).group(1),
                        "trade_number": trade.group(0) if trade else None, "title": title,
                        "price_start": next((money(c) for c in cells if re.fullmatch(r"[\d\s\xa0]+,\d\d", c)), None),
                        "applications_end": end, "list_status": "", "region": region})
        return out

    def _debtor_region(self, session, trade_path, sleep=None):
        """Регион должника со страницы торгов (одна на все лоты торгов). Не прочиталась - None, в следующем
        обходе попробуем снова."""
        if trade_path not in self._debtors:
            try:
                html = session.request(self.base + trade_path)
            except Exception as e:  # noqa: BLE001 - без должника лот просто не берём
                print(f"  {self.host}: страница торгов {trade_path} не прочиталась: {e}")
                return None
            if sleep:
                sleep()
            s = self.sections(html)
            f = lambda label: self.field(s, label, "Информация о должнике")  # noqa: E731
            self._debtors[trade_path] = debtor_region(f("Регион должника"), f("ИНН"),
                                                      f("Наименование арбитражного суда"), f("Номер дела"))
        return self._debtors[trade_path]

    # --- страница лота ---

    @staticmethod
    def sections(html):
        """{(раздел <legend>, подпись): значение} по парам tdTitle/tdContent."""
        out = {}
        parts = re.split(r"<legend[^>]*>(.*?)</legend>", html or "", flags=re.S)
        for i in range(1, len(parts) - 1, 2):
            section = text_of(parts[i])
            for label, value in re.findall(r'<td class="tdTitle"[^>]*>(.*?)</td>\s*<td class="tdContent"[^>]*>(.*?)</td>\s*(?=<td class="tdTitle"|</tr>)',
                                           parts[i + 1], re.S):
                out.setdefault((section, text_of(label).rstrip(":").strip()), text_of(value))
        return out

    @staticmethod
    def field(sections, label, section=None):
        label = label.lower()
        for (sec, lab), value in sections.items():
            if lab.lower().startswith(label) and (section is None or sec.lower().startswith(section.lower())):
                return value
        return None

    @staticmethod
    def parse_periods(html):
        m = re.search(r"srPublicOfferReductionPeriod.*?</table>", html or "", re.S)
        periods = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(0) if m else "", re.S):
            cells = [text_of(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) < 7:
                continue
            begin, bid_end, end, price = ru_datetime(cells[0]), ru_datetime(cells[2]), ru_datetime(cells[3]), money(cells[6])
            if bid_end and price:
                periods.append({"begin": begin, "end": end or bid_end, "bid_end": bid_end, "price": price})
        periods.sort(key=lambda p: p["bid_end"])
        return periods

    def parse_page(self, url, html, now=None):
        s = self.sections(html)
        f = lambda label, section=None: self.field(s, label, section)  # noqa: E731
        head = next(((sec, m) for sec, _ in s
                     for m in [re.match(r"Информация об?\s+(аукционе|публичном предложении|конкурсе)\s*№\s*(\d+)", sec)] if m),
                    (None, None))[1]
        kind = head.group(1) if head else ""
        lot_sec = "Информация о лоте"
        title = f("Наименование", lot_sec) or ""
        description = f("Сведения об имуществе", lot_sec) or ""
        raw_status = f("Статус", lot_sec) or ""
        status, state = aggregator_status(raw_status)
        # форма подачи предложений есть не у всех площадок (у публичного предложения Центра реализации - только
        # «Форма торга по составу участников»): нет поля - открытая, как почти у всех торгов по банкротству
        open_form = not (f("Форма представления предложений") or f("Форма торга по составу") or "").lower().startswith("закр")
        if kind == "публичном предложении":
            trade_kind = ("Открытые" if open_form else "Закрытые") + " торги посредством публичного предложения"
        elif kind == "конкурсе":
            trade_kind = "Открытый конкурс"
        else:
            trade_kind = "Открытый аукцион с " + ("открытой" if open_form else "закрытой") \
                + " формой представления предложений о цене"
        periods = self.parse_periods(html)
        packed = bidding_schedule.pack_periods(periods)
        price_start = money(f("Начальная цена", lot_sec))
        now_text = (now or datetime.datetime.now()).strftime(DATE_FORMAT)
        current = next((p["price"] for p in periods if p["bid_end"] > now_text), None) if periods else None
        applications_end = ru_datetime(f("Дата окончания представления заявок") or f("Дата окончания последнего интервала", lot_sec))
        return {
            "title": title, "description": description, "raw_status": raw_status, "status": status, "state": state,
            "kind": kind, "trade_number": head.group(2) if head else None, "trade_kind": trade_kind,
            "periods": periods, "packed": packed, "price_start": price_start,
            "price_current": current or money(f("Текущая цена", lot_sec)) or price_start,
            "applications_start": ru_datetime(f("Дата начала представления заявок") or f("Дата начала первого интервала", lot_sec)),
            "applications_end": applications_end,
            "bidding_start": ru_datetime(f("Дата проведения")) if kind == "аукционе" else None,
            "efrsb_number": f("Номер сообщения в ЕФРСБ"),
            "lot_number_in_trade": f("Номер", lot_sec),
            "trade_name": f("Наименование", "Информация об") or f("Наименование", "Информация о публичном"),
            "classifier": f("Классификатор ЕФРСБ", lot_sec),
            # где машина: организатор пишет это и в описании лота, и в общих полях торгов (Уральская ЭТП:
            # «Порядок ознакомления с имуществом: Адрес местонахождения (стоянка банка): Москва, ...»)
            "place_text": " ".join(x for x in (title, description, f("Дополнительные сведения"),
                                               f("Порядок ознакомления с имуществом")) if x),
        }

    def read_lot(self, get, url, with_trade=True, now=None):
        """Страница лота -> поля строки листа и данные для мини-аппа. Нет названия или статуса - parse_error."""
        html = self._pages.pop(url, None) or get(url)
        p = self.parse_page(url, html, now)
        title, description = p["title"], p["description"]
        if description and not is_vehicle(title):
            title = description[:250]
        if not title or not p["status"]:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({p['raw_status'] or 'пусто'})"}
        text = f"{title} {description}"
        region = property_region(p["place_text"])
        m = self.lot_re.search(url)
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title,
            "status": p["status"],
            "etp_state": p["state"],
            "etp_status": p["raw_status"],
            "vin": lot_metrics.find_vin(text),
            "vins_all": lot_metrics.lot_vins(text.upper()),
            "plate": lot_metrics.find_plate(text),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": None,
            "photos": [],
            "region": region if region in REGIONS.values() else None,
            "price_start": p["price_start"],
            "price_current": p["price_current"],
            "currency": "RUB",
            "trade_kind": p["trade_kind"],
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": p["applications_start"],
            "applications_end": bidding_schedule.final_deadline(p["applications_end"], p["packed"]) or p["applications_end"],
            "bidding_periods": p["packed"],
            "periods": p["periods"],
            "bidding_start": p["bidding_start"],
            "description": description or title,
            "efrsb_number": p["efrsb_number"] if (p["efrsb_number"] or "").isdigit() else None,
            "trade_number": p["trade_number"],
            "lot_number": m.group(1) if m else None,
            "applications_count": None,
            "organizer_name": self._organizers.get(url),
            "debtor_name": _debtor_from_trade_name(p["trade_name"]),
        }


_DEBTOR_RE = re.compile(r"(?:имуществ\w*|должник\w*)\s*(?:,\s*)?(?:принадлежащ\w*\s+|[Гг]р(?:ажданин\w*)?\.?\s+)*"
                        r"((?:ООО|АО|ПАО|ЗАО|ИП)\s*[«\"][^»\"]+[»\"]|[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:вич\w*|вн\w+|ич\w*|ын\w*|кызы|оглы)?|[А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.\s?[А-ЯЁ]\.)")


def _debtor_from_trade_name(name):
    """Должник из названия торгов («...по продаже имущества Мордачёва Василия Владимировича (ИНН ...)»)."""
    m = _DEBTOR_RE.search(name or "")
    return m.group(1).strip() if m else None


_MILEAGE_RE = re.compile(r"пробег[а-я]*[:\s-]*([\d\s]{3,10})\s*км", re.I)


def _mileage(text):
    m = _MILEAGE_RE.search(text or "")
    digits = re.sub(r"\D", "", m.group(1)) if m else ""
    return int(digits) if digits else None


# Площадки Fogsoft (02.11.2026): в ленте с них ~50 лотов, все пока - через агрегатор. Адрес - как в ссылках
# агрегатора (по нему узнаются повторы); http - где https на российском шифровании (ГОСТ TLS), которого
# OpenSSL сервера не понимает (ОТП, Тендер.Один, МЕТА-ИНВЕСТ, uTender).
FOGSOFT = [
    Fogsoft("bankrupt.centerr.ru", "Центр реализации", "https://bankrupt.centerr.ru"),
    Fogsoft("torgi.arbbitlot.ru", "АРБбитЛот", "https://torgi.arbbitlot.ru"),
    Fogsoft("bankrupt.etpu.ru", "Уральская электронная торговая площадка", "https://bankrupt.etpu.ru"),
    Fogsoft("etpugra.ru", "ЭТП «ЮГРА»", "https://etpugra.ru"),
    Fogsoft("utpl.ru", "Объединенная Торговая Площадка", "http://utpl.ru", hosts=("www.utpl.ru",)),
    Fogsoft("torgibankrot.ru", "ООО «Специализированная организация по проведению торгов – Южная Электронная Торговая Площадка»",
            "https://torgibankrot.ru"),
    # Тендер.Один (bankrupt.tender.one, код 11) - нет: http отправляет на https, а https с ВМ не открывается
    # (02.11.2026, обрыв на рукопожатии TLS); лоты с него - через агрегатор.
    Fogsoft("www.meta-invest.ru", "МЕТА-ИНВЕСТ", "http://www.meta-invest.ru", hosts=("meta-invest.ru",)),
    Fogsoft("utender.ru", "uTender", "http://utender.ru", hosts=("www.utender.ru",)),
]

_MSK_TZ = datetime.timezone(datetime.timedelta(hours=3))


def _iso_msk(value):
    """«2026-11-25T08:00:00.000000Z» / «2026-11-24T14:00:00+03:00» -> «2026-11-25 11:00:00» (время МСК, как в листе)."""
    try:
        d = datetime.datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo:
        d = d.astimezone(_MSK_TZ).replace(tzinfo=None)
    return d.strftime(DATE_FORMAT)


# --- Альфалот (alfalot.ru) ---

class Alfalot:
    """Витрина Альфалота (alfalot.ru/showcase, проверено 02.11.2026) - открытый JSON API, тот же, что у браузера:
    список - /api/showcase/lots/recommended/paginated (категория 4 «Транспорт», 60 лотов на страницу, вся
    Россия: 1623 лота, из них открыто ~925), карточка - /api/showcase/lots/card?id=<номер> (описание, цены,
    график снижения цены, фото, должник, суд и номер дела, организатор, номер ЕФРСБ). Сама площадка торгов -
    bankrupt.alfalot.ru на движке Fogsoft, но её поиск нам не нужен: всё есть в API витрины.
    Фильтр витрины по региону бесполезен: место машины в списке у 1576 лотов из 1623 пустое, а по региону
    02.11.2026 находилось 5 машин Москвы против 103 у ScanLot. Поэтому регион - по карточке каждой открытой
    машины: место из текста лота, иначе регион лота на витрине, иначе должник (ИНН, суд, номер дела -
    debtor_region). Карточку каждого лота читаем один раз за жизнь процесса (_regions), в этом же обходе
    отдаём read_lot из памяти (_cards).
    Адрес лота - ecosystem.alfalot.ru/showcase/lot/<номер>: такой даёт и агрегатор (повторы узнаются по адресу,
    остальные - по VIN), с него витрина ведёт на площадку. Фото витрины - без водяных знаков, но 400x400."""

    host = "ecosystem.alfalot.ru"
    hosts = {"ecosystem.alfalot.ru", "alfalot.ru", "www.alfalot.ru"}
    platform = "Альфалот"
    api = "https://alfalot.ru/api/showcase/lots"
    cars_only = False    # «Транспорт» - вместе с грузовиками и спецтехникой; машины отбирает is_vehicle
    page_size = 60       # больше витрина не отдаёт
    max_pages = 60       # 02.11.2026 - 28 страниц
    open_statuses = ("прием заявок", "извещение опубликовано")  # и «Прием заявок на интервале не активен»
    lot_re = re.compile(r"alfalot\.ru/showcase/lot/(\d+)")

    def __init__(self):
        self._regions = {}  # ключ лота -> регион (или None) - карточку читали
        self._cards = {}    # номер лота -> карточка, прочитанная в этом обходе

    def lot_id_from_url(self, url):
        m = self.lot_re.search(url or "")
        return lot_id_for(self.host, m.group(1)) if m else None

    @staticmethod
    def lot_url(number):
        return f"https://ecosystem.alfalot.ru/showcase/lot/{number}"

    def card(self, get, number):
        data = json.loads(get(f"{self.api}/card?id={number}") or "{}")
        if not data.get("success") or not data.get("data"):
            raise ValueError(f"Альфалот: карточки лота {number} нет ({str(data)[:80]})")
        return data["data"]

    @staticmethod
    def card_region(card):
        """Регион по карточке: место машины в тексте, иначе регион лота на витрине, иначе должник."""
        text = " ".join(x for x in (card.get("title"), card.get("description"), card.get("address")) if x)
        found = [property_region(text), _region((card.get("region") or {}).get("code"))]
        bargain = card.get("bargain") or {}
        case = bargain.get("case") or {}
        found.append(debtor_region(None, (card.get("debtor") or {}).get("inn"),
                                   (case.get("court") or {}).get("arbitrage_tribunal"), case.get("case_number")))
        return next((r for r in found if r in REGIONS.values()), next((r for r in found if r), None))

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub] машин Москвы и области: url, key, lot_number, trade_number, title, price_start,
        applications_end, list_status, region."""
        items = {}
        for page in range(1, self.max_pages + 1):
            data = json.loads(get(f"{self.api}/recommended/paginated?page={page}&per_page={self.page_size}"
                                  f"&categories=4") or "{}")
            lots = data.get("lots") or []
            for it in lots:
                items.setdefault(it.get("id"), it)
            if sleep:
                sleep()
            if len(lots) < self.page_size or page * self.page_size >= (data.get("total") or 0):
                break
        if not items:
            raise ValueError("Альфалот: список транспорта пуст")
        today = datetime.datetime.now().strftime(DATE_FORMAT)
        wanted = {REGIONS[r] for r in regions if r in REGIONS}
        self._cards = {}
        out = []
        for number, it in items.items():
            status = etp_status._norm(it.get("status"))
            if not number or not status.startswith(self.open_statuses):
                continue  # «Заявка допущена» - торги 2024 года, «Определение участников» - заявки уже не принимают
            vin = next((e.get("key") for e in it.get("extension") or [] if e.get("type") == "gibdd"), None)
            if not is_vehicle(f"{it.get('title') or ''} {vin or ''}"):
                continue
            end = _iso_msk(it.get("bid_end_date"))
            if end and end < today:
                continue
            url = self.lot_url(number)
            key = listing_key(url)
            if key not in self._regions:
                try:
                    card = self.card(get, number)
                except Exception as e:  # noqa: BLE001 - не прочиталась - попробуем в следующем обходе
                    print(f"  Альфалот: карточка {number} не прочиталась: {e}")
                    continue
                if sleep:
                    sleep()
                self._cards[str(number)] = card
                self._regions[key] = self.card_region(card)
            region = self._regions[key]
            if region not in wanted:
                continue
            out.append({"url": url, "key": key, "lot_number": str(number),
                        "trade_number": str(it.get("auction_number") or "") or None, "title": it.get("title") or "",
                        "price_start": it.get("price"), "applications_end": end,
                        "list_status": it.get("status") or "", "region": region})
        return out

    def read_lot(self, get, url, with_trade=True, now=None):
        """Карточка лота (API витрины) -> поля строки листа и данные для мини-аппа."""
        m = self.lot_re.search(url or "")
        if not m:
            return {"url": url, "lot_id": None, "title": None, "parse_error": "в адресе нет номера лота"}
        d = self._cards.pop(m.group(1), None) or self.card(get, m.group(1))
        raw_status = d.get("status") or ""
        status, state = aggregator_status(raw_status)
        title = " ".join((d.get("title") or "").split())
        description = " ".join((d.get("description") or "").split())
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"в карточке нет названия или статуса ({raw_status or 'пусто'})"}
        bargain = d.get("bargain") or {}
        kind = ((bargain.get("type") or {}).get("name") or "").lower()
        periods = []
        for p in d.get("intervals") or []:
            bid_end = _iso_msk(p.get("end_receipt_requests_date") or p.get("end_date"))
            price = money(str(p.get("price") or ""))
            if bid_end and price:
                periods.append({"begin": _iso_msk(p.get("start_receipt_requests_date") or p.get("start_date")),
                                "end": _iso_msk(p.get("end_date")) or bid_end, "bid_end": bid_end, "price": price})
        periods.sort(key=lambda p: p["bid_end"])
        packed = bidding_schedule.pack_periods(periods)
        price_start = money(str(d.get("start_price") or ""))
        now_text = (now or datetime.datetime.now()).strftime(DATE_FORMAT)
        current = next((p["price"] for p in periods if p["bid_end"] > now_text), None)
        if "публичн" in kind:
            trade_kind = "Открытые торги посредством публичного предложения"
        elif "конкурс" in kind:
            trade_kind = "Открытый конкурс"
        else:
            trade_kind = "Открытый аукцион с " + ("закрытой" if "закрыт" in kind else "открытой") \
                + " формой представления предложений о цене"
        applications_end = _iso_msk(d.get("bid_end_date"))
        gibdd = next((e for e in d.get("extensions") or [] if e.get("type") == "gibdd"), {})
        text = f"{title} {description}"
        photos = [{"full": u, "thumb": u} for u in d.get("photos") or [] if u]
        region = self._regions.get(listing_key(url)) or self.card_region(d)
        organiser, manager, debtor = d.get("organiser") or {}, d.get("arbitrage_manager") or {}, d.get("debtor") or {}
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title[:300],
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": lot_metrics.find_vin(text) or lot_metrics.find_vin(gibdd.get("key") or ""),
            "vins_all": lot_metrics.lot_vins(text.upper()),
            "plate": lot_metrics.find_plate(text),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": photos[0]["full"] if photos else None,
            "photos": photos,
            "region": region if region in REGIONS.values() else None,
            "price_start": price_start,
            "price_current": current or money(str(d.get("current_price") or "")) or price_start,
            "currency": "RUB",
            "trade_kind": trade_kind,
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": _iso_msk(d.get("bid_start_date")),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": _iso_msk(d.get("start_date")) if "аукцион" in kind else None,
            "description": description or title,
            "efrsb_number": str(bargain.get("efrsb_trade_messageId") or "") or None,
            "trade_number": str(bargain.get("purchase_num") or "") or None,
            "lot_number": str(d.get("lot_number") or "") or None,
            "applications_count": None,
            "organizer_name": organiser.get("name"),
            "organizer_phone": phone_digits(organiser.get("phone")),
            "organizer_email": organiser.get("email"),
            "manager_name": manager.get("name"),
            "manager_sro": (organiser.get("sro") or {}).get("short_name"),
            "debtor_name": debtor.get("name_short") or debtor.get("name"),
            "debtor_inn": debtor.get("inn"),
        }


# --- Профит (etp-profit.ru) ---

class Profit:
    """Новый сайт Профита (etp-profit.ru, с осени 2026; проверено 03.11.2026) - обычные страницы без скриптов.
    Список - /lots?search=true&status_id=N (15 лотов на страницу, вся Россия, все виды имущества; фильтра
    региона нет; порядок строк плавает - читаем кусками по дате окончания, _rows_between): статусы 2 «Объявлен», 3 «Идет прием заявок», 99 «Ожидание начала следующего шага» (публичное
    предложение между этапами). В строке списка - название (обрезано), сроки приёма заявок, номер и статус
    торгов, должник и цена. Машины отбираем по названию (is_vehicle), регион - по тексту лота
    (property_region), а если место не названо - по должнику со страницы торгов (ИНН, суд, номер дела ->
    debtor_region). Лот - /<вид>/<торги>/lots/<лот> (вид: otpp - публичное
    предложение, oaof/oazf - аукцион): статус, цены, график «Этапы снижения цены» (#stepsTable); торги -
    /<вид>/<торги>: организатор, управляющий, должник, номер торгов на ЕФРСБ, вид торгов. Фото - файлы в
    «Документах» лота (jpg с телефона по 4-7 МБ и PDF «Фото ...»): их скачивает и уменьшает сервер (docphotos,
    как у Центра реализации), read_lot отдаёт лот без фото.
    Агрегатор ссылается на страницу торгов (/oaof/22493), а не лота: такие лоты он узнаёт по VIN (Dedup).
    Зачем площадка: 03.11.2026 у 7 из 23 идущих публичек Москвы и области, которых нет в ленте, старый аукцион
    был на Профите, а новые торги (публичное предложение) агрегатор не опубликовал."""

    host = "etp-profit.ru"
    hosts = {"etp-profit.ru", "www.etp-profit.ru"}
    platform = "Профит"
    base = "https://etp-profit.ru"
    statuses = (2, 3, 99)
    page_size = 15
    max_pages = 20        # листание одного дня (_rows_between), защита от бесконечного цикла
    horizon_days = 400    # окончание приёма заявок - не дальше (публички бывают по полгода)
    lot_re = re.compile(r"/([a-z]{3,5})/(\d+)/lots/(\d+)")

    def __init__(self):
        self._regions = {}    # ключ лота -> регион (по тексту или должнику; None)
        self._debtors = {}    # путь торгов -> (регион должника, поля торгов)
        self._pages = {}      # адрес -> страница лота, прочитанная в этом обходе

    def lot_id_from_url(self, url):
        m = self.lot_re.search(url or "")
        return lot_id_for(self.host, m.group(3)) if m else None

    @staticmethod
    def _rows(html):
        """Строки списка -> [dict]: path, title, trade_path, status, start, end, debtor, price."""
        out = []
        for block in re.split(r'<li class="collection-item">', html or "")[1:]:
            link = re.search(r'href="(/[a-z]{3,5}/\d+/lots/\d+)" class="blue-text bold">(.*?)</a>', block, re.S)
            if not link:
                continue
            trade = re.search(r'href="(/[a-z]{3,5}/\d+)">', block)
            dates = re.findall(r'ti-applications-(start|end)"[^>]*></i>\s*([\d.: ]+)', block)
            status = re.search(r'competition-status-text-\d+">(.*?)</span>', block, re.S)
            debtor = re.search(r"Должник:\s*<span[^>]*>(.*?)</span>", block, re.S)
            price = re.search(r'<div class="fs36 light">\s*([\d\s\xa0]+)\.<span class="kopeyki">(\d\d)', block)
            when = {k: ru_datetime(v.strip()) for k, v in dates}
            out.append({
                "path": link.group(1), "title": text_of(link.group(2)),
                "trade_path": trade.group(1) if trade else None,
                "status": text_of(status.group(1)) if status else "",
                "start": when.get("start"), "end": when.get("end"),
                "debtor": text_of(debtor.group(1)) if debtor else None,
                "price": money(f"{price.group(1)},{price.group(2)}") if price else None,
            })
        return out

    @staticmethod
    def sections(html):
        """{(раздел, подпись): значение}: пары «подпись - значение» (row table_row), раздел - заголовок
        <div class="col s12 bold">."""
        out, section = {}, ""
        token = re.compile(r'<div class="col s12 bold">(.*?)</div>|<div class="col s12 m6 l3 grey-text light">(.*?)</div>\s*'
                           r'<div class="col s12 m6 l9">(.*?)</div>\s*</div>', re.S)
        for m in token.finditer(html or ""):
            if m.group(1) is not None:
                section = text_of(m.group(1))
                continue
            out.setdefault((section, text_of(m.group(2))), text_of(m.group(3)))
        return out

    field = staticmethod(TorgGroup.field)

    @staticmethod
    def parse_periods(html):
        """«Этапы снижения цены» -> [{begin, end, bid_end, price}]: заявки принимают весь этап."""
        m = re.search(r'<table id="stepsTable">.*?</table>', html or "", re.S)
        periods = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(0) if m else "", re.S):
            cells = [text_of(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) < 4:
                continue
            begin, end, price = ru_datetime(cells[1]), ru_datetime(cells[2]), money(cells[3].replace(".", ","))
            if end and price:
                periods.append({"begin": begin, "end": end, "bid_end": end, "price": price})
        periods.sort(key=lambda p: p["bid_end"])
        return periods

    def _trade(self, get, trade_path, sleep=None):
        """Страница торгов (одна на все лоты торгов) -> (регион должника, поля торгов). Не прочиталась -
        (None, {}): лот без должника просто не берём в этом обходе."""
        if trade_path not in self._debtors:
            try:
                html = get(self.base + trade_path)
            except Exception as e:  # noqa: BLE001
                print(f"  Профит: страница торгов {trade_path} не прочиталась: {e}")
                return None, {}
            if sleep:
                sleep()
            s = self.sections(html)
            f = lambda label, section: self.field(s, label, section)  # noqa: E731
            debtor = f("Фамилия, имя, отчество", "Сведения о должнике") or f("Наименование", "Сведения о должнике") \
                or f("Полное наименование", "Сведения о должнике")
            kind = re.search(r"Номер торгов\s*\d+\s*[–-]\s*[А-ЯЁ]+\s*\(([^)]+)\)", text_of(html))
            fields = {
                "organizer_name": f("Наименование", "Организатор торгов"),
                "organizer_phone": phone_digits(f("Номер контактного телефона", "Организатор")),
                "organizer_email": f("Адрес электронной почты", "Организатор"),
                "manager_name": f("Фамилия, имя, отчество", "Арбитражный управляющий"),
                "manager_sro": f("Название саморегулируемой", "Арбитражный управляющий"),
                "debtor_name": debtor,
                "debtor_inn": f("ИНН", "Сведения о должнике"),
                "efrsb_number": f("Идентификационный номер торгов на ЕФРСБ", None),
                "trade_kind_text": kind.group(1) if kind else None,
            }
            region = debtor_region(None, fields["debtor_inn"], f("Наименование арбитражного суда", None),
                                   f("Номер дела о банкротстве", None))
            self._debtors[trade_path] = (region, fields)
        return self._debtors[trade_path]

    def _rows_between(self, get, status, first, last, sleep=None):
        """Строки списка со статусом status и окончанием приёма заявок с first по last (даты). Порядок строк в
        списке площадки плавает: 03.11.2026 при листании 44 страниц «Идет прием заявок» из 652 строк
        уникальных было 405-442 - лоты повторялись, а часть не попадала ни на одну страницу. Поэтому список
        делим по дате окончания пополам, пока кусок не уместится на одну страницу (меньше 15 строк); день,
        где лотов больше страницы, - листаем дважды. Конец диапазона у площадки - «до 00:00 этого дня» (с 05.11 по
        05.11 - пусто), поэтому в запрос идёт следующий день."""
        url = (f"{self.base}/lots?search=true&status_id={status}&applications_end_date_from={first:%d.%m.%Y}"
               f"&applications_end_date_to={last + datetime.timedelta(days=1):%d.%m.%Y}")
        found = self._rows(get(url))
        if sleep:
            sleep()
        if len(found) < self.page_size:
            return found
        if first < last:
            mid = first + (last - first) // 2
            return (self._rows_between(get, status, first, mid, sleep)
                    + self._rows_between(get, status, mid + datetime.timedelta(days=1), last, sleep))
        out = {}
        for _ in range(2):
            for page in range(1, self.max_pages + 1):
                rows = self._rows(get(f"{url}&page={page}"))
                for r in rows:
                    out.setdefault(r["path"], r)
                if sleep:
                    sleep()
                if len(rows) < self.page_size:
                    break
        return list(out.values())

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub] машин Москвы и области: url, key, lot_number, trade_number, title, price_start,
        applications_end, list_status, region."""
        rows = {}
        today = datetime.date.today()
        for status in self.statuses:
            for r in self._rows_between(get, status, today - datetime.timedelta(days=1),
                                        today + datetime.timedelta(days=self.horizon_days), sleep):
                rows.setdefault(r["path"], r)
        if not rows:
            raise ValueError("Профит: список лотов пуст")
        today = datetime.datetime.now().strftime(DATE_FORMAT)
        wanted = {REGIONS[r] for r in regions if r in REGIONS}
        self._pages = {}
        out = []
        for path, r in rows.items():
            if not is_vehicle(r["title"]) or (r["end"] and r["end"] < today):
                continue
            url = self.base + path
            key = listing_key(url)
            if key not in self._regions:
                try:
                    html = get(url)
                except Exception as e:  # noqa: BLE001 - лот возьмём в следующем обходе
                    print(f"  Профит: страница лота {url} не прочиталась: {e}")
                    continue
                if sleep:
                    sleep()
                self._pages[url] = html
                s = self.sections(html)
                region = property_region(" ".join(x for x in (r["title"], self.field(s, "Наименование лота"),
                                                              self.field(s, "Сведения об имуществе")) if x))
                if region is None and r["trade_path"]:  # место машины не названо - регион должника
                    region = self._trade(get, r["trade_path"], sleep)[0]
                self._regions[key] = region
            region = self._regions[key]
            if region not in wanted:
                continue
            m = self.lot_re.search(path)
            out.append({"url": url, "key": key, "lot_number": m.group(3), "trade_number": m.group(2),
                        "title": r["title"], "price_start": r["price"], "applications_end": r["end"],
                        "list_status": r["status"], "region": region})
        return out

    def read_lot(self, get, url, with_trade=True, now=None):
        """Страница лота (+ торгов) -> поля строки листа и данные для мини-аппа. Нет названия или статуса -
        parse_error."""
        m = self.lot_re.search(url or "")
        if not m:
            return {"url": url, "lot_id": None, "title": None, "parse_error": "в адресе нет номера лота"}
        html = self._pages.pop(url, None) or get(url)
        s = self.sections(html)
        f = lambda label: self.field(s, label)  # noqa: E731
        title = f("Наименование лота") or ""
        raw_status = f("Статус торгов по лоту") or ""
        status, state = aggregator_status(raw_status)
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({raw_status or 'пусто'})"}
        trade_region, trade = self._trade(get, f"/{m.group(1)}/{m.group(2)}") if with_trade else (None, {})
        description = f("Сведения об имуществе") or ""
        if is_vehicle(title) and not lot_metrics.find_vin(description):
            description = f"{title}. {description}".strip(". ")
        periods = self.parse_periods(html)
        packed = bidding_schedule.pack_periods(periods)
        price_start = money((re.search(r'Начальная цена продажи\s*</small>\s*<div class="fs36 light">\s*([\d\s\xa0]+)\.'
                                       r'<span class="kopeyki">(\d\d)', html) or [None, ""])[1] or "") \
            or money((f("Начальная цена продажи имущества") or "").split("руб")[0].replace(".", ","))
        now_text = (now or datetime.datetime.now()).strftime(DATE_FORMAT)
        current = next((p["price"] for p in periods if p["bid_end"] > now_text), None)
        kind = (trade.get("trade_kind_text") or "").lower()
        if m.group(1) == "otpp" or "публичн" in kind:
            trade_kind = ("Закрытые" if kind.startswith("закр") else "Открытые") + " торги посредством публичного предложения"
        elif "конкурс" in kind:
            trade_kind = "Открытый конкурс"
        else:
            trade_kind = "Открытый аукцион с " + ("закрытой" if "закрытой формой" in kind or m.group(1) == "oazf"
                                                  else "открытой") + " формой представления предложений о цене"
        applications_end = ru_datetime(f("Окончание приема заявок"))
        text = f"{title} {description}"
        region = self._regions.get(listing_key(url)) or property_region(text) or trade_region
        return {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title[:300],
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": lot_metrics.find_vin(text),
            "vins_all": lot_metrics.lot_vins(text.upper()),
            "plate": lot_metrics.find_plate(text),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": None,
            "photos": [],  # фото - из документов лота: их сохраняет сервер (etp_collect.photo_pass, docphotos)
            "region": region if region in REGIONS.values() else None,
            "price_start": price_start,
            "price_current": current or price_start,
            "currency": "RUB",
            "trade_kind": trade_kind,
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": ru_datetime(f("Начало приема заявок")),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": None,
            "description": description or title,
            "efrsb_number": trade.get("efrsb_number") if (trade.get("efrsb_number") or "").isdigit() else None,
            "trade_number": m.group(2),
            "lot_number": m.group(3),
            "applications_count": None,
            **{k: trade.get(k) for k in ("organizer_name", "organizer_phone", "organizer_email", "manager_name",
                                         "manager_sro", "debtor_name", "debtor_inn")},
        }


# --- Фабрикант (www.fabrikant.ru) ---

class Fabrikant:
    """Фабрикант (с 18.11.2026; через агрегатор в ленте было 25 его лотов). Сайт отвечает и ВМ.
    Поиск - страница Next.js /procedure/search/sales с фильтрами в адресе: раздел «Торги по банкротству»
    (section_ids[]=6), регион имущества (delivery_place_region_ids[]: Москва, Московская область), статусы
    «Прием заявок» (1) и «Ожидает приёма заявок» (5). 10 карточек на страницу, их данные - в self.__next_f.push
    (как у агрегатора, nextjs_json): номер «№ <процедура>-<лот>», название, ссылка на процедуру, статус;
    всего страниц - pagesCount. 18.11.2026 - 62 лота всего имущества на 7 страницах; машины - по названию.
    Процедура - /v2/trades/procedure/view/<код>: общие сведения (ЕФРСБ, управляющий, организатор с почтой и
    телефоном, должник) и блоки лотов (lot_head_<id>, data-lot-idc - код лота, статус - kim-state-label). Если
    лотов несколько, данные лота - на /v2/trades/procedure/lot/view/<код>/<код лота>. У лота: «Предмет торгов»,
    «Описание», характеристики (VIN, марка, модель, год, госномер, коробка...), место (регион, адрес), цена
    (lot_price), сроки приёма заявок (proposal_date_start/stop), у публичного предложения - этапы снижения
    цены. Фото на страницах нет (только в документах) - у таких лотов фото агрегатора.
    Номера в адресе процедуры нет (код - случайная строка), а номер лота нужен из ссылки (lot_id_from_url:
    лист lots_current_month без колонки lot_id). Ссылка лота - адрес процедуры с ?lot=<процедура>-<лот>
    (лишний параметр Фабрикант не замечает), номер - процедура * 10 + лот; лот дальше 9-го не берём (номер не
    уместится, а таких машин в процедурах не видели)."""

    host = "www.fabrikant.ru"
    hosts = {"www.fabrikant.ru", "fabrikant.ru"}
    platform = "Электронная торговая площадка «Фабрикант»"
    base = "https://www.fabrikant.ru"
    region_ids = {77: "xVpBKhHQGM_wSt6xsRvDFg", 50: "v5Vyhe3DF-8Z4oX6kQWKhA"}  # delivery_place_region_ids
    statuses = (1, 5)  # «Прием заявок», «Ожидает приёма заявок»
    max_pages = 20     # 18.11.2026 - 7 страниц
    url_re = re.compile(r"/v2/trades/procedure/view/([A-Za-z0-9_-]+)\?lot=(\d+)-(\d+)")
    _card_re = re.compile(r'"data-id":(\d+),"children"')
    # ссылка карточки: до 12.2026 - на процедуру (/procedure/view/<код>), с начала 12.2026 - на лот
    # (/procedure/lot/view/<код процедуры>/<код лота>; список 14 проходов был пуст). Код процедуры - первый.
    _name_re = re.compile(r'"url":"https://(?:www\.)?fabrikant\.ru/v2/trades/procedure/(?:lot/)?view/([A-Za-z0-9_-]+)'
                          r'(?:/[A-Za-z0-9_-]+)?","name":"((?:[^"\\]|\\.)*)"')
    _number_re = re.compile(r'"children":\["№ ",(\d+),"-(\d+)"\]')
    _badge_re = re.compile(r'"data-slot":"badge"[^{}]*?"children":"([^"]+)"')
    # характеристики объекта (VIN, марка, модель, год, госномер, коробка...) - отдельные form-group внутри раздела
    _spec_re = re.compile(r'form-group-element-characteristics_object-[\w-]+">\s*<label>\s*<strong>(.*?)</strong>\s*</label>'
                          r'(.*?)</div>', re.S)

    def lot_id_from_url(self, url):
        m = self.url_re.search(url or "")
        if not m or not 0 < int(m.group(3)) <= 9:
            return None
        return lot_id_for(self.host, int(m.group(2)) * 10 + int(m.group(3)))

    def lot_url(self, code, procedure, seq):
        return f"{self.base}/v2/trades/procedure/view/{code}?lot={procedure}-{seq}"

    def list_url(self, page, regions=REGIONS):
        params = [("page_number", page), ("section_ids[]", 6)]
        params += [("delivery_place_region_ids[]", self.region_ids[r]) for r in regions if r in self.region_ids]
        params += [("statuses[]", s) for s in self.statuses]
        return f"{self.base}/procedure/search/sales?" + urlencode(params)

    def parse_list(self, html):
        """Страница поиска -> ([stub], всего страниц)."""
        data = nextjs_json.extract_combined_payload(html or "")
        pages = re.search(r'"pagesCount":(\d+)', data)
        starts = [m.start() for m in self._card_re.finditer(data)]
        stubs = []
        for i, s in enumerate(starts):
            seg = data[s: starts[i + 1] if i + 1 < len(starts) else s + 12000]
            name, number = self._name_re.search(seg), self._number_re.search(seg)
            if not name or not number:
                continue
            try:
                title = json.loads('"' + name.group(2) + '"')
            except ValueError:
                continue
            title = nextjs_json.resolve_text_ref(data, title)  # длинное название - ссылкой «$94» на отдельный чанк
            if not title:
                continue
            url = self.lot_url(name.group(1), number.group(1), number.group(2))
            badges = self._badge_re.findall(seg)
            stubs.append({"url": url, "key": listing_key(url), "lot_number": f"{number.group(1)}-{number.group(2)}",
                          "trade_number": number.group(1), "title": " ".join(str(title).split()), "price_start": None,
                          "applications_start": None, "applications_end": None,
                          "list_status": badges[0] if badges else ""})
        return stubs, int(pages.group(1)) if pages else 1

    def list_lots(self, get, regions=REGIONS, sleep=None):
        """-> [stub] машин Москвы и области (is_vehicle по названию)."""
        out = {}
        for page in range(1, self.max_pages + 1):
            stubs, pages = self.parse_list(get(self.list_url(page, regions)))
            for stub in stubs:
                out.setdefault(stub["key"], stub)
            if sleep:
                sleep()
            if not stubs or page >= pages:
                break
        return [s for s in out.values() if is_vehicle(s["title"])]

    @staticmethod
    def groups(html):
        """Разделы страницы: [(имя раздела panel-group-element-<имя>, подпись, HTML значения)] по порядку."""
        out = []
        parts = re.split(r'<div class="panel-group panel-group-element-([A-Za-z0-9_]+)"', html or "")
        for name, chunk in zip(parts[1::2], parts[2::2]):
            chunk = chunk.split('<div class="panel panel-default panel-striped lot_head_')[0]
            label = re.search(r'<div class="col-md-4">(.*?)</div>', chunk, re.S)
            value = chunk.split('<div class="col-md-8">', 1)
            out.append((name, text_of(label.group(1)) if label else "", value[1] if len(value) > 1 else chunk))
        return out

    @staticmethod
    def pairs(fragment):
        """«<strong>Подпись</strong> значение» внутри раздела (организатор, должник, характеристики, место)."""
        out = {}
        for m in re.finditer(r"<strong>(.*?)</strong>(.*?)(?=<strong>|</div>|$)", fragment or "", re.S):
            key = text_of(m.group(1)).rstrip(":").strip()
            if key and key not in out:
                out[key] = text_of(m.group(2)).lstrip(": ").strip()
        return out

    @staticmethod
    def stages(fragment):
        """Этапы снижения цены публичного предложения -> [{begin, end, bid_end, price}]."""
        text = text_of(fragment)
        out = []
        for m in re.finditer(r"Дата начала этапа приема заявок\s+(\d\d\.\d\d\.\d{4} \d\d:\d\d)\s+Дата завершения этапа "
                             r"приема заявок\s+(\d\d\.\d\d\.\d{4} \d\d:\d\d)\s+Начальная цена\s+([\d \u00a0]+,\d\d)", text):
            begin, end, price = ru_datetime(m.group(1)), ru_datetime(m.group(2)), money(m.group(3))
            if end and price:
                out.append({"begin": begin, "end": end, "bid_end": end, "price": price})
        out.sort(key=lambda p: p["bid_end"])
        return out

    def read_lot(self, get, url, with_trade=True):
        """Процедура (+ страница лота, если лотов несколько) -> поля строки листа, как TorgGroup.read_lot."""
        m = self.url_re.search(url or "")
        if not m:
            return {"url": url, "lot_id": None, "title": None, "parse_error": "ссылка без номера лота (?lot=N-M)"}
        code, procedure, seq = m.group(1), m.group(2), int(m.group(3))
        html = get(f"{self.base}/v2/trades/procedure/view/{code}")
        lot_codes = [c for c in re.findall(r'data-lot-idc="([A-Za-z0-9_-]+)"', html)]
        lot_html = html
        if len(lot_codes) > 1:
            if seq > len(lot_codes):
                return {"url": url, "lot_id": None, "title": None, "parse_error": f"в процедуре нет лота {seq}"}
            lot_html = get(f"{self.base}/v2/trades/procedure/lot/view/{code}/{lot_codes[seq - 1]}")
        blocks = etp_status.fabrikant_lot_blocks(lot_html)
        raw_status = blocks[0][0] if blocks else ""
        status, state = aggregator_status(raw_status)
        lot_part = blocks[0][1] if blocks else lot_html
        g = {name: (label, value) for name, label, value in reversed(self.groups(lot_part))}
        val = lambda name: text_of(g[name][1]) if name in g else None  # noqa: E731
        title = val("name")
        if not title or not status:
            return {"url": url, "lot_id": None, "title": title,
                    "parse_error": f"на странице лота нет названия или статуса ({raw_status or 'пусто'})"}
        description = val("description") or title
        specs = {}
        for sm in self._spec_re.finditer(lot_part):
            key, value = text_of(sm.group(1)).rstrip(":").strip(), text_of(sm.group(2))
            if key and value and key not in specs:
                specs[key] = value
        place = {}
        stages_html = ""
        for name, label, value in self.groups(lot_part):
            if name == "lot_delivery_place":
                place = self.pairs(value)
            elif "Этап" in label or "proposal_stages" in value:
                stages_html += value
        periods = self.stages(stages_html or lot_part)
        packed = bidding_schedule.pack_periods(periods)
        price_start = money(re.sub(r"Цена без НДС\s*:?", "", val("lot_price") or "")) or (periods[0]["price"] if periods else None)
        applications_end = ru_datetime(val("proposal_date_stop") or "")
        region = (place.get("Субъект РФ\\Регион") or "").strip()
        region = {"москва": REGIONS[77], "г. москва": REGIONS[77], "московская область": REGIONS[50]}.get(region.lower(), region)
        spec_line = ", ".join(f"{k} {v}" for k, v in specs.items() if v and k != "VIN номер")
        if spec_line and spec_line not in description:
            description = f"{description}\nХарактеристики: {spec_line}"
        kind = next((text_of(v) for n, lab, v in self.groups(html) if lab.startswith("Способ проведения процедуры")), "")
        if "публичн" in kind.lower():
            trade_kind = "Открытые торги посредством публичного предложения"
        elif "конкурс" in kind.lower():
            trade_kind = "Открытый конкурс"
        else:
            trade_kind = "Открытый аукцион с открытой формой представления предложений о цене"
        data = {
            "url": url,
            "lot_id": self.lot_id_from_url(url),
            "title": title,
            "status": status,
            "etp_state": state,
            "etp_status": raw_status,
            "vin": specs.get("VIN номер") or lot_metrics.find_vin(title) or lot_metrics.find_vin(description),
            "vins_all": lot_metrics.lot_vins((title + " " + description).upper()),
            "plate": specs.get("Гос. номер") or lot_metrics.find_plate(title) or lot_metrics.find_plate(description),
            "mileage_km": _mileage(description) or _mileage(title),
            "photo_url": None,
            "photos": [],
            "region": region or None,
            "price_start": price_start,
            "price_current": price_start,
            "currency": "RUB",
            "trade_kind": trade_kind,
            "trade_section": "Банкротство",
            "platform": self.platform,
            "etp_url": url,
            "applications_start": ru_datetime(val("proposal_date_start") or "") or (periods[0]["begin"] if periods else None),
            "applications_end": bidding_schedule.final_deadline(applications_end, packed) or applications_end,
            "bidding_periods": packed,
            "periods": periods,
            "bidding_start": None,
            "description": description,
            "efrsb_number": None,
            "trade_number": procedure,
            "lot_number": f"{procedure}-{seq}",
            "applications_count": None,
        }
        if with_trade:
            data.update(self.procedure_fields(html))
        return data

    def procedure_fields(self, html):
        """Общие сведения процедуры: номер ЕФРСБ, организатор с почтой и телефоном, управляющий, должник."""
        by_label = {}
        named = {}
        for name, label, value in self.groups(html):
            by_label.setdefault(label, value)
            named.setdefault(name, value)
        lab = lambda prefix: next((text_of(v) for k, v in by_label.items() if k.startswith(prefix)), None)  # noqa: E731
        org = self.pairs(named.get("procedure_organizer"))
        debtor = self.pairs(named.get("procedure_debtor"))
        manager = " ".join(x for x in (lab("Фамилия арбитражного"), lab("Имя арбитражного"), lab("Отчество арбитражного"))
                           if x) or None
        debtor_name = " ".join(x for x in (debtor.get("Фамилия"), debtor.get("Имя"), debtor.get("Отчество")) if x) \
            or debtor.get("Полное наименование") or debtor.get("Наименование") or debtor.get("Сокращенное наименование")
        efrsb = re.sub(r"\D", "", lab("№ сообщения в ЕФРСБ") or "")
        return {
            "efrsb_number": efrsb or None,
            "organizer_name": org.get("Полное наименование") or org.get("Контактное лицо"),
            "organizer_phone": phone_digits(org.get("Телефон")),
            "organizer_email": (org.get("E-mail") or "").strip() or None,
            "manager_name": manager,
            "manager_sro": lab("СРО"),
            "debtor_name": debtor_name or None,
            "debtor_inn": (debtor.get("ИНН") or "").strip() or None,
        }


# Альфалот - до Fogsoft: читается за минуты, а восемь площадок Fogsoft - больше часа
COLLECTORS = [TorgGroup(), Mets(), Cdt(), LotOnline(), Alfalot(), Profit(), AuPro(), Fabrikant(), *FOGSOFT]


# --- фото со страницы лота на площадке ---
# Фото агрегатора - его копии фото площадки с его водяным знаком «Торги России» поверх (у МЭТС и ЦДТ
# под ним ещё знак самой площадки). Сервер берёт фото прямо со страницы лота на площадке
# (status_refresh.py - со страниц, которые и так читает; etp_collect.photo_pass - остальные лоты
# ленты), мини-апп показывает их вместо фото агрегатора (lots.py). Проверено 16.10.2026:
#   clean    - оригиналы без водяных знаков: ТоргГрупп (и АУКЦИОНПРО - тот же движок);
#   platform - со знаком самой площадки, но без знака агрегатора: МЭТС, ЦДТ.
# Остальные крупные площадки (НИС, ELECTRO-TORGI, Фабрикант, РАД, Центр реализации, Профит) фото в
# странице не отдают - у их лотов остаются фото агрегатора.
PHOTO_KIND = {"bankrot.torggroup.org": "clean", "au-pro.ru": "clean", "m-ets.ru": "platform",
              "torgi.cdtrf.ru": "platform", "catalog.lot-online.ru": "clean",
              # Альфалот: фото витрины без знаков, но уменьшены до 400x400 - фото агрегатора ими не заменяем
              "ecosystem.hb.ru-msk.vkcloud-storage.ru": "clean"}
# Площадки, которые не пускают зарубежные адреса (МЭТС отвечает 403): у пользователя с VPN их фото не
# откроются, поэтому мини-апп показывает их через свой сервер (GET /img, miniapp/backend/app/imgproxy.py).
PROXY_PHOTO_HOSTS = {"m-ets.ru"}
# Чьими фото заменяем фото агрегатора у лотов от агрегатора. Фото агрегатора при этом остаются запасным
# набором: не открылось фото площадки (площадка закрыла доступ, как МЭТС 16.10.2026, или у пользователя
# VPN) - мини-апп показывает фото агрегатора (lots._photo_sets, app.js).
REPLACE_PHOTO_HOSTS = {"bankrot.torggroup.org", "au-pro.ru", "torgi.cdtrf.ru", "m-ets.ru",
                       "docimg",  # фото, сохранённые на нашем сервере (docphotos: ЦДТ, НИС, Центр реализации)
                       # Lot-online (РАД): фото из карточки каталога, их кладёт etp_collect.collect - не проход фото
                       "catalog.lot-online.ru"}


# Фото из документов торгов ЦДТ, сохранённые на нашем сервере (miniapp/backend/app/docphotos.py)
DOC_PHOTO_PREFIX = "/docimg/"


def photo_host(url):
    """Площадка фото по адресу (webapi.torgi.cdtrf.ru -> torgi.cdtrf.ru; /docimg/... - ЦДТ)."""
    if (url or "").startswith(DOC_PHOTO_PREFIX):
        return "docimg"
    return etp_status.host(url).replace("webapi.", "")

_CDT_IMAGE_RE = re.compile(r"https://webapi\.torgi\.cdtrf\.ru/LotImage/public\?LotImageSize=Large&(?:amp;)?"
                           r"ImageId=([0-9a-f-]{36})&(?:amp;)?LotId=(\d+)&(?:amp;)?TradeId=(\d+)&(?:amp;)?_v=([0-9a-f-]{36})")


# Площадки, где фото лота сервер скачивает и хранит у себя (miniapp/backend/app/docphotos.py), с 22.10.2026:
# НИС - фото в странице торгов, но оригиналы с телефона 4000x3000 по несколько МБ (уменьшаем); Центр
# реализации - фото PDF-документом в «Документах» лота. Обходит их etp_collect.photo_pass.
DOC_PHOTO_HOSTS = {"nistp.ru", "bankrupt.centerr.ru", "etp-profit.ru"}
# ТоргГрупп и АукционПРО фото страницы дают сами (REPLACE_PHOTO_HOSTS), а у лота без них - документы (с 09.11.2026)
_NIS_IMAGE_RE = re.compile(r"<a[^>]*href='(https://nistp\.ru/files/images/[^']+)'[^>]*data-lightbox='images_(\d+)'")
_NIS_LOT_RE = re.compile(r"trade_nid=(\d+)(?:#lot(\d+))?")


def nis_image_urls(url, html):
    """НИС: адреса фото лота со страницы торгов -> [url]; None - на странице несколько лотов и чей - не понять.
    Блок фото - data-lightbox='images_<номер лота>'; номер лота = номер торгов + N из якоря #lotN (491415#lot1 ->
    images_491416)."""
    blocks = {}
    for img, lot in _NIS_IMAGE_RE.findall(html or ""):
        blocks.setdefault(lot, []).append(img)
    if len(blocks) <= 1:
        return next(iter(blocks.values()), [])
    m = _NIS_LOT_RE.search(url or "")
    if m:
        lot = str(int(m.group(1)) + int(m.group(2) or 1))
        if lot in blocks:
            return blocks[lot]
    return None


_CENTERR_ROW_RE = re.compile(r'<tr class="gridRow attachment-grid-row">(.*?)</tr>', re.S)
_CENTERR_FILE_RE = re.compile(r"href='(/public/attachments/file/\d+/[^']+)'[^>]*>([^<]+)</a>")


def centerr_attachments(html):
    """Центр реализации: документы лота -> [(адрес файла, название, комментарий + тип)]."""
    out = []
    for row in _CENTERR_ROW_RE.findall(html or ""):
        m = _CENTERR_FILE_RE.search(row)
        if not m:
            continue
        cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        out.append(("https://bankrupt.centerr.ru" + html_lib.unescape(m.group(1)), html_lib.unescape(m.group(2)).strip(),
                    " ".join(cells[-2:])))
    return out


_PROFIT_FILE_RE = re.compile(r'<a class="[^"]*file-link[^"]*" href="([^"]+)"[^>]*>(.*?)</a>', re.S)


# ТоргГрупп и АукционПРО (один движок, с 09.11.2026): у лота без фото на странице фото часто лежат PDF в документах
# лота («Фотографии автомобиля.pdf», «Фото ТС 23.04.2026.pdf» - у 4 из 12 проверенных лотов без фото). Таблица
# документов приходит отдельным запросом (DocumentsTable, его делает скрипт страницы), файл - /Document/Details/<guid>.
TORGGROUP_HOSTS = ("bankrot.torggroup.org", "au-pro.ru")
_TG_LOT_RE = re.compile(r"/TradeLot/View/(\d+)")
_TG_DOC_RE = re.compile(r"<a href='(/Document/Details/[0-9a-f-]{36})'[^>]*>([^<]+)</a>")


def torggroup_docs_url(url):
    """Адрес таблицы документов лота ТоргГрупп / АукционПРО или None."""
    m = _TG_LOT_RE.search(url or "")
    host = etp_status.host(url)
    if not m or host not in TORGGROUP_HOSTS:
        return None
    n = m.group(1)
    return (f"https://{host}/TradeLot/DocumentsTable/{n}?pageSize=50&currentPage=1&sortBy=Id&asc=True"
            f"&tradeLotId={n}&signAction=True&showAction=False")


def torggroup_attachments(url, table_html):
    """Документы лота [(адрес, название, подпись)] для docphotos.attachment_photos (сканы ПТС/СТС и договоры он
    отсеет сам)."""
    host = etp_status.host(url)
    return [(f"https://{host}{path}", html_lib.unescape(name).strip(), "")
            for path, name in _TG_DOC_RE.findall(table_html or "")]


def profit_attachments(url, html):
    """Документы лота Профита [(адрес, название, подпись)] для docphotos.attachment_photos: jpg с телефона и PDF
    «Фото ...», сканы (ЭПТС, договор) отсеет attachment_photos. Только страница лота: у страницы торгов документы
    общие для всех её лотов (03.11.2026)."""
    if not Profit.lot_re.search(url or ""):
        return []
    return [(html_lib.unescape(u).replace("ru//storage", "ru/storage"), text_of(name), "")
            for u, name in _PROFIT_FILE_RE.findall(html or "")]


def page_photos(url, html):
    """Фото со страницы лота на площадке -> [{full, thumb}] (пустой список - фото на странице нет);
    None - площадку не разбираем (или на странице несколько лотов и чьи фото - не понять)."""
    host = etp_status.host(url)
    html = html or ""
    if host in ("bankrot.torggroup.org", "au-pro.ru"):
        base = f"https://{host}"
        return [{"full": base + p, "thumb": base + p}
                for p in dict.fromkeys(re.findall(r'<img src="(/Picture/Show/\d+)"', html))]
    if host == "m-ets.ru":
        base = "https://m-ets.ru/"
        return [{"full": base + full, "thumb": base + thumb} for full, thumb in dict.fromkeys(
            re.findall(r'href="(download/[^"]+)"[^>]*data-lightbox="lotpics\d+"[^>]*data-thumb="([^"]+)"',
                       etp_status.mets_lot_html(url, html)))]
    if host == "torgi.cdtrf.ru":
        # страница торгов: фото - ссылки на webapi с номером лота; в торгах несколько лотов - не берём
        found = {}
        for image, lot, trade, version in _CDT_IMAGE_RE.findall(html_lib.unescape(html)):
            found.setdefault(lot, {}).setdefault(image, (trade, version))
        if len(found) > 1:
            return None
        out = []
        for lot, images in found.items():
            for image, (trade, version) in images.items():
                q = f"ImageId={image}&LotId={lot}&TradeId={trade}&_v={version}"
                out.append({"full": f"https://webapi.torgi.cdtrf.ru/LotImage/public?LotImageSize=Large&{q}",
                            "thumb": f"https://webapi.torgi.cdtrf.ru/LotImage/public?LotImageSize=Medium&{q}"})
        return out
    return None


def photo_kind(url):
    """Чьё фото по адресу: original (без водяных знаков) / platform (знак площадки) / aggregator / other."""
    host = etp_status.host(url)
    if (url or "").startswith(DOC_PHOTO_PREFIX):
        return "original"  # фото из документов торгов - без водяных знаков
    if not host and (url or "").startswith("/img?"):
        # фото площадки через наш сервер (МЭТС, ТоргГрупп) - по адресу на площадке
        inner = parse_qs(urlsplit(url).query).get("u", [""])[0]
        return photo_kind(inner) if inner.startswith("http") else "platform"
    if host == etp_status.AGGREGATOR_HOST:
        return "aggregator"
    kind = PHOTO_KIND.get(host) or PHOTO_KIND.get(host.replace("webapi.", ""))
    return {"clean": "original", "platform": "platform"}.get(kind, "other")


def collector_for(url):
    host = etp_status.host(url)
    return next((c for c in COLLECTORS if host in getattr(c, "hosts", {c.host})), None)


def lot_id_from_url(url):
    """Номер лота с площадки по адресу его страницы - тот же, что даёт read_lot. Нужен листам без
    колонки lot_id (lots_current_month): там номер лота агрегатора берут из ссылки /lot/<номер>, а у
    лотов с площадок ссылка ведёт на площадку (16.10.2026 так 148 лотов не дошли до мини-аппа)."""
    c = collector_for(url)
    return c.lot_id_from_url(url) if c else None


AGGREGATOR_LOT_RE = re.compile(r"/lot/(\d+)")


def listing_id_from_url(url):
    """Номер лота по ссылке строки листа: лот с площадки - по адресу на площадке (lot_id_from_url), лот
    агрегатора - /lot/<номер>, и только на адресе агрегатора. Раньше /lot/<номер> искали в любой ссылке, и
    лоты Альфалота (ecosystem.alfalot.ru/showcase/lot/99930) 05.11.2026 ушли в мини-апп под номерами
    «99930» как лоты агрегатора - 79 лотов без фото и описания, проверка статуса читала не ту страницу."""
    etp = lot_id_from_url(url)
    if etp:
        return etp
    if etp_status.host(url) == etp_status.AGGREGATOR_HOST:
        m = AGGREGATOR_LOT_RE.search(url or "")
        return m.group(1) if m else None
    return None


# Поля строки листа lots, которые ПК пишет из лота с площадки (main.pull_etp_lots).
SHEET_FIELDS = ("lot_id", "url", "title", "status", "vin", "plate", "mileage_km", "price_start", "price_current",
                "currency", "region", "trade_kind", "platform", "applications_start", "applications_end",
                "bidding_start", "organizer_name", "organizer_phone", "organizer_email", "manager_name",
                "manager_sro", "debtor_name", "description", "photo_url", "bidding_periods", "etp_url", "etp_status")


def cache_entry(lot, fetched_at):
    """Лот с площадки -> запись кэша карточек мини-аппа (export_to_miniapp.DETAILS_CACHE_FILE):
    то, что для лотов агрегатора скачивается с его карточки."""
    return {
        "photos": lot.get("photos") or [],
        "periods": lot.get("periods") or [],
        "trade_form": lot.get("trade_kind"),
        "is_public_offer": bidding_schedule.is_public_offer(lot.get("trade_kind")),
        "status": lot.get("status"),
        "platform": lot.get("platform"),
        "description": lot.get("description"),
        "applications_end": lot.get("applications_end"),
        "etp_url": lot.get("etp_url"),
        "fetched_at": fetched_at,
        "source": "etp",
    }


# --- повторы: тот же лот у агрегатора или уже в листе ---

def _norm_title(title):
    return re.sub(r"[^0-9a-zа-я]", "", (title or "").lower().replace("ё", "е"))[:80]


class Dedup:
    """Узнаёт лот, который уже есть в листе: тот же адрес лота на ЭТП, иначе тот же VIN у
    открытого лота (одна машина одновременно только в одних торгах), иначе то же название
    и начальная цена у открытого лота - если VIN нет хотя бы у одного из двух лотов: разные
    VIN - разные машины, даже с одинаковым названием и ценой. rows - строки листа lots (dict), extra_urls -
    {lot_id: адрес на ЭТП} из кэша карточек (у старых строк листа etp_url пуст)."""

    def __init__(self, rows, now=None, extra_urls=None):
        self.now = now or datetime.datetime.now()
        self.keys, self.vins, self.titles = {}, {}, {}
        for r in rows:
            self.add(r, (extra_urls or {}).get(str(r.get("lot_id"))))

    def _open(self, row):
        if bidding_schedule.is_closed_status(row.get("status")):
            return False
        end = row.get("applications_end")
        try:
            return datetime.datetime.strptime(str(end)[:19], DATE_FORMAT) > self.now
        except ValueError:
            return True  # дедлайн неизвестен - считаем открытым

    def add(self, row, extra_url=None):
        lot_id = str(row.get("lot_id") or "")
        for url in (row.get("etp_url"), row.get("url"), extra_url):
            key = listing_key(url)
            if key:
                self.keys.setdefault(key, lot_id)
        if self._open(row):
            vin = (row.get("vin") or "").strip().upper()
            if len(vin) == 17:
                self.vins.setdefault(vin, lot_id)
            title = _norm_title(row.get("title"))
            if title and row.get("price_start"):
                key = (title, str(money(str(row.get("price_start")))))
                self.titles.setdefault(key, []).append((lot_id, vin if len(vin) == 17 else None))

    def find(self, lot):
        """-> (lot_id, почему) уже известного лота или (None, None)."""
        for url in (lot.get("etp_url"), lot.get("url")):
            key = listing_key(url)
            if key and key in self.keys:
                return self.keys[key], "тот же лот на ЭТП"
        vin = (lot.get("vin") or "").strip().upper()
        if len(vin) == 17 and vin in self.vins:
            return self.vins[vin], "тот же VIN у открытого лота"
        title = _norm_title(lot.get("title"))
        if title and lot.get("price_start"):
            for found, other_vin in self.titles.get((title, str(money(str(lot.get("price_start"))))), []):
                if len(vin) != 17 or not other_vin:  # у обоих VIN есть и разные - разные машины
                    return found, "то же название и цена"
        return None, None


def dumps(lot):
    return json.dumps(lot, ensure_ascii=False, separators=(",", ":"))
