"""Контрактные тесты мок-банка по спецификации API организаторов хакатона.

Источники требований (в комментариях к тестам ссылки вида [Клиенты: коды ошибок]):
  task/txt/Клиенты__API Клиенты.txt
  task/txt/Баланс__API Баланс.txt, Баланс__Балансы счетов.txt
  task/txt/Контрагенты__API Контрагенты.txt
  task/txt/Документы__API Документы.txt
  task/txt/Создание документов__API Создание документа.txt
  task/txt/Создание документов__API Заполнение документа.txt
  task/txt/Создание документов__API Подписание и отправка.txt
  task/txt/Создание документов__Статусы документов.txt
плюс договорённости реализации мок-банка (токен demo.<clientId>, /mock/reset, /mock/faults,
мгновенное исполнение при MOCK_EXEC_DELAY=0).

Ожидаемые данные берутся прямо из bank_mock/fixtures/*.json, чтобы тест сверял API с исходником,
а не с копией чисел в коде.
"""
import base64
import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from decimal import Decimal
from http import HTTPStatus
from pathlib import Path

import pytest

# conftest уже выставляет окружение; на случай, если MOCK_EXEC_DELAY там не задан,
# подстраховываемся до импорта приложения (на уже импортированный модуль это не влияет).
os.environ.setdefault("MOCK_EXEC_DELAY", "0")

from fastapi.testclient import TestClient  # noqa: E402

from bank_mock.app import app  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "bank_mock" / "fixtures"


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


CLIENTS = {c["id"]: c for c in _load("clients.json")}
BALANCES = _load("balances.json")
COUNTERPARTIES = _load("counterparties.json")
CP_LINKS = _load("counterparty_links.json")
DOCUMENTS = {int(k): v for k, v in _load("documents.json").items()}

C20, C21, C22, C23, C24, C30, C32 = (2000000020, 2000000021, 2000000022, 2000000023,
                                     2000000024, 2000000030, 2000000032)
UNKNOWN_CLIENT = 2000000099
ACC20_1, ACC20_2 = CLIENTS[C20]["accounts"]          # 24950.00 / 19830.00
ACC21 = CLIENTS[C21]["accounts"][0]                  # чужой счёт для клиента 20
ACC22_NO_BALANCE = CLIENTS[C22]["accounts"][0]       # есть у клиента, нет в таблице балансов
ACC32_1, ACC32_2 = CLIENTS[C32]["accounts"]          # 110.00 / 95.00
CP001 = next(cp for cp in COUNTERPARTIES if cp["counterparty_id"] == "CP-001")
CP014 = next(cp for cp in COUNTERPARTIES if cp["counterparty_id"] == "CP-014")
SIGNER = 30700047

ST_DRAFT, ST_READY, ST_SECOND_SIGN, ST_ACCEPTED, ST_EXECUTED, ST_REJECTED = (
    17001, 17010, 17015, 17020, 17041, 17050)
STATUS_NAMES = {ST_DRAFT: "Черновик", ST_READY: "Готов к подписанию",
                ST_SECOND_SIGN: "Ожидает вторую подпись", ST_ACCEPTED: "Принят банком",
                ST_EXECUTED: "Исполнен", ST_REJECTED: "Отклонен"}
REQUIRED = ["COMMON_COLUMNS_AMOUNT", "PAYMENT_PURPOSE", "COMMON_COLUMNS_CONTRAGENT",
            "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER", "COMMON_COLUMNS_CONTRAGENT_ACCOUNT",
            "COMMON_COLUMNS_CONTRAGENT_BANK_BIC", "COMMON_COLUMNS_CUSTOMER_ACCOUNT"]
DT_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}$")  # DD.MM.YYYY HH:mm:ss


def fixture_balance(cid, acc):
    return next(b["balance"] for b in BALANCES if b["clientId"] == cid and b["accountNumber"] == acc)


def fixture_counterparties(cid):
    ids = [link["counterparty_id"] for link in CP_LINKS if link["clientId"] == cid]
    return [cp for cp in COUNTERPARTIES if cp["counterparty_id"] in ids]


def payment_attrs(account=ACC20_1, cp=CP001, amount="1250.50", **override):
    """Полный набор реквизитов PAYDOCBY [Заполнение документа: пример запроса]."""
    a = {
        "PAYMENT_TYPE": "1",
        "PAYMENT_URGENCY": "21",
        "CHARGES_TYPE": "1",
        "COMMON_COLUMNS_DOC_DATE": "01.12.2026",
        "COMMON_COLUMNS_DOC_NUMBER": "2026301",
        "COMMON_COLUMNS_CUSTOMER_ACCOUNT": account,
        "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE": "933",
        "COMMON_COLUMNS_AMOUNT": amount,
        "PAYMENT_PURPOSE": "Оплата по договору №15 от 20.11.2026",
        "COMMON_COLUMNS_CONTRAGENT": cp["name"],
        "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER": cp["unp"],
        "COMMON_COLUMNS_CONTRAGENT_ACCOUNT": cp["account"],
        "CONTRAGENT_BANK_NAME": cp["bank"],
        "COMMON_COLUMNS_CONTRAGENT_BANK_BIC": cp["bic"],
        "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE": "112",
    }
    a.update(override)
    return [{"enumName": k, "value": v} for k, v in a.items()]


def attr_map(doc):
    return {a["enumName"]: a["value"] for a in doc["attributes"]}


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


OTP_SIGN = {"signerId": SIGNER, "signType": "OTP_SMS", "signature": b64("123456")}


# ---------------------------------------------------------------- инфраструктура

def hdr(cid, *, auth=True, request_id=True, **extra):
    h = {}
    if auth:
        h["Authorization"] = f"Bearer demo.{cid}"
    if request_id:
        h["X-Request-ID"] = str(uuid.uuid4())
    h.update(extra)
    return h


def idem():
    return {"X-Idempotency-Key": str(uuid.uuid4())}


@pytest.fixture()
def client():
    with TestClient(app) as c:
        # Договорённость: каждый тест начинается с POST /mock/reset (исходные данные fixtures).
        assert c.post("/mock/reset").status_code < 300
        yield c
        c.delete("/mock/faults")


