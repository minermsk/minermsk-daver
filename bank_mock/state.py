"""Состояние мок-банка: данные организаторов + созданные агентом документы.

Исходные fixtures не меняются: при сбросе состояние собирается из них заново.
Документы, созданные через API, живут в памяти процесса до сброса.
"""
from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path

FIXTURES = Path(__file__).with_name("fixtures")

STATUS = {
    "DRAFT": {"id": 17001, "name": "Черновик", "iconName": "Warning", "statusColor": "#F5A623"},
    "READY": {"id": 17010, "name": "Готов к подписанию", "iconName": "InProgress", "statusColor": "#F5A623"},
    "SECOND": {"id": 17015, "name": "Ожидает вторую подпись", "iconName": "InProgress", "statusColor": "#2B7DE9"},
    "ACCEPTED": {"id": 17020, "name": "Принят банком", "iconName": "InProgress", "statusColor": "#2B7DE9"},
    "EXECUTED": {"id": 17041, "name": "Исполнен", "iconName": "Success", "statusColor": "#21A19A"},
    "REJECTED": {"id": 17050, "name": "Отклонен", "iconName": "Error", "statusColor": "#E5484D"},
}
LOCKED = {17015, 17020, 17041, 17050}

REQUIRED = {
    "COMMON_COLUMNS_AMOUNT": "сумма",
    "PAYMENT_PURPOSE": "назначение платежа",
    "COMMON_COLUMNS_CONTRAGENT": "наименование получателя",
    "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER": "УНП получателя",
    "COMMON_COLUMNS_CONTRAGENT_ACCOUNT": "счёт получателя",
    "COMMON_COLUMNS_CONTRAGENT_BANK_BIC": "БИК банка получателя",
    "COMMON_COLUMNS_CUSTOMER_ACCOUNT": "счёт списания",
}
EDITABLE = {
    "PAYMENT_TYPE", "PAYMENT_URGENCY", "CHARGES_TYPE", "COMMON_COLUMNS_DOC_DATE", "COMMON_COLUMNS_DOC_NUMBER",
    "COMMON_COLUMNS_CUSTOMER_ACCOUNT", "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE", "COMMON_COLUMNS_AMOUNT",
    "PAYMENT_PURPOSE", "COMMON_COLUMNS_CONTRAGENT", "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER",
    "COMMON_COLUMNS_CONTRAGENT_ACCOUNT", "CONTRAGENT_BANK_NAME", "COMMON_COLUMNS_CONTRAGENT_BANK_BIC",
    "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE",
}
READ_ONLY = {"COMMON_COLUMNS_DOC_REFERENCE", "COMMON_COLUMNS_DATE_RECEIVED", "COMMON_COLUMNS_DATE_EXECUTION",
             "COMMON_COLUMNS_CUSTOMER_UNP"}


def _load(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class Bank:
    def __init__(self):
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.clients = {c["id"]: c for c in _load("clients")}
            self.balances = [dict(b) for b in _load("balances")]          # (clientId, accountNumber) → balance
            links = _load("counterparty_links")
            cps = _load("counterparties")
            self.counterparties: dict[int, list[dict]] = {}
            for link in links:
                rows = [dict(c) for c in cps if c["counterparty_id"] == link["counterparty_id"]]
                self.counterparties.setdefault(link["clientId"], []).extend(rows)
            self.documents: dict[int, dict] = {}                          # id → {"client": id, "doc": {...}}
            for cid, docs in _load("documents").items():
                for d in docs:
                    self.documents[d["id"]] = {"client": int(cid), "doc": copy.deepcopy(d), "accepted_at": None}
            self.idem_create: dict[str, tuple[str, int]] = {}
            self.idem_sign: dict[str, tuple[str, dict]] = {}
            self.faults: list[dict] = []
            self.next_id = max(self.documents) + 100 if self.documents else 20095300
            self.next_number = 2026200

    # --- балансы ---
    def balance_rows(self, account: str) -> list[dict]:
        return [b for b in self.balances if b["accountNumber"] == account]

    def balance_row(self, client_id: int, account: str) -> dict | None:
        return next((b for b in self.balances if b["accountNumber"] == account and b["clientId"] == client_id), None)

    # --- сбои ---
    def take_fault(self, method: str, path: str) -> dict | None:
        with self.lock:
            for f in self.faults:
                if (f.get("method") in (None, "", method)) and f.get("path", "") in path and f["count"] > 0:
                    f["count"] -= 1
                    return dict(f)
            self.faults = [f for f in self.faults if f["count"] > 0]
        return None

    def now_ts(self) -> float:
        return time.time()


BANK = Bank()


def attrs(doc: dict) -> dict:
    return {a["enumName"]: a["value"] for a in doc["attributes"]}


def set_attr(doc: dict, name: str, value) -> None:
    for a in doc["attributes"]:
        if a["enumName"] == name:
            a["value"] = value
            return
    doc["attributes"].append({"enumName": name, "value": value})


def status(key: str, description: str | None = None) -> dict:
    s = dict(STATUS[key])
    s["businessDescription"] = description
    return s
