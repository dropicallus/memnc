"""Mesh-Console: local web view of the mesh (S3).

Stdlib-only HTTP server (no framework) that renders the same state as
``meshctl tasks`` / ``ledger`` / ``registry`` / ``grants`` / ``trust`` in a
browser. Every request opens its own short-lived NATS connection, so the
console stays stateless and poll-friendly.

T4: the console can also forward a small set of human control commands
(pause/resume a node, cancel/retry a task) via ``POST /api/control``. It
always acts as agent ``console`` — the orchestrator grant-checks that id,
so without ``meshctl grant console`` the buttons answer with a deny.
Reads stay read-only.

Run with:  python -m memnc.console [--port 8765]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .bus import Bus
from .config import Settings, get_settings
from .console_view import (
    SILENT_NODE_AFTER_S,
    age_s,
    build_timeline,
    collect_problems,
    node_activity,
    state_of,
    summarize,
)
from .schema import TERMINAL_STATES

_REFRESH_MS = 3000
# E8 push stream (/api/events). The poll interval is the server-side check
# for change; the browser's own reconnect interval comes from `retry:`.
STREAM_POLL_S = 2.0
STREAM_TTL_S = 600.0
HEARTBEAT_S = 15.0

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>memnc mesh console</title>
<style>
:root { color-scheme: dark; }
body { background:#0d1117; color:#c9d1d9; font:14px/1.5 ui-monospace,monospace;
       margin:0; padding:1rem 1.5rem; }
h1 { font-size:1.1rem; color:#58a6ff; margin:0 0 .2rem; }
h2 { font-size:.95rem; color:#8b949e; border-bottom:1px solid #21262d;
     margin:1.4rem 0 .5rem; padding-bottom:.2rem; }
h3 { font-size:.85rem; color:#8b949e; margin:1rem 0 .3rem; }
#status { color:#8b949e; font-size:.8rem; }
.muted { color:#6e7681; font-weight:normal; }
table { border-collapse:collapse; width:100%; margin-bottom:.5rem; }
th { color:#8b949e; text-align:left; font-weight:normal; font-size:.8rem;
     border-bottom:1px solid #30363d; padding:.25rem .6rem; white-space:nowrap; }
td { padding:.25rem .6rem; border-bottom:1px solid #161b22; vertical-align:top; }
tr:hover td { background:#161b22; }
tr[data-id] { cursor:pointer; }
tr.sel td { background:#172033; }
.state { font-weight:bold; white-space:nowrap; }
.RECEIVED,.PLANNED { color:#8b949e; }
.PLANNING,.DISPATCHED,.CLAIMED,.CODING,.REVIEWING { color:#d29922; }
.CRITIQUE { color:#a371f7; }
.DONE { color:#3fb950; }
.FAILED,.CANCELLED { color:#f85149; }
.ok { color:#3fb950; } .warn { color:#d29922; } .bad { color:#f85149; }
pre { background:#010409; border:1px solid #21262d; border-radius:6px;
      padding:.6rem; overflow-x:auto; font-size:.75rem; }
button { background:#21262d; color:#c9d1d9; border:1px solid #30363d;
         border-radius:4px; padding:.15rem .5rem; cursor:pointer; font-size:.7rem; }
button:hover { background:#30363d; }
a { color:#58a6ff; text-decoration:none; }
.pill { display:inline-block; border-radius:9px; padding:0 .45rem; font-size:.7rem;
        border:1px solid #30363d; }
.sev-bad { border-color:#f85149; color:#f85149; }
.sev-warn { border-color:#d29922; color:#d29922; }
.sev-info { border-color:#30363d; color:#8b949e; }
.row-bad td { background:#2d1214; }
.row-warn td { background:#2b2412; }
#problems table { margin-bottom:0; }
.bar { background:#21262d; height:6px; border-radius:3px; overflow:hidden; margin-top:.1rem; }
.bar > span { display:block; height:100%; background:#58a6ff; }
</style>
</head>
<body>
<h1>memnc mesh console <span id="live" class="muted">· starting</span></h1>
<div id="status">connecting…</div>
<div id="problems"></div>
<h2>Nodes</h2><table id="nodes"></table>
<h2>Tasks</h2><table id="tasks"></table>
<div id="detail"></div>
<h2>Node roster (capabilities)</h2><table id="caps"></table>
<h2>Grants</h2><table id="grants"></table>
<h2>Trust</h2><table id="trust"></table>
<h2>Synergy (model pairs)</h2><table id="synergy"></table>
<h2>Ledger</h2><pre id="ledger">…</pre>
<script>
const esc = s => String(s ?? "").replace(/[&<>"']/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const REFRESH = _REFRESH_MS_PLACEHOLDER;
let selected = null, lastPush = 0;

function fmtAge(s) {
  if (s === null || s === undefined) return "-";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m" + String(s % 60).padStart(2, "0");
  if (s < 86400) return Math.floor(s / 3600) + "h" + String(Math.floor(s % 3600 / 60)).padStart(2, "0");
  return Math.floor(s / 86400) + "d";
}
function fill(id, rows) {
  const el = document.getElementById(id);
  if (rows) el.innerHTML = rows;
}
document.addEventListener("click", e => {
  const b = e.target.closest("button[data-action]");
  if (!b) return;
  const payload = {action: b.dataset.action};
  if (b.dataset.node) payload.node = b.dataset.node;
  if (b.dataset.task) payload.task_id = b.dataset.task;
  control(payload, b);
});

function renderProblems(d) {
  const sum = d.problem_summary || {total: 0, bad: 0, warn: 0, info: 0};
  const box = document.getElementById("problems");
  if (!sum.total) {
    box.innerHTML = '<h2>Problems</h2><div class="ok">✓ nothing needs a human</div>';
    return;
  }
  const counts = ['bad','warn','info'].filter(k => sum[k])
    .map(k => `<span class="sev-${k} pill">${sum[k]} ${k}</span>`).join(" ");
  box.innerHTML = '<h2>Problems <span class="muted">' + counts + '</span></h2>' +
    '<table><tr><th>sev</th><th>kind</th><th>subject</th><th>age</th>' +
    '<th>detail</th><th></th></tr>' +
    d.problems.map(p => {
      const act = p.action && p.action !== "answer"
        ? `<button data-action="${esc(p.action)}" data-task="${esc(p.task_id)}"` +
          ` data-node="${esc(p['node'])}">${esc(p.action)}</button>`
        : (p.task_id ? `<button data-action="show" data-task="${esc(p.task_id)}">open</button>` : "");
      return `<tr class="row-${esc(p.severity)}" data-id="${esc(p.task_id)}">` +
        `<td><span class="sev-${esc(p.severity)} pill">${esc(p.severity)}</span></td>` +
        `<td>${esc(p.kind)}</td><td>${esc(p.subject)}</td>` +
        `<td>${fmtAge(p.age_s)}</td>` +
        `<td>${esc(p.detail || p.title)}</td><td>${act}</td></tr>`;
    }).join("") + "</table>";
}

function renderNodes(d) {
  fill("nodes",
    "<tr><th>node</th><th>health</th><th>roles</th><th>models</th><th>vram</th>" +
    "<th>age</th><th>now running</th><th></th></tr>" +
    d.nodes.map(n => {
      const act = (n.activity || []).map(a =>
        `<div><span class="state ${esc(a.state)}">${esc(a.role)}</span> ` +
        `${esc(a.task_id)} <span class="muted">${fmtAge(a.age_s)}</span><br>` +
        `<span class="muted">${esc(a.task)}</span></div>`).join("");
      return `<tr><td>${esc(n.node_id)}</td>` +
        `<td class="${n.health === 'live' ? 'ok' : n.health === 'paused' ? 'warn' : 'bad'}">` +
        `${esc(n.health)}</td>` +
        `<td>${esc((n.roles || []).join(", "))}</td>` +
        `<td>${esc((n.models || []).join(", "))}</td>` +
        `<td>${esc(n.vram_gb)} GB ${esc(n.gpu)}</td>` +
        `<td>${fmtAge(n.age_s)}</td>` +
        `<td>${act || '<span class="muted">idle</span>'}</td>` +
        `<td><button data-action="${n.paused ? "resume_node" : "pause_node"}" ` +
        `data-node="${esc(n.node_id)}">${n.paused ? "resume" : "pause"}</button></td></tr>`;
    }).join(""));
}

function renderTasks(d) {
  const rows = d.tasks.map(t => {
    const cls = t.state === "FAILED" || t.state === "CANCELLED" ? "bad"
      : t.needs_human ? "warn" : "";
    return `<tr data-id="${esc(t.task_id)}" class="${selected === t.task_id ? 'sel' : ''}">` +
      `<td>${esc(t.task_id)}</td>` +
      `<td class="state ${esc(t.state)}">${esc(t.state)}` +
      `${t.needs_human ? ' <span class="pill sev-warn">needs you</span>' : ''}</td>` +
      `<td>${t.revisions}${t.attempt ? " · a" + t.attempt : ""}</td>` +
      `<td>${fmtAge(t.age_s)}</td>` +
      `<td class="muted">${esc(t.next_role || "")}</td>` +
      `<td>${esc(t.task)}</td>` +
      `<td>${t.terminal ? "" :
        `<button data-action="cancel" data-task="${esc(t.task_id)}">cancel</button> ` +
        `<button data-action="retry" data-task="${esc(t.task_id)}">retry</button>`}</td></tr>`;
  }).join("");
  fill("tasks",
    "<tr><th>task</th><th>state</th><th>rev</th><th>age</th><th>next</th>" +
    "<th>task text</th><th></th></tr>" + rows);
}

function render(d) {
  document.getElementById("status").textContent =
    "broker " + d.nats_url + " · " + d.tasks.length + " tasks, " +
    d.caps.length + " capabilities · " + new Date().toLocaleTimeString();
  renderProblems(d);
  renderNodes(d);
  renderTasks(d);
  fill("caps",
    "<tr><th>agent</th><th>skill</th><th>node</th><th>load</th><th>model</th></tr>" +
    d.caps.map(c =>
      `<tr><td>${esc(c.agent_id)}</td><td>${esc(c.skill)}</td>` +
      `<td>${esc(c.node ?? "-")}</td>` +
      `<td class="${c.load / c.capacity > .8 ? "bad" : "ok"}">${c.load}/${c.capacity}</td>` +
      `<td>${esc(c.model ?? "-")}</td></tr>`).join(""));
  fill("grants",
    "<tr><th>agent</th><th>level</th><th>by</th><th>expires</th></tr>" +
    d.grants.map(g =>
      `<tr><td>${esc(g.agent_id)}</td><td class="${g.level === "root" ? "warn" : "ok"}">` +
      `${esc(g.level)}</td><td>${esc(g.granted_by)}</td><td>${esc(g.expires)}</td></tr>`)
    .join(""));
  fill("trust",
    "<tr><th>agent</th><th>score</th><th>last</th></tr>" +
    d.trust.map(t =>
      `<tr><td>${esc(t.subject)}</td>` +
      `<td class="${t.score < .3 ? "bad" : "ok"}">${t.score.toFixed(2)}</td>` +
      `<td>${esc(t.last_outcome ?? "")}</td></tr>`).join(""));
  fill("synergy",
    "<tr><th>pair</th><th>n</th><th>successes</th><th>ratio</th><th>mean rev</th></tr>" +
    (d.synergy || []).map(s => {
      const parts = s.pair.split("|+|");
      const a = parts[0], b = parts.length > 1 ? parts[1] : "?";
      const cls = s.success_ratio >= .7 ? "ok" : (s.success_ratio < .4 ? "bad" : "warn");
      return `<tr><td>${esc(a)} + ${esc(b)}</td><td>${s.total}</td>` +
        `<td>${s.successes}</td><td class="${cls}">${s.success_ratio.toFixed(2)}</td>` +
        `<td>${s.mean_revisions.toFixed(2)}</td></tr>`;}).join(""));
  fill("ledger", esc(JSON.stringify(d.ledger, null, 2)));
  if (selected) renderDetail(selected);
}

async function poll() {
  try {
    const r = await fetch("/api/state");
    render(await r.json());
    document.getElementById("live").className = "ok";
    document.getElementById("live").textContent = "· live";
  } catch (e) {
    document.getElementById("status").innerHTML =
      '<span class="bad">broker unreachable: ' + esc(e.message) + "</span>";
    document.getElementById("live").className = "bad";
    document.getElementById("live").textContent = "· offline";
  }
}

function stepRow(s) {
  const open = s.task_id
    ? ` <a href="#" data-open="${esc(s.task_id)}">${esc(s.task_id)}</a>` : "";
  const dep = (s.depends_on || []).length ? esc(s.depends_on.join(", ")) : "-";
  const res = s.result ? `<div class="muted">${esc(s.result)}</div>` : "";
  return `<tr><td>${esc(s.step)}</td>` +
    `<td class="state ${esc(s.status.toUpperCase())}">${esc(s.status)}</td>` +
    `<td>${esc(s.description)}${res}${open}</td>` +
    `<td class="muted">${esc((s.skills || []).join(", "))}</td>` +
    `<td class="muted">${dep}</td>` +
    `<td class="muted">${esc(s.worker || "")}${s.attempts ? " · a" + s.attempts : ""}</td></tr>`;
}

async function renderDetail(taskId) {
  selected = taskId;
  const box = document.getElementById("detail");
  box.innerHTML = "<h2>Task " + esc(taskId) + "</h2><div class='muted'>loading…</div>";
  try {
    const [r1, r2] = await Promise.all([
      fetch("/api/task/" + taskId),
      fetch("/api/timeline/" + taskId),
    ]);
    const s = await r1.json();
    const tl = await r2.json();
    if (s.error || tl.error) {
      box.innerHTML = "<h2>Task " + esc(taskId) + "</h2><div class='bad'>" +
        esc(s.error || tl.error) + "</div>";
      return;
    }
    let html = `<h2>Task ${esc(taskId)} <span class="muted">${esc(tl.state)}` +
      `${tl.parent_task_id ? " · parent " + esc(tl.parent_task_id) : ""}` +
      `${tl.fanout ? " · fan-out" : ""}${tl.depth ? " · depth " + tl.depth : ""}</span></h2>`;

    const phases = Object.entries(tl.phase_s || {}).sort((a, b) => b[1] - a[1]);
    if (phases.length) {
      const top = Math.max(...phases.map(p => p[1]), 1);
      html += `<h3>Phase time <span class="muted">${tl.total_s.toFixed(1)}s total</span></h3>` +
        phases.map(([name, sec]) =>
          `<div><span class="state ${esc(name)}">${esc(name)}</span> ` +
          `<span class="muted">${sec.toFixed(1)}s</span>` +
          `<div class="bar"><span style="width:${Math.max(2, sec / top * 100).toFixed(1)}%"></span></div></div>`
        ).join("");
    }

    if ((tl.steps || []).length) {
      html += "<h3>Plan <span class='muted'>" +
        tl.steps.filter(s => s.status === "done").length + "/" + tl.steps.length +
        " steps done</span></h3><table>" +
        "<tr><th>#</th><th>status</th><th>step</th><th>skills</th><th>needs</th>" +
        "<th>worker</th></tr>" + tl.steps.map(stepRow).join("") + "</table>";
    }

    if (tl.route && Object.keys(tl.route).length) {
      html += "<h3>Routing</h3><ul>" + Object.entries(tl.route).map(([r, m]) =>
        "<li><b>" + esc(r) + "</b>: " + esc(m) + "</li>").join("") + "</ul>";
    }
    if ((tl.attempt_journal || []).length) {
      html += "<h3>Attempts</h3><ul>" + tl.attempt_journal.map(a =>
        "<li>" + esc(typeof a === "string" ? a : JSON.stringify(a)) + "</li>").join("") + "</ul>";
    }
    if ((tl.events || []).length) {
      html += "<h3>Timeline</h3><table><tr><th>at</th><th>+</th><th>state</th>" +
        "<th>event</th><th>detail</th></tr>" + tl.events.map(e =>
          `<tr><td class="muted">${esc((e.at || "").replace("T", " ").slice(0, 19))}</td>` +
          `<td class="muted">${e.dt_s === null ? "-" : e.dt_s.toFixed(1) + "s"}</td>` +
          `<td class="state ${esc(e.state)}">${esc(e.state)}</td>` +
          `<td>${esc(e.event)}</td>` +
          `<td>${esc(e.detail).replace(/\n/g, "<br>")}</td></tr>`).join("") + "</table>";
    }
    if (!tl.steps.length && !tl.events.length) {
      html += "<pre>" + esc(JSON.stringify(s, null, 2)) + "</pre>";
    }
    box.innerHTML = html;
  } catch (e) {
    box.innerHTML = "<h2>Task " + esc(taskId) + "</h2><div class='bad'>error: " +
      esc(String(e)) + "</div>";
  }
}

document.addEventListener("click", e => {
  const open = e.target.closest("a[data-open]");
  if (open) { e.preventDefault(); renderDetail(open.dataset.open); return; }
  const tr = e.target.closest("tr[data-id]");
  if (!tr || e.target.tagName === "BUTTON") return;
  if (tr.dataset.id) renderDetail(tr.dataset.id);
});

async function control(payload, btn) {
  if (btn) { btn.disabled = true; }
  try {
    const r = await fetch("/api/control", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (d.error) {
      document.getElementById("status").innerHTML =
        '<span class="bad">' + esc(d.error) + "</span>";
    } else { await poll(); }
  } catch (e) {
    document.getElementById("status").innerHTML =
      '<span class="bad">' + esc(e.message) + "</span>";
  } finally {
    if (btn) { btn.disabled = false; }
  }
}

// Push first, poll as the safety net: the SSE stream only carries state
// changes, so an idle mesh costs one request instead of one per interval.
function connectEvents() {
  if (!window.EventSource) return;
  const es = new EventSource("/api/events");
  es.addEventListener("state", ev => {
    lastPush = Date.now();
    document.getElementById("live").className = "ok";
    document.getElementById("live").textContent = "· live (push)";
    try { render(JSON.parse(ev.data)); } catch (_) {}
  });
  es.onerror = () => {
    document.getElementById("live").className = "warn";
    document.getElementById("live").textContent = "· reconnecting";
  };
}
poll();
if (window.EventSource) connectEvents();
setInterval(() => { if (Date.now() - lastPush > 2 * REFRESH) poll(); }, REFRESH);
</script>
</body></html>
""".replace("_REFRESH_MS_PLACEHOLDER", str(_REFRESH_MS))


