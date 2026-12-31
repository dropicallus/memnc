"""meshctl: submit tasks, tail events, inspect state, check connectivity."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import inspect
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import nats

if __name__ == "__main__" and __package__ in (None, ""):
    # Direct script execution (``python src/memnc/cli.py``): the imports
    # below are relative, so put the repo's ``src/`` on the path and re-enter
    # through the package. ``python -m memnc.cli`` is unaffected.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from memnc import cli as _cli  # noqa: E402

    if len(sys.argv) < 2:
        _cli.build_parser().print_help()
        raise SystemExit(0)
    raise SystemExit(_cli.main())

from .backends import make_backend
from .backlog import (
    BARE_REF_RE,
    MAX_ATTEMPTS,
    NIGHTLY_BENCH_PROMPT,
    NIGHTLY_BENCH_TITLE,
    BacklogStore,
    bench_nightly_enabled,
    decompose_plan,
    is_bare_ref,
    make_strong_retry,
    should_strong_retry,
)
from .backlog import (
    WATCH_TIMEOUT_S as BACKLOG_WATCH_TIMEOUT_S,
)
from .backup import dump_buckets, restore_buckets
from .board_feed import claim_block
from .bus import Bus
from .config import Settings, get_settings, require_nkeys_seed
from .consolidate import consolidate_runs
from .harnesses import get_harness
from .roadmap import missing as missing_roadmap_rows
from .roadmap import open_tasks
from .schema import (
    BC_ANSWER_PREFIX,
    BC_AUTO_PARK_KEY,
    BC_CAP_OVERRIDE_KEY,
    CONTROL_CAPS,
    SUBJECT_BRANCH_CAP,
    SUBJECT_CONTROL,
    SUBJECT_EVENTS,
    SUBJECT_LEDGER,
    SUBJECT_SUBMIT_NODE,
    TERMINAL_STATES,
    BranchCapAction,
    ControlCommand,
    GrantLevel,
    TaskNeeds,
    TaskSubmission,
    model_pull_allowed,
    resolve_request_id,
)
from .ssh_broker import (
    BrokerError,
    RequestNotExecutable,
    RequestNotFound,
    SSHBroker,
)
from .version import code_version, is_stale
from .wol import WolWaker, send_wol


async def _connect(settings: Settings):
    # NKey mode mirrors bus.py — the seed replaces the token and the configured
    # seed path must exist (fail closed, no token fallback).
    seed_path = require_nkeys_seed(settings)
    return await nats.connect(
        settings.nats_servers,
        nkeys_seed=seed_path,
        name=f"meshctl-{settings.node_name}",
        max_reconnect_attempts=2,
        connect_timeout=5,
    )


async def cmd_submit(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    try:
        submission = TaskSubmission(
            task=args.task,
            context=args.context or "",
            fanout=args.fanout,
            claimable=getattr(args, "claimable", True),
            # optional capability constraints for the claim gate.
            needs=_needs_from_args(args),
            gate=args.gate,  # type: ignore[arg-type]
            harness=getattr(args, "harness", "") or "",
            prefer_node=getattr(args, "prefer", "") or "",
            depends_on=list(getattr(args, "after", None) or []),
        )
        response = await client.request(
            # owner-routed submission — default to this machine's node
            # name so any node's meshctl submits to its own orchestrator.
            SUBJECT_SUBMIT_NODE.format(node=getattr(args, "node", None) or settings.node_name),
            submission.model_dump_json().encode(),
            timeout=10,
        )
        data = json.loads(response.data)
        if "error" in data:
            print(f"error: {data['error']}", file=sys.stderr)
            return 1
        print(data["task_id"])
        if args.watch:
            await _watch(client, data["task_id"])
        return 0
    finally:
        await client.close()


_TERMINAL_EVENTS = {
    "task.done",
    "task.failed",
    "task.cancelled",
    # state.done is also final: the worker-driven pipeline only RECORDS
    # task.done without emitting it, so a successful debate ends in state.done.
    # state.failed must NOT be terminal -- it fires once per debate attempt
    # while the orchestrator keeps retrying; an exhausted task emits task.failed.
    "state.done",
}


def _needs_from_args(args: argparse.Namespace):
    """Build TaskNeeds from --needs-* flags; None when no flag is set."""
    vram = getattr(args, "needs_vram", 0.0) or 0.0
    model = getattr(args, "needs_model", "") or ""
    roles = getattr(args, "needs_role", None) or []
    if not vram and not model and not roles:
        return None
    return TaskNeeds(vram_gb=vram, model=model, roles=roles)


async def _watch(client, task_id: str) -> None:
    """Follow one task's event stream until a terminal event (submit --watch)."""
    subject = SUBJECT_EVENTS.format(task_id=task_id)
    subscription = await client.subscribe(subject)
    print(f"watching {subject} (ctrl-c to stop)", file=sys.stderr)
    try:
        while True:
            try:
                message = await subscription.next_msg(timeout=1.0)
            except Exception:
                continue
            try:
                envelope = json.loads(message.data)
            except json.JSONDecodeError:
                continue
            payload = envelope.get("payload") or {}
            event = payload.get("event", "")
            detail = payload.get("detail", "")
            print(f"{envelope.get('ts', '')} {event:<24} {detail}".rstrip())
            if event in _TERMINAL_EVENTS:
                return
    except KeyboardInterrupt:
        pass


