"""Append-only writer for the raw message archive (V1 spec §4.0, R7).

A line that cannot reach its month file goes to the spool (``data/raw-spool/``). When even
the spool fails, it stays in a bounded in-memory queue. Both drain, oldest first, on the next
append. If that queue is full, ``RawArchiveCapacityError`` stops intake rather than losing
the event. A crash between "appended" and "spool file removed" can duplicate a line; that
is harmless because readers deduplicate. The writer owns the spool, so removing a drained
spool file is not a guard violation.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from yeoman_shared.raw_archive.paths import raw_root, spool_root
from yeoman_shared.raw_archive.records import (
    CLOSED_FILE_MODE,
    OPEN_FILE_MODE,
    PURGE_DISPOSITION_LOCK,
    CommitCallback,
    CommittedLine,
    _fsync_directory,
    append_is_disposed,
    append_line,
    append_protected,
    dumps,
    ensure_private_dir,
)
from yeoman_shared.utils.helpers import get_run_path

logger = logging.getLogger(__name__)

ARCHIVE_VERSION = 1
STATUS_FILE = "raw-archive.json"
START_FILE = "START"
MAX_MEMORY_PENDING = 10_000
MEDIA_DESCRIPTION_DESTINATION = "derived/media-descriptions.jsonl"
MEDIA_TRANSCRIPT_DESTINATION = "derived/media-transcripts.jsonl"
DEFAULT_MAX_VIDEO_BYTES = 50 * 1024 * 1024
_HASH_CHUNK = 1024 * 1024
MEDIA_PURGE_LOCK = ".media-purge.lock"
SPOOL_REGISTRY_FILE = ".raw-spools.jsonl"


@dataclass(frozen=True, slots=True)
class RawEvent:
    """One native event exactly as the adapter received or sent it."""

    channel: str
    kind: str
    direction: str
    native: Mapping[str, Any]
    native_id: str = ""
    chat_id: str = ""
    account: str = ""
    correlation_id: str = ""
    provenance: str = "native"
    media: Mapping[str, Any] | None = None
    received_ms: int | None = None


@dataclass(frozen=True, slots=True)
class RawArchiveStatus:
    state: str
    spooled: int
    pending_in_memory: int
    last_error: str
    updated_ms: int


class RawArchiveCapacityError(RuntimeError):
    """Raised when both persistent stores fail and the bounded queue is full."""


class _MediaGuardLease:
    def __init__(self, guard: _MediaPurgeGuard) -> None:
        self._guard = guard
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._guard.release()

    def clone(self) -> _MediaGuardLease:
        return self._guard.acquire()


def _open_media_purge_guard(root: Path, *, blocking: bool) -> int | None:
    ensure_private_dir(root)
    path = root / MEDIA_PURGE_LOCK
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, OPEN_FILE_MODE)
        try:
            flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(fd, flags)
            except BlockingIOError:
                os.close(fd)
                return None
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)


class _MediaPurgeGuard:
    """One process-local reference-counted descriptor for the cross-process guard."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._mutex = threading.Lock()
        self._fd: int | None = None
        self._references = 0

    def acquire(self) -> _MediaGuardLease:
        with self._mutex:
            if self._fd is None:
                fd = _open_media_purge_guard(self.root, blocking=True)
                if fd is None:  # Blocking acquisition never returns None.
                    raise OSError("raw archive media guard was not acquired")
                self._fd = fd
            self._references += 1
            return _MediaGuardLease(self)

    def release(self) -> None:
        with self._mutex:
            if self._references <= 0:
                return
            self._references -= 1
            if self._references == 0 and self._fd is not None:
                fd = self._fd
                self._fd = None
                try:
                    os.close(fd)
                except OSError:
                    pass


_MEDIA_GUARDS: dict[Path, _MediaPurgeGuard] = {}
_MEDIA_GUARDS_LOCK = threading.Lock()


