"""Демо-сессии: два браузера не видят черновиков, журнала и сбоев друг друга."""
import httpx
import pytest
from fastapi.testclient import TestClient

from bank_mock.app import app as bank_app
from bank_mock.state import BANKS
from core import config, session


@pytest.fixture()
def two_browsers(monkeypatch):
    from core import app as core_module
    monkeypatch.setattr(config, "SESSIONS", True)
    core_module.set_bank_transport(httpx.AsyncClient(transport=httpx.ASGITransport(app=bank_app),
                                                     base_url="http://bank"))
    with TestClient(core_module.app) as a, TestClient(core_module.app) as b:
        yield a, b


def _draft(c: TestClient) -> str:
    with c.stream("POST", "/api/chat", json={"text": "Повтори последний платёж Альфе"}) as r:
        events = [line for line in r.iter_lines() if line.startswith("data: ")]
    import json
    confirm = [json.loads(e[6:]) for e in events if '"confirm"' in e]
    assert confirm, events
    return confirm[-1]["pending_id"]


def _drafts(c: TestClient) -> list:
    docs = c.get("/api/documents").json()["documents"]
    return [d for d in docs if d.get("by_agent")]


def test_each_browser_gets_own_cookie(two_browsers):
    a, b = two_browsers
    a.get("/api/health")
    b.get("/api/health")
    sa, sb = a.cookies.get(session.COOKIE), b.cookies.get(session.COOKIE)
    assert session.valid(sa) and session.valid(sb) and sa != sb


def test_draft_of_one_browser_is_invisible_to_another(two_browsers):
    a, b = two_browsers
    _draft(a)
    assert _drafts(a), "у первого браузера черновик есть"
    assert not _drafts(b), "у второго браузера чужого черновика нет"
    a_audit = a.get("/api/audit").json()["events"]
    b_audit = b.get("/api/audit").json()["events"]
    assert any(e["kind"] == "draft_created" for e in a_audit)
    assert not any(e["kind"] == "draft_created" for e in b_audit)


def test_pending_of_one_browser_cannot_be_confirmed_by_another(two_browsers):
    a, b = two_browsers
    pid = _draft(a)
    r = b.post(f"/api/pending/{pid}/confirm", json={})
    assert r.status_code == 404 or "не найден" in r.text.lower() or '"error"' in r.text


def test_fault_and_reset_stay_inside_session(two_browsers):
    a, b = two_browsers
    _draft(b)
    a.post("/api/demo/fault", json={"target": "balance", "status": 503})
    sid_a, sid_b = a.cookies.get(session.COOKIE), b.cookies.get(session.COOKIE)
    assert BANKS.get(sid_a).faults and not BANKS.get(sid_b).faults
    a.delete("/api/demo/fault")
    r = a.post("/api/admin/reset")
    assert r.status_code == 200 and r.json()["scope"] == "session"
    assert _drafts(b), "сброс одного браузера не стёр черновик другого"
