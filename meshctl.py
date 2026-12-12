#!/usr/bin/env python3
"""meshctl: small operator CLI for mesh tooling.

Subcommands:
  version        print the meshctl version placeholder
  harness-smoke  run one fixed prompt through a coder harness in a
                 throwaway workspace and print a single JSON result

harness-smoke is the isolation probe: it measures a harness (inproc, pi,
...) without the worker, so harnesses can be compared on the same prompt.
It calls the harness exactly once -- there is no second execution path.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import tempfile
import time
from pathlib import Path

MESHCTL_VERSION = "0.1.0"

SMOKE_PROMPT = "Create hello.py that prints hello, run it, report the output"


def _extract_tool_steps(result: object) -> int:
    """Read the tool-step count from a harness result, defensively.

    Accepts attribute or mapping access; defaults to 0 when absent.
    """
    for attr in ("tool_steps", "tool_events"):
        value = getattr(result, attr, None)
        if isinstance(value, int):
            return value
    if isinstance(result, dict):
        for key in ("tool_steps", "tool_events"):
            value = result.get(key)
            if isinstance(value, int):
                return value
    return 0


def _extract_error(result: object) -> str | None:
    """Read the error field from a harness result, defensively."""
    value = getattr(result, "error", None)
    if value is None and isinstance(result, dict):
        value = result.get("error")
    if value is None:
        return None
    return str(value)


def _extract_ok(result: object) -> bool:
    """Read the ok flag from a harness result, defensively."""
    value = getattr(result, "ok", None)
    if value is None and isinstance(result, dict):
        value = result.get("ok")
    return bool(value)


def _build_harness(name: str, model: str):
    """Instantiate a registered harness by name.

    Mirrors the worker's resolution for the in-proc harness: it requires a
    backend, so we build one from the ambient settings before calling
    ``get_harness`` (same special-case as ``memnc.cli`` and
    ``memnc.harnesses.__main__``). Every other harness takes just the
    model tag.
    """
    from memnc.harnesses import get_harness

    if name == "inproc":
        from memnc.backends import make_backend
        from memnc.config import get_settings

        settings = get_settings()
        if model and model != "default":
            settings.model_coder = model
        return get_harness("inproc", model=model, backend=make_backend(settings))
    return get_harness(name, model=model)


def _invoke_harness_once(harness: object, prompt: str, workspace: Path, timeout: int) -> object:
    """Invoke the harness exactly once and return its result.

    The Harness protocol (``memnc.harnesses.Harness``) defines a single
    async method, ``run(prompt, workspace, timeout_s=...)``; that is the
    only execution path for real harnesses. ``execute`` is preferred when
    present solely because some test doubles in this repo expose it under
    that name. Either way this function makes exactly one call: no retry,
    no second execution path.
    """
    if hasattr(harness, "execute"):
        call = harness.execute(prompt, workspace, timeout_s=timeout)
    else:
        call = harness.run(prompt, workspace, timeout_s=timeout)
    if inspect.isawaitable(call):
        call = asyncio.wait_for(call, timeout=timeout)
        return asyncio.run(call)
    return call


def run_harness_smoke(harness_name: str, model: str, timeout: int) -> dict:
    """Run one fixed prompt through ``harness_name`` in a temp workspace.

    Returns the JSON-serializable report dict (keys: harness, model, ok,
    tool_steps, duration_s, error). Never raises: exceptions and timeouts
    are captured into ``ok=false`` / ``error``.
    """
    report: dict = {
        "harness": harness_name,
        "model": model,
        "ok": False,
        "tool_steps": 0,
        "duration_s": 0.0,
        "error": None,
    }
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="meshctl-smoke-") as tmpdir:
            workspace = Path(tmpdir)
            harness = _build_harness(harness_name, model)
            result = _invoke_harness_once(harness, SMOKE_PROMPT, workspace, timeout)
        report["ok"] = _extract_ok(result)
        report["tool_steps"] = _extract_tool_steps(result)
        report["error"] = _extract_error(result)
    except Exception as exc:  # noqa: BLE001 -- smoke probe must always report
        report["ok"] = False
        report["tool_steps"] = 0
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        report["duration_s"] = round(time.monotonic() - started, 3)
    return report


def cmd_version(args: argparse.Namespace) -> int:
    print(f"meshctl {MESHCTL_VERSION}")
    return 0


def cmd_harness_smoke(args: argparse.Namespace) -> int:
    report = run_harness_smoke(args.harness, args.model, args.timeout)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


def cmd_consolidate(args: argparse.Namespace) -> int:
    """Consolidate a batch of finished worktree runs into one review artifact."""
    from memnc.orchestrator import consolidate_batch

    runs = json.loads(Path(args.runs).read_text())
    result = consolidate_batch(runs, out_dir=args.out_dir, dry_run=args.dry_run)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meshctl", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="print the meshctl version").set_defaults(
        func=cmd_version
    )

    smoke = sub.add_parser(
        "harness-smoke",
        help="run one fixed prompt through a harness in a throwaway workspace",
    )
    smoke.add_argument("--harness", required=True, help="registered harness name")
    smoke.add_argument("--model", default="default", help="model name passed to the harness")
    smoke.add_argument("--timeout", type=int, default=120, help="timeout in seconds")
    smoke.set_defaults(func=cmd_harness_smoke)

    consolid = sub.add_parser(
        "consolidate",
        help="consolidate a batch of finished worktree runs into one review artifact",
    )
    consolid.add_argument("--runs", required=True,
                          help="path to a JSON file with a list of run records")
    consolid.add_argument("--out-dir", default=None,
                          help="output directory (default reports/consolidation/)")
    consolid.add_argument("--dry-run", action="store_true",
                          help="compute the summary without writing artifacts")
    consolid.set_defaults(func=cmd_consolidate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())