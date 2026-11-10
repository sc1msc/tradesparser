# -*- coding: utf-8 -*-
r"""
Сборка ленты мини-аппа из листингов: общие правила ПК и сервера (с 10.11.2026, шаг 5 переезда сбора
данных в базу сервера, TODO.md «Сбор данных - прямо в базу сервера»).

Зачем. До шага 5 ленту собирает ПК: build_lots_processed.py -> build_lots_current_month.py ->
export_to_miniapp.py (лист lots -> срез -> лот для мини-аппа). Сервер собирает ту же ленту из своей базы
(miniapp/backend/app/feed_shadow.py: source_lots + cars + статусы), сначала в тени - рядом с лентой ПК, со
сверкой по каждому лоту. Чтобы две ленты расходились только там, где расходятся данные, а не правила,
правила лежат здесь, в одном месте, без gspread, config и секретов (модуль копируется в образ сервера):

  slice_row      - строка листинга (строка листа lots / source_lots.data) -> строка среза: то, что делает
                   build_lots_processed.py (год, VIN и госномер из текста, тип лота, цена и срок текущего
                   этапа публичного предложения, марка/модель/год из названия);
  skip_reason    - почему строка не идёт в ленту: то, что делает build_lots_current_month.py (торги закрыты,
                   право требования или доля, срок прошёл или дальше WINDOW_DAYS);
  autoru_valid, report_mileage - данные машины из справочника по VIN (vin_cache.py / таблица cars): годна
                   ли ещё оценка; пробег из отчёта, пересчитанный на дату;
  build_lot      - строка среза + подробности карточки -> лот для мини-аппа (POST /api/import). Перенесён
                   из export_to_miniapp.py без изменений: выгрузка ПК вызывает его отсюда.

Скрипты ПК build_lots_processed.py и build_lots_current_month.py работают с листами по-своему (списки по
буквам колонок) и сюда не переведены: они уйдут в шаге 7. Правило, поменянное в них, надо поменять и
здесь - расхождение покажет ежедневная сверка (python -m app.feed_shadow на сервере).

Константы окна и сроков годности - здесь, config.py и build_lots_current_month.py берут их отсюда.
"""
import datetime
import json
import re

import bidding_schedule
import etp_lots
import etp_status
import lot_metrics
import title_parse
import tronk_mileage

DATE_FORMAT = bidding_schedule.DATE_FORMAT

# Окно ленты: лоты, у которых до конца приёма заявок (у публичного предложения - текущего этапа) не больше
# стольких дней. 03.11.2026: было 30 (владелец: при 30 днях мимо ленты шло около 14% машин, которые видит
# tbankrot, - лоты с дальним сроком приёма заявок).
WINDOW_DAYS = 60
# Средний годовой пробег: пересчёт показания из отчёта на сегодня и пробег по году выпуска.
ANNUAL_MILEAGE_KM = 16600
# Сколько дней рыночная оценка из справочника по VIN годится для той же машины. Старше - машина
# оценивается заново: рынок за несколько месяцев заметно меняется.
AUTORU_ESTIMATE_TTL_DAYS = 60
# Машину не опознали вовсе (no_price без марки) - спросить снова через столько дней: 11-12.10.2026 форма
# два дня отдавала пустой ответ на все машины, и около 40 лотов остались бы без оценки до декабря.
AUTORU_UNKNOWN_TTL_DAYS = 14
# Оценка, которую можно переиспользовать (ошибки и no_mileage - нет); то же, что vin_cache.AUTORU_FINAL.
AUTORU_FINAL = {"ok", "ambiguous", "no_price"}

# Колонки среза, которые собираются из листинга (как build_lots_current_month.STANDARD_COLUMNS).
SLICE_COLUMNS = [
    "brand", "name", "year", "vin", "plate", "url", "title", "mileage_km",
    "price_start", "price_current", "region", "applications_end",
    "bidding_start", "organizer_phone", "organizer_email", "photo_url",
    "status", "bidding_periods", "lot_kind", "mileage_probeg_status", "mileage_probeg_date",
]
# Берутся из листинга как есть (остальные колонки среза вычисляются).
_COPIED = ("url", "title", "mileage_km", "price_start", "price_current", "region", "applications_end",
           "bidding_start", "organizer_phone", "organizer_email", "photo_url", "status", "bidding_periods",
           "mileage_probeg_status", "mileage_probeg_date")
