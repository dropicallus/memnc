# Skill: quality gates

What must pass before a change can be merged.

- `ruff check src tests` and `pytest tests/ -q` must pass; CI runs the same plus a gitleaks scan.
- A pre-commit hook mirrors CI (`scripts/hooks/pre-commit`, enabled via `core.hooksPath`). Skip only with `git commit --no-verify` and state why in the commit message.
- Tests must be host-independent: pin `node_name` and every other hostname/environment-dependent value; never depend on the runner hostname.
- Branch protection on `main` requires `CI / test` and `CI / gitleaks` (strict). Do not try to bypass it.
- The hooks must work inside a linked worktree: they resolve the interpreter through `scripts/hooks/_venv.sh` (falls back to the venv next to the shared `.git`). Never hard-code `.venv/bin/...`.
- The pre-commit hook runs pytest for real, so strip `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY` and `GIT_COMMON_DIR` from the environment first — otherwise tests that build throwaway repos target the wrong repository.
- A test that passes a keyword `Settings` does not define is a bug, not a no-op: `extra="forbid"` makes it fail. Fix the call site instead of relaxing the model.
