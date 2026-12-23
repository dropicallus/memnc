import asyncio
import json

import pytest

from memnc.mcp.tools_fs import list_dir, read_file, search_text, write_file
from memnc.mcp.tools_shell import minimal_env, run_shell


def test_write_then_read(tmp_path):
    assert json.loads(write_file(tmp_path, "a/b.txt", "hello"))["ok"]
    result = json.loads(read_file(tmp_path, "a/b.txt"))
    assert result["content"] == "hello"
    assert result["truncated"] is False


def test_read_missing_file_reports_error(tmp_path):
    assert json.loads(read_file(tmp_path, "nope.txt"))["ok"] is False


def test_write_outside_workspace_is_rejected(tmp_path):
    result = json.loads(write_file(tmp_path, "../escape.txt", "x"))
    assert result["ok"] is False


def test_list_dir_filters_prefix(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x")
    (tmp_path / "other.py").write_text("y")
    files = json.loads(list_dir(tmp_path, "src"))["files"]
    assert files == ["src/a.py"]


def test_list_dir_depth_is_relative_to_requested_path(tmp_path):
    """Regression: list_dir("src/memnc") used to return [] because the walk
    started at the workspace root and depth 2 never reached files inside
    src/memnc. Agents then concluded the package did not exist."""
    nested = tmp_path / "src" / "memnc" / "bench"
    nested.mkdir(parents=True)
    (nested / "runner.py").write_text("x")
    (tmp_path / "src" / "memnc" / "config.py").write_text("y")
    result = json.loads(list_dir(tmp_path, "src/memnc"))
    assert result["ok"] is True
    assert "src/memnc/config.py" in result["files"]
    assert "src/memnc/bench/runner.py" in result["files"]


def test_list_dir_not_hidden_by_unrelated_top_level_entries(tmp_path):
    """Regression: the 200-entry cap was global, so a big sibling directory
    could consume it and make src/ look empty."""
    bulk = tmp_path / "assets"
    bulk.mkdir()
    for i in range(400):
        (bulk / f"f{i}.txt").write_text("x")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("y")
    assert json.loads(list_dir(tmp_path, "src"))["files"] == ["src/app.py"]


def test_list_dir_missing_path_is_an_error(tmp_path):
    result = json.loads(list_dir(tmp_path, "nope"))
    assert result["ok"] is False
    assert "no such directory" in result["error"]


def test_search_text(tmp_path):
    (tmp_path / "a.py").write_text("import os\nVALUE = 42\n")
    result = json.loads(search_text(tmp_path, r"VALUE\s*=\s*42"))
    assert result["ok"] is True
    assert result["matches"][0]["line"] == 2


@pytest.mark.asyncio
async def test_shell_runs_in_workspace(tmp_path):
    (tmp_path / "here.txt").write_text("x")
    result = json.loads(await run_shell(tmp_path, "cat here.txt", timeout_s=5, allow_shell=True))
    assert result["ok"] is True
    assert result["stdout"] == "x"
    assert result["exit_code"] == 0


@pytest.mark.asyncio
async def test_shell_timeout_is_killed(tmp_path):
    result = json.loads(await run_shell(tmp_path, "sleep 5", timeout_s=1, allow_shell=True))
    assert result["timed_out"] is True
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_shell_returns_when_a_background_child_holds_stdout(tmp_path):
    result = json.loads(
        await asyncio.wait_for(
            run_shell(tmp_path, "sleep 30 & echo started", timeout_s=20, allow_shell=True),
            timeout=10,
        )
    )
    assert result["ok"] is True
    assert result["stdout"] == "started\n"


@pytest.mark.asyncio
async def test_shell_disabled(tmp_path):
    result = json.loads(await run_shell(tmp_path, "echo hi", allow_shell=False))
    assert result["ok"] is False
    assert "disabled" in result["error"]


@pytest.mark.asyncio
async def test_shell_rejects_cwd_escape(tmp_path):
    result = json.loads(await run_shell(tmp_path, "ls", cwd="..", allow_shell=True))
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_shell_truncates_output(tmp_path):
    result = json.loads(await run_shell(tmp_path, "printf 'x%.0s' {1..100}", max_output_bytes=10))
    assert result["truncated"] is True
    assert result["stdout"] == "x" * 10


@pytest.mark.asyncio
async def test_shell_output_survives_many_reads(tmp_path):
    cmd = "for i in $(seq 1 2000); do echo line$i; sleep 0.001; done"
    result = json.loads(await run_shell(tmp_path, cmd, max_output_bytes=4_096))
    assert result["truncated"] is True
    assert len(result["stdout"]) == 4_096
    assert result["stdout"].startswith("line1\nline2\n")


@pytest.mark.asyncio
async def test_shell_small_output_is_not_truncated(tmp_path):
    cmd = "for i in $(seq 1 50); do echo line$i; sleep 0.001; done"
    result = json.loads(await run_shell(tmp_path, cmd, max_output_bytes=65_536))
    assert result["truncated"] is False
    assert result["stdout"].splitlines()[-1] == "line50"


def test_minimal_env_drops_secrets(monkeypatch):
    monkeypatch.setenv("NATS_TOKEN", "secret-token")
    monkeypatch.setenv("INFERENCE_API_KEY", "secret-key")
    env = minimal_env()
    assert "NATS_TOKEN" not in env
    assert "INFERENCE_API_KEY" not in env
    assert "PATH" in env


def test_run_status_refuses_paths_outside_workspace(tmp_path):
    from memnc.mcp.tools_monitor import run_status

    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.log"
    outside.write_text("TOKEN=abc\n")
    (ws / "escape.log").symlink_to(outside)
    result = run_status("memnc-no-such-process-xyz", log=str(outside), root=ws)
    assert "rejected" in result["log_tail"]
    result = run_status("memnc-no-such-process-xyz", log="escape.log", root=ws)
    assert "rejected" in result["log_tail"]


def test_run_status_reads_log_inside_workspace(tmp_path):
    from memnc.mcp.tools_monitor import run_status

    (tmp_path / "run.log").write_text("a\nb\n")
    result = run_status("memnc-no-such-process-xyz", log="run.log", root=tmp_path)
    assert result["log_tail"] == ["a", "b"]


def test_list_dir_caps_output_as_valid_json(tmp_path):
    """T2.8: a big listing must stay valid JSON with count/truncated and
    never exceed the transcript cap."""
    from memnc.agent import MAX_TOOL_OUTPUT_CHARS

    bulk = tmp_path / "bulk"
    bulk.mkdir()
    for i in range(400):
        (bulk / f"entry_with_a_long_name_{i}.txt").write_text("x")
    payload = list_dir(tmp_path, "bulk")
    assert len(payload) <= MAX_TOOL_OUTPUT_CHARS
    result = json.loads(payload)
    assert result["count"] == 400
    assert result["truncated"] is True
    assert len(result["files"]) < 400


def test_search_text_caps_output_as_valid_json(tmp_path):
    from memnc.agent import MAX_TOOL_OUTPUT_CHARS

    for i in range(200):
        (tmp_path / f"f{i}.py").write_text(f"NEEDLE = {i}\n")
    payload = search_text(tmp_path, "NEEDLE", max_results=200)
    assert len(payload) <= MAX_TOOL_OUTPUT_CHARS
    result = json.loads(payload)
    assert result["count"] == 200
    assert result["truncated"] is True


def test_read_file_pages_with_offset_and_limit(tmp_path):
    (tmp_path / "big.txt").write_text("abcdefghij" * 20)
    page1 = json.loads(read_file(tmp_path, "big.txt", limit=30))
    page2 = json.loads(read_file(tmp_path, "big.txt", offset=30, limit=30))
    assert page1["truncated"] is True
    assert page1["next_offset"] == 30
    assert page2["offset"] == 30
    assert page1["content"] + page2["content"] == ("abcdefghij" * 20)[:60]
    # Default behavior unchanged when offset/limit are omitted.
    full = json.loads(read_file(tmp_path, "big.txt"))
    assert full["content"] == "abcdefghij" * 20
    assert full["truncated"] is False


def test_list_dir_cap_stays_parseable(tmp_path):
    """Roadmap E2: a listing that hits the transcript cap must stay parseable
    JSON, report the full entry count, flag truncation, and never exceed the
    cap itself."""
    from memnc.agent import MAX_TOOL_OUTPUT_CHARS

    bulk = tmp_path / "four_hundred"
    bulk.mkdir()
    for i in range(400):
        (bulk / f"payload_item_{i:04d}.txt").write_text("x")
    payload = list_dir(tmp_path, "four_hundred")
    assert len(payload) <= MAX_TOOL_OUTPUT_CHARS
    result = json.loads(payload)
    assert result["count"] == 400
    assert result["truncated"] is True
    assert len(json.dumps(result)) <= MAX_TOOL_OUTPUT_CHARS


def test_read_file_offset_limit_pages(tmp_path):
    """Roadmap E2: paging with offset/limit must cover the whole file so that
    concatenating the pages reproduces the original content."""
    lines = [f"line {i}: " + "z" * 50 for i in range(60)]
    original = "\n".join(lines) + "\n"
    (tmp_path / "paged.txt").write_text(original)
    pages = []
    offset = 0
    limit = 256
    while True:
        page = json.loads(read_file(tmp_path, "paged.txt", offset=offset, limit=limit))
        assert page["ok"] is True
        assert page["offset"] == offset
        pages.append(page["content"])
        if not page["truncated"]:
            break
        offset = page["next_offset"]
    assert "".join(pages) == original


def test_truncation_mark_mentions_offset():
    """Roadmap E2: the transcript truncation mark must tell the model how to
    page (offset=), not just that something was cut."""
    from memnc.agent import TRUNCATION_MARK

    assert "offset=" in TRUNCATION_MARK
