"""Telegram observer.

Mirrors mesh ledger activity into Telegram and answers read-only commands,
plus the single gated write path for model requests: /mreqs lists them,
/approve and /reject decide one and publish the decision on
mesh.model.decision. Nothing else writes. Authorization is a static
allow-list of chat ids (TELEGRAM_ALLOW, comma-separated); anything else is
ignored.

Design notes:
- Uses the raw Bot API over httpx (long polling) - no extra dependency.
- Events are published per task on core NATS subjects
  (mesh.task.<id>.events), so a wildcard core subscription sees all of them.
- The write path is deliberately minimal: only /approve//reject on model
  requests, only for allow-listed chats, always via the KV record + one
  event publish - the mesh itself stays untouched.
- The Bot API calls never raise into the event loop: delivery problems are
  logged and swallowed (an observer must never disturb the mesh).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from nats.aio.msg import Msg

from .bus import Bus
from .config import Settings, secret_text
from .observations import TaskObservation  # noqa: F401  (format_status typing)
from .schema import (
    BC_ANSWER_PREFIX,
    SUBJECT_BRANCH_CAP,
    SUBJECT_EVENTS,
    ModelRequest,
    model_pull_allowed,
    resolve_request_id,
)

log = logging.getLogger(__name__)

API = "https://api.telegram.org"

# Command discovery (P1 item 7): the grouped command list is the single
# source for both /help output and the BotFather setMyCommands registration.
# (group, [(command, description, args), ...]) — args shown in /help only.
COMMAND_GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    (
        "view",
        [
            ("status", "mesh digest", ""),
            ("tasks", "list tasks (optionally by state)", "[state]"),
            ("node", "node detail", "<name>"),
            ("nodes", "roster list", ""),
            ("state", "task state", "<task-id>"),
            ("trace", "debate trace + routing", "<task-id>"),
            ("obslast", "recent observations", "[model] [limit]"),
            ("synergy", "model-pair synergy table", "[limit]"),
            ("mreqs", "model requests", ""),
            ("mrep", "model reputation", ""),
        ],
    ),
    (
        "act",
        [
            ("submit", "new task", "<task>"),
            ("cancel", "cancel task", "<task-id>"),
            ("retry", "rerun task (optionally another model)", "<task-id> [--model <name>]"),
            ("stop worker", "withdraw a node", "<node>"),
        ],
    ),
    (
        "decide",
        [
            ("approve", "approve model request", "<request-id>"),
            ("reject", "reject model request", "<request-id>"),
            ("gate", "verify-gate override", "approve|reject <task-id>"),
        ],
    ),
]


def format_help() -> str:
    lines = ["commands:"]
    for group, commands in COMMAND_GROUPS:
        lines.append(f"{group}:")
        for name, desc, args in commands:
            suffix = f" {args}" if args else ""
            lines.append(f"  /{name}{suffix} - {desc}")
    return "\n".join(lines)


def botfather_commands() -> list[dict[str, str]]:
    """Flattened command list for the BotFather setMyCommands registration."""
    out = []
    for _group, commands in COMMAND_GROUPS:
        for name, desc, _args in commands:
            if " " in name:  # two-word forms are not botfather commands
                continue
            out.append({"command": name, "description": desc})
    return out


SUBJECT_ALL_EVENTS = SUBJECT_EVENTS.format(task_id="*")
# SUBJECT_BRANCH_CAP — the control-plane topic the backlog driver publishes
# branch-cap blocks on — is imported from schema (single source of truth).


def allowed_chats(allow: str) -> set[str]:
    """Parse TELEGRAM_ALLOW: comma-separated ids, '@' and whitespace stripped."""
    return {part.strip().lstrip("@").lower() for part in allow.split(",") if part.strip()}


MIN_TASK_PREFIX = 6

# Verbs that change mesh state. Only senders on TELEGRAM_ALLOW_USERS may use
# them; any allowed chat may still read.
WRITE_VERBS = frozenset({"submit", "cancel", "retry", "approve", "reject", "gate", "stop"})
NOT_AUTHORIZED = "not authorized: write commands need an allow-listed user"


def is_write_text(text: str, armed: bool) -> bool:
    """True when a chat message would change mesh state.

    ``armed`` is True while a guided /submit waits for its task text, so the
    next plain message becomes a write.
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return armed
    return stripped.split(maxsplit=1)[0].lstrip("/").lower() in WRITE_VERBS


# Quieter digest: progress states that never need operator action. Their
# transitions are suppressed (TELEGRAM_QUIET_PROGRESS, default on); terminal
# states and WAIT_INPUT still broadcast.
ROUTINE_PROGRESS_STATES = {
    "RECEIVED",
    "CLAIMED",
    "PLANNING",
    "CODING",
    "CRITIQUE",
    "REVISE",
}


def resolve_task_id(prefix: str, snapshots: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Resolve a (possibly short) task-id prefix against known snapshots.

    Returns (resolved_id, candidates). A full exact id always wins (also for
    short strings that ARE an id). A unique startswith match resolves; several
    matches return the sorted candidate list so the caller can ask the user
    to be more specific. Prefixes shorter than MIN_TASK_PREFIX that are not
    an exact id are refused (empty result, no candidates).
    """
    prefix = prefix.lstrip("#").strip()
    if not prefix:
        return "", []
    ids = [str(s.get("task_id", "")) for s in snapshots]
    if prefix in ids:
        return prefix, []
    if len(prefix) < MIN_TASK_PREFIX:
        return "", []
    matches = sorted({i for i in ids if i.startswith(prefix)})
    if len(matches) == 1:
        return matches[0], []
    return "", matches


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    """Build Telegram reply_markup for an inline keyboard."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row] for row in rows
        ]
    }


def task_buttons(task_id: str) -> dict[str, Any]:
    """[Retry][Cancel] buttons for a task card (14.11 P0)."""
    return inline_keyboard(
        [
            [
                ("Retry", f"tk:{task_id}:retry"),
                ("Cancel", f"tk:{task_id}:cancel"),
            ]
        ]
    )


def mreq_buttons(request_id: str) -> dict[str, Any]:
    """[Approve][Reject] buttons for a pending model-request card."""
    return inline_keyboard(
        [
            [
                ("Approve", f"mr:{request_id}:approve"),
                ("Reject", f"mr:{request_id}:reject"),
            ]
        ]
    )


# The discrete answers a human can give to a parked clarifying question with
# a single tap. Mapped 1:1 to a recurring answer list; see ANSWER_OPTIONS.
# 14.11 P0 goal: a WAIT_INPUT question must be answerable with options, not
# only retry/cancel (Frank: questions arrive without answer buttons).
def answer_buttons(task_id: str, options: list[str] | None = None) -> dict[str, Any]:
    """Tappable answer options for a WAIT_INPUT question card.

    One row per option; each button resolves to ``aq:<task_id>:<n>`` where n
    is the option's index in the card's option list. The fixed verb table in
    parse_callback maps it back to the answer text, which is published as
    ``task.answer`` (orchestrator feeds it to the asking agent).
    """
    opts = options or ANSWER_OPTIONS
    rows = [[(label, f"aq:{task_id}:{i}") for i, label in enumerate(opts)]]
    # Free-text answer (operator request): the button only arms this chat and
    # opens the Bot API's reply field (ForceReply); the next plain message is
    # published as the answer text through the same task.answer write path.
    rows.append([("✍️ Free text", f"aqt:{task_id}:0")])
    return inline_keyboard(rows)


def branch_cap_buttons(n_options: int, ts: str) -> dict[str, Any]:
    """Tappable options for a branch-cap escalation card.

    One numbered row per option the driver offers (``bca:<ts>:<idx>``), plus
    a free-text row (``bcf:<ts>:0``) that arms the chat's reply field. The
    timestamp is baked into every button so a tap on a stale card (a newer
    escalation replaced it) can be refused instead of mis-applied.
    """
    rows = [[(str(i + 1), f"bca:{ts}:{i}") for i in range(max(n_options, 0))]]
    rows.append([("✍️ Free text", f"bcf:{ts}:0")])
    return inline_keyboard(rows)


