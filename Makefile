# hermes-home operations.
#
# Every command you need for normal running is here. `make help` lists them.

COMPOSE := docker compose
SERVICE := hermes-home
DB      := data/hermes-home.db
#: Path inside the container. All live-database access uses this, never the
#: host path -- see the "Database access" section below.
CONTAINER_DB := /data/hermes-home.db

.PHONY: help start stop restart status logs follow ready health upgrade rollback \
        backup restore build test lint shell prune \
        db-shell db-shell-rw db-query db-check db-snapshot \
        vision-status vision-local vision-omlx vision-anthropic \
        sensors-status sensors-discover thermostat-status energy-status

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

# --- Normal operation -------------------------------------------------------

start:  ## Start the service (and keep it started across reboots)
	$(COMPOSE) up -d
	@echo "waiting for health..."
	@for i in $$(seq 1 30); do \
		if curl -fsS http://127.0.0.1:8099/health >/dev/null 2>&1; then echo "healthy"; exit 0; fi; \
		sleep 2; done; \
		echo "did not become healthy; check: make logs"; exit 1

stop:  ## Stop the service (stays stopped across reboots)
	$(COMPOSE) stop

restart:  ## Restart the service
	$(COMPOSE) restart
	@sleep 3 && $(MAKE) --no-print-directory status

status:  ## Show container status and readiness
	@$(COMPOSE) ps
	@echo
	@curl -fsS http://127.0.0.1:8099/ready 2>/dev/null | python3 -m json.tool || echo "not responding"

health:  ## Liveness check
	@curl -fsS http://127.0.0.1:8099/health | python3 -m json.tool

ready:  ## Readiness check (non-zero exit if not ready)
	@curl -fsS http://127.0.0.1:8099/ready | python3 -m json.tool

logs:  ## Show recent logs
	$(COMPOSE) logs --tail 200

follow:  ## Follow logs live
	$(COMPOSE) logs -f

# --- Deploy -----------------------------------------------------------------

upgrade:  ## Back up, rebuild the image, and restart on the new version
	./scripts/backup.sh
	$(COMPOSE) build
	$(COMPOSE) up -d
	@sleep 5 && $(MAKE) --no-print-directory status

rollback:  ## Roll back to a preserved image (see docs/operations.md)
	@echo "Compose always runs hermes-home:0.1.0; rolling back re-points that name."
	@echo "Available hermes-home images:"
	@docker images hermes-home --format '  {{.Repository}}:{{.Tag}}  {{.ID}}  built {{.CreatedSince}}'
	@echo
	@echo "Then (restore the matching .env first if settings changed):"
	@echo "  docker tag hermes-home:<preserved-tag> hermes-home:0.1.0"
	@echo "  docker compose up -d --no-build --force-recreate hermes-home"
	@echo "If the rollback also needs an older schema, restore a backup first:"
	@echo "  make stop && ./scripts/restore.sh <backup-dir> && make start"

# --- Vision provider --------------------------------------------------------
#
# One command each. A switch validates first, backs up, recreates the container,
# waits for readiness, and restores the previous .env if it does not come up.
# Add CHECK=1 to run every check without changing anything.

vision-status:  ## Provider in use, recent analyses, model server and memory
	@./scripts/vision.sh status

sensors-status:  ## Latest reading per sensor measurement and how far it is synced
	@$(COMPOSE) exec -T $(SERVICE) hermes-home sensors status

sensors-discover:  ## HA sensor entities, with a config stub for unconfigured ones
	@$(COMPOSE) exec -T $(SERVICE) hermes-home sensors discover

thermostat-status:  ## Live thermostat state from HA, its limits and recent changes
	@$(COMPOSE) exec -T $(SERVICE) hermes-home thermostat status

energy-status:  ## Live solar, battery and grid state from HA, and today's totals
	@$(COMPOSE) exec -T $(SERVICE) hermes-home energy status

vision-local:  ## Switch camera analysis to the local Ollama model (CHECK=1: dry run)
	@./scripts/vision.sh local $(if $(CHECK),--check)

vision-omlx:  ## Switch to a local oMLX model: OMLX_MODEL=<id> OMLX_PORT=<port> (CHECK=1: dry run)
	@./scripts/vision.sh omlx $(if $(CHECK),--check)

vision-anthropic:  ## Switch camera analysis to Anthropic (CHECK=1: dry run)
	@./scripts/vision.sh anthropic $(if $(CHECK),--check)

# --- Data -------------------------------------------------------------------

backup:  ## Snapshot the database and config to ~/hermes-home-backups
	./scripts/backup.sh

restore:  ## Restore from a backup: make restore FROM=<dir>
	@test -n "$(FROM)" || { echo "usage: make restore FROM=~/hermes-home-backups/<stamp>"; exit 1; }
	./scripts/restore.sh "$(FROM)"

prune:  ## Drop raw webhook bodies past the retention horizon
	$(COMPOSE) exec $(SERVICE) hermes-home db prune

# --- Database access --------------------------------------------------------
#
# Every one of these runs INSIDE the container, and that is not a style choice.
# Opening the live database from macOS while the container holds it open has
# been measured destroying committed transactions silently: 60 commits, 44
# survivors, no error raised. See docs/operations.md.

db-shell:  ## Open a read-only sqlite3 shell on the live database (in-container)
	$(COMPOSE) exec $(SERVICE) sqlite3 -readonly $(CONTAINER_DB)

db-shell-rw:  ## Writable sqlite3 shell on the live database (in-container). Careful.
	$(COMPOSE) exec $(SERVICE) sqlite3 $(CONTAINER_DB)

db-query:  ## Run one SQL statement: make db-query SQL="select count(*) from events"
	@test -n "$(SQL)" || { echo 'usage: make db-query SQL="select count(*) from events"'; exit 1; }
	@$(COMPOSE) exec -T $(SERVICE) sqlite3 -readonly -header -column $(CONTAINER_DB) "$(SQL)"

db-check:  ## Integrity-check the live database (in-container, read-only, no repair)
	@echo "quick_check:"
	@$(COMPOSE) exec -T $(SERVICE) sqlite3 -readonly $(CONTAINER_DB) "PRAGMA quick_check;" | sed 's/^/  /'
	@echo "integrity_check:"
	@$(COMPOSE) exec -T $(SERVICE) sqlite3 -readonly $(CONTAINER_DB) "PRAGMA integrity_check;" | sed 's/^/  /'
	@echo "settings:"
	@$(COMPOSE) exec -T $(SERVICE) sqlite3 -readonly $(CONTAINER_DB) \
	    "PRAGMA journal_mode; PRAGMA synchronous;" | sed 's/^/  /'

db-snapshot:  ## Consistent snapshot to ./data/snapshots for safe host-side analysis
	@./scripts/snapshot.sh

shell:  ## Shell inside the running container
	$(COMPOSE) exec $(SERVICE) sh

# --- Development ------------------------------------------------------------

build:  ## Rebuild the image without starting it
	$(COMPOSE) build

test:  ## Run the test suite locally
	.venv/bin/python -m pytest tests/ -q

lint:  ## Lint and format-check
	.venv/bin/ruff check src/ tests/
	.venv/bin/ruff format --check src/ tests/
