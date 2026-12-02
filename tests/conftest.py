"""Обе службы в одном процессе: агент ходит в мок-банк через ASGI-транспорт, без сети и без модели."""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = Path(tempfile.mkdtemp(prefix="daver-test-"))
os.environ.update(CORE_DB=str(_tmp / "daver.db"), AUDIT_FILE=str(_tmp / "audit.jsonl"), DEMO_DATE="2026-11-24",
                  DEMO_TIME="10:30", DAVER_CLOCK="frozen", DAVER_CLOCK_FILE=str(_tmp / "clock_epoch"),
                  DAVER_NLU="rules", DAVER_VOICE="off", DAVER_SESSIONS="off",
                  DAVER_SESSIONS_DIR=str(_tmp / "sessions"), DAVER_SCHEDULER_TICK="3600", MOCK_EXEC_DELAY="0")

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from bank_mock.app import app as bank_app  # noqa: E402
from bank_mock.state import BANK  # noqa: E402


class Agent:
    def __init__(self, client: TestClient):
        self.c = client

    def _stream(self, method, url, **kw) -> list[dict]:
        with self.c.stream(method, url, **kw) as r:
            assert r.status_code == 200, r.read()
            return [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]

    def say(self, text: str, client_id: int = 2000000020) -> list[dict]:
        return self._stream("POST", "/api/chat", json={"text": text, "client_id": client_id})

    def confirm(self, pid: str) -> list[dict]:
        return self._stream("POST", f"/api/pending/{pid}/confirm", json={})

    def otp(self, pid: str, code: str) -> list[dict]:
        return self._stream("POST", f"/api/pending/{pid}/otp", json={"code": code})

    @staticmethod
    def one(events, kind):
        found = [e for e in events if e["type"] == kind]
        assert found, f"нет события {kind}: {[e['type'] for e in events]}"
        return found[-1]

    @staticmethod
    def text(events) -> str:
        return " ".join(e.get("text", "") for e in events if e["type"] == "answer")


@pytest.fixture()
def agent():
    from core import app as core_module, store
    BANK.reset()
    store.reset()
    core_module.set_bank_transport(httpx.AsyncClient(transport=httpx.ASGITransport(app=bank_app),
                                                     base_url="http://bank"))
    with TestClient(core_module.app) as c:
        yield Agent(c)