_YEAR_RE = re.compile(r"\d{4}")
_TITLE_HEADER = ["brand", "name", "year", "title"]


def _text(value):
    return "" if value is None else str(value)


def slice_row(data, now):
    """Строка листинга (имена колонок листа lots) -> строка среза (SLICE_COLUMNS), как её собирает
    build_lots_processed.py: год - из даты выпуска (колонка date), пустые VIN и госномер - из названия и
    описания, тип лота (lot_metrics.lot_kind), у публичного предложения цена и срок - текущего этапа графика
    на момент now, пустые марка/модель/год - из названия (title_parse). now - по Москве, без пояса."""
    row = {k: data.get(k) for k in _COPIED}
    year = _YEAR_RE.search(_text(data.get("date")))
    lot_text = _text(data.get("title")) + " " + _text(data.get("description"))
    row["vin"] = _text(data.get("vin")).strip() and data.get("vin") or lot_metrics.find_vin(lot_text) or ""
    row["plate"] = _text(data.get("plate")).strip() and data.get("plate") or lot_metrics.find_plate(lot_text) or ""
    row["lot_kind"] = lot_metrics.lot_kind(lot_text)
    if row["bidding_periods"]:
        row["price_current"], row["applications_end"] = bidding_schedule.effective_price_and_deadline(
            row["price_current"], row["applications_end"], row["bidding_periods"], now)
    named = [[_text(data.get("brand")), _text(data.get("name")), year.group(0) if year else "",
              _text(data.get("title"))]]
    title_parse.fill_rows(_TITLE_HEADER, named)
    row["brand"], row["name"], row["year"] = named[0][:3]
    return row


def deadline_of(row):
    """Срок приёма заявок строки среза -> datetime или None (дата не распозналась)."""
    try:
        return datetime.datetime.strptime(_text(row.get("applications_end")), DATE_FORMAT)
    except ValueError:
        return None


def skip_reason(row, now):
    """Почему строка среза не идёт в ленту (как build_lots_current_month.py; None - идёт): closed - торги
    завершены, отменены или приостановлены; kind - право требования или доля; no_date - срок приёма заявок
    не распознан; expired - срок прошёл; far - до срока больше WINDOW_DAYS."""
    if bidding_schedule.is_closed_status(row.get("status")):
        return "closed"
    if row.get("lot_kind") in lot_metrics.EXCLUDED_KINDS:
        return "kind"
    end = deadline_of(row)
    if end is None:
        return "no_date"
    if end < now:
        return "expired"
    if end > now + datetime.timedelta(days=WINDOW_DAYS):
        return "far"
    return None


def _parse_dt(value):
    try:
        return datetime.datetime.fromisoformat(str(value).strip()[:19])
    except ValueError:
        return None


def autoru_valid(rec, now, ttl_days=AUTORU_ESTIMATE_TTL_DAYS, unknown_ttl_days=AUTORU_UNKNOWN_TTL_DAYS):
    """Строка справочника по VIN: оценка есть и ещё годится (моложе ttl_days; если машину не опознали совсем
    - моложе unknown_ttl_days). То же правило, что VinCache.autoru на ПК."""
    status = _text((rec or {}).get("autoru_status")).strip()
    if status not in AUTORU_FINAL:
        return False
    if status == "no_price" and not _text(rec.get("autoru_mark")).strip():
        ttl_days = min(ttl_days, unknown_ttl_days)
    checked = _parse_dt(rec.get("autoru_checked_at"))
    return checked is not None and now - checked <= datetime.timedelta(days=ttl_days)


