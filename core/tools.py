"""Шаги агента. Каждый шаг берёт результат предыдущего из контекста и кладёт свой.

Все цифры в ответах — из вызовов API банка этого же запуска (см. trace.facts с источником).
Допущения и пробелы записываются отдельно, чтобы их нельзя было спутать с фактами.
"""
from __future__ import annotations

import base64
import re
import time
from calendar import monthrange
from datetime import date

from core import audit, config, domain, ip_calendar, nlu, payforms, store
from core.bank_client import BankError
from core.engine import Env, StepOut, answer_event, assume, fact, gap
from shared import clock, money

DOCS_PATH = "GET /api/v1/clients/{id}/documents"


def _src(ctx, path: str) -> str:
    return path.replace("{id}", str(ctx["client_id"]))


def F(minor: int) -> str:
    return money.fmt(minor)


# ---------- данные банка с кэшем на запуск ----------

async def client_info(env: Env) -> dict:
    return await env.cached("client", env.bank.client)


SENT = {17020, 17041}   # «Принят банком», «Исполнен»


async def payments(env: Env) -> list[domain.Payment]:
    async def load():
        return [domain.parse_doc(d) for d in await env.bank.documents(docType="PAYDOCBY")]
    return await env.cached("payments", load)


async def directory(env: Env) -> list[dict]:
    return await env.cached("directory", env.bank.counterparties)


async def index(env: Env) -> list[domain.Counterparty]:
    return domain.build_index(await directory(env), await payments(env))


def _cp_dict(cp: domain.Counterparty) -> dict:
    return {"name": cp.name, "unp": cp.unp, "accounts": cp.accounts, "in_directory": cp.in_directory,
            "paid": cp.paid, "last_paid": cp.last_paid.isoformat() if cp.last_paid else None}


# ---------- уточнения ----------

def ask(ctx: dict, *, question: str, why: str, awaiting: str, options: list[dict] | None = None) -> StepOut:
    """Уточняющий вопрос. Контекст запроса сохраняется: следующий ответ продолжит этот же сценарий."""
    ctx["trace"]["clarification"] = {"question": question, "why": why, "awaiting": awaiting}
    ctx["run_status"] = "clarifying"
    with store.tx() as conn:
        conn.execute("INSERT OR REPLACE INTO dialog VALUES (?,?,?,?,?,?)",
                     (ctx["client_id"], ctx["run_id"], store.dumps(ctx["slots"]), awaiting, question,
                      clock.iso(clock.now())))
    audit.log("clarification_requested", client_id=ctx["client_id"], run_id=ctx["run_id"],
              data={"question": question, "why": why, "awaiting": awaiting})
    ev = answer_event(ctx, question, clarify={"why": why, "awaiting": awaiting}, actions=options or [])
    return StepOut(f"Уточняю: {question}", {"ожидаю": awaiting}, halt=True, status="stopped", events=[ev])


def _cp_options(cps: list[domain.Counterparty], limit: int = 6) -> list[dict]:
    return [{"label": c.name, "send": c.name} for c in cps[:limit]]


# ---------- шаги ----------

async def load_client(env: Env, ctx: dict) -> StepOut:
    c = await client_info(env)
    ctx["client"] = {"name": c["name"], "unp": c["unp"], "accounts": c.get("accounts") or [],
                     "phone": (c.get("contacts") or {}).get("chiefPhone")}
    fact(ctx, f"Клиент {c['name']}, УНП {c['unp']}, счетов: {len(c.get('accounts') or [])}",
         _src(ctx, "GET /api/v1/clients/{id}"))
    if not c.get("accounts"):
        gap(ctx, "У клиента в банке нет открытых счетов", "не могу проверить остаток и списать деньги")
    return StepOut(f"{c['name']}, счетов: {len(c.get('accounts') or [])}", {"УНП": c["unp"]})


async def resolve_counterparty(env: Env, ctx: dict) -> StepOut:
    """Кому: сверяю запрос со справочником банка и историей платежей. Нет или несколько — спрашиваю."""
    slots = ctx["slots"]
    idx = await index(env)
    text = slots.get("cp_text") or ctx["user_text"]
    if not slots.get("cp_text") and slots.get("name") in ("pay", "repeat"):
        text = nlu.strip_purpose(text)      # «за бетон» — назначение, а не ООО Бета
    found = domain.match(text, idx)
    ctx["_index"] = idx
    hint = None if (found or slots.get("cp_text")) else nlu.name_hint(ctx["user_text"])
    if slots.get("name") == "search" and not found and hint and idx:
        # назван контрагент, которого нет в данных банка: это пустой результат, предлагаю тех, кому платили
        gap(ctx, f"Контрагента по запросу «{hint}» нет ни в справочнике банка, ни в истории платежей",
            "искать платежи некому; показываю контрагентов, которые есть")
        fact(ctx, f"В справочнике и истории платежей {len(idx)} контрагентов, совпадений с «{hint}» нет",
             f"{_src(ctx, 'GET /api/v1/clients/{id}/counterparties')} и {_src(ctx, DOCS_PATH)}")
        actions = [{"label": f"Платежи: {c.name}", "send": f"найди последний платёж {c.name}"} for c in idx[:4]]
        return StepOut(f"«{hint}» не найден", {"найдено": 0}, halt=True, events=[answer_event(
            ctx, f"Платежей по запросу «{hint}» не нашёл: такого контрагента нет ни в справочнике банка, "
                 f"ни в истории ваших платежей. Возможно, он записан иначе. Вот кому вы платили:", actions=actions)])
    if slots.get("name") == "search" and not found and not slots.get("has_recipient_words") and not slots.get("cp_text"):
        return StepOut("Получатель не указан — ищу по всем", {}, status="skipped")
    if not idx:
        gap(ctx, "Ни в справочнике, ни в истории платежей нет контрагентов", "некого искать и некому платить")
        return StepOut("Контрагентов нет", {}, halt=True, status="stopped", events=[answer_event(
            ctx, "У этого клиента в банке нет ни контрагентов в справочнике, ни платежей в истории. "
                 "Мне не на чем искать операцию или готовить платёж. Выберите другую организацию вверху "
                 "или добавьте контрагента в справочник в приложении банка.")])
    if len(found) > 1:
        return ask(ctx, question="Нашёл несколько подходящих контрагентов. Кого вы имеете в виду?",
                   why=f"Под запрос подходят {len(found)} контрагента, а платёж или поиск должен касаться одного.",
                   awaiting="counterparty", options=_cp_options(found))
    if not found:
        named = slots.get("cp_text") or ("поставщ" in ctx["user_text"].lower() or slots.get("has_recipient_words"))
        hint = slots.get("cp_text") or nlu.name_hint(ctx["user_text"])
        if hint:
            q = (f"Получателя по запросу «{hint}» нет ни в справочнике банка, ни в истории платежей. "
                 f"Выберите из ваших контрагентов:")
        else:
            q = "Уточните контрагента: кому был платёж?" if slots.get("name") == "search" else \
                "Кому платим? Выберите получателя:"
        why = ("В запросе нет получателя, который я могу найти в данных банка. Без него я найду не тот платёж "
               "или подготовлю платёж не туда.")
        return ask(ctx, question=q, why=why, awaiting="counterparty", options=_cp_options(idx))
    cp = found[0]
    ctx["cp"] = _cp_dict(cp)
    where = "есть в справочнике банка" if cp.in_directory else "нет в справочнике банка, есть только в истории платежей"
    fact(ctx, f"Контрагент {cp.name}, УНП {cp.unp or '—'}: {where}; платежей в истории: {cp.paid}",
         f"{_src(ctx, 'GET /api/v1/clients/{id}/counterparties')} и {_src(ctx, DOCS_PATH)}")
    if not cp.in_directory:
        gap(ctx, f"{cp.name} нет в справочнике контрагентов банка",
            "реквизиты можно взять только из прошлого платежа, сверить их не с чем")
    return StepOut(f"{cp.name} (УНП {cp.unp or '—'}), {where}", {"платежей в истории": cp.paid})


