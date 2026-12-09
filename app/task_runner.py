from __future__ import annotations

import json
import logging
import os
import errno
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import AbstractContextManager
from pathlib import Path
from dataclasses import replace
from typing import Callable, Protocol

from .clients.p115 import P115RiskControlError
from .models import StageOutcome, StageResult, TaskSnapshot, TaskStage, TaskStatus, next_stage_after_success
from .strm_mode import effective_task_strm_mode
from .task_store import AUTOMATIC_COMMAND_ACTORS, RunnerLeaseLost, TaskStore, automatic_schedule_floor

LOG = logging.getLogger(__name__)


_GLOBAL_115_LOCK_STAGES = {
    TaskStage.RECEIVED,
    TaskStage.CLOUD_DOWNLOADING,
    TaskStage.SHARE_ALIAS_PREPARED,
    TaskStage.OWN_SHARE_CREATED,
    TaskStage.SHARE_VALIDATED,
    TaskStage.SHARE_SYNC_SUBMITTED,
    TaskStage.CLEANED,
}
# organizing 只轮询 CMS、不碰 115，但它会 defer 最多 30 次（_STAGE_MAX_DEFER_COUNT），
# 占着 115 全局锁会把整条 115 流水线堵住。给它单独的 cms:global 锁。
_GLOBAL_CMS_LOCK_STAGES = {
    TaskStage.ORGANIZING,
}
_DESTINATION_LOCK_STAGES = {
    TaskStage.STRM_READY,
    TaskStage.CMS_DELETE_SETTLED,
    TaskStage.MOVED,
    TaskStage.EMBY_CONFIRMED,
}
_ORGANIZING_TIMEOUT_MESSAGES = {"等待 CMS 整理完成"}
_ORGANIZING_MAX_DEFER_COUNT = 30
_STAGE_MAX_DEFER_COUNT = {
    TaskStage.ORGANIZING: 30,
    TaskStage.STRM_READY: 20,
    TaskStage.CMS_DELETE_SETTLED: 30,
    TaskStage.EMBY_CONFIRMED: 20,
    # Waiting on the upstream task's own CMS sync; bounded so a stuck upstream
    # (or lost completion event) cannot head-of-line block the queue forever.
    TaskStage.SHARE_SYNC_SUBMITTED: 30,
}
QUALITY_REPAIR_WAIT_SECONDS = 24 * 60 * 60
QUALITY_REPAIR_METADATA_KEYS = (
    "quality_repair_queued",
    "quality_repair_action",
    "quality_repair_reason",
    "quality_run_id",
    "quality_repair_started_at",
    "quality_repair_deadline_at",
)
_QUALITY_REPAIR_WAIT_STAGES = {
    TaskStage.STRM_READY,
    TaskStage.CMS_DELETE_SETTLED,
    TaskStage.MOVED,
    TaskStage.EMBY_CONFIRMED,
}
_DEFER_METADATA_KEYS = ("_defer_stage", "_defer_message", "_defer_count")
_HEARTBEAT_INTERVAL_SECONDS = 15.0
_P115_RISK_COOLDOWN_STATE_KEY = "115:risk_cooldown_until"
_ACTIVITY_STATE_KEY = "task_runner:activity"


def new_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"


def _without_defer_metadata(metadata: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in metadata.items() if key not in _DEFER_METADATA_KEYS}


def _stage_timing_metadata(task: TaskSnapshot, finished_at: float) -> dict[str, float]:
    started_at = float(task.claimed_at or finished_at)
    next_run_at = float(task.next_run_at if task.next_run_at is not None else started_at)
    if next_run_at <= 0:
        # enqueue_task(next_run_at=0) means "run immediately"; a zero next run
        # time must not be read as "scheduled at epoch" or the reported wait
        # becomes tens of thousands of hours.
        next_run_at = started_at
    return {
        "stage_started_at": started_at,
        "stage_finished_at": float(finished_at),
        "stage_elapsed_seconds": round(max(0.0, float(finished_at) - started_at), 3),
        "stage_wait_seconds": round(max(0.0, started_at - next_run_at), 3),
    }


def _p115_request_count(client: object | None) -> int | None:
    if client is None or not hasattr(client, "request_count"):
        return None
    try:
        return int(getattr(client, "request_count"))
    except (TypeError, ValueError):
        return None


def _p115_request_metadata(task: TaskSnapshot, before: int | None, after: int | None) -> dict[str, int]:
    if before is None or after is None:
        return {}
    stage_count = max(0, after - before)
    try:
        previous_total = int(task.metadata.get("p115_total_request_count") or 0)
    except (TypeError, ValueError):
        previous_total = 0
    return {
        "p115_stage_request_count": stage_count,
        "p115_total_request_count": max(0, previous_total) + stage_count,
        "p115_request_count_snapshot": after,
    }


def _metric_by_stage(existing: object, stage: TaskStage, value: float | int) -> dict[str, float | int]:
    result = dict(existing) if isinstance(existing, dict) else {}
    result[stage.value] = value
    return result


