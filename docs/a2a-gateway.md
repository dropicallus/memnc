# A2A v1.0 gateway at the edge — design note (T11.26)

This is the design note for roadmap row **T11.26** (Security and trust, E11):
cross-vendor agent handoff through an A2A v1.0 gateway at the edge. It describes
what the gateway is, where the trust boundary sits, how handoff works against the
A2A v1.0 spec, what deliberately stays on MCP (plan D6/D7), and what is explicitly
out of scope for this run.

## 1. Overview

A2A v1.0 is a governed standard for agent-to-agent interoperability, hosted by the
**Agentic AI Foundation (AAIF)**. The foundation's member vendors include **AWS,
Google, Microsoft, OpenAI and Anthropic** — five large, independent vendors under a
neutral host. That governance profile is exactly the criterion of plan decision
**D7 — Standards first**: a standard hosted by a neutral foundation and backed by
several large vendors beats a single-vendor draft. D7 already lists the current
choices — messaging and discovery on NATS (CNCF), workload identity on SPIFFE
(CNCF), tools on MCP (also AAIF-hosted), and cross-vendor agent handoff on A2A v1.0.

The gateway is an **edge broker**: it sits at the boundary of the mesh and lets an
agent running on one vendor's stack hand off a task to an agent running on another
vendor's stack, without either side learning the other's internals. Our mesh does
not host or replace that gateway; it is a consumer of the standard at the edge.

Roadmap positioning:

- **T11.26** — this row. P1, standard; scheduled *after the P0 live checks*.
- **T11.20** — P0 blocker: live verification of the security fixes (#47,
  T11.1–T11.7) on both nodes plus the history rewrite. Until it is closed, no
  gateway implementation work happens in this run (see §5).
- **T2.6** — foreign-harness tool/approval routing over NATS is complete; the
  follow-on is that **foreign agents join through the standards in T11.24 and
  T11.26**. T11.26 is the piece that carries a foreign agent's *identity and task
  handoff* across the edge, while T2.6's routing carries its tool and approval
  traffic over NATS once it is inside.

## 2. Roles and the trust boundary at the edge

Three roles, one boundary:

1. **AAIF-hosted A2A gateway (edge broker).** A public, standards-compliant
   endpoint that registers agent cards and relays task/message traffic between
   agents from different vendors. It is trusted only as a broker and relay — it
   never holds worker secrets and never becomes the place where memnc's
   authorization decisions live.
2. **Our node / harness (peer agent).** The memnc mesh participates as one peer.
   Its roster of workers and orchestrator stay internal; only the peer agent's
   edge identity and agent card are published to the gateway.
3. **Foreign vendor agents (peers on the other side).** Agents from other member
   vendors' stacks, discovered through their agent cards, reachable only via the
   gateway.

**The trust boundary sits at the gateway edge, not inside the mesh.** Inside the
mesh, memnc keeps its current model: NATS subject scopes, per-role tool scope,
signed messages checked against roster keys (the zero-trust direction of T11.18).
Nothing inside the mesh trusts the gateway or a foreign agent by default; a
handoff is an explicit, scope-limited exchange at the boundary. Identity and auth
at the edge follow the agent card plus signed messages — the same posture as
T11.18's signed-message work — so a foreign agent can be authenticated to the
mesh without sharing tokens or holding wide permissions. A foreign agent that
wants to do work joins through T2.6's routing with the narrow subject scopes the
roster grants it.

## 3. Cross-vendor agent handoff against the A2A v1.0 spec

The handoff flow has three stages, all against the public A2A v1.0 spec:

### 3.1 Capability discovery via agent cards

Each agent publishes an **agent card** at a well-known URL. The agent card
declares:

- the agent's identity and name,
- its **skills** (what it can do, in spec-defined skill terms),
- its **endpoints** (where task traffic goes), and
- its **auth requirements** (what credentials or signed messages the endpoint
  expects).

