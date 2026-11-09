# -*- coding: utf-8 -*-
"""
Доливка пробега для лотов, у которых он не указан на странице лота -
через ПЛАТНЫЙ, но дешёвый метод TRONK: probeg (~1.10 руб/запрос) или
probeg2 (~2.10 руб/запрос, история из нескольких источников - точнее),
выбирается в config.MILEAGE_METHOD (см. tronk_mileage.py). В отличие от
evaluate_tronk.py (полная оценка цены - там своя, более дорогая логика и
свои платные лимиты), здесь цель только одна: заполнить mileage_km,
чтобы им могли пользоваться все остальные скрипты (оценка Авто.ру/Авито
и т.д.), которым иначе приходится гадать пробег по формуле
(текущий_год - year) * config.ANNUAL_MILEAGE_KM.

В mileage_km пишется НЕ сырое показание TRONK, а пересчитанное на
сегодня: показание + ANNUAL_MILEAGE_KM * (лет с даты замера). Сырое
значение - в mileage_probeg_km, дата замера - в mileage_probeg_date.
Пробег с карточки лота (JSON) никогда не перезаписывается - такие лоты
сюда просто не попадают.

Запускается СТРОГО отдельно и вручную: python fill_missing_mileage.py
Всегда сначала печатает, сколько лотов будет обработано (= сколько
рублей будет потрачено) и просит подтверждение.

Логика отбора лотов:
  - берём только те, у кого есть vin
  - лот должен быть "актуален" - до applications_end осталось не больше
    build_lots_current_month.WINDOW_DAYS дней (и дедлайн ещё не прошёл).
    Проверяем ПРЯМО по колонке applications_end листа "lots" - именно
    это поле, не читая сам лист lots_current_month, поэтому скрипт
    работает независимо от того, собирали ли его вообще и когда в
    последний раз (никакой зависимости от порядка запуска: можно
    запускать сразу после main.py). Константы окна (сколько дней
    считается "актуальным") и формат даты берём напрямую из
    build_lots_current_month.py - чтобы не дублировать число и не
    разъехаться с ним, если там его когда-нибудь поменяют.
    У публичного предложения applications_end в "lots" - окончательный
    дедлайн (конец последнего периода), поэтому для него берётся конец
    ТЕКУЩЕГО периода из bidding_periods (bidding_schedule.py) - тот же,
    по которому лот попадёт в lots_current_month. Иначе лот с длинным
    графиком попадал бы в срез и оценку Авто.ру, но без пробега.
    Лист "lots" в полтора раза больше lots_current_month за счёт лотов,
    чьи торги ещё нескоро или уже прошли - платить за их пробег нет
    смысла: либо ещё рано (доберёмся, когда лот станет актуален), либо
    уже поздно (лот больше никто не оценивает).
  - пропускаем лоты, у которых торги уже завершены/отменены (status)
  - пропускаем те, у кого mileage_km уже заполнен (неважно, откуда)
  - пропускаем те, у кого mileage_probeg_status уже "ok", "no_data" или
    "suspicious" (уже проверяли - повторный платный запрос ничего не даст)
  - лоты со статусом "error: ..." или пустым статусом пробуем снова
  - обрезаем список до config.MILEAGE_MAX_PER_RUN - защита от случайного
    слива бюджета за один прогон

Не платим дважды за один VIN. Одна и та же машина бывает в нескольких
лотах (торги на ЭТП + "вне ЭТП", повторные торги - по ревью 29.09 73 VIN
встречаются в 151 лоте), а отметка о проверке раньше стояла только в
строке. Теперь:
  - если этот VIN уже проверен в ДРУГОЙ строке - результат копируется
    оттуда бесплатно (пробег пересчитывается на сегодня от той же даты
    замера);
  - если одинаковый VIN у нескольких кандидатов - запрос один, результат
    пишется во все их строки. Лимит MILEAGE_MAX_PER_RUN - на число
    ПЛАТНЫХ запросов (уникальных VIN);
  - купленный ответ сначала кладётся в справочник vin_cache, потом в
    строки lots, а справочник сохраняется и при падении шага: если
    запись в лист оборвётся, следующий прогон скопирует пробег из
    справочника, а не оплатит VIN ещё раз.

С 09.11.2026 платит сервер, если config.TRONK_ON_SERVER (шаг 3 переезда сбора в базу сервера, TODO.md):
отбор кандидатов и бесплатное копирование - здесь, как раньше; VIN, которых нет в справочнике, уходят на
сервер (tronk_remote.buy), он сам проверяет лимит за день и месячный бюджет и платит. Откат -
TRONK_ON_SERVER = False.

Неправдоподобный пробег (больше lot_metrics.MAX_PLAUSIBLE_MILEAGE_KM -
лот 7147717, Renault Logan 2007: 2 224 050 км) в mileage_km не пишется:
статус "suspicious", сырое показание - в mileage_probeg_km для проверки
глазами. Оценка Авто.ру такого лота пойдёт по году выпуска.
"""
import datetime
import time

