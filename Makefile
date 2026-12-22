audit:
	@[ -x .venv/bin/pip-audit ] || { echo "pip-audit not installed; run: .venv/bin/pip install pip-audit"; exit 1; }
	@command -v trivy >/dev/null 2>&1 || { echo "trivy not installed; see https://trivy.dev/latest/getting-started/installation/"; exit 1; }
	.venv/bin/pip-audit
	trivy fs .

.PHONY: lint test audit ci

lint:
	.venv/bin/ruff check src tests
	.venv/bin/python scripts/check_no_personal.py

test:
	.venv/bin/python -m pytest tests/ -q

ci: lint test