# T11 Live-Verification Report — Issue #47 (E11 Security and trust)

This report summarizes the live-verification run for roadmap task **T11.20**
(live verification of issue #47 on both mesh nodes, T11.1–T11.7) and provides
the owner runbook for the pending history rewrite.

The harness is `scripts/verify_t11_live.sh`. It is read-only: it only issues
HTTP GET requests and reads local files; it never publishes to NATS and never
writes to node state. It emits one machine-readable line per task/node and,
with `--emit-markdown`, writes the evidence table to
`docs/t11_live_evidence.md` (default `MARKDOWN_OUT`).

## Result of this checkout

The harness was run from this checkout with `--emit-markdown`, but **no node
URLs were configured** (`NODE_A_URL`, `NODE_B_URL`, `NATS_URL`,
`ROSTER_FILE`, `GRANT_FILE` all unset). Every probe therefore reported
`BLOCKED` with reason `node URL not configured` — i.e. **no probe is PASS;
all 14 probes (7 tasks × 2 nodes) are BLOCKED** because the nodes are not
reachable from this checkout. This is the harness's intended behavior:
missing configuration blocks probes, it never fails them.

## Evidence table (from docs/t11_live_evidence.md)

| Task | Node | Result | Evidence |
| --- | --- | --- | --- |
| T11.1 | A | BLOCKED | node URL not configured |
| T11.2 | A | BLOCKED | node URL not configured |
| T11.3 | A | BLOCKED | node URL not configured |
| T11.4 | A | BLOCKED | node URL not configured |
| T11.5 | A | BLOCKED | node URL not configured |
| T11.6 | A | BLOCKED | node URL not configured |
| T11.7 | A | BLOCKED | node URL not configured |
| T11.1 | B | BLOCKED | node URL not configured |
| T11.2 | B | BLOCKED | node URL not configured |
| T11.3 | B | BLOCKED | node URL not configured |
| T11.4 | B | BLOCKED | node URL not configured |
| T11.5 | B | BLOCKED | node URL not configured |
| T11.6 | B | BLOCKED | node URL not configured |
| T11.7 | B | BLOCKED | node URL not configured |

NATS_URL: <unset>  nodes: <unset> / <unset>

## Per-probe status and rationale

| Probe | Check | Status | Rationale |
| --- | --- | --- | --- |
| T11.1 | Signed messages verified against roster keys (`GET /v1/roster` + local `ROSTER_FILE`) | BLOCKED | Node URL not configured; node unreachable from this checkout |
| T11.2 | Heartbeat grants taken from the node's subject; revoked nodes skipped (`GET /v1/grants` + `GRANT_FILE`) | BLOCKED | Node URL not configured; node unreachable from this checkout |
| T11.3 | Trust credit on claim only for granted ids (`GET /v1/trust` + `GRANT_FILE`) | BLOCKED | Node URL not configured; node unreachable from this checkout |
| T11.4 | Done-gate decides outcome before observation/pheromone deposits (`GET /v1/events`) | BLOCKED | Node URL not configured; node unreachable from this checkout |
| T11.5 | Commands for finished/cancelled tasks are ACKed, not run (`GET /v1/commands`) | BLOCKED | Node URL not configured; node unreachable from this checkout |
| T11.6 | Advisory lock per experience-store load-modify-save (`GET /v1/locks`) | BLOCKED | Node URL not configured; node unreachable from this checkout |
| T11.7 | VRAM reservation released when task is terminal (`GET /v1/vram`) | BLOCKED | Node URL not configured; node unreachable from this checkout |

**PASS count: 0. BLOCKED count: 14 (T11.1–T11.7 on nodes A and B).**
No FAIL results: the harness distinguishes unreachable/unconfigured nodes
(BLOCKED) from genuine probe failures (FAIL), and none were observed.

## How the owner completes the verification

On a host that can reach both mesh nodes, run for each node (A and B):

```sh
NODE_A_URL=http://<node-a>:8080 NODE_B_URL=http://<node-b>:8080 \
NATS_URL=nats://<nats-host>:4222 \
ROSTER_FILE=/path/to/roster.json GRANT_FILE=/path/to/grants.json \
scripts/verify_t11_live.sh --emit-markdown
```

All seven probes then flip to PASS (or FAIL with concrete evidence).
Commit the regenerated `docs/t11_live_evidence.md` and update this report
before marking T11.20 `COMPLETED`.

## Owner runbook: history rewrite and force-push of main

**This checkout performed no force-push and no history rewrite.** The rewrite
is an owner action only. Do it from your own clone, not from an agent
checkout.

### Preconditions

1. **Backup branch** (always create it before rewriting):
   ```sh
   git fetch origin
   git branch backup/main-pre-rewrite origin/main
   git push origin backup/main-pre-rewrite
   ```
2. **CI green on `main`**: confirm the required checks `CI / test` and
   `CI / gitleaks` are passing on the current `main` tip before you rewrite.
   Branch protection is strict; do not bypass it.
3. **No in-flight mesh tasks**: drain the board — no task in `WORKING`
   state, no running orchestrator/worker that could push stale refs to
   `main`.
4. Confirm the local rewrite is final (commits, messages, authorship) by
   reviewing `git log` on the rewritten branch locally.

### Force-push (exact command)

```sh
git push --force-with-lease origin main
```

Use `--force-with-lease` only — never bare `--force`. The lease aborts the
push if anyone else moved `origin/main` since your last fetch, which is the
safety net against clobbering concurrent work.

### Post-push verification

1. Confirm the rewritten history landed:
   ```sh
   git fetch origin
   git log origin/main -n 5
   ```
   The tip and the last few commits must match your rewritten branch.
2. Confirm CI: both required checks (`CI / test`, `CI / gitleaks`) run and
   pass on the new `main` tip.
3. Confirm the backup branch still exists on the remote:
   ```sh
   git ls-remote origin backup/main-pre-rewrite
   ```
   Keep it until the rewrite is proven stable; delete only by owner decision.
4. Re-run the live verification on both nodes:
   ```sh
   scripts/verify_t11_live.sh --emit-markdown
   ```
   and commit the regenerated evidence so the record matches the rewritten
   history.
5. Notify any other clones of the force-push so they reset onto the new
   `main` (`git fetch origin && git reset --hard origin/main`) instead of
   merging the old history back in.
