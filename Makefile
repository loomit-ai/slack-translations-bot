.DEFAULT_GOAL := help
UV ?= uv
IMAGE ?= slack-translator:dev

.PHONY: help install run dev test coverage lint format typecheck imports guards check drill clean image fake-translator translate-one translate-file translation-page settings-schema

help: ## Show this list
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-16s %s\n", $$1, $$2}'

install: ## Install locked dependencies, dev tools included
	$(UV) sync --frozen

run: ## Run the bot in Socket Mode with the secrets in .env
	$(UV) run --env-file .env python -m slack_translator

dev: install run ## Install, then run

test: ## Unit and integration tests (live tests excluded)
	$(UV) run pytest -m "not live"

lint: ## Lint and check formatting
	$(UV) run ruff check .
	$(UV) run ruff format --check .

format: ## Apply formatting and safe lint fixes
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

typecheck: ## Type check with pyright
	$(UV) run pyright

imports: ## FF-01: layer order and where third-party libraries may be imported
	$(UV) run lint-imports

guards: ## FF-02: nothing under src/ can post publicly with the bot token
	$(UV) run python scripts/check_no_public_posting.py src

coverage: ## Tests with line and branch coverage; fails below the floor in pyproject.toml
	$(UV) run pytest -m "not live" --cov

check: lint typecheck imports guards coverage ## Everything CI would run, tests included

settings-schema: ## FF-13: write docs/settings.schema.json from the language settings model
	$(UV) run python scripts/settings_schema.py

drill: ## Drive the real app against a fake Slack and a fake translator; PASS/FAIL per SL-001 row
	$(UV) run python -m tests.support.drill

clean: ## Remove caches and build output
	rm -rf .pytest_cache .ruff_cache .import_linter_cache .coverage htmlcov dist build
	find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +

image: ## Build the container image
	docker build -t $(IMAGE) .

fake-translator: ## Run the fake translator endpoint (TS-02) for manual fault tests
	$(UV) run python -m tests.support.fake_translator

translate-one: ## Try one message: echo '...' | make translate-one ENV=lab/local.env (TARGET=, PURPOSE=, DIAGNOSE=1)
	$(if $(filter command line,$(origin TEXT)),$(error TEXT= is not supported. make would run backticks in the message and change every dollar sign. Instead, pipe the message in: echo '...' | make translate-one ENV=lab/local.env, or call scripts/translate_one.py with --text))
	@test -n "$$ENV" || { echo "ENV=lab/local.env is required (see README, Try translations outside Slack)"; exit 2; }
	$(UV) run python scripts/translate_one.py --env "$$ENV" $${TARGET:+--target "$$TARGET"} $${PURPOSE:+--purpose "$$PURPOSE"} $${DIAGNOSE:+--diagnose}

translate-file: ## Try a file of messages: ENV=lab/local.env FILE=lab/sample.txt (TARGET=, PURPOSE=, OUT=, JUDGE=1)
	@test -n "$$ENV" -a -n "$$FILE" || { echo "ENV=lab/local.env and FILE=lab/sample.txt are required"; exit 2; }
	$(UV) run python scripts/translate_file.py --env "$$ENV" "$$FILE" $${TARGET:+--target "$$TARGET"} $${PURPOSE:+--purpose "$$PURPOSE"} $${OUT:+--out "$$OUT"} $${JUDGE:+--judge}

translation-page: ## Try translations in the browser, on 127.0.0.1 only: ENV=lab/local.env (PORT=8765)
	@test -n "$$ENV" || { echo "ENV=lab/local.env is required (see README, Try translations outside Slack)"; exit 2; }
	$(UV) run python scripts/translation_page.py --env "$$ENV" $${PORT:+--port "$$PORT"}
