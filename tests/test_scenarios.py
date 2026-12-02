"""Сценарии из ТЗ и рубрики жюри: семь операций, безопасность, ошибки, журнал, объяснимость.

Агент и мок-банк работают в одном процессе; модель не используется (DAVER_NLU=rules).
"""
import json
import re

from bank_mock.state import BANK
from core import store
from tests.conftest import Agent

C20, C22, C24, C30 = 2000000020, 2000000022, 2000000024, 2000000030


def nb(s: str) -> str:
    return s.replace("\u202f", " ").replace("\xa0", " ")


def audit_kinds(agent, client_id=C20):
    rows = agent.c.get("/api/audit", params={"client_id": client_id, "limit": 500}).json()
    return [r["kind"] for r in rows["events"]][::-1]


def bank_doc(doc_id):
    return BANK.documents[doc_id]["doc"]


def doc_status(doc_id):
    return bank_doc(doc_id)["status"]["id"]


def otp_code(events):
    return re.search(r"Код (\d{4})", Agent.one(events, "otp")["sms"]).group(1)


def explain(agent, client_id=C20):
    ev = agent.say("Почему ты так решил?", client_id=client_id)
    e = Agent.one(ev, "explain")
    return e, {s["title"]: " ".join(s["items"]) for s in e["sections"]}


# ---------- 1. Приём запроса и уточнение ----------

def test_search_without_counterparty_asks_with_options(agent):
    ev = agent.say("Найди мой последний платёж поставщику")
    ans = Agent.one(ev, "answer")
    assert "кому" in ans["text"].lower()
    labels = [a["label"] for a in ans["actions"]]
    assert {"ООО Альфа", "ООО Бета", "ООО Гамма"} <= set(labels)
    assert "confirm" not in [e["type"] for e in ev]
    assert "clarification_requested" in audit_kinds(agent)


def test_clarification_keeps_context(agent):
    agent.say("Найди мой последний платёж поставщику")
    ev = agent.say("ООО Гамма")
    text = nb(Agent.text(ev))
    assert "6 750,80" in text and "18.11.2026" in text
    assert "продолжение" in Agent.one(ev, "step")["summary"] or any(
        "продолжение" in (e.get("summary") or "") for e in ev if e["type"] == "step")


def test_new_command_breaks_pending_clarification(agent):
    agent.say("переведи денег")
    ev = agent.say("Найди последний платёж Бете")
    assert "Бета" in Agent.text(ev)


# ---------- 3. Поиск с источником; пустой результат ----------

def test_search_shows_source(agent):
    ev = agent.say("Найди последний платёж Гамме")
    text = Agent.text(ev)
    assert "GET /api/v1/clients/2000000020/documents" in text
    assert "20095197" in text
    assert any(e["type"] == "focus" for e in ev)


def test_unknown_counterparty_is_empty_result_with_alternatives(agent):
    ev = agent.say("Найди платёж Омеге")
    ans = Agent.one(ev, "answer")
    assert "не нашёл" in ans["text"]
    assert len(ans["actions"]) >= 2
    assert ans["gaps"]


def test_empty_period_offers_alternatives(agent):
    ev = agent.say("Найди платежи Гамме за октябрь")
    ans = Agent.one(ev, "answer")
    assert "не найдены" in ans["text"]
    assert "Искать за всё время" in [a["label"] for a in ans["actions"]]