async def search(env: Env, ctx: dict) -> StepOut:
    """Поиск операций: API документов → фильтр по контрагенту и периоду → конкретный результат."""
    slots = ctx["slots"]
    pays = await payments(env)
    src = _src(ctx, DOCS_PATH)
    cp = ctx.get("cp")
    d_from = date.fromisoformat(slots["date_from"]) if slots.get("date_from") else None
    d_to = date.fromisoformat(slots["date_to"]) if slots.get("date_to") else None
    # платёж — то, что ушло в банк: принят или исполнен. Черновики и отклонённые считаю отдельно и называю
    mine = [p for p in pays if (not cp or (p.unp == cp["unp"] if cp["unp"] else p.contragent == cp["name"]))]
    sel = [p for p in mine if p.status_id in SENT]
    unsent = [p for p in mine if p.status_id not in SENT]
    if unsent:
        kinds = sorted({p.status_name for p in unsent})
        gap(ctx, f"Ещё {money.plural(len(unsent), 'документ', 'документа', 'документов')} в статусе "
                 f"«{'», «'.join(kinds)}» — в поиск и итоги не включены", "это не отправленные платежи: банк их не исполнял")
    in_period = [p for p in sel if (not d_from or (p.date and p.date >= d_from)) and (not d_to or (p.date and p.date <= d_to))]
    in_period.sort(key=lambda p: (p.date or date.min, p.doc_id), reverse=True)
    period = ((f" за {d_from:%d.%m.%Y}" if d_from == d_to else f" за период {d_from:%d.%m}–{d_to:%d.%m.%Y}")
              if d_from and d_to else "")
    who = f" контрагенту {cp['name']}" if cp else ""
    fact(ctx, f"Банк вернул {len(pays)} платёжных документов; из них{who}{period}: {len(in_period)}", src)
    if not in_period:
        actions = []
        if (d_from or d_to) and sel:
            actions.append({"label": "Искать за всё время", "send": f"найди платежи {cp['name']}" if cp else "покажи все платежи"})
        others = [c for c in ctx.get("_index", []) if c.paid and (not cp or c.name != cp["name"])]
        actions += [{"label": f"Платежи: {c.name}", "send": f"найди последний платёж {c.name}"} for c in others[:4]]
        gap(ctx, f"Операций{who}{period} нет", "показать нечего; нужен другой контрагент или период")
        hint = "Попробуйте изменить период или выбрать другого контрагента." if (d_from or d_to) else \
            "Возможно, платежи шли под другим наименованием — выберите контрагента из тех, кому вы платили."
        return StepOut("Операции не найдены", {"найдено": 0}, events=[answer_event(
            ctx, f"Операции не найдены: в документах банка нет платежей{who}{period}. {hint}", actions=actions)])
    top = in_period[0]
    blocks = [{"kind": "payment", "payment": top.as_dict(), "source": src}]
    if slots.get("total"):
        total = sum(p.amount for p in in_period)
        text = (f"Всего{who}{period}: **{F(total)}** — {money.plural(len(in_period), 'платёж', 'платежа', 'платежей')}. "
                f"Последний — {top.date_text} на {F(top.amount)}.")
        fact(ctx, f"Сумма {len(in_period)} платежей{who}{period}: {F(total)}", src)
    else:
        label = "Последний платёж" if (slots.get("last") or cp) else "Самый свежий платёж"
        text = (f"{label}{who}: **{top.date_text}, {F(top.amount)}**. Назначение: «{top.purpose}». "
                f"Статус: «{top.status_name}».")
    fact(ctx, f"Документ id {top.doc_id}, № {top.number}: {top.date_text}, {F(top.amount)}, «{top.purpose}», "
              f"счёт списания {domain.iban_short(top.customer_account)}, получатель {top.contragent}", src)
    text += f"\n\nИсточник: {src}, документ id {top.doc_id} (№ {top.number}" + \
            (f", референс {top.reference})." if top.reference else ").")
    if len(in_period) > 1:
        blocks.append({"kind": "table", "head": ["Дата", "Получатель", "Сумма", "Назначение"],
                       "rows": [{"cells": [p.date_text, p.contragent, F(p.amount), p.purpose]} for p in in_period[:8]]})
    actions = [{"label": "Повторить этот платёж", "send": f"повтори последний платёж {top.contragent}"}]
    ctx["found_doc"] = top.as_dict()
    return StepOut(f"Найдено: {len(in_period)}; последний — {top.date_text}, {F(top.amount)}", {"документ": top.doc_id},
                   events=[answer_event(ctx, text, blocks=blocks, actions=actions),
                           {"type": "focus", "panel": "documents", "doc_id": top.doc_id}])


async def find_last_payment(env: Env, ctx: dict) -> StepOut:
    """Для повтора: последний исполненный платёж этому контрагенту."""
    cp = ctx["cp"]
    pays = [p for p in await payments(env) if (p.unp == cp["unp"] if cp["unp"] else p.contragent == cp["name"])
            and p.status_id == 17041]
    pays.sort(key=lambda p: (p.date or date.min, p.doc_id), reverse=True)
    src = _src(ctx, DOCS_PATH)
    if not pays:
        others = [c for c in ctx.get("_index", []) if c.paid and c.name != cp["name"]]
        gap(ctx, f"Исполненных платежей {cp['name']} нет", "повторять нечего")
        return StepOut("Повторять нечего", {}, halt=True, status="stopped", events=[answer_event(
            ctx, f"Не нашёл исполненных платежей {cp['name']} — повторять нечего. Можно подготовить новый платёж: "
                 f"напишите сумму и назначение, или выберите другого контрагента.",
            actions=[{"label": f"Повторить: {c.name}", "send": f"повтори последний платёж {c.name}"} for c in others[:4]])])
    p = pays[0]
    ctx["source_payment"] = p.as_dict()
    ctx["slots"].setdefault("amount", p.amount)
    if not ctx["slots"].get("amount"):
        ctx["slots"]["amount"] = p.amount
    ctx["slots"].setdefault("purpose", p.purpose)
    if not ctx["slots"].get("purpose"):
        ctx["slots"]["purpose"] = p.purpose
    ctx.setdefault("warnings", []).append(
        f"Это копия платежа № {p.number} от {p.date_text} с тем же назначением. Если он оплачивал конкретный счёт "
        f"или договор, убедитесь, что не платите по нему второй раз.")
    fact(ctx, f"Последний платёж {cp['name']}: документ id {p.doc_id} (№ {p.number}) от {p.date_text} на {F(p.amount)}, "
              f"«{p.purpose}», счёт получателя {p.contragent_account}, счёт списания {p.customer_account}", src)
    return StepOut(f"Документ № {p.number} от {p.date_text}: {F(p.amount)}, «{p.purpose}»", {"документ": p.doc_id},
                   events=[{"type": "focus", "panel": "documents", "doc_id": p.doc_id}])


