"""Хранилище агента: запуски с трассой для «почему», ожидающие подтверждения, состояние диалога, аудит."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from core import config, session

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    client_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    user_text TEXT NOT NULL,
    intent TEXT,
    nlu_source TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trace TEXT
);
CREATE TABLE IF NOT EXISTS steps (
    run_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    title TEXT NOT NULL,
    tool TEXT NOT NULL,
    summary TEXT,
    data TEXT,
    status TEXT NOT NULL,
    duration_ms INTEGER,
    started_at TEXT NOT NULL,
    PRIMARY KEY (run_id, idx)
);
CREATE TABLE IF NOT EXISTS pending (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    client_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ctx TEXT NOT NULL,
    resume_from INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'awaiting',
    otp_code TEXT,
    otp_expires_at TEXT,
    otp_attempts INTEGER NOT NULL DEFAULT 0,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS dialog (
    client_id INTEGER PRIMARY KEY,
    run_id TEXT,
    intent TEXT NOT NULL,
    awaiting TEXT NOT NULL,
    question TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    client_id INTEGER,
    run_id TEXT,
    kind TEXT NOT NULL,
    request_id TEXT,
    method TEXT,
    path TEXT,
    status_code INTEGER,
    duration_ms INTEGER,
    data TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_run ON audit(run_id);
CREATE INDEX IF NOT EXISTS ix_runs_client ON runs(client_id, created_at);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or session.db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def tx():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init() -> None:
    with tx() as conn:
        conn.executescript(SCHEMA)


def reset() -> None:
    """Сбрасывает базу текущей сессии (без сессии — общую). Чужие сессии не трогает."""
    p = session.db_path()
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(p) + suffix)
        if f.exists():
            f.unlink()
    a = session.audit_path()
    if a.exists():
        a.unlink()
    init()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)


def loads(s):
    return json.loads(s) if s else None


def row(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("ctx", "data", "intent", "trace", "awaiting"):
        if isinstance(d.get(k), str):
            try:
                d[k] = json.loads(d[k])
            except json.JSONDecodeError:
                pass
    return d


def rows(rs) -> list[dict]:
    return [row(r) for r in rs]