def estimate_key(row):
    """По чему оценивать машину лота (строка среза или листа, имена колонок): VIN (17 знаков, заглавными), без
    него - госномер из колонки plate, иначе из названия (lot_metrics.find_plate: кириллицей, без пробелов),
    или None. Тот же выбор, что у шага оценки на ПК (evaluate_autoru_browser._lot_plate): форма оценки
    принимает и VIN, и госномер."""
    vin = _text(row.get("vin")).strip().upper()
    if len(vin) == 17:
        return vin
    return lot_metrics.find_plate(_text(row.get("plate"))) or lot_metrics.find_plate(_text(row.get("title")))


def report_mileage(rec, on_date):
    """Строка справочника по VIN -> показание пробега из отчёта, пересчитанное на дату on_date
    (+ANNUAL_MILEAGE_KM в год с даты показания, как fill_missing_mileage.py на ПК), или None: пробег не
    запрашивали, данных нет или показание неправдоподобно."""
    if _text((rec or {}).get("mileage_probeg_status")).strip() != "ok":
        return None
    km = lot_metrics.plausible_mileage(rec.get("mileage_probeg_km"))
    if km is None:
        return None
    return tronk_mileage.extrapolate_mileage(km, tronk_mileage.parse_date(rec.get("mileage_probeg_date")),
                                             ANNUAL_MILEAGE_KM, on_date)



# ---------- лот для мини-аппа (перенесено из export_to_miniapp.py 10.11.2026 без изменений) ----------

def _to_int(value):
    """Числа в листе - текст, десятичный разделитель - запятая ('23,5'),
    разделителя тысяч нет. Пустое/мусор -> None."""
    s = str(value or "").strip().replace(" ", "").replace(" ", "").replace(",", ".")
    if not s:
        return None
    try:
        return int(round(float(s)))
    except ValueError:
        return None


def lot_id_of(row):
    """Номер лота строки листа: колонка lot_id; в lots_current_month её нет - из ссылки: у лотов
    агрегатора /lot/<номер>, у лотов с площадок - по адресу страницы на площадке (etp_lots)."""
    lot_id = str(row.get("lot_id") or "").strip()
    if lot_id.isdigit():
        return lot_id
    return etp_lots.listing_id_from_url(row.get("url"))


def _sheet_periods(text):
    """bidding_periods из листа ('[[bid_end, price], ...]') -> список пар."""
    try:
        pairs = json.loads(text) if text else []
    except ValueError:
        return []
    return [p for p in pairs if isinstance(p, list) and len(p) == 2]


def _mileage_source(row, mileage, estimated):
    """lot / report / estimate / None. TRONK спрашивают только у лотов без пробега в описании
    (fill_missing_mileage.py), поэтому статус ok - пробег из отчёта."""
    if mileage is None:
        return "estimate" if estimated is not None else None
    return "report" if (row.get("mileage_probeg_status") or "").strip() == "ok" else "lot"


def _letters(value):
    return re.sub(r"[^A-ZА-ЯЁ]", "", (value or "").upper())


# Марки одной группы: в ГИБДД машину записывают под маркой концерна (TANK 500 - «GREAT WALL», BELGEE X50 -
# «GEELY», 29.10.2026). Ключи и значения - как после _letters.
BRAND_GROUPS = {
    "TANK": "GREATWALL", "HAVAL": "GREATWALL", "WEY": "GREATWALL",
    "BELGEE": "GEELY", "LANDROVER": "ROVER", "LADA": "VAZ",
}


