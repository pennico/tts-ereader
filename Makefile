# Same checks as CI (.github/workflows/ci.yml): lint, then the Python tests.
PY ?= .venv/bin/python

.PHONY: test lint
test: lint
	$(PY) -m pytest tests backend/tests -q

lint:
	$(PY) -m ruff check .
