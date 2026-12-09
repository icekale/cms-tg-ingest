#!/usr/bin/env python3
"""Telegram-to-CMS bridge for 115 share links."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import weakref
import inspect
from dataclasses import dataclass
from pathlib import Path
from contextlib import contextmanager
from typing import Any

from app.clients.cms import CmsClient
from app.cms_cloud_index import CmsCloudDataIndex
from app.clients.emby import EmbyClient
from app.clients.http import FormHttp, HttpJson, HttpRequestError, load_cookie_value
from app.telegram_rich import RichDocument, bold, details, divider, document, heading, italic, paragraph, table
from app.clients.hdhive import HdhiveProxyClient, HdhiveProxyError
from app.clients.p115 import (
    CMS_PARENT_CID_CATEGORY_MAP,
    P115RiskControlError,
    P115ShareUnavailableError,
    P115WebClient,
    category_for_115_parent_id,
    infer_category_from_115_item,
    infer_category_from_115_path,
    p115_file_id,
    p115_file_name,
    p115_is_folder,
    p115_parent_id,
    p115_residue_file_id,
    p115_residue_parent_id,
    select_organized_115_folder,
    select_recent_tmdb_115_folder,
    select_source_residue_115_files,
)
from app.backup import BackupScheduler, start_backup_loop
from app.database import Database
from app.background_jobs import BackgroundJobCoordinator
from app.cms_updater import CmsVersionChecker, start_cms_version_check_loop
from app.logging_system import LogHub, configure_logging
from app.integration_credentials import IntegrationCredentials

from app.config import (
    Config,
    DEFAULT_OWN_SHARE_RECEIVE_CODE,
    MoveConfig,
    MovePlan,
    SelfShareConfig,
    default_library_roots,
    env_float,
    is_relative_to,
    is_under_any_root,
    parse_bool_env,
    parse_library_map,
    parse_parent_cid_category_map,
    safe_resolve,
    split_env_list,
)

from app.media.classify import (
    ASIAN_MOVIE_COUNTRY_MARKERS,
    ASIAN_MOVIE_LANGUAGE_MARKERS,
    CATEGORY_ALIASES,
    CHINESE_COUNTRY_MARKERS,
    CHINESE_LANGUAGE_MARKERS,
    INDIAN_MOVIE_MARKERS,
    TmdbApiResolver,
    TmdbWebResolver,
    apply_tmdb_hint_resolution,
    apply_tmdb_search_resolution,
    candidate_tokens,
    clean_share_title,
    expected_task_tmdb_id,
    extract_primary_chinese_title,
    extract_tmdb_default_language,
    extract_tmdb_id_from_name,
    extract_tmdb_page_title,
    extract_tmdb_search_query,
    extract_year_from_name,
    final_category_for_move,
    has_indian_movie_hint,
    infer_region_category,
    is_recognition_uncertain,
    item_tmdb_id,
    language_matches,
    map_category_label,
    media_type_for_category,
    normalized_tmdb_language,
    normalize_tmdb_hint_name,
    parse_recognition_json,
    tmdb_match_score,
    user_movie_category_bucket,
)
from app.media.sources import parse_media_sources
from app.hdhive import HdhiveSelectionError, HdhiveSessionStore, HdhiveWorkflow
from app.hdhive_cards import TmdbDetailCache, build_hdhive_unlock_card, format_hdhive_subscription_completed
from app.hdhive_subscription_store import HdhiveSubscriptionStore
from app.hdhive_subscriptions import (
    HdhiveSubscriptionScheduler,
    HdhiveSubscriptionService,
    extract_hdhive_tv_urls,
    format_subscription_check_message,
)
from app.series_rules import parse_episode_filter

from app.media.strm import (
    category_for_self_share_row,
    category_from_existing_library_folder,
    category_from_existing_library_match,
    cleanup_direct_strm_for_organized_folder,
    cleanup_pending_self_share_sources,
    destination_for_category,
    execute_strm_move,
    find_recent_library_strm_source_dir,
    find_self_share_strm_source_dir,
    find_strm_source_dir,
    has_strm_file,
    is_directory_stable,
    library_category_for_path,
    library_media_root_for_path,
    merge_self_share_strm_folder,
    move_config_for_workflow_source,
    newest_mtime,
    plan_strm_move,
    prepare_self_share_move_inputs,
    reconcile_self_share_move,
    remove_direct_strm_files,
    enqueue_missing_self_share_restores,
    enqueue_stranded_self_share_repairs,
    restore_missing_self_share_library_folder,
    restore_missing_self_share_library_folders,
    select_move_source_for_workflow,
    validate_self_share_strm_destination,
    validate_self_share_strm_source,
)

from app.models import TaskStage, TaskStatus
from app.quality import format_task_quality_report, scan_task_quality
from app.quality_automation import (
    QualityAutomation,
    QualityRunSummary,
    load_quality_notify_state,
    open_manual_task_ids,
    save_quality_notify_state,
    should_notify_quality_run,
)
from app.task_bridge import (
    ensure_task_for_link,
    record_failure,
    record_submission_event,
    sync_task_from_submission,
)
from app.task_engine import decide_retry, stage_display_name
from app.task_actions import apply_task_action
from app.task_health import format_taskstore_health
from app.self_share_health import start_invalid_self_share_probe_loop
from app.telegram_ui import (
    clear_history_keyboard,
    format_counts,
    format_failure_summary,
    format_history,
    format_library_summary,
    format_metrics,
    format_quality_report,
    format_status,
    format_taskstore_history,
    format_taskstore_status,
    task_display_blocked_values,
    row_display_blocked_values,
    task_display_title,
    display_status,
    format_hdhive_candidate_label,
    format_hdhive_candidates,
    format_hdhive_unlock_result,
    hdhive_candidate_keyboard,
    hdhive_confirmation_keyboard,
    hdhive_resource_keyboard,
    format_hdhive_subscriptions,
    hdhive_subscriptions_keyboard,
    menu_keyboard,
    quality_issue_for_row,
    quality_issue_rows,
    quality_keyboard,
    format_quality_scan_summary,
    quality_manual_keyboard,
    safe_telegram_text,
    task_action_keyboard,
    truncate_text,
)
from app.task_runner import StageResult, TaskRunner, new_worker_id
from app.task_store import TaskStore, WorkflowRowAdapter, reprocess_delete_keys_for
from app import assistant
from app.assistant import AUTO_DIAGNOSIS_QUESTION, DIAGNOSIS_META_KEY
from app.web import start_web_server
from app.web_api import (
    CMS_DIRECT_STRM_GUARD_MARKER,
    CMS_OS_STRM_GUARD_MARKER,
    CMS_STRM_GUARD_MARKER,
    check_cms_direct_strm_guard,
    check_cms_os_strm_guard,
    check_cms_strm_guard,
    quality_items,
)
from app.workflows.direct import DirectTaskWorkflow, ModeRoutingWorkflow, SourceShareTaskWorkflow
from app.workflows.self_share import (
    BridgeSelfShareTaskWorkflow,
    SelfShareWorkflow,
    apply_openai_category_fallback,
    category_keyboard,
    cleanup_own_share_source,
    cleanup_self_share_source_residue,
    emby_parent_label,
    enrich_recognition_from_self_share_folder,
    find_emby_match,
    format_task_label,
    has_authoritative_category,
    is_115_receive_restricted_error,
    is_move_plan_retryable,
    journaled_delete_file,
    match_emby_item,
    resolve_category_with_fallbacks,
    resolve_self_share_recognition_before_prepare,
    send_emby_confirmed,
    send_move_result,
    should_attempt_strm_move,
    should_defer_for_probing,
    source_delete_parent_id,
)

LINK_RE = re.compile(r"https?://(?:www\.)?(?:115cdn|115|anxia)\.com/s/[^\s<>'\"]+", re.I)
_EXPLICIT_SERIES_UPDATE_RE = re.compile(
    r"^追更(?:\s*#(?P<task_id>\d+))?(?:\s*[：:])?\s*(?P<payload>.*)$",
    re.DOTALL,
)
_TARGETED_SERIES_UPDATE_RE = re.compile(
    r"^追更\s+#(?P<task_id>\d+)\s+(?P<link>https?://(?:www\.)?(?:115cdn|115|anxia)\.com/s/[^\s<>'\"]+)\s*$",
    re.I,
)
TRAILING_PUNCT = ".,;)。），]】》>"
LOG = logging.getLogger("cms-tg-ingest")
_SERIES_UPDATE_LOCKS_GUARD = threading.Lock()
_SERIES_UPDATE_LOCKS: weakref.WeakValueDictionary[tuple[str, str, str], threading.Lock] = (
    weakref.WeakValueDictionary()
)
LAST_TELEGRAM_TRANSIENT_ERROR_AT: str | None = None
# HDHive 集数过滤的挂起状态：Telegram 轮询线程与 HDHive 订阅调度线程可能
# 同时读写，用专用锁避免丢失更新或并发误吞。
_HDHIVE_PENDING_FILTERS_LOCK = threading.Lock()
_HDHIVE_PENDING_FILTERS: dict[str, int] = {}
_HDHIVE_FILTER_PROMPT = "请发送集数过滤，例如 S01E01-S01E10,S02；发送“清除”恢复全部正常集。"
ED2K_HELP_EXAMPLE = "ed2k://|file|Example.mkv|10|" + "0123456789ABCDEF" * 2 + "|/"
HELP_TEXT = """直接发送 115 分享链接即可自动提交 CMS。\n\n支持：\n- 一条消息多个 115 分享、磁力或 ED2K 链接\n- 磁力/ED2K 会进入 115 云下载，再复用 CMS 整理和分享 STRM 流程\n- 自动跳过重复链接\n- 识别不确定时用按钮确认分类\n- 自动尝试确认 Emby 是否入库\n- 已完成剧集可在“最近任务”点“追更”，或发送“追更 115链接”\n- 新链接追更：追更 #任务号 <新115链接>\n- /搜索：通过 TMDB 匹配 HDHive 影片/剧集，筛选网盘并解锁资源（/hdhive_search 仍兼容）\n- /订阅 <HDHive剧集链接>：创建 HDHive 剧集订阅\n- 发送 HDHive 剧集页面也可直接订阅，例如 https://re0.me/tv/xxxxxxxx\n- /status 查看最近任务\n- 直接发送文字提问即可使用 AI 助手（基于 pi）：它会实时查任务库、流式回复、记住你的偏好；/助手 [任务号] <问题> 与 /诊断 仍可用\n- /记忆 查看 AI 助手的长期记忆，/忘记 <序号> 删掉其中一条\n- /metrics 查看任务统计\n- /clear_history 清理已结束历史\n- /help 查看帮助\n\n示例：\nhttps://115cdn.com/s/xxxx?password=abcd\n""" + ED2K_HELP_EXAMPLE
MENU_BUTTONS = {
    "🔍 搜索": "/搜索",
    "📋 最近任务": "/status",
    "📺 订阅": "/hdhive_subscriptions",
    "📊 统计": "/metrics",
    "🕘 历史": "/history",
    "🧯 巡检": "/quality",
    "🧹 清理历史": "/clear_history",
    "HDHive 搜索": "/搜索",
    "HDHive 订阅": "/hdhive_subscriptions",
    "🩺 健康检查": "/health",
    "🤖 AI 助手": "/诊断",
    "❓ 帮助": "/help",
}


class _QualityRepairAdapter:
    """Queue quality repairs into the authoritative TaskRunner workflow."""

    def __init__(self, submission_store: Any, task_store: TaskStore, cleanup_client: Any | None = None):
        self.submission_store = submission_store
        self.task_store = task_store
        self.cleanup_client = cleanup_client

    def restore(self, task: Any, run_id: str) -> bool:
        return True

    def reprocess(self, task: Any, run_id: str) -> bool:
        return True

    def rebuild_invalid_share(self, task: Any, run_id: str) -> bool:
        submission_id = task.metadata.get("submission_id") or task.submission_id
        if submission_id in (None, "") or not hasattr(self.submission_store, "reset_self_share_for_update"):
            return False
        row = self.submission_store.reset_self_share_for_update(int(submission_id))
        return bool(row)

    def cleanup(self, task: Any, run_id: str) -> bool:
        if (
            task.current_stage != TaskStage.CLEANED
            or task.status != TaskStatus.SUCCEEDED
            or str(task.metadata.get("share_review_status") or "").strip().lower() != "passed"
        ):
            return False
        submission_id = task.metadata.get("submission_id") or task.submission_id
        if submission_id in (None, ""):
            return False
        row = self.submission_store.find_by_id(int(submission_id))
        if not row:
            return False
        if str(row.get("cleanup_status") or "").lower() == "deleted":
            return True
        file_id = str(row.get("own_share_file_id") or "").strip()
        parent_id = source_delete_parent_id(task, row, file_id)
        if not self.cleanup_client or not file_id or not parent_id:
            return False
        recovery = journaled_delete_file(
            self.task_store,
            task,
            self.cleanup_client,
            file_id,
            parent_id,
            "delete_source",
            now=time.time(),
        )
        if recovery is not None:
            return False
        updated = self.submission_store.update_cleanup(int(row["id"]), "deleted", file_id=file_id) or row
        return str(updated.get("cleanup_status") or "").lower() == "deleted"


def _quality_attention_message(summary: QualityRunSummary) -> RichDocument:
    plans = [plan for plan in summary.plans if plan.execution_status in {"failed", "skipped"}]
    rows = []
    for plan in plans[:10]:
        title = safe_telegram_text(plan.title or f"任务 #{plan.task_id}", 120)
        rows.append((f"#{safe_telegram_text(plan.task_id, 40)}", title, safe_telegram_text(plan.reason, 160)))

    blocks = [
        heading("质量巡检需要关注", 2),
        paragraph(
            f"{safe_telegram_text(summary.run_id, 100)}：扫描 {safe_telegram_text(summary.scanned_count, 40)} 个任务，发现 {safe_telegram_text(summary.issue_count, 40)} 个问题，"
            f"失败 {safe_telegram_text(summary.failed_count, 40)} 个，跳过 {safe_telegram_text(len(plans), 40)} 个。"
        ),
    ]
    if rows:
        blocks.append(table(("#", "任务", "原因"), rows))
    return RichDocument(tuple(blocks))


def notify_quality_run(
    automation: QualityAutomation,
    telegram: Any,
    chat_id: str,
    summary: QualityRunSummary,
) -> None:
    """Send one Telegram attention message only when a run has new actionable work."""
    previous_signature, previous_open_ids = load_quality_notify_state(automation.store)
    should_send, signature = should_notify_quality_run(
        summary,
        previous_signature,
        previous_open_ids,
    )
    if not should_send:
        return
    rows = _quality_rows_for_telegram(automation)
    telegram.send_rich_message(
        chat_id,
        _quality_attention_message(summary),
        reply_markup=quality_manual_keyboard(rows),
    )
    save_quality_notify_state(automation.store, signature, open_manual_task_ids(summary))


def start_quality_automation_loop(
    automation: QualityAutomation,
    telegram: Any,
    chat_id: str,
    stop_event: threading.Event,
    interval_seconds: int = 30,
) -> threading.Thread:
    interval = max(5, int(interval_seconds))

    def loop() -> None:
        while not stop_event.wait(interval):
            try:
                automation.run_if_due()
            except Exception:
                LOG.exception("Quality automation loop failed")

    thread = threading.Thread(target=loop, name="quality-automation", daemon=True)
    thread.start()
    LOG.info("Quality automation loop enabled interval_seconds=%s", interval)
    return thread
TERMINAL_STATUS_KEYWORDS = ("done", "finish", "success", "complete", "完成", "成功", "failed", "error", "失败", "timeout", "超时")
TERMINAL_EMBY_STATUSES = {"confirmed", "timeout", "disabled", "failed", "error", "invalid_share_cleaned"}
TERMINAL_MOVE_STATUSES = {"moved", "skipped", "failed", "error", "conflict", "invalid_share_cleaned"}
OPENAI_CATEGORY_LABELS = ["华语电影", "欧美电影", "亚洲电影", "动漫电影", "国产电视", "外国电视", "番剧", "纪录片"]


@dataclass(frozen=True)
class ShareKey:
    share_code: str
    receive_code: str


class SeriesUpdateSourceConflict(RuntimeError):
    pass


def parse_explicit_series_update_command(text: str) -> tuple[bool, int | None, str]:
    match = _EXPLICIT_SERIES_UPDATE_RE.match(str(text or "").strip())
    if not match:
        return False, None, str(text or "")
    task_id = int(match.group("task_id")) if match.group("task_id") else None
    return True, task_id, str(match.group("payload") or "").strip()


def extract_share_links(text: str) -> list[str]:
    seen: set[str] = set()
    links: list[str] = []
    for match in LINK_RE.finditer(text or ""):
        link = match.group(0).rstrip(TRAILING_PUNCT)
        key = link.lower()
        if key not in seen:
            seen.add(key)
            links.append(link)
    return links


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_share_link(url: str) -> ShareKey:
    parsed = urllib.parse.urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0].lower() != "s":
        raise ValueError("链接格式错误：未找到分享码")
    share_code = parts[1].strip().lower()
    query = urllib.parse.parse_qs(parsed.query)
    receive_code = (query.get("password") or query.get("pwd") or query.get("code") or [""])[0].strip()
    return ShareKey(share_code=share_code, receive_code=receive_code)


def create_task_store(config: Config) -> TaskStore:
    return TaskStore(config.database_path, default_strm_mode=getattr(config, "strm_default_mode", "shared"))


def create_backup_scheduler(config: Config, task_store: TaskStore) -> BackupScheduler:
    return BackupScheduler(
        task_store,
        {
            "cms-tg-ingest": Path(config.database_path),
        },
        config.backup_dir,
        run_time=config.backup_time,
        timezone_name=config.backup_timezone,
        retention_days=config.backup_retention_days,
        enabled=config.backup_enabled,
    )


def create_hdhive_workflow(config: Config, cms: CmsClient) -> HdhiveWorkflow | None:
    if not bool(getattr(config, "hdhive_enabled", False)):
        return None
    refresh_via_cms = getattr(cms, "get_hdhive_info", None)
    return HdhiveWorkflow(
        cms=cms,
        proxy=HdhiveProxyClient(
            getattr(config, "hdhive_proxy_base_url", ""),
            getattr(config, "hdhive_token_config_path", ""),
            http=HttpJson(int(getattr(config, "http_timeout", 60))),
            refresh_via_cms=refresh_via_cms if callable(refresh_via_cms) else None,
        ),
        sessions=HdhiveSessionStore(
            int(getattr(config, "hdhive_search_session_ttl_seconds", 900))
        ),
        auto_unlock_max_points=int(getattr(config, "hdhive_auto_unlock_max_points", 20)),
    )


def create_hdhive_subscription_service(
    config: Config,
    hdhive_workflow: HdhiveWorkflow | None,
    enqueue_links: Any,
    on_item_enqueued: Any | None = None,
    on_subscription_completed: Any | None = None,
    tmdb_resolver: Any | None = None,
    emby: EmbyClient | None = None,
    openai_classifier: Any | None = None,
) -> HdhiveSubscriptionService | None:
    if not bool(getattr(config, "hdhive_enabled", False)) or hdhive_workflow is None:
        return None
    return HdhiveSubscriptionService(
        proxy=hdhive_workflow.proxy,
        store=HdhiveSubscriptionStore(getattr(config, "database_path", "/data/cms-tg-ingest.db")),
        enqueue_links=enqueue_links,
        auto_unlock_max_points=int(getattr(config, "hdhive_auto_unlock_max_points", 20)),
        on_item_enqueued=on_item_enqueued,
        on_subscription_completed=on_subscription_completed,
        tmdb_resolver=tmdb_resolver,
        emby=emby,
        episode_parser=openai_classifier,
        default_chat_id=str(getattr(config, "tg_allowed_chat_id", "") or ""),
    )


def maybe_start_web_server(
    config: Config,
    task_store: TaskStore,
    submission_store: Any | None = None,
    quality_automation: QualityAutomation | None = None,
    hdhive_service: HdhiveSubscriptionService | None = None,
    hdhive_scheduler: HdhiveSubscriptionScheduler | None = None,
    frontend_dist_path: str | None = None,
    starter=start_web_server,
    *,
    background_jobs: BackgroundJobCoordinator | None = None,
    log_hub: LogHub | None = None,
    cms_version_checker: Any | None = None,
    tmdb_resolver: Any | None = None,
    emby: EmbyClient | None = None,
    openai_classifier: Any | None = None,
    integration_credentials: IntegrationCredentials | None = None,
):
    if not config.web_enabled:
        return None
    web_username = str(getattr(config, "web_username", "") or "").strip()
    web_password = str(getattr(config, "web_password", "") or "")
    username_auth = bool(web_username and web_password)
    if username_auth and config.web_token:
        raise RuntimeError(
            "WEB_USERNAME/WEB_PASSWORD and WEB_TOKEN are mutually exclusive: "
            "configure exactly one authentication method for the admin UI."
        )
    if not config.web_token and not username_auth and str(config.web_host).strip() in {"0.0.0.0", "::", "*", ""}:
        raise RuntimeError(
            "WEB_ENABLED=true requires WEB_TOKEN or WEB_USERNAME+WEB_PASSWORD when "
            f"WEB_HOST binds all interfaces (got host={config.web_host!r}, no auth "
            "configured). Set one, or bind WEB_HOST to 127.0.0.1, before exposing "
            "the admin UI."
        )
    kwargs = {
        "web_token": config.web_token,
        "web_username": web_username,
        "web_password": web_password,
        "task_engine_enabled": (
            Database(task_store.db_path).write_gate() == "open"
            if getattr(task_store, "db_path", None)
            else True
        ),
        "max_retries": int(getattr(config, "task_max_retries", 3)),
        "frontend_dist_path": frontend_dist_path or getattr(config, "frontend_dist_path", "/app/frontend/dist"),
        "cms_guard_container": "cloud-media-sync",
        "cms_guard_docker_socket": str(getattr(config, "cms_update_docker_socket", "/var/run/docker.sock") or ""),
        "cms_guard_workflow_mode": str(getattr(config, "workflow_mode", "direct") or ""),
    }
    if submission_store is not None:
        kwargs["submission_store"] = submission_store
    if quality_automation is not None:
        kwargs["quality_automation"] = quality_automation
    if hdhive_service is not None:
        kwargs["hdhive_service"] = hdhive_service
    if hdhive_scheduler is not None:
        kwargs["hdhive_scheduler"] = hdhive_scheduler
    if background_jobs is not None:
        kwargs["background_jobs"] = background_jobs
    if cms_version_checker is not None:
        kwargs["cms_version_checker"] = cms_version_checker
    if tmdb_resolver is not None:
        kwargs["tmdb_resolver"] = tmdb_resolver
    if emby is not None:
        kwargs["emby_client"] = emby
    if openai_classifier is not None:
        kwargs["ai_classifier"] = openai_classifier
    if integration_credentials is not None:
        kwargs["integration_credentials"] = integration_credentials
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_username_auth = (
            "web_username" in starter_parameters
            and "web_password" in starter_parameters
        ) or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_username_auth = True
    if not supports_username_auth:
        # Legacy starters only know the shared-token scheme.
        kwargs.pop("web_username", None)
        kwargs.pop("web_password", None)
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_self_share_config = "self_share_config" in starter_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_self_share_config = True
    if supports_self_share_config:
        kwargs["self_share_config"] = SelfShareConfig(
            receive_cid=str(getattr(config, "self_share_receive_cid", "")),
            own_share_receive_code=str(getattr(config, "self_share_own_share_password", "")),
            cms_state_db_path=Path(getattr(config, "cms_state_db_path", "/cms/cms-online.db")),
        )
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_frontend = "frontend_dist_path" in starter_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_frontend = True
    if not supports_frontend:
        kwargs.pop("frontend_dist_path", None)
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_max_retries = "max_retries" in starter_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_max_retries = True
    if not supports_max_retries:
        kwargs.pop("max_retries", None)
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_background_jobs = "background_jobs" in starter_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_background_jobs = True
    if not supports_background_jobs:
        kwargs.pop("background_jobs", None)
    try:
        starter_parameters = inspect.signature(starter).parameters
        log_hub_parameter = starter_parameters.get("log_hub")
        if log_hub_parameter is None:
            supports_log_hub = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
            )
        else:
            supports_log_hub = log_hub_parameter.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
                inspect.Parameter.VAR_KEYWORD,
            )
    except (TypeError, ValueError):
        supports_log_hub = True
    if supports_log_hub:
        kwargs["log_hub"] = log_hub
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_cms_guard = "cms_guard_container" in starter_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_cms_guard = True
    if not supports_cms_guard:
        kwargs.pop("cms_guard_container", None)
        kwargs.pop("cms_guard_docker_socket", None)
        kwargs.pop("cms_guard_workflow_mode", None)
    try:
        starter_parameters = inspect.signature(starter).parameters
        supports_integration_credentials = "integration_credentials" in starter_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in starter_parameters.values()
        )
    except (TypeError, ValueError):
        supports_integration_credentials = True
    if not supports_integration_credentials:
        kwargs.pop("integration_credentials", None)
    server = starter(task_store, config.web_host, config.web_port, **kwargs)
    LOG.info("v0.2 web admin started host=%s port=%s", config.web_host, config.web_port)
    return server


