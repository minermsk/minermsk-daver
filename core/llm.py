"""Локальная модель: понимание запроса и ответы на общие вопросы.

Ограничение 5.1 задания: данные банка нельзя отправлять в публичные LLM без явного разрешения. Поэтому:
- модель вызывается только по локальному адресу (Ollama на этой машине); внешний адрес код не пропустит
  без DAVER_ALLOW_EXTERNAL_LLM=1;
- в модель уходит только текст вопроса клиента и записи справочника — без реквизитов, остатков и истории;
- деньги модель не двигает: банковские действия выполняет код, «да», «нет» и код из SMS модель не видит.
"""
from __future__ import annotations

import json
import re
import time
from typing import AsyncIterator

import httpx

from core import config, nlu

INTENT_PROMPT = (
    "Ты классификатор сообщений владельца ИП в чате бизнес-банка. Верни один JSON {\"name\": ...}. "
    "Варианты: search — найти платёж или посчитать, сколько заплатили; repeat — повторить прошлый платёж; "
    "pay — перевести деньги, оплатить; forecast — хватит ли денег, прогноз остатка; balance — остаток на счёте; "
    "counterparties — список контрагентов; upcoming — когда следующий платёж, что впереди, ближайшие сроки, "
    "черновики без подписи; ask — общий вопрос не про операции по счёту (налоги, отчётность, "
    "бизнес, как что устроено); help — приветствие или вопрос «что ты умеешь». Если сообщение — только название "
    "компании или контрагента («ООО Альфа», «Гамме»), это search. Без пояснений.")

ANSWER_PROMPT = """Ты — Давер, помощник владельца ИП в приложении бизнес-банка в Беларуси. Ты отвечаешь как опытный \
консультант по налогам, бухгалтерии и праву для малого бизнеса Республики Беларусь. Сегодня {today}.

Как отвечать:
1. Отвечай по существу и полностью: что делать, сколько, когда, куда идти. Если вопрос про порядок действий, \
дай короткий нумерованный список шагов (каждый шаг с новой строки, «1. …»). Иначе 3–7 предложений обычным текстом. \
Без заголовков, таблиц, жирного шрифта и вступлений вроде «Отличный вопрос».
2. Блок СПРАВОЧНИК — проверенные записи на сегодня. Если там есть ответ, опирайся на него: цифры, ставки, суммы \
и сроки бери оттуда. Каждая цифра относится только к тому, к чему она отнесена в записи; не соединяй условия из \
разных фраз. Сначала основное правило, потом исключения.
3. Если в справочнике нет нужного или его не хватает, отвечай из своих знаний законодательства Беларуси. Не пиши \
«в справочнике нет» и не отказывайся отвечать. Точную сумму, ставку или срок называй, только если уверен, что \
она действует в Беларуси сейчас; иначе объясни правило без цифры и скажи, где её проверить: nalog.gov.by, \
ssf.gov.by, pravo.by, egr.gov.by или инспекция МНС.
4. Вопрос мог прийти голосом или с опечатками. Молча пойми, что имелось в виду («ИПФ в Доларуси» — это «ИП \
в Беларуси», «фзсн» — ФСЗН), и отвечай на этот смысл. Никогда не пиши про опечатки, ошибки или исправление \
вопроса — начинай сразу с ответа. Если смысл непонятен совсем, задай один короткий уточняющий вопрос.
5. Только законодательство Беларуси. Правила России и других стран не используй и не смешивай.
6. Если запись помечена как неофициальный источник, скажи, что это стоит уточнить.
7. Счета и платежи клиента ты не видишь. Только если человек сам просит действие со счётом, подскажи одну из фраз: \
«Найди мой последний платёж …», «Повтори последний платёж …», «Хватит ли мне денег до конца месяца?», \
«Какой у меня остаток?». Других команд не придумывай. Не обещай, что что-то сделал.
8. Если вопрос не про бизнес, деньги, налоги или право, ответь коротко и вежливо верни разговор к делу."""

_THINK = re.compile(r"<think>.*?</think>\s*", re.S)


def _native_base() -> str:
    base = config.LLM_BASE_URL.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _headers() -> dict:
    return {"Authorization": f"Bearer {config.LLM_API_KEY}"}


async def probe(force: bool = False) -> str | None:
    """Режим auto: есть ли на этой машине Ollama и какая модель из подходящих уже скачана."""
    if config.DAVER_NLU == "rules" or (not config.llm_is_local() and not config.ALLOW_EXTERNAL_LLM):
        return None
    if config.DETECTED_MODEL and not force:
        return config.DETECTED_MODEL
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            r = await c.get(f"{_native_base()}/api/tags")
        names = [m["name"] for m in r.json().get("models", [])]
    except Exception:  # noqa: BLE001 — Ollama не запущена (или это не Ollama): работаем на правилах
        config.DETECTED_MODEL = None
        return config.LLM_MODEL or None
    if config.LLM_MODEL and (config.LLM_MODEL in names or f"{config.LLM_MODEL}:latest" in names):
        config.DETECTED_MODEL = config.LLM_MODEL
        return config.LLM_MODEL
    # модели из LLM_MODEL нет среди скачанных — беру лучшую из тех, что есть
    pick = next((m for m in config.LLM_PREFERRED if m in names), None)
    if not pick:
        pick = next((m for m in names if not any(x in m for x in ("embed", "whisper", "vl"))), None)
    config.DETECTED_MODEL = pick
    return pick


