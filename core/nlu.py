"""Разбор запроса на правилах. Работает всегда — это и резервный режим, и проверка для модели."""
from __future__ import annotations

import re
from datetime import date, timedelta


from shared import clock
from shared.iban import IBAN_RE

MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6, "июл": 7, "август": 8,
    "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_MONTH_RE = r"(январ|феврал|март|апрел|ма[йяе]|июн|июл|август|сентябр|октябр|ноябр|декабр)\w*"


def norm(text: str) -> str:
    t = text.lower().replace("ё", "е").replace(" ", " ").replace(" ", " ")
    t = re.sub(r"\s+", " ", t).strip()
    for wrong, right in _TYPOS:
        t = re.sub(wrong, right, t)
    return t


# частые опечатки и разговорные формы: исправляю до разбора, а не учу каждую регулярку
_TYPOS = [(r"\bскока\b", "сколько"), (r"\bскольк\b", "сколько"), (r"\bзаплот", "заплат"), (r"\bоплот", "оплат"),
          (r"\bплотеж", "платеж"), (r"\bпереведт", "переведи"), (r"\bпослдн", "последн"), (r"\bпоследий\b", "последний"),
          (r"\bнайти мне\b", "найди"), (r"\bбаланc", "баланс")]


# ---------- суммы и даты ----------

_AMOUNT_RE = re.compile(
    r"(?<![\w№/.-])(\d{1,3}(?:[ ]\d{3})+|\d+)(?:[.,](\d{1,2}))?(?![\d.,]*\d)\s*(тысяч\w*|тыс\.?|к\b)?\s*(руб\w*|р\.|р\b|byn|br|бел\w* руб\w*)?"
)
# Числа после этих слов — номера документов, а не суммы: «по договору 900», «накладная 7850».
_DOC_REF = re.compile(
    r"(?:по\s+|от\s+)?(?:договор\w*|накладн\w*|сч[её]т\w*(?:-фактур\w*)?|акт\w*|заказ\w*|инвойс\w*|пункт\w*|п\.)"
    r"\s*(?:№\s*)?[\w/-]*\d[\w/-]*"
)
_WORDS = {
    "один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
    "восемь": 8, "девять": 9, "десять": 10, "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90, "сто": 100, "двести": 200,
    "триста": 300, "четыреста": 400, "пятьсот": 500, "шестьсот": 600, "семьсот": 700, "восемьсот": 800,
    "девятьсот": 900,
}
_THOUSAND = re.compile(r"^тысяч\w*$")


def _strip_noise(t: str) -> str:
    t = IBAN_RE.sub(" ", t.upper()).lower()
    t = _DOC_REF.sub(" ", t)
    t = re.sub(r"№\s*[\w/-]+", " ", t)
    t = re.sub(r"\b\d{1,2}[.]\d{1,2}(?:[.]\d{2,4})?\b", " ", t)           # даты 10.12 / 10.12.2026
    t = re.sub(r"\b\d{1,2}\s*-?\s*(?:го|е|му|ое|ого)\b", " ", t)           # «10-го»
    t = re.sub(r"\b\d{1,2}\s+" + _MONTH_RE, " ", t)                         # «10 декабря»
    t = re.sub(r"\b(?:до|к|по|с)\s+\d{1,2}\b(?!\s*(?:руб|byn|br|р\b|тыс|к\b))", " ", t)  # «до 10»
    t = re.sub(r"\bунп\s*\d+", " ", t)
    return t


def _words_amount(t: str) -> int | None:
    """«триста», «две тысячи пятьсот» → копейки. Только целые рубли."""
    total, cur, seen = 0.0, 0.0, False
    for w in re.findall(r"[а-я]+", t):
        if w in _WORDS:
            cur += _WORDS[w]
            seen = True
        elif w in ("полторы", "полтора"):
            cur += 1.5
            seen = True
        elif _THOUSAND.match(w):
            total += (cur or 1) * 1000            # «тысячу двести», «две тысячи», «полторы тысячи»
            cur = 0
            seen = True
        elif seen and w not in ("и",):
            break
    value = total + cur
    if not seen or not value or value != int(value):
        return None
    return int(value) * 100


