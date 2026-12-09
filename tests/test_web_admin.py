import io
import re
import socket
import sqlite3
import struct
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import bridge
from app.models import TaskStage, TaskStatus
from app.quality import QualityIssue
from app.quality_automation import QualityAutomation
from app.quality_rules import QualityRuleMatch
from app.config import Config
from app.task_health import format_taskstore_health
from app.task_store import TaskStore
from app.web import (
    WebApp,
    _event_stage,
    fix_quality_issues,
    _render_phase_track,
    _task_phase_index,
    render_health_page,
    render_quality_page,
    render_task_detail,
    render_task_list,
    start_web_server,
)
from tests.legacy_submission_store import SubmissionStore
from tests.task_command_drain import drain_task_commands


class _ManualActionRuleEngine:
    def evaluate(self, task, issues, *, config=None):
        return QualityRuleMatch(
            rule_id="missing_destination",
            priority=60,
            risk_level="medium",
            reason="destination directory is missing",
            issue_codes=("missing_dest",),
            manual_actions=("view", "snooze", "ignore", "resume"),
            evidence=(str(task.metadata.get("dest_path") or ""),),
        )


class WebAdminTests(unittest.TestCase):
    def test_real_server_dispatches_delete_to_task_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("delete-real", "", "https://115cdn.com/s/delete-real")
            store.request_task_termination(task.id, "test", now=1)
            server = start_web_server(store, "127.0.0.1", 0)
            try:
                with socket.create_connection(server.server_address, timeout=1) as client:
                    client.sendall(
                        f"DELETE /api/v1/tasks/{task.id} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode("ascii")
                    )
                    response = client.recv(4096)

                self.assertTrue(response.startswith(b"HTTP/1.0 200"))
                leftover = store.find_task(task.id)
                self.assertIsNotNone(leftover)
                self.assertGreater(leftover.archived_at, 0)
            finally:
                bridge.stop_web_server(server)

    def test_content_length_handler_boundary_returns_deterministic_responses(self):
        def post(server, content_length, body=b""):
            headers = [b"POST /history/clear HTTP/1.0", b"Host: localhost"]
            if content_length is not None:
                headers.append(f"Content-Length: {content_length}".encode("ascii"))
            request = b"\r\n".join([*headers, b"", body])
            with socket.create_connection(server.server_address, timeout=1) as client:
                client.settimeout(1)
                client.sendall(request)
                client.shutdown(socket.SHUT_WR)
                response = client.recv(4096)
            return int(response.split(b" ", 2)[1]) if response else 0

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            server = start_web_server(store, "127.0.0.1", 0)
            try:
                for content_length, body, expected_status in (
                    (None, b"", 303),
                    ("0", b"", 303),
                    ("-1", b"", 400),
                    ("invalid", b"", 400),
                    ("65536", b"x" * 65536, 303),
                    ("65537", b"x" * 65537, 413),
                ):
                    with self.subTest(content_length=content_length):
                        self.assertEqual(post(server, content_length, body), expected_status)
            finally:
                bridge.stop_web_server(server)

    def test_content_length_handler_rejects_incomplete_bodies_without_blocking_server(self):
        def post(server, content_length, body=b"", *, close_write=True):
            request = b"\r\n".join(
                [
                    b"POST /history/clear HTTP/1.0",
                    b"Host: localhost",
                    f"Content-Length: {content_length}".encode("ascii"),
                    b"",
                    body,
                ]
            )
            with socket.create_connection(server.server_address, timeout=1) as client:
                client.settimeout(0.3)
                client.sendall(request)
                if close_write:
                    client.shutdown(socket.SHUT_WR)
                started = time.monotonic()
                try:
                    response = client.recv(4096)
                except socket.timeout:
                    client.shutdown(socket.SHUT_WR)
                    client.settimeout(1)
                    response = client.recv(4096)
                return response, time.monotonic() - started

        with tempfile.TemporaryDirectory() as tmp, patch("app.web.REQUEST_BODY_READ_TIMEOUT_SECONDS", 0.05):
            store = TaskStore(Path(tmp) / "tasks.db")
            server = start_web_server(store, "127.0.0.1", 0)
            try:
                for body, close_write in ((b"abc", True), (b"", False)):
                    with self.subTest(body=body, close_write=close_write):
                        response, elapsed = post(server, 5, body, close_write=close_write)
                        self.assertTrue(response.startswith(b"HTTP/1.0 400"))
                        self.assertIn(b"Content-Length:", response)
                        self.assertLess(elapsed, 0.25)
                        response, _elapsed = post(server, 0)
                        self.assertTrue(response.startswith(b"HTTP/1.0 303"))
            finally:
                bridge.stop_web_server(server)

    def test_content_length_handler_ignores_reset_during_body_read(self):
        def post_empty_body(server):
            request = b"\r\n".join(
                [b"POST /history/clear HTTP/1.0", b"Host: localhost", b"Content-Length: 0", b"", b""]
            )
            with socket.create_connection(server.server_address, timeout=1) as client:
                client.settimeout(1)
                client.sendall(request)
                client.shutdown(socket.SHUT_WR)
                return client.recv(4096)

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            server = start_web_server(store, "127.0.0.1", 0)
            stderr = io.StringIO()
            reset_request_finished = Event()
            unrelated_request_finished = Event()
            reset_client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            reset_client.settimeout(1)
            reset_client.bind(("127.0.0.1", 0))
            reset_client_address = reset_client.getsockname()
            reset_request = None
            unrelated_request = None
            original_get_request = server.get_request
            original_shutdown_request = server.shutdown_request

            def get_request():
                nonlocal reset_request, unrelated_request
                request, client_address = original_get_request()
                if client_address == reset_client_address:
                    reset_request = request
                elif unrelated_request is None:
                    unrelated_request = request
                return request, client_address

            def shutdown_request(request):
                try:
                    return original_shutdown_request(request)
                finally:
                    if request is reset_request:
                        reset_request_finished.set()
                    elif request is unrelated_request:
                        unrelated_request_finished.set()

            try:
                with (
                    redirect_stderr(stderr),
                    patch.object(server, "handle_error", wraps=server.handle_error) as handle_error,
                    patch.object(server, "get_request", side_effect=get_request),
                    patch.object(server, "shutdown_request", side_effect=shutdown_request),
                ):
                    response = post_empty_body(server)
                    self.assertTrue(unrelated_request_finished.wait(1))
                    self.assertFalse(reset_request_finished.is_set())
                    self.assertTrue(response.startswith(b"HTTP/1.0 303"))

                    reset_client.connect(server.server_address)
                    reset_client.sendall(
                        b"\r\n".join(
                            [
                                b"POST /history/clear HTTP/1.0",
                                b"Host: localhost",
                                b"Content-Length: 5",
                                b"",
                                b"abc",
                            ]
                        )
                    )
                    reset_client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    reset_client.close()

                    self.assertTrue(reset_request_finished.wait(1))
                    self.assertFalse(handle_error.called)
                    self.assertEqual(stderr.getvalue(), "")
                    response = post_empty_body(server)

                self.assertTrue(response.startswith(b"HTTP/1.0 303"))
            finally:
                reset_client.close()
                bridge.stop_web_server(server)

    def test_quality_page_reprocess_action_is_registered_and_orphan_is_not_linked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            destination = root / "direct"
            destination.mkdir()
            (destination / "movie.strm").write_text("https://cms/d/movie.mkv", encoding="utf-8")
            task = store.upsert_task("legacy-reprocess", "", "https://115cdn.com/s/legacy-reprocess")
            task = store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                title="旧版重跑任务",
                metadata_patch={
                    "dest_path": str(destination),
                    "own_share_code": "own",
                    "own_share_receive_code": "1212",
                },
            )
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root])
            orphan = QualityIssue("direct_strm", "发现直链 STRM", str(destination / "movie.strm"), 999, "孤立问题")

            with patch("app.web.scan_task_quality", return_value=[orphan]):
                orphan_markup = render_quality_page(store, quality)
            self.assertNotIn("/task/999", orphan_markup)

            issue = QualityIssue("direct_strm", "发现直链 STRM", str(destination / "movie.strm"), task.id, task.title)
            with patch("app.web.scan_task_quality", return_value=[issue]):
                markup = render_quality_page(store, quality)
                status, headers, _body = WebApp(store, quality_automation=quality).handle_request(
                    "POST",
                    "/quality/action/reprocess",
                    {},
                    f"task_id={task.id}&rule_id=strm_mode_mismatch&rule_version=1&action=reprocess".encode(),
                )

            self.assertIn("movie.strm", markup)
            self.assertNotIn(str(destination), markup)
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/quality")

    def test_quality_page_groups_manual_state_and_posts_through_quality_automation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            destination = root / "direct"
            destination.mkdir()
            (destination / "movie.strm").write_text("https://cms/d/movie.mkv", encoding="utf-8")
            task = store.upsert_task("legacy-quality", "", "https://115cdn.com/s/legacy-quality")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                title="旧版质量任务",
                metadata_patch={"dest_path": str(destination), "own_share_code": "own", "own_share_receive_code": "1212"},
            )
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root])
            quality.rule_engine = _ManualActionRuleEngine()
            app = WebApp(store, quality_automation=quality)
            markup = render_quality_page(store, quality)
            status, headers, _body = app.handle_request(
                "POST",
                "/quality/action/snooze",
                {},
                f"task_id={task.id}&rule_id=missing_destination&rule_version=1&action=snooze&until={time.time() + 3600}".encode(),
            )

            self.assertIn("manual required", markup)
            self.assertIn("missing_destination", markup)
            self.assertIn("尝试次数", markup)
            self.assertIn("证据", markup)
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/quality")
            self.assertEqual(store.quality_state(task.id)["quality_manual_status"], "snoozed")

    def test_quality_page_labels_open_non_auto_task_as_manual_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            destination = root / "direct"
            destination.mkdir()
            (destination / "movie.strm").write_text("https://cms/d/movie.mkv", encoding="utf-8")
            task = store.upsert_task("manual-page", "", "https://115cdn.com/s/manual-page")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                metadata_patch={"dest_path": str(destination), "own_share_code": "own"},
            )
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root])

            markup = render_quality_page(store, quality)

            self.assertIn('data-quality-group="manual-required"', markup)
            self.assertIn(">manual required<", markup)
            self.assertNotIn('data-quality-group="auto-eligible"', markup)

    def test_quality_page_scans_and_legacy_fix_use_automation_allowed_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root / "allowed"])

            with patch("app.web.scan_task_quality", return_value=[]) as page_scan:
                render_quality_page(store, quality)
            with patch("app.web.scan_task_quality", return_value=[]) as fix_scan:
                fix_quality_issues(store, quality)

            self.assertEqual(page_scan.call_args.kwargs["allowed_roots"], quality.allowed_roots)
            self.assertEqual(fix_scan.call_args.kwargs["allowed_roots"], quality.allowed_roots)

    def test_quality_page_and_legacy_fix_reject_generator_outside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            outside = Path(tmp) / "outside"
            destination = outside / "direct"
            destination.mkdir(parents=True)
            (destination / "movie.strm").write_text("https://cms/d/movie.mkv", encoding="utf-8")
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("outside-quality", "", "https://115cdn.com/s/outside-quality")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                metadata_patch={
                    "dest_path": str(destination),
                    "own_share_code": "own",
                    "own_share_receive_code": "1212",
                },
            )
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(Path(tmp) / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=(path for path in (root,)))
            before = store.find_task(task.id)
            event_count = len(store.list_events(task.id))

            markup = render_quality_page(store, quality)
            fixed = fix_quality_issues(store, quality)

            self.assertEqual(fixed, 0)
            self.assertIn("unsafe_path", markup)
            self.assertIn("manual required", markup)
            self.assertNotIn('action="/quality/action/execute"', markup)
            self.assertEqual(store.find_task(task.id), before)
            self.assertEqual(len(store.list_events(task.id)), event_count)

    def test_legacy_quality_fix_never_restores_missing_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            task = store.upsert_task("legacy-missing", "", "https://115cdn.com/s/legacy-missing")
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                metadata_patch={"dest_path": str(root / "missing"), "own_share_code": "own"},
            )
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root])
            app = WebApp(store, quality_automation=quality)

            status, _, _ = app.handle_request("POST", "/quality/fix", {}, b"")

            self.assertEqual(status, 303)
            self.assertEqual(store.find_task(task.id).current_stage, TaskStage.CLEANED)

    def _run_concurrent_posts(self, app: WebApp, path: str) -> list[tuple[int, dict[str, str], bytes]]:
        barrier = Barrier(2)
        original_find_task = app.store.find_task

        def synchronized_find_task(task_id: int):
            task = original_find_task(task_id)
            barrier.wait(timeout=5)
            return task

        with patch.object(app.store, "find_task", side_effect=synchronized_find_task):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(app.handle_request, "POST", path, {}, b"") for _ in range(2)]
                return [future.result(timeout=10) for future in futures]

    def test_pages_share_product_navigation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("organizing", "", "https://115cdn.com/s/organizing")
            store.record_event(task.id, TaskStage.ORGANIZING, TaskStatus.RUNNING, "organizing")

            pages = {
                "运行概览": render_task_list(store),
                "质量巡检": render_quality_page(store),
                "本地健康": render_health_page(store),
                "任务详情": render_task_detail(store, task.id),
            }

            for page_name, page_html in pages.items():
                with self.subTest(page=page_name):
                    self.assertIn("CMS 入库助手", page_html)
                    self.assertIn('href="/"', page_html)
                    self.assertIn('href="/quality"', page_html)
                    self.assertIn('href="/health"', page_html)
                    self.assertIn('class="app-nav"', page_html)

            for active_label in ("运行概览", "质量巡检", "本地健康"):
                self.assertIn(f'aria-current="page">{active_label}</a>', pages[active_label])

    def test_task_detail_renders_user_facing_phases(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("recognizing", "", "https://115cdn.com/s/recognizing")
            store.record_event(task.id, TaskStage.RECEIVED, TaskStatus.SUCCEEDED, "received")
            store.record_event(task.id, TaskStage.ORGANIZING, TaskStatus.SUCCEEDED, "organized")
            store.record_event(task.id, TaskStage.RECOGNIZING, TaskStatus.RUNNING, "recognizing")

            page_html = render_task_detail(store, task.id)
            phase_html = _render_phase_track(store.find_task(task.id), store.list_events(task.id))
            labels = ("115 云下载", "接收", "CMS 整理", "分类识别", "建分享", "分享 STRM", "移动入库", "Emby 确认", "清理完成")

            positions = [phase_html.index(f"<span>{label}</span>") for label in labels]
            self.assertEqual(positions, sorted(positions))
            self.assertIn(phase_html, page_html)
            self.assertEqual(page_html.count('class="phase-step'), 9)
            self.assertIn('class="phase-step is-current"', page_html)
            self.assertIn('role="list"', phase_html)
            self.assertEqual(phase_html.count('role="listitem"'), 9)
            self.assertIn('aria-current="step"', phase_html)
            self.assertIn('aria-label="接收，已完成"', phase_html)
            self.assertIn('aria-label="CMS 整理，已完成"', phase_html)

    def test_event_stage_accepts_task_stage_enum(self):
        self.assertIs(_event_stage(TaskStage.RECEIVED), TaskStage.RECEIVED)

    def test_result_stage_falls_back_to_latest_enum_valued_flow_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            cases = (
                (TaskStage.NEEDS_ACTION, TaskStatus.NEEDS_ACTION),
                (TaskStage.FAILED, TaskStatus.FAILED),
            )

            for index, (result_stage, result_status) in enumerate(cases):
                with self.subTest(stage=result_stage):
                    task = store.upsert_task(f"result-{index}", "", f"https://115cdn.com/s/result-{index}")
                    task = store.record_event(task.id, result_stage, result_status, "result state")

                    phase_index = _task_phase_index(task, [{"stage": TaskStage.STRM_READY}])

                self.assertEqual(phase_index, 5)

    def test_shared_focus_ring_uses_contrast_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            page_html = render_task_list(store)

            self.assertIn(":focus-visible { outline: 3px solid var(--primary-dark); outline-offset: 2px; }", page_html)

    def test_shared_buttons_wrap_long_localized_action_labels_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            page_html = render_task_list(store)
            shared_rule = re.search(r"\.button, button\s*\{([^{}]*)\}", page_html)

            self.assertIsNotNone(shared_rule)
            declarations = shared_rule.group(1)
            for contract in (
                r"max-width:\s*100%",
                r"white-space:\s*normal",
                r"overflow-wrap:\s*anywhere",
                r"text-align:\s*center",
                r"min-height:\s*36px",
            ):
                self.assertRegex(declarations, contract)
            self.assertNotRegex(declarations, r"white-space:\s*nowrap")

    def test_incident_actions_keep_a_wrapping_safe_layout_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            page_html = render_task_list(store)
            stylesheet = page_html.split("<style>", 1)[1].split("</style>", 1)[0]
            mobile_css = stylesheet.split("@media (max-width: 760px)", 1)[1].split(
                "@media (prefers-reduced-motion: reduce)", 1
            )[0]

            self.assertRegex(
                stylesheet,
                r"\.incident-strip\s*>\s*\.actions\s*\{[^{}]*flex-shrink:\s*0[^{}]*max-width:\s*50%",
            )
            self.assertRegex(mobile_css, r"\.incident-strip\s*>\s*\.actions\s*\{[^{}]*max-width:\s*100%")

    def test_web_ui_includes_responsive_and_accessible_contracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            markup = render_task_list(store)
            stylesheet = markup.split("<style>", 1)[1].split("</style>", 1)[0]
            mobile_css = stylesheet.split("@media (max-width: 760px)", 1)[1].split(
                "@media (prefers-reduced-motion: reduce)", 1
            )[0]

            for contract in (
                "@media (max-width: 760px)",
                ":focus-visible",
                "prefers-reduced-motion",
                'aria-label="主导航"',
                'aria-label="任务概览"',
            ):
                self.assertIn(contract, markup)
            for prohibited in ("https://fonts.", "<script src=", "linear-gradient"):
                self.assertNotIn(prohibited, markup.lower())

            self.assertRegex(mobile_css, r"\.workspace-grid[^{}]*\{[^{}]*grid-template-columns:\s*1fr")
            self.assertRegex(mobile_css, r"\.health-grid[^{}]*\{[^{}]*grid-template-columns:\s*1fr")
            self.assertRegex(mobile_css, r"\.summary-grid[^{}]*\{[^{}]*grid-template-columns:\s*1fr")
            self.assertRegex(mobile_css, r"\.metrics-grid[^{}]*\{[^{}]*repeat\(2,\s*minmax\(0,\s*1fr\)\)")
            self.assertRegex(mobile_css, r"\.task-row[^{}]*\{[^{}]*grid-template-columns:\s*1fr")
            self.assertRegex(mobile_css, r"\.quality-row[^{}]*\{[^{}]*grid-template-columns:\s*1fr")
            self.assertRegex(stylesheet, r"\.task-row\s*>\s*div\s*\{[^{}]*min-width:\s*0")
            self.assertRegex(stylesheet, r"\.phase-track\s*\{[^{}]*repeat\(8,\s*minmax\(")
            self.assertRegex(stylesheet, r"\.phase-track\s*\{[^{}]*overflow-x:\s*auto")
            self.assertIn("overflow-wrap: anywhere", stylesheet)

    def test_render_task_list_folds_completed_history_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            done = store.upsert_task("done", "", "https://115cdn.com/s/done")
            store.record_event(done.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done", title="已完成电影")
            running = store.upsert_task("running", "", "https://115cdn.com/s/running")
            store.record_event(running.id, TaskStage.MOVED, TaskStatus.RUNNING, "moving", title="运行中电影", next_run_at=0)
            failed = store.upsert_task("failed", "", "https://115cdn.com/s/failed")
            store.record_event(failed.id, TaskStage.STRM_READY, TaskStatus.FAILED, "failed", title="失败电影", error_summary="失败原因")

            html = render_task_list(store)

            self.assertIn("运行概览", html)
            self.assertIn("需要关注", html)
            self.assertIn("当前队列", html)
            self.assertIn("workspace-grid", html)
            self.assertIn("运行中", html)
            self.assertIn("需处理/失败", html)
            self.assertIn("等待资源", html)
            self.assertIn("已完成历史", html)
            self.assertIn("1 个活跃任务，1 个需关注", html)
            self.assertIn("运行中电影", html)
            self.assertIn("失败电影", html)
            self.assertNotIn("已完成电影", html)

    def test_overview_deduplicates_attention_and_active_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            failed = store.upsert_task("failed-only", "", "https://115cdn.com/s/failed-only")
            store.record_event(
                failed.id,
                TaskStage.STRM_READY,
                TaskStatus.FAILED,
                "failed",
                title="只在关注栏",
                error_summary="需要处理",
            )
            pending = store.upsert_task("queue-only", "", "https://115cdn.com/s/queue-only")
            store.record_event(
                pending.id,
                TaskStage.ORGANIZING,
                TaskStatus.PENDING,
                "waiting",
                title="只在队列栏",
                metadata_patch={"_defer_message": "等待 CMS 整理完成"},
                next_run_at=9999999999.0,
            )

            page_html = render_task_list(store)

            self.assertEqual(page_html.count("只在关注栏"), 1)
            self.assertEqual(page_html.count("只在队列栏"), 1)
            attention_html = page_html.split('data-section="attention"', 1)[1].split('data-section="queue"', 1)[0]
            queue_html = page_html.split('data-section="queue"', 1)[1].split('data-section="maintenance"', 1)[0]
            self.assertIn("只在关注栏", attention_html)
            self.assertNotIn("只在队列栏", attention_html)
            self.assertIn("只在队列栏", queue_html)
            self.assertNotIn("只在关注栏", queue_html)

    def test_overview_keeps_attention_overflow_accessible(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            titles = [f"关注任务 {index}" for index in range(10)]
            for index, title in enumerate(titles):
                task = store.upsert_task(f"failed-{index}", "", f"https://115cdn.com/s/failed-{index}")
                store.record_event(
                    task.id,
                    TaskStage.STRM_READY,
                    TaskStatus.FAILED,
                    "failed",
                    title=title,
                    error_summary="需要处理",
                )

            page_html = render_task_list(store)

            for title in titles:
                self.assertIn(title, page_html)
            self.assertIn('data-section="attention"', page_html)
            self.assertIn('data-section="queue"', page_html)
            attention_html = page_html.split('data-section="attention"', 1)[1].split('data-section="queue"', 1)[0]
            visible_html, overflow_html = attention_html.split('<details class="overflow-tasks">', 1)
            recent_titles = list(reversed(titles))
            for title in recent_titles[:8]:
                self.assertIn(title, visible_html)
                self.assertNotIn(title, overflow_html)
            for title in recent_titles[8:]:
                self.assertNotIn(title, visible_html)
                self.assertIn(title, overflow_html)
            self.assertIn("<summary>查看其余 2 项</summary>", overflow_html)

    def test_overview_phase_track_spans_task_row_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("phase-row", "", "https://115cdn.com/s/phase-row")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.PENDING,
                "waiting",
                title="阶段布局任务",
                next_run_at=0,
            )

            page_html = render_task_list(store)
            queue_html = page_html.split('data-section="queue"', 1)[1].split('data-section="maintenance"', 1)[0]
            phase_rules = re.findall(r"\.phase-track\s*\{([^}]*)\}", page_html)

            self.assertIn('</a><div class="phase-track"', queue_html)
            self.assertIn('.task-row > .phase-track { grid-column: 1 / -1;', page_html)
            self.assertTrue(any("overflow-x: auto" in declarations for declarations in phase_rules))
            self.assertTrue(all("overflow-x: visible" not in declarations for declarations in phase_rules))

    def test_overview_does_not_load_queue_event_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("no-events", "", "https://115cdn.com/s/no-events")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.RUNNING,
                "running",
                title="无需事件历史",
                next_run_at=0,
            )

            with patch.object(store, "list_events", wraps=store.list_events) as list_events:
                render_task_list(store)

            list_events.assert_not_called()

    def test_overview_shows_active_cooldown_remaining_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("cooldown-active", "", "https://115cdn.com/s/cooldown-active")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.PENDING,
                "waiting",
                metadata_patch={"p115_risk_cooldown_until": 1125.0},
                next_run_at=1125.0,
            )

            with patch("app.web.time.time", return_value=1000.0):
                page_html = render_task_list(store)

            self.assertIn("115 风控冷却中，剩余 2 分钟", page_html)
            self.assertNotIn("115 未冷却", page_html)

    def test_overview_ignores_expired_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("cooldown-expired", "", "https://115cdn.com/s/cooldown-expired")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.PENDING,
                "waiting",
                metadata_patch={"p115_risk_cooldown_until": 999.0},
                next_run_at=1001.0,
            )

            with patch("app.web.time.time", return_value=1000.0):
                page_html = render_task_list(store)

            self.assertIn("115 未冷却", page_html)
            self.assertNotIn("115 风控冷却中", page_html)

    def test_overview_limits_queue_rows_but_counts_all_active_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            titles = [f"队列任务-{index:02d}" for index in range(26)]
            for index, title in enumerate(titles):
                task = store.upsert_task(f"queue-{index}", "", f"https://115cdn.com/s/queue-{index}")
                store.record_event(
                    task.id,
                    TaskStage.ORGANIZING,
                    TaskStatus.PENDING,
                    "waiting",
                    title=title,
                    next_run_at=0,
                )

            page_html = render_task_list(store)
            queue_html = page_html.split('data-section="queue"', 1)[1].split('data-section="maintenance"', 1)[0]

            self.assertEqual(queue_html.count('class="task-row"'), 25)
            for title in reversed(titles[1:]):
                self.assertIn(title, queue_html)
            self.assertNotIn(titles[0], page_html)
            self.assertIn('<div class="stat-label">运行中</div><div class="stat-value">26</div>', page_html)
            self.assertIn("26 个活跃任务，0 个需关注", page_html)

    def test_render_task_list_contains_task_stage_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.FAILED,
                "STRM missing",
                title="示例电影",
                error_type="strm_missing",
                error_summary="未找到 STRM",
            )

            html = render_task_list(store)

            self.assertIn("示例电影", html)
            self.assertIn("STRM 生成", html)
            self.assertIn("未找到 STRM", html)
            self.assertIn(f"/task/{task.id}", html)
            self.assertIn('action="/history/clear"', html)
            self.assertIn("只清除已结束任务记录", html)
            self.assertIn("清理已结束记录", html)
            self.assertIn("需要关注", html)
            self.assertIn("未找到 STRM", html)
            self.assertIn("查看详情", html)
            self.assertIn("status-failed", html)


    def test_render_task_title_prefers_folder_name_over_share_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("swfup1z3np7", "nkrk", "https://115cdn.com/s/swfup1z3np7?password=nkrk")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.RUNNING,
                "moved",
                title="https://115cdn.com/s/swfup1z3np7?password=nkrk",
                metadata_patch={"dest_path": "/mnt/user/Unraid/strm/转存/TV/S-实习医生格蕾-2005-[tmdb=1416]"},
            )

            list_html = render_task_list(store)
            detail_html = render_task_detail(store, task.id)

            self.assertIn("S-实习医生格蕾-2005-[tmdb=1416]", list_html)
            self.assertIn("S-实习医生格蕾-2005-[tmdb=1416]", detail_html)
            self.assertNotIn("swfup1z3np7</td>", list_html)
            self.assertNotIn("标题：https://115cdn.com", detail_html)

    def test_render_task_list_shows_lock_wait_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.RUNNING,
                "等待资源锁",
                title="等待电影",
                metadata_patch={
                    "_lock_key": "115:global",
                    "_lock_reason": "115/CMS 全局阶段",
                    "_lock_waiting": True,
                    "_lock_owner_task_id": 9,
                },
            )

            html = render_task_list(store)

            self.assertIn("等待资源锁: #9 115/CMS 全局阶段", html)

    def test_render_task_list_and_detail_show_observability_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.RUNNING,
                "等待自有分享 STRM 源目录生成",
                title="等待电影",
                metadata_patch={
                    "_defer_message": "等待自有分享 STRM 源目录生成",
                    "_defer_count": 3,
                    "stage_elapsed_seconds": 8.2,
                    "stage_wait_seconds": 15.0,
                    "stage_elapsed_seconds_by_stage": {
                        "organizing": 3.0,
                        "strm_ready": 8.2,
                    },
                    "p115_stage_request_count": 1,
                    "p115_total_request_count": 6,
                    "p115_request_counts_by_stage": {
                        "organizing": 2,
                        "strm_ready": 1,
                    },
                },
                next_run_at=9999999999.0,
            )

            list_html = render_task_list(store)
            detail_html = render_task_detail(store, task.id)

            self.assertIn("为什么慢：等分享 STRM 生成", list_html)
            self.assertIn("耗时：执行 8.2 秒，排队/等待 15 秒", list_html)
            self.assertIn("115调用：本阶段1次/累计6次", list_html)
            self.assertIn("为什么慢", detail_html)
            self.assertIn("等分享 STRM 生成", detail_html)
            self.assertIn('<div class="summary-label">115 调用</div><div class="summary-value">本阶段1次/累计6次</div>', detail_html)
            self.assertIn("CMS 整理 3 秒", detail_html)
            self.assertIn("STRM 生成 8.2 秒", detail_html)
            self.assertIn("CMS 整理 2次", detail_html)
            self.assertIn("STRM 生成 1次", detail_html)

    def test_render_task_list_treats_unscheduled_running_task_as_attention_not_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("orphan", "", "https://115cdn.com/s/orphan")
            store.record_event(
                task.id,
                TaskStage.CMS_SUBMITTED,
                TaskStatus.RUNNING,
                "链接已存在",
                title="历史遗留任务",
            )

            html = render_task_list(store)
            detail_html = render_task_detail(store, task.id)

            self.assertIn('<div class="stat-label">运行中</div><div class="stat-value">0</div>', html)
            self.assertIn('<div class="stat-label">需处理/失败</div><div class="stat-value">1</div>', html)
            self.assertIn("不在自动调度队列", html)
            self.assertIn('<span class="badge status-attention">需处理</span>', html)
            self.assertIn('<span class="badge status-attention">需处理</span>', detail_html)
            self.assertIn("历史遗留任务", html)
            attention_html = html.split('data-section="attention"', 1)[1].split('data-section="queue"', 1)[0]
            queue_html = html.split('data-section="queue"', 1)[1].split('data-section="maintenance"', 1)[0]
            self.assertEqual(attention_html.count("历史遗留任务"), 1)
            self.assertNotIn("历史遗留任务", queue_html)

    def test_render_task_list_does_not_count_cleared_lock_reason_as_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("manual", "", "https://115cdn.com/s/manual")
            store.record_event(
                task.id,
                TaskStage.NEEDS_ACTION,
                TaskStatus.NEEDS_ACTION,
                "需要人工检查",
                title="人工任务",
                metadata_patch={
                    "_defer_message": "等待 CMS 整理完成",
                    "_lock_reason": "115/CMS 全局阶段",
                    "_lock_waiting": False,
                },
                error_summary="需要人工检查",
            )

            html = render_task_list(store)

            self.assertIn('<div class="stat-label">等待资源</div><div class="stat-value">0</div>', html)
            self.assertIn("需要人工检查", html)

    def test_clear_history_endpoint_removes_finished_tasks_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            done = store.upsert_task("done", "", "https://115cdn.com/s/done")
            store.record_event(done.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            failed = store.upsert_task("failed", "", "https://115cdn.com/s/failed")
            store.record_event(failed.id, TaskStage.STRM_READY, TaskStatus.FAILED, "failed")
            pending = store.upsert_task("pending", "", "https://115cdn.com/s/pending")
            store.enqueue_task(pending.id, TaskStage.RECEIVED, next_run_at=0)
            manual = store.upsert_task("manual", "", "https://115cdn.com/s/manual")
            store.record_event(manual.id, TaskStage.NEEDS_ACTION, TaskStatus.NEEDS_ACTION, "choose category")
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", "/history/clear", {}, b"")
            remaining = {task.share_code for task in store.list_recent_tasks(limit=10)}

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/")
            self.assertEqual(remaining, {"pending", "manual"})
            self.assertGreater(float(store.find_task(done.id).archived_at or 0), 0)
            self.assertGreater(float(store.find_task(failed.id).archived_at or 0), 0)
            self.assertTrue(store.list_events(done.id))
            self.assertTrue(store.list_events(failed.id))
            self.assertEqual(body, b"")

    def test_render_task_detail_contains_event_timeline_and_retry_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(task.id, TaskStage.CMS_SUBMITTED, TaskStatus.SUCCEEDED, "CMS submitted")
            store.record_event(task.id, TaskStage.EMBY_CONFIRMED, TaskStatus.FAILED, "STRM missing", error_summary="未找到 STRM")

            html = render_task_detail(store, task.id)

            self.assertIn("CMS submitted", html)
            self.assertIn("STRM missing", html)
            self.assertIn(f'action="/task/{task.id}/retry"', html)
            self.assertIn("重试当前阶段", html)
            self.assertIn(f'action="/task/{task.id}/emby"', html)
            self.assertIn("查 Emby", html)
            self.assertIn(f'action="/task/{task.id}/restore"', html)
            self.assertIn("恢复 STRM", html)
            self.assertIn(f'action="/task/{task.id}/reprocess"', html)
            self.assertIn("从头重跑", html)
            self.assertIn("任务详情", html)
            self.assertIn("任务摘要", html)
            self.assertIn("处理时间线", html)
            self.assertIn("detail-grid", html)
            self.assertIn("timeline", html)

    def test_task_detail_prioritizes_recommendation_and_isolates_danger(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("detail-focus", "", "https://115cdn.com/s/detail-focus")
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.FAILED,
                "STRM missing",
                title="示例电影",
                error_summary="未找到 STRM",
                metadata_patch={
                    "dest_path": "/media/示例电影",
                    "emby_parent": "电影库",
                },
            )

            page_html = render_task_detail(store, task.id)
            self.assertIn('class="incident-strip"', page_html)
            self.assertIn('<details class="danger-zone">', page_html)
            incident_html = page_html.split('class="incident-strip"', 1)[1].split("</section>", 1)[0]
            danger_html = page_html.split('<details class="danger-zone">', 1)[1].split("</details>", 1)[0]

            self.assertIn("示例电影", page_html)
            self.assertIn("未找到 STRM", incident_html)
            self.assertIn('<button class="button button-primary" type="submit">重试当前阶段</button>', incident_html)
            self.assertIn('<details class="diagnostic-details">', page_html)
            self.assertIn("<summary>技术详情与文件路径</summary>", page_html)
            self.assertIn("<summary>高风险操作</summary>", danger_html)
            self.assertEqual(
                re.findall(r'<div class="summary-label">([^<]+)</div>', page_html),
                ["当前阶段", "目标媒体库", "为什么慢", "执行耗时", "115 调用", "推荐操作"],
            )
            self.assertEqual(page_html.count(f'action="/task/{task.id}/reprocess"'), 1)
            self.assertIn(f'action="/task/{task.id}/reprocess"', danger_html)
            self.assertIn("return confirm('将从接收阶段重新执行该任务。确定继续？')", danger_html)
            self.assertLess(page_html.index("重试当前阶段"), page_html.index("从头重跑"))

    def test_task_detail_shows_recent_events_newest_first_and_folds_older_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("event-order", "", "https://115cdn.com/s/event-order")
            messages = [f"事件消息 {index:02d}" for index in range(1, 11)]
            for message in messages:
                store.record_event(task.id, TaskStage.ORGANIZING, TaskStatus.SUCCEEDED, message)

            page_html = render_task_detail(store, task.id)
            self.assertIn('<ul class="timeline recent-timeline">', page_html)
            self.assertIn('<details class="older-events">', page_html)
            recent_html = page_html.split('<ul class="timeline recent-timeline">', 1)[1].split("</ul>", 1)[0]
            older_html = page_html.split('<details class="older-events">', 1)[1].split("</details>", 1)[0]

            self.assertLess(recent_html.index(messages[-1]), recent_html.index(messages[-2]))
            for message in messages[-8:]:
                self.assertIn(message, recent_html)
            for message in messages[:2]:
                self.assertNotIn(message, recent_html)
                self.assertIn(message, older_html)
            self.assertIn("<summary>查看更早事件</summary>", older_html)
            for message in messages:
                self.assertEqual(page_html.count(message), 1)

    def test_claimed_running_task_hides_and_rejects_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("claimed-running", "", "https://115cdn.com/s/claimed-running")
            store.enqueue_task(task.id, TaskStage.STRM_READY, next_run_at=0)
            claimed = store.claim_next_runnable("worker-1", now=0)
            before = store.find_task(task.id)
            events_before = store.list_events(task.id)
            app = WebApp(store, web_token="")

            page_html = render_task_detail(store, task.id)
            status, headers, body = app.handle_request("POST", f"/task/{task.id}/retry", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)

            self.assertIsNotNone(claimed)
            self.assertNotIn(f'action="/task/{task.id}/retry"', page_html)
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated, before)
            self.assertEqual(store.list_events(task.id), events_before)
            self.assertIsNone(store.claim_next_runnable("worker-2", now=0))
            self.assertEqual(body, b"")

    def test_claimed_failed_task_preserves_owner_until_claim_is_cleared(self):
        for action in ("retry", "reprocess"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(f"claimed-failed-{action}", "", f"https://115cdn.com/s/claimed-failed-{action}")
                store.enqueue_task(task.id, TaskStage.STRM_READY, next_run_at=0)
                store.claim_next_runnable("worker-a", now=0)
                store.record_event(
                    task.id,
                    TaskStage.STRM_READY,
                    TaskStatus.FAILED,
                    "STRM missing",
                    error_summary="未找到 STRM",
                )
                before = store.find_task(task.id)
                events_before = store.list_events(task.id)
                app = WebApp(store, web_token="")

                page_html = render_task_detail(store, task.id)
                status, headers, body = app.handle_request("POST", f"/task/{task.id}/{action}", {}, b"")

                self.assertEqual(before.claimed_by, "worker-a")
                self.assertNotIn(f'action="/task/{task.id}/retry"', page_html)
                self.assertNotIn(f'action="/task/{task.id}/reprocess"', page_html)
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], f"/task/{task.id}")
                self.assertEqual(store.find_task(task.id), before)
                self.assertEqual(store.list_events(task.id), events_before)
                self.assertIsNone(store.claim_next_runnable("worker-b", now=0))
                self.assertEqual(body, b"")

                store.record_event(
                    task.id,
                    TaskStage.STRM_READY,
                    TaskStatus.FAILED,
                    "已释放失败任务 claim",
                    error_summary="未找到 STRM",
                    clear_claim=True,
                )
                released_html = render_task_detail(store, task.id)

                self.assertEqual(store.find_task(task.id).claimed_by, "")
                self.assertIn(f'action="/task/{task.id}/retry"', released_html)
                self.assertIn(f'action="/task/{task.id}/reprocess"', released_html)

    def test_fresh_pending_task_hides_and_rejects_all_recovery_actions(self):
        for action in ("retry", "emby", "restore", "reprocess"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(f"fresh-{action}", "", f"https://115cdn.com/s/fresh-{action}")
                before = store.find_task(task.id)
                app = WebApp(store, web_token="")

                page_html = render_task_detail(store, task.id)
                status, headers, body = app.handle_request("POST", f"/task/{task.id}/{action}", {}, b"")

                self.assertNotIn(f'action="/task/{task.id}/{action}"', page_html)
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], f"/task/{task.id}")
                self.assertEqual(store.find_task(task.id), before)
                self.assertEqual(store.list_events(task.id), [])
                self.assertEqual(body, b"")

    def test_scheduled_active_task_rejects_downstream_and_reprocess_actions(self):
        for action in ("emby", "restore", "reprocess"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(f"scheduled-{action}", "", f"https://115cdn.com/s/scheduled-{action}")
                store.enqueue_task(task.id, TaskStage.MOVED, next_run_at=9999999999.0)
                before = store.find_task(task.id)
                events_before = store.list_events(task.id)
                app = WebApp(store, web_token="")

                page_html = render_task_detail(store, task.id)
                status, headers, body = app.handle_request("POST", f"/task/{task.id}/{action}", {}, b"")

                self.assertNotIn(f'action="/task/{task.id}/{action}"', page_html)
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], f"/task/{task.id}")
                self.assertEqual(store.find_task(task.id), before)
                self.assertEqual(store.list_events(task.id), events_before)
                self.assertEqual(body, b"")

    def test_unscheduled_legacy_task_allows_reprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("legacy-reprocess", "", "https://115cdn.com/s/legacy-reprocess")
            store.record_event(task.id, TaskStage.CMS_SUBMITTED, TaskStatus.RUNNING, "legacy task")
            app = WebApp(store, web_token="")

            page_html = render_task_detail(store, task.id)
            status, headers, body = app.handle_request("POST", f"/task/{task.id}/reprocess", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)

            self.assertIn(f'action="/task/{task.id}/reprocess"', page_html)
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.RECEIVED)
            self.assertTrue(updated.metadata["force_reprocess"])
            self.assertEqual(body, b"")

    def test_terminal_and_downstream_tasks_show_only_eligible_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            cleaned = store.upsert_task("cleaned-actions", "", "https://115cdn.com/s/cleaned-actions")
            store.record_event(cleaned.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            failed_emby = store.upsert_task("failed-emby-actions", "", "https://115cdn.com/s/failed-emby-actions")
            store.record_event(failed_emby.id, TaskStage.EMBY_CONFIRMED, TaskStatus.FAILED, "failed")

            cleaned_html = render_task_detail(store, cleaned.id)
            failed_emby_html = render_task_detail(store, failed_emby.id)

            self.assertNotIn(f'action="/task/{cleaned.id}/retry"', cleaned_html)
            for action in ("emby", "restore", "reprocess"):
                self.assertIn(f'action="/task/{cleaned.id}/{action}"', cleaned_html)
                self.assertIn(f'action="/task/{failed_emby.id}/{action}"', failed_emby_html)

    def test_normal_eventless_task_uses_neutral_incident_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("neutral-copy", "", "https://115cdn.com/s/neutral-copy")

            page_html = render_task_detail(store, task.id)

            self.assertIn('class="incident-strip is-neutral"', page_html)
            self.assertIn("等待任务引擎执行", page_html)
            self.assertIn("任务正在按计划处理", page_html)
            self.assertNotIn("将从当前阶段重试", page_html)

    def test_task_detail_timeline_handles_empty_and_fold_boundary(self):
        for event_count in (0, 8, 9):
            with self.subTest(event_count=event_count), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(f"events-{event_count}", "", f"https://115cdn.com/s/events-{event_count}")
                messages = [f"边界事件 {index:02d}" for index in range(1, event_count + 1)]
                for message in messages:
                    store.record_event(task.id, TaskStage.ORGANIZING, TaskStatus.SUCCEEDED, message)

                page_html = render_task_detail(store, task.id)

                if event_count == 0:
                    self.assertIn("暂无处理事件", page_html)
                if event_count <= 8:
                    self.assertNotIn('<details class="older-events">', page_html)
                else:
                    recent_html = page_html.split('<ul class="timeline recent-timeline">', 1)[1].split("</ul>", 1)[0]
                    older_html = page_html.split('<details class="older-events">', 1)[1].split("</details>", 1)[0]
                    self.assertEqual(recent_html.count("边界事件"), 8)
                    self.assertEqual(older_html.count("边界事件"), 1)
                for message in messages:
                    self.assertEqual(page_html.count(message), 1)

    def test_task_detail_long_title_has_overflow_containment(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("long-title", "", "https://115cdn.com/s/long-title")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done", title="长" * 500)

            page_html = render_task_detail(store, task.id)

            self.assertIn('<h1 class="task-detail-title">', page_html)
            self.assertIn(".topbar > div { min-width: 0; }", page_html)
            self.assertIn(".task-detail-title { max-width: 100%; overflow-wrap: anywhere; }", page_html)

    def test_task_routes_return_404_for_malformed_task_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("strict-routes", "", "https://115cdn.com/s/strict-routes")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            events_before = store.list_events(task.id)
            app = WebApp(store, web_token="")

            cases = [
                ("GET", "/task/"),
                ("GET", "/task/not-a-number"),
                ("GET", f"/task/{task.id}/extra"),
                ("POST", "/task/not-a-number/retry"),
                ("POST", "/task/not-a-number/emby"),
                ("POST", "/task/not-a-number/restore"),
                ("POST", "/task/not-a-number/reprocess"),
                ("POST", f"/task/{task.id}/extra/emby"),
            ]
            for method, path in cases:
                with self.subTest(method=method, path=path):
                    status, headers, body = app.handle_request(method, path, {}, b"")
                    self.assertEqual(status, 404)
                    self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
                    self.assertEqual(body, b"not found")
            self.assertEqual(store.find_task(task.id).status, TaskStatus.SUCCEEDED)
            self.assertEqual(store.find_task(task.id).current_stage, TaskStage.CLEANED)
            self.assertEqual(store.list_events(task.id), events_before)

    def test_retry_endpoint_enqueues_failed_stage_for_worker_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.FAILED,
                "STRM missing",
                error_summary="未找到 STRM",
                clear_claim=True,
            )
            store.enqueue_task(task.id, TaskStage.STRM_READY, next_run_at=1.0)
            store.claim_next_runnable("stale-worker", now=1.0)
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.FAILED,
                "STRM missing",
                error_summary="未找到 STRM",
                clear_claim=True,
            )
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/retry", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            events = store.list_events(task.id)
            claimed = store.claim_next_runnable("worker", now=0)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.STRM_READY)
            self.assertEqual(updated.claimed_by, "")
            self.assertEqual(updated.next_run_at, 0)
            self.assertEqual(updated.retry_count, 0)
            self.assertTrue(any(event["message"] == "手动重试已入队" for event in events))
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.id, task.id)
            self.assertEqual(claimed.current_stage, TaskStage.STRM_READY)
            self.assertEqual(body, b"")

    def test_task_detail_uses_injected_retry_limit_for_html_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("limited-html", "", "https://115cdn.com/s/limited-html")
            for _ in range(3):
                task = store.record_event(task.id, TaskStage.STRM_READY, TaskStatus.FAILED, "failed", increment_retry=True)
            app = WebApp(store, web_token="", max_retries=3)

            status, _headers, body = app.handle_request("GET", f"/task/{task.id}", {}, b"")

        self.assertEqual(status, 200)
        self.assertNotIn(f'action="/task/{task.id}/retry"', body.decode("utf-8"))

    def test_task_detail_shows_retry_when_configured_limit_is_higher(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("allowed-html", "", "https://115cdn.com/s/allowed-html")
            for _ in range(3):
                task = store.record_event(task.id, TaskStage.STRM_READY, TaskStatus.FAILED, "failed", increment_retry=True)
            app = WebApp(store, web_token="", max_retries=5)

            status, _headers, body = app.handle_request("GET", f"/task/{task.id}", {}, b"")

        self.assertEqual(status, 200)
        self.assertIn(f'action="/task/{task.id}/retry"', body.decode("utf-8"))

    def test_concurrent_retry_requests_apply_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("concurrent-retry", "", "https://115cdn.com/s/concurrent-retry")
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.FAILED,
                "STRM missing",
                error_summary="未找到 STRM",
            )
            app = WebApp(store, web_token="")

            responses = self._run_concurrent_posts(app, f"/task/{task.id}/retry")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            events = store.list_events(task.id)

            self.assertEqual([response[0] for response in responses], [303, 303])
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.STRM_READY)
            self.assertEqual(updated.retry_count, 0)
            self.assertEqual(sum(event["message"] == "手动重试已入队" for event in events), 1)

    def test_concurrent_reprocess_requests_apply_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("concurrent-reprocess", "", "https://115cdn.com/s/concurrent-reprocess")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            app = WebApp(store, web_token="")

            responses = self._run_concurrent_posts(app, f"/task/{task.id}/reprocess")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            events = store.list_events(task.id)

            self.assertEqual([response[0] for response in responses], [303, 303])
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.RECEIVED)
            self.assertEqual(updated.retry_count, 0)
            self.assertEqual(sum(event["message"] == "Web 触发从头重跑" for event in events), 1)
            self.assertTrue(updated.metadata["force_reprocess"])

    def test_concurrent_downstream_and_quality_actions_apply_once(self):
        cases = (
            (
                "emby",
                "emby",
                TaskStage.MOVED,
                ("Web 触发 Emby 检查",),
                TaskStage.EMBY_CONFIRMED,
                0,
                None,
            ),
            (
                "restore",
                "restore",
                TaskStage.CLEANED,
                ("Web STRM 恢复已入队",),
                TaskStage.EMBY_CONFIRMED,
                0,
                None,
            ),
        )
        for name, action, source_stage, messages, target_stage, retry_count, issue_code in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(name, "", f"https://115cdn.com/s/{name}")
                store.record_event(task.id, source_stage, TaskStatus.SUCCEEDED, "done")
                app = WebApp(store, web_token="")
                path = "/quality/fix" if action == "quality" else f"/task/{task.id}/{action}"

                if issue_code:
                    issue = QualityIssue(issue_code, "problem", f"/{name}", task.id, name)
                    with patch("app.web.scan_task_quality", return_value=[issue]):
                        responses = self._run_concurrent_posts(app, path)
                        drain_task_commands(store)
                else:
                    responses = self._run_concurrent_posts(app, path)
                    drain_task_commands(store)
                updated = store.find_task(task.id)
                events = store.list_events(task.id)

                self.assertEqual([response[0] for response in responses], [303, 303])
                self.assertEqual(updated.status, TaskStatus.PENDING)
                self.assertEqual(updated.current_stage, target_stage)
                self.assertEqual(updated.retry_count, retry_count)
                for message in messages:
                    self.assertEqual(sum(event["message"] == message for event in events), 1)

    def test_worker_claim_after_eligibility_snapshot_makes_web_action_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            submission_store = SubmissionStore(Path(tmp) / "submissions.db")
            row = submission_store.upsert_submission(
                bridge.ShareKey("claim-race", ""),
                "https://115cdn.com/s/claim-race",
                "completed",
                title="竞态电影",
            )
            submission_store.update_self_share(
                int(row["id"]),
                workflow_mode="self_share_sync",
                workflow_phase="share_sync_submitted",
                own_share_file_id="active-folder",
                own_share_code="active-share",
            )
            task = store.upsert_task("claim-race", "", "https://115cdn.com/s/claim-race")
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                submission_id=int(row["id"]),
            )
            events_before = store.list_events(task.id)
            original_find_task = store.find_task

            def find_then_claim(task_id: int):
                snapshot = original_find_task(task_id)
                with closing(sqlite3.connect(store.db_path)) as conn:
                    with conn:
                        conn.execute(
                            "UPDATE tasks SET claimed_by = ?, claimed_at = ? WHERE id = ?",
                            ("worker-race", 123.0, task_id),
                        )
                return snapshot

            app = WebApp(store, web_token="", submission_store=submission_store)
            with patch.object(store, "find_task", side_effect=find_then_claim):
                status, headers, body = app.handle_request("POST", f"/task/{task.id}/reprocess", {}, b"")
                drain_task_commands(store)
            updated = store.find_task(task.id)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(body, b"")
            self.assertEqual(updated.status, TaskStatus.SUCCEEDED)
            self.assertEqual(updated.current_stage, TaskStage.CLEANED)
            self.assertEqual(updated.claimed_by, "worker-race")
            self.assertEqual(updated.retry_count, 0)
            self.assertEqual(store.list_events(task.id), events_before)
            submission = submission_store.find_by_id(int(row["id"]))
            self.assertEqual(submission["workflow_phase"], "share_sync_submitted")
            self.assertEqual(submission["own_share_file_id"], "active-folder")
            self.assertEqual(submission["own_share_code"], "active-share")

    def test_reprocess_endpoint_requeues_task_from_received_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            submission_store = SubmissionStore(Path(tmp) / "submissions.db")
            task = store.upsert_task("abc", "1234", "https://115cdn.com/s/abc?password=1234")
            row = submission_store.upsert_submission(
                bridge.ShareKey("abc", "1234"),
                "https://115cdn.com/s/abc?password=1234",
                "received",
                title="重跑电影",
            )
            submission_store.update_self_share(
                int(row["id"]),
                workflow_mode="self_share_sync",
                workflow_phase="share_sync_submitted",
                own_share_file_id="old-folder",
                own_share_file_name="旧目录-[tmdb=952936]",
                own_share_code="old-share",
                own_share_receive_code="1212",
            )
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "cleanup complete",
                title="重跑电影",
                submission_id=int(row["id"]),
                metadata_patch={
                    "own_share_code": "ownabc",
                    "organized_scan_cursor": {"queue": [{"parent_id": "old-parent"}]},
                    "organized_folder": {"file_id": "old-folder"},
                    "received_title": "旧文件 {tmdb-952936}",
                    "received_file_ids": ["old-file"],
                    "received_items": [{"file_id": "old-file"}],
                    "received_items_complete": True,
                    "received_expected_item_count": 1,
                    "received_existing_file_ids": [],
                    "received_snapshot_complete": True,
                    "tmdb_hint_normalized": True,
                },
            )
            app = WebApp(store, web_token="", submission_store=submission_store)

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/reprocess", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            events = store.list_events(task.id)
            claimed = store.claim_next_runnable("worker", now=0)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.RECEIVED)
            self.assertEqual(updated.next_run_at, 0)
            self.assertEqual(updated.claimed_by, "")
            self.assertEqual(updated.retry_count, 0)
            self.assertEqual(updated.metadata["retry_from_stage"], TaskStage.CLEANED.value)
            self.assertEqual(updated.metadata["retry_stage"], TaskStage.RECEIVED.value)
            self.assertTrue(updated.metadata["force_reprocess"])
            self.assertGreater(updated.metadata["reprocess_started_at"], 0)
            for key in (
                "organized_scan_cursor",
                "organized_folder",
                "received_title",
                "received_file_ids",
                "received_items",
                "received_items_complete",
                "received_expected_item_count",
                "received_existing_file_ids",
                "received_snapshot_complete",
                "tmdb_hint_normalized",
            ):
                self.assertNotIn(key, updated.metadata)
            self.assertTrue(any(event["message"] == "Web 触发从头重跑" for event in events))
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.id, task.id)
            self.assertEqual(claimed.current_stage, TaskStage.RECEIVED)
            self.assertEqual(body, b"")
            queued_submission = submission_store.find_by_id(int(row["id"]))
            self.assertEqual(queued_submission["workflow_phase"], "share_sync_submitted")
            self.assertEqual(queued_submission["own_share_file_id"], "old-folder")
            self.assertEqual(queued_submission["own_share_code"], "old-share")

    def test_reprocess_endpoint_requeues_cloud_task_from_cloud_downloading_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_cloud_task(
                "btih:web-cloud-reprocess",
                "magnet:?xt=urn:btih:web-cloud-reprocess",
                title="云下载重跑",
            )
            store.record_event(
                task.id,
                TaskStage.FAILED,
                TaskStatus.FAILED,
                "云任务失败",
                metadata_patch={
                    "cloud_task_id": "old-task",
                    "cloud_output_items": [{"file_id": "old-file"}],
                    "auto_organize_pending": True,
                },
            )
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/reprocess", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            events = store.list_events(task.id)
            claimed = store.claim_next_runnable("worker", now=0)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(body, b"")
            self.assertEqual(updated.current_stage, TaskStage.CLOUD_DOWNLOADING)
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.metadata["retry_stage"], TaskStage.CLOUD_DOWNLOADING.value)
            self.assertEqual(updated.metadata["strm_mode"], "shared")
            self.assertNotIn("cloud_task_id", updated.metadata)
            self.assertNotIn("cloud_output_items", updated.metadata)
            self.assertNotIn("auto_organize_pending", updated.metadata)
            self.assertTrue(any(event["message"] == "Web 触发从头重跑" for event in events))
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.current_stage, TaskStage.CLOUD_DOWNLOADING)

    def test_emby_endpoint_enqueues_emby_confirmation_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(task.id, TaskStage.MOVED, TaskStatus.SUCCEEDED, "moved")
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/emby", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            claimed = store.claim_next_runnable("worker", now=0)
            events = store.list_events(task.id)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.EMBY_CONFIRMED)
            self.assertEqual(updated.next_run_at, 0)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.current_stage, TaskStage.EMBY_CONFIRMED)
            self.assertTrue(any(event["message"] == "Web 触发 Emby 检查" for event in events))
            self.assertEqual(body, b"")

    def test_restore_endpoint_enqueues_emby_confirmation_restore_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                metadata_patch={"dest_path": "/missing/movie", "own_share_code": "ownabc"},
            )
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/restore", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            claimed = store.claim_next_runnable("worker", now=0)
            events = store.list_events(task.id)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, TaskStatus.PENDING)
            self.assertEqual(updated.current_stage, TaskStage.EMBY_CONFIRMED)
            self.assertEqual(updated.metadata["retry_from_stage"], TaskStage.CLEANED.value)
            self.assertEqual(updated.metadata["retry_stage"], TaskStage.EMBY_CONFIRMED.value)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.current_stage, TaskStage.EMBY_CONFIRMED)
            self.assertEqual(
                [(event["stage"], event["status"], event["message"]) for event in events[-1:]],
                [
                    (TaskStage.EMBY_CONFIRMED.value, TaskStatus.PENDING.value, "Web STRM 恢复已入队"),
                ],
            )
            self.assertEqual(body, b"")

    def test_quality_page_runs_local_taskstore_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            dest = root / "direct"
            dest.mkdir()
            (dest / "movie.strm").write_text("https://115.com/d/direct.mkv", encoding="utf-8")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                title="直链电影",
                metadata_patch={
                    "dest_path": str(dest),
                    "own_share_code": "ownabc",
                    "own_share_receive_code": "1212",
                },
            )
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root])
            app = WebApp(store, web_token="", quality_automation=quality)

            status, _headers, body = app.handle_request("GET", "/quality", {}, b"")
            html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn("TaskStore 本地轻量巡检", html)
            self.assertIn("直链电影", html)
            self.assertIn("发现直链 STRM", html)
            self.assertIn("本地路径已隐藏（名称：movie.strm）", html)
            self.assertNotIn(str(dest), html)
            self.assertNotIn('action="/quality/fix"', html)
            self.assertNotIn("修复 1 个可处理任务", html)
            self.assertIn("本地质量巡检", html)
            self.assertIn("diagnostic", html)
            self.assertIn("不会扫描 115", html)

    def test_quality_page_groups_file_issues_by_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            dest = root / "direct"
            dest.mkdir()
            (dest / "one.strm").write_text("https://115.com/d/one.mkv", encoding="utf-8")
            (dest / "two.strm").write_text("https://115.com/d/two.mkv", encoding="utf-8")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                title="直链电影",
                metadata_patch={"dest_path": str(dest), "own_share_code": "ownabc"},
            )

            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                quality_auto_enabled=False,
            )
            quality = QualityAutomation(store, config, allowed_roots=[root])
            markup = render_quality_page(store, quality)

            for label in ("问题总数", "受影响任务", "目标目录缺失", "STRM 缺失", "直链 STRM", "异常分享"):
                self.assertIn(label, markup)
            self.assertEqual(markup.count('class="quality-row"'), 1)
            self.assertIn("直链电影", markup)
            self.assertIn('<span class="quality-count"><span>直链 STRM</span><strong>2</strong></span>', markup)
            self.assertIn(f'href="/task/{task.id}"', markup)
            self.assertIn('<details class="diagnostic-details">', markup)
            self.assertIn("查看完整原始报告（2 条）", markup)
            self.assertIn("本地路径已隐藏（名称：one.strm）", markup)
            self.assertIn("本地路径已隐藏（名称：two.strm）", markup)
            self.assertNotIn(str(dest), markup)
            self.assertIn(".quality-row { grid-template-columns: 1fr;", markup)

    def test_quality_page_aggregates_issue_codes_and_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            issues = [
                QualityIssue("missing_dest", "目标目录不存在", "/missing", 2, "缺失任务"),
                QualityIssue("direct_strm", "发现直链 STRM", "/direct-1.strm", 1, "混合任务"),
                QualityIssue("missing_strm", "目标目录没有 STRM 文件", "/empty", 2, "缺失任务"),
                QualityIssue("unexpected_strm", "STRM 不是预期的分享链接", "/unexpected.strm", 1, "混合任务"),
                QualityIssue("direct_strm", "发现直链 STRM", "/direct-2.strm", 1, "混合任务"),
            ]

            with patch("app.web.scan_task_quality", return_value=issues) as scan:
                markup = render_quality_page(store)

            scan.assert_called_once_with(store, allowed_roots=())
            rows = re.findall(r'<article class="quality-row".*?</article>', markup, re.S)
            self.assertEqual(len(rows), 2)
            self.assertIn("#2", rows[0])
            self.assertIn("缺失任务", rows[0])
            self.assertIn('<span class="quality-count"><span>目标目录缺失</span><strong>1</strong></span>', rows[0])
            self.assertIn('<span class="quality-count"><span>STRM 缺失</span><strong>1</strong></span>', rows[0])
            self.assertIn("共 2 条", rows[0])
            self.assertIn("#1", rows[1])
            self.assertIn("混合任务", rows[1])
            self.assertIn('<span class="quality-count"><span>直链 STRM</span><strong>2</strong></span>', rows[1])
            self.assertIn('<span class="quality-count"><span>异常分享</span><strong>1</strong></span>', rows[1])
            self.assertIn("共 3 条", rows[1])
            self.assertIn('<div class="stat-value">5</div>', markup)
            self.assertIn("查看完整原始报告（5 条）", markup)
            self.assertIn('<div class="quality-summary" role="group" aria-label="巡检摘要">', markup)

    def test_quality_page_shows_healthy_empty_state_without_fix_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            markup = render_quality_page(store)

            self.assertIn('class="empty-state is-healthy"', markup)
            self.assertIn("未发现本地 STRM 问题", markup)
            self.assertNotIn('action="/quality/fix"', markup)
            self.assertNotIn("修复全部巡检问题", markup)
            self.assertIn('<a class="button" href="/quality">重新巡检</a>', markup)

    def test_quality_page_pending_only_has_no_fix_form_and_post_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("pending", "", "https://115cdn.com/s/pending")
            issue = QualityIssue("direct_strm", "发现直链 STRM", "/pending.strm", task.id, "处理中")
            before = store.find_task(task.id)
            app = WebApp(store, web_token="")

            with patch("app.web.scan_task_quality", return_value=[issue]):
                markup = render_quality_page(store)
                status, headers, body = app.handle_request("POST", "/quality/fix", {}, b"")

            self.assertNotIn('action="/quality/fix"', markup)
            self.assertNotIn("可处理任务", markup)
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/quality")
            self.assertEqual(store.find_task(task.id), before)
            self.assertEqual(store.list_events(task.id), [])
            self.assertEqual(body, b"")

    def test_quality_page_repairs_unclaimed_unscheduled_legacy_active_tasks_once(self):
        cases = (("pending", TaskStatus.PENDING, "direct_strm"), ("running", TaskStatus.RUNNING, "unexpected_strm"))
        for name, status, issue_code in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(name, "", f"https://115cdn.com/s/{name}")
                store.record_event(task.id, TaskStage.MOVED, status, "legacy active", next_run_at=-1.0)
                issue = QualityIssue(issue_code, "legacy issue", f"/{name}.strm", task.id, name)
                app = WebApp(store, web_token="")

                with patch("app.web.scan_task_quality", return_value=[issue]):
                    markup = render_quality_page(store)
                    first_status, _headers, _body = app.handle_request("POST", "/quality/fix", {}, b"")
                    second_status, _headers, _body = app.handle_request("POST", "/quality/fix", {}, b"")

                updated = store.find_task(task.id)
                events = store.list_events(task.id)
                self.assertNotIn('action="/quality/fix"', markup)
                self.assertEqual(first_status, 303)
                self.assertEqual(second_status, 303)
                self.assertEqual(updated.current_stage, TaskStage.MOVED)
                self.assertEqual(updated.status, status)
                self.assertEqual(updated.retry_count, 0)
                self.assertEqual(sum(event["message"] == "Web 巡检自动修复：从头重跑" for event in events), 0)

    def test_quality_page_scheduled_active_tasks_remain_noop(self):
        for status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(Path(tmp) / "tasks.db")
                task = store.upsert_task(f"scheduled-{status.value}", "", "https://115cdn.com/s/scheduled")
                store.record_event(task.id, TaskStage.MOVED, status, "scheduled active", next_run_at=100.0)
                issue = QualityIssue("direct_strm", "scheduled issue", "/scheduled.strm", task.id, "scheduled")
                before = store.find_task(task.id)
                events_before = store.list_events(task.id)
                app = WebApp(store, web_token="")

                with patch("app.web.scan_task_quality", return_value=[issue]):
                    markup = render_quality_page(store)
                    status_code, _headers, _body = app.handle_request("POST", "/quality/fix", {}, b"")

                self.assertNotIn('action="/quality/fix"', markup)
                self.assertEqual(status_code, 303)
                self.assertEqual(store.find_task(task.id), before)
                self.assertEqual(store.list_events(task.id), events_before)

    def test_quality_page_counts_distinct_actionable_tasks_and_repairs_only_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            completed = store.upsert_task("completed", "", "https://115cdn.com/s/completed")
            store.record_event(
                completed.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                metadata_patch={
                    "organized_scan_cursor": {"queue": [{"parent_id": "old-parent"}]},
                    "organized_folder": {"file_id": "old-folder"},
                    "received_title": "旧文件 {tmdb-952936}",
                },
            )
            pending = store.upsert_task("pending", "", "https://115cdn.com/s/pending")
            issues = [
                QualityIssue("direct_strm", "发现直链 STRM", "/completed-1.strm", completed.id, "已完成"),
                QualityIssue("unexpected_strm", "异常分享", "/completed-2.strm", completed.id, "已完成"),
                QualityIssue("direct_strm", "发现直链 STRM", "/pending.strm", pending.id, "处理中"),
            ]
            pending_before = store.find_task(pending.id)
            pending_events_before = store.list_events(pending.id)
            completed_before = store.find_task(completed.id)
            completed_events_before = store.list_events(completed.id)
            app = WebApp(store, web_token="")

            with patch("app.web.scan_task_quality", return_value=issues):
                markup = render_quality_page(store)
                status, _headers, _body = app.handle_request("POST", "/quality/fix", {}, b"")

            self.assertNotIn("修复 1 个可处理任务", markup)
            self.assertNotIn("修复全部巡检问题", markup)
            self.assertNotIn('action="/quality/fix"', markup)
            self.assertEqual(status, 303)
            self.assertEqual(store.find_task(completed.id), completed_before)
            self.assertEqual(store.list_events(completed.id), completed_events_before)
            self.assertEqual(store.find_task(pending.id), pending_before)
            self.assertEqual(store.list_events(pending.id), pending_events_before)

    def test_quality_page_claimed_terminal_task_is_not_actionable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("claimed", "", "https://115cdn.com/s/claimed")
            store.enqueue_task(task.id, TaskStage.CLEANED, next_run_at=0)
            store.claim_next_runnable("worker", now=0)
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            issue = QualityIssue("direct_strm", "发现直链 STRM", "/claimed.strm", task.id, "已认领")
            before = store.find_task(task.id)
            events_before = store.list_events(task.id)
            app = WebApp(store, web_token="")

            with patch("app.web.scan_task_quality", return_value=[issue]):
                markup = render_quality_page(store)
                status, _headers, _body = app.handle_request("POST", "/quality/fix", {}, b"")

            self.assertEqual(before.claimed_by, "worker")
            self.assertNotIn('action="/quality/fix"', markup)
            self.assertEqual(status, 303)
            self.assertEqual(store.find_task(task.id), before)
            self.assertEqual(store.list_events(task.id), events_before)

    def test_quality_fix_endpoint_restores_missing_dest_and_reprocesses_bad_strm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "tasks.db")
            missing = store.upsert_task("missing", "", "https://115cdn.com/s/missing")
            store.record_event(
                missing.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                title="丢失目录",
                metadata_patch={"dest_path": str(root / "missing-dest"), "own_share_code": "ownmissing"},
            )
            direct_dest = root / "direct"
            direct_dest.mkdir()
            (direct_dest / "movie.strm").write_text("https://115.com/d/direct.mkv", encoding="utf-8")
            direct = store.upsert_task("direct", "", "https://115cdn.com/s/direct")
            store.record_event(
                direct.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                title="直链电影",
                metadata_patch={"dest_path": str(direct_dest), "own_share_code": "owndirect"},
            )
            pending_dest = root / "pending"
            pending_dest.mkdir()
            (pending_dest / "movie.strm").write_text("https://115.com/d/direct.mkv", encoding="utf-8")
            pending = store.upsert_task("pending", "", "https://115cdn.com/s/pending")
            store.record_event(
                pending.id,
                TaskStage.MOVED,
                TaskStatus.PENDING,
                "waiting",
                metadata_patch={"dest_path": str(pending_dest), "own_share_code": "ownpending"},
                next_run_at=0,
            )
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", "/quality/fix", {}, b"")
            missing_task = store.find_task(missing.id)
            direct_task = store.find_task(direct.id)
            pending_task = store.find_task(pending.id)
            missing_events = store.list_events(missing.id)
            direct_events = store.list_events(direct.id)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/quality")
            self.assertEqual(missing_task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(missing_task.current_stage, TaskStage.CLEANED)
            self.assertEqual(direct_task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(direct_task.current_stage, TaskStage.CLEANED)
            self.assertEqual(pending_task.status, TaskStatus.PENDING)
            self.assertEqual(pending_task.current_stage, TaskStage.MOVED)
            self.assertEqual(len(missing_events), 1)
            self.assertEqual(len(direct_events), 1)
            self.assertEqual(body, b"")

    def test_health_page_shows_local_taskstore_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            pending = store.upsert_task("pending", "", "https://115cdn.com/s/pending")
            store.enqueue_task(pending.id, TaskStage.RECEIVED, next_run_at=0)
            running = store.upsert_task("running", "", "https://115cdn.com/s/running")
            store.enqueue_task(running.id, TaskStage.ORGANIZING, next_run_at=0)
            store.claim_next_runnable("worker", now=0)
            failed = store.upsert_task("failed", "", "https://115cdn.com/s/failed")
            store.record_event(failed.id, TaskStage.STRM_READY, TaskStatus.FAILED, "STRM missing", title="失败电影", error_summary="未找到 STRM")
            app = WebApp(store, web_token="")

            status, _headers, body = app.handle_request("GET", "/health", {}, b"")
            html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn("TaskStore 本地健康", html)
            self.assertIn("TaskEngine: ENABLED", html)
            self.assertIn("TaskStore最近任务: 3", html)
            self.assertIn("待执行: 1", html)
            self.assertIn("运行中: 1", html)
            self.assertIn("失败/需处理: 1", html)
            self.assertIn("最近问题: #3 失败电影", html)
            self.assertIn("本地队列健康", html)
            self.assertIn("diagnostic", html)
            self.assertIn("只展示本地 TaskStore 状态", html)
            self.assertIn('href="/task/3"', html)

    def test_health_page_renders_structured_local_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("cooldown", "", "https://115cdn.com/s/cooldown")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.RUNNING,
                "115 风控冷却中",
                title="冷却电影",
                metadata_patch={"p115_risk_cooldown_until": 9999999999.0},
                next_run_at=9999999999.0,
            )

            markup = render_health_page(store, task_engine_enabled=True)

            self.assertIn('class="health-status is-warning"', markup)
            self.assertIn("任务引擎运行正常", markup)
            self.assertIn("115 风控冷却中", markup)
            self.assertIn("剩余", markup)
            for label in ("待执行", "运行中", "需人工", "锁等待"):
                self.assertIn(label, markup)
            self.assertIn('<details class="diagnostic-details">', markup)
            self.assertIn("查看完整健康报告", markup)
            self.assertIn("TaskEngine: ENABLED", markup)
            self.assertIn('<div class="health-grid" role="group" aria-label="本地任务状态">', markup)
            self.assertIn("最近任务 1 个", markup)

    def test_health_page_marks_recent_window_limit_as_at_least_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            for index in range(100):
                task = store.upsert_task(f"done-{index}", "", f"https://115cdn.com/s/done-{index}")
                store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")

            markup = render_health_page(store)

            self.assertIn("最近任务 100+ 个", markup)
            self.assertNotIn("本地任务 100 个", markup)

    def test_health_page_marks_fresh_runner_error_as_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            store.set_runtime_state("task_runner", "error", updated_at=100.0)

            with patch("app.web.time.time", return_value=100.0):
                markup = render_health_page(store)

            self.assertIn('class="health-status is-warning"', markup)
            self.assertIn("任务引擎状态异常", markup)
            self.assertIn("TaskRunner心跳: error", markup)
            self.assertNotIn("任务引擎运行正常", markup)

    def test_health_endpoint_reports_disabled_task_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, web_token="", task_engine_enabled=False)

            status, _headers, body = app.handle_request("GET", "/health", {}, b"")
            markup = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn('class="health-status is-warning"', markup)
            self.assertIn("任务引擎已停用", markup)
            self.assertIn("TaskEngine: DISABLED", markup)

    def test_health_page_shows_taskstore_wait_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("waiting", "", "https://115cdn.com/s/waiting")
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.PENDING,
                "等待自有分享 STRM",
                title="等待电影",
                metadata_patch={"_defer_message": "等待自有分享 STRM", "_defer_count": 2},
                next_run_at=9999999999.0,
            )
            app = WebApp(store, web_token="")

            status, _headers, body = app.handle_request("GET", "/health", {}, b"")
            html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn("等待自有分享 STRM", html)
            self.assertIn("第 2 次", html)

    def test_health_page_treats_unscheduled_running_task_as_problem(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("orphan", "", "https://115cdn.com/s/orphan")
            store.record_event(
                task.id,
                TaskStage.CMS_SUBMITTED,
                TaskStatus.RUNNING,
                "链接已存在",
                title="<b>历史遗留任务</b>",
                error_summary="<img src=x onerror=alert(1)>",
            )
            app = WebApp(store, web_token="")

            status, _headers, body = app.handle_request("GET", "/health", {}, b"")
            html = body.decode("utf-8")
            structured = html.split('<details class="diagnostic-details">', 1)[0]

            self.assertEqual(status, 200)
            self.assertIn("运行中: 1", html)
            self.assertIn("失败/需处理: 1", html)
            self.assertIn("不在自动调度队列，需要人工恢复", structured)
            self.assertIn("&lt;b&gt;历史遗留任务&lt;/b&gt;", structured)
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", structured)
            self.assertNotIn("<b>历史遗留任务</b>", html)
            self.assertNotIn("<img src=x onerror=alert(1)>", html)

    def test_health_page_uses_one_clock_at_exact_cooldown_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("cooldown-expiry", "", "https://115cdn.com/s/cooldown-expiry")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.RUNNING,
                "cooldown",
                metadata_patch={"p115_risk_cooldown_until": 100.0},
                next_run_at=100.0,
            )

            with patch("app.web.time.time", return_value=100.0) as clock:
                markup = render_health_page(store)

            self.assertEqual(clock.call_count, 1)
            self.assertIn("115 未处于风控冷却", markup)
            self.assertIn("115风控冷却: inactive", markup)
            self.assertNotIn("115风控冷却: ACTIVE", markup)

    def test_health_page_shows_active_115_risk_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("cooldown", "", "https://115cdn.com/s/cooldown")
            store.record_event(
                task.id,
                TaskStage.ORGANIZING,
                TaskStatus.RUNNING,
                "115 风控冷却中",
                title="冷却电影",
                metadata_patch={"p115_risk_cooldown_until": 9999999999.0},
                next_run_at=9999999999.0,
            )

            report = format_taskstore_health(store, enabled=True)

            self.assertIn("115风控冷却: ACTIVE", report)
            self.assertIn("剩余", report)

    def test_health_page_limits_wait_details_and_reports_overflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            for index in range(6):
                task = store.upsert_task(f"waiting-{index}", "", f"https://115cdn.com/s/waiting-{index}")
                store.record_event(
                    task.id,
                    TaskStage.STRM_READY,
                    TaskStatus.PENDING,
                    f"等待自有分享 STRM {index}",
                    title=f"等待电影 {index}",
                    metadata_patch={"_defer_message": f"等待自有分享 STRM {index}", "_defer_count": index + 1},
                    next_run_at=9999999999.0,
                )
            app = WebApp(store, web_token="")

            status, _headers, body = app.handle_request("GET", "/health", {}, b"")
            html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertEqual(html.count("等待详情: #"), 5)
            self.assertIn("等待详情: 另有 1 个任务等待中", html)
            self.assertIn("等待电影 5", html)
            self.assertNotIn("等待详情: #1 等待电影 0", html)

    def test_health_page_truncates_long_wait_detail_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("waiting", "", "https://115cdn.com/s/waiting")
            long_title = "等待电影" + "A" * 120
            long_reason = "等待自有分享 STRM" + "B" * 260
            store.record_event(
                task.id,
                TaskStage.STRM_READY,
                TaskStatus.PENDING,
                long_reason,
                title=long_title,
                metadata_patch={"_defer_message": long_reason, "_defer_count": 2},
                next_run_at=9999999999.0,
            )

            report = format_taskstore_health(store, enabled=True)
            wait_lines = [line for line in report.splitlines() if line.startswith("等待详情: #")]

            self.assertEqual(len(wait_lines), 1)
            self.assertIn("等待自有分享 STRM", wait_lines[0])
            self.assertIn("第 2 次", wait_lines[0])
            self.assertIn("...", wait_lines[0])
            self.assertNotIn("A" * 80, wait_lines[0])
            self.assertNotIn("B" * 160, wait_lines[0])
            self.assertLessEqual(len(wait_lines[0]), 240)

    def test_health_page_shows_lock_wait_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            waiting = store.upsert_task("waiting", "", "https://115cdn.com/s/waiting")
            store.record_event(
                waiting.id,
                TaskStage.ORGANIZING,
                TaskStatus.RUNNING,
                "等待资源锁",
                title="等待电影",
                metadata_patch={
                    "_lock_key": "115:global",
                    "_lock_reason": "115/CMS 全局阶段",
                    "_lock_waiting": True,
                    "_lock_owner_task_id": 7,
                },
            )
            app = WebApp(store, web_token="")

            status, _headers, body = app.handle_request("GET", "/health", {}, b"")
            html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn("锁等待: 1", html)
            self.assertIn("最近锁等待: #1 等待电影 / 115/CMS 全局阶段 / holder #7", html)
            self.assertIn('href="/task/1"', html)

    def test_retry_endpoint_ignores_completed_cleaned_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "cleanup complete")
            before = store.find_task(task.id)
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/retry", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            claimed = store.claim_next_runnable("worker", now=0)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, before.status)
            self.assertEqual(updated.current_stage, before.current_stage)
            self.assertEqual(updated.retry_count, before.retry_count)
            self.assertIsNone(claimed)
            self.assertEqual(body, b"")

    def test_retry_endpoint_ignores_manual_action_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc")
            store.record_event(task.id, TaskStage.NEEDS_ACTION, TaskStatus.NEEDS_ACTION, "needs manual choice")
            before = store.find_task(task.id)
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("POST", f"/task/{task.id}/retry", {}, b"")
            drain_task_commands(store)
            updated = store.find_task(task.id)
            claimed = store.claim_next_runnable("worker", now=0)

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], f"/task/{task.id}")
            self.assertEqual(updated.status, before.status)
            self.assertEqual(updated.current_stage, before.current_stage)
            self.assertEqual(updated.retry_count, before.retry_count)
            self.assertIsNone(claimed)
            self.assertEqual(body, b"")


    def test_task_detail_lazy_backfills_legacy_submission_by_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_store = TaskStore(Path(tmp) / "tasks.db")
            existing = task_store.upsert_task("existing", "", "https://115cdn.com/s/existing")
            task_store.record_event(existing.id, TaskStage.RECEIVED, TaskStatus.PENDING, "已有 TaskStore 任务")
            submission_store = SubmissionStore(Path(tmp) / "submissions.db")
            submission_store.upsert_submission(
                bridge.ShareKey("dummy-1", ""),
                "https://115cdn.com/s/dummy-1",
                "done",
                title="占位旧记录一",
            )
            submission_store.upsert_submission(
                bridge.ShareKey("dummy-2", ""),
                "https://115cdn.com/s/dummy-2",
                "done",
                title="占位旧记录二",
            )
            row = submission_store.upsert_submission(
                bridge.ShareKey("legacy", ""),
                "https://115cdn.com/s/legacy",
                "done",
                title="旧电影",
            )
            row = submission_store.update_move(
                int(row["id"]),
                "moved",
                dest_path="/library/旧电影",
                category_final="欧美电影",
            ) or row
            row = submission_store.update_emby(
                int(row["id"]),
                "confirmed",
                item_id="emby-1",
                title="旧电影",
                path="/library/旧电影/movie.strm",
                parent="Strm欧美电影",
            ) or row
            app = WebApp(task_store, web_token="", submission_store=submission_store)

            status, headers, body = app.handle_request("GET", f"/task/{row['id']}", {}, b"")
            task = next(task for task in task_store.list_recent_tasks(limit=10) if task.share_code == "legacy")
            html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertEqual(task.share_code, "legacy")
            self.assertEqual(task.current_stage, TaskStage.EMBY_CONFIRMED)
            self.assertEqual(task.status, TaskStatus.SUCCEEDED)
            self.assertIn("旧电影", html)
            self.assertIn("Emby 确认", html)
            self.assertIn("Strm欧美电影", html)
            self.assertIn("打开详情页时懒回填旧记录", html)

    def test_web_token_blocks_requests_without_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, web_token="secret")

            status, headers, body = app.handle_request("GET", "/", {}, b"")

            self.assertEqual(status, 403)
            self.assertIn(b"Forbidden", body)

    def test_empty_web_token_allows_lan_mode_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, web_token="")

            status, headers, body = app.handle_request("GET", "/", {}, b"")

            self.assertEqual(status, 302)
            self.assertEqual(headers["Location"], "/app/")
            self.assertNotIn("Set-Cookie", headers)
            self.assertEqual(body, b"")

    def test_web_token_bootstraps_cookie_and_cleans_query_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, web_token="secret")

            status, headers, body = app.handle_request("GET", "/?token=secret", {}, b"")

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/")
            self.assertIn("cms_web_token=secret", headers["Set-Cookie"])
            self.assertEqual(body, b"")

            cookie = headers["Set-Cookie"].split(";", 1)[0]
            status, _headers, body = app.handle_request("GET", "/health", {"Cookie": cookie}, b"")

            self.assertEqual(status, 200)
            self.assertIn("本地健康".encode("utf-8"), body)

            status, headers, body = app.handle_request("POST", "/history/clear", {"Cookie": cookie}, b"")

            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/")

    def test_overview_endpoint_reports_disabled_task_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, web_token="", task_engine_enabled=False)

            status, headers, body = app.handle_request("GET", "/legacy", {}, b"")
            page_html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn("任务引擎已停用", page_html)
            self.assertNotIn("任务引擎正常", page_html)

    def test_quality_page_renders_automation_status_and_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(Path(tmp) / "tasks.db"),
                quality_auto_enabled=True,
            )
            automation = QualityAutomation(store, config, allowed_roots=[Path(tmp) / "library"])
            app = WebApp(store, quality_automation=automation)

            status, _headers, body = app.handle_request("GET", "/quality", {}, b"")
            page_html = body.decode("utf-8")

            self.assertEqual(status, 200)
            self.assertIn("自动巡检", page_html)
            self.assertIn("02:50", page_html)
            self.assertIn("Asia/Shanghai", page_html)
            self.assertIn('action="/quality/settings"', page_html)
            self.assertIn('action="/quality/run"', page_html)
            self.assertIn('action="/quality/settings/reset"', page_html)

    def test_quality_settings_validate_persist_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(Path(tmp) / "tasks.db"),
            )
            automation = QualityAutomation(store, config, allowed_roots=[Path(tmp) / "library"])
            app = WebApp(store, quality_automation=automation)

            status, _headers, _body = app.handle_request(
                "POST",
                "/quality/settings",
                {},
                b"enabled=true&time=03%3A15&timezone=UTC&max_tasks=12&check_limit=4",
            )
            self.assertEqual(status, 303)
            self.assertTrue(config.quality_auto_enabled)
            self.assertEqual(config.quality_auto_time, "03:15")
            self.assertEqual(config.quality_auto_timezone, "UTC")
            self.assertEqual(config.quality_auto_max_tasks, 12)
            self.assertEqual(store.get_runtime_state("quality_auto_overrides")["value"].find("03:15") >= 0, True)

            status, _headers, _body = app.handle_request("POST", "/quality/settings", {}, b"enabled=true&time=bad")
            self.assertEqual(status, 400)
            self.assertEqual(config.quality_auto_time, "03:15")

            status, _headers, _body = app.handle_request("POST", "/quality/settings/reset", {}, b"")
            self.assertEqual(status, 303)
            self.assertEqual(config.quality_auto_time, "02:50")
            self.assertIsNone(store.get_runtime_state("quality_auto_overrides"))


