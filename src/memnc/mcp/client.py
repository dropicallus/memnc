"""MCP stdio client used by workers.

The session is owned by a single dedicated asyncio task. That is not a style
choice: the MCP SDK builds its transport on anyio task groups/cancel scopes,
and anyio raises ``RuntimeError: Attempted to exit cancel scope in a different
task than it was entered in`` when the owning scope is entered in one task and
torn down in another. Doing the ``stdio_client``/``ClientSession`` dance inline
in ``Worker.start()`` meant that whenever the MCP server subprocess died (cgroup
OOM on a big ``search_text``) the reconnect path raised that RuntimeError,
which cancelled the worker's gather, exited the process (docker restarted it)
and left the in-flight command failed with ``client has been closed``.

So: one owner task enters *and* exits the session, serves tool calls from a
queue, and a dead subprocess only costs a reconnect — never the worker.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ..config import Settings

log = logging.getLogger(__name__)

# A tool call that never returns must not wedge the lane forever; the owner
# task stays busy with it, but the caller gets an error it can act on.
CALL_TIMEOUT_S = float(os.environ.get("MCP_CALL_TIMEOUT_S", "300") or 300)
START_TIMEOUT_S = float(os.environ.get("MCP_START_TIMEOUT_S", "20") or 20)
RESTART_BACKOFF_S = 2.0

# Errors that mean "the stdio subprocess is gone" rather than "the tool said no".
# anyio raises these when the underlying pipe is closed by the child exiting;
# mcp wraps some of them into RuntimeError("Connection closed").
_TRANSPORT_HINTS = (
    "connection closed",
    "closedresource",
    "brokenresource",
    "endofstream",
    "broken pipe",
    "process exited",
    "server exited",
)


def _is_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.CancelledError,)):
        return False
    try:
        import anyio

        if isinstance(exc, (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream)):
            return True
    except Exception:  # noqa: BLE001 - anyio is a hard dep via mcp, stay defensive
        pass
    for arg in getattr(exc, "exceptions", ()) or ():
        if _is_transport_error(arg):
            return True
    name = type(exc).__name__.lower()
    if "closedresource" in name or "brokenresource" in name or "endofstream" in name:
        return True
    text = str(exc).lower()
    return any(hint in text for hint in _TRANSPORT_HINTS)


class _Session:
    """One live stdio session; only touched from the owner task."""

    def __init__(self, stack: AsyncExitStack, session: ClientSession) -> None:
        self.stack = stack
        self.session = session


class MCPClient:
    """Long-lived stdio MCP session plus cached tool schemas.

    The subprocess is a child of the worker and can die on its own (cgroup OOM
    kill, an operator pkill, a crashed tool). Without a reconnect the whole
    lane degrades to "Connection closed" on every tool call while the worker
    still reports ``available`` — which is exactly how a task can wedge in
    WAIT_INPUT claiming the workspace is empty. Every call therefore detects a
    dead transport, waits for the owner task to bring up a fresh subprocess and
    replays the call once.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.schemas: list[dict[str, Any]] = []
        self._available = False
        self._queue: asyncio.Queue[tuple[str, dict[str, Any], asyncio.Future[str]] | None] | None = None
        self._owner: asyncio.Task[None] | None = None
        self._ready: asyncio.Event | None = None
        self._closing = False
        self.restarts = 0

    @property
    def available(self) -> bool:
        return self._available

    # -- public API ------------------------------------------------------

    async def start(self) -> None:
        if self._owner is not None and not self._owner.done():
            return
        self._closing = False
        self._ready = asyncio.Event()
        self._queue = asyncio.Queue()
        self._owner = asyncio.create_task(self._run(), name="mcp-owner")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=START_TIMEOUT_S)
        except TimeoutError:
            log.error(
                "mcp server not ready after %.0fs; continuing without tools",
                START_TIMEOUT_S,
            )

    async def restart(self) -> bool:
        """Force a fresh subprocess (owner task handles teardown + start)."""
        await self._request_restart()
        await self._wait_ready()
        return self._available

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if self._owner is None or self._owner.done():
            await self.start()
        try:
            return await self._request(name, arguments)
        except Exception as exc:  # noqa: BLE001 - filter below
            if not _is_transport_error(exc):
                raise
            log.warning(
                "mcp transport lost on %s (%s); reconnecting",
                name,
                exc,
            )
            await self._wait_ready()
            if not self._available:
                raise RuntimeError(f"mcp session lost during {name} and restart failed") from exc
            # Replay once against the fresh subprocess.
            return await self._request(name, arguments)

    async def close(self) -> None:
        self._closing = True
        self._available = False
        queue, owner = self._queue, self._owner
        if queue is not None:
            queue.put_nowait(None)
        if owner is not None:
            try:
                await asyncio.wait_for(asyncio.shield(owner), timeout=15)
            except (TimeoutError, asyncio.CancelledError):
                owner.cancel()
                try:
                    await owner
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown
                    pass
            except Exception:  # noqa: BLE001 - shutdown best effort
                log.debug("mcp owner task raised on shutdown", exc_info=True)
        self._owner = None
        self._queue = None
        self._ready = None

    # -- owner task ------------------------------------------------------

    async def _run(self) -> None:
        while not self._closing:
            session: _Session | None = None
            try:
                session = await self._open()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the worker alive
                log.exception("mcp server failed to start; continuing without tools")
                self._available = False
                if self._ready is not None:
                    self._ready.clear()
                await self._sleep(RESTART_BACKOFF_S)
                continue
            try:
                await self._serve(session)
            except asyncio.CancelledError:
                raise
            finally:
                await self._close_session(session)
                self._available = False

    async def _open(self) -> _Session:
        # Minimal env: never pass the full os.environ to the MCP server
        # subprocess — it must not inherit NATS_TOKEN, INFERENCE_API_KEY etc.
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "LANG", "TMPDIR", "PYTHONPATH", "VIRTUAL_ENV")
            if k in os.environ
        }
        env.update(
            {
                "WORKSPACE_ROOT": str(Path(self.settings.workspace_root).resolve()),
                "ALLOW_SHELL": "true" if self.settings.allow_shell else "false",
                "SHELL_TIMEOUT_S": str(self.settings.shell_timeout_s),
                "MAX_OUTPUT_BYTES": str(self.settings.max_output_bytes),
            }
        )
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "memnc.mcp.server"],
            env=env,
        )
        stack = AsyncExitStack()
        try:
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listing = await session.list_tools()
        except BaseException:
            # Entered and exited in *this* task, so anyio is happy.
            try:
                await stack.aclose()
            except Exception:  # noqa: BLE001 - already unwinding
                log.debug("mcp stack teardown raised", exc_info=True)
            raise
        self.schemas = [_to_openai_tool(tool) for tool in listing.tools]
        self._available = True
        if self._ready is not None:
            self._ready.set()
        log.info(
            "mcp ready",
            extra={"tools": [s["function"]["name"] for s in self.schemas]},
        )
        return _Session(stack, session)

    async def _serve(self, live: _Session) -> None:
        assert self._queue is not None
        while True:
            item = await self._queue.get()
            if item is None:
                return
            name, arguments, future = item
            if future.cancelled():
                continue
            if name == "__mcp_restart__":
                if not future.done():
                    future.set_result("")
                self._available = False
                if self._ready is not None:
                    self._ready.clear()
                return
            try:
                result = await self._call_once(live, name, arguments)
            except asyncio.CancelledError:
                if not future.done():
                    future.set_exception(RuntimeError("mcp client is closing"))
                raise
            except Exception as exc:  # noqa: BLE001 - classified below
                if not future.done():
                    future.set_exception(exc)
                if _is_transport_error(exc):
                    log.warning(
                        "mcp transport lost on %s (%s); reconnecting",
                        name,
                        exc,
                    )
                    self._available = False
                    self.restarts += 1
                    if self._ready is not None:
                        self._ready.clear()
                    return  # teardown + reopen in _run()
            else:
                if not future.done():
                    future.set_result(result)

    async def _close_session(self, live: _Session | None) -> None:
        if live is None:
            return
        try:
            await live.stack.aclose()
        except Exception:  # noqa: BLE001 - shutdown best effort
            log.debug("mcp shutdown raised", exc_info=True)

    # -- request plumbing ------------------------------------------------

    async def _request(self, name: str, arguments: dict[str, Any]) -> str:
        queue = self._queue
        if queue is None:
            raise RuntimeError("mcp session is not available")
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        await queue.put((name, arguments, future))
        return await asyncio.wait_for(future, timeout=CALL_TIMEOUT_S)

    async def _request_restart(self) -> None:
        """Ask the owner to reopen the session (used by restart())."""
        # A transport failure inside the owner already triggers a reopen; force
        # it by closing the current session from the owner's perspective.
        queue = self._queue
        if queue is not None:
            future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            await queue.put(("__mcp_restart__", {}, future))
            try:
                await asyncio.wait_for(future, timeout=CALL_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - best effort
                pass

    async def _wait_ready(self) -> None:
        ready = self._ready
        if ready is None:
            return
        try:
            await asyncio.wait_for(ready.wait(), timeout=START_TIMEOUT_S)
        except TimeoutError:
            log.warning("mcp session did not come back within %.0fs", START_TIMEOUT_S)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(asyncio.sleep(seconds), timeout=seconds + 1)
        except TimeoutError:
            pass

    async def _call_once(self, live: _Session, name: str, arguments: dict[str, Any]) -> str:
        result = await live.session.call_tool(name, arguments)
        parts = [block.text for block in result.content if getattr(block, "type", None) == "text"]
        text = "\n".join(parts) if parts else ""
        if getattr(result, "isError", False):
            return f"tool error: {text}"
        return text


def _tool_input_schema(tool) -> dict[str, Any] | None:
    """Return the tool's JSON input schema across MCP SDK spellings.

    mcp 2.x renamed ``inputSchema`` to ``input_schema`` on ``Tool``. Reading
    only the camelCase attribute silently shipped every tool with empty
    ``properties``/no ``required``, so models called e.g. ``read_file`` with
    ``{}`` and looped on validation errors.
    """

    for attr in ("inputSchema", "input_schema"):
        schema = getattr(tool, attr, None)
        if isinstance(schema, dict) and schema:
            return schema
    dumped = getattr(tool, "model_dump", None)
    if callable(dumped):
        try:
            payload = dumped()
        except Exception:  # noqa: BLE001 - schema extraction must not break startup
            payload = None
        if isinstance(payload, dict):
            schema = payload.get("input_schema") or payload.get("inputSchema")
            if isinstance(schema, dict) and schema:
                return schema
    return None


def _to_openai_tool(tool) -> dict[str, Any]:
    schema = _tool_input_schema(tool) or {
        "type": "object",
        "properties": {},
    }
    if not schema.get("properties"):
        log.warning(
            "tool schema without properties",
            extra={"tool": getattr(tool, "name", "?")},
        )
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": schema,
        },
    }