# Default discrete answers offered on a WAIT_INPUT question card when the
# asker did not provide explicit options. In sync with the callback indices in
# answer_buttons() — options[0] -> aq:<id>:0, parsed back via this list.
ANSWER_OPTIONS: list[str] = ["Yes", "No"]


def parse_callback(data: str) -> tuple[str, str, str] | None:
    """Parse callback_data into (kind, id, action).

    Kinds: tk = task (retry/cancel), mr = model request (approve/reject),
    nd = node (pause/resume), aq = clarify answer (Yes/No/…), aqt = the
    same question answered with free text (arms a ForceReply prompt). Anything
    malformed or with an unknown action returns None — callback_data is
    untrusted input; the aq:<id>:<idx> index is bounds-checked below.
    """
    parts = data.split(":")
    if len(parts) != 3:
        return None
    kind, ident, action = parts
    ident = ident.strip()
    if not ident:
        return None
    if kind == "tk" and action in ("retry", "cancel"):
        return "task", ident, action
    if kind == "aqt":
        return "answer_text", ident, action
    if kind == "mr" and action in ("approve", "reject"):
        return "mreq", ident, action
    if kind == "nd" and action in ("pause", "resume"):
        return "node", ident, action
    if kind == "aq":
        # Any non-negative index: question cards carry per-card options of
        # variable length (TaskSnapshot.options); the callback resolves
        # against the stored list, ANSWER_OPTIONS is only the fallback.
        if action.isdigit():
            return "answer", ident, str(int(action))
        return None
    if kind == "bca" and action.isdigit():
        # Branch-cap escalation: numbered option tap; ident is the card
        # timestamp baked into the buttons (stale cards are refused).
        return "bcap", ident, str(int(action))
    if kind == "bcf" and action == "0":
        # Branch-cap escalation: free-text arm (ident = card timestamp).
        # Only the rendered "0" action is valid — callback_data is untrusted.
        return "bcap_text", ident, action
    return None


def _clip(text: str, limit: int) -> str:
    """Cut ``text`` at a word boundary not beyond ``limit`` chars.

    A hard ``[:limit]`` slice slices in the middle of a word, which mangles
    a question the operator must read. Clip to the longest whole-word prefix
    that still fits, and signal a cut with an ellipsis.
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.5:
        cut = cut[:space]
    return cut.rstrip(" ,.;:-") + "…"


TELEGRAM_MSG_LIMIT = 4000


def split_message(text: str, limit: int = TELEGRAM_MSG_LIMIT) -> list[str]:
    """Split ``text`` into Telegram-sized chunks at line or word boundaries.

    ``sendMessage`` rejects bodies over 4096 characters (and counting UTF-16
    code units, not characters); slicing the text silently dropped the tail.
    Splitting keeps the whole text visible across consecutive messages.
    """
    text = text or ""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest[:limit]
        nl = cut.rfind("\n")
        space = cut.rfind(" ")
        pos = nl if nl > limit // 2 else (space if space > limit // 2 else limit)
        chunks.append(rest[:pos].rstrip())
        rest = rest[pos:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


def format_event(envelope: dict[str, Any]) -> str | None:
    """One compact line per ledger event, or None for uninteresting ones."""
    payload = envelope.get("payload") or {}
    state = payload.get("state") or envelope.get("state") or "?"
    event = payload.get("event", "")
    detail = (payload.get("detail", "") or "").strip()
    rev = payload.get("revisions")
    task = envelope.get("task_id", "?")
    node = envelope.get("node", "?")
    head = f"#{task[:12]} {state}"
    if rev:
        head += f" rev{rev}"
    line = f"{head} [{node}] {event}"
    if detail:
        line += f" - {detail[:300]}"
    return line


def format_done_card(snapshot_dict: dict[str, Any]) -> str:
    """Completion card that carries the result itself (P1 item 5): title,
    coder summary excerpt and produced files - no second tool hop needed."""
    task_id = snapshot_dict.get("task_id", "?")
    title = (snapshot_dict.get("task") or "").strip()
    title = title.splitlines()[0][:70] if title else ""
    card = f"DONE #{task_id[:12]}"
    if title:
        card += f"\n{title}"
    code = snapshot_dict.get("code") or {}
    summary = (code.get("summary") or "").strip()
    if summary:
        card += f"\nresult: {summary[:400]}"
    files = [f.get("path") for f in (code.get("files") or []) if f.get("path")]
    if files:
        card += f"\nfiles: {', '.join(files[:5])}"
    return card


def format_task(snapshot_dict: dict[str, Any]) -> str:
    """Short human-readable task summary for `state <id>` and `tasks`."""
    task = snapshot_dict.get("task_id", "?")
    state = snapshot_dict.get("state", "?")
    claimed = snapshot_dict.get("claimed_by") or "unclaimed"
    rev = snapshot_dict.get("revisions", 0)
    attempts = snapshot_dict.get("attempt", 0)
    title = (snapshot_dict.get("task") or snapshot_dict.get("prompt") or "").strip()
    lines = [
        f"#{task} {state} rev{rev} attempt{attempts}",
        f"claimed_by: {claimed}",
    ]
    if title:
        # The task text is the operator's only view of what was submitted:
        # show it whole. A 120-char prefix silently dropped everything after
        # the first paragraph (e.g. the second job of a two-job spec);
        # `Bot.send_message` splits long text into several messages instead.
        lines.append("task:")
        lines.extend(title.splitlines())
    verdict = snapshot_dict.get("critic_verdict") or ""
    if verdict:
        lines.append(f"verdict: {verdict[:300]}")
    return "\n".join(lines)


def format_trace(snapshot_dict: dict[str, Any], max_entries: int = 25) -> str:
    """replay the coder/critic debate from the snapshot history."""
    tid = str(snapshot_dict.get("task_id", "?"))[:12]
    state = snapshot_dict.get("state", "?")
    lines = [f"#trace {tid} ({state}, rev{snapshot_dict.get('revisions', 0)})"]
    title = (snapshot_dict.get("task") or "").strip().splitlines()[0][:60]
    if title:
        lines.append(f"task: {title}")
    # Model-routing-visible: which node:model ran each role step.
    for role_name, target in (snapshot_dict.get("route") or {}).items():
        lines.append(f"route {role_name}: {target}")
    entries = snapshot_dict.get("history") or []
    if not entries:
        lines.append("no history recorded")
        return "\n".join(lines)
    if len(entries) > max_entries:
        lines.append(f"({len(entries)} entries, last {max_entries} shown)")
    for entry in entries[-max_entries:]:
        detail = str(entry.get("detail", "")).replace("\n", " ").strip()
        line = (
            f"- {entry.get('event', '?')}: {detail}" if detail else (f"- {entry.get('event', '?')}")
        )
        lines.append(line[:220])
    return "\n".join(lines)


def summarize_tasks(
    snapshots: list[dict[str, Any]], filter_state: str = "", limit: int = 15
) -> str:
    """Compact /tasks view: state counts + active tasks + recent completions.

    Optional filter_state (e.g. "failed") restricts the detail lines to that
    state; the header always shows the totals.
    """
    if not snapshots:
        return "no tasks in ledger"
    counts: dict[str, int] = {}
    for s in snapshots:
        counts[s.get("state", "?")] = counts.get(s.get("state", "?"), 0) + 1
    total = len(snapshots)
    header = f"{total} tasks: " + " ".join(
        f"{state}={n}" for state, n in sorted(counts.items(), key=lambda kv: -kv[1])
    )
    wanted = filter_state.strip().lower()
    lines = [header]
    if wanted:
        selected = [s for s in snapshots if s.get("state", "").lower() == wanted]
        if not selected:
            return f"{header}\nno tasks with state: {wanted}"
        lines.append(f"showing {wanted} ({len(selected)}):")
    else:
        # active tasks first, then the most recent terminal ones
        active = [s for s in snapshots if s.get("state") not in ("DONE", "FAILED", "CANCELLED")]
        done = sorted(
            (s for s in snapshots if s.get("state") in ("DONE", "FAILED", "CANCELLED")),
            key=lambda s: s.get("task_id", ""),
        )
        selected = active + done[-limit:]
        if not selected:
            lines.append("no tasks to show")
            return "\n".join(lines)
    for s in selected[-40:]:
        tid = str(s.get("task_id", "?"))[:12]
        state = s.get("state", "?")
        claimed = s.get("claimed_by") or ""
        title = (s.get("task") or s.get("prompt") or "").strip().splitlines()[0][:60]
        line = f"#{tid} {state}"
        if claimed:
            line += f" ({claimed})"
        if title:
            line += f" - {title}"
        lines.append(line)
    if wanted and len(selected) > 40:
        lines.append(f"... and {len(selected) - 40} more")
    return "\n".join(lines)


def format_status(
    snapshots: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    requests: list[ModelRequest],
    observations: list[TaskObservation],
) -> str:
    """14.11 P0 one-shot digest: is everything okay?"""
    counts: dict[str, int] = {}
    for s in snapshots:
        counts[s.get("state", "?")] = counts.get(s.get("state", "?"), 0) + 1
    lines = [
        f"{len(snapshots)} tasks: "
        + " ".join(f"{state}={n}" for state, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    ]
    active = [s for s in snapshots if s.get("state") not in ("DONE", "FAILED", "CANCELLED")]
    if active:
        parts = [
            f"#{str(s.get('task_id', '?'))[:12]} {s.get('state', '?')}"
            f" ({s.get('claimed_by') or 'unclaimed'})"
            for s in active[:5]
        ]
        lines.append("active: " + "; ".join(parts))
    else:
        lines.append("active: none")
    if nodes:
        lines.append("nodes: " + ", ".join(n.get("node_id", "?") for n in nodes[:8]))
    else:
        lines.append("nodes: none (mesh empty)")
    open_reqs = [r for r in requests if getattr(r, "status", "") == "pending"]
    lines.append(
        f"model requests: {len(open_reqs)} pending" if open_reqs else "model requests: none pending"
    )
    recent_failed = [o for o in observations if o.outcome != "done"]
    if recent_failed:
        lines.append("recent failures:")
        for o in sorted(recent_failed, key=lambda o: o.observed_at, reverse=True)[:3]:
            route = ",".join(f"{role}:{o.route[role]}" for role in sorted(o.route)) or "-"
            lines.append(f"  {o.task_id[:12]} {o.outcome} | {route} | {o.observed_at}")
    else:
        lines.append("recent failures: none")
    return "\n".join(lines)


def format_roster(nodes: list[dict[str, Any]]) -> str:
    """Compact /roster view: one line per live node entry."""
    if not nodes:
        return "no nodes in roster"
    lines = [f"{len(nodes)} nodes:"]
    for n in nodes:
        roles = ",".join(n.get("roles") or []) or "-"
        models = ",".join(n.get("models") or []) or "-"
        vram = n.get("vram_gb") or 0
        gpu = n.get("gpu") or "-"
        lines.append(
            f"{n.get('node_id', '?')} roles={roles} models={models} vram={vram:g}GB gpu={gpu}"
        )
    return "\n".join(lines)


def format_node_detail(data: dict[str, Any]) -> str:
    """M11a /node <name>: which node, what it runs, which tasks it holds,
    with each task's content (first line = the actual instruction)."""
    node = data.get("node") or {}
    roles = ",".join(node.get("roles") or []) or "-"
    models = ",".join(node.get("models") or []) or "-"
    lines = [
        f"node {node.get('node_id', '?')} roles={roles} models={models} "
        f"gpu={node.get('gpu') or '-'}"
    ]
    tasks = data.get("tasks") or []
    if not tasks:
        lines.append("no tasks claimed")
        return "\n".join(lines)
    lines.append(f"{len(tasks)} tasks:")
    for t in tasks:
        title = (t.get("task") or "").splitlines()[0][:70]
        claimed = t.get("claimed_by") or "-"
        lines.append(
            f"  #{t.get('task_id', '?')[:12]} {t.get('state', '?')} by {claimed}\n    {title}"
        )
    return "\n".join(lines)