import bidding_schedule
import build_lots_current_month as blcm
import automation
import config
import expenses
import lot_metrics
import sheets_writer
import tronk_mileage
import tronk_remote
import vin_cache


SKIP_STATUSES = {"ok", "no_data", "suspicious"}


def _is_current(applications_end, now):
    """Тот же критерий "актуальности", что и в build_lots_current_month.py
    (окно blcm.WINDOW_DAYS дней, формат даты blcm.DATE_FORMAT) - но
    проверяется прямо по значению из листа lots, без обращения к самому
    lots_current_month."""
    try:
        end_dt = datetime.datetime.strptime(applications_end, blcm.DATE_FORMAT)
    except (ValueError, TypeError):
        return False
    deadline = now + datetime.timedelta(days=blcm.WINDOW_DAYS)
    return now <= end_dt <= deadline


def select_candidates(rows, now=None):
    now = now or datetime.datetime.now()
    candidates = []
    for r in rows:
        vin = (r.get("vin") or "").strip()
        if not vin:
            continue
        _, deadline = bidding_schedule.effective_price_and_deadline(
            r.get("price_current"), r.get("applications_end"), r.get("bidding_periods"), now
        )
        if not _is_current(deadline, now):
            continue  # торги ещё нескоро или уже прошли - платить рано/поздно
        if bidding_schedule.is_closed_status(r.get("status")):
            continue  # торги завершены/отменены - в lots_current_month не попадёт
        if (r.get("mileage_km") or "").strip():
            continue  # пробег уже есть - неважно, откуда взялся
        status = (r.get("mileage_probeg_status") or "").strip()
        if status in SKIP_STATUSES:
            continue
        candidates.append(r)
    return candidates


def _vin(row):
    return (row.get("vin") or "").strip().upper()


def checked_by_vin(rows):
    """VIN -> строка, где этот VIN уже проверен в TRONK (статус из
    SKIP_STATUSES). Из неё копируем результат вместо платного запроса."""
    donors = {}
    for r in rows:
        if _vin(r) and (r.get("mileage_probeg_status") or "").strip() in SKIP_STATUSES:
            donors.setdefault(_vin(r), r)
    return donors


def updates_from_tronk(fields, checked_at):
    """Ответ TRONK (tronk_mileage.extract_latest_mileage) -> поля строки.
    Неправдоподобный пробег - статус "suspicious", mileage_km не пишется."""
    # Сырое показание - всегда в mileage_probeg_km, чтобы было видно, из чего посчитано (или почему
    # отброшено); те же поля - в справочнике по VIN (tronk_mileage.cache_record, общая с сервером).
    updates = tronk_mileage.cache_record(fields, checked_at)
    if fields["mileage_km"] and updates["mileage_probeg_status"] != "suspicious":
        # В mileage_km - не сырое показание, а пересчитанное на сегодня
        # (+ANNUAL_MILEAGE_KM за каждый год с даты замера).
        updates["mileage_km"] = tronk_mileage.extrapolate_mileage(
            fields["mileage_km"], fields["mileage_date_obj"], config.ANNUAL_MILEAGE_KM
        )
    return updates


