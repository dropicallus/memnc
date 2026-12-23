"""Tests for the English-language guard (scripts/check_language.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check_language.py"


def _run_text(text: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--base", "HEAD", "--head", "HEAD", "--no-commits", "--text", text],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


def test_clean_english_text_passes() -> None:
    result = _run_text("English documentation and code comments are fine.")
    assert result.returncode == 0, result.stderr
    assert "Language check passed" in result.stdout


def test_common_english_words_are_not_flagged() -> None:
    # Regressions: dies/die/plan must not fire on normal English.
    result = _run_text("The worker dies and the plan decides whether the plan applies.")
    assert result.returncode == 0, result.stderr


def test_german_text_with_umlauts_fails() -> None:
    result = _run_text("Das ist ein deutscher Satz mit Prüfung und Wörtern.")
    assert result.returncode == 1
    assert "Language check failed" in result.stderr
    assert "German characters" in result.stderr


def test_german_text_without_umlauts_fails() -> None:
    result = _run_text("Der Befehl bricht ohne Freitext nicht ab.")
    assert result.returncode == 1
    assert "German words" in result.stderr
