"""Платёж без чата: пять способов, проверки формы и тот же путь «Подтвердить» → код из SMS → подпись."""
import re

import pytest

from bank_mock.state import BANK
from core import payforms
from tests.conftest import Agent

ACC1, ACC2 = "BY02BPSB30121962750139330010", "BY03BPSB30121692710539330020"


def pay(agent, **form):
    return agent._stream("POST", "/api/pay", json=form)


def confirm_and_sign(agent, events):
    pid = Agent.one(events, "confirm")["pending_id"]
    ev = agent.confirm(pid)
    code = re.search(r"Код (\d{4})", Agent.one(ev, "otp")["sms"]).group(1)
    return pid, agent.otp(pid, code)


def doc_attrs(doc_id):
    return {a["enumName"]: a["value"] for a in BANK.documents[doc_id]["doc"]["attributes"]}


def test_options_list_kinds_accounts_and_catalog(agent):
    o = agent.c.get("/api/pay/options").json()
    assert set(o["kinds"]) == {"requisites", "counterparty", "card", "erip", "own"}
    assert o["accounts"] == [ACC1, ACC2] and o["balances"][ACC1] == 2495000
    assert any(c["name"] == "ООО Альфа" for c in o["counterparties"])
    assert any(s["group"] == "ФСЗН" for s in o["erip"])


def test_requisites_payment_goes_through_confirmation_and_sms(agent):
    ev = pay(agent, kind="requisites", debit=ACC1, amount="1 250,50", purpose="Оплата по счёту № 7 за ремонт",
             name="ООО Ремонт", unp="190000017", account="BY18BPSB30120000000000000777", bic="")
    card = Agent.one(ev, "confirm")
    d = card["draft"]
    assert d["amount"] == 125050 and d["contragent"] == "ООО Ремонт" and d["bic"] == "BPSBBY2X"
    assert d["customer_account"] == ACC1
    assert BANK.documents[d["doc_id"]]["doc"]["status"]["id"] == 17010      # черновик, не подписан
    pid, ev = confirm_and_sign(agent, ev)
    assert "Принят банком" in Agent.text(ev) or "отправлен" in Agent.text(ev)
    assert BANK.documents[d["doc_id"]]["doc"]["status"]["id"] in (17020, 17041)


def test_counterparty_from_directory(agent):
    o = agent.c.get("/api/pay/options").json()
    alfa = next(c for c in o["counterparties"] if c["name"] == "ООО Альфа")
    ev = pay(agent, kind="counterparty", debit=ACC2, amount="100", purpose="Доплата по договору № 12",
             counterparty=alfa["id"])
    d = Agent.one(ev, "confirm")["draft"]
    assert d["contragent_account"] == alfa["account"] and d["account_from"] == "справочник"


def test_card_transfer_masks_number_and_checks_luhn(agent):
    bad = agent.c.post("/api/pay/validate", json={"kind": "card", "debit": ACC1, "amount": "50",
                                                  "card": "4255 1900 0000 0001", "holder": "Васин Александр"}).json()
    assert not bad["ok"] and "card" in bad["errors"]
    ev = pay(agent, kind="card", debit=ACC1, amount="500", card="4111 1111 1111 1111", holder="Васин Александр")
    d = Agent.one(ev, "confirm")["draft"]
    a = doc_attrs(d["doc_id"])
    assert "4111 •••• •••• 1111" in a["PAYMENT_PURPOSE"] and "1111111111" not in a["PAYMENT_PURPOSE"]
    assert d["card_system"] == "Visa"


def test_erip_service_with_account_field(agent):
    bad = agent.c.post("/api/pay/validate", json={"kind": "erip", "debit": ACC1, "amount": "20",
                                                  "service": "mts", "erip_value": "12345"}).json()
    assert bad["errors"] == {"erip_value": "Номер телефона: +375 33 123 45 67"}
    ev = pay(agent, kind="erip", debit=ACC1, amount="300,30", service="fszn", erip_value="791006979")
    d = Agent.one(ev, "confirm")["draft"]
    assert d["contragent"] == "ЕРИП: ФСЗН — Взносы ИП за себя"
    assert "УНП плательщика: 791006979" in doc_attrs(d["doc_id"])["PAYMENT_PURPOSE"]


def test_between_own_accounts(agent):
    ev = pay(agent, kind="own", debit=ACC1, amount="1000", to=ACC2)
    d = Agent.one(ev, "confirm")["draft"]
    assert d["contragent_account"] == ACC2 and d["unp"] == "791006979"
    same = agent.c.post("/api/pay/validate", json={"kind": "own", "debit": ACC1, "amount": "1", "to": ACC1}).json()
    assert "to" in same["errors"]


@pytest.mark.parametrize("form, field", [
    ({"kind": "requisites", "amount": "10", "name": "ООО Ромашка", "unp": "1234", "account": "BY18BPSB30120000000000000777",
      "purpose": "x"}, "unp"),
    ({"kind": "requisites", "amount": "10", "name": "ООО Ромашка", "unp": "190000017",
      "account": "BY19BPSB30120000000000000777", "purpose": "x"}, "account"),           # контрольная сумма
    ({"kind": "requisites", "amount": "-5", "name": "ООО Ромашка", "unp": "190000017",
      "account": "BY18BPSB30120000000000000777", "purpose": "x"}, "amount"),
    ({"kind": "requisites", "amount": "10", "name": "ООО Ромашка", "unp": "190000017",
      "account": "BY18BPSB30120000000000000777", "purpose": ""}, "purpose"),
    ({"kind": "card", "amount": "10", "card": "4111111111111111", "holder": "Вася"}, "holder"),
])
def test_form_errors_point_to_field(agent, form, field):
    r = agent.c.post("/api/pay/validate", json={"debit": ACC1, **form}).json()
    assert not r["ok"] and field in r["errors"]


def test_not_enough_money_stops_before_draft(agent):
    before = len(BANK.documents)
    ev = pay(agent, kind="own", debit=ACC2, amount="999999", to=ACC1)
    ans = Agent.one(ev, "answer")
    assert "Черновик не создан" in ans["text"] and "amount" in ans["form_errors"]
    assert len(BANK.documents) == before


def test_form_payment_is_audited_like_chat(agent):
    ev = pay(agent, kind="own", debit=ACC1, amount="10", to=ACC2)
    confirm_and_sign(agent, ev)
    kinds = [r["kind"] for r in agent.c.get("/api/audit", params={"limit": 50}).json()["events"]]
    for k in ("draft_created", "confirmation_requested", "confirmation_given", "otp_sent", "payment_signed"):
        assert k in kinds


def test_iban_and_luhn_helpers():
    assert payforms.iban_ok("BY18BPSB30120000000000000777")
    assert not payforms.iban_ok("BY19BPSB30120000000000000777")
    assert payforms.luhn_ok("4111111111111111") and not payforms.luhn_ok("4111111111111112")
    assert payforms.card_system("9112380000000003") == "БЕЛКАРТ"
    assert payforms.parse_amount("1 250,5") == 125050 and payforms.parse_amount("abc") is None