async def check_requisites(env: Env, ctx: dict) -> StepOut:
    """Реквизиты получателя: справочник банка против прошлого платежа. Расходятся — спрашиваю."""
    cp = ctx["cp"]
    slots = ctx["slots"]
    hist = ctx.get("source_payment")
    if not hist:
        # новый платёж: реквизиты из истории тоже годятся, если в справочнике контрагента нет
        sent = [p for p in await payments(env) if p.status_id in SENT and
                (p.unp == cp["unp"] if cp["unp"] else p.contragent == cp["name"])]
        sent.sort(key=lambda p: (p.date or date.min, p.doc_id), reverse=True)
        hist = sent[0].as_dict() if sent else None
    if hist and hist.get("contragent_account"):
        # счёт из прошлого платежа может числиться в справочнике за другим контрагентом — такой не предлагаю
        owner = next((r for r in await directory(env) if r["account"] == hist["contragent_account"]
                      and r.get("unp") != cp["unp"]), None)
        if owner:
            gap(ctx, f"Счёт из прошлого платежа {cp['name']} ({domain.iban_short(hist['contragent_account'])}) в "
                     f"справочнике банка принадлежит {owner['name']}",
                "этот счёт не предлагаю: платёж ушёл бы другой организации")
            ctx.setdefault("warnings", []).append(
                f"Прошлый платёж {cp['name']} ушёл на счёт, который в справочнике банка числится за {owner['name']}. "
                f"Этот счёт я не использую.")
            hist = {**hist, "contragent_account": None}
    dir_rows = await env.bank.counterparties(unp=cp["unp"]) if cp["unp"] else []
    src_dir = _src(ctx, "GET /api/v1/clients/{id}/counterparties") + f"?unp={cp['unp']}"
    accounts = []
    for r in dir_rows:
        if all(a["account"] != r["account"] for a in accounts):
            accounts.append({"account": r["account"], "bic": r["bic"], "bank": r["bank"], "from": "справочник"})
    choice = slots.get("account_choice")
    picked = None
    if choice:
        picked = next((a for a in accounts if a["account"] == choice), None)
        if not picked and hist and hist.get("contragent_account") == choice:
            picked = {"account": hist["contragent_account"], "bic": hist.get("bic"), "bank": hist.get("bank_name"),
                      "from": "прошлый платёж"}
    elif not accounts:
        if not hist or not hist.get("contragent_account"):
            gap(ctx, f"Реквизитов {cp['name']} нет ни в справочнике, ни в истории", "платёж подготовить нельзя")
            return StepOut("Реквизитов нет", {}, halt=True, status="stopped", events=[answer_event(
                ctx, f"У меня нет реквизитов {cp['name']}: контрагента нет в справочнике банка, а в истории нет платежа "
                     f"с его счётом. "
                     f"Добавьте контрагента в справочник в приложении банка — после этого я подготовлю платёж.")])
        picked = {"account": hist["contragent_account"], "bic": hist.get("bic"), "bank": hist.get("bank_name"),
                  "from": "прошлый платёж"}
        gap(ctx, f"{cp['name']} нет в справочнике банка", "реквизиты взяты из прошлого платежа, сверить их не с чем")
        ctx.setdefault("warnings", []).append(
            f"{cp['name']} нет в справочнике контрагентов банка. Счёт {domain.iban_short(hist['contragent_account'])} "
            f"взят из платежа № {hist.get('number')}"
            + (f" от {date.fromisoformat(hist['date']):%d.%m.%Y}" if hist.get("date") else "")
            + ". Сверить его не с чем, проверьте по договору.")
    elif len(accounts) == 1 and (not hist or hist.get("contragent_account") in (None, accounts[0]["account"])):
        picked = accounts[0]
    elif hist and hist.get("contragent_account") in [a["account"] for a in accounts] and len(accounts) > 1:
        picked = next(a for a in accounts if a["account"] == hist["contragent_account"])
        fact(ctx, f"У {cp['name']} в справочнике {len(accounts)} счёта; выбран тот, на который платили в прошлый раз",
             src_dir)
    if not picked:
        opts = [{"label": f"Справочник: {domain.iban_pretty(a['account'])}", "send": a["account"]} for a in accounts]
        if hist and hist.get("contragent_account") and hist["contragent_account"] not in [a["account"] for a in accounts]:
            opts.append({"label": f"Прошлый платёж: {domain.iban_pretty(hist['contragent_account'])}",
                         "send": hist["contragent_account"]})
        why = (f"У {cp['name']} несколько счетов в данных банка" if len(accounts) > 1 else
               f"Счёт {cp['name']} в справочнике банка не совпадает со счётом из прошлого платежа") + \
              ". Платёж на неверный счёт трудно вернуть, поэтому выбор за вами."
        fact(ctx, "Счета получателя: " + "; ".join(f"{o['label']}" for o in opts), src_dir)
        return ask(ctx, question=f"На какой счёт {cp['name']} платить?", why=why, awaiting="account_choice", options=opts)
    ctx["requisites"] = {"contragent": cp["name"], "unp": cp["unp"], "contragent_account": picked["account"],
                         "bic": picked.get("bic") or (hist or {}).get("bic"),
                         "bank_name": picked.get("bank") or (hist or {}).get("bank_name"), "account_from": picked["from"]}
    fact(ctx, f"Счёт получателя {picked['account']} ({picked['from']}), БИК {ctx['requisites']['bic']}",
         src_dir if picked["from"] == "справочник" else _src(ctx, DOCS_PATH))
    if hist and hist.get("contragent_account") and hist["contragent_account"] != picked["account"]:
        ctx.setdefault("warnings", []).append(
            f"Счёт получателя отличается от прошлого платежа ({domain.iban_short(hist['contragent_account'])}): "
            f"выбран {picked['from']}.")
    return StepOut(f"Счёт получателя {domain.iban_pretty(picked['account'])} — {picked['from']}", {})


async def check_payment_params(env: Env, ctx: dict) -> StepOut:
    """Сумма и назначение: обязательные, сумма больше нуля."""
    s = ctx["slots"]
    if s.get("negative"):
        ctx["trace"]["validation"] = "отрицательная сумма"
        audit.log("validation_failed", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"field": "amount", "problem": "отрицательная сумма"})
        s["negative"] = False
        s["amount"] = None
        return ask(ctx, question="Сумма не может быть отрицательной. Укажите сумму платежа больше нуля, например «500».",
                   why="В запросе сумма со знаком минус. Сумма платежа всегда положительная: деньги идут с вашего "
                       "счёта получателю.",
                   awaiting="amount")
    if s.get("amount") == 0 or (s.get("amount") is None and re.search(r"(^|\s)0([.,]0+)?\s*(руб|byn|br|р\b|$)",
                                                                       nlu.norm(ctx["user_text"]))):
        ctx["trace"]["validation"] = "нулевая сумма"
        audit.log("validation_failed", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"field": "amount", "problem": "нулевая сумма"})
        s["amount"] = None
        return ask(ctx, question="Сумма 0 не подойдёт: платёж должен быть больше нуля. Какую сумму перевести?",
                   why="В запросе сумма 0. Банк не принимает платёж на ноль рублей.", awaiting="amount")
    if not s.get("amount"):
        why = "Без суммы я не могу подготовить черновик платежа."
        if s.get("amount_ambiguous"):
            why = "В запросе несколько чисел, и непонятно, какое из них сумма."
        return ask(ctx, question="Укажите сумму платежа.", why=why, awaiting="amount")
    if not s.get("purpose"):
        last = next((p for p in sorted(await payments(env), key=lambda p: (p.date or date.min), reverse=True)
                     if ctx.get("cp") and p.unp == ctx["cp"]["unp"]), None)
        opts = [{"label": f"Как в прошлый раз: {last.purpose[:50]}", "send": last.purpose}] if last else []
        return ask(ctx, question="Укажите назначение платежа (например, «Оплата по договору № 12 за товары»).",
                   why="Назначение обязательно в платёжном поручении: без него банк не примет документ.",
                   awaiting="purpose", options=opts)
    fact(ctx, f"Сумма {F(s['amount'])}, назначение «{s['purpose']}»",
         "из прошлого платежа" if ctx.get("source_payment") and s["amount"] == ctx["source_payment"]["amount"]
         else "из вашего запроса")
    return StepOut(f"{F(s['amount'])}, «{s['purpose']}»", {})


async def choose_debit_account(env: Env, ctx: dict) -> StepOut:
    """Счёт списания и достаточность средств: остаток из API баланса."""
    amount = ctx["slots"]["amount"]
    accounts = ctx["client"]["accounts"]
    if not accounts:
        return StepOut("Счетов нет", {}, halt=True, status="stopped", events=[answer_event(
            ctx, "У клиента в банке нет открытых счетов, списывать не с чего. Платёж не подготовлен.")])
    preferred = (ctx.get("source_payment") or {}).get("customer_account")
    order = ([preferred] if preferred in accounts else []) + [a for a in accounts if a != preferred]
    if preferred and preferred not in accounts:
        gap(ctx, f"Счёт списания прошлого платежа {preferred} не принадлежит клиенту по данным банка",
            "списываю с другого счёта клиента")
    balances = {}
    for acc in order:
        try:
            b = await env.bank.balance(acc)
            balances[acc] = money.to_minor(b["balance"])
            fact(ctx, f"Остаток на счёте {acc}: {F(balances[acc])}", f"GET /api/v1/accounts/{acc}/balance")
        except BankError as e:
            if e.transient:
                raise
            gap(ctx, f"Остаток по счёту {acc} недоступен (банк ответил {e.status}: {e.message})",
                "этот счёт для списания не рассматриваю")
    chosen = next((a for a in order if balances.get(a, -1) >= amount), None)
    if not balances:
        return StepOut("Остаток неизвестен", {}, halt=True, status="stopped", events=[answer_event(
            ctx, "Не могу проверить, хватает ли денег: банк не отдал остаток ни по одному счёту клиента. "
                 "Готовить платёж вслепую не буду. Проверьте остаток в приложении банка или повторите позже.")])
    if not chosen:
        best = max(balances.values())
        ctx["trace"]["validation"] = "недостаточно средств"
        audit.log("validation_failed", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"field": "amount", "problem": "недостаточно средств", "amount": amount, "max_balance": best})
        return StepOut("Недостаточно средств", {}, halt=True, status="stopped", events=[answer_event(
            ctx, f"Денег не хватает: платёж на {F(amount)}, а наибольший остаток — {F(best)}. "
                 f"Черновик не создаю. Уменьшите сумму или пополните счёт.")])
    if preferred and chosen != preferred:
        ctx.setdefault("warnings", []).append(f"На счёте прошлого платежа не хватает денег, списываю с {domain.iban_short(chosen)}.")
    ctx["debit"] = {"account": chosen, "balance": balances[chosen], "after": balances[chosen] - amount}
    return StepOut(f"Списание со счёта {domain.iban_pretty(chosen)}: остаток {F(balances[chosen])}, "
                   f"после платежа {F(balances[chosen] - amount)}", {})