def _same_brand(marka, brand, accident_model=None, model=None):
    """ДТП из ответа TRONK - той же машины, что в лоте? Модель у TRONK бывает обобщённой («Прочие
    модели Mazda»), поэтому сверяем марку, и мягко: расхождение - только когда обе латиницей и ни одна
    не начинается с другой («ВАЗ» против «LADA» не сравниваем). Та же машина и когда марки одной группы
    (BRAND_GROUPS) и когда модель лота есть в марке или модели ДТП: в ГИБДД пишут модель в поле марки
    («ASTRA» у Opel Astra) или марку сборщика («HINDUSTAN» Lancer, «FAW» A6, «GEELY» Belgee X50)."""
    a, b = _letters(marka), _letters(brand)
    if not a or not b or not (a.isascii() and b.isascii()):
        return True
    if a.startswith(b[:4]) or b.startswith(a[:4]):
        return True
    if BRAND_GROUPS.get(a, a) == BRAND_GROUPS.get(b, b):
        return True
    # модель лота («ASTRA», «X50», «A6», код «SANTA_FE») в марке или модели ДТП; не из одних цифр.
    # Короткие («X5», «A6») - только словом целиком, длинные («SANTAFE») - и слитно с соседним словом
    text = f"{marka} {accident_model or ''}".upper()
    m = re.sub(r"[^A-ZА-ЯЁ0-9]", "", (model or "").upper())
    if len(m) < 2 or m.isdigit():
        return False
    return m in re.findall(r"[A-ZА-ЯЁ0-9]+", text) or (len(m) >= 4 and m in re.sub(r"[^A-ZА-ЯЁ0-9]", "", text))


def dtp_payload(rec, brand, model=None):
    """Строка справочника -> {count, as_of, accidents: [{date, type, region, scheme}]} или None (нет данных).
    ДТП чужой марки (опечатка в VIN у организатора) отбрасываем; если отброшены все - «нет данных»,
    а не «ДТП не найдены»."""
    if not rec:
        return None
    try:
        accidents = json.loads(rec.get("dtp_accidents") or "[]")
    except ValueError:
        return None
    kept = [a for a in accidents if _same_brand(a.get("marka"), brand, a.get("model"), model)]
    if accidents and not kept:
        return None
    return {
        "count": len(kept),
        "as_of": (rec.get("dtp_as_of") or "")[:10] or None,
        "accidents": [{k: a.get(k) for k in ("date", "type", "region", "scheme")} for a in kept],
    }