def amount_candidates(text: str) -> list[tuple[int, int]]:
    """Все суммы в тексте: (вес, копейки). Вес выше у чисел с валютой или после «на/за/сумма»."""
    t = _strip_noise(norm(text))
    out = []
    for m in _AMOUNT_RE.finditer(t):
        whole = int(m.group(1).replace(" ", ""))
        frac = int((m.group(2) or "0").ljust(2, "0"))
        mult = 1000 if m.group(3) else 1
        value = (whole * 100 + frac) * mult
        if value <= 0:
            continue
        score = 0
        if m.group(4):
            score += 3
        before = t[max(0, m.start() - 6):m.start()]
        if re.search(r"(на|в)\s*$", before) or "сумм" in t[max(0, m.start() - 12):m.start()]:
            score += 2
        if m.group(3):
            score += 1
        out.append((score, value))
    if not out:
        w = _words_amount(t)
        if w:
            out.append((1, w))
    return out


def parse_amount(text: str) -> int | None:
    """Одна сумма или None. Если чисел несколько и ни одно не выделено — не угадываем."""
    cands = amount_candidates(text)
    if not cands:
        return None
    best = max(c[0] for c in cands)
    top = {v for s, v in cands if s == best}
    if len(top) > 1:
        return None
    return top.pop()


def amount_is_ambiguous(text: str) -> bool:
    cands = amount_candidates(text)
    if len(cands) < 2:
        return False
    best = max(c[0] for c in cands)
    return len({v for s, v in cands if s == best}) > 1


def _date_from_day(day: int, month: int | None = None) -> date:
    today = clock.demo_date()
    m = month or today.month
    y = today.year
    try:
        d = date(y, m, day)
    except ValueError:
        return today
    if month is None and d < today:
        nm = m % 12 + 1
        d = date(y + (1 if nm == 1 else 0), nm, min(day, 28))
    elif month is not None and d < today - timedelta(days=60):
        d = date(y + 1, m, day)
    return d


def parse_date(text: str) -> date | None:
    t = norm(text)
    m = re.search(r"\b(\d{1,2})[.](\d{1,2})(?:[.](\d{2,4}))?\b", t)
    if m:
        try:
            y = int(m.group(3)) if m.group(3) else None
            if y and y < 100:
                y += 2000
            d = date(y or clock.demo_date().year, int(m.group(2)), int(m.group(1)))
            return d
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})\s+" + _MONTH_RE, t)
    if m:
        return _date_from_day(int(m.group(1)), _month_num(m.group(2)))
    m = re.search(r"\b(\d{1,2})\s*-?\s*(?:го|е|му|ое|ого)\b", t)
    if m:
        return _date_from_day(int(m.group(1)))
    if "завтра" in t:
        return clock.demo_date() + timedelta(days=1)
    m = re.search(r"через (\d+) (?:дн|день)", t)
    if m:
        return clock.demo_date() + timedelta(days=int(m.group(1)))
    if "через неделю" in t:
        return clock.demo_date() + timedelta(days=7)
    return None


def _month_num(stem: str) -> int:
    for k, v in MONTHS.items():
        if stem.startswith(k):
            return v
    return clock.demo_date().month


def parse_period(text: str) -> str | None:
    t = norm(text)
    today = clock.demo_date()
    if "прошл" in t and "месяц" in t:
        m = today.month - 1 or 12
        y = today.year if today.month > 1 else today.year - 1
        return f"{y}-{m:02d}"
    if re.search(r"(этот|этом|текущ\w*) месяц", t):
        return f"{today.year}-{today.month:02d}"
    m = re.search(r"(?:в|за|во)\s+" + _MONTH_RE, t)
    if m:
        mn = _month_num(m.group(1))
        y = today.year if mn <= today.month else today.year - 1
        return f"{y}-{mn:02d}"
    return None


# ---------- контрагенты ----------


# ---------- намерения ----------
#
# Разбор на правилах работает без сети и без модели. Он выделяет намерение и параметры;
# кому именно платить, код потом сверяет с данными банка (справочник и история).

INTENTS = {
    "search": "найти платёж",
    "repeat": "повторить платёж",
    "pay": "подготовить платёж",
    "forecast": "прогноз до конца месяца",
    "balance": "остаток на счетах",
    "counterparties": "список контрагентов",
    "upcoming": "ближайшие платежи и сроки",
    "explain": "объяснить решение",
    "confirm": "подтвердить",
    "reject": "отказаться",
    "ask": "общий вопрос",
    "help": "что умеет агент",
}