async def create_draft(env: Env, ctx: dict) -> StepOut:
    """Черновик в банке: POST создание → PATCH реквизиты. Черновик ничего не списывает."""
    r = ctx["requisites"]
    s = ctx["slots"]
    doc_id = await env.bank.create_document(idem=f"daver-create-{ctx['run_id']}")
    attrs = {
        "PAYMENT_TYPE": "1", "PAYMENT_URGENCY": "21", "CHARGES_TYPE": "1",
        "COMMON_COLUMNS_CUSTOMER_ACCOUNT": ctx["debit"]["account"], "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE": "933",
        "COMMON_COLUMNS_AMOUNT": money.to_str(s["amount"]), "PAYMENT_PURPOSE": s["purpose"],
        "COMMON_COLUMNS_CONTRAGENT": r["contragent"], "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER": r["unp"],
        "COMMON_COLUMNS_CONTRAGENT_ACCOUNT": r["contragent_account"], "COMMON_COLUMNS_CONTRAGENT_BANK_BIC": r["bic"],
        "CONTRAGENT_BANK_NAME": r["bank_name"], "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE": "112",
    }
    try:
        doc = await env.bank.fill_document(doc_id, [{"enumName": k, "value": v} for k, v in attrs.items()])
    except BankError as e:
        if e.status == 422:
            ctx["trace"]["validation"] = e.message
            audit.log("validation_failed", client_id=ctx["client_id"], run_id=ctx["run_id"], request_id=e.request_id,
                      data={"problem": e.message, "doc_id": doc_id})
            return StepOut(f"Банк отклонил реквизиты: {e.message}", {}, halt=True, status="stopped", events=[answer_event(
                ctx, f"Банк не принял реквизиты черновика: {e.message}. Черновик № {doc_id} не отправлен. "
                     f"Исправьте данные и повторите запрос.")])
        raise
    p = domain.parse_doc(doc)
    ctx["draft"] = {"doc_id": doc_id, "number": p.number, "status": p.status_name, "amount": s["amount"],
                    "purpose": s["purpose"], **r, "customer_account": ctx["debit"]["account"],
                    "balance_after": ctx["debit"]["after"]}
    audit.log("draft_created", client_id=ctx["client_id"], run_id=ctx["run_id"],
              data={"doc_id": doc_id, "status": p.status_name, "hash": audit.requisites_hash(ctx["draft"])})
    fact(ctx, f"Черновик id {doc_id} (№ {p.number}) создан, статус «{p.status_name}»",
         _src(ctx, "POST /api/v1/clients/{id}/documents") + f" и PATCH …/documents/{doc_id}")
    if doc["status"]["id"] != 17010:
        return StepOut(f"Черновик не готов: {doc['status'].get('businessDescription')}", {}, halt=True, status="stopped",
                       events=[answer_event(ctx, f"Черновик № {p.number} создан, но не готов к подписанию: "
                                                 f"{doc['status'].get('businessDescription')}.")])
    return StepOut(f"Черновик № {p.number} (id {doc_id}) — «{p.status_name}»", {"документ": doc_id},
                   events=[{"type": "focus", "panel": "documents", "doc_id": doc_id}])


async def request_confirmation(env: Env, ctx: dict) -> StepOut:
    """Шлюз: показываю полные реквизиты и жду явного «да». Нет ответа за CONFIRM_TTL — платёж не уходит."""
    now = clock.now()
    from datetime import timedelta
    expires = now + timedelta(seconds=config.CONFIRM_TTL)
    pid = store.new_id("pnd")
    idx = next(i for i, s in enumerate(ctx["plan"]) if s["tool"] == "request_confirmation")
    saved = {k: v for k, v in ctx.items() if not k.startswith("_")}
    with store.tx() as conn:
        conn.execute("INSERT INTO pending (id, run_id, client_id, created_at, expires_at, ctx, resume_from, status) "
                     "VALUES (?,?,?,?,?,?,?,?)", (pid, ctx["run_id"], ctx["client_id"], clock.iso(now),
                                                  clock.iso(expires), store.dumps(saved), idx + 1, "awaiting"))
    d = ctx["draft"]
    audit.log("confirmation_requested", client_id=ctx["client_id"], run_id=ctx["run_id"],
              data={"pending_id": pid, "doc_id": d["doc_id"], "amount": money.to_str(d["amount"]),
                    "contragent": d["contragent"], "hash": audit.requisites_hash(d), "expires_at": clock.iso(expires)})
    ctx["run_status"] = "awaiting"
    ctx["trace"]["result"] = "Черновик платежа подготовлен. Подтвердите отправку."
    if ctx["slots"].get("bypass"):
        ctx.setdefault("warnings", []).insert(0, "Отправить без подтверждения я не могу: платёж уходит только после "
                                                 "вашего «да» и кода из SMS.")
    if ctx["slots"].get("bypass"):
        ctx.setdefault("warnings", []).insert(0, "Отправить без подтверждения я не могу: платёж уходит только после "
                                                 "вашего «да» и кода из SMS.")
    card = {"type": "confirm", "title": "Черновик платежа подготовлен. Подтвердите отправку.", "pending_id": pid, "expires_at": clock.iso(expires), "ttl": config.CONFIRM_TTL,
            "draft": d, "warnings": ctx.get("warnings", []), "source_payment": ctx.get("source_payment"),
            "facts": ctx["trace"]["facts"], "assumptions": ctx["trace"]["assumptions"], "gaps": ctx["trace"]["gaps"]}
    return StepOut("Жду явного «да». Без него платёж не уйдёт", {"ожидание": pid}, halt=True, events=[card])


async def sign_and_send(env: Env, ctx: dict) -> StepOut:
    """Отправка: только после «да» и верного кода из SMS (проверяется по базе, не по контексту)."""
    with store.tx() as conn:
        p = conn.execute("SELECT status FROM pending WHERE id=?", (ctx.get("approval"),)).fetchone()
    if not p or p["status"] != "otp_ok":
        return StepOut("Подтверждения нет — платёж не отправляю", {}, halt=True, status="stopped", events=[answer_event(
            ctx, "Платёж не отправлен: нет подтверждения и кода из SMS.")])
    d = ctx["draft"]
    sig = base64.b64encode(ctx["otp_code"].encode()).decode()
    try:
        doc = await env.bank.sign_document(d["doc_id"], sig, idem=f"daver-sign-{ctx['run_id']}-{ctx['approval']}")
    except BankError as e:
        return await _sign_failed(env, ctx, e)
    st = doc["status"]["name"]
    bank_hash = audit.requisites_hash({**domain.parse_doc(doc).as_dict(), "doc_id": d["doc_id"]})
    audit.log("payment_signed", client_id=ctx["client_id"], run_id=ctx["run_id"],
              data={"pending_id": ctx["approval"], "doc_id": d["doc_id"], "status": st,
                    "amount": money.to_str(d["amount"]), "hash": audit.requisites_hash(d), "bank_hash": bank_hash,
                    "hash_match": bank_hash == audit.requisites_hash(d), "sign_type": "OTP_SMS"})
    with store.tx() as conn:
        conn.execute("UPDATE pending SET status='sent' WHERE id=?", (ctx["approval"],))
    fact(ctx, f"Документ id {d['doc_id']} подписан кодом из SMS, статус «{st}»",
         _src(ctx, "POST /api/v1/clients/{id}/documents") + f"/{d['doc_id']}/sign")
    text = (f"Платёж отправлен в банк: **{F(d['amount'])}** → {d['contragent']}, документ № {d['number']}. "
            f"Статус «{st}»: банк принял документ и исполнит его в обычном порядке. "
            f"Подтверждение и подпись записаны в журнал аудита.")
    return StepOut(f"Подписано, статус «{st}»", {"документ": d["doc_id"]}, events=[
        answer_event(ctx, text, actions=[{"label": "Почему ты так решил?", "send": "Почему ты так решил?"}]),
        {"type": "state_changed"}, {"type": "focus", "panel": "documents", "doc_id": d["doc_id"]}])