def build_lot(row, details, damage=None, dtp=None):
    lot_id = lot_id_of(row)
    # Пробег больше lot_metrics.MAX_PLAUSIBLE_MILEAGE_KM - ошибка источника:
    # показываем оценку по году (как и оценивает такой лот Авто.ру).
    mileage = lot_metrics.plausible_mileage(row.get("mileage_km"))
    estimated = lot_metrics.plausible_mileage(row.get("estimated_mileage"))
    d = details or {}
    periods = _sheet_periods(row.get("bidding_periods")) or [
        [p.get("bid_end") or p.get("end"), p.get("price")] for p in d.get("periods") or []
        if p.get("bid_end") or p.get("end")
    ]
    trade_form = d.get("trade_form")
    is_public_offer = bool(periods) or bool(d.get("is_public_offer")) or bidding_schedule.is_public_offer(trade_form)
    if periods:
        # окончательный дедлайн: end_bid_time с карточки (не меняется) против
        # конца графика; без кэша - applications_end листа (текущий период)
        applications_end = bidding_schedule.final_deadline(
            d.get("applications_end") or row.get("applications_end"), json.dumps(periods))
    else:
        applications_end = row.get("applications_end") or d.get("applications_end")
    lot = {
        "lot_id": lot_id,
        "url": row.get("url"),
        "title": row.get("title"),
        # autoru_mark/autoru_model - чистые названия ("KIA", "SOLARIS"); brand/name
        # (Autodoc или разбор title) бывают вида "Audi A6 Av. 2,0 TDI" или кусок
        # фразы - только как запасной вариант. Дочистка - в бэкенде (lots.py).
        "brand": row.get("autoru_mark") or row.get("brand"),
        "model": row.get("autoru_model") or row.get("name"),
        # откуда марка/модель и что было разобрано из названия: бэкенд по лотам
        # с Авто.ру собирает словарь моделей и привязывает к нему модели лотов
        # без оценки ("Фокус", "219010 Granta" -> Focus, Granta), см. lots.py
        "model_source": "autoru" if row.get("autoru_mark") else "title",
        "title_brand": row.get("brand") or None,
        "title_model": row.get("name") or None,
        "year": _to_int(row.get("year")) or _to_int(row.get("autoru_year")),
        "vin": row.get("vin") or None,
        "plate": row.get("plate") or None,
        # Настоящий пробег (лот / TRONK) важнее оценки по году выпуска;
        # оценку показываем со значком "~".
        "mileage_km": mileage if mileage is not None else estimated,
        "mileage_estimated": mileage is None and estimated is not None,
        # откуда пробег: lot - из описания лота, report - показание из отчёта TRONK, пересчитанное на
        # сегодня (+ANNUAL_MILEAGE_KM в год), estimate - расчёт по году выпуска; дата показания отчёта
        "mileage_source": _mileage_source(row, mileage, estimated),
        "mileage_record_date": (row.get("mileage_probeg_date") or "")[:10] or None
        if _mileage_source(row, mileage, estimated) == "report" else None,
        "price_start": _to_int(row.get("price_start")),
        "price_current": _to_int(row.get("price_current")),
        "region": row.get("region") or None,
        "trade_form": trade_form,
        "is_public_offer": is_public_offer,
        "status": row.get("status") or d.get("status"),
        "platform": d.get("platform") or row.get("platform") or None,
        # ссылка на лот на ЭТП (карточки, скачанные до 15.10.2026, - без неё); устаревшие (старый поиск
        # Профита) - в рабочий вид
        "etp_url": etp_status.normalize_etp_url(d.get("etp_url") or row.get("etp_url")) or None,
        "efrsb_url": d.get("efrsb_url"),
        "applications_end": applications_end,
        "bidding_start": row.get("bidding_start") or None,
        "periods": periods,
        # Если карточку скачать не удалось - хотя бы первое фото из таблицы.
        "photos": d.get("photos") or ([{"full": row["photo_url"], "thumb": row["photo_url"]}]
                                      if row.get("photo_url") else []),
        # карточки в кэше, скачанные до 29.10.2026, хранят описание ЦДТ с HTML - снимаем и здесь
        "description": lot_metrics.description_text(d.get("description")),
        "autoru_price_low": _to_int(row.get("autoru_price_low")),
        "autoru_price_high": _to_int(row.get("autoru_price_high")),
        "autoru_owners": _to_int(row.get("autoru_owners_count")),
        # характеристики модификации по данным оценки (autoru_valuation.parse_specs)
        "engine_type": row.get("autoru_engine_type") or None,
        "displacement": _to_int(row.get("autoru_displacement")),
        "power": _to_int(row.get("autoru_power")),
        "drive": row.get("autoru_drive") or None,
        "transmission": row.get("autoru_transmission") or None,
        # кузов - только из оценки (код Авто.ру и подпись), разбор из текста не делаем: типы дублировались бы
        "body_type": row.get("autoru_body_type") or None,
        "body": row.get("autoru_body") or None,
        "estimate_uncertain": lot_metrics.estimate_is_uncertain(
            row.get("autoru_uncertainty_percent"), row.get("autoru_status")),
        # тип лота из листа (по title + описанию из lots); если колонки ещё
        # нет - считаем сами по title и описанию из карточки
        "lot_kind": row.get("lot_kind") or lot_metrics.lot_kind(
            (row.get("title") or "") + " " + (d.get("description") or "")),
        # проверка фото (check_damage_photos.py): total - тотальные повреждения,
        # мини-апп прячет такие лоты галочкой "Скрыть битые"
        "photo_verdict": (damage or {}).get("verdict"),
        "photo_signs": (damage or {}).get("signs") or [],
    }
    # ДТП по VIN (fill_dtp.py -> vin_cache): None - не проверяли или данных нет; count 0 - «ДТП не найдены».
    # Справочник не прочитался (dtp is None) - поля нет вовсе: сервер оставит прежнее значение.
    if dtp is not None:
        lot["dtp"] = dtp_payload(dtp.get((row.get("vin") or "").strip().upper()),
                                 row.get("autoru_mark") or row.get("brand"),
                                 row.get("autoru_model") or row.get("name"))
    return lot
