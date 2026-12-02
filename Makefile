ifeq ($(OS),Windows_NT)
PYTHON ?= .venv/Scripts/python.exe
PYTHONPATH := eval_harness;.
else
PYTHON ?= .venv/bin/python
PYTHONPATH := eval_harness:.
endif

.PHONY: run migrate test lint format eval clean

run:
	$(PYTHON) -m uvicorn src.api.app:app --reload

migrate:
	$(PYTHON) -m alembic upgrade head

test:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m pytest tests/ -v

lint:
	$(PYTHON) -m ruff check src tests eval eval_harness api
	$(PYTHON) -m ruff format --check src tests eval eval_harness api
	$(PYTHON) -m mypy src/core src/api src/db src/actions/state_machine.py src/actions/adapters.py src/actions/schema.py

format:
	$(PYTHON) -m ruff format src tests eval eval_harness api

eval:
	$(PYTHON) scripts/dev.py eval

clean:
	$(PYTHON) scripts/dev.py clean
