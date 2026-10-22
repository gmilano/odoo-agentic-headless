.PHONY: help up down ps logs syntax sync-check test test-mcp smoke install-hooks

help:
	@echo "Targets:"
	@echo "  make up            - start Odoo + Postgres via scripts/dev-compose"
	@echo "  make down          - stop containers"
	@echo "  make ps            - show container status"
	@echo "  make logs          - tail odoo container logs"
	@echo "  make syntax        - py_compile the agentic_headless addon"
	@echo "  make sync-check    - verify ALLOWED_OPERATIONS and MCP tool list are in sync"
	@echo "  make test          - run native Odoo test suite + MCP stdio dispatch tests (requires running container)"
	@echo "  make test-mcp      - run black-box stdio dispatch tests against scripts/mcp-server.js"
	@echo "  make smoke         - curl the health endpoint"
	@echo "  make install-hooks - install the git pre-commit hook (syntax + sync-check)"

up:
	scripts/dev-compose up -d

down:
	scripts/dev-compose down

ps:
	scripts/dev-compose ps

logs:
	scripts/dev-compose logs -f odoo

syntax:
	python3 -m py_compile $(shell find custom_addons/agentic_headless -name '*.py')

sync-check:
	python3 scripts/check-endpoint-sync.py

test: syntax sync-check
	scripts/run-tests
	$(MAKE) test-mcp

test-mcp:
	node scripts/test-mcp-server.mjs

smoke:
	curl -sf http://localhost:8069/agentic/v1/health && echo

install-hooks:
	cp scripts/git-hooks/pre-commit .git/hooks/pre-commit
	chmod +x .git/hooks/pre-commit
	@echo "installed .git/hooks/pre-commit (runs: make syntax && make sync-check)"
