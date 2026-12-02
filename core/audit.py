"""Структурированный журнал для аудита: не транскрипт диалога, а записи операций.

Каждое событие пишется в SQLite (для интерфейса и «почему») и строкой JSON в data/audit.jsonl
(для выгрузки и внешних систем). Код из SMS в журнал не попадает.
"""
from __future__ import annotations

import hashlib
import json

from core import session, store
from shared import clock

KINDS = {
    "run_started": "Запрос принят",
    "intent_parsed": "Запрос разобран",
    "api_call": "Вызов API банка",
    "clarification_requested": "Задан уточняющий вопрос",
    "validation_failed": "Параметры не прошли проверку",
    "draft_created": "Черновик создан в банке",
    "confirmation_requested": "Запрошено подтверждение",
    "confirmation_given": "Подтверждение получено",
    "confirmation_declined": "Отказ от отправки",
    "confirmation_expired": "Подтверждение не получено (истёк срок)",
    "otp_sent": "Отправлен код подтверждения",
    "otp_failed": "Неверный код подтверждения",
    "payment_signed": "Платёж подписан и передан в банк",
    "error": "Ошибка",
    "general_answer": "Ответ на общий вопрос",
    "voice_transcribed": "Голос распознан",
    "explanation_given": "Дано объяснение",
    "run_finished": "Запрос обработан",
}


def requisites_hash(req: dict) -> str:
    """Отпечаток реквизитов: по нему видно, что подтвердили именно тот черновик, который показали."""
    keys = ("doc_id", "amount", "contragent", "unp", "contragent_account", "bic", "purpose", "customer_account")
    raw = json.dumps({k: req.get(k) for k in keys}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def log(kind: str, *, client_id=None, run_id=None, request_id=None, method=None, path=None, status_code=None,
        duration_ms=None, data: dict | None = None) -> dict:
    ev = {"ts": clock.iso(clock.now()), "kind": kind, "title": KINDS.get(kind, kind), "client_id": client_id,
          "run_id": run_id, "request_id": request_id, "method": method, "path": path,
          "status_code": status_code, "duration_ms": duration_ms, "data": data or {}}
    with store.tx() as conn:
        cur = conn.execute(
            "INSERT INTO audit (ts, client_id, run_id, kind, request_id, method, path, status_code, duration_ms, data)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ev["ts"], client_id, run_id, kind, request_id, method, path, status_code, duration_ms, store.dumps(ev["data"])))
        ev["id"] = cur.lastrowid
    path = session.audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return ev


def for_run(run_id: str) -> list[dict]:
    with store.tx() as conn:
        return store.rows(conn.execute("SELECT * FROM audit WHERE run_id=? ORDER BY id", (run_id,)))


def recent(client_id: int | None = None, limit: int = 200, kind: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM audit WHERE 1=1", []
    if client_id:
        sql += " AND client_id=?"
        args.append(client_id)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with store.tx() as conn:
        out = store.rows(conn.execute(sql, args))
    for e in out:
        e["title"] = KINDS.get(e["kind"], e["kind"])
    return out
