# PR #55 review — transferable findings

Source: review of `mem/worktree-task-branch` (PR #55), 33 inline comments plus a
structural pass over the artifact-transfer code. The point of this file is not
the PR: it is the rule set we want to feed back into the mesh so the same class
of defect stops being produced.

Every finding has the same shape:

- **Evidence** — what the code does today, with `file:line` at review time.
- **Why it matters** — the concrete failure, not a style preference.
- **Rule** — the sentence that belongs in the planner/coder instruction set.
- **Detect** — a command or check that finds it without a human reading the diff.

Status legend: `OPEN` still in the branch, `DRAFT` fixed locally in the review
worktree but not committed, `FIXED` resolved in the branch, `BY DESIGN`
accepted with a stated exception.

---

## A. Language and naming boundary

### A1. Repo prose is English; German is a leak

**Evidence.** GitHub code search `repo:dropicallus/memnc " und "` returns 4
hits (checked 2026-12-12). On the PR branch the same search finds
`docs/log/roadmap-log.md:3411`, `scripts/leakscan.py:57` and
`tests/e2e_model_lifecycle.py:41`. The first is a quoted conversation in the
dated log (allowed), the second is the detector itself (allowed), the third is
a test docstring — a real leak. `scripts/leakscan.py` already implements a
scored German detector, so the rule exists but its coverage does not.

**Why it matters.** Mixed-language code makes review, search and model context
unreliable: a coder model trained on the file starts answering in German, and
the next reviewer has to translate before judging. The repository language is a
contract, not a preference.

**Rule.** Repo content (code, comments, docstrings, docs, commit messages,
test names) is English. German is allowed only in `docs/log/roadmap-log.md`
(quoted conversation) and in the detector's own word lists.

**Detect.** `python3 scripts/leakscan.py <range>` in CI; extend the scan to
docstrings and untracked files, not just changed lines of tracked ones.

### A2. Milestone, roadmap and agenda IDs do not belong in product code

**Evidence.** `src/memnc/cli.py:2040` still ships `help="M10: split the plan
into independent subtasks"` — a milestone number in user-facing help. The PR
branch carries the same pattern in `worker.py:1446/1451`, `orchestrator.py:1647`
(`T7/MM3`), `routing.py:1`, `schema.py:110` (`Roadmap E9`), `worker.py:2304`.
`capacity.py` and `worktree.py` comments cite plan sections that no longer
resolve to anything a reader can open.

**Why it matters.** Milestone IDs are project bookkeeping. When the roadmap is
renumbered they rot silently, and a model reading them cannot tell which part
is the requirement and which part is the history. The reader ends up chasing a
document instead of the code.

**Rule.** Product code names behaviour, never the plan item that introduced it.
`board.py` and `board_feed.py` are the roadmap integration layer and may name
`docs/roadmap.md` and board states; nothing else may.

**Detect.**
`git grep -nE '\b(M[0-9]+|T[0-9]+\.[0-9]+|Roadmap|Agenda|plan §)\b' -- src`
and fail on hits outside `board*.py`.

### A3. Error codes and typed states, not free text and empty-string sentinels

**Evidence.** `worktree.py:358` and `:362` raise `NothingToCommit("harness
reported no writable paths")` — two different causes collapse into one
plain-text exception, so no caller can react differently. `worker.py:2282` sets
`parked_reason = ""` and later tests it for emptiness: an empty string here means
three different things (not parked, parked without reason, field never set).

**Why it matters.** Free text cannot be branched on, cannot be translated, and
cannot be counted in metrics. `""` as a sentinel is the classic way a field
silently means something different in each call site.

**Rule.** Failures carry a stable code (enum member) plus optional detail;
absent values are `None`, never `""`. Log lines are for humans, codes are for
callers and metrics.

**Detect.** `ruff` rule for `raise X("...")` on project exception types; grep
for `= ""` on model fields; grep for `if not <field>` where the field is a
string.

### A4. One message, one place

**Evidence.** `orchestrator.py:160`, `:163` and `:168` encode one policy in
three prose variants ("not valid JSON", "not a JSON object", "missing
model/node") for a parser that returns `None` in all three cases, so no caller
can tell them apart. `judge_panel.py:261` had a docstring that restated the type
signature and said nothing about the accepted shape; the fix is to document the
shape and the error, not the annotation.

**Why it matters.** Three strings for one outcome means three log queries, three
translations, and no way to count the real failure reasons. Signature
docstrings drift and teach the model to write more of them.

**Rule.** One failure, one log line, one code. A docstring states the contract
(input shape, invariants, what is raised) — never the parameter types.

---

## B. Constants, units and configuration

### B1. Magic numbers become settings or named constants

**Evidence.** `bus.py:144` used `timeout=30` for every `git show` (DRAFT:
`settings.git_show_timeout_s`, default 30 s). `orchestrator.py:2127` uses
`reaped.reaps >= 2` as the stuck threshold; the comment explains the policy but
the number is not configurable. `worktree.py:293` creates worktrees under the
system temp dir with no setting.

**Why it matters.** A hardcoded timeout is a bet about one machine. On an NFS
checkout 30 s per file turns a 40-file import into a 20-minute stall; on a fast
local disk the same number hides a hang.

**Rule.** Any number that encodes an environment assumption (time, size, count,
path) is a setting with a documented default, or a named module constant when it
is a physical fact.

**Detect.** grep for numeric literals inside `timeout=`, `sleep(`, `>=`,
`range(` in `src/`; review every hit in the PR.

### B2. One unit definition, one conversion

**Evidence.** `2**20` appeared in `model_manager.py:134-149` (eight times),
`vram_probe.py:65`, `model_transport.py:77`, `vram_probe.py:202`. DRAFT: a new
`src/memnc/units.py` with `MIB` and all four modules importing it.

**Why it matters.** Eight copies of the same conversion are eight chances to
write `1000**2` or forget the `round()`. The unit is a fact about the domain;
it deserves one name.

**Rule.** A unit conversion exists once, in `units.py`; call sites use the
named constant. Field names carry the unit (`_mb`, `_s`, `_bytes`).

**Detect.** `git grep -nE '\b(2\*\*20|1024\s*\*\s*1024|1000\s*\*\*\s*[23])\b' -- src`.

### B3. Tuning factors are config, not prose

**Evidence.** `capacity.py:86` used a bare `elapsed < 1.0` with a four-line
comment explaining why decay below one second is noise (DRAFT: `MIN_DECAY_S`).
`routing.py:52` derives the Thompson prior width from
`role_steps / 4.0` and `role_timeout_s / 600.0`; both divisors are invisible
policy.

**Why it matters.** The numbers that decide routing can only be tuned if they
can be named and changed without editing logic. Buried in an expression they
are effectively immutable.

**Rule.** A factor that shapes a decision is a named setting with a one-line
justification; the formula reads the names, never the literals.

**Detect.** grep for `/ [0-9]` and `* [0-9]` inside decision functions.

### B4. Tests do not hardcode fleet identities

**Evidence.** `tests/test_artifact_transfer.py:128-130` asserts
`meta == {"node": "node-a", ...}` — a host name in an assertion.
`tests/test_e9_mm3_planner_alloc.py:19` uses `trace_id="tr-1"` as an opaque
literal. `tests/fixtures/judge_panel/artifact_3.json` is a fixture with no
stated consumer; nothing in the diff proves it is needed.

**Why it matters.** A test that names a real node breaks when the fleet is
renamed and, worse, quietly documents the fleet in the repo (leakscan flags
hostnames for exactly this reason). Opaque literals become magic constants the
next test copies.

**Rule.** Test data uses clearly synthetic identities (`node-under-test`,
`trace-0001`) built from a fixture or enum. Every fixture names its consumer in
one line; no consumer, no fixture.

**Detect.** leakscan hostname class over `tests/`; grep for `node-[a-z]` in
`tests/`; a fixture-without-reference check in review.

---

## C. Structure

### C1. Entry-point scripts do not patch `sys.path`

**Evidence.** `scripts/run_judge_panel.py:47` and the same block at `:53`
insert `ROOT/"src"` into `sys.path` before importing `memnc`.

**Why it matters.** The script then runs against whatever tree it sits in,
ignoring the installed package — the classic source of "works on my checkout".
It also teaches every future script to do the same.

**Rule.** Scripts run as `python -m memnc.<module>` from the project
environment, or import the installed package. No `sys.path` surgery in `scripts/`.

**Detect.** `git grep -n 'sys.path' -- scripts`.

### C2. No second entry point for a feature that already has one

**Evidence.** `scripts/run_judge_panel.py` re-implements discovery, loading and
report writing around `judge_panel.pool_log_odds`, next to the existing CLI. Its
`:94` returns a human sentence (`"ledger has no judge_weights entries -> uniform
weights 1.0"`) where the caller needs a code, and `:104` sorts judge names as
free strings.

**Why it matters.** Two entry points drift: the script keeps working after the
CLI changes, then produces different weights. The mesh is then trained on two
truths.

**Rule.** One entry point per capability (`memnc.cli`); helper scripts may only
call it. Judge/model/role names come from the central enums, not `sorted(dict)`.

**Detect.** Review: any `scripts/*.py` with more than argument parsing and one
library call is a suspect.

### C3. Cross-node artifact transfer is its own module

**Evidence.** `bus.py` grew five methods (`ensure_artifacts`,
`publish_artifacts`, `latest_artifacts`, `import_artifacts`, plus the object
store handle) in a class that otherwise owns the connection, streams, KV and
the roster. The transport now depends on `settings`, `safe_path`, `atomic_write`
and `git show`.

**Why it matters.** `Bus` is the connection seam; every test that fakes a bus
now has to fake an object store. The artifact code cannot be tested without a
broker, and its failure modes are invisible in the bus tests.

**Rule.** A capability that has its own storage, its own failure modes and its
own tests lives in its own module (`artifacts.py`) and receives a transport
handle. `Bus` exposes the handle, not the policy.

**Detect.** A class that grows past its stated responsibility in one PR; review
`git diff --stat` per module, not per PR.

### C4. A worker never writes the shared checkout

**Evidence.** `import_artifacts` writes into `root`, and the only caller
(`worker.py:1021`) passes `settings.workspace_root` — the shared checkout, not
the task worktree the coder just committed to. The guarded case only overwrites
a file that still matches the publisher's base; a file that does not exist yet
is written unconditionally (D3). In review this overwrote a node-local edit
made after the task base: `control/base.py` came back byte-identical to its base
revision after a task that reported changing it.

**Why it matters.** The shared checkout is the integration point a human
reviews. A background task writing it makes every later diff unattributable and
can revert a fix that landed after the task started.

**Rule.** Artifacts land in the task's own worktree, before the commit that
publishes them. Humans merge; workers never write the shared tree.

**Detect.** Assert in the import path that the target is not the repo root
used by the orchestrator; a test that imports into a shared checkout must fail.

---

## D. Artifact transfer: concrete defects

These are the findings behind C3/C4. All seven live in `memnc/artifacts.py` now
and are covered by `tests/test_artifact_transfer.py` (17 tests).

### D1. Import target is the shared checkout — `FIXED`
`import_artifacts(task_id, root)` has one caller and that caller passes the
shared tree, before the alloc gate. Required: import into the task worktree;
the shared tree is read-only for workers.

### D2. Import runs before the allocation gate — `FIXED`
A rejected/stale task can still write files because the import happens earlier
in the command path. Required: import only after the gate admits the command,
and only into the task's own tree.

### D3. Missing or deleted files bypass the base guard — `FIXED`
The staleness check sits inside `if target.is_file():` (`bus.py:411`). A file
the publisher deleted, or one that never existed locally, is written
unconditionally — so a locally deleted file is resurrected with its base
content, and a publish-time deletion is not represented at all (`files` carries
content only). Required: per-file operation (`put`/`delete`) with the base guard
applied to every operation.

### D4. Binary and large files are corrupted — `FIXED`
Files travel as `dict[str, str]`; `bus.py:405` silently skips any non-str
entry, and the comparison path reads with `errors="replace"`, so invalid UTF-8
becomes U+FFFD and the original bytes are gone. Required: bytes end-to-end, a
size cap per file and per revision, and a rejection code — never a silent
replacement character or a silent skip.

### D5. Revision key is not unique and "latest" is string-sorted — `FIXED`
`rev = attempt` means two nodes on the same attempt overwrite each other;
`latest_artifacts` takes `sorted(names)[-1]`, so `rev-0010` sorts before
`rev-0009` only by accident of padding, and `list()` returns every object with
no cleanup. Required: `(task, node, attempt, seq)` in the key, numeric ordering,
and a retention rule (keep the last N per task).

### D6. One `git show` per file per command — `FIXED`
Staleness is checked file by file in the hot path. Required: one tree/blob
lookup per revision (or a cached base manifest published with the bundle), so a
40-file import is one git call, not 40.

### D7. Publish comment contradicts behaviour — `FIXED`
The comment says the object store keeps "merged files"; the code publishes the
task's changed files. Required: comment states the contract (changed files,
base revision, no merge semantics).

---

## E. Enforcement

Add to CI, in this order of value:

1. `scripts/leakscan.py` over the full diff **including untracked files and
   docstrings** (A1, B4).
2. A milestone-ID grep outside `board*.py` (A2).
3. A magic-number review checklist on `timeout=`, `>=`, `/ <num>` (B1, B3).
4. `ruff` rules that already cover most of A4/C1: `TID`, `PLR2004`, `EM101`,
   `TRY003`.
5. A test convention: fixtures must be referenced by name in a test (B4).
6. `git diff --stat` per module in PR review; a module that doubles in one PR
   is a design question, not a review comment (C3).

## F. Instruction card for the mesh

Short enough to inject into planner and critic prompts:

- Repo prose is English. No German in code, comments, tests or commits.
- No milestone, roadmap or agenda IDs in product code; describe behaviour.
- One failure, one log line, one stable error code. No `""` sentinels.
- Numbers that encode an environment assumption are settings; units exist once.
- A unit conversion, an enum, a subject, a KV key: one definition, imported.
- Workers write their own worktree only. The shared checkout is read-only.
- Artifacts are bytes, keyed by `(task, node, attempt, seq)`, base-guarded on
  create, update and delete.
- A docstring states the contract, never the types.
- Scripts have no `sys.path` surgery and no second implementation of a feature.
- Tests use synthetic identities and justify every fixture.

## G. Resolution of the inline comments

All 33 review threads were worked in the branch; the ones that changed code are
listed here so a reader can check the decision instead of the diff.

- **Plan labels out of comments.** `Slice A/B/C`, `D1/D3`, `T7/MM3`, `M10`,
  `14.14`, `Roadmap E9` are gone from `src/`, `scripts/` and `tests/`. The
  explanations stay; only the bookkeeping prefix is dropped. Pointers to a
  design document (`docs/roadmap.md`, `docs/instance-pool-fallback.md`) stay
  where the document is the actual specification.
- **Tuning factors moved to settings.** `capacity_probation_tasks`,
  `capacity_wilson_z`, `capacity_half_life_days`, `routing_prior_*`,
  `claim_ttl_s`, `heartbeat_stale_s`, `model_fault_cooldown_s`,
  `worktree_root`, `artifact_*`. `capacity.py` reads one `Policy` object
  instead of a dozen module constants.
- **Constants that stay constant.** `_GIT_TIMEOUT_S` in `worktree.py` guards
  against a wedged git process on a local plumbing call; it is a failure
  detector, not a deployment knob, and the comment now says so. The same holds
  for the NATS reconnect parameters in `bus.connect`.
- **Entry-point scripts.** `scripts/run_judge_panel.py` no longer defaults its
  root to `/`, takes `--root` explicitly, reports failures as
  `JudgePanelCode` values and labels its weights with `WeightSource` instead of
  free text.
- **Units.** Every `2**20` in `worker.py`, `vram_probe.py` and
  `model_manager.py` is `MIB` from `memnc.units`.
- **Docstrings over types.** `pool_verdicts`, `commit_worktree`,
  `_select_model`, `advertise_instance` and `Store.release_claim` now state
  the contract the caller has to honour, not the parameter list.
- **Fixtures.** `tests/fixtures/judge_panel/artifact_3.json` is gone;
  `tests/test_artifact_transfer.py` builds its trees at runtime, and
  `tests/test_e9_mm3_planner_alloc.py` uses synthetic identities.
