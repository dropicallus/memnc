"""Read-only checks for scripts/verify_t11_live.sh (E11 T11.1-T11.7 harness).

These tests never contact live nodes: they only exercise syntax, usage
output, the no-env BLOCKED path, and the read-only contract via static
inspection of the script source.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "verify_t11_live.sh"


def _base_env() -> dict[str, str]:
    """Minimal, deterministic environment with no node endpoints set."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if "HOME" in os.environ:
        env["HOME"] = os.environ["HOME"]
    return env


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env if env is not None else _base_env(),
        timeout=60,
        cwd=str(REPO),
    )


def test_script_exists_and_is_bash_syntax_ok() -> None:
    assert SCRIPT.is_file(), f"missing {SCRIPT}"
    proc = subprocess.run(
        ["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr


def test_header_documents_usage() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    header = text[:4000]
    assert "Usage" in header
    for token in (
        "--emit-markdown",
        "NODE_A_URL",
        "NODE_B_URL",
        "NATS_URL",
        "ROSTER_FILE",
        "GRANT_FILE",
    ):
        assert token in header, f"header comment missing {token}"


def test_help_exits_zero() -> None:
    proc = _run("--help")
    assert proc.returncode == 0
    assert "Usage" in proc.stdout


def test_unknown_flag_exits_nonzero() -> None:
    proc = _run("--no-such-flag")
    assert proc.returncode != 0
    assert "unknown argument" in proc.stderr


def test_missing_env_yields_all_blocked_and_exit_zero() -> None:
    proc = _run()
    assert proc.returncode == 0, proc.stderr
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 14  # 7 tasks x 2 nodes
    tasks = set()
    for ln in lines:
        parts = ln.split(" ", 3)
        assert len(parts) == 4, f"malformed line: {ln!r}"
        task, node, status, evidence = parts
        assert task.startswith("T11.")
        tasks.add(task)
        assert status == "BLOCKED"
        assert evidence
    assert tasks == {f"T11.{i}" for i in range(1, 8)}


def test_script_contains_no_mutating_operations() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    body = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    forbidden = [
        r"curl\b[^\n]*-X\s*(POST|PUT|DELETE|PATCH)",
        r"\bcurl\b[^\n]*--request\s*(POST|PUT|DELETE|PATCH)",
        r"\bnats\b[^\n]*\bpublish\b",
        r"\bnats\b[^\n]*\bpub\b",
        r"\bcurl\b[^\n]*(--data|-d\s)",
    ]
    for pattern in forbidden:
        assert not re.search(pattern, body), f"mutating pattern found: {pattern}"
    # Only GET-style requests are allowed: every curl call uses -w/-o GET form
    # (no explicit method flag), which bash -n plus the checks above cover.


def test_emits_markdown_table() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "evidence.md"
        proc = _run("--emit-markdown", "--markdown-out", str(out))
        assert proc.returncode == 0, proc.stderr
        table = out.read_text(encoding="utf-8")
        assert table.startswith("# T11 live-verification evidence")
        assert table.count("| T11.") == 14
