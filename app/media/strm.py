from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from app.config import DEFAULT_OWN_SHARE_RECEIVE_CODE, MoveConfig, MovePlan, SelfShareConfig, is_relative_to, is_under_any_root, safe_resolve
from app.task_store import command_key
from app.media.intake_identity import is_season_folder_name
from app.media.classify import (
    candidate_tokens,
    explicit_task_tmdb_id,
    expected_task_tmdb_id,
    extract_tmdb_id_from_name,
    final_category_for_move,
    media_type_for_category,
    normalize_text,
    parse_recognition_json,
)

LOG = logging.getLogger("cms-tg-ingest")

MISSING_SELF_SHARE_SOURCE_REASONS = {"STRM 源目录不存在", "源目录不包含 STRM 文件", "未找到 STRM 源目录"}
SELF_SHARE_RESTORE_SYNC_RETRY_SECONDS = 60


class UnsafeMediaPathError(ValueError):
    pass


def _restore_sync_is_waiting(row: dict[str, Any], now: float | None = None) -> bool:
    if str(row.get("workflow_phase") or "") != "restore_share_sync_submitted":
        return False
    try:
        submitted_at = float(row.get("restore_sync_claimed_at") or 0)
    except (TypeError, ValueError):
        submitted_at = 0
    if submitted_at <= 0:
        try:
            submitted_at = float(row.get("updated_at") or 0)
        except (TypeError, ValueError):
            submitted_at = 0
    current_time = time.time() if now is None else float(now)
    return current_time - submitted_at < SELF_SHARE_RESTORE_SYNC_RETRY_SECONDS


def category_for_self_share_row(row: dict[str, Any]) -> str:
    for key in ("category_final", "category_choice"):
        category = str(row.get(key) or "").strip()
        if category:
            return category
    return final_category_for_move(row, parse_recognition_json(row))


def iter_strm_files(
    path: Path,
    allowed_roots: Iterable[str | Path] | None = None,
    *,
    skip_outside_links: bool = False,
):
    roots = tuple(safe_resolve(Path(root)) for root in allowed_roots) if allowed_roots is not None else None
    if roots is not None and not is_under_any_root(path, list(roots)):
        raise UnsafeMediaPathError(f"path outside allowed roots: {path}")
    try:
        # os.walk(followlinks=False) never descends into directory symlinks,
        # unlike Python 3.12 Path.rglob which follows them. A symlink loop or a
        # link pointing outside the media root can no longer recurse out of the
        # tree or blow up the stage that called us.
        for root, _dirnames, filenames in os.walk(path, followlinks=False):
            root_path = Path(root)
            for name in filenames:
                child = root_path / name
                if child.suffix.lower() != ".strm":
                    continue
                if roots is not None:
                    try:
                        resolved = safe_resolve(child)
                    except OSError:
                        continue
                    if not is_under_any_root(resolved, list(roots)):
                        # A symlink whose target escapes the allowed roots:
                        # quality inspection raises so it can report
                        # unsafe_metadata; move/copy/cleanup callers pass
                        # skip_outside_links=True so one stray link in a media
                        # library does not crash the whole stage.
                        if skip_outside_links:
                            continue
                        raise UnsafeMediaPathError(f"path outside allowed roots: {child}")
                yield child
    except OSError:
        return


def directories_with_strm(path: Path):
    """Yield every directory under ``path`` that contains at least one .strm file.

    Single os.walk, never follows directory symlinks. Replaces the previous
    O(directory_count x subtree_size) pattern of rglob-ing the whole tree once
    for the directory list and then re-walking per directory to test for .strm.
    """
    try:
        for root, _dirnames, filenames in os.walk(path, followlinks=False):
            if any(name.lower().endswith(".strm") for name in filenames):
                yield Path(root)
    except OSError:
        return


def has_strm_file(path: Path) -> bool:
    return any(iter_strm_files(path, skip_outside_links=True))


def newest_mtime(path: Path) -> float:
    newest = 0.0
    try:
        newest = path.stat().st_mtime
        for root, _dirnames, filenames in os.walk(path, followlinks=False):
            root_path = Path(root)
            try:
                newest = max(newest, root_path.stat().st_mtime)
            except OSError:
                continue
            for name in filenames:
                child = root_path / name
                try:
                    newest = max(newest, child.stat().st_mtime)
                except OSError:
                    continue
    except OSError:
        return 0.0
    return newest


def is_directory_stable(path: Path, stable_seconds: int) -> bool:
    if stable_seconds <= 0:
        return True
    mtime = newest_mtime(path)
    if not mtime:
        # newest_mtime returns 0.0 only when the tree cannot be stat'ed at
        # all; stay conservative (never claim stable) but say why so a
        # permanently skipped move is diagnosable.
        LOG.debug("STRM directory mtime unavailable, treated as unstable: %s", path)
        return False
    return time.time() - mtime >= stable_seconds


def directory_stability_metadata(path: Path, stable_seconds: int) -> dict[str, float]:
    mtime = newest_mtime(path)
    age = max(0.0, time.time() - mtime) if mtime else 0.0
    remaining = max(0.0, float(stable_seconds) - age)
    return {
        "newest_mtime": mtime,
        "stable_age_seconds": round(age, 3),
        "stable_required_seconds": float(max(0, int(stable_seconds))),
        "stable_remaining_seconds": round(remaining, 3),
    }


def destination_for_category(category: str, media_dir_name: str, config: MoveConfig) -> Path | None:
    root = config.library_roots.get(category)
    if not root:
        return None
    return safe_resolve(root / media_dir_name)


def library_category_for_path(path: Path | None, config: MoveConfig) -> str:
    if not path:
        return ""
    for category, root in config.library_roots.items():
        if is_relative_to(path, root):
            return category
    return ""


def library_media_root_for_path(path: Path, config: MoveConfig) -> tuple[Path, str] | None:
    resolved = safe_resolve(path)
    for category, root in config.library_roots.items():
        root = safe_resolve(root)
        if not is_relative_to(resolved, root):
            continue
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        if not rel.parts:
            return None
        return safe_resolve(root / rel.parts[0]), category
    return None


def find_strm_source_dir(config: MoveConfig, recognition: dict[str, Any], share_name: str = "") -> Path | None:
    tokens = candidate_tokens(recognition, share_name)
    if not tokens:
        return None
    expected_tmdb = explicit_task_tmdb_id(recognition, share_name=share_name) or expected_task_tmdb_id(recognition)
    matches: dict[Path, tuple[int, int, float]] = {}
    for root in dict.fromkeys(map(safe_resolve, config.source_roots)):
        for directory in directories_with_strm(root):
            # A season (or disc below a season) belongs to its show. Non-season
            # folders retain their own name, even under nested CMS categories.
            parts = directory.relative_to(root).parts
            media = directory
            for index, part in enumerate(parts):
                if is_season_folder_name(part) or re.fullmatch(r"S\d{1,3}", part, re.I):
                    media = root.joinpath(*parts[:index])
                    break
            name = normalize_text(media.name)
            score = 0
            if expected_tmdb and extract_tmdb_id_from_name(media.name) == expected_tmdb:
                score = 3
            elif any(token in name for token in tokens):
                score = 2
            elif media != root and any(token in normalize_text(str(media)) for token in tokens):
                score = 1
            if score:
                try:
                    mtime = directory.stat().st_mtime
                except OSError:
                    mtime = 0.0
                rank = (score, -len(media.relative_to(root).parts), mtime)
                if media not in matches or rank > matches[media]:
                    matches[media] = rank
    return max(matches, key=lambda directory: matches[directory]) if matches else None


