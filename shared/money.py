"""Деньги храним в копейках (int). Никаких float в расчётах."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

NBSP = " "  # узкий неразрывный пробел для разрядов


def to_minor(value) -> int:
    if isinstance(value, int):
        return value * 100
    d = Decimal(str(value).replace(" ", "").replace(NBSP, "").replace(",", "."))
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_str(minor: int) -> str:
    """Для API: '1450.00'."""
    sign = "-" if minor < 0 else ""
    m = abs(minor)
    return f"{sign}{m // 100}.{m % 100:02d}"


def fmt(minor: int, currency: str = "BYN", sign: bool = False) -> str:
    """Для людей: '1 450,00 BYN'."""
    neg = minor < 0
    m = abs(minor)
    rub = f"{m // 100:,}".replace(",", NBSP)
    s = f"{rub},{m % 100:02d}"
    if currency:
        s += f"{NBSP}{currency}"
    if neg:
        return "−" + s
    if sign and minor > 0:
        return "+" + s
    return s


def plural(n: int, one: str, few: str, many: str) -> str:
    """plural(3, 'счёт', 'счёта', 'счетов') → '3 счёта'."""
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        w = one
    elif 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        w = few
    else:
        w = many
    return f"{n} {w}"


def ratio(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")
