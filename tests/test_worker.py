import pytest

from memnc.config import Settings
from memnc.schema import CoderOutput, Envelope, TaskSnapshot
from memnc.worker import (
    Worker,
    checked_files,
    merge_written_files,
    python_syntax_errors,
    tool_key,
)


class FakeBus:
    def __init__(self):
        self.snapshots = {}

    async def get_snapshot(self, task_id):
        return self.snapshots.get(task_id)

    async def put_snapshot(self, snapshot):
        self.snapshots[snapshot.task_id] = snapshot.model_copy(deep=True)

    async def connect(self):
        return None

    async def close(self):
        return None


class FakeTools:
    available = True
    schemas = []

    def __init__(self):
        self.calls = []

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        return "result"

    async def close(self):
        return None


def make_worker(tmp_path, bus):
    settings = Settings(role="coder", workspace_root=tmp_path, mcp_enabled=False)
    return Worker(settings, backend=None, tools=FakeTools(), bus=bus)


def test_workspace_fault_when_repo_checkout_is_missing(tmp_path):
    """An unmounted repo must fail the run, never turn into a question."""
    settings = Settings(
        role="planner",
        workspace_root=tmp_path / "ws",
        worktree_sandbox=True,
        worktree_repo_root=tmp_path / "not-a-repo",
        mcp_enabled=False,
    )
    worker = Worker(settings, backend=None, tools=FakeTools(), bus=None)
    fault = worker._workspace_fault()
    assert "workspace not mounted" in fault
    assert "not-a-repo" in fault