def _media_guard_for(root: Path) -> _MediaPurgeGuard:
    normalized = Path(os.path.abspath(root))
    with _MEDIA_GUARDS_LOCK:
        guard = _MEDIA_GUARDS.get(normalized)
        if guard is None:
            guard = _MEDIA_GUARDS[normalized] = _MediaPurgeGuard(normalized)
        return guard


def try_lock_media_purge(root: Path) -> int | None:
    """Take an independent nonblocking guard descriptor for owner purge."""
    try:
        return _open_media_purge_guard(root, blocking=False)
    except OSError:
        return None


def stored_media_relative(media: Mapping[str, Any] | None) -> str | None:
    if (
        not isinstance(media, Mapping)
        or not media.get("stored")
        or not isinstance(media.get("path"), str)
    ):
        return None
    path = PurePosixPath(str(media["path"]))
    if path.is_absolute() or path.parts[:1] != ("media",) or ".." in path.parts:
        return None
    return path.as_posix()


def _unstored_media(kind: str, reason: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "stored": False,
        "path": None,
        "sha256": None,
        "bytes": None,
        "reason": reason,
    }


def month_of(ms: int) -> str:
    """UTC month bucket of a millisecond timestamp, e.g. ``2026-10``."""
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m")


def safe_channel(channel: str) -> str:
    cleaned = "".join(ch for ch in channel.strip().lower() if ch.isalnum() or ch in "-_")
    if not cleaned:
        raise ValueError("raw archive channel must not be empty")
    return cleaned


def media_kind_from_mime(mime: str | None) -> str:
    major = (mime or "").split("/", 1)[0].lower()
    return {"image": "image", "video": "video", "audio": "audio"}.get(major, "document")


def read_start_ms(root: Path) -> int | None:
    """The moment the live writer first ran for this archive, or ``None``."""
    try:
        data = json.loads((root / START_FILE).read_text(encoding="utf-8"))
        return int(data["started_ms"])
    except OSError, ValueError, KeyError, TypeError:
        return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_suffix(suffix: str) -> str:
    cleaned = "".join(ch for ch in suffix.lower().lstrip(".") if ch.isalnum())[:8]
    return f".{cleaned}" if cleaned else ".bin"