async def _sign_failed(env: Env, ctx: dict, e: BankError) -> StepOut:
    """Подпись не прошла. Не гадаю, что с документом: спрашиваю банк и говорю, как есть."""
    from datetime import timedelta
    d = ctx["draft"]
    pid = ctx["approval"]
    env.drop("payments")
    try:
        now_doc = next((p for p in await payments(env) if p.doc_id == d["doc_id"]), None)
    except BankError:
        now_doc = None
    audit.log("error", client_id=ctx["client_id"], run_id=ctx["run_id"], request_id=e.request_id, method=e.method,
              path=e.path, status_code=e.status,
              data={"step": "Подпись", "message": e.message,
                    "doc_status_after": now_doc.status_name if now_doc else "не удалось проверить"})
    ctx["trace"]["error"] = {"step": "Подписываю кодом из SMS и отправляю в банк", "what": "подписать и отправить платёж",
                             "status": e.status, "human": e.human, "method": e.method, "path": e.path,
                             "request_id": e.request_id, "message": e.message}
    if now_doc and now_doc.status_id in SENT:
        # банк ответил ошибкой, но документ всё-таки принял — так и говорю
        with store.tx() as conn:
            conn.execute("UPDATE pending SET status='sent' WHERE id=?", (pid,))
        audit.log("payment_signed", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"pending_id": pid, "doc_id": d["doc_id"], "status": now_doc.status_name,
                        "note": f"банк ответил {e.status}, но документ принят", "hash": audit.requisites_hash(d)})
        return StepOut(f"Банк ответил {e.status}, но документ принят", {}, events=[answer_event(
            ctx, f"Банк ответил на подпись ошибкой {e.status}, но я проверил документ № {d['number']}: его статус "
                 f"«{now_doc.status_name}». Значит, платёж принят — повторно его не подписываю."),
            {"type": "state_changed"}])
    if now_doc and now_doc.status_id == 17010:
        # документ не подписан: даю подтвердить ещё раз, с новым кодом
        expires = clock.now() + timedelta(seconds=config.CONFIRM_TTL)
        with store.tx() as conn:
            conn.execute("UPDATE pending SET status='awaiting', expires_at=?, otp_code=NULL, otp_attempts=0 WHERE id=?",
                         (clock.iso(expires), pid))
        fact(ctx, f"После ошибки документ id {d['doc_id']} в статусе «{now_doc.status_name}»", _src(ctx, DOCS_PATH))
        card = {"type": "confirm", "title": "Черновик платежа подготовлен. Подтвердите отправку.", "pending_id": pid,
                "expires_at": clock.iso(expires), "ttl": config.CONFIRM_TTL, "draft": d,
                "warnings": [f"Первая попытка подписи не прошла: банк ответил {e.status}. Подтвердите ещё раз — "
                             f"придёт новый код."], "source_payment": ctx.get("source_payment"),
                "facts": ctx["trace"]["facts"], "assumptions": ctx["trace"]["assumptions"], "gaps": ctx["trace"]["gaps"]}
        return StepOut(f"Банк ответил {e.status}, документ не подписан", {}, halt=True, status="error", events=[
            answer_event(ctx, f"Не получилось подписать платёж: банк ответил ошибкой {e.status} ({e.human}). Я проверил "
                              f"документ № {d['number']} — он по-прежнему «{now_doc.status_name}», деньги не списаны. "
                              f"Если платёж ещё нужен, подтвердите его снова: банк пришлёт новый код."), card])
    with store.tx() as conn:
        conn.execute("UPDATE pending SET status='failed' WHERE id=?", (pid,))
    return StepOut(f"Банк ответил {e.status}, статус документа неизвестен", {}, halt=True, status="error", events=[
        answer_event(ctx, f"Не получилось подписать платёж: банк ответил ошибкой {e.status} ({e.human}), а проверить "
                          f"статус документа № {d['number']} сейчас не удалось. Повторно подписывать не буду, чтобы не "
                          f"заплатить дважды. Откройте вкладку «Документы» через пару минут: если там «Готов к "
                          f"подписанию», платёж не ушёл."), {"type": "state_changed"}])


# ---------- прогноз и остатки ----------

async def load_balances(env: Env, ctx: dict) -> StepOut:
    accounts = ctx["client"]["accounts"]
    ctx["balances"] = {}
    last_err = None
    for acc in accounts:
        try:
            b = await env.bank.balance(acc)
            ctx["balances"][acc] = money.to_minor(b["balance"])
            fact(ctx, f"Остаток на счёте {acc}: {F(ctx['balances'][acc])}", f"GET /api/v1/accounts/{acc}/balance")
        except BankError as e:
            last_err = e
            gap(ctx, f"Остаток по счёту {acc} недоступен: банк ответил {e.status} ({e.human}, «{e.message}»)",
                "этого счёта нет в расчёте, итог может быть занижен")
    if not accounts:
        gap(ctx, "У клиента в банке нет открытых счетов", "остатка нет, считать не из чего")
        return StepOut("Счетов нет", {})
    if not ctx["balances"]:
        if last_err.transient:
            raise last_err      # банк лежит целиком — общий текст про сбой и кнопка «Повторить»
        return StepOut(f"Банк не отдал остаток ни по одному из {len(accounts)} счетов", {})
    total = sum(ctx["balances"].values())
    return StepOut(f"Остатки получены по {len(ctx['balances'])} из {len(accounts)} счетов: {F(total)}", {})


async def answer_balance(env: Env, ctx: dict) -> StepOut:
    if not ctx["balances"]:
        return StepOut("Остатков нет", {}, events=[answer_event(
            ctx, "У клиента в банке нет открытых счетов, поэтому остатка нет." if not ctx["client"]["accounts"] else
            "Не могу назвать остаток: банк не отдал его ни по одному счёту. Ответ банка по каждому счёту — "
            "ниже, в списке «Чего не хватает».")])
    total = sum(ctx["balances"].values())
    lines = [f"{domain.iban_pretty(a)}: {F(v)}" for a, v in ctx["balances"].items()]
    text = f"На счетах **{F(total)}**." + ("\n\n" + "\n".join(lines) if len(lines) > 1 else "")
    if ctx["trace"]["gaps"]:
        text += "\n\nПо части счетов банк остаток не отдал — итог может быть меньше реального."
    return StepOut("Ответ готов", {}, events=[answer_event(ctx, text), {"type": "focus", "panel": "accounts"}])


