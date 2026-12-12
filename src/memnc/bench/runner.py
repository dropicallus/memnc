"""Bench runner: 3-arm swarm-vs-single benchmark (roadmap 14.15.9, stage 2).

Arms (per benchmark design, committed in roadmap 14.15.9):
  A) single shot  — coder model, one chance, no plan, no critique.
  B) self-reflect — coder model plus up to 3 self-reflection rounds
                    (same model critiques its own output and revises).
  C) mesh         — planner -> coder -> critic loop (max 3 revisions),
                    mirroring the production FSM role set.
  D) adversarial  — planner -> coder -> adversarial critic (max 2 revisions);
                    the critic may only approve after a concrete counterexample
                    attempt (design: docs/roadmap.md, D1).
  P) pheromone-routed — per attempt route_strategy() picks the edge over the
                    seeded pheromone field, runs that edge's arm path, and
                    folds the per-attempt checker verdict back into the field;
                    escalation follows the A -> B -> C floor (14.15.10).

The deterministic bench checkers are NEVER shown to the models and never
terminate a loop early: the benchmark measures what the pipeline achieves on
its own; the checker only scores the final workspace once (checker leakage
would turn arm C into "arm A plus an oracle").

Reps are seeded via a fixed temperature ladder (deterministic, no RNG);
the prompt is identical across reps, only sampling temperature varies.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from memnc.bench import BenchTask, load_tasks, verify_task
from memnc.config import Settings
from memnc.pheromone import (
    ESCALATION_CHAIN,
    PheromoneEntry,
    edge_key,
    route_strategy,
    seed_entries,
)
from memnc.roles import PROMPT_VERSION, Role, build_user_prompt

log = logging.getLogger(__name__)

MAX_REVISIONS = 3
REFLECTION_ROUNDS = 3
# Seeded temperature ladder: one entry per rep, identical across arms.
# Stage 3a: extended beyond 5 entries so the ladder supports at least 5 reps
# per task per arm (and reps beyond the ladder stay deterministic via modulo).
# Only the sampling temperature varies across reps; prompts stay byte-identical.
REP_TEMPERATURES = (0.0, 0.2, 0.4, 0.6, 0.8, 0.1, 0.3, 0.5)

# Stage 3a: minimum supported rep count per (task, arm). build_suite refuses
# to silently produce fewer reps than requested.
MIN_REPS = 5

# Stage 3a: inference timeout for the bench engine. The mesh-wide default
# (Settings.inference_timeout_s = 180s) is too short for hard-tier 32b runs,
# which can take several minutes per completion; the bench raises it to 900s
# by default and lets --timeout / MEMNC_BENCH_TIMEOUT_S override it.
DEFAULT_INFERENCE_TIMEOUT_S = 900.0
BENCH_TIMEOUT_ENV = "MEMNC_BENCH_TIMEOUT_S"


def rep_temperature(rep: int) -> float:
    """Deterministic sampling temperature for a rep index (no RNG)."""
    return REP_TEMPERATURES[rep % len(REP_TEMPERATURES)]


def resolve_inference_timeout(cli_timeout: float | None = None) -> float:
    """Resolve the bench inference timeout: --timeout wins, then the env var,
    then DEFAULT_INFERENCE_TIMEOUT_S."""
    if cli_timeout is not None and cli_timeout > 0:
        return float(cli_timeout)
    raw = os.environ.get(BENCH_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            log.warning("ignoring invalid %s=%r", BENCH_TIMEOUT_ENV, raw)
        else:
            if value > 0:
                return value
            log.warning("ignoring non-positive %s=%r", BENCH_TIMEOUT_ENV, raw)
    return DEFAULT_INFERENCE_TIMEOUT_S

ARMS = ("A", "B", "C", "D", "P")
ARM_NAMES = {
    "A": "single-shot",
    "B": "self-reflect",
    "C": "mesh",
    "D": "adversarial-mesh",
    "P": "pheromone-routed",
}

# Arm P: max routed attempts per (task, rep); each attempt routes over the
# pheromone field, runs the chosen edge's arm path, and deposits the verdict.
PH_ARM_ATTEMPTS = 3

# Arm D1 (adversarial critic): max 2 rounds to bound cost.
ADVERSARIAL_REVISIONS = 2

# The critic MUST try to break the code before opining (Ultracode adversarial
# review + poetry deviate step): an approval without a concrete counterexample
# attempt or an explicit tried-list is the polite-agreement failure mode and is
# rejected as a critique (see adversarial_verdict_is_evidenced).
ADVERSARIAL_CRITIC_PROMPT = (
    "You are an ADVERSARIAL reviewer. Your job is to BREAK the implementation, "
    "not to opine on it. Before any verdict you MUST attempt refutation: find a "
    "concrete counterexample (specific input, edge case, or line that breaks "
    "the code) OR list explicitly what you tried and why it does not break "
    '("tried": ["..."]). Reply with ONLY a JSON object: {"approved": true|false, '
    '"counterexample": "..." or null, "tried": ["..."], "issues": ["..."]}. '
    "An approval WITHOUT a counterexample attempt or tried-list is invalid. "
    "No prose, no markdown fences."
)


def adversarial_verdict_is_evidenced(data: dict[str, Any]) -> bool:
    """True when an adversarial approval carries actual refutation evidence.

    A bare ``approved: true`` with no counterexample and no tried-list is the
    polite-agreement failure mode; it is rejected as a critique so the loop
    forces the critic to actually attempt a break.
    """
    has_counterexample = bool(str(data.get("counterexample") or "").strip())
    tried = data.get("tried") or []
    has_tried = isinstance(tried, list) and any(str(t).strip() for t in tried)
    return has_counterexample or has_tried


def normalize_adversarial_verdict(data: dict[str, Any]) -> dict[str, Any]:
    """Enforce the evidence contract: unevidenced approval becomes a rejection."""
    if data.get("approved") and not adversarial_verdict_is_evidenced(data):
        out = dict(data)
        out["approved"] = False
        issues = list(out.get("issues") or [])
        issues.append("approval without counterexample attempt (evidence contract)")
        out["issues"] = issues
        return out
    return data


CODER_SELF_CRITIQUE_PROMPT = (
    "You are reviewing your OWN implementation against the task. "
    "Do not rewrite code yet. Identify concrete defects by inspecting the "
    "files you produced (mentally execute them). Reply with ONLY a JSON "
    'object: {"approved": true|false, "issues": ["..."]}. '
    "Approve only if the implementation is correct and complete. "
    "No prose, no markdown fences."
)


# --------------------------------------------------------------------------
# Output parsing (tolerant: models add fences / prose despite instructions)
# --------------------------------------------------------------------------


def extract_json(text: str) -> dict[str, Any] | None:
    """Return the first JSON object found in ``text`` or None."""
    if not text:
        return None
    candidates: list[str] = []
    stripped = text.strip()
    if stripped.startswith("```"):
        body = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        if body.rstrip().endswith("```"):
            body = body.rstrip()[:-3]
        candidates.append(body)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    candidates.append(text)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _files_from_payload(data: dict[str, Any] | None) -> dict[str, str]:
    """Extract {relative path: content} from a coder-style payload."""
    files: dict[str, str] = {}
    if not data:
        return files
    for item in data.get("files") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        content = item.get("content")
        if path and isinstance(content, str):
            files[path] = content
    return files


# --------------------------------------------------------------------------
# Result records
# --------------------------------------------------------------------------


@dataclass
class RunResult:
    run_id: str
    arm: str
    task_id: str
    tier: str
    rep: int
    success: bool = False
    issues: list[str] = field(default_factory=list)
    llm_calls: int = 0
    revisions: int = 0
    elapsed_s: float = 0.0
    output_files: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    prompt_version: str = PROMPT_VERSION
    error: str = ""
    # Arm P only: the edge chosen for each routed attempt, in order.
    routed_edges: list[str] = field(default_factory=list)
    # Final coder files, recorded ONLY when the engine was built with
    # record_solutions=True (keeps ordinary JSONL rows lean). Needed as
    # chosen/rejected payloads for the DPO pair generator (memnc.bench.dpo).
    solutions: dict[str, str] | None = None


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------


class BenchEngine:
    """Executes bench tasks under one of the three arms, fully inproc."""

    def __init__(
        self,
        settings: Settings | None = None,
        record_solutions: bool = False,
        model_override: str = "",
        inference_timeout_s: float | None = None,
    ):
        self.settings = settings or Settings()
        # Stage 3a: hard-tier 32b runs need a much longer inference timeout
        # than the mesh-wide default; override per bench engine (never via a
        # shared Settings mutation).
        if inference_timeout_s is not None and inference_timeout_s > 0:
            self.settings = self.settings.model_copy(
                update={"inference_timeout_s": float(inference_timeout_s)}
            )
        self.record_solutions = record_solutions
        # Forces one model for every role (planner/coder/critic/self-critique);
        # empty means per-role settings.model_for(role) (default behaviour).
        self.model_override = model_override
        # Pheromone field for arm P, seeded lazily from the measured full run.
        self._phero_field: dict[str, PheromoneEntry] | None = None
        from memnc.backends import make_backend

        self.backend = make_backend(self.settings)

    async def close(self) -> None:
        await self.backend.close()

    async def _chat(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        temperature: float,
    ) -> tuple[dict[str, Any] | None, str, int, int]:
        """One chat turn. Returns (parsed payload, raw content, tok_in, tok_out)."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        result = await self.backend.chat(
            messages,
            tools=None,
            model=model,
            temperature=temperature,
            num_predict=self.settings.num_predict,
        )
        content = result.content
        usage = result.raw.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens") or result.raw.get("prompt_eval_count") or 0)
        tokens_out = int(usage.get("completion_tokens") or result.raw.get("eval_count") or 0)
        return extract_json(content), content, tokens_in, tokens_out

    def _model(self, role: Role) -> str:
        override = self.model_override.strip()
        if override:
            return override
        return self.settings.model_for(role)

    def effective_model_label(self) -> str:
        """Human-readable model name for the report header."""
        override = self.model_override.strip()
        if override:
            return override
        s = self.settings
        return (
            "per-role "
            f"(planner={s.model_for(Role.PLANNER)}, "
            f"coder={s.model_for(Role.CODER)}, critic={s.model_for(Role.CRITIC)})"
        )

    async def _coder_pass(
        self,
        task: BenchTask,
        temperature: float,
        extra_payload: dict[str, Any] | None = None,
    ) -> tuple[dict[str, str], int, int]:
        """One coder turn. Returns (files, tokens_in, tokens_out)."""
        payload: dict[str, Any] = {"task": task.prompt}
        if extra_payload:
            payload.update(extra_payload)
        from memnc.roles import SYSTEM_PROMPTS

        data, _raw, t_in, t_out = await self._chat(
            SYSTEM_PROMPTS[Role.CODER],
            build_user_prompt(Role.CODER, payload),
            self._model(Role.CODER),
            temperature,
        )
        return _files_from_payload(data), t_in, t_out

    async def run_task(
        self,
        task: BenchTask,
        arm: str,
        rep: int,
        workroot: Path,
    ) -> RunResult:
        """Run one (task, arm, rep) combination and verify the workspace."""
        assert arm in ARMS, f"unknown arm {arm!r}"
        temperature = rep_temperature(rep)
        run_id = f"{task.id}__{arm}{rep}"
        result = RunResult(run_id=run_id, arm=arm, task_id=task.id, tier=task.tier, rep=rep)
        workdir = workroot / run_id
        started = time.monotonic()
        files: dict[str, str] = {}
        try:
            if arm == "P":
                files = await self._run_pheromone_arm(task, temperature, result, workdir)
            else:
                files = await self._produce_files(task, arm, temperature, result, workdir)
        except Exception as exc:  # noqa: BLE001 - a failed arm run is a datapoint
            log.warning("bench run %s failed: %s", run_id, exc)
            result.error = f"{type(exc).__name__}: {exc}"
        if self.record_solutions and files:
            result.solutions = dict(files)
        result.elapsed_s = round(time.monotonic() - started, 2)
        issues = verify_task(task, workdir) if workdir.is_dir() else ["no workspace"]
        result.issues = issues
        result.success = not issues and not result.error
        return result

    async def _produce_files(
        self,
        task: BenchTask,
        arm: str,
        temperature: float,
        result: RunResult,
        workdir: Path,
    ) -> dict[str, str]:
        """Produce the final files for one fixed arm (A/B/C/D)."""
        assert arm in ("A", "B", "C", "D"), f"unknown arm {arm!r}"
        if arm == "A":
            files, t_in, t_out = await self._coder_pass(task, temperature)
            result.llm_calls = 1
            result.tokens_in += t_in
            result.tokens_out += t_out
            files = await self._apply_amendment(task, files, temperature, result)
            result.output_files = len(files)
            self._materialize(workdir, files)
        elif arm == "B":
            files, t_in, t_out = await self._coder_pass(task, temperature)
            result.llm_calls += 1
            result.tokens_in += t_in
            result.tokens_out += t_out
            files = await self._apply_amendment(task, files, temperature, result)
            result.output_files = len(files)
            self._materialize(workdir, files)
            for _round_no in range(1, REFLECTION_ROUNDS + 1):
                verdict, t_in, t_out = await self._self_critique(task, files, temperature)
                result.llm_calls += 1
                result.tokens_in += t_in
                result.tokens_out += t_out
                if verdict.get("approved"):
                    break
                files, t_in, t_out = await self._coder_pass(
                    task,
                    temperature,
                    extra_payload={
                        "context": "SELF-CRITIQUE to address: "
                        + json.dumps(verdict.get("issues", []))
                    },
                )
                result.llm_calls += 1
                result.tokens_in += t_in
                result.tokens_out += t_out
                result.revisions += 1
                result.output_files = len(files)
                self._materialize(workdir, files)
        elif arm == "C":
            files = await self._run_mesh_arm(task, temperature, result)
            self._materialize(workdir, files)
        else:  # arm == "D"
            files = await self._run_adversarial_arm(task, temperature, result)
            self._materialize(workdir, files)
        return files

    async def _run_pheromone_arm(
        self,
        task: BenchTask,
        temperature: float,
        result: RunResult,
        workdir: Path,
    ) -> dict[str, str]:
        """Arm P: pheromone-routed strategy selection over the rescue chain.

        Each attempt asks route_strategy() over the seeded field (SEED_RUN,
        the hard-tier full run), runs the chosen edge's arm path,
        and folds the per-attempt verdict back into the field. The checker
        verdicts gate ONLY arm escalation (the A -> B -> C rescue floor),
        never the inner revision loops — same leakage boundary as the other
        arms; the chosen arm's inner loops never see the checker.
        """
        if self._phero_field is None:
            self._phero_field = seed_entries()
        field = self._phero_field
        failed: str | None = None
        files: dict[str, str] = {}
        for _attempt in range(PH_ARM_ATTEMPTS):
            edge = route_strategy(field, task.id, failed_edge=failed)
            result.routed_edges.append(edge)
            t_in0, t_out0 = result.tokens_in, result.tokens_out
            outcome = "failure"
            try:
                files = await self._produce_files(task, edge, temperature, result, workdir)
                self._materialize(workdir, files)
                outcome = "success" if not verify_task(task, workdir) else "failure"
            except Exception as exc:  # noqa: BLE001 - a failed attempt is a datapoint
                log.warning("bench arm-P attempt %s/%s failed: %s", task.id, edge, exc)
            spent = (result.tokens_in - t_in0) + (result.tokens_out - t_out0)
            field[edge_key(task.id, edge)].deposit(outcome, spent)
            if outcome == "success":
                return files
            if edge in ESCALATION_CHAIN and edge != ESCALATION_CHAIN[-1]:
                failed = edge
                continue
            break
        return files

    async def _self_critique(
        self,
        task: BenchTask,
        files: dict[str, str],
        temperature: float,
    ) -> tuple[dict[str, Any], int, int]:
        """Coder model critiques its own output (arm B reflection round)."""

        listing = "\n\n".join(f"--- {p} ---\n{c}" for p, c in files.items())
        payload = {
            "task": task.prompt,
            "code": {"summary": "self-review", "files": self._file_entries(files)},
        }
        user = build_user_prompt(Role.CRITIC, payload) + "\n\nYOUR OUTPUT FILES:\n" + listing
        data, _raw, t_in, t_out = await self._chat(
            CODER_SELF_CRITIQUE_PROMPT, user, self._model(Role.CODER), temperature
        )
        if data is None:
            data = {"approved": False, "issues": ["unparseable critique output"]}
        return data, t_in, t_out

    async def _apply_amendment(
        self,
        task: BenchTask,
        files: dict[str, str],
        temperature: float,
        result: RunResult,
    ) -> dict[str, str]:
        """Sync tier: deliver the environment update after the first pass.

        SyncMind out-of-sync simulation: the spec changed while the agent
        worked. One extra coder turn with the amendment as context; the
        checker (run later) verifies the AMENDED spec only.
        """
        if not task.amendment:
            return files
        amended, t_in, t_out = await self._coder_pass(
            task,
            temperature,
            extra_payload={
                "context": "ENVIRONMENT UPDATE: the requirements changed "
                "after your first version. New requirement: " + task.amendment
            },
        )
        result.llm_calls += 1
        result.tokens_in += t_in
        result.tokens_out += t_out
        return amended if amended else files

    async def _run_mesh_arm(
        self,
        task: BenchTask,
        temperature: float,
        result: RunResult,
    ) -> dict[str, str]:
        """Arm C: planner -> coder -> critic loop, mirroring the FSM."""
        from memnc.roles import SYSTEM_PROMPTS

        # 1) planner
        plan_data, _raw, t_in, t_out = await self._chat(
            SYSTEM_PROMPTS[Role.PLANNER],
            build_user_prompt(Role.PLANNER, {"task": task.prompt}),
            self._model(Role.PLANNER),
            temperature,
        )
        result.llm_calls += 1
        result.tokens_in += t_in
        result.tokens_out += t_out
        plan = plan_data if isinstance(plan_data, dict) else None

        # 2) coder first pass (with plan as context)
        files, t_in, t_out = await self._coder_pass(
            task, temperature, extra_payload={"plan": plan} if plan else None
        )
        result.llm_calls += 1
        result.tokens_in += t_in
        result.tokens_out += t_out
        files = await self._apply_amendment(task, files, temperature, result)
        result.output_files = len(files)

        # 3) critic loop (max MAX_REVISIONS revisions, first approval wins)
        for revision in range(1, MAX_REVISIONS + 1):
            critique, t_in, t_out = await self._critic_call(task, plan, files, temperature)
            result.llm_calls += 1
            result.tokens_in += t_in
            result.tokens_out += t_out
            if critique.get("approved"):
                break
            revised, t_in, t_out = await self._coder_pass(
                task,
                temperature,
                extra_payload={
                    "plan": plan,
                    "code": {"summary": "revision", "files": self._file_entries(files)},
                    "critique": critique,
                    "revisions": revision,
                },
            )
            result.llm_calls += 1
            result.tokens_in += t_in
            result.tokens_out += t_out
            result.revisions += 1
            if revised:
                files = revised
                result.output_files = len(files)
        return files

    async def _run_adversarial_arm(
        self,
        task: BenchTask,
        temperature: float,
        result: RunResult,
    ) -> dict[str, str]:
        """Arm D1: planner -> coder -> ADVERSARIAL critic, max 2 revisions.

        Only the critic contract differs from arm C: an approval without a
        counterexample attempt or tried-list is rejected as a critique
        (polite-agreement guard), and the loop is capped at 2 revisions.
        """
        from memnc.roles import SYSTEM_PROMPTS

        # 1) planner (same as arm C)
        plan_data, _raw, t_in, t_out = await self._chat(
            SYSTEM_PROMPTS[Role.PLANNER],
            build_user_prompt(Role.PLANNER, {"task": task.prompt}),
            self._model(Role.PLANNER),
            temperature,
        )
        result.llm_calls += 1
        result.tokens_in += t_in
        result.tokens_out += t_out
        plan = plan_data if isinstance(plan_data, dict) else None

        # 2) coder first pass
        files, t_in, t_out = await self._coder_pass(
            task, temperature, extra_payload={"plan": plan} if plan else None
        )
        result.llm_calls += 1
        result.tokens_in += t_in
        result.tokens_out += t_out
        files = await self._apply_amendment(task, files, temperature, result)
        result.output_files = len(files)

        # 3) adversarial critic loop (max ADVERSARIAL_REVISIONS)
        for revision in range(1, ADVERSARIAL_REVISIONS + 1):
            critique, t_in, t_out = await self._adversarial_critic_call(
                task, plan, files, temperature
            )
            result.llm_calls += 1
            result.tokens_in += t_in
            result.tokens_out += t_out
            critique = normalize_adversarial_verdict(critique)
            if critique.get("approved"):
                break
            revised, t_in, t_out = await self._coder_pass(
                task,
                temperature,
                extra_payload={
                    "plan": plan,
                    "code": {"summary": "revision", "files": self._file_entries(files)},
                    "critique": critique,
                    "revisions": revision,
                },
            )
            result.llm_calls += 1
            result.tokens_in += t_in
            result.tokens_out += t_out
            result.revisions += 1
            if revised:
                files = revised
                result.output_files = len(files)
        return files

    async def _adversarial_critic_call(
        self,
        task: BenchTask,
        plan: dict[str, Any] | None,
        files: dict[str, str],
        temperature: float,
    ) -> tuple[dict[str, Any], int, int]:
        """Critic call under the adversarial refutation contract."""
        payload: dict[str, Any] = {
            "task": task.prompt,
            "code": {"summary": "candidate", "files": self._file_entries(files)},
        }
        if plan:
            payload["plan"] = plan
        data, _raw, t_in, t_out = await self._chat(
            ADVERSARIAL_CRITIC_PROMPT,
            build_user_prompt(Role.CRITIC, payload),
            self._model(Role.CRITIC),
            temperature,
        )
        if data is None:
            data = {"approved": False, "summary": "unparseable critic output", "issues": []}
        return data, t_in, t_out

    async def _critic_call(
        self,
        task: BenchTask,
        plan: dict[str, Any] | None,
        files: dict[str, str],
        temperature: float,
    ) -> tuple[dict[str, Any], int, int]:
        from memnc.roles import SYSTEM_PROMPTS

        payload: dict[str, Any] = {
            "task": task.prompt,
            "code": {"summary": "candidate", "files": self._file_entries(files)},
        }
        if plan:
            payload["plan"] = plan
        data, _raw, t_in, t_out = await self._chat(
            SYSTEM_PROMPTS[Role.CRITIC],
            build_user_prompt(Role.CRITIC, payload),
            self._model(Role.CRITIC),
            temperature,
        )
        if data is None:
            data = {"approved": False, "summary": "unparseable critic output", "issues": []}
        return data, t_in, t_out

    @staticmethod
    def _file_entries(files: dict[str, str]) -> list[dict[str, str]]:
        return [{"path": p, "content": c} for p, c in files.items()]

    def _materialize(self, workdir: Path, files: dict[str, str]) -> None:
        if workdir.exists():
            shutil.rmtree(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            rel = rel.lstrip("./")
            target = (workdir / rel).resolve()
            # keep writes inside the run workspace
            if not str(target).startswith(str(workdir.resolve())):
                log.warning("refusing path escape %r", rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


# --------------------------------------------------------------------------
# Suite driver + report
# --------------------------------------------------------------------------


def build_suite(
    arms: list[str],
    reps: int,
    tiers: list[str] | None = None,
    *,
    allow_few_reps: bool = False,
) -> list[dict[str, Any]]:
    """Cross product arms x tasks x reps in deterministic order.

    Stage 3a: ``reps`` is never silently capped. Requesting fewer than
    MIN_REPS raises ValueError unless ``allow_few_reps`` is set explicitly;
    requesting more than the temperature ladder length raises ValueError
    instead of quietly truncating.
    """
    if reps < MIN_REPS and not allow_few_reps:
        raise ValueError(
            f"reps={reps} is below MIN_REPS={MIN_REPS}; pass allow_few_reps=True "
            "to override this guard explicitly"
        )
    if reps > len(REP_TEMPERATURES):
        raise ValueError(
            f"reps={reps} exceeds the temperature ladder length "
            f"{len(REP_TEMPERATURES)}; refusing to silently cap the reps"
        )
    suite: list[dict[str, Any]] = []
    tasks = load_tasks(tiers[0] if tiers and len(tiers) == 1 else None)
    if tiers and len(tiers) > 1:
        tasks = [t for t in tasks if t.tier in tiers]
    for arm in arms:
        for task in tasks:
            for rep in range(reps):
                suite.append({"arm": arm, "task": task, "rep": rep})
    return suite


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval; returns (low, high) as fractions."""
    if total == 0:
        return (0.0, 0.0)
    p = successes / total
    z2 = z * z
    denom = 1 + z2 / total
    centre = (p + z2 / (2 * total)) / denom
    spread = z * ((p * (1 - p) / total + z2 / (4 * total * total)) ** 0.5) / denom
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def write_report(results: list[RunResult], path: Path, model: str = "") -> str:
    """Render bench-report.md and return it as text.

    ``model`` names the judge/worker model used (effective model label);
    when empty, no model line is emitted (backwards compatible).
    """

    def group(rows: list[RunResult]) -> dict[str, list[RunResult]]:
        out: dict[str, list[RunResult]] = {}
        for row in rows:
            out.setdefault(row.arm, []).append(row)
        return out

    lines: list[str] = [
        "# bench-report: swarm vs single (roadmap 14.15.9)",
        "",
        f"Runs: {len(results)} | prompt version: {PROMPT_VERSION}",
        "",
    ]
    if model:
        lines.append(f"Model: {model}")
        lines.append("")
    lines += [
        "| arm | tier | runs | success | rate | 95% CI | mean rounds | mean tok (in/out) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    overall = group(results)
    for arm in ARMS:
        rows = overall.get(arm, [])
        if not rows:
            continue
        tiers_seen: list[str] = sorted({r.tier for r in rows})
        for tier in tiers_seen + ["all"]:
            subset = rows if tier == "all" else [r for r in rows if r.tier == tier]
            ok = sum(1 for r in subset if r.success)
            low, high = wilson_interval(ok, len(subset))
            rounds = sum(r.revisions for r in subset) / len(subset)
            tok = sum(r.tokens_in + r.tokens_out for r in subset) / len(subset)
            lines.append(
                f"| {arm} ({ARM_NAMES[arm]}) | {tier} | {len(subset)} | {ok} "
                f"| {ok / len(subset):.0%} | [{low:.0%}, {high:.0%}] "
                f"| {rounds:.2f} | {tok:.0f} |"
            )
    errors = [r for r in results if r.error]
    prows = overall.get("P", [])
    if prows:
        counts: dict[str, int] = {}
        for r in prows:
            for e in r.routed_edges:
                counts[e] = counts.get(e, 0) + 1
        dist = ", ".join(f"{e}: {n}" for e, n in sorted(counts.items()))
        attempts = sum(len(r.routed_edges) for r in prows) / len(prows)
        lines += ["", f"## arm P routed attempts (mean {attempts:.2f}/run)", "", f"- {dist}"]
    if errors:
        lines += ["", f"## errors ({len(errors)})", ""]
        for row in errors[:20]:
            lines.append(f"- {row.run_id}: {row.error}")
    failing = [r for r in results if not r.success and not r.error]
    if failing:
        lines += ["", "## failing checks (sample)", ""]
        for row in failing[:20]:
            lines.append(f"- {row.run_id}: {'; '.join(row.issues[:2])}")
    text = "\n".join(lines) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


@contextmanager
def prompt_override(role_name: str | None, prompt_text: str | None):
    """Swap one role's system prompt for the duration of the block, then restore it.

    Used by the GEPA validation path: run a bench arm with an evolved prompt
    (e.g. the gen1 coder frontier winner) without permanently touching
    ``roles.SYSTEM_PROMPTS``. Both arguments are required together or both absent.
    """
    from memnc.roles import SYSTEM_PROMPTS

    if (role_name is None) != (prompt_text is None):
        raise ValueError("prompt_role and prompt_text must be given together")
    if role_name is None:
        yield
        return
    try:
        role = Role(role_name.lower())
    except ValueError:
        raise ValueError(f"unknown role: {role_name!r}") from None
    original = SYSTEM_PROMPTS[role]
    assert prompt_text is not None  # validated above: both args given together
    SYSTEM_PROMPTS[role] = prompt_text
    try:
        yield
    finally:
        SYSTEM_PROMPTS[role] = original


async def run_suite(
    arms: list[str],
    reps: int,
    tiers: list[str] | None,
    out_path: Path,
    report_path: Path | None,
    limit: int | None = None,
    prompt_role: str | None = None,
    prompt_text: str | None = None,
    model_override: str = "",
    timeout_s: float | None = None,
) -> list[RunResult]:
    """Execute the suite sequentially, appending each result to a JSONL file.

    ``prompt_role``/``prompt_text`` (GEPA validation) swap one role's system
    prompt for the whole suite and restore it afterwards. ``model_override``
    forces one model for all roles instead of ``settings.model_for(role)``.
    ``timeout_s`` overrides the per-call inference timeout (stage 3a).
    """
    with prompt_override(prompt_role, prompt_text):
        return await _run_suite(
            arms, reps, tiers, out_path, report_path, limit, model_override, timeout_s
        )


def _load_done(out_path: Path) -> dict[str, RunResult]:
    """Runs already completed in the results file, keyed by run_id (resume support).

    A run that recorded an error (for example an HTTP failure) did not finish, so
    it is run again instead of being skipped.
    """
    if not out_path.exists():
        return {}
    done: dict[str, RunResult] = {}
    for line in out_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = RunResult(**json.loads(line))
            if not row.error:
                done[row.run_id] = row
    return done


async def _run_suite(
    arms: list[str],
    reps: int,
    tiers: list[str] | None,
    out_path: Path,
    report_path: Path | None,
    limit: int | None = None,
    model_override: str = "",
    timeout_s: float | None = None,
) -> list[RunResult]:
    """Execute the suite sequentially, appending each result to a JSONL file."""
    suite = build_suite(arms, reps, tiers)
    if limit:
        suite = suite[:limit]
    engine = BenchEngine(
        model_override=model_override,
        inference_timeout_s=timeout_s if timeout_s is not None else resolve_inference_timeout(),
    )
    workroot = Path(tempfile.gettempdir()) / "memnc-bench" / time.strftime("%Y%m%d-%H%M%S")
    results: list[RunResult] = []
    done = _load_done(out_path)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        for i, spec in enumerate(suite, start=1):
            run_id = f"{spec['task'].id}__{spec['arm']}{spec['rep']}"
            if run_id in done:
                results.append(done[run_id])
                print(
                    f"[{i}/{len(suite)}] {run_id} already in {out_path.name}, skipped", flush=True
                )
                continue
            print(
                f"[{i}/{len(suite)}] arm {spec['arm']} rep {spec['rep']} "
                f"{spec['task'].id} ({spec['task'].tier}) ...",
                flush=True,
            )
            row = await engine.run_task(spec["task"], spec["arm"], spec["rep"], workroot)
            results.append(row)
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(row)) + "\n")
            print(
                f"    -> {'PASS' if row.success else 'FAIL'}"
                f" ({row.elapsed_s}s, {row.llm_calls} calls)",
                flush=True,
            )
    finally:
        await engine.close()
        if report_path is not None and results:
            write_report(results, report_path, model=engine.effective_model_label())
            print(f"report written: {report_path}", flush=True)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Nightly selection: the backlog driver can seed this runner as a "
            "nightly bench entry (roadmap T3.8, §14.15.9). That path is opt-in "
            "via the environment flag MEMNC_BENCH_NIGHTLY=1 and defaults to "
            "hard-tier only (--tiers hard) so nightly runs stay cheap; with "
            "the flag unset no bench entry is added to the backlog."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--arms", default="A,B,C", help="comma list of A,B,C,D,P")
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--tiers", default="", help="comma list easy,medium,hard")
    parser.add_argument("--out", default="bench-results.jsonl")
    parser.add_argument("--report", default="bench-report.md")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--model",
        default="",
        help="force one model for all roles (default: per-role settings.model_for)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=(
            "per-call inference timeout in seconds (stage 3a; default "
            f"{DEFAULT_INFERENCE_TIMEOUT_S:g}s, override with {BENCH_TIMEOUT_ENV})"
        ),
    )
    parser.add_argument(
        "--prompt-role",
        default=None,
        help="GEPA validation: swap this role's system prompt (e.g. coder)",
    )
    parser.add_argument(
        "--prompt-file",
        default=None,
        help="GEPA validation: file with the replacement prompt text",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()] or None
    prompt_role = args.prompt_role
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else None
    results = asyncio.run(
        run_suite(
            arms=arms,
            reps=args.reps,
            tiers=tiers,
            out_path=Path(args.out),
            report_path=Path(args.report),
            limit=args.limit,
            prompt_role=prompt_role,
            prompt_text=prompt_text,
            model_override=args.model,
            timeout_s=resolve_inference_timeout(args.timeout),
        )
    )
    ok = sum(1 for r in results if r.success)
    print(f"done: {ok}/{len(results)} passed")


if __name__ == "__main__":
    main()
