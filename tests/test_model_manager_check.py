"""Machine check: scripts/model-manager.sh check-models.

The check diffs the advertised model names (MODEL_PLANNER/MODEL_CODER/
MODEL_CRITIC from .env) against the models the node's backend reports
(GET <base>/api/tags, or `ollama list` for local bases) and must exit
non-zero with an explicit MISMATCH line when a node advertises a model
it cannot serve. These tests run the script standalone against a fake
backend (a `curl` shim on PATH) in a throwaway repo copy.

Note: the throwaway copy lives under the repo root (not /tmp) because
this host mounts /tmp noexec, which would block the executable shim.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "model-manager.sh"

ADVERTISED = ["alpha-model", "beta-model", "gamma-model"]
FAKE_BASE = "http://fake-backend.invalid:11434"


def _write_env(repo: Path, extra: str = "") -> None:
    lines = [
        "NATS_TOKEN=",
        "MODEL_PLANNER=" + ADVERTISED[0],
        "MODEL_CODER=" + ADVERTISED[1],
        "MODEL_CRITIC=" + ADVERTISED[2],
    ]
    if extra:
        lines.append(extra)
    (repo / ".env").write_text("\n".join(lines) + "\n")


def _write_curl_shim(bin_dir: Path, models: list[str]) -> None:
    """Fake `curl` that answers any request with an /api/tags-style JSON body."""
    names = "".join(
        '    {"name": "' + m + '", "model": "' + m + '"}' + ("" if i == len(models) - 1 else ",") + "\n"
        for i, m in enumerate(models)
    )
    body = '{"models": [\n' + names + "]}"
    shim = bin_dir / "curl"
    shim.write_text("#!/usr/bin/env bash\nprintf '%s\\n' '" + body + "'\n")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_check(models: list[str], args: tuple[str, ...] = ("check-models",)) -> subprocess.CompletedProcess[str]:
    # Under the repo root: /tmp is noexec on this host, so an executable
    # shim there would fail with "Permission denied".
    tmp = Path(tempfile.mkdtemp(prefix=".check-models-test-", dir=str(REPO)))
    try:
        scripts = tmp / "scripts"
        scripts.mkdir()
        shutil.copy2(SCRIPT, scripts / "model-manager.sh")
        _write_env(tmp)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        _write_curl_shim(bin_dir, models)
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(tmp),
            "MEMNC_INFERENCE_BASE_URL": FAKE_BASE,
            "MEMNC_NODE_NAME": "test-node",
        }
        return subprocess.run(
            ["bash", str(scripts / "model-manager.sh"), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            cwd=str(tmp),
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_mismatch_exits_nonzero_with_mismatch_line() -> None:
    # Backend serves only two of the three advertised models.
    result = _run_check(models=[ADVERTISED[0], ADVERTISED[1]])
    assert result.returncode != 0
    assert "MISMATCH node=test-node advertised=" + ADVERTISED[2] in result.stdout
    assert "backend=" + FAKE_BASE in result.stdout
    # The served models must NOT be reported.
    assert "advertised=" + ADVERTISED[0] not in result.stdout
    assert "advertised=" + ADVERTISED[1] not in result.stdout


def test_all_served_exits_zero_without_mismatch() -> None:
    result = _run_check(models=list(ADVERTISED))
    assert result.returncode == 0, result.stderr
    assert "MISMATCH" not in result.stdout
    assert "OK" in result.stdout


def test_no_args_runs_daemon_branch_not_check() -> None:
    # The default (no-arg) branch execs the daemon; in the throwaway repo
    # there is no .venv, so the exec fails -- but it must never run the
    # check (no MISMATCH output, no OK line).
    result = _run_check(models=[], args=())
    assert result.returncode != 0
    assert "MISMATCH" not in result.stdout
    assert "check-models: OK" not in result.stdout


def test_unknown_subcommand_exits_two_with_usage() -> None:
    result = _run_check(models=list(ADVERTISED), args=("bogus",))
    assert result.returncode == 2
    assert "usage" in result.stderr.lower()