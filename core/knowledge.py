"""Справочник для общих вопросов (налоги, взносы, регистрация и работа ИП) и поиск по нему.

Найденные записи идут в модель вместе с вопросом: цифры, ставки и сроки она берёт отсюда, у каждой записи
есть источник и дата проверки. Поиск терпит опечатки и ошибки распознавания речи.
"""
from __future__ import annotations

import math
import re
from difflib import get_close_matches
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DIR = Path(__file__).resolve().parent / "knowledge"


@dataclass
class Entry:
    title: str
    words: str
    text: str
    source: str
    checked: str
    file: str

    def as_dict(self) -> dict:
        return {"title": self.title, "text": self.text, "source": self.source, "checked": self.checked}


def _stems(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[а-яёa-z0-9%]+", text.lower().replace("ё", "е")):
        if len(w) <= 3:
            if w.isdigit() or "%" in w or w in ("усн", "нпд", "ндс", "мзп", "мнс", "бв", "ип", "осн", "эцп", "бпм", "окэд"):
                out.add(w)
            continue
        out.add(w[:max(4, len(w) - 2)])
    return out - _STOP


_STOP = {"како", "каки", "скол", "где", "нуж", "надо", "мож", "може", "есть", "этом", "это", "для", "что",
         "чтоб", "ли", "мне", "меня", "моег", "мой", "мои", "свой", "очен", "пожа", "подс", "расс", "объя", "проще"}


@lru_cache(maxsize=1)
def entries() -> tuple[Entry, ...]:
    out = []
    for path in sorted(DIR.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        checked = (re.search(r"Проверено:\s*(\d{2}\.\d{2}\.\d{4})", raw) or [None, ""])[1]
        for block in re.split(r"^## ", raw, flags=re.M)[1:]:
            lines = [x.strip() for x in block.strip().splitlines() if x.strip()]
            title = lines[0]
            words = next((x[6:].strip() for x in lines if x.startswith("Слова:")), "")
            source = next((x[9:].strip() for x in lines if x.startswith("Источник:")), "")
            body = " ".join(x for x in lines[1:] if not x.startswith(("Слова:", "Источник:")))
            out.append(Entry(title, words, body, source, checked, path.name))
    return tuple(out)


@lru_cache(maxsize=1)
def _vocab() -> tuple[str, ...]:
    words = set()
    for e in entries():
        words |= _stems(f"{e.title} {e.words} {e.text}")
    return tuple(sorted(words))


def _fix(stems: set[str]) -> set[str]:
    """Опечатки и ошибки распознавания: незнакомое слово заменяю на близкое из справочника
    («зарегестрировать» → «зарегистрир…», «доларуси» → «беларус…»)."""
    vocab = _vocab()
    known = set(vocab)
    out = set()
    for s in stems:
        if s in known or len(s) < 5 or s.isdigit():
            out.add(s)
            continue
        out.update(get_close_matches(s, vocab, n=1, cutoff=0.84) or [s])
    return out


_ABBR = ("ип", "усн", "нпд", "ндс", "мзп", "фсзн", "эцп", "мнс", "окэд", "ерип", "ооо", "чуп")
_COMMON = set("""как какой какая какие такое такой также меня мне мой моя мои если есть где когда почему зачем
нужно нужна нужен можно нельзя сколько сейчас только тоже ещё еще очень надо хочу могу будет было были этот эта
это эти тот вот там тут здесь привет спасибо пожалуйста погода сегодня завтра вчера деньги денег""".split())


@lru_cache(maxsize=1)
def _words() -> tuple[str, ...]:
    out = set()
    for e in entries():
        text = f"{e.title} {e.words} {e.text}".lower().replace("ё", "е")
        out.update(w for w in re.findall(r"[а-яa-z]+", text) if len(w) >= 2)
    return tuple(sorted(out))


def normalize(question: str) -> str | None:
    """Вероятный смысл вопроса с опечатками или ошибками распознавания: «ИПФ в Доларуси» → «ИП в Беларуси».
    Незнакомое слово меняю на близкое из словаря справочника. None — если менять нечего."""
    words = _words()
    known = set(words)
    changed = False

    def fix(m: re.Match) -> str:
        nonlocal changed
        w = m.group(0)
        low = w.lower().replace("ё", "е")
        if len(low) < 3 or low in known or low in _COMMON:
            return w
        if len(low) <= 5:  # аббревиатуры: «ИПФ» → «ИП», «фзсн» → «ФСЗН»
            best = [a for a in _ABBR if low.startswith(a) and len(low) - len(a) == 1] or \
                get_close_matches(low, _ABBR, n=1, cutoff=0.74)
        elif len(low) <= 6:  # короткие слова: только близкие и с той же буквы, иначе «меня» станет «пеня»
            best = [c for c in get_close_matches(low, words, n=1, cutoff=0.85) if c[0] == low[0]]
        else:
            best = get_close_matches(low, words, n=1, cutoff=0.75)
        if not best or best[0] == low:
            return w
        if best[0] in _ABBR:
            changed = True
            return best[0].upper()
        changed = True
        new = best[0]
        return new.upper() if w.isupper() else new.capitalize() if w[0].isupper() else new

    out = re.sub(r"[А-Яа-яЁё]+", fix, question)
    return out if changed else None


def search(question: str, k: int = 4) -> list[Entry]:
    """Записи, которые подходят к вопросу. Заголовок и ключевые слова весят больше текста."""
    q = _fix(_stems(question)) - {"ип"}  # «ИП» есть почти в каждой записи и ничего не различает
    if not q:
        return []
    df = _df()
    n = len(entries())
    scored = []
    for e in entries():
        head = _stems(e.title + " " + e.words)
        body = _stems(e.text)
        # редкое слово весит больше: «эцп» или «больничн» решают, «плат» и «налог» — почти нет
        score = sum((3 if t in head else 1) * math.log(n / df[t]) / math.log(n)
                    for t in q if t in head or t in body)
        if score >= 1.6:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return []
    best = scored[0][0]
    return [e for s, e in scored[:k] if s >= best * 0.55]


@lru_cache(maxsize=1)
def _df() -> dict[str, int]:
    df: dict[str, int] = {}
    for e in entries():
        for t in _stems(f"{e.title} {e.words} {e.text}"):
            df[t] = df.get(t, 0) + 1
    return df


def is_topic(question: str) -> bool:
    """Похоже ли на вопрос из справочника (налоги, взносы, отчётность)."""
    return bool(search(question, 1))
