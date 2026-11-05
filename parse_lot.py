# -*- coding: utf-8 -*-
"""
Парсер карточки лота с сайта-агрегатора торгов (новый дизайн, Next.js).

В отличие от старой версии, здесь НЕ парсится HTML-разметка через
BeautifulSoup - вместо этого из страницы вытаскивается встроенный JSON-объект
"lot" (см. nextjs_json.py), который содержит все нужные данные в готовом,
чистом виде: цену, даты, организатора, управляющего, должника и т.д.
Это надёжнее, чем разбирать вёрстку - вёрстка снова может измениться, а
структура данных вряд ли, раз именно из неё рендерится страница.

Использование:
    from parse_lot import parse_lot_html
    data = parse_lot_html(html_text, url="https://.../lot/7168718")

lot_details(html) - из той же страницы то, что нужно мини-аппу и чего нет в листе lots (все фото,
график, форма торгов, описание): раньше жило в export_to_miniapp.fetch_details, с 05.11.2026 - здесь,
чтобы сервер мини-аппа, собирая лоты агрегатора сам (app/agg_collect.py), брал подробности из той же
страницы, что и строку лота, а не скачивал карточку второй раз.
"""
import datetime
import re

import bidding_schedule
import etp_status
import lot_metrics
from nextjs_json import extract_combined_payload, find_json_value, resolve_text_ref

VIN_RE = re.compile(r"\b([A-HJ-NPR-Z0-9]{17})\b")
MILEAGE_RE = re.compile(r"пробег[а-я]*[:\s]*([\d\s]{3,10})\s*км", re.IGNORECASE)
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}
GENERIC_TITLE = "Торги России"  # заголовок страницы, когда лота на сайте нет


class LotNotFound(Exception):
    """Страница лота есть, но лота на ней нет (призрак или удалённый лот)."""


def _extract_vin_from_text(text):
    # и VIN, набранный русскими буквами-двойниками (lot_metrics.find_vin)
    return lot_metrics.find_vin(text)


def _extract_mileage_from_text(text):
    if not text:
        return None
    m = MILEAGE_RE.search(text)
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(1))
    return int(digits) if digits else None


def _get(d, *path, default=None):
    """Достаёт значение по цепочке ключей из вложенных словарей, не падая на None/отсутствии ключа."""
    cur = d
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return cur if cur is not None else default


def parse_lot_html(html, url=None):
    payload = extract_combined_payload(html)
    lot, _ = find_json_value(payload, "lot", kind="object")

    if lot is None:
        # Не нашли встроенный JSON - вероятно, снова поменялась вёрстка/формат.
        # Возвращаем максимум того, что можно, чтобы пайплайн не падал целиком.
        return {"url": url, "lot_id": None, "title": None, "parse_error": "lot JSON not found"}

    # Длинные тексты бывают ссылкой "$80" на отдельный чанк - разворачиваем
    # (см. nextjs_json.resolve_text_ref).
    title = resolve_text_ref(payload, lot.get("title"))
    # тех. характеристики; у лотов ЦДТ - HTML-разметкой площадки (lot_metrics.description_text)
    description = lot_metrics.description_text(resolve_text_ref(payload, lot.get("information")))
    status = _get(lot, "status", "title")
    region = _get(lot, "region", "title")
    trade_kind = lot.get("trade_form")
    trade_section = _get(lot, "trades_section", "title")
    platform = _get(lot, "marketplace", "title")

    stages = lot.get("stages") or {}
    applications_start = stages.get("begin_bid_time")
    applications_end = stages.get("end_bid_time")
    bidding_periods = bidding_schedule.pack_periods(lot.get("bidding_periods"))
    bidding_start = stages.get("begin_offer_time") or lot.get("begin_offer_time")

    organizer = lot.get("organizer") or {}
    manager = lot.get("arbitration_administrator") or {}
    debtor = lot.get("debtor") or {}

    # VIN: сначала пробуем явный массив vins (когда сайт его сам вычленил),
    # иначе - регуляркой из заголовка/описания.
    vins = lot.get("vins") or []
    vin = vins[0] if vins else (_extract_vin_from_text(title) or _extract_vin_from_text(description))

    # и номер латиницей или склеенный со следующим словом (lot_metrics.find_plate)
    plate = lot_metrics.find_plate(title) or lot_metrics.find_plate(description)
    mileage = _extract_mileage_from_text(description) or _extract_mileage_from_text(title)

    pictures = lot.get("pictures") or []
    photo_url = pictures[0].get("link") if pictures else None

    return {
        "url": url,
        "lot_id": str(lot.get("id")) if lot.get("id") is not None else None,
        "title": title,
        "status": status,
        "vin": vin,
        "vins_all": vins,
        "plate": plate,
        "mileage_km": mileage,
        "photo_url": photo_url,
        "region": region,
        "price_start": lot.get("start_price"),
        "price_current": lot.get("current_price"),
        "currency": "RUB",
        "trade_kind": trade_kind,
        "trade_section": trade_section,
        "platform": platform,
        "etp_url": etp_status.etp_link(lot),  # лот на самой ЭТП (нет у торгов «вне ЭТП»)
        "efrsb_url": etp_status.efrsb_link(lot),  # объявление на ЕФРСБ - туда кнопка, если ЭТП нет
        "applications_start": applications_start,
        # Для публичного предложения applications_end - окончание торгов
        # целиком: позднейшее из stages.end_bid_time и конца графика (они не
        # всегда совпадают, см. bidding_schedule.final_deadline). Цена по
        # периодам снижается - весь график сохраняем, текущий период
        # считается по времени. У аукционов графика нет - пустая строка.
        "applications_end": bidding_schedule.final_deadline(applications_end, bidding_periods),
        "bidding_periods": bidding_periods,
        "bidding_start": bidding_start,
        "organizer_name": organizer.get("name") or lot.get("conact_name"),
        "organizer_phone": organizer.get("phone") or lot.get("conact_phone"),
        "organizer_email": organizer.get("email") or lot.get("conact_email"),
        "manager_name": manager.get("name"),
        "manager_sro": manager.get("sro"),
        "manager_inn": manager.get("inn"),
        "debtor_name": debtor.get("name"),
        "debtor_inn": debtor.get("inn"),
        "description": description,
        "raw_lot": lot,  # весь исходный объект - на случай, если понадобится что-то ещё
    }