def call_maybe_start_web_server(
    config: Config,
    task_store: TaskStore,
    submission_store: Any | None = None,
    quality_automation: QualityAutomation | None = None,
    hdhive_service: HdhiveSubscriptionService | None = None,
    hdhive_scheduler: HdhiveSubscriptionScheduler | None = None,
    frontend_dist_path: str | None = None,
    background_jobs: BackgroundJobCoordinator | None = None,
    log_hub: LogHub | None = None,
    cms_version_checker: Any | None = None,
    tmdb_resolver: Any | None = None,
    emby: EmbyClient | None = None,
    openai_classifier: Any | None = None,
    integration_credentials: IntegrationCredentials | None = None,
):
    try:
        parameters = inspect.signature(maybe_start_web_server).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_var_keyword = any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )

    def supports_keyword(name: str) -> bool:
        parameter = parameters.get(name)
        if parameter is None:
            return accepts_var_keyword
        return parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
            inspect.Parameter.VAR_KEYWORD,
        )

    supports_submission_store = supports_keyword("submission_store")
    supports_quality_automation = supports_keyword("quality_automation")
    supports_hdhive_service = supports_keyword("hdhive_service")
    supports_hdhive_scheduler = supports_keyword("hdhive_scheduler")
    supports_frontend_dist_path = supports_keyword("frontend_dist_path")
    supports_max_retries = supports_keyword("max_retries")
    supports_background_jobs = supports_keyword("background_jobs")
    supports_log_hub = supports_keyword("log_hub")
    supports_cms_version_checker = supports_keyword("cms_version_checker")
    if supports_submission_store or supports_quality_automation or supports_hdhive_service or supports_hdhive_scheduler or supports_frontend_dist_path or supports_max_retries or supports_background_jobs or supports_log_hub or supports_cms_version_checker or supports_keyword("tmdb_resolver") or supports_keyword("integration_credentials"):
        kwargs = {}
        if supports_submission_store:
            kwargs["submission_store"] = submission_store
        if supports_quality_automation:
            kwargs["quality_automation"] = quality_automation
        if supports_hdhive_service:
            kwargs["hdhive_service"] = hdhive_service
        if supports_hdhive_scheduler:
            kwargs["hdhive_scheduler"] = hdhive_scheduler
        if supports_frontend_dist_path:
            kwargs["frontend_dist_path"] = frontend_dist_path
        if supports_background_jobs:
            kwargs["background_jobs"] = background_jobs
        if supports_log_hub:
            kwargs["log_hub"] = log_hub
        if supports_cms_version_checker:
            kwargs["cms_version_checker"] = cms_version_checker
        if supports_keyword("tmdb_resolver"):
            kwargs["tmdb_resolver"] = tmdb_resolver
        if supports_keyword("emby"):
            kwargs["emby"] = emby
        if supports_keyword("openai_classifier"):
            kwargs["openai_classifier"] = openai_classifier
        if integration_credentials is not None and supports_keyword("integration_credentials"):
            kwargs["integration_credentials"] = integration_credentials
        return maybe_start_web_server(config, task_store, **kwargs)
    return maybe_start_web_server(config, task_store)


def stop_web_server(server: Any | None, join_timeout: float = 5) -> None:
    if server is None:
        return
    shutdown = getattr(server, "shutdown", None)
    if callable(shutdown):
        shutdown()
    close = getattr(server, "server_close", None)
    if callable(close):
        close()
    thread = getattr(server, "_cms_thread", None)
    if isinstance(thread, threading.Thread) and thread is not threading.current_thread():
        thread.join(max(0.0, float(join_timeout)))
    if getattr(server, "_cms_owns_background_jobs", False):
        background_jobs = getattr(server, "_cms_background_jobs", None)
        shutdown = getattr(background_jobs, "shutdown", None)
        if callable(shutdown):
            shutdown(wait=True)


