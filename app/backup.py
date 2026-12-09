from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from collections.abc import Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .task_store import TaskStore
from .sqlite_utils import sqlite_connection, sqlite_quick_check


LOG = logging.getLogger("cms-tg-ingest")
BACKUP_STATE_KEY = "backup_last_result"
BACKUP_RUN_DATE_KEY = "backup_last_run_date"
BACKUP_RETRY_COUNT_KEY = "backup_same_day_retry_count"
_PARTIAL_BACKUP_RETRY_SECONDS = 3600
# A permanently broken source must not trigger a full re-backup every hour for
# the rest of the day; after this many same-day retries the day is marked done.
_MAX_DAILY_BACKUP_RETRIES = 4
_BACKUP_NAME_RE = re.compile(r"^(?P<stem>.+)-(?P<timestamp>\d{8}T\d{6}Z)\.db$")
_BACKUP_LOGICAL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class BackupResult:
    status: str
    started_at: str
    finished_at: str
    files: list[str]
    skipped: list[str]
    errors: list[str]

    @property
    def error(self) -> str:
        return "; ".join(self.errors)

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["error"] = self.error
        return payload


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(float(value), timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _iso_timestamp(value: float) -> str:
    return datetime.fromtimestamp(float(value), timezone.utc).isoformat(timespec="seconds")


def _retire_old_backups(destination: Path, stems: set[str], cutoff: float) -> None:
    # Only a verified replacement makes older snapshots of that same source expendable.
    for path in destination.glob("*.db"):
        match = _BACKUP_NAME_RE.fullmatch(path.name)
        if not match or match.group("stem") not in stems:
            continue
        try:
            created_at = datetime.strptime(match.group("timestamp"), "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc
            ).timestamp()
        except ValueError:
            continue
        if created_at < cutoff:
            try:
                path.unlink()
            except OSError:
                continue


def _normalize_sources(
    sources: Mapping[str, str | Path] | Iterable[str | Path],
    destination: Path,
    timestamp: str,
) -> list[tuple[str, Path]]:
    if isinstance(sources, Mapping):
        candidates = [(name, Path(source).expanduser()) for name, source in sources.items()]
    else:
        candidates = []
        for source in sources:
            path = Path(source).expanduser()
            candidates.append((path.stem, path))

    normalized: list[tuple[str, Path]] = []
    names: dict[str, Path] = {}
    targets: dict[Path, str] = {}
    for raw_name, source in candidates:
        name = str(raw_name)
        if not _BACKUP_LOGICAL_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid backup name {name!r}; use only letters, digits, '.', '_' or '-'")
        previous = names.get(name)
        if previous is not None:
            raise ValueError(f"duplicate backup name {name!r}: {previous} and {source}")
        target = destination / f"{name}-{timestamp}.db"
        target_key = target.resolve()
        previous_name = targets.get(target_key)
        if previous_name is not None:
            raise ValueError(f"duplicate backup target {target}: names {previous_name!r} and {name!r}")
        names[name] = source
        targets[target_key] = name
        normalized.append((name, source))
    return normalized


def backup_sqlite_databases(
    sources: Mapping[str, str | Path] | Iterable[str | Path],
    destination: str | Path,
    *,
    now: float | None = None,
    retention_days: int = 14,
) -> BackupResult:
    started = time.time() if now is None else float(now)
    started_at = _iso_timestamp(started)
    destination_path = Path(destination).expanduser()
    files: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    timestamp = _timestamp(started)

    try:
        normalized_sources = _normalize_sources(sources, destination_path, timestamp)
    except (TypeError, ValueError) as exc:
        return BackupResult(
            "failed",
            started_at,
            _iso_timestamp(time.time()),
            [],
            [],
            [f"backup sources: {exc}"],
        )

    try:
        destination_path.mkdir(parents=True, exist_ok=True)
        os.chmod(destination_path, 0o700)
    except OSError as exc:
        finished = time.time()
        return BackupResult(
            "failed",
            started_at,
            _iso_timestamp(finished),
            [],
            [],
            [f"backup directory: {exc}"],
        )

    generated_stems: set[str] = set()
    for logical_name, source in normalized_sources:
        source_text = str(source)
        if not source.is_file():
            skipped.append(source_text)
            continue
        target = destination_path / f"{logical_name}-{timestamp}.db"
        try:
            with tempfile.TemporaryDirectory(prefix=".backup-", dir=destination_path) as staging:
                temporary = Path(staging) / "snapshot.db"
                source_uri = f"{source.resolve().as_uri()}?mode=ro"
                with sqlite_connection(source_uri, uri=True, read_only=True) as source_connection, sqlite_connection(temporary) as target_connection:
                    source_connection.backup(target_connection)
                sqlite_quick_check(temporary)
                os.chmod(temporary, 0o600)
                os.replace(temporary, target)
            files.append(str(target))
            generated_stems.add(logical_name)
        except (OSError, sqlite3.Error) as exc:
            errors.append(f"{source_text}: {exc}")

    retention = max(1, int(retention_days))
    if generated_stems:
        _retire_old_backups(destination_path, generated_stems, started - retention * 86400)
    finished = time.time()
    if files and (errors or skipped):
        status = "partial"
    elif files:
        status = "succeeded"
    elif errors:
        status = "failed"
    else:
        status = "skipped"
    return BackupResult(status, started_at, _iso_timestamp(finished), files, skipped, errors)


class BackupScheduler:
    def __init__(
        self,
        store: TaskStore,
        sources: Mapping[str, str | Path] | Iterable[str | Path],
        destination: str | Path,
        *,
        run_time: str = "03:30",
        timezone_name: str = "Asia/Shanghai",
        retention_days: int = 14,
        enabled: bool = True,
    ) -> None:
        self.store = store
        self.named_sources = (
            {str(name): Path(source).expanduser() for name, source in sources.items()}
            if isinstance(sources, Mapping)
            else None
        )
        self.sources = tuple(
            self.named_sources.values()
            if self.named_sources is not None
            else (Path(source).expanduser() for source in sources)
        )
        self.destination = Path(destination).expanduser()
        self.run_time = self._parse_time(run_time)
        try:
            self.timezone = ZoneInfo(timezone_name)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("backup timezone must be a valid IANA timezone") from exc
        self.retention_days = max(1, int(retention_days))
        self.enabled = bool(enabled)

    @staticmethod
    def _parse_time(value: str) -> datetime_time:
        try:
            hour, minute = (int(part) for part in str(value).split(":", 1))
            return datetime_time(hour, minute)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("backup time must use HH:MM format") from exc

    def _local_now(self, now: float | None = None) -> datetime:
        current = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(float(now), timezone.utc)
        return current.astimezone(self.timezone)

    def next_run_at(self, now: float | None = None) -> datetime:
        local_now = self._local_now(now)
        candidate = local_now.replace(
            hour=self.run_time.hour,
            minute=self.run_time.minute,
            second=0,
            microsecond=0,
        )
        if local_now >= candidate:
            candidate += timedelta(days=1)
        return candidate

    def run_once(self, now: float | None = None) -> BackupResult:
        result = backup_sqlite_databases(
            self.named_sources if self.named_sources is not None else self.sources,
            self.destination,
            now=now,
            retention_days=self.retention_days,
        )
        updated_at = time.time() if now is None else float(now)
        self.store.set_runtime_state(
            BACKUP_STATE_KEY,
            json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True),
            updated_at=updated_at,
        )
        return result

    def run_if_due(self, now: float | None = None) -> BackupResult | None:
        if not self.enabled:
            return None
        local_now = self._local_now(now)
        scheduled = local_now.replace(
            hour=self.run_time.hour,
            minute=self.run_time.minute,
            second=0,
            microsecond=0,
        )
        if local_now < scheduled:
            return None
        run_date = local_now.date().isoformat()
        state = self.store.get_runtime_state(BACKUP_RUN_DATE_KEY)
        if state and str(state.get("value") or "") == run_date:
            return None
        result = self.run_once(now)
        # Keep failed runs retryable; a transient disk or SQLite error should
        # not suppress the next scheduler tick until tomorrow.
        if result.status in {"succeeded", "skipped"}:
            self.store.set_runtime_state(BACKUP_RUN_DATE_KEY, run_date, updated_at=local_now.timestamp())
            if self.store.get_runtime_state(BACKUP_RETRY_COUNT_KEY) is not None:
                self.store.delete_runtime_state(BACKUP_RETRY_COUNT_KEY)
        else:
            # A permanently broken source must not force a full re-backup every
            # hour for the rest of the day. Cap same-day retries, then mark the
            # day done so the next scheduled run happens tomorrow.
            retry_state = self.store.get_runtime_state(BACKUP_RETRY_COUNT_KEY)
            retry_count = 0
            if retry_state is not None:
                try:
                    last_attempt = self._local_now(float(retry_state["updated_at"]))
                    if last_attempt.date() == local_now.date():
                        retry_count = max(0, int(retry_state["value"]))
                except (KeyError, TypeError, ValueError, OverflowError, OSError):
                    retry_count = 0
            retry_count += 1
            self.store.set_runtime_state(
                BACKUP_RETRY_COUNT_KEY,
                str(retry_count),
                updated_at=local_now.timestamp(),
            )
            if retry_count >= _MAX_DAILY_BACKUP_RETRIES:
                self.store.set_runtime_state(BACKUP_RUN_DATE_KEY, run_date, updated_at=local_now.timestamp())
        return result


def start_backup_loop(
    scheduler: BackupScheduler,
    stop_event: threading.Event,
    *,
    interval_seconds: int = 30,
) -> threading.Thread:
    def loop() -> None:
        while not stop_event.is_set():
            wait_seconds = max(1, int(interval_seconds))
            try:
                result = scheduler.run_if_due()
                if result is not None:
                    status = result.status
                    if result.error:
                        status = f"{status}: {result.error}"
                    LOG.info("Database backup completed status=%s files=%s", status, len(result.files))
                    if result.status == "partial":
                        wait_seconds = max(wait_seconds, _PARTIAL_BACKUP_RETRY_SECONDS)
            except Exception as exc:
                try:
                    scheduler.store.set_runtime_state(
                        BACKUP_STATE_KEY,
                        json.dumps(
                            {
                                "status": "failed",
                                "error": f"{type(exc).__name__}: {exc}",
                                "files": [],
                                "skipped": [],
                                "errors": [str(exc)],
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    )
                except Exception:
                    LOG.exception("Unable to persist failed database backup state")
                LOG.exception("Database backup loop failed: %s", exc)
            stop_event.wait(wait_seconds)

    thread = threading.Thread(target=loop, name="database-backup", daemon=True)
    thread.start()
    return thread