def _lock_metadata_for_task(task: TaskSnapshot) -> dict[str, object]:
    if task.current_stage in _GLOBAL_115_LOCK_STAGES:
        return {
            "_lock_key": "115:global",
            "_lock_reason": "115/CMS 全局阶段",
            "_lock_waiting": False,
            "_lock_owner_task_id": "",
        }
    if task.current_stage in _GLOBAL_CMS_LOCK_STAGES:
        return {
            "_lock_key": "cms:global",
            "_lock_reason": "CMS 整理阶段",
            "_lock_waiting": False,
            "_lock_owner_task_id": "",
        }
    if task.current_stage in _DESTINATION_LOCK_STAGES:
        dest_path = str(task.metadata.get("dest_path") or task.metadata.get("emby_path") or "").strip()
        if dest_path:
            return {
                "_lock_key": f"dest:{dest_path}",
                "_lock_reason": "媒体库目录阶段",
                "_lock_waiting": False,
                "_lock_owner_task_id": "",
            }
        tmdb_id = str(task.tmdb_id or task.metadata.get("tmdb_id") or "").strip()
        if tmdb_id:
            return {
                "_lock_key": f"tmdb:{tmdb_id}",
                "_lock_reason": "TMDB 条目阶段",
                "_lock_waiting": False,
                "_lock_owner_task_id": "",
            }
    return {}


def _defer_count(metadata: dict[str, object], stage: str, message: str) -> int:
    if metadata.get("_defer_stage") != stage or metadata.get("_defer_message") != message:
        return 1
    try:
        previous = int(metadata.get("_defer_count") or 0)
    except (TypeError, ValueError):
        previous = 0
    return max(0, previous) + 1


def _defer_delay(base_delay_seconds: float, count: int) -> float:
    if count <= 2:
        return base_delay_seconds
    if count <= 4:
        return max(base_delay_seconds, 30.0)
    if count <= 8:
        return max(base_delay_seconds, 60.0)
    return max(base_delay_seconds, 120.0)


class TaskWorkflow(Protocol):
    def run_stage(self, task: TaskSnapshot) -> StageResult:
        raise NotImplementedError