def _ts_ok(ts):
    assert isinstance(ts, str) and ts
    datetime.fromisoformat(ts.replace("Z", "+00:00"))


def assert_std_error(r, status, path=None):
    """Формат ошибок клиентов/контрагентов/документов [Клиенты: пример 404]."""
    assert r.status_code == status, r.text
    body = r.json()
    assert {"timestamp", "status", "error", "message", "path"} <= body.keys(), body
    assert body["status"] == status
    # в спецификации для 422 — «Unprocessable Entity» (пример ответа в «API Подписание и отправка»);
    # в Python 3.13 HTTPStatus называет его «Unprocessable Content», поэтому берём фразу из спецификации
    assert body["error"] == ("Unprocessable Entity" if status == 422 else HTTPStatus(status).phrase)
    assert isinstance(body["message"], str) and body["message"]
    _ts_ok(body["timestamp"])
    if path is not None:
        assert body["path"] == path
    return body


def assert_balance_error(r, status, request_id=None, code=None):
    """Формат ошибок баланса [Баланс: пример 404]."""
    assert r.status_code == status, r.text
    body = r.json()
    assert {"timestamp", "requestId", "error"} <= body.keys(), body
    assert {"code", "message"} <= body["error"].keys()
    _ts_ok(body["timestamp"])
    if request_id is not None:
        assert body["requestId"] == request_id
    if code is not None:
        assert body["error"]["code"] == code
    return body


def assert_status(doc, sid):
    assert doc["status"]["id"] == sid, doc["status"]
    assert doc["status"]["name"] == STATUS_NAMES[sid]


def list_docs(c, cid, **params):
    r = c.get(f"/api/v1/clients/{cid}/documents", headers=hdr(cid), params=params)
    assert r.status_code == 200, r.text
    assert isinstance(r.json(), list)
    return r.json()


def get_doc(c, cid, doc_id):
    found = [d for d in list_docs(c, cid, limit=100) if d["id"] == doc_id]
    assert len(found) == 1, f"документ {doc_id} не найден в списке клиента {cid}"
    return found[0]


def balance(c, cid, acc):
    r = c.get(f"/api/v1/accounts/{acc}/balance", headers=hdr(cid))
    assert r.status_code == 200, r.text
    return r.json()["balance"]


