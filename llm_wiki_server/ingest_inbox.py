"""Reliable, append-only JSONL command inbox for the background ingest worker.

One inbox lives in each project's ``.llm-wiki/ingest-commands.jsonl``. Appends
are serialized by a per-project lock and fsynced. The worker reads from a byte
offset, applies commands with ``commandId`` deduplication, and acknowledges the
prefix it has applied; acknowledgement rewrites the file atomically so any tail
appended concurrently is preserved.

Corruption is never skipped silently: the offending file is quarantined as
``.jsonl.corrupt-<timestamp>`` and the project's consumer is marked as halted
until an operator recovers it.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .process_locks import file_lock

INBOX_FILENAME = "ingest-commands.jsonl"
KEYS_FILENAME = "ingest-commands.keys.json"
CORRUPT_MARKER = "ingest-commands.corrupt"


@dataclass
class InboxRecord:
    command_id: str
    idempotency_key: str
    command: dict[str, Any]
    ts: float
    seq: int
    offset: int


@dataclass
class InboxRead:
    records: list[InboxRecord]
    next_offset: int
    corrupt: bool = False
    error: str | None = None
    quarantine_path: str | None = None


class IngestInbox:
    """Project-scoped command inbox with serialized writers and crash recovery."""

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = Path(project_dir)
        self.wiki_dir = self.project_dir / ".llm-wiki"
        self.path = self.wiki_dir / INBOX_FILENAME
        self.keys_path = self.wiki_dir / KEYS_FILENAME
        self.marker_path = self.wiki_dir / CORRUPT_MARKER
        self.lock_path = self.wiki_dir / "ingest-commands.lock"

    def _atomic_write(self, path: Path, data: bytes) -> None:
        self.wiki_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise

    def _load_keys(self) -> dict[str, str]:
        try:
            data = json.loads(self.keys_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as err:
            raise RuntimeError("idempotency checkpoint is corrupt") from err
        if not isinstance(data, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in data.items()
        ):
            raise RuntimeError("idempotency checkpoint is corrupt")
        return data

    def _find_key_in_inbox(self, idempotency_key: str) -> str | None:
        """Recover a durable append whose key checkpoint was not yet written."""
        if not self.path.exists():
            return None
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                record = json.loads(line)
                if record.get("idempotencyKey") == idempotency_key:
                    return str(record["commandId"])
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as err:
            raise RuntimeError("inbox is corrupt") from err
        return None

    def _save_keys(self, keys: dict[str, str]) -> None:
        self._atomic_write(self.keys_path, json.dumps(keys, ensure_ascii=False).encode("utf-8"))

    def _quarantine(self, reason: str) -> str:
        ts = time.strftime("%Y%m%d-%H%M%S")
        quarantine = self.wiki_dir / f"{INBOX_FILENAME}.corrupt-{ts}-{uuid.uuid4().hex[:4]}"
        if self.path.exists():
            os.replace(self.path, quarantine)
        self._atomic_write(
            self.marker_path,
            json.dumps({"reason": reason, "quarantine": str(quarantine), "ts": time.time()}).encode(
                "utf-8"
            ),
        )
        return str(quarantine)

    def append(self, command: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        """Append a command, returning the existing record for a repeated key."""
        if not isinstance(command, dict) or not isinstance(command.get("type"), str):
            raise ValueError("command must be an object with a string 'type'")
        with file_lock(self.lock_path):
            if self.marker_path.exists():
                raise RuntimeError(self._corrupt_reason())
            try:
                keys = self._load_keys()
            except RuntimeError as err:
                self._quarantine(str(err))
                raise RuntimeError(self._corrupt_reason()) from err
            if idempotency_key in keys:
                return {"commandId": keys[idempotency_key], "duplicate": True}
            try:
                recovered_id = self._find_key_in_inbox(idempotency_key)
            except RuntimeError as err:
                self._quarantine(str(err))
                raise
            if recovered_id is not None:
                keys[idempotency_key] = recovered_id
                self._save_keys(keys)
                return {"commandId": recovered_id, "duplicate": True}
            command_id = uuid.uuid4().hex
            record = {
                "commandId": command_id,
                "idempotencyKey": idempotency_key,
                "command": copy.deepcopy(command),
                "ts": time.time(),
            }
            line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            self.wiki_dir.mkdir(parents=True, exist_ok=True)
            with open(self.path, "ab") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            keys[idempotency_key] = command_id
            self._save_keys(keys)
            return {"commandId": command_id, "duplicate": False}

    def _corrupt_reason(self) -> str:
        try:
            info = json.loads(self.marker_path.read_text(encoding="utf-8"))
            return str(info.get("reason") or "inbox quarantined")
        except (OSError, ValueError):
            return "inbox quarantined"

    def read(self, offset: int = 0) -> InboxRead:
        """Read all complete records starting at byte ``offset``."""
        with file_lock(self.lock_path):
            if self.marker_path.exists():
                return InboxRead(
                    records=[], next_offset=0, corrupt=True, error=self._corrupt_reason()
                )
            if not self.path.exists():
                return InboxRead(records=[], next_offset=0)
            raw = self.path.read_bytes()
            if offset < 0 or (offset and offset <= len(raw) and raw[offset - 1:offset] != b"\n"):
                raise ValueError("offset must be a JSONL record boundary")
            if offset > len(raw):
                # Consumer state is ahead of the file (e.g. after ack trim);
                # replay from the beginning and rely on commandId dedupe.
                offset = 0
            records: list[InboxRecord] = []
            pos = offset
            seq = 0
            while pos < len(raw):
                end = raw.find(b"\n", pos)
                if end == -1:
                    quarantine = self._quarantine("truncated JSONL line")
                    return InboxRead(
                        records=[],
                        next_offset=0,
                        corrupt=True,
                        error="truncated JSONL line",
                        quarantine_path=quarantine,
                    )
                line = raw[pos:end]
                try:
                    obj = json.loads(line.decode("utf-8"))
                    if (not isinstance(obj, dict) or not isinstance(obj.get("commandId"), str)
                            or not obj["commandId"] or not isinstance(obj.get("command"), dict)
                            or not isinstance(obj["command"].get("type"), str)):
                        raise ValueError("missing commandId or command")
                    records.append(
                        InboxRecord(
                            command_id=str(obj["commandId"]),
                            idempotency_key=str(obj.get("idempotencyKey", "")),
                            command=obj["command"],
                            ts=float(obj.get("ts", 0)),
                            seq=seq,
                            offset=end + 1,
                        )
                    )
                except (UnicodeDecodeError, ValueError, TypeError) as err:
                    quarantine = self._quarantine(f"invalid JSONL line: {err}")
                    return InboxRead(
                        records=[],
                        next_offset=0,
                        corrupt=True,
                        error=f"invalid JSONL line: {err}",
                        quarantine_path=quarantine,
                    )
                pos = end + 1
                seq += 1
            return InboxRead(records=records, next_offset=len(raw))

    def ack(self, offset: int, command_ids: list[str] | None = None) -> int:
        """Acknowledge an applied byte prefix, atomically preserving any tail."""
        with file_lock(self.lock_path):
            if self.marker_path.exists() or not self.path.exists():
                return 0
            raw = self.path.read_bytes()
            if offset <= 0:
                return len(raw)
            if offset > len(raw) or raw[offset - 1:offset] != b"\n":
                if command_ids is not None:
                    return len(raw)
                raise ValueError("offset must be an existing JSONL record boundary")
            try:
                prefix = [json.loads(line) for line in raw[:offset].splitlines()]
                ids = [record["commandId"] for record in prefix]
                if command_ids is not None and ids != command_ids:
                    return len(raw)
                # Checkpoint every key before deleting its only durable record.
                keys = self._load_keys()
                keys.update({record["idempotencyKey"]: record["commandId"] for record in prefix})
            except (ValueError, TypeError, KeyError, RuntimeError) as err:
                self._quarantine(f"invalid acknowledgement prefix: {err}")
                raise RuntimeError(self._corrupt_reason()) from err
            self._save_keys(keys)
            tail = raw[offset:]
            self._atomic_write(self.path, tail)
            return len(tail)

    def reset(self) -> None:
        """Operator recovery after inspecting a quarantined inbox."""
        with file_lock(self.lock_path):
            self.marker_path.unlink(missing_ok=True)
            self._atomic_write(self.path, b"")
            self._atomic_write(self.keys_path, b"{}")

    def status(self) -> dict[str, Any]:
        with file_lock(self.lock_path):
            corrupt = self.marker_path.exists()
            size = self.path.stat().st_size if self.path.exists() else 0
            return {
                "corrupt": corrupt,
                "error": self._corrupt_reason() if corrupt else None,
                "bytes": size,
                "path": str(self.path),
            }
