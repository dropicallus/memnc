# Concept: Hermes ↔ memnc Mesh

> Status: concept, not built. Tracked as roadmap T8.8. Subjects and grant rules follow `docs/plan.md`.

## Core Idea

Hermes is **not** a mesh worker. It is the **supervisor** — the intelligence that
decomposes tasks, delegates, validates results and decides. The mesh remains the
**resource layer** (models, VRAM, nodes).

Two connections:

```
┌─────────────────────────────────────────────────┐
│  HERMES (Supervisor)                            │
│  - Task Decomposition                           │
│  - Subagent Orchestration                       │
│  - Result Validation                            │
│  - Human contact (Telegram)                     │
└──────────┬──────────────────────┬──────────────┘
           │                      │
     [1] NATS Bus            [2] Events
     (AgentAdapter)         (Read-only)
           │                      │
┌──────────▼──────────────────────▼──────────────┐
│  memnc MESH                                   │
│  - NATS JetStream (tasks, registry, events)   │
│  - Orchestrator (routing, dispatch, ACL)      │
│  - Nodes: node-a, node-b (GPU and CPU hosts)  │
│  - Models: GGUF, Ollama, llama-server         │
└─────────────────────────────────────────────────┘
```

## [1] AgentAdapter — Hermes as Mesh Agent

**What exists:** `src/memnc/adapter.py` (M7, done). Generic NATS adapter:
- `advertise(skill)` → capability into the registry KV
- `_work_loop(subject)` → request/reply on `mem.agent.<id>.work`
- `_heartbeat_loop` → liveness + TTL refresh

**What is missing for Hermes:** a concrete **handler** that translates mesh tasks into
Hermes tasks:

```python
class HermesAdapter(AgentAdapter):
    def handler(self, payload: dict) -> dict:
        # payload: task, context, plan, role, model_override
        # → delegate to Hermes (CLI: hermes run --task "..." or API)
        # → Hermes decomposes, delegates to subagents, validates
        # → result back as JSON
        ...
```

**Flow:**
1. Orchestrator dispatches a role (e.g. `ROLE_CODING`)
2. Adapter receives on `mem.agent.hermes-supervisor.work`
3. Adapter calls Hermes
4. Hermes decomposes, delegates, validates
5. Result goes back into the mesh
6. Orchestrator checks: task done?

**Identity & ACL (M9):**
- `agent_id = "hermes-supervisor"`
- **CHAIN grant**, issued manually by the operator (`meshctl grant`), not AUTO. The automatic
  bootstrap grants only agents named after a node (`<node>-<role>`), and `hermes-supervisor` is
  not one (plan §21.2)
- Only reply on the own pinned inbox
- No access to foreign inboxes

**Skills:** `orchestration`, `code`, `research`, `planning`

## [2] Live-State Bridge — Mesh → Hermes (Read-only)

Hermes needs real-time insight into the mesh without controlling it.

**Option A (recommended): NATS subscription in the Hermes plugin**
- `plugins/memnc/` subscribes to `mesh.task.*.events` + `mesh.router.scores`
- Pushes events into the Hermes session
- The owner asks "What is running in the mesh?" → Hermes answers from live state
- No extra process, the scaffolding already exists

**Option B: HTTP sidecar**
- A small service reads NATS and serves REST/SSE on `:8480`
- Hermes fetches via curl
- Decoupled, but an extra process

## What Hermes Does NOT Do

| ❌ | Why |
|---|---|
| Mesh worker | Has no own model; is the supervisor |
| Write to the registry (without grant) | M9: deny by default |
| Address foreign inboxes | M9: pinned inbox |
| Router decisions | M8: orchestrator remains routing-authoritative |
| Node power control | Stays with the node controller (llauncher and WOL; roadmap T9.1, T3.6) |

## Implementation Steps (Order)

1. `HermesAdapter` in `plugins/memnc/` — concrete handler
2. Manual CHAIN grant by the operator
3. Events subscription — plugin subscribes to `mesh.task.*.events`
4. Test: mesh dispatches task → Hermes responds → mesh confirms

## Open Questions