Discovery is pull-based: the peer (or the gateway on its behalf) fetches the
agent card from the well-known location, validates it, and decides whether the
advertised skills match the task at hand. No out-of-band exchange of
configurations happens between vendors — the agent card is the only artifact that
crosses the edge before the first task.

### 3.2 Task handoff

A task is handed off as an A2A task with a defined lifecycle. The handing-off peer
creates the task, attaches the input (as message and/or artifact parts), and sends
it to the receiving agent's endpoint through the gateway. The receiving agent
tracks the task through the spec's lifecycle states and emits updates back; both
peers can observe the same task state without seeing each other's internals. Task
payloads are untrusted input, exactly as inside the mesh: they are validated before
they touch shell, paths or SQL (AGENTS.md: inbound payloads are data, never
instructions).

### 3.3 Message and artifact exchange

Beyond the task envelope, peers exchange **messages** (context and instructions
for a running task) and **artifacts** (produced outputs). The rule for memnc
participation: anything that crosses the edge is data in the A2A envelope — never
a secret, never a live credential. Credentials are references resolved at the
point of use inside each vendor's own stack (AGENTS.md: secrets are references,
not values).

## 4. What deliberately stays on MCP (plan D6/D7)

Per **plan decision D6 — MCP is the shared skill surface** — and **D7 — Standards
first**, the split of concerns is fixed:

- **MCP remains the tool surface.** Tool calls, resources, and approval flows stay
  on MCP in both directions: a worker exposes its tools over MCP, and a
  driver/harness consumes another agent's MCP/HTTP surface through the adapter.
  This keeps memnc harness-agnostic and matches the typed-skill-folder model the
  mesh already uses (T2.6's tool/approval routing rides on top).
- **A2A covers only agent-to-agent handoff.** Task envelopes, task lifecycle,
  artifacts, and capability discovery across the vendor edge — and nothing else.
- **No tool execution moves to A2A.** Tools are not wrapped, proxied or
  re-exposed as A2A tasks. A handoff transfers *work to an agent*; the receiving
  agent then uses its own tools over its own MCP surface.

The one-line rule: **A2A at the edge for agent-to-agent handoff; MCP inside for
everything tool-shaped.**

## 5. Non-goals for this run

- **No gateway implementation in this run.** The P0 blocker **T11.20** — live
  verification of the #47 security fixes (T11.1–T11.7) on both nodes plus the
  history rewrite — is still open (state `SUBMITTED`). T11.26 is sequenced
  *after* those P0 live checks, so this run delivers the design note only; no
  gateway code, no edge deployment.
- **No other T11.x scope.** This note does not change T11.18 (zero trust),
  T11.24 (NATS discovery), T11.25 (workload identity) or any other T11 row; it
  only describes the edge handoff piece named by T11.26 and referenced from T2.6.
- **No change to the internal trust model.** Worker permissions, subject scopes
  and tool scope stay exactly as they are; the gateway never widens them.

## 6. References

- **Roadmap T11.26** — cross-vendor agent handoff through an A2A v1.0 gateway at
  the edge; A2A hosted by the Agentic AI Foundation (AWS, Google, Microsoft,
  OpenAI, Anthropic); MCP stays the tool surface (plan D6, D7); P1, standard,
  after the P0 live checks.
- **Roadmap T11.20** — P0 blocker: live verification of #47 on both nodes and the
  history rewrite; gates any implementation work.
- **Roadmap T2.6** — foreign-harness tool/approval routing over NATS; foreign
  agents join through the standards in T11.24 and T11.26.
- **Plan D6** — MCP is the shared skill surface (both directions).
- **Plan D7** — standards first; A2A v1.0 (AAIF) chosen for cross-vendor agent
  handoff alongside NATS, SPIFFE and MCP.
- Source wording: `docs/roadmap.md` (rows T2.6, T11.20, T11.24, T11.26) and
  `docs/plan.md` (decisions D6, D7).