def test_workspace_fault_clears_when_repo_checkout_exists(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    settings = Settings(
        role="planner",
        workspace_root=repo,
        worktree_sandbox=True,
        worktree_repo_root=repo,
        mcp_enabled=False,
    )
    worker = Worker(settings, backend=None, tools=FakeTools(), bus=None)
    assert worker._workspace_fault() == ""


def test_layout_note_is_appended_to_model_prompts(tmp_path):
    """T11: models must be told that workspace_root *is* the repo checkout."""
    worker = make_worker(tmp_path, None)
    prompt = worker._with_layout_note("BASE PROMPT")
    assert prompt.startswith("BASE PROMPT")
    assert str(tmp_path) in prompt
    assert "There is no" in prompt


def test_noop_coder_passes_ship_gate_only_with_existing_evidence(tmp_path):
    """A noop closes DONE only if its evidence paths really exist (ship gate)."""
    from memnc.results import artifact_gate
    from memnc.schema import ResultPayload
    from memnc.worker import verify_artifacts

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text("a = 1\nb = 2\n")

    good = CoderOutput(noop=True, evidence=["src/mod.py"], summary="done")
    sizes = verify_artifacts(tmp_path, checked_files(good))
    assert sizes == {"src/mod.py": (tmp_path / "src" / "mod.py").stat().st_size}
    gated = artifact_gate(
        ResultPayload(ok=True, artifact_sizes=sizes, artifact_lines={"src/mod.py": 2}), 1, 0
    )
    assert gated.ok

    fake = CoderOutput(noop=True, evidence=["src/missing.py"], summary="done")
    sizes = verify_artifacts(tmp_path, checked_files(fake))
    assert sizes == {"src/missing.py": -1}
    assert not artifact_gate(ResultPayload(ok=True, artifact_sizes=sizes), 1, 0).ok


def test_tool_key_is_stable_and_sensitive():
    assert tool_key("c1", "read", {"a": 1}) == tool_key("c1", "read", {"a": 1})
    assert tool_key("c1", "read", {"a": 1}) != tool_key("c2", "read", {"a": 1})
    assert tool_key("c1", "read", {"a": 1}) != tool_key("c1", "read", {"a": 2})


def test_python_syntax_errors_reports_only_broken_python():
    errors = python_syntax_errors(
        {"good.py": "x = 1\n", "bad.py": "if __name__ == $1):\n", "notes.txt": "x"}
    )
    assert len(errors) == 1
    assert errors[0].startswith("bad.py:")


def test_merge_written_files_prefers_json_artifacts():
    output = CoderOutput.model_validate(
        {
            "summary": "",
            "files": [{"path": "a.py", "content": "new"}],
            "commands": [],
        }
    )
    merged = merge_written_files(output, {"a.py": "old", "b.py": "tool"})
    assert merged == {"a.py": "new", "b.py": "tool"}


def test_note_written_tracks_only_successful_writes(tmp_path):
    worker = make_worker(tmp_path, FakeBus())
    worker._note_written("write_file", {"path": "a.py", "content": "x = 1"}, '{"ok": true}')
    worker._note_written("write_file", {"path": "b.py", "content": "y"}, '{"ok": false}')
    worker._note_written("read_file", {"path": "c.py"}, '{"ok": true}')
    assert worker._written_files == {"a.py": "x = 1"}


@pytest.mark.asyncio
async def test_tool_results_are_replayed_not_reexecuted(tmp_path):
    bus = FakeBus()
    worker = make_worker(tmp_path, bus)
    snapshot = TaskSnapshot(task_id="t1", trace_id="tr1", task="x")
    bus.snapshots["t1"] = snapshot
    envelope = Envelope(id="cmd1", task_id="t1", trace_id="tr1", kind="command", role="coder")

    first = await worker._execute_tool(envelope, "read_file", {"path": "a"})
    second = await worker._execute_tool(envelope, "read_file", {"path": "a"})

    assert first == second == "result"
    assert len(worker.tools.calls) == 1
    stored = bus.snapshots["t1"]
    assert len(stored.completed_tool_calls) == 1


@pytest.mark.asyncio
async def test_tool_results_from_previous_command_are_reexecuted(tmp_path):
    bus = FakeBus()
    worker = make_worker(tmp_path, bus)
    bus.snapshots["t1"] = TaskSnapshot(task_id="t1", trace_id="tr1", task="x")

    await worker._execute_tool(
        Envelope(id="cmd1", task_id="t1", trace_id="tr1", kind="command", role="coder"),
        "read_file",
        {"path": "a"},
    )
    await worker._execute_tool(
        Envelope(id="cmd2", task_id="t1", trace_id="tr1", kind="command", role="coder"),
        "read_file",
        {"path": "a"},
    )
    assert len(worker.tools.calls) == 2


def test_verify_gate_rejects_paths_outside_workspace(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from memnc.worker import Worker

    outside = tmp_path / "outside.py"
    outside.write_text("print('x')\n")
    ws = tmp_path / "ws"
    ws.mkdir()
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(workspace_root=str(ws))
    critique = SimpleNamespace(approved=False, summary="", issues=[])
    snap = SimpleNamespace(
        critique=critique,
        code=SimpleNamespace(files=[SimpleNamespace(path=str(outside))]),
        failed_checks=[],
    )
    asyncio.run(worker._verify_gate(snap))
    assert critique.approved is False
    assert "REJECTED" in critique.issues[0].issue


def test_mesh_submit_reports_orchestrator_rejection_as_failure():
    import asyncio
    import json
    from types import SimpleNamespace

    from memnc.worker import Worker

    class _NC:
        async def request(self, subject, payload, timeout):
            reply = {"error": "max_submit_depth 3 reached"}
            return SimpleNamespace(data=json.dumps(reply).encode())

    class _Bus:
        nc = _NC()

        async def get_snapshot(self, task_id):
            return None

    worker = Worker.__new__(Worker)
    worker.bus = _Bus()
    worker.settings = SimpleNamespace(max_submit_depth=3, node_name="node-a", mesh_claim=False)
    out = json.loads(
        asyncio.run(worker._mesh_submit(SimpleNamespace(task_id="t1"), {"task": "do it"}))
    )
    assert out["ok"] is False
    assert "max_submit_depth" in out["error"]
    from types import SimpleNamespace

    from memnc.worker import Worker


def test_test_gate_flips_false_approval_on_real_test_failure(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from memnc.worker import Worker

    (tmp_path / "app.py").write_text("def add(a, b): return a + b\n")
    (tmp_path / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 1) == 3\n"
    )
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(
        workspace_root=str(tmp_path), positive_test_gate=True
    )
    crit = SimpleNamespace(approved=True, summary="", issues=[])
    snap = SimpleNamespace(
        critique=crit,
        code=SimpleNamespace(files=[SimpleNamespace(path="app.py")]),
        failed_checks=[],
    )
    asyncio.run(worker._test_gate(snap))
    assert crit.approved is False
    assert crit.issues and crit.issues[0].severity == "blocker"
    assert "[test-gate]" in crit.issues[0].issue


def test_test_gate_keeps_approval_with_green_tests(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from memnc.worker import Worker

    (tmp_path / "app.py").write_text("def add(a, b): return a + b\n")
    (tmp_path / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 1) == 2\n"
    )
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(
        workspace_root=str(tmp_path), positive_test_gate=True
    )
    crit = SimpleNamespace(approved=True, summary="", issues=[])
    snap = SimpleNamespace(
        critique=crit,
        code=SimpleNamespace(files=[SimpleNamespace(path="app.py")]),
    )
    asyncio.run(worker._test_gate(snap))
    assert crit.approved is True
    assert "[test-gate] pytest passed" in crit.summary


def test_test_gate_records_gap_when_no_covering_test(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from memnc.worker import Worker

    (tmp_path / "app.py").write_text("def add(a, b): return a + b\n")
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(
        workspace_root=str(tmp_path), positive_test_gate=True
    )
    crit = SimpleNamespace(approved=True, summary="", issues=[])
    snap = SimpleNamespace(
        critique=crit,
        code=SimpleNamespace(files=[SimpleNamespace(path="app.py")]),
    )
    asyncio.run(worker._test_gate(snap))
    assert crit.approved is True  # approval stands, gap is only flagged
    assert crit.issues and "no pytest file found" in crit.issues[0].issue


def test_command_for_finished_task_is_acked_without_running():
    import asyncio
    from types import SimpleNamespace

    from memnc.schema import Envelope, TaskSnapshot, TaskState
    from memnc.worker import Worker

    class _Bus:
        async def get_snapshot(self, task_id):
            return TaskSnapshot(task_id=task_id, trace_id="tr", task="x", state=TaskState.FAILED)

        async def dead_letter(self, *args, **kwargs):
            raise AssertionError("unexpected dead letter")

    acked: list[bool] = []

    class _Msg:
        data = Envelope(id="cmd1", task_id="t1", trace_id="tr", kind="command").model_dump_json()

        async def ack(self):
            acked.append(True)

        async def nak(self, delay=None):
            raise AssertionError("unexpected nak")

    async def _run(*args, **kwargs):
        raise AssertionError("command ran for a finished task")

    worker = Worker.__new__(Worker)
    worker.bus = _Bus()
    worker.settings = SimpleNamespace(prefer_node="", node_name="node-a-coder", enforce_node_version=False)
    worker._run = _run  # type: ignore[method-assign]
    asyncio.run(worker._handle(_Msg()))
    assert acked == [True]


def test_revoked_node_naks_instead_of_running():
    """M7: a revoked node must not execute broadcast commands any more."""
    import asyncio
    from types import SimpleNamespace

    from memnc.revocation import RevocationRecord
    from memnc.schema import Envelope
    from memnc.worker import Worker

    class _Bus:
        async def get_snapshot(self, task_id):
            raise AssertionError("revoked node must not even read the task")

        async def revocation_of(self, node_id):
            return RevocationRecord(node_id=node_id, reason="pi harness missing", by="hermes")

        async def dead_letter(self, *args, **kwargs):
            raise AssertionError("unexpected dead letter")

    naked: list[float | None] = []

    class _Msg:
        data = Envelope(id="cmd1", task_id="t1", trace_id="tr", kind="command").model_dump_json()

        async def ack(self):
            raise AssertionError("revoked node acked a command it must decline")

        async def nak(self, delay=None):
            naked.append(delay)

    async def _run(*args, **kwargs):
        raise AssertionError("revoked node executed a command")

    worker = Worker.__new__(Worker)
    worker.bus = _Bus()
    worker.settings = SimpleNamespace(prefer_node="", node_name="node-b-coder", enforce_node_version=False)
    worker._run = _run  # type: ignore[method-assign]
    asyncio.run(worker._handle(_Msg()))
    assert naked == [2.0]