class RawArchive:
    """Thread-safe, append-only raw archive writer."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        spool: Path | None = None,
        status_path: Path | None = None,
        clock: Callable[[], int] | None = None,
        media_enabled: bool = True,
        max_video_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
    ) -> None:
        self.root = Path(root) if root is not None else raw_root()
        self.spool = Path(spool) if spool is not None else spool_root()
        self.status_path = (
            Path(status_path) if status_path is not None else get_run_path() / STATUS_FILE
        )
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._media_enabled = bool(media_enabled)
        self._max_video_bytes = max(0, int(max_video_bytes))
        self._lock = threading.Lock()
        self._commit_callback: CommitCallback | None = None
        self._media_guard = _media_guard_for(self.root)
        self._registered_spool_path: str | None = None
        self._pending: list[tuple[str, int, str, str | None, _MediaGuardLease | None]] = []
        self._last_error = ""
        self._capacity_blocked = False
        self._published = ""
        self._write_start_marker()
        self._register_spool()

    # -- public API -------------------------------------------------------------------

    def set_commit_callback(self, callback: CommitCallback | None) -> None:
        """Install a bounded wakeup callback; it runs under raw locks after durability."""
        with self._lock:
            self._commit_callback = callback

    def append(self, event: RawEvent) -> bool:
        """Archive one event. ``True`` when it reached its month file, ``False`` when deferred."""
        with self._lock:
            return self._append_locked(event)

    def append_media_description(self, record: Mapping[str, Any]) -> bool:
        """Append a generated description to the fixed derived archive file."""
        return self._append_derived(record, MEDIA_DESCRIPTION_DESTINATION)

    def append_media_transcript(self, record: dict[str, Any]) -> bool:
        """True only after durable publication/spooling or owner disposition suppression."""
        return self._append_derived(record, MEDIA_TRANSCRIPT_DESTINATION, report_durability=True)

    def _append_derived(
        self, record: Mapping[str, Any], destination: str, *, report_durability: bool = False
    ) -> bool:
        with self._lock:
            line = dumps(record)
            channel = safe_channel(str(record.get("channel") or ""))
            generated_ms = int(record.get("generated_ms") or self._clock())
            self._drain_locked()
            if self._has_backlog_locked():
                spooled = self._defer_locked(channel, generated_ms, line, destination, None)
                self._publish_status_locked()
                return report_durability and spooled
            try:
                self._append_archive_line(
                    channel, generated_ms, line, dict(record), destination
                )
            except OSError as exc:
                self._note_error(exc)
                spooled = self._defer_locked(channel, generated_ms, line, destination, None)
                self._publish_status_locked()
                return report_durability and spooled
            self._publish_status_locked()
            return True

    def append_with_media(self, event: RawEvent, source: str | Path, *, kind: str) -> bool:
        """Store media and its event under one purge guard, without an unlinkable gap."""
        with self._lock:
            return self._append_with_media_locked(event, source, kind=kind)

    def append_durable(self, event: RawEvent, source: str | Path | None = None, *, kind: str = "") -> bool:
        """Publish durably or suppress by disposition; never retain a volatile record.

        The Bridge owns retries for this API. Legacy append callers still retain
        their bounded memory backlog when persistent storage is unavailable.
        """
        with self._lock:
            return (self._append_locked(event, durable_only=True) if source is None else
                    self._append_with_media_locked(event, source, kind=kind, durable_only=True))

    def _append_with_media_locked(
        self, event: RawEvent, source: str | Path, *, kind: str, durable_only: bool = False
    ) -> bool:
        received_ms = int(event.received_ms if event.received_ms is not None else self._clock())
        event = replace(event, received_ms=received_ms)
        try:
            lease = self._media_guard.acquire()
        except OSError as exc:
            self._note_error(exc)
            media = _unstored_media(kind, "coordination_unavailable")
            return self._append_locked(replace(event, media=media), durable_only=durable_only)
        try:
            media = self._store_media(event.channel, source, kind=kind, received_ms=received_ms)
            return self._append_locked(replace(event, media=media), media_lease=lease, durable_only=durable_only)
        finally:
            lease.release()

    def drain_spool(self) -> int:
        with self._lock:
            moved = self._drain_locked()
            self._publish_status_locked()
            return moved

    def status(self) -> RawArchiveStatus:
        with self._lock:
            return self._status_locked()

    def store_media(
        self,
        channel: str,
        source: str | Path,
        *,
        kind: str,
        received_ms: int | None = None,
    ) -> dict[str, Any]:
        """Copy media to ``media/<channel>/<YYYY-MM>/<sha256><ext>``. Never raises.

        A copy, not a hard link: a hard link would share the inode with ``var/media``, so an
        in-place write there would silently change the archived original.
        """
        try:
            with self._lock:
                lease = self._media_guard.acquire()
                try:
                    return self._store_media(channel, source, kind=kind, received_ms=received_ms)
                finally:
                    lease.release()
        except OSError as exc:
            self._note_error(exc)
            return _unstored_media(kind, f"error:{type(exc).__name__}")

    def _store_media(
        self,
        channel: str,
        source: str | Path,
        *,
        kind: str,
        received_ms: int | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "kind": kind,
            "stored": False,
            "path": None,
            "sha256": None,
            "bytes": None,
            "reason": "",
        }
        if not self._media_enabled:
            meta["reason"] = "disabled"
            return meta
        src = Path(source)
        try:
            with tempfile.TemporaryDirectory(
                prefix="yeoman-raw-media-", ignore_cleanup_errors=True
            ) as staging_dir:
                snapshot = Path(staging_dir) / "media"
                try:
                    shutil.copyfile(src, snapshot)
                except FileNotFoundError:
                    meta["reason"] = "missing"
                    return meta
                except OSError as exc:
                    self._note_error(exc)
                    meta["reason"] = f"error:{type(exc).__name__}"
                    return meta
                try:
                    size = snapshot.stat().st_size
                    digest = _sha256_file(snapshot)
                except OSError as exc:
                    self._note_error(exc)
                    meta["reason"] = f"error:{type(exc).__name__}"
                    return meta
                meta["bytes"] = size
                meta["sha256"] = digest
                if kind == "video" and size > self._max_video_bytes:
                    meta["reason"] = "too_large"
                    return meta
                ms = int(received_ms if received_ms is not None else self._clock())
                relative = (
                    Path("media")
                    / safe_channel(channel)
                    / month_of(ms)
                    / f"{digest}{_safe_suffix(src.suffix)}"
                )
                destination = self.root / relative
                if not destination.exists():
                    ensure_private_dir(destination.parent)
                    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
                    shutil.copyfile(snapshot, temporary)
                    with temporary.open("rb+") as handle:
                        os.fsync(handle.fileno())
                    os.chmod(temporary, CLOSED_FILE_MODE)
                    os.replace(temporary, destination)
        except OSError as exc:
            self._note_error(exc)
            meta["reason"] = f"error:{type(exc).__name__}"
            return meta
        meta["stored"] = True
        meta["path"] = relative.as_posix()
        return meta

    # -- internals --------------------------------------------------------------------

    @staticmethod
    def _record(event: RawEvent, *, channel: str, received_ms: int) -> dict[str, Any]:
        return {
            "archive_version": ARCHIVE_VERSION,
            "received_ms": received_ms,
            "channel": channel,
            "kind": str(event.kind),
            "direction": str(event.direction),
            "native_id": str(event.native_id),
            "chat_id": str(event.chat_id),
            "account": str(event.account),
            "correlation_id": str(event.correlation_id),
            "provenance": str(event.provenance),
            "media": dict(event.media) if event.media is not None else None,
            "native": dict(event.native),
        }

    def _month_file(self, channel: str, received_ms: int) -> Path:
        path = self.root / channel / f"{month_of(received_ms)}.jsonl"
        if month_of(received_ms) >= month_of(self._clock()):
            return path
        # A line that arrives after its month was sealed (a redelivered or held event)
        # goes to the open month; the record keeps its own received_ms. Appending to the
        # sealed 0444 file fails, and the spool drains oldest first, so one such line
        # would otherwise hold every later line back.
        from yeoman_shared.raw_archive.verify import latest_manifest

        if path.relative_to(self.root).as_posix() in latest_manifest(self.root):
            return self.root / channel / f"{month_of(self._clock())}.jsonl"
        return path

    def _append_archive_line(
        self,
        channel: str,
        received_ms: int,
        line: str,
        record: dict[str, Any],
        destination: str | None = None,
    ) -> bool:
        # ponytail: AUDIT is scanned per append; compact only if archive size makes latency measurable.
        path = self.root / destination if destination else self._month_file(channel, received_ms)
        callback = self._commit_callback
        return append_line(
            path,
            line,
            coordination_lock=self.root / PURGE_DISPOSITION_LOCK,
            should_append=lambda: not append_is_disposed(self.root / "AUDIT", record, line),
            on_committed=(lambda number, end:
                          callback(CommittedLine(path.relative_to(self.root).as_posix(), number, end)))
            if callback is not None else None,
        )

    def _append_locked(
        self, event: RawEvent, *, media_lease: _MediaGuardLease | None = None, durable_only: bool = False
    ) -> bool:
        lease = media_lease
        try:
            relative = stored_media_relative(event.media)
            if relative and lease is None:
                try:
                    lease = self._media_guard.acquire()
                except OSError as exc:
                    self._note_error(exc)
                    event = replace(
                        event,
                        media={
                            **dict(event.media or {}),
                            "stored": False,
                            "path": None,
                            "reason": "coordination_unavailable",
                        },
                    )
                    relative = None
            if relative and not (self.root / relative).is_file():
                event = replace(
                    event,
                    media={
                        **dict(event.media or {}),
                        "stored": False,
                        "path": None,
                        "reason": "purged_before_append",
                    },
                )
            received_ms = int(event.received_ms if event.received_ms is not None else self._clock())
            channel = safe_channel(event.channel)
            record = self._record(event, channel=channel, received_ms=received_ms)
            line = dumps(record)
            self._drain_locked()
            if self._has_backlog_locked():
                spooled = self._defer_locked(channel, received_ms, line, None, lease, retain=not durable_only)
                self._publish_status_locked()
                return durable_only and spooled
            try:
                self._append_archive_line(channel, received_ms, line, record)
            except OSError as exc:
                self._note_error(exc)
                spooled = self._defer_locked(channel, received_ms, line, None, lease, retain=not durable_only)
                self._publish_status_locked()
                return durable_only and spooled
            self._publish_status_locked()
            return True  # A false append means the owner disposition drained this event.
        finally:
            if lease is not None:
                lease.release()

    def _note_error(self, exc: BaseException) -> None:
        self._last_error = f"{type(exc).__name__}: {exc}"[:300]
        logger.error("raw archive write failed: %s", type(exc).__name__)

    def _register_spool(self) -> bool:
        spool_path = os.path.abspath(self.spool)
        if self._registered_spool_path == spool_path:
            return True
        try:
            lease = self._media_guard.acquire()
        except OSError as exc:
            self._note_error(exc)
            return False
        try:
            registry = self.root / SPOOL_REGISTRY_FILE
            registered: set[str] = set()
            try:
                for line in registry.read_text(encoding="utf-8").splitlines():
                    record = json.loads(line)
                    path = record.get("path") if isinstance(record, dict) else None
                    if not isinstance(path, str) or not Path(path).is_absolute():
                        raise ValueError("raw archive spool registry entry is invalid")
                    registered.add(path)
            except FileNotFoundError:
                pass
            if spool_path not in registered:
                append_protected(registry, dumps({"path": spool_path}))
            self._registered_spool_path = spool_path
            return True
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            self._note_error(exc)
            return False
        finally:
            lease.release()

    def _write_start_marker(self) -> None:
        marker = self.root / START_FILE
        if marker.exists():
            return
        try:
            ensure_private_dir(self.root)
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, CLOSED_FILE_MODE)
        except FileExistsError:
            return
        except OSError as exc:
            self._note_error(exc)
            return
        try:
            payload = dumps({"archive_version": ARCHIVE_VERSION, "started_ms": self._clock()})
            os.write(fd, (payload + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _spooled_files(self) -> list[Path]:
        if not self.spool.is_dir():
            return []
        return sorted(self.spool.glob("*.json"))

    def _has_backlog_locked(self) -> bool:
        return bool(self._pending) or bool(self._spooled_files())

    def _defer_locked(
        self,
        channel: str,
        received_ms: int,
        line: str,
        destination: str | None,
        media_lease: _MediaGuardLease | None,
        *, retain: bool = True,
    ) -> bool:
        if self._pending:
            # Persist older memory entries before letting a newer line past them.
            while self._pending:
                pending = self._pending[0]
                if not self._spool_line_locked(*pending[:4]):
                    break
                self._pending.pop(0)
                if pending[4] is not None:
                    pending[4].release()
            if self._capacity_blocked and len(self._pending) < MAX_MEMORY_PENDING:
                self._capacity_blocked = False
            if retain:
                self._remember_locked(channel, received_ms, line, destination, media_lease)
                return False
            if self._pending:
                return False
        if self._spool_line_locked(channel, received_ms, line, destination):
            return True
        if retain:
            self._remember_locked(channel, received_ms, line, destination, media_lease)
        return False

    def _spool_line_locked(
        self, channel: str, received_ms: int, line: str, destination: str | None = None
    ) -> bool:
        media_lease: _MediaGuardLease | None = None
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("raw archive spool line must be an object")
            if stored_media_relative(record.get("media")):
                media_lease = self._media_guard.acquire()
                if not self._register_spool():
                    return False
            ensure_private_dir(self.spool)
            name = f"{time.time_ns():019d}-{uuid.uuid4().hex}.json"
            temporary = self.spool / f".{name}.tmp"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, OPEN_FILE_MODE)
            try:
                data = json.dumps(
                    {
                        "channel": channel,
                        "received_ms": received_ms,
                        "line": line,
                        **({"destination": destination} if destination else {}),
                    }
                ).encode("utf-8")
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("raw archive spool write made no progress")
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, self.spool / name)
            _fsync_directory(self.spool)
            return True
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            self._note_error(exc)
            return False
        finally:
            if media_lease is not None:
                media_lease.release()

    def _remember_locked(
        self,
        channel: str,
        received_ms: int,
        line: str,
        destination: str | None,
        media_lease: _MediaGuardLease | None,
    ) -> None:
        if len(self._pending) >= MAX_MEMORY_PENDING:
            self._capacity_blocked = True
            self._last_error = "raw archive capacity reached; persistent storage unavailable"
            logger.error("raw archive capacity reached; intake must stop")
            self._publish_status_locked()
            raise RawArchiveCapacityError(self._last_error)
        pending_lease = media_lease.clone() if media_lease is not None else None
        self._pending.append((channel, received_ms, line, destination, pending_lease))

    def _quarantine_locked(self, item: Path, error: BaseException) -> bool:
        self._note_error(error)
        try:
            os.replace(item, item.with_name(item.name + ".corrupt"))
        except OSError as exc:
            self._note_error(exc)
            return False
        return True

    def _drain_locked(self) -> int:
        moved = 0
        try:
            items = self._spooled_files()
        except OSError as exc:
            self._note_error(exc)
            return moved
        for item in items:
            try:
                envelope = json.loads(item.read_text(encoding="utf-8"))
            except OSError as exc:
                self._note_error(exc)
                return moved
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                if not self._quarantine_locked(item, exc):
                    return moved
                continue
            try:
                if not isinstance(envelope, dict):
                    raise ValueError("spool entry must be an object")
                channel = envelope["channel"]
                received_ms = int(envelope["received_ms"])
                line = envelope["line"]
                destination = envelope.get("destination")
                if destination not in (None, MEDIA_DESCRIPTION_DESTINATION, MEDIA_TRANSCRIPT_DESTINATION):
                    raise ValueError("spool destination is invalid")
                if not isinstance(channel, str) or not isinstance(line, str):
                    raise ValueError("spool channel and line must be strings")
                channel = safe_channel(channel)
                record = json.loads(line)
                if "\n" in line or "\r" in line or not isinstance(record, dict):
                    raise ValueError("spool line must be one JSON object")
            except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
                if not self._quarantine_locked(item, exc):
                    return moved
                continue
            media_lease: _MediaGuardLease | None = None
            if stored_media_relative(record.get("media")):
                try:
                    media_lease = self._media_guard.acquire()
                except OSError as exc:
                    self._note_error(exc)
                    return moved
            try:
                try:
                    self._append_archive_line(channel, received_ms, line, record, destination)
                except OSError as exc:
                    self._note_error(exc)
                    return moved
                except (UnicodeError, ValueError) as exc:
                    if not self._quarantine_locked(item, exc):
                        return moved
                    continue
                try:
                    item.unlink()
                except OSError as exc:
                    self._note_error(exc)
                    return moved
                moved += 1
            finally:
                if media_lease is not None:
                    media_lease.release()
        while self._pending:
            channel, received_ms, line, destination, media_lease = self._pending[0]
            try:
                record = json.loads(line)
                self._append_archive_line(channel, received_ms, line, record, destination)
            except OSError as exc:
                self._note_error(exc)
                break
            self._pending.pop(0)
            if media_lease is not None:
                media_lease.release()
            moved += 1
        if self._capacity_blocked and len(self._pending) < MAX_MEMORY_PENDING:
            self._capacity_blocked = False
        return moved

    def _status_locked(self) -> RawArchiveStatus:
        spooled = len(self._spooled_files())
        degraded = spooled > 0 or bool(self._pending)
        if self._capacity_blocked:
            state = "blocked"
        elif degraded:
            state = "degraded"
        else:
            state = "ok"
        return RawArchiveStatus(
            state=state,
            spooled=spooled,
            pending_in_memory=len(self._pending),
            last_error=self._last_error if degraded else "",
            updated_ms=self._clock(),
        )

    def _publish_status_locked(self) -> None:
        status = self._status_locked()
        key = f"{status.state}:{status.spooled}:{status.pending_in_memory}"
        if key == self._published:
            return
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.status_path.with_name(self.status_path.name + ".tmp")
            temporary.write_text(json.dumps(asdict(status)), encoding="utf-8")
            os.replace(temporary, self.status_path)
            self._published = key
        except OSError:
            logger.error("raw archive status file could not be written")


async def append_durable_async(
    archive: RawArchive | None, event: RawEvent, source: str | Path | None = None, *, kind: str = ""
) -> bool:
    """Canonical intake requires a durable raw copy before acknowledging its provider."""
    if archive is None:
        return False
    try:
        return await asyncio.to_thread(archive.append_durable, event, source, kind=kind)
    except RawArchiveCapacityError:
        raise
    except Exception as exc:  # noqa: BLE001 - leave the durable provider envelope unacknowledged
        logger.error("raw archive durable append crashed kind=%s error=%s", event.kind, type(exc).__name__)
        return False


async def append_async(archive: RawArchive | None, event: RawEvent) -> None:
    """Archive from async code without blocking the loop; propagate capacity stops."""
    if archive is None:
        return
    try:
        await asyncio.to_thread(archive.append, event)
    except RawArchiveCapacityError:
        raise
    except Exception as exc:  # noqa: BLE001 - the archive must never break message handling
        logger.error("raw archive append crashed kind=%s error=%s", event.kind, type(exc).__name__)


async def append_media_description_async(
    archive: RawArchive | None, record: Mapping[str, Any]
) -> None:
    """Append derived media text off-loop; capacity errors stop the caller."""
    if archive is None:
        return
    try:
        await asyncio.to_thread(archive.append_media_description, record)
    except RawArchiveCapacityError:
        raise
    except Exception as exc:  # noqa: BLE001 - match append_async failure behavior
        logger.error(
            "raw archive media description append crashed error=%s", type(exc).__name__
        )


async def append_media_transcript_async(
    archive: RawArchive | None, record: dict[str, Any]
) -> None:
    """Require durable derived text before callers unlink audio or expose enrichment."""
    if archive is None:
        return
    if not await asyncio.to_thread(archive.append_media_transcript, record):
        raise OSError("raw archive transcript is only retained in memory")


async def append_with_media_async(
    archive: RawArchive | None, event: RawEvent, source: str | Path, *, kind: str
) -> None:
    """Store media and append its event atomically with respect to owner purge."""
    if archive is None:
        return
    try:
        await asyncio.to_thread(archive.append_with_media, event, source, kind=kind)
    except RawArchiveCapacityError:
        raise
    except Exception as exc:  # noqa: BLE001 - the archive must never break message handling
        logger.error("raw archive media append crashed error=%s", type(exc).__name__)


async def store_media_async(
    archive: RawArchive | None, channel: str, source: str | Path, *, kind: str
) -> dict[str, Any] | None:
    """Copy media from async code. Never raises; ``None`` when no archive is configured."""
    if archive is None:
        return None
    try:
        return await asyncio.to_thread(archive.store_media, channel, source, kind=kind)
    except Exception as exc:  # noqa: BLE001 - the archive must never break message handling
        logger.error("raw media copy crashed error=%s", type(exc).__name__)
        return {"stored": False, "path": None, "reason": f"error:{type(exc).__name__}"}
