"""Operational reliability helpers for OCI cron execution.

Provides:
- ``sync_lock``: ``fcntl.flock`` advisory file lock (``data/.sync.lock``) so cron jobs never overlap.
- ``create_rolling_backup``: safe SQLite ``backup()`` snapshots into ``data/backups/portfolio-YYYY-MM-DD.db``
  with automatic 14-day retention pruning.
- ``trim_log_file``: keeps ``data/cron.log`` safely under 2 MB without breaking line boundaries.
- ``scan_recent_log_errors``: reads recent ERROR / CRITICAL / Traceback lines for health checks.
- ``write_summary_json`` / ``read_summary_json``: atomic JSON snapshot writer/reader (``data/summary.json``).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src.config import DEFAULT_BACKUP_KEEP_DAYS, DEFAULT_CRON_LOG_MAX_BYTES, DEFAULT_DB_PATH

logger = logging.getLogger(__name__)

DEFAULT_LOCK_FILENAME = ".sync.lock"
_BACKUP_FILE_RE = re.compile(r"^portfolio-(\d{4}-\d{2}-\d{2})\.db$")
_LOG_ERROR_RE = re.compile(r"(?:\bERROR\b|\bCRITICAL\b|Traceback \(most recent call last\))")


class SyncLockError(RuntimeError):
    """Raised when a non-blocking sync lock cannot be acquired."""


def default_lock_path(db_path: str | Path = DEFAULT_DB_PATH) -> Path:
    """Return the ``.sync.lock`` path alongside the target SQLite database."""
    if str(db_path) == ":memory:":
        return DEFAULT_DB_PATH.parent / DEFAULT_LOCK_FILENAME
    return Path(db_path).parent / DEFAULT_LOCK_FILENAME


@contextmanager
def sync_lock(
    lock_path: str | Path | None = None,
    *,
    blocking: bool = True,
) -> Iterator[Path]:
    """Acquire an exclusive ``fcntl.flock`` lock to prevent overlapping cron jobs."""
    target = Path(lock_path) if lock_path is not None else DEFAULT_DB_PATH.parent / DEFAULT_LOCK_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o644)
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError as exc:
            raise SyncLockError(f"Another sync process holds lock {target}") from exc

        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass

        yield target
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def create_rolling_backup(
    db_path: str | Path,
    *,
    keep_days: int = DEFAULT_BACKUP_KEEP_DAYS,
    backup_dir: str | Path | None = None,
    today: date | None = None,
) -> Path | None:
    """Create a daily SQLite backup ``data/backups/portfolio-YYYY-MM-DD.db`` and prune old ones.

    Uses SQLite's online ``backup()`` API for crash-safe snapshots. Returns ``None`` if
    ``db_path`` is ``:memory:`` or does not yet exist on disk.
    """
    if str(db_path) == ":memory:":
        return None
    src_path = Path(db_path)
    if not src_path.exists():
        return None

    ref_date = today or date.today()
    target_dir = Path(backup_dir) if backup_dir is not None else (src_path.parent / "backups")
    target_dir.mkdir(parents=True, exist_ok=True)

    backup_file = target_dir / f"portfolio-{ref_date.isoformat()}.db"
    tmp_file = target_dir / f".portfolio-{ref_date.isoformat()}.db.tmp"

    src_conn = sqlite3.connect(f"file:{src_path.resolve().as_posix()}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(tmp_file))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    os.replace(tmp_file, backup_file)

    # Prune backups older than keep_days (inclusive of ref_date)
    if keep_days > 0:
        cutoff = ref_date - timedelta(days=keep_days - 1)
        for candidate in target_dir.iterdir():
            match = _BACKUP_FILE_RE.match(candidate.name)
            if not match:
                continue
            try:
                file_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if file_date < cutoff:
                try:
                    candidate.unlink()
                except OSError as exc:
                    logger.warning("Failed to prune old backup %s: %s", candidate, exc)

    return backup_file


def find_latest_backup(
    db_path: str | Path = DEFAULT_DB_PATH,
    *,
    backup_dir: str | Path | None = None,
) -> Path | None:
    """Return the most recent ``portfolio-YYYY-MM-DD.db`` backup file, or ``None``."""
    target_dir = (
        Path(backup_dir)
        if backup_dir is not None
        else (Path(db_path).parent / "backups" if str(db_path) != ":memory:" else (DEFAULT_DB_PATH.parent / "backups"))
    )
    if not target_dir.exists():
        return None

    matched: list[tuple[str, Path]] = []
    for candidate in target_dir.iterdir():
        m = _BACKUP_FILE_RE.match(candidate.name)
        if m and candidate.is_file():
            matched.append((m.group(1), candidate))
    if not matched:
        return None
    matched.sort(key=lambda item: item[0])
    return matched[-1][1]


def trim_log_file(
    log_path: str | Path = "data/cron.log",
    *,
    max_bytes: int = DEFAULT_CRON_LOG_MAX_BYTES,
) -> bool:
    """Trim ``log_path`` if it exceeds ``max_bytes``, retaining the newest tail lines.

    Returns ``True`` if the file was trimmed, ``False`` otherwise.
    """
    path = Path(log_path)
    if max_bytes <= 0 or not path.exists() or not path.is_file():
        return False

    size = path.stat().st_size
    if size <= max_bytes:
        return False

    keep_bytes = max(1, max_bytes // 2)
    with path.open("rb") as fh:
        fh.seek(max(0, size - keep_bytes))
        tail = fh.read()

    # Align cleanly to the next newline boundary so we don't leave a half-line at the top
    nl_idx = tail.find(b"\n")
    if nl_idx != -1 and nl_idx + 1 < len(tail):
        tail = tail[nl_idx + 1 :]

    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_bytes(tail)
    os.replace(tmp_path, path)
    return True


def scan_recent_log_errors(
    log_path: str | Path = "data/cron.log",
    *,
    max_lines: int = 200,
) -> list[str]:
    """Return recent ERROR / CRITICAL / Traceback lines from the tail of ``log_path``."""
    path = Path(log_path)
    if not path.exists() or not path.is_file():
        return []

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    tail = lines[-max_lines:] if max_lines > 0 else lines
    return [line.strip() for line in tail if _LOG_ERROR_RE.search(line)]


def write_summary_json(
    summary_path: str | Path,
    payload: Mapping[str, Any],
) -> Path:
    """Atomically write a formatted JSON snapshot (e.g., ``data/summary.json``)."""
    path = Path(summary_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_text(
        json.dumps(dict(payload), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)
    return path


def read_summary_json(summary_path: str | Path) -> dict[str, Any] | None:
    """Read a JSON snapshot from disk if present and valid."""
    path = Path(summary_path)
    if not path.exists() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
