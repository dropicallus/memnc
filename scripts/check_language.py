#!/usr/bin/env python3
"""Guard against German text entering this repository.

The repository language is English (see AGENTS.md).  This check runs in CI and
looks at three surfaces that a reviewer would otherwise have to police by hand:

* added lines in the diff between a base and a head revision (the content of a PR),
* commit messages in that range,
* optional PR title/body text (``--text``).

It deliberately avoids a list of ambiguous English words (``die``, ``das``,
``was``, ``will``, ``so``, ...) and instead relies on umlauts, sharp s and
distinctive German vocabulary.  That keeps false positives low while catching
the usual regressions (comments, docs, UI strings, commit messages).

Exit code 0 means clean; 1 means hits were printed as ``path:line: text`` (or
``commit <sha>: message``).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

# Characters that are a strong signal on their own (also used in some loanwords,
# but in an English codebase an added ä/ö/ü/ß is almost always German text).
UMLAUT_RE = re.compile(r"[äöüÄÖÜßẞ]")

# Distinctive German words.  Keep this list focused on words that are not
# also normal English words.  Entries with umlauts are still useful here for
# the message, even though UMLAUT_RE already catches them.
GERMAN_WORDS = {
    "abbrechen", "abgebrochen", "abgeschlossen", "aktuell", "aenderung",
    "aenderungen", "anforderung", "antwort", "antworten", "arbeitsplan",
    "auf", "ausfuehren", "ausgeführt", "befehl", "befehle", "begruendung",
    "begründung", "beispiel", "bereits", "beschreibung", "besteht", "bitte",
    "braucht", "danke", "darstellung", "datei", "dateien", "dem", "den",
    "der", "deutsch", "deutsche", "deutschen", "deutscher", "diese",
    "diesem", "diesen", "dieser", "dieses", "durch", "eigene", "eigentlich",
    "einfach", "einem", "einen", "einer", "eines", "eintrag", "entfernt",
    "entscheidung", "enthaelt", "erfahrung", "erfolg", "erfolgreich",
    "erkenntnis", "erlaubt", "erstellen", "erstellt", "fehler", "fehlt",
    "fertig", "fehlgeschlagen", "freitext", "fuer", "funktioniert", "gefunden",
    "geht", "geloescht", "gelöscht", "gemacht", "genutzt", "gesetzt",
    "getestet", "gibt", "groesse", "größe", "hinweis", "hinzu",
    "hinzugefuegt", "hinzugefügt", "ich", "ihnen", "ihre", "ihren", "ihrer",
    "immer", "ist", "jede", "jeden", "jeder", "jedes", "kann", "kannst",
    "keine", "keinen", "keiner", "koennen", "konfiguration", "laeuft",
    "laenger", "länger", "läuft", "loeschen", "loesung", "löschen", "lösung",
    "macht", "mehr", "mit", "morgen", "muss", "muessen", "müssen", "möchte",
    "nachricht", "nachrichten", "nicht", "nichts", "noch", "noetig", "nötig",
    "nur", "ohne", "pruefen", "pruefung", "prüfen", "prüfung", "regel",
    "regeln", "richtig", "schon", "schreiben", "schritt", "schritte", "sehr",
    "sich", "soll", "sollte", "sollten", "sprache", "sprachcheck",
    "sprachpruefung", "trotzdem", "ueber", "ueberpruefen", "über",
    "überprüfen", "unbekannt", "ungueltig", "ungültig", "unser", "unsere",
    "veraltet", "verarbeitet", "verhalten", "verhindern", "verwenden",
    "verwendet", "vorhanden", "vorschlag", "waehrend", "während", "warum",
    "weil", "weiter", "weiterhin", "wenn", "werden", "wichtig", "wieder",
    "wird", "wir", "wurde", "wurden", "zeichen", "zeile", "zeilen", "zwei",
    "zweite", "zwischen", "zur", "zurueck", "zurück", "zusammen", "zusaetzlich",
    "zusätzlich", "vom", "beim", "fuer", "ueber", "bricht", "nimm",
    "variante", "migrationsschritt", "offene", "taskliste",
    "vorabcheck", "haengende", "erlaube", "identitaeten",
}

WORD_RE = re.compile(
    r"(?<![A-Za-zÄÖÜäöüß])(" + "|".join(sorted(GERMAN_WORDS, key=len, reverse=True)) + r")(?![A-Za-zÄÖÜäöüß])",
    re.IGNORECASE,
)

# Files whose contents are generated or binary-ish and are not authored prose.
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".whl", ".so", ".o", ".pyc", ".lock",
}

# The checker's own vocabulary and test fixtures necessarily contain German
# examples; scanning them would make the gate fail on itself.
SKIP_PATHS = {
    "scripts/check_language.py",
    "tests/test_check_language.py",
}


def find_german(text: str) -> list[str]:
    """Return reasons why *text* looks German (empty list = clean)."""
    hits: list[str] = []
    if UMLAUT_RE.search(text):
        chars = "".join(sorted(set(UMLAUT_RE.findall(text))))
        hits.append(f"German characters: {chars}")
    words = sorted({m.group(1).lower() for m in WORD_RE.finditer(text)})
    if words:
        hits.append("German words: " + ", ".join(words[:8]) + ("..." if len(words) > 8 else ""))
    return hits


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _iter_added_lines(diff_text: str) -> Iterable[tuple[str, int, str]]:
    """Yield (path, line_number, text) for added lines in a unified diff."""
    path = ""
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            path = raw[6:]
            continue
        if raw.startswith("+++ /dev/null"):
            path = ""
            continue
        hunk = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if hunk:
            new_line = int(hunk.group(1))
            continue
        if path and raw.startswith("+") and not raw.startswith("+++"):
            yield path, new_line, raw[1:]
            new_line += 1
        elif path and raw.startswith("-") and not raw.startswith("---"):
            continue
        elif path and raw.startswith(" "):
            new_line += 1


def check_diff(base: str, head: str, cwd: Path) -> list[str]:
    diff = _git(["diff", "--unified=0", "--no-color", "--no-ext-diff", "--diff-filter=ACMR", f"{base}...{head}"], cwd)
    findings: list[str] = []
    for path, line_no, text in _iter_added_lines(diff):
        if path in SKIP_PATHS or Path(path).suffix.lower() in SKIP_SUFFIXES:
            continue
        reasons = find_german(text)
        if reasons:
            findings.append(f"{path}:{line_no}: {'; '.join(reasons)}: {text.strip()[:160]}")
    return findings


def check_commits(base: str, head: str, cwd: Path) -> list[str]:
    # %x1e separates records; %x1f separates sha/subject/body.
    out = _git(["log", "--format=%H%x1f%s%x1f%b%x1e", f"{base}..{head}"], cwd)
    findings: list[str] = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record.strip():
            continue
        parts = record.split("\x1f")
        sha = parts[0].strip()
        subject = parts[1].strip() if len(parts) > 1 else ""
        body = parts[2].strip() if len(parts) > 2 else ""
        reasons = find_german(subject + "\n" + body)
        if reasons:
            findings.append(f"commit {sha[:10]}: {'; '.join(reasons)}: {subject[:160]}")
    return findings


def check_text(text: str, label: str) -> list[str]:
    reasons = find_german(text)
    return [f"{label}: {'; '.join(reasons)}: {text.strip()[:160]}"] if reasons else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main", help="base revision (default: origin/main)")
    parser.add_argument("--head", default="HEAD", help="head revision (default: HEAD)")
    parser.add_argument("--repo", default=".", help="repository root")
    parser.add_argument("--text", action="append", default=[], help="extra text to check (e.g. PR title/body)")
    parser.add_argument("--text-label", default="PR text", help="label used in findings for --text")
    parser.add_argument("--no-commits", action="store_true", help="skip commit message scan")
    args = parser.parse_args(argv)

    cwd = Path(args.repo).resolve()
    findings: list[str] = []
    findings.extend(check_diff(args.base, args.head, cwd))
    if not args.no_commits:
        findings.extend(check_commits(args.base, args.head, cwd))
    for text in args.text:
        findings.extend(check_text(text, args.text_label))

    if findings:
        print("Language check failed: repository content and commit messages must be English.", file=sys.stderr)
        for item in findings:
            print(f"{item}", file=sys.stderr)
        print(f"{len(findings)} finding(s). Fix the wording or ask a reviewer to reword the commit message.", file=sys.stderr)
        return 1
    print("Language check passed: no German text added.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