if __name__ == "__main__":
    unittest.main()


class WebLoginAuthTests(unittest.TestCase):
    """Username/password session authentication for the admin UI."""

    def _app(self, tmp, username="admin", password="secret"):
        store = TaskStore(Path(tmp) / "tasks.db")
        app = WebApp(store, web_username=username, web_password=password)
        return app

    def _session_cookie(self, app, username="admin", password="secret"):
        status, headers, body = app.handle_request(
            "POST",
            "/login",
            {"Content-Type": "application/x-www-form-urlencoded"},
            f"username={username}&password={password}".encode("utf-8"),
        )
        self.assertEqual(status, 303)
        set_cookie = next(value for key, value in headers.items() if key.lower() == "set-cookie")
        self.assertIn("cms_web_session=", set_cookie)
        return set_cookie.split(";", 1)[0]

    def test_unauthenticated_request_redirects_to_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            status, headers, _body = app.handle_request("GET", "/app/", {}, b"")
            self.assertEqual(status, 303)
            self.assertEqual(headers.get("Location"), "/login")

    def test_login_with_wrong_credentials_does_not_issue_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            status, headers, body = app.handle_request(
                "POST",
                "/login",
                {"Content-Type": "application/x-www-form-urlencoded"},
                b"username=admin&password=wrong",
            )
            self.assertEqual(status, 200)
            self.assertNotIn("Set-Cookie", {k.lower(): v for k, v in headers.items()})
            self.assertIn("用户名或密码错误", body.decode("utf-8"))

    def test_login_grants_session_and_logout_revokes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            cookie = self._session_cookie(app)
            # With a valid session the request is authorized and reaches the
            # route handler; 404 is the expected "frontend dist missing" in a
            # test environment (see test_default_mode_api_and_missing_frontend_are_safe).
            status, _headers, _body = app.handle_request("GET", "/app/", {"Cookie": cookie}, b"")
            self.assertEqual(status, 404)
            app.handle_request("POST", "/logout", {}, b"")
            still_logged_in, _, _ = app.handle_request("GET", "/api/v1/settings", {"Cookie": cookie}, b"")
            self.assertEqual(still_logged_in, 200)

            logout_status, logout_headers, _logout_body = app.handle_request(
                "POST", "/logout", {"Cookie": cookie}, b""
            )
            self.assertEqual(logout_status, 303)
            clear_cookie = next(value for key, value in logout_headers.items() if key.lower() == "set-cookie")
            self.assertIn("Max-Age=0", clear_cookie)

            after_status, _headers, _body = app.handle_request("GET", "/app/", {"Cookie": cookie}, b"")
            self.assertEqual(after_status, 303)

    def test_session_cookie_is_signed_and_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            cookie = self._session_cookie(app)
            tampered = cookie[:-4] + ("0000" if not cookie.endswith("0000") else "1111")
            status, _headers, _body = app.handle_request("GET", "/app/", {"Cookie": tampered}, b"")
            self.assertEqual(status, 303)

    def test_query_token_is_disabled_in_username_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"), web_username="admin", web_password="secret", web_token="should-not-matter")
            status, _headers, _body = app.handle_request("GET", "/app/?token=should-not-matter", {}, b"")
            self.assertEqual(status, 303)

    def test_login_page_get_renders_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            status, _headers, body = app.handle_request("GET", "/login", {}, b"")
            self.assertEqual(status, 200)
            html = body.decode("utf-8")
            self.assertIn("type=\"password\"", html)
            self.assertIn('<h1 class="brand-title">入库助手</h1>', html)
            self.assertNotIn("h1 { display: none }", html)
            self.assertNotIn("<h1>cms-tg-ingest 管理台</h1>", html)
            self.assertIn('fill="#4c5fd5"', html)
            self.assertNotIn("#1D4ED8", html)

    def test_loopback_without_auth_still_allows_anonymous_mode(self):
        # Without username/password the legacy shared-token/anonymous path is
        # unchanged (loopback binding is enforced at startup, not in WebApp).
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"), web_token="")
            status, _headers, _body = app.handle_request("GET", "/app/", {}, b"")
            self.assertEqual(status, 404)
