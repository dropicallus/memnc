"""Filesystem tool implementations (plain functions, easy to unit-test)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..fsutil import atomic_write, list_tree, read_text_limited, safe_path


def _ok(**kwargs: Any) -> str:
    return json.dumps({"ok": True, **kwargs})


def _error(exc: Exception) -> str:
    return json.dumps({"ok": False, "error": str(exc)})


def read_file(root: Path, path: str, max_bytes: int = 200_000) -> str:
    try:
        target = safe_path(root, path)
        content, truncated = read_text_limited(target, max_bytes)
        return _ok(path=path, content=content, truncated=truncated)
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
        base = safe_path(root, path)
        root = Path(root).resolve()
        if base.is_file():
            return _ok(path=path, files=[path])
        entries = list_tree(root, depth=max(1, min(depth, 6)))
        prefix = "" if path in (".", "") else str(Path(path).as_posix()).strip("/") + "/"
        if prefix:
            entries = [entry for entry in entries if entry.startswith(prefix)]
        return _ok(path=path, files=entries[:300])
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
                                return _ok(matches=matches, truncated=True)
            except OSError:
                continue
        return _ok(
            matches=matches,
            truncated=False,
            scanned_files=scanned,
            skipped_large_files=skipped_large,
        )
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
