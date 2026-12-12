"""Cross-node artifact transfer over the NATS object store.

NATS carries commands and results, but not the bytes a coder produced: on a
multi-node mesh the critic elsewhere would otherwise inspect an untouched
tree. This module owns that second channel and nothing else.

Contract:

* A bundle carries **changed** files and explicit deletions relative to one
  base revision. It never carries a merge result.
* Files travel as bytes (base64 in the envelope), never as decoded text; a
  binary file keeps its bytes and an undecodable one keeps its bytes too.
* Every operation is guarded by the base manifest: a consumer applies a file
  only while its copy still matches the base the publisher started from.
* The object key is ``<task>/<node>/<attempt>-<seq>.json``; "latest" is a
  numeric comparison, not a string sort.
* Import targets the task's own worktree. A primary checkout (the shared tree
  a human reviews) is refused with :attr:`ArtifactCode.SHARED_CHECKOUT`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from .config import Settings
from .fsutil import atomic_write_bytes, prune_empty_parents, safe_path

log = logging.getLogger(__name__)

ARTIFACT_BUCKET = "memnc_artifacts"
BUNDLE_VERSION = 1
# Per file and per revision. A bundle is one NATS object; a 40-file coder step
# stays far below the revision cap and a stray binary is refused by name.
ARTIFACT_MAX_FILE_BYTES = 2 * 1024 * 1024
ARTIFACT_MAX_BYTES = 8 * 1024 * 1024
# One task revision per attempt is normal; retries add a few. Keep enough to
# debug the last steps without letting a stuck task fill the bucket.
ARTIFACT_KEEP = 20


class ArtifactCode(StrEnum):
    """Rejection codes. Logged and returned, never replaced by free text."""

    DISABLED = "artifact_transfer_disabled"
    EMPTY = "artifact_set_empty"
    SET_TOO_LARGE = "artifact_set_too_large"
    FILE_TOO_LARGE = "artifact_file_too_large"
    UNSAFE_PATH = "artifact_path_unsafe"
    SHARED_CHECKOUT = "artifact_target_is_shared_checkout"
    STALE_BASE = "artifact_base_stale"
    DELETED_LOCALLY = "artifact_deleted_locally"
    NO_BASE = "artifact_base_unknown"
    CORRUPT = "artifact_object_corrupt"


class ArtifactError(RuntimeError):
    """A bundle could not be published or applied; ``code`` says why."""

    def __init__(self, code: ArtifactCode, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else str(code))
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class FileOp:
    """One file operation in a bundle."""

    path: str
    op: str
    data: bytes = b""

    def encode(self) -> dict[str, str]:
        if self.op == "delete":
            return {"op": "delete"}
        return {"op": "put", "b64": base64.b64encode(self.data).decode("ascii")}


@dataclass(frozen=True)
class ImportReport:
    """What an import did, per path. Empty tuples mean "nothing to do"."""

    written: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    #: path -> code; a rejection is never silently dropped.
    rejected: Mapping[str, ArtifactCode] = field(default_factory=dict)
    object_name: str | None = None
    attempt: int = -1


class ArtifactStore:
    """Publish and import task bundles through the mesh object store."""

    def __init__(self, js: Any, settings: Settings) -> None:
        self.js = js
        self.settings = settings
        self._store: Any = None

    # -- objects -------------------------------------------------------
    def _bucket(self) -> str:
        return getattr(self.settings, "artifact_bucket", ARTIFACT_BUCKET) or ARTIFACT_BUCKET

    async def ensure(self) -> None:
        if self._store is not None:
            return
        from nats.js.api import ObjectStoreConfig
        from nats.js.errors import NotFoundError

        bucket = self._bucket()
        try:
            self._store = await self.js.object_store(bucket)
        except NotFoundError:
            self._store = await self.js.create_object_store(
                config=ObjectStoreConfig(
                    bucket=bucket,
                    description="memnc task artifacts shared across nodes",
                    replicas=self.settings.nats_kv_replicas,
                )
            )
            log.info("created object store %s", bucket)

    # -- publish -------------------------------------------------------
    @staticmethod
    def object_name(task_id: str, node: str, attempt: int, seq: int) -> str:
        safe_node = "".join(
            ch if ch.isalnum() or ch in "-_." else "_" for ch in (node or "unknown")
        )
        return f"{task_id}/{safe_node}/{attempt:06d}-{seq:06d}.json"

    async def publish(
        self,
        task_id: str,
        *,
        files: Mapping[str, bytes],
        deletions: Iterable[str] = (),
        node: str = "",
        attempt: int = 0,
        seq: int | None = None,
        base: str = "",
        base_files: Mapping[str, str] | None = None,
    ) -> str | None:
        """Publish one revision and return its object name.

        ``base_files`` maps path -> git blob hash at ``base``. Import uses it
        as the guard, so the consumer needs no git call of its own.
        """
        if not self.settings.artifact_transfer:
            raise ArtifactError(ArtifactCode.DISABLED, task_id)
        node = node or self.settings.node_name or "unknown"
        ops: list[FileOp] = []
        for path, data in files.items():
            payload = bytes(data)
            if len(payload) > self._max_file_bytes():
                raise ArtifactError(ArtifactCode.FILE_TOO_LARGE, f"{path}: {len(payload)}")
            ops.append(FileOp(path=path, op="put", data=payload))
        ops.extend(FileOp(path=path, op="delete") for path in sorted(set(deletions)))
        if not ops:
            raise ArtifactError(ArtifactCode.EMPTY, task_id)

        body = json.dumps(
            {
                "version": BUNDLE_VERSION,
                "task_id": task_id,
                "node": node,
                "attempt": attempt,
                "base": base,
                "files": {op.path: op.encode() for op in ops},
                "base_files": dict(base_files or {}),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
        if len(body) > self._max_bytes():
            raise ArtifactError(ArtifactCode.SET_TOO_LARGE, f"{len(body)}")

        await self.ensure()
        assert self._store is not None
        if seq is None:
            seq = await self._next_seq(task_id, node, attempt)
        name = self.object_name(task_id, node, attempt, seq)
        from nats.js.api import ObjectMeta

        await self._store.put(
            name,
            body,
            meta=ObjectMeta(
                name=name,
                description=f"memnc task {task_id} revision {attempt}.{seq}",
                headers={
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "task": task_id,
                    "node": node,
                    "attempt": str(attempt),
                    "seq": str(seq),
                    "base": base,
                },
            ),
        )
        log.info(
            "published task artifacts",
            extra={
                "task_id": task_id,
                "attempt": attempt,
                "seq": seq,
                "object": name,
                "files": len(ops),
                "bytes": len(body),
            },
        )
        await self._trim(task_id)
        return name

    async def _next_seq(self, task_id: str, node: str, attempt: int) -> int:
        safe_node = self.object_name(task_id, node, attempt, 0).rsplit("/", 1)[0]
        prefix = f"{safe_node}/"
        seqs = [
            self._parse(name)[3]
            for name in await self._names()
            if name.startswith(prefix) and self._parse(name)[2] == attempt
        ]
        return max(seqs, default=-1) + 1

    # -- read ----------------------------------------------------------
    async def _names(self) -> list[str]:
        await self.ensure()
        assert self._store is not None
        return [info.name for info in await self._store.list()]

    @staticmethod
    def _parse(name: str) -> tuple[str, str, int, int]:
        """``<task>/<node>/<attempt>-<seq>.json`` -> tuple; -1 when unparsable."""
        try:
            task, node, tail = name.rsplit("/", 2)
            attempt, seq = tail.removesuffix(".json").split("-")
            return task, node, int(attempt), int(seq)
        except (ValueError, AttributeError):
            return "", "", -1, -1

    async def latest_name(self, task_id: str) -> str | None:
        prefix = f"{task_id}/"
        candidates = [
            (attempt, seq, name)
            for name in await self._names()
            if name.startswith(prefix)
            for parsed_task, _node, attempt, seq in [self._parse(name)]
            if parsed_task == task_id and attempt >= 0
        ]
        if not candidates:
            return None
        return max(candidates)[2]

    async def latest(self, task_id: str) -> dict | None:
        """Return the newest bundle for ``task_id`` decoded, or None."""
        if not self.settings.artifact_transfer:
            return None
        name = await self.latest_name(task_id)
        if name is None:
            return None
        assert self._store is not None
        res = await self._store.get(name)
        try:
            data = json.loads(res.data or b"")
        except (ValueError, TypeError) as exc:
            raise ArtifactError(ArtifactCode.CORRUPT, name) from exc
        data["object"] = name
        return data

    async def _trim(self, task_id: str) -> None:
        prefix = f"{task_id}/"
        names = sorted(
            (self._parse(name) for name in await self._names() if name.startswith(prefix)),
            reverse=True,
        )
        keep = max(1, int(getattr(self.settings, "artifact_keep", ARTIFACT_KEEP)))
        for _task, _node, _attempt, _seq in names[keep:]:
            name = self.object_name(_task, _node, _attempt, _seq)
            try:
                await self._store.delete(name)
            except Exception:  # noqa: BLE001 - retention is best effort
                log.warning("artifact retention delete failed", extra={"object": name})

    # -- import --------------------------------------------------------
    async def import_latest(
        self,
        task_id: str,
        root: Path,
        *,
        min_attempt: int = -1,
        shared_root: Path | None = None,
    ) -> ImportReport:
        """Apply the newest bundle into ``root`` (idempotent).

        Raises :class:`ArtifactError` when ``root`` is the shared checkout; a
        worker never writes the tree a human reviews.
        """
        if not self.settings.artifact_transfer:
            return ImportReport()
        data = await self.latest(task_id)
        if data is None:
            return ImportReport()
        attempt = int(data.get("attempt", -1))
        if attempt <= min_attempt:
            return ImportReport(object_name=data.get("object"), attempt=attempt)
        self._require_private_target(Path(root), shared_root)
        base_files = {str(k): str(v) for k, v in (data.get("base_files") or {}).items()}
        written: list[str] = []
        deleted: list[str] = []
        rejected: dict[str, ArtifactCode] = {}
        for path, op in sorted((data.get("files") or {}).items()):
            target = self._resolve(Path(root), str(path), rejected)
            if target is None:
                continue
            action = str((op or {}).get("op") or "")
            try:
                if action == "delete":
                    self._apply_delete(Path(root), target, str(path), base_files, rejected)
                    if not target.exists():
                        deleted.append(str(path))
                elif action == "put":
                    payload = base64.b64decode(str(op.get("b64") or ""), validate=True)
                    if self._apply_put(target, str(path), payload, base_files, rejected):
                        written.append(str(path))
                else:
                    rejected[str(path)] = ArtifactCode.CORRUPT
            except (OSError, ValueError):
                rejected[str(path)] = ArtifactCode.CORRUPT
        if rejected:
            log.warning(
                "artifact import rejected files",
                extra={
                    "task_id": task_id,
                    "object": data.get("object"),
                    "rejected": {path: str(code) for path, code in rejected.items()},
                },
            )
        if written or deleted:
            log.info(
                "imported task artifacts",
                extra={
                    "task_id": task_id,
                    "attempt": attempt,
                    "written": written[:20],
                    "deleted": deleted[:20],
                },
            )
        return ImportReport(
            written=tuple(written),
            deleted=tuple(deleted),
            rejected=rejected,
            object_name=data.get("object"),
            attempt=attempt,
        )

    def _require_private_target(self, root: Path, shared_root: Path | None) -> None:
        """Refuse the shared checkout; a linked worktree or staging dir is fine."""
        resolved = root.resolve()
        if shared_root is not None and resolved == Path(shared_root).resolve():
            raise ArtifactError(ArtifactCode.SHARED_CHECKOUT, str(resolved))
        # A primary checkout has ``.git`` as a directory. A linked worktree
        # has ``.git`` as a file, and a staging directory has none.
        if (resolved / ".git").is_dir():
            raise ArtifactError(ArtifactCode.SHARED_CHECKOUT, str(resolved))

    @staticmethod
    def _resolve(
        root: Path, path: str, rejected: dict[str, ArtifactCode]
    ) -> Path | None:
        try:
            return safe_path(root, path)
        except ValueError:
            rejected[path] = ArtifactCode.UNSAFE_PATH
            return None

    @staticmethod
    def _apply_put(
        target: Path,
        path: str,
        payload: bytes,
        base_files: Mapping[str, str],
        rejected: dict[str, ArtifactCode],
    ) -> bool:
        expected = base_files.get(path)
        if target.is_file():
            current = target.read_bytes()
            if current == payload:
                return False  # idempotent re-import
            if expected is None:
                rejected[path] = ArtifactCode.NO_BASE
                return False
            if blob_sha(current) != expected:
                rejected[path] = ArtifactCode.STALE_BASE
                return False
        elif target.exists():
            rejected[path] = ArtifactCode.UNSAFE_PATH
            return False
        elif expected is not None:
            # The publisher's base had this file; it is gone locally, so
            # someone deleted it after the task started.
            rejected[path] = ArtifactCode.DELETED_LOCALLY
            return False
        atomic_write_bytes(target, payload)
        return True

    @staticmethod
    def _apply_delete(
        root: Path,
        target: Path,
        path: str,
        base_files: Mapping[str, str],
        rejected: dict[str, ArtifactCode],
    ) -> None:
        if not target.exists():
            return
        expected = base_files.get(path)
        if not target.is_file() or expected is None or blob_sha(target.read_bytes()) != expected:
            rejected[path] = ArtifactCode.STALE_BASE
            return
        target.unlink()
        prune_empty_parents(target, root)

    def _max_file_bytes(self) -> int:
        return int(getattr(self.settings, "artifact_max_file_bytes", ARTIFACT_MAX_FILE_BYTES))

    def _max_bytes(self) -> int:
        return int(getattr(self.settings, "artifact_max_bytes", ARTIFACT_MAX_BYTES))


def blob_sha(data: bytes) -> str:
    """Git blob hash of ``data`` (sha1, the object format git writes)."""
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data).hexdigest()


async def base_manifest(repo: Path, rev: str) -> dict[str, str]:
    """Map every path at ``rev`` to its git blob hash, in one git call."""
    if not rev:
        return {}
    proc = await _git(repo, "ls-tree", "-r", "-z", rev)
    manifest: dict[str, str] = {}
    for entry in proc.split("\0"):
        if not entry:
            continue
        try:
            meta, path = entry.split("\t", 1)
            sha = meta.split(" ")[2]
        except (IndexError, ValueError):
            continue
        manifest[path] = sha
    return manifest


async def deleted_since(repo: Path, base: str, commit: str) -> list[str]:
    """Paths present at ``base`` and deleted by ``commit``, in one git call."""
    if not base or not commit:
        return []
    proc = await _git(repo, "diff", "--name-only", "--diff-filter=D", base, commit)
    return [line for line in proc.splitlines() if line.strip()]


async def _git(repo: Path, *args: str) -> str:
    import asyncio

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(repo),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise ArtifactError(
            ArtifactCode.NO_BASE, f"git {' '.join(args)}: {err.decode(errors='replace')[:200]}"
        )
    return out.decode(errors="replace")