def updates_from_donor(donor):
    """Результат, уже купленный для этого VIN в другой строке - бесплатно.
    Пробег заново пересчитывается на сегодня от той же даты замера."""
    raw_km = (str(donor.get("mileage_probeg_km") or "")).strip()
    status = (donor.get("mileage_probeg_status") or "").strip()
    if status == "ok" and raw_km and lot_metrics.plausible_mileage(raw_km) is None:
        status = "suspicious"  # донор записан до появления проверки правдоподобия
    fields = {
        "status": status,
        "mileage_km": lot_metrics.plausible_mileage(raw_km) if status == "ok" else None,
        "mileage_date": donor.get("mileage_probeg_date") or None,
        "mileage_date_obj": tronk_mileage.parse_date(donor.get("mileage_probeg_date")),
        "mileage_source": donor.get("mileage_probeg_source") or None,
    }
    updates = updates_from_tronk(fields, donor.get("mileage_probeg_checked_at") or None)
    if raw_km:
        # числом, не строкой: gspread пишет RAW (см. sheets_writer.NUMERIC_COLUMNS)
        try:
            updates["mileage_probeg_km"] = int(round(float(raw_km.replace(",", "."))))
        except ValueError:
            pass
    return updates


def _flush_cache(cache):
    """Справочник по VIN - на лист. Вызывается и при падении посреди цикла,
    поэтому сам не бросает: сбой здесь заменил бы собой настоящую ошибку шага."""
    try:
        cache.flush()
    except Exception as e:
        automation.alert(f"TRONK: справочник по VIN (vin_cache) не записался ({e}). Пробеги, купленные "
                         f"в этом прогоне и не попавшие в лист lots, в следующий раз оплатятся снова.")


def _buy_on_server(rows_by_vin, worksheet, header, cache):
    """Платные запросы делает сервер (config.TRONK_ON_SERVER, с 09.11.2026, шаг 3 переезда сбора в базу
    сервера): ПК отдаёт ему VIN, сервер проверяет справочник, лимит за день и месячный бюджет, платит
    TRONK, пишет справочник (cars) и учёт расходов у себя и возвращает строки справочника. Дальше - как
    с донором: пробег пересчитывается на сегодня и пишется во все строки VIN."""
    vins = list(rows_by_vin)[: config.MILEAGE_MAX_PER_RUN]
    print(f"Платные запросы пробега - на сервере (config.TRONK_ON_SERVER). VIN к запросу: {len(vins)} "
          f"(~{len(vins) * tronk_mileage.PRICE_PER_REQUEST_RUB[config.MILEAGE_METHOD]:.2f} руб.)")
    if not automation.confirm(f"\nПодтвердите {len(vins)} ПЛАТНЫХ запросов пробега к TRONK через сервер (yes / нет): "):
        print("Отменено, ни одного запроса не отправлено.")
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    res = tronk_remote.buy("mileage", vins)
    updates = {}
    for vin, rec in res["cars"].items():
        if (rec.get("mileage_probeg_status") or "").strip() not in vin_cache.MILEAGE_FINAL:
            continue
        cache.update(vin, {f: rec.get(f) for f in vin_cache.MILEAGE_FIELDS}, autoflush=False)  # копия листа
        for r in rows_by_vin.get(vin, []):
            updates[r["_row_num"]] = updates_from_donor(rec)
    for vin, status in res["errors"].items():  # ошибка TRONK - статус в строки, следующий прогон повторит
        for r in rows_by_vin.get(vin, []):
            updates[r["_row_num"]] = {"mileage_probeg_status": status, "mileage_probeg_checked_at": now}
    sheets_writer.batch_set_rows(worksheet, updates, header=header)
    _flush_cache(cache)
    filled = sum(1 for u in updates.values() if u.get("mileage_km") is not None)
    print(f"\nГотово. Сервер оплатил запросов: {res['paid']} (~{res['spent']:.2f} руб.), строк с пробегом: {filled}, "
          f"ошибок: {len(res['errors'])}, отложено (лимит/бюджет): {len(res['deferred'])}.")


