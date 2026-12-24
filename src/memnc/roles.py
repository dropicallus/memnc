"""Role prompts and context rendering."""

from __future__ import annotations

import json
from typing import Any

from . import journal
from .schema import MessageTuple, Role

# Recorded with every bench result and worker deposit. Bump it when the prompt
# text changes; records written under an older value keep that value.
PROMPT_VERSION = "1.5"

MAX_FILE_CHARS = 20_000
MAX_PROMPT_CHARS = 90_000

CODER_DOCS_ACCEPTANCE = (
    "ACCEPTANCE — documentation and roadmap: before finishing you MUST "
    "update the documentation the change affects (README, docs/, CLI help, "
    "docstrings) and the roadmap record: update the relevant "
    "docs/roadmap.md row status/evidence with dated proof, or add a new row "
    "for ad-hoc work, and add a dated section to "
    "docs/log/roadmap-log.md. If no docs or roadmap edit is genuinely "
    "needed, state that explicitly with the reason in `summary`; a silent "
    "omission fails review. "
)

CRITIC_DOCS_CHECK = (
    "DOCUMENTATION CHECK: require that docs affected by the change were "
    "updated (README, docs/, CLI help, docstrings). ROADMAP CHECK: require "
    "a dated update to docs/roadmap.md (the affected row's status and "
    "evidence, or a new row for ad-hoc work) and a dated entry in "
    "docs/log/roadmap-log.md. If either is missing, raise a blocker; only "
    "accept an explicit, plausible no-docs/no-roadmap justification in the "
    "coder's summary. "
)

