.PHONY: lint test audit language ci

lint:
	.venv/bin/ruff check src tests
	.venv/bin/python scripts/check_no_personal.py

test:
	.venv/bin/python -m pytest tests/ -q

# Same scans as .github/workflows/security-audit.yml (T11.14). The trivy
# image is digest-pinned like the compose images; without docker it is skipped
# locally and CI still runs it.
AUDIT_REQ := .audit-requirements.txt
TRIVY_IMAGE := aquasec/trivy:0.57.1@sha256:5c59e08f980b5d4d503329773480fcea2c9bdad7e381d846fbf9f2ecb8050f6b

audit:
	uv export --no-dev --no-emit-project --no-hashes -o $(AUDIT_REQ)
	uvx pip-audit --requirement $(AUDIT_REQ) --strict --desc
	@rm -f $(AUDIT_REQ)
	@if command -v docker >/dev/null 2>&1; then \
		docker run --rm -v "$(CURDIR):/src" $(TRIVY_IMAGE) fs \
		  --scanners vuln,secret,misconfig --severity HIGH,CRITICAL \
		  --ignore-unfixed --no-progress --exit-code 1 /src; \
	else \
		echo "make audit: docker not found, trivy skipped (CI runs it)"; \
	fi

# Guard against German text entering the repository (AGENTS.md: repo content is
# English). Same command as the CI language job; CI passes the PR base SHA and
# checks pull-request title/body as well.
language:
	.venv/bin/python scripts/check_language.py --base origin/main --head HEAD

ci: lint test audit language