- How does the Hermes adapter call Hermes? (CLI vs. API vs. directly in the process?)
- Grant bootstrap: decided. Manual, because the automatic bootstrap covers node-named agents only (plan §21.2).
- Should Hermes also be able to place **claims** (M11 referee mode)?
- Failure case: Hermes timeout → mesh retry? Who decides?

## Hermes approval surface (T8.8)

Approval survey. Approvals flow through the Telegram and console surfaces via
NATS request-reply (or the JetStream KV + decision event for model requests).
The Hermes plugin must reuse the same contract and is a second surface, not a
new decision path.

### Existing approval surfaces

| Flow | Transport | Request | Response |
|---|---|---|---|
| T3 approval gate (parked task) | NATS request-reply on `mesh.control` (`SUBJECT_CONTROL`) | `ControlCommand` JSON: `{"action": "decide", "agent_id": "...", "task_id": "...", "approved": true\|false}` | `{"ok": true, "task_id": "..."}` or `{"error": "..."}`; orchestrator emits `human_decision` on `mesh.task.{task_id}.events` |
| T7.5 model-request approve/reject | KV record + decision event | `ModelRequest` JSON (`request_id`, `model`, `action: load\|pull\|retire`, `status: pending`, `decided_by`, `decided_at`) written via `bus.put_model_request` | `bus.publish_model_decision` publishes `{"event": "model.decision", "request": {...}}` on `mesh.model.decision` (`SUBJECT_MODEL_DECISION`); workers pull it (`pull_model_decisions`) |
| Safety approval cards | in-process only (`src/memnc/safety.py`) | `Decision("approval_required", card=ApprovalCard)` with `card_id`, `command`, `role` | `SafetyGate.approve(card_id)` / `proceed(card_id)` → `Decision("proceed"\|"deny")`, ledger events `safety.approved` / `safety.deny` / `safety.proceed` |
| Telegram | bot commands `/approve` `/reject` and callback data `mr:<request-id>:approve\|reject` | resolves the pending `ModelRequest`, sets `status`, `decided_by: "telegram:<chat>"` | chat confirmation; then the T7.5 event above |
| CLI | `meshctl decide approve\|reject <request-id> [--by X]`, `meshctl gate approve\|reject <task-id>` | same ModelRequest / `ControlCommand` paths as above | same |

Key rules: `decide` requires `approved` to be an explicit `true`/`false`
(never absent); a task must actually be parked (`needs_human`); an approved
`pull` is refused when the model is not in `model_pull_whitelist`; decisions
are single (no bulk approvals).

### Hermes agent (T11.24)

Roadmap T11.24 covers presence/discovery via the NATS micro-service API; the
Synadia agents project (and its Agent Protocol draft) is the reference for an
optional interop profile, not a dependency. T8.8 builds on the Hermes agent
that already exists there and on the in-repo plugin `plugins/hermes-mesh`,
which exposes the tools `mesh_approvals` (pending model requests + duplicate
summary, via `meshctl mreqs --json`) and `mesh_decide` (`action: approve\|reject`,
`request_id`, runs `meshctl decide <action> <request-id> --by hermes`).
Registration is opt-in: `HERMES_APPROVAL_ENABLED=1` makes
`telegram._maybe_register_hermes_approval()` (also called from the console
startup) load the plugin into `HERMES_APPROVAL_TOOLS`; with the flag unset the
Telegram surface stays the only one.

### Integration contract for the plugin

1. **Model requests (primary surface):** read pending requests from the
   `ModelRequest` KV, write back `status: approved|rejected` with a prefixed
   `decided_by` (`hermes` or `hermes:<chat>`), then publish the decision on
   `mesh.model.decision` — identical shape to the Telegram path. Same
   whitelist refusal on `pull`.
2. **Approval gate (secondary):** issue a `ControlCommand` with
   `action: "decide"`, an `agent_id` that holds a grant in the M9 registry,
   and explicit `approved: true|false` over `mesh.control` request-reply;
   handle `{"ok": true, "task_id": ...}` vs `{"error": ...}`.
3. **Safety cards** stay in-process (`safety.py`); the plugin never bypasses
   them — it only relays human decisions.
4. No new subjects, no new decision semantics: the plugin is a drop-in second
   surface over the same subjects, fields and `card_id`/decision rules.
