# -*- coding: utf-8 -*-
r"""
Характеристики и фото машины по VIN с открытой страницы Автотеки (autoteka.ru/vin/<VIN>), с 08.11.2026.

Зачем. У ~70 лотов ленты нет характеристик (рыночная оценка машину не нашла), у ~570 нет ни одного фото
(ни у агрегатора, ни на площадке, ни в документах торгов). Автотека бесплатно показывает по VIN описание
машины (двигатель, мощность, коробка, привод, кузов, цвет, поколение), а у половины машин - одно фото из
прошлого объявления о продаже. Проверка 08.11.2026: нашлись 20 из 20 случайных VIN ленты; из лотов без фото
фото есть у 11 из 20; из лотов без характеристик нашлись 13 из 15. Решения владельца 08.11.2026: собирать с
сервера, а не с ПК (если Авито закроет доступ, пострадает адрес ВМ, а не его компьютера); фото - только лоту,
у которого других фото нет совсем, с подписью «Фото из отчёта» (снимок может быть старым, машина сейчас
может выглядеть иначе).

Что берём. Страница приходит готовой с сервера: данные - в window.__PRELOADED_STATE__, ветка openVinPreview
{status: success / not_found, data: {vin, brand, model, year, previewImageUrl, equipment: {...}}}. Это объект
JS (ключи без кавычек, строки в одинарных, !0/!1), а не JSON - его разбирает js_value. Платный отчёт (ДТП,
владельцы, история пробега) не трогаем. Поля приводим к словарю ленты (specs): бензин/дизель, автомат/
механика/робот/вариатор, передний/задний/полный, код кузова как у оценки (SEDAN, ALLROAD...).

Бережно. Фоновый поток в api: проходы в RUN_HOURS по Москве (не в утренний сбор с площадок), не больше
MAX_PER_PASS страниц за проход, не чаще раза в status_refresh.HOST_MIN_INTERVAL["autoteka.ru"] секунд.
Порядок: лоты без фото, потом без характеристик или с неуверенной рыночной оценкой (неуверенность от
UNSURE_ESTIMATE_PERCENT: оценка угадывает модификацию, и коробку отчёт знает лучше - решение владельца
11.11.2026), потом остальные открытые лоты ленты. Найденную машину больше
не запрашиваем; «не найдена» - повтор через NOT_FOUND_RETRY_DAYS; сбой - в следующий проход. Вместо страницы
проверка браузера («Доступ ограничен», антибот Авито) или ответ 403/429/439 - проход останавливается, сбор на
паузе PAUSE_HOURS, администратору сообщение. Проверку не обходим: ни прокси, ни браузера.

Фото скачиваем к себе (docphotos.save -> /docimg/...): ссылка Авито может перестать открываться. Прямая ссылка
остаётся запасным набором. Лоту фото отчёта ставит lots.load - после всех своих фото и фото той же машины
с других лотов (lots._report_photos).

Таблица autoteka: vin -> status (ok / not_found / error), data (JSON страницы), photos (JSON копий у нас),
photo_url, checked_at. Выключить: HONESTLOT_AUTOTEKA=0 в .env (так и при локальном запуске, run_local.py).
Вручную на сервере:
  docker compose exec api python -m app.autoteka              - один проход (MAX_PER_PASS страниц)
  docker compose exec api python -m app.autoteka --limit 20   - проход из 20 страниц
  docker compose exec api python -m app.autoteka --stats      - сколько машин найдено, с фото, не найдено
  docker compose exec api python -m app.autoteka <VIN>        - разобрать одну страницу, без записи в базу
"""
import datetime
import json
import os
import re
import threading
import time
import urllib.error

from . import cars, db, docphotos, lots, status_refresh

