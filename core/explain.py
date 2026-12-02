"""Ответ на «почему ты так решил?»: воспроизводим цепочку из сохранённой трассы и журнала аудита.

Ничего не придумывается заново: шаги, вызовы API, факты, допущения и пробелы берутся из записей
того самого запуска. Поэтому объяснение не может разойтись с тем, что агент показал.
"""
from __future__ import annotations

from core import audit, nlu, store


def last_run(client_id: int) -> dict | None:
    with store.tx() as conn:
        r = conn.execute("SELECT * FROM runs WHERE client_id=? AND json_extract(intent,'$.name') NOT IN "
                         "('explain','help') ORDER BY created_at DESC, rowid DESC LIMIT 1", (client_id,)).fetchone()
        if not r:
            return None
        run = store.row(r)
        run["steps"] = store.rows(conn.execute("SELECT * FROM steps WHERE run_id=? ORDER BY idx", (run["id"],)))
    run["audit"] = audit.for_run(run["id"])
    return run


def build(run: dict) -> dict:
    tr = run.get("trace") or {}
    intent = run.get("intent") or {}
    name = intent.get("name", "help")
    src = {"rules": "правила разбора", "local": "локальная модель"}.get(run.get("nlu_source"), "правила разбора")
    sections = []

    chain = _dialog_chain(run)
    asked = [f"«{chain[0]}» — я понял это как «{nlu.INTENTS.get(name, name)}» ({src})."]
    for t in chain[1:]:
        asked.append(f"На мой уточняющий вопрос вы ответили «{t}» — это я добавил к первому запросу.")
    sections.append({"title": "Что вы спросили", "items": asked})

    steps = [f"{DONE.get(s['tool'], s['title'])}: {s['summary'] or '—'}" for s in run["steps"] if s["tool"] != "understand"]
    if steps:
        sections.append({"title": "Что я сделал", "items": steps, "numbered": True})

    calls = [e for e in run["audit"] if e["kind"] == "api_call"]
    if calls:
        items = []
        for e in calls:
            d = e.get("data") or {}
            res = d.get("result") or d.get("error") or ""
            items.append(f"{e['method']} {e['path']} → {e['status_code']}" + (f": {res}" if res else "") +
                         f" (X-Request-ID {str(e['request_id'])[:8]}…)")
        sections.append({"title": "Какие данные я получил из банка", "items": items})

    if tr.get("facts"):
        sections.append({"title": "На чём основан вывод (факты из API)",
                         "items": [f"{f['text']} — источник: {f['source']}" for f in tr["facts"]]})
    if tr.get("assumptions"):
        sections.append({"title": "Допущения (не факты)", "items": [
            f"{a['text']}. Чем это рискованно: {a['risk']}." for a in tr["assumptions"]], "kind": "assumption"})
    if tr.get("gaps"):
        sections.append({"title": "Чего не хватило и как это повлияло",
                         "items": [f"{g['text']} — {g['impact']}." for g in tr["gaps"]], "kind": "gap"})
    if tr.get("clarification"):
        c = tr["clarification"]
        sections.append({"title": "Почему я задал уточняющий вопрос", "items": [f"{c['why']} Вопрос: «{c['question']}»"]})
    if tr.get("validation"):
        sections.append({"title": "Почему я не принял параметры", "items": [
            f"Проверка не пройдена: {tr['validation']}. Платёж с такими данными банк не исполнит, поэтому я "
            f"попросил исправить, а не отправил."]})
    if tr.get("error"):
        e = tr["error"]
        if e.get("status"):
            sections.append({"title": "Что пошло не так", "items": [
                f"На шаге «{e['step']}» запрос {e['method']} {e['path']} вернул {e['status']} ({e['human']}). "
                f"Банк сообщил: «{e['message']}». Поэтому я не смог {e['what']} и остановился. "
                f"Деньги не списаны, ничего не отправлено.",
                f"Номер запроса для поддержки банка: {e['request_id']}."]})
        else:
            sections.append({"title": "Что пошло не так", "items": [f"На шаге «{e['step']}» — {e['what']}."]})

    conf = [e for e in run["audit"] if e["kind"].startswith("confirmation_") or e["kind"] in
            ("payment_signed", "otp_sent", "otp_failed", "draft_created")]
    if conf:
        items = []
        for e in conf:
            d = e.get("data") or {}
            extra = f", отпечаток реквизитов {d['hash']}" if d.get("hash") else ""
            items.append(f"{e['ts'][11:19]} — {audit.KINDS.get(e['kind'], e['kind'])}{extra} (запись № {e['id']})")
        sections.append({"title": "Подтверждение платежа (журнал аудита)", "items": items})

    kinds = [e["kind"] for e in run["audit"]]
    outcome = None
    if "payment_signed" in kinds:
        outcome = "платёж подписан и отправлен в банк"
    elif "confirmation_declined" in kinds:
        outcome = "вы отказались, платёж не отправлен"
    elif "confirmation_expired" in kinds:
        outcome = "подтверждения не было, платёж не отправлен"
    elif tr.get("validation"):
        outcome = None
    summary = tr.get("result") or "Запрос был остановлен до вывода."
    if tr.get("error"):
        head = "Вот что произошло с прошлым запросом и почему я остановился."
    elif tr.get("clarification") and run.get("status") != "done" and not outcome and \
            summary == tr["clarification"].get("question"):
        head = f"Вот почему я задал вопрос «{_short(summary)}»."
    elif outcome:
        head = f"Вот как я готовил платёж и чем всё закончилось: {outcome}."
    else:
        head = f"Вот как я пришёл к ответу «{_short(summary)}»."
    return {"head": head, "sections": sections}


# «Что я сделал» — в прошедшем времени: это отчёт, а не трансляция
DONE = {
    "load_client": "Получил данные клиента и счета", "resolve_counterparty": "Определил контрагента",
    "search": "Искал операции в документах банка", "find_last_payment": "Нашёл последний платёж",
    "check_requisites": "Сверил реквизиты получателя", "check_payment_params": "Проверил сумму и назначение",
    "choose_debit_account": "Проверил остаток на счёте списания", "create_draft": "Создал черновик",
    "request_confirmation": "Показал реквизиты и спросил подтверждение", "sign_and_send": "Подписал и отправил",
    "load_balances": "Запросил остатки по счетам", "answer_balance": "Сложил остатки", "forecast": "Посчитал прогноз",
    "list_counterparties": "Собрал список контрагентов",
}


def _dialog_chain(run: dict) -> list[str]:
    """Первый вопрос и все ответы на уточнения: продолжение хранит ссылку на предыдущий запуск."""
    texts = [run["user_text"]]
    prev = (run.get("trace") or {}).get("continued_from")
    seen = set()
    with store.tx() as conn:
        while prev and prev not in seen:
            seen.add(prev)
            r = conn.execute("SELECT user_text, trace FROM runs WHERE id=?", (prev,)).fetchone()
            if not r:
                break
            texts.insert(0, r["user_text"])
            prev = (store.loads(r["trace"]) or {}).get("continued_from") if r["trace"] else None
    return texts


def _short(s: str) -> str:
    s = s.replace("**", "").split("\n")[0]
    return s if len(s) < 140 else s[:137] + "…"