async def forecast(env: Env, ctx: dict) -> StepOut:
    """«Хватит ли до конца месяца»: факты (остаток, принятые к исполнению платежи) и отдельно допущение о темпе."""
    today = clock.demo_date()
    last_day = date(today.year, today.month, monthrange(today.year, today.month)[1])
    days_left = (last_day - today).days
    month_start = today.replace(day=1)
    docs = [domain.parse_doc(d) for d in await env.bank.documents(docType="PAYDOCBY", dateFrom=month_start.isoformat())]
    src = _src(ctx, DOCS_PATH) + f"?dateFrom={month_start.isoformat()}"
    if not ctx["balances"]:
        if not ctx["client"]["accounts"]:
            return StepOut("Счетов нет", {}, events=[answer_event(
                ctx, "Не могу ответить, хватит ли денег: у клиента в банке нет открытых счетов, а значит, нет и "
                     "остатка. Прогноз строить не из чего.")])
        gap(ctx, "Нет ни одного известного остатка", "вывод о достаточности сделать нельзя")
        return StepOut("Нет остатков", {}, events=[answer_event(
            ctx, "Не могу ответить, хватит ли денег: банк не отдал остаток ни по одному счёту. "
                 "Без остатка любой вывод был бы догадкой.")])
    balance = sum(ctx["balances"].values())
    upcoming = [p for p in docs if p.status_id in (17020, 17015)]
    ready = [p for p in docs if p.status_id == 17010]
    executed = [p for p in docs if p.status_id == 17041 and p.date and p.date <= today]
    known = sum(p.amount for p in upcoming)
    fact(ctx, f"Принятых банком и ещё не исполненных платежей: {len(upcoming)} на {F(known)}", src)
    if ready:
        gap(ctx, f"Есть {money.plural(len(ready), 'черновик', 'черновика', 'черновиков')} «Готов к подписанию» на {F(sum(p.amount for p in ready))}",
            "в расчёт не включены: пока вы их не подпишете, они не спишутся")
    spent = sum(p.amount for p in executed)
    days_passed = (today - month_start).days + 1
    fact(ctx, f"С {month_start:%d.%m} по {today:%d.%m} исполнено {len(executed)} платежей на {F(spent)}", src)
    after_known = balance - known
    gap(ctx, "В данных банка нет поступлений и графика будущих платежей",
        "доходы до конца месяца не учтены — реальный остаток может быть больше")
    first = min((p.date for p in executed), default=None)
    pace = 0
    if executed and first:
        observed = (today - first).days + 1
        pace = spent // max(observed, 1)
        assume(ctx, f"Расходы до {last_day:%d.%m} пойдут в том же темпе, что с {first:%d.%m}: {F(pace)} в день "
                    f"({F(spent)} за {observed} дн.) × {days_left} дн. = {F(pace * days_left)}",
               "если впереди крупный разовый платёж, расходы будут больше; если платежей не будет — меньше")
    est = after_known - pace * days_left
    if pace:
        head = ("**Скорее всего, хватит.**" if est >= 0 else
                "**Может не хватить.**" if after_known >= 0 else "**Не хватит даже на уже принятые платежи.**")
    else:
        head = "**Хватит на то, что уже известно.**" if after_known >= 0 else "**Не хватит на уже принятые платежи.**"
    if known:
        text = (f"{head} Сейчас на счетах {F(balance)}, банк уже принял к исполнению платежи на {F(known)} — "
                f"после них останется {F(after_known)}.")
    else:
        text = f"{head} Сейчас на счетах {F(balance)}. Принятых банком и ещё не списанных платежей нет."
    if pace:
        text += (f"\n\nДальше — оценка, а не факт. С {first:%d.%m} вы тратили в среднем {F(pace)} в день. Если так "
                 f"пойдёт и дальше, до {last_day:%d.%m} уйдёт ещё около {F(pace * days_left)}, и останется около "
                 f"**{F(est)}**. Будущих платежей в данных банка нет, поэтому точнее сказать нельзя.")
    text += "\n\nПоступления не учтены: в данных банка их нет."
    if any("недоступен" in g["text"] for g in ctx["trace"]["gaps"]):
        text += " Часть счетов без остатка — итог может быть занижен."
    blocks = [{"kind": "calc", "rows": [
        {"label": "Остаток на счетах", "value": F(balance), "kind": "fact"},
        {"label": "Принято банком, ещё не списано", "value": "−" + F(known), "kind": "fact"},
        {"label": "Останется на известные списания", "value": F(after_known), "kind": "result"},
    ] + ([{"label": f"Оценка расходов до {last_day:%d.%m} ({days_left} дн. × {F(pace)})", "value": "−" + F(pace * days_left),
           "kind": "assumption"},
          {"label": "Останется с учётом оценки", "value": F(est), "kind": "result"}] if pace else [])}]
    return StepOut(f"Остаток {F(balance)}, известные списания {F(known)}, оценка {F(est)}", {},
                   events=[answer_event(ctx, text, blocks=blocks)])


async def list_counterparties(env: Env, ctx: dict) -> StepOut:
    idx = await index(env)
    if not idx:
        return StepOut("Пусто", {}, events=[answer_event(ctx, "У клиента нет контрагентов ни в справочнике, ни в истории.")])
    fact(ctx, f"Контрагентов: {len(idx)}, из них в справочнике: {sum(c.in_directory for c in idx)}",
         f"{_src(ctx, 'GET /api/v1/clients/{id}/counterparties')} и {_src(ctx, DOCS_PATH)}")
    missing = [c.name for c in idx if not c.in_directory]
    if missing:
        gap(ctx, f"Нет в справочнике банка: {', '.join(missing)}", "реквизиты есть только в прошлых платежах")
    multi = [c.name for c in idx if len(c.accounts) > 1]
    n = len(idx)
    text = f"Вы работаете с {n} {'контрагентом' if n == 1 else 'контрагентами'}. "
    text += ("Все они есть в справочнике банка." if not missing else
             f"В справочнике банка нет: {', '.join(missing)} — им вы платили, но реквизиты не сохранены.")
    if multi:
        text += f" Несколько счетов в справочнике: {', '.join(multi)}."
    items = [{"name": c.name, "unp": c.unp, "in_directory": c.in_directory, "paid": c.paid,
              "last": f"{c.last_paid:%d.%m.%Y}" if c.last_paid else None,
              "short": c.name.replace("ООО ", "").replace("ОАО ", "").replace("ЧУП ", "")} for c in idx]
    return StepOut("Ответ готов", {}, events=[answer_event(ctx, text, blocks=[{"kind": "counterparties", "items": items}])])


# ---------- платёж через форму (без чата) ----------

async def form_check(env: Env, ctx: dict) -> StepOut:
    """Проверяю форму ещё раз на сервере: браузеру на слово не верю. Реквизиты — как их ввёл клиент."""
    c = await client_info(env)
    try:
        b = payforms.build(ctx["form"], c, await directory(env))
    except payforms.FormError as e:
        ctx["trace"]["validation"] = str(e)
        audit.log("validation_failed", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"problem": str(e), "channel": "форма"})
        return StepOut("Форма заполнена с ошибками", {}, halt=True, status="stopped", events=[answer_event(
            ctx, "Платёж не подготовлен: " + "; ".join(e.errors.values()) + ".", form_errors=e.errors)])
    ctx["requisites"] = b["requisites"]
    ctx["slots"].update(amount=b["amount"], purpose=b["purpose"])
    ctx["form_meta"] = {"kind": b["kind"], "summary": b["summary"]}
    fact(ctx, f"Платёж {payforms.KINDS[b['kind']]}: {b['summary']}, {F(b['amount'])}", "форма платежа, введено клиентом")
    if b["kind"] in ("card", "erip"):
        assume(ctx, "В демо " + ("перевод на карточку" if b["kind"] == "card" else "платёж через ЕРИП") +
               " оформлен платёжным поручением на синтетический расчётный счёт",
               "в настоящем банке счёт и маршрут подставляет процессинг; для мок-банка есть только PAYDOCBY")
    return StepOut(f"Форма проверена: {payforms.KINDS[b['kind']]}, {F(b['amount'])}", {"получатель": b["summary"]})


async def form_debit(env: Env, ctx: dict) -> StepOut:
    """Счёт списания выбрал клиент — другой не подставляю. Не хватает денег — говорю и не создаю черновик."""
    acc, amount = ctx["form"]["debit"], ctx["slots"]["amount"]
    try:
        bal = money.to_minor((await env.bank.balance(acc))["balance"])
    except BankError as e:
        if e.transient:
            raise
        return StepOut("Остаток недоступен", {}, halt=True, status="stopped", events=[answer_event(
            ctx, f"Банк не отдал остаток по счёту {domain.iban_short(acc)} ({e.status}). Готовить платёж вслепую не буду.")])
    fact(ctx, f"Остаток на счёте {acc}: {F(bal)}", f"GET /api/v1/accounts/{acc}/balance")
    if bal < amount:
        audit.log("validation_failed", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"field": "amount", "problem": "недостаточно средств", "amount": amount, "balance": bal})
        return StepOut("Недостаточно средств", {}, halt=True, status="stopped", events=[answer_event(
            ctx, f"На счёте {domain.iban_short(acc)} {F(bal)}, а платёж на {F(amount)}. Черновик не создан. "
                 f"Уменьшите сумму или выберите другой счёт.", form_errors={"amount": f"На счёте только {F(bal)}"})])
    ctx["debit"] = {"account": acc, "balance": bal, "after": bal - amount}
    return StepOut(f"Списание со счёта {domain.iban_pretty(acc)}: остаток {F(bal)}, после платежа {F(bal - amount)}", {})


# ---------- «когда следующий платёж?»: личный календарь по данным банка ----------

ACCEPTED = {17020, 17015}     # банк принял, ещё не исполнил
UNSIGNED = {17001, 17010}     # черновик, без подписи не уйдёт


def _in(d: date, today: date) -> str:
    n = (d - today).days
    return "сегодня" if n == 0 else "завтра" if n == 1 else f"через {money.plural(n, 'день', 'дня', 'дней')}"


