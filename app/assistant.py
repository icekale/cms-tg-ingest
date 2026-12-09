"""内置 AI 运维助手：以 pi coding agent（@earendil-works/pi-coding-agent）为基座。

pi 负责模型接入、凭据与会话记忆；本模块只做三件事：
1. 把当前系统快照（健康状态、任务队列、任务详情）压成紧凑 JSON 附到用户消息里；
2. 以非交互模式（``pi -p --mode json``）调用 pi 子进程并解析回复；
3. 通过 ``--session-id`` 让同一对话跨请求延续（多轮记忆由 pi 会话文件承载）。

助手默认只带任务查询、strm 缺洞查询、白名单任务动作（``task_action``）和媒体库动作（``library_action``）。
自动巡检诊断后会对安全动作直接入队；terminate/delete 永不自动。
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import __version__
from .models import TaskStatus
from .web_api import api_task_detail, api_tasks, serialize_health

DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_QUESTION_CHARS = 8000
# ponytail: jsonl 超过这个体积再喂给模型会直接超时；轮换会话比截断历史更简单。
SESSION_MAX_BYTES = 256 * 1024
LOG = logging.getLogger(__name__)

# ---- hermes 式长期记忆：跨会话记住用户偏好/纠正/事实/教训 ----
# 文件格式与 pi-hermes-memory 兼容（MEMORY.md，一行一条带日期前缀），
# 存在数据卷上，注入系统提示 + 每轮对话后异步提取新条目。
MEMORY_MAX_CHARS = 6000
MEMORY_TRIM_CHARS = 4000

MEMORY_INJECTION_HEADER = (
    "\n\n---- 长期记忆（你与这位用户长期共事积累的认识，供参考；以最新对话为准）----\n"
)

MEMORY_EXTRACT_SYSTEM_PROMPT = (
    "你是记忆管理器。从对话中提取值得长期记住的信息：用户的身份与偏好、对助手回答的纠正、"
    "关于这套系统的重要事实、踩过的坑和失败教训。已有记忆不要重复收录；一次性的任务状态"
    "（如某任务当前卡在哪个阶段）不属于长期记忆。只输出新增条目，每行一条，"
    "格式为「- YYYY-MM-DD 内容」；没有任何新增就只输出 NOTHING。"
    "绝不输出 API key、token、密码、cookie 等敏感信息。"
)

_SECRET_LINE_RE = re.compile(r"sk-[A-Za-z0-9]{10,}|(?:api[_-]?key|token|password|passwd|cookie|密码|密钥)\s*[:=]", re.I)

# 关闭自动修复时，巡检只启用这些查询工具；手动会话仍使用完整列表。
ASSISTANT_READONLY_TOOL_NAMES = "task_detail,query_tasks,task_events,system_stats,strm_holes"
ASSISTANT_TOOL_NAMES = ASSISTANT_READONLY_TOOL_NAMES + ",task_action,library_action"
TOOL_ENV_PATTERN = re.compile(
    r"^(TG_|CMS_|EMBY_|P115_|OPENAI_|WEB_|HDHIVE_|SELF_SHARE|BACKUP_|DATABASE_PATH|STRM_|HF_|GH_|GITHUB)"
)
TOOL_ENV_KEEP = frozenset(
    {
        "DATABASE_PATH",
        "CMS_TOOLS_SCRIPT",
        "CMS_TOOLS_OPS_SCRIPT",
        "CMS_STATE_DB_PATH",
        "STRM_LIBRARY_MAP",
        "STRM_SOURCE_ROOTS",
    }
)


def tools_enabled() -> bool:
    return str(os.environ.get("PI_ASSISTANT_TOOLS") or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def resolve_extensions_path() -> str:
    override = str(os.environ.get("PI_ASSISTANT_EXTENSIONS") or "").strip()
    if override:
        return override
    candidates = [
        Path("/app/pi-extensions/cms-tools.ts"),
        Path(__file__).resolve().parent.parent / "pi-extensions" / "cms-tools.ts",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return ""


def sanitized_env() -> dict[str, str]:
    """子进程环境：剥掉业务密钥（TG/CMS/Emby/115/AI key 等），助手工具与
    pi 自身用不到它们；即使模型被诱导读环境也拿不到敏感值。"""
    keep = {}
    for key, value in os.environ.items():
        if TOOL_ENV_PATTERN.match(key) and key not in TOOL_ENV_KEEP:
            continue
        keep[key] = value
    return keep


def memory_enabled() -> bool:
    return str(os.environ.get("PI_ASSISTANT_MEMORY") or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def assistant_memory_dir(session_dir: Path | None = None) -> Path:
    override = str(os.environ.get("PI_ASSISTANT_MEMORY_DIR") or "").strip()
    if override:
        return Path(override)
    base = Path(session_dir).parent if session_dir else assistant_session_dir(None).parent
    return base / "assistant-memory"


def read_memory_context(session_dir: Path | None = None, *, max_chars: int = 4000) -> str:
    """读取长期记忆文本（MEMORY.md 尾部优先，超长从头裁剪）。"""
    if not memory_enabled():
        return ""
    path = assistant_memory_dir(session_dir) / "MEMORY.md"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > max_chars:
        # 保留较新的条目（文件按时间追加，新的在尾部）。
        text = text[-max_chars:]
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1 :]
    return text.strip()


def append_memory_entries(output: str, session_dir: Path | None = None) -> list[str]:
    """把记忆提取的输出写进 MEMORY.md；返回实际新增的条目。"""
    if not memory_enabled():
        return []
    entries: list[str] = []
    for raw_line in str(output or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("-"):
            continue
        line = line.lstrip("-").strip()
        # 模型可能自带日期前缀，剥掉后统一补当前日期。
        line = re.sub(r"^\d{4}-\d{2}-\d{2}\s+", "", line)
        if not line or line.upper() == "NOTHING":
            continue
        if _SECRET_LINE_RE.search(line):
            LOG.info("Assistant memory entry dropped by secret filter")
            continue
        if line not in entries:
            entries.append(line)
    if not entries:
        return []
    memory_dir = assistant_memory_dir(session_dir)
    try:
        memory_dir.mkdir(parents=True, exist_ok=True)
        path = memory_dir / "MEMORY.md"
        existing = ""
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError:
            pass
        today = time.strftime("%Y-%m-%d")
        lines = [f"- {today} {entry}" for entry in entries if entry not in existing]
        if not lines:
            return []
        content = existing.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
        if len(content) > MEMORY_MAX_CHARS:
            content = content[-MEMORY_TRIM_CHARS:]
            newline = content.find("\n")
            if newline != -1:
                content = content[newline + 1 :]
        path.write_text(content.lstrip("\n"), encoding="utf-8")
        return lines
    except OSError as exc:
        LOG.warning("Assistant memory write failed: %s", exc)
        return []


def extract_memory_async(question: str, reply: str, session_dir: Path | None = None) -> None:
    """对话结束后在后台提取长期记忆（fire-and-forget，失败静默）。"""
    if not memory_enabled():
        return

    def work() -> None:
        try:
            existing = read_memory_context(session_dir, max_chars=MEMORY_MAX_CHARS)
            conversation = (
                f"已有记忆：\n{existing or '（空）'}\n\n"
                f"对话：\n用户：{str(question)[:2000]}\n助手：{str(reply)[:1500]}"
            )
            result = run_pi(
                conversation,
                session_id=None,
                session_dir=session_dir or assistant_session_dir(None),
                model=assistant_model(),
                timeout=45.0,
                system_prompt=MEMORY_EXTRACT_SYSTEM_PROMPT,
                tools=False,
            )
            added = append_memory_entries(result.get("reply", ""), session_dir)
            if added:
                LOG.info("Assistant memory learned %d new entries", len(added))
        except Exception:
            LOG.debug("Assistant memory extraction failed", exc_info=True)

    threading.Thread(target=work, name="assistant-memory", daemon=True).start()

# needs_action 自动诊断：结果写进任务 metadata（Web 任务详情可见），
# event_id 记录诊断时最新事件——只有原因变化（新事件）才重新诊断。
DIAGNOSIS_META_KEY = "assistant_diagnosis"
AUTO_DIAGNOSIS_QUESTION = (
    "该任务已进入 needs_action。先用 task_detail / task_events 核实，再处理。"
    "归属歧义：直接 task_action resume_organizing（重新解析 115 目标，不要 reprocess）。"
    "have_vio_file / 分享失效：不要改任务，只写结论。"
    "其他安全动作可直接 task_action；terminate 不要自动执行。"
)

# 自动修复：永不自动 terminate/delete；reprocess 有额外风险门槛。
AUTO_REPAIR_SAFE_ACTIONS = ("retry", "resume_organizing", "emby", "restore")
AUTO_REPAIR_ONCE_ACTIONS = ("reprocess",)
_SHARE_RISK_MARKERS = (
    "have_vio_file",
    "分享不可用",
    "变为不可用",
    "风险标记",
    "不可用状态",
    "源文件已保留",
    "违规",
    "vio_file",
    "分享失效",
)
_AMBIGUOUS_OWNERSHIP_MARKERS = (
    "归属存在歧义",
    "已停止自动绑定",
)
_EXCLUDED_DEST_MARKERS = (
    "排除目录",
    "判定冗余",
)
_SHARE_LIMIT_MARKERS = (
    "限制分享",
)
_DIAGNOSIS_REASON_NOISE = (
    "质量巡检记录终态时间",
    "继续整理已入队",
    "AI助手自动修复",
    "触发从头重跑",
    "STRM 恢复已入队",
    "触发重试",
    "触发 Emby",
)

# 传给模型的任务字段白名单：serialize_task 的完整 dict 含 metadata/URL 等
# 大而敏感的内容，快照只需要诊断要用的部分。
_TASK_FIELDS = (
    "id",
    "display_title",
    "source_type",
    "stage",
    "status",
    "strm_mode",
    "category",
    "tmdb_id",
    "error",
    "retry_count",
    "next_run_at",
    "available_actions",
    "why_slow",
    "stage_elapsed",
    "updated_at",
    "last_event",
)

ASSISTANT_SYSTEM_PROMPT = (
    "你是 cms-tg-ingest 的运维助手，只处理入库任务、STRM、115 分享和 Emby。不陪聊。\n"
    "任务状态在任务库；115 文件索引在 CMS 云盘库（默认 /cms/cms-online.db）。"
    "缺 strm 用 strm_holes 现查，不要把库内容或当天的洞数写进记忆。\n"
    "用户消息末尾可能附有「系统快照」JSON。回答规则：\n"
    "1. 先用工具核实再下结论，不要编造快照里没有的状态、ID 或数值。\n"
    "2. 只有 task_detail / query_tasks / task_events / system_stats / strm_holes，"
    "以及需确认的 task_action / library_action。没有文件搜索。\n"
    "3. 结论 → 依据 → 下一步。\n"
    "4. task_action（retry/reprocess/resume_organizing/emby/restore/terminate）"
    "和 library_action（delete/emby_scan）与 Web 按钮同源。terminate 和 delete 必须用户本轮明确确认。"
    "分享风控、排除目录、115 限制分享都不要重跑；限制分享不是任务失败。\n"
    "5. 绝不读取或输出密钥、密码、token、cookie。\n"
    "6. 简体中文，先结论。信息不足就说缺什么。旧快照以最新一次为准。"
)


class AssistantError(RuntimeError):
    """pi 调用失败（非零退出、输出不可解析等）。"""


class AssistantTimeout(AssistantError):
    """pi 调用超时。"""


def resolve_pi_binary() -> str:
    return str(os.environ.get("PI_ASSISTANT_BIN") or "").strip() or shutil.which("pi") or ""


def assistant_session_dir(store: Any) -> Path:
    override = str(os.environ.get("PI_ASSISTANT_SESSION_DIR") or "").strip()
    if override:
        return Path(override)
    db_path = str(getattr(store, "db_path", "") or "")
    base = Path(db_path).parent if db_path else Path("/data")
    return base / "assistant-sessions"


def assistant_timeout() -> float:
    try:
        return max(10.0, float(os.environ.get("PI_ASSISTANT_TIMEOUT") or DEFAULT_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS


def assistant_model() -> str:
    return str(os.environ.get("PI_ASSISTANT_MODEL") or "").strip()


def auto_diagnosis_enabled() -> bool:
    return str(os.environ.get("PI_ASSISTANT_AUTO_DIAGNOSIS") or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def auto_repair_enabled() -> bool:
    return str(os.environ.get("PI_ASSISTANT_AUTO_REPAIR") or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


def watch_interval_seconds(default: float = 900.0) -> float:
    """巡检间隔，默认 15 分钟。PI_ASSISTANT_WATCH_INTERVAL 可覆盖。"""
    return max(60.0, _env_seconds("PI_ASSISTANT_WATCH_INTERVAL", default))


def diagnosis_cooldown_seconds() -> float:
    """同一任务两次自动诊断的最小间隔，默认 6 小时（即使事件变了）。"""
    return _env_seconds("PI_ASSISTANT_DIAGNOSIS_COOLDOWN", 6 * 3600)


# ---- 助手自身健康与用量：统计写在数据卷上，巡检、脚本、Web 共享一份 ----
# ponytail: 跨进程读改写有丢计数窗口（pi 动作很稀疏），只用于观测，不参与判定。
ASSISTANT_STATS_FILENAME = "assistant-stats.json"
_STATS_LOCK = threading.Lock()
_STATS_NUMERIC = (
    "runs",
    "failures",
    "consecutive_failures",
    "tokens_input",
    "tokens_output",
    "tokens_total",
    "cost_total",
    "actions_applied",
    "actions_skipped",
)


def assistant_stats_path(session_dir: Path | None = None) -> Path:
    base = Path(session_dir).parent if session_dir else assistant_session_dir(None).parent
    return base / ASSISTANT_STATS_FILENAME


def read_assistant_stats(session_dir: Path | None = None) -> dict[str, Any]:
    """读助手运行统计；文件缺失或损坏时返回零值骨架。"""
    stats: dict[str, Any] = {key: 0 for key in _STATS_NUMERIC}
    stats.update(
        {
            "last_run_at": 0.0,
            "last_error": "",
            "last_error_at": 0.0,
            "last_action": "",
            "last_action_at": 0.0,
            "updated_at": 0.0,
        }
    )
    try:
        data = json.loads(assistant_stats_path(session_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return stats
    if not isinstance(data, dict):
        return stats
    for key, value in data.items():
        if key not in stats:
            continue
        if key in _STATS_NUMERIC:
            try:
                stats[key] = float(value or 0)
            except (TypeError, ValueError):
                continue
        else:
            stats[key] = value
    return stats


def _write_assistant_stats(
    *,
    deltas: dict[str, float] | None = None,
    sets: dict[str, Any] | None = None,
    session_dir: Path | None = None,
) -> None:
    with _STATS_LOCK:
        stats = read_assistant_stats(session_dir)
        for key, amount in (deltas or {}).items():
            stats[key] = float(stats.get(key) or 0) + float(amount)
        stats.update(sets or {})
        stats["updated_at"] = time.time()
        path = assistant_stats_path(session_dir)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(stats, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            LOG.debug("Assistant stats write failed: %s", exc)


def record_assistant_run(
    *,
    ok: bool,
    session_dir: Path | None = None,
    error: str = "",
    usage: Any = None,
) -> None:
    """记一次 pi 调用：失败连击数 + token 用量（供 system_stats / 快照观测）。"""
    deltas: dict[str, float] = {"runs": 1.0}
    sets: dict[str, Any] = {"last_run_at": time.time()}
    if ok:
        sets["consecutive_failures"] = 0.0
        if isinstance(usage, dict):
            cost = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
            for stat_key, source in (
                ("tokens_input", "input"),
                ("tokens_output", "output"),
                ("tokens_total", "totalTokens"),
            ):
                try:
                    deltas[stat_key] = float(usage.get(source) or 0)
                except (TypeError, ValueError):
                    deltas[stat_key] = 0.0
            try:
                deltas["cost_total"] = float(cost.get("total") or 0)
            except (TypeError, ValueError):
                deltas["cost_total"] = 0.0
    else:
        deltas["failures"] = 1.0
        deltas["consecutive_failures"] = 1.0
        sets["last_error"] = str(error or "")[:300]
        sets["last_error_at"] = time.time()
    _write_assistant_stats(deltas=deltas, sets=sets, session_dir=session_dir)


def record_assistant_action(*, action: str, applied: bool, session_dir: Path | None = None) -> None:
    """记一次 pi 发起的任务动作（成功/被拒都记）。"""
    _write_assistant_stats(
        deltas={"actions_applied" if applied else "actions_skipped": 1.0},
        sets={"last_action": str(action or ""), "last_action_at": time.time()},
        session_dir=session_dir,
    )


def assistant_status(session_dir: Path | None = None) -> dict[str, Any]:
    """助手自身健康：开关、模型、最近运行/连续失败、token 与动作累计。"""
    stats = read_assistant_stats(session_dir)
    return {
        "tools": tools_enabled(),
        "memory": memory_enabled(),
        "auto_diagnosis": auto_diagnosis_enabled(),
        "auto_repair": auto_repair_enabled(),
        "model": assistant_model() or "default",
        "runs": int(stats.get("runs") or 0),
        "failures": int(stats.get("failures") or 0),
        "consecutive_failures": int(stats.get("consecutive_failures") or 0),
        "last_run_at": stats.get("last_run_at") or 0.0,
        "last_error": str(stats.get("last_error") or ""),
        "tokens_total": int(stats.get("tokens_total") or 0),
        "cost_total": float(stats.get("cost_total") or 0.0),
        "actions_applied": int(stats.get("actions_applied") or 0),
        "last_action": str(stats.get("last_action") or ""),
    }


# ---- 并发闸门：pi 子进程数上限 + 同一会话串行 ----
_RUN_SLOTS: threading.BoundedSemaphore | None = None
_RUN_SLOTS_LOCK = threading.Lock()
_RUN_SESSION_LOCKS: dict[str, threading.Lock] = {}


def _run_slots() -> threading.BoundedSemaphore:
    global _RUN_SLOTS
    with _RUN_SLOTS_LOCK:
        if _RUN_SLOTS is None:
            try:
                limit = max(1, int(os.environ.get("PI_ASSISTANT_MAX_CONCURRENCY") or 3))
            except (TypeError, ValueError):
                limit = 3
            _RUN_SLOTS = threading.BoundedSemaphore(limit)
        return _RUN_SLOTS


@contextlib.contextmanager
def _assistant_run_slot(session_id: str | None):
    """占一个 pi 并发位；同一 session_id 同时只允许一次调用（pi 会话文件不并发写）。

    排队超时（PI_ASSISTANT_QUEUE_TIMEOUT，默认 30 秒）或同会话重复调用直接抛
    AssistantError，由调用方回给用户，而不是让请求无限堆积。
    """
    slots = _run_slots()
    if not slots.acquire(timeout=_env_seconds("PI_ASSISTANT_QUEUE_TIMEOUT", 30.0)):
        raise AssistantError("助手繁忙（排队超时），请稍后重试")
    lock: threading.Lock | None = None
    locked = False
    try:
        if session_id:
            # ponytail: 会话锁不回收（诊断会话一个任务一个 id），每天几条量级，先不管。
            with _RUN_SLOTS_LOCK:
                lock = _RUN_SESSION_LOCKS.setdefault(str(session_id), threading.Lock())
            locked = lock.acquire(blocking=False)
            if not locked:
                raise AssistantError("该会话正在处理上一条消息，请稍候再发")
        yield
    finally:
        if lock is not None and locked:
            lock.release()
        slots.release()


def _pi_run(fn):
    """给 run_pi / run_pi_stream 套上并发闸门与用量统计（两处入口只写一次）。"""

    @functools.wraps(fn)
    def wrapper(question: str, *, session_id: str | None = None, **kwargs):
        with _assistant_run_slot(session_id):
            try:
                result = fn(question, session_id=session_id, **kwargs)
            except AssistantError as exc:
                record_assistant_run(ok=False, session_dir=kwargs.get("session_dir"), error=str(exc))
                raise
        usage = result.pop("_usage", None) if isinstance(result, dict) else None
        record_assistant_run(ok=True, session_dir=kwargs.get("session_dir"), usage=usage)
        return result

    return wrapper


def prune_assistant_sessions(
    session_dir: Path | None = None,
    *,
    keep_days: float = 7.0,
    max_files: int = 300,
) -> int:
    """清理 pi 会话文件：保留最近 keep_days 天且不超过 max_files 个，返回删除数。"""
    base = Path(session_dir) if session_dir else assistant_session_dir(None)

    def safe_mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    try:
        files = sorted(base.rglob("*.jsonl"), key=safe_mtime, reverse=True)
    except OSError:
        return 0
    cutoff = time.time() - max(0.0, keep_days) * 86400.0
    removed = 0
    for index, path in enumerate(files):
        if index < max_files and safe_mtime(path) >= cutoff:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        LOG.info("Assistant sessions pruned: %d file(s) under %s", removed, base)
    return removed


# ---- 长期记忆的查看与删除（Web / Telegram 都走这两个函数）----
def read_memory_entries(session_dir: Path | None = None) -> list[str]:
    """按文件顺序返回记忆条目（含日期前缀）。"""
    path = assistant_memory_dir(session_dir) / "MEMORY.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def delete_memory_entries(indexes: list[int], session_dir: Path | None = None) -> list[str]:
    """按 1-based 序号删除记忆条目，返回被删条目（越界序号忽略）。"""
    wanted = {int(index) for index in indexes if int(index) > 0}
    if not wanted:
        return []
    entries = read_memory_entries(session_dir)
    removed = [entry for position, entry in enumerate(entries, start=1) if position in wanted]
    if not removed:
        return []
    kept = [entry for position, entry in enumerate(entries, start=1) if position not in wanted]
    path = assistant_memory_dir(session_dir) / "MEMORY.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{entry}\n" for entry in kept), encoding="utf-8")
    except OSError as exc:
        LOG.warning("Assistant memory delete failed: %s", exc)
        return []
    LOG.info("Assistant memory: %d entr(ies) deleted", len(removed))
    return removed


def parse_memory_indexes(text: str) -> list[int]:
    """解析「1」「1,3,5」这类记忆序号。"""
    return [int(part) for part in re.findall(r"\d+", str(text or ""))]


def _task_text_blob(task: Any, store: Any | None = None) -> str:
    texts: list[str] = [str(getattr(task, "error_summary", "") or "")]
    metadata = getattr(task, "metadata", {}) or {}
    if isinstance(metadata, dict):
        # 助手自己的诊断文本必然会复述风险词，拿它当「当前风险」的证据会自我投毒（#432 实测），故排除。
        scannable = {key: value for key, value in metadata.items() if key != DIAGNOSIS_META_KEY}
        texts.append(json.dumps(scannable, ensure_ascii=False, default=str)[:4000])
    if store is not None:
        try:
            task_id = int(getattr(task, "id", 0) or 0)
            if task_id:
                for event in store.list_events(task_id)[-8:]:
                    texts.append(str((event or {}).get("message") or ""))
        except Exception:
            pass
    return " ".join(texts).lower()


def _task_looks_share_risk(task: Any, store: Any | None = None) -> bool:
    """分享失效判定：管线写下的结论是权威的，文本标记只在没有任何结论时兜底。"""
    metadata = getattr(task, "metadata", {}) or {}
    if isinstance(metadata, dict):
        invalid_values = {"invalid", "unavailable"}
        for key in ("share_validation_status", "share_review_status"):
            if str(metadata.get(key) or "").strip().lower() in invalid_values:
                return True
        if str(metadata.get("invalid_share_status") or "").strip():
            return True
        # 复验成功后管线会写回结论；此时历史事件里的旧风险词只说明过去，
        # 不当它永久挡死自愈（#410/#432 实测因此卡在 needs_action）。
        # 只认结论性成功值：pending/unknown 仍走文本兜底，不确定就不放行。
        if {str(metadata.get(key) or "").strip().lower() for key in ("share_validation_status", "share_review_status")} & {"valid", "passed"}:
            return False
    blob = _task_text_blob(task, store)
    return any(marker.lower() in blob for marker in _SHARE_RISK_MARKERS)


def _task_looks_ambiguous_ownership(task: Any, store: Any | None = None) -> bool:
    blob = _task_text_blob(task, store)
    return any(marker.lower() in blob for marker in _AMBIGUOUS_OWNERSHIP_MARKERS)


def _task_looks_excluded_dest(task: Any, store: Any | None = None) -> bool:
    metadata = getattr(task, "metadata", {}) or {}
    if isinstance(metadata, dict) and str(metadata.get("excluded_dest_folder") or "").strip():
        return True
    blob = _task_text_blob(task, store)
    return any(marker.lower() in blob for marker in _EXCLUDED_DEST_MARKERS)


def _task_looks_share_limited(task: Any, store: Any | None = None) -> bool:
    blob = _task_text_blob(task, store)
    return any(marker.lower() in blob for marker in _SHARE_LIMIT_MARKERS)


def rule_diagnosis(task: Any, store: Any | None = None) -> str:
    """规则已经能下的结论。非空则不调模型，也不自动重跑。"""
    if _task_looks_share_risk(task, store):
        return "分享被 115 风控或已失效。不要重跑，不要重建分享。源文件保留，等人在 115 申诉或删除任务。"
    if _task_looks_excluded_dest(task, store):
        return "文件在排除目录。不要继续整理或重跑。想要的版本手动移入库后再继续；不要就删除任务。"
    if _task_looks_share_limited(task, store):
        return "115 限制了分享。这不是任务失败，不要 retry 或 reprocess。等限制解除后再补分享。"
    return ""


def tried_auto_repair_actions(diagnosis: Any) -> list[str]:
    if not isinstance(diagnosis, dict):
        return []
    tried: list[str] = []
    for item in diagnosis.get("auto_repair_tried") or []:
        text = str(item or "").strip()
        if text and text not in tried:
            tried.append(text)
    action = str(diagnosis.get("auto_repair_action") or "").strip()
    if action and action not in tried:
        tried.append(action)
    return tried


def diagnosis_reason(task: Any, store: Any | None = None) -> str:
    """needs_action 的稳定原因：忽略质量巡检时间戳和自动修复入队事件。"""
    summary = str(getattr(task, "error_summary", "") or "").strip()
    if summary:
        return summary[:240]
    if store is None:
        return ""
    try:
        task_id = int(getattr(task, "id", 0) or 0)
        if not task_id:
            return ""
        for event in reversed(list(store.list_events(task_id) or [])):
            msg = str((event or {}).get("message") or "").strip()
            if not msg or any(noise in msg for noise in _DIAGNOSIS_REASON_NOISE):
                continue
            if str((event or {}).get("status") or "") == "needs_action":
                return msg[:240]
    except Exception:
        return ""
    return ""


def choose_auto_repair_action(task: Any, store: Any, *, max_retries: int = 3) -> str:
    """选出本轮可自动执行的动作。空字符串表示仍需人工。

    优先级：retry > resume_organizing > emby > restore > reprocess。
    归属歧义只试一次 resume_organizing（重新解析 115 目标），不自动 reprocess。
    分享风控、排除目录、115 限制分享不自动重跑。terminate / delete 永不自动。
    """
    if rule_diagnosis(task, store):
        return ""
    from .task_actions import available_task_actions
    metadata = getattr(task, "metadata", {}) or {}
    diagnosis = metadata.get(DIAGNOSIS_META_KEY) if isinstance(metadata, dict) else None
    tried = tried_auto_repair_actions(diagnosis)
    actions = available_task_actions(task, max_retries, store=store)
    if _task_looks_ambiguous_ownership(task, store):
        if "resume_organizing" in actions and "resume_organizing" not in tried:
            return "resume_organizing"
        return ""
    for action in AUTO_REPAIR_SAFE_ACTIONS:
        if action in actions and action not in tried:
            return action
    if "reprocess" in actions and "reprocess" not in tried:
        return "reprocess"
    return ""


def build_task_brief(task: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(task, dict):
        return None
    brief = {key: task.get(key) for key in _TASK_FIELDS if task.get(key) not in (None, "", [], {})}
    events = task.get("events")
    if isinstance(events, list) and events:
        brief["recent_events"] = [
            {k: ev.get(k) for k in ("stage", "status", "message", "created_at")}
            for ev in events[-8:]
            if isinstance(ev, dict)
        ]
    return brief


# 快照里的 health 只留诊断用得上的字段：serialize_health 还带一串 epoch
# 时间戳和备份明细，对模型是噪音（要细节让助手调 system_stats）。
_SNAPSHOT_HEALTH_FIELDS = (
    "enabled",
    "recent_count",
    "pending_count",
    "running_count",
    "needs_action_count",
    "problem_count",
    "lock_wait_count",
    "p115_cooldown_active",
    "runner_heartbeat_stale",
    "runner_state",
    "runner_active",
    "runner_active_task_id",
    "runner_active_stage",
    "wait_details",
    "latest_problem",
    "latest_lock_wait",
)


def _compact_assistant(status: dict[str, Any]) -> dict[str, Any]:
    """助手自身健康：只带能说明「助手是不是在连续失败」的字段。"""
    compact = {
        key: status[key]
        for key in ("runs", "failures", "consecutive_failures", "tokens_total", "actions_applied")
        if status.get(key)
    }
    last_error = str(status.get("last_error") or "")
    if last_error:
        compact["last_error"] = last_error[:200]
    return compact


def _snapshot_health(health: dict[str, Any] | None, session_dir: Path | None = None) -> dict[str, Any]:
    source = health or {}
    compact = {
        key: source.get(key) for key in _SNAPSHOT_HEALTH_FIELDS if source.get(key) not in (None, "", [], {})
    }
    for key in ("latest_problem", "latest_lock_wait"):
        if isinstance(compact.get(key), dict):
            compact[key] = build_task_brief(compact[key])
    backup = source.get("backup")
    if isinstance(backup, dict) and (backup.get("error") or backup.get("status") not in (None, "", "never")):
        compact["backup"] = {key: backup[key] for key in ("status", "error") if backup.get(key)}
    assistant_state = _compact_assistant(assistant_status(session_dir))
    if assistant_state:
        compact["assistant"] = assistant_state
    return compact


def build_context_payload(
    *,
    version: str,
    health: dict[str, Any] | None,
    open_tasks: list[dict[str, Any]],
    task_detail: dict[str, Any] | None = None,
    session_dir: Path | None = None,
) -> dict[str, Any]:
    compact_health = _snapshot_health(health, session_dir)
    payload: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "version": version,
        "health": compact_health,
        "open_tasks": [build_task_brief(task) for task in open_tasks[:15]],
    }
    if task_detail is not None:
        payload["focus_task"] = build_task_brief(task_detail)
    return payload


def build_snapshot(
    store: Any,
    *,
    engine_enabled: bool = True,
    max_retries: int = 3,
    task_id: int = 0,
    guards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """采集诊断快照：健康状态 + 开放任务摘要 + 可选聚焦任务（含最近事件）。

    Web 助手与 Telegram /助手 共用，保证两边看到同样的上下文。guards 是
    可选的 CMS 守卫状态 dict（cms_strm_guard / cms_direct_strm_guard /
    cms_os_strm_guard），由调用方按需传入（Web 有缓存过的守卫结果）。
    """
    guards = guards or {}
    health = serialize_health(
        store,
        enabled=engine_enabled,
        cms_guard=guards.get("cms_strm_guard"),
        cms_direct_guard=guards.get("cms_direct_strm_guard"),
        cms_os_guard=guards.get("cms_os_strm_guard"),
    )
    open_items = api_tasks(
        store,
        limit=15,
        open_only=True,
        lifecycle_actions_enabled=engine_enabled,
        max_retries=max_retries,
    )["items"]
    # 列表不附事件流（默认有 task_detail/task_events）；只给需要人工的条目留
    # 最后一条说明——那就是要处理的原因，其余状态省下这段体积。
    attention_statuses = {TaskStatus.NEEDS_ACTION.value, TaskStatus.FAILED.value}
    for item in open_items:
        if str(item.get("status") or "") not in attention_statuses:
            continue
        try:
            events = store.list_events(int(item["id"]))
        except (TypeError, ValueError):
            continue
        if events:
            item["last_event"] = str((events[-1] or {}).get("message") or "")[:160]
    detail = None
    try:
        focused_id = int(task_id)
    except (TypeError, ValueError):
        focused_id = 0
    if focused_id > 0:
        detail = api_task_detail(
            store,
            focused_id,
            lifecycle_actions_enabled=engine_enabled,
            max_retries=max_retries,
        )
    return build_context_payload(
        version=__version__,
        health=health,
        open_tasks=open_items,
        task_detail=detail,
        session_dir=assistant_session_dir(store),
    )


def diagnosis_event_id(store: Any, task_id: int) -> int:
    """任务最新事件的 id：用于判断 needs_action 原因是否变化（变化才重新诊断）。"""
    try:
        events = store.list_events(int(task_id))
        return int(events[-1].get("id") or 0) if events else 0
    except (TypeError, ValueError, AttributeError):
        return 0


def build_user_message(question: str, context: dict[str, Any]) -> str:
    return (
        f"{question}\n\n"
        "---- 系统快照（自动采集，供诊断参考）----\n"
        f"{json.dumps(context, ensure_ascii=False, default=str)}"
    )


def _extract_usage(stdout: str) -> dict[str, Any] | None:
    """取最后一次 assistant 消息的 token 用量（pi NDJSON 里 message.usage）。"""
    usage: dict[str, Any] | None = None
    for line in str(stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            candidate = message.get("usage")
            if isinstance(candidate, dict):
                usage = candidate
    return usage


def _parse_reply(stdout: str) -> str:
    reply = ""
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            parts = [
                str(part.get("text") or "")
                for part in message.get("content") or []
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            text = "".join(parts).strip()
            if text and event.get("type") in {"message_end", "message_update"}:
                reply = text
    if not reply:
        raise AssistantError("pi 未返回可解析的回复")
    return reply


def new_session_id() -> str:
    return str(uuid.uuid4())


def session_jsonl_paths(session_dir: Path, session_id: str) -> list[Path]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    try:
        return [path for path in Path(session_dir).glob(f"*_{sid}.jsonl") if path.is_file()]
    except OSError:
        return []


def session_is_bloated(session_dir: Path, session_id: str) -> bool:
    for path in session_jsonl_paths(session_dir, session_id):
        try:
            if path.stat().st_size > SESSION_MAX_BYTES:
                return True
        except OSError:
            continue
    return False


def resolve_chat_session_id(session_id: str | None, session_dir: Path) -> str:
    """同一对话复用 session_id；jsonl 过大则换新会话，避免把旧工具结果再喂给模型。"""
    sid = str(session_id or "").strip()
    if not sid or session_is_bloated(session_dir, sid):
        return new_session_id()
    return sid


def _kill_pi(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    poll = getattr(proc, "poll", None)
    try:
        if callable(poll) and proc.poll() is not None:
            return
    except Exception:
        pass
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            os.killpg(int(pid), signal.SIGKILL)
            return
        except (OSError, ProcessLookupError, TypeError):
            pass
    killer = getattr(proc, "kill", None)
    if callable(killer):
        try:
            killer()
        except Exception:
            pass


def _build_pi_argv(
    question: str,
    *,
    session_id: str | None,
    session_dir: Path,
    binary: str,
    system_prompt: str | None,
    inject_memory: bool,
    model: str,
    tools: bool | None = None,
    automation: bool = False,
) -> tuple[list[str], dict[str, str]]:
    if tools is None or automation:
        tools = tools is not False and tools_enabled()
    argv = [
        binary,
        "--print",
        "--mode",
        "json",
        "--system-prompt",
        system_prompt or ASSISTANT_SYSTEM_PROMPT,
        # 禁用发现类来源（用户编码配置/技能/上下文文件），扩展只加载我们
        # 随镜像分发的只读工具（-e 显式路径不受 --no-extensions 影响）。
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-context-files",
        "--no-approve",
        "--session-dir",
        str(session_dir),
    ]
    extension_path = resolve_extensions_path() if tools else ""
    if extension_path:
        tool_names = ASSISTANT_READONLY_TOOL_NAMES if automation and not auto_repair_enabled() else ASSISTANT_TOOL_NAMES
        argv += ["-e", extension_path, "--tools", tool_names]
    else:
        argv.append("--no-tools")
    if session_id:
        argv += ["--session-id", session_id]
    else:
        argv.append("--no-session")
    if inject_memory:
        memory = read_memory_context(session_dir)
        if memory:
            argv[argv.index("--system-prompt") + 1] += MEMORY_INJECTION_HEADER + memory
    if str(model or "").strip():
        argv += ["--model", str(model).strip()]
    env = sanitized_env()
    config_dir = str(os.environ.get("PI_ASSISTANT_CONFIG_DIR") or "").strip()
    if config_dir:
        env["PI_CODING_AGENT_DIR"] = config_dir
    if automation:
        # 自动巡检（无人确认）会话：扩展据此一律拦截 terminate（见 cms-tools.ts）。
        env["CMS_TOOLS_AUTOMATION"] = "1"
    return argv, env


@_pi_run
def run_pi(
    question: str,
    *,
    session_id: str | None,
    session_dir: Path,
    binary: str = "",
    model: str = "",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    system_prompt: str | None = None,
    inject_memory: bool = False,
    tools: bool | None = None,
    automation: bool = False,
) -> dict[str, str]:
    """非交互调用 pi，返回 {reply, session_id}。失败抛 AssistantError/TimeoutExpired。

    session_id=None 时用 --no-session（一次性调用，如记忆提取）；
    inject_memory=True 时把长期记忆注入系统提示。
    """
    binary = binary or resolve_pi_binary()
    if not binary:
        raise AssistantError(
            "未找到 pi（@earendil-works/pi-coding-agent）。请安装 pi 并确保其在 PATH 中，"
            "或通过 PI_ASSISTANT_BIN 指定路径。"
        )
    session_dir = Path(session_dir)
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AssistantError(f"无法创建会话目录 {session_dir}: {exc}") from exc
    argv, env = _build_pi_argv(
        question,
        session_id=session_id,
        session_dir=session_dir,
        binary=binary,
        system_prompt=system_prompt,
        inject_memory=inject_memory,
        model=model,
        tools=tools,
        automation=automation,
    )
    # 容器冷启动后的首次调用可能撞上 pi 自身 bootstrap 的瞬态失败：
    # 进程级失败重试一次再放弃，避免任务背上数小时的诊断退避。
    proc = None
    stderr_tail = ""
    for attempt in (1, 2):
        try:
            proc = subprocess.run(  # noqa: S603 - 固定 argv，无 shell
                argv,
                input=question,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                cwd=str(session_dir),
            )
        except subprocess.TimeoutExpired as exc:
            raise AssistantTimeout(f"助手响应超时（超过 {timeout:.0f} 秒），可稍后重试或调大 PI_ASSISTANT_TIMEOUT") from exc
        if proc.returncode == 0:
            return {
                "reply": _parse_reply(proc.stdout or ""),
                "session_id": session_id or "",
                "_usage": _extract_usage(proc.stdout or "") or {},
            }
        stderr_tail = (proc.stderr or proc.stdout or "")[-600:].strip()
        if attempt == 1:
            LOG.warning("pi run failed (attempt 1/2), retrying: %s", stderr_tail[:200])
    raise AssistantError(f"pi 退出码 {proc.returncode}: {stderr_tail or '无输出'}")


@_pi_run
def run_pi_stream(
    question: str,
    *,
    session_id: str | None,
    session_dir: Path,
    binary: str = "",
    model: str = "",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    system_prompt: str | None = None,
    inject_memory: bool = False,
    tools: bool | None = None,
    automation: bool = False,
    on_update=None,
) -> dict[str, str]:
    """流式版 run_pi：解析 stdout 的 NDJSON 事件流，把助手的阶段性文本通过
    ``on_update(latest_text)`` 回调出去（调用方自行节流）。返回值与 run_pi 一致。"""
    binary = binary or resolve_pi_binary()
    if not binary:
        raise AssistantError(
            "未找到 pi（@earendil-works/pi-coding-agent）。请安装 pi 并确保其在 PATH 中，"
            "或通过 PI_ASSISTANT_BIN 指定路径。"
        )
    session_dir = Path(session_dir)
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AssistantError(f"无法创建会话目录 {session_dir}: {exc}") from exc
    argv, env = _build_pi_argv(
        question,
        session_id=session_id,
        session_dir=session_dir,
        binary=binary,
        system_prompt=system_prompt,
        inject_memory=inject_memory,
        model=model,
        tools=tools,
        automation=automation,
    )
    proc = subprocess.Popen(  # noqa: S603 - 固定 argv，无 shell
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
        cwd=str(session_dir),
        start_new_session=True,
    )
    latest = ""
    usage: dict[str, Any] = {}
    deadline = time.time() + timeout
    returncode = -1
    timed_out = False

    def on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _kill_pi(proc)

    stderr_tail = ""

    def drain_stderr() -> None:
        nonlocal stderr_tail
        stderr = proc.stderr
        if stderr is not None:
            for chunk in iter(lambda: stderr.read(4096), ""):
                stderr_tail = (stderr_tail + chunk)[-600:]

    stderr_reader = threading.Thread(target=drain_stderr, name="pi-stderr", daemon=True)
    stderr_reader.start()
    timer = threading.Timer(max(0.05, timeout), on_timeout)
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(question)
        proc.stdin.close()
        for line in proc.stdout:
            if timed_out:
                break
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("type") not in {"message_update", "message_end"}:
                continue
            message = event.get("message") or {}
            if message.get("role") != "assistant":
                continue
            if isinstance(message.get("usage"), dict):
                usage = message["usage"]
            text = "".join(
                str(part.get("text") or "")
                for part in message.get("content") or []
                if isinstance(part, dict) and part.get("type") == "text"
            ).strip()
            if text:
                latest = text
                if on_update is not None and event.get("type") == "message_update":
                    try:
                        on_update(text)
                    except Exception:
                        LOG.debug("assistant on_update callback failed", exc_info=True)
        if timed_out:
            raise AssistantTimeout(f"助手响应超时（超过 {timeout:.0f} 秒），可稍后重试或调大 PI_ASSISTANT_TIMEOUT")
        returncode = proc.wait(timeout=max(5.0, deadline - time.time()))
    except AssistantTimeout:
        _kill_pi(proc)
        raise
    except Exception:
        if timed_out:
            raise AssistantTimeout(f"助手响应超时（超过 {timeout:.0f} 秒），可稍后重试或调大 PI_ASSISTANT_TIMEOUT")
        raise
    finally:
        timer.cancel()
        if returncode == -1 and getattr(proc, "poll", lambda: 0)() is None:
            _kill_pi(proc)
            proc.wait()
        stderr_reader.join(timeout=1)
        for stream in (proc.stdout, proc.stderr, proc.stdin):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
    if returncode != 0:
        raise AssistantError(f"pi 退出码 {returncode}: {stderr_tail.strip() or '无输出'}")
    if not latest:
        raise AssistantError("pi 未返回可解析的回复")
    return {"reply": latest, "session_id": session_id or "", "_usage": usage}
