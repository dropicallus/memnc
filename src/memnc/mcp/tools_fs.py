"""Filesystem tool implementations (plain functions, easy to unit-test)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..fsutil import atomic_write, list_tree, safe_path


def _ok(**kwargs: Any) -> str:
    return json.dumps({"ok": True, **kwargs})


def _error(exc: Exception) -> str:
    return json.dumps({"ok": False, "error": str(exc)})


READ_DEFAULT_LIMIT = 4_000
READ_MAX_LIMIT = 60_000
READ_MAX_OFFSET = 5_000_000

# Tool results are capped again on the way into the transcript
# (``agent.MAX_TOOL_OUTPUT_CHARS``). A tool that emits ``cap + 1`` characters is
# cut mid-JSON and the model sees invalid JSON, which it reads as "empty". Keep
# every tool result below that cap, so truncation is always *reported* in valid
# JSON instead of happening silently in the transport.
RESULT_CHAR_BUDGET = 5_200


def read_file(
    root: Path,
    path: str,
    max_bytes: int = 200_000,
    offset: int = 0,
    limit: int = READ_DEFAULT_LIMIT,
) -> str:
    """Read a window of a text file, by character offset.

    Paging exists because a single 60 KB file blows a 16k context. The result
    names ``next_offset`` so the model can continue instead of giving up on a
    file it only saw the head of.
    """
    try:
        target = safe_path(root, path)
        offset = max(0, min(int(offset), READ_MAX_OFFSET))
        limit = max(1, min(int(limit), READ_MAX_LIMIT))
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            window = handle.read(offset + limit + 1)
        content = window[offset : offset + limit]
        more = len(window) > offset + limit
        return _ok(
            path=path,
            content=content,
            offset=offset,
            bytes=len(content.encode("utf-8")),
            truncated=more,
            next_offset=offset + len(content) if more else None,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


def write_file(root: Path, path: str, content: str) -> str:
    try:
        target = safe_path(root, path)
        atomic_write(target, content)
        return _ok(path=path, bytes=len(content.encode("utf-8")))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


def list_dir(root: Path, path: str = ".", depth: int = 2) -> str:
    try:
        root = Path(root).resolve()
        base = safe_path(root, path)
        if base.is_file():
            return _ok(path=path, files=[path])
        if not base.exists():
            raise FileNotFoundError(f"no such directory: {path}")
        if not base.is_dir():
            raise NotADirectoryError(f"not a directory: {path}")
        # Walk from the requested directory, not from the workspace root: depth
        # is relative to what the caller asked for, and the entry cap applies to
        # that subtree. Walking the root made ``list_dir("src/memnc")`` return an
        # empty list (depth 2 from root never reaches files inside src/memnc, and
        # the global 200-entry cap could be spent on unrelated top-level files
        # before src/ was even visited) — agents concluded the package did not
        # exist and asked the human instead of coding.
        entries = list_tree(base, depth=max(1, min(depth, 6)), max_entries=5000)
        prefix = "" if Path(path).as_posix() in (".", "") else str(Path(path).as_posix()).strip("/") + "/"
        entries = [prefix + entry for entry in entries]
        total = len(entries)
        # Fill the budget instead of cutting at a fixed entry count: the model
        # must never receive JSON that the transcript cap then cuts in half.
        kept: list[str] = []
        used = len(prefix) + 120
        for entry in entries:
            cost = len(json.dumps(entry)) + 3
            if used + cost > RESULT_CHAR_BUDGET:
                break
            kept.append(entry)
            used += cost
        return _ok(
            path=path,
            files=kept,
            count=total,
            truncated=len(kept) < total,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# Contribution limits for search_text. The worker container is capped (1 GiB for
# the planner) and the workspace is a container bind-mount that may contain tens
# of GB of model weights; reading every file whole to grep it OOM-killed the MCP
# subprocess mid-call, which surfaced as an unexplained "Connection closed".
SEARCH_SKIP_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    "ai_models",
}
SEARCH_MAX_FILE_BYTES = 1_000_000
SEARCH_MAX_TOTAL_BYTES = 64_000_000
SEARCH_MAX_FILES = 5000


def _fit_matches(matches: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Trim matches to the transcript budget; report the cut in valid JSON."""
    kept: list[dict[str, Any]] = []
    used = 120
    for match in matches:
        cost = len(json.dumps(match)) + 3
        if used + cost > RESULT_CHAR_BUDGET:
            return kept, True
        kept.append(match)
        used += cost
    return kept, len(kept) < len(matches)


def search_text(
    root: Path,
    pattern: str,
    glob: str = "**/*",
    max_results: int = 100,
) -> str:
    try:
        root = Path(root).resolve()
        regex = re.compile(pattern)
        matches: list[dict[str, Any]] = []
        scanned = 0
        total_bytes = 0
        skipped_large = 0
        glob_path = Path(glob)
        if glob_path.is_absolute() or ".." in glob_path.parts:
            raise ValueError("glob must be relative and stay inside the workspace")
        for file_path in root.glob(glob):
            try:
                if not file_path.is_file() or file_path.is_symlink():
                    continue
            except OSError:
                continue
            if SEARCH_SKIP_DIRS.intersection(file_path.parts):
                continue
            try:
                if not file_path.resolve().is_relative_to(root):
                    continue  # e.g. a symlinked parent escaped the root
                size = file_path.stat().st_size
            except OSError:
                continue
            scanned += 1
            if scanned > SEARCH_MAX_FILES or total_bytes > SEARCH_MAX_TOTAL_BYTES:
                break
            if size > SEARCH_MAX_FILE_BYTES:
                skipped_large += 1
                continue
            total_bytes += size
            try:
                # Stream lines instead of read_text().splitlines(): a single
                # huge line would otherwise double the file's size in RAM.
                with file_path.open("r", encoding="utf-8", errors="ignore") as handle:
                    for number, line in enumerate(handle, start=1):
                        if regex.search(line):
                            matches.append(
                                {
                                    "file": str(file_path.relative_to(root)),
                                    "line": number,
                                    "text": line.rstrip("\n")[:400],
                                }
                            )
                            if len(matches) >= max_results:
                                kept, cut = _fit_matches(matches)
                                return _ok(
                                    matches=kept, count=len(matches), truncated=cut or True
                                )
            except OSError:
                continue
        kept, cut = _fit_matches(matches)
        return _ok(
            matches=kept,
            count=len(matches),
            truncated=cut,
            scanned_files=scanned,
            skipped_large_files=skipped_large,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
