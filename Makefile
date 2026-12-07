.PHONY: check web-check

export TEST_DATABASE_URL ?= postgresql://postgres:postgres@localhost:54329/receptionist_test

# Complete check. Database tests need TEST_DATABASE_URL; see db/docker-compose.test.yml.
check: web-check
	python3 -m unittest discover -s tests/harness -v
	cd agent && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -m "not live" -q

# The web app: frozen pnpm install, generated-type drift, tsc (strict), eslint and vitest.
web-check:
	cd web && pnpm install --frozen-lockfile && pnpm gen:check && pnpm typecheck && pnpm lint && pnpm test