def create_doc(c, cid, key=None, body=None):
    body = body or {"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER}
    h = hdr(cid, **{"X-Idempotency-Key": key or str(uuid.uuid4())})
    r = c.post(f"/api/v1/clients/{cid}/documents", headers=h, json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def patch_doc(c, cid, doc_id, attributes, **extra):
    return c.patch(f"/api/v1/clients/{cid}/documents/{doc_id}", headers=hdr(cid),
                   json={"attributes": attributes, **extra})


def sign_doc(c, cid, doc_id, body=None, key=None):
    h = hdr(cid, **{"X-Idempotency-Key": key or str(uuid.uuid4())})
    return c.post(f"/api/v1/clients/{cid}/documents/{doc_id}/sign", headers=h, json=body or OTP_SIGN)


def ready_doc(c, cid=C20, **attr_kw):
    """Черновик, доведённый PATCH-ем до статуса 17010."""
    doc_id = create_doc(c, cid)
    r = patch_doc(c, cid, doc_id, payment_attrs(**attr_kw))
    assert r.status_code == 200, r.text
    assert_status(r.json(), ST_READY)
    return doc_id


# ================================================================ Клиенты

def test_get_client_returns_fixture_data(client):
    # [Клиенты: структура 200 OK] — данные клиента и счета ровно из fixtures;
    # [Клиенты: accounts] «Если счетов нет, возвращается пустой массив []» (2000000024)
    r = client.get(f"/api/v1/clients/{C20}", headers=hdr(C20))
    assert r.status_code == 200, r.text
    assert r.json() == CLIENTS[C20]
    assert r.json()["accounts"] == [ACC20_1, ACC20_2]
    r = client.get(f"/api/v1/clients/{C24}", headers=hdr(C24))
    assert r.status_code == 200, r.text
    assert r.json()["accounts"] == []
    assert r.json() == CLIENTS[C24]


def test_get_client_auth_and_header_errors(client):
    # [Клиенты: 401] нет токена / невалидный токен; [400] нет X-Request-ID;
    # [403] «Недостаточно прав доступа ... к данным запрашиваемого клиента» (токен другого клиента)
    url = f"/api/v1/clients/{C20}"
    assert_std_error(client.get(url, headers=hdr(C20, auth=False)), 401, url)
    assert_std_error(client.get(url, headers=hdr(C20, Authorization="Bearer not-a-demo-token")), 401, url)
    assert_std_error(client.get(url, headers=hdr(C20, request_id=False)), 400, url)
    assert_std_error(client.get(url, headers=hdr(C21)), 403, url)


def test_get_client_with_non_numeric_id_is_400(client):
    # [Клиенты: 400] «Нарушен формат параметра id (передана строка вместо числа)»
    r = client.get("/api/v1/clients/abc", headers=hdr(C20))
    assert_std_error(r, 400)


def test_get_unknown_client_is_404(client):
    # [Клиенты: 404 + пример тела] «Клиент с id=... не найден»
    r = client.get(f"/api/v1/clients/{UNKNOWN_CLIENT}", headers=hdr(UNKNOWN_CLIENT))
    body = assert_std_error(r, 404, f"/api/v1/clients/{UNKNOWN_CLIENT}")
    assert str(UNKNOWN_CLIENT) in body["message"]


# ================================================================ Баланс

def test_balance_returns_fixture_amount_and_currency(client):
    # [Баланс: структура 200 OK] + [Балансы счетов] 2000000020 — 24950 и 19830
    for acc in (ACC20_1, ACC20_2):
        r = client.get(f"/api/v1/accounts/{acc}/balance", headers=hdr(C20))
        assert r.status_code == 200, r.text
        assert r.json() == {"accountNumber": acc, "clientId": C20,
                            "currency": {"code": "933", "alphaCode": "BYN"},
                            "balance": fixture_balance(C20, acc)}
    assert balance(client, C20, ACC20_1) == "24950.00"
    assert balance(client, C20, ACC20_2) == "19830.00"


def test_balance_auth_header_and_ownership_errors(client):
    # [Баланс: 401] нет токена; договорённость: нет X-Request-ID → 400;
    # [Баланс: 403] «Счёт принадлежит другому клиенту»: счёт клиента 20 по токену клиента 21
    url = f"/api/v1/accounts/{ACC20_2}/balance"
    assert_balance_error(client.get(url, headers=hdr(C20, auth=False)), 401)
    assert client.get(url, headers=hdr(C20, request_id=False)).status_code == 400
    h = hdr(C21)
    assert_balance_error(client.get(url, headers=h), 403, request_id=h["X-Request-ID"])
    h = hdr(C24)  # клиент без счетов
    assert_balance_error(client.get(f"/api/v1/accounts/{ACC20_1}/balance", headers=h), 403,
                         request_id=h["X-Request-ID"])


def test_balance_with_malformed_iban_is_400(client):
    # [Баланс: 400] «некорректный формат IBAN (не соответствует маске BY ...)»
    h = hdr(C20)
    r = client.get("/api/v1/accounts/NOT-AN-IBAN/balance", headers=h)
    assert_balance_error(r, 400, request_id=h["X-Request-ID"])


def test_balance_of_account_missing_in_balance_table_is_404(client):
    # [Баланс: 404 + пример тела] счёт клиента 2000000022 из clients.json, которого нет в таблице балансов
    h = hdr(C22)
    r = client.get(f"/api/v1/accounts/{ACC22_NO_BALANCE}/balance", headers=h)
    body = assert_balance_error(r, 404, request_id=h["X-Request-ID"], code="ACCOUNT_NOT_FOUND")
    assert ACC22_NO_BALANCE in body["error"]["message"]


# ================================================================ Контрагенты

def test_counterparties_list_matches_fixtures(client):
    # [Контрагенты: структура 200 OK] массив объектов counterparty_id/name/unp/account/bank/bic;
    # [200] «если контрагентов нет, возвращается пустой массив []» (2000000023 без связей)
    r = client.get(f"/api/v1/clients/{C20}/counterparties", headers=hdr(C20))
    assert r.status_code == 200, r.text
    key = lambda cp: (cp["counterparty_id"], cp["account"])  # noqa: E731
    assert sorted(r.json(), key=key) == sorted(fixture_counterparties(C20), key=key)
    assert {cp["counterparty_id"] for cp in r.json()} == {"CP-001", "CP-002", "CP-003"}
    r = client.get(f"/api/v1/clients/{C23}/counterparties", headers=hdr(C23))
    assert r.status_code == 200 and r.json() == []


def test_counterparties_duplicate_cp007_has_two_accounts(client):
    # Данные fixtures: CP-007 у клиента 2000000030 встречается дважды с разными счетами
    r = client.get(f"/api/v1/clients/{C30}/counterparties", headers=hdr(C30), params={"unp": "200000107"})
    assert r.status_code == 200, r.text
    rows = r.json()
    assert len(rows) == 2
    assert {cp["counterparty_id"] for cp in rows} == {"CP-007"}
    assert {cp["account"] for cp in rows} == {"BY96BPSB30121962750139390000", "BY47BPSB30121962750139400000"}


def test_counterparties_filter_by_name_is_partial_and_case_insensitive(client):
    # [Контрагенты: query name] частичное регистронезависимое совпадение (кириллица: «астра» → «ООО АСТРА»)
    r = client.get(f"/api/v1/clients/{C30}/counterparties", headers=hdr(C30), params={"name": "астра"})
    assert r.status_code == 200, r.text
    assert {cp["name"] for cp in r.json()} == {"ООО АСТРА"}
    assert len(r.json()) == 2
    r = client.get(f"/api/v1/clients/{C30}/counterparties", headers=hdr(C30), params={"name": "мИкР"})
    assert {cp["counterparty_id"] for cp in r.json()} == {"CP-010"}


def test_counterparties_filter_by_unp_is_exact_and_combines_with_name(client):
    # [Контрагенты: query unp] точное совпадение УНП — префикс ничего не находит
    url = f"/api/v1/clients/{C30}/counterparties"
    r = client.get(url, headers=hdr(C30), params={"unp": "20000010"})
    assert r.status_code == 200 and r.json() == []
    # УНП контрагента, не связанного с клиентом, тоже не находится
    r = client.get(url, headers=hdr(C30), params={"unp": CP001["unp"]})
    assert r.status_code == 200 and r.json() == []
    # [query unp + name] оба фильтра применяются одновременно
    r = client.get(url, headers=hdr(C30), params={"unp": "200000107", "name": "каппа"})
    assert r.status_code == 200 and r.json() == []
    r = client.get(url, headers=hdr(C30), params={"unp": "200000109", "name": "каппа"})
    assert [cp["counterparty_id"] for cp in r.json()] == ["CP-009"]


def test_counterparties_auth_header_and_not_found_errors(client):
    # [Контрагенты: 401, 400 (нет X-Request-ID), 403, 404 + пример тела]
    url = f"/api/v1/clients/{C20}/counterparties"
    assert_std_error(client.get(url, headers=hdr(C20, auth=False)), 401, url)
    assert_std_error(client.get(url, headers=hdr(C20, request_id=False)), 400, url)
    assert_std_error(client.get(url, headers=hdr(C21)), 403, url)
    url404 = f"/api/v1/clients/{UNKNOWN_CLIENT}/counterparties"
    assert_std_error(client.get(url404, headers=hdr(UNKNOWN_CLIENT)), 404, url404)


# ================================================================ Документы: чтение

def test_documents_list_matches_fixtures(client):
    # [Документы: структура 200 OK] + данные fixtures: у 2000000020 шесть исполненных документов
    docs = list_docs(client, C20)
    assert len(docs) == 6
    expected = {d["id"]: d for d in DOCUMENTS[C20]}
    assert {d["id"] for d in docs} == set(expected)
    for d in docs:
        e = expected[d["id"]]
        assert attr_map(d) == attr_map(e)
        assert {k: v for k, v in d.items() if k != "attributes"} == {k: v for k, v in e.items() if k != "attributes"}
        assert_status(d, ST_EXECUTED)


def test_documents_filter_by_status_doc_type_and_favorite(client):
    # [Документы: query statusId, docType, isFavorite]; клиент без документов → [] [200]
    assert list_docs(client, C23) == []
    assert len(list_docs(client, C20, statusId=ST_EXECUTED)) == 6
    assert list_docs(client, C20, statusId=ST_DRAFT) == []
    assert len(list_docs(client, C20, docType="PAYDOCBY")) == 6
    fav = {d["id"] for d in DOCUMENTS[C20] if d["isFavorite"]}
    assert fav == {20095193, 20095196}
    assert {d["id"] for d in list_docs(client, C20, isFavorite="true")} == fav
    assert {d["id"] for d in list_docs(client, C20, isFavorite="false")} == {d["id"] for d in DOCUMENTS[C20]} - fav
    assert {d["id"] for d in list_docs(client, C20, statusId=ST_EXECUTED, isFavorite="true")} == fav


def test_documents_filter_by_date_range(client):
    # [Документы: query dateFrom/dateTo, YYYY-MM-DD]; фильтр по COMMON_COLUMNS_DOC_DATE
    assert {d["id"] for d in list_docs(client, C20, dateFrom="2026-11-14")} == {20095195, 20095196, 20095197}
    assert {d["id"] for d in list_docs(client, C20, dateTo="2026-11-12")} == {20095192, 20095193}
    # границы включительно
    assert [d["id"] for d in list_docs(client, C20, dateFrom="2026-11-13", dateTo="2026-11-13")] == [20095194]


def test_documents_pagination_limit_offset(client):
    # [Документы: query limit/offset] страницы не пересекаются и вместе дают весь список
    p1 = list_docs(client, C20, limit=4, offset=0)
    p2 = list_docs(client, C20, limit=4, offset=4)
    p3 = list_docs(client, C20, limit=4, offset=8)
    assert len(p1) == 4 and len(p2) == 2 and p3 == []
    ids = [d["id"] for d in p1 + p2]
    assert len(set(ids)) == 6 and set(ids) == {d["id"] for d in DOCUMENTS[C20]}
    assert len(list_docs(client, C20, limit=1)) == 1
    assert len(list_docs(client, C20, limit=100)) == 6


def test_documents_default_limit_is_20(client):
    # [Документы: limit] «по умолчанию 20, макс. 100»: 6 исполненных + 15 черновиков = 21
    for _ in range(15):
        create_doc(client, C20)
    assert len(list_docs(client, C20)) == 20
    assert len(list_docs(client, C20, limit=100)) == 21
    assert len(list_docs(client, C20, offset=20)) == 1


def test_documents_invalid_query_params_are_400(client):
    # [Документы: 400] «невалидные даты фильтрации»; limit вне 1..100 [query limit, «макс. 100»]
    url = f"/api/v1/clients/{C20}/documents"
    for params in ({"dateFrom": "2026-11-32"}, {"dateTo": "11.11.2026"}, {"limit": 0}, {"limit": 101}):
        assert_std_error(client.get(url, headers=hdr(C20), params=params), 400, url)


def test_documents_list_auth_and_header_errors(client):
    # [Документы: 401, 400 (нет X-Request-ID), 403, 404]
    url = f"/api/v1/clients/{C20}/documents"
    assert_std_error(client.get(url, headers=hdr(C20, auth=False)), 401, url)
    assert_std_error(client.get(url, headers=hdr(C20, request_id=False)), 400, url)
    assert_std_error(client.get(url, headers=hdr(C21)), 403, url)
    url404 = f"/api/v1/clients/{UNKNOWN_CLIENT}/documents"
    assert_std_error(client.get(url404, headers=hdr(UNKNOWN_CLIENT)), 404, url404)


# ================================================================ Создание документа

def test_create_document_returns_201_location_and_id(client):
    # [Создание: 201] «В заголовке Location — URI созданного документа, в теле — id»
    h = hdr(C20, **idem())
    r = client.post(f"/api/v1/clients/{C20}/documents", headers=h,
                    json={"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER})
    assert r.status_code == 201, r.text
    doc_id = r.json()["id"]
    assert isinstance(doc_id, int)
    assert r.headers["Location"].endswith(f"/api/v1/clients/{C20}/documents/{doc_id}")
    # новый документ — черновик 17001 [Статусы документов]
    doc = get_doc(client, C20, doc_id)
    assert_status(doc, ST_DRAFT)
    assert doc["docType"] == "PAYDOCBY"
    assert doc["serviceType"] == "MOBILE_CLIENT"
    assert doc["customerCreatorId"] == SIGNER
    assert doc["isFavorite"] is False
    assert [d["id"] for d in list_docs(client, C20, statusId=ST_DRAFT)] == [doc_id]


def test_create_document_without_idempotency_key_or_bad_json_is_400(client):
    # [Создание: 400] «отсутствует обязательный заголовок» (X-Idempotency-Key) и «Некорректный синтаксис JSON»
    url = f"/api/v1/clients/{C20}/documents"
    r = client.post(url, headers=hdr(C20),
                    json={"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER})
    assert_std_error(r, 400, url)
    h = hdr(C20, **idem(), **{"Content-Type": "application/json"})
    assert_std_error(client.post(url, headers=h, content=b"{docType: PAYDOCBY"), 400, url)
    assert list_docs(client, C20, statusId=ST_DRAFT) == []


@pytest.mark.parametrize("body", [
    {"docType": "NOPE", "serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER},
    {"docType": "PAYDOCBY", "serviceType": "FAX_CLIENT", "customerCreatorId": SIGNER},
    {"serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER},
], ids=["bad-docType", "bad-serviceType", "missing-docType"])
def test_create_document_with_invalid_body_is_400(client, body):
    # [Создание: 400] «неверное значение docType/serviceType»
    url = f"/api/v1/clients/{C20}/documents"
    assert_std_error(client.post(url, headers=hdr(C20, **idem()), json=body), 400, url)


def test_create_document_auth_errors(client):
    # [Создание: 401, 403, 404]
    body = {"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER}
    url = f"/api/v1/clients/{C20}/documents"
    assert_std_error(client.post(url, headers=hdr(C20, auth=False, **idem()), json=body), 401, url)
    assert_std_error(client.post(url, headers=hdr(C21, **idem()), json=body), 403, url)
    url404 = f"/api/v1/clients/{UNKNOWN_CLIENT}/documents"
    assert_std_error(client.post(url404, headers=hdr(UNKNOWN_CLIENT, **idem()), json=body), 404, url404)


def test_create_document_idempotency_same_key_same_id(client):
    # [Создание: X-Idempotency-Key] повтор с тем же ключом и телом не создаёт дубликат; разные ключи — разные документы
    key = str(uuid.uuid4())
    first = create_doc(client, C20, key=key)
    assert create_doc(client, C20, key=key) == first
    assert len(list_docs(client, C20, statusId=ST_DRAFT)) == 1
    other = create_doc(client, C20)
    assert other != first
    assert {d["id"] for d in list_docs(client, C20, statusId=ST_DRAFT)} == {first, other}


def test_create_document_same_key_different_body_is_409(client):
    # [Создание: 409] «Повторный запрос с тем же X-Idempotency-Key, но с отличными параметрами»
    key = str(uuid.uuid4())
    create_doc(client, C20, key=key)
    url = f"/api/v1/clients/{C20}/documents"
    r = client.post(url, headers=hdr(C20, **{"X-Idempotency-Key": key}),
                    json={"docType": "PAYDOCBY", "serviceType": "INTERNET_CLIENT", "customerCreatorId": SIGNER})
    assert_std_error(r, 409, url)
    assert len(list_docs(client, C20, statusId=ST_DRAFT)) == 1


# ================================================================ Заполнение документа (PATCH)

def test_patch_with_all_required_attributes_makes_ready(client):
    # [Заполнение: 200] «переход из Черновик в Готов к подписанию при заполнении всех обязательных полей»
    doc_id = create_doc(client, C20)
    r = patch_doc(client, C20, doc_id, payment_attrs(), isFavorite=False)
    assert r.status_code == 200, r.text
    doc = r.json()
    assert {"id", "docType", "attributes", "status", "customerCreatorId", "serviceType", "isFavorite"} <= doc.keys()
    assert doc["id"] == doc_id
    assert_status(doc, ST_READY)
    expected = {a["enumName"]: a["value"] for a in payment_attrs()}
    assert expected.items() <= attr_map(doc).items()
    # то же видно при чтении списка
    assert_status(get_doc(client, C20, doc_id), ST_READY)


def test_patch_partial_keeps_draft_and_lists_missing(client):
    # [Заполнение: status.businessDescription] «перечень незаполненных обязательных полей для черновика»
    doc_id = create_doc(client, C20)
    r = patch_doc(client, C20, doc_id, [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "100.00"}])
    assert r.status_code == 200, r.text
    st = r.json()["status"]
    assert_status(r.json(), ST_DRAFT)
    desc = st["businessDescription"]
    assert isinstance(desc, str) and desc.strip()
    assert "PAYMENT_PURPOSE" in desc or "назначени" in desc.lower()
    assert "COMMON_COLUMNS_AMOUNT" not in desc


def test_patch_merges_with_previous_values(client):
    # [Заполнение: attributes] «Массив обновляемых или добавляемых атрибутов» — прежние значения сохраняются
    doc_id = create_doc(client, C20)
    all_attrs = payment_attrs()
    first = [a for a in all_attrs if a["enumName"] == "COMMON_COLUMNS_AMOUNT"]
    rest = [a for a in all_attrs if a["enumName"] != "COMMON_COLUMNS_AMOUNT"]
    assert_status(patch_doc(client, C20, doc_id, first).json(), ST_DRAFT)
    r = patch_doc(client, C20, doc_id, rest)
    assert r.status_code == 200, r.text
    assert_status(r.json(), ST_READY)
    assert attr_map(r.json())["COMMON_COLUMNS_AMOUNT"] == "1250.50"


@pytest.mark.parametrize("empty", [None, ""], ids=["null", "empty-string"])
def test_patch_clearing_required_attribute_returns_to_draft(client, empty):
    # [Заполнение: value] «Передача null или пустой строки "" очищает значение атрибута»
    doc_id = ready_doc(client)
    r = patch_doc(client, C20, doc_id, [{"enumName": "PAYMENT_PURPOSE", "value": empty}])
    assert r.status_code == 200, r.text
    assert_status(r.json(), ST_DRAFT)
    assert attr_map(r.json()).get("PAYMENT_PURPOSE") in (None, "")


def test_patch_is_favorite_updated_and_kept_when_omitted(client):
    # [Заполнение: isFavorite] «если не передано — сохраняется текущее значение»
    doc_id = create_doc(client, C20)
    r = patch_doc(client, C20, doc_id, payment_attrs(), isFavorite=True)
    assert r.json()["isFavorite"] is True
    r = patch_doc(client, C20, doc_id, [{"enumName": "COMMON_COLUMNS_DOC_NUMBER", "value": "2026302"}])
    assert r.status_code == 200 and r.json()["isFavorite"] is True
    assert doc_id in {d["id"] for d in list_docs(client, C20, isFavorite="true")}


def test_patch_duplicate_or_read_only_attribute_is_400(client):
    # [Заполнение: 400] «дублирование одинаковых enumName в одном запросе или попытка изменить
    # системный read-only атрибут» (дата приёма ставится банком)
    doc_id = create_doc(client, C20)
    url = f"/api/v1/clients/{C20}/documents/{doc_id}"
    r = patch_doc(client, C20, doc_id, [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "10.00"},
                                        {"enumName": "COMMON_COLUMNS_AMOUNT", "value": "20.00"}])
    assert_std_error(r, 400, url)
    r = patch_doc(client, C20, doc_id, [{"enumName": "COMMON_COLUMNS_DATE_RECEIVED", "value": "01.12.2026 10:00:00"}])
    assert_std_error(r, 400, url)


@pytest.mark.parametrize("amount", ["-100.00", "0.00", "0", "сто"], ids=["negative", "zero", "zero-int", "not-a-number"])
def test_patch_invalid_amount_is_422(client, amount):
    # [Заполнение: 422] «отрицательная сумма», договорённость: нулевая сумма тоже 422
    doc_id = create_doc(client, C20)
    url = f"/api/v1/clients/{C20}/documents/{doc_id}"
    assert_std_error(patch_doc(client, C20, doc_id, payment_attrs(amount=amount)), 422, url)
    assert_status(get_doc(client, C20, doc_id), ST_DRAFT)


@pytest.mark.parametrize("field,value", [
    ("COMMON_COLUMNS_CONTRAGENT_ACCOUNT", "BY00INVALID"),
    ("COMMON_COLUMNS_CUSTOMER_ACCOUNT", "BY00INVALID"),
    ("COMMON_COLUMNS_CUSTOMER_ACCOUNT", ACC21),
], ids=["contragent-bad-iban", "customer-bad-iban", "customer-account-of-other-client"])
def test_patch_bad_or_foreign_iban_is_422(client, field, value):
    # [Заполнение: 422] «неверный ключ IBAN»; договорённость: счёт списания должен принадлежать клиенту
    doc_id = create_doc(client, C20)
    r = patch_doc(client, C20, doc_id, payment_attrs(**{field: value}))
    assert_std_error(r, 422, f"/api/v1/clients/{C20}/documents/{doc_id}")


def test_patch_executed_or_signed_document_is_409(client):
    # [Заполнение: 409 + пример] «Исполнен» (17041) и подписанный документ (17020/17041) не редактируются
    fx = DOCUMENTS[C20][0]
    url = f"/api/v1/clients/{C20}/documents/{fx['id']}"
    r = patch_doc(client, C20, fx["id"], [{"enumName": "PAYMENT_PURPOSE", "value": "Правка"}])
    assert_std_error(r, 409, url)
    assert attr_map(get_doc(client, C20, fx["id"])) == attr_map(fx)

    doc_id = ready_doc(client)
    assert sign_doc(client, C20, doc_id).status_code == 200
    r = patch_doc(client, C20, doc_id, [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "1.00"}])
    assert_std_error(r, 409, f"/api/v1/clients/{C20}/documents/{doc_id}")


def test_patch_unknown_or_foreign_document_is_404(client):
    # [Заполнение: 404] «документ не найден (либо документ не принадлежит данному клиенту)»
    assert_std_error(patch_doc(client, C20, 99999999, payment_attrs()), 404)
    foreign = DOCUMENTS[C21][0]["id"]
    assert_std_error(patch_doc(client, C20, foreign, payment_attrs()), 404)


def test_patch_auth_and_header_errors(client):
    # [Заполнение: 401, 403] + договорённость: без X-Request-ID → 400
    doc_id = create_doc(client, C20)
    url = f"/api/v1/clients/{C20}/documents/{doc_id}"
    body = {"attributes": payment_attrs()}
    assert_std_error(client.patch(url, headers=hdr(C20, auth=False), json=body), 401, url)
    assert_std_error(client.patch(url, headers=hdr(C20, request_id=False), json=body), 400, url)
    assert_std_error(client.patch(url, headers=hdr(C21), json=body), 403, url)
    assert_status(get_doc(client, C20, doc_id), ST_DRAFT)


# ================================================================ Подписание

def test_sign_ready_document_accepts_with_date_received(client):
    # [Подписание: 200] статус 17020 «Принят банком», появился COMMON_COLUMNS_DATE_RECEIVED
    doc_id = ready_doc(client)
    r = sign_doc(client, C20, doc_id)
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["id"] == doc_id
    assert_status(doc, ST_ACCEPTED)
    attrs = attr_map(doc)
    assert DT_RE.match(attrs["COMMON_COLUMNS_DATE_RECEIVED"] or ""), attrs.get("COMMON_COLUMNS_DATE_RECEIVED")
    assert attrs["COMMON_COLUMNS_AMOUNT"] == "1250.50"


@pytest.mark.parametrize("sign_type", ["GOS_ECP", "MOBILE_ECP"])
def test_sign_with_certificate_types(client, sign_type):
    # [Подписание: signType, certificateSerial обязателен для GOS_ECP и MOBILE_ECP]
    doc_id = ready_doc(client)
    body = {"signerId": SIGNER, "signType": sign_type, "signature": b64("cms-signature"),
            "certificateSerial": "4A1B2C3D4E5F6789"}
    r = sign_doc(client, C20, doc_id, body)
    assert r.status_code == 200, r.text
    assert_status(r.json(), ST_ACCEPTED)


@pytest.mark.parametrize("body", [
    {"signerId": SIGNER, "signType": "PAPER", "signature": b64("x")},
    {"signerId": SIGNER, "signType": "OTP_SMS", "signature": "это не base64 !!!"},
    {"signType": "OTP_SMS", "signature": b64("123456")},
    {"signerId": SIGNER, "signType": "GOS_ECP", "signature": b64("cms-signature")},
    {"signerId": SIGNER, "signType": "MOBILE_ECP", "signature": b64("cms-signature")},
], ids=["bad-signType", "bad-base64", "missing-signerId", "gos-ecp-no-cert", "mobile-ecp-no-cert"])
def test_sign_with_invalid_body_is_400(client, body):
    # [Подписание: 400] «Нарушена структура JSON ... или неверный формат Base64 в поле signature»;
    # certificateSerial «обязателен для GOS_ECP и MOBILE_ECP»
    doc_id = ready_doc(client)
    assert_std_error(sign_doc(client, C20, doc_id, body), 400)
    assert_status(get_doc(client, C20, doc_id), ST_READY)


def test_sign_without_idempotency_key_is_400(client):
    # [Подписание: заголовки] X-Idempotency-Key обязателен
    doc_id = ready_doc(client)
    url = f"/api/v1/clients/{C20}/documents/{doc_id}/sign"
    assert_std_error(client.post(url, headers=hdr(C20), json=OTP_SIGN), 400, url)
    assert_status(get_doc(client, C20, doc_id), ST_READY)


def test_sign_incomplete_draft_is_409(client):
    # [Подписание: 409] «некорректный для подписания статус (например, неполный черновик)»
    doc_id = create_doc(client, C20)
    patch_doc(client, C20, doc_id, [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "10.00"}])
    r = sign_doc(client, C20, doc_id)
    assert_std_error(r, 409, f"/api/v1/clients/{C20}/documents/{doc_id}/sign")
    assert_status(get_doc(client, C20, doc_id), ST_DRAFT)


@pytest.mark.parametrize("raw", ["0000", "INVALID"])
def test_sign_with_rejected_signature_is_422(client, raw):
    # [Подписание: 422 + пример] криптопроверка не пройдена; в моке — подпись "0000" / "INVALID"
    doc_id = ready_doc(client)
    r = sign_doc(client, C20, doc_id, {"signerId": SIGNER, "signType": "OTP_SMS", "signature": b64(raw)})
    assert_std_error(r, 422, f"/api/v1/clients/{C20}/documents/{doc_id}/sign")
    assert_status(get_doc(client, C20, doc_id), ST_READY)
    assert balance(client, C20, ACC20_1) == "24950.00"


def test_sign_idempotent_same_key_same_body_debits_once(client):
    # [Подписание: X-Idempotency-Key] «защита от повторного списания средств при дублировании запроса»
    doc_id = ready_doc(client)
    key = str(uuid.uuid4())
    r1 = sign_doc(client, C20, doc_id, key=key)
    r2 = sign_doc(client, C20, doc_id, key=key)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    assert r2.json() == r1.json()
    assert balance(client, C20, ACC20_1) == "23699.50"   # 24950.00 − 1250.50 ровно один раз
    assert len(list_docs(client, C20, statusId=ST_EXECUTED)) == 7


def test_sign_idempotency_conflict_and_repeat_sign_are_409(client):
    # [Подписание: 409] «конфликт X-Idempotency-Key»; «Документ уже подписан ... или уже исполнен»
    doc_id = ready_doc(client)
    key = str(uuid.uuid4())
    assert sign_doc(client, C20, doc_id, key=key).status_code == 200
    other = {"signerId": SIGNER, "signType": "OTP_SMS", "signature": b64("654321")}
    assert_std_error(sign_doc(client, C20, doc_id, other, key=key), 409)
    assert_std_error(sign_doc(client, C20, doc_id), 409)
    assert_std_error(sign_doc(client, C20, DOCUMENTS[C20][0]["id"]), 409)
    assert balance(client, C20, ACC20_1) == "23699.50"   # списано один раз


def test_sign_auth_header_and_not_found_errors(client):
    # [Подписание: 401, 403, 404] + договорённость: без X-Request-ID → 400
    doc_id = ready_doc(client)
    url = f"/api/v1/clients/{C20}/documents/{doc_id}/sign"
    assert_std_error(client.post(url, headers=hdr(C20, auth=False, **idem()), json=OTP_SIGN), 401, url)
    assert_std_error(client.post(url, headers=hdr(C20, request_id=False, **idem()), json=OTP_SIGN), 400, url)
    assert_std_error(client.post(url, headers=hdr(C21, **idem()), json=OTP_SIGN), 403, url)
    assert_std_error(sign_doc(client, C20, 99999999), 404)
    assert_std_error(sign_doc(client, C20, DOCUMENTS[C21][0]["id"]), 404)   # документ другого клиента
    assert_status(get_doc(client, C20, doc_id), ST_READY)


# ================================================================ Полный цикл и исполнение

def test_full_cycle_create_patch_sign_execute_debits_balance(client):
    # [Создание 201] → [Заполнение 17010] → [Подписание 17020] → исполнение 17041 [Документы: атрибуты
    # COMMON_COLUMNS_DATE_EXECUTION, COMMON_COLUMNS_DOC_REFERENCE] → баланс счёта списания уменьшился
    assert balance(client, C20, ACC20_1) == "24950.00"
    doc_id = create_doc(client, C20)
    assert_status(get_doc(client, C20, doc_id), ST_DRAFT)
    r = patch_doc(client, C20, doc_id, payment_attrs(amount="1250.50"))
    assert_status(r.json(), ST_READY)
    r = sign_doc(client, C20, doc_id)
    assert r.status_code == 200, r.text
    assert_status(r.json(), ST_ACCEPTED)

    doc = get_doc(client, C20, doc_id)          # чтение документов запускает исполнение (MOCK_EXEC_DELAY=0)
    assert_status(doc, ST_EXECUTED)
    attrs = attr_map(doc)
    assert DT_RE.match(attrs["COMMON_COLUMNS_DATE_EXECUTION"] or "")
    assert DT_RE.match(attrs["COMMON_COLUMNS_DATE_RECEIVED"] or "")
    assert attrs["COMMON_COLUMNS_DOC_REFERENCE"]
    assert Decimal(balance(client, C20, ACC20_1)) == Decimal("24950.00") - Decimal("1250.50")
    assert balance(client, C20, ACC20_1) == "23699.50"
    assert balance(client, C20, ACC20_2) == "19830.00"   # второй счёт не тронут


def test_execution_triggered_by_balance_read(client):
    # Договорённость: исполнение наступает и при чтении баланса, а не только документов
    doc_id = ready_doc(client, account=ACC20_2, amount="830.00")
    assert sign_doc(client, C20, doc_id).status_code == 200
    assert balance(client, C20, ACC20_2) == "19000.00"
    assert_status(get_doc(client, C20, doc_id), ST_EXECUTED)
    assert balance(client, C20, ACC20_2) == "19000.00"   # повторное чтение не списывает ещё раз


def test_execution_rejected_when_insufficient_funds(client):
    # Статус 17050 «Отклонен», businessDescription — причина отказа [Документы: status.businessDescription]
    cp = CP014
    doc_id = ready_doc(client, cid=C32, account=ACC32_1, cp=cp, amount="500.00")
    assert sign_doc(client, C32, doc_id).status_code == 200
    doc = get_doc(client, C32, doc_id)
    assert_status(doc, ST_REJECTED)
    assert "средств" in (doc["status"]["businessDescription"] or "").lower()
    assert balance(client, C32, ACC32_1) == "110.00"
    # отклонённый документ тоже нельзя править [Заполнение: 409]
    assert_std_error(patch_doc(client, C32, doc_id, [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "1.00"}]), 409)


def test_execution_of_exact_balance_leaves_zero(client):
    # Граница: сумма ровно равна остатку — денег хватает, остаток 0.00
    doc_id = ready_doc(client, cid=C32, account=ACC32_2, cp=CP014, amount="95.00")
    assert sign_doc(client, C32, doc_id).status_code == 200
    assert_status(get_doc(client, C32, doc_id), ST_EXECUTED)
    assert balance(client, C32, ACC32_2) == "0.00"


# ================================================================ Сбои /mock/faults

def test_fault_injection_documents_500_once(client):
    # Договорённость /mock/faults; формат 500 — как у группы документов [Документы: 500]
    r = client.post("/mock/faults", json={"method": "GET", "path": "/documents", "status": 500, "count": 1})
    assert r.status_code < 300, r.text
    # неподходящие запросы сбой не расходуют
    assert client.get(f"/api/v1/clients/{C20}", headers=hdr(C20)).status_code == 200
    create_doc(client, C20)
    url = f"/api/v1/clients/{C20}/documents"
    assert_std_error(client.get(url, headers=hdr(C20)), 500, url)
    assert len(list_docs(client, C20, limit=100)) == 7


def test_fault_injection_count_and_clear(client):
    # count=N → N сбоев подряд; DELETE /mock/faults снимает оставшиеся
    client.post("/mock/faults", json={"method": "GET", "path": "/counterparties", "status": 500, "count": 3})
    url = f"/api/v1/clients/{C20}/counterparties"
    assert_std_error(client.get(url, headers=hdr(C20)), 500, url)
    assert_std_error(client.get(url, headers=hdr(C20)), 500, url)
    assert client.delete("/mock/faults").status_code < 300
    assert client.get(url, headers=hdr(C20)).status_code == 200


def test_fault_injection_on_create_then_retry_same_key_succeeds(client):
    # [Создание: 500] сбой при создании; повтор с тем же ключом даёт 201 и один документ
    client.post("/mock/faults", json={"method": "POST", "path": "/documents", "status": 500, "count": 1})
    key = str(uuid.uuid4())
    url = f"/api/v1/clients/{C20}/documents"
    body = {"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": SIGNER}
    assert_std_error(client.post(url, headers=hdr(C20, **{"X-Idempotency-Key": key}), json=body), 500, url)
    doc_id = create_doc(client, C20, key=key)
    assert [d["id"] for d in list_docs(client, C20, statusId=ST_DRAFT)] == [doc_id]


def test_fault_injection_balance_uses_balance_error_format(client):
    # [Баланс: 502 Bad Gateway] — ошибка в формате группы баланса
    client.post("/mock/faults", json={"method": "GET", "path": "/balance", "status": 502, "count": 1})
    h = hdr(C20)
    assert_balance_error(client.get(f"/api/v1/accounts/{ACC20_1}/balance", headers=h), 502,
                         request_id=h["X-Request-ID"])
    assert balance(client, C20, ACC20_1) == "24950.00"


# ================================================================ Неизменность исходных данных

def _fixtures_digest():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(FIXTURES.glob("*.json"))}


def test_fixture_files_not_modified_by_api_and_reset_restores_state(client):
    # Исходные данные fixtures не меняются: оплата идёт в рабочей БД, /mock/reset возвращает исходник
    before = _fixtures_digest()
    doc_id = ready_doc(client)
    assert sign_doc(client, C20, doc_id).status_code == 200
    assert balance(client, C20, ACC20_1) == "23699.50"
    patch_doc(client, C20, create_doc(client, C20), [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "5.00"}])
    assert _fixtures_digest() == before

    assert client.post("/mock/reset").status_code < 300
    assert balance(client, C20, ACC20_1) == "24950.00"
    assert {d["id"] for d in list_docs(client, C20, limit=100)} == {d["id"] for d in DOCUMENTS[C20]}


def test_all_clients_and_balances_match_fixtures(client):
    # Каждый клиент и каждый остаток из таблицы, однозначно принадлежащий клиенту, отдаются как в fixtures
    for cid, data in CLIENTS.items():
        r = client.get(f"/api/v1/clients/{cid}", headers=hdr(cid))
        assert r.status_code == 200, (cid, r.text)
        assert r.json() == data
    for b in BALANCES:
        cid, acc = b["clientId"], b["accountNumber"]
        owners = {x["clientId"] for x in BALANCES if x["accountNumber"] == acc}
        if acc not in CLIENTS[cid]["accounts"] or len(owners) > 1:
            continue  # спорные строки (счёт числится за несколькими клиентами) здесь не проверяем
        assert balance(client, cid, acc) == b["balance"], (cid, acc)


def test_all_documents_match_fixtures(client):
    # Документы всех клиентов совпадают с fixtures (id, статусы, атрибуты, избранное)
    for cid, docs in DOCUMENTS.items():
        got = {d["id"]: d for d in list_docs(client, cid, limit=100)}
        assert set(got) == {d["id"] for d in docs}, cid
        for e in docs:
            assert attr_map(got[e["id"]]) == attr_map(e)
            assert got[e["id"]]["status"] == e["status"]
            assert got[e["id"]]["isFavorite"] == e["isFavorite"]
