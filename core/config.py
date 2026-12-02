from __future__ import annotations

import os
from pathlib import Path
import ipaddress
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent

BANK_URL = os.getenv("BANK_URL", "http://127.0.0.1:8001")
CORE_DB = Path(os.getenv("CORE_DB", ROOT / "data" / "daver.db"))
AUDIT_FILE = Path(os.getenv("AUDIT_FILE", ROOT / "data" / "audit.jsonl"))
# Каждый браузер получает своё демо: свой банк, свои черновики и свой журнал (off — одно общее демо).
SESSIONS = os.getenv("DAVER_SESSIONS", "on").lower() != "off"
SESSIONS_DIR = Path(os.getenv("DAVER_SESSIONS_DIR", ROOT / "data" / "sessions"))
WEB_DIR = ROOT / "web"

# Организация в интерфейсе демо: ИП Васин из синтетических данных организаторов.
# Остальные клиенты мок-банка доступны через API (на них проверяются пробелы в данных), но в интерфейсе не показываются.
DEMO_CLIENTS = [int(x) for x in os.getenv("DEMO_CLIENTS", "2000000020").split(",")]
DEFAULT_CLIENT = int(os.getenv("DEFAULT_CLIENT", "2000000020"))
SIGNER_ID = int(os.getenv("SIGNER_ID", "30700047"))         # customerCreatorId из документов организаторов

# Подтверждение: сколько ждём «да» и код из SMS. Молчание = отказ.
CONFIRM_TTL = int(os.getenv("DAVER_CONFIRM_TTL", "180"))
OTP_TTL = int(os.getenv("DAVER_OTP_TTL", "120"))
OTP_ATTEMPTS = 3

# Модель. По ограничению 2 задания данные нельзя отправлять в публичные LLM без явного разрешения,
# поэтому разрешён только локальный адрес (Ollama и т. п.). Внешний — только с DAVER_ALLOW_EXTERNAL_LLM=1.
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "ollama")
LLM_MODEL = os.getenv("LLM_MODEL", "")                    # пусто — взять первую подходящую из установленных в Ollama
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "180"))
# auto — включить модель, если на этой машине запущена Ollama с подходящей моделью; rules — только правила;
# local — модель обязательна (адрес и имя из LLM_BASE_URL / LLM_MODEL).
DAVER_NLU = os.getenv("DAVER_NLU", "auto")
# Порядок выбора, если LLM_MODEL не задана: от умных к лёгким. Берётся первая, что уже скачана в Ollama.
LLM_PREFERRED = [m.strip() for m in os.getenv(
    "LLM_PREFERRED", "qwen3.5:9b,qwen3.5:4b,gemma4:12b,qwen3:8b,qwen2.5:7b-instruct,gemma4:e4b,qwen3.5:2b,qwen3:4b").split(",")]

# Голос: распознавание речи локально (faster-whisper), звук никуда не уходит.
WHISPER_MODEL = os.getenv("DAVER_WHISPER_MODEL", "small")   # tiny | base | small | medium
VOICE = os.getenv("DAVER_VOICE", "auto")                     # auto | off
ALLOW_EXTERNAL_LLM = os.getenv("DAVER_ALLOW_EXTERNAL_LLM", "0") == "1"
ADMIN_TOKEN = os.getenv("DAVER_ADMIN_TOKEN", "")
SCHEDULER_TICK = float(os.getenv("DAVER_SCHEDULER_TICK", "5"))


def llm_is_local() -> bool:
    host = (urlparse(LLM_BASE_URL).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)      # только IP-адреса: имя хоста может указывать куда угодно
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


# Какую модель удалось найти в режиме auto (заполняет core.llm.probe)
DETECTED_MODEL: str | None = None


def llm_model() -> str:
    return DETECTED_MODEL or LLM_MODEL or ""


def llm_enabled() -> bool:
    if DAVER_NLU == "rules":
        return False
    return bool(llm_model()) and (llm_is_local() or ALLOW_EXTERNAL_LLM)
