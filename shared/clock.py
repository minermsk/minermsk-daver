"""Демо-часы: дата фиксирована (по умолчанию 24 ноября 2026 — день последних платежей в данных организаторов).

Если задан DEMO_TIME, часы стартуют с этого времени при запуске (и при сбросе
демо) и дальше идут в реальном темпе: отложенный платёж через 2 часа правда
спишется через 2 часа. DAVER_CLOCK=frozen останавливает часы (для тестов).
Без DEMO_TIME берётся настоящее время суток.
"""
from __future__ import annotations

import os
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.getenv("DAVER_TZ", "Europe/Minsk"))


def demo_date() -> date:
    return date.fromisoformat(os.getenv("DEMO_DATE", "2026-11-24"))


# Отсчёт хода демо-часов хранится в файле, общем для банка и агента: так их часы
# совпадают, а перезапуск одного сервиса не сдвигает время. Файл пишется при засеве и сбросе.
EPOCH_FILE = Path(os.getenv("DAVER_CLOCK_FILE", Path(__file__).resolve().parent.parent / "data" / "clock_epoch"))
_cache: tuple[float, float] | None = None       # (mtime файла, эпоха)


def reset_base() -> None:
    """Сброс демо возвращает часы к DEMO_TIME — для обоих сервисов сразу."""
    global _cache
    EPOCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    EPOCH_FILE.write_text(str(_time.time()))
    _cache = None


def _epoch() -> float:
    global _cache
    try:
        mtime = EPOCH_FILE.stat().st_mtime
    except FileNotFoundError:
        reset_base()
        mtime = EPOCH_FILE.stat().st_mtime
    if _cache is None or _cache[0] != mtime:
        try:
            _cache = (mtime, float(EPOCH_FILE.read_text().strip()))
        except ValueError:
            reset_base()
            return _epoch()
    return _cache[1]


def now() -> datetime:
    fixed = os.getenv("DEMO_TIME")
    if fixed:
        start = datetime.combine(demo_date(), time.fromisoformat(fixed))
        if os.getenv("DAVER_CLOCK") == "frozen":
            return start
        moved = start + timedelta(seconds=int(max(0.0, _time.time() - _epoch())))
        # Демо-день не кончается: в 23:59:59 часы останавливаются до следующего сброса.
        return min(moved, end_of_day(demo_date()))
    return datetime.combine(demo_date(), datetime.now(TZ).time().replace(microsecond=0))


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def parse(s: str) -> datetime:
    return datetime.fromisoformat(s)


def end_of_day(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59))


def as_of_bound(as_of: str | None) -> datetime:
    """Граница выборки «состояние на дату». Сегодня — текущий момент, прошлое — конец дня."""
    if not as_of:
        return now()
    d = date.fromisoformat(as_of[:10])
    if d >= demo_date():
        return now()
    return end_of_day(d)


def days(n: int) -> timedelta:
    return timedelta(days=n)