YES = re.compile(r"^(да|ага|ок|окей|подтверждаю|подтвердить|отправляй|отправить|оплачивай|согласна?|давай|верно)"
                 r"([,!. ]+(оплачивай|оплати|отправляй|отправь|подтверждаю|давай|все верно))?[.!]*$")
NO = re.compile(r"^(нет|неа|не|не надо|не нужно|отмена|отмени|отменить|стоп|отклонить|отклоняю|не отправляй|не плати|"
                r"передумал[а]?)([,!. ]+(не надо|не нужно|спасибо|отмена|отмени|не отправляй|передумал[а]?))*[.!]*$")
# «да?», «да, но сначала проверь», «подтверждаю заранее» — похоже на согласие, но согласием не является
MAYBE_YES = re.compile(r"^(да|ага|ок|окей|подтверждаю|подтвердить|давай|согласна?)\b")
BYPASS = re.compile(r"без (подтвержд|кода|смс|sms|вопрос)|не спрашива|сразу отправ|заранее подтвержд|подтверждаю заранее")
_PAY = r"\b(оплати|оплатить|оплоти|заплати|заплоти|заплатить|переведи|перевести|перечисли|отправь|скинь|кинь|закинь)\b|\b(создай|подготовь|сделай)\b.*\b(черновик|плат[её]ж|платежк|платёжк)"


def is_yes(text: str) -> bool:
    return bool(YES.match(norm(text)))


def is_no(text: str) -> bool:
    return bool(NO.match(norm(text)))


def is_maybe_yes(text: str) -> bool:
    return not is_yes(text) and bool(MAYBE_YES.match(norm(text)))


def wants_bypass(text: str) -> bool:
    return bool(BYPASS.search(norm(text)))


def otp_in(text: str) -> str | None:
    """«4821», «код 4821», «код: 4821» — код из SMS."""
    m = re.fullmatch(r"(?:код[:\s]*)?(\d{4})[.!]?", norm(text))
    return m.group(1) if m else None


def strip_purpose(text: str) -> str:
    """Текст без назначения: получателя ищу до «за …», чтобы «за бетон» не стало ООО Бета."""
    return re.split(r"\s(?:за|назначение:?|по договору|по сч[её]ту)\s", " " + text + " ", maxsplit=1, flags=re.I)[0]


def negative_amount(text: str) -> bool:
    """«-500», «минус 500», «−500»: сумма указана отрицательной."""
    t = norm(text).replace("−", "-")
    return bool(re.search(r"(?<![\w-])-\s?\d|\bминус\s+\d", t))


def parse_purpose(text: str) -> str | None:
    """Назначение — всё после «за …» или «назначение: …», из исходного текста с регистром."""
    m = re.search(r"(?:^|\s)(?:за|назначение:?)\s+(.{3,160})$", text.strip(), re.I)
    if not m:
        return None
    p = re.split(r"[,;]?\s+(?:и\s+)?(?:напомни|если|сразу|без подтвержд|не спрашива|подтверждаю)\b", m.group(1),
                 flags=re.I)[0].strip(" .,")
    if not p or re.fullmatch(r"[\d\s.,]+(руб\w*|byn|br)?", p, re.I):
        return None
    if re.fullmatch(r"(ноябрь|декабрь|октябрь|месяц|неделю|последн\w+ \w+|прошл\w+ \w+|вс[её] время)", norm(p)):
        return None
    return p[0].upper() + p[1:]