def _title(obj, key):
    value = obj.get(key)
    return value.get("title") if isinstance(value, dict) else value


def lot_details(html):
    """Карточка лота -> то, что нужно мини-аппу и чего нет в таблице (запись кэша карточек
    export_to_miniapp.DETAILS_CACHE_FILE). Лота на странице нет - LotNotFound (страница с общим
    заголовком, как у несуществующего лота) или ValueError (нет JSON лота - сбой или вёрстка)."""
    payload = extract_combined_payload(html)
    lot, _ = find_json_value(payload, "lot", kind="object")
    if lot is None:
        title = re.search(r"<title>(.*?)</title>", html, re.S)
        if title and title.group(1).strip() == GENERIC_TITLE:
            raise LotNotFound("лота нет на сайте")
        raise ValueError("на странице не найден JSON лота")
    photos = []
    for pic in lot.get("pictures") or []:
        link = pic.get("link")
        if not link:
            continue
        ext = (pic.get("ext") or link.rsplit(".", 1)[-1]).lower()
        if ext in IMAGE_EXTS:
            photos.append({"full": link, "thumb": pic.get("thumb_link") or link})
    periods = [
        {"begin": p.get("begin"), "end": p.get("end"), "bid_end": p.get("bid_end"), "price": p.get("price")}
        for p in lot.get("bidding_periods") or []
    ]
    stages = lot.get("stages") or {}
    trade_form = lot.get("trade_form") or ""
    return {
        "photos": photos,
        "periods": periods,
        "trade_form": trade_form,
        # trade_form_id 5 на сайте - "публичное предложение"; проверяем и по
        # тексту, и по наличию графика - на случай смены id.
        "is_public_offer": bool(periods) or "публичн" in trade_form.lower() or lot.get("trade_form_id") == 5,
        "status": _title(lot, "status"),
        "platform": _title(lot, "marketplace"),
        # Длинное описание бывает ссылкой "$81" на отдельный чанк (nextjs_json.resolve_text_ref), у лотов
        # ЦДТ - HTML-разметкой площадки (lot_metrics.description_text).
        "description": lot_metrics.description_text(resolve_text_ref(payload, lot.get("information"))),
        "applications_end": stages.get("end_bid_time"),
        "etp_url": etp_status.etp_link(lot),  # кнопка «Открыть лот на сайте торгов»
        "efrsb_url": etp_status.efrsb_link(lot),  # объявление на ЕФРСБ: кнопка лота «вне ЭТП» ведёт сюда
        "fetched_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }


if __name__ == "__main__":
    import sys
    import json as json_module
    path = sys.argv[1] if len(sys.argv) > 1 else "/mnt/user-data/uploads/1.html"
    with open(path, encoding="utf-8", errors="ignore") as f:
        html = f.read()
    data = parse_lot_html(html, url="https://xn----etbpba5admdlad.xn--p1ai/lot/7168718")
    data.pop("raw_lot", None)  # для читаемого вывода в консоль
    print(json_module.dumps(data, ensure_ascii=False, indent=2))
