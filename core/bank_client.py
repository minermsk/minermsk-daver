"""Адаптер к API банка по спецификации хакатона. Каждый вызов попадает в журнал аудита.

Заголовки: Authorization (JWT), X-Request-ID (UUID на каждый вызов), X-Idempotency-Key для
создания и подписания документов. Чтобы подключить настоящий ДБО, достаточно поменять BANK_URL
и способ получения токена: остальной код агента о банке не знает.
"""
from __future__ import annotations

import time
import uuid

import httpx

from core import audit, config, session

STATUS_TEXT = {400: "запрос не прошёл проверку банка", 401: "банк не принял авторизацию",
               403: "нет прав на эти данные", 404: "данные не найдены", 409: "конфликт состояния документа",
               422: "банк отклонил реквизиты", 500: "внутренняя ошибка банка", 502: "банковская система недоступна",
               503: "банк временно недоступен",
               504: "банк не ответил вовремя"}


class BankError(Exception):
    def __init__(self, status: int, message: str, *, method: str, path: str, request_id: str, code: str | None = None):
        super().__init__(message)
        self.status, self.message, self.method, self.path, self.request_id, self.code = \
            status, message, method, path, request_id, code

    @property
    def human(self) -> str:
        return STATUS_TEXT.get(self.status, f"ошибка {self.status}")

    @property
    def transient(self) -> bool:
        return self.status >= 500


class BankClient:
    def __init__(self, client_id: int, run_id: str | None = None, http: httpx.AsyncClient | None = None):
        self.client_id = client_id
        self.run_id = run_id
        self._http = http or httpx.AsyncClient(base_url=config.BANK_URL, timeout=10)
        self.calls: list[dict] = []          # что агент получил за этот запуск — для объяснения

    def _headers(self, idem: str | None = None) -> tuple[dict, str]:
        rid = str(uuid.uuid4())
        h = {"Authorization": f"Bearer demo.{self.client_id}", "X-Request-ID": rid, **session.bank_headers()}
        if idem:
            h["X-Idempotency-Key"] = idem
        return h, rid

    async def _call(self, method: str, path: str, *, params=None, json=None, idem=None, summary=None):
        headers, rid = self._headers(idem)
        params = {k: v for k, v in (params or {}).items() if v is not None}
        t0 = time.perf_counter()
        try:
            r = await self._http.request(method, path, params=params, json=json, headers=headers)
        except httpx.TransportError as e:
            ms = int((time.perf_counter() - t0) * 1000)
            if self.run_id:   # журнал — для действий агента; экранные панели его не засоряют
                audit.log("api_call", client_id=self.client_id, run_id=self.run_id, request_id=rid, method=method,
                          path=path, status_code=0, duration_ms=ms, data={"error": f"нет соединения: {type(e).__name__}"})
            self.calls.append({"method": method, "path": path, "status": 0, "request_id": rid, "ms": ms})
            raise BankError(503, "Банк не отвечает: нет соединения", method=method, path=path, request_id=rid)
        ms = int((time.perf_counter() - t0) * 1000)
        body = None
        try:
            body = r.json()
        except ValueError:
            pass
        ok = r.status_code < 400
        info = {"params": params} if params else {}
        if ok and summary:
            info["result"] = summary(body)
        if not ok:
            info["error"] = _message(body) or r.text[:200]
        if self.run_id:
            audit.log("api_call", client_id=self.client_id, run_id=self.run_id, request_id=rid, method=method,
                      path=path, status_code=r.status_code, duration_ms=ms, data=info)
        self.calls.append({"method": method, "path": path, "status": r.status_code, "request_id": rid, "ms": ms,
                           "params": params, "result": info.get("result"), "error": info.get("error")})
        if not ok:
            code = (body or {}).get("error", {}).get("code") if isinstance((body or {}).get("error"), dict) else None
            raise BankError(r.status_code, _message(body) or f"HTTP {r.status_code}", method=method, path=path,
                            request_id=rid, code=code)
        return body, r

    # --- эндпоинты спецификации ---
    async def client(self):
        body, _ = await self._call("GET", f"/api/v1/clients/{self.client_id}",
                                   summary=lambda b: f"{b['name']}, счетов: {len(b.get('accounts') or [])}")
        return body

    async def balance(self, account: str):
        body, _ = await self._call("GET", f"/api/v1/accounts/{account}/balance",
                                   summary=lambda b: f"остаток {b['balance']} {b['currency']['alphaCode']}")
        return body

    async def counterparties(self, unp: str | None = None, name: str | None = None):
        body, _ = await self._call("GET", f"/api/v1/clients/{self.client_id}/counterparties",
                                   params={"unp": unp, "name": name}, summary=lambda b: f"контрагентов: {len(b)}")
        return body

    async def documents(self, **filters) -> list[dict]:
        """Все страницы: limit=100 и смещение, пока банк отдаёт полные страницы."""
        out, offset = [], 0
        while True:
            page, _ = await self._call("GET", f"/api/v1/clients/{self.client_id}/documents",
                                       params={**filters, "limit": 100, "offset": offset},
                                       summary=lambda b: f"документов: {len(b)}")
            out.extend(page)
            if len(page) < 100:
                return out
            offset += 100

    async def create_document(self, idem: str):
        body, r = await self._call("POST", f"/api/v1/clients/{self.client_id}/documents", idem=idem,
                                   json={"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT",
                                         "customerCreatorId": config.SIGNER_ID},
                                   summary=lambda b: f"создан черновик id {b['id']}")
        return body["id"]

    async def fill_document(self, doc_id: int, attributes: list[dict]):
        body, _ = await self._call("PATCH", f"/api/v1/clients/{self.client_id}/documents/{doc_id}",
                                   json={"attributes": attributes},
                                   summary=lambda b: f"статус «{b['status']['name']}»")
        return body

    async def sign_document(self, doc_id: int, signature_b64: str, idem: str):
        body, _ = await self._call("POST", f"/api/v1/clients/{self.client_id}/documents/{doc_id}/sign", idem=idem,
                                   json={"signerId": config.SIGNER_ID, "signType": "OTP_SMS", "signature": signature_b64},
                                   summary=lambda b: f"статус «{b['status']['name']}»")
        return body


def _message(body) -> str | None:
    if not isinstance(body, dict):
        return None
    if isinstance(body.get("error"), dict):
        return body["error"].get("message")
    return body.get("message")