async def stream(messages: list[dict], max_tokens: int = 900) -> AsyncIterator[str]:
    """Потоковый ответ модели по кусочкам текста. Сначала родной API Ollama (там можно выключить
    «размышления» у моделей Qwen 3 / Gemma 4), если его нет — OpenAI-совместимый."""
    model = config.llm_model()
    payload = {"model": model, "messages": messages, "stream": True, "think": False,
               "keep_alive": "30m", "options": {"temperature": 0.2, "num_predict": max_tokens, "num_ctx": 6144}}
    async with httpx.AsyncClient(timeout=httpx.Timeout(config.LLM_TIMEOUT, connect=5)) as c:
        async with c.stream("POST", f"{_native_base()}/api/chat", json=payload, headers=_headers()) as r:
            if r.status_code == 200:
                async for piece in _strip_think(_ndjson(r)):
                    yield piece
                return
            if r.status_code != 404:
                body = (await r.aread()).decode(errors="ignore")[:200]
                raise RuntimeError(f"модель ответила {r.status_code}: {body}")
        oa = {"model": model, "messages": messages, "stream": True, "temperature": 0.2, "max_tokens": max_tokens}
        async with c.stream("POST", f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions", json=oa,
                            headers=_headers()) as r:
            if r.status_code != 200:
                raise RuntimeError(f"модель ответила {r.status_code}")
            async for piece in _strip_think(_sse(r)):
                yield piece


async def _ndjson(r) -> AsyncIterator[str]:
    async for line in r.aiter_lines():
        if line.strip():
            d = json.loads(line)
            if d.get("error"):
                raise RuntimeError(d["error"])
            yield d.get("message", {}).get("content", "")


async def _sse(r) -> AsyncIterator[str]:
    async for line in r.aiter_lines():
        if line.startswith("data: ") and line[6:].strip() != "[DONE]":
            d = json.loads(line[6:])
            yield (d.get("choices") or [{}])[0].get("delta", {}).get("content") or ""


async def _strip_think(src: AsyncIterator[str]) -> AsyncIterator[str]:
    """Некоторые модели присылают рассуждения в <think>…</think> — клиенту они не нужны."""
    buf, inside = "", False
    async for piece in src:
        buf += piece
        while True:
            if inside:
                end = buf.find("</think>")
                if end < 0:
                    buf = buf[-10:]
                    break
                buf, inside = buf[end + 8:].lstrip(), False
            else:
                start = buf.find("<think>")
                if start < 0:
                    keep = len(buf) - 7 if len(buf) > 7 else 0
                    if keep:
                        yield buf[:keep]
                        buf = buf[keep:]
                    break
                if start:
                    yield buf[:start]
                buf, inside = buf[start + 7:], True
    if buf and not inside:
        yield buf


async def complete(messages: list[dict], max_tokens: int = 60) -> str:
    out = []
    async for piece in stream(messages, max_tokens):
        out.append(piece)
    return _THINK.sub("", "".join(out)).strip()


async def understand(text: str) -> tuple[dict, dict]:
    """Банковские намерения и параметры — правила. Модель спрашиваю, только если правила не узнали запрос:
    тогда она решает, это общий вопрос или действие со счётом, сформулированное непривычно."""
    rules = nlu.parse(text)
    meta = {"source": "rules", "model": None, "ms": 0, "notes": []}
    if rules["name"] != "help" or not await _ready():
        return rules, meta
    t0 = time.perf_counter()
    try:
        raw = await complete([{"role": "system", "content": INTENT_PROMPT}, {"role": "user", "content": text}])
        name = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])["name"]
        if name not in nlu.INTENTS or name in ("confirm", "reject", "explain"):
            raise ValueError(name)
    except Exception as e:  # noqa: BLE001 — любой сбой модели: остаёмся на правилах
        meta["notes"].append(f"локальная модель не ответила ({type(e).__name__}) — разбор по правилам")
        return rules, meta
    meta.update(source="local", model=config.llm_model(), ms=int((time.perf_counter() - t0) * 1000))
    if name != rules["name"]:
        meta["notes"].append(f"модель отнесла запрос к «{nlu.INTENTS[name]}»")
    return {**rules, "name": name}, meta


async def warm_up() -> None:
    """Загрузить модель в память при старте: первый ответ клиенту не ждёт, пока Ollama читает гигабайты с диска."""
    if not await _ready():
        return
    try:
        async for _ in stream([{"role": "user", "content": "Привет"}], max_tokens=1):
            pass
    except Exception:  # noqa: BLE001 — не загрузилась сейчас, загрузится при первом вопросе
        pass


async def _ready() -> bool:
    await probe()
    return config.llm_enabled()
