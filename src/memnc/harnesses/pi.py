"""Pi harness: runs `pi -p --mode json` headlessly against a workspace.

Proven workflow (weak->strong loop on the memnc repo):
- pi edits files directly in the workspace (git worktree recommended); the
  product is the workspace diff, not structured patches.
- 7b-class models emit native tool_calls (6+ tool executions per run); the
  32b coder does NOT (ollama template has no tools section -> pi sees 0 tool
  events). ``tool_events == 0`` is therefore a routing signal.
- 7b can emit 5 parallel tool_calls -> empty assistant turn -> pi retry loop;
  allow generous timeouts for weak models.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from ..mcp.tools_shell import harness_env
from . import HarnessCaps, HarnessResult, register
from .workspace import head_commit, workspace_changes, workspace_diff

DEFAULT_TIMEOUT_S = 900

# Models all too often narrate the patch they just wrote and run out of output
# tokens mid-file (pi reports stopReason=length). Say it once, up front.
OUTPUT_CONTRACT = (
    "OUTPUT CONTRACT: put every change on disk with the write/edit tools; "
    "never print file contents in your final message; finish with at most "
    "eight lines naming changed files and the test command you ran. "
    "Keep every single write call under about 150 lines and append the rest "
    "in follow-up steps - one huge write call gets truncated and writes nothing. "
    "The context window is small and grows with every tool result: never print "
    "more than about 40 lines per command, use grep -n -m 5 / sed -n '120,180p' "
    "instead of cat, never dump a whole file, and stop exploring after three "
    "reads - write the change."
)

# A reasoning model spends the output budget on hidden thinking before it emits
# a single tool call (stopReason=length with a thinking-only message, four bash
# steps, no diff). The engine defaults to "high"; the worker's budget needs the
# tokens for the edit itself. MEMNC_PI_THINKING overrides it per deployment.
DEFAULT_THINKING = "off"


def _api_base(url: str) -> str:
    """Return the provider base pi expects: always with an API version path.

    pi appends ``/chat/completions`` to the provider ``baseUrl``; memnc's own
    client appends ``/v1/chat/completions`` to ``INFERENCE_BASE_URL``. The same
    env value therefore has to be normalised here: ``http://host:8084`` becomes
    ``http://host:8084/v1``, while a base that already carries a path (``/v1``,
    ``/openai``) is left untouched. Without this, every pi run posts to
    ``/chat/completions`` and the backend answers ``404 {"message":"not
    found"}`` — the exact error that killed a batch of tasks on 2026-12-16.
    """
    base = url.rstrip("/")
    if urlsplit(base).path in ("", "/"):
        return base + "/v1"
    return base


def ensure_models_config() -> Path | None:
    """Materialise pi's provider config under $HOME for a confined worker.

    The worker runs with HOME=/tmp and a read-only rootfs, so pi cannot read a
    host-side config directory by convention and it exports no PI_CONFIG_DIR.
    ``PI_MODELS_FILE`` names a read-only template (mounted by compose); it is
    copied to ``$HOME/.pi/agent/models.json`` and, when ``PI_BASE_URL`` is set,
    every provider's baseUrl is rewritten to it — inside the container the
    backend is reachable as host.docker.internal, not 127.0.0.1.

    Safe under concurrency: four worker threads call this at once, so the
    write is atomic (unique temp name + os.replace) and idempotent.
    """
    src = os.environ.get("PI_MODELS_FILE")
    if not src:
        return None
    try:
        data = json.loads(Path(src).read_text())
    except (OSError, ValueError):
        return None
    base_url = os.environ.get("PI_BASE_URL")
    providers = data.get("providers") or {}
    if base_url:
        for provider in providers.values():
            if isinstance(provider, dict) and provider.get("baseUrl"):
                provider["baseUrl"] = _api_base(base_url)
    dst = Path(os.environ.get("HOME", "/tmp")) / ".pi" / "agent" / "models.json"
    payload = json.dumps(data, indent=2, sort_keys=True)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_text() != payload:
            tmp = dst.with_name(f".models.{os.getpid()}.tmp")
            tmp.write_text(payload)
            os.replace(tmp, dst)
    except OSError:
        return None
    return dst



def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the harness process group; fall back to the process itself."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def parse_events(text: str) -> dict:
    """Parse a pi --mode json event stream (JSONL) into summary fields.

    Tolerant by design: pi writes huge message_update lines, error turns and
    (with broken providers) garbage; unknown or malformed lines are skipped.
    """
    tool_events = 0
    summary = ""
    settled = False
    truncated = False
    errors: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        etype = event.get("type")
        if etype == "tool_execution_start":
            tool_events += 1
        elif etype == "agent_settled":
            settled = True
        elif etype == "message_end":
            msg = event.get("message") or {}
            if msg.get("role") != "assistant":
                continue
            parts = msg.get("content") or []
            texts = [
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            joined = "\n".join(t for t in texts if t)
            if joined:
                summary = joined
            if msg.get("errorMessage"):
                errors.append(str(msg["errorMessage"]))
            elif msg.get("stopReason") == "length":
                # The model ran out of output room while *talking* (usually
                # echoing a file it already wrote) — the run itself is fine.
                # Treat it as a soft signal, not a failed turn.
                truncated = True
            elif msg.get("stopReason") not in (None, "stop", "toolUse"):
                errors.append(f"stopReason={msg.get('stopReason')}")
    return {
        "summary": summary,
        "tool_events": tool_events,
        "settled": settled,
        "truncated": truncated,
        "errors": errors,
    }


@register
class PiHarness:
    """External-process harness around the pi coding agent CLI."""

    name = "pi"

    def __init__(
        self,
        model: str,
        pi_bin: str | None = None,
        extra_args: list[str] | None = None,
    ):
        self.model = model
        self.pi_bin = pi_bin or shutil.which("pi") or "pi"
        self.extra_args = list(extra_args or [])

    def capabilities(self) -> HarnessCaps:
        return HarnessCaps(native_tools=True, external_process=True)

    def _qualified_model(self) -> str:
        """pi addresses models as ``provider/model``; workers configure bare ids.

        The worker's MODEL_CODER is the plain OpenAI model name (the inproc and
        HTTP harnesses need exactly that). When the models template declares a
        single provider, qualify the bare id with it instead of duplicating the
        provider name in .env.
        """
        if "/" in self.model:
            return self.model
        cfg = ensure_models_config()
        if cfg is None:
            return self.model
        try:
            providers = list(json.loads(cfg.read_text()).get("providers") or {})
        except (OSError, ValueError):
            return self.model
        return f"{providers[0]}/{self.model}" if len(providers) == 1 else self.model

    def _known_models(self) -> set[str]:
        """Qualified ids the pi models file declares (empty when unreadable)."""
        cfg = ensure_models_config()
        if cfg is None:
            return set()
        try:
            providers = json.loads(cfg.read_text()).get("providers") or {}
        except (OSError, ValueError):
            return set()
        known: set[str] = set()
        for name, spec in providers.items():
            for entry in (spec or {}).get("models") or []:
                model_id = entry.get("id") if isinstance(entry, dict) else None
                if model_id:
                    known.add(f"{name}/{model_id}")
        return known

    async def run(
        self, prompt: str, workspace: Path, *, timeout_s: int = DEFAULT_TIMEOUT_S
    ) -> HarnessResult:
        workspace = Path(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        prompt = f"{prompt.rstrip()}\n\n{OUTPUT_CONTRACT}"
        ensure_models_config()
        base = await head_commit(workspace)
        qualified = self._qualified_model()
        # pi answers an unknown --model with its whole usage text on stderr and
        # exit 1; checking the models file turns that into one actionable line.
        known = self._known_models()
        if known and qualified not in known:
            return HarnessResult(
                ok=False,
                error=(
                    f"model {qualified!r} is not declared in the pi models file "
                    f"(available: {', '.join(sorted(known))})"
                ),
            )
        cmd = [
            self.pi_bin,
            "-p",
            "--mode",
            "json",
            # Ephemeral: four concurrent workers may share HOME=/tmp, and a
            # saved session would also pollute the workspace diff.
            "--no-session",
            "--model",
            qualified,
            "--thinking",
            os.environ.get("MEMNC_PI_THINKING", DEFAULT_THINKING),
            *self.extra_args,
            prompt,
        ]
        try:
            # Own process group: on timeout the whole tree (pi + children)
            # must die, or an orphaned child keeps our stdout pipe open.
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace),
                env=harness_env("PI_ENV_PASS"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except (FileNotFoundError, PermissionError) as exc:
            return HarnessResult(ok=False, error=f"cannot start pi: {exc}")

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            _kill_tree(proc)
            await proc.wait()
            return HarnessResult(
                ok=False,
                error=f"pi timed out after {timeout_s}s",
                transcript_path=str(workspace),
            )

        parsed = parse_events(stdout.decode(errors="replace"))
        stderr_tail = stderr.decode(errors="replace").strip().splitlines()
        error = "; ".join(parsed["errors"]) or (stderr_tail[-1] if stderr_tail else None)
        diff, files = await workspace_changes(workspace, base)
        if not diff:
            # No usable base (not a git repo): fall back to the working tree.
            diff = await self._git_diff(workspace)
            files = None
        # Keep the raw event stream of every run: the model's own summary claims
        # work it may never have done ("created the files, pytest passed"), so
        # the event stream is the only honest record of which tools ran where.
        try:
            Path(tempfile.gettempdir(), "pi-last.jsonl").write_text(
                stdout.decode(errors="replace")[-400_000:]
            )
        except OSError:
            pass
        ok = proc.returncode == 0 and parsed["settled"] and not parsed["errors"]
        return HarnessResult(
            ok=ok,
            summary=parsed["summary"],
            diff=diff,
            tool_events=parsed["tool_events"],
            exit_code=proc.returncode,
            error=error,
            files=files,
            truncated=parsed["truncated"],
        )

    @staticmethod
    async def _git_diff(workspace: Path) -> str:
        """Workspace diff including untracked files (shared helper)."""
        return await workspace_diff(workspace)