def format_model_requests(requests: list[ModelRequest]) -> str:
    """Compact /mreqs view: one line per model request, newest first."""
    if not requests:
        return "no model requests"
    lines = [f"{len(requests)} model requests:"]
    for r in requests[:15]:
        disk = f" disk@{','.join(r.nodes_disk)}" if r.nodes_disk else ""
        lines.append(f"{r.request_id} {r.status} {r.action} {r.model}{disk}")
    return "\n".join(lines)


def format_pending_request(r: ModelRequest) -> str:
    """Card for one newly pending model request (pending-request push)."""
    disk = f" disk@{','.join(r.nodes_disk)}" if r.nodes_disk else ""
    lines = [f"model request pending: {r.request_id}"]
    lines.append(f"{r.action} {r.model}{disk}")
    if r.task_id:
        lines.append(f"task: {r.task_id}")
    if r.reason:
        lines.append(f"reason: {r.reason}")
    lines.append("decide: buttons or /mreqs")
    return "\n".join(lines)


def failure_suggestion(snapshot) -> str:
    """P2 item 9: the orchestrator's alternative-model suggestion from the
    snapshot history (last ``model.suggest`` entry), if any. Duck-typed:
    snapshot-like fakes without a history just yield no suggestion."""
    history = getattr(snapshot, "history", None) or []
    for entry in reversed(history):
        if getattr(entry, "event", None) == "model.suggest":
            return f"next try: {entry.detail}"
    return ""


def _redact(text: str, token: str) -> str:
    """Strip the bot token out of exception strings (URLs leak it)."""
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


def _task_argument(cmd: str, parts: list[str]) -> tuple[str, str]:
    """(argument, model_override) for submit, cancel and retry, as typed.

    ``/retry <id> --model <name>`` reruns the task on another model; the
    override is ``"__missing__"`` when ``--model`` has no name after it.
    """
    if cmd == "submit":
        # task text may contain multiple words -- keep them all
        argument = " ".join(parts[1:]) if len(parts) >= 2 else ""
    else:
        argument = parts[1] if len(parts) >= 2 else ""
    if cmd == "retry" and len(parts) >= 3:
        # Retry flags ride in the third split part ("--model <name>").
        argument = f"{argument} {parts[2]}"
    model_override = ""
    if cmd == "retry":
        words = argument.split()
        if "--model" in words:
            idx = words.index("--model")
            if idx + 1 < len(words):
                model_override = words[idx + 1]
                words = words[:idx] + words[idx + 2 :]
            else:
                model_override = "__missing__"
        if words:
            argument = words[0]
    return argument, model_override