MSK = status_refresh.MSK
HOST = "autoteka.ru"
PAGE_URL = "https://autoteka.ru/vin/{}"
RUN_HOURS = (10, 15, 22)      # по Москве: после выгрузки с ПК (07:00-08:00), не в сбор с площадок (4, 14, 20)
MAX_PER_PASS = 150            # страниц за проход: по 8 с - около 20 минут
NOT_FOUND_RETRY_DAYS = 30     # «не нашли информацию» - спросить снова (машина могла появиться в базе)
PAUSE_HOURS = 24              # после проверки браузера / отказа сбор не ходит столько часов
ALERT_REPEAT_HOURS = 24
PHOTO_NOTE = "Фото из отчёта"  # подпись на фото (решение владельца 08.11.2026), без названия сервиса
# Рыночная оценка с такой неуверенностью и выше - отчёт в очередь раньше остальных. 11.11.2026 коробка оценки
# расходилась с отчётом у 0 из 28 машин при неуверенности до 20%, у 10-13% - от 40%; таких открытых машин без
# отчёта было 679 из 1036.
UNSURE_ESTIMATE_PERCENT = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS autoteka (
    vin         TEXT PRIMARY KEY,   -- 17 знаков, заглавными
    status      TEXT NOT NULL,      -- ok / not_found / error
    data        TEXT,               -- JSON openVinPreview.data (ok)
    photos      TEXT,               -- JSON [{full, thumb, note}] - копия фото у нас (/docimg/), [] - нет
    photo_url   TEXT,               -- адрес фото на Авито (запасной набор)
    error       TEXT,               -- текст сбоя (status = error)
    checked_at  TEXT NOT NULL       -- Москва без пояса, как etp_collect
);
"""

_lock = threading.Lock()  # проход из потока и вручную не идут одновременно
_schema_ready = False


class Blocked(Exception):
    """Вместо страницы - проверка браузера или отказ: сбор останавливается."""


def enabled():
    return os.environ.get("HONESTLOT_AUTOTEKA", "1") != "0"


def conn():
    global _schema_ready
    c = db.conn()
    if not _schema_ready:
        with db._lock:
            c.executescript(SCHEMA)
            c.commit()
        _schema_ready = True
    return c


def state_file():
    return os.path.join(os.path.dirname(os.path.abspath(db.db_path())), "autoteka_state.json")


def load_state():
    try:
        with open(state_file(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = state_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, state_file())


def _stamp(now):
    return now.astimezone(MSK).replace(tzinfo=None).isoformat(timespec="seconds")


def _older_than(stamp, now, days):
    try:
        at = datetime.datetime.fromisoformat(stamp).replace(tzinfo=MSK)
    except (TypeError, ValueError):
        return True
    return now - at >= datetime.timedelta(days=days)


# ---------- разбор страницы ----------

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_KEY_RE = re.compile(r"[\w$]+")
_WORDS = (("!0", True), ("!1", False), ("null", None), ("true", True), ("false", False), ("void 0", None),
          ("undefined", None))
# страница антибота Авито вместо Автотеки (08.11.2026 её отдал служебный запрос страницы: «Доступ ограничен:
# проверка безопасности», «Нужна небольшая проверка браузера»)
_CHALLENGE_RE = re.compile(r"firewall__|Доступ ограничен|проверка браузера|captcha", re.I)


def _skip(s, i):
    while i < len(s) and s[i] in " \t\r\n":
        i += 1
    return i


def _string(s, i):
    quote, i, out = s[i], i + 1, []
    while True:
        c = s[i]
        if c == quote:
            return "".join(out), i + 1
        if c == "\\":
            n = s[i + 1]
            if n == "u":
                out.append(chr(int(s[i + 2:i + 6], 16)))
                i += 6
            elif n == "x":
                out.append(chr(int(s[i + 2:i + 4], 16)))
                i += 4
            else:
                out.append(_ESCAPES.get(n, n))
                i += 2
            continue
        out.append(c)
        i += 1


def js_value(s, i=0):
    """Значение объекта JS со страницы с позиции i -> (значение, позиция после него). Объекты, массивы, строки,
    числа, null, !0/!1; остальное (функции, new Date) - ValueError."""
    i = _skip(s, i)
    c = s[i]
    if c in "{[":
        obj, close = ({}, "}") if c == "{" else ([], "]")
        i += 1
        while True:
            i = _skip(s, i)
            if s[i] == close:
                return obj, i + 1
            if close == "}":
                if s[i] in "'\"":
                    key, i = _string(s, i)
                else:
                    m = _KEY_RE.match(s, i)
                    if not m:
                        raise ValueError(f"ключ объекта не разобрать: {s[i:i + 30]!r}")
                    key, i = m.group(), m.end()
                i = _skip(s, i)
                if s[i] != ":":
                    raise ValueError(f"нет двоеточия после {key!r}")
                obj[key], i = js_value(s, i + 1)
            else:
                value, i = js_value(s, i)
                obj.append(value)
            i = _skip(s, i)
            if s[i] == ",":
                i += 1
            elif s[i] != close:
                raise ValueError(f"нет запятой: {s[i:i + 30]!r}")
    if c in "'\"":
        return _string(s, i)
    for word, value in _WORDS:
        if s.startswith(word, i):
            return value, i + len(word)
    m = _NUMBER_RE.match(s, i)
    if m:
        text = m.group()
        return (float(text) if any(x in text for x in ".eE") else int(text)), m.end()
    raise ValueError(f"значение не разобрать: {s[i:i + 30]!r}")


def parse_page(html, vin):
    """Страница autoteka.ru/vin/<VIN> -> ("ok", data) / ("not_found", None). Проверка браузера - Blocked;
    другая разметка - ValueError (сообщение администратору, если таких много)."""
    html = html or ""
    if "__PRELOADED_STATE__" not in html:
        if _CHALLENGE_RE.search(html):
            raise Blocked("вместо страницы - проверка браузера")
        raise ValueError("на странице нет __PRELOADED_STATE__")
    k = html.find("openVinPreview:")
    if k < 0:
        raise ValueError("на странице нет openVinPreview")
    preview, _ = js_value(html, k + len("openVinPreview:"))
    status = preview.get("status")
    if status == "not_found":
        return "not_found", None
    if status != "success":
        raise ValueError(f"openVinPreview.status = {status!r}")
    data = preview.get("data") or {}
    if (data.get("vin") or "").upper() != vin:
        raise ValueError(f"на странице другой VIN: {data.get('vin')!r}")
    return "ok", data


# ---------- поля для ленты ----------

_FUELS = (("бензин", "бензин"), ("дизел", "дизель"), ("гибрид", "гибрид"), ("электр", "электро"), ("газ", "газ"))
_DRIVES = (("полный", r"полн|4wd|awd|4x4|4х4"), ("передний", r"передн|fwd"), ("задний", r"задн|rwd"))
# коробка: сначала поле transmission («Механика», «АКПП», а бывает код «A5904(8A)», «5MT»), потом модификация
# («1.5T DCT (190 л.с.)», «C 180 1.6 7G-Tronic (156 л.с.)»); вариатор и робот - раньше автомата
_GEARBOXES = (("вариатор", r"вариатор|cvt"), ("робот", r"робот|dsg|dct|amt|pdk"),
              ("механика", r"механ|мкпп|\b\d?mt\d?\b"),
              ("автомат", r"автомат|акпп|\bat\b|tronic|\(\d+a\)|\b\d+at\b"))
# кузов -> код, как у оценки (lots.body_group берёт группу по началу кода), и подпись для экрана лота
_BODIES = ((r"внедорож|кроссовер", "ALLROAD", "Внедорожник"), (r"х[еэ]тчб[еэ]к", "HATCHBACK", "Хэтчбек"),
           (r"лифтб[еэ]к", "LIFTBACK", "Лифтбек"), (r"седан", "SEDAN", "Седан"), (r"универсал", "WAGON", "Универсал"),
           (r"компактв[еэ]н", "COMPACTVAN", "Компактвэн"), (r"минив[еэ]н", "MINIVAN", "Минивэн"),
           (r"микроавтобус", "VAN", "Микроавтобус"), (r"фургон", "VAN", "Фургон"), (r"пикап", "PICKUP", "Пикап"),
           (r"кабриолет", "CABRIO", "Кабриолет"), (r"родстер", "ROADSTER", "Родстер"), (r"купе", "COUPE", "Купе"),
           (r"лимузин", "LIMOUSINE", "Лимузин"))
_DOORS_IN_NAME = {"ALLROAD", "HATCHBACK", "WAGON"}  # у оценки: «Внедорожник 5 дв.», «Хэтчбек 3 дв.»


def _text(value):
    return " ".join(str(value).split()) if value not in (None, "") else ""


def _int_in(value, low, high):
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return n if low <= n <= high else None


def _pick(text, table):
    low = text.lower()
    return next((name for name, pattern in table if re.search(pattern, low)), None) if low else None


def _nice(text):
    """«ЧЕРНЫЙ», «синий» -> «Черный», «Синий»."""
    text = _text(text).lower()
    return text[:1].upper() + text[1:] if text else None


def specs(data):
    """Данные страницы -> поля лота: engine_type, displacement, power, drive, transmission, body_type, body,
    color, generation. Неизвестное - None (лента не пишет догадок)."""
    eq = (data or {}).get("equipment") or {}
    fuel = _text(eq.get("engineType")).lower()
    out = {
        "engine_type": next((name for prefix, name in _FUELS if fuel.startswith(prefix)), None),
        "displacement": _int_in(eq.get("engineVolume"), 300, 15000),
        "power": _int_in(eq.get("horsePower"), 20, 2000),
        "drive": _pick(_text(eq.get("drive")), _DRIVES),
        "transmission": _pick(_text(eq.get("transmission")), _GEARBOXES)
        or _pick(_text(eq.get("modification")), _GEARBOXES),
        "body_type": None, "body": None,
        "color": _nice(eq.get("color")),
        "generation": _text(eq.get("generation")) or None,
    }
    body = _text(eq.get("bodyType")).lower()
    for pattern, code, label in _BODIES:
        if body and re.search(pattern, body):
            doors = _int_in(eq.get("doorsCount"), 2, 5)
            out["body_type"] = code
            out["body"] = f"{label} {doors} дв." if code in _DOORS_IN_NAME and doors else label
            break
    if (out["displacement"] or 0) > 8000:
        # КАМАЗ 11.8 л на странице - «бензин, передний привод, седан» (08.11.2026): у грузовиков верим только
        # объёму, мощности и цвету
        out.update(engine_type=None, drive=None, transmission=None, body_type=None, body=None, generation=None)
    return out


def by_vin():
    """{vin: {"specs": {...}, "photos": [[копия у нас], [прямая ссылка]]}} - найденные машины (для lots.load)."""
    out = {}
    for r in conn().execute("SELECT vin, data, photos, photo_url FROM autoteka WHERE status = 'ok'"):
        try:
            data = json.loads(r["data"] or "{}")
            own = json.loads(r["photos"] or "[]")
        except ValueError:
            continue
        sets = [own] if own else []
        if r["photo_url"]:
            sets.append([{"full": r["photo_url"], "thumb": r["photo_url"], "note": PHOTO_NOTE}])
        out[r["vin"]] = {"specs": specs(data), "photos": sets}
    return out


# ---------- сбор ----------

def _missing_specs(lot):
    return not all(lot.get(k) for k in ("engine_type", "power", "transmission", "drive", "body_type"))


def _unsure(rec):
    """Рыночная оценка машины (строка справочника cars) с неуверенностью от UNSURE_ESTIMATE_PERCENT."""
    try:
        return float(str((rec or {}).get("autoru_uncertainty_percent") or "").replace(",", ".")) \
            >= UNSURE_ESTIMATE_PERCENT
    except ValueError:
        return False


def candidates(now):
    """VIN открытых лотов ленты «одна машина», которые пора спросить: сначала лоты без фото, потом без
    характеристик или с неуверенной оценкой, потом остальные; внутри - сначала не спрошенные, потом со сбоем."""
    known = {r["vin"]: r for r in conn().execute("SELECT vin, status, checked_at FROM autoteka")}
    estimates = cars.all_cars()
    order = {}
    for lot in lots.load():
        vin = lot.get("car")
        if not vin or not lot.get("in_source") or not lots.is_open(lot, lots.current_state(lot, now), now):
            continue
        row = known.get(vin)
        if row and (row["status"] == "ok" or (row["status"] == "not_found"
                                              and not _older_than(row["checked_at"], now, NOT_FOUND_RETRY_DAYS))):
            continue
        rank = (0 if not lot["photo_sets"] else 1 if _missing_specs(lot) or _unsure(estimates.get(vin)) else 2,
                1 if row else 0)
        order[vin] = min(order.get(vin, rank), rank)
    return [vin for vin, _ in sorted(order.items(), key=lambda x: x[1])]


def _save(vin, status, now, data=None, photos=None, photo_url=None, error=None):
    c = conn()
    with db._lock:
        with c:
            c.execute("INSERT OR REPLACE INTO autoteka (vin, status, data, photos, photo_url, error, checked_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (vin, status, json.dumps(data, ensure_ascii=False) if data is not None else None,
                       json.dumps(photos or [], ensure_ascii=False), photo_url, error, _stamp(now)))


def _copy_photo(url, get_bytes):
    """Фото с Авито -> [{full, thumb, note}] у нас (/docimg/); не скачалось - [] (останется прямая ссылка)."""
    try:
        images = docphotos.images_from_file(get_bytes(url))
    except Exception as e:  # сеть, 403 - лоту хватит прямой ссылки
        print(f"[отчёт по VIN] фото не скачалось ({type(e).__name__}: {str(e)[:100]})", flush=True)
        return []
    return [{**docphotos.save(images[0]), "note": PHOTO_NOTE}] if images else []


def _blocked_by(error):
    """HTTP-ответ, после которого не продолжаем: 403/429, 439 (антибот Авито) и прочие 4xx, кроме 404/410."""
    return isinstance(error, urllib.error.HTTPError) and 400 <= error.code < 500 and error.code not in (404, 410)


def run_pass(now=None, get=status_refresh.fetch, get_bytes=docphotos._get, limit=MAX_PER_PASS, send=None):
    """Один проход -> сводка. get/get_bytes/send подменяются в проверках."""
    now = now or datetime.datetime.now(MSK)
    with _lock:
        state = load_state()
        pause = state.get("pause_until")
        if pause and not _older_than(pause, now, 0):
            print(f"[отчёт по VIN] пауза до {pause} ({state.get('pause_reason', '')})", flush=True)
            return {"paused": pause}
        todo = candidates(now)
        st = {"left": len(todo), "asked": 0, "ok": 0, "photos": 0, "not_found": 0, "error": 0, "blocked": "",
              "last_error": ""}
        for vin in todo[:limit] if limit else todo:
            try:
                status, data = parse_page(get(PAGE_URL.format(vin)), vin)
            except (Blocked, status_refresh.HostPaused) as e:
                st["blocked"] = str(e)
                break
            except Exception as e:
                if _blocked_by(e):
                    st["blocked"] = f"HTTP {e.code}"
                    break
                st["asked"] += 1
                st["error"] += 1
                st["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
                _save(vin, "error", now, error=st["last_error"])
                continue
            st["asked"] += 1
            st[status] += 1
            photos, url = [], None
            if status == "ok":
                url = data.get("previewImageUrl") or None
                if url:
                    photos = _copy_photo(url, get_bytes)
                    st["photos"] += 1
            _save(vin, status, now, data=data, photos=photos, photo_url=url)
        st["left"] -= st["asked"]
        _report(st, state, now, send)
        save_state(state)
    lots.invalidate()
    print(f"[отчёт по VIN] спрошено {st['asked']}: найдено {st['ok']} (с фото {st['photos']}), не найдено "
          f"{st['not_found']}, сбоев {st['error']}, осталось {st['left']}"
          + (f"; остановлен: {st['blocked']}" if st["blocked"] else ""), flush=True)
    return st


def _report(st, state, now, send=None):
    if st["blocked"]:
        until = now + datetime.timedelta(hours=PAUSE_HOURS)
        state["pause_until"], state["pause_reason"] = _stamp(until), st["blocked"]
        status_refresh._alert(state, "autoteka_blocked",
                              f"HonestLot, характеристики и фото по VIN (autoteka.ru): {st['blocked']}. Сбор "
                              f"остановлен до {until:%d.%m %H:%M} и проверку не обходит. Повторяется - выключить "
                              f"HONESTLOT_AUTOTEKA=0 или реже ходить (autoteka.py).",
                              now, repeat_hours=ALERT_REPEAT_HOURS, send=send)
    elif st["asked"] >= 5 and st["error"] * 2 >= st["asked"]:
        status_refresh._alert(state, "autoteka_parse",
                              f"HonestLot, характеристики и фото по VIN (autoteka.ru): не разобрались {st['error']} из "
                              f"{st['asked']} страниц ({st['last_error']}). Поменялась страница, нужна правка "
                              f"autoteka.py.", now, repeat_hours=ALERT_REPEAT_HOURS, send=send)
    state["last_pass"] = {"at": now.isoformat(timespec="seconds"), **st}


def stats():
    out = {r["status"]: r["n"] for r in conn().execute("SELECT status, COUNT(*) n FROM autoteka GROUP BY status")}
    out["with_photo"] = conn().execute("SELECT COUNT(*) FROM autoteka WHERE status = 'ok' AND photo_url IS NOT NULL "
                                       "AND photo_url != ''").fetchone()[0]
    state = load_state()
    out["last_pass"], out["pause_until"] = state.get("last_pass"), state.get("pause_until")
    return out


def _next_run(now):
    for add_days in (0, 1):
        day = (now + datetime.timedelta(days=add_days)).date()
        for hour in RUN_HOURS:
            at = datetime.datetime(day.year, day.month, day.day, hour, 0, tzinfo=MSK)
            if at > now:
                return at
    return now + datetime.timedelta(hours=6)


def _loop():
    while True:
        now = datetime.datetime.now(MSK)
        time.sleep(max(1.0, (_next_run(now) - now).total_seconds()))
        try:
            run_pass()
        except Exception as e:  # поток не должен умирать из-за одного прохода
            print(f"[отчёт по VIN] проход упал: {type(e).__name__}: {e}", flush=True)


def start():
    if enabled():
        threading.Thread(target=_loop, name="autoteka", daemon=True).start()


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if "--stats" in args:
        print(json.dumps(stats(), ensure_ascii=False, indent=1))
    elif args and re.fullmatch(r"[A-Za-z0-9]{17}", args[0]):
        vin = args[0].upper()
        found, page = parse_page(status_refresh.fetch(PAGE_URL.format(vin)), vin)
        print(found, json.dumps(page, ensure_ascii=False, indent=1))
        if page:
            print(json.dumps(specs(page), ensure_ascii=False, indent=1))
    else:
        n = int(args[args.index("--limit") + 1]) if "--limit" in args else MAX_PER_PASS
        print(run_pass(limit=n))
