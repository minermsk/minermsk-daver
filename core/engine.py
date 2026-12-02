"""Исполнитель плана. План — список шагов; результат каждого шага лежит в контексте и берётся следующим.

Трасса запуска (факты, допущения, пробелы, уточнения, ошибка, вывод) сохраняется вместе с запуском:
по ней агент отвечает на «почему ты так решил?» и не противоречит тому, что показал.
"""
from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

from core import audit, store
from core.bank_client import BankClient, BankError
from shared import clock


@dataclass
class StepOut:
    summary: str
    data: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    halt: bool = False
    status: str = "done"          # done | skipped | stopped | error


def new_trace() -> dict:
    return {"understood": None, "facts": [], "assumptions": [], "gaps": [], "clarification": None,
            "error": None, "result": None, "validation": None}


def fact(ctx: dict, text: str, source: str) -> dict:
    f = {"text": text, "source": source}
    ctx["trace"]["facts"].append(f)
    return f


def assume(ctx: dict, text: str, risk: str) -> None:
    ctx["trace"]["assumptions"].append({"text": text, "risk": risk})


def gap(ctx: dict, text: str, impact: str) -> None:
    if all(g["text"] != text for g in ctx["trace"]["gaps"]):
        ctx["trace"]["gaps"].append({"text": text, "impact": impact})


def answer_event(ctx: dict, text: str, **extra) -> dict:
    """Ответ всегда несёт факты, допущения и пробелы запуска — их видно в «Почему так?»."""
    tr = ctx["trace"]
    tr["result"] = text
    ev = {"type": "answer", "text": text, "facts": tr["facts"], "assumptions": tr["assumptions"], "gaps": tr["gaps"]}
    ev.update(extra)
    return ev


class Env:
    def __init__(self, bank: BankClient):
        self.bank = bank
        self._cache: dict = {}

    async def cached(self, key, fn):
        if key not in self._cache:
            self._cache[key] = await fn()
        return self._cache[key]

    def drop(self, *keys):
        for k in keys:
            self._cache.pop(k, None)


async def execute(env: Env, ctx: dict, tools: dict, start: int) -> AsyncIterator[dict]:
    run_id = ctx["run_id"]
    plan = ctx["plan"]
    for idx in range(start, len(plan)):
        st = plan[idx]
        yield {"type": "step", "idx": idx, "status": "running", "title": st["title"], "tool": st["tool"]}
        t0 = time.perf_counter()
        started = clock.iso(clock.now())
        try:
            fn = tools[st["tool"]]
            if inspect.isasyncgenfunction(fn):
                # шаг, который пишет ответ по кусочкам (модель): куски уходят клиенту сразу, последним — StepOut
                out = None
                async for item in fn(env, ctx):
                    if isinstance(item, StepOut):
                        out = item
                    else:
                        yield item
            else:
                out: StepOut = await fn(env, ctx)
        except BankError as e:
            out = bank_failure(ctx, st, e)
        except Exception as e:  # агент не показывает стектрейс: понятный текст и запись в журнал
            audit.log("error", client_id=ctx["client_id"], run_id=run_id,
                      data={"step": st["title"], "exception": type(e).__name__, "message": str(e)[:300]})
            ctx["trace"]["error"] = {"step": st["title"], "what": "внутренняя ошибка агента", "detail": type(e).__name__}
            out = StepOut(f"Внутренняя ошибка агента ({type(e).__name__})", {}, halt=True, status="error", events=[
                answer_event(ctx, f"На шаге «{st['title']}» у меня случилась внутренняя ошибка. Деньги по этому "
                                  f"запросу не списаны, черновик не отправлен. Повторите запрос; если ошибка "
                                  f"повторится, она записана в журнал аудита.")])
        ms = int((time.perf_counter() - t0) * 1000)
        persist_step(run_id, idx, st, out.summary, out.data, out.status, ms, started)
        yield {"type": "step", "idx": idx, "status": out.status, "title": st["title"], "tool": st["tool"],
               "summary": out.summary, "data": out.data, "ms": ms}
        for ev in out.events:
            yield ev
        if out.halt:
            finish(ctx, ctx.get("run_status", "done" if out.status != "error" else "failed"))
            yield {"type": "done", "run_id": run_id}
            return
    finish(ctx, "done")
    yield {"type": "done", "run_id": run_id}


WHAT_FAILED = {
    "/documents": "получить список операций (платёжных документов)",
    "/counterparties": "получить справочник контрагентов",
    "/balance": "получить остаток на счёте",
    "/sign": "подписать и отправить платёж",
}


def bank_failure(ctx: dict, st: dict, e: BankError) -> StepOut:
    """Ошибка API → понятный текст: что случилось, что не сделано, что можно сделать."""
    what = (next((v for k, v in WHAT_FAILED.items() if e.path.endswith(k)), None)
            or next((v for k, v in WHAT_FAILED.items() if k in e.path), "получить данные из банка"))
    if e.method == "POST" and e.path.endswith("/documents"):
        what = "создать черновик платежа"
    if e.method == "PATCH":
        what = "заполнить реквизиты черновика"
    ctx["trace"]["error"] = {"step": st["title"], "what": what, "status": e.status, "human": e.human,
                             "method": e.method, "path": e.path, "request_id": e.request_id, "message": e.message}
    audit.log("error", client_id=ctx["client_id"], run_id=ctx["run_id"], request_id=e.request_id, method=e.method,
              path=e.path, status_code=e.status, data={"step": st["title"], "message": e.message})
    if e.transient:
        text = (f"Не получилось {what}: банк ответил ошибкой {e.status} ({e.human}). Это сбой на стороне банка, "
                f"а не в вашем запросе. Деньги не списаны, ничего не отправлено. Можно повторить запрос через "
                f"минуту — обычно такие сбои проходят быстро.")
        actions = [{"label": "Повторить запрос", "send": ctx["user_text"]}]
    elif e.status in (403, 404):
        text = (f"Не получилось {what}: {e.human} (код {e.status}). Банк сообщил: «{e.message}». "
                f"Без этих данных я не могу закончить запрос, поэтому остановился.")
        actions = []
    else:
        text = f"Не получилось {what}: {e.human} (код {e.status}). Банк сообщил: «{e.message}»."
        actions = []
    return StepOut(f"Банк ответил {e.status}: {e.message}", {"X-Request-ID": e.request_id}, halt=True, status="error",
                   events=[answer_event(ctx, text, actions=actions, error=True)])


def persist_step(run_id, idx, st, summary, data, status, ms, started):
    with store.tx() as conn:
        conn.execute("INSERT OR REPLACE INTO steps VALUES (?,?,?,?,?,?,?,?,?)",
                     (run_id, idx, st["title"], st["tool"], summary, store.dumps(data), status, ms, started))


def finish(ctx: dict, status: str) -> None:
    with store.tx() as conn:
        conn.execute("UPDATE runs SET status=?, trace=? WHERE id=?",
                     (status, store.dumps(ctx["trace"]), ctx["run_id"]))
    audit.log("run_finished", client_id=ctx["client_id"], run_id=ctx["run_id"], data={"status": status})