class TelegramObserver:
    """NATS events -> Telegram; read commands plus the ONE gated write path
    (approve/reject on model requests)."""

    def __init__(self, settings: Settings, bot: BotAPI):
        self.settings = settings
        self.bot = bot
        self.bus = Bus(settings)
        self.chats = allowed_chats(settings.telegram_allow)
        self.users = allowed_chats(settings.telegram_allow_users)
        self._seen_tasks: set[str] = set()
        self._last_state: dict[str, str] = {}
        self._announced: set[tuple[str, str, str]] = set()
        self._seen_nodes: set[str] = set()
        self._seen_requests: set[str] = set()
        self._pending_submit: set[str] = set()
        # chat -> task id: a ✍️ answer button armed a ForceReply input field,
        # so the next plain message in that chat is the answer text.
        self._pending_answer: dict[str, str] = {}
        # task id -> options rendered on its question card (callback answers
        # resolve against this list, not the global default)
        self._card_options: dict[str, list[str]] = {}
        # branch-cap escalation: chat -> card timestamp of the newest card
        # sent to it (stale-button refusal), and the live card's timestamp.
        self._pending_control: dict[str, str] = {}
        self._bc_card_ts: str = ""
        self._park_notified: set[str] = set()

    # -- outbound ----------------------------------------------------------
    async def _push_pending_requests(self) -> None:
        """Pending-request push (14.11 P0 remnant): announce newly pending
        model requests once, config-gated (default OFF -- only messages that
        need the operator's action are pushed)."""
        if not getattr(self.settings, "telegram_pending_requests", False):
            return
        for r in await self.bus.list_model_requests():
            if r.status == "pending" and r.request_id not in self._seen_requests:
                self._seen_requests.add(r.request_id)
                await self.broadcast(
                    format_pending_request(r),
                    markup=mreq_buttons(r.request_id),
                )

    async def broadcast(self, text: str, markup: dict[str, Any] | None = None) -> None:
        for chat in sorted(self.chats):
            try:
                if markup is None:
                    await self.bot.send_message(chat, text)
                else:
                    await self.bot.send_message(chat, text, markup)
            except Exception as exc:  # noqa: BLE001 - observer must never disturb the mesh
                log.warning(
                    "telegram send to %s failed: %s",
                    chat,
                    _redact(str(exc), getattr(self.bot, "token", "")),
                )

    # -- inbound: NATS events ---------------------------------------------
    async def on_event(self, msg: Msg) -> None:
        try:
            envelope = json.loads(msg.data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        task_id = envelope.get("task_id", "")
        if task_id and task_id not in self._seen_tasks:
            self._seen_tasks.add(task_id)
            snapshot = await self.bus.get_snapshot(task_id)
            if snapshot is not None:
                await self.broadcast("New task:\n" + format_task(snapshot.model_dump()))
        if self._digest_event(envelope):
            line = format_event(envelope)
            if line is not None:
                payload = envelope.get("payload") or {}
                state = (payload.get("state") or envelope.get("state") or "").upper()
                if state in ("FAILED", "ERROR") and task_id:
                    snapshot = await self.bus.get_snapshot(task_id)
                    title = ""
                    if snapshot is not None:
                        title = (snapshot.task or "").strip().splitlines()[0][:70]
                    detail = (payload.get("detail", "") or "").strip()
                    card = f"FAILED #{task_id[:12]}"
                    if title:
                        card += f"\n{title}"
                    if detail:
                        card += f"\ncause: {detail}"
                    if snapshot is not None:
                        # P2 item 9: surface the orchestrator's alternative-
                        # model suggestion from the snapshot history.
                        suggestion = failure_suggestion(snapshot)
                        if suggestion:
                            card += f"\n{suggestion}"
                    card += f"\nretry: /retry {task_id}"
                    await self.broadcast(card, markup=task_buttons(task_id))
                elif state == "WAIT_INPUT" and task_id:
                    # Agent-first: the steering agent answers the question.
                    # The operator only sees the park escalation from
                    # run_park_alerts() when the question goes unanswered.
                    if not getattr(self.settings, "telegram_question_cards", False):
                        self._park_notified.discard(task_id)
                        log.info("question parked for the steering agent: %s", task_id)
                    else:
                        # 14.11 P0: a parked clarifying question must be answerable
                        # with tappable options, not only retry/cancel. Snapshot the
                        # question text and attach the answer buttons; the fallback
                        # (no snapshot) still answers an aq: button later.
                        snapshot = await self.bus.get_snapshot(task_id)
                        if snapshot is not None:
                            card = f"Question #{task_id[:12]}\n"
                            title = (snapshot.task or "").strip().splitlines()[0]
                            if title:
                                card += f"{_clip(title, 160)}\n"
                            # The clarifying question lives in snapshot.question when
                            # the role asked explicitly; otherwise the first line(s)
                            # of the task text are the question. Surface both so the
                            # operator never straps a 70-char fragment.
                            question = (snapshot.question or "").strip()
                            if question:
                                card += f"❓ {_clip(question, 4096)}\n"
                            else:
                                body = "\n".join(
                                    (snapshot.task or "").strip().splitlines()[1:]
                                ).strip()
                                if body:
                                    card += f"❓ {_clip(body, 4096)}\n"
                            card += "Choose an answer:"
                            # getattr: a snapshot deserialized from an older bus
                            # member may predate the options field (drift guard).
                            opts = list(getattr(snapshot, "options", None) or [])
                            if opts:
                                self._card_options[task_id] = opts
                            else:
                                # Re-parked without options: drop stale ones so a
                                # Yes/No card never resolves against an old list.
                                self._card_options.pop(task_id, None)
                            await self.broadcast(card, markup=answer_buttons(task_id, opts or None))
                        else:
                            await self.broadcast(line)
                elif state == "DONE" and task_id:
                    # P1 item 5: deliver the result, not just the ledger state.
                    snapshot = await self.bus.get_snapshot(task_id)
                    if snapshot is not None:
                        await self.broadcast(format_done_card(snapshot.model_dump()))
                    else:
                        await self.broadcast(line)
                else:
                    await self.broadcast(line)

    async def run_park_alerts(self) -> None:
        """Escalation path for questions the steering agent did not answer.

        Agent-first questions are not pushed to the operator. This watchdog
        turns a question that stays parked longer than
        ``telegram_park_alert_after_s`` into the one push the operator cannot
        afford to miss, with the answer buttons still attached.
        """
        if not getattr(self.settings, "telegram_park_alerts", True):
            return
        threshold = int(getattr(self.settings, "telegram_park_alert_after_s", 600))
        while True:
            await asyncio.sleep(30.0)
            try:
                await self._check_parked(threshold)
            except Exception as exc:  # noqa: BLE001 - observer must never crash
                log.warning(
                    "park alert check failed: %s",
                    _redact(str(exc), getattr(self.bot, "token", "")),
                )

    async def _check_parked(self, threshold: int) -> None:
        waiting = set()
        for snapshot in await self.bus.list_tasks():
            if snapshot.state != "WAIT_INPUT":
                continue
            waiting.add(snapshot.task_id)
            if snapshot.task_id in self._park_notified:
                continue
            try:
                parked_at = datetime.fromisoformat(snapshot.updated_at)
            except ValueError:
                continue
            if parked_at.tzinfo is None:
                parked_at = parked_at.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - parked_at).total_seconds()
            if age < threshold:
                continue
            self._park_notified.add(snapshot.task_id)
            card = f"⚠️ Question unanswered for {int(age // 60)} min — #{snapshot.task_id[:12]}\n"
            title = (snapshot.task or "").strip().splitlines()[0]
            if title:
                card += f"{_clip(title, 160)}\n"
            question = (snapshot.question or "").strip()
            if question:
                card += f"❓ {_clip(question, 4096)}\n"
            card += "The steering agent did not answer. Choose an answer:"
            # getattr: snapshot may come from an older bus member without options.
            opts = list(getattr(snapshot, "options", None) or [])
            if opts:
                self._card_options[snapshot.task_id] = opts
            else:
                self._card_options.pop(snapshot.task_id, None)
            await self.broadcast(card, markup=answer_buttons(snapshot.task_id, opts or None))
        # A task that moved on may park again later; alert on the new question.
        self._park_notified &= waiting

    def _digest_event(self, envelope: dict[str, Any]) -> bool:
        """True when this event is worth announcing: a task STATE TRANSITION
        (claimed / debate / done / failed) or a NEW failure detail. Routine
        per-step chatter (dispatch, result.executed_on, retries inside the
        same state) is suppressed so the channel stays a digest."""
        if getattr(self.settings, "telegram_verbose", False):
            return True
        payload = envelope.get("payload") or {}
        state = payload.get("state") or envelope.get("state") or "?"
        task_id = envelope.get("task_id", "")
        if not task_id:
            return False
        # Quieter digest (P1 item 8): routine progress transitions are dropped
        # entirely -- the New-task card already announced the task, and the
        # terminal/action states (DONE/FAILED/CANCELLED/WAIT_INPUT) still
        # broadcast, so nothing actionable is lost.
        quiet = getattr(self.settings, "telegram_quiet_progress", True)
        if quiet and state.upper() in ROUTINE_PROGRESS_STATES:
            self._last_state[task_id] = state
            return False
        if state != self._last_state.get(task_id):
            self._last_state[task_id] = state
            detail = (payload.get("detail", "") or "").strip()
            if state in ("FAILED", "ERROR") and detail:
                self._announced.add((task_id, state, detail[:120]))
            return True
        detail = (payload.get("detail", "") or "").strip()
        if state in ("FAILED", "ERROR") and detail:
            key = (task_id, state, detail[:120])
            if key not in self._announced:
                self._announced.add(key)
                return True
        return False

    async def run_roster(self) -> None:
        """Poll the node roster and announce mesh membership changes."""
        await self.bus.connect()
        while True:
            try:
                nodes = await self.bus.list_nodes()
                current = {n.node_id for n in nodes}
                joined = sorted(current - self._seen_nodes)
                left = sorted(self._seen_nodes - current)
                # Roster churn is mostly lease noise (agents re-register on
                # the next heartbeat); only surface it when explicitly asked.
                if getattr(self.settings, "telegram_roster_updates", False) and (
                    self._seen_nodes and (joined or left)
                ):
                    parts = []
                    if joined:
                        parts.append("joined: " + ", ".join(joined))
                    if left:
                        parts.append("left: " + ", ".join(left))
                    await self.broadcast("mesh: " + "; ".join(parts))
                self._seen_nodes = current
                await self._push_pending_requests()
            except Exception as exc:  # noqa: BLE001 - observer must never disturb the mesh
                log.warning(
                    "roster poll failed: %s", _redact(str(exc), getattr(self.bot, "token", ""))
                )
            await asyncio.sleep(max(self.settings.telegram_poll_s, 5))

    # -- inbound: commands --------------------------------------------------
    async def handle_command(self, chat: str, text: str) -> None:
        stripped = text.strip()
        # 14.11 item 11 (drafted submit): armed-draft state lives per chat.
        # getattr keeps __new__-built fakes in older tests working.
        pending = getattr(self, "_pending_submit", None)
        if pending is None:
            pending = set()
            self._pending_submit = pending
        _answers = getattr(self, "_pending_answer", None)
        if _answers is None:
            _answers = {}
            self._pending_answer = _answers
        _control = getattr(self, "_pending_control", None)
        if _control is None:
            _control = {}
            self._pending_control = _control
        if not stripped.startswith("/"):
            # Plain chat text is not a command. Only when a guided /submit is
            # armed for this chat does the next plain message become the task
            # text; only when a ✍️ answer is armed does it become the answer
            # to that task; otherwise it is ignored (no accidental writes).
            if pending is not None and chat in pending and stripped:
                pending.discard(chat)
                await self._control(chat, "submit", stripped)
            elif chat in _answers and stripped:
                await self._answer_question(chat, _answers.pop(chat), stripped)
            elif chat in self._pending_control and stripped:
                # ✍️ armed on a branch-cap card: this plain message is the
                # free-text answer, queued into KV for the driver.
                self._pending_control.pop(chat, None)
                await self._answer_branch_cap(chat, {"kind": "text", "text": stripped})
            return
        if pending is not None:
            # any explicit command aborts an armed draft (see guided submit)
            pending.discard(chat)
        _answers.pop(chat, None)
        # any explicit command also cancels an armed branch-cap free text
        self._pending_control.pop(chat, None)
        parts = stripped.split(maxsplit=2)
        if not parts:
            return
        cmd = parts[0].lstrip("/").lower()
        handler = TelegramObserver._COMMANDS.get(cmd)
        if handler is None or not await handler(self, chat, parts, cmd):
            await self.bot.send_message(chat, format_help())

    async def _cmd_status(self, chat: str, parts: list[str], cmd: str) -> bool:
        snapshots = await self.bus.list_tasks()
        nodes = await self.bus.list_nodes()
        requests = await self.bus.list_model_requests()
        observations = await self.bus.list_observations()
        await self.bot.send_message(
            chat,
            format_status(
                [s.model_dump() for s in snapshots],
                [n.model_dump() for n in nodes],
                requests,
                observations,
            ),
        )
        return True

    async def _cmd_tasks(self, chat: str, parts: list[str], cmd: str) -> bool:
        snapshots = await self.bus.list_tasks()
        filter_state = parts[1].strip() if len(parts) >= 2 else ""
        await self.bot.send_message(
            chat, summarize_tasks([s.model_dump() for s in snapshots], filter_state)
        )
        return True

    async def _cmd_obslast(self, chat: str, parts: list[str], cmd: str) -> bool:
        from memnc.observations import format_observations

        observations = await self.bus.list_observations()
        model = parts[1].strip() if len(parts) >= 2 else None
        await self.bot.send_message(chat, format_observations(observations, model))
        return True

    async def _cmd_synergy(self, chat: str, parts: list[str], cmd: str) -> bool:
        from memnc.synergy import compute_synergy_metrics, format_synergy

        observations = await self.bus.list_observations()
        limit = 10
        if len(parts) >= 2 and parts[1].strip().isdigit():
            limit = int(parts[1].strip())
        await self.bot.send_message(
            chat, format_synergy(compute_synergy_metrics(observations), limit)
        )
        return True

    async def _cmd_node(self, chat: str, parts: list[str], cmd: str) -> bool:
        # M11a: query the mesh API, not local state — this is the
        # first Telegram command routed through mesh.api.request.*.
        # /node <name> = detail; /node or /nodes = list.
        try:
            from .api import api_request

            if len(parts) >= 2:
                reply = await api_request(self.bus, "node.detail", node_id=parts[1].strip())
                await self.bot.send_message(chat, format_node_detail(reply["data"]))
            else:
                reply = await api_request(self.bus, "node.list")
                await self.bot.send_message(chat, format_roster(reply["data"]))
        except RuntimeError as exc:
            await self.bot.send_message(chat, str(exc))
        return True

    async def _cmd_roster(self, chat: str, parts: list[str], cmd: str) -> bool:
        nodes = await self.bus.list_nodes()
        await self.bot.send_message(chat, format_roster([n.model_dump() for n in nodes]))
        return True

    async def _cmd_snapshot(self, chat: str, parts: list[str], cmd: str) -> bool:
        if len(parts) < 2:
            return False
        tid = await self._resolve_task(chat, parts[1])
        if tid:
            snapshot = await self.bus.get_snapshot(tid)
            if snapshot is None:
                await self.bot.send_message(chat, f"task not found: {parts[1]}")
            else:
                formatter = format_trace if cmd == "trace" else format_task
                await self.bot.send_message(chat, formatter(snapshot.model_dump()))
        return True

    async def _cmd_mreqs(self, chat: str, parts: list[str], cmd: str) -> bool:
        requests = await self.bus.list_model_requests()
        await self.bot.send_message(chat, format_model_requests(requests))
        return True

    async def _cmd_mrep(self, chat: str, parts: list[str], cmd: str) -> bool:
        # model reputation (critic verdict streaks, retirements).
        reps = await self.bus.list_reputation()
        if not reps:
            await self.bot.send_message(chat, "no reputation entries")
        else:
            lines = ["model | appr | rej | streak | retired"]
            for r in reps:
                lines.append(
                    f"{r.model} | {r.approvals} | {r.rejections} "
                    f"| {r.consecutive_rejections} "
                    f"| {'yes' if r.retired else 'no'}"
                )
            await self.bot.send_message(chat, "\n".join(lines))
        return True

    async def _cmd_model_decision(self, chat: str, parts: list[str], cmd: str) -> bool:
        if len(parts) < 2:
            return False
        await self._decide(chat, cmd, parts[1].lstrip("#").strip())
        return True

    async def _cmd_gate(self, chat: str, parts: list[str], cmd: str) -> bool:
        # Task approval gate (distinct from /approve model requests)
        if len(parts) < 3 or parts[1] not in ("approve", "reject"):
            return False
        tid = await self._resolve_task(chat, parts[2])
        if tid:
            await self._control(chat, "decide", f"{tid} {parts[1]}")
        return True

    async def _cmd_task_control(self, chat: str, parts: list[str], cmd: str) -> bool:
        if cmd == "submit" and len(parts) < 2:
            # 14.11 item 11 (drafted submit): /submit with no argument
            # arms the guided flow and asks for the task text via the
            # Bot API question mode (ForceReply). The next plain message
            # from this chat is taken as the task text.
            self._pending_submit.add(chat)
            await self.bot.send_message(
                chat,
                "Send the task text in your next message (any /command aborts the draft).",
                markup={"force_reply": True, "selective": True},
            )
            return True
        self._pending_submit.discard(chat)
        argument, model_override = _task_argument(cmd, parts)
        if cmd in ("cancel", "retry") and argument:
            tid = await self._resolve_task(chat, argument)
            if not tid:
                return True
            argument = tid
        if model_override == "__missing__":
            await self.bot.send_message(chat, "usage: /retry <task-id> --model <name>")
            return True
        await self._control(chat, cmd, argument, model_override=model_override)
        return True

    async def _cmd_stop_worker(self, chat: str, parts: list[str], cmd: str) -> bool:
        if len(parts) < 3 or parts[1].lower() != "worker":
            return False
        await self._control(chat, "stop_worker", parts[2])
        return True

    _COMMANDS = {
        "status": _cmd_status,
        "tasks": _cmd_tasks,
        "obslast": _cmd_obslast,
        "synergy": _cmd_synergy,
        "node": _cmd_node,
        "nodes": _cmd_node,
        "roster": _cmd_roster,
        "trace": _cmd_snapshot,
        "state": _cmd_snapshot,
        "mreqs": _cmd_mreqs,
        "mrep": _cmd_mrep,
        "approve": _cmd_model_decision,
        "reject": _cmd_model_decision,
        "gate": _cmd_gate,
        "submit": _cmd_task_control,
        "cancel": _cmd_task_control,
        "retry": _cmd_task_control,
        "stop": _cmd_stop_worker,
    }

    # -- human intervention — Telegram is an M11b API client --------------
    async def _resolve_task(self, chat: str, prefix: str) -> str:
        """Resolve a task-id prefix; reply in-chat when it does not resolve.

        Returns the full task id, or "" after telling the user why (unknown
        id, too short, ambiguous). Full ids pass through unchanged.
        """
        snapshots = [s.model_dump() for s in await self.bus.list_tasks()]
        tid, candidates = resolve_task_id(prefix, snapshots)
        if tid:
            return tid
        if candidates:
            shown = ", ".join(f"#{c[:12]}" for c in candidates[:5])
            more = f" (+{len(candidates) - 5} more)" if len(candidates) > 5 else ""
            await self.bot.send_message(chat, f"ambiguous prefix {prefix}: {shown}{more}")
        elif len(prefix.lstrip("#").strip()) < MIN_TASK_PREFIX:
            await self.bot.send_message(
                chat, f"prefix too short ({prefix}) — use at least {MIN_TASK_PREFIX} chars"
            )
        else:
            await self.bot.send_message(chat, f"task not found: {prefix}")
        return ""

    async def handle_callback(self, chat: str, message_id: int | None, data: str) -> None:
        """Route an inline-button press through the existing gated paths.

        callback_data is untrusted input: only the fixed verb table of
        parse_callback is accepted, and every write still rides the same
        _control/_decide grant-checked surfaces as the typed commands.
        """
        parsed = parse_callback(data)
        if parsed is None:
            await self.bot.send_message(chat, "unknown button action")
            return
        kind, ident, action = parsed
        try:
            if kind == "task":
                await self._control(chat, action, ident)
            elif kind == "mreq":
                await self._decide(chat, action, ident)
            elif kind == "node":
                await self._control(chat, f"{action}_node", ident)
            elif kind == "answer":
                # aq button: action is the index into the options rendered on
                # THIS card (stored at render time); the global default only
                # applies to cards sent when the snapshot carried no options.
                # Resolve against the stored list, publish via task.answer.
                opts = self._card_options.get(ident) or ANSWER_OPTIONS
                idx = int(action)
                if idx >= len(opts):
                    await self.bot.send_message(chat, "Option no longer available")
                    return
                answer_text = opts[idx]
                await self._answer_question(chat, ident, answer_text)
            elif kind == "answer_text":
                # aqt button (✍️): no fixed option fits. Arm this chat and let
                # the Bot API open its reply field; the next plain message is
                # published as the answer (handle_command).
                answers = getattr(self, "_pending_answer", None)
                if answers is None:
                    answers = {}
                    self._pending_answer = answers
                answers[chat] = ident
                await self.bot.send_message(
                    chat,
                    f"Answer for #{ident.lstrip('#')[:12]}: send the text now "
                    "(any /command cancels).",
                    markup={"force_reply": True, "selective": True},
                )
            elif kind == "bcap":
                # Branch-cap option tap: the card's buttons carry the render
                # timestamp; a mismatch means a stale card was tapped.
                if getattr(self, "_bc_card_ts", None) != ident:
                    await self.bot.send_message(
                        chat, "stale escalation card — use the newest one"
                    )
                    return
                idx = int(action)
                if idx < 0:
                    return
                await self._answer_branch_cap(chat, {"kind": "option", "idx": idx})
            elif kind == "bcap_text":
                # ✍️ on a branch-cap card: arm this chat; the next plain
                # message is queued as a free-text answer (handle_command).
                if getattr(self, "_bc_card_ts", None) != ident:
                    await self.bot.send_message(
                        chat, "stale escalation card — use the newest one"
                    )
                    return
                _ctl = getattr(self, "_pending_control", None)
                if _ctl is None:
                    _ctl = {}
                    self._pending_control = _ctl
                self._pending_control[chat] = ident
                await self.bot.send_message(
                    chat,
                    "Branch-cap answer: send the text now "
                    '(e.g. "cap 5", "park"; any /command cancels).',
                    markup={"force_reply": True, "selective": True},
                )
        finally:
            # Best-effort stamp on the card so the decision stays visible.
            if message_id is not None:
                try:
                    await self.bot.edit_message_text(chat, message_id, f"{data} -> sent")
                except Exception:  # noqa: BLE001 - cosmetic only
                    pass

    async def _control(
        self, chat: str, action: str, argument: str, model_override: str = ""
    ) -> None:
        """Send the command through the mesh API write path.

        The API server forwards it to the orchestrator's mesh.control gate
        (grant-checked there, deny-by-default). This keeps Telegram a pure
        API client — one verb surface for every frontend.
        """
        from .api import api_request

        verb = {
            "submit": "task.submit",
            "cancel": "task.cancel",
            "retry": "task.retry",
            "decide": "task.decide",
            "stop_worker": "node.stop_worker",
            "pause_node": "node.pause_node",
            "resume_node": "node.resume_node",
        }[action]
        args: dict[str, Any] = {
            "agent_id": f"telegram-{chat}",  # KV keys reject ':'
        }
        if action == "submit":
            args["task"] = argument
        elif action == "stop_worker":
            args["node"] = argument
        elif action == "decide":
            words = argument.split()
            args["task_id"] = words[0].lstrip("#") if words else ""
            args["approved"] = len(words) >= 2 and words[1] == "approve"
        elif action in ("cancel", "retry"):
            args["task_id"] = argument.split()[0].lstrip("#")
            if model_override:
                args["model_override"] = model_override
        else:
            args["node"] = argument
        try:
            resp = await api_request(self.bus, verb, timeout=20, **args)
            if action == "submit":
                await self.bot.send_message(chat, f"submitted: #{resp.get('task_id')}")
            else:
                await self.bot.send_message(chat, f"{action} ok")
        except RuntimeError as exc:
            await self.bot.send_message(chat, f"denied: {exc}")
        except Exception as exc:  # noqa: BLE001
            await self.bot.send_message(chat, f"control failed: {exc}")

    async def _answer_question(self, chat: str, task_id: str, answer_text: str) -> None:
        """Publish a chosen answer button to the parked clarifying question.

        Rides the same mesh.api request-reply as every other write; the
        orchestrator grant-checks the identity and feeds the text to the
        asking agent (orchestrator's task.answer handler). A RUNTIME error is
        the only reply — answers never silently vanish into the void.
        """
        from .api import api_request

        answer_text = (answer_text or "").strip()
        if not answer_text:
            await self.bot.send_message(chat, "empty answer ignored")
            return
        verb = "task.answer"
        args = {
            "agent_id": f"telegram-{chat}",
            "task_id": task_id.lstrip("#"),
            "text": answer_text,
        }
        try:
            await api_request(self.bus, verb, timeout=20, **args)
            # Answer consumed: drop the stored card options so a later
            # re-park can never resolve taps against a stale list.
            self._card_options.pop(task_id, None)
            self._card_options.pop(task_id.lstrip("#"), None)
            await self.bot.send_message(
                chat, f"answered #{task_id.lstrip('#')[:12]}: {answer_text}"
            )
        except RuntimeError as exc:
            await self.bot.send_message(chat, f"denied: {exc}")
        except Exception as exc:  # noqa: BLE001
            await self.bot.send_message(chat, f"answer failed: {exc}")

    # -- branch-cap escalation (mesh.control.branch_cap) -------------------
    async def on_control_event(self, msg: Msg) -> None:
        """Escalation card for a branch-cap block: options + free text.

        The backlog driver publishes ``branch_cap_reached`` when open mem-*
        branches hit the cap and new claims are blocked. The card renders the
        driver's numbered options as buttons plus a free-text row; answers
        are queued into the KV bucket (``ctrl.branch_cap.answer.*``) for the
        driver to consume on its next cycle.
        """
        try:
            envelope = json.loads(msg.data)
        except Exception:  # noqa: BLE001 - malformed envelope: ignore
            return
        if envelope.get("event") != "branch_cap_reached":
            return
        count = envelope.get("count", "?")
        cap = envelope.get("cap", "?")
        branches = [str(b) for b in (envelope.get("open_branches") or [])]
        options = [str(o) for o in (envelope.get("options") or [])]
        lines = [
            f"⚠️ Branch cap reached: {count}/{cap} — new work is blocked.",
            "The drain task is queued and exempt from the gate.",
        ]
        if branches:
            lines.append("Open branches: " + ", ".join(branches))
        for i, opt in enumerate(options):
            lines.append(f"{i + 1}. {opt}")
        if not options:
            lines.append('No fixed options — send free text (e.g. "cap 5").')
        else:
            lines.append('Free text also works, e.g. "cap 5" or "park".')
        ts = str(int(time.time()))
        self._bc_card_ts = ts
        await self.broadcast("\n".join(lines), markup=branch_cap_buttons(len(options), ts))

    async def _answer_branch_cap(self, chat: str, answer: dict[str, Any]) -> None:
        """Queue one branch-cap answer for the driver (KV, consumed oldest-first).

        ``answer`` is ``{"kind": "option", "idx": n}`` for a button tap or
        ``{"kind": "text", "text": "…"}`` for free text. The driver maps
        option indices onto its action table and parses free text best-effort
        (``cap <N>``, ``park``, …); unknown text is logged, never dropped.
        """
        try:
            await self.bus.connect()
            assert self.bus.kv is not None
            key = f"{BC_ANSWER_PREFIX}{int(time.time() * 1000)}"
            payload = {
                "answer": answer,
                "at": datetime.now(UTC).isoformat(),
                "via": f"telegram:{chat}",
            }
            await self.bus.kv.put(key, json.dumps(payload).encode())
        except Exception as exc:  # noqa: BLE001
            await self.bot.send_message(chat, f"branch-cap answer failed: {exc}")
            return
        if answer.get("kind") == "option":
            shown = f"option {int(answer.get('idx', -1)) + 1}"
        else:
            shown = _clip(str(answer.get("text", "")), 80)
        await self.bot.send_message(chat, f"branch-cap answer queued: {shown}")

    # -- minimal model-request write path -----------------------------
    async def _decide(self, chat: str, action: str, request_id: str) -> None:
        """The ONLY write path: approve/reject on a model request."""
        status = "approved" if action == "approve" else "rejected"
        requests = await self.bus.list_model_requests()
        rid, candidates = resolve_request_id(request_id, [r.request_id for r in requests])
        if not rid:
            if candidates:
                shown = ", ".join(candidates[:5])
                await self.bot.send_message(chat, f"ambiguous request id {request_id}: {shown}")
            else:
                await self.bot.send_message(chat, f"no model request: {request_id}")
            return
        request = next(r for r in requests if r.request_id == rid)
        if request.status != "pending":
            await self.bot.send_message(chat, f"{request.request_id} already {request.status}")
            return
        # an approved pull is refused when the model is not whitelisted.
        if (
            status == "approved"
            and request.action == "pull"
            and not model_pull_allowed(request.model, self.settings.model_pull_whitelist)
        ):
            await self.bot.send_message(
                chat, f"refused: {request.model} not in model_pull_whitelist"
            )
            return
        request.status = status
        request.decided_by = f"telegram:{chat}"
        request.decided_at = datetime.now(UTC).isoformat()
        await self.bus.put_model_request(request)
        await self.bus.publish_model_decision(request)
        await self.bot.send_message(chat, f"{request.request_id} {status} ({request.model})")

    # -- main loops ---------------------------------------------------------
    async def run_events(self) -> None:
        await self.bus.connect()
        assert self.bus.nc is not None
        await self.bus.nc.subscribe(SUBJECT_ALL_EVENTS, cb=self.on_event)
        log.info("telegram observer subscribed to %s", SUBJECT_ALL_EVENTS)
        await self.bus.nc.subscribe(SUBJECT_BRANCH_CAP, cb=self.on_control_event)
        log.info("telegram observer subscribed to %s", SUBJECT_BRANCH_CAP)
        while True:
            await asyncio.sleep(1.0)

    async def run_commands(self) -> None:
        offset = 0
        while True:
            updates = await self.bot.get_updates(offset)
            for update in updates:
                offset = max(offset, update.get("update_id", 0) + 1)
                cq = update.get("callback_query")
                if cq:
                    await self._run_callback(cq)
                    continue
                message = update.get("message") or {}
                chat_obj = message.get("chat") or {}
                chat = str(chat_obj.get("id", ""))
                if not chat or chat not in self.chats:
                    log.info("ignored message from unauthorized chat %s", chat or "?")
                    continue
                text = message.get("text", "")
                sender = str((message.get("from") or {}).get("id", ""))
                armed = chat in getattr(self, "_pending_submit", set()) or chat in getattr(
                    self, "_pending_answer", {}
                )
                if is_write_text(text, armed) and not self._may_write(sender):
                    log.info("denied write from user %s in chat %s", sender or "?", chat)
                    await self.bot.send_message(chat, NOT_AUTHORIZED)
                    continue
                try:
                    await self.handle_command(chat, text)
                except Exception as exc:  # noqa: BLE001
                    log.warning("command failed: %s", _redact(str(exc), self.bot.token))
                    await self.bot.send_message(chat, "error handling command")

    async def _run_callback(self, cq: dict[str, Any]) -> None:
        message = cq.get("message") or {}
        chat = str((message.get("chat") or {}).get("id", ""))
        if not chat or chat not in self.chats:
            # callback_data is attacker-influenced: answer nothing else to a
            # chat outside TELEGRAM_ALLOW.
            log.info("ignored callback from unauthorized chat %s", chat or "?")
            try:
                await self.bot.answer_callback(cq.get("id", ""))
            except Exception:  # noqa: BLE001 - cosmetic
                pass
            return
        sender = str((cq.get("from") or {}).get("id", ""))
        if not self._may_write(sender):
            log.info("denied button press from user %s in chat %s", sender or "?", chat)
            try:
                await self.bot.answer_callback(cq.get("id", ""), NOT_AUTHORIZED)
            except Exception:  # noqa: BLE001 - cosmetic
                pass
            return
        try:
            await self.bot.answer_callback(cq.get("id", ""))
            await self.handle_callback(chat, message.get("message_id"), str(cq.get("data", "")))
        except Exception as exc:  # noqa: BLE001
            log.warning("callback failed: %s", _redact(str(exc), self.bot.token))
            await self.bot.send_message(chat, "error handling button")

    def _may_write(self, sender: str) -> bool:
        return bool(sender) and sender in getattr(self, "users", set())

    async def run(self) -> None:
        if not self.chats:
            raise SystemExit("TELEGRAM_ALLOW is empty - no chats to mirror to")
        if not self.users:
            log.warning("TELEGRAM_ALLOW_USERS is empty - all write commands are disabled")
        try:
            await self.bot.set_my_commands(botfather_commands())
        except Exception as exc:  # noqa: BLE001 - registration is best-effort
            log.warning("setMyCommands failed: %s", _redact(str(exc), self.bot.token))
        await asyncio.gather(
            self.run_events(),
            self.run_commands(),
            self.run_roster(),
            self.run_park_alerts(),
        )