def find_recent_library_strm_source_dir(
    config: MoveConfig,
    row: dict[str, Any],
    recognition: dict[str, Any],
    share_name: str = "",
) -> tuple[Path, str] | None:
    try:
        since = float(row.get("created_at") or row.get("updated_at") or 0) - 60
    except (TypeError, ValueError):
        since = 0
    expected_tmdb = explicit_task_tmdb_id(recognition, row, share_name) or expected_task_tmdb_id(recognition, row)
    tokens = candidate_tokens(recognition, share_name)
    if not tokens and not expected_tmdb:
        return None
    roots = list(dict.fromkeys(map(safe_resolve, config.library_roots.values())))
    recent: set[Path] = set()
    with_strm: dict[Path, str] = {}
    scan_roots = [root for root in roots if not any(
        root != other and is_relative_to(root, other) for other in roots
    )]
    for root in scan_roots:
        for base, _dirs, files in os.walk(root, followlinks=False):
            path = Path(base)
            media = library_media_root_for_path(path, config)
            if not media:
                continue
            media_root, category = media
            if any(name.lower().endswith(".strm") for name in files):
                with_strm.setdefault(media_root, category)
            if media_root not in recent:
                try:
                    if path.stat().st_mtime >= since:
                        recent.add(media_root)
                except OSError:
                    continue
    # Only directory mtimes govern recency. A media root's recursive file
    # mtime was never a tie-breaker: more than one match must remain ambiguous.
    candidates = with_strm.keys() & recent
    exact = [media for media in candidates if expected_tmdb and extract_tmdb_id_from_name(media.name) == expected_tmdb]
    matches = exact or [media for media in candidates if any(token in normalize_text(media.name) for token in tokens)]
    if len(matches) == 1:
        return matches[0], with_strm[matches[0]]
    return None


def category_from_existing_library_match(
    config: MoveConfig,
    row: dict[str, Any],
    recognition: dict[str, Any],
    share_name: str = "",
) -> str:
    found = find_recent_library_strm_source_dir(config, row, recognition, share_name=share_name)
    if not found:
        return ""
    source_dir, category = found
    expected_tmdb = expected_task_tmdb_id(recognition, row)
    source_tmdb = extract_tmdb_id_from_name(str(source_dir))
    if expected_tmdb and source_tmdb and expected_tmdb != source_tmdb:
        return ""
    return category


def plan_strm_move(
    source_path: Path | None,
    category: str,
    config: MoveConfig,
    destination_name: str = "",
) -> MovePlan:
    if not source_path:
        return MovePlan(status="skipped", reason="未找到 STRM 源目录", category=category)
    source = safe_resolve(source_path)
    if not source.exists() or not source.is_dir():
        return MovePlan(status="skipped", reason="STRM 源目录不存在", source_path=source, category=category)
    if not has_strm_file(source):
        return MovePlan(status="skipped", reason="源目录不包含 STRM 文件", source_path=source, category=category)
    if not is_directory_stable(source, config.stable_seconds):
        return MovePlan(
            status="skipped",
            reason="STRM 源目录仍在更新",
            source_path=source,
            category=category,
            metadata=directory_stability_metadata(source, config.stable_seconds),
        )
    dest = destination_for_category(category, destination_name or source.name, config)
    if not dest:
        return MovePlan(status="skipped", reason=f"分类未映射到媒体库：{category}", source_path=source, category=category)
    if not is_under_any_root(dest, list(config.library_roots.values())):
        return MovePlan(status="error", reason="目标目录不在媒体库白名单内", source_path=source, dest_path=dest, category=category)
    library_root = safe_resolve(config.library_roots[category])
    if is_relative_to(source, library_root):
        return MovePlan(status="skipped", reason="已在目标媒体库，无需移动", source_path=source, dest_path=source, category=category)
    if is_under_any_root(source, list(config.library_roots.values())):
        return MovePlan(status="skipped", reason="已在其他媒体库，跳过跨库移动", source_path=source, dest_path=dest, category=category)
    if not is_under_any_root(source, config.source_roots):
        return MovePlan(status="error", reason="源目录不在允许范围内", source_path=source, category=category)
    if source == library_root:
        return MovePlan(status="error", reason="源目录不能是媒体库根目录", source_path=source, dest_path=dest, category=category)
    if dest.exists():
        return MovePlan(status="conflict", reason="目标目录已存在，按策略跳过", source_path=source, dest_path=dest, category=category)
    return MovePlan(status="pending", reason="ready", source_path=source, dest_path=dest, category=category)


def _journal_strm_move(plan: MovePlan, store: Any, row: dict[str, Any]) -> dict[str, Any] | None:
    assert plan.source_path is not None and plan.dest_path is not None
    return store.update_move(
        int(row["id"]),
        "moving",
        source_path=str(plan.source_path),
        dest_path=str(plan.dest_path),
        category_final=plan.category,
        error="",
    )


def _moving_status_confirmed(row: dict[str, Any] | None) -> bool:
    return bool(row and str(row.get("move_status") or "").lower() == "moving")


def execute_strm_move(plan: MovePlan, store: Any, row: dict[str, Any]) -> dict[str, Any]:
    if plan.status != "pending":
        return store.update_move(
            int(row["id"]),
            plan.status,
            source_path=str(plan.source_path) if plan.source_path else None,
            dest_path=str(plan.dest_path) if plan.dest_path else None,
            category_final=plan.category,
            error=plan.reason,
        ) or row
    assert plan.source_path is not None and plan.dest_path is not None
    journaled = _journal_strm_move(plan, store, row)
    if not _moving_status_confirmed(journaled):
        return journaled or row
    try:
        plan.dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(plan.source_path), str(plan.dest_path))
    except Exception as exc:
        return store.update_move(
            int(row["id"]),
            "error",
            source_path=str(plan.source_path),
            dest_path=str(plan.dest_path),
            category_final=plan.category,
            error=str(exc),
        ) or row
    return store.update_move(
        int(row["id"]),
        "moved",
        source_path=str(plan.source_path),
        dest_path=str(plan.dest_path),
        category_final=plan.category,
    ) or row


