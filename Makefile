.PHONY: install test lint eval bot mcp metrics dashboard
PY ?= .venv/bin/python

install:
	python3 -m venv .venv && $(PY) -m pip install -q -e ".[dev]"

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .

eval:
	$(PY) -m job_harness.evaluation

bot:
	$(PY) -m job_harness.telegram.bot

mcp:
	$(PY) -m job_harness.mcp_server

metrics:
	$(PY) scripts/build_metrics.py --data data-telegram --out dashboard/data

dashboard:
	$(PY) -m streamlit run dashboard/app.py
