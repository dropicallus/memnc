"""Research harness: runs an experiment command without an LLM or worktree.

The prompt is either the JSON serialization of an ``ExperimentSpec`` or a
plain shell command. Every run gets its own directory ``runs/<run_id>/`` under
the workspace (the project checkout), with ``stdout.log`` and ``result.json``
(the serialized ``ExperimentOutput``) as the durable result. The caller can
read ``result.json`` back to fill TaskSnapshot.experiment_result.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from pydantic import ValidationError

from ..schema import ExperimentOutput, ExperimentSpec
from . import HarnessCaps, HarnessResult, register


def _git_commit(workspace: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _inside(run_dir: Path, rel: str) -> Path | None:
    """Resolve ``rel`` under ``run_dir``; None if it escapes the run dir."""
    target = (run_dir / rel).resolve()
    if not target.is_relative_to(run_dir.resolve()):
        return None
    return target


def _read_metrics(run_dir: Path) -> tuple[dict[str, float], str | None]:
    path = run_dir / "metrics.json"
    if not path.exists():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, "invalid metrics.json"
    if not isinstance(data, dict):
        return {}, "invalid metrics.json"
    return {
        str(key): float(value)
        for key, value in data.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }, None


def _parse_spec(prompt: str) -> tuple[ExperimentSpec | None, str | None]:
    try:
        data = json.loads(prompt)
    except ValueError:
        return ExperimentSpec(command=prompt), None
    if not isinstance(data, dict):
        return ExperimentSpec(command=prompt), None
    try:
        return ExperimentSpec.model_validate(data), None
    except ValidationError as exc:
        return None, f"invalid experiment spec: {exc.error_count()} error(s)"


@register
class ResearchHarness:
    name = "research"

    def capabilities(self) -> HarnessCaps:
        return HarnessCaps(
            native_tools=False,
            external_process=True,
            structured_output=True,
        )

    async def run(
        self, prompt: str, workspace: Path, *, timeout_s: int = 600
    ) -> HarnessResult:
        workspace = Path(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        run_id = uuid.uuid4().hex[:12]
        run_dir = workspace / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        result_path = run_dir / "result.json"
        stdout_path = run_dir / "stdout.log"
        rel_result = f"runs/{run_id}/result.json"
        rel_stdout = f"runs/{run_id}/stdout.log"

        spec, spec_error = _parse_spec(prompt)
        started = time.monotonic()
        stdout = ""
        exit_code: int | None = None
        error: str | None = spec_error
        artifacts: list[str] = []
        metrics: dict[str, float] = {}
        timed_out = False

        if spec is not None and not spec.command.strip():
            error = "empty command"

        if spec is not None and not error:
            env = os.environ.copy()
            env.update(
                {
                    "MEMNC_RUN_ID": run_id,
                    "MEMNC_PROJECT": spec.project,
                    "MEMNC_WORKSPACE": str(workspace.resolve()),
                    "MEMNC_RESULT": str(result_path.resolve()),
                }
            )
            if spec.seed is not None:
                env["MEMNC_SEED"] = str(spec.seed)
            limit = spec.timeout_s or timeout_s
            proc = await asyncio.create_subprocess_exec(
                "/bin/bash",
                "-c",
                spec.command,
                cwd=run_dir,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                raw_stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=limit)
            except TimeoutError:
                timed_out = True
                proc.kill()
                raw_stdout, _ = await proc.communicate()
            stdout = raw_stdout.decode("utf-8", errors="replace")
            exit_code = proc.returncode

            errors: list[str] = []
            if timed_out:
                errors.append("timeout")
            elif exit_code != 0:
                errors.append(f"exit code {exit_code}")
            missing: list[str] = []
            for rel in spec.expected_outputs:
                target = _inside(run_dir, rel)
                if target is None or not target.exists():
                    missing.append(rel)
                else:
                    artifacts.append(rel)
            if missing:
                errors.append("missing expected outputs: " + ", ".join(missing))
            metrics, metrics_error = _read_metrics(run_dir)
            if metrics_error:
                errors.append(metrics_error)
            error = "; ".join(errors) or None
            ok = error is None
        elif spec is not None:
            ok = False
            # No command was started; still compute missing outputs for a
            # consistent result shape.
            missing = [
                rel
                for rel in spec.expected_outputs
                if not ((target := _inside(run_dir, rel)) is not None and target.exists())
            ]
            if missing:
                error = f"{error}; missing expected outputs: {', '.join(missing)}"
        else:
            ok = False

        output = ExperimentOutput(
            ok=ok,
            exit_code=exit_code,
            command=spec.command if spec is not None else prompt,
            project=spec.project if spec is not None else "",
            run_id=run_id,
            seed=spec.seed if spec is not None else None,
            duration_s=round(time.monotonic() - started, 3),
            gpu=os.environ.get("MEMNC_GPU", ""),
            metrics=metrics,
            artifacts=artifacts,
            result_path=rel_result,
            stdout_path=rel_stdout,
            git_commit=_git_commit(workspace),
            error=error,
        )
        result_text = output.model_dump_json(indent=2)
        stdout_path.write_text(stdout, encoding="utf-8")
        result_path.write_text(result_text + "\n", encoding="utf-8")

        summary = (
            f"experiment {run_id}: ok"
            if output.ok
            else f"experiment {run_id}: {output.error or 'failed'}"
        )
        return HarnessResult(
            ok=output.ok,
            summary=summary,
            exit_code=output.exit_code,
            error=output.error,
            transcript_path=str(stdout_path),
            files={
                str(stdout_path): stdout,
                str(result_path): result_text + "\n",
            },
        )