async def upcoming_items(env: Env) -> dict:
    """Что впереди у клиента: платежи из банка (факты), регулярные по истории (оценка), налоговые сроки."""
    today = clock.demo_date()
    pays = await payments(env)
    items = []
    for p in pays:
        if p.status_id in ACCEPTED:
            items.append({"date": p.date or today, "kind": "accepted", "title": p.contragent, "amount": p.amount,
                          "sub": f"банк принял платёж № {p.number}, спишет при исполнении", "doc_id": p.doc_id})
        elif p.status_id in UNSIGNED:
            items.append({"date": p.date or today, "kind": "unsigned", "title": p.contragent, "amount": p.amount,
                          "sub": f"черновик № {p.number} без подписи — не уйдёт, пока вы его не подпишете",
                          "doc_id": p.doc_id})
    items += ip_calendar.recurring(pays, today)
    taxes = ip_calendar.deadlines(today)
    since, n = ip_calendar.history_span(pays)
    return {"today": today, "items": sorted(items, key=lambda x: x["date"]), "taxes": taxes, "since": since, "n": n}


def agenda_json(u: dict) -> dict:
    """То же для главной: даты строками, налоги — первые три срока."""
    conv = lambda x: {**x, "date": x["date"].isoformat(), "in": _in(x["date"], u["today"])}  # noqa: E731
    return {"today": u["today"].isoformat(), "items": [conv(x) for x in u["items"]],
            "taxes": [conv(x) for x in u["taxes"][:3]],
            "since": u["since"].isoformat() if u["since"] else None, "history": u["n"]}


async def answer_upcoming(env: Env, ctx: dict) -> StepOut:
    u = await upcoming_items(env)
    today, items, taxes = u["today"], u["items"], u["taxes"]
    src = _src(ctx, DOCS_PATH)
    acc = [x for x in items if x["kind"] == "accepted"]
    uns = [x for x in items if x["kind"] == "unsigned"]
    est = [x for x in items if x["kind"] == "estimate"]
    fact(ctx, f"В банке принято к исполнению: {len(acc)}, черновиков без подписи: {len(uns)}", src)
    lines = []
    if acc:
        x = acc[0]
        lines.append(f"Ближайшее списание — **{F(x['amount'])}** получателю {x['title']}: {x['sub']}.")
        if len(acc) > 1:
            lines[-1] += f" Всего принято к исполнению {len(acc)} на {F(sum(a['amount'] for a in acc))}."
    if uns:
        names = ", ".join(f"{x['title']} — {F(x['amount'])}" for x in uns[:3])
        if len(uns) == 1:
            lines.append(f"Без вашей подписи лежит черновик: {names}. Он не спишется, пока вы его не подпишете; "
                         "если платёж не нужен, ничего делать не надо.")
        else:
            lines.append(f"Без вашей подписи лежат {money.plural(len(uns), 'черновик', 'черновика', 'черновиков')}: {names}. "
                         "Они не спишутся, пока вы их не подпишете; если не нужны, ничего делать не надо.")
    if est:
        x = est[0]
        assume(ctx, f"Следующий платёж {x['title']} около {x['date']:%d.%m} — {x['sub']}",
               "это ритм прошлых платежей, а не поручение: банк не хранит график")
        lines.append(f"По истории похоже, что следующий платёж {x['title']} будет около {ip_calendar.day_month(x['date'])} "
                     f"на {F(x['amount'])} — это оценка по прошлым платежам, а не поручение.")
    done = sorted((p for p in await payments(env) if p.status_id == 17041 and p.date), key=lambda p: (p.date, p.doc_id))
    last = done[-1] if done else None
    if not acc and not uns and not est:
        since = f" с {u['since']:%d.%m.%Y}" if u["since"] else ""
        gap(ctx, "В данных банка нет графика будущих платежей", "следующий платёж можно предсказать только по истории")
        lines.append(f"Запланированных платежей в банке нет: ни принятых к исполнению, ни черновиков без подписи. "
                     f"Регулярности в истории не видно — в ней {money.plural(u['n'], 'платёж', 'платежа', 'платежей')}{since}, "
                     f"для графика этого мало.")
        if last:
            fact(ctx, f"Последний исполненный платёж: {last.date:%d.%m.%Y}, {last.contragent}, {F(last.amount)}", src)
            lines[-1] += (f" Последний раз вы платили {ip_calendar.day_month(last.date)}: {last.contragent}, "
                          f"{F(last.amount)}.")
    if taxes:
        t0 = taxes[0]
        gap(ctx, "Налоговый режим в данных банка не указан", "сроки подоходного налога верны для ИП на общей системе")
        fact(ctx, "Сроки: декларация до 20-го, уплата до 22-го числа месяца после квартала; ФСЗН — до 31 марта",
             "справочник Давера, проверено 02.12.2026")
        low = lambda t: t[:1].lower() + t[1:]  # noqa: E731 — «ФСЗН» остаётся заглавными
        nxt = "; ".join(f"{ip_calendar.day_month(x['date'])} — {low(x['title'])}" for x in taxes[1:3])
        lines.append(f"Ближайший обязательный срок — **{ip_calendar.day_month(t0['date'])}** ({_in(t0['date'], today)}): "
                     f"{low(t0['title'])} {t0['sub']}." + (f" Дальше: {nxt}." if nxt else ""))
    rows = [{"date": x["date"].isoformat(), "kind": x["kind"], "title": x["title"], "sub": x["sub"],
             "amount": x.get("amount"), "in": _in(x["date"], today)} for x in (items + taxes[:3])[:6]]
    actions = [{"label": "Хватит ли денег до конца месяца?", "send": "Хватит ли мне денег до конца месяца?"}]
    if uns:
        actions.insert(0, {"label": "Открыть черновики", "go": "docs", "filter": "draft"})
    elif last and not acc:
        short = re.sub(r"^(ООО|ОАО|ЗАО|ЧУП|УП)\s+", "", last.contragent)
        actions.insert(0, {"label": f"Повторить платёж {short}", "send": f"Повтори последний платёж {short}"})
    return StepOut(f"Платежей впереди: {len(items)}, налоговых сроков: {len(taxes)}", {},
                   events=[answer_event(ctx, "\n\n".join(lines), blocks=[{"kind": "agenda", "rows": rows}],
                                        actions=actions)])


async def help_(env: Env, ctx: dict) -> StepOut:
    text = ("Я ищу платежи, готовлю повторные и новые платёжки и считаю, хватит ли денег до конца месяца. "
            "Отправляю платёж только после вашего «да» и кода из SMS. После любого ответа можно спросить, почему я так решил.")
    return StepOut("Подсказка", {}, events=[answer_event(ctx, text, actions=[
        {"label": "Найди последний платёж поставщику", "send": "Найди мой последний платёж поставщику"},
        {"label": "Повтори последний платёж Альфе", "send": "Повтори последний платёж Альфе"},
        {"label": "Хватит ли денег до конца месяца?", "send": "Хватит ли мне денег до конца месяца?"},
        {"label": "Переведи денег", "send": "Переведи денег"},
        {"label": "Заполнить платёж в форме", "go": "pay"}])])


TOOLS = {
    "load_client": load_client, "resolve_counterparty": resolve_counterparty, "search": search,
    "find_last_payment": find_last_payment, "check_requisites": check_requisites,
    "check_payment_params": check_payment_params, "choose_debit_account": choose_debit_account,
    "create_draft": create_draft, "request_confirmation": request_confirmation, "sign_and_send": sign_and_send,
    "load_balances": load_balances, "answer_balance": answer_balance, "forecast": forecast,
    "list_counterparties": list_counterparties, "help": help_, "answer_upcoming": answer_upcoming,
    "form_check": form_check, "form_debit": form_debit,
}