def validate_self_share_strm_source(source: Path, row: dict[str, Any]) -> str:
    if str(row.get("workflow_mode") or "") != "self_share_sync":
        return ""
    if not source.exists() or not source.is_dir():
        return ""
    expected_tmdb = expected_task_tmdb_id(parse_recognition_json(row), row)
    explicit_tmdb = explicit_task_tmdb_id(parse_recognition_json(row), row)
    folder_tmdb = extract_tmdb_id_from_name(str(source))
    if explicit_tmdb and folder_tmdb != explicit_tmdb:
        alias_name = str(row.get("share_alias_name") or "").strip()
        is_neutral_alias = bool(alias_name and source.name == alias_name)
        if not is_neutral_alias or _canonical_manifest_tmdb_id(row) != explicit_tmdb:
            return f"任务 TMDB {explicit_tmdb} 与文件夹 TMDB {folder_tmdb or '未知'} 不一致，阻止移动 STRM"
    if expected_tmdb and folder_tmdb and expected_tmdb != folder_tmdb:
        return f"任务 TMDB {expected_tmdb} 与文件夹 TMDB {folder_tmdb} 不一致，阻止移动 STRM"
    expected_marker = _self_share_marker(row)
    if not expected_marker:
        return "等待自有分享码，暂不移动 STRM"
    matched = False
    first_issue = ""
    for path in sorted(iter_strm_files(source)):
        kind, issue = _self_share_file_status(path, expected_marker)
        if kind == "direct":
            return issue
        if kind == "current":
            matched = True
        elif not first_issue:
            first_issue = issue
    # Keep legacy coexistence behavior: unrelated STRMs may remain alongside a
    # current share, but a direct URL in the incoming tree always blocks merge.
    return "" if matched else first_issue