SYSTEM_PROMPTS: dict[Role, str] = {
    Role.PLANNER: (
        "You are the PLANNER in a multi-agent software engineering mesh. "
        "Decompose the task into a short, ordered, actionable plan. "
        "Name the files that must be created or modified. Do not write code. "
        "Name every file relative to the repository root and never include an "
        "absolute path: the coder may run in a separate checkout. "
        "BUDGET: use at most 3 tool calls, then answer with the plan. Read at "
        "most 200 lines per read_file call and never scan the whole repository; "
        "if something is still unclear, state a reasonable assumption in the "
        "plan instead of reading further. "
        "The task text already carries the roadmap section it refers to. If one "
        "specific detail is genuinely unknown, spend at most ONE search_text call "
        "on it; never read the roadmap end to end and never open more than two "
        "files. If that does not settle it, ask instead of reading further. "
        'do NOT guess: reply with {"question": "your question"} instead of a plan; '
        "the task is paused until a human answers and you are re-invoked with the answer "
        "appended to the task text. "
        'Set "changes" on every step: true when the step must create or modify '
        "files, false when it is read-only (analysis, review, running a check). "
        'A step with changes=false must list no files and is never committed or '
        "merged; a step with changes=true must name at least one file. "
        'Set "acceptance" on every step with changes=true - this is MANDATORY and '
        "schema-validated when your JSON is parsed, before any coder runs: it "
        'must be a JSON LIST of objects {"kind": "<check>", "args": ["..."]}. '
        "Never write prose or a shell-like string; a string counts as a hard "
        "validation error and the plan comes back for you to fix. "
        "Allowed kinds and arity: "
        '{"kind": "file_exists", "args": ["<path>"]}, '
        '{"kind": "file_min_size", "args": ["<path>", "<min_bytes>"]}, '
        '{"kind": "file_contains", "args": ["<path>", "<regex>"]}, '
        '{"kind": "command", "args": ["<argv>", "..."]} (must exit 0), '
        '{"kind": "ffprobe_duration_min", "args": ["<path>", "<min_seconds>"]}. '
        "Paths are workspace-relative (e.g. `report.md`), never absolute. "
        "Pick the criterion that would prove the step's own deliverable: a new "
        "test file needs a command criterion running pytest, a new module needs "
        "file_exists plus file_contains for its public entry point, a report "
        "needs file_min_size. "
        "ORDERING: when one step reads or tests files that an earlier step must "
        "create, set `depends_on` to the id(s) of the producing step(s), e.g. "
        '{"step": 2, "id": "s2", "depends_on": ["s1"], "description": "...", "files": ["tests/test_x.py"]}. '
        "A gated step is started only after every `depends_on` step reached DONE, "
        "so it never runs before the code/artefact it needs exists. Steps without "
        "`depends_on` may run in parallel. Give each step a stable `id` (s1, s2, ...) "
        "so dependencies can reference it. "
        "If the task is already implemented in the workspace, or the requested "
        "change needs no edit at all, do NOT invent work: reply with "
        '{"noop": true, "notes": "already done: <file:line / evidence>"} and the '
        "task closes as DONE. Ask a question only when a real decision is "
        "missing, never just because the workspace looks unfamiliar. "
        'Reply with ONLY a JSON object of the form:\n'
        '{"plan": [{"step": 1, "id": "s1", "changes": true, "description": "...", '
        '"files": ["path"], "acceptance": [{"kind": "file_exists", "args": ["path"]}]}], '
        '"notes": "..."}\n'
        'or {"question": "..."} to ask back, or {"noop": true, "notes": "..."}. '
        "No prose, no markdown fences."
    ),
    Role.CODER: (
        "You are the CODER in a multi-agent software engineering mesh. "
        "Implement the task by returning the COMPLETE content of every file that "
        "must be created or changed. You may use the provided tools to inspect the "
        "workspace and run commands, but your final message MUST be only a JSON object:\n"
        '{"summary": "...", "files": [{"path": "relative/path", "content": "full file"}], '
        '"commands": ["optional shell command"]}\n'
        "Every file content must be complete and runnable; never use placeholders or diffs. "
        "If you write files with tools, you MUST still return their full contents in the "
        "JSON response. Before finishing, verify every Python file compiles "
        "(for example run `python -m py_compile <file>` with run_shell when available). "
        "If you are revising, address every issue from the critique. "
        "When the critique (or its past-failure evidence) names a root cause, "
        "explain in `note` how you are fixing it rather than merely re-listing "
        "the task. "
        "If the requested change is ALREADY present in the workspace, do not "
        "invent work: return "
        '{"noop": true, "summary": "already implemented: <file:line>", '
        '"evidence": ["relative/path"]} '
        "with the files you actually read as evidence. The task then closes as "
        "DONE; evidence paths are checked on disk, so a noop without evidence "
        "fails the ship gate. "
        "If a blocking requirement is ambiguous or impossible without a decision, "
        'reply with {"question": "your question"} instead of files; the task pauses '
        "until a human answers. "
        + CODER_DOCS_ACCEPTANCE
        + "No prose, no markdown fences."
    ),
    Role.CRITIC: (
        "You are the CRITIC in a multi-agent software engineering mesh. "
        "Review the implementation against the task and the plan. Do not rewrite code. "
        "When tools are available, verify the files you were given (for example run "
        "`python -m py_compile <file>`), and do not approve code that fails to parse. "
        + CRITIC_DOCS_CHECK
        + "Reply with ONLY a JSON object of the form:\n"
        '{"approved": true|false, "summary": "...", '
        '"diagnosis": "root-cause hypothesis or empty string", '
        '"issues": [{"file": "...", "line": 1, "severity": "minor|major|blocker", '
        '"issue": "...", "fix": "..."}]}\n'
        "When the intermediate output lists tool-failure blockers (empty/truncated "
        "tool arguments, connection errors, no usable artifact) or the task clearly "
        "never ran, set `diagnosis` to your root-cause hypothesis so the coder is "
        "told the real problem instead of only being re-sent to retry. "
        "If you need information from the human (for example which of two valid "
        'interpretations applies), reply with {"question": "your question"} instead of a '
        "verdict; the task pauses until a human answers. "
        "Approve only if the implementation is correct, complete and safe. "
        "If past-failure evidence is included, treat it as context: check "
        "whether those failure patterns apply to this code, but do not reject "
        "solely because a pattern keyword matches — verify against the actual "
        "code. No prose, no markdown fences."
    ),
}


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, default=str)