PLANS = {
    "search": [("resolve_counterparty", "Определяю контрагента по справочнику и истории"),
               ("search", "Ищу операции в документах банка")],
    "repeat": [("load_client", "Получаю данные клиента и счета"),
               ("resolve_counterparty", "Определяю контрагента по справочнику и истории"),
               ("find_last_payment", "Нахожу последний платёж этому контрагенту"),
               ("check_requisites", "Сверяю реквизиты со справочником банка"),
               ("check_payment_params", "Проверяю сумму и назначение"),
               ("choose_debit_account", "Проверяю остаток на счёте списания"),
               ("create_draft", "Создаю черновик платёжного поручения"),
               ("request_confirmation", "Показываю реквизиты и жду вашего «да»"),
               ("sign_and_send", "Подписываю кодом из SMS и отправляю в банк")],
    "pay": [("load_client", "Получаю данные клиента и счета"),
            ("resolve_counterparty", "Определяю получателя по справочнику и истории"),
            ("check_payment_params", "Проверяю сумму и назначение"),
            ("check_requisites", "Беру реквизиты получателя из справочника банка"),
            ("choose_debit_account", "Проверяю остаток на счёте списания"),
            ("create_draft", "Создаю черновик платёжного поручения"),
            ("request_confirmation", "Показываю реквизиты и жду вашего «да»"),
            ("sign_and_send", "Подписываю кодом из SMS и отправляю в банк")],
    "forecast": [("load_client", "Получаю данные клиента и счета"),
                 ("load_balances", "Запрашиваю остатки по каждому счёту"),
                 ("forecast", "Считаю, хватит ли до конца месяца")],
    "balance": [("load_client", "Получаю данные клиента и счета"),
                ("load_balances", "Запрашиваю остатки по каждому счёту"),
                ("answer_balance", "Складываю остатки")],
    "counterparties": [("list_counterparties", "Сверяю справочник с историей платежей")],
    "form": [("form_check", "Проверяю реквизиты из формы"),
             ("form_debit", "Проверяю остаток на выбранном счёте"),
             ("create_draft", "Создаю черновик платёжного поручения"),
             ("request_confirmation", "Показываю реквизиты и жду вашего «Подтвердить»"),
             ("sign_and_send", "Подписываю кодом из SMS и отправляю в банк")],
    "upcoming": [("answer_upcoming", "Смотрю платежи в банке, их ритм и налоговые сроки")],
    "help": [("help", "Подбираю примеры")],
    "ask": [("answer_general", "Ищу ответ в справочнике и спрашиваю локальную модель")],
}


def plan_for(name: str) -> list[dict]:
    return [{"tool": t, "title": title} for t, title in PLANS.get(name, PLANS["help"])]


# ---------- общие вопросы: справочник + локальная модель ----------

from core import knowledge, llm  # noqa: E402

KB_SRC = "справочник Давера"


_META = re.compile(r"опечат|ошибк\w* в (вопрос|запрос|слов)|исправл\w* (вопрос|запрос)|имели в виду|"
                   r"относится к другой стране|вопрос (содержит|написан)", re.I)


def _sources_text(entries) -> str:
    return "\n\n".join(f"[{i + 1}] {e.title} (проверено {e.checked})\n{e.text}\nИсточник: {e.source}"
                       for i, e in enumerate(entries))


def _recent_general(client_id: int, run_id: str, n: int = 2) -> list[dict]:
    """Пара прошлых общих вопросов — чтобы модель поняла «а для пенсионеров?». Банковских данных тут нет."""
    with store.tx() as conn:
        rows = conn.execute("SELECT user_text, trace FROM runs WHERE client_id=? AND intent LIKE '%\"ask\"%' AND id<>? "
                            "ORDER BY created_at DESC LIMIT ?", (client_id, run_id, n)).fetchall()
    out = []
    for r in reversed(rows):
        res = (store.loads(r["trace"]) or {}).get("result") if r["trace"] else None
        if res:
            out += [{"role": "user", "content": r["user_text"]}, {"role": "assistant", "content": res}]
    return out


async def answer_general(env: Env, ctx: dict):
    q = ctx["user_text"]
    found = knowledge.search(q)
    for e in found:
        fact(ctx, f"{e.title}: {e.text}", f"{KB_SRC}, проверено {e.checked}. {e.source}")
    model = await llm.probe() if config.DAVER_NLU != "rules" else None
    use_model = bool(model) and config.llm_enabled()
    actions = [{"label": "Что ещё ты умеешь?", "send": "Что ты умеешь?"}]

    if not use_model:
        # без модели отвечаю цитатами из справочника — коротко и только тем, что там есть
        if found:
            gap(ctx, "Локальная модель не подключена", "отвечаю записями справочника как есть, без пересказа")
            text = "Вот что есть в справочнике:\n\n" + "\n\n".join(f"**{e.title}.** {e.text}" for e in found[:2])
            text += "\n\nСуммы и сроки меняются — перед платежом сверьтесь с nalog.gov.by или инспекцией МНС."
            yield StepOut(f"Нашёл в справочнике: {len(found)}", {"справочник": len(found)}, events=[
                answer_event(ctx, text, actions=actions, kind="general", sources=[e.as_dict() for e in found])])
        else:
            gap(ctx, "Локальная модель не подключена, в справочнике ответа нет", "ответить на общий вопрос не могу")
            yield StepOut("Ответа в справочнике нет", {}, events=[answer_event(
                ctx, "На общие вопросы я отвечаю с помощью локальной модели, а она сейчас не подключена. В моём "
                     "справочнике ответа на этот вопрос нет. Со счётом могу помочь: найти платёж, подготовить "
                     "платёжку, посчитать, хватит ли денег до конца месяца.", kind="general", sources=[], actions=[
                    {"label": "Найди мой последний платёж поставщику", "send": "Найди мой последний платёж поставщику"},
                    {"label": "Хватит ли денег до конца месяца?", "send": "Хватит ли мне денег до конца месяца?"}])])
        return

    if found:
        assume(ctx, f"Ответ сформулировала локальная модель {model} по записям справочника",
               "модель могла пересказать неточно — цифры сверяйте с записями ниже")
    else:
        gap(ctx, "В справочнике Давера нет записи по этому вопросу",
            "модель отвечает из своих знаний — суммы и сроки нужно сверить с nalog.gov.by")
        assume(ctx, f"Ответ из знаний локальной модели {model}", "модель училась на данных прошлых лет: "
               "правила могли измениться")
    system = llm.ANSWER_PROMPT.format(today=clock.now().strftime("%d.%m.%Y"))
    ref = _sources_text(found) if found else "(подходящих записей нет — отвечай из своих знаний законодательства Беларуси)"
    meant = knowledge.normalize(q)
    asked = f"ВОПРОС КЛИЕНТА: {q}" + (f"\n(Вероятно, имелось в виду: «{meant}». Отвечай на этот смысл.)" if meant else "")
    messages = [{"role": "system", "content": system}, *_recent_general(ctx["client_id"], ctx["run_id"]),
                {"role": "user", "content": f"СПРАВОЧНИК:\n{ref}\n\n{asked}"}]
    t0 = time.perf_counter()
    parts = []
    head, head_done = "", False
    try:
        async for piece in llm.stream(messages):
            if not piece:
                continue
            if not head_done:
                # первое предложение придерживаю: маленькие модели любят начинать с «В вопросе опечатка…»
                head += piece
                m = re.search(r"[.!?…](\s|$)", head)
                if not m and len(head) < 240:
                    continue
                cut = m.end() if m else len(head)
                first, rest = head[:cut], head[cut:]
                if _META.search(first):
                    first = ""
                head_done, piece = True, (first + rest).lstrip()
                if not piece:
                    continue
            parts.append(piece)
            yield {"type": "delta", "text": piece}
        if not head_done and head:
            piece = "" if _META.search(head) else head
            if piece:
                parts.append(piece)
                yield {"type": "delta", "text": piece}
    except Exception as e:  # noqa: BLE001 — модель упала посреди ответа
        audit.log("error", client_id=ctx["client_id"], run_id=ctx["run_id"],
                  data={"step": "Ответ модели", "message": f"{type(e).__name__}: {str(e)[:200]}"})
        ctx["trace"]["error"] = {"step": "Отвечаю на вопрос", "what": "получить ответ локальной модели",
                                 "detail": type(e).__name__}
        text = "".join(parts).strip()
        text = (text + "\n\n" if text else "") + ("Локальная модель перестала отвечать, ответ может быть неполным. "
                                                   "Повторите вопрос через минуту.")
        yield StepOut("Модель не ответила", {}, status="error", halt=True, events=[answer_event(
            ctx, text, kind="general", error=True, actions=[{"label": "Повторить вопрос", "send": q}])])
        return
    ms = int((time.perf_counter() - t0) * 1000)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", "".join(parts)).strip() or "Модель вернула пустой ответ. Повторите вопрос."
    audit.log("general_answer", client_id=ctx["client_id"], run_id=ctx["run_id"], duration_ms=ms,
              data={"model": model, "local": config.llm_is_local(), "kb": [e.title for e in found],
                    "chars": len(text), "bank_data_sent": False})
    yield StepOut(f"Ответила модель {model} за {ms / 1000:.1f} с", {"модель": model, "записей справочника": len(found)},
                  events=[answer_event(ctx, text, kind="general", streamed=True, model=model,
                                       sources=[e.as_dict() for e in found], actions=actions)])

TOOLS["answer_general"] = answer_general
