"""Разбор ответов банка в понятные агенту структуры."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime

from shared import money


@dataclass
class Payment:
    doc_id: int
    number: str | None
    date: date | None
    amount: int                       # копейки
    purpose: str
    contragent: str
    unp: str | None
    contragent_account: str | None
    bic: str | None
    bank_name: str | None
    customer_account: str | None
    status_id: int
    status_name: str
    status_note: str | None
    reference: str | None
    executed_at: str | None
    favorite: bool

    def as_dict(self) -> dict:
        d = asdict(self)
        d["date"] = self.date.isoformat() if self.date else None
        return d

    @property
    def date_text(self) -> str:
        return f"{self.date:%d.%m.%Y}" if self.date else "дата не указана"


def parse_doc(doc: dict) -> Payment:
    a = {x["enumName"]: x["value"] for x in doc.get("attributes", [])}
    raw_date = a.get("COMMON_COLUMNS_DOC_DATE")
    try:
        d = datetime.strptime(raw_date, "%d.%m.%Y").date() if raw_date else None
    except ValueError:
        d = None
    amt = a.get("COMMON_COLUMNS_AMOUNT")
    return Payment(
        doc_id=doc["id"], number=a.get("COMMON_COLUMNS_DOC_NUMBER"), date=d,
        amount=money.to_minor(amt) if amt else 0, purpose=a.get("PAYMENT_PURPOSE") or "",
        contragent=a.get("COMMON_COLUMNS_CONTRAGENT") or "", unp=a.get("COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER"),
        contragent_account=a.get("COMMON_COLUMNS_CONTRAGENT_ACCOUNT"), bic=a.get("COMMON_COLUMNS_CONTRAGENT_BANK_BIC"),
        bank_name=a.get("CONTRAGENT_BANK_NAME"), customer_account=a.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT"),
        status_id=doc["status"]["id"], status_name=doc["status"]["name"],
        status_note=doc["status"].get("businessDescription"), reference=a.get("COMMON_COLUMNS_DOC_REFERENCE"),
        executed_at=a.get("COMMON_COLUMNS_DATE_EXECUTION"), favorite=bool(doc.get("isFavorite")),
    )


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower().replace("ё", "е")).strip()


LEGAL = {"ооо", "оао", "одо", "зао", "чуп", "уп", "руп", "ип", "чп", "пуп"}


def _stems(name: str) -> list[str]:
    """«ООО Гамма» → «гам»: основа без окончания, чтобы находить «Гамме», «Гаммы», «гамма»."""
    out = []
    for w in re.findall(r"[а-яa-z0-9]+", norm(name)):
        if w in LEGAL or len(w) < 3:
            continue
        out.append(w if len(w) <= 3 else w[:3] if len(w) == 4 else w[:max(4, len(w) - 2)])
    return out


@dataclass
class Counterparty:
    name: str
    unp: str | None
    accounts: list[dict]              # [{"account","bank","bic","counterparty_id"}] из справочника
    in_directory: bool
    paid: int = 0                     # сколько платежей в истории
    last_paid: date | None = None


def build_index(directory: list[dict], payments: list[Payment]) -> list[Counterparty]:
    """Контрагенты клиента: справочник банка плюс те, кому платили, но кого нет в справочнике."""
    by_unp: dict[str, Counterparty] = {}
    for c in directory:
        key = c["unp"] or c["name"]
        cp = by_unp.get(key)
        acc = {"account": c["account"], "bank": c["bank"], "bic": c["bic"], "counterparty_id": c["counterparty_id"]}
        if cp:
            if all(a["account"] != c["account"] for a in cp.accounts):
                cp.accounts.append(acc)
        else:
            by_unp[key] = Counterparty(c["name"], c["unp"], [acc], True)
    for p in payments:
        key = p.unp or p.contragent
        cp = by_unp.get(key)
        if not cp:
            cp = by_unp[key] = Counterparty(p.contragent, p.unp, [], False)
        cp.paid += 1
        if p.date and (cp.last_paid is None or p.date > cp.last_paid):
            cp.last_paid = p.date
    return sorted(by_unp.values(), key=lambda c: (-(c.last_paid or date.min).toordinal(), c.name))


def match(text: str, index: list[Counterparty]) -> list[Counterparty]:
    t = norm(text)
    found = []
    for cp in index:
        if cp.unp and cp.unp in t:
            return [cp]
        if any(re.search(r"(?<![а-яa-z])" + re.escape(s), t) for s in _stems(cp.name)):
            found.append(cp)
    return found


def short_name(name: str) -> str:
    return name


def iban_short(iban: str | None) -> str:
    if not iban:
        return "—"
    return f"{iban[:4]} … {iban[-4:]}"


def iban_pretty(iban: str | None) -> str:
    if not iban:
        return "—"
    return " ".join(iban[i:i + 4] for i in range(0, len(iban), 4))