class TaskRunner:
    def __init__(
        self,
        store: TaskStore,
        workflow: TaskWorkflow,
        *,
        worker_id: str | None = None,
        interval_seconds: float = 5,
        risk_cooldown_seconds: float = 900,
        p115_client: object | None = None,
        now: Callable[[], float] | None = None,
        claim_stale_after_seconds: int = 300,
    ):
        self.store = store
        self.workflow = workflow
        self.worker_id = str(worker_id or new_worker_id())
        self.interval_seconds = max(0.1, float(interval_seconds))
        self.risk_cooldown_seconds = max(1.0, float(risk_cooldown_seconds))
        self.p115_client = p115_client
        self.claim_stale_after_seconds = max(30, int(claim_stale_after_seconds))
        self.now = now or time.time
        self._stop = threading.Event()
        self._worker_done = threading.Event()
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._active_claim_lock = threading.Lock()
        self._active_claim: TaskSnapshot | None = None
        self._active_command: tuple[int, str] | None = None
        self._active_claim_renewal_failed = False
        self._claim_release_pending = False
        self._p115_risk_cooldown_until = self._load_p115_risk_cooldown()
        self._last_heartbeat_at = 0.0
        self._last_claim_attempt_at = 0.0
        self._runner_lease_token = ""

    def _load_p115_risk_cooldown(self) -> float:
        try:
            state = self.store.get_runtime_state(_P115_RISK_COOLDOWN_STATE_KEY)
            return max(0.0, float(state["value"])) if state else 0.0
        except (KeyError, TypeError, ValueError):
            LOG.warning("Invalid persisted 115 risk cooldown state; ignoring it")
            return 0.0

    def _refresh_p115_risk_cooldown(self) -> None:
        persisted_until = self._load_p115_risk_cooldown()
        if persisted_until > self._p115_risk_cooldown_until:
            self._p115_risk_cooldown_until = persisted_until

    def _safe_runtime_state(self, key: str, value: str, *, updated_at: float | None = None) -> bool:
        try:
            with self._runner_session():
                self.store.set_runtime_state(key, value, updated_at=updated_at)
            return True
        except Exception:
            LOG.debug("Failed to update TaskRunner runtime state key=%s", key, exc_info=True)
            return False

    def _record_heartbeat(self) -> None:
        now = self.now()
        if now - self._last_heartbeat_at < _HEARTBEAT_INTERVAL_SECONDS:
            return
        try:
            if self.store.refresh_runtime_state_timestamp("task_runner", updated_at=now):
                self._last_heartbeat_at = now
        except Exception:
            LOG.debug("Failed to record TaskRunner heartbeat", exc_info=True)

    def _record_activity(self, now: float | None = None) -> None:
        """Persist a snapshot of what the runner is currently working on.

        Written on the same 15s cadence as the heartbeat so health/doctor can
        show "runner is processing task #N (stage X)" or that the runner has
        been idle — the evidence needed before ever reconsidering multi-worker.
        Never raises.
        """
        current_time = self.now() if now is None else float(now)
        with self._active_claim_lock:
            active = self._active_claim
        try:
            self.store.set_runtime_state(
                _ACTIVITY_STATE_KEY,
                json.dumps(
                    {
                        "active_task_id": int(active.id) if active is not None else 0,
                        "active_stage": active.current_stage.value if active is not None else "",
                        "active_since": float(active.claimed_at or 0) if active is not None else 0.0,
                        "last_claim_attempt_at": self._last_claim_attempt_at,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                updated_at=current_time,
            )
        except Exception:
            LOG.debug("Failed to record TaskRunner activity state", exc_info=True)

    def _runner_session(self) -> AbstractContextManager:
        return self.store.runner_session(self.worker_id, self._runner_lease_token, self.now)

    def _lost_runner_lease(self, task: TaskSnapshot | None = None) -> None:
        self._stop.set()
        if task is None:
            with self._active_claim_lock:
                task = self._active_claim
        if task is not None:
            # Only quarantine this exact task claim. A new owner's claim is never touched.
            self.store.flag_claim_lost(task.id, self.worker_id, task.claim_token, now=self.now())
        LOG.warning("Runner lease lost; stopping worker_id=%s", self.worker_id)

    def _run_heartbeat(self) -> None:
        # Keep renewing during a graceful stop until an in-flight operation has drained.
        while not self._worker_done.is_set():
            try:
                if self._runner_lease_token and not self.store.renew_runner_lease(
                    self.worker_id, self._runner_lease_token, now=self.now()
                ):
                    if not self._worker_done.is_set():
                        self._lost_runner_lease()
                    return
                with self._runner_session():
                    self._renew_active_claim()
                    self._record_heartbeat()
                    self._record_activity()
            except RunnerLeaseLost:
                self._lost_runner_lease()
                return
            except Exception:
                LOG.warning("Failed to renew active task claim; will retry", exc_info=True)
            self._worker_done.wait(_HEARTBEAT_INTERVAL_SECONDS)

    def _renew_active_claim(self) -> None:
        with self._active_claim_lock:
            task = self._active_claim
            command = self._active_command
        if command is not None:
            self.store.renew_command_claim(command[0], command[1], self.worker_id, now=self.now())
        if task is None:
            return
        renewed = self.store.renew_claim(
            task.id,
            self.worker_id,
            task.claim_token,
            now=self.now(),
        )
        if renewed:
            return
        with self._active_claim_lock:
            if self._active_claim is None or self._active_claim.claim_token != task.claim_token:
                return
            if self._active_claim_renewal_failed:
                return
            self._active_claim_renewal_failed = True
        LOG.warning(
            "Failed to renew active task claim task_id=%s stage=%s worker_id=%s",
            task.id,
            task.current_stage.value,
            self.worker_id,
        )
        try:
            flagged = self.store.flag_claim_lost(task.id, self.worker_id, task.claim_token, now=self.now())
        except Exception:
            LOG.debug("Failed to flag lost claim task_id=%s", task.id, exc_info=True)
            flagged = None
        if flagged is not None:
            LOG.warning(
                "Claim lost for task_id=%s stage=%s: marked needs-action, auto-replay suppressed",
                task.id,
                task.current_stage.value,
            )

    def _set_active_claim(self, task: TaskSnapshot) -> None:
        with self._active_claim_lock:
            self._active_claim = task
            self._active_claim_renewal_failed = False

    def _clear_active_claim(self, task: TaskSnapshot) -> None:
        with self._active_claim_lock:
            if self._active_claim is not None and self._active_claim.claim_token == task.claim_token:
                self._active_claim = None
                self._active_claim_renewal_failed = False

    def run_once(self) -> bool:
        if self._stop.is_set():
            return False
        try:
            with self._runner_session():
                return self._run_once()
        except RunnerLeaseLost as exc:
            # The expired session has unwound. Only this exact task claim may be quarantined.
            self._lost_runner_lease(exc.task)
            return False

    def _run_once(self) -> bool:
        self._last_claim_attempt_at = self.now()
        claim_command = getattr(self.store, "claim_next_command", None)
        if callable(claim_command):
            command = claim_command(self.worker_id, now=self.now())
            if isinstance(command, dict):
                with self._active_claim_lock:
                    self._active_command = (int(command["id"]), str(command["claim_token"]))
                try:
                    return self._run_command(command)
                finally:
                    with self._active_claim_lock:
                        self._active_command = None
        if self._claim_release_pending:
            self.store.clear_worker_claims(self.worker_id, now=self.now())
            self._claim_release_pending = False
        task = self.store.claim_next_runnable(
            self.worker_id,
            now=self.now(),
            stale_after_seconds=self.claim_stale_after_seconds,
        )
        if task is None:
            return False
        try:
            return self._run_claimed_task(task)
        except RunnerLeaseLost as exc:
            exc.task = task
            raise
        except Exception:
            self._release_claims_after_runner_failure()
            raise
        finally:
            self._clear_active_claim(task)

    def _release_claims_after_runner_failure(self) -> None:
        self._claim_release_pending = True
        try:
            self.store.clear_worker_claims(self.worker_id, now=self.now())
        except Exception:
            LOG.exception("Failed to release task claim after runner failure")
        else:
            self._claim_release_pending = False

    def _run_claimed_task(self, task: TaskSnapshot) -> bool:
        if self._settle_requested_termination(task):
            return True
        if self._defer_for_p115_risk_cooldown(task):
            return True
        task = self._prepare_lock(task)
        if task is None:
            return True
        if self._settle_requested_termination(task):
            return True
        p115_before = _p115_request_count(self.p115_client)
        self._set_active_claim(task)
        bind_claim = getattr(getattr(self.workflow, "store", None), "bind_claim", None)
        if callable(bind_claim):
            bind_claim(task)
        try:
            result = self.workflow.run_stage(task)
        except RunnerLeaseLost:
            raise
        except P115RiskControlError as exc:
            retry_after_seconds = max(0.0, float(getattr(exc, "retry_after_seconds", 0) or 0))
            self._p115_risk_cooldown_until = self.now() + max(self.risk_cooldown_seconds, retry_after_seconds)
            self.store.set_runtime_state(
                _P115_RISK_COOLDOWN_STATE_KEY,
                str(self._p115_risk_cooldown_until),
                updated_at=self.now(),
            )
            message = "115 风控/频率限制，已暂停自动重试；请稍后在 TG/Web 手动重试。"
            if self._settle_requested_termination(
                task,
                error_type="p115_risk_control",
                error_summary=message,
                error_detail=str(exc),
            ):
                return True
            p115_metadata = _p115_request_metadata(task, p115_before, _p115_request_count(self.p115_client))
            observability_metadata = {}
            if "p115_stage_request_count" in p115_metadata:
                observability_metadata["p115_request_counts_by_stage"] = _metric_by_stage(
                    task.metadata.get("p115_request_counts_by_stage"),
                    task.current_stage,
                    p115_metadata["p115_stage_request_count"],
                )
            metadata_patch = {
                **p115_metadata,
                **observability_metadata,
                "retry_from_stage": task.current_stage.value,
                "retry_stage": task.current_stage.value,
                "p115_risk_cooldown_until": self._p115_risk_cooldown_until,
                "_lock_key": "",
                "_lock_waiting": False,
                "_lock_owner_task_id": "",
            }
            self._record_claimed_event(
                task,
                TaskStage.NEEDS_ACTION,
                TaskStatus.NEEDS_ACTION,
                message,
                metadata_patch=metadata_patch,
                error_type="p115_risk_control",
                error_summary=message,
                error_detail=str(exc),
                clear_claim=True,
            )
            return True
        except Exception as exc:
            LOG.exception("Task stage failed task_id=%s stage=%s", task.id, task.current_stage.value)
            error_summary = str(exc) or exc.__class__.__name__
            if self._settle_requested_termination(
                task,
                error_type="stage_exception",
                error_summary=error_summary,
                error_detail=repr(exc),
            ):
                return True
            p115_metadata = _p115_request_metadata(task, p115_before, _p115_request_count(self.p115_client))
            observability_metadata = {}
            if "p115_stage_request_count" in p115_metadata:
                observability_metadata["p115_request_counts_by_stage"] = _metric_by_stage(
                    task.metadata.get("p115_request_counts_by_stage"),
                    task.current_stage,
                    p115_metadata["p115_stage_request_count"],
                )
            self._record_claimed_event(
                task,
                task.current_stage,
                TaskStatus.FAILED,
                error_summary,
                metadata_patch=p115_metadata | observability_metadata,
                error_type="stage_exception",
                error_summary=error_summary,
                error_detail=repr(exc),
                clear_claim=True,
            )
            return True
        finally:
            clear_claim = getattr(getattr(self.workflow, "store", None), "clear_claim", None)
            if callable(clear_claim):
                clear_claim()
        if self._settle_requested_termination(task):
            return True
        try:
            self._apply_result(task, result, p115_before=p115_before, p115_after=_p115_request_count(self.p115_client))
        except (sqlite3.OperationalError, RunnerLeaseLost):
            raise
        except Exception as exc:
            LOG.exception("Task stage failed task_id=%s stage=%s", task.id, task.current_stage.value)
            error_summary = str(exc) or exc.__class__.__name__
            if self._settle_requested_termination(
                task,
                error_type="stage_exception",
                error_summary=error_summary,
                error_detail=repr(exc),
            ):
                return True
            self._record_claimed_event(
                task,
                task.current_stage,
                TaskStatus.FAILED,
                error_summary,
                error_type="stage_exception",
                error_summary=error_summary,
                error_detail=repr(exc),
                clear_claim=True,
            )
        return True

    def _settle_requested_termination(
        self,
        task: TaskSnapshot,
        *,
        error_type: str = "",
        error_summary: str = "",
        error_detail: str = "",
    ) -> bool:
        settled = self.store.settle_requested_termination(
            task.id,
            self.worker_id,
            task.claim_token,
            error_type=error_type,
            error_summary=error_summary,
            error_detail=error_detail,
            now=self.now(),
        )
        return settled is not None

    def _finish_released_termination(self, task: TaskSnapshot | None) -> None:
        if task is None or not task.metadata.get("termination_requested_at"):
            return
        actor = str(task.metadata.get("termination_requested_by") or "Web")
        self.store.request_task_termination(task.id, actor, now=self.now())

    def _defer_for_p115_risk_cooldown(self, task: TaskSnapshot) -> bool:
        self._refresh_p115_risk_cooldown()
        now = self.now()
        if task.current_stage not in _GLOBAL_115_LOCK_STAGES or now >= self._p115_risk_cooldown_until:
            return False
        message = "115 风控冷却中，暂停 115/CMS 阶段自动执行"
        released = self._record_claimed_event(
            task,
            task.current_stage,
            TaskStatus.RUNNING,
            message,
            metadata_patch={
                "p115_risk_cooldown_until": self._p115_risk_cooldown_until,
                "_lock_key": "",
                "_lock_waiting": False,
                "_lock_owner_task_id": "",
            },
            next_run_at=self._p115_risk_cooldown_until,
            error_type="p115_risk_cooldown",
            error_summary=message,
            clear_claim=True,
        )
        self._finish_released_termination(released)
        return True

    def _record_claimed_event(
        self,
        task: TaskSnapshot,
        stage: TaskStage,
        status: TaskStatus,
        message: str,
        **kwargs,
    ) -> TaskSnapshot | None:
        recorded = self.store.record_event(
            task.id,
            stage,
            status,
            message,
            expected_stage=task.current_stage,
            expected_status=TaskStatus.RUNNING,
            expected_claimed_by=self.worker_id,
            expected_claimed_at=task.claimed_at,
            expected_claim_token=task.claim_token,
            expected_updated_at=task.updated_at,
            **kwargs,
        )
        if recorded is None:
            LOG.warning(
                "Discarded stale task result task_id=%s stage=%s worker_id=%s",
                task.id,
                task.current_stage.value,
                self.worker_id,
            )
            self._flag_claim_lost_if_renewal_failed(task)
        return recorded

    def _flag_claim_lost_if_renewal_failed(self, task: TaskSnapshot) -> None:
        """Backstop: when a stage result was discarded and renewal had failed,
        make sure the task is flagged needs-action so it is not auto-reclaimed
        and re-run (external side effects may already have happened). Idempotent
        and safe against foreign claims."""
        with self._active_claim_lock:
            renewal_failed = self._active_claim_renewal_failed
        if not renewal_failed:
            return
        try:
            flagged = self.store.flag_claim_lost(
                task.id,
                self.worker_id,
                task.claim_token,
                now=self.now(),
            )
        except Exception:
            LOG.debug("Failed to flag lost claim task_id=%s", task.id, exc_info=True)
            return
        if flagged is not None:
            LOG.warning(
                "Task claim lost for task_id=%s stage=%s: marked needs-action after discarded result",
                task.id,
                task.current_stage.value,
            )

    def _prepare_lock(self, task: TaskSnapshot) -> TaskSnapshot | None:
        lock_metadata = _lock_metadata_for_task(task)
        if not lock_metadata:
            return task
        lock_key = str(lock_metadata.get("_lock_key") or "")
        wait_message = f"等待资源锁: {lock_metadata.get('_lock_reason', '')}"

        def conflicts_with_holder(holder: TaskSnapshot) -> bool:
            # 只按 holder 的当前阶段推导它占的是哪把锁。metadata 里的 _lock_key 可能是旧
            # 版本写的（锁的划分变过），信它会让一个 organizing 任务继续占住 115 锁。
            return str(_lock_metadata_for_task(holder).get("_lock_key") or "") == lock_key

        result = self.store.claim_task_lock(
            task.id,
            lock_metadata,
            conflicts_with_holder,
            expected_stage=task.current_stage,
            expected_claimed_by=self.worker_id,
            expected_claimed_at=task.claimed_at,
            expected_claim_token=task.claim_token,
            expected_updated_at=task.updated_at,
            wait_message=wait_message,
            next_run_at=self.now() + self.interval_seconds,
            # 与领任务用同一个心跳窗口：容器重启后旧容器的 claim 会滞留，窗口不一致
            # 会让一道死掉的 claim 把整队锁住 6 小时（默认值是 21600）。
            stale_after_seconds=self.claim_stale_after_seconds,
            now=self.now(),
        )
        if result.stale:
            LOG.warning(
                "Discarded stale task lock preparation task_id=%s stage=%s worker_id=%s",
                task.id,
                task.current_stage.value,
                self.worker_id,
            )
            return None
        if result.holder:
            self._finish_released_termination(result.task)
            return None
        return result.task

    def _apply_result(
        self,
        task: TaskSnapshot,
        result: StageResult,
        *,
        p115_before: int | None = None,
        p115_after: int | None = None,
    ) -> None:
        now = self.now()
        timing_metadata = _stage_timing_metadata(task, now)
        p115_metadata = _p115_request_metadata(task, p115_before, p115_after)
        observability_metadata = {
            "stage_elapsed_seconds_by_stage": _metric_by_stage(
                task.metadata.get("stage_elapsed_seconds_by_stage"),
                task.current_stage,
                timing_metadata["stage_elapsed_seconds"],
            )
        }
        if "p115_stage_request_count" in p115_metadata:
            observability_metadata["p115_request_counts_by_stage"] = _metric_by_stage(
                task.metadata.get("p115_request_counts_by_stage"),
                task.current_stage,
                p115_metadata["p115_stage_request_count"],
            )
        if result.outcome == StageOutcome.COMPLETE:
            metadata_delete_keys = _DEFER_METADATA_KEYS
            if task.current_stage == TaskStage.CLEANED and task.metadata.get("quality_repair_queued"):
                metadata_delete_keys += QUALITY_REPAIR_METADATA_KEYS
            committed = self.store.commit_claimed_result(
                task,
                self.worker_id,
                replace(
                    result,
                    metadata=_without_defer_metadata(
                        result.metadata | timing_metadata | p115_metadata | observability_metadata
                    ),
                ),
                next_stage=next_stage_after_success(
                    task.current_stage,
                    effective_task_strm_mode(task),
                ),
                next_run_at=now,
                metadata_delete_keys=metadata_delete_keys,
            )
            if committed is None:
                LOG.warning("Discarded stale task result task_id=%s", task.id)
                self._flag_claim_lost_if_renewal_failed(task)
                return
            return
        if result.outcome == StageOutcome.DEFER:
            defer_count = _defer_count(task.metadata, task.current_stage.value, result.message)
            metadata_patch = {
                **result.metadata,
                **timing_metadata,
                **p115_metadata,
                **observability_metadata,
                "_defer_stage": task.current_stage.value,
                "_defer_message": result.message,
                "_defer_count": defer_count,
            }
            max_defer_count = _STAGE_MAX_DEFER_COUNT.get(task.current_stage)
            quality_repair_deadline = None
            if task.metadata.get("quality_repair_queued") and task.current_stage in _QUALITY_REPAIR_WAIT_STAGES:
                try:
                    quality_repair_deadline = float(task.metadata.get("quality_repair_deadline_at") or 0)
                except (TypeError, ValueError):
                    quality_repair_deadline = 0
                if quality_repair_deadline <= 0:
                    quality_repair_deadline = now + QUALITY_REPAIR_WAIT_SECONDS
                    metadata_patch["quality_repair_deadline_at"] = quality_repair_deadline
            if (
                task.current_stage == TaskStage.ORGANIZING
                and result.message in _ORGANIZING_TIMEOUT_MESSAGES
                and defer_count >= _ORGANIZING_MAX_DEFER_COUNT
            ):
                metadata_patch.update(
                    {
                        "retry_from_stage": task.current_stage.value,
                        "retry_stage": TaskStage.ORGANIZING.value,
                        "_lock_key": "",
                        "_lock_waiting": False,
                        "_lock_owner_task_id": "",
                    }
                )
                self._record_claimed_event(
                    task,
                    TaskStage.NEEDS_ACTION,
                    TaskStatus.NEEDS_ACTION,
                    "CMS 整理等待超时，请人工检查分享内容或稍后重试",
                    metadata_patch=_without_defer_metadata(metadata_patch),
                    metadata_delete_keys=_DEFER_METADATA_KEYS,
                    error_type="organizing_timeout",
                    error_summary="CMS 整理等待超时，请人工检查分享内容或稍后重试",
                    clear_claim=True,
                )
                return
            quality_repair_timed_out = (
                quality_repair_deadline is not None
                and quality_repair_deadline > 0
                and now >= quality_repair_deadline
            )
            normal_wait_timed_out = (
                quality_repair_deadline is None
                and max_defer_count is not None
                and defer_count >= max_defer_count
            )
            if quality_repair_timed_out or normal_wait_timed_out:
                error_summary = f"{result.message} 等待超时，请人工检查后重试"
                metadata_patch.update(
                    {
                        "retry_from_stage": task.current_stage.value,
                        "retry_stage": task.current_stage.value,
                        "_lock_key": "",
                        "_lock_waiting": False,
                        "_lock_owner_task_id": "",
                    }
                )
                self._record_claimed_event(
                    task,
                    TaskStage.NEEDS_ACTION,
                    TaskStatus.NEEDS_ACTION,
                    error_summary,
                    metadata_patch=_without_defer_metadata(metadata_patch),
                    metadata_delete_keys=_DEFER_METADATA_KEYS,
                    error_type="stage_wait_timeout",
                    error_summary=error_summary,
                    clear_claim=True,
                )
                return
            self._record_claimed_event(
                task,
                task.current_stage,
                TaskStatus.RUNNING,
                result.message,
                metadata_patch=metadata_patch,
                next_run_at=now + _defer_delay(result.delay_seconds, defer_count),
                clear_claim=True,
            )
            return
        if result.outcome == StageOutcome.NEEDS_ACTION:
            metadata_patch = _without_defer_metadata(
                result.metadata | timing_metadata | p115_metadata | observability_metadata
            )
            needs_action_stage = task.current_stage
            if task.current_stage == TaskStage.ORGANIZING:
                metadata_patch = {
                    **metadata_patch,
                    "retry_from_stage": task.current_stage.value,
                    "retry_stage": task.current_stage.value,
                }
                needs_action_stage = TaskStage.NEEDS_ACTION
            self._record_claimed_event(
                task,
                needs_action_stage,
                TaskStatus.NEEDS_ACTION,
                result.message,
                metadata_patch=metadata_patch,
                metadata_delete_keys=_DEFER_METADATA_KEYS,
                error_type=result.error_type or "needs_action",
                error_summary=result.message,
                error_detail=result.error_detail,
                clear_claim=True,
            )
            return
        self._record_claimed_event(
            task,
            task.current_stage,
            TaskStatus.FAILED,
            result.message,
            metadata_patch=_without_defer_metadata(result.metadata | timing_metadata | p115_metadata | observability_metadata),
            metadata_delete_keys=_DEFER_METADATA_KEYS,
            error_type=result.error_type or "stage_failed",
            error_summary=result.message,
            error_detail=result.error_detail,
            increment_retry=True,
            clear_claim=True,
        )

    def _invalidate_share(self, facts: dict) -> int:
        from .media.strm import remove_invalid_share_strms

        path = Path(str(facts.get("dest_path") or ""))
        config = getattr(self.workflow, "move_config", None)
        roots = [Path(p).expanduser().absolute() for p in (getattr(config, "library_roots", {}) or {}).values()]
        resolved = path.resolve()
        if not path.is_absolute() or ".." in path.parts or resolved in {p.resolve() for p in roots}:
            raise ValueError("无有效媒体库子目录，未删除 STRM")
        for root in roots:
            if not resolved.is_relative_to(root.resolve()):
                continue
            # Accept the spelling of the configured root or its canonical path;
            # never follow a symlink in the untrusted components below it.
            base = next((p for p in (root, root.resolve()) if path.is_relative_to(p)), None)
            if base is None:
                continue
            current = path
            while current != base:
                if current.is_symlink():
                    raise ValueError("媒体目录包含符号链接，未删除 STRM")
                current = current.parent
            removed = remove_invalid_share_strms(path, facts)
            if removed:
                try:
                    path.rmdir()  # Only an empty strict child; keep unrelated contents.
                except OSError as exc:
                    if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
            return removed
        raise ValueError("目标不在配置的媒体库子目录内，未删除 STRM")

    @staticmethod
    def _matches_observation(facts: dict, payload: dict) -> bool:
        return bool(facts.get("own_share_code") and facts.get("own_share_receive_code")) and all(
            facts.get(key) == payload.get(key) for key in ("own_share_code", "own_share_receive_code")
        ) and payload.get("observed_state") == "unavailable"

    def _command_run_at(self, command: dict, current: TaskSnapshot | None) -> float:
        """命令落地后任务的 next_run_at。自动路径（巡检/自动修复）不得把已有排期提前。

        人工动作（Web / TG / AI助手）视为明确意图，仍按 0 = 立即执行。
        """
        actor = str(command.get("actor") or "").strip()
        if current is None or actor not in AUTOMATIC_COMMAND_ACTORS:
            return 0.0
        return automatic_schedule_floor(current.next_run_at, self.now())

    def _run_command(self, command: dict) -> bool:
        command_id = int(command["id"])
        token = str(command.get("claim_token") or "")
        def transaction():
            return self.store.command_transaction(command_id, token, self.worker_id, now=self.now())

        def complete(result: dict) -> None:
            if not self.store.complete_command(command_id, token, result=result, now=self.now()):
                raise RuntimeError("command claim expired before commit")

        try:
            with transaction() as claimed:
                if claimed is None:
                    return False
                task_id = int(claimed["task_id"])
                current = self.store.find_task(task_id)
                if current is None or current.archived_at or (current.claimed_by and claimed["command_type"] != "terminate"):
                    complete({"applied": False, "reason": "task_unavailable"})
                    return True
                if claimed["command_type"] != "invalidate_share":
                    self._apply_database_command(claimed, current)
                    complete({"applied": True})
                    return True
                facts = self.store.workflow_facts(task_id)
                payload = json.loads(claimed["payload_json"])
                if not self._matches_observation(facts, payload):
                    complete({"applied": False, "reason": "obsolete_observation"})
                    return True
                if not self.store.start_command_effect(command_id, token):
                    return False
            # The effect marker is durable. If the process dies here, a new runner
            # records an uncertain outcome rather than repeating filesystem work.
            removed = self._invalidate_share(facts)
            with transaction() as claimed:
                if claimed is None:
                    return False
                latest = self.store.workflow_facts(task_id)
                if not self._matches_observation(latest, payload) or latest.get("dest_path") != facts.get("dest_path"):
                    complete({"applied": False, "reason": "obsolete_observation", "removed": removed})
                    return True
                message = "115 自有分享已失效"
                if removed:
                    self.store.mark_invalid_share_cleaned(task_id, message)
                self.store.record_event(task_id, TaskStage.NEEDS_ACTION, TaskStatus.NEEDS_ACTION, message,
                                        error_type="invalid_share", error_summary=message, clear_claim=True, next_run_at=-1)
                complete({"applied": True, "removed": removed})
        except (RunnerLeaseLost, sqlite3.OperationalError):
            raise
        except Exception as exc:
            self.store.fail_command(command_id, token, str(exc), now=self.now())
        return True

    def _apply_database_command(self, command: dict, current: TaskSnapshot) -> None:
        task_id = int(command["task_id"])
        command_type = str(command["command_type"])
        run_at = self._command_run_at(command, current)
        payload = {}
        raw_payload = command.get("payload_json") or command.get("payload") or {}
        if isinstance(raw_payload, str):
            try:
                payload = json.loads(raw_payload)
            except json.JSONDecodeError:
                payload = {}
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        extra_patch = None
        extra_delete: tuple[str, ...] = ()
        if command_type == "retry":
            stage_name = str(payload.get("target_stage") or "")
            stage = TaskStage(stage_name) if stage_name else None
            self.store.enqueue_task(
                task_id,
                stage,
                message=str(payload.get("message") or "等待执行"),
                next_run_at=run_at,
                metadata_patch=extra_patch,
                metadata_delete_keys=extra_delete,
            )
        elif command_type == "reprocess":
            self.store.reprocess_task(task_id, message=str(payload.get("message") or "从头重跑已入队"), next_run_at=run_at)
        elif command_type == "terminate":
            self.store.request_task_termination(task_id, str(command.get("actor") or "command"))
        elif command_type in {"emby_check", "restore", "resume_organizing"}:
            stage_name = str(payload.get("target_stage") or "")
            stage = {
                "emby_check": TaskStage.EMBY_CONFIRMED,
                "restore": TaskStage.EMBY_CONFIRMED,
                "resume_organizing": TaskStage.ORGANIZING,
            }[command_type]
            if stage_name:
                stage = TaskStage(stage_name)
            if command_type == "restore" and current is not None:
                extra_patch = {
                    "retry_from_stage": current.current_stage.value,
                    "retry_stage": stage.value,
                }
            self.store.enqueue_task(
                task_id,
                stage,
                message=str(payload.get("message") or "等待执行"),
                next_run_at=run_at,
                metadata_patch=extra_patch,
                metadata_delete_keys=extra_delete,
            )
        elif command_type == "repair_move":
            self.store.enqueue_task(task_id, TaskStage.STRM_READY, next_run_at=run_at)
        elif command_type == "quality_repair":
            action = str(payload.get("action") or "")
            message = str(payload.get("message") or "自动巡检已排队")
            if action == "reprocess":
                self.store.reprocess_task(
                    task_id,
                    message=message,
                    next_run_at=run_at,
                    metadata_patch={"quality_repair_queued": True},
                )
            elif action == "requeue":
                stage_name = str(payload.get("target_stage") or "")
                stage = TaskStage(stage_name) if stage_name else None
                attempts = 0
                if current is not None:
                    try:
                        attempts = int(current.metadata.get("quality_auto_recheck_count") or 0)
                    except (TypeError, ValueError):
                        attempts = 0
                now = self.now()
                self.store.enqueue_task(
                    task_id,
                    stage,
                    message=message,
                    next_run_at=run_at,
                    metadata_patch={
                        "quality_auto_recheck_count": attempts + 1,
                        "quality_auto_recheck_last_at": now,
                        "quality_auto_recheck_next_at": now + 6 * 60 * 60,
                        "quality_auto_recheck_target_stage": stage.value if stage else "",
                        "quality_repair_action": "requeue",
                        "quality_rule_id": str(payload.get("rule_id") or "auto_recheck"),
                    },
                )
            elif action == "restore":
                from_stage = current.current_stage.value if current is not None else TaskStage.CLEANED.value
                self.store.enqueue_task(
                    task_id,
                    TaskStage.MOVED,
                    message=message,
                    next_run_at=run_at,
                    metadata_patch={
                        "retry_from_stage": from_stage,
                        "retry_stage": TaskStage.MOVED.value,
                        "quality_repair_queued": True,
                        "quality_repair_action": "restore",
                    },
                )
        else:
            raise ValueError("unsupported command")

    def start(self) -> threading.Thread:
        if self._thread and self._thread.is_alive():
            return self._thread
        acquire = getattr(self.store, "acquire_runner_lease", None)
        if callable(acquire):
            token = acquire(self.worker_id, now=self.now())
            if not token:
                raise RuntimeError("another TaskRunner already holds the runner lease")
            self._runner_lease_token = str(token)
        self._stop.clear()
        self._worker_done.clear()
        self._last_heartbeat_at = 0.0
        self._thread = threading.Thread(target=self.run_forever, daemon=True)
        self._thread.start()
        self._heartbeat_thread = threading.Thread(target=self._run_heartbeat, daemon=True)
        self._heartbeat_thread.start()
        return self._thread

    def stop(self, join_timeout: float = 5) -> None:
        self._stop.set()
        deadline = time.monotonic() + max(0.0, float(join_timeout))
        for thread in (self._thread, self._heartbeat_thread):
            if thread and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    def run_forever(self) -> None:
        try:
            self._run_loop()
        finally:
            self._worker_done.set()
            token = self._runner_lease_token
            if token:
                self.store.release_runner_lease(self.worker_id, token)

    def _run_loop(self) -> None:
        failure_count = 0
        while not self._stop.is_set():
            try:
                did_work = self.run_once()
            except Exception as exc:
                failure_count += 1
                LOG.exception("Task runner infrastructure failure")
                self._safe_runtime_state("task_runner", "error")
                self._safe_runtime_state("task_runner_last_error", str(exc)[:300])
                self._stop.wait(min(30.0, self.interval_seconds * (2 ** min(failure_count, 5))))
                continue
            failure_count = 0
            self._safe_runtime_state("task_runner", "running")
            if not did_work:
                self._stop.wait(self.interval_seconds)
        self._safe_runtime_state("task_runner", "stopped")
