# Sourced by the hooks: pick the interpreter that belongs to this checkout.
#
# A linked worktree has no .venv of its own, so fall back to the main
# checkout's (the directory that owns the shared .git). Sets VENV to a venv
# directory, or exits with an explanation when neither one has a python.
VENV=".venv"
if [ ! -x "$VENV/bin/python" ]; then
  COMMON_DIR="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
  if [ -n "$COMMON_DIR" ] && [ -x "$(dirname "$COMMON_DIR")/.venv/bin/python" ]; then
    VENV="$(dirname "$COMMON_DIR")/.venv"
  else
    echo "pre-commit: no .venv with a python found (run scripts/setup-env.sh)" >&2
    exit 1
  fi
fi