def run():
    if config.TRONK_ON_SERVER:
        pass  # ключ TRONK - на сервере (HONESTLOT_TRONK_KEY), локальный не нужен
    elif config.TRONK_API_KEY.startswith("ВСТАВЬТЕ"):
        print("Сначала впишите настоящий TRONK_API_KEY в config.py")
        return

    method = config.MILEAGE_METHOD
    if method not in tronk_mileage.PRICE_PER_REQUEST_RUB:
        print(f"config.MILEAGE_METHOD={method!r} не поддерживается "
              f"(ожидается 'probeg' или 'probeg2')")
        return
    price_per_request = tronk_mileage.PRICE_PER_REQUEST_RUB[method]

    print("Подключаюсь к Google Таблице...")
    worksheet = sheets_writer.connect(
        config.SERVICE_ACCOUNT_FILE, config.SPREADSHEET_ID, config.WORKSHEET_NAME
    )
    rows = sheets_writer.read_rows(worksheet)
    print(f"Всего строк в таблице: {len(rows)}")

    candidates = select_candidates(rows)
    print(f"Лотов-кандидатов (есть VIN, лот актуален, пробег не указан, ещё не проверяли): {len(candidates)}")

    # Справочник по VIN (vin_cache.py): пробег, купленный раньше - в том
    # числе для лотов, которых в "lots" уже нет (удалены после дедлайна).
    # Купленное до появления справочника подбираем из строк "lots".
    cache = vin_cache.VinCache(worksheet.spreadsheet)
    absorbed = cache.absorb_mileage(rows)
    if absorbed:
        cache.flush()
        print(f"В справочник по VIN перенесено уже купленных пробегов: {absorbed}")

    if not candidates:
        print("Нечего доливать, выхожу.")
        return

    # 1) VIN уже проверен в другой строке или есть в справочнике - копируем бесплатно.
    donors = checked_by_vin(rows)
    for vin in {_vin(r) for r in candidates}:
        if vin not in donors and cache.mileage(vin):
            donors[vin] = cache.mileage(vin)
    reused = [r for r in candidates if _vin(r) in donors]
    header = worksheet.row_values(sheets_writer.HEADER_ROW)
    # одним запросом на все строки: по запросу на строку 300+ копий упирались в квоту Google (04.11.2026)
    sheets_writer.batch_set_rows(worksheet, {r["_row_num"]: updates_from_donor(donors[_vin(r)]) for r in reused},
                                 header=header)
    if reused:
        print(f"Скопировано без запроса к TRONK (этот VIN уже проверен в другом лоте): {len(reused)}")

    # 2) Остальные - один платный запрос на VIN, результат во все его строки.
    rows_by_vin = {}
    for r in candidates:
        if _vin(r) not in donors:
            rows_by_vin.setdefault(_vin(r), []).append(r)
    if not rows_by_vin:
        print("Платных запросов не нужно, выхожу.")
        return

    if config.TRONK_ON_SERVER:
        _buy_on_server(rows_by_vin, worksheet, header, cache)
        return

    vins = list(rows_by_vin)
    to_process = vins[: config.MILEAGE_MAX_PER_RUN]
    skipped_by_limit = len(vins) - len(to_process)
    # цена - по прайсу TRONK (бесплатный метод profile), если он ответил;
    # баланс до - чтобы учесть реальное списание (expenses.py)
    price_per_request = expenses.tronk_price(method, price_per_request)
    balance_before = expenses.tronk_balance()
    # Месячный бюджет (config.TRONK_MONTHLY_BUDGET_RUB, траты - из учёта расходов):
    # оплачиваем не больше остатка, остальные VIN ждут следующего месяца.
    budget = getattr(config, "TRONK_MONTHLY_BUDGET_RUB", None)
    if budget:
        left = budget - expenses.month_spent("TRONK")
        allowed = max(0, int(left // price_per_request))
        if allowed < len(to_process):
            automation.alert(f"TRONK: месячный бюджет {budget} руб. - осталось {max(left, 0):.0f} руб., "
                             f"оплачиваю {allowed} из {len(to_process)} VIN. Остальные ждут нового месяца "
                             f"(или поднимите TRONK_MONTHLY_BUDGET_RUB в config.py).")
            skipped_by_limit += len(to_process) - allowed
            to_process = to_process[:allowed]
            if not to_process:
                return
    cost = len(to_process) * price_per_request

    print(f"\nМетод (config.MILEAGE_METHOD): {method}")
    print(f"Лимит за один запуск (config.MILEAGE_MAX_PER_RUN): {config.MILEAGE_MAX_PER_RUN}")
    print(f"Будет отправлено платных запросов СЕЙЧАС: {len(to_process)} (уникальных VIN) "
          f"(~{cost:.2f} руб. по цене {method}, {price_per_request:.2f} руб/запрос)")
    if skipped_by_limit > 0:
        print(f"Ещё {skipped_by_limit} лотов ждут следующего запуска (не будут обработаны сейчас).")

    if not automation.confirm(f"\nПодтвердите отправку {len(to_process)} ПЛАТНЫХ запросов к TRONK (yes / нет): "):
        print("Отменено, ни одного запроса не отправлено.")
        return

    processed = 0
    filled = 0
    suspicious = 0
    try:
        for vin in to_process:
            vin_rows = rows_by_vin[vin]
            lot_ids = ", ".join(str(r.get("lot_id")) for r in vin_rows)
            print(f"\n[{lot_ids}] VIN={vin} ...")

            try:
                raw = tronk_mileage.get_mileage_history(config.TRONK_API_KEY, vin, method)
                fields = tronk_mileage.extract_latest_mileage(raw)
            except Exception as e:
                print(f"  Ошибка запроса: {e}")
                fields = {"status": f"error: {e}", "mileage_km": None, "mileage_date": None,
                           "mileage_date_obj": None, "mileage_source": None}
            processed += 1  # запрос ушёл - деньги списаны, даже если запись ниже упадёт

            updates = updates_from_tronk(fields, datetime.datetime.now().isoformat(timespec="seconds"))
            estimated = updates.get("mileage_km")
            if estimated is not None:
                filled += 1
                if fields["mileage_date_obj"] is None:
                    print(f"  ВНИМАНИЕ: не разобрал дату показания ({fields['mileage_date']!r}) - "
                          f"беру пробег как есть, без пересчёта на сегодня")
            if updates["mileage_probeg_status"] == "suspicious":
                suspicious += 1
                print(f"  ВНИМАНИЕ: пробег {fields['mileage_km']} км неправдоподобен - не записываю, "
                      f"оценка пойдёт по году выпуска")

            # Сначала в справочник, потом в лист: если запись в lots упадёт,
            # справочник сохранится в finally ниже, и следующий прогон возьмёт
            # купленный пробег оттуда бесплатно, а не оплатит этот VIN снова.
            if updates["mileage_probeg_status"] in vin_cache.MILEAGE_FINAL:
                cache.update(vin, {f: updates.get(f) for f in vin_cache.MILEAGE_FIELDS})
            sheets_writer.batch_set_rows(worksheet, {r["_row_num"]: updates for r in vin_rows}, header=header)

            print(f"  -> {updates['mileage_probeg_status']} (TRONK: {fields['mileage_km']} на {fields['mileage_date']}, "
                  f"на сегодня: {estimated}, источник: {fields['mileage_source']})")

            time.sleep(config.DELAY_BETWEEN_MILEAGE_REQUESTS)
    finally:
        # и при падении посреди цикла: что уже оплачено - в учёт расходов и в справочник
        expenses.record_tronk(method, processed, balance_before, expenses.tronk_balance(),
                              price_per_request, "fill_missing_mileage")
        _flush_cache(cache)

    print(f"\nГотово. Отправлено запросов: {processed}, заполнено пробегов: {filled}, "
          f"отброшено неправдоподобных: {suspicious} (~{processed * price_per_request:.2f} руб. потрачено).")


if __name__ == "__main__":
    run()