from __future__ import annotations

from typing import Any

from .models import TaskSnapshot, TaskStage, TaskStatus
from .task_store import TaskStore


def _text(value: Any) -> str:
    return str(value or "").strip()


def _optional_strm_mode(value: Any) -> str | None:
    normalized = str(value).strip() if value is not None else ""
    return normalized or None


def _legacy_strm_mode(value: Any) -> str | None:
    normalized = str(value).strip().lower() if value is not None else ""
    return {"self_share_sync": "shared", "direct": "direct"}.get(normalized)


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    share_code = _text(row.get("share_code"))
    receive_code = _text(row.get("receive_code"))
    url = _text(row.get("url"))
    return share_code, receive_code, url


def _metadata(row: dict[str, Any], extra: dict[str, Any]) -> dict[str, str]:
    title = _text(extra.get("title") or row.get("title") or row.get("own_share_file_name"))
    tmdb_id = _text(extra.get("tmdb_id") or row.get("tmdb_id"))
    category = _text(
        extra.get("category")
        or row.get("category_final")
        or row.get("category_choice")
        or row.get("category")
    )
    return {"title": title, "tmdb_id": tmdb_id, "category": category}


def _runtime_metadata(row: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "own_share_file_id",
        "own_share_file_name",
        "share_alias_name",
        "share_alias_level",
        "own_share_code",
        "own_share_receive_code",
        "own_share_url",
        "share_sync_status",
        "share_validation_status",
        "share_validation_error",
        "share_created_at",
        "share_review_status",
        "share_review_checks",
        "share_review_last_at",
        "share_review_next_at",
        "share_review_error",
        "source_path",
        "dest_path",
        "category_final",
        "move_status",
        "move_error",
        "emby_status",
        "emby_item_id",
        "emby_title",
        "emby_path",
        "emby_parent",
        "cleanup_status",
        "cleanup_file_id",
        "cleanup_error",
    )
    metadata = {key: row.get(key) for key in keys if row.get(key) not in (None, "")}
    metadata.update(
        {
            str(key): value
            for key, value in extra.items()
            if key != "strm_mode" and value not in (None, "")
        }
    )
    return metadata


