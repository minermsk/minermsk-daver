"""Налоговый календарь ИП и поиск регулярных платежей — для вопроса «когда следующий платёж?».

Сроки взяты из справочника Давера (core/knowledge): декларация по подоходному налогу — до 20-го числа месяца
после квартала, уплата — до 22-го; взносы в ФСЗН за год — до 31 марта следующего года. Налоговый режим клиента
в данных банка не указан, поэтому сроки подоходного даются с оговоркой «если вы на общей системе».
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from statistics import median

from core import domain

QUARTER = {1: "I", 4: "II", 7: "III", 10: "IV"}
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]


def day_month(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}"


def deadlines(today: date, horizon_days: int = 150) -> list[dict]:
    """Ближайшие налоговые сроки ИП от сегодняшней даты, по возрастанию."""
    out = []
    for year in (today.year, today.year + 1):
        for m in (1, 4, 7, 10):
            q_month = m - 3 if m > 1 else 10           # первый месяц квартала, за который отчитываемся
            q_year = year if m > 1 else year - 1
            q = QUARTER[q_month]
            out.append({"date": date(year, m, 20), "kind": "tax", "title": "Декларация по подоходному налогу",
                        "sub": f"за {q} квартал {q_year} года, если вы на общей системе", "source": "справочник Давера"})
            out.append({"date": date(year, m, 22), "kind": "tax", "title": "Уплата подоходного налога",
                        "sub": f"за {q} квартал {q_year} года, если вы на общей системе", "source": "справочник Давера"})
        out.append({"date": date(year, 3, 31), "kind": "tax", "title": "Взносы в ФСЗН за себя",
                    "sub": f"за {year - 1} год: 35% от дохода, но не больше чем от 12 МЗП", "source": "справочник Давера"})
    return sorted([x for x in out if today <= x["date"] <= today + timedelta(days=horizon_days)], key=lambda x: x["date"])


def recurring(payments: list[domain.Payment], today: date) -> list[dict]:
    """Регулярные платежи: не меньше трёх исполненных платежей одному контрагенту с ровным интервалом.
    Это оценка, а не план: банк не хранит график будущих платежей."""
    by: dict[str, list[domain.Payment]] = {}
    for p in payments:
        if p.status_id == 17041 and p.date:
            by.setdefault(p.unp or p.contragent, []).append(p)
    out = []
    for ps in by.values():
        days = sorted({p.date for p in ps})
        if len(days) < 3:
            continue
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        step = median(gaps)
        if step < 7 or max(gaps) > step * 1.5 or min(gaps) < step * 0.6:
            continue
        if 26 <= step <= 34:   # раз в месяц — то же число следующего месяца (31-е → последний день)
            y, m = (days[-1].year + days[-1].month // 12, days[-1].month % 12 + 1)
            nxt = date(y, m, min(days[-1].day, monthrange(y, m)[1]))
        else:
            nxt = days[-1] + timedelta(days=round(step))
        if nxt < today:
            continue
        last = max(ps, key=lambda p: (p.date, p.doc_id))
        out.append({"date": nxt, "kind": "estimate", "title": last.contragent, "amount": last.amount,
                    "sub": ("обычно раз в месяц" if 26 <= step <= 34 else f"обычно раз в {round(step)} дн.") +
                           f", последний — {day_month(last.date)}"})
    return out


def history_span(payments: list[domain.Payment]) -> tuple[date | None, int]:
    """С какой даты есть история и сколько в ней исполненных платежей — чтобы честно сказать, на чём вывод."""
    ds = [p.date for p in payments if p.status_id == 17041 and p.date]
    return (min(ds) if ds else None), len(ds)