class BotAPI:
    """Minimal async Telegram Bot API client (getUpdates + sendMessage)."""

    def __init__(self, token: str, poll_timeout_s: int = 25):
        self.token = token
        self.poll_timeout_s = poll_timeout_s
        self._client = httpx.AsyncClient(timeout=60.0)

    async def send_message(
        self, chat: str, text: str, markup: dict[str, Any] | None = None
    ) -> None:
        chunks = split_message(text)
        for index, chunk in enumerate(chunks):
            payload: dict[str, Any] = {"chat_id": chat, "text": chunk}
            # Buttons belong to the last chunk: the operator reads to the end
            # and answers there.
            if markup is not None and index == len(chunks) - 1:
                payload["reply_markup"] = markup
            r = await self._client.post(
                f"{API}/bot{self.token}/sendMessage",
                json=payload,
            )
            r.raise_for_status()

    async def set_my_commands(self, commands: list[dict[str, str]]) -> None:
        """Register the command list with BotFather (Telegram autocomplete)."""
        r = await self._client.post(
            f"{API}/bot{self.token}/setMyCommands",
            json={"commands": commands},
        )
        r.raise_for_status()

    async def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        """Acknowledge a button press (stops the client-side spinner)."""
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        r = await self._client.post(
            f"{API}/bot{self.token}/answerCallbackQuery",
            json=payload,
        )
        r.raise_for_status()

    async def edit_message_text(self, chat: str, message_id: int, text: str) -> None:
        r = await self._client.post(
            f"{API}/bot{self.token}/editMessageText",
            json={"chat_id": chat, "message_id": message_id, "text": text[:4000]},
        )
        r.raise_for_status()

    async def get_updates(self, offset: int) -> list[dict[str, Any]]:
        for attempt in range(3):
            try:
                r = await self._client.get(
                    f"{API}/bot{self.token}/getUpdates",
                    params={"timeout": self.poll_timeout_s, "offset": offset},
                )
                r.raise_for_status()
                return r.json().get("result", [])
            except Exception as exc:  # noqa: BLE001 - retry with backoff
                if attempt == 2:
                    log.warning("getUpdates failed, backing off: %s", _redact(str(exc), self.token))
                    await asyncio.sleep(5.0)
                    return []
                await asyncio.sleep(1.0 * (attempt + 1))
        return []

    async def close(self) -> None:
        await self._client.aclose()


