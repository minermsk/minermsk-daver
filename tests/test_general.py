"""Общие вопросы (налоги ИП) и голосовой ввод.

Модель подменяется заглушкой: проверяем, что Давер отвечает по справочнику, честно пишет,
когда записи нет, и не отдаёт модели банковские данные клиента.
"""
import io
import json
import wave

import pytest

from core import config, llm, voice
from tests.conftest import Agent

C20 = 2000000020


@pytest.fixture()
def fake_model(monkeypatch):
    """Локальная модель-заглушка: запоминает, что ей отправили, и отвечает кусочками."""
    sent = []

    async def probe(force=False):
        config.DETECTED_MODEL = "test-model:1b"
        return "test-model:1b"

    async def stream(messages, max_tokens=500):
        sent.append(messages)
        for piece in ["Подоходный ", "налог ИП — ", "20% ", "от прибыли."]:
            yield piece

    monkeypatch.setattr(config, "DAVER_NLU", "auto")
    monkeypatch.setattr(config, "LLM_MODEL", "")
    monkeypatch.setattr(config, "LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setattr(llm, "probe", probe)
    monkeypatch.setattr(llm, "stream", stream)
    yield sent
    config.DETECTED_MODEL = None


def intent(events):
    return Agent.one(events, "plan").get("intent", {}).get("name") or Agent.one(events, "run").get("intent")


# ---------- маршрутизация ----------

@pytest.mark.parametrize("q", [
    "Какой подоходный налог платит ИП?",
    "Сколько ИП платит в ФСЗН за себя?",
    "До какого числа сдавать декларацию?",
    "Что такое налог на профессиональный доход?",
])
def test_tax_questions_go_to_general_answer(agent, q):
    ev = agent.say(q)
    ans = Agent.one(ev, "answer")
    assert ans.get("kind") == "general"
    assert not [e for e in ev if e["type"] == "confirm"], "общий вопрос не должен создавать платёж"


@pytest.mark.parametrize("q", [
    "Повтори последний платёж Альфе",
    "Сколько я всего заплатил Альфе в ноябре?",
    "Хватит ли мне денег до конца месяца?",
])
def test_bank_requests_are_not_general(agent, q):
    ans = Agent.one(agent.say(q), "answer") if not q.startswith("Повтори") else None
    if ans:
        assert ans.get("kind") != "general"
    else:
        assert Agent.one(agent.say(q), "confirm")


# ---------- без модели ----------

def test_answer_from_reference_without_model(agent):
    ev = agent.say("Какой подоходный налог платит ИП?")
    ans = Agent.one(ev, "answer")
    assert "20" in ans["text"]
    assert ans["sources"] and ans["sources"][0]["checked"]
    assert not [e for e in ev if e["type"] == "delta"]


def test_unknown_question_without_model_says_so(agent):
    ans = Agent.one(agent.say("Как вырастить помидоры на балконе?"), "answer")
    assert ans.get("kind") == "general"
    assert not ans["sources"]
    assert "модел" in ans["text"].lower()


# ---------- с моделью ----------

def test_model_answer_streams_and_cites_reference(agent, fake_model):
    ev = agent.say("Какой подоходный налог платит ИП?")
    deltas = [e["text"] for e in ev if e["type"] == "delta"]
    assert "".join(deltas) == "Подоходный налог ИП — 20% от прибыли."
    ans = Agent.one(ev, "answer")
    assert ans["streamed"] and ans["model"] == "test-model:1b"
    assert ans["text"].startswith("Подоходный налог ИП")
    assert ans["sources"], "ответ должен ссылаться на справочник"
    user = fake_model[0][-1]["content"]
    assert "СПРАВОЧНИК" in user and "20%" in user


def test_model_never_receives_bank_data(agent, fake_model):
    # сначала клиент работает со счётом, потом задаёт общий вопрос
    agent.say("Найди мой последний платёж поставщику")
    agent.say("Сколько ИП платит в ФСЗН?")
    blob = json.dumps(fake_model, ensure_ascii=False)
    for marker in ("ООО Альфа", "ООО Гамма", "ООО Бета", "BY02", "BY03", "BY20", "BY04", "BY86", "Васин", "791006979"):
        assert marker not in blob, f"в модель ушло «{marker}»"
    rows = agent.c.get("/api/audit", params={"client_id": C20, "kind": "general_answer"}).json()["events"]
    assert rows, "ответ модели должен попасть в журнал"
    data = rows[0]["data"] if isinstance(rows[0]["data"], dict) else json.loads(rows[0]["data"])
    assert data["bank_data_sent"] is False


def test_gap_when_reference_has_nothing(agent, fake_model):
    ev = agent.say("Что такое франшиза?")
    ans = Agent.one(ev, "answer")
    assert not ans["sources"]
    gaps = " ".join(g["text"] for g in ans.get("gaps") or [])
    assert "нет записи" in gaps


def test_explain_after_general_answer(agent, fake_model):
    agent.say("Сколько ИП платит в ФСЗН?")
    ev = agent.say("Почему ты так решил?")
    assert Agent.one(ev, "explain")


def test_model_failure_is_reported(agent, fake_model, monkeypatch):
    async def broken(messages, max_tokens=500):
        raise RuntimeError("ollama down")
        yield ""  # noqa
    monkeypatch.setattr(llm, "stream", broken)
    ans = Agent.one(agent.say("Какой подоходный налог платит ИП?"), "answer")
    assert ans.get("error")
    assert any(a.get("send") for a in ans.get("actions", []))


def test_external_model_address_is_blocked(monkeypatch):
    monkeypatch.setattr(config, "DAVER_NLU", "auto")
    monkeypatch.setattr(config, "LLM_MODEL", "gpt-x")
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setattr(config, "ALLOW_EXTERNAL_LLM", False)
    assert config.llm_enabled() is False


# ---------- голос ----------

def wav(seconds=1.0, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


def test_voice_unavailable_returns_503(agent):
    r = agent.c.post("/api/voice", content=wav(), headers={"Content-Type": "audio/wav"})
    assert r.status_code == 503


def test_voice_transcribes_and_logs_without_audio(agent, monkeypatch):
    monkeypatch.setattr(voice, "status", lambda: {"available": True, "engine": "fake", "ready": True})
    monkeypatch.setattr(voice, "transcribe", lambda data: {"text": "Какой налог платит ИП", "seconds": 1.0, "ms": 5})
    r = agent.c.post(f"/api/voice?client_id={C20}", content=wav(), headers={"Content-Type": "audio/wav"})
    assert r.status_code == 200 and r.json()["text"] == "Какой налог платит ИП"
    rows = agent.c.get("/api/audit", params={"client_id": C20, "kind": "voice_transcribed"}).json()["events"]
    data = rows[0]["data"] if isinstance(rows[0]["data"], dict) else json.loads(rows[0]["data"])
    assert data["audio_stored"] is False


def test_voice_rejects_non_wav(agent, monkeypatch):
    monkeypatch.setattr(voice, "status", lambda: {"available": True, "engine": "fake", "ready": True})
    r = agent.c.post("/api/voice", content=b"not a wav at all", headers={"Content-Type": "audio/wav"})
    assert r.status_code == 400


def test_read_wav_resamples_and_skips_silence():
    pcm, sec = voice.read_wav(wav(1.0, rate=48000))
    assert abs(sec - 1.0) < 0.01 and len(pcm) == 16000
    assert voice.transcribe(wav(0.1))["text"] == ""


# ---------- справочник ----------

def test_every_reference_entry_has_source_and_date():
    from core import knowledge
    assert len(knowledge.entries()) >= 25
    for e in knowledge.entries():
        assert e.source and e.checked == "02.12.2026", e.title


@pytest.mark.parametrize("q, title", [
    ("Как зарегистрировать ИПФ в Доларуси?", "Как зарегистрировать ИП"),   # ошибка распознавания речи
    ("как зарегестрировать ип", "Как зарегистрировать ИП"),
    ("больнечный для ип", "Больничный и декретные для ИП"),
    ("ставка рефенансирования", "Ставка рефинансирования и пеня"),
    ("как закрыть ип", "Как закрыть ИП (прекратить деятельность)"),
    ("можно ли ип торговать оптом", "Какими видами деятельности может заниматься ИП (перечень № 457)"),
])
def test_reference_search_survives_typos(q, title):
    from core import knowledge
    assert title in [e.title for e in knowledge.search(q)]


@pytest.mark.parametrize("q", ["ООО Гамма", "переведи деньги альфе", "Найди мой последний платёж поставщику",
                               "погода в минске"])
def test_reference_search_ignores_bank_phrases(q):
    from core import knowledge
    assert not knowledge.search(q)


def test_meta_sentence_about_typos_is_dropped(agent, fake_model, monkeypatch):
    async def chatty(messages, max_tokens=900):
        for piece in ["Вопрос содержит опечатку, ", "отвечу на исправленный. ", "Зарегистрировать ИП можно ", "в исполкоме."]:
            yield piece
    monkeypatch.setattr(llm, "stream", chatty)
    ev = agent.say("Как зарегистрировать ИПФ в Доларуси?")
    text = "".join(e["text"] for e in ev if e["type"] == "delta")
    assert text == "Зарегистрировать ИП можно в исполкоме."
    assert Agent.one(ev, "answer")["text"] == text


def test_normalize_fixes_speech_errors_but_keeps_plain_words():
    from core import knowledge
    assert knowledge.normalize("Как зарегистрировать ИПФ в Доларуси?") == "Как зарегистрировать ИП в Беларуси?"
    assert knowledge.normalize("сколько платить в фзсн") == "сколько платить в ФСЗН"
    for q in ("Что такое франшиза?", "как вести учет если у меня ип", "погода в минске", "ООО Гамма"):
        assert knowledge.normalize(q) is None, q


def test_model_gets_corrected_question(agent, fake_model):
    agent.say("Как зарегистрировать ИПФ в Доларуси?")
    assert "имелось в виду: «Как зарегистрировать ИП в Беларуси?»" in fake_model[-1][-1]["content"]


def test_clarification_answer_is_not_rerouted_by_model(agent, fake_model, monkeypatch):
    """Модель, которая любой короткий ответ считает «покажи контрагентов», не должна ломать уточнение."""
    async def classify(messages, max_tokens=60):
        return '{"name": "counterparties"}'
    monkeypatch.setattr(llm, "complete", classify)
    ev = agent.say("Найди мой последний платёж поставщику")
    assert "контрагента" in Agent.text(ev)
    ev = agent.say("ООО Альфа")
    ans = Agent.one(ev, "answer")
    assert "840,50" in ans["text"].replace(" ", " ").replace("\xa0", " ")


def test_bare_company_name_shows_last_payment(agent):
    ans = Agent.one(agent.say("ООО Гамма"), "answer")
    assert "6 750,80" in ans["text"].replace(" ", " ").replace("\xa0", " ")


def test_counterparties_answer_is_readable(agent):
    ans = Agent.one(agent.say("Покажи контрагентов"), "answer")
    assert ans["text"].startswith("Вы работаете с 3 контрагентами")
    block = ans["blocks"][0]
    assert block["kind"] == "counterparties"
    assert {"name", "unp", "in_directory", "paid", "last"} <= set(block["items"][0])


# ---------- личный календарь ----------

def test_next_payment_answer_uses_client_data(agent):
    ev = agent.say("Когда будет следующий платёж?")
    ans = Agent.one(ev, "answer")
    t = ans["text"].replace(" ", " ").replace("\xa0", " ")
    assert "Запланированных платежей в банке нет" in t
    assert "18 ноября: ООО Гамма, 6 750,80" in t          # последний платёж из данных банка
    assert "20 января" in t and "IV квартал 2026" in t      # ближайший налоговый срок от демо-даты 24.11.2026
    assert ans["blocks"][0]["kind"] == "agenda"
    assert any("Налоговый режим" in g["text"] for g in ans["gaps"])


def test_declined_draft_shows_up_as_unsigned(agent):
    ev = agent.say("Повтори последний платёж Альфе")
    pid = Agent.one(ev, "confirm")["pending_id"]
    agent.c.post(f"/api/pending/{pid}/reject")
    ans = Agent.one(agent.say("Какие платежи впереди?"), "answer")
    assert "Без вашей подписи" in ans["text"] and "ООО Альфа" in ans["text"]
    assert any(a.get("go") == "docs" for a in ans["actions"])
    up = agent.c.get("/api/upcoming").json()
    assert [x["kind"] for x in up["items"]] == ["unsigned"]
    assert up["taxes"][0]["date"] == "2027-01-20"


def test_recurring_needs_steady_rhythm():
    from datetime import date
    from core import domain, ip_calendar
    mk = lambda d, n: domain.Payment(doc_id=n, number=str(n), date=d, amount=10000, purpose="аренда", contragent="ООО Дом",
                                     unp="1", contragent_account=None, bic=None, bank_name=None, customer_account=None,
                                     status_id=17041, status_name="Исполнен", status_note=None, reference=None, executed_at=None,
                                     favorite=False)
    steady = [mk(date(2026, m, 5), m) for m in (8, 9, 10, 11)]
    r = ip_calendar.recurring(steady, date(2026, 11, 24))
    assert r and r[0]["date"] == date(2026, 12, 5) and r[0]["kind"] == "estimate"
    ragged = [mk(date(2026, 11, d), d) for d in (1, 2, 20)]
    assert ip_calendar.recurring(ragged, date(2026, 11, 24)) == []


def test_model_can_route_misspelled_question_to_upcoming(agent, fake_model, monkeypatch):
    async def classify(messages, max_tokens=60):
        return '{"name": "upcoming"}'
    monkeypatch.setattr(llm, "complete", classify)
    ans = Agent.one(agent.say("када следуюший платеж"), "answer")
    assert ans["blocks"][0]["kind"] == "agenda"
