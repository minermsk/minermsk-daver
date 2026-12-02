"""Ядро «Давера»: чат с потоком шагов, подтверждение платежа, журнал аудита, объяснение решений."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import contextlib
import json
import random
import re
from datetime import datetime, timedelta

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core import audit, config, domain, engine, explain, llm, nlu, payforms, store, tools, voice, session
from core.bank_client import BankClient, BankError
from core.engine import Env
from shared import clock, money

_bank_http: httpx.AsyncClient | None = None


def set_bank_transport(client: httpx.AsyncClient) -> None:
    """Для тестов: мок-банк в том же процессе через ASGI-транспорт."""
    global _bank_http
    _bank_http = client


def bank(client_id: int, run_id: str | None = None) -> BankClient:
    return BankClient(client_id, run_id, _bank_http)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    global _bank_http
    store.init()
    if _bank_http is None:
        _bank_http = httpx.AsyncClient(base_url=config.BANK_URL, timeout=10)
    task = asyncio.create_task(_expiry_loop())
    voice.warm_up()
    with contextlib.suppress(Exception):
        await llm.probe(force=True)
    warm = asyncio.create_task(llm.warm_up())
    yield
    task.cancel()
    warm.cancel()


app = FastAPI(title="Давер · AI-агент бизнес-банка ИП", version="2.0.0", lifespan=lifespan)


# ---------- поток событий ----------

def sse(gen):
    async def wrap():
        try:
            async for ev in gen:
                yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
        except Exception as e:  # noqa: BLE001 — интерфейс не должен зависнуть молча
            text = ("Банк не отвечает: нет соединения. Проверьте, что мок-банк запущен (make run), и повторите."
                    if isinstance(e, httpx.TransportError) else
                    f"Внутренняя ошибка агента ({type(e).__name__}). Деньги не списаны, ничего не отправлено.")
            yield "data: " + json.dumps({"type": "answer", "text": text, "error": True}, ensure_ascii=False) + "\n\n"
            yield "data: " + json.dumps({"type": "done"}) + "\n\n"
    return StreamingResponse(wrap(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    client_id: int = config.DEFAULT_CLIENT


@app.post("/api/chat")
async def chat(body: ChatIn):
    return sse(_chat(body.text.strip(), body.client_id))


def _new_run(client_id: int, text: str, slots: dict, source: str) -> str:
    run_id = store.new_id("run")
    with store.tx() as conn:
        conn.execute("INSERT INTO runs (id, client_id, created_at, user_text, intent, nlu_source, status) "
                     "VALUES (?,?,?,?,?,?,?)", (run_id, client_id, clock.iso(clock.now()), text, store.dumps(slots),
                                                source, "running"))
    audit.log("run_started", client_id=client_id, run_id=run_id, data={"text": text})
    return run_id


def _dialog(client_id: int) -> dict | None:
    with store.tx() as conn:
        d = store.row(conn.execute("SELECT * FROM dialog WHERE client_id=?", (client_id,)).fetchone())
    return d


def _drop_dialog(client_id: int) -> None:
    with store.tx() as conn:
        conn.execute("DELETE FROM dialog WHERE client_id=?", (client_id,))


def _awaiting_pending(client_id: int) -> list[dict]:
    with store.tx() as conn:
        return store.rows(conn.execute("SELECT * FROM pending WHERE client_id=? AND status IN ('awaiting','otp') "
                                       "ORDER BY rowid DESC", (client_id,)))


_AMOUNT_WORDS = re.compile(
    r"(\d[\d\s.,]*|руб\w*|р|byn|br|бел\w*|тыс\w*|к|сумм\w*|на|минус|ровно|пусть|будет|давай|ноль|нол\w*|"
    r"од(ин|на)|дв(а|е)|три|четыре|пять|шесть|семь|восемь|девять|десять|\w+надцать|двадцать|тридцать|сорок|"
    r"пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто|сто|двести|триста|четыреста|\w+сот|тысяч\w*|полтор\w*|"
    r"копе\w*|[-−.,!])")

NEW = object()   # ответ на уточнение оказался новым запросом


def _merge_answer(d: dict, text: str):
    """Ответ на уточняющий вопрос продолжает прежний сценарий с уже собранными параметрами.

    Если в ответе больше, чем спрошено («хотя нет, лучше Эпсилону 400»), это новый запрос, а не ответ:
    старые параметры к нему не приклеиваю."""
    slots = dict(d["intent"])
    awaiting = d["awaiting"]
    if awaiting == "counterparty":
        slots["cp_text"] = text
        if not slots.get("amount") and nlu.parse_amount(text) and not nlu.negative_amount(text):
            slots["amount"] = nlu.parse_amount(text)
    elif awaiting == "amount":
        leftover = _AMOUNT_WORDS.sub(" ", nlu.norm(text)).strip()
        if leftover:
            return NEW
        if nlu.negative_amount(text):
            slots["negative"] = True
            return slots
        amount = nlu.parse_amount(text)
        if amount is None and re.search(r"\b0\b|ноль", nlu.norm(text)):
            amount = 0
        if amount is None:
            return None
        slots["amount"], slots["negative"], slots["amount_ambiguous"] = amount, False, False
    elif awaiting == "purpose":
        if re.match(r"(хотя|нет,|лучше|не тому|другому)", nlu.norm(text)):
            return NEW
        p = text.strip(" .")[:160]
        slots["purpose"] = p[:1].upper() + p[1:]
    elif awaiting == "account_choice":
        m = re.search(r"BY\w{26}", text.upper().replace(" ", ""))
        if not m:
            return None
        slots["account_choice"] = m.group(0)
    return slots


def _recent_closed(client_id: int) -> dict | None:
    """Последний черновик, по которому решение уже не ждут: истёк, отклонён, код не прошёл."""
    with store.tx() as conn:
        return store.row(conn.execute("SELECT * FROM pending WHERE client_id=? AND status IN ('expired','declined','failed') "
                                      "ORDER BY rowid DESC LIMIT 1", (client_id,)).fetchone())


def _say(text: str):
    return [{"type": "answer", "text": text}, {"type": "done"}]


async def _chat(text: str, client_id: int):
    # 1. «да», «нет» и код из SMS решает код по самому тексту, модель тут не участвует.
    #    В журнал запросов такие реплики не пишутся: код из SMS не должен оседать в логах.
    pend = _awaiting_pending(client_id)
    d = _dialog(client_id)
    code = nlu.otp_in(text)
    if code:
        for ev in await _code_reply(client_id, code, pend):
            yield ev
        if any(p["status"] == "otp" for p in pend) and len(pend) == 1:
            async for ev in _otp(pend[0]["id"], code):
                yield ev
        return
    yes, no, maybe = nlu.is_yes(text), nlu.is_no(text), nlu.is_maybe_yes(text)
    if d and (yes or maybe):
        # «да» на вопрос «на какой счёт платить?» — не ответ и тем более не подтверждение другого черновика
        extra = " Чтобы подтвердить уже готовый черновик, нажмите кнопку в его карточке." if pend else ""
        for ev in _say(f"Это не ответ на мой вопрос. {d['question']}{extra}"):
            yield ev
        return
    if d and no:
        _drop_dialog(client_id)
        extra = " Черновик, который ждал решения раньше, по-прежнему ждёт: его карточка выше." if pend else ""
        for ev in _say(f"Хорошо, этот запрос отменён. Ничего не создано и не отправлено.{extra}"):
            yield ev
        return
    if yes or no or maybe:
        async for ev in _text_decision(client_id, text, pend, maybe=maybe):
            yield ev
        return

    rules = nlu.parse(text) if d else None
    if rules and rules["name"] in ("help", "pay", "search") and not nlu.is_command(text):
        # Ждём ответ на свой вопрос («кому был платёж?»): «ООО Альфа» — это ответ, а не новый запрос.
        # Модель тут не спрашиваю — она увидела бы в коротком ответе что-то своё.
        parsed, meta = rules, {"source": "rules", "model": None, "ms": 0,
                               "notes": ["жду ответ на уточняющий вопрос — разбираю правилами"]}
    else:
        parsed, meta = await llm.understand(text)
    if parsed["name"] == "explain":
        async for ev in _explain(client_id, text):
            yield ev
        return

    # 2. ответ на уточняющий вопрос: продолжаем тот же сценарий, контекст сохранён.
    #    Общий вопрос («сколько ИП платит в ФСЗН?») уточнением не считается — это новый запрос.
    slots = None
    continued = None
    if d and parsed["name"] in ("help", "pay", "search") and not nlu.is_command(text):
        merged = _merge_answer(d, text)
        if merged is NEW:
            # другой получатель или другая сумма — начинаю заново с тем же намерением, старые параметры не беру
            parsed["name"] = d["intent"].get("name", parsed["name"]) if parsed["name"] == "help" else parsed["name"]
            meta["notes"] = meta.get("notes", []) + ["ответ на уточнение содержит новые параметры — разбираю как новый запрос"]
        elif merged:
            slots = merged
            continued = d["run_id"]
        elif d["awaiting"] in ("amount", "account_choice"):
            for ev in _say(f"Не понял ответ. {d['question']}"):
                yield ev
            return
    _drop_dialog(client_id)
    if slots is None:
        slots = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in parsed.items()}
        slots["text"] = text
        slots["bypass"] = nlu.wants_bypass(text)

    run_id = _new_run(client_id, text, slots, meta["source"])
    plan = [{"tool": "understand", "title": "Понимаю запрос"}] + tools.plan_for(slots["name"])
    ctx = {"run_id": run_id, "client_id": client_id, "user_text": slots.get("text", text), "slots": slots,
           "plan": plan, "trace": engine.new_trace()}
    understood = f"Намерение: {nlu.INTENTS.get(slots['name'], slots['name'])}"
    if continued:
        understood += f" (продолжение: ответ «{text}» на уточняющий вопрос)"
        ctx["trace"]["continued_from"] = continued
    params = []
    if slots.get("amount"):
        params.append(f"сумма {money.fmt(slots['amount'])}")
    if slots.get("negative"):
        params.append("сумма со знаком минус")
    if slots.get("purpose"):
        params.append(f"назначение «{slots['purpose']}»")
    if slots.get("date_from"):
        params.append(f"период {slots['date_from']} — {slots['date_to']}")
    if params:
        understood += "; " + ", ".join(params)
    understood += " · " + ("правила разбора" if meta["source"] == "rules" else f"локальная модель {meta['model']}")
    ctx["trace"]["understood"] = understood
    audit.log("intent_parsed", client_id=client_id, run_id=run_id,
              data={"intent": slots["name"], "source": meta["source"], "params": params, "notes": meta["notes"]})
    engine.persist_step(run_id, 0, plan[0], understood, {"примечания": "; ".join(meta["notes"])} if meta["notes"] else {},
                        "done", meta["ms"], clock.iso(clock.now()))
    yield {"type": "run", "run_id": run_id, "intent": slots["name"]}
    yield {"type": "plan", "steps": [s["title"] for s in plan]}
    yield {"type": "step", "idx": 0, "status": "done", "title": plan[0]["title"], "tool": "understand",
           "summary": understood, "ms": meta["ms"]}
    env = Env(bank(client_id, run_id))
    async for ev in engine.execute(env, ctx, tools.TOOLS, start=1):
        yield ev


async def _explain(client_id: int, text: str):
    run = explain.last_run(client_id)
    if not run:
        yield {"type": "answer", "text": "Я ещё ничего не делал для этой организации — объяснять пока нечего."}
        yield {"type": "done"}
        return
    data = explain.build(run)
    audit.log("explanation_given", client_id=client_id, run_id=run["id"], data={"question": text})
    yield {"type": "explain", "head": data["head"], "sections": data["sections"], "run_id": run["id"]}
    yield {"type": "done"}


# ---------- подтверждение: «да» → код из SMS → отправка ----------

async def _code_reply(client_id: int, code: str, pend: list[dict]) -> list[dict]:
    """Код из SMS пришёл в чат. Если его ждут — вернёт пустой список, и код уйдёт на проверку."""
    if len(pend) == 1 and pend[0]["status"] == "otp":
        return []
    if any(p["status"] == "otp" for p in pend):
        return _say("Кодов ждут несколько черновиков. Введите код в поле под нужной карточкой.")
    if pend:
        return _say("Код пока не нужен: сначала подтвердите черновик — кнопкой «Подтвердить» или словом «да». "
                    "После этого банк пришлёт код.")
    last = _recent_closed(client_id)
    if last and last["status"] == "expired":
        return _say("Срок подтверждения истёк, поэтому код не принят. Платёж не отправлен. Подготовьте его заново.")
    if last and last["status"] == "failed":
        return _say("Код уже не принимается: было три неверные попытки. Платёж не отправлен. Подготовьте его заново.")
    return _say("Код сейчас не ожидается: черновиков, которые ждут подписи, нет.")


async def _text_decision(client_id: int, text: str, pend: list[dict], maybe: bool = False):
    if not pend:
        last = _recent_closed(client_id)
        if nlu.wants_bypass(text):
            msg = ("Заранее подтвердить нельзя. Когда черновик будет готов, я покажу все реквизиты и спрошу. "
                   "Отправлю только после вашего «да» и кода из SMS.")
        elif nlu.is_no(text):
            msg = "Отменять нечего: черновиков, которые ждут вашего решения, нет."
        elif last and last["status"] == "expired":
            msg = ("Время на подтверждение вышло, поэтому платёж не отправлен: молчание я не считаю согласием. "
                   "Черновик остался в банке неподписанным. Если платёж ещё нужен, попросите подготовить его заново.")
        else:
            msg = "Сейчас нечего подтверждать: черновиков, которые ждут вашего решения, нет."
        for ev in _say(msg):
            yield ev
        return
    if len(pend) > 1:
        for ev in _say(f"Решения ждут {money.plural(len(pend), 'черновик', 'черновика', 'черновиков')}. "
                       "Чтобы не перепутать, нажмите кнопку в нужной карточке."):
            yield ev
        return
    p = pend[0]
    dr = p["ctx"]["draft"]
    if nlu.is_no(text):
        yield _decline(p["id"], channel="чат", said=text)
        yield {"type": "state_changed"}
        yield {"type": "done"}
        return
    if maybe:
        for ev in _say(f"Уточню, чтобы не ошибиться: отправить платёж № {dr['number']} на {money.fmt(dr['amount'])} "
                       f"получателю {dr['contragent']}? Ответьте «да» или «нет» либо нажмите кнопку в карточке."):
            yield ev
        return
    if p["status"] == "otp":
        for ev in _say("Подтверждение уже получено. Введите код из SMS, чтобы отправить платёж."):
            yield ev
        return
    async for ev in _confirm(p["id"], channel="чат", said=text):
        yield ev


@app.post("/api/pending/{pid}/confirm")
async def confirm(pid: str):
    return sse(_confirm(pid, channel="кнопка", said="Подтвердить"))


def _otp_hash(pid: str, code: str) -> str:
    """Код из SMS в базе не хранится — только его отпечаток."""
    return hashlib.sha256(f"{pid}:{code}".encode()).hexdigest()


async def _confirm(pid: str, channel: str, said: str):
    _expire_due()
    now = clock.now()
    code = f"{random.SystemRandom().randint(1000, 9999)}"
    with store.tx() as conn:
        cur = conn.execute("UPDATE pending SET status='otp', decided_at=?, otp_code=?, otp_expires_at=? "
                           "WHERE id=? AND status='awaiting'",
                           (clock.iso(now), _otp_hash(pid, code), clock.iso(now + timedelta(seconds=config.OTP_TTL)), pid))
        p = store.row(conn.execute("SELECT * FROM pending WHERE id=?", (pid,)).fetchone())
    if not p:
        raise HTTPException(404, "Черновик не найден")
    if cur.rowcount != 1:
        state = {"expired": "время подтверждения истекло — платёж не отправлен",
                 "declined": "вы уже отказались от отправки", "sent": "платёж уже отправлен",
                 "otp": "подтверждение уже получено, ждём код из SMS"}.get(p["status"], "решение уже принято")
        yield {"type": "answer", "text": f"Нельзя подтвердить: {state}."}
        yield {"type": "done"}
        return
    d = p["ctx"]["draft"]
    audit.log("confirmation_given", client_id=p["client_id"], run_id=p["run_id"],
              data={"pending_id": pid, "doc_id": d["doc_id"], "channel": channel, "said": said,
                    "amount": money.to_str(d["amount"]), "contragent": d["contragent"],
                    "hash": audit.requisites_hash(d)})
    phone = p["ctx"].get("client", {}).get("phone") or ""
    masked = f"+{phone[:3]} •• •••{phone[-4:-2]} {phone[-2:]}" if len(phone) >= 9 else "номер клиента"
    audit.log("otp_sent", client_id=p["client_id"], run_id=p["run_id"], data={"pending_id": pid, "phone": masked})
    yield {"type": "otp", "pending_id": pid, "phone": masked, "expires_at": p["otp_expires_at"],
           "sms": f"Код {code} для подписи платежа на {money.fmt(d['amount'])} получателю {d['contragent']}. "
                  f"Никому не сообщайте код."}
    yield {"type": "done"}


class OtpIn(BaseModel):
    code: str = Field(pattern=r"^\d{4}$")


@app.post("/api/pending/{pid}/otp")
async def otp(pid: str, body: OtpIn):
    return sse(_otp(pid, body.code))


async def _otp(pid: str, code: str):
    _expire_due()
    with store.tx() as conn:
        p = store.row(conn.execute("SELECT * FROM pending WHERE id=?", (pid,)).fetchone())
    if not p or p["status"] != "otp":
        yield {"type": "answer", "text": "Код сейчас не ожидается: сначала подтвердите черновик."}
        yield {"type": "done"}
        return
    if not hmac.compare_digest(_otp_hash(pid, code), p["otp_code"] or ""):
        left = config.OTP_ATTEMPTS - p["otp_attempts"] - 1
        with store.tx() as conn:
            conn.execute("UPDATE pending SET otp_attempts=otp_attempts+1" + (", status='failed'" if left <= 0 else "") +
                         " WHERE id=?", (pid,))
        audit.log("otp_failed", client_id=p["client_id"], run_id=p["run_id"], data={"pending_id": pid, "left": left})
        yield {"type": "answer", "text": (f"Код не подходит. Осталось попыток: {left}." if left > 0 else
                                          "Код трижды введён неверно. Платёж не отправлен, черновик остался "
                                          "в банке неподписанным. Подготовьте платёж заново.")}
        yield {"type": "done"}
        return
    with store.tx() as conn:
        cur = conn.execute("UPDATE pending SET status='otp_ok' WHERE id=? AND status='otp'", (pid,))
    if cur.rowcount != 1:
        yield {"type": "answer", "text": "Этот код уже использован."}
        yield {"type": "done"}
        return
    ctx = p["ctx"]
    ctx["approval"], ctx["otp_code"] = pid, code
    yield {"type": "resumed", "pending_id": pid, "run_id": ctx["run_id"]}
    env = Env(bank(p["client_id"], ctx["run_id"]))
    async for ev in engine.execute(env, ctx, tools.TOOLS, start=p["resume_from"]):
        yield ev


@app.post("/api/pending/{pid}/reject")
async def reject(pid: str):
    return _decline(pid, channel="кнопка")


def _decline(pid: str, channel: str, said: str = "Отклонить") -> dict:
    with store.tx() as conn:
        cur = conn.execute("UPDATE pending SET status='declined', decided_at=? WHERE id=? AND status IN ('awaiting','otp')",
                           (clock.iso(clock.now()), pid))
        p = store.row(conn.execute("SELECT * FROM pending WHERE id=?", (pid,)).fetchone())
    if not p:
        raise HTTPException(404, "Черновик не найден")
    if cur.rowcount != 1:
        return {"type": "answer", "text": "Решение по этому черновику уже принято."}
    d = p["ctx"]["draft"]
    audit.log("confirmation_declined", client_id=p["client_id"], run_id=p["run_id"],
              data={"pending_id": pid, "doc_id": d["doc_id"], "channel": channel, "said": said,
                    "hash": audit.requisites_hash(d)})
    return {"type": "answer", "pending_id": pid, "status": "declined",
            "text": f"Платёж не отправлен. Черновик № {d['number']} остался в банке неподписанным: "
                    f"без подписи он не исполнится, деньги не спишутся."}


@app.get("/api/pending/{pid}")
async def pending_state(pid: str):
    _expire_due()
    with store.tx() as conn:
        p = conn.execute("SELECT id, status, expires_at, otp_expires_at FROM pending WHERE id=?", (pid,)).fetchone()
    if not p:
        raise HTTPException(404, "Черновик не найден")
    return dict(p)


def _expire_due() -> int:
    """Молчание — не согласие: по истечении срока черновик не отправляется, событие пишется в журнал."""
    now = clock.iso(clock.now())
    with store.tx() as conn:
        due = store.rows(conn.execute(
            "SELECT * FROM pending WHERE (status='awaiting' AND expires_at <= ?) OR (status='otp' AND otp_expires_at <= ?)",
            (now, now)))
        for p in due:
            conn.execute("UPDATE pending SET status='expired', decided_at=? WHERE id=?", (now, p["id"]))
    for p in due:
        audit.log("confirmation_expired", client_id=p["client_id"], run_id=p["run_id"],
                  data={"pending_id": p["id"], "doc_id": p["ctx"]["draft"]["doc_id"],
                        "stage": "код из SMS" if p["status"] == "otp" else "подтверждение"})
    return len(due)


def _expire_all() -> int:
    """Просроченные подтверждения ищутся в общей базе и в базе каждой демо-сессии."""
    done = 0
    for sid in ["", *session.all_ids()]:
        token = session.current.set(sid)
        try:
            done += _expire_due()
        except Exception:  # noqa: BLE001 — одна битая сессия не должна останавливать остальные
            pass
        finally:
            session.current.reset(token)
    return done


async def _expiry_loop():
    while True:
        _expire_all()
        await asyncio.sleep(config.SCHEDULER_TICK)


# ---------- данные для панелей ----------

@app.get("/api/clients")
async def clients():
    out = []
    for cid in config.DEMO_CLIENTS:
        try:
            c = await bank(cid).client()
            out.append({"id": cid, "name": c["name"], "type": (c.get("type") or {}).get("nameShort"),
                        "accounts": len(c.get("accounts") or [])})
        except BankError as e:
            out.append({"id": cid, "name": f"Клиент {cid}", "type": None, "accounts": 0, "error": e.message})
    return {"clients": out, "default": config.DEFAULT_CLIENT}


@app.get("/api/accounts")
async def accounts(client_id: int = Query(config.DEFAULT_CLIENT)):
    b = bank(client_id)
    c = await b.client()
    rows = []
    for acc in c.get("accounts") or []:
        try:
            r = await b.balance(acc)
            rows.append({"account": acc, "balance": money.to_minor(r["balance"]), "currency": r["currency"]["alphaCode"]})
        except BankError as e:
            rows.append({"account": acc, "balance": None, "error": f"{e.status}: {e.message}"})
    return {"client": {"id": c["id"], "name": c["name"], "unp": c["unp"], "bank": c["branch"]["nameBic"],
                       "type": (c.get("type") or {}).get("nameShort")}, "accounts": rows,
            "total": sum(r["balance"] for r in rows if r["balance"] is not None)}


# ---------- платёж через форму: реквизиты, контрагент, карточка, ЕРИП, свои счета ----------

class PayIn(BaseModel):
    kind: str
    debit: str = ""
    amount: str = ""
    purpose: str = ""
    name: str = ""
    unp: str = ""
    account: str = ""
    bic: str = ""
    bank_name: str = ""
    counterparty: str = ""
    card: str = ""
    holder: str = ""
    service: str = ""
    erip_value: str = ""
    to: str = ""


@app.get("/api/pay/options")
async def pay_options(client_id: int = Query(config.DEFAULT_CLIENT)):
    b = bank(client_id)
    c, directory = await b.client(), await b.counterparties()
    out = payforms.options(c, directory)
    bals = {}
    for acc in out["accounts"]:
        try:
            bals[acc] = money.to_minor((await b.balance(acc))["balance"])
        except BankError:
            bals[acc] = None
    out["balances"] = bals
    return out


@app.post("/api/pay/validate")
async def pay_validate(body: PayIn, client_id: int = Query(config.DEFAULT_CLIENT)):
    b = bank(client_id)
    try:
        r = payforms.build(body.model_dump(), await b.client(), await b.counterparties())
    except payforms.FormError as e:
        return {"ok": False, "errors": e.errors}
    return {"ok": True, "summary": r["summary"], "amount": r["amount"], "purpose": r["purpose"],
            "requisites": {k: v for k, v in r["requisites"].items() if isinstance(v, (str, int))}}


@app.post("/api/pay")
async def pay(body: PayIn, client_id: int = Query(config.DEFAULT_CLIENT)):
    return sse(_pay(body.model_dump(), client_id))


async def _pay(form: dict, client_id: int):
    """Тот же путь, что у чата: черновик → «Подтвердить» → код из SMS. Отличие одно: реквизиты ввёл клиент."""
    text = f"Платёж через форму: {payforms.KINDS.get(form.get('kind'), form.get('kind'))}, сумма {form.get('amount')}"
    slots = {"name": "form", "kind": form.get("kind"), "text": text}
    run_id = _new_run(client_id, text, slots, "form")
    plan = [{"tool": "understand", "title": "Принимаю форму платежа"}] + tools.plan_for("form")
    ctx = {"run_id": run_id, "client_id": client_id, "user_text": text, "slots": slots, "plan": plan,
           "trace": engine.new_trace(), "form": {**form, "debit": payforms.iban_norm(form.get("debit"))}}
    understood = f"Платёж {payforms.KINDS.get(form.get('kind'), '')} из формы, без разбора текста"
    ctx["trace"]["understood"] = understood
    audit.log("intent_parsed", client_id=client_id, run_id=run_id,
              data={"intent": "form", "source": "форма", "params": [f"способ: {form.get('kind')}"], "notes": []})
    engine.persist_step(run_id, 0, plan[0], understood, {}, "done", 0, clock.iso(clock.now()))
    yield {"type": "run", "run_id": run_id, "intent": "form"}
    yield {"type": "plan", "steps": [s["title"] for s in plan]}
    env = Env(bank(client_id, run_id))
    try:
        ctx["client"] = {"name": "", "unp": "", "accounts": [], "phone": None}
        c = await env.bank.client()
        ctx["client"] = {"name": c["name"], "unp": c["unp"], "accounts": c.get("accounts") or [],
                         "phone": (c.get("contacts") or {}).get("chiefPhone")}
    except BankError:
        pass
    async for ev in engine.execute(env, ctx, tools.TOOLS, start=1):
        yield ev


@app.get("/api/upcoming")
async def upcoming(client_id: int = Query(config.DEFAULT_CLIENT)):
    """Ближайшие платежи и сроки для главной — тот же расчёт, что у ответа на «когда следующий платёж?»."""
    return tools.agenda_json(await tools.upcoming_items(engine.Env(bank(client_id))))


@app.get("/api/documents")
async def documents(client_id: int = Query(config.DEFAULT_CLIENT)):
    docs = [domain.parse_doc(d).as_dict() for d in await bank(client_id).documents()]
    # какие документы подготовил агент и какие подписаны через него — по журналу аудита
    made, signed = set(), {}
    for e in audit.recent(client_id, 1000):
        d = e.get("data") or {}
        if e["kind"] == "draft_created" and d.get("doc_id"):
            made.add(d["doc_id"])
        elif e["kind"] == "payment_signed" and d.get("doc_id"):
            signed[d["doc_id"]] = e["ts"]
    for doc in docs:
        doc["by_agent"] = doc["doc_id"] in made
        doc["signed_at"] = signed.get(doc["doc_id"])
    return {"documents": docs}


@app.get("/api/audit")
async def audit_list(client_id: int | None = None, kind: str | None = None, limit: int = Query(200, ge=1, le=1000)):
    return {"events": audit.recent(client_id, limit, kind), "kinds": audit.KINDS}


@app.get("/api/audit/export", response_class=PlainTextResponse)
async def audit_export():
    path = session.audit_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return PlainTextResponse(text, media_type="application/x-ndjson",
                             headers={"Content-Disposition": "attachment; filename=daver-audit.jsonl"})


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    with store.tx() as conn:
        r = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r:
            raise HTTPException(404, "Запуск не найден")
        steps = store.rows(conn.execute("SELECT * FROM steps WHERE run_id=? ORDER BY idx", (run_id,)))
    return {"run": store.row(r), "steps": steps, "audit": audit.for_run(run_id)}


@app.get("/api/health")
async def health():
    try:
        r = await _bank_http.get("/health")
        bank_ok = r.status_code == 200
    except Exception:  # noqa: BLE001
        bank_ok = False
    await llm.probe(force=True)
    mode = "локальная модель" if config.llm_enabled() else "правила"
    return {"core": "ok", "bank": "ok" if bank_ok else "недоступен", "nlu": mode, "model": config.llm_model() or None,
            "voice": voice.status(),
            "demo_now": clock.iso(clock.now()), "confirm_ttl": config.CONFIRM_TTL,
            "external_llm_blocked": config.DAVER_NLU == "local" and not config.llm_is_local() and not config.ALLOW_EXTERNAL_LLM}


# ---------- голос ----------

@app.post("/api/voice")
async def voice_in(request: Request, client_id: int = Query(config.DEFAULT_CLIENT)):
    """WAV 16 кГц моно → текст. Распознавание на этой машине; звук не сохраняется."""
    st = voice.status()
    if not st["available"]:
        raise HTTPException(503, st["reason"])
    data = await request.body()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(413, "Запись слишком длинная: говорите до 60 секунд")
    try:
        res = await asyncio.to_thread(voice.transcribe, data)
    except ValueError as e:
        raise HTTPException(400, f"Не смог прочитать звук: {e}") from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"Распознаватель речи не ответил ({type(e).__name__})") from e
    audit.log("voice_transcribed", client_id=client_id, duration_ms=res["ms"],
              data={"seconds": res["seconds"], "engine": f"faster-whisper {config.WHISPER_MODEL}",
                    "recognized": bool(res["text"]), "audio_stored": False})
    return res


# ---------- демо: сбои банка и сброс ----------

FAULTS = {"documents": ("GET", "/documents"), "balance": ("GET", "/balance"), "sign": ("POST", "/sign"),
          "counterparties": ("GET", "/counterparties"), "create": ("POST", "/documents")}


class FaultIn(BaseModel):
    target: str
    status: int = 500


@app.post("/api/demo/fault")
async def add_fault(body: FaultIn):
    if body.target not in FAULTS:
        raise HTTPException(400, f"Неизвестная цель сбоя: {body.target}")
    method, path = FAULTS[body.target]
    r = await _bank_http.post("/mock/faults", json={"method": method, "path": path, "status": body.status, "count": 1},
                              headers=session.bank_headers())
    return r.json()


@app.delete("/api/demo/fault")
async def clear_faults():
    r = await _bank_http.delete("/mock/faults", headers=session.bank_headers())
    return r.json()


@app.post("/api/admin/reset")
async def reset(token: str | None = None, x_admin_token: str | None = Header(None)):
    """В демо-сессии сбрасывается только своё демо, поэтому токен не нужен. Общее демо закрыто токеном."""
    own = bool(session.current.get())
    if not own and config.ADMIN_TOKEN and config.ADMIN_TOKEN not in (token, x_admin_token):
        raise HTTPException(403, "Сброс демо закрыт токеном (DAVER_ADMIN_TOKEN)")
    r = await _bank_http.post("/mock/reset", headers=session.bank_headers())
    if r.status_code >= 400:
        raise HTTPException(502, "Мок-банк не сбросился")
    store.reset()
    if not own:
        clock.reset_base()
    return {"status": "reset", "scope": "session" if own else "all"}


@app.middleware("http")
async def no_stale_ui(request, call_next):
    """Интерфейс всегда свежий: браузер сверяется с сервером, а не берёт старые файлы из кэша."""
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


app.add_middleware(session.SessionMiddleware)
app.mount("/static", StaticFiles(directory=config.WEB_DIR), name="static")


@app.get("/")
async def index_page():
    return FileResponse(config.WEB_DIR / "index.html")
