.PHONY: help env install db up down run test lint fmt load load-local zip clean
.DEFAULT_GOAL := help

VENV   ?= .venv
PY      = $(VENV)/bin/python
# Load .env into recipes if it exists (clean clone: `make env` copies the example).
ENVRUN  = set -a; [ -f .env ] && . ./.env; set +a;

help:
	@echo "make up         build + start db and app in Docker (http://localhost:8000, UI at /ui)"
	@echo "make down       stop and DELETE containers and volumes"
	@echo "make run        run the app on the host (starts only the db container)"
	@echo "make test       run pytest against the docker db"
	@echo "make lint       ruff check"
	@echo "make load       1 GiB crash/resume test against the 256 MB Docker app (fresh volumes)"
	@echo "make load-local same test with a local uvicorn process (no Docker app, no memory cap)"
	@echo "make zip        build imdx-track1-backend-submission.zip"
	@echo "Set SKIP_DB=1 to use your own Postgres via DATABASE_URL / TEST_DATABASE_URL."

env:
	@[ -f .env ] || (cp .env.example .env && echo "created .env from .env.example")

$(PY): requirements-dev.txt
	python3 -m venv $(VENV)
	$(PY) -m pip install --quiet --upgrade pip
	$(PY) -m pip install --quiet -r requirements-dev.txt
	@touch $(PY)

install: $(PY)

db: env
	@if [ -z "$$SKIP_DB" ]; then docker compose up -d --wait db; fi

up: env
	docker compose up -d --build --wait
	@echo "API:  http://localhost:8000   (docs: /docs, test console: /ui)"

down:
	docker compose down -v

run: install db
	$(ENVRUN) $(PY) -m uvicorn app.main:app_factory --factory --host 0.0.0.0 --port 8000

test: install db
	$(ENVRUN) $(PY) -m pytest

lint: install
	$(PY) -m ruff check .

fmt: install
	$(PY) -m ruff check . --fix

# Fresh volumes so quota is empty, then kill -9 the real container twice during the run.
load: install env
	docker compose down -v
	docker compose up -d --build --wait
	$(PY) scripts/load_test.py --mode docker --base-url http://127.0.0.1:8000

load-local: install db
	$(ENVRUN) $(PY) scripts/load_test.py --mode local --base-url http://127.0.0.1:8123

zip:
	bash scripts/make_submission_zip.sh

clean:
	rm -rf .pytest_cache .ruff_cache data *.zip
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