def ensure_task_for_link(
    task_store: TaskStore | None,
    share_code: str,
    receive_code: str,
    url: str,
    *,
    strm_mode: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> TaskSnapshot | None:
    if task_store is None:
        return None
    if strm_mode is None and metadata:
        strm_mode = metadata.get("strm_mode")
    strm_mode = _optional_strm_mode(strm_mode)
    task = task_store.upsert_task(_text(share_code), _text(receive_code), _text(url), strm_mode=strm_mode)
    if not task_store.list_events(task.id):
        task = task_store.record_event(task.id, TaskStage.RECEIVED, TaskStatus.PENDING, "收到链接")
    return task


def reset_self_share_submission_for_reprocess(submission_store: Any | None, task: Any) -> bool:
    """Clear persisted self-share output before a task is executed from RECEIVED."""
    if submission_store is None or not hasattr(submission_store, "reset_self_share_for_update"):
        return False
    metadata = getattr(task, "metadata", {}) or {}
    submission_id = getattr(task, "submission_id", None) or metadata.get("submission_id")
    row = None
    if hasattr(submission_store, "row_for_task"):
        row = submission_store.row_for_task(task)
    elif submission_id not in (None, "") and hasattr(submission_store, "find_by_id"):
        try:
            row = submission_store.find_by_id(int(submission_id))
        except (TypeError, ValueError):
            row = None
    if not row and hasattr(submission_store, "find_by_key") and _text(getattr(task, "share_code", "")):
        try:
            row = submission_store.find_by_key(task)
        except (AttributeError, TypeError, ValueError):
            row = None
    if not row:
        return False
    workflow_mode = _text(row.get("workflow_mode")).lower()
    self_share_state = workflow_mode == "self_share_sync" or any(
        _text(row.get(key))
        for key in (
            "own_share_file_id",
            "own_share_file_name",
            "own_share_code",
            "own_share_url",
            "share_sync_status",
            "share_alias_name",
            "share_validation_status",
        )
    )
    if not self_share_state:
        return False
    try:
        return bool(submission_store.reset_self_share_for_update(int(row["id"])))
    except (KeyError, TypeError, ValueError):
        return False


def record_submission_event(
    task_store: TaskStore | None,
    row: dict[str, Any],
    stage: TaskStage,
    status: TaskStatus,
    message: str,
    **metadata: Any,
) -> TaskSnapshot | None:
    if task_store is None:
        return None
    share_code, receive_code, url = _row_key(row)
    if not share_code:
        return None
    strm_mode = _optional_strm_mode(metadata.get("strm_mode"))
    if strm_mode is None:
        strm_mode = _optional_strm_mode(row.get("strm_mode"))
    if strm_mode is None:
        strm_mode = _legacy_strm_mode(row.get("workflow_mode"))
    task = task_store.upsert_task(share_code, receive_code, url, strm_mode=strm_mode)
    error_type = _text(metadata.get("error_type"))
    error_summary = _text(metadata.get("error_summary"))
    error_detail = _text(metadata.get("error_detail"))
    meta = _metadata(row, metadata)
    return task_store.record_event(
        task.id,
        stage,
        status,
        message,
        title=meta["title"] or None,
        tmdb_id=meta["tmdb_id"] or None,
        category=meta["category"] or None,
        error_type=error_type,
        error_summary=error_summary,
        error_detail=error_detail,
        deduplicate=True,
        submission_id=int(row["id"]) if row.get("id") not in (None, "") else None,
        metadata_patch=_runtime_metadata(row, metadata),
    )


def record_failure(
    task_store: TaskStore | None,
    row_or_key: dict[str, Any],
    stage: TaskStage,
    error_summary: str,
    error_type: str = "",
    error_detail: str = "",
) -> TaskSnapshot | None:
    return record_submission_event(
        task_store,
        row_or_key,
        stage,
        TaskStatus.FAILED,
        error_summary,
        error_type=error_type,
        error_summary=error_summary,
        error_detail=error_detail,
    )


def sync_task_from_submission(
    task_store: TaskStore | None,
    row: dict[str, Any],
    message: str = "同步现有任务状态",
) -> TaskSnapshot | None:
    if task_store is None:
        return None
    cleanup_status = _text(row.get("cleanup_status")).lower()
    emby_status = _text(row.get("emby_status")).lower()
    move_status = _text(row.get("move_status")).lower()
    share_sync_status = _text(row.get("share_sync_status")).lower()
    share_validation_status = _text(row.get("share_validation_status")).lower()
    share_alias_name = _text(row.get("share_alias_name"))
    own_share_code = _text(row.get("own_share_code"))
    status = _text(row.get("status")).lower()

    if cleanup_status in {"deleted", "skipped"} and move_status == "moved" and emby_status == "confirmed":
        return record_submission_event(task_store, row, TaskStage.CLEANED, TaskStatus.SUCCEEDED, message)
    if emby_status == "confirmed":
        return record_submission_event(task_store, row, TaskStage.EMBY_CONFIRMED, TaskStatus.SUCCEEDED, message)
    if emby_status == "timeout":
        return record_submission_event(
            task_store,
            row,
            TaskStage.EMBY_CONFIRMED,
            TaskStatus.FAILED,
            message,
            error_summary="Emby 确认超时",
        )
    if emby_status == "disabled":
        return record_submission_event(
            task_store,
            row,
            TaskStage.EMBY_CONFIRMED,
            TaskStatus.NEEDS_ACTION,
            message,
            error_summary="Emby 确认未启用",
        )
    if move_status == "moved":
        return record_submission_event(task_store, row, TaskStage.MOVED, TaskStatus.SUCCEEDED, message)
    if move_status in {"error", "failed"}:
        return record_submission_event(
            task_store,
            row,
            TaskStage.MOVED,
            TaskStatus.FAILED,
            message,
            error_summary=_text(row.get("move_error")) or "STRM 移动失败",
        )
    if share_sync_status in {"submitted", "restore_submitted"}:
        return record_submission_event(task_store, row, TaskStage.SHARE_SYNC_SUBMITTED, TaskStatus.RUNNING, message)
    if share_validation_status == "invalid":
        return record_submission_event(
            task_store,
            row,
            TaskStage.SHARE_VALIDATED,
            TaskStatus.NEEDS_ACTION,
            message,
            error_summary=_text(row.get("share_validation_error")) or "115 自有分享不可用",
        )
    if share_validation_status in {"valid", "warning"}:
        return record_submission_event(task_store, row, TaskStage.SHARE_VALIDATED, TaskStatus.SUCCEEDED, message)
    if own_share_code:
        return record_submission_event(task_store, row, TaskStage.OWN_SHARE_CREATED, TaskStatus.SUCCEEDED, message)
    if share_alias_name:
        return record_submission_event(task_store, row, TaskStage.SHARE_ALIAS_PREPARED, TaskStatus.SUCCEEDED, message)
    if status in {"submitted", "pending", "unknown", "done", "success", "completed"}:
        return record_submission_event(task_store, row, TaskStage.CMS_SUBMITTED, TaskStatus.RUNNING, message)
    if status in {"failed", "error"}:
        return record_submission_event(
            task_store,
            row,
            TaskStage.CMS_SUBMITTED,
            TaskStatus.FAILED,
            message,
            error_summary=_text(row.get("last_error")) or "CMS 任务失败",
        )
    return record_submission_event(task_store, row, TaskStage.RECEIVED, TaskStatus.PENDING, message)