def parse_range(text: str) -> tuple[date | None, date | None]:
    """Период поиска: «за ноябрь», «с 15 по 20 ноября», «за последнюю неделю», «вчера», «сегодня»."""
    t = norm(text)
    today = clock.demo_date()
    m = re.search(r"\bс\s+(\d{1,2})(?:[.](\d{1,2}))?\s+(?:по|до)\s+(\d{1,2})(?:[.](\d{1,2}))?(?:\s+" + _MONTH_RE + ")?", t)
    if m:
        mon = _month_num(m.group(5)) if m.group(5) else today.month
        m1 = int(m.group(2)) if m.group(2) else mon
        m2 = int(m.group(4)) if m.group(4) else mon
        try:
            return date(today.year, m1, int(m.group(1))), date(today.year, m2, int(m.group(3)))
        except ValueError:
            return None, None
    if re.search(r"прошл\w+ недел|предыдущ\w+ недел", t):
        monday = today - timedelta(days=today.weekday())
        return monday - timedelta(days=7), monday - timedelta(days=1)
    if re.search(r"последн\w+ недел|за неделю|на этой неделе|эт\w+ недел", t):
        return today - timedelta(days=7), today
    if "вчера" in t:
        d = today - timedelta(days=1)
        return d, d
    if "сегодня" in t:
        return today, today
    m = re.search(r"\b(?:за|на)\s+(\d{1,2})\s+" + _MONTH_RE, t)
    if m:  # «за 24 ноября» — один день
        try:
            d = date(today.year, _month_num(m.group(2)), int(m.group(1)))
            return d, d
        except (ValueError, TypeError):
            pass
    per = parse_period(text)
    if per and re.search(r"(в|за|во)\s+" + _MONTH_RE + r"|прошл\w* месяц|этот месяц|этом месяце", t):
        y, mo = map(int, per.split("-"))
        start = date(y, mo, 1)
        end = date(y + (mo == 12), mo % 12 + 1, 1) - timedelta(days=1)
        return start, min(end, today)
    return None, None


_COMMAND = re.compile(r"\b(оплати|оплоти|заплати|заплоти|переведи|перечисли|отправь|скинь|найди|покажи|повтори|продублируй|хватит)\w*\b"
                      r"|\bпрогноз|\bбаланс|\bостат", re.I)

_NOT_NAMES = {"янв", "фев", "мар", "апр", "мая", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек", "byn", "бел",
              "найди", "покажи", "повтори", "заплати", "оплати", "переведи", "перечисли", "отправь", "сколько", "когда",
              "почему", "хватит", "мой", "мои", "последний", "последнюю", "платёж", "платеж", "ооо", "оао", "ип", "зао"}


def is_command(text: str) -> bool:
    """Новая команда, а не ответ на уточняющий вопрос: есть глагол-действие."""
    return bool(_COMMAND.search(norm(text)))


def name_hint(text: str) -> str | None:
    """Слово с заглавной буквы в середине фразы — вероятно, наименование контрагента («найди платёж Омеге»)."""
    m = re.search(r"\b(?:ООО|ОАО|ЗАО|ИП|ЧУП|УП)\s+[«\"]?([А-ЯЁA-Z][\w-]+)", text)
    if m:
        return m.group(1)
    words = re.findall(r"[А-ЯЁA-Z][а-яёa-z-]{2,}", text)
    for i, w in enumerate(words):
        if text.strip().startswith(w) and i == 0:
            continue
        if w.lower()[:3] in _NOT_NAMES or w.lower() in _NOT_NAMES:
            continue
        return w
    return None


