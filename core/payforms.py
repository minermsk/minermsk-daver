"""Платёж без чата: формы, как в обычном интернет-банке.

Пять способов: по реквизитам, контрагенту из справочника, на карточку, через ЕРИП и между своими счетами.
В API мок-банка один тип документа — платёжное поручение PAYDOCBY, поэтому каждый способ превращается в
платёжное поручение. Перевод на карточку и ЕРИП в демо идут на синтетические расчётные счета банка и ЕРИП —
в настоящем банке их подставляет процессинг. Дальше путь общий с чатом: черновик → «Подтвердить» → код из SMS.

Проверки здесь — для подсказок в форме и защиты от мусора; окончательное слово за банком (422 на PATCH).
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from core import domain

KINDS = {
    "requisites": "по реквизитам",
    "counterparty": "контрагенту",
    "card": "на карточку",
    "erip": "через ЕРИП",
    "own": "между своими счетами",
}

# Банки Беларуси по коду в IBAN (буквы 5–8): БИК и название — чтобы не вводить вручную.
BANKS = {
    "BPSB": ("BPSBBY2X", "ОАО 'СБЕР БАНК' Г.МИНСК"),
    "AKBB": ("AKBBBY2X", "ОАО 'АСБ БЕЛАРУСБАНК' Г.МИНСК"),
    "PJCB": ("PJCBBY2X", "ЗАО 'ПРИОРБАНК' Г.МИНСК"),
    "BAPB": ("BAPBBY2X", "ОАО 'БЕЛАГРОПРОМБАНК' Г.МИНСК"),
    "BLBB": ("BLBBBY2X", "ОАО 'БЕЛИНВЕСТБАНК' Г.МИНСК"),
    "ALFA": ("ALFABY2X", "ЗАО 'АЛЬФА-БАНК' Г.МИНСК"),
    "MTBK": ("MTBKBY22", "ЗАО 'МТБАНК' Г.МИНСК"),
}

# Синтетические счета для демо (данные в решении только синтетические, п. 5.1).
CARD_TRANSIT = {"account": "BY19BPSB38190000000000000001", "unp": "100000001", "bic": "BPSBBY2X",
                "bank_name": "ОАО 'СБЕР БАНК' Г.МИНСК", "name": "Зачисление на карточки (демо)"}
ERIP_ACCOUNT = {"account": "BY18BPSB30120000000000000777", "unp": "100000002", "bic": "BPSBBY2X",
                "bank_name": "ОАО 'СБЕР БАНК' Г.МИНСК", "name": "Расчётный центр ЕРИП (демо)"}

# Каталог ЕРИП в демо: группа → услуга, что нужно ввести и как это проверить.
ERIP = [
    {"id": "tax-income", "group": "Налоги", "name": "Подоходный налог ИП", "field": "УНП плательщика",
     "pattern": r"\d{9}", "hint": "9 цифр", "own_unp": True},
    {"id": "tax-single", "group": "Налоги", "name": "Единый налог ИП", "field": "УНП плательщика",
     "pattern": r"\d{9}", "hint": "9 цифр", "own_unp": True},
    {"id": "tax-usn", "group": "Налоги", "name": "Налог при упрощённой системе", "field": "УНП плательщика",
     "pattern": r"\d{9}", "hint": "9 цифр", "own_unp": True},
    {"id": "fszn", "group": "ФСЗН", "name": "Взносы ИП за себя", "field": "УНП плательщика",
     "pattern": r"\d{9}", "hint": "9 цифр", "own_unp": True},
    {"id": "a1", "group": "Мобильная связь", "name": "A1", "field": "Номер телефона",
     "pattern": r"\+?375(25|29|33|44)\d{7}", "hint": "+375 29 123 45 67"},
    {"id": "mts", "group": "Мобильная связь", "name": "МТС", "field": "Номер телефона",
     "pattern": r"\+?375(25|29|33|44)\d{7}", "hint": "+375 33 123 45 67"},
    {"id": "life", "group": "Мобильная связь", "name": "life:)", "field": "Номер телефона",
     "pattern": r"\+?375(25|29|33|44)\d{7}", "hint": "+375 25 123 45 67"},
    {"id": "rent", "group": "Аренда и коммунальные", "name": "Аренда помещения, Минск", "field": "Лицевой счёт",
     "pattern": r"\d{6,12}", "hint": "от 6 до 12 цифр"},
    {"id": "byfly", "group": "Интернет", "name": "byfly", "field": "Номер договора",
     "pattern": r"\d{6,12}", "hint": "от 6 до 12 цифр"},
]
ERIP_BY_ID = {s["id"]: s for s in ERIP}


class FormError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def iban_norm(s: str | None) -> str:
    return re.sub(r"\s", "", (s or "").upper())


def iban_ok(iban: str) -> bool:
    if not re.fullmatch(r"BY\d{2}[A-Z0-9]{4}\d{20}", iban):
        return False
    n = int("".join(str(int(c, 36)) for c in iban[4:] + iban[:4]))
    return n % 97 == 1


def luhn_ok(num: str) -> bool:
    if not 13 <= len(num) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(num)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def card_system(num: str) -> str | None:
    if num.startswith("9112"):
        return "БЕЛКАРТ"
    if num.startswith("4"):
        return "Visa"
    if re.match(r"5[1-5]|2(2[2-9]|[3-6]\d|7[01]|720)", num):
        return "Mastercard"
    if re.match(r"220[0-4]", num):
        return "Мир"
    return None


def card_mask(num: str) -> str:
    return f"{num[:4]} •••• •••• {num[-4:]}"


def parse_amount(s) -> int | None:
    """«1 250,50» → 125050 копеек. None — если это не сумма."""
    raw = re.sub(r"[\s  ]", "", str(s or "")).replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", raw):
        return None
    try:
        return int(Decimal(raw) * 100)
    except InvalidOperation:
        return None


def bank_by_iban(iban: str) -> tuple[str, str] | None:
    return BANKS.get(iban[4:8]) if len(iban) >= 8 else None


def options(client: dict, directory: list[dict]) -> dict:
    """Что нужно форме: способы, свои счета, контрагенты из справочника, каталог ЕРИП, известные банки."""
    return {
        "kinds": KINDS,
        "accounts": client.get("accounts") or [],
        "counterparties": [{"id": c.get("counterparty_id") or c.get("id"), "name": c["name"], "unp": c["unp"],
                            "account": c["account"], "bic": c["bic"], "bank": c["bank"]} for c in directory],
        "erip": ERIP,
        "banks": {k: {"bic": v[0], "name": v[1]} for k, v in BANKS.items()},
        "own_unp": client.get("unp"),
    }


def build(form: dict, client: dict, directory: list[dict]) -> dict:
    """Проверяет форму и превращает её в реквизиты платёжного поручения.

    Возвращает {"requisites", "amount", "purpose", "debit", "kind", "summary"}; при ошибках — FormError с
    сообщением для каждого поля, чтобы форма подсветила именно его."""
    kind = form.get("kind")
    err: dict[str, str] = {}
    if kind not in KINDS:
        raise FormError({"kind": "Выберите способ оплаты"})
    accounts = client.get("accounts") or []
    debit = iban_norm(form.get("debit"))
    if debit not in accounts:
        err["debit"] = "Выберите счёт списания"
    amount = parse_amount(form.get("amount"))
    if amount is None:
        err["amount"] = "Введите сумму числом, например 150 или 1 250,50"
    elif amount <= 0:
        err["amount"] = "Сумма должна быть больше нуля"
    elif amount > 100_000_000:
        err["amount"] = "Слишком большая сумма для одного платежа в демо"
    purpose = (form.get("purpose") or "").strip()
    req: dict = {}
    summary = ""

    if kind == "requisites":
        name = (form.get("name") or "").strip()
        unp = digits(form.get("unp"))
        iban = iban_norm(form.get("account"))
        bic = iban_norm(form.get("bic"))
        known = {c["account"] for c in directory}
        if len(name) < 2:
            err["name"] = "Укажите получателя: название организации или ФИО"
        if not re.fullmatch(r"\d{9}", unp):
            err["unp"] = "УНП — 9 цифр"
        if not re.fullmatch(r"BY\d{2}[A-Z0-9]{4}\d{20}", iban):
            err["account"] = "Счёт получателя — IBAN из 28 знаков, начинается с BY"
        elif not iban_ok(iban) and iban not in known:
            err["account"] = "Номер счёта с ошибкой: не сходится контрольная сумма. Проверьте цифры"
        elif iban in accounts:
            err["account"] = "Это ваш счёт — для перевода между своими счетами есть отдельная вкладка"
        b = bank_by_iban(iban)
        if not bic and b:
            bic = b[0]
        if not re.fullmatch(r"[A-Z0-9]{8}([A-Z0-9]{3})?", bic or ""):
            err["bic"] = "БИК — 8 или 11 латинских букв и цифр"
        bank_name = (form.get("bank_name") or "").strip() or (b[1] if b else "")
        req = {"contragent": name, "unp": unp, "contragent_account": iban, "bic": bic, "bank_name": bank_name or bic,
               "account_from": "форма"}
        summary = f"{name}, {domain.iban_short(iban)}"
        if not purpose:
            err["purpose"] = "Напишите назначение платежа: за что платите"

    elif kind == "counterparty":
        cp = next((c for c in directory if (c.get("counterparty_id") or c.get("id")) == form.get("counterparty")), None)
        if not cp:
            err["counterparty"] = "Выберите контрагента из справочника"
        else:
            req = {"contragent": cp["name"], "unp": cp["unp"], "contragent_account": cp["account"], "bic": cp["bic"],
                   "bank_name": cp["bank"], "account_from": "справочник"}
            summary = f"{cp['name']}, {domain.iban_short(cp['account'])}"
        if not purpose:
            err["purpose"] = "Напишите назначение платежа: за что платите"

    elif kind == "card":
        num = digits(form.get("card"))
        holder = (form.get("holder") or "").strip()
        if not luhn_ok(num):
            err["card"] = "Номер карточки с ошибкой: проверьте 16 цифр"
        elif not card_system(num):
            err["card"] = "Карточки этой платёжной системы банк не принимает"
        if len(holder.split()) < 2:
            err["holder"] = "Фамилия и имя получателя, как на карточке или в документах"
        if not err.get("card") and not err.get("holder"):
            mask = card_mask(num)
            req = {**_acc(CARD_TRANSIT), "contragent": f"{holder}, карточка {mask}", "account_from": "карточка",
                   "card": mask, "card_system": card_system(num)}
            summary = f"{card_system(num)} {mask}, {holder}"
            purpose = purpose or "Перевод собственных средств ИП на карточку"
            purpose = f"{purpose}. Карточка {mask}, получатель {holder}"

    elif kind == "erip":
        svc = ERIP_BY_ID.get(form.get("service") or "")
        val = re.sub(r"[\s()-]", "", form.get("erip_value") or "")
        if not svc:
            err["service"] = "Выберите услугу в каталоге ЕРИП"
        elif not re.fullmatch(svc["pattern"], val):
            err["erip_value"] = f"{svc['field']}: {svc['hint']}"
        if svc and not err.get("erip_value"):
            req = {**_acc(ERIP_ACCOUNT), "contragent": f"ЕРИП: {svc['group']} — {svc['name']}", "account_from": "ЕРИП",
                   "erip": {"service": svc["name"], "group": svc["group"], "field": svc["field"], "value": val}}
            summary = f"ЕРИП · {svc['group']} · {svc['name']}"
            purpose = f"ЕРИП. {svc['group']}: {svc['name']}. {svc['field']}: {val}" + (f". {purpose}" if purpose else "")

    elif kind == "own":
        to = iban_norm(form.get("to"))
        if to not in accounts:
            err["to"] = "Выберите свой счёт зачисления"
        elif to == debit:
            err["to"] = "Счёт зачисления совпадает со счётом списания"
        else:
            bank = (client.get("branch") or {})
            req = {"contragent": client.get("name") or "Клиент", "unp": client.get("unp"), "contragent_account": to,
                   "bic": bank.get("bic") or "BPSBBY2X", "bank_name": bank.get("nameBic") or "ОАО 'СБЕР БАНК' Г.МИНСК",
                   "account_from": "свой счёт"}
            summary = f"на свой счёт {domain.iban_short(to)}"
            purpose = purpose or "Перевод собственных средств между своими счетами"

    if purpose and len(purpose) > 160:
        err["purpose"] = "Назначение — не длиннее 160 символов"
    if err:
        raise FormError(err)
    return {"kind": kind, "requisites": req, "amount": amount, "purpose": purpose[:160], "debit": debit,
            "summary": summary}


def _acc(a: dict) -> dict:
    return {"contragent_account": a["account"], "unp": a["unp"], "bic": a["bic"], "bank_name": a["bank_name"]}
