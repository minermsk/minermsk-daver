"""Белорусский IBAN: BY + 2 контрольные цифры + 4 буквы кода банка + 4 цифры балансового счёта + 16 цифр."""
from __future__ import annotations

import re

IBAN_RE = re.compile(r"\bBY\d{2}[A-Z0-9]{4}\d{20}\b", re.IGNORECASE)


def _mod97(s: str) -> int:
    num = "".join(str(int(c, 36)) for c in s)
    return int(num) % 97


def make(bank: str, balance_acc: str, number: int) -> str:
    bban = f"{bank}{balance_acc}{number:016d}"
    check = 98 - _mod97(bban + "BY00")
    return f"BY{check:02d}{bban}"


def is_valid(iban: str) -> bool:
    iban = iban.replace(" ", "").upper()
    if not re.fullmatch(r"BY\d{2}[A-Z0-9]{4}\d{20}", iban):
        return False
    return _mod97(iban[4:] + iban[:4]) == 1


def pretty(iban: str) -> str:
    iban = iban.replace(" ", "").upper()
    return " ".join(iban[i:i + 4] for i in range(0, len(iban), 4))