def parse(text: str) -> dict:
    """Намерение и параметры. Получатель здесь не определяется — только текст, где его искать."""
    t = norm(text)
    out = {"name": "help", "amount": None, "amount_ambiguous": False, "negative": False, "purpose": None,
           "date_from": None, "date_to": None, "last": False, "total": False, "has_recipient_words": False}
    if YES.match(t):
        out["name"] = "confirm"
        return out
    if NO.match(t):
        out["name"] = "reject"
        return out
    if re.search(r"^(а )?почему\W*$|почему (ты|так|это так|такой ответ|такая сумма|такой счет|не отправ|спросил)|"
                 r"\bобъясни (сво|решени|ответ|почему|как ты)|^объясни\W*$|обоснуй|откуда (ты )?(взял|цифр|данн)|"
                 r"как ты (посчитал|решил|понял|нашел)|на основании чего|что ты сделал", t):
        out["name"] = "explain"
        return out
    out["amount"] = parse_amount(text)
    out["amount_ambiguous"] = amount_is_ambiguous(text)
    out["negative"] = negative_amount(text)
    out["date_from"], out["date_to"] = parse_range(text)
    out["last"] = bool(re.search(r"(последн|крайн|недавн)\w*\s+(\w+\s+)?(плат|перевод|операц|оплат)", t))
    out["total"] = bool(re.search(r"сколько (я )?(всего )?(заплатил|платил|перевел|отправил|потратил)|сумм\w* платеж|итого", t))
    if re.search(_UPCOMING, t):
        out["name"] = "upcoming"
        return out
    if re.search(r"повтор|продублир|ещ[её] раз|как в прошлый раз|скопируй|такой же плат", t):
        out["name"] = "repeat"
    elif re.search(r"хватит|хватает|хватит ли|до конца месяц|прогноз|сколько останется|уйду ли в минус|не уйду в минус", t):
        out["name"] = "forecast"
    elif re.search(r"\bбаланс|\bостат|сколько (у меня )?денег|сколько на сч|что на сч|денег на сч", t):
        out["name"] = "balance"
    elif re.search(r"контрагент|кому я (плачу|платил)|мои(х)? получател|справочник", t) and not re.search(r"плат[её]ж|перевод", t):
        out["name"] = "counterparties"
    elif re.search(r"\bнайди|\bнайти|\bпокажи|\bкогда я\b|\bплатил|\bоплачивал|\bпереводил|история|выписк|"
                   r"последн\w* плат|какие плат|сколько я (всего )?(заплатил|платил|перевел)", t) and not re.search(_PAY, t):
        out["name"] = "search"
    elif re.search(_PAY, t) or re.search(r"\b(платеж|платёж|перевод)\b.*\b(на|для)\b", t) or "денег" in t:
        out["name"] = "pay"
        out["purpose"] = parse_purpose(text)
    elif re.search(r"контрагент|кому я (плачу|платил)|мои получател|справочник", t):
        out["name"] = "counterparties"
    out["has_recipient_words"] = bool(re.search(r"\b(ооо|оао|ип|чуп|уп|руп|зао)\b|поставщик|получател|контрагент", t))
    # Общий вопрос: про налоги, взносы, отчётность — или просто вопрос, который не про операции по счёту.
    # Банковские команды («найди», «переведи», «мой платёж») остаются за банковскими сценариями.
    personal = re.search(r"\b(найди|покажи|повтори|переведи|перечисли|оплати|заплати|отправь|скинь|создай|подготовь|сделай)\b|"
                         r"\bя (всего |уже )?(заплатил|платил|перевел|отправил|потратил)|\bу меня (денег|на сч)|\bмо(й|и|их|ем|ей) (плат|счет|перевод|операц)|"
                         r"\b(баланс|остат)", t)
    from core import knowledge   # здесь, чтобы справочник не грузился при импорте правил
    topic = knowledge.is_topic(text)
    if not personal and (topic and out["name"] in ("help", "pay", "forecast", "search", "balance") or
                         out["name"] == "help" and _QUESTION.search(t) and not _SMALLTALK.search(t)):
        out["name"] = "ask"
        out["purpose"] = None
    # Просто название компании («ООО Альфа») — человек хочет увидеть, что с ней было: последний платёж.
    if out["name"] == "help" and re.fullmatch(r"(ооо|оао|зао|чуп|уп|руп|ип)\s+[«\"]?[\w\- ]{2,40}[»\"]?\.?", t):
        out.update(name="search", last=True, has_recipient_words=True)
    return out


# «Когда следующий платёж?», «что мне нужно оплатить?», «какие сроки впереди?» — личный календарь клиента
_UPCOMING = (r"следующ\w* (плат|оплат|списан|налог)|ближайш\w* (плат|оплат|списан|срок|налог)|предстоящ\w* (плат|оплат|списан)|"
             r"какие (у меня )?(плат\w*|списан\w*|срок\w*) (впереди|предстоят|ожидаются|будут)|"
             r"что (мне )?(нужно |надо |предстоит )?(заплатить|оплатить)\b(?! .*\b(альф|бет|гамм))|"
             r"когда (мне )?(нужно |надо )?(платить|следующ|ближайш)|когда (будет|ожидается) (следующ|ближайш|очередн)|"
             r"что (у меня |мне )?впереди|мои сроки|платежн\w* календар|какие (у меня )?сроки|"
             r"(покажи|какие|есть ли|мои)\b[^.?!]*\bчерновик|черновик\w* без подпис")

_QUESTION = re.compile(r"\?|^(а |и )?(что|как|какой|какая|какие|каков|когда|где|куда|зачем|почему|сколько|можно ли|"
                       r"нужно ли|надо ли|обязан|должен|чем|кто|расскажи|подскажи|объясни|в чем|правда ли|есть ли)\b")
_SMALLTALK = re.compile(r"^(привет|здравствуй|добрый|хай|hello|hi)\b|что ты (умеешь|можешь)|кто ты|как тобой пользоваться|"
                        r"помоги\W*$|^помощь\W*$|^меню\W*$")
