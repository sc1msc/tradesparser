# -*- coding: utf-8 -*-
r"""
Запрос организатору торгов одной кнопкой (решения владельца 03-05.11.2026, TODO.md «Запрос организатору торгов
одной кнопкой»). Pro-пользователь на экране лота нажимает одну кнопку - сервер пишет организатору типовое письмо
(когда и где осмотреть машину, ключи и ПТС, техническое состояние; текст - владелец 12.11.2026), ловит ответ и
показывает его на экране лота целиком (суть - телефон человека, который показывает машину), тем, кто ждёт, -
сообщение в бот (текст ответа - только тем, у кого Pro).

КАК.
  - Один запрос на лот: второй нажавший не шлёт письмо, а встаёт в ожидающие (org_request_waiters) - ответ
    видят все с доступом. Повтор по тому же лоту - не раньше REPEAT_DAYS после прошлого письма без ответа.
  - Адрес организатора - из строки лота в source_lots (organizer_email / organizer_name, то же, что в листе lots;
    пользователям API его не отдаёт). Нет почты - кнопки нет.
  - Письма (send_pass): по будням с SEND_FROM_HOUR до SEND_TO_HOUR по Москве; на один адрес - не больше
    MAX_LETTERS_PER_ADDRESS_DAY писем в день (решение владельца: не спамить), несколько лотов одного организатора -
    одним письмом (до MAX_LOTS_PER_LETTER). Простой текст, без HTML, картинок и пикселей; одна ссылка - на лот на
    площадке, чтобы организатор его узнал. Ссылки «не присылать запросы» нет (владелец: отвечать по осмотру -
    обязанность организатора, п. 9 ст. 110 закона о банкротстве; в письме об этом не пишем). Нет ответа
    REMIND_WORKDAYS рабочих дня - одно короткое напоминание в той же переписке (выключено с 12.11.2026, REMINDERS).
  - Ответ: ящик alina@honestlot.ru на почте домена (SpaceWeb, как info@), читается по IMAP (imap_pass) раз в
    PASS_MINUTES. Ответ находится по заголовкам переписки (In-Reply-To / References - их ставит кнопка «Ответить»
    любой почты), иначе - по отправителю (тот, кому писали) и теме письма, иначе - по содержанию (_match_by_content,
    с 16.11.2026: организатор Skoda Octavia ответил с другого адреса рассылкой 12 покупателям, со своей темой, и ответ
    молча пропал): VIN машины из запроса или фамилия должника вместе с маркой/моделью из темы нашего письма, если
    подходит ровно одно наше письмо без ответа. Не привязалось - сообщение администратору (_tell_unknown); привязать
    вручную: reread <Message-ID> <номер запроса>. Плюс-адрес alina+<код>@ в Reply-To -
    только с HONESTLOT_ORG_PLUS=1: SpaceWeb такие адреса может не принимать, и ответы терялись бы. Автоответы и недоставка - отметкой, не ответом. Фото из
    ответа (картинки, PDF и они же в ZIP) - в хранилище docphotos (как документы ЦДТ); лоту без своих фото они идут в
    галерею (lots._photo_sets). Текст документов Word (.docx) из вложений дописывается к ответу.
  - Модерация (HONESTLOT_ORG_MODERATE=1, по умолчанию; владелец 05.11: первую неделю): новый ответ - администратору
    в бот уведомлений со ссылкой «Опубликовать» (подписана, GET /api/org-requests/<id>/publish?sig=...). Без
    модерации - публикуется сразу. Публикация - сообщение в бот всем ожидающим.

Настройки (miniapp/.env):
  HONESTLOT_ORG_REQUESTS   кому видна функция: all / telegram_id / @ник через запятую; пусто - выключена (API 404)
  HONESTLOT_ORG_FROM       адрес отправителя, alina@honestlot.ru (домен подписан DKIM в Postbox, как info@)
  HONESTLOT_ORG_TEST_TO    тестовый режим: ВСЕ письма уходят на этот адрес, а не организаторам, и в любое
                           время, не только в рабочие часы. Письмо - ровно как у организатора (06.11.2026 владелец:
                           пометка «[тест -> адрес]» в теме лишняя); адрес организатора - в невидимом заголовке
                           X-HonestLot-Organizer и в «Отправленных» нет (там - тестовый адрес)
  HONESTLOT_ORG_IMAP_HOST, HONESTLOT_ORG_IMAP_USER, HONESTLOT_ORG_IMAP_PASSWORD - ящик ответов (порт 993;
                           SpaceWeb - imap.spaceweb.ru, пользователь - адрес ящика целиком)
  HONESTLOT_ORG_PLUS       1 - Reply-To с кодом письма (alina+<код>@), если почта домена принимает плюс-адреса
  HONESTLOT_ORG_MODERATE   0 - публиковать ответы без проверки
Вручную (на сервере): python -m app.org_requests list | send | imap | answer <id> <текст> [фото...] | publish <id>
                      | purge <id> [<id>...] [--yes]  - удалить запросы (тестовые) с ожидающими и письмами
                      | reread <Message-ID> [<id>...] - разобрать письмо ящика снова (или привязать к запросам <id>)
"""
import datetime
import email
import email.policy
import html as html_mod
import imaplib
import json
import os
import re
import secrets
import sys
import threading
import time
from email.utils import formataddr, make_msgid, parseaddr

from . import billing, db, docphotos, lots, mailer, notify, telegram, watchdog

QUESTIONS = {  # ключ: (подпись на экране, строка письма); вопросы письма - владелец 12.11.2026
    "place": ("Когда и где можно осмотреть машину", "Когда и где можно осмотреть машину?"),
    "docs": ("Есть ли ключи и ПТС", "Есть ли ключи, ПТС?"),
    "running": ("Что известно о техническом состоянии",
                "Что известно по техническому состоянию — на ходу, заводится, требует серьёзного ремонта?"),
}
# До 12.11.2026 был и вопрос «photos» (пришлите фото): в запросах базы он остался, в письмо не идёт (letter_text)
# Типовой запрос - всё сразу, без галочек (владелец 06.11.2026: «достаточно отправлять типовой запрос»)
DEFAULT_QUESTIONS = ("place", "docs", "running")
# Что спросим - одной фразой на экране лота (подписи вопросов списком читались криво: «Спросим: … пришлите фото»)
ASK_SUMMARY = ("Спросим организатора, когда и где можно осмотреть машину, есть ли ключи и ПТС и что известно "
               "о техническом состоянии.")
