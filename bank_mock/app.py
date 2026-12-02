"""Мок-банк по спецификации API организаторов хакатона.

Эндпоинты, заголовки, коды ошибок и форматы ответов — как в документах «API Клиенты»,
«API Баланс», «API Контрагенты», «API Документы», «API Создание документа»,
«API Заполнение документа», «API Подписание и отправка». Данные — синтетические, из fixtures.

Допущения там, где спецификация молчит, перечислены в README (раздел «Мок-банк»).
Служебные маршруты /mock/* — только для демо и тестов: сброс и имитация сбоев.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bank_mock.state import BANK, EDITABLE, SessionMiddleware, current_session, LOCKED, READ_ONLY, REQUIRED, attrs, set_attr, status
from shared import clock

app = FastAPI(
    title="Мок-банк · API ДБО для юрлиц и ИП",
    version="1.0.0",
    description="Имитация банковских эндпоинтов по спецификации хакатона. Данные синтетические.",
)

IBAN_RE = re.compile(r"^BY\d{2}[A-Z0-9]{4}\d{20}$")
BIC_RE = re.compile(r"^[A-Z0-9]{8}([A-Z0-9]{3})?$")
AMOUNT_RE = re.compile(r"^-?\d+(\.\d{1,2})?$")
SIGN_TYPES = {"GOS_ECP", "OTP_SMS", "MOBILE_ECP"}
EXEC_DELAY = float(os.getenv("MOCK_EXEC_DELAY", "20"))


# ---------- форматы ошибок ----------

def _ts() -> str:
    return clock.now().strftime("%Y-%m-%dT%H:%M:%S") + "+03:00"


REASONS = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 409: "Conflict",
           422: "Unprocessable Entity", 500: "Internal Server Error", 502: "Bad Gateway", 504: "Gateway Timeout"}


def err(request: Request, code: int, message: str, balance_code: str | None = None) -> JSONResponse:
    """Клиенты, контрагенты, документы — один формат; баланс — другой (как в спецификации)."""
    if "/accounts/" in request.url.path:
        body = {"timestamp": _ts(), "requestId": request.headers.get("x-request-id"),
                "error": {"code": balance_code or REASONS.get(code, "ERROR").upper().replace(" ", "_"),
                          "message": message}}
    else:
        body = {"timestamp": _ts(), "status": code, "error": REASONS.get(code, "Error"), "message": message,
                "path": request.url.path}
    return JSONResponse(body, status_code=code, headers={"X-Request-ID": request.headers.get("x-request-id") or ""})


class ApiError(Exception):
    def __init__(self, code: int, message: str, balance_code: str | None = None):
        self.code, self.message, self.balance_code = code, message, balance_code


@app.exception_handler(ApiError)
async def _api_error(request: Request, exc: ApiError):
    return err(request, exc.code, exc.message, exc.balance_code)


@app.middleware("http")
async def guard(request: Request, call_next):
    """Заголовки Authorization и X-Request-ID обязательны для /api/v1/*. Здесь же — имитация сбоев."""
    path = request.url.path
    if path.startswith("/api/v1/"):
        auth = request.headers.get("authorization", "")
        if not re.fullmatch(r"Bearer demo\.\d+", auth):
            return err(request, 401, "Отсутствует, невалиден или истек токен авторизации", "UNAUTHORIZED")
        rid = request.headers.get("x-request-id")
        try:
            uuid.UUID(rid or "")
        except ValueError:
            return err(request, 400, "Отсутствует или некорректен обязательный заголовок X-Request-ID", "BAD_REQUEST")
        fault = BANK.take_fault(request.method, path)
        if fault:
            code = int(fault.get("status", 500))
            msg = {500: "Внутренняя ошибка сервиса ДБО или таймаут при обращении к АБС",
                   502: "АБС недоступна или вернула некорректный ответ",
                   504: "Превышено время ожидания ответа от АБС"}.get(code, "Сбой сервиса")
            return err(request, code, msg, {502: "ABS_UNAVAILABLE", 504: "ABS_TIMEOUT"}.get(code, "INTERNAL_ERROR"))
    response = await call_next(request)
    if path.startswith("/api/v1/") and request.headers.get("x-request-id"):
        response.headers["X-Request-ID"] = request.headers["x-request-id"]
    return response


def caller(request: Request) -> int | None:
    """Мок JWT: «Bearer demo.<clientId>». Другие токены отклоняются с 401 ещё в guard."""
    token = request.headers.get("authorization", "")[7:]
    m = re.fullmatch(r"demo\.(\d+)", token)
    return int(m.group(1)) if m else None


def client_or_404(request: Request, raw_id: str) -> dict:
    if not raw_id.isdigit():
        raise ApiError(400, f"Некорректный формат id клиента: {raw_id}")
    cid = int(raw_id)
    who = caller(request)
    client = BANK.clients.get(cid)
    if not client:
        raise ApiError(404, f"Клиент с id={cid} не найден")
    if who is not None and who != cid:
        raise ApiError(403, "Недостаточно прав доступа к данным запрашиваемого клиента")
    return client


# ---------- исполнение документов «в АБС» ----------

def _settle() -> None:
    """Документы «Принят банком» через MOCK_EXEC_DELAY секунд исполняются: списание с баланса или отказ."""
    now = BANK.now_ts()
    with BANK.lock:
        for rec in BANK.documents.values():
            doc = rec["doc"]
            if doc["status"]["id"] != 17020 or rec["accepted_at"] is None or now - rec["accepted_at"] < EXEC_DELAY:
                continue
            a = attrs(doc)
            row = BANK.balance_row(rec["client"], a.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") or "")
            amount = Decimal(a["COMMON_COLUMNS_AMOUNT"])
            stamp = clock.now().strftime("%d.%m.%Y %H:%M:%S")
            if row is None:
                doc["status"] = status("REJECTED", "Счёт списания не найден в АБС")
            elif Decimal(row["balance"]) < amount:
                doc["status"] = status("REJECTED", "Недостаточно средств на счёте списания")
            else:
                row["balance"] = f"{Decimal(row['balance']) - amount:.2f}"
                set_attr(doc, "COMMON_COLUMNS_DATE_EXECUTION", stamp)
                set_attr(doc, "COMMON_COLUMNS_DOC_REFERENCE", f"IFT00000{doc['id']}")
                doc["status"] = status("EXECUTED")
            rec["accepted_at"] = None


# ---------- клиенты ----------

@app.get("/api/v1/clients/{client_id}", tags=["Клиенты"])
def get_client(client_id: str, request: Request):
    return client_or_404(request, client_id)


# ---------- баланс ----------

@app.get("/api/v1/accounts/{account}/balance", tags=["Баланс"])
def get_balance(account: str, request: Request):
    if not IBAN_RE.match(account):
        raise ApiError(400, f"Некорректный формат IBAN: {account}", "INVALID_ACCOUNT_FORMAT")
    _settle()
    rows = BANK.balance_rows(account)
    if not rows:
        raise ApiError(404, f"Счет {account} не найден", "ACCOUNT_NOT_FOUND")
    who = caller(request)
    row = rows[0] if who is None else next((r for r in rows if r["clientId"] == who), None)
    if row is None:
        raise ApiError(403, "Счёт принадлежит другому клиенту", "ACCESS_DENIED")
    return {"accountNumber": account, "clientId": row["clientId"],
            "currency": {"code": "933", "alphaCode": "BYN"}, "balance": row["balance"]}


# ---------- контрагенты ----------

@app.get("/api/v1/clients/{client_id}/counterparties", tags=["Контрагенты"])
def get_counterparties(client_id: str, request: Request, unp: str | None = None, name: str | None = None):
    client_or_404(request, client_id)
    if unp is not None and not re.fullmatch(r"[0-9A-Za-z]{1,20}", unp):
        raise ApiError(400, "Невалидный параметр unp")
    rows = BANK.counterparties.get(int(client_id), [])
    if unp:
        rows = [r for r in rows if r["unp"] == unp]
    if name:
        rows = [r for r in rows if name.lower() in r["name"].lower()]
    return rows


# ---------- документы ----------

def _parse_date(s: str | None, field: str) -> date | None:
    if s is None:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise ApiError(400, f"Невалидная дата {field}: {s}")


@app.get("/api/v1/clients/{client_id}/documents", tags=["Документы"])
def list_documents(client_id: str, request: Request, docType: str | None = None, statusId: str | None = None,
                   dateFrom: str | None = None, dateTo: str | None = None, isFavorite: str | None = None,
                   limit: str = "20", offset: str = "0"):
    client_or_404(request, client_id)
    d_from, d_to = _parse_date(dateFrom, "dateFrom"), _parse_date(dateTo, "dateTo")
    try:
        lim, off = int(limit), int(offset)
        st = int(statusId) if statusId is not None else None
    except ValueError:
        raise ApiError(400, "Невалидные параметры пагинации или statusId")
    if not 1 <= lim <= 100 or off < 0:
        raise ApiError(400, "limit должен быть от 1 до 100, offset — неотрицательным")
    fav = None
    if isFavorite is not None:
        if isFavorite.lower() not in ("true", "false"):
            raise ApiError(400, "isFavorite должен быть true или false")
        fav = isFavorite.lower() == "true"
    _settle()
    out = []
    for rec in BANK.documents.values():
        if rec["client"] != int(client_id):
            continue
        doc = rec["doc"]
        if docType and doc["docType"] != docType:
            continue
        if st is not None and doc["status"]["id"] != st:
            continue
        if fav is not None and doc["isFavorite"] != fav:
            continue
        raw = attrs(doc).get("COMMON_COLUMNS_DOC_DATE")
        if (d_from or d_to) and raw:
            dd = datetime.strptime(raw, "%d.%m.%Y").date()
            if (d_from and dd < d_from) or (d_to and dd > d_to):
                continue
        out.append(doc)
    out.sort(key=lambda d: d["id"], reverse=True)
    return out[off:off + lim]


def _body_hash(body) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError(400, "Некорректный синтаксис JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "Тело запроса должно быть JSON-объектом")
    return body


@app.post("/api/v1/clients/{client_id}/documents", status_code=201, tags=["Создание документов"])
async def create_document(client_id: str, request: Request):
    client = client_or_404(request, client_id)
    key = request.headers.get("x-idempotency-key")
    if not key:
        raise ApiError(400, "Отсутствует обязательный заголовок X-Idempotency-Key")
    body = await _json(request)
    if body.get("docType") != "PAYDOCBY":
        raise ApiError(400, "Неверное значение docType")
    if body.get("serviceType") not in ("MOBILE_CLIENT", "INTERNET_CLIENT"):
        raise ApiError(400, "Неверное значение serviceType")
    if not isinstance(body.get("customerCreatorId"), int):
        raise ApiError(400, "customerCreatorId обязателен и должен быть числом")
    h = _body_hash(body)
    with BANK.lock:
        if key in BANK.idem_create:
            old_h, old_id = BANK.idem_create[key]
            if old_h != h:
                raise ApiError(409, "Повторный запрос с тем же X-Idempotency-Key, но с другими параметрами")
            doc_id = old_id
        else:
            doc_id = BANK.next_id
            BANK.next_id += 1
            number = str(BANK.next_number)
            BANK.next_number += 1
            today = clock.now().strftime("%d.%m.%Y")
            doc = {
                "id": doc_id, "docType": "PAYDOCBY",
                "attributes": [
                    {"enumName": "PAYMENT_TYPE", "value": "1"},
                    {"enumName": "PAYMENT_URGENCY", "value": "21"},
                    {"enumName": "CHARGES_TYPE", "value": "1"},
                    {"enumName": "COMMON_COLUMNS_DOC_DATE", "value": today},
                    {"enumName": "COMMON_COLUMNS_DOC_NUMBER", "value": number},
                    {"enumName": "COMMON_COLUMNS_CUSTOMER_UNP", "value": client["unp"]},
                    {"enumName": "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE", "value": "933"},
                ],
                "status": status("DRAFT", "Не заполнены: " + ", ".join(REQUIRED.values())),
                "customerCreatorId": body["customerCreatorId"], "postClientCreatorId": int(client_id),
                "serviceType": body["serviceType"], "isFavorite": False,
            }
            BANK.documents[doc_id] = {"client": int(client_id), "doc": doc, "accepted_at": None}
            BANK.idem_create[key] = (h, doc_id)
    return JSONResponse({"id": doc_id}, status_code=201,
                        headers={"Location": f"/api/v1/clients/{client_id}/documents/{doc_id}"})


def _doc_or_404(client_id: str, doc_id: str) -> dict:
    if not doc_id.isdigit():
        raise ApiError(400, f"Некорректный формат documentId: {doc_id}")
    rec = BANK.documents.get(int(doc_id))
    if not rec or rec["client"] != int(client_id):
        raise ApiError(404, f"Документ id={doc_id} не найден у клиента {client_id}")
    return rec


@app.patch("/api/v1/clients/{client_id}/documents/{doc_id}", tags=["Создание документов"])
async def fill_document(client_id: str, doc_id: str, request: Request):
    client = client_or_404(request, client_id)
    body = await _json(request)
    items = body.get("attributes")
    if not isinstance(items, list) or not items:
        raise ApiError(400, "Поле attributes обязательно и должно быть непустым массивом")
    names = [i.get("enumName") if isinstance(i, dict) else None for i in items]
    if len(names) != len(set(names)):
        raise ApiError(400, "Дублирование одинаковых enumName в одном запросе")
    for n in names:
        if n in READ_ONLY:
            raise ApiError(400, f"Попытка изменить системный read-only атрибут {n}")
        if n not in EDITABLE:
            raise ApiError(400, f"Неизвестный реквизит {n}")
    with BANK.lock:
        rec = _doc_or_404(client_id, doc_id)
        doc = rec["doc"]
        if doc["status"]["id"] in LOCKED:
            raise ApiError(409, f"Редактирование запрещено: документ id={doc_id} находится в статусе "
                                f"'{doc['status']['name']}' ({doc['status']['id']})")
        problems = []
        for i in items:
            n, v = i["enumName"], i.get("value")
            if v in (None, ""):
                continue
            if n == "COMMON_COLUMNS_AMOUNT":
                if not AMOUNT_RE.match(str(v)):
                    problems.append("Сумма должна быть числом с разделителем «.» и не более 2 знаков после него")
                elif Decimal(str(v)) <= 0:
                    problems.append("Сумма платежа должна быть больше нуля")
            if n in ("COMMON_COLUMNS_CONTRAGENT_ACCOUNT", "COMMON_COLUMNS_CUSTOMER_ACCOUNT") and not IBAN_RE.match(str(v)):
                problems.append(f"Неверный формат IBAN в реквизите {n}: {v}")
            if n == "COMMON_COLUMNS_CUSTOMER_ACCOUNT" and IBAN_RE.match(str(v)) and v not in client["accounts"]:
                problems.append(f"Счёт списания {v} не принадлежит клиенту {client_id}")
            if n == "COMMON_COLUMNS_CONTRAGENT_BANK_BIC" and not BIC_RE.match(str(v)):
                problems.append(f"Неверный формат БИК: {v}")
            if n == "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER" and not re.fullmatch(r"\d{9}", str(v)):
                problems.append(f"УНП получателя должен состоять из 9 цифр: {v}")
        if problems:
            raise ApiError(422, "; ".join(problems))
        for i in items:
            set_attr(doc, i["enumName"], i.get("value") if i.get("value") != "" else None)
        if "isFavorite" in body:
            doc["isFavorite"] = bool(body["isFavorite"])
        a = attrs(doc)
        missing = [title for k, title in REQUIRED.items() if not a.get(k)]
        doc["status"] = status("DRAFT", "Не заполнены: " + ", ".join(missing)) if missing else status("READY")
        return doc


@app.post("/api/v1/clients/{client_id}/documents/{doc_id}/sign", tags=["Создание документов"])
async def sign_document(client_id: str, doc_id: str, request: Request):
    client_or_404(request, client_id)
    key = request.headers.get("x-idempotency-key")
    if not key:
        raise ApiError(400, "Отсутствует обязательный заголовок X-Idempotency-Key")
    body = await _json(request)
    if not isinstance(body.get("signerId"), int):
        raise ApiError(400, "signerId обязателен и должен быть числом")
    if body.get("signType") not in SIGN_TYPES:
        raise ApiError(400, "Неверное значение signType")
    sig = body.get("signature")
    try:
        decoded = base64.b64decode(sig or "", validate=True).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        raise ApiError(400, "Неверный формат Base64 в поле signature")
    if not sig:
        raise ApiError(400, "Поле signature обязательно")
    if body["signType"] in ("GOS_ECP", "MOBILE_ECP") and not body.get("certificateSerial"):
        raise ApiError(400, "Для GOS_ECP и MOBILE_ECP обязателен certificateSerial")
    h = _body_hash(body)
    with BANK.lock:
        if key in BANK.idem_sign:
            old_h, resp = BANK.idem_sign[key]
            if old_h != h:
                raise ApiError(409, "Конфликт X-Idempotency-Key: повторный запрос с другими параметрами")
            return resp
        rec = _doc_or_404(client_id, doc_id)
        doc = rec["doc"]
        if doc["status"]["id"] != 17010:
            raise ApiError(409, f"Документ id={doc_id} в статусе '{doc['status']['name']}' нельзя подписать")
        if decoded.strip() in ("0000", "INVALID"):
            raise ApiError(422, "Ошибка проверки подписи: код подтверждения неверный или истёк")
        set_attr(doc, "COMMON_COLUMNS_DATE_RECEIVED", clock.now().strftime("%d.%m.%Y %H:%M:%S"))
        doc["status"] = status("ACCEPTED")
        rec["accepted_at"] = BANK.now_ts()
        resp = json.loads(json.dumps(doc))
        BANK.idem_sign[key] = (h, resp)
        return resp


# ---------- служебное: сброс и сбои (только демо) ----------

@app.get("/health", tags=["Служебное"])
def health():
    return {"status": "ok", "demo_now": clock.iso(clock.now())}


@app.post("/mock/reset", tags=["Служебное"])
def mock_reset():
    """С заголовком X-Demo-Session сбрасывается только банк этой сессии, часы демо не трогаются."""
    BANK.reset()
    if not current_session.get():
        clock.reset_base()
    return {"status": "reset"}


@app.get("/mock/faults", tags=["Служебное"])
def get_faults():
    return BANK.faults


@app.post("/mock/faults", tags=["Служебное"])
async def add_fault(request: Request):
    body = await request.json()
    fault = {"method": (body.get("method") or "").upper(), "path": body.get("path", ""),
             "status": int(body.get("status", 500)), "count": int(body.get("count", 1))}
    with BANK.lock:
        BANK.faults.append(fault)
    return {"status": "armed", "fault": fault}


@app.delete("/mock/faults", tags=["Служебное"])
def clear_faults():
    with BANK.lock:
        BANK.faults.clear()
    return {"status": "cleared"}


# Сессия выставляется раньше всех остальных обработчиков: им нужен банк этой сессии.
app.add_middleware(SessionMiddleware)