def _field(obj, name, default=None):
    """Read a field from a pydantic model or a JSON dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _format_grants(grants) -> list[dict]:
    now = time.time()
    rows = []
    for g in grants:
        level = _field(g, "level")
        level = getattr(level, "value", level)
        expires_at = _field(g, "expires_at", 0) or 0
        rows.append(
            {
                "agent_id": _field(g, "agent_id"),
                "level": level,
                "granted_by": _field(g, "granted_by"),
                "expires": (f"in {expires_at - now:.0f}s" if expires_at > 0 else "never"),
            }
        )
    return rows


async def collect_state(settings, bus) -> dict:
    """M11c: the console is an API client — every field comes from the mesh API.

    No direct KV access: reads ride mesh.api.request.* (anycast, grant-free),
    same surface Telegram uses. Falls back to direct Bus reads only if the
    API server is unreachable (e.g. started before the orchestrator).
    """
    from .api import api_request

    async def try_api(verb: str, fallback, **args):
        try:
            resp = await api_request(bus, verb, timeout=5, **args)
            return resp["data"]
        except Exception:  # noqa: BLE001 - degrade to direct read, keep UI alive
            return await fallback()

    async def _synergy_fallback() -> list[dict]:
        from .synergy import compute_synergy_metrics

        metrics = compute_synergy_metrics(await bus.list_observations())
        return [{"pair": pair, **m} for pair, m in metrics.items()]

    def _plain(items):
        # api_request returns JSON dicts; the Bus fallback returns pydantic
        # models. Normalise once so every view model below sees dicts.
        return [i.model_dump() if hasattr(i, "model_dump") else i for i in items]

    tasks = _plain(await try_api("task.list", bus.list_tasks))
    nodes = _plain(await try_api("node.list", bus.list_nodes))
    caps = await try_api("cap.list", bus.list_capabilities)
    grants = await try_api("grant.list", bus.list_grants)
    trust = await try_api("trust.list", bus.list_trust)
    synergy = await try_api("obs.synergy", _synergy_fallback)
    ledger = await try_api("ledger.read", bus.read_ledger)
    node_rows = [
        {
            "node_id": n["node_id"],
            "roles": n["roles"],
            "models": n["models"],
            "vram_gb": n["vram_gb"],
            "gpu": n["gpu"],
            "load": n.get("load", 0.0),
            "paused": n["paused"],
            "updated_at": n["updated_at"],
            "age_s": age_s(n.get("updated_at")),
            "health": (
                "silent"
                if (age_s(n.get("updated_at")) or 0) > SILENT_NODE_AFTER_S
                else ("paused" if n["paused"] else "live")
            ),
            "activity": [],
        }
        for n in sorted(nodes, key=lambda n: n["node_id"])
    ]
    by_node = {row["node_id"]: row for row in node_rows}
    for node_id, entries in node_activity(tasks, nodes).items():
        by_node.setdefault(node_id, {"node_id": node_id, "activity": []})["activity"] = entries

    problems = collect_problems(tasks, nodes)
    return {
        "nats_url": settings.nats_url,
        "now": time.time(),
        "nodes": list(by_node.values()),
        "problems": problems,
        "problem_summary": summarize(problems),
        "tasks": [
            {
                "task_id": t["task_id"],
                "state": state_of(t),
                "revisions": t["revisions"],
                "created_at": t["created_at"],
                "task": t["task"][:80],
                "terminal": state_of(t) in TERMINAL_STATES,
                "next_role": t.get("next_role", ""),
                "claimed_by": t.get("claimed_by", ""),
                "needs_human": bool(t.get("needs_human")),
                "age_s": age_s(t.get("updated_at")),
                "attempt": t.get("attempt", 0),
            }
            for t in sorted(tasks, key=lambda s: s["created_at"], reverse=True)
        ],
        "caps": [
            {
                "agent_id": c["agent_id"],
                "skill": c["skill"],
                "node": c["node"],
                "load": c["load"],
                "capacity": c["capacity"],
                "model": c["model"],
            }
            for c in sorted(caps, key=lambda c: (c["agent_id"], c["skill"]))
        ],
        "grants": _format_grants(grants),
        "trust": [
            {
                "subject": t["subject"],
                "score": t["credit"],
                "last_outcome": t["rating"],
            }
            for t in trust
        ],
        "synergy": synergy,
        "ledger": ledger,
    }


class ConsoleHandler(BaseHTTPRequestHandler):
    settings: Settings | None = None  # injected in serve()

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path in ("/", ""):
                self._send(200, _PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/api/state":
                data = asyncio.run(collect_state(self.settings, _shared_bus()))
                self._send(200, json.dumps(data).encode(), "application/json")
            elif path.startswith("/api/task/"):
                task_id = path.removeprefix("/api/task/")
                data = asyncio.run(self._task(task_id))
                self._send(200, json.dumps(data).encode(), "application/json")
            elif path.startswith("/api/timeline/"):
                task_id = path.removeprefix("/api/timeline/")
                data = asyncio.run(self._timeline(task_id))
                self._send(200, json.dumps(data).encode(), "application/json")
            elif path == "/api/events":
                self._events()
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as exc:  # render errors in the page, not crash the poll
            body = json.dumps({"error": str(exc)}).encode()
            self._send(503, body, "application/json")

    async def _task(self, task_id: str) -> dict:
        from .api import api_request

        bus = _shared_bus()
        resp = await api_request(bus, "task.detail", task_id=task_id)
        return resp["data"]

    async def _timeline(self, task_id: str) -> dict:

        return build_timeline(await self._task(task_id))

    def _events(self) -> None:
        """E8: server-sent events — push state only when it actually changes.

        The page still polls as a safety net, but an idle mesh costs one
        request per change instead of one per interval. The stream expires
        after STREAM_TTL_S and the browser reconnects on its own.
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last: str | None = None
        last_write = time.time()
        deadline = last_write + STREAM_TTL_S
        try:
            self.wfile.write(b"retry: 5000\n\n")
            self.wfile.flush()
            while time.time() < deadline:
                state = asyncio.run(collect_state(self.settings, _shared_bus()))
                blob = json.dumps(state, sort_keys=True, default=str)
                if blob != last:
                    last = blob
                    self.wfile.write(f"event: state\ndata: {blob}\n\n".encode())
                    self.wfile.flush()
                    last_write = time.time()
                elif time.time() - last_write >= HEARTBEAT_S:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_write = time.time()
                time.sleep(STREAM_POLL_S)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _same_origin(self) -> bool:
        """Refuse cross-site and DNS-rebound requests (CSRF, rebinding).

        A browser form cannot send application/json, and a cross-site fetch
        that does is blocked by CORS (this server answers no preflight). The
        Host and Origin checks close the remaining gaps.
        """
        bound = self.server.server_address[0]
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in {"127.0.0.1", "localhost", bound}:
            return False
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).hostname == host

    def do_POST(self) -> None:
        """T4: forward a human control command through the API write path."""
        path = urlparse(self.path).path
        if path != "/api/control":
            self._send(404, b"not found", "text/plain")
            return
        if not self._same_origin():
            self._send(403, b'{"error": "cross-origin request refused"}', "application/json")
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send(415, b'{"error": "Content-Type must be application/json"}', "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            action = payload.get("action", "")
            if action not in ("pause_node", "resume_node", "cancel", "retry"):
                raise ValueError(f"action not allowed: {action!r}")
            data = asyncio.run(self._control(action, payload))
            self._send(200, json.dumps(data).encode(), "application/json")
        except Exception as exc:  # noqa: BLE001
            body = json.dumps({"error": str(exc)}).encode()
            self._send(503, body, "application/json")

    async def _control(self, action: str, payload: dict) -> dict:
        from .api import api_request

        verb = {
            "cancel": "task.cancel",
            "retry": "task.retry",
            "pause_node": "node.pause_node",
            "resume_node": "node.resume_node",
        }[action]
        args: dict = {"agent_id": "console"}
        if action in ("cancel", "retry"):
            args["task_id"] = str(payload.get("task_id", "")).lstrip("#")
        else:
            args["node"] = str(payload.get("node", ""))
        return await api_request(_shared_bus(), verb, timeout=15, **args)


_shared: Bus | None = None


def _shared_bus() -> Bus:
    """One connection for the whole console process (M11c API client)."""
    global _shared
    if _shared is None:
        _shared = Bus(ConsoleHandler.settings)  # type: ignore[arg-type]
    if _shared.nc is None:
        raise RuntimeError("console bus not connected")
    return _shared


def serve(port: int) -> None:
    global _shared
    settings = get_settings()
    ConsoleHandler.settings = settings
    _shared = Bus(settings)
    # Optional second approval surface (Roadmap E8); no-op unless
    # HERMES_APPROVAL_ENABLED is set. The console itself is unchanged.
    from .telegram import _maybe_register_hermes_approval

    _maybe_register_hermes_approval()

    async def _connect() -> None:
        assert _shared is not None
        await _shared.connect(attempts=5)

    asyncio.run(_connect())
    # Loopback by default: the console has no HTTP auth and forwards requests
    # as the trusted "console" identity. Remote access requires a reverse
    # proxy with auth (set CONSOLE_HOST deliberately).
    host = os.environ.get("CONSOLE_HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), ConsoleHandler)
    print(f"mesh console: http://{host}:{port}  (broker {settings.nats_url}, API client)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="read-only mesh web console")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    serve(args.port)
