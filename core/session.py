"""Демо-сессии: у каждого браузера своё демо.

Судьи открывают Давера со своих телефонов. Чтобы черновик одного не появлялся у другого, браузер
получает cookie daver_sid. По ней агент ведёт для этого браузера отдельную базу (запуски, черновики,
диалог, журнал), а в мок-банк передаёт заголовок X-Demo-Session: банк держит для сессии свою копию
данных организаторов. Без cookie (тесты, curl, DAVER_SESSIONS=off) всё работает как раньше, в общей базе.
"""
from __future__ import annotations

import re
import secrets
from contextvars import ContextVar
from pathlib import Path

from core import config

COOKIE = "daver_sid"
HEADER = "X-Demo-Session"
MAX_AGE = 7 * 24 * 3600
_SID = re.compile(r"^[a-f0-9]{32}$")

current: ContextVar[str] = ContextVar("daver_session", default="")
_ready: set[str] = set()


def valid(sid: str | None) -> bool:
    return bool(sid and _SID.match(sid))


def db_path(sid: str | None = None) -> Path:
    sid = current.get() if sid is None else sid
    return config.SESSIONS_DIR / f"{sid}.db" if sid else config.CORE_DB


def audit_path(sid: str | None = None) -> Path:
    sid = current.get() if sid is None else sid
    return config.SESSIONS_DIR / f"{sid}.jsonl" if sid else config.AUDIT_FILE


def bank_headers() -> dict:
    sid = current.get()
    return {HEADER: sid} if sid else {}


def all_ids() -> list[str]:
    """Сессии, у которых уже есть база: по ним проходит проверка просроченных подтверждений."""
    if not config.SESSIONS_DIR.exists():
        return []
    return [p.stem for p in config.SESSIONS_DIR.glob("*.db") if valid(p.stem)]


def _ensure(sid: str) -> None:
    if sid in _ready and db_path(sid).exists():
        return
    from core import store
    token = current.set(sid)
    try:
        store.init()
    finally:
        current.reset(token)
    _ready.add(sid)


def forget(sid: str) -> None:
    _ready.discard(sid)


def _cookie(scope) -> str | None:
    for k, v in scope.get("headers", []):
        if k == b"cookie":
            for part in v.decode("latin-1").split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE:
                    return value
    return None


class SessionMiddleware:
    """Чистый ASGI: значение сессии видно во всём запросе, включая поток событий чата."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not config.SESSIONS or scope["type"] != "http" or not (path == "/" or path.startswith("/api/")):
            return await self.app(scope, receive, send)
        sid = _cookie(scope)
        fresh = not valid(sid)
        if fresh:
            sid = secrets.token_hex(16)
        token = current.set(sid)
        try:
            if path.startswith("/api/"):
                _ensure(sid)

            async def send_with_cookie(message):
                if fresh and message["type"] == "http.response.start":
                    cookie = f"{COOKIE}={sid}; Path=/; Max-Age={MAX_AGE}; HttpOnly; SameSite=Lax"
                    message = {**message, "headers": [*message.get("headers", []), (b"set-cookie", cookie.encode())]}
                await send(message)

            await self.app(scope, receive, send_with_cookie)
        finally:
            current.reset(token)