async def cmd_tail(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    subject = SUBJECT_EVENTS.format(task_id=args.task_id)
    subscription = await client.subscribe(subject)
    print(f"tailing {subject} (ctrl-c to stop)", file=sys.stderr)
    seen = 0
    try:
        while args.limit is None or seen < args.limit:
            try:
                message = await subscription.next_msg(timeout=1.0)
            except Exception:
                continue
            try:
                envelope = json.loads(message.data)
            except json.JSONDecodeError:
                continue
            payload = envelope.get("payload") or {}
            state = payload.get("state") or envelope.get("state") or ""
            event = payload.get("event", "")
            detail = payload.get("detail", "")
            print(f"{envelope.get('ts', '')} {state:<9} {event:<24} {detail}".rstrip())
            seen += 1
    except KeyboardInterrupt:
        pass
    finally:
        await client.close()
    return 0


async def _resolve_task_id(bus: Bus, raw: str, minimum: int = 6) -> str | None:
    """Resolve a task id given in full or as a unique prefix.

    Task ids are 22-char hex-ish strings; humans copy the short form shown in
    ``meshctl tasks`` / Telegram, so every id-taking command accepts a unique
    prefix of at least ``minimum`` chars. Returns ``None`` when nothing
    matches; raises ``ValueError`` when the prefix is ambiguous.
    """
    tid = (raw or "").strip().lstrip("#")
    if not tid:
        return None
    if await bus.get_snapshot(tid) is not None:
        return tid
    if len(tid) < minimum:
        return None
    matches = [t.task_id for t in await bus.list_tasks() if t.task_id.startswith(tid)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"ambiguous task id {tid}: {', '.join(sorted(matches))}")
    return None


async def cmd_state(args: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        try:
            task_id = await _resolve_task_id(bus, args.task_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        snapshot = await bus.get_snapshot(task_id) if task_id else None
        if snapshot is None:
            print(f"task not found: {args.task_id}", file=sys.stderr)
            return 1
        print(snapshot.model_dump_json(indent=2))
        return 0
    finally:
        await bus.close()


async def cmd_trace(args: argparse.Namespace, settings: Settings) -> int:
    """replay the coder/critic debate from the task snapshot history."""
    from .telegram import format_trace

    bus = Bus(settings)
    await bus.connect()
    try:
        snapshot = await bus.get_snapshot(args.task_id)
        if snapshot is None:
            print(f"task not found: {args.task_id}", file=sys.stderr)
            return 1
        print(format_trace(snapshot.model_dump()))
        return 0
    finally:
        await bus.close()


async def cmd_consolidate(args: argparse.Namespace, settings: Settings) -> int:
    """consolidate a batch of finished worktree runs into one review artifact."""
    runs = json.loads(Path(args.runs).read_text())
    result = consolidate_runs(runs, dry_run=args.dry_run, out_dir=args.out_dir)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


async def cmd_tasks(args: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        snapshots = await bus.list_tasks()
        if not snapshots:
            print("no tasks")
            return 0
        if getattr(args, "json", False):
            import json as _json

            print(
                _json.dumps(
                    [
                        {
                            "task_id": s.task_id,
                            "state": s.state.value,
                            "revisions": s.revisions,
                            "claimed_by": s.claimed_by,
                            "updated_at": s.updated_at,
                            "parent_task_id": s.parent_task_id,
                            "task": s.task[:200],
                        }
                        for s in sorted(snapshots, key=lambda s: s.created_at)
                    ],
                    indent=2,
                )
            )
            return 0
        for snapshot in sorted(snapshots, key=lambda s: s.created_at):
            terminal = "terminal" if snapshot.state in TERMINAL_STATES else "active"
            print(
                f"{snapshot.task_id}  {snapshot.state.value:<9} "
                f"rev={snapshot.revisions}  {terminal}  {snapshot.task[:60]}"
            )
        return 0
    finally:
        await bus.close()


async def cmd_exp(args: argparse.Namespace, settings: Settings) -> int:
    """15.3 item 5: read the automated experience store (no NATS connection)."""
    from memnc.experience_store import ExperienceStore, format_bullets

    store = ExperienceStore(settings.experience_store_path).load()
    print(format_bullets(store, args.topic, args.limit))
    return 0


async def cmd_dream(args: argparse.Namespace, settings: Settings) -> int:
    """14.13 Step 6 build step 4: run the nightly dreaming pass (dry-run default).

    Delegates to the job wrapper so the CLI verb and ``python -m
    memnc.dreaming`` share one code path (gates, lock, store merge).
    """
    from memnc.dreaming_job import run_job

    return await run_job(settings, apply=args.apply)


async def cmd_obslast(args: argparse.Namespace, settings: Settings) -> int:
    """14.13 step 2: latest deposited observations, optional model filter."""
    from memnc.observations import format_observations

    bus = Bus(settings)
    await bus.connect()
    try:
        observations = await bus.list_observations()
        print(format_observations(observations, args.model, args.limit))
        return 0
    finally:
        await bus.close()


async def cmd_ask(args: argparse.Namespace, settings: Settings) -> int:
    """M11d: one natural-language question, answered via the mesh API agent."""
    from memnc.api_agent import ApiAgent

    bus = Bus(settings)
    await bus.connect()
    try:
        agent = ApiAgent(settings, bus)
        print(await agent.ask(args.question))
        return 0
    finally:
        await bus.close()


async def cmd_pheromone(args: argparse.Namespace, settings: Settings) -> int:
    """14.15.10: pheromone field view (ACO strategy scores per task type)."""
    from memnc.pheromone import format_pheromones

    bus = Bus(settings)
    await bus.connect()
    try:
        entries = await bus.pheromone_entries()
        if getattr(args, "pick", None):
            from memnc.pheromone import choose_edge

            edge = choose_edge(entries, args.task_type)
            print(f"pick {args.task_type} -> {edge}")
        else:
            print(format_pheromones(entries, args.task_type))
        return 0
    finally:
        await bus.close()


async def cmd_similar(args: argparse.Namespace, settings: Settings) -> int:
    """14.13 step 4: ranked attention over deposited observations (read-only)."""
    from memnc.experience import format_ranked, ranked_attention

    bus = Bus(settings)
    await bus.connect()
    try:
        observations = await bus.list_observations()
        if args.task_id:
            source = next(
                (o for o in observations if o.task_id == args.task_id), None
            )
            if source is None:
                print(f"unknown observation task id: {args.task_id}")
                return 1
            observations = [o for o in observations if o.task_id != args.task_id]
            query = source.task
        else:
            query = " ".join(args.query).strip()
            if not query:
                print("provide a query text or --task-id")
                return 1
        results = ranked_attention(
            query,
            observations,
            half_life_days=args.half_life,
        )
        print(format_ranked(results, args.limit))
        return 0
    finally:
        await bus.close()


def _sim_store(settings: Settings):
    """Load the SIM file next to the experience store."""
    from memnc.sim import SimStore, default_path

    return SimStore.load(default_path(settings.experience_store_path))


async def _sim_observations(settings: Settings):
    from memnc.observations import TaskObservation

    bus = Bus(settings)
    await bus.connect()
    try:
        raw = await bus.list_observations()
    finally:
        await bus.close()
    out = []
    for item in raw:
        try:
            out.append(TaskObservation.model_validate(item))
        except Exception:  # noqa: BLE001 - old schema versions are skipped
            continue
    return out


async def cmd_sim_list(args: argparse.Namespace, settings: Settings) -> int:
    """SIM problems: root cause, edit count, observed failures, last verdict."""
    store = _sim_store(settings)
    rows = store.problems()
    if not rows:
        print("SIM: empty - run `meshctl sim sync` and `meshctl sim record ...`")
        return 0
    for r in rows:
        print(
            f"{r['root_cause']:<32} edits={r['edits']:<2} observed={r['observed']:<3} "
            f"verdict={r['last_verdict']:<8} {r['last_edit'][:60]}"
        )
    stats = store.stats()
    print(f"\n{stats['problems']} problems, {stats['edits']} edits, {stats['observed']} observations")
    return 0


async def cmd_sim_show(args: argparse.Namespace, settings: Settings) -> int:
    entry = _sim_store(settings).show(args.root_cause)
    if entry is None:
        print(f"SIM: no entry {args.root_cause!r}")
        return 1
    print(f"# {entry['root_cause']}\n{entry.get('description','')}\n")
    if entry.get("symptom"):
        print(f"symptom: {entry['symptom']}\n")
    for a in entry["attempts"]:
        if a["kind"] == "edit":
            print(f"- {a['at']} EDIT [{a['component']}] {a['change']}")
            print(f"    why:    {a['rationale']}")
            if a.get("prediction"):
                print(f"    expect: {a['prediction']}")
            print(f"    verdict:{a['verdict']}  prov: {json.dumps(a.get('provenance') or {})}")
        else:
            prov = a.get("provenance") or {}
            print(
                f"- {a['at']} OBSERVED {a.get('outcome')} task={a.get('task_id')} "
                f"models={prov.get('models')} :: {a.get('error','')[:100]}"
            )
    return 0


async def cmd_sim_digest(args: argparse.Namespace, settings: Settings) -> int:
    print(_sim_store(settings).digest(args.limit))
    return 0


async def cmd_sim_evidence(args: argparse.Namespace, settings: Settings) -> int:
    """Evidence from the ledger: failures of a root cause before vs after an edit."""
    store = _sim_store(settings)
    if args.root_cause:
        ev = store.evidence(args.root_cause, model=args.model)
        if not ev["observed_total"] and not ev["edits"]:
            print(f"SIM: no entry {args.root_cause!r}")
            return 1
        print(f"# {ev['root_cause']}  failures={ev['observed_total']}")
        for row in ev["edits"]:
            print(
                f"- {row['at']} [{row['component']}] {row['change'][:90]}\n"
                f"    runs since edit={row['runs_after']} "
                f"(before={row['runs_before']}), failures since edit={row['failures_after']} "
                f"(before={row['failures_before']})\n"
                f"    recorded={row['recorded_verdict']} suggested={row['suggested_verdict']}\n"
                f"    prediction: {row['prediction'][:110]}\n"
                f"    before tasks: {', '.join(filter(None, row['before_tasks'])) or '-'}\n"
                f"    after  tasks: {', '.join(filter(None, row['after_tasks'])) or '-'}"
            )
        return 0

    rows = store.evidence_table(model=args.model)
    if not rows:
        print("SIM: no evidence yet")
        return 0
    print(
        f"{'root cause':<34} {'fails':>5} {'edits':>5} {'runs>':>5} {'fails>':>6}  suggested / recorded"
    )
    for r in rows:
        runs_after = "-" if r["runs_after"] is None else str(r["runs_after"])
        fails_after = "-" if r["failures_after"] is None else str(r["failures_after"])
        print(
            f"{r['root_cause']:<34} {r['failures']:>5} {r['edits']:>5} "
            f"{runs_after:>5} {fails_after:>6}  {r['suggested']:<9} / {r['recorded']}"
        )
    rate = store.success_rate(model=args.model)
    if rate["rate"] is not None:
        print(f"\nsuccess rate: {rate['done']}/{rate['runs']} = {rate['rate'] * 100:.0f}%")
    pending = [
        r
        for r in rows
        if r["recorded"] != r["suggested"] and r["suggested"] not in ("-", "unknown")
    ]
    if pending:
        print(f"\n{len(pending)} edit(s) where the ledger disagrees with the recorded verdict:")
        for r in pending:
            print(
                f"  {r['root_cause']}: recorded={r['recorded']} suggested={r['suggested']} "
                f"({r['runs_after']} runs / {r['failures_after']} failures since the edit)"
            )
    return 0


async def cmd_sim_verdicts(args: argparse.Namespace, settings: Settings) -> int:
    """Apply the ledger-derived verdicts (the success rate decides, not a human)."""
    store = _sim_store(settings)
    changes = store.apply_verdicts(dry_run=args.dry_run)
    if not args.dry_run:
        store.save()
    if not changes:
        print("SIM: no verdict changes (no exposure since the edits, or already current)")
        return 0
    for c in changes:
        print(
            f"{c['root_cause']}: {c['from']} -> {c['to']} "
            f"({c['runs_after']} runs, {c['failures_after']} failures since the edit)"
        )
    print("dry run, nothing written" if args.dry_run else f"{len(changes)} verdict(s) written")
    return 0


async def cmd_sim_sync(args: argparse.Namespace, settings: Settings) -> int:
    """Fold the observation ledger into SIM (idempotent per task id)."""
    store = _sim_store(settings)
    observations = await _sim_observations(settings)
    added = store.sync(observations)
    store.save()
    total = sum(added.values())
    print(f"scanned {len(observations)} observations, added {total} records")
    for root, n in sorted(added.items(), key=lambda kv: -kv[1]):
        if n:
            print(f"  {root}: +{n}")
    return 0


async def cmd_learn_rebuild(args: argparse.Namespace, settings: Settings) -> int:
    """Rebuild all derived learning views from the observation log.

    mesh.observations is the only truth. Two views are materialised from it
    in one pass - SIM (failure atlas + run list) and the pheromone field - so
    they cannot drift apart the way they did when each had its own writer.
    The experience store stays a curated prompt digest, not a per-run mirror.
    """
    from memnc.pheromone import fold_observations, format_pheromones

    observations = await _sim_observations(settings)
    entries, stats = fold_observations(observations)
    print(f"observations: {len(observations)}")
    print("fold: " + " ".join(f"{k}={v}" for k, v in stats.items()))
    if not entries:
        print("fold produced no cells; refusing to wipe the field (run sim sync first)")
        return 1
    if args.dry_run:
        print(format_pheromones(entries))
        print("dry run, nothing written")
        return 0

    bus = Bus(settings)
    await bus.connect()
    try:
        written, removed = await bus.replace_pheromones(entries)
    finally:
        await bus.close()
    print(f"pheromone: {written} cells written, {removed} stale cells removed")

    sim = _sim_store(settings)
    added = sim.sync(observations)
    sim.save()
    print(f"sim: +{sum(added.values())} failure records ({sim.path})")
    return 0


async def cmd_sim_reclassify(args: argparse.Namespace, settings: Settings) -> int:
    """Re-label stored failures with the current classifier.

    Cheap and idempotent; run it after touching _PATTERNS so old wording stops
    hiding behind ``unclassified:*`` keys.
    """
    store = _sim_store(settings)
    before = store.reclassify()
    if not args.dry_run:
        store.save()
    print(
        f"reclassified: {before['entries']} entries, {before['moved']} observations moved, "
        f"{before['unclassified']} still unclassified, {before['duplicates']} duplicates dropped"
    )
    print("dry run, nothing written" if args.dry_run else f"written to {store.path}")
    return 0


async def cmd_sim_record(args: argparse.Namespace, settings: Settings) -> int:
    """Record a harness edit with rationale + prediction (the paper's a_ij / o_ij)."""
    store = _sim_store(settings)
    provenance = {"model": args.model or "", "benchmark": args.benchmark or "", "round": args.round}
    attempt = store.record_edit(
        args.root_cause,
        component=args.component,
        change=args.change,
        rationale=args.rationale,
        prediction=args.prediction or "",
        verdict=args.verdict,
        provenance={k: v for k, v in provenance.items() if v not in ("", None)},
        symptom=args.symptom or "",
    )
    store.save()
    print(f"recorded {args.root_cause} <- {args.component}: {args.change[:70]} ({attempt['verdict']})")
    return 0


async def cmd_synergy(_: argparse.Namespace, settings: Settings) -> int:
    """14.13 step 3: aggregated model-pair synergy (measurement only)."""
    from memnc.synergy import compute_synergy_metrics, format_synergy

    bus = Bus(settings)
    await bus.connect()
    try:
        observations = await bus.list_observations()
        print(format_synergy(compute_synergy_metrics(observations), _.limit))
        return 0
    finally:
        await bus.close()


async def cmd_backup(args: argparse.Namespace, settings: Settings) -> int:
    """Cold-standby backup: dump durable KV buckets to a JSON file."""
    bus = Bus(settings)
    await bus.connect()
    try:
        data = await dump_buckets(bus)
    finally:
        await bus.close()
    # Grants, trust and observations are in the dump: owner-only, never umask-widened.
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    counts = {k: len(v) for k, v in data["buckets"].items()}
    print(f"backup written to {args.out}: {counts}")
    return 0


async def cmd_restore(args: argparse.Namespace, settings: Settings) -> int:
    """Cold-standby restore: write a backup JSON back into the KV buckets."""
    with open(args.file, encoding="utf-8") as fh:
        data = json.load(fh)
    bus = Bus(settings)
    await bus.connect()
    try:
        counts = await restore_buckets(bus, data, purge=args.purge)
    finally:
        await bus.close()
    print(f"restored: {counts}")
    return 0


async def cmd_update(args: argparse.Namespace, settings: Settings) -> int:
    """Re-poll the newest memnc source on the nodes over NATS (self-update)."""
    from memnc.version import code_version

    bus = Bus(settings)
    await bus.connect()
    try:
        local = code_version()
        if args.check:
            nodes = await bus.list_nodes()
            print(f"source version: {local}")
            stale = []
            for node in sorted(nodes, key=lambda n: n.node_id):
                mark = "ok" if node.version == local else "STALE"
                if mark == "STALE":
                    stale.append(node.node_id)
                print(f"{node.node_id:<20} {node.version:<26} {mark}")
            print(f"\n{len(stale)} stale: {', '.join(stale) or '-'}")
            return 0

        nodes = await bus.list_nodes()
        targets = (
            [t.strip() for t in args.nodes.split(",") if t.strip()]
            if args.nodes
            else [n.node_id for n in nodes]
        )
        payload = {
            "ref": args.ref,
            "force": args.force,
            "dry_run": args.dry_run,
            "drain_timeout": args.drain_timeout,
            "requested_by": "meshctl",
        }
        statuses: dict[str, str] = {}

        async def on_status(msg) -> None:
            try:
                data = json.loads(msg.data)
            except ValueError:
                return
            node, state = data.get("node", "?"), data.get("state", "?")
            statuses[node] = state
            print(f"  {node:<20} {state:<12} {data.get('detail', '')}")

        subscription = None
        if args.wait:
            subscription = await bus.nc.subscribe("mesh.control.update", cb=on_status)

        for target in targets:
            await bus.nc.publish(
                f"mesh.node.{target}.update", json.dumps(payload).encode()
            )
            print(f"update requested: {target} (ref={args.ref}{', dry-run' if args.dry_run else ''})")
        if not subscription:
            return 0

        deadline = asyncio.get_event_loop().time() + args.wait
        while asyncio.get_event_loop().time() < deadline:
            if targets and all(statuses.get(t) in {"done", "error", "busy"} for t in targets):
                break
            await asyncio.sleep(1)
        await subscription.unsubscribe()
        final = {t: statuses.get(t, "timeout") for t in targets}
        print(f"\nresult: {final}")
        return 0 if all(v == "done" for v in final.values()) else 1
    finally:
        await bus.close()


async def cmd_roster(_: argparse.Namespace, settings: Settings) -> int:
    """list live node roster entries (capabilities + presence)."""
    bus = Bus(settings)
    await bus.connect()
    try:
        nodes = await bus.list_nodes()
        if not nodes:
            print("no nodes in roster")
            return 0
        for node in nodes:
            state = "paused" if node.paused else ("ready" if node.healthy else "unready")
            line = (
                f"{node.node_id}  {state}  roles={','.join(node.roles) or '-'}  "
                f"models={','.join(node.models) or '-'}  "
                f"disk={','.join(node.disk_models) or '-'}  "
                f"vram={node.vram_gb or 0:g}GB  gpu={node.gpu or '-'}  "
                f"updated={node.updated_at}"
            )
            if not node.healthy and node.health_error:
                line += f"  error={node.health_error}"
            print(line)
        return 0
    finally:
        await bus.close()


async def cmd_mreqs(args: argparse.Namespace, settings: Settings) -> int:
    """list model requests (pending first)."""
    bus = Bus(settings)
    await bus.connect()
    try:
        requests = await bus.list_model_requests()
        if not requests:
            print("no model requests")
            return 0
        if getattr(args, "json", False):
            import json as _json

            print(
                _json.dumps(
                    [
                        {
                            "request_id": r.request_id,
                            "status": r.status,
                            "action": r.action,
                            "model": r.model,
                            "reason": r.reason,
                            "created_at": r.created_at,
                            "decided_by": r.decided_by,
                            "nodes_disk": list(r.nodes_disk),
                        }
                        for r in requests
                    ],
                    indent=2,
                )
            )
            return 0
        for r in requests:
            disk = f" disk@{','.join(r.nodes_disk)}" if r.nodes_disk else ""
            print(
                f"{r.request_id}  {r.status}  {r.action}  {r.model}{disk}"
                f"  task={r.task_id or '-'}  decided={r.decided_by or '-'}"
            )
        return 0
    finally:
        await bus.close()


async def cmd_decide(args: argparse.Namespace, settings: Settings) -> int:
    """approve or reject a model request (human gate)."""
    bus = Bus(settings)
    await bus.connect()
    try:
        status = "approved" if args.action == "approve" else "rejected"
        requests = await bus.list_model_requests()
        rid, candidates = resolve_request_id(args.request_id, [r.request_id for r in requests])
        if not rid:
            if candidates:
                print(f"ambiguous request id {args.request_id}: {', '.join(candidates[:5])}")
            else:
                print(f"no model request matching {args.request_id}")
            return 1
        request = next(r for r in requests if r.request_id == rid)
        if request.status != "pending":
            print(f"{request.request_id} already {request.status}")
            return 1
        # an approved pull is refused when the model is not whitelisted.
        if (
            status == "approved"
            and request.action == "pull"
            and not model_pull_allowed(request.model, settings.model_pull_whitelist)
        ):
            print(f"refused: {request.model} not in model_pull_whitelist")
            return 1
        request.status = status
        request.decided_by = args.by
        request.decided_at = datetime.now(UTC).isoformat()
        await bus.put_model_request(request)
        await bus.publish_model_decision(request)
        print(f"{request.request_id} {status} ({request.model})")
        return 0
    finally:
        await bus.close()


async def cmd_gate(args: argparse.Namespace, settings: Settings) -> int:
    """approve or reject a task parked at the approval gate."""
    client = await _connect(settings)
    cmd = ControlCommand(
        action="decide",
        agent_id=args.by,
        task_id=args.task_id.lstrip("#"),
        approved=args.action == "approve",
    )
    try:
        response = await client.request(SUBJECT_CONTROL, cmd.model_dump_json().encode(), timeout=15)
        data = json.loads(response.data)
        if "error" in data:
            print(f"error: {data['error']}", file=sys.stderr)
            return 1
        print(f"{data['task_id']} {data['verdict']} -> {data['state']}")
        return 0
    finally:
        await client.close()


async def cmd_answer(args: argparse.Namespace, settings: Settings) -> int:
    """Reply to a task parked in WAIT_INPUT (an agent asked a question)."""
    bus = Bus(settings)
    await bus.connect()
    try:
        try:
            task_id = await _resolve_task_id(bus, args.task_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    finally:
        await bus.close()
    if task_id is None:
        print(f"unknown task {args.task_id}", file=sys.stderr)
        return 1
    client = await _connect(settings)
    cmd = ControlCommand(
        action="answer",
        agent_id=args.by,
        task_id=task_id,
        text=" ".join(args.text),
    )
    try:
        response = await client.request(SUBJECT_CONTROL, cmd.model_dump_json().encode(), timeout=15)
        data = json.loads(response.data)
        if "error" in data:
            print(f"error: {data['error']}", file=sys.stderr)
            return 1
        print(f"{data['task_id']} answered -> {data['state']}")
        return 0
    finally:
        await client.close()


async def cmd_pause(args: argparse.Namespace, settings: Settings) -> int:
    """pause or resume a node's claim loop."""
    client = await _connect(settings)
    cmd = ControlCommand(action=args.verb, agent_id=args.by, node=args.node)
    try:
        response = await client.request(SUBJECT_CONTROL, cmd.model_dump_json().encode(), timeout=15)
        data = json.loads(response.data)
        if "error" in data:
            print(f"error: {data['error']}", file=sys.stderr)
            return 1
        state = "paused" if data["paused"] else "resumed"
        print(f"{data['node']} {state}")
        return 0
    finally:
        await client.close()


async def cmd_registry(_: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        capabilities = await bus.list_capabilities()
        if not capabilities:
            print("no capabilities advertised")
            return 0
        for cap in sorted(capabilities, key=lambda c: (c.agent_id, c.skill)):
            print(
                f"{cap.agent_id}  {cap.skill:<20} node={cap.node or '-'}  "
                f"load={cap.load:.2f}/{cap.capacity}  model={cap.model or '-'}  "
                f"contact={cap.contact or '-'}"
            )
        print(f"{len(capabilities)} capabilities advertised")
        return 0
    finally:
        await bus.close()


async def cmd_ledger(args: argparse.Namespace, settings: Settings) -> int:
    """read the queryable mesh ledger.

    Preferred path is the agent-facing request/reply on mesh.ledger (any
    granted agent can do this); if no orchestrator answers, fall back to
    direct KV reads via the Bus.
    """
    client = await _connect(settings)
    try:
        try:
            response = await client.request(SUBJECT_LEDGER, b"{}", timeout=5)
            data = json.loads(response.data)
        except Exception:
            bus = Bus(settings)
            await bus.connect()
            try:
                data = await bus.read_ledger()
            finally:
                await bus.close()
        print(json.dumps(data, indent=2))
        return 0
    finally:
        await client.close()


def _resolve_caps(raw: str | None) -> list[str]:
    """Map a comma-separated list of short names to CONTROL_CAPS values.

    Accepts either the short name (``answer``) or the full capability
    (``task.answer``, matched by the suffix after the last dot). Empty
    entries are ignored; duplicates are dropped; unknown names raise a
    CLI-visible ValueError.
    """
    out: list[str] = []
    for part in (raw or "").split(","):
        name = part.strip()
        if not name:
            continue
        if name in CONTROL_CAPS:
            cap = CONTROL_CAPS[name]
        else:
            short = name.rsplit(".", 1)[-1]
            if short not in CONTROL_CAPS:
                known = ", ".join(sorted(CONTROL_CAPS))
                raise ValueError(f"unknown capability '{name}' (known: {known})")
            cap = CONTROL_CAPS[short]
        if cap not in out:
            out.append(cap)
    return out


async def cmd_grant(args: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        level = GrantLevel(args.level)
        caps = _resolve_caps(getattr(args, "caps", None))
        grant = await bus.issue_grant(
            args.agent_id,
            level=level,
            granted_by=args.granted_by,
            ttl_s=args.ttl_s,
            caps=caps,
        )
        print(
            f"granted {grant.level.value} to {grant.agent_id} (by {grant.granted_by},"
            f" ttl={args.ttl_s or 'never'} s)"
        )
        shown = ", ".join(cap.rsplit(".", 1)[-1] for cap in grant.caps)
        print(f"caps: {shown}" if shown else "caps: (none)")
        return 0
    finally:
        await bus.close()


async def cmd_grants(_: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        grants = await bus.list_grants()
        if not grants:
            print("no grants issued")
            return 0
        now = time.time()
        for grant in sorted(grants, key=lambda g: g.agent_id):
            expiry = (
                f"expires in {grant.expires_at - now:.0f}s"
                if grant.expires_at > 0
                else "never expires"
            )
            print(f"{grant.agent_id}  {grant.level.value:<5}  by={grant.granted_by}  {expiry}")
        print(f"{len(grants)} grants on file")
        return 0
    finally:
        await bus.close()


async def cmd_revoke_grant(args: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        await bus.revoke_grant(args.agent_id)
        print(f"revoked grant for {args.agent_id}")
        return 0
    finally:
        await bus.close()


async def cmd_revoke_node(args: argparse.Namespace, settings: Settings) -> int:
    """revoke a whole node — roster cut + capability withdrawal + claim gate."""
    bus = Bus(settings)
    await bus.connect()
    try:
        record = await bus.revoke_node(args.node_id, reason=args.reason, by=args.by)
        print(f"revoked node {record.node_id} (reason={record.reason or '-'} by={record.by})")
        return 0
    finally:
        await bus.close()


async def cmd_reinstate_node(args: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        if await bus.reinstate_node(args.node_id):
            print(f"reinstate: tombstone for {args.node_id} removed")
        else:
            print(f"{args.node_id} was not revoked")
        return 0
    finally:
        await bus.close()


async def cmd_revocations(_: argparse.Namespace, settings: Settings) -> int:
    bus = Bus(settings)
    await bus.connect()
    try:
        revocations = await bus.list_revocations()
        if not revocations:
            print("no revoked nodes")
            return 0
        for record in sorted(revocations, key=lambda r: r.node_id):
            print(f"{record.node_id}  by={record.by}  reason={record.reason or '-'}")
        print(f"{len(revocations)} node(s) revoked")
        return 0
    finally:
        await bus.close()


async def cmd_backend(args: argparse.Namespace, settings: Settings) -> int:
    """Backend lifecycle, routed through memnc.control adapters.

    memnc owns the contract; llauncher/ollama only translate. No NATS needed —
    this command must work when the mesh itself is down.
    """
    import json

    from . import control

    adapters = control.controls(settings)
    action = getattr(args, "action", "list")

    if action == "list":
        rows = control.collect(adapters, backend=getattr(args, "backend", ""))
        if getattr(args, "json", False):
            print(json.dumps([row.as_dict() for row in rows], indent=2))
            return 0
        if not rows:
            print("no backends found (no adapter could be queried)")
            return 1
        for row in rows:
            models = ",".join(row.models[:3]) or "-"
            if len(row.models) > 3:
                models += f",+{len(row.models) - 3}"
            print(
                f"{row.name:<14} {row.backend:<10} {row.state:<8} {row.health:<6} "
                f"{row.endpoint or '-':<28} {row.service or '-':<24} {models}"
            )
        return 0

    name = args.name
    found = control.find_control(name, adapters)
    if found is None:
        known = ", ".join(row.name for row in control.collect(adapters)) or "none"
        print(f"unknown backend instance {name!r} (known: {known})")
        return 2
    adapter, svc = found

    if action == "status":
        # Prefer the merged row: lifecycle from one adapter, model inventory
        # from another (e.g. llauncher knows the unit, ollama knows its models).
        merged = next((row for row in control.collect(adapters) if row.name == svc.name), svc)
        print(f"name     {merged.name}")
        print(f"adapter  {adapter.name}")
        print(f"state    {merged.state}")
        print(f"health   {merged.health}")
        print(f"endpoint {merged.endpoint or '-'}")
        print(f"service  {merged.service or '-'}")
        print(f"models   {', '.join(merged.models) or '-'}")
        if merged.detail:
            print(f"detail   {merged.detail}")
        return 0

    if action == "logs":
        try:
            text = adapter.logs(name, getattr(args, "lines", 60))
        except control.BackendError as exc:
            print(f"no logs: {exc}")
            return 1
        print(text.rstrip())
        return 0

    result = getattr(adapter, action)(name)
    print(
        f"{result.action} {result.backend}/{result.name}: "
        f"{'ok' if result.ok else 'FAILED'}"
        + (f" — {result.message}" if result.message else "")
    )
    return 0 if result.ok else 1


async def cmd_doctor(_: argparse.Namespace, settings: Settings) -> int:
    ok = True
    print(f"NATS       {settings.nats_url}")
    bus = Bus(settings)
    try:
        # Wrap so an unresolvable NATS host (e.g. the Docker service name `nats`
        # from .env used from the host shell) degrades to FAILED instead of
        # hanging in the reconnect/DNS loop: warn, don't block.
        await asyncio.wait_for(bus.connect(attempts=3), timeout=8)
        assert bus.js is not None
        info = await bus.js.stream_info(settings.stream_name)
        print(f"stream     {info.config.name}  messages={info.state.messages}")
        print(f"kv         {settings.kv_bucket}  ok")
        # P4 slice 2: report nodes whose roster fingerprint differs from
        # this host's code — the upgrade list for the fleet.
        try:
            nodes = await bus.list_nodes()
            mine = code_version()
            print(f"code       {mine}")
            for node in nodes:
                stale = is_stale(node.version, mine)
                mark = "STALE" if stale else "ok"
                print(f"  node {node.node_id:<20} {node.version}  {mark}")
                if stale:
                    ok = False
        except Exception:  # noqa: BLE001 - roster view is best effort
            print("roster     unavailable", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"stream     FAILED: {exc}", file=sys.stderr)
        ok = False

    backend = make_backend(settings)
    try:
        models = await backend.list_models()
        print(
            f"inference  {settings.inference_provider} @ "
            f"{settings.inference_base_url}  models={len(models)}"
        )
        for role, model in settings.models().items():
            present = _model_present(model, models)
            mark = "ok" if present else "MISSING"
            print(f"  {role.value:<8} {model}  {mark}")
            if not present:
                ok = False
    except Exception as exc:  # noqa: BLE001
        print(f"inference  FAILED: {exc}", file=sys.stderr)
        ok = False
    finally:
        await backend.close()
        await bus.close()

    print("healthy" if ok else "degraded")
    return 0 if ok else 1


def _model_present(model: str, models: list[str]) -> bool:
    if model in models or f"{model}:latest" in models:
        return True
    base = model.split(":")[0]
    return any(candidate.split(":")[0] == base for candidate in models)


async def _backlog_store(client) -> BacklogStore:
    return BacklogStore(client.jetstream())


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_SECTION_RE = re.compile(r"(\d+(?:\.\d+)+[a-z]?)\b")


def _roadmap_context(
    prompt: str, max_chars: int = 12000, sources: list[Path] | None = None
) -> str:
    """Resolve section references (\u00a714.15.11) in a backlog prompt to roadmap text.

    The planner used to treat the short evidence excerpt as the whole roadmap and
    answered "section does not exist" for sections that do exist ~3400 lines in.
    Passing the referenced section verbatim removes that failure class.

    The roadmap was split on 2026-11-28: docs/roadmap.md keeps the plan tables,
    the section bodies moved to docs/log/roadmap-log.md, and the pre-split file
    is archived. Searching only roadmap.md left references that moved with no
    text at all (2026-12-11: a task sat in WAIT_INPUT asking for a section that had moved),
    so every source is searched in that order.
    """
    from .board import ROADMAP

    if sources is None:
        sources = [ROADMAP]
        log = ROADMAP.parent / "log" / "roadmap-log.md"
        if log.is_file():
            sources.append(log)
        archive = ROADMAP.parent / "log" / "_archive"
        if archive.is_dir():
            sources.extend(sorted(archive.glob("roadmap-full-*.md")))

    parsed: list[tuple[Path, list[str], list[tuple[int, int, list[str]]]]] = []
    for path in sources:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        lines = text.splitlines()
        heads: list[tuple[int, int, list[str]]] = []
        for no, line in enumerate(lines):
            m = _HEADING_RE.match(line)
            if m:
                heads.append((no, len(m.group(1)), _SECTION_RE.findall(m.group(2))))
        if heads:
            parsed.append((path, lines, heads))
    if not parsed:
        return ""

    known = {ref for _, _, heads in parsed for _, _, refs in heads for ref in refs}
    wanted = [ref for ref in dict.fromkeys(_SECTION_RE.findall(prompt)) if ref in known]
    chunks: list[str] = []
    used = 0
    budget_spent = False
    for ref in wanted:
        for path, lines, heads in parsed:
            found = ""
            for idx, (no, level, refs) in enumerate(heads):
                if ref not in refs:
                    continue
                end = len(lines)
                for later_no, later_level, _ in heads[idx + 1 :]:
                    if later_level <= level:
                        end = later_no
                        break
                body = "\n".join(lines[no:end]).strip()
                if len(body) > max_chars:
                    body = body[:max_chars] + "\n\u2026 (gek\u00fcrzt, Rest per read_file)"
                try:
                    label = path.relative_to(ROADMAP.parent.parent)
                except ValueError:
                    label = path
                found = f"{label} \u00a7{ref} (Zeilen {no + 1}-{end}):\n{body}"
                break
            if not found:
                continue
            if used + len(found) > max_chars:
                budget_spent = True
                break
            chunks.append(found)
            used += len(found)
            break
        if budget_spent:
            break
    if not chunks:
        return ""
    return (
        "ROADMAP EXCERPT (resolved by section number). This is the reference "
        "for the task: the evidence text on the task is only an excerpt, not "
        "the whole file. Do not read the complete roadmap.md.\n\n"
        + "\n\n".join(chunks)
    )


async def _backlog_submit(
    client,
    settings: Settings,
    prompt: str,
    prefer_node: str = "",
    harness: str = "",
    context: str = "",
) -> str:
    """Submit one backlog task to the mesh, return the mesh task id."""
    submission = TaskSubmission(
        task=prompt, context=context, fanout=1, claimable=True,
        prefer_node=prefer_node, harness=harness,
    )
    response = await client.request(
        SUBJECT_SUBMIT_NODE.format(node=settings.node_name),
        submission.model_dump_json().encode(),
        timeout=10,
    )
    data = json.loads(response.data)
    if "error" in data:
        raise RuntimeError(data["error"])
    return str(data["task_id"])


async def _backlog_watch(client, task_id: str, settings: Settings | None = None) -> str:
    """Follow a mesh task to a terminal event; return the final event name.

    JetStream ordered consumer (deliver_all): fast tasks can hit a terminal
    event before the core-NATS subscription would be live, so the watcher
    must receive the retained history too.

    The event stream alone is not enough: a task that fails while the watcher
    is (re)connecting leaves the driver blocked for the whole 30 min window.
    Every idle poll therefore also reads the task snapshot and returns as soon
    as the stored state is terminal.
    """
    kv = None
    if settings is not None:
        try:
            kv = await client.jetstream().key_value(settings.kv_bucket)
        except Exception:  # noqa: BLE001 - watching must not die on a KV hiccup
            kv = None
    subject = SUBJECT_EVENTS.format(task_id=task_id)
    subscription = await client.jetstream().subscribe(subject, ordered_consumer=True)
    last_state = ""
    try:
        while True:
            try:
                message = await subscription.next_msg(timeout=5.0)
            except Exception:
                if kv is not None:
                    try:
                        entry = await kv.get(f"task.{task_id}")
                        state = str(json.loads(entry.value).get("state", "")).upper()
                        # Log the observed mesh state on every watch tick (only
                        # on change, so a long-running task stays quiet).
                        if state and state != last_state:
                            last_state = state
                            print(f"watch {task_id}: mesh state {state}", flush=True)
                        if state in {"DONE", "FAILED", "CANCELED", "CANCELLED"}:
                            return f"task.{state.lower()}"
                    except Exception:  # noqa: BLE001 - missing key / decode
                        pass
                continue
            try:
                envelope = json.loads(message.data)
            except json.JSONDecodeError:
                continue
            event = (envelope.get("payload") or {}).get("event", "")
            if event in _TERMINAL_EVENTS:
                return event
    finally:
        await subscription.unsubscribe()


async def _backlog_task_state(
    client, task_id: str, settings: Settings | None = None
) -> str | None:
    """One direct state read for a mesh task (a ``meshctl state`` equivalent).

    Returns the stored state string (e.g. ``RUNNING``, ``WAIT_INPUT``,
    ``DONE``) or None when the id is unknown/unreadable: missing KV record,
    KV hiccup or undecodable payload all mean "no answer", never an error.
    """
    if settings is None:
        settings = Settings()
    try:
        kv = await client.jetstream().key_value(settings.kv_bucket)
        entry = await kv.get(f"task.{task_id}")
        state = str(json.loads(entry.value).get("state", ""))
    except Exception:  # noqa: BLE001 - unknown/unreadable id is None, not a fault
        return None
    return state.upper() or None


async def _backlog_stall(store, backlog_id: str, mesh_task_id: str) -> None:
    """Mark a watched entry stalled: keep the mesh id, spend no attempt.

    ``stalled`` means the watch window expired while the mesh task is still
    alive: the entry keeps its ``mesh_task_id`` so the driver re-watches it
    on the next tick instead of resubmitting, and ``attempts`` is untouched.
    """
    task = await store.get(backlog_id)
    if task is None:
        return
    task.status = "stalled"
    task.mesh_task_id = mesh_task_id
    task.updated_at = datetime.now(UTC).isoformat(timespec="seconds")
    kv = await store._ensure_kv()
    await kv.put(task.id, task.model_dump_json().encode())


async def _backlog_watch_result(client, settings: Settings, driver: str, store, task, mesh_task_id: str) -> str:
    """Watch a mesh task to a terminal event and record the backlog outcome.

    Returns the recorded status (``done``/``failed``/``stalled``). A watch
    timeout is not a task failure (roadmap T3.20): on expiry one direct state
    read decides what happened --

    * terminal state     -> record the reported outcome (done/failed),
    * non-terminal state -> mark the entry stalled (mesh id kept, no attempt
      spent, re-watched on the next tick via the stalled branch of
      ``_driver_cycle``),
    * unknown/unreadable -> record failed.
    """
    try:
        event = await asyncio.wait_for(
            _backlog_watch(client, mesh_task_id, settings), timeout=BACKLOG_WATCH_TIMEOUT_S
        )
    except TimeoutError:
        observed = await _backlog_task_state(client, mesh_task_id, settings)
        print(
            f"{driver}: {task.id} watch timed out after "
            f"{BACKLOG_WATCH_TIMEOUT_S}s (mesh {mesh_task_id}, state {observed or 'unknown'})",
            file=sys.stderr,
            flush=True,
        )
        if observed is None:
            final = "failed"
        elif observed in TERMINAL_STATES:
            final = "done" if observed == "DONE" else "failed"
        else:
            await _backlog_stall(store, task.id, mesh_task_id)
            print(
                f"{driver}: {task.id} -> stalled (mesh {mesh_task_id} still {observed})",
                flush=True,
            )
            return "stalled"
    else:
        final = "done" if event in ("task.done", "state.done") else "failed"
    await store.mark(task.id, final, mesh_task_id=mesh_task_id)
    print(f"{driver}: {task.id} -> {final} (mesh {mesh_task_id})", flush=True)
    return final


async def cmd_backlog_add(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    try:
        store = await _backlog_store(client)
        title = args.title
        prompt = args.prompt or args.title
        if is_bare_ref(title) and is_bare_ref(prompt):
            print(
                f"refusing to add {title!r}: an id is not a task. Pass a title or "
                "--prompt with the deliverable, or reference a roadmap row [T<id>].",
                file=sys.stderr,
            )
            return 2
        task = await store.add(
            title=title,
            prompt=prompt,
            plan_id=args.plan_id or "",
            deps=args.dep or [],
            harness=args.harness or "",
        )
        print(task.id)
        return 0
    finally:
        await client.close()


async def cmd_backlog_list(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    try:
        store = await _backlog_store(client)
        tasks = await store.list()
        if args.plan_id:
            tasks = [t for t in tasks if t.plan_id == args.plan_id]
        if getattr(args, "json", False):
            import json as _json

            print(
                _json.dumps(
                    [
                        {
                            "id": t.id,
                            "status": t.status,
                            "plan_id": t.plan_id,
                            "attempts": t.attempts,
                            "mesh_task_id": t.mesh_task_id,
                            "title": t.title,
                        }
                        for t in tasks
                    ],
                    indent=2,
                )
            )
            return 0
        for t in tasks:
            print(
                f"{t.id}  {t.status:<8}  plan={t.plan_id or '-':<12} "
                f"attempts={t.attempts}/{MAX_ATTEMPTS}  "
                f"mesh={t.mesh_task_id or '-':<20}  {t.title}"
            )
        if not tasks:
            print("backlog empty")
        return 0
    finally:
        await client.close()


def _mesh_dep_checker(settings: Settings) -> Callable[[str], Awaitable[bool]]:
    """Resolve deps that reference mesh task ids (not backlog ids).

    Satisfied when the mesh task is in a terminal state (done, failed or
    cancelled): backlog deps injected as mesh ids express ordering, not a
    success gate — a terminal-failed attempt is followed by backlog
    strong-retries, and blocking on it deadlocks the driver forever (see
    docs/roadmap.md). Unknown ids stay blocked.
    """
    snapshots: dict[str, bool] | None = None

    async def check(dep: str) -> bool:
        nonlocal snapshots
        if dep.startswith("b-"):
            return False
        if snapshots is None:
            bus = Bus(settings)
            try:
                await bus.connect()
                snapshot_list = await bus.list_tasks()
            finally:
                await bus.close()
            snapshots = {
                s.task_id: s.state in TERMINAL_STATES for s in snapshot_list
            }
        return snapshots.get(dep, False)

    return check


MESH_NOT_READY_BACKOFF_S = 5.0


def is_mesh_not_ready(exc: BaseException) -> bool:
    """True when a submit failed because nothing answers on the subject yet."""
    text = str(exc).lower()
    return "no responders" in text


async def _release_claim(store, backlog_id: str) -> None:
    """Put a claimed entry back to planned without touching its attempt budget."""
    task = await store.get(backlog_id)
    if task is None:
        return
    task.status = "planned"
    task.claimant = ""
    task.claimed_at = ""
    task.mesh_task_id = ""
    kv = await store._ensure_kv()
    await kv.put(task.id, task.model_dump_json().encode())


_TASK_MARKER = re.compile(r"\[(T[\d.]+)\]")


def _roadmap_claim_block(title: str, roadmap_text: str) -> str | None:
    """Thin delegation to the single driver gate implementation.

    See :func:`memnc.board_feed.claim_block` for the gate semantics: None
    means the claim is allowed, a string is the block reason.
    """
    return claim_block(title, roadmap_text)


async def _resolve_backlog_task_text(
    store, title: str, prompt: str, roadmap_text: str
) -> tuple[str, str] | None:
    """Expand a reference-only entry into real task text.

    A backlog entry that contains nothing but an id (``b-1a2b3c4d``) reaches the
    planner as the id alone: no section, no deliverable, so it asks what the
    workspace is supposed to contain and burns a coder run. Follow the
    reference (at most three hops) to something actionable:

    1. the referenced backlog entry's own title/prompt,
    2. a ``[T<id>]`` roadmap marker -> the roadmap row's title + evidence.

    Returns ``(title, prompt)`` or None when nothing substantive is found.
    """
    from .board import get_task

    current_title = (title or "").strip()
    current_prompt = (prompt or "").strip()
    visited: set[str] = set()
    for _ in range(3):
        marker = _TASK_MARKER.search(current_title) or _TASK_MARKER.search(current_prompt)
        if marker:
            try:
                row = get_task(roadmap_text, marker.group(1))
            except KeyError:
                return None
            lines = [f"Roadmap {row['id']}: {row['title']}"]
            if row.get("evidence"):
                lines.append(f"Context from the roadmap: {row['evidence']}")
            lines.append(
                "Read docs/roadmap.md first for this task's section and implement it. "
                "Change only what this task requires."
            )
            return f"[{row['id']}] {row['title']}".strip(), "\n".join(lines)
        # A substantive prompt is all we need; an id-only title is cosmetic.
        if current_prompt and not is_bare_ref(current_prompt):
            return (current_title or current_prompt), current_prompt
        ref = ""
        for candidate in (current_title, current_prompt):
            match = BARE_REF_RE.match(candidate)
            if match:
                ref = match.group(1)
                break
        if not ref:
            return None
        if ref in visited:
            return None
        visited.add(ref)
        entry = await store.get(ref)
        if entry is None:
            return None
        current_title, current_prompt = entry.title.strip(), entry.prompt.strip()
    return None


async def _ensure_cleanup_task(store, count: int, cap: int, branches: list[str]):
    """Queue a cleanup (drain) backlog task if none is already pending. Idempotent.

    The branch-cap gate calls this when the cap is reached: instead of starting
    new work it ensures a drain task exists (``cleanup=True`` -> gate-exempt and
    sorted first), so the Planner/Worker can consolidate the open branches and
    drop the count. Returns the task id, or ``None`` on failure.
    """
    try:
        tasks = await store.list()
    except Exception as exc:  # noqa: BLE001 - queueing must not crash the driver
        print(f"branch-cap: cannot list backlog for cleanup task ({exc})", flush=True)
        return None
    for t in tasks:
        if getattr(t, "cleanup", False) and t.status in ("planned", "claimed"):
            return t.id  # a drain is already queued or in flight
    recent = ", ".join(branches[:cap]) if branches else "?"
    title = f"branch-cap drain: consolidate {count} open mem-* branches"
    prompt = (
        f"The parallel mem-* branch cap ({cap}) is reached with {count} open "
        f"(unmerged) branches: {recent}. Consolidate them into a single PR so "
        f"they can land and the count drops below the cap. Run "
        f"scripts/mesh-consolidate.sh (DRY=1 first, then the real run) from the "
        f"repo root. Do NOT start new feature work while the cap is reached."
    )
    try:
        task = await store.add(title, prompt=prompt, cleanup=True)
        print(f"branch-cap: queued cleanup task {task.id}", flush=True)
        return task.id
    except Exception as exc:  # noqa: BLE001
        print(f"branch-cap: failed to queue cleanup task ({exc})", flush=True)
        return None


# Last escalation signature per driver. The driver loop ticks every few
# seconds; without this an unchanged branch-cap block would publish a fresh
# Telegram card on every idle tick.
_BC_LAST_ESCALATION: dict[str, tuple] = {}


def _branch_cap_should_escalate(driver: str, sig: tuple, state: dict | None = None) -> bool:
    """True once per distinct blocked state; identical repeats stay quiet.

    ``state`` is injectable for tests; production uses ``_BC_LAST_ESCALATION``.
    """
    table = _BC_LAST_ESCALATION if state is None else state
    if table.get(driver) == sig:
        return False
    table[driver] = sig
    return True


async def _branch_cap_escalate(
    client, settings: Settings, driver: str,
    count: int, cap: int, branches: list[str],
) -> None:
    """Surface the blocked state (best effort; never raises).

    Logging is the reliable channel; a mesh event on ``mesh.control.branch_cap``
    gives operators/tools visibility. Neither may break the driver cycle.
    """
    recent = ", ".join(branches[:cap]) if branches else "?"
    msg = (
        f"branch-cap: {count}/{cap} open mem-* branches — new claims blocked, "
        f"drain queued. open: {recent}"
    )
    print(f"{driver}: {msg}", flush=True)
    try:
        payload = json.dumps({
            "event": "branch_cap_reached",
            "count": count,
            "cap": cap,
            "open_branches": branches,
            # Numbered options the Telegram observer renders as buttons
            # (src/memnc/telegram.py: branch_cap_buttons). Order comes from
            # the BranchCapAction enum — the single source of truth shared
            # with the answer-side index mapping (_branch_cap_apply_option).
            "options": [_BRANCH_CAP_CARD_TEXT[a] for a in BranchCapAction],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }).encode()
        await client.publish(SUBJECT_BRANCH_CAP, payload)
    except Exception:  # noqa: BLE001 - escalation must not break the driver
        pass


# Card text per numbered option; keyed by the enum so a missing/extra option
# fails loudly (KeyError) instead of silently desyncing the card numbering.
_BRANCH_CAP_CARD_TEXT = {
    BranchCapAction.WAIT: "Wait — the drain task is queued, re-check next cycle",
    BranchCapAction.PARK_OLDEST: "Park the oldest mem-* branch now (frees one slot)",
    BranchCapAction.AUTO_PARK_ON: "Enable auto-park: park the oldest on every future cap hit",
}


async def _branch_cap_kv(client, settings: Settings):
    """KeyValue handle for runtime branch-cap overrides, or None."""
    try:
        js = client.jetstream()
        try:
            return await js.key_value(settings.kv_bucket)
        except Exception:  # noqa: BLE001 - bucket missing -> create it
            from nats.js.api import KeyValueConfig

            return await js.create_key_value(
                KeyValueConfig(
                    bucket=settings.kv_bucket,
                    replicas=getattr(settings, "nats_kv_replicas", 1),
                    history=10,
                )
            )
    except Exception:  # noqa: BLE001 - jetstream down
        return None


async def _branch_cap_apply_text(client, settings: Settings, text: str) -> str:
    """Apply one free-text branch-cap answer; returns a short status line.

    Recognised: ``cap <N>`` (raise the cap via KV override), ``park``
    (park the oldest branch), ``auto-park on|off`` (KV override). Anything
    else is reported back as unrecognized, never silently dropped.
    """
    kv = await _branch_cap_kv(client, settings)
    low = text.strip().lower()
    words = text.strip().split()
    if low.startswith("cap ") and len(words) == 2 and words[1].isdigit():
        n = int(words[1])
        if n <= 0:
            return "cap must be > 0"
        if kv is None:
            return "no KV — cap override not stored"
        await kv.put(BC_CAP_OVERRIDE_KEY, str(n).encode())
        return f"cap override set to {n}"
    if low.replace("-", " ") in ("auto park on", "auto park off"):
        if kv is None:
            return "no KV — auto-park not stored"
        on = low.endswith("on")
        await kv.put(BC_AUTO_PARK_KEY, b"1" if on else b"0")
        return "auto-park " + ("enabled" if on else "disabled")
    if low == "park":
        try:
            from . import branch_cap as _bc
            repo = _bc.resolve_repo(settings)
            if repo is None:
                return "no repo — cannot park"
            parked = await _bc.auto_park_oldest(repo, settings.branch_main_ref, 1)
            return f"parked: {', '.join(parked)}" if parked else "nothing to park"
        except Exception as exc:  # noqa: BLE001
            return f"park failed: {exc}"
    return f"unrecognized answer: {text[:60]!r}"


async def _branch_cap_apply_option(client, settings: Settings, idx: int) -> str:
    """Apply one numbered branch-cap option (index into BranchCapAction)."""
    actions = list(BranchCapAction)
    if idx < 0 or idx >= len(actions):
        return f"option {idx + 1} out of range"
    action = actions[idx]
    if action is BranchCapAction.WAIT:
        return "wait — next cycle re-checks the cap"
    if action is BranchCapAction.PARK_OLDEST:
        try:
            from . import branch_cap as _bc
            repo = _bc.resolve_repo(settings)
            if repo is None:
                return "no repo — cannot park"
            parked = await _bc.auto_park_oldest(repo, settings.branch_main_ref, 1)
            return f"parked: {', '.join(parked)}" if parked else "nothing to park"
        except Exception as exc:  # noqa: BLE001
            return f"park failed: {exc}"
    if action is BranchCapAction.AUTO_PARK_ON:
        kv = await _branch_cap_kv(client, settings)
        if kv is None:
            return "no KV — auto-park not stored"
        await kv.put(BC_AUTO_PARK_KEY, b"1")
        return "auto-park enabled"
    return f"unhandled action {action!r}"


async def _branch_cap_consume_answers(client, settings: Settings) -> None:
    """Apply branch-cap answers queued by the Telegram observer (best effort).

    The observer (src/memnc/telegram.py) writes one KV key per answer into
    ``settings.kv_bucket``: ``ctrl.branch_cap.answer.<ms>`` carrying
    ``{"answer": {"kind": "option"|"text", ...}, ...}``. Keys are consumed
    oldest-first and deleted after processing, so each answer applies
    exactly once. Never raises — a broken queue must not stall the driver.
    """
    try:
        kv = await _branch_cap_kv(client, settings)
        if kv is None:
            return
        try:
            # nats-py applies filters as a plain substring test, so the
            # prefix itself (no wildcard) is the right filter expression.
            keys = await kv.keys(filters=[BC_ANSWER_PREFIX])
        except Exception:  # noqa: BLE001 - old server ignoring filters
            keys = []
        keys = sorted(k for k in keys if k.startswith(BC_ANSWER_PREFIX))
        for key in keys:
            try:
                entry = await kv.get(key)
                data = json.loads(entry.value.decode())
                answer = data.get("answer") or {}
                via = data.get("via", "?")
                if answer.get("kind") == "option":
                    status = await _branch_cap_apply_option(
                        client, settings, int(answer.get("idx", -1))
                    )
                elif answer.get("kind") == "text":
                    status = await _branch_cap_apply_text(
                        client, settings, str(answer.get("text", ""))
                    )
                else:
                    status = "malformed answer, skipped"
                print(f"branch-cap answer [{via}]: {status}", flush=True)
            except Exception as exc:  # noqa: BLE001 - one bad key must not block the rest
                print(f"branch-cap answer {key} failed: {exc}", file=sys.stderr, flush=True)
            finally:
                try:
                    await kv.delete(key)
                except Exception:  # noqa: BLE001
                    pass
    except Exception as exc:  # noqa: BLE001
        print(f"branch-cap answer queue unreadable: {exc}", file=sys.stderr, flush=True)


async def _driver_cycle(client, settings: Settings, driver: str) -> bool:
    """One claim->submit->watch->mark cycle. Returns True when work was done."""
    store = await _backlog_store(client)
    # Branch-cap answers from Telegram (numbered options / free text) are
    # applied before the gate, so a "cap <N>" or "park" answer takes effect
    # in the same cycle it arrives.
    await _branch_cap_consume_answers(client, settings)
    # A stalled entry (watch timed out while its mesh task is still alive) is
    # re-watched, not resubmitted: it keeps its mesh id and attempt budget.
    stalled = next(
        (t for t in await store.list() if t.status == "stalled" and t.mesh_task_id),
        None,
    )
    if stalled is not None:
        print(f"{driver}: re-watching stalled {stalled.id} (mesh {stalled.mesh_task_id})", flush=True)
        await _backlog_watch_result(client, settings, driver, store, stalled, stalled.mesh_task_id)
        return True
    # --- branch-cap drain gate: cap parallel mem-* task
    # branches. At the cap, block new claims and instead ensure a cleanup drain
    # is queued. Drain tasks (cleanup=True) are gate-exempt and sorted first, so
    # the cap can never deadlock against its own trigger. cap<=0 = gate off.
    # Runtime overrides from Telegram answers (KV; absent = config value).
    cap = int(getattr(settings, "branch_cap", 0) or 0)
    auto_park_on = bool(getattr(settings, "branch_auto_park", False))
    _ov_kv = await _branch_cap_kv(client, settings)
    if _ov_kv is not None:
        try:
            _e = await _ov_kv.get(BC_CAP_OVERRIDE_KEY)
            cap = max(int(_e.value.decode(errors="replace") or "0"), 0)
        except Exception:  # noqa: BLE001 - no override stored -> keep config cap
            pass
        try:
            _e = await _ov_kv.get(BC_AUTO_PARK_KEY)
            if _e is not None:
                auto_park_on = _e.value.decode(errors="replace").strip() == "1"
        except Exception:  # noqa: BLE001 - no override stored -> keep config value
            pass
    if cap > 0:
        from . import branch_cap as _bc

        repo = _bc.resolve_repo(settings)
        if repo is not None:
            main_ref = getattr(settings, "branch_main_ref", "main") or "main"
            try:
                open_branches = await _bc.list_open_mem_branches(repo, main_ref)
            except Exception as exc:  # noqa: BLE001 - counting must never break the driver
                print(f"{driver}: branch-cap count failed ({exc}); proceeding", flush=True)
                open_branches = []
            if len(open_branches) >= cap:
                candidate = await store.peek_next_claimable(dep_checker=_mesh_dep_checker(settings))
                if candidate is not None and getattr(candidate, "cleanup", False):
                    pass  # next claim is the drain task -> let the normal flow take it
                else:
                    await _ensure_cleanup_task(store, len(open_branches), cap, open_branches)
                    sig = (len(open_branches), cap, tuple(open_branches))
                    if _branch_cap_should_escalate(driver, sig):
                        await _branch_cap_escalate(
                            client, settings, driver, len(open_branches), cap, open_branches,
                        )
                    if auto_park_on:
                        parked = await _bc.auto_park_oldest(
                            repo, main_ref, len(open_branches) - cap + 1,
                        )
                        if parked:
                            print(
                                f"{driver}: branch-cap auto-parked {len(parked)}: {', '.join(parked)}",
                                flush=True,
                            )
                    return False
            else:
                # Below the cap: the next block is a new episode and must
                # escalate again.
                _BC_LAST_ESCALATION.pop(driver, None)
    claimed = await store.next_claimable(driver, dep_checker=_mesh_dep_checker(settings))
    if claimed is None:
        return False
    from .board import ROADMAP

    try:
        roadmap_text = ROADMAP.read_text(encoding="utf-8")
    except OSError:
        roadmap_text = ""
    block = _roadmap_claim_block(claimed.title, roadmap_text)
    if block is not None:
        print(
            f"{driver}: {claimed.id} BLOCKED by {block}; marking done (not submitted)",
            flush=True,
        )
        await store.mark(claimed.id, "done")
        return True
    if is_bare_ref(claimed.title) or is_bare_ref(claimed.prompt):
        resolved = await _resolve_backlog_task_text(
            store, claimed.title, claimed.prompt, roadmap_text
        )
        if resolved is None:
            print(
                f"{driver}: {claimed.id} carries only a reference "
                f"({claimed.title.strip()!r}) and resolves to nothing; marking failed",
                file=sys.stderr,
                flush=True,
            )
            await store.mark(claimed.id, "failed")
            return True
        new_title, new_prompt = resolved
        print(
            f"{driver}: {claimed.id} reference resolved -> {new_title}",
            flush=True,
        )
        updated = await store.retitle(claimed.id, title=new_title, prompt=new_prompt)
        if updated is not None:
            claimed = updated
    print(f"{driver}: claimed {claimed.id} ({claimed.title})", flush=True)
    try:
        mesh_task_id = await _backlog_submit(
            client,
            settings,
            claimed.prompt,
            prefer_node=claimed.prefer_node,
            harness=claimed.harness,
            context=_roadmap_context(claimed.prompt),
        )
        await store.mark(claimed.id, "claimed", mesh_task_id=mesh_task_id)
        final = await _backlog_watch_result(client, settings, driver, store, claimed, mesh_task_id)
    except Exception as exc:  # noqa: BLE001 - failed submission burns one attempt
        if is_mesh_not_ready(exc):
            # "no responders" means nothing is subscribed to the submit subject
            # yet (orchestrator still starting). Burning an attempt here cost 43
            # backlog entries in one second on 2026-11-28: re-plan and wait.
            await _release_claim(store, claimed.id)
            print(f"{driver}: {claimed.id} -> planned again (mesh api not ready: {exc})", flush=True)
            await asyncio.sleep(MESH_NOT_READY_BACKOFF_S)
            return True
        final = "failed"
        await store.mark(claimed.id, "failed")
        print(f"{driver}: {claimed.id} -> failed ({exc})", flush=True)
    # Weak->strong routing: one-shot strong-node retry after the attempts
    # budget is exhausted (mark() flips back to planned while budget lasts).
    if final == "failed":
        task = await store.get(claimed.id)
        if task and should_strong_retry(task, settings.strong_node):
            retry = make_strong_retry(task, settings.strong_node)
            await store.add(
                title=retry.title,
                prompt=retry.prompt,
                plan_id=retry.plan_id,
                deps=retry.deps,
                prefer_node=retry.prefer_node,
                strong_retry=True,
                harness=retry.harness,
            )
            print(
                f"{driver}: strong-retry queued (prefer {retry.prefer_node}) for {claimed.id}",
                flush=True,
            )
    return True


async def _backlog_plan(args: argparse.Namespace, settings: Settings) -> int:
    """Decompose a plan text into backlog entries sharing a plan_id."""
    tasks = decompose_plan(args.plan)
    if not tasks:
        print("error: plan text is empty", file=sys.stderr)
        return 1
    if args.dry_run:
        for i, text in enumerate(tasks, 1):
            print(f"{i}. {text}")
        return 0

    client = await _connect(settings)
    try:
        store = await _backlog_store(client)
        prev_id = ""
        for i, text in enumerate(tasks, 1):
            words = text.split()
            title = " ".join(words[:8]) + ("..." if len(words) > 8 else "")
            deps = [prev_id] if args.chain and prev_id else []
            task = await store.add(
                title=title, prompt=text, plan_id=args.plan_id, deps=deps,
                harness=args.harness or "",
            )
            prev_id = task.id
            print(f"added {task.id} [{i}/{len(tasks)}] deps={deps} {title}")
        return 0
    finally:
        await client.close()


async def cmd_roadmap_sync(args: argparse.Namespace, settings: Settings) -> int:
    """Report the roadmap's open rows; optionally mirror them into the backlog.

    Report-only by default: ``board_feed.BoardFeeder`` owns the open rows
    (☐/🟡) and dispatches them itself, so a row the feeder owns never enters
    the backlog — one owner per board row. ``--mirror-board-rows`` restores
    the old import behaviour (copy open rows into memnc-backlog with
    ``[T<id>]`` titles, idempotent via that marker), but it creates a second
    dispatcher for those rows.
    """
    from pathlib import Path

    path = Path(args.file).expanduser()
    rows = open_tasks(path.read_text(encoding="utf-8"))
    for row in rows:
        print(f"{row.status} {row.task_id}  {row.epic}: {row.title}")
    if not args.mirror_board_rows:
        print(
            f"roadmap-sync: {len(rows)} open row(s); "
            "board_feed.BoardFeeder dispatches them (nothing added to the backlog)"
        )
        return 0
    print(
        "warning: --mirror-board-rows copies the open rows into memnc-backlog; "
        "board_feed.BoardFeeder already dispatches them, so this creates a "
        "second dispatcher for those rows"
    )
    client = await _connect(settings)
    try:
        store = await _backlog_store(client)
        existing = await store.list()
        pending = missing_roadmap_rows(rows, [t.title for t in existing])
        if args.dry_run:
            for row in pending:
                print(f"{row.status} {row.task_id}  {row.epic}: {row.title}")
            print(f"--dry-run: {len(pending)} of {len(rows)} open rows would be added")
            return 0
        for row in pending:
            task = await store.add(
                title=row.backlog_title(),
                prompt=row.backlog_prompt(),
                plan_id=args.plan_id,
            )
            print(f"{task.id}  {row.task_id}  {row.title}")
        print(
            f"roadmap-sync: {len(pending)} added, "
            f"{len(rows) - len(pending)} already in the backlog"
        )
        return 0
    finally:
        await client.close()


def cmd_backlog_plan(args: argparse.Namespace, settings: Settings):
    return _backlog_plan(args, settings)


async def cmd_steer(args: argparse.Namespace, settings: Settings) -> int:
    """Deterministic steering brief (see memnc.steer)."""
    from .steer import collect, render

    brief = await collect(settings)
    if args.json:
        import json as _json

        print(
            _json.dumps(
                {
                    "mesh_up": brief.mesh_up,
                    "driver": brief.driver,
                    "active": brief.active,
                    "wait_input": brief.wait_input,
                    "stuck": brief.stuck,
                    "backlog_exhausted": brief.exhausted,
                    "needs_attention": brief.needs_attention,
                },
                indent=2,
            )
        )
    else:
        print(render(brief))
    return 0


async def cmd_backlog_reset(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    try:
        store = await _backlog_store(client)
        task = await store.get(args.backlog_id)
        if task is None:
            print("not found")
            return 1
        task.status = "planned"
        task.claimant = ""
        task.claimed_at = ""
        task.mesh_task_id = ""
        if args.reset_attempts:
            # After an outage every entry may sit at MAX_ATTEMPTS; without this
            # a reset lands in `planned` but the next failure re-fails it at once.
            task.attempts = 0
        task.updated_at = datetime.now(UTC).isoformat(timespec="seconds")
        kv = await store._ensure_kv()
        await kv.put(task.id, task.model_dump_json().encode())
        print(f"{task.id} -> planned")
        return 0
    finally:
        await client.close()


async def cmd_backlog_del(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    try:
        store = await _backlog_store(client)
        deleted = await store.delete(args.backlog_id, force=args.force)
        if not deleted:
            print("not found")
            return 1
        print(f"deleted {args.backlog_id}")
        return 0
    except ValueError as exc:
        print(f"refused: {exc}")
        return 1
    finally:
        await client.close()


async def _maybe_wake_idle(
    get_store, settings: Settings, waker: WolWaker
) -> bool:
    """P4 slice 3: planned backlog work + WOL config -> wake the reserve host.

    ``get_store`` is a zero-arg callable returning the BacklogStore (in the
    driver loop: a partial of ``_backlog_store`` over the connected client).
    Throttling lives in the WolWaker, so an idle loop cannot flood the
    sleeping host with packets.
    """
    if not waker.enabled:
        return False
    result = get_store() if callable(get_store) else get_store
    store = await result if inspect.isawaitable(result) else result
    planned = [t for t in await store.list() if t.status == "planned"]
    if not planned:
        return False
    sent = waker.maybe_wake()
    if sent:
        print(f"backlog: {len(planned)} planned -> WOL packet sent", flush=True)
    return sent


async def _ensure_nightly_bench(store: BacklogStore) -> None:
    """Seed the opt-in nightly bench entry (MEMNC_BENCH_NIGHTLY=1).

    Hard-tier-only by design so nightly runs stay cheap.
    Deduplicates by title: the entry is added once, not every driver cycle.
    """
    for task in await store.list():
        if task.title == NIGHTLY_BENCH_TITLE:
            return
    await store.add(title=NIGHTLY_BENCH_TITLE, prompt=NIGHTLY_BENCH_PROMPT)
    print(f"nightly bench enabled: seeded {NIGHTLY_BENCH_TITLE!r}", flush=True)


async def cmd_backlog_run(args: argparse.Namespace, settings: Settings) -> int:
    client = await _connect(settings)
    waker = WolWaker(settings.wol_mac, settings.wol_min_interval_s)
    try:
        driver = args.driver or f"driver-{settings.node_name}"
        if bench_nightly_enabled():
            await _ensure_nightly_bench(await _backlog_store(client))
        if args.once:
            return 0 if await _driver_cycle(client, settings, driver) else 0
        while True:
            try:
                worked = await _driver_cycle(client, settings, driver)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                print(f"driver error: {exc}", file=sys.stderr, flush=True)
                worked = False
            if not worked:
                await _maybe_wake_idle(lambda: _backlog_store(client), settings, waker)
                await asyncio.sleep(args.idle_sleep)
    finally:
        await client.close()


async def cmd_board_feed(args: argparse.Namespace, settings: Settings) -> int:
    """Bridge the roadmap board into the mesh pipeline (reconcile + fill)."""
    from pathlib import Path

    from .board_feed import FeedStore, InProcessBoard, MCPBoard

    store = FeedStore(Path(settings.experience_store_path).parent / "board-feed.json")
    roadmap = Path(args.file)
    if args.mcp:
        board = MCPBoard(roadmap, write=not args.dry_run)
        await board.__aenter__()
        try:
            return await _feed_loop(args, settings, board, store)
        finally:
            await board.__aexit__(None, None, None)
    return await _feed_loop(args, settings, InProcessBoard(roadmap, write=not args.dry_run), store)


async def _feed_loop(args, settings: Settings, board, store) -> int:
    from . import projects as project_registry
    from .board_feed import BoardFeeder, Submission

    registry = project_registry.load()

    # --dry-run previews the board only; it must not need a reachable mesh.
    bus = None if args.dry_run else Bus(settings)
    if bus is not None:
        await bus.connect()

    async def submit(item: Submission) -> str:
        if bus is None:
            raise RuntimeError("dry run: no submit")
        needs = TaskNeeds(labels=list(item.labels)) if item.labels else None
        submission = TaskSubmission(
            task=item.text, claimable=args.mode == "pull", needs=needs
        )
        response = await bus.nc.request(  # type: ignore[union-attr]
            SUBJECT_SUBMIT_NODE.format(node=settings.node_name),
            submission.model_dump_json().encode(),
            timeout=10,
        )
        data = json.loads(response.data)
        if "error" in data:
            raise RuntimeError(data["error"])
        return str(data["task_id"])

    async def snapshot(task_id: str):
        if bus is None:
            return None
        return await bus.get_snapshot(task_id)

    feeder = BoardFeeder(
        board,
        submit,
        snapshot,
        store,
        capacity=args.capacity,
        mode=args.mode,
        max_attempts=args.max_attempts,
        dry_run=args.dry_run,
        projects=registry,
    )
    try:
        while True:
            result = await feeder.tick()
            print(json.dumps(result.summary(), indent=2), flush=True)
            if args.once:
                return 0
            await asyncio.sleep(args.interval)
    finally:
        if bus is not None:
            await bus.close()


def cmd_wol(args: argparse.Namespace, settings: Settings) -> int:
    mac = args.mac or settings.wol_mac
    if not mac:
        print("no MAC: pass --mac or set WOL_MAC", file=sys.stderr)
        return 2
    try:
        send_wol(mac)
    except ValueError as exc:
        print(f"invalid MAC: {exc}", file=sys.stderr)
        return 2
    print(f"WOL packet sent to {mac}")
    return 0


SMOKE_PROMPT = "Create hello.py that prints hello, run it, report the output"


async def cmd_harness_smoke(args: argparse.Namespace, settings: Settings) -> int:
    """Measure one coder harness in isolation against a throwaway workspace.

    Runs the fixed smoke prompt exactly once through the existing
    ``Harness.run`` path (the same execution path the worker uses), enforces
    ``--timeout`` around the run, and prints a single JSON result object.
    """
    # Falling back to pi's host-wide defaultProvider sent the smoke at a
    # long-dead ollama endpoint ("Connection error." x4). Use the mesh's coder
    # model, which is what the worker would run.
    model = args.model or settings.model_coder
    ok = True
    tool_steps = 0
    error: str | None = None
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="meshctl-harness-smoke-") as tmpdir:
        workspace = Path(tmpdir)
        try:
            harness = _make_smoke_harness(args.harness, model, settings)
            result = await asyncio.wait_for(
                harness.run(SMOKE_PROMPT, workspace, timeout_s=args.timeout),
                timeout=args.timeout,
            )
            tool_steps = int(getattr(result, "tool_events", 0) or 0)
            ok = bool(result.ok)
            if not ok:
                error = result.error or result.summary or "harness reported ok=false"
        except TimeoutError:
            ok = False
            error = f"timeout after {args.timeout}s"
        except Exception as exc:  # noqa: BLE001
            ok = False
            error = f"{type(exc).__name__}: {exc}"
    duration_s = round(time.monotonic() - started, 3)
    print(
        json.dumps(
            {
                "harness": args.harness,
                "model": model,
                "ok": ok,
                "tool_steps": tool_steps,
                "duration_s": duration_s,
                "error": error,
            }
        )
    )
    return 0 if ok else 1


def _make_smoke_harness(name: str, model: str, settings: Settings):
    """Resolve a harness for the smoke run, propagating the model tag best-effort.

    Mirrors the worker's resolution: the in-proc harness needs a backend, the
    discuss harness needs its model list; everything else takes just the model
    tag. If a harness rejects the model kwarg we retry without it and the tag
    is echoed in the JSON output instead.
    """
    if name == "inproc":
        if model:
            settings.model_coder = model
        return get_harness("inproc", model=model, backend=make_backend(settings))
    if name == "discuss":
        models = [model] if model else list(settings.discuss_models or [])
        return get_harness(
            name,
            model=model or (settings.model_coder or ""),
            backend=make_backend(settings),
            discuss_models=models,
            judge_model=settings.judge_model,
        )
    try:
        return get_harness(name, model=model)
    except TypeError:
        return get_harness(name)


def _ssh_broker(args: argparse.Namespace) -> SSHBroker:
    """Build the SSH broker over the CLI state dir (default ~/.memnc).
    The broker holds no key material; it only parks requests and records
    human decisions."""
    return SSHBroker(state_dir=Path(args.state_dir).expanduser())


def _approver_name(args: argparse.Namespace) -> str:
    return args.approver or getpass.getuser()


async def cmd_ssh_request(args: argparse.Namespace, _settings: Settings) -> int:
    """Submit an SSH-use request; it stays PENDING until a human decides."""
    broker = _ssh_broker(args)
    requester = args.requester or getpass.getuser()
    try:
        req = broker.submit(
            target_host=args.host,
            command=args.command,
            requester=requester,
            task_id=args.task_id,
        )
    except BrokerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(req.request_id)
    return 0


async def cmd_ssh_approve(args: argparse.Namespace, _settings: Settings) -> int:
    broker = _ssh_broker(args)
    approver = _approver_name(args)
    try:
        req = broker.approve_request(args.request_id, approver=approver)
    except (RequestNotFound, RequestNotExecutable) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"approved {req.request_id} ({req.target_host}) as {approver}")
    return 0


async def cmd_ssh_deny(args: argparse.Namespace, _settings: Settings) -> int:
    broker = _ssh_broker(args)
    approver = _approver_name(args)
    try:
        req = broker.deny_request(args.request_id, approver=approver, note=args.reason)
    except (RequestNotFound, RequestNotExecutable) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"denied {req.request_id} as {approver}")
    return 0


async def cmd_ssh_pending(args: argparse.Namespace, _settings: Settings) -> int:
    broker = _ssh_broker(args)
    pending = broker.pending()
    if not pending:
        print("no pending SSH requests")
        return 0
    for req in pending:
        print(
            f"{req.request_id}\t{req.target_host}\t{req.command}\t"
            f"{req.requester}\t{req.task_id}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meshctl")
    subparsers = parser.add_subparsers(dest="command", required=True)

    submit = subparsers.add_parser("submit", help="submit a task")
    submit.add_argument("task")
    submit.add_argument("--context", default="")
    submit.add_argument(
        "--after",
        action="append",
        default=None,
        metavar="TASK_ID",
        help=(
            "hold this task until TASK_ID is DONE (repeatable); it stays in "
            "RECEIVED and becomes claimable automatically — never start a "
            "sibling before its prerequisite's output exists"
        ),
    )
    submit.add_argument(
        "--watch", action="store_true", help="follow the task's events until it finishes"
    )
    submit.add_argument(
        "--fanout", action="store_true", help="split the plan into independent subtasks"
    )
    submit.add_argument(
        "--claimable",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "leave the task claimable in RECEIVED so an agent can pick it up "
            "(default). --no-claimable makes the orchestrator drive it instead, "
            "which only works when dispatch is enabled."
        ),
    )
    submit.add_argument(
        "--node", default=None, help="target orchestrator node (default: local node)"
    )
    submit.add_argument(
        "--needs-vram", type=float, default=0.0, help="VRAM (GB) the claiming node must have"
    )
    submit.add_argument(
        "--prefer",
        default="",
        help="Weak->strong routing: node_name prefix the task prefers",
    )
    submit.add_argument(
        "--needs-model", default="", help="model name the claiming node must serve"
    )
    submit.add_argument(
        "--needs-role", action="append", default=None, help="allowed claiming role (repeatable)"
    )
    submit.add_argument(
        "--gate",
        default="never",
        choices=["always", "fail", "never"],
        help="human approval gate at the critique step",
    )
    submit.add_argument(
        "--harness", default="", help="14.14: coder harness for this task (e.g. pi); empty = node default"
    )
    submit.set_defaults(func=cmd_submit)

    gate = subparsers.add_parser(
        "gate", help="approve/reject a task parked at the approval gate"
    )
    gate.add_argument("action", choices=["approve", "reject"])
    gate.add_argument("task_id", help="parked task id (prefix not supported)")
    gate.add_argument("--by", default="meshctl")
    gate.set_defaults(func=cmd_gate)

    answer = subparsers.add_parser(
        "answer", help="reply to a task parked in WAIT_INPUT (agent asked)"
    )
    answer.add_argument("task_id", help="task id (prefix match)")
    answer.add_argument("text", nargs="+", help="the human's reply")
    answer.add_argument("--by", default="meshctl")
    answer.set_defaults(func=cmd_answer)

    pause = subparsers.add_parser("pause", help="stop a node from claiming work")
    pause.add_argument("node")
    pause.add_argument("--by", default="meshctl")
    pause.set_defaults(func=cmd_pause, verb="pause_node")

    resume = subparsers.add_parser("resume", help="let a paused node claim again")
    resume.add_argument("node")
    resume.add_argument("--by", default="meshctl")
    resume.set_defaults(func=cmd_pause, verb="resume_node")

    roster = subparsers.add_parser("roster", help="list live node capabilities")
    roster.set_defaults(func=cmd_roster)

    update = subparsers.add_parser(
        "update", help="re-poll the newest memnc on the nodes over NATS"
    )
    update.add_argument("--check", action="store_true", help="compare roster versions with the host")
    update.add_argument("--nodes", default="", help="comma separated node ids (default: all)")
    update.add_argument("--ref", default="main")
    update.add_argument("--force", action="store_true", help="update even with active tasks")
    update.add_argument("--dry-run", action="store_true")
    update.add_argument("--wait", type=int, default=0, help="seconds to follow status events")
    update.add_argument("--drain-timeout", type=int, default=900, help="seconds to wait for idle")
    update.set_defaults(func=cmd_update)

    exp = subparsers.add_parser(
        "exp", help="15.3 item 5: read the automated experience store"
    )
    exp.add_argument("--topic", default=None, help="only bullets in TOPIC")
    exp.add_argument(
        "--limit", type=int, default=50, help="max bullets to print (default 50)"
    )
    exp.set_defaults(func=cmd_exp)

    dream = subparsers.add_parser(
        "dream", help="14.13 Step 6: nightly dreaming pass (dry-run default)"
    )
    dream_mode = dream.add_mutually_exclusive_group()
    dream_mode.add_argument(
        "--dry-run", action="store_true", help="print bullets only (default)"
    )
    dream_mode.add_argument(
        "--apply", action="store_true", help="merge bullets into the experience store"
    )
    dream.set_defaults(func=cmd_dream)

    obslast = subparsers.add_parser(
        "obslast", help="14.13 step 2: latest deposited task observations"
    )
    obslast.add_argument("--model", default=None, help="only tasks served by MODEL")
    obslast.add_argument("--limit", type=int, default=10)
    obslast.set_defaults(func=cmd_obslast)
    ask = subparsers.add_parser(
        "ask", help="M11d: ask a natural-language question about the mesh"
    )
    ask.add_argument("question", help="the question, in quotes")
    ask.set_defaults(func=cmd_ask)


    pheromone = subparsers.add_parser(
        "pheromone", help="14.15.10: pheromone routing field (ACO scores)"
    )
    pheromone.add_argument("--task-type", default=None, help="filter by task type slug")
    pheromone.add_argument(
        "--pick",
        metavar="TASK_TYPE",
        default=None,
        help="choose the best edge for TASK_TYPE from the live field",
    )
    pheromone.set_defaults(func=cmd_pheromone)

    synergy = subparsers.add_parser(
        "synergy", help="14.13 step 3: aggregated model-pair synergy"
    )
    synergy.add_argument("--limit", type=int, default=10)
    synergy.set_defaults(func=cmd_synergy)

    sim = subparsers.add_parser(
        "sim", help="self-improvement memory (arXiv 2611.18856)"
    )
    sim_sub = sim.add_subparsers(dest="sim_cmd", required=True)

    sim_list = sim_sub.add_parser("list", help="problems, edits, observed failures")
    sim_list.set_defaults(func=cmd_sim_list)

    sim_show = sim_sub.add_parser("show", help="full history of one root cause")
    sim_show.add_argument("root_cause")
    sim_show.set_defaults(func=cmd_sim_show)

    sim_digest = sim_sub.add_parser("digest", help="compact block for prompts")
    sim_digest.add_argument("--limit", type=int, default=12)
    sim_digest.set_defaults(func=cmd_sim_digest)

    sim_evidence = sim_sub.add_parser(
        "evidence", help="failures before vs after each edit (from the ledger)"
    )
    sim_evidence.add_argument("root_cause", nargs="?", default="")
    sim_evidence.add_argument("--model", default="")
    sim_evidence.set_defaults(func=cmd_sim_evidence)

    sim_sync = sim_sub.add_parser("sync", help="fold the observation ledger into SIM")
    sim_sync.set_defaults(func=cmd_sim_sync)

    learn = subparsers.add_parser(
        "learn", help="rebuild every derived learning view from the observation log"
    )
    learn_sub = learn.add_subparsers(dest="learn_command", required=True)
    learn_rebuild = learn_sub.add_parser(
        "rebuild", help="fold observations into SIM + pheromone + experience"
    )
    learn_rebuild.add_argument("--dry-run", action="store_true", help="print the fold, write nothing")
    learn_rebuild.set_defaults(func=cmd_learn_rebuild)

    sim_reclassify = sim_sub.add_parser(
        "reclassify", help="re-run the classifier over stored failures (folds stale unclassified keys)"
    )
    sim_reclassify.add_argument("--dry-run", action="store_true")
    sim_reclassify.set_defaults(func=cmd_sim_reclassify)

    sim_verdicts = sim_sub.add_parser(
        "verdicts", help="apply ledger-derived verdicts (success rate decides)"
    )
    sim_verdicts.add_argument("--dry-run", action="store_true")
    sim_verdicts.set_defaults(func=cmd_sim_verdicts)

    sim_record = sim_sub.add_parser("record", help="record a harness edit + rationale")
    sim_record.add_argument("root_cause")
    sim_record.add_argument(
        "--component", required=True, help="prompt|limit|gate|model|context|code"
    )
    sim_record.add_argument("--change", required=True)
    sim_record.add_argument("--rationale", required=True)
    sim_record.add_argument("--prediction", default="")
    sim_record.add_argument(
        "--verdict",
        choices=["retain", "revise", "replace", "remove", "unknown"],
        default="unknown",
    )
    sim_record.add_argument("--model", default="")
    sim_record.add_argument("--benchmark", default="")
    sim_record.add_argument("--round", type=int, default=None)
    sim_record.add_argument("--symptom", default="")
    sim_record.set_defaults(func=cmd_sim_record)

    similar = subparsers.add_parser(
        "similar",
        help="14.13 step 4: rank past task observations against a query",
    )
    similar.add_argument("query", nargs="*", help="free-text task query")
    similar.add_argument(
        "--task-id", default=None, help="use this deposited observation's task as query"
    )
    similar.add_argument("--limit", type=int, default=10)
    similar.add_argument("--half-life", type=float, default=14.0, help="days")
    similar.set_defaults(func=cmd_similar)

    tail = subparsers.add_parser("tail", help="follow a task's event stream")
    tail.add_argument("task_id")
    tail.add_argument("--limit", type=int, default=None)
    tail.set_defaults(func=cmd_tail)

    state = subparsers.add_parser("state", help="print a task snapshot")
    state.add_argument("task_id")
    state.set_defaults(func=cmd_state)
    trace = subparsers.add_parser("trace", help="replay a task's coder/critic debate")
    trace.add_argument("task_id")
    trace.set_defaults(func=cmd_trace)

    tasks = subparsers.add_parser("tasks", help="list tasks")
    tasks.add_argument("--json", action="store_true", help="machine-readable output")
    tasks.set_defaults(func=cmd_tasks)

    consolid = subparsers.add_parser(
        "consolidate",
        help="consolidate finished worktree runs into one review artifact",
    )
    consolid.add_argument("--runs", required=True,
                          help="path to a JSON file with a list of run records")
    consolid.add_argument("--out-dir", default=None,
                          help="output directory (default reports/consolidation/)")
    consolid.add_argument("--dry-run", action="store_true",
                          help="compute the summary without writing artifacts")
    consolid.set_defaults(func=cmd_consolidate)

    mreqs = subparsers.add_parser("mreqs", help="list model requests (pending first)")
    mreqs.add_argument("--json", action="store_true", help="machine-readable output")
    mreqs.set_defaults(func=cmd_mreqs)

    decide = subparsers.add_parser(
        "decide", help="approve/reject a model request (human gate)"
    )
    decide.add_argument("action", choices=["approve", "reject"])
    decide.add_argument("request_id", help="request id (prefix match)")
    decide.add_argument("--by", default="meshctl")
    decide.set_defaults(func=cmd_decide)

    registry = subparsers.add_parser("registry", help="list advertised capability records")
    registry.set_defaults(func=cmd_registry)

    ledger = subparsers.add_parser(
        "ledger", help="query the mesh ledger (registry+grants+trust+tasks)"
    )
    ledger.set_defaults(func=cmd_ledger)

    grant = subparsers.add_parser("grant", help="issue a capability grant")
    grant.add_argument("agent_id")
    grant.add_argument("--level", default="chain", choices=[lv.value for lv in GrantLevel])
    grant.add_argument("--granted-by", default="orchestrator")
    grant.add_argument("--ttl-s", type=float, default=0, help="expiry in seconds (0 = never)")
    grant.add_argument(
        "--caps",
        default="",
        help=(
            "comma-separated capability short names to store on the grant "
            f"(e.g. answer,retry; known: {','.join(sorted(CONTROL_CAPS))})"
        ),
    )
    grant.set_defaults(func=cmd_grant)

    grants = subparsers.add_parser("grants", help="list issued capability grants")
    grants.set_defaults(func=cmd_grants)

    revoke = subparsers.add_parser("revoke", help="revoke an agent's capability grant")
    revoke.add_argument("agent_id")
    revoke.set_defaults(func=cmd_revoke_grant)
    revoke_node = subparsers.add_parser(
        "revoke-node", help="revoke a whole node (roster cut, caps withdrawn, claims denied)"
    )
    revoke_node.add_argument("node_id")
    revoke_node.add_argument("--reason", default="")
    revoke_node.add_argument("--by", default="meshctl")
    revoke_node.set_defaults(func=cmd_revoke_node)
    reinstate = subparsers.add_parser(
        "reinstate", help="remove a node revocation tombstone (node rejoins on next heartbeat)"
    )
    reinstate.add_argument("node_id")
    reinstate.set_defaults(func=cmd_reinstate_node)
    revocations = subparsers.add_parser("revocations", help="list revoked nodes")
    revocations.set_defaults(func=cmd_revocations)

    backup = subparsers.add_parser(
        "backup", help="cold-standby backup: dump durable KV buckets to JSON"
    )
    backup.add_argument("--out", required=True, help="output JSON file")
    backup.set_defaults(func=cmd_backup)

    restore = subparsers.add_parser(
        "restore", help="cold-standby restore: write a backup JSON back into KV"
    )
    restore.add_argument("file", help="backup JSON file")
    restore.add_argument(
        "--purge",
        action="store_true",
        help="delete live keys missing from the backup (exact mirror)",
    )
    restore.set_defaults(func=cmd_restore)

    doctor = subparsers.add_parser("doctor", help="check connectivity and models")
    doctor.set_defaults(func=cmd_doctor)

    backend_parser = subparsers.add_parser(
        "backend", help="backend lifecycle via adapters (llauncher, ollama, ...)"
    )
    backend_sub = backend_parser.add_subparsers(dest="action", required=True)

    backend_list = backend_sub.add_parser("list", help="every known backend instance")
    backend_list.add_argument("--backend", default="", help="only this adapter")
    backend_list.add_argument("--json", action="store_true", help="machine-readable")
    backend_list.set_defaults(func=cmd_backend, name=None)

    for verb, verb_help in (
        ("status", "one backend instance in detail"),
        ("start", "start a backend instance"),
        ("stop", "stop a backend instance"),
        ("restart", "restart a backend instance"),
        ("logs", "show recent logs"),
    ):
        sub = backend_sub.add_parser(verb, help=verb_help)
        sub.add_argument("name")
        if verb == "logs":
            sub.add_argument("-n", "--lines", type=int, default=60)
        sub.set_defaults(func=cmd_backend)

    backlog_add = subparsers.add_parser(
        "backlog-add", help="add a task to the backlog (optionally under a plan)"
    )
    backlog_add.add_argument("title")
    backlog_add.add_argument("--prompt", default="", help="coder prompt; defaults to title")
    backlog_add.add_argument("--plan-id", default="")
    backlog_add.add_argument("--dep", action="append", help="backlog id this depends on")
    backlog_add.add_argument(
        "--harness", default="",
        help="coder harness for this task (e.g. pi); empty = node default",
    )
    backlog_add.set_defaults(func=cmd_backlog_add)

    backlog_list = subparsers.add_parser("backlog-list", help="list backlog entries")
    backlog_list.add_argument("--plan-id", default="", help="filter by plan")
    backlog_list.add_argument("--json", action="store_true", help="machine-readable output")
    backlog_list.set_defaults(func=cmd_backlog_list)

    plan_parser = subparsers.add_parser(
        "backlog-plan",
        help="decompose a plan text into backlog tasks sharing a plan_id",
    )
    plan_parser.add_argument("plan", help="plan text (numbered/bullet lines or paragraphs)")
    plan_parser.add_argument("--plan-id", required=True)
    plan_parser.add_argument("--chain", action="store_true",
                             help="make each task depend on the previous one (sequential plan)")
    plan_parser.add_argument("--dry-run", action="store_true", help="print the tasks without adding")
    plan_parser.add_argument(
        "--harness", default="",
        help="coder harness for every generated task (e.g. pi); empty = node default",
    )
    plan_parser.set_defaults(func=cmd_backlog_plan)

    backlog_reset = subparsers.add_parser("backlog-reset", help="re-plan a backlog entry")
    backlog_reset.add_argument("backlog_id")
    backlog_reset.add_argument(
        "--reset-attempts", action="store_true", help="also zero the attempt counter"
    )

    steer = subparsers.add_parser("steer", help="deterministic steering brief")
    steer.add_argument("--json", action="store_true", help="machine-readable output")
    steer.set_defaults(func=cmd_steer)
    backlog_reset.set_defaults(func=cmd_backlog_reset)

    backlog_del = subparsers.add_parser(
        "backlog-del", help="delete a backlog entry (tombstone)"
    )
    backlog_del.add_argument("backlog_id")
    backlog_del.add_argument(
        "--force", action="store_true", help="also delete claimed entries"
    )
    backlog_del.set_defaults(func=cmd_backlog_del)

    wol = subparsers.add_parser(
        "wol", help="send one Wake-on-LAN magic packet (P4: wake-on-backlog)"
    )
    wol.add_argument("--mac", default="", help="target MAC (default: WOL_MAC setting)")
    wol.set_defaults(func=cmd_wol)

    backlog_run = subparsers.add_parser(
        "backlog-run", help="driver loop: claim -> submit -> watch -> mark"
    )
    backlog_run.add_argument("--once", action="store_true", help="single cycle then exit")
    backlog_run.add_argument("--driver", default="", help="driver/claimant name")
    backlog_run.add_argument("--node", default="", help="orchestrator node to submit to")
    backlog_run.add_argument("--idle-sleep", type=float, default=10.0)
    backlog_run.set_defaults(func=cmd_backlog_run)

    roadmap_sync = subparsers.add_parser(
        "roadmap-sync",
        help="report the roadmap's open rows (\u2610/\U0001f7e1); --mirror-board-rows imports them",
    )
    roadmap_sync.add_argument(
        "--file", default="docs/roadmap.md", help="roadmap document (default: docs/roadmap.md)"
    )
    roadmap_sync.add_argument("--plan-id", default="roadmap", help="plan id for new entries")
    roadmap_sync.add_argument("--dry-run", action="store_true", help="print without adding")
    roadmap_sync.add_argument(
        "--mirror-board-rows",
        action="store_true",
        help="copy open rows into the backlog (creates a second dispatcher "
        "alongside board_feed.BoardFeeder)",
    )
    roadmap_sync.set_defaults(func=cmd_roadmap_sync)

    board_feed = subparsers.add_parser(
        "board-feed", help="bridge the roadmap board into the mesh pipeline"
    )
    board_feed.add_argument(
        "--file", default="docs/roadmap.md", help="roadmap document (default: docs/roadmap.md)"
    )
    board_feed.add_argument("--once", action="store_true", help="one tick then exit")
    board_feed.add_argument("--interval", type=float, default=15.0, help="seconds between ticks")
    board_feed.add_argument(
        "--capacity", type=int, default=1, help="how many board tasks may be in flight"
    )
    board_feed.add_argument(
        "--mode",
        choices=("pull", "push"),
        default="pull",
        help="pull: submit claimable so a worker takes it (default); push: plain submit",
    )
    board_feed.add_argument(
        "--max-attempts", type=int, default=3, help="failures before the row is DEFERRED"
    )
    board_feed.add_argument(
        "--mcp", action="store_true", help="go through the board MCP server instead of the module"
    )
    board_feed.add_argument("--dry-run", action="store_true", help="preview, write nothing")
    board_feed.set_defaults(func=cmd_board_feed)

    harness_smoke = subparsers.add_parser(
        "harness-smoke",
        help="measure a coder harness in isolation against a throwaway workspace",
    )
    harness_smoke.add_argument("--harness", required=True, help="registered harness name")
    harness_smoke.add_argument("--model", default="", help="model tag to propagate to the harness")
    harness_smoke.add_argument(
        "--timeout", type=float, default=300.0, help="seconds before the run is killed"
    )
    harness_smoke.set_defaults(func=cmd_harness_smoke)

    ssh_request = subparsers.add_parser(
        "ssh-request",
        help="submit an SSH-use request for human approval (worker never holds keys)",
    )
    ssh_request.add_argument("--host", required=True, help="target host")
    ssh_request.add_argument("--command", required=True, help="command summary")
    ssh_request.add_argument(
        "--requester", default="", help="requester name (default: current user)"
    )
    ssh_request.add_argument("--task-id", default="", help="related task id")
    ssh_request.add_argument("--state-dir", default="~/.memnc", help="broker state dir")
    ssh_request.set_defaults(func=cmd_ssh_request)

    ssh_approve = subparsers.add_parser(
        "ssh-approve", help="approve a pending SSH-use request"
    )
    ssh_approve.add_argument("request_id")
    ssh_approve.add_argument(
        "--approver", default="", help="approver identity (default: current user)"
    )
    ssh_approve.add_argument("--state-dir", default="~/.memnc", help="broker state dir")
    ssh_approve.set_defaults(func=cmd_ssh_approve)

    ssh_deny = subparsers.add_parser(
        "ssh-deny", help="deny a pending SSH-use request (terminal)"
    )
    ssh_deny.add_argument("request_id")
    ssh_deny.add_argument("--reason", default="", help="why the request is denied")
    ssh_deny.add_argument(
        "--approver", default="", help="approver identity (default: current user)"
    )
    ssh_deny.add_argument("--state-dir", default="~/.memnc", help="broker state dir")
    ssh_deny.set_defaults(func=cmd_ssh_deny)

    ssh_pending = subparsers.add_parser(
        "ssh-pending", help="list pending SSH-use requests"
    )
    ssh_pending.add_argument("--state-dir", default="~/.memnc", help="broker state dir")
    ssh_pending.set_defaults(func=cmd_ssh_pending)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        return asyncio.run(args.func(args, settings))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
