from pathlib import Path

from memnc import roadmap_kanban

ROADMAP = """# Test roadmap

## E1 Test

| ID | Task | State | Evidence |
|---|---|---|---|
| T1.1 | Closed thing | ✅ | **P1** |
| T1.2 | Open thing | ☐ | **P1** |
| T1.3 | Partial thing | 🟡 | **P1** |
"""


def task(task_id: str, body: str, *, status: str = "done", workspace: str = "/repo"):
    return {
        "id": task_id,
        "title": f"Task {task_id}",
        "body": body,
        "status": status,
        "workspace_path": workspace,
    }


def kinds(findings):
    return [finding.kind for finding in findings]


def test_parses_all_three_markers():
    row = roadmap_kanban.parse_link("Roadmap: T1.2")
    new = roadmap_kanban.parse_link("Roadmap: new")
    none = roadmap_kanban.parse_link("Roadmap: none — rotate logs")
    assert row is not None and (row.kind, row.target) == ("row", "T1.2")
    assert new is not None and new.kind == "new"
    assert none is not None and (none.kind, none.reason) == ("none", "rotate logs")


def test_missing_marker_is_reported_for_the_workspace_only():
    tasks = [
        task("t_1", "no marker"),
        task("t_2", "", workspace="/other"),
    ]
    findings = roadmap_kanban.audit(tasks, ROADMAP, "/repo")
    assert [(f.task_id, f.kind) for f in findings] == [("t_1", "missing_link")]


def test_done_task_with_closed_row_is_clean():
    tasks = [task("t_1", "Roadmap: T1.1")]
    assert roadmap_kanban.audit(tasks, ROADMAP, "/repo") == []


def test_done_task_with_open_row_is_reported():
    tasks = [task("t_1", "Roadmap: T1.2")]
    assert kinds(roadmap_kanban.audit(tasks, ROADMAP, "/repo")) == ["done_but_row_open"]


def test_partial_row_accepts_a_done_task():
    tasks = [task("t_1", "Roadmap: T1.3")]
    assert roadmap_kanban.audit(tasks, ROADMAP, "/repo") == []


def test_unknown_row_is_reported():
    tasks = [task("t_1", "Roadmap: T9.9")]
    assert kinds(roadmap_kanban.audit(tasks, ROADMAP, "/repo")) == ["unknown_row"]


def test_adhoc_task_must_be_filed_when_done():
    done = [task("t_1", "Roadmap: new")]
    open_task = [task("t_2", "Roadmap: new", status="ready")]
    assert kinds(roadmap_kanban.audit(done, ROADMAP, "/repo")) == ["new_not_filed"]
    assert roadmap_kanban.audit(open_task, ROADMAP, "/repo") == []


def test_none_requires_a_reason():
    tasks = [task("t_1", "Roadmap: none")]
    assert kinds(roadmap_kanban.audit(tasks, ROADMAP, "/repo")) == ["missing_reason"]
    tasks = [task("t_1", "Roadmap: none — restart the hub")]
    assert roadmap_kanban.audit(tasks, ROADMAP, "/repo") == []


def test_conflicting_markers_are_reported():
    tasks = [task("t_1", "Roadmap: T1.1\nRoadmap: new")]
    assert kinds(roadmap_kanban.audit(tasks, ROADMAP, "/repo")) == ["invalid_link"]


def test_roadmap_can_cite_a_kanban_id():
    tasks = [task("t_1", "Roadmap: T1.2", status="ready")]
    text = ROADMAP.replace("**P1** |", "**P1** · kanban: t_1 |", 1)
    # t_1 points at the open row, so there is no finding for it.
    assert roadmap_kanban.audit(tasks, text, "/repo") == []


def test_unknown_kanban_ref_is_reported():
    text = ROADMAP.replace("**P1** |", "**P1** · kanban: t_deadbeef |", 1)
    assert [f.kind for f in roadmap_kanban.audit([], text, "/repo")] == ["unknown_kanban_ref"]


def test_check_script_uses_the_task_file(tmp_path: Path):
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "roadmap_kanban.py"
    spec = importlib.util.spec_from_file_location("roadmap_kanban_script", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    tasks = tmp_path / "tasks.json"
    tasks.write_text(
        '[{"id":"t_1","title":"x","body":"Roadmap: T1.1","status":"done",'
        '"workspace_path":"/repo"}]',
        encoding="utf-8",
    )
    assert module.main(["--tasks-file", str(tasks), "--workspace", "/repo"]) == 0