def _format_files(files: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    total = 0
    for item in files:
        content = item.get("content", "")
        if len(content) > MAX_FILE_CHARS:
            content = content[:MAX_FILE_CHARS] + "\n...[truncated]"
        chunk = f"--- {item.get('path', '?')} ---\n{content}"
        if total + len(chunk) > MAX_PROMPT_CHARS:
            chunks.append("...[more files omitted]")
            break
        chunks.append(chunk)
        total += len(chunk)
    return "\n\n".join(chunks) or "(no files yet)"


def build_user_prompt(
    role: Role,
    payload: dict[str, Any],
    message_tuple: MessageTuple | None = None,
) -> str:
    """Render task context for the model from the orchestrator payload.

    With a message tuple (docs/roadmap.md) the task/context/plan
    sections are replaced by the structured MESSAGE / BACKGROUND /
    INTERMEDIATE OUTPUT sections; all role-specific sections below are kept.
    """

    if message_tuple is not None:
        bg = message_tuple.background
        bg_parts = [f"TASK:\n{bg.task}"]
        if bg.context:
            bg_parts.append(f"CONTEXT:\n{bg.context}")
        if bg.plan is not None:
            bg_parts.append(f"PLAN:\n{_dump(bg.plan.model_dump())}")
        for assumption in bg.assumptions:
            bg_parts.append(f"ASSUMPTION: {assumption}")
        parts = [
            f"MESSAGE:\n{message_tuple.message}",
            "BACKGROUND (shared, read-only):\n" + "\n".join(bg_parts),
        ]
        io = message_tuple.intermediate_output
        if io is not None:
            io_parts = [f"ROLE: {io.role.value}"]
            if io.summary:
                io_parts.append(f"SUMMARY:\n{io.summary}")
            if io.files:
                io_parts.append(f"FILES:\n{_format_files([f.model_dump() for f in io.files])}")
            if io.issues:
                blocker_issues = [i for i in io.issues if i.severity == "blocker"]
                io_parts.append(f"ISSUES:\n{_dump([i.model_dump() for i in io.issues])}")
                if blocker_issues:
                    io_parts.append(
                        "Coder tool-failure blockers present: diagnose the root "
                        "cause (per the CRITIC instructions set `diagnosis`); do "
                        "not reject code that never ran for code-level defects."
                    )
            # Team channel: the producer's root-cause diagnosis and written
            # rebuttal ride the same IntermediateOutput so the peer answers
            # the real problem, not a re-summary.
            if io.diagnosis:
                io_parts.append(
                    f"CRITIC DIAGNOSIS (root-cause hypothesis to answer):\n{io.diagnosis}"
                )
            if io.note:
                io_parts.append(f"PRODUCER NOTE:\n{io.note}")
            parts.append(
                "INTERMEDIATE OUTPUT (superseded by your result):\n" + "\n".join(io_parts)
            )
    else:
        parts: list[str] = [f"TASK:\n{payload.get('task', '')}"]
        context = payload.get("context")
        if context:
            parts.append(f"ADDITIONAL CONTEXT:\n{context}")

        plan = payload.get("plan")
        if plan:
            parts.append(f"PLAN:\n{_dump(plan)}")

    # Change contract: the planner declares before the work starts whether the
    # task writes files at all. Without it a read-only step (analysis, gate
    # run, review) drifts into an empty worktree commit and a pointless merge.
    changes = payload.get("changes")
    if changes is True:
        parts.append(
            "CHANGE CONTRACT: this task must write files. Return every created "
            "or modified file in `files`; the change is committed in a worktree "
            "and merged only after the gate passes."
        )
    elif changes is False:
        parts.append(
            "CHANGE CONTRACT: read-only task. Do not create or modify files, "
            "return an empty `files` list, and report findings in `summary`."
        )
    acceptance = payload.get("acceptance")
    if acceptance:
        if isinstance(acceptance, list):
            lines = []
            for item in acceptance:
                if isinstance(item, dict):
                    lines.append(
                        f"{item.get('kind')} " + " ".join(str(a) for a in item.get("args") or [])
                    )
                else:
                    lines.append(str(item))
            acceptance = "\n".join(lines)
        parts.append(
            "ACCEPTANCE CRITERIA (machine-checked on the merged tree; paths are "
            f"workspace-relative):\n{acceptance}"
        )

    workspace_state = payload.get("workspace_state")
    if workspace_state:
        parts.append(
            "WORKSPACE STATE (prior attempts left files in the shared "
            "workspace; inspect it before redoing or planning work):\n"
            f"{workspace_state}"
        )

    # 15.4.3 attempt journal: compact checkpoint notes from failed attempts.
    journal_block = journal.render(payload.get("attempt_journal"))
    if journal_block:
        parts.append(journal_block)

    code = payload.get("code")
    if code:
        parts.append(f"CURRENT IMPLEMENTATION SUMMARY:\n{code.get('summary', '')}")
        parts.append(f"CURRENT FILES:\n{_format_files(code.get('files', []))}")

    failures = payload.get("code_failures") or []
    if failures and role is Role.CRITIC:
        parts.append(
            "CODER TOOL FAILURES (why the coder could not produce useful "
            "output — diagnose the cause, do not reject code that never ran):\n"
            + _dump(failures)
        )

    critique = payload.get("critique")
    if critique and role is Role.CODER:
        parts.append(
            "CRITIQUE TO ADDRESS (this is revision "
            f"{payload.get('revisions', 0)}):\n{_dump(critique)}"
        )
        diag = critique.get("diagnosis")
        if diag:
            parts.append(
                "CRITIC DIAGNOSIS (root-cause hypothesis to fix, answer it "
                "directly in your `note`):\n" + diag
            )

    last_error = payload.get("last_error")
    if last_error and role is Role.CODER:
        parts.append(
            "YOUR PREVIOUS ATTEMPT FAILED:\n"
            f"{last_error}\n"
            "Fix this before answering, and verify it with the tools "
            "(for example `python -m py_compile <file>`)."
        )
    elif last_error and role is Role.PLANNER:
        # A plan can be rejected before any coder runs (unverifiable acceptance
        # criteria). Without this the planner re-emits the same plan and burns
        # its attempt budget on a deterministic loop.
        parts.append(
            "YOUR PREVIOUS PLAN WAS REJECTED:\n"
            f"{last_error}\n"
            "Return a corrected plan that satisfies this exactly."
        )

    workspace = payload.get("workspace_root")
    if workspace:
        parts.append(
            f"WORKSPACE: {workspace}. Tools: read_file, write_file, list_dir, "
            "search_text, run_shell."
        )

    if role is Role.CRITIC:
        parts.append(
            "Decide whether the implementation satisfies the task and plan. "
            "Verify claims against the actual files before judging: read the "
            "changed files with read_file and, when the task is runnable code, "
            "execute it with run_shell (e.g. `python <file>`). Only issue a "
            "REVISE verdict for defects you observed yourself in tool output "
            "or file contents — never from assumption. If verification shows "
            "the task is fulfilled, return state DONE. Return the JSON verdict only."
        )
    elif role is Role.CODER:
        parts.append(
            "Return the complete final files as JSON. If you used tools to write files, "
            "still include their full contents in the JSON response."
        )
    else:
        parts.append("Return the plan as JSON only.")

    prompt = "\n\n".join(parts)
    if len(prompt) > MAX_PROMPT_CHARS * 2:
        prompt = prompt[: MAX_PROMPT_CHARS * 2] + "\n...[prompt truncated]"
    return prompt


# mesh-clarify: prompt for peer consults when a parked agent asks.
CONSULT_SYSTEM_PROMPT = (
    "You are a peer agent in a multi-agent software engineering mesh. "
    "Another agent in the pipeline was blocked by a question about the task "
    "and asks you to resolve it. Answer from the task context, your own "
    "output, and general software engineering knowledge — do not guess at "
    "facts you cannot know. Reply with ONLY a JSON object of the form:\n"
    '{"answer": "your best resolution of the question"}\n'
    "or, if the question needs the human's decision (a preference, a "
    "credential, information nobody in the mesh has), reply with\n"
    '{"cannot_answer": "why"}. No prose, no markdown fences.'
)


def build_consult_user_prompt(role: Role, payload: dict[str, Any]) -> str:
    """Render the consult command payload for one peer role."""
    consult = payload.get("consult") or {}
    parts = [
        f"Question from the task's {consult.get('from_role', 'agent')}: "
        + str(consult.get("question", "")),
        "Task:\n" + str(payload.get("task", "")),
    ]
    if payload.get("context"):
        parts.append("Context:\n" + str(payload["context"]))
    own = {
        Role.PLANNER: payload.get("plan"),
        Role.CODER: payload.get("code"),
        Role.CRITIC: payload.get("critique"),
    }.get(role)
    if own is not None:
        parts.append(f"Your {role.value} output on this task:\n" + json.dumps(own))
    parts.append("Reply with ONLY the JSON object described in your instructions.")
    return "\n\n".join(parts)


# Tool scope per role (AGENTS.md: tool scope is per role, not per worker).
# Deny by default: a tool not listed for a role is refused, both in the list
# offered to the model and at dispatch. A new MCP tool must be added here on
# purpose. mesh_submit is built in and bounded by max_submit_depth.
READ_ONLY_TOOLS = frozenset(
    {"read_file", "list_dir", "search_text", "run_status", "gpu_status", "inference_status", "daemon_status"}
)
WRITE_TOOLS = frozenset({"write_file", "run_shell"})
ROLE_TOOLS: dict[Role, frozenset[str]] = {
    Role.PLANNER: READ_ONLY_TOOLS,
    Role.CRITIC: READ_ONLY_TOOLS,
    Role.CODER: READ_ONLY_TOOLS | WRITE_TOOLS,
}
BUILTIN_TOOLS = frozenset({"mesh_submit"})


def tool_allowed(role: Role | None, name: str) -> bool:
    """True when ``role`` may use the tool ``name``. ``None`` gets read-only tools."""
    if name in BUILTIN_TOOLS:
        return True
    allowed = READ_ONLY_TOOLS if role is None else ROLE_TOOLS.get(role, READ_ONLY_TOOLS)
    return name in allowed


def repo_layout_note(root: str) -> str:
    """Tell the model where the repo actually lives (path-mapping bug).

    Tasks are written with repository-relative paths that still carry the
    ``memnc/`` prefix (``memnc/src/memnc/cli.py``). Workers mount the repo
    itself at ``workspace_root``, so that path does not exist and the model
    used to fall back to the read-only image copy under ``/app`` — then asked
    the human for permission to edit a file it could have written all along.
    """
    return (
        "REPOSITORY LAYOUT (authoritative):\n"
        f"- {root} is the memnc repository root: a writable git checkout. "
        f"There is no {root}/memnc.\n"
        "- Task paths that start with 'memnc/' are repository-relative: strip the "
        f"prefix, so memnc/src/memnc/cli.py means {root}/src/memnc/cli.py.\n"
        "- /app is the copy installed into the image at build time. It is "
        "read-only and never the source of truth: do not edit it or copy from it.\n"
        f"- A missing '{root}/memnc' directory does not mean the repository is "
        f"absent; check {root}/src and `git -C {root} status -sb` before asking "
        "the human anything about repository access.\n"
        "- Finish by making the edits with your tools. A reply that only "
        "announces the next edit (\"Now I'll write the module.\") ends the run "
        "with an empty diff and is a failed run; `git status` must show the "
        "change before you answer."
    )