REPEAT_DAYS = 14
ANSWER_FRESH_DAYS = 30  # ответ старше - «мог устареть», можно спросить заново (владелец 06.11.2026)
MAX_LETTERS_PER_ADDRESS_DAY = 3
MAX_LOTS_PER_LETTER = 5
MAX_REQUESTS_PER_USER_DAY = 5
MIN_HOURS_TO_DEADLINE = 24
REMIND_WORKDAYS = 3
# Напоминания организатору (владелец 12.11.2026: «пока отключим»). Включат - напомнят и по уже отправленным
# запросам без ответа, если торги ещё идут.
REMINDERS = False
SEND_FROM_HOUR, SEND_TO_HOUR = 9, 18
PASS_MINUTES = 10
MAX_ANSWER_PHOTOS = 20
SIGNATURE = "Заранее спасибо,\nКоманда HonestLot"  # владелец 12.11.2026
FROM_NAME = "Алина из HonestLot"
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS org_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id        TEXT NOT NULL,
    car_key       TEXT,
    to_email      TEXT NOT NULL,
    to_name       TEXT,
    questions     TEXT NOT NULL,           -- JSON: ключи QUESTIONS
    status        TEXT NOT NULL,           -- queued / sent / answered / bounced
    created_by    INTEGER,
    created_at    TEXT NOT NULL,
    letter        TEXT,                    -- код письма (org_letters.token)
    sent_at       TEXT,
    reminded_at   TEXT,
    answer_text   TEXT,
    answer_photos TEXT,                    -- JSON: [{full, thumb}] (docphotos)
    answer_from   TEXT,
    answered_at   TEXT,
    published_at  TEXT
);
CREATE INDEX IF NOT EXISTS org_requests_lot ON org_requests(lot_id);
CREATE TABLE IF NOT EXISTS org_request_waiters (
    request_id  INTEGER NOT NULL,
    telegram_id INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    notified_at TEXT,
    PRIMARY KEY (request_id, telegram_id)
);
CREATE TABLE IF NOT EXISTS org_letters (
    token       TEXT PRIMARY KEY,          -- в Reply-To: alina+<token>@...
    message_id  TEXT,
    to_email    TEXT NOT NULL,
    subject     TEXT,
    request_ids TEXT NOT NULL,             -- JSON
    kind        TEXT NOT NULL,             -- request / reminder
    sent_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS org_letters_to ON org_letters(to_email, sent_at);
"""

_schema_ready = False
_pass_lock = threading.Lock()


def conn():
    global _schema_ready
    c = db.conn()
    if not _schema_ready:
        with db._lock:
            c.executescript(SCHEMA)
            c.commit()
        _schema_ready = True
    return c


# ---------- кто видит, откуда адрес ----------

def _allowed():
    return os.environ.get("HONESTLOT_ORG_REQUESTS", "").strip()


def enabled():
    return bool(_allowed())


def enabled_for(telegram_id):
    value = _allowed()
    if not value:
        return False
    if value == "all":
        return True
    allowed = {x.strip().lower() for x in value.split(",") if x.strip()}
    if str(telegram_id) in allowed:
        return True
    names = {x[1:] for x in allowed if x.startswith("@")}
    row = db.conn().execute("SELECT username FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone() if names else None
    return bool(row and row[0] and row[0].lower() in names)


def can_ask(telegram_id):
    """Задать вопрос - Pro (при включённой оплате); ответ видят все, кому функция видна."""
    return not billing.enabled() or billing.is_pro(telegram_id)


def test_to():
    return os.environ.get("HONESTLOT_ORG_TEST_TO", "").strip()


def moderate():
    return os.environ.get("HONESTLOT_ORG_MODERATE", "1").strip() != "0"


def _now():
    return lots.now_msk()


def _iso(dt):
    return dt.isoformat(timespec="seconds")


def _dt(value):
    try:
        dt = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=lots.MSK)


def contact(lot_id):
    """Строка лота в source_lots -> {email, name, debtor, title, platform, etp_url, vin} или None (нет почты)."""
    try:
        row = conn().execute("SELECT data, details FROM source_lots WHERE lot_id = ?", (str(lot_id),)).fetchone()
    except Exception:  # noqa: BLE001 - таблицы ещё нет
        row = None
    if not row:
        return None
    data = json.loads(row["data"])
    details = json.loads(row["details"]) if row["details"] else {}
    found = EMAIL_RE.findall(str(data.get("organizer_email") or ""))
    if not found:
        return None
    return {"email": found[0].lower(), "name": data.get("organizer_name") or "", "debtor": data.get("debtor_name") or "",
            "title": data.get("title") or "", "platform": data.get("platform") or "", "vin": data.get("vin") or "",
            "etp_url": data.get("etp_url") or details.get("etp_url") or "", "efrsb_url": details.get("efrsb_url") or ""}


# ---------- письмо ----------

_LEGAL = re.compile(r"\b(ООО|АО|ПАО|ЗАО|ОАО|ИП|ФГУП|МУП|ГУП|ООО»?)\b", re.I)


def greeting(name):
    """«Здравствуйте, Любовь Андреевна!» из «Артемьева Любовь Андреевна»; компания или непонятное - «Здравствуйте!».
    Не «Добрый день» (владелец 12.11.2026): когда организатор прочтёт письмо, неизвестно."""
    words = re.findall(r"[А-ЯЁ][а-яё-]+", str(name or ""))
    if _LEGAL.search(str(name or "")) or len(words) != 3:
        return "Здравствуйте!"
    return f"Здравствуйте, {words[1]} {words[2]}!"


# Полные формы - в краткие (ООО "БНАЛ"), регистр любой: в лотах бывает и «ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ»
_LEGAL_FORMS = [
    (r"общество\s+с\s+ограниченной\s+ответственностью", "ООО"),
    (r"публичное\s+акционерное\s+общество", "ПАО"),
    (r"закрытое\s+акционерное\s+общество", "ЗАО"),
    (r"открытое\s+акционерное\s+общество", "ОАО"),
    (r"непубличное\s+акционерное\s+общество|акционерное\s+общество", "АО"),
    (r"индивидуальный\s+предприниматель", "ИП"),
    (r"муниципальное\s+унитарное\s+предприятие", "МУП"),
    (r"государственное\s+унитарное\s+предприятие", "ГУП"),
]
_PATRONYMIC_TAIL = {"оглы", "кызы", "угли", "кизи"}


def _person_short(words):
    """[«Иванов», «Иван», «Иванович»] -> «Иванов И. И.»; ЗАГЛАВНЫЕ - в обычный регистр; «оглы»/«кызы» - отбрасываем."""
    words = [w for w in words if w.lower() not in _PATRONYMIC_TAIL]
    if not words:
        return ""
    fam = words[0] if not words[0].isupper() else words[0].capitalize()
    initials = [w if w.endswith(".") else f"{w[0].upper()}." for w in words[1:3]]
    return " ".join([fam] + initials)


def short_debtor(name):
    """Должник для темы и текста письма (владелец 07.11.2026): физлицо - фамилия и инициалы («Иванов И. И.»),
    юрлицо - краткое наименование (ООО "БНАЛ"), ИП - «ИП Иванов И. И.». Непонятное - как есть."""
    s = " ".join(html_mod.unescape(str(name or "")).split())
    if not s:
        return ""
    for pattern, short in _LEGAL_FORMS:
        s = re.sub(pattern, short, s, flags=re.I)
    s = s.replace("«", '"').replace("»", '"').replace("“", '"').replace("”", '"')
    m = re.match(r'^(ООО|АО|ПАО|ЗАО|ОАО|МУП|ГУП|ФГУП)\s*(.*)$', s)
    if m:
        return f"{m.group(1)} {m.group(2).strip()}".strip()[:80]
    m = re.match(r"^ИП\s+(.*)$", s)
    if m:
        return ("ИП " + _person_short(m.group(1).split())).strip()
    words = s.split()
    if 2 <= len(words) <= 5 and all(re.fullmatch(r"[А-ЯЁа-яё-]+\.?", w) for w in words):
        return _person_short(words)
    return s[:80]


def car_model(lot, info):
    """Марка и модель для темы письма («Lada Granta»), без года."""
    return (lot.get("name") if lot else "") or (info.get("title") or "автомобиль")[:60]


def letter_subject(items):
    """Тема (владелец 07.11.2026): «Осмотр имущества <должник> (<марка модель>)». Несколько лотов одного должника -
    модели через запятую; разных должников - через точку с запятой."""
    groups = {}
    for lot, info, _ in items:
        groups.setdefault(short_debtor(info.get("debtor")), []).append(car_model(lot, info))
    parts = [(f"{d} " if d else "") + f"({', '.join(cars)})" for d, cars in groups.items()]
    if len(parts) == 1 and not next(iter(groups)):
        return f"Осмотр имущества должника {parts[0]}"  # должник неизвестен
    return "Осмотр имущества " + "; ".join(parts)


def car_line(lot, info):
    name = ", ".join(x for x in (lot.get("name") if lot else "", str(lot.get("year") or "") if lot else "") if x).strip()
    return name or (info.get("title") or "автомобиль")[:80]


def _lot_lines(lot, info):
    out = [car_line(lot, info) + (f", VIN {info['vin']}" if info.get("vin") else "")]
    if info.get("debtor"):
        out.append(f"Должник: {short_debtor(info['debtor'])}")
    link = info.get("etp_url") or info.get("efrsb_url")
    if link:
        out.append(link)
    return out


def letter_text(name, items):
    """items: [(lot, info, question_keys)] -> (тема, текст). Один лот - вопросы списком; несколько - по лоту.
    Текст - владелец 12.11.2026: «Здравствуйте», три вопроса, подпись «Команда HonestLot», без «можно ответить
    прямо на это письмо» и без вступления о том, кто и зачем пишет (проверяем короткий вариант)."""
    subject = letter_subject(items)
    lines = [greeting(name), ""]
    if len(items) == 1:
        lot, info, keys = items[0]
        lines += ["Подскажите, пожалуйста, по лоту:", ""] + _lot_lines(lot, info) + [""]
        lines += [f"{i}. {QUESTIONS[k][1]}" for i, k in enumerate([k for k in keys if k in QUESTIONS], 1)]
    else:
        lines += ["Подскажите, пожалуйста, по вашим лотам:"]
        for n, (lot, info, keys) in enumerate(items, 1):
            lines += ["", f"{n}) " + _lot_lines(lot, info)[0]] + _lot_lines(lot, info)[1:]
            lines += [f"   — {QUESTIONS[k][1]}" for k in keys if k in QUESTIONS]
    lines += ["", SIGNATURE]
    return subject, "\n".join(lines) + "\n"


def reminder_text(name, items):
    lot, info, _ = items[0]
    what = car_line(lot, info) + (f" и ещё {len(items) - 1}" if len(items) > 1 else "")
    hello = greeting(name).replace("Здравствуйте, ", "").rstrip("!")
    head = f"{hello}, напомним" if hello != "Здравствуйте" else "Здравствуйте! Напомним"
    return f"{head} про {what} — подскажете, когда и где можно осмотреть машину?\n\n{SIGNATURE}\n"


def _sender():
    return os.environ.get("HONESTLOT_ORG_FROM", "").strip() or os.environ.get("HONESTLOT_SMTP_FROM", "info@honestlot.ru")


def _reply_to(token):
    if os.environ.get("HONESTLOT_ORG_PLUS", "").strip() != "1":
        return _sender()
    local, _, domain = _sender().partition("@")
    return f"{local}+{token}@{domain}"


def _send_letter(to_email, subject, text, token, in_reply_to=None, send=mailer.send):
    """-> Message-ID или None. Тестовый режим - на HONESTLOT_ORG_TEST_TO, в теме - настоящий адрес."""
    sender = _sender()
    message_id = make_msgid(domain=sender.rpartition("@")[2] or None)
    headers = {"From": formataddr((FROM_NAME, sender)), "Reply-To": _reply_to(token), "Message-ID": message_id}
    if in_reply_to:
        headers["In-Reply-To"] = in_reply_to
        headers["References"] = in_reply_to
    to = to_email
    if test_to():
        to = test_to()
        headers["X-HonestLot-Organizer"] = to_email  # кому ушло бы в рабочем режиме - видно в «Показать оригинал»
    if not send(to, subject, text, headers=headers):
        return None
    _copy_to_sent(to, subject, text, headers)
    return message_id


def _copy_to_sent(to, subject, text, headers):
    """Копия письма - в «Отправленные» ящика ответов: письма уходят через Postbox, а не через ящик, и без копии
    в почте alina@ не видно, что и кому писали (переписка с организатором - одной цепочкой). Не вышло - не беда."""
    if not imap_configured():
        return
    from email.message import EmailMessage
    from email.utils import formatdate
    msg = EmailMessage()
    for name, value in headers.items():
        msg[name] = value
    msg["To"], msg["Subject"], msg["Date"] = to, subject, formatdate(localtime=True)
    msg.set_content(text)
    try:
        box = imaplib.IMAP4_SSL(os.environ["HONESTLOT_ORG_IMAP_HOST"], 993, timeout=30)
        try:
            box.login(os.environ["HONESTLOT_ORG_IMAP_USER"], os.environ["HONESTLOT_ORG_IMAP_PASSWORD"])
            folder = "Sent"
            for line in box.list()[1] or []:
                line = line.decode(errors="replace")
                if r"\Sent" in line:
                    folder = line.rsplit(' "/" ', 1)[-1].strip().strip('"')
            box.append(folder, r"\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        finally:
            box.logout()
    except (OSError, imaplib.IMAP4.error) as e:
        print(f"[запросы организатору] копия письма в «Отправленные» не легла: {e}", flush=True)


# ---------- запрос с экрана лота ----------

def _latest(lot_id):
    return conn().execute("SELECT * FROM org_requests WHERE lot_id = ? ORDER BY id DESC LIMIT 1", (str(lot_id),)).fetchone()


def _active(row, now):
    """Запрос ещё «в силе» (новое письмо не нужно): ждёт отправки, отправлен меньше REPEAT_DAYS назад или на него
    ответили меньше ANSWER_FRESH_DAYS назад (ответ на проверке у владельца - тоже в силе)."""
    if row is None or row["status"] == "bounced":
        return False
    if row["status"] == "queued":
        return True
    if row["status"] == "answered":
        answered = _dt(row["answered_at"])
        return answered is None or now - answered < datetime.timedelta(days=ANSWER_FRESH_DAYS)
    sent = _dt(row["sent_at"]) or _dt(row["created_at"])
    return sent is not None and now - sent < datetime.timedelta(days=REPEAT_DAYS)


def _published(lot_id):
    """Последний опубликованный ответ по лоту (может быть старше последнего запроса)."""
    return conn().execute("SELECT * FROM org_requests WHERE lot_id = ? AND published_at IS NOT NULL ORDER BY id DESC "
                          "LIMIT 1", (str(lot_id),)).fetchone()


def state_for(telegram_id, lot_id, now=None):
    """Блок «Осмотр и вопросы организатору» на экране лота (поле ask в GET /api/lots/<id>) или None."""
    if not enabled_for(telegram_id):
        return None
    now = now or _now()
    row = _latest(lot_id)
    pro = can_ask(telegram_id)
    # bot - дойдёт ли сообщение в бот (бот может писать и уведомления не выключены): иначе экран не обещает «пришлём
    # ответ в бот», а мини-апп просит разрешение писать (12.11.2026)
    out = {"questions": [QUESTIONS[k][0] for k in DEFAULT_QUESTIONS], "summary": ASK_SUMMARY,
           "can_ask": contact(lot_id) is not None, "state": "none", "pro": pro, "bot": notify.settings(telegram_id)["tg"]}
    pub = _published(lot_id)
    if pub is not None:
        answered = _dt(pub["answered_at"])
        stale = answered is not None and now - answered >= datetime.timedelta(days=ANSWER_FRESH_DAYS)
        # ответ (телефон человека, который показывает машину) - только Pro: без Pro сервер его не отдаёт вовсе
        out["answer"] = {"at": pub["answered_at"], "stale": stale}
        if pro:
            out["answer"].update(text=clean_answer(pub["answer_text"]), photos=json.loads(pub["answer_photos"] or "[]"))
        if not stale:
            out["state"] = "answered"
            return out
    if _active(row, now):
        waiters = conn().execute("SELECT telegram_id FROM org_request_waiters WHERE request_id = ?", (row["id"],)).fetchall()
        ids = {w[0] for w in waiters}
        out.update(state="waiting", asked_at=row["sent_at"] or row["created_at"], sent=bool(row["sent_at"]),
                   waiting=len(ids), i_wait=telegram_id in ids, asked=json.loads(row["questions"]))
        if not row["sent_at"]:
            out["send_at"] = _iso(next_send_time(now))  # когда уйдёт письмо: «в ближайшие минуты» или «завтра в 9:00»
    else:
        lot = lots.get(lot_id)
        deadline = lots.current_state(lot, now)["deadline"] if lot else None
        if deadline is not None and deadline - now < datetime.timedelta(hours=MIN_HOURS_TO_DEADLINE):
            out["late"] = True  # спросить уже нельзя: организатор не успеет ответить
    return out


class AskError(Exception):
    pass


def ask(telegram_id, lot_id, keys, now=None):
    """Вопросы по лоту -> новый запрос (письмо уйдёт в send_pass) или ожидание ответа на уже отправленный.
    Лот - в избранное (раз спросил - интересен). -> state_for."""
    now = now or _now()
    lot = lots.get(lot_id)
    if lot is None:
        raise AskError("лот не найден")
    keys = list(DEFAULT_QUESTIONS)  # типовой запрос: вопросы с экрана больше не выбираются (06.11.2026)
    row = _latest(lot_id)
    now_iso = _iso(now)
    with db._lock:
        c = conn()
        with c:
            if _active(row, now):
                request_id = row["id"]
                if row["status"] == "queued":  # письмо ещё не ушло - добавим вопросы
                    merged = [k for k in QUESTIONS if k in set(json.loads(row["questions"])) | set(keys)]
                    c.execute("UPDATE org_requests SET questions = ? WHERE id = ?", (json.dumps(merged), request_id))
            else:
                info = contact(lot_id)
                if info is None:
                    raise AskError("у этого лота нет почты организатора")
                deadline = lots.current_state(lot, now)["deadline"]
                if deadline is not None and deadline - now < datetime.timedelta(hours=MIN_HOURS_TO_DEADLINE):
                    raise AskError("до конца приёма заявок меньше суток — организатор не успеет ответить")
                day = _iso(now)[:10]
                mine = c.execute("SELECT COUNT(*) FROM org_requests WHERE created_by = ? AND substr(created_at, 1, 10) = ?",
                                 (telegram_id, day)).fetchone()[0]
                if mine >= MAX_REQUESTS_PER_USER_DAY:
                    raise AskError(f"не больше {MAX_REQUESTS_PER_USER_DAY} запросов в день — продолжим завтра")
                request_id = c.execute(
                    "INSERT INTO org_requests (lot_id, car_key, to_email, to_name, questions, status, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
                    (str(lot_id), lot.get("car"), info["email"], info["name"], json.dumps(keys), telegram_id, now_iso)).lastrowid
            c.execute("INSERT OR IGNORE INTO org_request_waiters (request_id, telegram_id, created_at) VALUES (?, ?, ?)",
                      (request_id, telegram_id, now_iso))
    db.add_favorite(telegram_id, str(lot_id), lot.get("car"), now_iso)
    return state_for(telegram_id, lot_id, now)


# ---------- отправка ----------

def _working_time(now):
    local = now.astimezone(lots.MSK)
    return local.weekday() < 5 and SEND_FROM_HOUR <= local.hour < SEND_TO_HOUR


def next_send_time(now):
    """Когда уйдёт письмо из очереди: сейчас (рабочее время или тестовый режим) или в SEND_FROM_HOUR ближайшего
    буднего дня (ночью и в выходные организаторам не пишем: письмо в три часа ночи выглядит как рассылка робота)."""
    if test_to() or _working_time(now):
        return now
    local = now.astimezone(lots.MSK)
    day = local.date() + datetime.timedelta(days=0 if local.hour < SEND_FROM_HOUR else 1)
    while day.weekday() >= 5:
        day += datetime.timedelta(days=1)
    return datetime.datetime(day.year, day.month, day.day, SEND_FROM_HOUR, tzinfo=lots.MSK)


def _workdays_between(start, end):
    days, d = 0, start.astimezone(lots.MSK).date()
    while d < end.astimezone(lots.MSK).date():
        d += datetime.timedelta(days=1)
        days += d.weekday() < 5
    return days


def _letters_today(to_email, now):
    return conn().execute("SELECT COUNT(*) FROM org_letters WHERE to_email = ? AND substr(sent_at, 1, 10) = ?",
                          (to_email, _iso(now)[:10])).fetchone()[0]


def send_pass(now=None, send=mailer.send):
    """Письма организаторам: новые запросы (по адресу - одним письмом) и напоминания. -> {"letters", "reminders"}."""
    now = now or _now()
    st = {"letters": 0, "reminders": 0, "waiting_limit": 0}
    if not test_to() and not _working_time(now):
        return st
    c = conn()
    queued = c.execute("SELECT * FROM org_requests WHERE status = 'queued' ORDER BY id").fetchall()
    by_email = {}
    for r in queued:
        by_email.setdefault(r["to_email"], []).append(r)
    for to_email, rows in by_email.items():
        if _letters_today(to_email, now) >= MAX_LETTERS_PER_ADDRESS_DAY:
            st["waiting_limit"] += len(rows)
            continue
        rows = rows[:MAX_LOTS_PER_LETTER]
        items = [(lots.get(r["lot_id"]), contact(r["lot_id"]) or {}, json.loads(r["questions"])) for r in rows]
        subject, text = letter_text(rows[0]["to_name"], items)
        token = secrets.token_hex(5)
        message_id = _send_letter(to_email, subject, text, token, send=send)
        if not message_id:
            continue  # SMTP не ответил - попробуем в следующий проход
        _record_letter(token, message_id, to_email, subject, [r["id"] for r in rows], "request", now)
        with db._lock:
            with c:
                c.executemany("UPDATE org_requests SET status = 'sent', letter = ?, sent_at = ? WHERE id = ?",
                              [(token, _iso(now), r["id"]) for r in rows])
        st["letters"] += 1
    due = c.execute("SELECT r.*, l.message_id, l.subject FROM org_requests r JOIN org_letters l ON l.token = r.letter "
                    "WHERE r.status = 'sent' AND r.reminded_at IS NULL").fetchall() if REMINDERS else []
    for r in due:
        sent = _dt(r["sent_at"])
        if sent is None or _workdays_between(sent, now) < REMIND_WORKDAYS:
            continue
        if _letters_today(r["to_email"], now) >= MAX_LETTERS_PER_ADDRESS_DAY:
            continue
        lot = lots.get(r["lot_id"])
        if lot is None or (lots.current_state(lot, now)["deadline"] or now) <= now:
            _mark(r["id"], reminded_at=_iso(now))  # торги прошли - напоминать незачем
            continue
        text = reminder_text(r["to_name"], [(lot, contact(r["lot_id"]) or {}, json.loads(r["questions"]))])
        subject = r["subject"] if (r["subject"] or "").startswith("Re:") else f"Re: {r['subject']}"
        message_id = _send_letter(r["to_email"], subject, text, r["letter"], in_reply_to=r["message_id"], send=send)
        if message_id:
            _record_letter(secrets.token_hex(5), message_id, r["to_email"], subject, [r["id"]], "reminder", now)
            _mark(r["id"], reminded_at=_iso(now))
            st["reminders"] += 1
    return st


def _record_letter(token, message_id, to_email, subject, ids, kind, now):
    with db._lock:
        c = conn()
        with c:
            c.execute("INSERT INTO org_letters (token, message_id, to_email, subject, request_ids, kind, sent_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)", (token, message_id, to_email, subject, json.dumps(ids), kind, _iso(now)))


def _mark(request_id, **fields):
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db._lock:
        c = conn()
        with c:
            c.execute(f"UPDATE org_requests SET {sets} WHERE id = ?", (*fields.values(), request_id))


# ---------- ответ ----------

_QUOTE_START = re.compile(
    r"^\s*(>|-{2,}\s*(Original Message|Исходное сообщение|Пересылаемое сообщение)|-{4,}\s*$|_{4,}\s*$|"
    r"(От|From|Отправлено|Sent|Кому|To|Тема|Subject|Дата|Date):\s|"
    r".{0,120}(писал|написал|написала|wrote)\s*\(?а?\)?:\s*$|"
    r".{0,160}<[^<>\s]+@[^<>\s]+>\s*:\s*$)", re.I)
# ^ mail.ru, Gmail: «чт, 5 нояб. 2026 г. в 18:00, Алина <a@b>:»; Яндекс: строка из дефисов, потом «Кому: …», «Тема: …»;
#   Outlook: строка из подчёркиваний, потом «От: …»


def clean_answer(text):
    """Текст ответа без цитаты нашего письма и без лишних пустых строк."""
    out = []
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        if _QUOTE_START.match(line):
            break
        out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _html_to_text(value):
    value = re.sub(r"(?is)<(script|style).*?</\1>", "", value)
    value = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", value)
    return html_mod.unescape(re.sub(r"<[^>]+>", "", value))


def _norm_subject(value):
    """Тема без «Re:», «Fwd:», старой пометки «[тест -> ...]» и лишних пробелов - для сравнения ответа с письмом."""
    s = re.sub(r"\[тест -> [^\]]*\]", "", str(value or ""), flags=re.I)
    while True:
        new = re.sub(r"^\s*(re|fwd?|ответ|пересл)\s*(\[\d+\])?\s*:\s*", "", s, flags=re.I)
        if new == s:
            break
        s = new
    return " ".join(s.split()).lower()


def _requests_of_letter(token=None, message_ids=(), sender=None, subject=None):
    """Запросы, на которые отвечает письмо: по коду из плюс-адреса, по заголовкам переписки, иначе - самое
    свежее наше письмо этому отправителю с той же темой (почта, которая теряет заголовки)."""
    c = conn()
    row = c.execute("SELECT request_ids FROM org_letters WHERE token = ?", (token,)).fetchone() if token else None
    for mid in message_ids:
        if row is None:
            row = c.execute("SELECT request_ids FROM org_letters WHERE message_id = ?", (mid,)).fetchone()
    if row is None and sender and subject:
        want = _norm_subject(subject)
        to = test_to() or sender  # в тестовом режиме все письма ушли на тестовый адрес
        for r in c.execute("SELECT request_ids, subject, to_email FROM org_letters ORDER BY sent_at DESC LIMIT 500"):
            if _norm_subject(r["subject"]) == want and (r["to_email"] == sender or test_to() and to == sender):
                row = r
                break
    return json.loads(row[0]) if row else []


CONTENT_MATCH_DAYS = 30  # по содержанию ищем среди наших писем без ответа не старше стольких дней
_CAR_STOP_WORDS = {"автомобиль", "легковой", "транспортное", "средство"}
_LOOKALIKE = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


def _letter_clues(subject):
    """Тема нашего письма («Осмотр имущества Пряхин А. Л. (Skoda Octavia)») -> [(фамилия, {слова машины})]."""
    s = re.sub(r"^\s*Осмотр имущества\s+(должника\s+)?", "", str(subject or ""), flags=re.I)
    out = []
    for part in s.split(";"):
        m = re.match(r"\s*(.*?)\s*\(([^)]*)\)\s*$", part)
        if not m:
            continue
        first = (m.group(1).split() or [""])[0]
        surname = first.lower() if re.fullmatch(r"[А-ЯЁ][а-яё-]{2,}", first) else ""
        words = {w.lower() for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9-]{3,}", m.group(2))} - _CAR_STOP_WORDS
        out.append((surname, words))
    return out


def _match_by_content(subject, text, now=None):
    """Запросы, на которые отвечает письмо без заголовков переписки и с другого адреса: VIN машины из запроса в теме
    или тексте, или фамилия должника вместе со словом марки/модели из темы нашего письма. Ровно одно наше письмо без
    ответа - его запросы, иначе [] (лучше спросить администратора, чем показать чужой ответ)."""
    hay = f"{subject or ''}\n{text or ''}"
    vin_hay = hay.upper().translate(_LOOKALIKE)
    words = set(re.findall(r"[a-zа-яё0-9-]+", hay.lower()))
    since = _iso((now or _now()) - datetime.timedelta(days=CONTENT_MATCH_DAYS))
    c = conn()
    found = []
    for letter in c.execute("SELECT subject, request_ids FROM org_letters WHERE kind = 'request' AND sent_at >= ? "
                            "ORDER BY sent_at DESC", (since,)).fetchall():
        ids = [int(i) for i in json.loads(letter["request_ids"] or "[]")]
        waiting = [r["id"] for r in c.execute(
            f"SELECT id FROM org_requests WHERE status = 'sent' AND id IN ({','.join('?' for _ in ids) or 'NULL'})",
            tuple(ids))]
        if not waiting:
            continue
        vins = []
        for rid in waiting:
            r = c.execute("SELECT lot_id FROM org_requests WHERE id = ?", (rid,)).fetchone()
            lot = lots.get(r["lot_id"]) if r else None
            if lot and len(str(lot.get("vin") or "")) == 17:
                vins.append(str(lot["vin"]).upper())
        by_vin = any(v in vin_hay for v in vins)
        by_name = any(surname and surname in words and car & words for surname, car in _letter_clues(letter["subject"]))
        if by_vin or by_name:
            found.append(waiting)
    return found[0] if len(found) == 1 else []


def _docx_text(data):
    """Текст документа Word (.docx): абзацы word/document.xml."""
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    paras = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        line = "".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", p))
        if line.strip():
            paras.append(html_mod.unescape(line.strip()))
    return "\n".join(paras)


def _attachments(msg):
    """Вложения ответа -> (фото [{full, thumb}], [(имя файла, текст)]). Фото - картинки, PDF и они же в ZIP; текст -
    документы .docx (у Skoda Octavia 16.11.2026 - «Техническое описание.docx» и фото в «Автомобиль.zip»)."""
    import io
    import zipfile
    photos, texts = [], []

    def add_photos(data):
        for jpg in docphotos.images_from_file(data or b""):
            photos.append(docphotos.save(jpg))

    for part in msg.iter_attachments():
        ctype, name = part.get_content_type(), part.get_filename() or ""
        data = part.get_payload(decode=True) or b""
        try:
            if ctype.startswith("image/") or ctype == "application/pdf":
                add_photos(data)
            elif name.lower().endswith(".docx") or "wordprocessingml" in ctype:
                text = _docx_text(data)
                if text:
                    texts.append((name, text))
            elif name.lower().endswith(".zip") or ctype in ("application/zip", "application/x-zip-compressed"):
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    for info in z.infolist()[:60]:
                        low = info.filename.lower()
                        if info.file_size > 25 * 1024 * 1024 or len(photos) >= MAX_ANSWER_PHOTOS:
                            continue
                        if low.endswith((".jpg", ".jpeg", ".png", ".webp", ".pdf")):
                            add_photos(z.read(info))
                        elif low.endswith(".docx"):
                            text = _docx_text(z.read(info))
                            if text:
                                texts.append((info.filename.rsplit("/", 1)[-1], text))
        except Exception as e:  # noqa: BLE001 - вложение не разобралось - ответ всё равно сохраним
            print(f"[запросы организатору] вложение «{name}» не разобралось: {type(e).__name__}: {e}", flush=True)
    return photos, texts


def _tell_unknown(msg, text, send=None):
    """Письмо в ящик ответов, которое не привязалось ни к одному запросу, - администратору: вдруг это ответ."""
    chat = watchdog.admin_chat_id()
    lines = []
    for r in conn().execute("SELECT id, lot_id, to_email FROM org_requests WHERE status = 'sent' "
                            "ORDER BY id DESC LIMIT 10").fetchall():
        lot = lots.get(r["lot_id"])
        lines.append(f"№{r['id']} - {car_line(lot, {}) if lot else r['lot_id']} ({r['to_email']})")
    mid = (msg.get("Message-ID") or "").strip()
    out = (f"В ящик ответов пришло письмо, которое не привязалось ни к одному запросу организатору.\n"
           f"От: {msg.get('From')}\nТема: {msg.get('Subject')}\n\n{clean_answer(text)[:1500]}\n\n"
           + ("Ждут ответа:\n" + "\n".join(lines) + "\n\n" if lines else "")
           + f"Если это ответ - привязать на сервере: python -m app.org_requests reread '{mid}' <номер запроса>")
    if not chat:
        print(f"[запросы организатору] {out}", flush=True)
        return
    try:
        (send or watchdog._send)(chat, out)
    except telegram.TelegramError as e:
        print(f"[запросы организатору] администратору не отправилось: {e}", flush=True)


def save_answer(request_ids, text, photos, sender, now=None, send_admin=None):
    """Ответ организатора -> запросы письма (answered); модерация - ссылка администратору, иначе публикация."""
    now = now or _now()
    text = clean_answer(text)
    for rid in request_ids:
        _mark(rid, status="answered", answer_text=text, answer_photos=json.dumps(photos[:MAX_ANSWER_PHOTOS]),
              answer_from=sender, answered_at=_iso(now))
        if moderate():
            _tell_admin(rid, text, photos, send_admin)
        else:
            publish(rid, now)


def _tell_admin(request_id, text, photos, send=None):
    chat = watchdog.admin_chat_id()
    if not chat:
        print(f"[запросы организатору] ответ на запрос {request_id} ждёт публикации (нет HONESTLOT_ADMIN_CHAT_ID)", flush=True)
        return
    r = conn().execute("SELECT lot_id FROM org_requests WHERE id = ?", (request_id,)).fetchone()
    lot = lots.get(r["lot_id"]) if r else None
    link = f"{billing.site_url()}/api/org-requests/{request_id}/publish?sig={notify._sign('org', request_id)}"
    msg = (f"Ответ организатора по лоту {r['lot_id'] if r else '?'} ({car_line(lot, {}) if lot else ''}), фото: "
           f"{len(photos)}.\n\n{text[:3000]}\n\nОпубликовать на экране лота и сообщить ожидающим:\n{link}")
    try:
        (send or watchdog._send)(chat, msg)
    except telegram.TelegramError as e:
        print(f"[запросы организатору] администратору не отправилось: {e}", flush=True)


def check_sig(request_id, sig):
    return bool(sig) and secrets.compare_digest(sig, notify._sign("org", request_id))


def purge(request_ids):
    """Удалить запросы целиком: сами запросы, кто ждёт ответа, записи писем (письмо на несколько запросов - если все
    они удаляются). Для тестовых запросов перед боевым режимом (12.11.2026): опубликованный тестовый ответ иначе
    видели бы пользователи на экране лота, а запрос без ответа 14 дней не давал бы спросить по лоту по-настоящему.
    Фото ответов остаются в docphotos (на них больше ничто не ссылается). -> {"requests", "waiters", "letters"}."""
    ids = {int(i) for i in request_ids}
    out = {"requests": 0, "waiters": 0, "letters": 0}
    if not ids:
        return out
    marks = ",".join("?" for _ in ids)
    with db._lock:
        c = conn()
        with c:
            letters = [r["token"] for r in c.execute("SELECT token, request_ids FROM org_letters")
                       if set(json.loads(r["request_ids"] or "[]")) <= ids and json.loads(r["request_ids"] or "[]")]
            out["waiters"] = c.execute(f"DELETE FROM org_request_waiters WHERE request_id IN ({marks})", tuple(ids)).rowcount
            out["requests"] = c.execute(f"DELETE FROM org_requests WHERE id IN ({marks})", tuple(ids)).rowcount
            out["letters"] = c.executemany("DELETE FROM org_letters WHERE token = ?", [(t,) for t in letters]).rowcount
    lots.invalidate()
    return out


def publish(request_id, now=None, send=None):
    """Ответ - на экран лота, ожидающим - сообщение в бот. -> сколько сообщений ушло (None - нет такого ответа)."""
    now = now or _now()
    r = conn().execute("SELECT * FROM org_requests WHERE id = ?", (request_id,)).fetchone()
    if r is None or r["answer_text"] is None:
        return None
    if not r["published_at"]:
        _mark(request_id, published_at=_iso(now))
    lots.invalidate()  # фото из ответа - в галерею лота без своих фото
    lot = lots.get(r["lot_id"])
    sent = 0
    for w in conn().execute("SELECT telegram_id FROM org_request_waiters WHERE request_id = ? AND notified_at IS NULL",
                            (request_id,)).fetchall():
        tid = w[0]
        if not notify.settings(tid)["tg"]:
            continue
        name = car_line(lot, {}) if lot else "лоту"
        if can_ask(tid):
            text = f"Организатор ответил по {name}:\n\n«{clean_answer(r['answer_text'])[:300]}»"
        else:  # Pro кончился, пока ждал: текст ответа (телефон) - только с Pro, как на экране лота (12.11.2026)
            text = f"Организатор ответил по {name}. Ответ — на экране лота, в подписке Pro."
        try:
            (send or notify._send_tg)(tid, text, "Открыть лот", notify.app_link(lot=r["lot_id"]))
        except telegram.TelegramError as e:
            print(f"[запросы организатору] не отправилось {tid}: {e}", flush=True)
            continue
        with db._lock:
            c = conn()
            with c:
                c.execute("UPDATE org_request_waiters SET notified_at = ? WHERE request_id = ? AND telegram_id = ?",
                          (_iso(now), request_id, tid))
        sent += 1
    return sent


def answer_photos_by_lot():
    """{лот: [{full, thumb}]} - фото из опубликованных ответов (lots._photo_sets: лоту без своих фото)."""
    try:
        rows = conn().execute("SELECT lot_id, answer_photos FROM org_requests WHERE published_at IS NOT NULL "
                              "AND answer_photos IS NOT NULL AND answer_photos != '[]' ORDER BY id").fetchall()
    except Exception:  # noqa: BLE001
        return {}
    return {r[0]: json.loads(r[1]) for r in rows}


def _is_auto(msg):
    auto = (msg.get("Auto-Submitted") or "no").lower()
    subject = (msg.get("Subject") or "").lower()
    return auto != "no" or msg.get("X-Autoreply") or msg.get("X-Autorespond") or \
        subject.startswith(("автоответ", "auto:", "automatic reply", "out of office", "нет на месте"))


def _is_bounce(msg):
    sender = parseaddr(msg.get("From") or "")[1].lower()
    return sender.startswith(("mailer-daemon", "postmaster")) or (msg.get_content_type() == "multipart/report")


def _body_text(msg):
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    text = body.get_content()
    return _html_to_text(text) if body.get_content_type() == "text/html" else text


def handle_message(raw, now=None, send_admin=None, request_ids=None):
    """Письмо из ящика ответов -> что с ним сделали (answered / auto / bounce / unknown). request_ids - привязать к
    этим запросам без поиска (reread вручную)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    to = " ".join(str(msg.get(h) or "") for h in ("To", "Delivered-To", "X-Original-To", "Cc"))
    m = re.search(r"\+([0-9a-f]{10})@", to)
    refs = re.findall(r"<[^>]+>", f"{msg.get('In-Reply-To') or ''} {msg.get('References') or ''}")
    sender = parseaddr(msg.get("From") or "")[1].lower()
    ids = list(request_ids or []) or _requests_of_letter(m.group(1) if m else None, refs, sender, msg.get("Subject"))
    text = _body_text(msg)
    service = _is_bounce(msg) or _is_auto(msg)
    if not ids and not service:
        ids = _match_by_content(msg.get("Subject"), text, now)
    if not ids:
        if not service:
            _tell_unknown(msg, text, send_admin)
        return "unknown"
    if _is_bounce(msg):
        for rid in ids:
            _mark(rid, status="bounced")
        return "bounce"
    if _is_auto(msg):
        return "auto"
    photos, texts = _attachments(msg)
    text = clean_answer(text)
    seen = set()
    for name, extra in texts:
        if extra in seen:  # тот же документ и отдельно, и в ZIP (Skoda Octavia, 16.11.2026)
            continue
        seen.add(extra)
        text += f"\n\nИз вложения «{name}»:\n{extra[:3000]}"
    save_answer(ids, text, photos, parseaddr(msg.get("From") or "")[1], now, send_admin)
    return "answered"


def reread(message_id, request_ids=None, now=None):
    """Письмо ящика ответов по Message-ID - разобрать снова (уже прочитанное: непривязанный ответ). request_ids -
    привязать к этим запросам. -> что сделали, или None - письма нет."""
    box = imaplib.IMAP4_SSL(os.environ["HONESTLOT_ORG_IMAP_HOST"], 993, timeout=60)
    try:
        box.login(os.environ["HONESTLOT_ORG_IMAP_USER"], os.environ["HONESTLOT_ORG_IMAP_PASSWORD"])
        box.select("INBOX", readonly=True)
        _, data = box.search(None, "HEADER", "Message-ID", message_id.strip())
        nums = (data[0] or b"").split()
        if not nums:
            return None
        _, parts = box.fetch(nums[-1], "(BODY.PEEK[])")
        raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass
    return handle_message(raw, now, request_ids=request_ids)


def imap_configured():
    return all(os.environ.get(k) for k in ("HONESTLOT_ORG_IMAP_HOST", "HONESTLOT_ORG_IMAP_USER", "HONESTLOT_ORG_IMAP_PASSWORD"))


def imap_pass(now=None):
    """Непрочитанные письма ящика ответов. -> {вид: число}."""
    st = {}
    if not imap_configured():
        return st
    box = imaplib.IMAP4_SSL(os.environ["HONESTLOT_ORG_IMAP_HOST"], 993, timeout=60)
    try:
        box.login(os.environ["HONESTLOT_ORG_IMAP_USER"], os.environ["HONESTLOT_ORG_IMAP_PASSWORD"])
        box.select("INBOX")
        _, data = box.search(None, "UNSEEN")
        for num in (data[0] or b"").split():
            _, parts = box.fetch(num, "(RFC822)")  # помечает прочитанным
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            try:
                kind = handle_message(raw, now)
            except Exception as e:  # noqa: BLE001 - одно кривое письмо не должно стопорить остальные
                kind = "error"
                print(f"[запросы организатору] письмо не разобралось: {type(e).__name__}: {e}", flush=True)
            st[kind] = st.get(kind, 0) + 1
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass
    return st


# ---------- поток ----------

def run_pass(now=None):
    with _pass_lock:
        out = {"send": send_pass(now)}
        try:
            out["imap"] = imap_pass(now)
        except (OSError, imaplib.IMAP4.error) as e:
            out["imap"] = {"error": str(e)[:200]}
        return out


def _loop():
    while True:
        try:
            out = run_pass()
            if out["send"]["letters"] or out["send"]["reminders"] or out.get("imap"):
                print(f"[запросы организатору] {out}", flush=True)
        except Exception as e:  # noqa: BLE001 - поток не должен умирать
            print(f"[запросы организатору] проход упал: {type(e).__name__}: {e}", flush=True)
        time.sleep(PASS_MINUTES * 60)


def start():
    if enabled():
        conn()
        threading.Thread(target=_loop, name="org-requests", daemon=True).start()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        for r in conn().execute("SELECT id, lot_id, to_email, status, created_at, sent_at, answered_at, published_at "
                                "FROM org_requests ORDER BY id DESC LIMIT 30"):
            print(dict(r))
    elif cmd == "send":
        print(send_pass())
    elif cmd == "imap":
        print(imap_pass())
    elif cmd == "answer":  # ответ вручную (проверка или ответ пришёл не в тот ящик): answer <id> <текст> [фото...]
        rid, text = int(sys.argv[2]), sys.argv[3]
        photos = []
        for path in sys.argv[4:]:
            with open(path, "rb") as f:
                photos += [docphotos.save(j) for j in docphotos.images_from_file(f.read())]
        save_answer([rid], text, photos, "вручную")
        print(conn().execute("SELECT status, published_at FROM org_requests WHERE id = ?", (rid,)).fetchone()[:])
    elif cmd == "reread":  # reread <Message-ID> [<номер запроса>...]: разобрать письмо ящика снова / привязать вручную
        print(reread(sys.argv[2], [int(x) for x in sys.argv[3:] if x.isdigit()] or None))
    elif cmd == "publish":
        print("сообщений ожидающим:", publish(int(sys.argv[2])))
    elif cmd == "purge":  # purge <id> [<id>...] [--yes]: без --yes только показывает, что удалится
        ids = [int(x) for x in sys.argv[2:] if x.isdigit()]
        for r in conn().execute(f"SELECT id, lot_id, status, created_at, answered_at FROM org_requests WHERE id IN "
                                f"({','.join('?' for _ in ids) or 'NULL'})", tuple(ids)):
            print("удалится:", dict(r))
        print(purge(ids) if "--yes" in sys.argv else "ничего не удалено: добавьте --yes")
    else:
        sys.exit(__doc__)
