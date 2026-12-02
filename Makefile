# Давер — команды для разработки и демо
PY ?= python3
-include .env
DEMO_DATE ?= 2026-11-24
DEMO_TIME ?= 10:30
HOST ?= 127.0.0.1
export
export PYTHONPATH := $(CURDIR)

.PHONY: install voice model run run-bank run-core test reset check faults-off local

install:
	$(PY) -m pip install -r requirements.txt

# Голосовой ввод (распознавание речи локально)
voice:
	$(PY) -m pip install -r requirements-voice.txt

# Локальная модель для общих вопросов. На Mac: brew install ollama && ollama serve
# 8 ГБ памяти — qwen3.5:4b, 16 ГБ и больше — qwen3.5:9b
model:
	ollama pull $(or $(LLM_MODEL),qwen3.5:4b)

run-bank:
	$(PY) -m uvicorn bank_mock.app:app --host 127.0.0.1 --port 8001

run-core:
	$(PY) -m uvicorn core.app:app --host $(HOST) --port 8000

# Мок-банк поднимается с исходными данными организаторов, журнал агента начинается с нуля.
run:
	@rm -f data/daver.db data/audit.jsonl data/clock_epoch
	@rm -rf data/sessions
	@echo "Агент: http://127.0.0.1:8000   Мок-банк (Swagger): http://127.0.0.1:8001/docs   демо-дата: $(DEMO_DATE) $(DEMO_TIME)"
	@trap 'kill 0' INT TERM; \
	$(PY) -m uvicorn bank_mock.app:app --host 127.0.0.1 --port 8001 --log-level warning & \
	$(PY) -m uvicorn core.app:app --host $(HOST) --port 8000 --log-level warning & \
	wait

# make run сам находит модель в Ollama. local делает модель обязательной и задаёт её явно.
local:
	$(MAKE) run DAVER_NLU=local LLM_BASE_URL=http://127.0.0.1:11434/v1 LLM_MODEL=$(or $(LLM_MODEL),qwen3.5:4b)

test:
	$(PY) -m pytest -q tests

reset:
	curl -fsS -X POST -H "X-Admin-Token: $(DAVER_ADMIN_TOKEN)" http://127.0.0.1:8000/api/admin/reset && echo

faults-off:
	curl -fsS -X DELETE http://127.0.0.1:8000/api/demo/fault && echo

check:
	curl -fsS http://127.0.0.1:8000/api/health && echo