def _canonical_manifest_tmdb_id(row: dict[str, Any]) -> str:
    try:
        manifest = json.loads(row.get("canonical_manifest_json") or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(manifest, dict):
        return ""
    return str(manifest.get("tmdb_id") or extract_tmdb_id_from_name(str(manifest.get("root_name") or "")) or "").strip()


def _self_share_marker(row: dict[str, Any]) -> str:
    code = str(row.get("own_share_code") or "").strip()
    receive = str(row.get("own_share_receive_code") or "").strip() or DEFAULT_OWN_SHARE_RECEIVE_CODE
    return f"/s/{code}_{receive}_" if code else ""


def _self_share_file_status(path: Path, expected_marker: str) -> tuple[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "unreadable", f"无法读取 STRM：{path}"
    if "/d/" in text:
        return "direct", f"发现直链 STRM：{path}"
    if expected_marker and expected_marker in text:
        return "current", ""
    kind = "other" if re.search(r"/s/[A-Za-z0-9]+_[A-Za-z0-9]*_", text) else "invalid"
    return kind, f"STRM 不是预期的分享链接：{path}"


def validate_self_share_strm_file(path: Path, expected_marker: str) -> str:
    return _self_share_file_status(path, expected_marker)[1]


def _validate_self_share_strm_directory_tmdb(
    destination: Path,
    row: dict[str, Any],
    require_tmdb: bool = False,
) -> str:
    expected_tmdb = expected_task_tmdb_id(parse_recognition_json(row), row)
    explicit_tmdb = explicit_task_tmdb_id(parse_recognition_json(row), row)
    folder_tmdb = extract_tmdb_id_from_name(destination.name)
    if explicit_tmdb and folder_tmdb != explicit_tmdb:
        return f"任务 TMDB {explicit_tmdb} 与文件夹 TMDB {folder_tmdb or '未知'} 不一致，阻止移动 STRM"
    if require_tmdb and (not expected_tmdb or not folder_tmdb):
        return "目标目录 TMDB 无法确认，阻止移动 STRM"
    if expected_tmdb and folder_tmdb and expected_tmdb != folder_tmdb:
        return f"任务 TMDB {expected_tmdb} 与文件夹 TMDB {folder_tmdb} 不一致，阻止移动 STRM"
    return ""


def validate_self_share_strm_destination(
    destination: Path,
    row: dict[str, Any],
    required_relative_path: str = "",
) -> str:
    if str(row.get("workflow_mode") or "") != "self_share_sync":
        return ""
    destination = safe_resolve(destination)
    if not destination.exists() or not destination.is_dir():
        return "目标 STRM 目录不存在"
    directory_issue = _validate_self_share_strm_directory_tmdb(
        destination,
        row,
        require_tmdb=bool(required_relative_path),
    )
    if directory_issue:
        return directory_issue
    expected_marker = _self_share_marker(row)
    if not expected_marker:
        return "等待自有分享码，暂不确认目标 STRM"
    if required_relative_path:
        relative = Path(required_relative_path)
        if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".strm":
            return "单集 STRM 相对路径无效"
        target = safe_resolve(destination / relative)
        if not is_relative_to(target, destination) or not target.is_file():
            return f"目标自有分享 STRM 不存在：{relative}"
        return validate_self_share_strm_file(target, expected_marker)
    if not has_strm_file(destination):
        return "目标目录不包含 STRM 文件"
    return validate_self_share_strm_source(destination, row)


def _owned_playback_url(text: str, marker: str) -> bool:
    # Only the playback route identifies the owner. A filename or query value
    # that happens to contain the marker is not proof of STRM ownership.
    text = text.strip()
    if not text or len(text.splitlines()) != 1:
        return False
    try:
        url = urlsplit(text)
    except ValueError:
        return False
    if url.scheme or url.netloc:
        if url.scheme not in {"http", "https"} or not url.netloc:
            return False
    elif not text.startswith("/"):
        return False
    # CMS can be deployed under a URL prefix. Only the identity segment
    # immediately after the /s/ route proves ownership.
    parts = url.path.split("/")
    if parts.count("s") != 1 or "d" in parts:
        return False
    route = parts.index("s")
    identity = parts[route + 1] if route + 1 < len(parts) else ""
    return identity.startswith(marker.removeprefix("/s/")) and len(identity) > len(marker) - len("/s/")


def remove_invalid_share_strms(
    dest: Path,
    facts: dict[str, Any],
    *,
    library_roots: Iterable[str | Path] | None = None,
) -> int:
    """Remove this share's STRMs below a media dir; keep the library root itself."""
    dest = Path(dest).expanduser()
    if not dest.is_absolute() or dest == Path(dest.anchor) or ".." in dest.parts:
        raise UnsafeMediaPathError(f"invalid-share destination must be an absolute media directory: {dest}")
    configured_roots = [Path(root).expanduser().absolute() for root in library_roots or ()]
    resolved_roots = [safe_resolve(root) for root in configured_roots]
    resolved_dest = safe_resolve(dest)
    if resolved_roots and not any(
        is_relative_to(resolved_dest, root) and resolved_dest != root for root in resolved_roots
    ):
        raise UnsafeMediaPathError(f"invalid-share destination must be below a configured library root: {dest}")
    facts_dest = str(facts.get("dest_path") or "").strip()
    if not facts_dest:
        raise ValueError("invalid-share cleanup requires the task destination path")
    if safe_resolve(Path(facts_dest)) != safe_resolve(dest):
        raise UnsafeMediaPathError(f"destination does not match task facts: {dest}")
    code = str(facts.get("own_share_code") or "").strip()
    receive = str(facts.get("own_share_receive_code") or "").strip()
    if not all(re.fullmatch(r"[A-Za-z0-9-]+", value) for value in (code, receive)):
        raise ValueError("invalid-share cleanup requires an unambiguous share code and extraction code")
    marker = f"/s/{code}_{receive}_"
    try:
        original = dest.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISDIR(original.st_mode):
        raise UnsafeMediaPathError(f"invalid-share destination is not a real directory: {dest}")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root_fd = os.open(resolved_dest, directory_flags)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise UnsafeMediaPathError(f"invalid-share destination is not a real directory: {dest}") from exc
        raise
    if not os.path.samestat(original, os.fstat(root_fd)):
        os.close(root_fd)
        raise UnsafeMediaPathError(f"invalid-share destination changed during open: {dest}")

    def raise_walk_error(exc: OSError) -> None:
        raise exc

    removed = 0
    changed_dirs: set[Path] = set()
    try:
        for base, dirnames, filenames, dir_fd in os.fwalk(
            ".", dir_fd=root_fd, topdown=False, follow_symlinks=False, onerror=raise_walk_error
        ):
            directory = Path(base)
            for child in dirnames:
                if directory / child in changed_dirs:
                    try:
                        os.rmdir(child, dir_fd=dir_fd)
                    except OSError as exc:
                        if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                            raise
                    else:
                        changed_dirs.add(directory)
            for name in filenames:
                if Path(name).suffix.lower() != ".strm":
                    continue
                before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode):
                    continue
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(name, flags, dir_fd=dir_fd)
                with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
                    opened = os.fstat(stream.fileno())
                    if not os.path.samestat(opened, before):
                        raise OSError(errno.ELOOP, "STRM changed during invalid-share cleanup", name)
                    if not _owned_playback_url(stream.read(), marker):
                        continue
                current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not os.path.samestat(current, before) or current.st_ctime_ns != before.st_ctime_ns:
                    raise OSError(errno.EBUSY, "STRM changed during invalid-share cleanup", name)
                os.unlink(name, dir_fd=dir_fd)
                changed_dirs.add(directory)
                removed += 1
        return removed
    finally:
        os.close(root_fd)


def remove_direct_strm_files(path: Path) -> int:
    if not path.exists() or not path.is_dir():
        return 0
    removed = 0
    for strm_path in sorted(iter_strm_files(path)):
        try:
            text = strm_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "/d/" not in text:
            continue
        try:
            strm_path.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def _strm_has_direct_link(path: Path) -> bool:
    try:
        return "/d/" in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def validate_direct_strm_source(source: Path) -> str:
    source = safe_resolve(source)
    if not source.exists() or not source.is_dir():
        return "STRM 源目录不存在"
    strm_files = sorted(iter_strm_files(source))
    if not strm_files:
        return "源目录不包含 STRM 文件"
    for strm_file in strm_files:
        if not _strm_has_direct_link(strm_file):
            return f"发现非直链 STRM：{strm_file}"
    return ""


def find_recent_direct_library_strm_source_dir(
    config: MoveConfig,
    row: dict[str, Any],
    recognition: dict[str, Any],
    share_name: str = "",
    *,
    min_update_time: float = 0,
) -> tuple[Path, str] | None:
    try:
        since = float(row.get("created_at") or row.get("updated_at") or 0) - 60
    except (TypeError, ValueError):
        since = 0
    try:
        explicit_since = float(min_update_time or 0)
    except (TypeError, ValueError):
        explicit_since = 0
    if not math.isfinite(explicit_since):
        explicit_since = 0
    if explicit_since > 0:
        since = max(since, explicit_since)
    explicit_tmdb = explicit_task_tmdb_id(recognition, row, share_name)
    expected_tmdb = expected_task_tmdb_id(recognition, row)
    tokens = candidate_tokens(recognition, share_name)
    candidates: dict[Path, tuple[str, float, bool, bool]] = {}
    for category, root in config.library_roots.items():
        root = safe_resolve(root)
        if not root.exists():
            continue
        try:
            media_roots = [child for child in root.iterdir() if child.is_dir()]
        except OSError:
            continue
        for media_root in media_roots:
            media_root = safe_resolve(media_root)
            try:
                media_mtime = media_root.stat().st_mtime
            except OSError:
                continue
            folder_tmdb = extract_tmdb_id_from_name(str(media_root))
            exact_tmdb_folder = bool(expected_tmdb and folder_tmdb and expected_tmdb == folder_tmdb)
            if since and media_mtime < since and not exact_tmdb_folder:
                continue
            for strm_path in iter_strm_files(media_root):
                try:
                    mtime = strm_path.stat().st_mtime
                except OSError:
                    continue
                if since and mtime < since and not exact_tmdb_folder:
                    continue
                if not _strm_has_direct_link(strm_path):
                    continue
                if explicit_tmdb and folder_tmdb != explicit_tmdb:
                    continue
                try:
                    text = strm_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                haystack = normalize_text(f"{media_root} {text}")
                token_match = bool(tokens and any(token in haystack for token in tokens))
                tmdb_match = bool(expected_tmdb and folder_tmdb and expected_tmdb == folder_tmdb)
                old = candidates.get(media_root)
                if not old or mtime > old[1] or token_match or tmdb_match:
                    candidates[media_root] = (category, mtime, token_match, tmdb_match)
    if not candidates and not since:
        for category, root in config.library_roots.items():
            root = safe_resolve(root)
            if not root.exists():
                continue
            for strm_path in iter_strm_files(root):
                try:
                    mtime = strm_path.stat().st_mtime
                except OSError:
                    continue
                if not _strm_has_direct_link(strm_path):
                    continue
                media = library_media_root_for_path(strm_path.parent, config)
                if not media:
                    continue
                media_root, category = media
                folder_tmdb = extract_tmdb_id_from_name(str(media_root))
                if explicit_tmdb and folder_tmdb != explicit_tmdb:
                    continue
                try:
                    text = strm_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                haystack = normalize_text(f"{media_root} {text}")
                token_match = bool(tokens and any(token in haystack for token in tokens))
                tmdb_match = bool(expected_tmdb and folder_tmdb and expected_tmdb == folder_tmdb)
                old = candidates.get(media_root)
                if not old or mtime > old[1] or token_match or tmdb_match:
                    candidates[media_root] = (category, mtime, token_match, tmdb_match)
    if not candidates:
        return None
    exact_matches = [(path, data) for path, data in candidates.items() if data[3]]
    if len(exact_matches) == 1:
        path, (category, _mtime, _token_match, _tmdb_match) = exact_matches[0]
        return safe_resolve(path), category
    token_matches = [(path, data) for path, data in candidates.items() if data[2]]
    if len(token_matches) == 1:
        path, (category, _mtime, _token_match, _tmdb_match) = token_matches[0]
        return safe_resolve(path), category
    if len(candidates) == 1 and math.isfinite(since) and since > 0:
        path, (category, _mtime, _token_match, _tmdb_match) = next(iter(candidates.items()))
        return safe_resolve(path), category
    return None


def category_from_existing_library_folder(config: MoveConfig, folder: dict[str, Any]) -> str:
    folder_name = str(folder.get("file_name") or "").strip()
    if not folder_name:
        return ""
    matches: list[tuple[int, float, str]] = []
    for category, root in config.library_roots.items():
        path = safe_resolve(root / folder_name)
        if not path.exists() or not path.is_dir():
            continue
        matches.append((1 if has_strm_file(path) else 0, newest_mtime(path), category))
    if not matches:
        return ""
    matches.sort(reverse=True)
    return matches[0][2]


def cleanup_direct_strm_for_organized_folder(config: MoveConfig, folder: dict[str, Any]) -> int:
    folder_name = str(folder.get("file_name") or "").strip()
    if not folder_name:
        return 0
    removed = 0
    for root in config.library_roots.values():
        removed += remove_direct_strm_files(safe_resolve(root / folder_name))
    return removed


def cleanup_direct_strm_for_task_identity(
    config: MoveConfig,
    row: dict[str, Any],
    recognition: dict[str, Any] | None = None,
) -> int:
    dest_path = str(row.get("dest_path") or "").strip()
    if not dest_path:
        return 0
    reference = safe_resolve(Path(dest_path))
    relative_paths = self_share_strm_relative_paths(reference, row)
    if not relative_paths:
        return 0
    recognition = recognition or parse_recognition_json(row)
    tmdb_id = expected_task_tmdb_id(recognition, row)
    if not tmdb_id:
        return remove_direct_strm_relative_paths(reference, relative_paths)
    removed = 0
    for root in config.library_roots.values():
        root = safe_resolve(root)
        if not root.exists():
            continue
        try:
            media_roots = [child for child in root.iterdir() if child.is_dir()]
        except OSError:
            continue
        for media_root in media_roots:
            if extract_tmdb_id_from_name(media_root.name) == tmdb_id:
                removed += remove_direct_strm_relative_paths(safe_resolve(media_root), relative_paths)
    return removed


def self_share_strm_relative_paths(path: Path, row: dict[str, Any]) -> set[Path]:
    own_share_code = str(row.get("own_share_code") or "").strip()
    if not own_share_code or not path.exists() or not path.is_dir():
        return set()
    receive_code = str(row.get("own_share_receive_code") or DEFAULT_OWN_SHARE_RECEIVE_CODE).strip() or DEFAULT_OWN_SHARE_RECEIVE_CODE
    marker = f"/s/{own_share_code}_{receive_code}_"
    relative_paths: set[Path] = set()
    for strm_path in iter_strm_files(path):
        try:
            text = strm_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if marker in text:
            relative_paths.add(strm_path.relative_to(path))
    return relative_paths


def remove_direct_strm_relative_paths(path: Path, relative_paths: set[Path]) -> int:
    removed = 0
    for relative_path in relative_paths:
        target = safe_resolve(path / relative_path)
        if not is_relative_to(target, path) or not target.is_file() or not _strm_has_direct_link(target):
            continue
        try:
            target.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def validate_self_share_strm_merge(source: Path, destination: Path, row: dict[str, Any]) -> str:
    """Validate the destination state after source-relative STRMs are replaced."""
    if str(row.get("workflow_mode") or "") != "self_share_sync":
        return ""
    directory_issue = _validate_self_share_strm_directory_tmdb(destination, row)
    if directory_issue:
        return directory_issue
    source_issue = validate_self_share_strm_source(source, row)
    if source_issue:
        return source_issue
    if not source.is_dir():
        return "STRM 源目录不存在"
    expected_marker = _self_share_marker(row)
    for existing in iter_strm_files(destination):
        relative = existing.relative_to(destination)
        replacement = safe_resolve(source / relative)
        if is_relative_to(replacement, source) and replacement.is_file():
            continue
        kind, issue = _self_share_file_status(existing, expected_marker)
        # Only the incoming tree must be direct-free. Unrelated destination
        # episodes (including direct links) are left untouched by the merge.
        if kind not in {"current", "other", "direct"}:
            return issue
    return ""


def _self_share_move_path_issue(source: Path, dest: Path, move_config: MoveConfig) -> str:
    if not is_under_any_root(source, move_config.source_roots):
        return "源目录不在允许范围内"
    library_roots = list(move_config.library_roots.values())
    if is_under_any_root(source, library_roots):
        return "源目录位于媒体库白名单内，拒绝移动"
    if source == dest:
        return "源目录和目标目录不能相同"
    if is_relative_to(source, dest) or is_relative_to(dest, source):
        return "源目录和目标目录不能互相嵌套"
    if not is_under_any_root(dest, library_roots):
        return "目标目录不在媒体库白名单内"
    return ""


def _validate_self_share_move_plan(plan: MovePlan, move_config: MoveConfig) -> MovePlan:
    if plan.status not in {"pending", "conflict"} or not plan.source_path or not plan.dest_path:
        return plan
    source = safe_resolve(plan.source_path)
    dest = safe_resolve(plan.dest_path)
    issue = _self_share_move_path_issue(source, dest, move_config)
    if issue:
        return MovePlan("error", issue, source, dest, plan.category)
    return plan


def merge_self_share_strm_folder(
    plan: MovePlan,
    store: Any,
    row: dict[str, Any],
    move_config: MoveConfig | None = None,
    required_relative_path: str = "",
) -> dict[str, Any]:
    if plan.status in {"pending", "conflict"} and plan.source_path and plan.dest_path:
        source = safe_resolve(plan.source_path)
        dest = safe_resolve(plan.dest_path)
        if str(row.get("workflow_mode") or "") == "self_share_sync" and move_config:
            path_issue = _self_share_move_path_issue(source, dest, move_config)
            if path_issue:
                return store.update_move(
                    int(row["id"]),
                    "error",
                    source_path=str(source),
                    dest_path=str(dest),
                    category_final=plan.category,
                    error=path_issue,
                ) or row
        issue = (validate_self_share_strm_merge(source, dest, row) if dest.exists()
                 else validate_self_share_strm_source(source, row))
        relative = None
        if not issue and str(row.get("workflow_mode") or "") == "self_share_sync" and required_relative_path:
            relative = Path(required_relative_path)
            if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".strm":
                issue = "单集 STRM 相对路径无效"
            else:
                source_target = safe_resolve(source / relative)
                if not is_relative_to(source_target, source) or not source_target.is_file():
                    issue = f"源自有分享 STRM 不存在：{relative}"
                else:
                    issue = validate_self_share_strm_file(source_target, _self_share_marker(row))
        if issue:
            return store.update_move(
                int(row["id"]),
                "error",
                source_path=str(source),
                dest_path=str(dest),
                category_final=plan.category,
                error=issue,
            ) or row
    if plan.status != "conflict" or not plan.source_path or not plan.dest_path:
        return execute_strm_move(plan, store, row)
    source = safe_resolve(plan.source_path)
    dest = safe_resolve(plan.dest_path)
    if not source.exists() or not source.is_dir():
        return execute_strm_move(MovePlan("skipped", "STRM 源目录不存在", source, dest, plan.category), store, row)
    if not dest.exists() or not dest.is_dir():
        return execute_strm_move(MovePlan("pending", "ready", source, dest, plan.category), store, row)
    journaled = _journal_strm_move(plan, store, row)
    if not _moving_status_confirmed(journaled):
        return journaled or row
    temp_path: Path | None = None
    try:
        own_share_code = str(row.get("own_share_code") or "").strip()
        receive_code = str(row.get("own_share_receive_code") or DEFAULT_OWN_SHARE_RECEIVE_CODE).strip() or DEFAULT_OWN_SHARE_RECEIVE_CODE
        expected_marker = f"/s/{own_share_code}_{receive_code}_" if own_share_code else ""
        required_relative = relative
        # os.walk(followlinks=False) so a directory symlink inside the source
        # cannot pull files from outside the folder into the library or loop.
        for base, _dirnames, filenames in os.walk(source, followlinks=False):
            base_path = Path(base)
            for name in filenames:
                child = base_path / name
                if not child.is_file():
                    continue
                child_relative = child.relative_to(source)
                target = dest / child_relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if child.suffix.lower() == ".strm":
                    if target.is_file() and expected_marker and str(row.get("workflow_mode") or "") == "self_share_sync":
                        if not validate_self_share_strm_file(target, expected_marker):
                            try:
                                if target.read_bytes() == child.read_bytes():
                                    continue
                            except OSError:
                                pass
                    temp_path = target.with_name(target.name + ".cms-ingest.tmp")
                    shutil.copy2(child, temp_path)
                    os.replace(temp_path, target)
                    temp_path = None
                else:
                    shutil.copy2(child, target)
        if required_relative is not None:
            required_target = safe_resolve(dest / required_relative)
            if not required_target.is_file():
                raise RuntimeError(f"复制后目标自有分享 STRM 不存在：{required_relative_path}")
        shutil.rmtree(source)
    except Exception as exc:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
        return store.update_move(
            int(row["id"]),
            "error",
            source_path=str(source),
            dest_path=str(dest),
            category_final=plan.category,
            error=str(exc),
        ) or row
    return store.update_move(
        int(row["id"]),
        "moved",
        source_path=str(source),
        dest_path=str(dest),
        category_final=plan.category,
        error="目标目录已存在，已合并并覆盖同名 STRM",
    ) or row


def reconcile_self_share_move(store: Any, move_config: MoveConfig, row: dict[str, Any]) -> str:
    if str(row.get("move_status") or "").lower() != "moving":
        return "invalid"
    source_value = str(row.get("source_path") or "").strip()
    dest_value = str(row.get("dest_path") or "").strip()
    if not source_value or not dest_value:
        category = category_for_self_share_row(row)
        source = safe_resolve(Path(source_value)) if source_value else None
        dest = safe_resolve(Path(dest_value)) if dest_value else None
        store.update_move(
            int(row["id"]),
            "error",
            source_path=str(source) if source else None,
            dest_path=str(dest) if dest else None,
            category_final=category,
            error="STRM 移动记录缺少完整持久化路径",
        )
        return "invalid"

    source = safe_resolve(Path(source_value))
    dest = safe_resolve(Path(dest_value))
    category = category_for_self_share_row(row)
    path_issue = _self_share_move_path_issue(source, dest, move_config)
    if path_issue:
        store.update_move(
            int(row["id"]),
            "error",
            source_path=str(source),
            dest_path=str(dest),
            category_final=category,
            error=path_issue,
        )
        return "invalid"

    source_exists = source.exists() and source.is_dir()
    dest_exists = dest.exists() and dest.is_dir()
    if source_exists and not has_strm_file(source):
        store.update_move(
            int(row["id"]),
            "error",
            source_path=str(source),
            dest_path=str(dest),
            category_final=category,
            error="源目录不包含 STRM 文件",
        )
        return "invalid"
    find_by_id = getattr(store, "find_by_id", None)
    if dest_exists and callable(find_by_id):
        current = find_by_id(int(row["id"]))
        current_dest = str(current.get("dest_path") or "").strip() if current else ""
        if (
            current
            and str(current.get("move_status") or "").lower() == "moved"
            and current_dest
            and safe_resolve(Path(current_dest)) == dest
            and not validate_self_share_strm_destination(dest, row)
        ):
            return "moved"
    if not source_exists and dest_exists:
        issue = validate_self_share_strm_destination(dest, row)
        if issue:
            store.update_move(
                int(row["id"]),
                "error",
                source_path=str(source),
                dest_path=str(dest),
                category_final=category,
                error=issue,
            )
            return "invalid"
        store.update_move(
            int(row["id"]),
            "moved",
            source_path=str(source),
            dest_path=str(dest),
            category_final=category,
        )
        return "moved"

    if source_exists and dest_exists:
        issue = validate_self_share_strm_destination(dest, row)
        if issue:
            store.update_move(
                int(row["id"]),
                "error",
                source_path=str(source),
                dest_path=str(dest),
                category_final=category,
                error=issue,
            )
            return "invalid"
        updated = merge_self_share_strm_folder(
            MovePlan("conflict", "目标目录已存在，恢复中合并", source, dest, category),
            store,
            row,
            move_config,
        )
        return "merged" if str(updated.get("move_status") or "").lower() == "moved" else "invalid"

    if source_exists:
        issue = validate_self_share_strm_source(source, row)
        if issue:
            store.update_move(
                int(row["id"]),
                "error",
                source_path=str(source),
                dest_path=str(dest),
                category_final=category,
                error=issue,
            )
            return "invalid"
        updated = execute_strm_move(
            MovePlan("pending", "ready", source, dest, category),
            store,
            row,
        )
        return "replayed" if str(updated.get("move_status") or "").lower() == "moved" else "invalid"

    store.update_move(
        int(row["id"]),
        "error",
        source_path=str(source),
        dest_path=str(dest),
        category_final=category,
        error="STRM 源目录和目标目录均不存在",
    )
    return "missing"


def dest_missing_source_strms(source: Path, dest: Path) -> bool:
    source = safe_resolve(source)
    dest = safe_resolve(dest)
    if not source.exists() or not source.is_dir() or not dest.exists() or not dest.is_dir():
        return False
    source_rels = {path.relative_to(source) for path in iter_strm_files(source)}
    dest_rels = {path.relative_to(dest) for path in iter_strm_files(dest)}
    return bool(source_rels - dest_rels)


def find_self_share_strm_source_dir(
    config: SelfShareConfig,
    row: dict[str, Any],
    recognition: dict[str, Any],
    share_name: str,
) -> Path | None:
    trusted_root = safe_resolve(config.strm_root)
    move_config = MoveConfig(source_roots=[trusted_root], library_roots={}, stable_seconds=0)
    folder_values = (
        str(row.get("share_alias_name") or "").strip(),
        str(row.get("own_share_file_name") or "").strip(),
    )
    candidates = []
    for folder_value in folder_values:
        folder_name = _single_relative_directory_name(folder_value)
        if not folder_name or folder_name in candidates:
            continue
        candidates.append(folder_name)
    for folder_name in candidates:
        candidate = safe_resolve(trusted_root / folder_name)
        if not is_relative_to(candidate, trusted_root):
            continue
        if candidate.exists() and has_strm_file(candidate):
            return candidate
    if candidates:
        return None
    return find_strm_source_dir(move_config, recognition, share_name=share_name)


def restore_canonical_strm_paths(source: Path, row: dict[str, Any]) -> int:
    try:
        manifest = json.loads(row.get("canonical_manifest_json") or "{}")
    except (TypeError, ValueError):
        return 0
    if not isinstance(manifest, dict):
        return 0
    restored = 0
    source = safe_resolve(source)
    for entry in manifest.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        alias_path = Path(str(entry.get("alias_path") or ""))
        canonical_path = Path(str(entry.get("canonical_path") or ""))
        if alias_path.is_absolute() or canonical_path.is_absolute() or ".." in alias_path.parts or ".." in canonical_path.parts:
            continue
        alias_strm = safe_resolve(source / alias_path.with_suffix(".strm"))
        canonical_strm = safe_resolve(source / canonical_path.with_suffix(".strm"))
        if not is_relative_to(alias_strm, source) or not is_relative_to(canonical_strm, source) or not alias_strm.is_file():
            continue
        canonical_strm.parent.mkdir(parents=True, exist_ok=True)
        alias_strm.replace(canonical_strm)
        restored += 1
    return restored


def canonical_self_share_root_name(row: dict[str, Any]) -> str:
    try:
        manifest = json.loads(row.get("canonical_manifest_json") or "{}")
    except (TypeError, ValueError):
        manifest = {}
    if isinstance(manifest, dict):
        root_name = str(manifest.get("root_name") or "").strip()
        if root_name:
            return root_name
    return str(row.get("own_share_file_name") or "").strip()


def select_move_source_for_workflow(
    existing_source: Path | None,
    prepared_self_share_source: Path | None,
    self_share_enabled: bool = False,
) -> Path | None:
    if self_share_enabled:
        return prepared_self_share_source
    return existing_source or prepared_self_share_source


def move_config_for_workflow_source(
    move_config: MoveConfig,
    source_dir: Path | None,
    self_share_config: SelfShareConfig | None = None,
) -> MoveConfig:
    if self_share_config and source_dir and is_relative_to(source_dir, self_share_config.strm_root):
        return MoveConfig(
            source_roots=[self_share_config.strm_root],
            library_roots=move_config.library_roots,
            conflict_policy=move_config.conflict_policy,
            stable_seconds=min(max(0, int(move_config.stable_seconds)), 5),
        )
    return move_config


def prepare_self_share_move_inputs(
    current_row: dict[str, Any],
    recognition: dict[str, Any],
    title: str,
    self_share_workflow: Any,
    existing_source: Path | None = None,
) -> tuple[dict[str, Any], Path | None, str]:
    prepared_row, prepared_source = self_share_workflow.prepare(current_row, recognition, title)
    source_dir = select_move_source_for_workflow(existing_source, prepared_source, self_share_enabled=True)
    return prepared_row, source_dir, final_category_for_move(prepared_row, recognition)


def _cleanup_own_share_source(store: Any, row: dict[str, Any], cleanup_client: Any | None) -> tuple[dict[str, Any], str]:
    if not cleanup_client:
        return row, ""
    if row.get("cleanup_status") == "deleted":
        return row, "115转存源此前已删除。"
    file_id = str(row.get("own_share_file_id") or "").strip()
    if not file_id:
        return row, ""
    share_code = str(row.get("own_share_code") or "").strip()
    if not share_code:
        updated = store.update_cleanup(int(row["id"]), "pending", file_id=file_id, error="等待自有分享创建完成") or row
        return updated, "等待自有分享创建完成后再删除 115 转存源。"
    try:
        cleanup_client.delete_file(file_id)
    except Exception as exc:
        updated = store.update_cleanup(int(row["id"]), "error", file_id=file_id, error=str(exc)) or row
        return updated, f"115转存源删除失败：{exc}"
    updated = store.update_cleanup(int(row["id"]), "deleted", file_id=file_id) or row
    return updated, "115转存源已删除；自有分享保留。"


def _invalidate_persisted_self_share_move(store: Any, row: dict[str, Any]) -> None:
    source_value = str(row.get("source_path") or "").strip()
    dest_value = str(row.get("dest_path") or "").strip()
    store.update_move(
        int(row["id"]),
        "error",
        source_path=str(safe_resolve(Path(source_value))) if source_value else None,
        dest_path=str(safe_resolve(Path(dest_value))) if dest_value else None,
        category_final=category_for_self_share_row(row),
        error="STRM 移动记录状态或持久化路径无效",
    )


def _single_relative_directory_name(value: str) -> str | None:
    name = str(value or "").strip()
    path = Path(name)
    if (
        not name
        or path.is_absolute()
        or len(path.parts) != 1
        or path.parts[0] in {".", ".."}
        or path.parts[0] != name
    ):
        return None
    return name


def find_stranded_self_share_moves(store: Any, move_config: MoveConfig, limit: int = 50) -> list[dict[str, Any]]:
    if not hasattr(store, "list_self_share_move_candidates"):
        return []
    found: list[dict[str, Any]] = []
    for facts in store.list_self_share_move_candidates(limit=max(1, int(limit))):
        name = canonical_self_share_root_name(facts)
        category = category_for_self_share_row(facts)
        if not name or not category:
            continue
        dest = destination_for_category(category, name, move_config)
        source = None
        for root in move_config.source_roots:
            candidate = safe_resolve(Path(root) / name)
            if candidate.is_dir() and has_strm_file(candidate):
                source = candidate
                break
        if source is None:
            continue
        if str(facts.get("move_status") or "").lower() == "moved":
            dest_value = str(facts.get("validated_dest_path") or facts.get("dest_path") or dest or "")
            if dest_value and Path(dest_value).exists():
                continue
        found.append(
            {
                "task_id": int(facts["id"]),
                "source_path": str(source),
                "expected_destination": str(dest or ""),
                "canonical_name": name,
                "generation": float(facts.get("updated_at") or 0),
            }
        )
    return found


def enqueue_stranded_self_share_repairs(store: Any, move_config: MoveConfig, limit: int = 50) -> int:
    queued = 0
    enqueue = getattr(store, "enqueue_command", None)
    if not callable(enqueue):
        return 0
    for item in find_stranded_self_share_moves(store, move_config, limit=limit):
        task_id = int(item["task_id"])
        dest = str(item.get("expected_destination") or "")
        generation = item.get("generation") or 0
        enqueue(
            task_id,
            "repair_move",
            {"expected_destination": dest, "generation": generation},
            idempotency_key=command_key("repair-move", task_id, dest, generation),
            actor="maintenance",
            source="stranded-move",
        )
        queued += 1
        LOG.info("Enqueued stranded STRM repair task_id=%s command_type=repair_move", task_id)
    return queued


def find_missing_self_share_library_folders(store: Any, limit: int = 50) -> list[dict[str, Any]]:
    if not hasattr(store, "missing_self_share_library_candidates"):
        return []
    found: list[dict[str, Any]] = []
    for facts in store.missing_self_share_library_candidates(limit=max(1, int(limit))):
        dest = str(facts.get("dest_path") or facts.get("validated_dest_path") or "")
        if not dest or Path(dest).exists():
            continue
        found.append(
            {
                "task_id": int(facts["id"]),
                "expected_destination": dest,
                "generation": float(facts.get("updated_at") or 0),
            }
        )
    return found


def enqueue_missing_self_share_restores(store: Any, limit: int = 50) -> int:
    queued = 0
    enqueue = getattr(store, "enqueue_command", None)
    if not callable(enqueue):
        return 0
    for item in find_missing_self_share_library_folders(store, limit=limit):
        task_id = int(item["task_id"])
        dest = str(item.get("expected_destination") or "")
        generation = item.get("generation") or 0
        enqueue(
            task_id,
            "restore",
            {"target_stage": "moved", "message": "自动恢复缺失媒体库 STRM", "generation": generation},
            idempotency_key=command_key("restore", task_id, dest, generation),
            actor="maintenance",
            source="missing-library",
        )
        queued += 1
        LOG.info("Enqueued missing library restore task_id=%s command_type=restore", task_id)
    return queued


def restore_missing_self_share_library_folder(
    store: Any,
    cms: Any,
    row: dict[str, Any],
    self_share_config: SelfShareConfig,
    move_config: MoveConfig,
    required_relative_path: str = "",
) -> tuple[str, dict[str, Any]]:
    metadata = {
        "submission_id": int(row["id"]),
        "dest_path": str(row.get("dest_path") or ""),
        "category": category_for_self_share_row(row),
    }
    dest = safe_resolve(Path(str(row.get("dest_path") or "")))
    if not is_under_any_root(dest, list(move_config.library_roots.values())):
        metadata["destination_validation_error"] = "目标目录不在媒体库白名单内"
        return "skipped", metadata
    destination_issue = validate_self_share_strm_destination(dest, row, required_relative_path)
    if not destination_issue:
        metadata["direct_strm_removed"] = cleanup_direct_strm_for_task_identity(
            move_config,
            row,
            parse_recognition_json(row),
        )
        return "ready", metadata
    metadata["destination_validation_error"] = destination_issue
    category = category_for_self_share_row(row)
    canonical_name = canonical_self_share_root_name(row)
    if not category or not canonical_name:
        return "skipped", metadata
    source_name = None
    candidate_names = []
    for folder_value in (
        str(row.get("share_alias_name") or "").strip(),
        str(row.get("own_share_file_name") or "").strip(),
    ):
        folder_name = _single_relative_directory_name(folder_value)
        if folder_name and folder_name not in candidate_names:
            candidate_names.append(folder_name)
    for folder_name in candidate_names:
        candidate = safe_resolve(safe_resolve(self_share_config.strm_root) / folder_name)
        if candidate.is_dir() and has_strm_file(candidate):
            source_name = folder_name
            break
    if source_name is None and candidate_names:
        source_name = candidate_names[0]
    if not source_name:
        metadata["restore_reason"] = "自有分享源目录名称无效"
        return "skipped", metadata
    trusted_strm_root = safe_resolve(self_share_config.strm_root)
    source = safe_resolve(trusted_strm_root / source_name)
    if not is_relative_to(source, trusted_strm_root):
        metadata["restore_reason"] = "源目录不在自有分享 STRM 根目录内"
        return "skipped", metadata
    restore_move_config = MoveConfig(
        source_roots=[trusted_strm_root],
        library_roots=move_config.library_roots,
        conflict_policy=move_config.conflict_policy,
        stable_seconds=move_config.stable_seconds,
    )
    plan = plan_strm_move(source, category, restore_move_config, destination_name=canonical_name)
    plan = _validate_self_share_move_plan(plan, restore_move_config)
    if plan.status in {"pending", "conflict"}:
        restore_canonical_strm_paths(source, row)
        plan = plan_strm_move(source, category, restore_move_config, destination_name=canonical_name)
        plan = _validate_self_share_move_plan(plan, restore_move_config)
    metadata.update(
        {
            "source_path": str(plan.source_path or source),
            "dest_path": str(plan.dest_path or dest),
            "category": category,
            "restore_reason": plan.reason,
        }
    )
    if plan.status in {"pending", "conflict"}:
        updated = merge_self_share_strm_folder(
            plan,
            store,
            row,
            restore_move_config,
            required_relative_path=required_relative_path,
        )
        metadata.update(
            {
                "source_path": str(updated.get("source_path") or metadata["source_path"]),
                "dest_path": str(updated.get("dest_path") or metadata["dest_path"]),
                "category": str(updated.get("category_final") or category),
            }
        )
        if str(updated.get("move_status") or "").lower() == "moved":
            metadata["direct_strm_removed"] = cleanup_direct_strm_for_task_identity(
                move_config,
                updated,
                parse_recognition_json(updated),
            )
            return "restored", metadata
        return "move_failed", metadata
    if plan.status == "skipped" and plan.reason in MISSING_SELF_SHARE_SOURCE_REASONS:
        share_code = str(row.get("own_share_code") or "").strip()
        receive_code = str(row.get("own_share_receive_code") or DEFAULT_OWN_SHARE_RECEIVE_CODE).strip() or DEFAULT_OWN_SHARE_RECEIVE_CODE
        if not share_code:
            return "skipped", metadata
        if _restore_sync_is_waiting(row):
            return "waiting_source", metadata
        if hasattr(store, "claim_self_share_restore_sync"):
            if not store.claim_self_share_restore_sync(
                int(row["id"]),
                retry_seconds=SELF_SHARE_RESTORE_SYNC_RETRY_SECONDS,
            ):
                return "waiting_source", metadata
        elif hasattr(store, "update_self_share"):
            store.update_self_share(
                int(row["id"]),
                workflow_phase="restore_share_sync_submitted",
                share_sync_status="restore_submitted",
            )
        cms.add_share115_sync_task(
            share_code,
            receive_code,
            cid=self_share_config.cms_cid,
            local_path=self_share_config.cms_local_path,
        )
        return "restore_submitted", metadata
    return "skipped", metadata


def restore_missing_self_share_library_folders(
    store: Any,
    cms: Any,
    self_share_config: SelfShareConfig,
    move_config: MoveConfig,
    limit: int = 50,
    recent_seconds: int = 0,
    emby: Any | None = None,
) -> int:
    restored = 0
    if not hasattr(store, "missing_self_share_library_candidates"):
        return restored
    maintenance_now = time.time()
    cutoff = maintenance_now - max(1, int(recent_seconds)) if recent_seconds > 0 else 0
    candidate_limit = max(1, int(limit))
    candidates: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = store.missing_self_share_library_candidates(limit=candidate_limit, offset=offset)
        candidates.extend(page)
        if len(page) < candidate_limit:
            break
        offset += len(page)
    candidates.sort(key=lambda row: not _restore_sync_is_waiting(row, now=maintenance_now))
    action_count = 0
    for row in candidates:
        if cutoff and float(row.get("updated_at") or 0) < cutoff:
            continue
        status, metadata = restore_missing_self_share_library_folder(store, cms, row, self_share_config, move_config)
        if status == "waiting_source":
            break
        if status == "restored":
            restored += 1
        if status in {"restored", "restore_submitted", "move_failed"}:
            action_count += 1
            if emby and getattr(emby, "enabled", False) and hasattr(emby, "refresh_library_for_path"):
                try:
                    if status == "restored":
                        emby.refresh_library_for_path(str(metadata.get("dest_path") or row.get("dest_path") or ""))
                except Exception:
                    LOG.warning(
                        "Failed to refresh Emby after restoring self-share submission id=%s",
                        row.get("id"),
                        exc_info=True,
                    )
            if status == "restore_submitted":
                break
            if action_count >= candidate_limit:
                break
    return restored


def cleanup_pending_self_share_sources(store: Any, cleanup_client: Any | None, limit: int = 50) -> int:
    """Keep the legacy repair loop from deleting sources without TaskRunner review metadata."""
    if not cleanup_client or not hasattr(store, "pending_self_share_cleanup_candidates"):
        return 0
    LOG.info("Skipped legacy self-share cleanup; TaskRunner review is required before deleting sources")
    return 0
