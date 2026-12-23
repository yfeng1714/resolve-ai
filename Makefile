.PHONY: env check-setup db-up db-down migrate seed api simulator worker web test check m4-s1-rehearse m4-s2-rehearse m4-s2-rehearse-confirm m4-s3-rehearse m4-s4-rehearse

export PYTHONPATH := $(CURDIR)/src
UV := UV_CACHE_DIR=$(CURDIR)/.uv-cache uv
PNPM := corepack pnpm

env:
	UV_CACHE_DIR=$(CURDIR)/.uv-cache uv sync --locked

check-setup:
	UV_CACHE_DIR=$(CURDIR)/.uv-cache uv lock --check
	.venv/bin/python -c "import fastapi, langgraph, pydantic, sqlalchemy, psycopg, pgvector, httpx, uvicorn, alembic; print('Python dependency imports OK')"
	docker compose config --quiet

db-up:
	docker compose up -d --wait postgres

db-down:
	docker compose down

migrate:
	$(UV) run alembic upgrade head

seed:
	$(UV) run python -m resolveai.seed

api:
	$(UV) run uvicorn resolveai.api.app:app --host 127.0.0.1 --port 8000 --app-dir src

simulator:
	$(UV) run uvicorn resolveai.simulator.app:app --host 127.0.0.1 --port 8001 --app-dir src

worker:
	PYTHONPATH=src $(UV) run python -m resolveai.worker

web:
	$(PNPM) --dir apps/web dev

# Parallel pytest: each worker gets its own resolveai_pytest_gw<N> database and ports.
# PYTEST_WORKERS=0 runs serially on resolveai_pytest.
PYTEST_WORKERS ?= 6

test:
	$(UV) run ruff check src tests migrations
	$(UV) run pytest -n $(PYTEST_WORKERS) --dist load

check: check-setup test

# M4 S1 on the local stand-in: the live path at $0, no network (docs/evaluation/m4/S1.md).
m4-s1-rehearse:
	$(UV) run python -m resolveai.evaluation.m4.s1 rehearse

# M4 S2 calibration and S3 performance on the stand-in, $0 (docs/evaluation/m4/S2.md, S3.md).
m4-s2-rehearse:
	$(UV) run python -m resolveai.evaluation.m4.s2 rehearse

# The confirmation pass that ends S2; needs the earlier live S2 folders.
m4-s2-rehearse-confirm:
	$(UV) run python -m resolveai.evaluation.m4.confirm rehearse

m4-s3-rehearse:
	$(UV) run python -m resolveai.evaluation.m4.s3 rehearse

# The whole S4 matrix on synthetic cases; roughly 40 minutes.
m4-s4-rehearse:
	$(UV) run python -m resolveai.evaluation.m4.s4 rehearse
