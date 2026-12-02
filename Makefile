PYTHON ?= .venv/bin/python
PYTHONPATH := eval_harness:.

.PHONY: run test lint format eval clean

run:
	$(PYTHON) -m uvicorn src.api.app:app --reload

test:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m pytest tests/ -v

lint:
	ruff check src tests eval eval_harness api
	ruff format --check src tests eval eval_harness api
	mypy src/core src/api src/db src/actions/state_machine.py src/actions/adapters.py src/actions/schema.py

format:
	ruff format src tests eval eval_harness api

eval:
	./run.sh eval

clean:
	rm -f .coverage results_*.json
	rm -rf .pytest_cache .mypy_cache .ruff_cache outputs