# Second approval surface : tools registered from the hermes-mesh
# plugin when HERMES_APPROVAL_ENABLED is set. Empty while the flag is off.
HERMES_APPROVAL_TOOLS: dict[str, Any] = {}


def _hermes_approval_enabled() -> bool:
    """True only when HERMES_APPROVAL_ENABLED is explicitly turned on."""
    return os.environ.get("HERMES_APPROVAL_ENABLED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _maybe_register_hermes_approval() -> None:
    """Optionally register the Hermes mesh plugin as a second approval surface.

    Telegram stays the primary approval surface and is never touched here.
    When ``HERMES_APPROVAL_ENABLED`` is set, the hermes-mesh plugin's
    ``register(ctx)`` entry point is invoked so its ``mesh_decide`` /
    ``mesh_approvals`` tools become available to Hermes. With the flag unset
    (the default) this function does nothing at all.
    """
    if not _hermes_approval_enabled():
        return
    import importlib.util
    from pathlib import Path

    candidates = []
    home = os.environ.get("MEMNC_HOME")
    if home:
        candidates.append(Path(home).expanduser() / "plugins" / "hermes-mesh")
    # Repo checkout: src/memnc/telegram.py -> repo root.
    candidates.append(Path(__file__).resolve().parents[2] / "plugins" / "hermes-mesh")
    init = next((d / "__init__.py" for d in candidates if (d / "__init__.py").exists()), None)
    if init is None:
        logging.getLogger("memnc.hermes").warning(
            "HERMES_APPROVAL_ENABLED is set but the hermes-mesh plugin was not "
            "found; the Telegram approval surface stays the only surface"
        )
        return

    class _ApprovalContext:
        """Minimal plugin context: collects tools instead of dispatching them."""

        def register_tool(self, *, name, toolset, schema, handler, description) -> None:
            HERMES_APPROVAL_TOOLS[name] = {
                "toolset": toolset,
                "schema": schema,
                "handler": handler,
                "description": description,
            }

    spec = importlib.util.spec_from_file_location("memnc_hermes_mesh", init)
    if spec is None or spec.loader is None:
        logging.getLogger("memnc.hermes").warning("could not load the hermes-mesh plugin")
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.register(_ApprovalContext())
    logging.getLogger("memnc.hermes").info(
        "hermes-mesh plugin registered as second approval surface (%d tools)",
        len(HERMES_APPROVAL_TOOLS),
    )


async def amain() -> int:
    settings = Settings()
    logging.basicConfig(level=settings.log_level)
    _maybe_register_hermes_approval()
    # httpx logs every request URL at INFO, and the Bot API URL carries the token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    token = secret_text(settings.telegram_bot_token)
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN not set")
    bot = BotAPI(token, settings.telegram_poll_s)
    observer = TelegramObserver(settings, bot)
    try:
        await observer.run()
    finally:
        await bot.close()
        await observer.bus.close()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