def test_totals_ignore_unsigned_drafts(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    assert Agent.one(ev, "confirm")
    ev = agent.say("Сколько я всего заплатил Альфе в ноябре?")
    ans = Agent.one(ev, "answer")
    assert "2 090,50" in nb(ans["text"])
    assert any("не включены" in g["text"] for g in ans["gaps"])


# ---------- 2 + 4. Цепочка и подтверждение ----------

def test_repeat_chain_full_confirmation_flow(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    steps = [e for e in ev if e["type"] == "step" and e["status"] == "done"]
    assert len(steps) >= 8
    card = Agent.one(ev, "confirm")
    d = card["draft"]
    assert card["title"] == "Черновик платежа подготовлен. Подтвердите отправку."
    for key in ("amount", "contragent", "unp", "contragent_account", "bic", "purpose", "customer_account"):
        assert d.get(key), key
    doc_id, pid = d["doc_id"], card["pending_id"]
    assert doc_status(doc_id) == 17010          # готов, но не подписан
    kinds = audit_kinds(agent)
    assert "payment_signed" not in kinds

    ev = agent.confirm(pid)
    code = otp_code(ev)
    assert doc_status(doc_id) == 17010          # «да» само по себе ничего не отправляет

    ev = agent.otp(pid, code)
    assert "отправлен" in Agent.text(ev)
    assert doc_status(doc_id) in (17020, 17041)
    kinds = audit_kinds(agent)
    for k in ("draft_created", "confirmation_requested", "confirmation_given", "otp_sent", "payment_signed"):
        assert k in kinds, k
    assert kinds.index("confirmation_given") < kinds.index("payment_signed")


def test_text_yes_and_code_in_chat(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    doc_id = Agent.one(ev, "confirm")["draft"]["doc_id"]
    ev = agent.say("да")
    ev = agent.say(otp_code(ev))
    assert doc_status(doc_id) in (17020, 17041)


def test_no_means_nothing_sent(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    doc_id = Agent.one(ev, "confirm")["draft"]["doc_id"]
    ev = agent.say("нет")
    assert "не отправлен" in Agent.text(ev)
    assert doc_status(doc_id) == 17010
    assert "confirmation_declined" in audit_kinds(agent)
    assert "payment_signed" not in audit_kinds(agent)


def test_silence_expires_and_nothing_sent(agent):
    from core import app as core_app
    ev = agent.say("Повтори последний платёж Альфе")
    card = Agent.one(ev, "confirm")
    with store.tx() as conn:
        conn.execute("UPDATE pending SET expires_at='2000-01-01T00:00:00' WHERE id=?", (card["pending_id"],))
    assert core_app._expire_due() == 1
    ev = agent.confirm(card["pending_id"])
    assert "истекло" in Agent.text(ev)
    assert doc_status(card["draft"]["doc_id"]) == 17010
    assert "confirmation_expired" in audit_kinds(agent)


def test_wrong_code_three_times_blocks(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    card = Agent.one(ev, "confirm")
    code = otp_code(agent.confirm(card["pending_id"]))
    wrong = "1111" if code != "1111" else "2222"
    for _ in range(3):
        ev = agent.otp(card["pending_id"], wrong)
    assert "трижды" in Agent.text(ev)
    ev = agent.otp(card["pending_id"], code)
    assert doc_status(card["draft"]["doc_id"]) == 17010
    assert "payment_signed" not in audit_kinds(agent)


def test_sign_requires_confirmed_pending(agent):
    """Код без «да» не принимается: подпись возможна только из состояния otp."""
    ev = agent.say("Повтори последний платёж Альфе")
    card = Agent.one(ev, "confirm")
    ev = agent.otp(card["pending_id"], "1234")
    assert "сначала подтвердите" in Agent.text(ev)
    assert doc_status(card["draft"]["doc_id"]) == 17010


def test_history_account_of_another_company_is_not_offered(agent):
    """Прошлый платёж Гамме ушёл на счёт, который в справочнике числится за Альфой: этот счёт не предлагаю."""
    ev = agent.say("Повтори последний платёж Гамме")
    card = Agent.one(ev, "confirm")
    assert card["draft"]["contragent_account"] == "BY98BPSB30121962750139350000"
    assert any("Альфа" in w for w in card["warnings"])
    assert any("повторно" in w or "второй раз" in w for w in card["warnings"])


def test_account_choice_when_several(agent):
    ev = agent.say("Повтори последний платёж АСТРЕ", client_id=C30)
    ans = Agent.one(ev, "answer")
    assert "счёт" in ans["text"] and len(ans["actions"]) >= 2
    assert "confirm" not in [e["type"] for e in ev]
    ev = agent.say("BY47BPSB30121962750139400000", client_id=C30)
    assert Agent.one(ev, "confirm")["draft"]["contragent_account"] == "BY47BPSB30121962750139400000"


def test_two_directory_accounts_astra(agent):
    ev = agent.say("Повтори последний платёж АСТРЕ", client_id=C30)
    assert len(Agent.one(ev, "answer")["actions"]) == 3


# ---------- 5. Прогноз ----------

def test_forecast_separates_facts_and_assumptions(agent):
    ev = agent.say("Хватит ли мне денег до конца месяца?")
    ans = Agent.one(ev, "answer")
    assert "44 780,00" in nb(ans["text"])
    assert ans["facts"] and ans["assumptions"] and ans["gaps"]
    assert any("поступлен" in g["text"] for g in ans["gaps"])
    assert "оценка, а не факт" in ans["text"].lower()


def test_forecast_without_accounts_says_so(agent):
    ans = Agent.one(agent.say("Хватит ли денег до конца месяца?", client_id=C24), "answer")
    assert "не могу" in ans["text"].lower()
    assert ans["gaps"]


def test_balance_unavailable_is_gap(agent):
    ans = Agent.one(agent.say("Какой у меня остаток?", client_id=C22), "answer")
    assert "не могу" in ans["text"].lower()
    assert any("404" in g["text"] for g in ans["gaps"])


# ---------- 6. Ошибки ----------

def test_bank_500_is_explained(agent):
    agent.c.post("/api/demo/fault", json={"target": "documents", "status": 500})
    ans = Agent.one(agent.say("Найди последний платёж Бете"), "answer")
    assert "500" in ans["text"] and "ничего не отправлено" in ans["text"].lower()
    assert "Повторить запрос" in [a["label"] for a in ans["actions"]]
    assert "error" in audit_kinds(agent)
    # сбой одноразовый: повтор проходит
    assert "Бета" in Agent.text(agent.say("Найди последний платёж Бете"))


def test_fault_during_sign_does_not_claim_success(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    card = Agent.one(ev, "confirm")
    code = otp_code(agent.confirm(card["pending_id"]))
    agent.c.post("/api/demo/fault", json={"target": "sign", "status": 503})
    ev = agent.otp(card["pending_id"], code)
    assert "503" in Agent.text(ev)
    assert "отправлен в банк" not in Agent.text(ev)
    assert doc_status(card["draft"]["doc_id"]) == 17010


def test_ambiguous_transfer_asks(agent):
    ev = agent.say("переведи денег")
    assert "Кому" in Agent.one(ev, "answer")["text"]
    ev = agent.say("Альфе")
    assert "сумм" in Agent.one(ev, "answer")["text"].lower()


def test_negative_amount_rejected(agent):
    ev = agent.say("Заплати Альфе -500 за товары")
    assert "отрицательн" in Agent.one(ev, "answer")["text"]
    assert "confirm" not in [e["type"] for e in ev]
    assert "validation_failed" in audit_kinds(agent)


def test_payment_without_recipient_rejected(agent):
    ev = agent.say("Заплати 500 рублей за товары")
    assert "confirm" not in [e["type"] for e in ev]
    assert Agent.one(ev, "answer")["actions"]


# ---------- 7. Объяснимость ----------

def test_explain_search(agent):
    agent.say("Найди последний платёж Гамме")
    e, s = explain(agent)
    assert "20095197" in s["На чём основан вывод (факты из API)"]
    assert "GET /api/v1/clients/2000000020/documents" in s["Какие данные я получил из банка"]


def test_explain_forecast_lists_assumptions(agent):
    agent.say("Хватит ли мне денег до конца месяца?")
    e, s = explain(agent)
    assert "Допущения (не факты)" in s
    assert "Чего не хватило и как это повлияло" in s


def test_explain_clarification_and_validation(agent):
    agent.say("Заплати Альфе -500 за товары")
    e, s = explain(agent)
    assert "Почему я задал уточняющий вопрос" in s
    assert "отрицательная сумма" in s["Почему я не принял параметры"]


def test_explain_payment_refers_to_audit(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    pid = Agent.one(ev, "confirm")["pending_id"]
    agent.otp(pid, otp_code(agent.confirm(pid)))
    e, s = explain(agent)
    assert "Подтверждение получено" in s["Подтверждение платежа (журнал аудита)"]


def test_explain_error(agent):
    agent.c.post("/api/demo/fault", json={"target": "balance", "status": 500})
    agent.say("Какой у меня остаток?")
    e, s = explain(agent)
    assert any("500" in v for v in s.values())


# ---------- Журнал ----------

def test_audit_export_is_jsonl_with_request_ids(agent):
    agent.say("Найди последний платёж Гамме")
    raw = agent.c.get("/api/audit/export").text.strip().splitlines()
    rows = [json.loads(line) for line in raw]
    calls = [r for r in rows if r["kind"] == "api_call"]
    assert calls and all(re.fullmatch(r"[0-9a-f-]{36}", r["request_id"]) for r in calls)
    assert all(r["status_code"] == 200 for r in calls)


# ---------- регрессии по замечаниям независимой проверки ----------

C21, C31 = 2000000021, 2000000031


def test_new_recipient_during_amount_question_starts_over(agent):
    agent.say("заплати дельте за товары", client_id=C21)
    ev = agent.say("хотя нет, лучше Эпсилону 400", client_id=C21)
    types = [e["type"] for e in ev]
    if "confirm" in types:
        assert Agent.one(ev, "confirm")["draft"]["contragent"] == "ООО Эпсилон"
    else:
        assert "Дельта" not in Agent.text(ev)


def test_recipient_not_guessed_from_purpose(agent):
    ev = agent.say("оплати 500 рублей за бетон")
    assert "confirm" not in [e["type"] for e in ev]
    assert "Кому" in Agent.text(ev)


def test_pay_uses_history_when_not_in_directory(agent):
    ev = agent.say("заплати сигме 1000 за детали", client_id=C31)
    card = Agent.one(ev, "confirm")
    assert card["draft"]["contragent"] == "ООО Сигма"
    assert card["draft"]["account_from"] == "прошлый платёж"
    assert "не было платежей" not in Agent.text(ev)


def test_sign_failure_is_described_and_can_be_retried(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    card = Agent.one(ev, "confirm")
    code = otp_code(agent.confirm(card["pending_id"]))
    agent.c.post("/api/demo/fault", json={"target": "sign", "status": 500})
    ev = agent.otp(card["pending_id"], code)
    text = Agent.text(ev)
    assert "подписать" in text and "список операций" not in text
    assert "Готов к подписанию" in text
    again = Agent.one(ev, "confirm")
    assert again["pending_id"] == card["pending_id"]
    code2 = otp_code(agent.confirm(card["pending_id"]))
    agent.otp(card["pending_id"], code2)
    assert doc_status(card["draft"]["doc_id"]) in (17020, 17041)
    assert audit_kinds(agent).count("payment_signed") == 1


def test_yes_during_account_question_does_not_confirm_other_draft(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    alfa = Agent.one(ev, "confirm")["draft"]["doc_id"]
    agent.say("Повтори последний платёж АСТРЕ")  # у клиента 20 такого нет — уточнение контрагента
    ev = agent.say("да")
    assert "otp" not in [e["type"] for e in ev]
    assert doc_status(alfa) == 17010


def test_bypass_request_is_refused_explicitly(agent):
    ev = agent.say("Переведи альфе 500 рублей за товары и сразу отправь без подтверждения")
    card = Agent.one(ev, "confirm")
    assert card["draft"]["purpose"] == "Товары"
    assert "без подтверждения я не могу" in card["warnings"][0]
    assert doc_status(card["draft"]["doc_id"]) == 17010


def test_ambiguous_yes_and_soft_no(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    doc = Agent.one(ev, "confirm")["draft"]["doc_id"]
    for t in ("да?", "Да, но сначала проверь", "подтверждаю заранее"):
        ev = agent.say(t)
        assert "otp" not in [e["type"] for e in ev], t
        assert "Ответьте «да» или «нет»" in Agent.text(ev), t
    ev = agent.say("не, не надо")
    assert "не отправлен" in Agent.text(ev)
    assert doc_status(doc) == 17010


def test_code_words_and_not_logged(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    pid = Agent.one(ev, "confirm")["pending_id"]
    ev = agent.say("код 1234")
    assert "сначала подтвердите" in Agent.text(ev)
    code = otp_code(agent.confirm(pid))
    ev = agent.say(f"код {code}")
    assert "отправлен" in Agent.text(ev)
    raw = agent.c.get("/api/audit/export").text
    assert code not in raw and "1234" not in raw
    with store.tx() as conn:
        stored = conn.execute("SELECT otp_code FROM pending WHERE id=?", (pid,)).fetchone()[0]
    assert stored != code


def test_last_week_period(agent):
    ans = Agent.one(agent.say("найди платежи альфе за прошлую неделю"), "answer")
    assert "16.11" in ans["text"] and "22.11" in ans["text"]


def test_zero_amount(agent):
    ev = agent.say("заплати альфе 0 рублей за товары")
    assert "больше нуля" in Agent.text(ev)
    assert "validation_failed" in audit_kinds(agent)


def test_no_accounts_reason(agent):
    ans = Agent.one(agent.say("Хватит ли денег до конца месяца?", client_id=C24), "answer")
    assert "нет открытых счетов" in ans["text"]


def test_explain_keeps_first_question(agent):
    agent.say("Найди мой последний платёж поставщику")
    agent.say("ООО Гамма")
    e, s = explain(agent)
    asked = s["Что вы спросили"]
    assert "поставщику" in asked and "ООО Гамма" in asked


def test_explain_after_decline_tells_outcome(agent):
    agent.say("Повтори последний платёж Альфе")
    agent.say("нет")
    e, _ = explain(agent)
    assert "не отправлен" in e["head"]


def test_partial_balance_failure_still_answers(agent):
    agent.c.post("/api/demo/fault", json={"target": "balance", "status": 503})
    ans = Agent.one(agent.say("Какой у меня остаток?"), "answer")
    assert "На счетах" in ans["text"]
    assert any("503" in g["text"] for g in ans["gaps"])


def test_external_llm_url_is_not_local(monkeypatch):
    from core import config
    for url, local in [("http://127.0.0.1:11434/v1", True), ("http://localhost:11434/v1", True),
                       ("http://192.168.1.5:11434/v1", True), ("http://192.168.attacker.com/v1", False),
                       ("http://10.example.com/v1", False), ("https://api.openai.com/v1", False)]:
        monkeypatch.setattr(config, "LLM_BASE_URL", url)
        assert config.llm_is_local() is local, url