def _sync_task_store(action: str, func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except Exception:
        LOG.debug("TaskStore sync failed during %s", action, exc_info=True)
        return None



def quality_share_identities_for_task(store: Any, task: Any) -> tuple[tuple[str, str], ...]:
    metadata = getattr(task, "metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    dest_path = str(metadata.get("dest_path") or "").strip()
    tmdb_id = str(metadata.get("tmdb_id") or getattr(task, "tmdb_id", "") or "").strip()
    return store.live_self_share_identities(dest_path, tmdb_id)


def quality_share_identity_for_task(store: Any, task: Any) -> tuple[str, str] | None:
    identities = quality_share_identities_for_task(store, task)
    return identities[0] if identities else None

def should_wait_for_category(row: dict[str, Any]) -> bool:
    return str(row.get("category_status") or "") == "uncertain" and not row.get("category_choice")
def parse_emby_recheck_callback(data: str) -> int | None:
    parts = str(data or "").split(":")
    if len(parts) != 2 or parts[0] != "emby_recheck":
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def recheck_emby_row(store: Any, row: dict[str, Any], emby: Any | None) -> tuple[dict[str, Any] | None, str]:
    if not emby or not getattr(emby, "enabled", False):
        return None, "Emby 确认未启用。"
    blocked = row_display_blocked_values(row)
    recognition = parse_recognition_json(row)
    recognition.setdefault("share_name", row.get("title") or "")
    expected_tmdb = expected_task_tmdb_id(recognition, row)
    if not expected_tmdb:
        return None, "无法从任务中提取 TMDB，不能精确重新确认。"
    match = emby.find_item_by_tmdb(expected_tmdb) if hasattr(emby, "find_item_by_tmdb") else None
    if not match:
        match = match_emby_item(emby.recent_items(limit=100), recognition, row)
    if not match:
        return None, f"未找到 TMDB {expected_tmdb} 对应的 Emby 条目。"
    try:
        library_name = emby.library_name_for_item(match)
    except Exception:
        LOG.debug("Failed to resolve Emby library name during recheck", exc_info=True)
        library_name = None
    updated = store.update_emby(
        int(row["id"]),
        "confirmed",
        item_id=str(match.get("Id") or ""),
        title=str(match.get("Name") or ""),
        path=str(match.get("Path") or ""),
        parent=library_name or emby_parent_label(match),
    )
    updated_row = updated or row
    blocked = row_display_blocked_values(row) | row_display_blocked_values(updated_row)
    raw_title = str(match.get("Name") or "").strip()
    normalized_blocked = {value.casefold() for value in blocked}
    title = f"任务 #{updated_row.get('cms_task_id') or updated_row.get('id') or '?'}" if not raw_title or raw_title.casefold() in normalized_blocked else raw_title
    title = safe_telegram_text(title, 160, blocked_values=blocked)
    library = safe_telegram_text(str(updated_row.get("emby_parent") or library_name or "未知"), 160, blocked_values=blocked)
    return updated, safe_telegram_text(f"已重新确认 Emby：{title}\n媒体库：{library}", 360, blocked_values=blocked)


def count_field_values(rows: list[dict[str, Any]], field: str) -> dict[str, int]:
    status_counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get(field) or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    return status_counts
def build_metrics_snapshot(store: Any) -> dict[str, Any]:
    rows = store.recent(limit=200)
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "total": len(rows),
        "status_counts": count_field_values(rows, "status"),
        "emby_status_counts": count_field_values(rows, "emby_status"),
        "move_status_counts": count_field_values(rows, "move_status"),
        "failure_summary": format_failure_summary(rows),
        "library_summary": format_library_summary(rows),
        "telegram_last_transient_error_at": LAST_TELEGRAM_TRANSIENT_ERROR_AT,
    }


def write_metrics_snapshot(store: Any, metrics_path: str | Path) -> None:
    payload = build_metrics_snapshot(store)
    path = Path(metrics_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
def metrics_path_for_store(store: Any) -> Path:
    return store.db_path.parent / "metrics.json"


def normalize_emby_parents(store: Any, emby: EmbyClient | None) -> int:
    if not emby or not emby.enabled:
        return 0
    changed = 0
    for row in store.all_confirmed_with_emby_path():
        parent = str(row.get("emby_parent") or "").strip()
        if not parent or not (parent.isdigit() or parent.lower() in {"series", "season", "movie", "boxset", "folder"}):
            continue
        library_name = emby.library_name_for_item({"Path": row.get("emby_path") or ""})
        if not library_name or library_name == parent:
            continue
        updated = store.update_emby(
            int(row["id"]),
            str(row.get("emby_status") or "confirmed"),
            item_id=str(row.get("emby_item_id") or "") or None,
            title=str(row.get("emby_title") or "") or None,
            path=str(row.get("emby_path") or "") or None,
            parent=library_name,
        )
        if updated:
            changed += 1
    return changed


def format_health(
    move_config: MoveConfig,
    cms_ok: bool,
    emby_ok: bool,
    telegram_ok: bool | None = None,
    telegram_last_error_at: str | None = None,
    openai_enabled: bool | None = None,
    openai_ok: bool | None = None,
    task_health: str | None = None,
    hdhive_enabled: bool | None = None,
    hdhive_ok: bool | None = None,
) -> RichDocument:
    source_ok = all(safe_resolve(root).exists() for root in move_config.source_roots)
    lib_ok = all(safe_resolve(root).exists() for root in move_config.library_roots.values())
    rows = [("CMS", bold("OK") if cms_ok else bold("FAIL"), "")]
    if telegram_ok is not None:
        extra = safe_telegram_text(telegram_last_error_at or "", 160)
        rows.append(("Telegram", bold("OK") if telegram_ok else bold("FAIL"), extra))
    if openai_enabled is not None:
        if openai_enabled:
            rows.append(("OpenAI分类兜底", bold("OK") if openai_ok else bold("FAIL"), ""))
        else:
            rows.append(("OpenAI分类兜底", bold("未启用"), ""))
    if hdhive_enabled is not None:
        if hdhive_enabled:
            rows.append(("HDHive", bold("OK") if hdhive_ok else bold("FAIL"), ""))
        else:
            rows.append(("HDHive", bold("未启用"), ""))
    rows.extend(
        [
            ("Emby", bold("OK") if emby_ok else bold("FAIL"), ""),
            ("STRM源", bold("OK") if source_ok else bold("FAIL"), str(len(move_config.source_roots))),
            ("媒体库映射", bold("OK") if lib_ok else bold("FAIL"), str(len(move_config.library_roots))),
            ("冲突策略", safe_telegram_text(move_config.conflict_policy, 80), ""),

        ]
    )
    blocks = [heading("健康检查", 2), table(("组件", "状态", "说明"), rows)]
    if task_health:
        health_lines = [paragraph(safe_telegram_text(line, 240)) for line in str(task_health).splitlines() if line]
        blocks.append(divider())
        blocks.append(details("TaskStore", health_lines))
    return RichDocument(tuple(blocks))


class OpenAIClassifier:
    # 识别辅助（identify_media）的短期缓存：同名混淆资源在重试循环里会反复
    # 走到 AI 兜底，缓存命中直接复用，避免重试打爆 LLM 配额。失败结果同样
    # 缓存（ok=False），否则每次重试都会重新调用。TTL 过后重新请求。
    _IDENTITY_CACHE_TTL_SECONDS = 6 * 3600
    _IDENTITY_CACHE_MAX_ENTRIES = 256
    _EPISODE_CACHE_OK_TTL_SECONDS = 6 * 3600
    _EPISODE_CACHE_FAIL_TTL_SECONDS = 30 * 60
    _EPISODE_CACHE_MAX_ENTRIES = 256
    _EPISODE_HTTP_TIMEOUT_SECONDS = 20

    def __init__(self, config: Config, http: HttpJson | None = None):
        self.config = config
        # 实例属性（可被 Web 设置热更新覆盖；config 只作初始值）。
        self.enabled_flag = bool(getattr(config, "openai_classify_enabled", False))
        self.api_key = str(getattr(config, "openai_api_key", "") or "")
        self.base_url = str(getattr(config, "openai_base_url", "") or "https://api.openai.com/v1").rstrip("/")
        self.model = str(getattr(config, "openai_model", "") or "gpt-4.1-mini")
        self.http = http or HttpJson(min(int(getattr(config, "http_timeout", 60) or 60), 90))
        self.high_confidence = config.openai_high_confidence
        self.suggest_confidence = config.openai_suggest_confidence
        self._identity_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._identity_cache_lock = threading.Lock()
        self._episode_cache: dict[str, tuple[float, float, dict[str, Any]]] = {}
        self._episode_cache_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.enabled_flag and self.api_key)

    def healthcheck(self) -> bool:
        return self.enabled

    def classify_media(self, recognition: dict[str, Any], share_name: str) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("OpenAI classifier is disabled")
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "category": {"type": "string", "enum": OPENAI_CATEGORY_LABELS},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "media_type": {"type": "string", "enum": ["movie", "tv", "documentary", "unknown"]},
                "title": {"type": "string"},
                "tmdb_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["category", "confidence", "media_type", "title", "tmdb_id", "reason"],
        }
        user_payload = {
            "share_name": share_name,
            "cms_recognition": {
                key: recognition.get(key)
                for key in ("ok", "title", "type", "category", "tmdb_id", "raw_msg")
            },
            "allowed_categories": OPENAI_CATEGORY_LABELS,
        }
        payload = {
            "model": self.model,
            "input": [
                {
                    "role": "system",
                    "content": "你是媒体文件分类器。只根据文件名、标题、年份、CMS识别结果判断应放入哪个媒体库分类。不要编造无法从输入推断的信息。",
                },
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "max_output_tokens": 300,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "media_category",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        resp = self.http.request(
            f"{self.base_url}/responses",
            method="POST",
            payload=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
            },
        )
        parsed = self._extract_json(resp)
        category = str(parsed.get("category") or "").strip()
        if category not in OPENAI_CATEGORY_LABELS:
            raise RuntimeError(f"OpenAI returned unsupported category: {category}")
        parsed["confidence"] = max(0.0, min(1.0, as_float(parsed.get("confidence"), 0.0)))
        return parsed

    def identify_media(self, share_name: str, recognition: dict[str, Any] | None = None) -> dict[str, Any]:
        """AI 辅助识别：从资源站混淆名提取真实标题/年份/类型/TMDB ID。

        只做"名字清洗"，不做最终判断——调用方必须用返回的 tmdb_id 或清洗
        标题重搜 TMDB 确认（TMDB 是事实源，LLM 可能产生幻觉）。结果带
        ok 标记并缓存：成功与失败都缓存，重试循环不再重复打 LLM。
        """
        if not self.enabled:
            raise RuntimeError("OpenAI classifier is disabled")
        key = re.sub(r"\s+", " ", str(share_name or "")).strip()
        now = time.time()
        with self._identity_cache_lock:
            cached = self._identity_cache.get(key)
            if cached and now - cached[0] < self._IDENTITY_CACHE_TTL_SECONDS:
                return dict(cached[1])
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "ok": {"type": "boolean"},
                "title": {"type": "string"},
                "year": {"type": "string"},
                "media_type": {"type": "string", "enum": ["movie", "tv", "unknown"]},
                "tmdb_id": {"type": "string"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "reason": {"type": "string"},
            },
            "required": ["ok", "title", "year", "media_type", "tmdb_id", "confidence", "reason"],
        }
        user_payload = {
            "share_name": share_name,
            "cms_recognition": {
                key: recognition.get(key)
                for key in ("ok", "title", "type", "category", "tmdb_id", "raw_msg")
            } if isinstance(recognition, dict) else {},
        }
        payload = {
            "model": self.model,
            "input": [
                {
                    "role": "system",
                    "content": (
                        "你是媒体资源名清洗器。资源站常把片名混淆成乱码式英文名，"
                        "你要识别出真实的影视作品：给出真实标题（保持原名语言，中文资源给中文名）、"
                        "发行年份、类型，以及你确定的 TMDB ID。不确定 TMDB ID 就留空字符串，"
                        "宁缺勿错；ok=false 表示你无法辨认。不要编造。"
                    ),
                },
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "max_output_tokens": 700,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "media_identity",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        try:
            resp = self.http.request(
                f"{self.base_url}/responses",
                method="POST",
                payload=payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
                },
            )
            parsed = self._extract_json(resp)
        except Exception as exc:
            LOG.debug("OpenAI identify_media failed share=%s", share_name, exc_info=True)
            parsed = {"ok": False, "confidence": 0.0, "reason": str(exc)}
        confidence = max(0.0, min(1.0, as_float(parsed.get("confidence"), 0.85 if parsed.get("confidence") is None else 0.0)))
        title = str(parsed.get("title") or "").strip()
        # 非 OpenAI 官方端点可能忽略 json_schema（缺 ok/confidence 字段、年份为
        # 数字、media_type 叫 type 等）：字段缺失按宽容语义推断。
        raw_ok = parsed.get("ok")
        if isinstance(raw_ok, bool):
            ok = raw_ok and bool(title)
        else:
            ok = bool(title)
        result = {
            "ok": ok,
            "title": title,
            "year": str(parsed.get("year") or "").strip(),
            "media_type": str(parsed.get("media_type") or parsed.get("type") or "unknown").strip().lower(),
            "tmdb_id": str(parsed.get("tmdb_id") or "").strip(),
            "confidence": confidence,
            "reason": str(parsed.get("reason") or "").strip(),
        }
        with self._identity_cache_lock:
            if len(self._identity_cache) >= self._IDENTITY_CACHE_MAX_ENTRIES:
                oldest = min(self._identity_cache, key=lambda item: self._identity_cache[item][0])
                self._identity_cache.pop(oldest, None)
            self._identity_cache[key] = (now, dict(result))
        return dict(result)

    def parse_hdhive_episode(
        self,
        tmdb_id: str = "",
        resource_slug: str = "",
        title: str = "",
        remark: str = "",
        episode_key: str = "",
        episode_code: str = "",
        show_title: str = "",
        tmdb_seasons: list | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            result = self._episode_error_result("disabled")
            result["cached"] = False
            return result
        cache_key = self._episode_cache_key(
            tmdb_id, resource_slug, title, remark, episode_key, episode_code
        )
        now = time.time()
        with self._episode_cache_lock:
            cached = self._episode_cache.get(cache_key)
            if cached and now - cached[0] < cached[1]:
                result = dict(cached[2])
                result["cached"] = True
                return result
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "season": {"type": "integer"},
                "episode_start": {"type": "integer"},
                "episode_end": {"type": "integer"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "reason": {"type": "string"},
                "evidence": {"type": "string"},
            },
            "required": ["season", "episode_start", "episode_end", "confidence", "reason", "evidence"],
        }
        user_payload = {
            "show_title": show_title,
            "tmdb_id": tmdb_id,
            "tmdb_seasons": tmdb_seasons if isinstance(tmdb_seasons, list) else [],
            "title": title,
            "remark": remark,
            "episode_key": episode_key,
            "episode_code": episode_code,
        }
        payload = {
            "model": self.model,
            "input": [
                {
                    "role": "system",
                    "content": (
                        "你是剧集季集抽取器。集数必须来自资源标题/备注原文；"
                        "备注「更新至07集」则 episode_end=7，不得改成 TMDB 总集数或当前正播集。"
                        "文本缺季号时可用剧名和 TMDB 季列表推断 season。"
                        "给不出合法季和集时仍填字段，由调用方校验。"
                        "evidence 必须是原文片段。"
                    ),
                },
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "max_output_tokens": 300,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "hdhive_episode",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        try:
            resp = self.http.request(
                f"{self.base_url}/responses",
                method="POST",
                payload=payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
                },
                timeout=self._EPISODE_HTTP_TIMEOUT_SECONDS,
            )
            result = self._episode_success_result(self._extract_json(resp))
            ttl = self._EPISODE_CACHE_OK_TTL_SECONDS
        except Exception as exc:
            LOG.debug(
                "OpenAI parse_hdhive_episode failed tmdb_id=%s slug=%s",
                tmdb_id,
                resource_slug,
                exc_info=True,
            )
            result = self._episode_error_result(type(exc).__name__)
            ttl = self._EPISODE_CACHE_FAIL_TTL_SECONDS
        with self._episode_cache_lock:
            if cache_key not in self._episode_cache and len(self._episode_cache) >= self._EPISODE_CACHE_MAX_ENTRIES:
                oldest = min(self._episode_cache, key=lambda item: self._episode_cache[item][0])
                self._episode_cache.pop(oldest, None)
            stored = dict(result)
            stored.pop("cached", None)
            self._episode_cache[cache_key] = (now, ttl, stored)
        fresh = dict(result)
        fresh["cached"] = False
        return fresh

    @staticmethod
    def _episode_cache_key(
        tmdb_id: str,
        resource_slug: str,
        title: str,
        remark: str,
        episode_key: str,
        episode_code: str,
    ) -> str:
        raw = "|".join(
            (
                str(tmdb_id or ""),
                str(resource_slug or ""),
                str(title or ""),
                str(remark or ""),
                str(episode_key or ""),
                str(episode_code or ""),
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _episode_error_result(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "season": 0,
            "episode_start": 0,
            "episode_end": 0,
            "confidence": 0.0,
            "reason": str(reason or ""),
            "evidence": "",
        }

    @staticmethod
    def _episode_success_result(parsed: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(parsed, dict):
            raise TypeError("schema")
        required = ("season", "episode_start", "episode_end", "confidence", "reason", "evidence")
        if any(field not in parsed for field in required):
            raise KeyError("schema")
        return {
            "ok": True,
            "season": int(parsed["season"]),
            "episode_start": int(parsed["episode_start"]),
            "episode_end": int(parsed["episode_end"]),
            "confidence": max(0.0, min(1.0, float(parsed["confidence"]))),
            "reason": str(parsed.get("reason") or ""),
            "evidence": str(parsed.get("evidence") or ""),
        }

    @staticmethod
    def _extract_json(resp: dict[str, Any]) -> dict[str, Any]:
        text = str(resp.get("output_text") or "").strip()
        if not text:
            for item in resp.get("output") or []:
                for content in item.get("content") or []:
                    if isinstance(content, dict) and content.get("type") in {"output_text", "text"}:
                        text = str(content.get("text") or "").strip()
                        if text:
                            break
                if text:
                    break
        if not text and isinstance(resp.get("choices"), list):
            message = ((resp["choices"][0] or {}).get("message") or {}) if resp["choices"] else {}
            text = str(message.get("content") or "").strip()
        if not text:
            raise RuntimeError("OpenAI returned empty classification")
        # 非 OpenAI 官方端点（Gemini 代理等）不支持 json_schema 强约束，会返回
        # markdown 代码块或混杂文本：剥 fence 后再截取首个 { 到末个 } 解析。
        stripped = text.strip()
        if stripped.startswith("```"):
            stripped = "\n".join(
                line for line in stripped.splitlines() if not line.strip().startswith("```")
            ).strip()
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            start, end = stripped.find("{"), stripped.rfind("}")
            if 0 <= start < end:
                return json.loads(stripped[start : end + 1])
            raise


def _redact_telegram_error(exc: Exception) -> str:
    return re.sub(r"(https?://api\.telegram\.org/bot)[^/\s]+", r"\1<redacted>", str(exc))


# 发送类 POST 的重试次数：HTTP 层刻意不对 POST 重试（见 test_post_does_not_retry_transient_network_error），
# 但发出去的消息丢了就找不回来，所以在 Telegram 发送这一层自己补。
_TELEGRAM_SEND_ATTEMPTS = 3


class TelegramClient:
    def __init__(self, token: str, http: HttpJson | None = None, timeout: int = 60):
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.http = http or HttpJson(timeout)
        # Adaptive long-poll timeout: some middleboxes (proxy / NAT / GFW-style
        # devices) drop the getUpdates connection during a long idle window
        # (SSL: UNEXPECTED_EOF_WHILE_READING). Each consecutive transient
        # failure halves the effective poll timeout (30 -> 15 -> 10 -> 5) so the
        # connection returns before the device kills it; consecutive successes
        # step the timeout back up toward the configured value.
        self._consecutive_transient = 0

    @staticmethod
    def _is_transient_telegram_error(exc: Exception) -> bool:
        text = str(exc).lower()
        if "cannot reach" not in text:
            return False
        return any(
            token in text
            for token in (
                "unexpected_eof_while_reading",
                "handshake operation timed out",
                "read operation timed out",
                "connection reset by peer",
                "remote end closed",
                "network unreachable",
            )
        )

    @staticmethod
    def _is_transient_get_updates_error(exc: Exception) -> bool:
        return TelegramClient._is_transient_telegram_error(exc)

    def _effective_poll_timeout(self, timeout: int) -> int:
        if self._consecutive_transient <= 0:
            return max(1, int(timeout))
        # halve per consecutive failure, floor at 5s
        return max(5, int(timeout) // (2 ** min(2, self._consecutive_transient)))

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        global LAST_TELEGRAM_TRANSIENT_ERROR_AT
        effective_timeout = self._effective_poll_timeout(timeout)
        params = {"timeout": effective_timeout, "allowed_updates": json.dumps(["message", "callback_query"])}
        if offset is not None:
            params["offset"] = offset
        url = self.base_url + "/getUpdates?" + urllib.parse.urlencode(params)
        last_error: Exception | None = None
        saw_transient = False
        for attempt in range(2):
            try:
                resp = self.http.request(url)
                break
            except RuntimeError as exc:
                last_error = exc
                if attempt == 1 or not self._is_transient_get_updates_error(exc):
                    raise
                saw_transient = True
                LAST_TELEGRAM_TRANSIENT_ERROR_AT = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                self._consecutive_transient += 1
                LOG.warning(
                    "Telegram getUpdates transient error, retrying once (adaptive timeout=%s): %s",
                    effective_timeout,
                    exc,
                )
                time.sleep(1)
        else:
            assert last_error is not None
            raise last_error
        if not resp.get("ok"):
            raise RuntimeError(resp.get("description") or "Telegram getUpdates failed")
        # A clean success (no transient this round) decays the counter so the
        # timeout can grow back; a round that recovered via retry keeps the
        # counter where it is because the middlebox just proved it still drops.
        if not saw_transient and self._consecutive_transient:
            self._consecutive_transient = max(0, self._consecutive_transient - 1)
        return resp.get("result") or []

    def healthcheck(self) -> bool:
        try:
            resp = self.http.request(self.base_url + "/getMe")
        except Exception:
            return False
        return bool(resp.get("ok"))

    def _post_send(self, path: str, payload: dict) -> dict:
        """发送类 POST 的重试外壳。

        HTTP 层刻意不对 POST 重试（见 test_post_does_not_retry_transient_network_error），
        但发出去的消息丢了就找不回来：代理抖动（EOF / 连接被关 / SSL 断连）在这里补最多 3 次。
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                return self.http.request(self.base_url + path, method="POST", payload=payload)
            except Exception as exc:
                if attempt >= _TELEGRAM_SEND_ATTEMPTS or not self._is_transient_telegram_error(exc):
                    raise
                LOG.warning(
                    "Telegram %s transient error (attempt %s/%s), retrying: %s",
                    path.lstrip("/"),
                    attempt,
                    _TELEGRAM_SEND_ATTEMPTS,
                    _redact_telegram_error(exc),
                )
                time.sleep(0.5 * attempt)

    def send_message(self, chat_id: int | str, text: str, reply_markup: dict | None = None) -> dict:
        # 4096 是单条上限，超长直接 400 "message is too long"，整条消息丢失。
        # 富文本降级（send_rich_message）也走这里，所以分片必须在这一层做，一处修全部。
        chunks = _chunk_assistant_text(text)
        resp: dict = {}
        for index, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
            if reply_markup is not None and index == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            resp = self._post_send("/sendMessage", payload)
        return resp

    def send_chat_action(self, chat_id: int | str, action: str = "typing") -> None:
        try:
            self.http.request(
                self.base_url + "/sendChatAction",
                method="POST",
                payload={"chat_id": chat_id, "action": action},
            )
        except Exception:
            LOG.debug("send_chat_action failed", exc_info=True)

    @staticmethod
    def _is_rich_format_failure(resp: dict | None = None) -> bool:
        status = int((resp or {}).get("error_code") or 0)
        text = str((resp or {}).get("description") or "").lower()
        if status in {400, 404}:
            return True
        if "unknown method" in text or "method not found" in text:
            return True
        return "bad request" in text and ("rich" in text or "block" in text)

    def send_rich_message(self, chat_id: int | str, document: RichDocument, reply_markup: dict | None = None) -> None:
        if not document:
            return
        payload = {
            "chat_id": chat_id,
            "rich_message": {
                "blocks": document.to_blocks(),
                "skip_entity_detection": True,
            },
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._post_send("/sendRichMessage", payload)
        except Exception as exc:
            # 富文本只是排版，不是送达的前提：抖动重试仍失败时退化成纯文本，别让这条消息消失。
            LOG.warning(
                "Telegram sendRichMessage failed, falling back to sendMessage: %s", _redact_telegram_error(exc)
            )
            self.send_message(chat_id, document.to_plain(), reply_markup=reply_markup)
            return
        if resp.get("ok"):
            return
        if self._is_rich_format_failure(resp=resp):
            LOG.warning(
                "Telegram sendRichMessage rejected, falling back to sendMessage: %s",
                resp.get("description") or resp.get("error_code"),
            )
            self.send_message(chat_id, document.to_plain(), reply_markup=reply_markup)
            return
        raise RuntimeError(resp.get("description") or "Telegram sendRichMessage failed")

    def edit_rich_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        document: RichDocument,
        reply_markup: dict | None = None,
    ) -> None:
        if not document:
            return
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "rich_message": {
                "blocks": document.to_blocks(),
                "skip_entity_detection": True,
            },
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._post_send("/editMessageText", payload)
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            LOG.warning(
                "Telegram edit rich message failed, falling back to text: %s", _redact_telegram_error(exc)
            )
            self.edit_message_text(chat_id, message_id, document.to_plain(), reply_markup=reply_markup)
            return
        description = str(resp.get("description") or "")
        if resp.get("ok") or "message is not modified" in description.lower():
            return
        if self._is_rich_format_failure(resp=resp):
            LOG.warning("Telegram edit rich message rejected, falling back to text: %s", description)
            self.edit_message_text(chat_id, message_id, document.to_plain(), reply_markup=reply_markup)
            return
        raise RuntimeError(description or "Telegram editMessageText failed")

    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str,
        reply_markup: dict | None = None,
    ) -> None:
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": _telegram_bounded_text(text),
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self._post_send("/editMessageText", payload)

    def send_photo(self, chat_id: int | str, photo: str, caption: str, reply_markup: dict | None = None) -> None:
        # 图注上限是 1024（不是 4096），超了整张图都发不出去。
        payload = {"chat_id": chat_id, "photo": photo, "caption": _telegram_bounded_text(caption, 1000)}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self._post_send("/sendPhoto", payload)

    def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> None:
        url = self.base_url + "/answerCallbackQuery"
        payload = {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert}
        for attempt in range(2):
            try:
                self.http.request(url, method="POST", payload=payload)
                return
            except Exception as exc:
                if attempt == 0 and self._is_transient_telegram_error(exc):
                    LOG.warning(
                        "Telegram answerCallbackQuery transient error, retrying once: %s",
                        _redact_telegram_error(exc),
                    )
                    time.sleep(0.2)
                    continue
                # Callback acknowledgement is UI-only; never turn a completed operation into a failure.
                LOG.warning("Telegram answerCallbackQuery failed; continuing: %s", _redact_telegram_error(exc))
                return


def safe_answer_callback_query(
    telegram: TelegramClient, callback_query_id: str, text: str = "", show_alert: bool = False
) -> None:
    try:
        telegram.answer_callback_query(callback_query_id, text, show_alert=show_alert)
    except Exception as exc:
        # Keep test doubles and alternate Telegram clients from changing business results.
        LOG.warning("Telegram callback acknowledgement failed; continuing: %s", _redact_telegram_error(exc))


def send_menu_message(telegram: TelegramClient, chat_id: int | str, text: str) -> None:
    try:
        telegram.send_message(chat_id, text, reply_markup=menu_keyboard())
    except TypeError:
        telegram.send_message(chat_id, text)


_MAX_UPDATE_HANDLING_ATTEMPTS = 3


def describe_update(update: dict) -> str:
    """日志用的一句话摘要：这是哪类 update、用户发了什么。"""
    for kind in ("callback_query", "message", "edited_message"):
        payload = update.get(kind)
        if not isinstance(payload, dict):
            continue
        if kind == "callback_query":
            detail = str(payload.get("data") or "")
            chat = ((payload.get("message") or {}).get("chat") or {})
        else:
            detail = str(payload.get("text") or payload.get("caption") or "")
            chat = payload.get("chat") or {}
        return f"{kind} chat={chat.get('id')} text={safe_telegram_text(detail, 120)!r}"
    return "unknown"


def dispatch_updates(updates: list[dict], handler: Any, *, offset: int | None, failure_state: dict[str, Any]) -> int | None:
    """逐条处理一批 update，返回新的 offset。

    offset 只在 handler **成功返回后** 才前进。先前进再处理的话，一旦 handler 抛异常，
    Telegram 会在下一次拉取时把这条 update 当成已确认而永久丢弃——用户看到的就是
    “发了消息毫无反应，日志里还什么都没有”（0.5.46 线上事故的形态）。

    失败的那条不推进 offset，下一轮长轮询会重投（最多 _MAX_UPDATE_HANDLING_ATTEMPTS
    次）；超过上限才跳过，并把完整 payload 写进日志，保证消息不会无声消失。
    """
    for update in updates:
        update_id = int(update["update_id"])
        if failure_state.get("update_id") == update_id:
            failure_state["attempts"] = int(failure_state.get("attempts", 0)) + 1
        else:
            failure_state["update_id"] = update_id
            failure_state["attempts"] = 1
        try:
            handler(update)
        except Exception:
            if failure_state["attempts"] >= _MAX_UPDATE_HANDLING_ATTEMPTS:
                LOG.exception(
                    "Giving up on update_id=%s (%s) after %s attempts; skipping it. Full payload logged below.",
                    update_id,
                    describe_update(update),
                    failure_state["attempts"],
                )
                LOG.error("Dropped update payload (update_id=%s): %s", update_id, update)
                failure_state["update_id"] = None
                failure_state["attempts"] = 0
                offset = update_id + 1
                continue
            LOG.exception(
                "Failed to handle update_id=%s (%s, attempt %s/%s); keeping offset at %s so Telegram redelivers it. Payload: %s",
                update_id,
                describe_update(update),
                failure_state["attempts"],
                _MAX_UPDATE_HANDLING_ATTEMPTS,
                offset,
                update,
            )
            return offset
        failure_state["update_id"] = None
        failure_state["attempts"] = 0
        offset = update_id + 1
    return offset


def log_polling_error(telegram: TelegramClient, exc: Exception) -> None:
    # 分类要看端点，不能只看文本：handler 里的发送失败
    # （Cannot reach .../sendMessage: UNEXPECTED_EOF）与轮询失败长得一模一样，
    # 只按文本判断就会把一条 traceback 降级成温警告，把真正的 bug 藏起来。
    if "/getUpdates" in str(exc) and telegram._is_transient_get_updates_error(exc):
        LOG.warning("Telegram polling transient error; retrying soon: %s", exc)
        return
    LOG.exception("Polling loop failed; retrying soon")


def extract_task_info(resp: dict) -> tuple[str | None, str | None]:
    data = resp.get("data")
    candidates: list[dict[str, Any]] = []
    if isinstance(data, dict):
        candidates.append(data)
    candidates.append(resp)
    for item in candidates:
        task_id = item.get("id") or item.get("task_id") or item.get("taskId")
        title = item.get("name") or item.get("title") or item.get("share_name") or item.get("file_name")
        if task_id or title:
            return (str(task_id) if task_id is not None else None, str(title) if title else None)
    return None, None


def classify_error(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    if "taskstore" in low:
        return "TaskStore 未启用或不可用"
    if "login" in low or "unauthorized" in low or "401" in low:
        return "CMS 登录失败"
    if "cannot reach" in low or "timed out" in low or "connection" in low:
        return "CMS 服务不可用"
    if "提取码" in text or "password" in low or "失效" in text or "不存在" in text:
        return "115 分享失效或提取码错误"
    if "链接格式" in text:
        return "链接格式错误"
    return "CMS API 返回异常"




CATEGORY_LABELS = {
    "cn_movie": "华语电影",
    "western_movie": "欧美电影",
    "asian_movie": "亚洲电影",
    "anime_movie": "动漫电影",
    "cn_tv": "国产电视",
    "foreign_tv": "外国电视",
    "bangumi": "番剧",
    "documentary": "纪录片",
    "skip": "跳过",
}


def normalize_recognition(resp: dict) -> dict[str, Any]:
    data = resp.get("data") if isinstance(resp, dict) else None
    data = data if isinstance(data, dict) else {}
    tmdb = data.get("tmdb_info") if isinstance(data.get("tmdb_info"), dict) else {}
    video = data.get("video_info") if isinstance(data.get("video_info"), dict) else {}
    media_type = data.get("type") or tmdb.get("type") or video.get("type")
    title = tmdb.get("title") or tmdb.get("name") or data.get("title") or data.get("name") or video.get("name")
    tmdb_id = tmdb.get("tmdb_id") or tmdb.get("id") or data.get("tmdb_id")
    return {
        "ok": resp.get("code") == 200 if isinstance(resp, dict) else False,
        "title": str(title) if title else "",
        "type": str(media_type) if media_type else "",
        "category": str(data.get("category") or ""),
        "tmdb_id": str(tmdb_id) if tmdb_id else "",
        "raw_msg": str(resp.get("msg") or "") if isinstance(resp, dict) else "",
        "category_suggestion": str(data.get("category_suggestion") or ""),
        "category_status": str(data.get("category_status") or ""),
        "openai_confidence": as_float(data.get("openai_confidence"), 0.0),
        "openai_reason": str(data.get("openai_reason") or ""),
        "openai_source": str(data.get("openai_source") or ""),
    }


def category_for_emby_item(item: dict[str, Any], emby: Any | None = None) -> str:
    if emby:
        try:
            library = str(emby.library_name_for_item(item) or "")
        except Exception:
            library = ""
        if "外国电视" in library or "TV" in library:
            return "外国电视"
        if "国产电视" in library or "TVCN" in library:
            return "国产电视"
        if "番剧" in library or "Dongman" in library:
            return "番剧"
        if "华语电影" in library:
            return "华语电影"
        if "欧美电影" in library:
            return "欧美电影"
        if "亚洲电影" in library:
            return "亚洲电影"
        if "动漫电影" in library:
            return "动漫电影"
    path = str(item.get("Path") or "")
    if "/TV/" in path or "/TV\\" in path:
        return "外国电视"
    if "/TVCN/" in path or "/TVCN\\" in path:
        return "国产电视"
    if "/Dongman/" in path or "/Dongman\\" in path:
        return "番剧"
    return ""


def media_type_for_emby_item(item: dict[str, Any], category: str) -> str:
    item_type = str(item.get("Type") or "").lower()
    if item_type in {"series", "season", "episode"}:
        return "tv"
    return media_type_for_category(category)


def resolve_category_or_existing_import(
    telegram: TelegramClient,
    chat_id: int | str,
    store: Any,
    row: dict[str, Any],
    recognition: dict[str, Any],
    share_name: str,
    move_config: MoveConfig | None = None,
    emby: Any | None = None,
    openai_classifier: Any | None = None,
    tmdb_resolver: Any | None = None,
) -> tuple[dict[str, Any], bool]:
    tmdb_id = str(recognition.get("tmdb_id") or extract_tmdb_id_from_name(share_name) or "").strip()
    if emby and getattr(emby, "enabled", False) and tmdb_id and hasattr(emby, "find_item_by_tmdb"):
        item = emby.find_item_by_tmdb(tmdb_id)
        if item:
            category = category_for_emby_item(item, emby)
            if category:
                resolved = dict(recognition)
                resolved.update(
                    {
                        "ok": True,
                        "title": str(item.get("Name") or recognition.get("title") or share_name),
                        "type": media_type_for_emby_item(item, category),
                        "category": category,
                        "tmdb_id": tmdb_id,
                        "category_status": "cms_emby_resolved",
                        "share_name": share_name,
                    }
                )
                store.update_recognition(int(row["id"]), resolved, "confident")
                store.update_category(int(row["id"]), category, "selected")
                path = str(item.get("Path") or "")
                if path and hasattr(store, "update_move"):
                    store.update_move(
                        int(row["id"]),
                        "skipped",
                        source_path=path,
                        dest_path=path,
                        category_final=category,
                        error="CMS/Emby 已入库，无需人工分类",
                    )
                parent = None
                try:
                    parent = emby.library_name_for_item(item)
                except Exception:
                    parent = None
                store.update_emby(
                    int(row["id"]),
                    "confirmed",
                    item_id=str(item.get("Id") or ""),
                    title=str(item.get("Name") or ""),
                    path=path,
                    parent=parent or emby_parent_label(item),
                )
                return resolved, False
    resolved = resolve_category_or_prompt(
        telegram,
        chat_id,
        store,
        row,
        recognition,
        share_name,
        openai_classifier=openai_classifier,
        tmdb_resolver=tmdb_resolver,
    )
    return resolved, should_wait_for_category(store.find_by_id(int(row["id"])) if hasattr(store, "find_by_id") else row)


def maybe_request_category_confirmation(
    telegram: TelegramClient,
    chat_id: int | str,
    store: Any,
    row: dict[str, Any],
    recognition_resp: dict,
) -> dict[str, Any]:
    result = normalize_recognition(recognition_resp)
    force_uncertain = result.get("category_status") == "openai_suggested"
    status = "uncertain" if force_uncertain or is_recognition_uncertain(result) else "confident"
    updated = store.update_recognition(int(row["id"]), result, status) or row
    blocked = row_display_blocked_values(row) | row_display_blocked_values(updated)
    if status == "uncertain":
        message = f"CMS 识别不确定：{format_task_label(updated)}\n"
        if result.get("category_suggestion"):
            confidence = as_float(result.get("openai_confidence"), 0.0)
            reason = str(result.get("openai_reason") or "")
            message += f"OpenAI建议：{safe_telegram_text(result.get('category_suggestion'), 120, blocked_values=blocked)}（置信度 {confidence:.2f}）\n"
            if reason:
                message += f"理由：{safe_telegram_text(reason[:80], 120, blocked_values=blocked)}\n"
        message += "请选择建议分类："
        telegram.send_message(
            chat_id,
            safe_telegram_text(message, 320, blocked_values=blocked),
            reply_markup=category_keyboard(int(row["id"])),
        )
    return result


def resolve_category_or_prompt(
    telegram: TelegramClient,
    chat_id: int | str,
    store: Any,
    row: dict[str, Any],
    recognition: dict[str, Any],
    share_name: str,
    openai_classifier: Any | None = None,
    tmdb_resolver: Any | None = None,
) -> dict[str, Any]:
    recognition, should_prompt = resolve_category_with_fallbacks(recognition, share_name, openai_classifier, tmdb_resolver)
    if should_prompt:
        resolved = maybe_request_category_confirmation(
            telegram,
            chat_id,
            store,
            row,
            {"code": 200 if recognition.get("ok") else 500, "data": recognition, "msg": recognition.get("raw_msg")},
        )
        resolved["share_name"] = share_name
        return resolved
    status = str(recognition.get("category_status") or "confident")
    store.update_recognition(int(row["id"]), recognition, status)
    recognition["share_name"] = share_name
    return recognition


def enrich_recognition_from_library_path(
    recognition: dict[str, Any],
    source_dir: Path,
    category: str,
) -> dict[str, Any]:
    enriched = dict(recognition)
    enriched.update(
        {
            "ok": True,
            "category": category,
            "type": enriched.get("type") or media_type_for_category(category),
            "title": enriched.get("title") or source_dir.name,
            "source_path": str(source_dir),
            "tmdb_id": enriched.get("tmdb_id") or extract_tmdb_id_from_name(source_dir.name),
        }
    )
    return enriched


def decide_category_prompt(
    store: Any,
    row: dict[str, Any],
    recognition: dict[str, Any],
    move_config: MoveConfig | None,
    share_name: str,
) -> tuple[dict[str, Any], bool]:
    if not move_config or not is_recognition_uncertain(recognition):
        return recognition, True
    found = find_recent_library_strm_source_dir(move_config, row, recognition, share_name=share_name)
    if found:
        source_dir, category = found
        return enrich_recognition_from_library_path(recognition, source_dir, category), True
    if find_strm_source_dir(move_config, recognition, share_name=share_name):
        return recognition, True
    store.update_recognition(int(row["id"]), recognition, "probing")
    return recognition, False


def parse_category_callback(data: str) -> tuple[int, str] | None:
    parts = str(data or "").split(":")
    if len(parts) != 3 or parts[0] != "cat" or parts[2] not in CATEGORY_LABELS:
        return None
    try:
        return int(parts[1]), parts[2]
    except ValueError:
        return None


def parse_hdhive_callback(data: str) -> tuple[str, str, str] | None:
    parts = str(data or "").split(":")
    if len(parts) == 3 and parts[0] == "hive" and parts[1] in {"cancel", "unlock", "confirm"}:
        return parts[1], parts[2], ""
    if len(parts) != 4 or parts[0] != "hive":
        return None
    if parts[1] not in {"candidate", "filter", "toggle", "single", "subscribe"}:
        return None
    return parts[1], parts[2], parts[3]


def parse_hdhive_subscription_callback(data: str) -> tuple[str, int] | None:
    parts = str(data or "").split(":")
    if len(parts) != 3 or parts[0] != "hsub" or parts[1] not in {"pause", "resume", "delete", "check", "confirm", "filter"}:
        return None
    try:
        return parts[1], int(parts[2])
    except ValueError:
        return None


def format_hdhive_account(account: Any) -> str:
    nickname = safe_telegram_text(account.nickname, 100)
    level = safe_telegram_text(account.level, 60)
    points = safe_telegram_text(account.points, 40)
    quota = "无限制" if account.weekly_free_quota_unlimited else safe_telegram_text(account.weekly_free_quota_remaining, 40)
    return safe_telegram_text(
        f"账号：{nickname}\n等级：{level}\n积分：{points}\n本周免费次数：{quota}",
        360,
    )


def format_hdhive_resources(workflow: HdhiveWorkflow, session_id: str) -> tuple[RichDocument, dict[str, Any]]:
    session = workflow.sessions.get(session_id)
    if session is None:
        raise HdhiveSelectionError("HDHive 操作会话已过期，请重新搜索")
    visible_indexes = workflow.visible_resource_indexes(session_id)
    selectable = set(workflow.selectable_resource_indexes(session_id))
    candidate = next(
        (
            item
            for item in session.candidates
            if item.get("media_type") == session.media_type
            and str(item.get("tmdb_id") or "") == str(session.tmdb_id)
        ),
        {"media_type": session.media_type, "tmdb_id": session.tmdb_id},
    )
    blocks: list = [heading(f"HDHive 资源：{safe_telegram_text(format_hdhive_candidate_label(candidate), 240)}", 2)]
    if not visible_indexes:
        blocks.append(paragraph("当前网盘筛选没有资源。"))
    rows = []
    invalid_details = []
    for index in visible_indexes:
        item = session.resources[index]
        invalid = str(item.validate_status or "").lower() == "invalid"
        cost = "已解锁" if item.is_unlocked else f"积分 {item.unlock_points if item.unlock_points is not None else '未知'}"
        if index not in selectable:
            state = "不可选"
        elif invalid:
            state = "不可用"
        elif index in session.selected_indexes:
            state = "已选"
        else:
            state = "可选"
        extras = []
        resolution = safe_telegram_text("/".join(item.video_resolution) or "", 24)
        if resolution:
            extras.append(resolution)
        extras.append(safe_telegram_text(cost, 40))
        rows.append(
            (
                str(index + 1),
                safe_telegram_text(item.title or "未命名", 48),
                safe_telegram_text(item.pan_type or "未知", 40),
                bold(" · ".join([state, *extras])),
            )
        )
        if invalid and item.validate_message:
            invalid_details.append(
                details(
                    f"资源 #{index + 1} 不可用",
                    (paragraph(safe_telegram_text(f"原因：{item.validate_message}", 160)),),
                )
            )
    if rows:
        blocks.append(table(("#", "资源", "网盘", "状态"), rows, caption=f"共 {len(rows)} 个资源"))
    if invalid_details:
        blocks.append(divider())
        blocks.extend(invalid_details)
    blocks.append(paragraph(italic(f"已选择：{len(session.selected_indexes)} 个。点击资源行选择，再点击解锁。")))
    return RichDocument(tuple(blocks)), hdhive_resource_keyboard(
        session_id,
        session.resources,
        visible_indexes,
        session.selected_indexes,
        workflow.available_pan_types(session_id),
        session.pan_type,
    )


def format_hdhive_subscription_view(
    service: HdhiveSubscriptionService,
    scheduler: HdhiveSubscriptionScheduler | None,
    chat_id: int | str,
) -> tuple[RichDocument, dict[str, Any] | None]:
    subscriptions = service.list(str(chat_id))
    pending_items = []
    items_by_subscription_id: dict[int, list[Any]] = {}
    for subscription in subscriptions:
        items = list(service.store.list_items(subscription.id))
        items_by_subscription_id[int(subscription.id)] = items
        pending_items.extend(item for item in items if item.status == "pending_confirmation")
    snapshot = scheduler.status_snapshot() if scheduler is not None else None
    return (
        format_hdhive_subscriptions(subscriptions, snapshot, pending_items, items_by_subscription_id),
        hdhive_subscriptions_keyboard(subscriptions, pending_items),
    )


def _owned_hdhive_subscription(
    service: HdhiveSubscriptionService,
    subscription_id: int,
    chat_id: int | str,
) -> Any | None:
    subscription = service.store.get_subscription(subscription_id)
    if subscription is None or str(getattr(subscription, "chat_id", "")) != str(chat_id):
        return None
    if str(getattr(subscription, "status", "")).lower() == "deleted":
        return None
    return subscription


def handle_hdhive_subscription_callback(
    data: str,
    callback_id: str,
    chat_id: int | str,
    telegram: TelegramClient,
    service: HdhiveSubscriptionService | None,
    scheduler: HdhiveSubscriptionScheduler | None,
    background_jobs: BackgroundJobCoordinator | None = None,
) -> bool:
    parsed = parse_hdhive_subscription_callback(data)
    if parsed is None:
        return False
    action, target_id = parsed
    if service is None:
        safe_answer_callback_query(telegram, callback_id, "HDHive 订阅未启用", show_alert=True)
        return True
    try:
        if action == "filter":
            if _owned_hdhive_subscription(service, target_id, chat_id) is None:
                raise HdhiveSelectionError("订阅不存在或无权操作")
            with _HDHIVE_PENDING_FILTERS_LOCK:
                _HDHIVE_PENDING_FILTERS[str(chat_id)] = target_id
            safe_answer_callback_query(telegram, callback_id, "请发送集数过滤", show_alert=False)
            telegram.send_message(chat_id, _HDHIVE_FILTER_PROMPT)
            return True
        if action == "pause":
            service.pause(target_id)
            message = "订阅已暂停。"
        elif action == "resume":
            service.resume(target_id)
            message = "订阅已恢复。"
        elif action == "delete":
            service.delete(target_id)
            message = "订阅已删除，已入库内容不会受影响。"
        elif action in {"check", "confirm"} and background_jobs is not None:
            result_holder: dict[str, Any] = {}

            def run_manual_job() -> None:
                result_holder["result"] = service.check(target_id) if action == "check" else service.confirm_item(target_id)

            def send_completion(snapshot: Any) -> None:
                if snapshot.status == "failed":
                    telegram.send_message(chat_id, f"HDHive 订阅操作失败：{safe_telegram_text(snapshot.error, 160)}")
                    return
                result = result_holder["result"]
                items = service.store.list_items(target_id) if action == "check" else []
                if action != "check":
                    confirmed = service.store.get_item(target_id)
                    if confirmed is not None:
                        items = service.store.list_items(confirmed.subscription_id)
                message = format_subscription_check_message(result, items, action=action)
                text, keyboard = format_hdhive_subscription_view(service, scheduler, chat_id)
                telegram.send_rich_message(chat_id, text.with_leading_paragraph(safe_telegram_text(message, 320)), reply_markup=keyboard)

            key = f"hdhive:subscription:{target_id}" if action == "check" else f"hdhive:item:{target_id}"
            description = f"检查 HDHive 订阅 #{target_id}" if action == "check" else f"确认 HDHive 资源 #{target_id}"
            submission = background_jobs.submit(key, run_manual_job, description=description, on_complete=send_completion)
            feedback = {
                "accepted": "已开始检查" if action == "check" else "已开始确认",
                "already_running": "正在处理中",
                "capacity_rejected": "后台任务繁忙",
                "closed": "服务正在关闭",
            }[submission.outcome]
            safe_answer_callback_query(telegram, callback_id, feedback, show_alert=submission.outcome in {"capacity_rejected", "closed"})
            return True
        elif action == "check":
            result = service.check(target_id)
            message = format_subscription_check_message(result, service.store.list_items(target_id), action="check")
        else:
            result = service.confirm_item(target_id)
            confirmed = service.store.get_item(target_id)
            items = service.store.list_items(confirmed.subscription_id) if confirmed is not None else []
            message = format_subscription_check_message(result, items, action="confirm")
        safe_answer_callback_query(telegram, callback_id, "操作完成", show_alert=False)
        text, keyboard = format_hdhive_subscription_view(service, scheduler, chat_id)
        telegram.send_rich_message(chat_id, text.with_leading_paragraph(safe_telegram_text(message, 320)), reply_markup=keyboard)
    except Exception as exc:
        safe_answer_callback_query(telegram, callback_id, "操作失败", show_alert=True)
        telegram.send_message(chat_id, f"HDHive 订阅操作失败：{safe_telegram_text(str(exc), 160)}")
    return True


def handle_hdhive_filter_input(
    text: str,
    chat_id: int | str,
    telegram: TelegramClient,
    service: HdhiveSubscriptionService | None,
    scheduler: HdhiveSubscriptionScheduler | None,
) -> bool:
    if service is None:
        return False
    key = str(chat_id)
    with _HDHIVE_PENDING_FILTERS_LOCK:
        subscription_id = _HDHIVE_PENDING_FILTERS.get(key)
    if subscription_id is None:
        return False
    value = "" if str(text or "").strip().lower() in {"清除", "clear"} else str(text or "").strip()
    try:
        if _owned_hdhive_subscription(service, subscription_id, chat_id) is None:
            with _HDHIVE_PENDING_FILTERS_LOCK:
                _HDHIVE_PENDING_FILTERS.pop(key, None)
            telegram.send_message(chat_id, "订阅不存在或无权操作，请重新打开订阅列表。")
            return True
        parse_episode_filter(value)
        service.set_episode_filter(subscription_id, value)
    except ValueError:
        telegram.send_message(chat_id, f"集数过滤格式不正确。\n{_HDHIVE_FILTER_PROMPT}")
        return True
    except Exception as exc:
        telegram.send_message(chat_id, f"集数过滤设置失败：{safe_telegram_text(str(exc), 160)}")
        return True
    with _HDHIVE_PENDING_FILTERS_LOCK:
        _HDHIVE_PENDING_FILTERS.pop(key, None)
    message = "已清除集数过滤。" if not value else f"已设置集数过滤：{value}"
    text, keyboard = format_hdhive_subscription_view(service, scheduler, chat_id)
    telegram.send_rich_message(chat_id, text.with_leading_paragraph(safe_telegram_text(message, 320)), reply_markup=keyboard)
    return True


def execute_hdhive_unlock(
    workflow: HdhiveWorkflow,
    session_id: str,
    chat_id: int | str,
    callback_id: str,
    telegram: TelegramClient,
    enqueue_unlocked_links: Any | None,
    confirmed: bool,
) -> None:
    try:
        session = workflow.sessions.get(session_id)
        if session is None:
            raise HdhiveSelectionError("HDHive 操作会话已过期，请重新搜索")
        selected_pan_types = {
            session.resources[index].slug: session.resources[index].pan_type.strip().lower()
            for index in session.selected_indexes
            if 0 <= index < len(session.resources)
        }
        results = workflow.unlock(session_id, confirmed=confirmed)
    except HdhiveSelectionError as exc:
        telegram.answer_callback_query(callback_id, safe_telegram_text(str(exc), 160), show_alert=True)
        return
    except HdhiveProxyError as exc:
        telegram.answer_callback_query(callback_id, "HDHive 请求失败", show_alert=True)
        telegram.send_message(chat_id, f"HDHive 请求失败：{safe_telegram_text(exc.message, 160)}")
        return
    success_urls: list[str] = []
    enqueue_error = ""
    for item in results:
        if item.success and item.full_url and selected_pan_types.get(item.slug) == "115":
            success_urls.append(item.full_url)
    enqueued_count = 0
    if success_urls and enqueue_unlocked_links is not None:
        try:
            enqueue_unlocked_links(success_urls, str(chat_id))
            enqueued_count = len(success_urls)
        except Exception as exc:
            LOG.exception("Failed to enqueue unlocked HDHive links")
            enqueue_error = classify_error(exc)
    telegram.answer_callback_query(callback_id, "解锁处理完成", show_alert=False)
    telegram.send_rich_message(
        chat_id,
        format_hdhive_unlock_result(
            results,
            selected_pan_types,
            enqueued_count=enqueued_count,
            enqueue_error=enqueue_error,
        ),
    )


def handle_hdhive_callback(
    data: str,
    callback_id: str,
    chat_id: int | str,
    telegram: TelegramClient,
    workflow: HdhiveWorkflow | None,
    enqueue_unlocked_links: Any | None,
    subscription_service: HdhiveSubscriptionService | None = None,
    subscription_scheduler: HdhiveSubscriptionScheduler | None = None,
) -> bool:
    parsed = parse_hdhive_callback(data)
    if not parsed:
        return False
    action, session_id, argument = parsed
    if workflow is None:
        telegram.answer_callback_query(callback_id, "HDHive 功能未启用", show_alert=True)
        return True
    try:
        session = workflow.sessions.get(session_id)
        if session is None:
            raise HdhiveSelectionError("HDHive 操作会话已过期，请重新搜索")
        if action == "cancel":
            workflow.sessions.remove(session_id)
            telegram.answer_callback_query(callback_id, "已取消", show_alert=False)
            telegram.send_message(chat_id, "已取消 HDHive 操作。")
            return True
        if action == "candidate":
            index = int(argument)
            if index < 0 or index >= len(session.candidates):
                raise HdhiveSelectionError("候选媒体不存在，请重新搜索")
            candidate = session.candidates[index]
            workflow.load_resources(session_id, candidate["media_type"], candidate["tmdb_id"])
            rich_document, keyboard = format_hdhive_resources(workflow, session_id)
            telegram.answer_callback_query(callback_id, "已查询 HDHive 资源", show_alert=False)
            telegram.send_rich_message(chat_id, rich_document, reply_markup=keyboard)
            return True
        if action == "subscribe":
            if subscription_service is None:
                raise HdhiveSelectionError("HDHive 订阅未启用")
            index = int(argument)
            if index < 0 or index >= len(session.candidates):
                raise HdhiveSelectionError("候选媒体不存在，请重新搜索")
            candidate = session.candidates[index]
            if candidate.get("media_type") != "tv":
                raise HdhiveSelectionError("目前只支持订阅剧集")
            subscription = subscription_service.create_from_tmdb(
                str(chat_id), candidate["tmdb_id"], candidate.get("title") or candidate["tmdb_id"]
            )
            telegram.answer_callback_query(callback_id, "已创建订阅", show_alert=False)
            text, keyboard = format_hdhive_subscription_view(subscription_service, subscription_scheduler, chat_id)
            telegram.send_rich_message(chat_id, text.with_leading_paragraph(safe_telegram_text(f"已订阅：{subscription.title}", 160)), reply_markup=keyboard)
            return True
        if action == "filter":
            if argument == "all":
                pan_type = "all"
            else:
                pan_types = workflow.available_pan_types(session_id)
                pan_index = int(argument)
                if pan_index < 0 or pan_index >= len(pan_types):
                    raise HdhiveSelectionError("网盘筛选不存在，请重新查询")
                pan_type = pan_types[pan_index]
            workflow.set_filter(session_id, pan_type)
            rich_document, keyboard = format_hdhive_resources(workflow, session_id)
            telegram.answer_callback_query(callback_id, f"已筛选：{safe_telegram_text(pan_type, 120)}", show_alert=False)
            telegram.send_rich_message(chat_id, rich_document, reply_markup=keyboard)
            return True
        if action in {"toggle", "single"}:
            resource_index = int(argument)
            if action == "single" and resource_index not in workflow.selectable_resource_indexes(session_id):
                raise HdhiveSelectionError("该资源不可选择")
            if action == "single":
                session.selected_indexes = []
            workflow.toggle_selection(session_id, resource_index)
            if action == "single":
                preview = workflow.unlock_preview(session_id)
                if preview.requires_confirmation:
                    telegram.answer_callback_query(callback_id, "需要确认扣费", show_alert=False)
                    telegram.send_rich_message(
                        chat_id,
                        document(
                            heading("HDHive 解锁确认", 2),
                            paragraph(format_hdhive_account(preview.account)),
                            paragraph(f"预计最多消耗积分：{preview.maximum_points}"),
                            paragraph(italic("请确认解锁。")),
                        ),
                        reply_markup=hdhive_confirmation_keyboard(session_id),
                    )
                else:
                    execute_hdhive_unlock(
                        workflow,
                        session_id,
                        chat_id,
                        callback_id,
                        telegram,
                        enqueue_unlocked_links,
                        False,
                    )
                return True
            rich_document, keyboard = format_hdhive_resources(workflow, session_id)
            telegram.answer_callback_query(callback_id, "已更新选择", show_alert=False)
            telegram.send_rich_message(chat_id, rich_document, reply_markup=keyboard)
            return True
        if action == "unlock":
            preview = workflow.unlock_preview(session_id)
            if preview.requires_confirmation:
                telegram.answer_callback_query(callback_id, "需要确认扣费", show_alert=False)
                telegram.send_rich_message(
                    chat_id,
                    document(
                        heading("HDHive 解锁确认", 2),
                        paragraph(format_hdhive_account(preview.account)),
                        paragraph(f"预计最多消耗积分：{preview.maximum_points}"),
                        paragraph(italic("请确认解锁。")),
                    ),
                    reply_markup=hdhive_confirmation_keyboard(session_id),
                )
            else:
                execute_hdhive_unlock(workflow, session_id, chat_id, callback_id, telegram, enqueue_unlocked_links, False)
            return True
        if action == "confirm":
            execute_hdhive_unlock(workflow, session_id, chat_id, callback_id, telegram, enqueue_unlocked_links, True)
            return True
    except (ValueError, IndexError, HdhiveSelectionError) as exc:
        telegram.answer_callback_query(callback_id, safe_telegram_text(str(exc), 160), show_alert=True)
        return True
    except HdhiveProxyError as exc:
        telegram.answer_callback_query(callback_id, "HDHive 请求失败", show_alert=True)
        telegram.send_message(chat_id, f"HDHive 请求失败：{safe_telegram_text(exc.message, 160)}")
        return True
    return True
def remember_manual_parent_category(store: Any, row: dict[str, Any], category: str) -> None:
    if not hasattr(store, "remember_parent_category"):
        return
    try:
        recognition = json.loads(row.get("recognition_json") or "{}")
    except Exception:
        recognition = {}
    if not isinstance(recognition, dict):
        recognition = {}
    parent_id = str(recognition.get("organized_parent_id") or recognition.get("parent_id") or "").strip()
    if parent_id:
        store.remember_parent_category(parent_id, category, source="manual")


def handle_callback_query(
    callback_query: dict,
    telegram: TelegramClient,
    allowed_chat_id: str,
    store: Any,
    emby: EmbyClient | None = None,
    task_store: TaskStore | None = None,
    hdhive_workflow: HdhiveWorkflow | None = None,
    enqueue_unlocked_links: Any | None = None,
    quality_automation: QualityAutomation | None = None,
    hdhive_subscription_service: HdhiveSubscriptionService | None = None,
    hdhive_subscription_scheduler: HdhiveSubscriptionScheduler | None = None,
    max_retries: int = 3,
    background_jobs: BackgroundJobCoordinator | None = None,
) -> None:
    sender_id = ((callback_query.get("from") or {}).get("id"))
    message = callback_query.get("message") or {}
    chat_id = ((message.get("chat") or {}).get("id"))
    if str(chat_id) != str(allowed_chat_id) or str(sender_id) != str(allowed_chat_id):
        LOG.info("Ignoring unauthorized callback chat_id=%s sender_id=%s", chat_id, sender_id)
        return
    callback_id = str(callback_query.get("id") or "")
    data = str(callback_query.get("data") or "")
    if data == "clear_history:cancel":
        telegram.answer_callback_query(callback_id, "已取消清理", show_alert=False)
        return
    if data == "clear_history:confirm":
        removed = store.clear_finished_history()
        write_metrics_snapshot(store, metrics_path_for_store(store))
        telegram.answer_callback_query(callback_id, f"已清理 {removed} 条", show_alert=False)
        telegram.send_message(chat_id, f"已清理 {removed} 条已结束历史记录。正在处理中的任务已保留。")
        return
    quality_action = parse_quality_callback(data)
    if quality_action:
        handle_quality_action_callback(
            *quality_action,
            callback_query,
            telegram,
            chat_id,
            quality_automation,
        )
        return
    if handle_hdhive_subscription_callback(
        data,
        callback_id,
        chat_id,
        telegram,
        hdhive_subscription_service,
        hdhive_subscription_scheduler,
        background_jobs,
    ):
        return
    if handle_hdhive_callback(
        data,
        callback_id,
        chat_id,
        telegram,
        hdhive_workflow,
        enqueue_unlocked_links,
        hdhive_subscription_service,
        hdhive_subscription_scheduler,
    ):
        return
    task_action = parse_task_action_callback(data)
    if task_action:
        action, task_id = task_action
        if handle_task_action_callback(
            action,
            task_id,
            callback_id,
            chat_id,
            telegram,
            task_store,
            store,
            max_retries=max_retries,
        ):
            return
    recheck_row_id = parse_emby_recheck_callback(data)
    if recheck_row_id is not None:
        row = store.find_by_id(recheck_row_id)
        if not row:
            telegram.answer_callback_query(callback_id, "任务不存在或已过期", show_alert=True)
            return
        updated, message = recheck_emby_row(store, row, emby)
        telegram.answer_callback_query(callback_id, "已执行重新确认" if updated else "重新确认未完成", show_alert=False)
        telegram.send_message(chat_id, message)
        return
    parsed = parse_category_callback(data)
    if not parsed:
        telegram.answer_callback_query(callback_id, "不支持的操作", show_alert=True)
        return
    row_id, category_key = parsed
    row = store.find_by_id(row_id)
    if not row:
        telegram.answer_callback_query(callback_id, "任务不存在或已过期", show_alert=True)
        return
    label = CATEGORY_LABELS[category_key]
    status = "skipped" if category_key == "skip" else "selected"
    updated = store.update_category(row_id, None if category_key == "skip" else label, status)
    if updated and category_key != "skip":
        remember_manual_parent_category(store, updated, label)
    if updated and task_store and category_key == "skip":
        task = task_store.upsert_task(
            str(updated.get("share_code") or ""),
            str(updated.get("receive_code") or ""),
            str(updated.get("url") or ""),
        )
        task_store.record_event(
            task.id,
            TaskStage.FAILED,
            TaskStatus.FAILED,
            "已跳过分类，任务停止",
            error_type="category_skipped",
            error_summary="已跳过分类，任务停止",
            submission_id=int(updated["id"]),
            metadata_patch={"submission_id": int(updated["id"])},
            clear_claim=True,
        )
    if updated and task_store and category_key != "skip":
        task = task_store.upsert_task(
            str(updated.get("share_code") or ""),
            str(updated.get("receive_code") or ""),
            str(updated.get("url") or ""),
        )
        task_store.record_event(
            task.id,
            TaskStage.RECOGNIZING,
            TaskStatus.PENDING,
            "已选择分类，重新识别",
            category=label,
            submission_id=int(updated["id"]),
            metadata_patch={"submission_id": int(updated["id"])},
            next_run_at=time.time(),
            clear_claim=True,
        )
    telegram.answer_callback_query(callback_id, f"已记录分类：{label}", show_alert=False)
    if updated:
        telegram.send_message(chat_id, safe_telegram_text(f"已记录分类：{label}\n{format_task_label(updated)}", 240))


def repair_stale_submission(store: Any, row: dict[str, Any], emby: Any | None, move_config: MoveConfig | None = None) -> bool:
    if not emby or not getattr(emby, "enabled", False) or not hasattr(emby, "find_item_by_tmdb"):
        return False
    recognition = parse_recognition_json(row)
    share_name = str(row.get("title") or recognition.get("share_name") or "")
    recognition.setdefault("share_name", share_name)
    tmdb_id = expected_task_tmdb_id(recognition, row)
    if not tmdb_id:
        return False
    item = emby.find_item_by_tmdb(tmdb_id)
    if not item:
        return False
    category = category_for_emby_item(item, emby)
    if not category:
        return False
    item_path = str(item.get("Path") or "")
    item_name = str(item.get("Name") or recognition.get("title") or share_name)
    resolved = dict(recognition)
    resolved.update(
        {
            "ok": True,
            "title": item_name,
            "type": media_type_for_emby_item(item, category),
            "category": category,
            "tmdb_id": tmdb_id,
            "category_status": "cms_emby_resolved",
            "share_name": share_name,
        }
    )
    row_id = int(row["id"])
    store.update_recognition(row_id, resolved, "confident")
    store.update_category(row_id, category, "selected")
    if str(row.get("move_status") or "").lower() != "moved" and hasattr(store, "update_move"):
        store.update_move(
            row_id,
            "skipped",
            source_path=item_path,
            dest_path=item_path,
            category_final=category,
            error="CMS/Emby 已入库，自愈修复",
        )
    try:
        parent = emby.library_name_for_item(item)
    except Exception:
        LOG.debug("Failed to resolve Emby library name during status repair", exc_info=True)
        parent = None
    store.update_emby(
        row_id,
        "confirmed",
        item_id=str(item.get("Id") or ""),
        title=item_name,
        path=item_path,
        parent=parent or emby_parent_label(item),
    )
    if (
        str(row.get("workflow_mode") or "") == "self_share_sync"
        and str(row.get("move_status") or "").lower() == "moved"
        and str(row.get("cleanup_status") or "").lower() not in {"pending", "deleted"}
        and str(row.get("own_share_file_id") or "").strip()
        and hasattr(store, "update_cleanup")
    ):
        store.update_cleanup(row_id, "pending", file_id=str(row.get("own_share_file_id") or ""), error="等待确认后删除 115 转存源")
    return True


def _observe_stranded_self_share_moves(store: Any, move_config: MoveConfig | None, limit: int) -> int:
    if move_config is None:
        return 0
    return enqueue_stranded_self_share_repairs(store, move_config, limit=limit)


def repair_stale_submissions(store: Any, emby: Any | None, move_config: MoveConfig | None = None, limit: int = 50) -> int:
    repaired = 0
    for row in store.stale_for_repair(limit=max(1, int(limit))):
        try:
            if repair_stale_submission(store, row, emby, move_config=move_config):
                repaired += 1
        except Exception:
            LOG.debug("Status repair failed for row id=%s", row.get("id"), exc_info=True)
    return repaired


def start_media_strm_repair_loop(
    cms_state_db_path: str | Path,
    host_strm_root: str | Path,
    direct_domain: str = "",
    interval_seconds: int = 21600,
    limit: int = 200,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """Periodically regenerate missing media-library STRM files.

    CMS cloud_data marks media files with action='STRM' and status=1, but the
    local .strm can disappear while the database still lists it (incremental
    delete events, manual cleanup). CMS then skips rebuilding it during
    auto-organize (洗版 skip). This patrol rebuilds those files from the CMS
    direct-link pick_code.
    """
    interval = max(60, int(interval_seconds))
    limit = max(1, int(limit))
    if interval <= 0:
        return None
    loop_stop_event = stop_event or threading.Event()
    index = CmsCloudDataIndex(cms_state_db_path)

    def loop() -> None:
        while not loop_stop_event.wait(interval):
            try:
                repaired = index.repair_missing_media_strms(
                    host_strm_root,
                    direct_domain=direct_domain,
                    limit=limit,
                )
                if repaired:
                    LOG.info("Media STRM repair regenerated %s missing files", repaired)
            except Exception:
                LOG.debug("Media STRM repair loop failed", exc_info=True)

    thread = threading.Thread(target=loop, name="media-strm-repair", daemon=True)
    thread.start()
    return thread


def _host_media_root(move_config: Any | None) -> str:
    """Map CMS `/media/...` onto the host strm tree (parent of `转存`)."""
    if move_config is None:
        return ""
    paths = list(getattr(move_config, "library_roots", {}).values())
    paths.extend(getattr(move_config, "source_roots", []) or [])
    for path in paths:
        parts = Path(path).parts
        if "转存" in parts:
            return str(Path(*parts[: parts.index("转存")]))
    return ""


def start_self_share_maintenance_loop(
    store: Any,
    cms: Any,
    self_share_config: SelfShareConfig,
    move_config: MoveConfig,
    interval_seconds: int = 15,
    limit: int = 50,
    stop_event: threading.Event | None = None,
    emby: Any | None = None,
    p115: Any | None = None,
    cms_state_db_path: str | Path = "",
    host_strm_root: str | Path = "",
    share_repair_interval_seconds: int = 21600,
    share_repair_limit: int = 200,
) -> threading.Thread | None:
    if interval_seconds <= 0:
        return None
    loop_stop_event = stop_event or threading.Event()
    share_index = CmsCloudDataIndex(cms_state_db_path) if cms_state_db_path else None
    try:
        share_repair_every = max(60, int(share_repair_interval_seconds))
    except (TypeError, ValueError):
        share_repair_every = 21600
    next_share_repair = 0.0

    def loop() -> None:
        nonlocal next_share_repair
        while not loop_stop_event.is_set():
            try:
                moved = _observe_stranded_self_share_moves(store, move_config, limit)
                restored = enqueue_missing_self_share_restores(store, limit=limit)
                if moved:
                    LOG.info("Self-share maintenance queued %s stranded STRM repairs", moved)
                if restored:
                    LOG.info("Self-share maintenance queued %s missing library restores", restored)
                now = time.time()
                if (
                    share_index is not None
                    and p115 is not None
                    and host_strm_root
                    and now >= next_share_repair
                ):
                    next_share_repair = now + share_repair_every
                    domain = ""
                    try:
                        domain = share_index.direct_302_domain()
                    except Exception:
                        LOG.debug("Share STRM repair could not read CMS domain", exc_info=True)
                    repaired = share_index.repair_missing_share_strms(
                        host_strm_root,
                        p115.create_long_share,
                        domain=domain,
                        limit=share_repair_limit,
                    )
                    if repaired:
                        LOG.info("Share STRM repair wrote %s missing library files", repaired)
            except Exception:
                LOG.debug("Self-share maintenance loop failed", exc_info=True)
            if loop_stop_event.wait(interval_seconds):
                break

    thread = threading.Thread(target=loop, name="self-share-maintenance", daemon=True)
    thread.start()
    return thread


# ---- AI 运维助手（pi 基座）：Telegram /助手 命令 + needs_action 自动诊断 ----

_ASSISTANT_DIAGNOSIS_INFLIGHT: set[int] = set()
_ASSISTANT_DIAGNOSIS_LOCK = threading.Lock()
_TG_ASSISTANT_SESSIONS: dict[str, str] = {}
_TG_ASSISTANT_SESSION_LOCK = threading.Lock()
_ASSISTANT_ERROR_RETRY_SECONDS = 6 * 3600


def _chunk_assistant_text(text: str, limit: int = 3800) -> list[str]:
    """Telegram 单条消息上限 4096 字符：按行装箱分段，超长行硬切。"""
    text = str(text or "").strip()
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current.strip():
        chunks.append(current)
    return chunks or [""]


def _telegram_bounded_text(text: str, limit: int = 3800) -> str:
    """编辑消息 / 图注只能塞一条（不能分片）：超长就截断并标注，别让整条因过长被拒。

    必须按整段文本裁前缀，不能拿 `_chunk_assistant_text` 的第一片：那是按行装箱的结果，
    「短标题 + 超长正文」时第一片只有标题，正文会被整段丢掉（0.5.44 实测只留 15 字符）。
    """
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n…（内容过长已截断）"


def _assistant_session_id(chat_id: int | str, session_dir: Path | None = None) -> str:
    """同一 TG 会话的 /助手 复用同一个 pi 会话（多轮追问记得上文）。jsonl 过大则换新会话。"""
    key = str(chat_id)
    with _TG_ASSISTANT_SESSION_LOCK:
        current = _TG_ASSISTANT_SESSIONS.get(key)
        session_id = (
            assistant.resolve_chat_session_id(current, session_dir)
            if session_dir is not None
            else (current or assistant.new_session_id())
        )
        _TG_ASSISTANT_SESSIONS[key] = session_id
        return session_id


def build_assistant_guards(config: Any, self_share_config: Any) -> dict[str, Any]:
    """CMS STRM 守卫状态（从不抛错、进程内缓存 60s），供助手快照诊断 STRM 误删类故障。"""
    workflow_mode = str(getattr(config, "workflow_mode", "direct") or "")
    container = "cloud-media-sync"
    docker_socket = str(getattr(config, "cms_update_docker_socket", "") or "/var/run/docker.sock")
    return {
        "cms_strm_guard": check_cms_strm_guard(
            workflow_mode=workflow_mode, container=container, docker_socket=docker_socket, marker=CMS_STRM_GUARD_MARKER
        ),
        "cms_direct_strm_guard": check_cms_direct_strm_guard(
            workflow_mode=workflow_mode, container=container, docker_socket=docker_socket, marker=CMS_DIRECT_STRM_GUARD_MARKER
        ),
        "cms_os_strm_guard": check_cms_os_strm_guard(
            workflow_mode=workflow_mode, container=container, docker_socket=docker_socket, marker=CMS_OS_STRM_GUARD_MARKER
        ),
    }


def handle_memory_command(
    text: str,
    command: str,
    chat_id: int | str,
    telegram: TelegramClient,
    task_store: Any,
) -> None:
    """/记忆 列出长期记忆（编号）；/忘记 <序号> 删除其中几条（支持 1,3）。"""
    if not assistant.memory_enabled():
        telegram.send_message(chat_id, "AI 助手长期记忆已关闭（PI_ASSISTANT_MEMORY=0）。")
        return
    session_dir = assistant.assistant_session_dir(task_store)
    if command in {"/忘记", "/forget"}:
        first_token = text.split()[0] if text.split() else command
        removed = assistant.delete_memory_entries(
            assistant.parse_memory_indexes(text[len(first_token):]),
            session_dir,
        )
        if not removed:
            telegram.send_message(chat_id, "没有删除：用法是 /忘记 序号（先用 /记忆 看序号）。")
            return
        lines = "\n".join(f"- {safe_telegram_text(entry, 160)}" for entry in removed)
        telegram.send_message(chat_id, f"已删除 {len(removed)} 条记忆：\n{lines}")
        return
    entries = assistant.read_memory_entries(session_dir)
    if not entries:
        telegram.send_message(chat_id, "还没有长期记忆；多聊几轮助手会自己记下来。")
        return
    shown = entries[-25:]
    offset = len(entries) - len(shown)
    body = "\n".join(
        f"{offset + index}. {safe_telegram_text(entry, 160)}" for index, entry in enumerate(shown, start=1)
    )
    header = f"🧠 长期记忆 共 {len(entries)} 条" + (f"，显示最近 {len(shown)} 条：" if offset else "：")
    telegram.send_message(chat_id, f"{header}\n{body}\n\n删除：/忘记 序号")


def handle_assistant_command(
    text: str,
    command: str,
    chat_id: int | str,
    telegram: TelegramClient,
    task_store: Any,
    *,
    engine_enabled: bool = True,
    guards: dict[str, Any] | None = None,
    is_command: bool = True,
) -> None:
    """/助手 [任务号] <问题>：后台线程调用 pi，回复分段发送，不阻塞轮询循环。

    is_command=False 时为免前缀模式（普通文本直接提问）：整条消息即问题，
    仅当以 #数字 开头时解析聚焦任务号。
    """
    if task_store is None:
        telegram.send_message(chat_id, "AI 助手不可用：任务库未初始化。")
        return
    if is_command:
        first_token = text.split()[0] if text.split() else command
        rest = text[len(first_token):].strip() if first_token else ""
        question = rest
    else:
        rest = str(text or "").strip()
        question = rest
    task_id = 0
    match = re.match(r"^#(\d+)\s*(.*)$" if not is_command else r"^#?(\d+)\s*(.*)$", rest, re.S)
    if match:
        task_id = int(match.group(1))
        question = match.group(2).strip()
    if not question:
        question = (
            f"任务 #{task_id} 目前是什么状态？原因是什么？请给出处理建议。"
            if task_id
            else "当前系统整体健康状况如何？有哪些任务需要人工处理？请给出结论和处理建议。"
        )
    question = question[:8000]
    if not assistant.resolve_pi_binary():
        telegram.send_message(
            chat_id,
            "AI 助手未启用：未找到 pi（@earendil-works/pi-coding-agent）。\n"
            "请在容器内安装 pi 并挂载凭据到 /data/pi/agent，或通过 PI_ASSISTANT_BIN 指定路径。",
        )
        return
    try:
        telegram.send_message(chat_id, "🤖 正在分析系统快照，请稍候（约 10-40 秒）…")
    except Exception:
        # 确认语只是安抚；发不出去也要继续回答（api.telegram.org 拖代理时就会走到这）。
        LOG.warning("Assistant acknowledgement send failed; continuing", exc_info=True)

    def work() -> None:
        placeholder_id = None
        sent_first = False
        header = f"🤖 关于任务 #{task_id}：\n"

        def deliver(text: str) -> None:
            """尽力送达：Telegram 抖动时只记日志，绝不让发送失败结束助手线程。"""
            try:
                telegram.send_message(chat_id, text)
            except Exception:
                LOG.warning("Assistant reply delivery failed, content kept in this log:\n%s", text, exc_info=True)

        try:
            # 占位消息只是流式编辑的锚点：发不出去就退化成“最后另发一条”，不该中断分析。
            try:
                resp = telegram.send_message(chat_id, "🤖 正在分析系统快照…")
                placeholder_id = int(((resp or {}).get("result") or {}).get("message_id") or 0) or None
            except Exception:
                LOG.debug("Assistant placeholder send failed; replying without streaming anchor", exc_info=True)
                placeholder_id = None
            telegram.send_chat_action(chat_id)
            snapshot = assistant.build_snapshot(
                task_store,
                engine_enabled=engine_enabled,
                task_id=task_id,
                guards=guards,
            )
            session_dir = assistant.assistant_session_dir(task_store)
            state = {"last_edit": 0.0}

            def on_update(text: str) -> None:
                if not placeholder_id or not text:
                    return
                now = time.time()
                if now - state["last_edit"] < 2.5:
                    return
                state["last_edit"] = now
                try:
                    telegram.edit_message_text(chat_id, placeholder_id, ("🤖 " + text)[:3800] + " …")
                except Exception:
                    LOG.debug("assistant streaming edit failed", exc_info=True)

            # 首个 token 前保持“正在输入”指示
            typing_stop = threading.Event()

            def typing_loop() -> None:
                while not typing_stop.wait(4.0):
                    telegram.send_chat_action(chat_id)

            threading.Thread(target=typing_loop, daemon=True).start()
            try:
                result = assistant.run_pi_stream(
                    assistant.build_user_message(question, snapshot),
                    session_id=_assistant_session_id(chat_id, session_dir),
                    session_dir=session_dir,
                    model=assistant.assistant_model(),
                    timeout=assistant.assistant_timeout(),
                    inject_memory=True,
                    on_update=on_update,
                )
            finally:
                typing_stop.set()
            reply = result["reply"]
            chunks = _chunk_assistant_text(f"{header}{reply}")
            if placeholder_id:
                try:
                    telegram.edit_message_text(chat_id, placeholder_id, chunks[0])
                    sent_first = True
                except Exception:
                    LOG.debug("assistant final edit failed", exc_info=True)
            if not sent_first:
                deliver(chunks[0])
            for chunk in chunks[1:]:
                deliver(chunk)
            assistant.extract_memory_async(question, reply, session_dir)
        except assistant.AssistantError as exc:
            message = f"AI 助手调用失败：{safe_telegram_text(str(exc), 360)}"
            if placeholder_id:
                try:
                    telegram.edit_message_text(chat_id, placeholder_id, message)
                    return
                except Exception:
                    LOG.debug("assistant error edit failed", exc_info=True)
            deliver(message)
        except Exception as exc:
            LOG.debug("Assistant command failed", exc_info=True)
            message = f"AI 助手调用失败：{safe_telegram_text(str(exc), 360)}"
            if placeholder_id:
                try:
                    telegram.edit_message_text(chat_id, placeholder_id, message)
                    return
                except Exception:
                    LOG.debug("assistant error edit failed", exc_info=True)
            deliver(message)

    threading.Thread(target=work, name="tg-assistant", daemon=True).start()


def run_assistant_diagnosis_sweep(
    task_store: Any,
    telegram: TelegramClient,
    allowed_chat_id: str,
    config: Any,
    self_share_config: Any,
    *,
    engine_enabled: bool = True,
    max_retries: int = 3,
    max_per_sweep: int = 2,
    guards: dict[str, Any] | None = None,
) -> int:
    """扫一轮 needs_action 任务，为原因未诊断过的任务跑 AI 诊断（同步、串行）。

    返回本轮启动诊断的任务数。诊断结果写任务 metadata 并推送到 TG；同一
    事件只诊断一次，失败 6 小时后才重试，避免打爆 LLM 配额。
    """
    if task_store is None:
        return 0
    if guards is None:
        guards = build_assistant_guards(config, self_share_config)
    diagnosed = 0
    repaired = 0
    for task in task_store.list_open_tasks():
        status_value = getattr(getattr(task, "status", ""), "value", getattr(task, "status", ""))
        if str(status_value) != str(TaskStatus.NEEDS_ACTION.value):
            continue
        task_id = int(task.id)
        with _ASSISTANT_DIAGNOSIS_LOCK:
            if task_id in _ASSISTANT_DIAGNOSIS_INFLIGHT:
                continue
        metadata = getattr(task, "metadata", {}) or {}
        existing = metadata.get(DIAGNOSIS_META_KEY) if isinstance(metadata, dict) else None
        latest_event = assistant.diagnosis_event_id(task_store, task_id)
        needs_diagnosis = True
        last_diagnosed = float((existing or {}).get("diagnosed_at") or 0) if isinstance(existing, dict) else 0.0
        cooldown = assistant.diagnosis_cooldown_seconds()
        reason = assistant.diagnosis_reason(task, task_store)
        ruled = assistant.rule_diagnosis(task, task_store)
        if ruled:
            needs_diagnosis = False
            if not (isinstance(existing, dict) and existing.get("reply") == ruled):
                merged = dict(existing) if isinstance(existing, dict) else {}
                merged.update(
                    {
                        "event_id": latest_event,
                        "reason": reason,
                        "reply": ruled,
                        "diagnosed_at": time.time(),
                        "rule": True,
                    }
                )
                merged.pop("error", None)
                try:
                    task_store.patch_metadata(task_id, {DIAGNOSIS_META_KEY: merged})
                    telegram.send_message(allowed_chat_id, f"🤖 任务 #{task_id} 已按规则结案，结论写在任务详情。")
                except Exception:
                    LOG.debug("Assistant rule diagnosis not stored", exc_info=True)
        elif assistant._task_looks_share_risk(task, task_store) and isinstance(existing, dict) and existing.get("reply"):
            needs_diagnosis = False
        elif isinstance(existing, dict) and existing.get("error"):
            if time.time() < last_diagnosed + _ASSISTANT_ERROR_RETRY_SECONDS:
                needs_diagnosis = False
        elif (
            isinstance(existing, dict)
            and existing.get("reply")
            and reason
            and str(existing.get("reason") or "") == reason
        ):
            needs_diagnosis = False
        elif isinstance(existing, dict) and int(existing.get("event_id") or 0) == latest_event:
            needs_diagnosis = False
        elif cooldown > 0 and last_diagnosed and time.time() < last_diagnosed + cooldown:
            needs_diagnosis = False
        if needs_diagnosis and diagnosed < max_per_sweep:
            with _ASSISTANT_DIAGNOSIS_LOCK:
                _ASSISTANT_DIAGNOSIS_INFLIGHT.add(task_id)
            diagnosed += 1
            try:
                snapshot = assistant.build_snapshot(
                    task_store,
                    engine_enabled=engine_enabled,
                    max_retries=max_retries,
                    task_id=task_id,
                    guards=guards,
                )
                result = assistant.run_pi(
                    assistant.build_user_message(f"任务 #{task_id} {AUTO_DIAGNOSIS_QUESTION}", snapshot),
                    session_id=assistant.new_session_id(),
                    session_dir=assistant.assistant_session_dir(task_store),
                    model=assistant.assistant_model(),
                    timeout=assistant.assistant_timeout(),
                    tools=assistant.tools_enabled(),
                    automation=True,
                )
                merged = dict(existing) if isinstance(existing, dict) else {}
                merged.update(
                    {
                        "event_id": latest_event,
                        "reason": reason,
                        "reply": result["reply"],
                        "diagnosed_at": time.time(),
                    }
                )
                merged.pop("error", None)
                task_store.patch_metadata(task_id, {DIAGNOSIS_META_KEY: merged})
                LOG.info("Assistant auto-diagnosis stored for task %s", task_id)
                try:
                    telegram.send_message(
                        allowed_chat_id,
                        f"🤖 任务 #{task_id} 已诊断，结论写在任务详情。",
                    )
                except Exception:
                    LOG.debug("Assistant diagnosis telegram notify failed", exc_info=True)
            except assistant.AssistantError as ex:
                LOG.warning("Assistant auto-diagnosis failed for task %s: %s", task_id, ex)
                try:
                    merged = dict(existing) if isinstance(existing, dict) else {}
                    merged.update(
                        {
                            "event_id": latest_event,
                            "error": str(ex)[:300],
                            "diagnosed_at": time.time(),
                        }
                    )
                    task_store.patch_metadata(task_id, {DIAGNOSIS_META_KEY: merged})
                except Exception:
                    LOG.debug("Assistant diagnosis error marker not stored", exc_info=True)
            except Exception:
                LOG.debug("Assistant auto-diagnosis crashed for task %s", task_id, exc_info=True)
            finally:
                with _ASSISTANT_DIAGNOSIS_LOCK:
                    _ASSISTANT_DIAGNOSIS_INFLIGHT.discard(task_id)
        if maybe_auto_repair_task(
            task_store,
            task_id,
            telegram,
            allowed_chat_id,
            max_retries=max_retries,
        ):
            repaired += 1
    if repaired:
        LOG.info("Assistant auto-repair applied to %s tasks", repaired)
    return diagnosed


def maybe_auto_repair_task(
    task_store: Any,
    task_id: int,
    telegram: TelegramClient,
    allowed_chat_id: str,
    *,
    max_retries: int = 3,
) -> bool:
    """诊断完成后，对安全动作自动入队。失败静默，返回是否成功执行。"""
    if not assistant.auto_repair_enabled():
        return False
    task = task_store.find_task(task_id)
    if task is None:
        return False
    status_value = getattr(getattr(task, "status", ""), "value", getattr(task, "status", ""))
    if str(status_value) != str(TaskStatus.NEEDS_ACTION.value):
        return False
    action = assistant.choose_auto_repair_action(task, task_store, max_retries=max_retries)
    diagnosis = dict(((task.metadata or {}).get(DIAGNOSIS_META_KEY) or {}) if isinstance(task.metadata, dict) else {})
    if not action:
        tried = assistant.tried_auto_repair_actions(diagnosis)
        if tried and not diagnosis.get("auto_repair_exhausted_at"):
            diagnosis["auto_repair_exhausted_at"] = time.time()
            try:
                task_store.patch_metadata(task_id, {DIAGNOSIS_META_KEY: diagnosis})
            except Exception:
                LOG.debug("Assistant auto-repair exhausted metadata not stored", exc_info=True)
            try:
                telegram.send_message(
                    allowed_chat_id,
                    f"🤖 任务 #{task_id} 已自动试过 {' / '.join(tried)}，仍需人工。",
                )
            except Exception:
                LOG.debug("Assistant auto-repair exhausted telegram notify failed", exc_info=True)
        return False
    result = apply_task_action(
        task_store,
        task_id,
        action,
        max_retries=max_retries,
        actor="AI助手自动修复",
    )
    tried = assistant.tried_auto_repair_actions(diagnosis)
    if result.applied and action not in tried:
        tried.append(action)
    diagnosis.update(
        {
            "auto_repair_action": action,
            "auto_repair_applied": bool(result.applied),
            "auto_repair_reason": str(result.reason or "")[:300],
            "auto_repair_at": time.time(),
            "auto_repair_tried": tried,
        }
    )
    try:
        task_store.patch_metadata(task_id, {DIAGNOSIS_META_KEY: diagnosis})
    except Exception:
        LOG.debug("Assistant auto-repair metadata not stored", exc_info=True)
    if result.applied:
        LOG.info("Assistant auto-repair %s on task %s: %s", action, task_id, result.reason)
        try:
            telegram.send_message(
                allowed_chat_id,
                f"🛠️ AI 已自动执行 {action} · 任务 #{task_id}\n{result.reason}",
            )
        except Exception:
            LOG.debug("Assistant auto-repair telegram notify failed", exc_info=True)
        return True
    LOG.info("Assistant auto-repair skipped task %s action=%s: %s", task_id, action, result.reason)
    return False


def start_assistant_watch_loop(
    task_store: Any,
    telegram: TelegramClient,
    allowed_chat_id: str,
    config: Any,
    self_share_config: Any,
    *,
    engine_enabled: bool = True,
    max_retries: int = 3,
    interval_seconds: int | float | None = None,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """兜底巡检循环：定期扫描 needs_action 任务并自动跑 AI 诊断。

    PI_ASSISTANT_AUTO_DIAGNOSIS=0 关闭诊断；PI_ASSISTANT_AUTO_REPAIR=0 关闭自动修复。
    """
    interval = float(interval_seconds) if interval_seconds is not None else assistant.watch_interval_seconds()
    if task_store is None or interval <= 0 or not assistant.auto_diagnosis_enabled():
        return None
    loop_stop_event = stop_event or threading.Event()

    def loop() -> None:
        while not loop_stop_event.is_set():
            try:
                run_assistant_diagnosis_sweep(
                    task_store,
                    telegram,
                    allowed_chat_id,
                    config,
                    self_share_config,
                    engine_enabled=engine_enabled,
                    max_retries=max_retries,
                )
                # 顺手清理过期 pi 会话文件（保留 7 天 / 最多 300 个）。
                assistant.prune_assistant_sessions(assistant.assistant_session_dir(task_store))
            except Exception:
                LOG.exception("Assistant watch sweep failed")
            if loop_stop_event.wait(interval):
                break

    thread = threading.Thread(target=loop, name="assistant-watch", daemon=True)
    thread.start()
    return thread


def send_emby_timeout(telegram: TelegramClient, chat_id: int | str, store: Any, row: dict[str, Any]) -> None:
    updated = store.update_emby(int(row["id"]), "timeout") or row
    telegram.send_message(
        chat_id,
        f"CMS 已提交，但暂未在 Emby 确认入库：{safe_telegram_text(format_task_label(updated), 160)}\n可以稍后用 /status 查看，或到 Emby/CMS 后台确认。",
    )

RUNNABLE_TASK_STAGES = {
    TaskStage.RECEIVED,
    TaskStage.ORGANIZING,
    TaskStage.RECOGNIZING,
    TaskStage.OWN_SHARE_CREATED,
    TaskStage.SHARE_SYNC_SUBMITTED,
    TaskStage.STRM_READY,
    TaskStage.MOVED,
    TaskStage.EMBY_CONFIRMED,
    TaskStage.CLEANED,
}
RETRY_STAGE_METADATA_KEYS = ("retry_stage", "last_actionable_stage", "failed_stage", "retry_from_stage")


def retry_stage_for_intake(task) -> TaskStage:
    if task.current_stage in RUNNABLE_TASK_STAGES:
        return task.current_stage
    for key in RETRY_STAGE_METADATA_KEYS:
        raw = task.metadata.get(key)
        if not raw:
            continue
        try:
            stage = TaskStage(str(raw))
        except ValueError:
            continue
        if stage in RUNNABLE_TASK_STAGES:
            return stage
    return TaskStage.RECEIVED


def completion_drift_retry_stage(task, submission: dict[str, Any] | None = None) -> TaskStage | None:
    if task.status != TaskStatus.SUCCEEDED or task.current_stage != TaskStage.CLEANED:
        return None
    dest_path = str(task.metadata.get("dest_path") or "").strip()
    if not dest_path:
        return None
    dest = safe_resolve(Path(dest_path))
    if submission and str(submission.get("workflow_mode") or "") == "self_share_sync":
        required_relative_path = ""
        if task.metadata.get("direct_file_share"):
            required_relative_path = str(task.metadata.get("direct_file_share_relative_path") or "").strip()
        if not validate_self_share_strm_destination(dest, submission, required_relative_path):
            return None
        return TaskStage.EMBY_CONFIRMED
    if dest.exists() and (dest.is_file() or has_strm_file(dest)):
        return None
    return TaskStage.EMBY_CONFIRMED


def format_task_snapshot(task) -> str:
    title = task_display_title(task, 160)
    return f"#{task.id} {title}｜{stage_display_name(task.current_stage)}｜{task.status.value}"


def format_task_intake_reply(task) -> str:
    blocked = task_display_blocked_values(task)
    if task.metadata.get("retry_from_stage") == TaskStage.CLEANED.value and task.metadata.get("retry_stage"):
        return f"任务已重新检查入库状态：{format_task_snapshot(task)}"
    if task.status == TaskStatus.SUCCEEDED and task.current_stage == TaskStage.CLEANED:
        parent = safe_telegram_text(task.metadata.get("emby_parent") or "", 160, blocked_values=blocked)
        dest = safe_telegram_text(task.metadata.get("dest_path") or "", 240, blocked_values=blocked)
        suffix = f"\n媒体库：{parent}\n路径：{dest}" if parent or dest else ""
        return safe_telegram_text(f"任务已完成：{format_task_snapshot(task)}{suffix}", 600, blocked_values=blocked)
    if task.status in {TaskStatus.FAILED, TaskStatus.NEEDS_ACTION}:
        return safe_telegram_text(
            f"任务需要处理：{format_task_snapshot(task)}\n原因：{safe_telegram_text(task.error_summary or '无详细错误', 200, blocked_values=blocked)}",
            600,
            blocked_values=blocked,
        )
    if task.status in {TaskStatus.PENDING, TaskStatus.RUNNING}:
        return f"任务处理中/已在队列中：{format_task_snapshot(task)}"
    return f"任务已接收：{format_task_snapshot(task)}"


def sync_cms_status_task_event(task_store: TaskStore | None, row: dict[str, Any], status: str, title: str | None = None):
    row_for_task = dict(row)
    if title:
        row_for_task["title"] = title
    normalized = str(status or "").lower()
    task_status = TaskStatus.SUCCEEDED if is_terminal_status(normalized) and normalized not in {"failed", "error"} else TaskStatus.RUNNING
    if normalized in {"failed", "error"}:
        task_status = TaskStatus.FAILED
    return _sync_task_store(
        "cms_status",
        record_submission_event,
        task_store,
        row_for_task,
        TaskStage.ORGANIZED,
        task_status,
        f"CMS 状态：{status or 'unknown'}",
        error_summary=str(row.get("last_error") or "") if task_status == TaskStatus.FAILED else "",
    )


def sync_needs_action_task_event(task_store: TaskStore | None, row: dict[str, Any], reason: str):
    return _sync_task_store(
        "needs_action",
        record_submission_event,
        task_store,
        row,
        TaskStage.NEEDS_ACTION,
        TaskStatus.NEEDS_ACTION,
        reason,
        error_summary=reason,
    )


def sync_self_share_task_events(task_store: TaskStore | None, row: dict[str, Any]) -> None:
    if not task_store:
        return
    if row.get("own_share_code"):
        _sync_task_store(
            "own_share_created",
            record_submission_event,
            task_store,
            row,
            TaskStage.OWN_SHARE_CREATED,
            TaskStatus.SUCCEEDED,
            "已创建自有 115 分享",
        )
    if str(row.get("share_sync_status") or "").lower() in {"submitted", "restore_submitted"}:
        _sync_task_store(
            "share_sync_submitted",
            record_submission_event,
            task_store,
            row,
            TaskStage.SHARE_SYNC_SUBMITTED,
            TaskStatus.RUNNING,
            "已提交 CMS 分享同步",
        )


def sync_strm_ready_task_event(task_store: TaskStore | None, row: dict[str, Any], move_plan: MovePlan) -> None:
    if not task_store:
        return
    if move_plan.status in {"pending", "conflict"}:
        _sync_task_store(
            "strm_ready",
            record_submission_event,
            task_store,
            row,
            TaskStage.STRM_READY,
            TaskStatus.RUNNING,
            "已找到 STRM 源目录",
        )
    elif move_plan.status == "error":
        _sync_task_store(
            "strm_ready_failed",
            record_submission_event,
            task_store,
            row,
            TaskStage.STRM_READY,
            TaskStatus.FAILED,
            move_plan.reason,
            error_summary=move_plan.reason,
        )


def sync_move_task_event(task_store: TaskStore | None, row: dict[str, Any]):
    move_status = str(row.get("move_status") or "").lower()
    if move_status == "moved":
        return _sync_task_store(
            "moved",
            record_submission_event,
            task_store,
            row,
            TaskStage.MOVED,
            TaskStatus.SUCCEEDED,
            f"STRM 已移动：{row.get('dest_path') or '-'}",
        )
    if move_status in {"error", "failed"}:
        reason = str(row.get("move_error") or "STRM 移动失败")
        return _sync_task_store(
            "move_failed",
            record_submission_event,
            task_store,
            row,
            TaskStage.MOVED,
            TaskStatus.FAILED,
            reason,
            error_summary=reason,
        )
    return None


def sync_emby_task_event(task_store: TaskStore | None, row: dict[str, Any]):
    emby_status = str(row.get("emby_status") or "").lower()
    if emby_status == "confirmed":
        return _sync_task_store(
            "emby_confirmed",
            record_submission_event,
            task_store,
            row,
            TaskStage.EMBY_CONFIRMED,
            TaskStatus.SUCCEEDED,
            f"Emby 已确认：{safe_telegram_text(format_task_label(row), 160)}",
        )
    if emby_status == "timeout":
        return _sync_task_store(
            "emby_timeout",
            record_submission_event,
            task_store,
            row,
            TaskStage.EMBY_CONFIRMED,
            TaskStatus.FAILED,
            "Emby 确认超时",
            error_summary="Emby 确认超时",
        )
    if emby_status == "disabled":
        return _sync_task_store(
            "emby_disabled",
            record_submission_event,
            task_store,
            row,
            TaskStage.EMBY_CONFIRMED,
            TaskStatus.NEEDS_ACTION,
            "Emby 确认未启用",
            error_summary="Emby 确认未启用",
        )
    return None


def sync_cleanup_task_event(task_store: TaskStore | None, row: dict[str, Any]):
    if str(row.get("cleanup_status") or "").lower() != "deleted":
        return None
    return _sync_task_store(
        "cleaned",
        record_submission_event,
        task_store,
        row,
        TaskStage.CLEANED,
        TaskStatus.SUCCEEDED,
        "115 转存源已删除，自有分享保留",
    )
def parse_task_action_callback(data: str) -> tuple[str, int] | None:
    parts = str(data or "").split(":")
    if len(parts) != 2 or parts[0] not in {"task_detail", "task_retry", "task_emby", "task_restore", "task_reprocess", "task_resume_organizing", "task_update"}:
        return None
    try:
        return parts[0], int(parts[1])
    except ValueError:
        return None


def parse_quality_callback(data: str) -> tuple[str, int, str, str] | None:
    value = str(data or "")
    parts = value.split(":")
    if len(value) > 64 or len(parts) != 5 or parts[0] != "quality":
        return None
    if parts[1] not in {"execute", "reprocess", "snooze", "ignore", "resume"}:
        return None
    if not re.fullmatch(r"[a-z0-9_]+", parts[3]) or not re.fullmatch(r"[0-9]+", parts[4]):
        return None
    try:
        task_id = int(parts[2])
    except (TypeError, ValueError):
        return None
    return (parts[1], task_id, parts[3], parts[4]) if task_id > 0 else None


def _quality_rows_for_telegram(quality_automation: QualityAutomation | None) -> list[dict[str, Any]]:
    if quality_automation is None:
        return []
    try:
        return quality_items(
            quality_automation.store,
            limit=100,
            quality_automation=quality_automation,
        )
    except Exception:
        LOG.exception("Failed to build Telegram quality queue")
        return []


def send_quality_manual_queue(
    telegram: Any,
    chat_id: int | str,
    quality_automation: QualityAutomation | None,
    *,
    message_id: int | str | None = None,
) -> None:
    rows = _quality_rows_for_telegram(quality_automation)
    text = format_quality_scan_summary(rows)
    if message_id is not None and hasattr(telegram, "edit_message_text"):
        try:
            telegram.edit_message_text(chat_id, message_id, text)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                # Queue renders identically (no-op action on a stale copy, busy
                # task, ...). Telegram rejects the identical edit; re-sending
                # would spawn a duplicate that carries the same live buttons,
                # so every press on any copy duplicates the message again.
                LOG.info("Quality queue unchanged; leaving message %s as-is", message_id)
                return
            LOG.warning("Failed to refresh Telegram quality message", exc_info=True)
    telegram.send_message(chat_id, text)


def handle_quality_action_callback(
    action: str,
    task_id: int,
    rule_id: str,
    rule_version: str,
    callback_query: dict[str, Any],
    telegram: Any,
    chat_id: int | str,
    quality_automation: QualityAutomation | None,
) -> bool:
    callback_id = str(callback_query.get("id") or "")
    if quality_automation is None:
        safe_answer_callback_query(telegram, callback_id, "质量巡检未启用", show_alert=True)
        return True
    result = quality_automation.manual_action(
        task_id,
        rule_id,
        action,
        f"telegram:{chat_id}",
        rule_version=rule_version,
    )
    status = str(result.get("status") or "")
    messages = {
        "queued": "已入队",
        "snoozed": "已暂缓 24 小时",
        "ignored": "已忽略",
        "resumed": "已恢复评估",
        "viewed": "已查看",
        "conflict": "任务状态已变化，请重新发送 /quality",
        "rejected": "规则或操作已过期，请重新发送 /quality",
        "not_found": "任务不存在或已过期",
        "invalid": "操作参数无效",
    }
    feedback = messages.get(status, "质量操作未完成")
    safe_answer_callback_query(telegram, callback_id, feedback, show_alert=status not in {"queued", "snoozed", "ignored", "resumed", "viewed"})
    send_quality_manual_queue(
        telegram,
        chat_id,
        quality_automation,
        message_id=((callback_query.get("message") or {}).get("message_id")),
    )
    return True


def _series_update_target_identity(
    target_task: Any | None,
    store: Any | None,
) -> tuple[dict[str, Any], dict[str, Any], str, str, str] | None:
    if target_task is None or store is None:
        return None
    if target_task.status != TaskStatus.SUCCEEDED or target_task.current_stage != TaskStage.CLEANED:
        return None
    if str(target_task.claimed_by or "").strip():
        return None
    try:
        if isinstance(store, WorkflowRowAdapter):
            target_row = store.row_for_task(target_task)
        else:
            submission_id = target_task.submission_id or target_task.metadata.get("submission_id")
            if submission_id in (None, ""):
                return None
            target_row = store.find_by_id(int(submission_id))
    except (TypeError, ValueError):
        return None
    if not target_row or str(target_row.get("workflow_mode") or "") != "self_share_sync":
        return None
    try:
        recognition = json.loads(str(target_row.get("recognition_json") or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        recognition = {}
    if not isinstance(recognition, dict):
        recognition = {}
    tmdb_id = str(
        target_task.tmdb_id
        or target_task.metadata.get("tmdb_id")
        or recognition.get("tmdb_id")
        or ""
    ).strip()
    category = str(
        target_task.category
        or target_task.metadata.get("category")
        or target_row.get("category_final")
        or target_row.get("category_choice")
        or recognition.get("category")
        or ""
    ).strip()
    if category not in {"国产电视", "外国电视", "番剧"} or not tmdb_id:
        return None
    if str(recognition.get("type") or "").strip() != "tv":
        return None
    title = str(target_task.title or target_row.get("title") or recognition.get("title") or "").strip()
    canonical_recognition = dict(recognition)
    canonical_recognition.update(
        {
            "title": title,
            "tmdb_id": tmdb_id,
            "category": category,
            "type": "tv",
        }
    )
    return target_row, canonical_recognition, title, tmdb_id, category


def _park_series_update_checkpoint(
    task: Any | None,
    task_store: TaskStore,
    *,
    source: str,
) -> Any | None:
    if (
        task is None
        or task.current_stage != TaskStage.RECEIVED
        or task.status not in {TaskStatus.PENDING, TaskStatus.RUNNING}
        or task.next_run_at >= 0
    ):
        return None
    if str(task.claimed_by or "").strip() or str(task.claim_token or "").strip():
        return None
    return task_store.compare_and_set_transition(
        task.id,
        task.current_stage,
        {task.status},
        require_unclaimed=True,
        target_stage=TaskStage.NEEDS_ACTION,
        target_status=TaskStatus.NEEDS_ACTION,
        target_event_message=f"{source}追更准备中断，请重新发起",
        next_run_at=-1,
        clear_claim=True,
        expected_updated_at=task.updated_at,
    )


@contextmanager
def _series_update_share_lock(task_store: TaskStore, key: ShareKey):
    lock_key = (
        str(task_store.db_path.expanduser().resolve(strict=False)),
        key.share_code,
        key.receive_code,
    )
    with _SERIES_UPDATE_LOCKS_GUARD:
        lock = _SERIES_UPDATE_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _SERIES_UPDATE_LOCKS[lock_key] = lock
    with lock:
        yield


def start_series_update_from_link(
    target_task: Any | None,
    key: ShareKey,
    link: str,
    chat_id: int | str,
    store: Any | None,
    task_store: TaskStore | None,
    *,
    source: str,
) -> tuple[Any | None, str]:
    if task_store is None:
        return None, "not_eligible"
    with _series_update_share_lock(task_store, key):
        return _start_series_update_from_link_locked(
            target_task,
            key,
            link,
            chat_id,
            store,
            task_store,
            source=source,
        )


def _start_series_update_from_link_locked(
    target_task: Any | None,
    key: ShareKey,
    link: str,
    chat_id: int | str,
    store: Any | None,
    task_store: TaskStore,
    *,
    source: str,
) -> tuple[Any | None, str]:
    target_identity = _series_update_target_identity(target_task, store)
    if target_identity is None or target_task is None:
        return None, "not_eligible"
    target_row, recognition, title, tmdb_id, category = target_identity
    if isinstance(store, WorkflowRowAdapter):
        return store.start_series_update_child(
            target_task,
            key,
            link,
            str(chat_id or ""),
            recognition=recognition,
            title=title,
            tmdb_id=tmdb_id,
            category=category,
            source=source,
        )

    child = task_store.get_or_create_share_task(
        key.share_code,
        key.receive_code,
        link,
        chat_id=str(chat_id or ""),
    )
    parent_value = child.metadata.get("series_update_parent_task_id")
    if parent_value not in (None, ""):
        try:
            same_parent = int(parent_value) == int(target_task.id)
        except (TypeError, ValueError):
            same_parent = False
        if not same_parent:
            return None, "source_conflict"
    else:
        same_parent = False
    if str(child.claimed_by or "").strip() or str(child.claim_token or "").strip():
        return None, "source_busy"
    if same_parent and child.status in {TaskStatus.PENDING, TaskStatus.RUNNING}:
        if child.next_run_at >= 0:
            return child, "already_started"
        parked = _park_series_update_checkpoint(child, task_store, source=source)
        return parked or task_store.find_task(child.id), "failed"
    child_row = store.find_by_key(key) if store is not None else None
    if str(child.metadata.get("own_share_code") or "").strip() or str(
        (child_row or {}).get("own_share_code") or ""
    ).strip():
        return None, "source_conflict"

    try:
        previous_requested = int(child.metadata.get("update_requested_run") or 0)
        previous_received = int(child.metadata.get("update_received_run") or 0)
    except (TypeError, ValueError):
        previous_requested = previous_received = 0
    update_run = max(previous_requested, previous_received) + 1
    started_at = time.time()
    frozen = task_store.compare_and_set_transition(
        child.id,
        child.current_stage,
        {child.status},
        require_unclaimed=True,
        target_stage=TaskStage.RECEIVED,
        target_status=TaskStatus.PENDING,
        target_event_message=f"{source}绑定历史剧集，准备子任务提交记录",
        metadata_patch={
            "series_update_parent_task_id": int(target_task.id),
            "series_update_parent_submission_id": int(target_row["id"]),
            "update_requested_run": update_run,
            "update_received_run": update_run - 1,
            "update_started_at": started_at,
            "previous_own_share_code": str(target_row.get("own_share_code") or ""),
            "force_reprocess": True,
            "reprocess_started_at": started_at,
            "recognition": recognition,
            "title": title,
            "tmdb_id": tmdb_id,
            "category": category,
        },
        metadata_delete_keys=reprocess_delete_keys_for(child) + ("series_update_checkpoint",),
        next_run_at=-1,
        clear_errors=True,
        clear_claim=True,
        expected_updated_at=child.updated_at,
    )
    if frozen is None:
        current = task_store.find_task(child.id)
        if current and (str(current.claimed_by or "").strip() or str(current.claim_token or "").strip()):
            return None, "source_busy"
        current_parent = current.metadata.get("series_update_parent_task_id") if current else None
        try:
            current_same_parent = current_parent not in (None, "") and int(current_parent) == int(target_task.id)
        except (TypeError, ValueError):
            current_same_parent = False
        if current_parent not in (None, "") and not current_same_parent:
            return None, "source_conflict"
        if current and current_same_parent and current.status in {
            TaskStatus.PENDING,
            TaskStatus.RUNNING,
        }:
            if current.next_run_at >= 0:
                return current, "already_started"
            parked = _park_series_update_checkpoint(current, task_store, source=source)
            return parked or task_store.find_task(current.id), "failed"
        return current, "failed"

    preparation_error = ""
    preparation_conflict = ""
    prepared = None
    try:
        prepared = store.prepare_series_update_child(
            int(target_row["id"]),
            key,
            link,
            canonical_title=title,
            canonical_tmdb_id=tmdb_id,
            canonical_category=category,
            canonical_recognition=recognition,
            expected_child_exists=child_row is not None,
            expected_child_id=int(child_row["id"]) if child_row is not None else None,
            expected_child_updated_at=float(child_row["updated_at"]) if child_row is not None else None,
        )
    except SeriesUpdateSourceConflict as exc:
        preparation_conflict = str(exc)
    except BaseException as exc:
        preparation_error = str(exc)
        LOG.exception("Failed to prepare explicit series update child")
    if preparation_conflict:
        conflicted = task_store.record_event(
            frozen.id,
            TaskStage.NEEDS_ACTION,
            TaskStatus.NEEDS_ACTION,
            f"{source}绑定历史剧集冲突：{preparation_conflict}",
            error_type="series_update_source_conflict",
            error_summary=preparation_conflict,
            next_run_at=-1,
            clear_claim=True,
            expected_stage=TaskStage.RECEIVED,
            expected_status=TaskStatus.PENDING,
            expected_updated_at=frozen.updated_at,
        )
        return conflicted or task_store.find_task(frozen.id), "source_conflict"
    if prepared is None:
        summary = preparation_error or "子任务提交记录准备失败"
        failed = task_store.record_event(
            frozen.id,
            TaskStage.NEEDS_ACTION,
            TaskStatus.NEEDS_ACTION,
            f"{source}绑定历史剧集失败：{summary}",
            error_type="series_update_prepare_failed",
            error_summary=summary,
            next_run_at=-1,
            clear_claim=True,
            expected_stage=TaskStage.RECEIVED,
            expected_status=TaskStatus.PENDING,
            expected_updated_at=frozen.updated_at,
        )
        return failed or task_store.find_task(frozen.id), "failed"

    activated = task_store.record_event(
        frozen.id,
        TaskStage.RECEIVED,
        TaskStatus.PENDING,
        f"{source}绑定历史剧集，子任务已入队",
        title=title or None,
        tmdb_id=tmdb_id,
        category=category,
        submission_id=int(prepared["id"]),
        metadata_patch={"submission_id": int(prepared["id"])},
        metadata_delete_keys=(
            "_defer_stage",
            "_defer_message",
            "_defer_count",
            "share_create_status",
            "share_create_requested_at",
        ),
        next_run_at=0,
        clear_claim=True,
        expected_stage=TaskStage.RECEIVED,
        expected_status=TaskStatus.PENDING,
        expected_updated_at=frozen.updated_at,
    )
    if activated is None:
        parked = _park_series_update_checkpoint(frozen, task_store, source=source)
        return parked or task_store.find_task(frozen.id), "failed"
    return activated, "started"


def start_series_update_task(
    task: Any | None,
    store: Any | None,
    task_store: TaskStore | None,
    *,
    source: str,
) -> tuple[Any | None, str]:
    if task is None or store is None or task_store is None:
        return None, "not_eligible"
    if str(task.claimed_by or "").strip() or str(task.claim_token or "").strip():
        return None, "not_eligible"
    metadata = task.metadata
    checkpoint_submission_id = None
    if (
        task.current_stage == TaskStage.RECEIVED
        and task.status == TaskStatus.PENDING
        and task.next_run_at == -1
        and metadata.get("force_reprocess") is True
        and "previous_own_share_code" in metadata
    ):
        try:
            candidate_submission_id = int(metadata.get("submission_id"))
            requested_run = int(metadata.get("update_requested_run"))
            received_run = int(metadata.get("update_received_run"))
            update_started_at = float(metadata.get("update_started_at"))
            reprocess_started_at = float(metadata.get("reprocess_started_at"))
        except (TypeError, ValueError):
            pass
        else:
            checkpoint_kind = str(metadata.get("series_update_checkpoint") or "").strip()
            has_explicit_parent = any(
                metadata.get(key) not in (None, "")
                for key in ("series_update_parent_task_id", "series_update_parent_submission_id")
            )
            if (
                candidate_submission_id > 0
                and (task.submission_id is None or task.submission_id == candidate_submission_id)
                and requested_run > 0
                and received_run >= 0
                and requested_run == received_run + 1
                and update_started_at > 0
                and reprocess_started_at == update_started_at
                and (
                    checkpoint_kind == "same_link"
                    or (not checkpoint_kind and not has_explicit_parent)
                )
            ):
                checkpoint_submission_id = candidate_submission_id
    completed = task.status == TaskStatus.SUCCEEDED and task.current_stage == TaskStage.CLEANED
    if not completed and checkpoint_submission_id is None:
        return None, "not_eligible"
    category = str(task.category or task.metadata.get("category") or task.metadata.get("category_final") or "").strip()
    if category not in {"国产电视", "外国电视", "番剧"}:
        return None, "not_eligible"
    submission_id = checkpoint_submission_id or task.submission_id or task.metadata.get("submission_id")
    if submission_id in (None, ""):
        return None, "not_eligible"
    row = store.find_by_id(int(submission_id))
    if not row:
        if checkpoint_submission_id is not None:
            return None, "not_eligible"
        failed = task_store.record_event(
            task.id,
            TaskStage.FAILED,
            TaskStatus.FAILED,
            "追更准备失败：原任务记录不存在",
            error_type="submission_missing",
            error_summary="原任务记录不存在",
            expected_stage=TaskStage.CLEANED,
            expected_status=TaskStatus.SUCCEEDED,
            expected_updated_at=task.updated_at,
        )
        return failed, "failed"
    if str(row.get("workflow_mode") or "") != "self_share_sync":
        return None, "not_eligible"
    if checkpoint_submission_id is not None:
        if (
            str(row.get("share_code") or "") != str(task.share_code or "")
            or str(row.get("receive_code") or "") != str(task.receive_code or "")
        ):
            return None, "not_eligible"
        frozen = task
    else:
        try:
            previous_requested = int(task.metadata.get("update_requested_run") or 0)
            previous_received = int(task.metadata.get("update_received_run") or 0)
        except (TypeError, ValueError):
            previous_requested = previous_received = 0
        update_run = max(previous_requested, previous_received) + 1
        started_at = time.time()
        frozen = task_store.compare_and_set_transition(
            task.id,
            TaskStage.CLEANED,
            {TaskStatus.SUCCEEDED},
            require_unclaimed=True,
            target_stage=TaskStage.RECEIVED,
            target_status=TaskStatus.PENDING,
            target_event_message=f"{source}开始追更，准备重置提交记录",
            metadata_patch={
                "submission_id": int(row["id"]),
                "series_update_checkpoint": "same_link",
                "update_requested_run": update_run,
                "update_received_run": update_run - 1,
                "update_started_at": started_at,
                "previous_own_share_code": str(row.get("own_share_code") or "").strip(),
                "force_reprocess": True,
                "reprocess_started_at": started_at,
            },
            metadata_delete_keys=reprocess_delete_keys_for(task),
            next_run_at=-1,
            clear_errors=True,
            clear_claim=True,
            expected_updated_at=task.updated_at,
        )
        if frozen is None:
            return None, "not_eligible"
    reset_error = ""
    try:
        updated_row = store.reset_self_share_for_update(int(row["id"]))
    except Exception as exc:
        LOG.exception("Failed to reset series update submission")
        updated_row = None
        reset_error = str(exc) or exc.__class__.__name__
    if not updated_row:
        if reset_error:
            failure_message = "追更准备失败：无法重置原任务提交记录"
            failure_type = "submission_reset_failed"
        else:
            failure_message = "追更准备失败：原任务提交记录不存在或已被清理"
            failure_type = "submission_missing"
        failed = task_store.record_event(
            frozen.id,
            TaskStage.FAILED,
            TaskStatus.FAILED,
            failure_message,
            error_type=failure_type,
            error_summary=failure_message,
            error_detail=reset_error,
            next_run_at=-1,
            expected_stage=TaskStage.RECEIVED,
            expected_status=TaskStatus.PENDING,
            expected_updated_at=frozen.updated_at,
        )
        return failed or task_store.find_task(frozen.id), "failed"
    updated = task_store.record_event(
        frozen.id,
        TaskStage.RECEIVED,
        TaskStatus.PENDING,
        "追更已入队",
        title=str(row.get("title") or task.title or "") or None,
        tmdb_id=str(task.tmdb_id or "") or None,
        category=category,
        submission_id=int(updated_row["id"]),
        metadata_delete_keys=("series_update_checkpoint",),
        next_run_at=0,
        clear_claim=True,
        expected_stage=TaskStage.RECEIVED,
        expected_status=TaskStatus.PENDING,
        expected_updated_at=frozen.updated_at,
    )
    if updated is None:
        parked = _park_series_update_checkpoint(frozen, task_store, source=source)
        return parked or task_store.find_task(frozen.id), "failed"
    return updated, "started"


def handle_task_action_callback(
    action: str,
    task_id: int,
    callback_id: str,
    chat_id: int | str,
    telegram: Any,
    task_store: TaskStore | None,
    store: Any | None = None,
    *,
    max_retries: int = 3,
) -> bool:
    if task_store is None:
        telegram.answer_callback_query(callback_id, "任务引擎未启用", show_alert=True)
        return True
    task = task_store.find_task(task_id)
    if not task:
        telegram.answer_callback_query(callback_id, "任务不存在或已过期", show_alert=True)
        return True
    if action == "task_detail":
        events = task_store.list_events(task_id)[-5:]
        event_lines = [safe_telegram_text(f"- {stage_display_name(TaskStage(event['stage'])) if event.get('stage') in TaskStage._value2member_map_ else event.get('stage')} / {display_status(event.get('status'))}: {event.get('message')}", 200, blocked_values=task_display_blocked_values(task)) for event in events]
        blocks = [heading(f"任务详情 #{task.id}", 2), paragraph(format_task_intake_reply(task))]
        if event_lines:
            blocks.append(details("最近事件", [paragraph(truncate_text(line, 200)) for line in event_lines]))
        telegram.answer_callback_query(callback_id, "已发送任务详情", show_alert=False)
        telegram.send_rich_message(
            chat_id,
            document(*blocks),
            reply_markup=task_action_keyboard([task], max_retries=max_retries, task_store=task_store),
        )
        return True
    task_action = {
        "task_retry": "retry",
        "task_emby": "emby",
        "task_restore": "restore",
        "task_reprocess": "reprocess",
        "task_resume_organizing": "resume_organizing",
    }.get(action)
    if task_action:
        result = apply_task_action(
            task_store,
            task_id,
            task_action,
            max_retries=max_retries,
            actor="TG",
        )
        if not result.applied:
            telegram.answer_callback_query(callback_id, result.reason, show_alert=True)
            return True
        updated = result.task
        confirmation = {
            "retry": "已重新入队",
            "emby": "已加入 Emby 检查队列",
            "restore": "已加入 STRM 恢复队列",
            "reprocess": "已从头重跑",
            "resume_organizing": result.reason,
        }[task_action]
        telegram.answer_callback_query(callback_id, confirmation, show_alert=False)
        telegram.send_message(chat_id, f"{confirmation}：{format_task_snapshot(updated)}")
        return True
    if action == "task_update":
        if task.status != TaskStatus.SUCCEEDED or task.current_stage != TaskStage.CLEANED:
            telegram.answer_callback_query(callback_id, "当前任务尚未完成，暂不能追更", show_alert=True)
            return True
        category = str(task.category or task.metadata.get("category") or task.metadata.get("category_final") or "").strip()
        if category not in {"国产电视", "外国电视", "番剧"}:
            telegram.answer_callback_query(callback_id, "仅已完成的剧集任务支持追更", show_alert=True)
            return True
        updated, result = start_series_update_task(task, store, task_store, source="TG 按钮")
        if result == "not_eligible":
            telegram.answer_callback_query(callback_id, "原自分享任务记录不可用", show_alert=True)
            return True
        if result == "failed":
            telegram.answer_callback_query(callback_id, "追更准备失败", show_alert=True)
            return True
        telegram.answer_callback_query(callback_id, "已开始追更", show_alert=False)
        telegram.send_message(chat_id, f"已开始追更：{format_task_snapshot(updated)}\n将重新接收当前分享内容并合并新增剧集。")
        return True
    return False


def is_terminal_status(status: str) -> bool:
    low = str(status or "").lower()
    return any(word in low for word in TERMINAL_STATUS_KEYWORDS)


def should_skip_existing_submission(row: dict[str, Any] | None, self_share_enabled: bool = False) -> bool:
    if not row:
        return False
    if str(row.get("status") or "").strip().lower() in {"failed", "error"}:
        return False
    if not self_share_enabled:
        return True
    if str(row.get("workflow_mode") or "") == "self_share_sync":
        return True
    progress_keys = (
        "own_share_file_id",
        "own_share_code",
        "share_sync_status",
        "move_status",
        "emby_status",
        "cleanup_status",
        "source_path",
        "dest_path",
    )
    return any(row.get(key) for key in progress_keys)


def handle_update(
    update: dict,
    cms: CmsClient,
    telegram: TelegramClient,
    allowed_chat_id: str,
    store: Any,
    poll_status: bool = True,
    status_poll_seconds: int = 300,
    status_poll_interval: int = 20,
    emby: EmbyClient | None = None,
    move_config: MoveConfig | None = None,
    openai_classifier: OpenAIClassifier | None = None,
    tmdb_resolver: Any | None = None,
    self_share_workflow: SelfShareWorkflow | None = None,
    cleanup_client: Any | None = None,
    self_share_receive_cid: str = "",
    task_store: TaskStore | None = None,
    task_engine_enabled: bool = False,
    hdhive_workflow: HdhiveWorkflow | None = None,
    enqueue_unlocked_links: Any | None = None,
    quality_automation: QualityAutomation | None = None,
    hdhive_subscription_service: HdhiveSubscriptionService | None = None,
    hdhive_subscription_scheduler: HdhiveSubscriptionScheduler | None = None,
    max_retries: int = 3,
    background_jobs: BackgroundJobCoordinator | None = None,
    assistant_guards: Any = None,
) -> None:
    if update.get("callback_query"):
        handle_callback_query(
            update.get("callback_query") or {},
            telegram,
            allowed_chat_id,
            store,
            emby=emby,
            task_store=task_store,
            hdhive_workflow=hdhive_workflow,
            enqueue_unlocked_links=enqueue_unlocked_links,
            quality_automation=quality_automation,
            hdhive_subscription_service=hdhive_subscription_service,
            hdhive_subscription_scheduler=hdhive_subscription_scheduler,
            max_retries=max_retries,
            background_jobs=background_jobs,
        )
        return

    receive_cid_getter = getattr(task_store, "get_self_share_receive_cid_override", None)
    if callable(receive_cid_getter):
        receive_cid_override = str(receive_cid_getter() or "").strip()
        if receive_cid_override:
            self_share_receive_cid = receive_cid_override

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    sender_id = sender.get("id")
    if str(chat_id) != str(allowed_chat_id) or str(sender_id) != str(allowed_chat_id):
        LOG.info("Ignoring message from unauthorized chat_id=%s sender_id=%s", chat_id, sender_id)
        return

    text = (message.get("text") or message.get("caption") or "").strip()
    text = MENU_BUTTONS.get(text, text)
    command = text.split()[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    if command == "/help":
        send_menu_message(telegram, chat_id, HELP_TEXT)
        return
    if command in {"/搜索", "/hdhive_search"}:
        if hdhive_workflow is None:
            send_menu_message(telegram, chat_id, "HDHive 搜索未启用，或 CMS 尚未完成影巢账号授权。")
            return
        session_id = hdhive_workflow.sessions.begin(str(chat_id), "")
        send_menu_message(telegram, chat_id, f"请输入片名或 TMDB ID。\n本次搜索编号：{session_id}")
        return
    if command == "/订阅":
        if hdhive_subscription_service is None:
            telegram.send_message(chat_id, "HDHive 订阅未启用，或 CMS 尚未完成影巢账号授权。")
            return
        hdhive_urls = extract_hdhive_tv_urls(text)
        if not hdhive_urls:
            telegram.send_message(chat_id, "用法：/订阅 https://re0.me/tv/<slug>")
            return
        lines = []
        for url in hdhive_urls:
            try:
                subscription = hdhive_subscription_service.create_from_url(str(chat_id), url)
                lines.append(safe_telegram_text(f"已订阅：{subscription.title or subscription.tmdb_id}（#{subscription.id}）", 180))
            except Exception as exc:
                lines.append(safe_telegram_text(f"订阅失败：{str(exc)}", 160))
        text, keyboard = format_hdhive_subscription_view(
            hdhive_subscription_service,
            hdhive_subscription_scheduler,
            chat_id,
        )
        telegram.send_rich_message(chat_id, text.with_leading_paragraph(safe_telegram_text("\n".join(lines), 320)), reply_markup=keyboard)
        return
    if command == "/hdhive_subscriptions":
        if hdhive_subscription_service is None:
            telegram.send_message(chat_id, "HDHive 订阅未启用，或 CMS 尚未完成影巢账号授权。")
            return
        text, keyboard = format_hdhive_subscription_view(
            hdhive_subscription_service,
            hdhive_subscription_scheduler,
            chat_id,
        )
        telegram.send_rich_message(chat_id, text, reply_markup=keyboard)
        return
    if handle_hdhive_filter_input(
        text,
        chat_id,
        telegram,
        hdhive_subscription_service,
        hdhive_subscription_scheduler,
    ):
        return
    if command == "/status":
        if task_store is not None:
            tasks = task_store.list_recent_tasks(limit=8)
            taskstore_status = format_taskstore_status(tasks)
            if taskstore_status:
                telegram.send_rich_message(chat_id, taskstore_status, reply_markup=task_action_keyboard(tasks, max_retries=max_retries, task_store=task_store))
                return
        telegram.send_rich_message(chat_id, format_status(store.recent(limit=8)))
        return
    if command == "/metrics":
        payload = build_metrics_snapshot(store)
        write_metrics_snapshot(store, metrics_path_for_store(store))
        telegram.send_rich_message(chat_id, format_metrics(payload))
        return
    if command == "/history":
        if task_store is not None:
            taskstore_history = format_taskstore_history(task_store.list_recent_tasks(limit=10))
            if taskstore_history:
                telegram.send_rich_message(chat_id, taskstore_history)
                return
        telegram.send_rich_message(chat_id, format_history(store.recent(limit=10)))
        return
    if command == "/quality":
        if task_store is not None:
            if quality_automation is not None:
                send_quality_manual_queue(telegram, chat_id, quality_automation)
                return
            issues = scan_task_quality(task_store)
            if issues:
                telegram.send_rich_message(chat_id, format_task_quality_report(issues))
                return
        rows = store.recent(limit=50)
        telegram.send_rich_message(chat_id, format_quality_report(rows), reply_markup=quality_keyboard(rows))
        return
    if command == "/clear_history":
        telegram.send_message(
            chat_id,
            "确认清理已结束历史记录？\n只会删除 bot 本地记录，不会删除 STRM、CMS 任务或 Emby 内容；正在处理中的任务会保留。",
            reply_markup=clear_history_keyboard(),
        )
        return
    if command == "/health":
        telegram_ok = telegram.healthcheck() if hasattr(telegram, "healthcheck") else None
        cms_ok = cms.healthcheck() if hasattr(cms, "healthcheck") else True
        telegram.send_rich_message(
            chat_id,
            format_health(
                move_config or MoveConfig.from_config(Config.from_env()),
                cms_ok=cms_ok,
                emby_ok=bool(emby and emby.enabled),
                telegram_ok=telegram_ok,
                telegram_last_error_at=LAST_TELEGRAM_TRANSIENT_ERROR_AT,
                openai_enabled=bool(openai_classifier and openai_classifier.enabled),
                openai_ok=openai_classifier.healthcheck() if openai_classifier else False,
                hdhive_enabled=hdhive_workflow is not None,
                hdhive_ok=hdhive_workflow.proxy.healthcheck() if hdhive_workflow is not None else False,
                task_health=format_taskstore_health(
                    task_store,
                    enabled=True,
                ) if task_store is not None else None,
            ),
        )
        return

    if command in {"/记忆", "/memory", "/忘记", "/forget"}:
        handle_memory_command(text, command, chat_id, telegram, task_store)
        return

    if command in {"/助手", "/ai", "/诊断"}:
        guard_snapshot = None
        if callable(assistant_guards):
            try:
                guard_snapshot = assistant_guards()
            except Exception:
                guard_snapshot = None
        handle_assistant_command(
            text,
            command,
            chat_id,
            telegram,
            task_store,
            engine_enabled=task_engine_enabled,
            guards=guard_snapshot,
        )
        return

    if hdhive_subscription_service is not None:
        hdhive_urls = extract_hdhive_tv_urls(text)
        if hdhive_urls:
            lines = []
            for url in hdhive_urls:
                try:
                    subscription = hdhive_subscription_service.create_from_url(str(chat_id), url)
                    lines.append(safe_telegram_text(f"已订阅：{subscription.title or subscription.tmdb_id}（#{subscription.id}）", 180))
                except Exception as exc:
                    lines.append(safe_telegram_text(f"订阅失败：{str(exc)}", 160))
            text, keyboard = format_hdhive_subscription_view(
                hdhive_subscription_service,
                hdhive_subscription_scheduler,
                chat_id,
            )
            telegram.send_rich_message(chat_id, text.with_leading_paragraph(safe_telegram_text("\n".join(lines), 320)), reply_markup=keyboard)
            return

    if hdhive_workflow is not None:
        pending = hdhive_workflow.sessions.active_for_chat(str(chat_id))
        if pending is not None and not pending.candidates and not pending.media_type and text:
            pending.query = text
            try:
                candidates = hdhive_workflow.search_candidates(text)
                hdhive_workflow.set_candidates(pending.session_id, candidates)
                telegram.send_rich_message(
                    chat_id,
                    format_hdhive_candidates(candidates),
                    reply_markup=hdhive_candidate_keyboard(pending.session_id, candidates),
                )
            except (HdhiveSelectionError, HdhiveProxyError) as exc:
                telegram.send_message(chat_id, f"HDHive 搜索失败：{safe_telegram_text(getattr(exc, 'message', str(exc)), 160)}")
            except Exception as exc:
                # 意料外的异常（比如网络风暴里连回复都发不出去）绝不允许静默吞掉：
                # 它以前会直接冲出 handle_update，配合“offset 先前进”的旧逻辑，
                # 就变成一次毫无痕迹的消息丢失（见 dispatch_updates 注释）。
                LOG.exception("HDHive search failed query=%s", safe_telegram_text(text, 80))
                try:
                    telegram.send_message(chat_id, f"HDHive 搜索失败：{safe_telegram_text(str(exc), 160)}")
                except Exception:
                    LOG.exception("Failed to notify HDHive search failure chat_id=%s", chat_id)
            return

    explicit_series_update, explicit_target_task_id, series_update_payload = parse_explicit_series_update_command(text)
    if explicit_target_task_id is not None:
        targeted_match = _TARGETED_SERIES_UPDATE_RE.fullmatch(str(text or "").strip())
        if (
            targeted_match is None
            or int(targeted_match.group("task_id")) != explicit_target_task_id
            or targeted_match.group("link") != targeted_match.group("link").rstrip(TRAILING_PUNCT)
        ):
            telegram.send_message(chat_id, "指定历史任务追更仅支持一个 115 分享链接")
            return
    if explicit_series_update:
        text = series_update_payload
    sources = parse_media_sources(text)
    if explicit_series_update and not (self_share_workflow and task_store is not None):
        telegram.send_message(chat_id, "追更需要启用 TaskStore 自分享工作流")
        return
    if explicit_target_task_id is not None:
        if len(sources) != 1 or sources[0].source_type != "share":
            telegram.send_message(chat_id, "指定历史任务追更仅支持一个 115 分享链接")
            return
        target_task = task_store.find_task(explicit_target_task_id)
        if target_task is None:
            telegram.send_message(chat_id, f"历史任务不存在：#{explicit_target_task_id}")
            return
        link = sources[0].raw_url
        key = normalize_share_link(link)
        updated_task, update_result = start_series_update_from_link(
            target_task,
            key,
            link,
            chat_id,
            store,
            task_store,
            source="文本追更",
        )
        if update_result == "started":
            telegram.send_message(chat_id, f"已开始追更：{format_task_snapshot(updated_task)}")
        elif update_result == "already_started":
            telegram.send_message(chat_id, f"追更已在队列中：{format_task_snapshot(updated_task)}")
        elif update_result == "not_eligible":
            telegram.send_message(chat_id, f"历史任务 #{explicit_target_task_id} 不符合追更条件")
        elif update_result == "source_busy":
            telegram.send_message(chat_id, "新链接任务正在执行，请稍后重试")
        elif update_result == "source_conflict":
            telegram.send_message(chat_id, "新链接已关联其他任务或已有分享，不能绑定")
        else:
            detail = f"：{format_task_snapshot(updated_task)}" if updated_task is not None else ""
            telegram.send_message(chat_id, f"追更失败{detail}")
        return
    if not sources:
        # 兜底：既不是链接、指令、追更，也不是搜索/筛选会话输入的普通文本
        # → 直接交给 AI 助手（免前缀）。pi 未配置时保持原静默行为，避免
        # 每条无关文本都被"未启用"提示打扰。
        if text and not explicit_series_update and task_store is not None and assistant.resolve_pi_binary():
            guard_snapshot = None
            if callable(assistant_guards):
                try:
                    guard_snapshot = assistant_guards()
                except Exception:
                    guard_snapshot = None
            handle_assistant_command(
                text,
                command,
                chat_id,
                telegram,
                task_store,
                engine_enabled=task_engine_enabled,
                guards=guard_snapshot,
                is_command=False,
            )
        return

    display_rows = []

    def add_display_row(index: int, source, summary: str) -> None:
        display_rows.append((str(index), source.source_type, safe_telegram_text(summary, 180)))

    for index, source in enumerate(sources, 1):
        link = source.raw_url
        try:
            if explicit_series_update and source.source_type != "share":
                add_display_row(index, source, "新分享链接追更需指定历史任务号，例如：追更 #328 <115链接>")
                continue
            if source.source_type in {"magnet", "ed2k"}:
                if not (self_share_workflow and task_store is not None):
                    add_display_row(index, source, "云下载链接需要启用 TaskStore 自分享工作流")
                    continue
                task = task_store.upsert_cloud_task(
                    source.source_key,
                    source.raw_url,
                    chat_id=str(chat_id or ""),
                    title=source.display_name,
                )
                if not task_store.list_events(task.id):
                    task = task_store.enqueue_task(task.id, TaskStage.CLOUD_DOWNLOADING, message="等待 115 云下载", next_run_at=0)
                add_display_row(index, source, format_task_intake_reply(task))
                LOG.info("Enqueued cloud source in TaskStore: type=%s key=%s task_id=%s", source.source_type, source.source_key, task.id)
                continue
            key = normalize_share_link(link)
            if task_store is None:
                raise RuntimeError("TaskStore is required")
            if explicit_series_update:
                existing_task = task_store.find_task_by_share_key(key.share_code, key.receive_code)
                updated_task, update_result = start_series_update_task(
                    existing_task,
                    store,
                    task_store,
                    source="文本追更",
                )
                if update_result == "started":
                    add_display_row(index, source, f"已开始追更：{format_task_snapshot(updated_task)}")
                    continue
                if update_result == "failed":
                    add_display_row(index, source, f"追更失败：{format_task_snapshot(updated_task)}")
                    continue
                add_display_row(index, source, "新分享链接追更需指定历史任务号，例如：追更 #328 <115链接>")
                continue
            task = task_store.upsert_task(key.share_code, key.receive_code, link, chat_id=str(chat_id or ""))
            submission = None
            submission_id = task.submission_id or task.metadata.get("submission_id")
            if submission_id not in (None, ""):
                try:
                    submission = store.find_by_id(int(submission_id))
                except (TypeError, ValueError):
                    submission = None
            drift_stage = completion_drift_retry_stage(task, submission)
            if drift_stage:
                task = task_store.record_event(
                    task.id,
                    drift_stage,
                    TaskStatus.RUNNING,
                    "已完成任务状态漂移，准备重新检查",
                    metadata_patch={"retry_from_stage": task.current_stage.value, "retry_stage": drift_stage.value},
                )
                task = task_store.enqueue_task(task.id, drift_stage, message="重新检查入库状态")
            elif task.status in {TaskStatus.FAILED, TaskStatus.NEEDS_ACTION} or task.current_stage in {TaskStage.FAILED, TaskStage.NEEDS_ACTION}:
                retry_stage = retry_stage_for_intake(task)
                task = task_store.record_event(
                    task.id,
                    retry_stage,
                    task.status,
                    "准备重新入队",
                    metadata_patch={"retry_from_stage": task.current_stage.value, "retry_stage": retry_stage.value},
                )
                task = task_store.enqueue_task(task.id, retry_stage, message="重新入队")
            elif task.current_stage == TaskStage.RECEIVED and task.status == TaskStatus.PENDING and not task_store.list_events(task.id):
                task = task_store.enqueue_task(task.id, TaskStage.RECEIVED, message="等待执行")
            add_display_row(index, source, format_task_intake_reply(task))
            LOG.info("Enqueued self-share link in TaskStore: share_code=%s task_id=%s stage=%s status=%s", key.share_code, task.id, task.current_stage.value, task.status.value)
            continue
        except Exception as exc:  # keep bot alive and report the failed link
            LOG.exception("Failed to submit link")
            category = classify_error(exc)
            try:
                key = normalize_share_link(link)
                store.upsert_submission(key, link, "failed", last_error=category)
                _sync_task_store(
                    "submit_failed",
                    record_failure,
                    task_store,
                    {"share_code": key.share_code, "receive_code": key.receive_code, "url": link},
                    TaskStage.CMS_SUBMITTED,
                    category,
                    error_type="cms_submit_failed",
                    error_detail=str(exc),
                )
            except Exception:
                LOG.debug("Failed to record failed submission", exc_info=True)
            add_display_row(index, source, "失败：" + category)
    telegram.send_rich_message(
        chat_id,
        document(
            heading(f"收到 {len(sources)} 个链接", 2),
            table(("#", "类型", "结果"), display_rows),
        ),
    )
    try:
        write_metrics_snapshot(store, metrics_path_for_store(store))
    except Exception:
        LOG.debug("Failed to write metrics snapshot", exc_info=True)


def run_forever(
    config: Config,
    stop_event: threading.Event | None = None,
    *,
    log_hub: LogHub | None = None,
) -> None:
    stop_event = stop_event or threading.Event()
    cms = CmsClient(config)
    telegram = TelegramClient(config.tg_bot_token, timeout=config.http_timeout)
    emby = EmbyClient(config.emby_base_url, config.emby_api_key, config.emby_user_id, timeout=config.http_timeout)
    openai_classifier = OpenAIClassifier(config)
    tmdb_web_resolver = TmdbWebResolver(timeout=min(config.http_timeout, 20))
    tmdb_resolver = TmdbApiResolver(
        config.tmdb_api_key, config.tmdb_bearer_token, timeout=min(config.http_timeout, 20), fallback=tmdb_web_resolver
    )
    task_store = create_task_store(config)
    integration_credentials = IntegrationCredentials(task_store, emby, tmdb_resolver, openai_classifier)
    write_gate = Database(task_store.db_path).write_gate()
    start_runner = write_gate in {"runner_open", "open"}
    start_intake = write_gate == "open"
    start_observers = write_gate == "open"
    store = WorkflowRowAdapter(task_store)
    background_jobs = BackgroundJobCoordinator(state_store=task_store)
    hdhive_workflow = create_hdhive_workflow(config, cms)
    self_share_config = SelfShareConfig.from_config(config, cms)
    p115 = (
        P115WebClient(
            config.p115_cookie_path,
            timeout=config.http_timeout,
            min_interval_seconds=config.p115_min_request_interval_seconds,
            share_list_cache_ttl_seconds=config.self_share_review_list_cache_seconds,
        )
        if self_share_config.enabled
        else None
    )
    self_share_workflow = (
        SelfShareWorkflow(self_share_config, cms, p115, store, settings_store=task_store)
        if p115
        else None
    )
    move_config = MoveConfig.from_config(config)
    if self_share_config.enabled:
        roots = [self_share_config.strm_root] + [root for root in move_config.source_roots if safe_resolve(root) != safe_resolve(self_share_config.strm_root)]
        move_config = MoveConfig(
            source_roots=roots,
            library_roots=move_config.library_roots,
            conflict_policy=move_config.conflict_policy,
            stable_seconds=move_config.stable_seconds,
        )
    task_runner = None
    backup_scheduler = None
    backup_thread = None
    quality_automation = None
    quality_thread = None
    # 后台循环句柄：关停要 join，否则线程会拖到调用方（测试）把库/临时目录收掉之后再碰库，
    # SQLite 会凭空再建一个空库文件。
    self_share_maintenance_thread = None
    assistant_watch_thread = None
    cms_version_check_thread = None
    hdhive_subscription_service = None
    hdhive_subscription_scheduler = None
    web_server = None
    probe_stop_events: list[threading.Event] = []
    probe_threads: list[threading.Thread] = []
    probe_holder: dict[str, Any] = {"stop_event": None, "thread": None}
    probe_holder_lock = threading.Lock()
    if start_runner:
        direct_workflow = DirectTaskWorkflow(
            cms=cms,
            store=store,
            move_config=move_config,
            task_store=task_store,
            emby=emby,
        )
        source_share_workflow = SourceShareTaskWorkflow(
            cms=cms,
            store=store,
            move_config=move_config,
            self_share_config=self_share_config,
            task_store=task_store,
            emby=emby,
            tmdb_resolver=tmdb_resolver,
        )
        shared_workflow = None
        if self_share_config.enabled and p115:
            shared_workflow = BridgeSelfShareTaskWorkflow(
                cms=cms,
                telegram=telegram,
                chat_id=config.tg_allowed_chat_id,
                store=store,
                task_store=task_store,
                p115=p115,
                self_share_config=self_share_config,
                move_config=move_config,
                emby=emby,
                openai_classifier=openai_classifier,
                tmdb_resolver=tmdb_resolver,
                cleanup_client=p115 if self_share_config.cleanup_after_emby else None,
                receive_cid=config.self_share_receive_cid,
                cms_cloud_index=CmsCloudDataIndex(self_share_config.cms_state_db_path),
            )
        task_workflow = ModeRoutingWorkflow(
            direct_workflow,
            shared_workflow,
            source_share_workflow,
            default_mode=task_store.get_default_strm_mode(),
        )
        task_runner = TaskRunner(
            task_store,
            task_workflow,
            worker_id=new_worker_id(),
            interval_seconds=config.task_worker_interval_seconds,
            risk_cooldown_seconds=config.p115_risk_cooldown_seconds,
            p115_client=p115 if shared_workflow is not None else None,
        )
        task_runner.start()
        LOG.info("Task engine worker started interval_seconds=%s", config.task_worker_interval_seconds)
    if config.backup_enabled:
        backup_scheduler = create_backup_scheduler(config, task_store)
        backup_thread = start_backup_loop(backup_scheduler, stop_event)
        LOG.info(
            "Database backup scheduler started time=%s timezone=%s retention_days=%s",
            config.backup_time,
            config.backup_timezone,
            config.backup_retention_days,
        )
    if start_observers and self_share_config.enabled and p115:
        def set_invalid_probe_enabled(quality_enabled: bool) -> None:
            if not config.self_share_invalid_cleanup_enabled:
                return
            with probe_holder_lock:
                if quality_enabled:
                    previous_stop = probe_holder.get("stop_event")
                    if isinstance(previous_stop, threading.Event):
                        previous_stop.set()
                    previous_thread = probe_holder.get("thread")
                    if isinstance(previous_thread, threading.Thread) and previous_thread.is_alive():
                        previous_thread.join(timeout=2)
                    probe_holder["stop_event"] = None
                    probe_holder["thread"] = None
                    return
                if isinstance(probe_holder.get("stop_event"), threading.Event):
                    return
                probe_stop = threading.Event()
                probe_stop_events.append(probe_stop)
                probe_holder["stop_event"] = probe_stop
                probe_holder["thread"] = start_invalid_self_share_probe_loop(
                    store,
                    task_store,
                    p115,
                    emby,
                    telegram,
                    config.tg_allowed_chat_id,
                    move_config,
                    interval_seconds=config.self_share_invalid_check_interval_seconds,
                    limit=config.self_share_invalid_check_limit,
                    stop_event=probe_stop,
                )
                if isinstance(probe_holder["thread"], threading.Thread):
                    probe_threads.append(probe_holder["thread"])

        quality_automation = QualityAutomation(
            task_store,
            config,
            move_config=move_config,
            submission_store=store,
            share_inspector=(
                (lambda share_code, receive_code: p115.inspect_share(share_code, receive_code))
                if p115 is not None
                else None
            ),
            on_enabled_changed=None,
            share_identity_resolver=lambda task: quality_share_identities_for_task(store, task),
            strm_url_probe=(
                (lambda url: cms.probe_strm_url(url)) if cms is not None else None
            ),
        )
        set_invalid_probe_enabled(False)
        quality_thread = start_quality_automation_loop(
            quality_automation,
            telegram,
            config.tg_allowed_chat_id,
            stop_event,
        )
        self_share_maintenance_thread = start_self_share_maintenance_loop(
            store,
            cms,
            self_share_config,
            move_config,
            interval_seconds=15,
            limit=50,
            stop_event=stop_event,
            emby=emby,
            p115=p115,
            cms_state_db_path=config.cms_state_db_path if p115 is not None else "",
            host_strm_root=_host_media_root(move_config) if p115 is not None else "",
            share_repair_interval_seconds=config.media_strm_repair_interval_seconds,
            share_repair_limit=config.media_strm_repair_limit,
        )
        assistant_watch_thread = start_assistant_watch_loop(
            task_store,
            telegram,
            config.tg_allowed_chat_id,
            config,
            self_share_config,
            engine_enabled=True,
            max_retries=config.task_max_retries,
            stop_event=stop_event,
        )
    offset = None
    LOG.info("cms-tg-ingest started database_path=%s write_gate=%s", config.database_path, write_gate)
    try:
        repaired = normalize_emby_parents(store, emby)
        if repaired:
            LOG.info("Normalized historical Emby parent labels: %s", repaired)
        write_metrics_snapshot(store, metrics_path_for_store(store))
    except Exception:
        LOG.debug("Failed to write startup metrics snapshot", exc_info=True)
    def enqueue_hdhive_links(urls: list[str], chat_id: str) -> int | None:
        links = [str(url).strip() for url in urls if str(url).strip()]
        if not links:
            return None
        handle_update(
            {
                "message": {
                    "chat": {"id": chat_id},
                    "from": {"id": chat_id},
                    "text": "\n".join(links),
                }
            },
            cms,
            telegram,
            config.tg_allowed_chat_id,
            store,
            poll_status=False,
            status_poll_seconds=config.status_poll_seconds,
            status_poll_interval=config.status_poll_interval,
            emby=emby,
            move_config=move_config,
            openai_classifier=openai_classifier,
            tmdb_resolver=tmdb_resolver,
            self_share_workflow=self_share_workflow,
            cleanup_client=p115 if self_share_config.enabled else None,
            self_share_receive_cid=config.self_share_receive_cid,
            task_store=task_store,
            task_engine_enabled=start_intake,
            hdhive_workflow=hdhive_workflow,
            enqueue_unlocked_links=enqueue_hdhive_links,
            hdhive_subscription_service=hdhive_subscription_service,
            hdhive_subscription_scheduler=hdhive_subscription_scheduler,
            max_retries=config.task_max_retries,
        )
        if task_store is not None:
            try:
                key = normalize_share_link(links[-1])
                task = task_store.find_task_by_share_key(key.share_code, key.receive_code)
                return task.id if task is not None else None
            except (TypeError, ValueError):
                return None
        return None

    tmdb_card_cache = TmdbDetailCache(Path(config.database_path))

    def notify_hdhive_item(subscription: Any, item: Any) -> None:
        details = {}
        if tmdb_resolver is not None and getattr(tmdb_resolver, "enabled", False) and subscription.tmdb_id:
            details = tmdb_card_cache.get(
                "tv",
                subscription.tmdb_id,
                lambda: tmdb_resolver.lookup(subscription.tmdb_id, "tv", subscription.title),
            )
        task_id = getattr(item, "task_id", None)
        if task_store is not None and task_id and subscription.tmdb_id:
            try:
                task = task_store.find_task(int(task_id))
                if task is not None:
                    hint_source = str(subscription.title or "").strip()
                    if hint_source and extract_tmdb_id_from_name(hint_source) != str(subscription.tmdb_id):
                        hint_source = f"{hint_source} {{tmdb-{subscription.tmdb_id}}}"
                    task_store.record_event(
                        int(task_id),
                        task.current_stage,
                        task.status,
                        "订阅已补充 TMDB 提示",
                        title=hint_source if extract_tmdb_id_from_name(str(task.title or "")) != str(subscription.tmdb_id) else None,
                        metadata_patch={"tmdb_hint_source_name": hint_source} if hint_source else None,
                        deduplicate=True,
                    )
                    submission_id = task.submission_id or task.metadata.get("submission_id")
                    if submission_id not in (None, ""):
                        row = store.find_by_id(int(submission_id))
                        if row is not None and not extract_tmdb_id_from_name(str(row.get("title") or "")):
                            store.upsert_submission(
                                ShareKey(str(row.get("share_code") or ""), str(row.get("receive_code") or "")),
                                str(row.get("url") or ""),
                                str(row.get("status") or ""),
                                title=hint_source,
                            )
            except Exception:
                LOG.warning("Failed to attach HDHive subscription TMDB hint task_id=%s", task_id, exc_info=True)
        caption, poster_url = build_hdhive_unlock_card(subscription, item, tmdb_details=details)
        caption = safe_telegram_text(caption, 900)
        if poster_url and hasattr(telegram, "send_photo"):
            telegram.send_photo(subscription.chat_id, poster_url, caption)
        else:
            telegram.send_message(subscription.chat_id, caption)

    def notify_hdhive_subscription_completed(subscription: Any, summary: Any = None) -> None:
        chat_id = str(getattr(subscription, "chat_id", "") or "")
        if not chat_id or not hasattr(telegram, "send_message"):
            return
        telegram.send_message(chat_id, safe_telegram_text(format_hdhive_subscription_completed(subscription, summary if isinstance(summary, dict) else {}), 600))

    hdhive_subscription_service = create_hdhive_subscription_service(
        config,
        hdhive_workflow,
        enqueue_hdhive_links,
        on_item_enqueued=notify_hdhive_item,
        on_subscription_completed=notify_hdhive_subscription_completed,
        tmdb_resolver=tmdb_resolver,
        emby=emby,
        openai_classifier=openai_classifier,
    )
    if start_observers and hdhive_subscription_service is not None and Path(
        getattr(config, "hdhive_token_config_path", "")
    ).is_file():
        hdhive_subscription_scheduler = HdhiveSubscriptionScheduler(
            hdhive_subscription_service,
            hdhive_subscription_service.store,
            enabled=bool(getattr(config, "hdhive_subscription_auto_enabled", True)),
            run_time=str(getattr(config, "hdhive_subscription_time", "01:30")),
            timezone_name=str(getattr(config, "hdhive_subscription_timezone", "Asia/Shanghai")),
        )
        hdhive_subscription_scheduler.start()
        LOG.info(
            "HDHive subscription scheduler started time=%s timezone=%s",
            getattr(config, "hdhive_subscription_time", "01:30"),
            getattr(config, "hdhive_subscription_timezone", "Asia/Shanghai"),
        )

    cms_version_checker = None
    if cms and task_store:
        cms_version_checker = CmsVersionChecker(
            task_store,
            cms,
            enabled=bool(getattr(config, "cms_version_check_enabled", False)),
            interval_seconds=int(getattr(config, "cms_version_check_interval_seconds", 3600)),
            image=str(getattr(config, "cms_update_image", "") or ""),
            container=str(getattr(config, "cms_update_container", "cms") or "cms"),
            docker_socket=str(getattr(config, "cms_update_docker_socket", "/var/run/docker.sock") or ""),
            auto_pull=bool(getattr(config, "cms_auto_pull_enabled", False)),
            workflow_mode=str(getattr(config, "workflow_mode", "direct") or "direct"),
        )
        cms_version_check_thread = start_cms_version_check_loop(
            cms_version_checker,
            telegram,
            config.tg_allowed_chat_id,
            stop_event,
            interval_seconds=int(getattr(config, "cms_version_check_interval_seconds", 3600)),
        )

    web_server = call_maybe_start_web_server(
        config,
        task_store,
        submission_store=store,
        quality_automation=quality_automation,
        hdhive_service=hdhive_subscription_service,
        hdhive_scheduler=hdhive_subscription_scheduler,
        cms_version_checker=cms_version_checker,
        tmdb_resolver=tmdb_resolver,
        emby=emby,
        openai_classifier=openai_classifier,
        integration_credentials=integration_credentials,
        frontend_dist_path=getattr(config, "frontend_dist_path", "/app/frontend/dist"),
        background_jobs=background_jobs,
        log_hub=log_hub,
    )

    try:
        # 跨轮次记住“哪条 update 正在失败、失败了几次”（见 dispatch_updates）。
        update_failure_state: dict[str, Any] = {"update_id": None, "attempts": 0}
        while not stop_event.is_set():
            if not start_intake:
                stop_event.wait(max(1, int(config.poll_timeout)))
                continue
            try:
                updates = telegram.get_updates(offset=offset, timeout=config.poll_timeout)
                offset = dispatch_updates(
                    updates,
                    lambda update: handle_update(
                        update,
                        cms,
                        telegram,
                        config.tg_allowed_chat_id,
                        store,
                        status_poll_seconds=config.status_poll_seconds,
                        status_poll_interval=config.status_poll_interval,
                        emby=emby,
                        move_config=move_config,
                        openai_classifier=openai_classifier,
                        tmdb_resolver=tmdb_resolver,
                        self_share_workflow=self_share_workflow,
                        cleanup_client=p115 if self_share_config.enabled else None,
                        self_share_receive_cid=config.self_share_receive_cid,
                        task_store=task_store,
                        task_engine_enabled=start_intake,
                        hdhive_workflow=hdhive_workflow,
                        enqueue_unlocked_links=enqueue_hdhive_links if hdhive_workflow is not None else None,
                        quality_automation=quality_automation,
                        hdhive_subscription_service=hdhive_subscription_service,
                        hdhive_subscription_scheduler=hdhive_subscription_scheduler,
                        max_retries=config.task_max_retries,
                        background_jobs=background_jobs,
                        assistant_guards=lambda: build_assistant_guards(config, self_share_config),
                    ),
                    offset=offset,
                    failure_state=update_failure_state,
                )
            except Exception as exc:
                if stop_event.is_set():
                    break
                log_polling_error(telegram, exc)
                stop_event.wait(5)
    finally:
        stop_event.set()
        # Snapshot the probe list under the same lock web threads use to
        # start probes, so shutdown never races an in-flight append.
        with probe_holder_lock:
            probe_stop_snapshot = list(probe_stop_events)
            probe_thread_snapshot = list(probe_threads)
            probe_holder["stop_event"] = None
            probe_holder["thread"] = None
        for probe_stop in probe_stop_snapshot:
            probe_stop.set()
        for probe_thread in probe_thread_snapshot:
            if isinstance(probe_thread, threading.Thread) and probe_thread.is_alive():
                probe_thread.join(timeout=2)
        if task_runner is not None:
            stop = getattr(task_runner, "stop", None)
            if callable(stop):
                try:
                    stop(join_timeout=5)
                except TypeError:
                    stop()
        if quality_thread is not None:
            quality_thread.join(timeout=5)
        if backup_thread is not None:
            backup_thread.join(timeout=5)
        # 这三个循环在收到关停信号后还可能再碰一次库，join 让它们真正停下来
        for loop_thread in (
            self_share_maintenance_thread,
            assistant_watch_thread,
            cms_version_check_thread,
        ):
            if loop_thread is not None:
                loop_thread.join(timeout=5)
        if hdhive_subscription_scheduler is not None:
            hdhive_subscription_scheduler.stop(join_timeout=5)
        stop_web_server(web_server)
        background_jobs.shutdown(wait=True)


def main() -> int:
    logging_runtime = configure_logging(
        os.environ.get("LOG_LEVEL", "INFO"),
        rate_limit=str(os.environ.get("LOG_RATE_LIMIT_ENABLED", "")).strip().lower()
        in {"1", "true", "yes", "on"},
    )
    stop_event = threading.Event()

    def request_stop(signum, _frame):
        LOG.info("Received signal %s; shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    run_forever(Config.from_env(), stop_event=stop_event, log_hub=logging_runtime.hub)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
