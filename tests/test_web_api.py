import json
import threading
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.models import TaskStage, TaskStatus
from app.quality import QualityIssue
from app.hdhive_subscription_store import HdhiveSubscription, HdhiveSubscriptionItem, HdhiveSubscriptionStore
from app.series_rules import parse_episode_filter
from app.task_store import TaskStore
from app.config import Config
from app.background_jobs import BackgroundJobCoordinator, BackgroundJobSnapshot
from app.quality_automation import QualityAutomation
from app.web import WebApp
from app.web_api import (
    _safe_error,
    _safe_url,
    api_quality,
    api_response,
    api_tasks,
    serialize_event,
    serialize_hdhive,
    serialize_health,
    serialize_task,
)
from tests.legacy_submission_store import SubmissionStore
from tests.task_command_drain import drain_task_commands


class WebApiTests(unittest.TestCase):
    def test_task_purge_api_dry_run_then_deletes_task_and_submission(self):
        import bridge

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            submission_store = SubmissionStore(Path(tmp) / "submissions.db")
            row = submission_store.upsert_submission(
                bridge.ShareKey("purge", "1234"),
                "https://115cdn.com/s/purge?password=1234",
                "completed",
                title="任务",
            )
            task = store.upsert_task("purge", "1234", "https://115cdn.com/s/purge?password=1234")
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                submission_id=int(row["id"]),
            )
            app = WebApp(store, submission_store=submission_store)

            dry_status, _dry_headers, dry_body = app.handle_request(
                "POST",
                "/api/v1/tasks/purge",
                {"Content-Type": "application/json"},
                json.dumps({"ids": [task.id], "dry_run": True}).encode(),
            )
            dry = json.loads(dry_body)

            self.assertEqual(dry_status, 200)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["deleted"][0]["id"], task.id)
            self.assertIsNotNone(store.find_task(task.id))
            self.assertIsNotNone(submission_store.find_by_id(int(row["id"])))

            status, _headers, body = app.handle_request(
                "POST",
                "/api/v1/tasks/purge",
                {"Content-Type": "application/json"},
                json.dumps({"ids": [task.id]}).encode(),
            )
            payload = json.loads(body)

            self.assertEqual(status, 200)
            self.assertFalse(payload["dry_run"])
            self.assertEqual(payload["deleted"][0]["id"], task.id)
            self.assertIsNotNone(store.find_task(task.id))
            self.assertIsNone(submission_store.find_by_id(int(row["id"])))

    def test_completed_task_exposes_missing_media_directory_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("drift", "", "https://115cdn.com/s/drift", strm_mode="shared")
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                metadata_patch={"dest_path": str(Path(tmp) / "missing")},
            )

            payload = serialize_task(store.find_task(task.id), include_completion_drift=True)

            self.assertEqual(payload["status"], "succeeded")
            self.assertEqual(payload["completion_drift"]["code"], "missing_dest")
            self.assertEqual(payload["completion_drift"]["message"], "已入库但当前媒体目录缺失")

    def test_completed_shared_task_exposes_wrong_strm_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "movie"
            destination.mkdir()
            (destination / "movie.strm").write_text("http://115.example/d/direct-file", encoding="utf-8")
            store = TaskStore(root / "tasks.db")
            task = store.upsert_task("wrong", "", "https://115cdn.com/s/wrong", strm_mode="shared")
            store.record_event(
                task.id,
                TaskStage.CLEANED,
                TaskStatus.SUCCEEDED,
                "done",
                metadata_patch={
                    "dest_path": str(destination),
                    "own_share_code": "own-share",
                    "own_share_receive_code": "1212",
                },
            )

            payload = serialize_task(store.find_task(task.id), include_completion_drift=True)

            self.assertEqual(payload["completion_drift"]["code"], "unexpected_strm")

    def test_task_list_does_not_scan_completion_drift_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            store.upsert_task("list", "", "https://115cdn.com/s/list")
            with patch("app.web_api.completion_drift_for_task") as drift:
                api_tasks(store)

            drift.assert_not_called()

    def test_task_api_exposes_resume_and_sanitized_target_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("resume-api", "", "https://115cdn.com/s/resume-api")
            store.record_event(
                task.id,
                TaskStage.NEEDS_ACTION,
                TaskStatus.NEEDS_ACTION,
                "等待 CMS 整理完成",
                metadata_patch={
                    "_defer_stage": TaskStage.ORGANIZING.value,
                    "intake_identity": {"root_ids": ["root"], "files": [{"id": "file"}]},
                    "organized_targets": [
                        {
                            "target_id": "dest-a",
                            "folder": {"file_name": "Show A"},
                            "recognition": {"tmdb_id": "111", "category": "外国电视"},
                            "share": {"status": "succeeded", "sync_status": "submitted", "receive_code": "1212"},
                            "strm": {"status": "ready", "move_status": "moved", "emby_status": "confirmed"},
                        }
                    ],
                },
            )
            operation = store.prepare_operation(task.id, "g0:u0:receive_share", "receive_share", {"share_code": "resume-api"})
            store.start_operation(task.id, operation.operation_key)
            store.complete_operation(task.id, operation.operation_key, {"received": True})

            payload = json.loads(WebApp(store).handle_request("GET", f"/api/v1/tasks/{task.id}", {}, b"")[2])

            self.assertIn("resume_organizing", payload["available_actions"])
            self.assertEqual(payload["organized_targets"][0]["tmdb_id"], "111")
            self.assertEqual(payload["organized_targets"][0]["folder_name"], "Show A")
            self.assertNotIn("receive_code", json.dumps(payload["organized_targets"]))

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("actions", "", "https://115cdn.com/s/actions")
            app = WebApp(store)

            status, _headers, body = app.handle_request("GET", f"/api/v1/tasks/{task.id}", {}, b"")
            payload = json.loads(body)

            self.assertEqual(status, 200)
            self.assertEqual(payload["available_actions"], ["terminate"])
            self.assertFalse(payload["termination_requested"])

    def test_legacy_engine_hides_and_rejects_task_lifecycle_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            active = store.upsert_task("legacy-active", "", "https://115cdn.com/s/legacy-active")
            finished = store.upsert_task("legacy-finished", "", "https://115cdn.com/s/legacy-finished")
            store.record_event(finished.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            app = WebApp(store, task_engine_enabled=False)

            list_status, _headers, list_body = app.handle_request("GET", "/api/v1/tasks", {}, b"")
            terminate_status, _headers, terminate_body = app.handle_request(
                "POST", f"/api/v1/tasks/{active.id}/actions/terminate", {}, b""
            )
            legacy_terminate_status, _headers, _body = app.handle_request(
                "POST", f"/task/{active.id}/terminate", {}, b""
            )
            delete_status, _headers, delete_body = app.handle_request(
                "DELETE", f"/api/v1/tasks/{finished.id}", {}, b""
            )

            tasks = {item["id"]: item for item in json.loads(list_body)["items"]}
            self.assertEqual(list_status, 200)
            self.assertEqual(tasks[active.id]["available_actions"], [])
            self.assertEqual(tasks[finished.id]["available_actions"], [])
            self.assertEqual(terminate_status, 409)
            self.assertIn("写入闸门", json.loads(terminate_body)["reason"])
            self.assertEqual(legacy_terminate_status, 409)
            self.assertEqual(delete_status, 409)
            self.assertIn("旧版任务引擎", json.loads(delete_body)["reason"])
            self.assertEqual(store.find_task(active.id).status, TaskStatus.PENDING)
            self.assertIsNotNone(store.find_task(finished.id))

            reprocess_status, _headers, reprocess_body = app.handle_request(
                "POST", f"/api/v1/tasks/{finished.id}/actions/reprocess", {}, b""
            )
            html_reprocess_status, _headers, _body = app.handle_request(
                "POST", f"/task/{finished.id}/reprocess", {}, b""
            )
            self.assertEqual(reprocess_status, 409)
            self.assertIn("写入闸门", json.loads(reprocess_body)["reason"])
            self.assertEqual(html_reprocess_status, 409)
            self.assertIsNone(store.claim_next_command("worker", now=1))
            clear_status, _headers, clear_body = app.handle_request(
                "POST", "/api/v1/history/clear", {}, b""
            )
            self.assertEqual(clear_status, 409)
            self.assertIn("写入闸门", json.loads(clear_body)["reason"])
            self.assertIsNotNone(store.find_task(finished.id))
            self.assertEqual(getattr(store.find_task(finished.id), "archived_at", 0) or 0, 0)

    def test_closed_write_gate_rejects_settings_and_quality_posts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            before = store.get_default_strm_mode()
            app = WebApp(store, task_engine_enabled=False)
            settings_status, _headers, settings_body = app.handle_request(
                "POST",
                "/api/v1/settings/strm-mode",
                {"Content-Type": "application/json"},
                b'{"mode":"direct"}',
            )
            quality_status, _headers, quality_body = app.handle_request(
                "POST", "/api/v1/quality/run", {}, b""
            )
            html_quality_status, _headers, _body = app.handle_request(
                "POST", "/quality/settings/reset", {}, b""
            )

            self.assertEqual(settings_status, 409)
            self.assertIn("写入闸门", json.loads(settings_body)["reason"])
            self.assertEqual(store.get_default_strm_mode(), before)
            self.assertEqual(quality_status, 409)
            self.assertIn("写入闸门", json.loads(quality_body)["reason"])
            self.assertEqual(html_quality_status, 409)

    def test_legacy_engine_delete_does_not_recheck_or_mutate_after_missing_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("legacy-race", "", "https://115cdn.com/s/legacy-race")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            persisted = store.find_task(task.id)
            original_find_task = store.find_task
            store.find_task = Mock(side_effect=[None, persisted])
            app = WebApp(store, task_engine_enabled=False)

            status, _headers, body = app.handle_request(
                "DELETE", f"/api/v1/tasks/{task.id}", {}, b""
            )

            self.assertEqual(status, 404)
            self.assertEqual(json.loads(body)["message"], "任务不存在或已过期")
            self.assertEqual(store.find_task.call_count, 1)
            self.assertIsNotNone(original_find_task(task.id))

    def test_terminate_api_is_idempotent_for_claimed_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("api-terminate", "", "https://115cdn.com/s/api-terminate")
            store.enqueue_task(task.id, TaskStage.ORGANIZING, next_run_at=0)
            store.claim_next_runnable("worker", now=1)
            app = WebApp(store)

            first_status, _headers, first_body = app.handle_request(
                "POST", f"/api/v1/tasks/{task.id}/actions/terminate", {}, b""
            )
            second_status, _headers, second_body = app.handle_request(
                "POST", f"/api/v1/tasks/{task.id}/actions/terminate", {}, b""
            )

            self.assertEqual(first_status, 200)
            self.assertEqual(second_status, 200)
            self.assertTrue(json.loads(first_body)["termination_requested"])
            self.assertTrue(json.loads(second_body)["termination_requested"])

    def test_delete_task_api_rejects_active_and_deletes_terminal_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("api-delete", "", "https://115cdn.com/s/api-delete")
            app = WebApp(store)

            conflict_status, _headers, conflict_body = app.handle_request(
                "DELETE", f"/api/v1/tasks/{task.id}", {}, b""
            )
            store.request_task_termination(task.id, "Web", now=1)
            deleted_status, _headers, deleted_body = app.handle_request(
                "DELETE", f"/api/v1/tasks/{task.id}", {}, b""
            )
            missing_status, _headers, missing_body = app.handle_request(
                "DELETE", f"/api/v1/tasks/{task.id}", {}, b""
            )

            self.assertEqual(conflict_status, 409)
            self.assertEqual(json.loads(conflict_body)["error"], "delete_not_allowed")
            self.assertEqual(json.loads(conflict_body)["reason"], "任务尚未结束，无法删除")
            self.assertEqual(deleted_status, 200)
            self.assertEqual(json.loads(deleted_body)["deleted"], task.id)
            self.assertEqual(missing_status, 404)
            self.assertEqual(json.loads(missing_body)["error"], "task_not_found")
            self.assertEqual(json.loads(missing_body)["message"], "任务不存在或已过期")

    def test_terminate_api_rejects_finished_task_and_reports_missing_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("terminate-finished", "", "https://115cdn.com/s/terminate-finished")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            app = WebApp(store)

            conflict_status, _headers, conflict_body = app.handle_request(
                "POST", f"/api/v1/tasks/{task.id}/actions/terminate", {}, b""
            )
            missing_status, _headers, missing_body = app.handle_request(
                "POST", "/api/v1/tasks/999/actions/terminate", {}, b""
            )

            self.assertEqual(conflict_status, 409)
            self.assertEqual(json.loads(conflict_body)["error"], "action_not_allowed")
            self.assertEqual(json.loads(conflict_body)["reason"], "任务已经结束，无需终止")
            self.assertEqual(missing_status, 404)
            self.assertEqual(json.loads(missing_body)["error"], "task_not_found")
            self.assertEqual(json.loads(missing_body)["message"], "任务不存在或已过期")

    def test_body_limit_rejects_oversized_direct_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"), web_token="")

            accepted_status, _headers, _body = app.handle_request("POST", "/history/clear", {}, b"x" * 65536)
            rejected_status, _headers, _body = app.handle_request("POST", "/history/clear", {}, b"x" * 65537)

        self.assertEqual(accepted_status, 303)
        self.assertEqual(rejected_status, 413)

    def test_background_job_status_api_exposes_only_latest_safe_fields(self):
        snapshots = (
            BackgroundJobSnapshot("quality:run", "old quality", "succeeded", 1, 2, 3, ""),
            BackgroundJobSnapshot("quality:run", "latest quality", "failed", 4, 5, 6, "Authorization: Bearer api-secret"),
            BackgroundJobSnapshot("hdhive:run", "old HDHive", "succeeded", 7, 8, 9, ""),
            BackgroundJobSnapshot("hdhive:item:7", "latest HDHive", "failed", 10, 11, 12, "X-API-Key: hdhive-secret"),
        )

        class SnapshotSource:
            def list_snapshots(self):
                return snapshots

        with tempfile.TemporaryDirectory() as tmp:
            quality = api_quality(TaskStore(Path(tmp) / "tasks.db"), background_jobs=SnapshotSource())
        hdhive = serialize_hdhive(SimpleNamespace(list=lambda: []), background_jobs=SnapshotSource())

        for payload, description in ((quality["background_job"], "latest quality"), (hdhive["background_job"], "latest HDHive")):
            self.assertEqual(payload["description"], description)
            self.assertEqual(set(payload), {"description", "state", "started_at", "finished_at", "error"})
            self.assertNotIn("secret", json.dumps(payload))
        self.assertNotIn("background_jobs", hdhive)

    def test_background_job_status_prefers_newest_submission_over_old_completion(self):
        snapshots = (
            BackgroundJobSnapshot("hdhive:run", "old completed", "succeeded", 10, 11, 1000, ""),
            BackgroundJobSnapshot("hdhive:item:7", "newly queued", "queued", 20, None, None, ""),
        )

        class SnapshotSource:
            def list_snapshots(self):
                return snapshots

        payload = serialize_hdhive(SimpleNamespace(list=lambda: []), background_jobs=SnapshotSource())

        self.assertEqual(payload["background_job"]["description"], "newly queued")
        self.assertEqual(payload["background_job"]["state"], "queued")

    def test_serialize_hdhive_includes_check_diagnosis(self):
        subscription = HdhiveSubscription(
            id=1,
            chat_id="1",
            source_type="tmdb_tv",
            source_value="1416",
            source_url="",
            title="剧集",
            tmdb_id="1416",
            media_type="tv",
            pan_type="115",
            status="active",
            last_checked_at=0,
            last_error="",
            created_at=0,
            updated_at=0,
            last_summary_json=json.dumps(
                {"discovered": 1, "enqueued": 0, "emby_skip_unavailable": True, "unparsed": 0},
                ensure_ascii=False,
            ),
        )
        item = HdhiveSubscriptionItem(
            id=9,
            subscription_id=1,
            episode_key="s01e01",
            resource_slug="slug",
            title="资源",
            validate_status="valid",
            resolution_score=1080,
            unlock_points=0,
            status="discovered",
            task_id=None,
            last_error="",
            unlock_points_spent=None,
            unlock_points_source="",
            unlocked_at=None,
            created_at=0,
            updated_at=0,
        )
        service = SimpleNamespace(
            list=lambda: [subscription],
            store=SimpleNamespace(list_items=lambda _subscription_id: [item]),
            proxy=None,
        )

        payload = serialize_hdhive(service)

        self.assertEqual(payload["subscriptions"][0]["diagnosis"]["conclusion"], "未入队：Emby 查询失败，已停止自动解锁")
        self.assertNotIn("unlocked_url", payload["subscriptions"][0]["items"][0])

    def _quality_service(self, tmp, store):
        root = Path(tmp) / "library"
        config = Config(
            tg_bot_token="token",
            tg_allowed_chat_id="chat",
            cms_base_url="http://cms",
            cms_username="user",
            cms_password="pass",
            database_path=str(Path(tmp) / "tasks.db"),
            quality_auto_enabled=False,
        )
        return QualityAutomation(store, config, allowed_roots=[root]), root

    def test_quality_api_exposes_rule_state_and_aggregates(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            destination = root / "direct"
            destination.mkdir(parents=True)
            (destination / "movie.strm").write_text("https://cms/d/movie.mkv", encoding="utf-8")
            task = store.upsert_task("quality-api", "", "https://115cdn.com/s/quality-api")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                title="质量 API 任务",
                metadata_patch={
                    "dest_path": str(destination),
                    "own_share_code": "own",
                    "own_share_receive_code": "1212",
                    "organized_folder": {"file_name": "Q-质量 API 任务-2026-[tmdb=123]"},
                },
            )
            app = WebApp(store, quality_automation=quality)

            status, _headers, body = app.handle_request("GET", "/api/v1/quality", {}, b"")
            payload = json.loads(body)
            item = payload["items"][0]

            self.assertEqual(status, 200)
            self.assertEqual(item["code"], "direct_strm")
            self.assertEqual(item["task_id"], task.id)
            self.assertEqual(item["title"], "质量 API 任务")
            self.assertEqual(item["display_title"], "Q-质量 API 任务-2026-[tmdb=123]")
            self.assertEqual(item["rule_id"], "strm_mode_mismatch")
            self.assertIn("execute", item["available_actions"])
            self.assertIn("snooze", item["available_actions"])
            self.assertIn("strm_mode_mismatch", payload["rule_counts"])
            self.assertIn("automation", payload)
            self.assertNotIn(str(destination), body.decode())
            self.assertIn("movie.strm", item["detail"])

    def test_quality_runs_api_exposes_history_and_trend(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            now = time.time()
            store.record_quality_run(
                "run-1",
                "day1",
                "succeeded",
                now - 86400,
                now,
                scanned_count=10,
                issue_count=2,
                rule_counts={"unsafe_path": 1},
            )
            app = WebApp(store)

            status, _headers, body = app.handle_request("GET", "/api/v1/quality/runs", {}, b"")
            payload = json.loads(body)

            self.assertEqual(status, 200)
            self.assertEqual(len(payload["items"]), 1)
            self.assertEqual(payload["items"][0]["run_id"], "run-1")
            self.assertEqual(payload["items"][0]["rule_counts"], {"unsafe_path": 1})
            self.assertEqual(payload["trend"][0]["run_date"], "day1")
            self.assertEqual(payload["trend"][0]["scanned_count"], 10)

    def test_cms_version_api_reports_and_triggers_check(self):
        class FakeChecker:
            def __init__(self):
                self.calls = 0

            def status(self):
                return {
                    "enabled": True,
                    "current_version": "1.0.0",
                    "update_ready": False,
                    "image": "",
                    "container": "cms",
                    "pull_result": "",
                    "message": "",
                }

            def check(self):
                self.calls += 1
                return {
                    **self.status(),
                    "current_version": "1.1.0",
                    "update_ready": True,
                }

        with tempfile.TemporaryDirectory() as tmp:
            checker = FakeChecker()
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, cms_version_checker=checker)

            status, _headers, body = app.handle_request("GET", "/api/v1/cms/version", {}, b"")
            payload = json.loads(body)
            check_status, _check_headers, check_body = app.handle_request(
                "POST",
                "/api/v1/cms/version/check",
                {},
                b"",
            )
            check_payload = json.loads(check_body)

            self.assertEqual(status, 200)
            self.assertTrue(payload["enabled"])
            self.assertEqual(payload["current_version"], "1.0.0")
            self.assertEqual(check_status, 200)
            self.assertTrue(check_payload["update_ready"])
            self.assertEqual(checker.calls, 1)

    def test_cms_version_settings_api_read_write_reset(self):
        from app.cms_updater import CmsVersionChecker

        class FakeCmsVersion:
            def get_version(self):
                return "1.0.0"

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            checker = CmsVersionChecker(store, FakeCmsVersion(), enabled=True)
            app = WebApp(store, cms_version_checker=checker)

            get_status, _get_headers, get_body = app.handle_request(
                "GET",
                "/api/v1/settings/cms-version",
                {},
                b"",
            )
            get_payload = json.loads(get_body)
            post_status, _post_headers, post_body = app.handle_request(
                "POST",
                "/api/v1/settings/cms-version",
                {"Content-Type": "application/json"},
                json.dumps({"enabled": True, "interval_seconds": 86400, "image": "cms:latest"}).encode(),
            )
            post_payload = json.loads(post_body)
            reset_status, _reset_headers, reset_body = app.handle_request(
                "POST",
                "/api/v1/settings/cms-version/reset",
                {},
                b"",
            )
            reset_payload = json.loads(reset_body)

            self.assertEqual(get_status, 200)
            self.assertTrue(get_payload["enabled"])
            self.assertEqual(get_payload["interval_seconds"], 3600)
            self.assertEqual(post_status, 200)
            self.assertEqual(post_payload["interval_seconds"], 86400)
            self.assertEqual(post_payload["image"], "cms:latest")
            self.assertEqual(reset_status, 200)
            self.assertEqual(reset_payload["interval_seconds"], 3600)

    def test_cms_version_settings_respects_disable_choice(self):
        from app.cms_updater import CmsVersionChecker

        class FakeCmsVersion:
            def get_version(self):
                return "1.0.0"

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            checker = CmsVersionChecker(store, FakeCmsVersion())
            app = WebApp(store, cms_version_checker=checker)

            post_status, _post_headers, post_body = app.handle_request(
                "POST",
                "/api/v1/settings/cms-version",
                {"Content-Type": "application/json"},
                json.dumps({"enabled": False, "interval_seconds": 86400}).encode(),
            )
            post_payload = json.loads(post_body)
            get_status, _get_headers, get_body = app.handle_request(
                "GET",
                "/api/v1/settings/cms-version",
                {},
                b"",
            )
            get_payload = json.loads(get_body)
            check_status, _check_headers, check_body = app.handle_request(
                "POST",
                "/api/v1/cms/version/check",
                {},
                b"",
            )
            check_payload = json.loads(check_body)

            self.assertEqual(post_status, 200)
            self.assertFalse(post_payload["enabled"])
            self.assertEqual(get_status, 200)
            self.assertFalse(get_payload["enabled"])
            self.assertEqual(check_status, 200)
            self.assertFalse(check_payload["enabled"])

    def test_quality_run_api_deduplicates_duplicate_clicks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            coordinator = BackgroundJobCoordinator()
            started = threading.Event()
            release = threading.Event()

            class BlockingQuality:
                def run_now(self):
                    started.set()
                    release.wait(1)

            app = WebApp(store, quality_automation=BlockingQuality(), background_jobs=coordinator)
            try:
                first_status, _headers, first_body = app.handle_request("POST", "/api/v1/quality/run", {}, b"")
                self.assertTrue(started.wait(1))
                duplicates = [app.handle_request("POST", "/api/v1/quality/run", {}, b"") for _ in range(19)]

                self.assertEqual(first_status, 202)
                self.assertEqual(json.loads(first_body)["job"]["outcome"], "accepted")
                self.assertTrue(all(status == 409 for status, _headers, _body in duplicates))
                self.assertTrue(all(json.loads(body)["job"]["outcome"] == "already_running" for _status, _headers, body in duplicates))
            finally:
                release.set()
                coordinator.shutdown(wait=True)

    def test_quality_action_api_validates_rule_and_returns_conflict_without_external_clients(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            destination = root / "direct"
            destination.mkdir(parents=True)
            (destination / "movie.strm").write_text("https://cms/d/movie.mkv", encoding="utf-8")
            task = store.upsert_task("quality-action", "", "https://115cdn.com/s/quality-action")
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
            app = WebApp(store, quality_automation=quality)
            _, _, quality_body = app.handle_request("GET", "/api/v1/quality", {}, b"")
            item = json.loads(quality_body)["items"][0]
            request = json.dumps(
                {
                    "task_id": task.id,
                    "rule_id": item["rule_id"],
                    "rule_version": item["rule_version"],
                    "action": "execute",
                    "actor": "tester",
                }
            ).encode()

            first_status, _, first_body = app.handle_request(
                "POST", "/api/v1/quality/action/execute", {"Content-Type": "application/json"}, request
            )
            second_status, _, second_body = app.handle_request(
                "POST", "/api/v1/quality/action/execute", {"Content-Type": "application/json"}, request
            )
            bad_status, _, bad_body = app.handle_request(
                "POST",
                "/api/v1/quality/action/execute",
                {"Content-Type": "application/json"},
                json.dumps({**json.loads(request), "rule_id": "wrong"}).encode(),
            )

            self.assertEqual(first_status, 200)
            self.assertEqual(json.loads(first_body)["action"], "execute")
            self.assertEqual(second_status, 409)
            self.assertEqual(json.loads(second_body)["error"], "quality_action_conflict")
            self.assertEqual(bad_status, 409)
            self.assertEqual(json.loads(bad_body)["error"], "quality_rule_mismatch")

    def test_missing_quality_destination_exposes_reprocess_not_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            task = store.upsert_task("quality-missing", "", "https://115cdn.com/s/quality-missing")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                metadata_patch={"dest_path": str(root / "missing"), "own_share_code": "own"},
            )
            app = WebApp(store, quality_automation=quality)
            _, _, body = app.handle_request("GET", "/api/v1/quality", {}, b"")
            item = json.loads(body)["items"][0]

            self.assertIn("reprocess", item["available_actions"])
            self.assertNotIn("restore", item["available_actions"])
            status, _, body = app.handle_request(
                "POST", "/api/v1/quality/action/reprocess", {"Content-Type": "application/json"},
                json.dumps({"task_id": task.id, "rule_id": item["rule_id"], "rule_version": item["rule_version"]}).encode(),
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["action"], "reprocess")
            self.assertTrue(store.find_task(task.id).metadata["quality_repair_queued"])

    def test_quality_api_orphan_issue_is_view_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            with patch(
                "app.web_api.scan_task_quality",
                return_value=[QualityIssue("missing_dest", "missing", "/private/path", 999, "孤立问题")],
            ):
                payload = __import__("app.web_api", fromlist=["api_quality"]).api_quality(store)

            item = payload["items"][0]
            self.assertEqual(item["manual_status"], "manual_required")
            self.assertEqual(item["available_actions"], ["view"])
            self.assertEqual(payload["manual_count"], 1)
            self.assertNotIn("/private/path", json.dumps(payload, ensure_ascii=False))
            self.assertIn("本地路径已隐藏", item["detail"])

    def test_quality_action_api_supports_ignore_and_resume_and_rejects_invalid_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            task = store.upsert_task("quality-ignore", "", "https://115cdn.com/s/quality-ignore")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                metadata_patch={"dest_path": str(root / "missing"), "own_share_code": "own"},
            )
            app = WebApp(store, quality_automation=quality)
            _, _, body = app.handle_request("GET", "/api/v1/quality", {}, b"")
            item = json.loads(body)["items"][0]
            base = {
                "task_id": task.id,
                "rule_id": item["rule_id"],
                "rule_version": item["rule_version"],
            }
            snoozed_status, _, snoozed_body = app.handle_request(
                "POST",
                "/api/v1/quality/action/snooze",
                {"Content-Type": "application/json"},
                json.dumps({**base, "action": "snooze", "until": time.time() + 3600}).encode(),
            )
            resumed_status, _, resumed_body = app.handle_request(
                "POST",
                "/api/v1/quality/action/resume",
                {"Content-Type": "application/json"},
                json.dumps({**base, "action": "resume"}).encode(),
            )
            ignored_status, _, ignored_body = app.handle_request(
                "POST",
                "/api/v1/quality/action/ignore",
                {"Content-Type": "application/json"},
                json.dumps({**base, "action": "ignore"}).encode(),
            )
            resumed_again_status, _, resumed_again_body = app.handle_request(
                "POST",
                "/api/v1/quality/action/resume",
                {"Content-Type": "application/json"},
                json.dumps({**base, "action": "resume"}).encode(),
            )
            invalid_status, _, invalid_body = app.handle_request(
                "POST",
                "/api/v1/quality/action/ignore",
                {"Content-Type": "application/json"},
                json.dumps({**base, "action": "execute"}).encode(),
            )

            self.assertEqual(snoozed_status, 200)
            self.assertEqual(json.loads(snoozed_body)["status"], "snoozed")
            self.assertEqual(resumed_status, 200)
            self.assertEqual(json.loads(resumed_body)["status"], "resumed")
            self.assertEqual(ignored_status, 200)
            self.assertEqual(json.loads(ignored_body)["status"], "ignored")
            self.assertEqual(resumed_again_status, 200)
            self.assertEqual(json.loads(resumed_again_body)["status"], "resumed")
            self.assertEqual(invalid_status, 409)
            self.assertEqual(json.loads(invalid_body)["error"], "quality_action_not_allowed")

    def test_quality_cleanup_endpoints_require_enabled_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            app = WebApp(store, quality_automation=quality)

            dry_status, _, dry_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/dry-run",
                {"Content-Type": "application/json"},
                b'{"task_id": 1}',
            )
            run_status, _, run_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/run",
                {"Content-Type": "application/json"},
                b'{"task_id": 1, "paths": ["/tmp/x.strm"]}',
            )

            self.assertEqual(dry_status, 409)
            self.assertEqual(json.loads(dry_body)["error"], "quality_strm_cleanup_disabled")
            self.assertEqual(run_status, 409)
            self.assertEqual(json.loads(run_body)["error"], "quality_strm_cleanup_disabled")

    def test_quality_cleanup_dry_run_and_run_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            quality.strm_cleanup_enabled = True
            quality.share_inspector = Mock(return_value={"share_state": "6"})
            destination = root / "episode"
            destination.mkdir(parents=True)
            (destination / "dead.strm").write_text("https://cms/s/deadC_1212_x.mkv", encoding="utf-8")
            task = store.upsert_task("cleanup-api", "", "https://115cdn.com/s/cleanup-api")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                metadata_patch={"dest_path": str(destination), "own_share_code": "ownA"},
            )
            app = WebApp(store, quality_automation=quality)
            dead_path = str((destination / "dead.strm").resolve())

            dry_status, _, dry_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/dry-run",
                {"Content-Type": "application/json"},
                json.dumps({"task_id": task.id}).encode(),
            )
            dry_payload = json.loads(dry_body)
            self.assertEqual(dry_status, 200)
            self.assertEqual(len(dry_payload["candidates"]), 1)
            self.assertEqual(dry_payload["candidates"][0]["path"], dead_path)
            self.assertTrue((destination / "dead.strm").exists())

            run_status, _, run_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/run",
                {"Content-Type": "application/json"},
                json.dumps({"task_id": task.id, "paths": [dead_path]}).encode(),
            )
            run_payload = json.loads(run_body)
            self.assertEqual(run_status, 200)
            self.assertEqual(len(run_payload["removed"]), 1)
            self.assertFalse((destination / "dead.strm").exists())

            bad_status, _, bad_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/dry-run",
                {"Content-Type": "application/json"},
                b'{"task_id": "not-a-number"}',
            )
            self.assertEqual(bad_status, 400)
            self.assertEqual(json.loads(bad_body)["error"], "invalid_task_id")

    def test_quality_cleanup_check_shares_and_allow_alive_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            quality, root = self._quality_service(tmp, store)
            quality.strm_cleanup_enabled = True

            def fake_inspector(code, receive_code):
                return {"share_state": "1", "have_vio_file": False}

            quality.share_inspector = fake_inspector
            destination = root / "episode"
            destination.mkdir(parents=True)
            (destination / "dead.strm").write_text("https://cms/s/deadC_1212_x.mkv", encoding="utf-8")
            task = store.upsert_task("cleanup-params", "", "https://115cdn.com/s/cleanup-params")
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                metadata_patch={"dest_path": str(destination), "own_share_code": "ownA"},
            )
            app = WebApp(store, quality_automation=quality)
            dead_path = str((destination / "dead.strm").resolve())

            dry_status, _, dry_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/dry-run",
                {"Content-Type": "application/json"},
                json.dumps({"task_id": task.id, "check_shares": True}).encode(),
            )
            dry_payload = json.loads(dry_body)
            self.assertEqual(dry_status, 200)
            self.assertEqual(dry_payload["candidates"][0]["share_state"], "valid")

            for flag in (False, "false"):
                with self.subTest(allow_alive=flag):
                    run_status, _, run_body = app.handle_request(
                        "POST", "/api/v1/quality/cleanup/run", {"Content-Type": "application/json"},
                        json.dumps({"task_id": task.id, "paths": [dead_path], "allow_alive": flag}).encode(),
                    )
                    self.assertEqual(run_status, 200)
                    self.assertEqual(json.loads(run_body)["skipped"][0]["reason"], "share_still_alive")
                    self.assertTrue((destination / "dead.strm").exists())
            invalid_status, _, _ = app.handle_request(
                "POST", "/api/v1/quality/cleanup/run", {"Content-Type": "application/json"},
                json.dumps({"task_id": task.id, "paths": [dead_path], "allow_alive": "maybe"}).encode(),
            )
            self.assertEqual(invalid_status, 400)
            self.assertTrue((destination / "dead.strm").exists())

            allowed_status, _, allowed_body = app.handle_request(
                "POST",
                "/api/v1/quality/cleanup/run",
                {"Content-Type": "application/json"},
                json.dumps({"task_id": task.id, "paths": [dead_path], "allow_alive": True}).encode(),
            )
            allowed_payload = json.loads(allowed_body)
            self.assertEqual(allowed_status, 200)
            self.assertEqual(len(allowed_payload["removed"]), 1)

    def test_health_api_exposes_runner_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            store.set_runtime_state("task_runner", "error", updated_at=100.0)

            payload = serialize_health(store, enabled=True, now=100.0)

        self.assertEqual(payload["runner_state"], "error")

    def test_hdhive_sensitive_url_and_error_variants_are_redacted(self):
        for key in (
            "share_password",
            "share_pwd",
            "refresh_token",
            "hdhive_token",
            "api_key",
            "auth_token",
            "bearer_token",
            "session_token",
            "csrf_token",
            "p115_cookie",
        ):
            with self.subTest(key=key):
                self.assertNotIn("variant-secret", _safe_url(f"https://hdhive.test/tv/x?{key}=variant-secret"))
                self.assertNotIn("variant-secret", _safe_error(f"{key}=variant-secret"))
        self.assertNotIn("user-secret", _safe_url("https://user:user-secret@hdhive.test/tv/x"))

    def test_api_recursively_redacts_sensitive_url_query_suffixes(self):
        _status, _headers, body = api_response(
            {
                "nested": {
                    "callback_url": (
                        "https://example.test/callback?"
                        "web_token=web-secret&emby_api_key=emby-secret&"
                        "own_share_receive_code=share-secret"
                    )
                }
            }
        )

        encoded = body.decode("utf-8")
        self.assertNotIn("web-secret", encoded)
        self.assertNotIn("emby-secret", encoded)
        self.assertNotIn("share-secret", encoded)

    def test_health_api_reports_last_database_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            store.set_runtime_state(
                "backup_last_result",
                json.dumps({"status": "partial", "files": ["/data/backups/tasks.db"], "error": "missing source"}),
            )

            payload = serialize_health(store, enabled=True, now=100.0)

        self.assertEqual(payload["backup"]["status"], "partial")
        self.assertEqual(payload["backup"]["error"], "missing source")

    def test_hdhive_filter_api_returns_safe_subscription_summary_and_skip_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_store = TaskStore(Path(tmp) / "tasks.db")
            subscription_store = HdhiveSubscriptionStore(Path(tmp) / "hdhive.db")
            subscription = subscription_store.create_subscription(
                "464100862",
                "tmdb_tv",
                "1416",
                "剧集",
                "1416",
                source_url="https://hdhive.com/tv/secret-page",
            )
            item = subscription_store.upsert_item(subscription.id, "S01E01", "resource-1", "valid", 1080, 8)
            subscription_store.mark_item_skipped(item.id, "filtered", "不在过滤范围")
            subscription_store.record_check(subscription.id, "password=subscription-secret token=subscription-token")
            error_item = subscription_store.upsert_item(subscription.id, "S01E02", "resource-2", "valid", 1080, 8)
            subscription_store.mark_item_failed(error_item.id, "password=item-secret token=item-token")
            unlocked_item = subscription_store.upsert_item(subscription.id, "S01E03", "resource-3", "valid", 1080, 8)
            subscription_store.mark_item_unlocked(
                unlocked_item.id,
                "https://115cdn.com/s/api-secret?password=api-password",
                8,
                "actual",
                1700000000,
            )

            class Service:
                store = subscription_store

                def list(self):
                    return self.store.list_subscriptions()

                def set_episode_filter(self, subscription_id, value):
                    parse_episode_filter(value)
                    return self.store.update_episode_filter(subscription_id, value)

            app = WebApp(task_store, hdhive_service=Service())
            status, _headers, body = app.handle_request(
                "POST",
                f"/api/v1/hdhive/subscriptions/{subscription.id}/episode-filter",
                {"Content-Type": "application/json"},
                b'{"episode_filter":"S02"}',
            )
            payload = json.loads(body)

        self.assertEqual(status, 200)
        row = payload["subscription"]
        self.assertEqual(row["episode_filter"], "S02")
        self.assertIn("last_summary_json", row)
        self.assertFalse(row["completed"])
        self.assertEqual(row["items"][0]["skip_reason"], "不在过滤范围")
        self.assertNotIn("source_url", row)
        self.assertNotIn("subscription-secret", json.dumps(row, ensure_ascii=False))
        self.assertNotIn("item-secret", json.dumps(row, ensure_ascii=False))
        self.assertNotIn("api-secret", json.dumps(row, ensure_ascii=False))
        self.assertTrue(all("unlocked_url" not in item for item in row["items"]))
        self.assertIn("password=***", row["last_error"])

    def test_hdhive_filter_api_rejects_invalid_filter_without_changing_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_store = TaskStore(Path(tmp) / "tasks.db")
            subscription_store = HdhiveSubscriptionStore(Path(tmp) / "hdhive.db")
            subscription = subscription_store.create_subscription("464100862", "tmdb_tv", "1416", "剧集", "1416")

            class Service:
                store = subscription_store

                def list(self):
                    return self.store.list_subscriptions()

                def set_episode_filter(self, subscription_id, value):
                    parse_episode_filter(value)
                    return self.store.update_episode_filter(subscription_id, value)

            app = WebApp(task_store, hdhive_service=Service())
            status, _headers, body = app.handle_request(
                "POST",
                f"/api/v1/hdhive/subscriptions/{subscription.id}/episode-filter",
                {"Content-Type": "application/json"},
                b'{"episode_filter":"S01E"}',
            )
            current = subscription_store.get_subscription(subscription.id)

        self.assertEqual(status, 400)
        self.assertEqual(current.episode_filter, "")
        self.assertIn("episode", json.loads(body)["error"])

    def test_hdhive_upgrade_mode_api_toggles_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_store = TaskStore(Path(tmp) / "tasks.db")
            subscription_store = HdhiveSubscriptionStore(Path(tmp) / "hdhive.db")
            subscription = subscription_store.create_subscription("464100862", "tmdb_tv", "1416", "剧集", "1416")

            class Service:
                store = subscription_store

                def list(self):
                    return self.store.list_subscriptions()

                def set_upgrade_mode(self, subscription_id, enabled):
                    return self.store.update_upgrade_mode(subscription_id, enabled)

            app = WebApp(task_store, hdhive_service=Service())
            on_status, _h, on_body = app.handle_request(
                "POST",
                f"/api/v1/hdhive/subscriptions/{subscription.id}/upgrade-mode",
                {"Content-Type": "application/json"},
                b'{"enabled":true}',
            )
            row = json.loads(on_body)["subscription"]
            self.assertEqual(on_status, 200)
            self.assertTrue(row["upgrade_mode"])
            off_status, _h, off_body = app.handle_request(
                "POST",
                f"/api/v1/hdhive/subscriptions/{subscription.id}/upgrade-mode",
                {"Content-Type": "application/json"},
                b'{"enabled":false}',
            )
            self.assertEqual(off_status, 200)
            self.assertFalse(json.loads(off_body)["subscription"]["upgrade_mode"])

    def test_task_wash_api_lists_upgrade_candidates_and_unlocks(self):
        from types import SimpleNamespace as _NS

        class Service:
            def wash_candidates(self, current_quality, media_type, tmdb_id, pan_type="115"):
                assert media_type == "tv" and tmdb_id == "94997"
                return [
                    {
                        "slug": "better",
                        "title": "Show.2160p.REMUX.mkv",
                        "pan_type": "115",
                        "size": "10GB",
                        "unlock_points": 5,
                        "is_unlocked": False,
                        "quality": {"resolution": "2160p", "resolution_score": 2160, "source": "remux", "source_rank": 5, "label": "2160P · REMUX"},
                        "is_upgrade": True,
                        "upgrade_eligible": True,
                    }
                ]

            def wash_unlock(self, *, slug, media_type, tmdb_id, current_quality, chat_id, confirmed=False):
                assert slug == "better" and confirmed is True
                return {"enqueued": True, "task_id": 999, "quality": {"label": "2160P · REMUX"}, "already_owned": False}

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("washme", "", "https://115cdn.com/s/washme")
            store.patch_metadata(task.id, {"tmdb_id": "94997", "recognition": {"type": "tv"}, "own_share_file_name": "Show.S03E03.1080p.WEB-DL.mkv"})
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            app = WebApp(store, hdhive_service=Service())

            list_status, _h, list_body = app.handle_request("GET", f"/api/v1/tasks/{task.id}/wash", {}, b"")
            payload = json.loads(list_body)
            self.assertEqual(list_status, 200)
            self.assertEqual(payload["current"]["resolution"], "1080p")
            self.assertEqual(payload["candidates"][0]["slug"], "better")

            post_status, _h, post_body = app.handle_request(
                "POST",
                f"/api/v1/tasks/{task.id}/wash",
                {"Content-Type": "application/json"},
                b'{"slug":"better","confirmed":true}',
            )
            result = json.loads(post_body)["wash"]
            self.assertEqual(post_status, 200)
            self.assertTrue(result["enqueued"])
            self.assertEqual(result["task_id"], 999)

    def test_task_wash_api_rejects_non_succeeded_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("running", "94997", "https://115cdn.com/s/running")
            app = WebApp(store, hdhive_service=object())

            status, _h, body = app.handle_request("GET", f"/api/v1/tasks/{task.id}/wash", {}, b"")
            payload = json.loads(body)
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"], "wash_unavailable")

    def test_task_wash_api_unavailable_without_hdhive(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("wash", "94997", "https://115cdn.com/s/wash")
            store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done")
            app = WebApp(store, hdhive_service=None)

            status, _h, body = app.handle_request("GET", f"/api/v1/tasks/{task.id}/wash", {}, b"")
            payload = json.loads(body)
            self.assertEqual(status, 400)
            self.assertIn("HDHive", payload["message"])

    def test_task_quality_badge_in_api_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("badge", "", "https://115cdn.com/s/badge")
            store.patch_metadata(task.id, {"own_share_file_name": "Show.S01E01.2160p.WEB-DL.mkv"})
            app = WebApp(store)

            status, _h, body = app.handle_request("GET", f"/api/v1/tasks/{task.id}", {}, b"")

        self.assertEqual(status, 200)
        detail = json.loads(body)
        task_row = detail.get("task") or detail
        quality = task_row.get("quality")
        self.assertIsNotNone(quality)
        self.assertEqual(quality["resolution"], "2160p")
        self.assertEqual(quality["source"], "web-dl")
    def test_task_api_redacts_share_password_and_returns_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task(
                "abc",
                "secret",
                "https://115cdn.com/s/abc?password=secret&foo=bar",
                strm_mode="direct",
            )
            store.record_event(task.id, TaskStage.RECEIVED, TaskStatus.RUNNING, "已接收")
            app = WebApp(store)

            status, headers, body = app.handle_request("GET", f"/api/v1/tasks/{task.id}", {}, b"")
            payload = json.loads(body)

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(payload["strm_mode"], "direct")
        self.assertIn("password=***", payload["safe_url"])
        self.assertNotIn("secret", payload["safe_url"])
        self.assertEqual(payload["events"][0]["message"], "已接收")

    def test_task_mode_can_change_before_strm_stage_but_not_after_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("abc", "", "https://115cdn.com/s/abc", strm_mode="shared")
            app = WebApp(store)

            status, _headers, _body = app.handle_request(
                "POST", f"/api/v1/tasks/{task.id}/strm-mode", {"Content-Type": "application/json"}, b'{"mode":"direct"}'
            )
            changed = store.find_task(task.id)
            store.record_event(task.id, TaskStage.STRM_READY, TaskStatus.RUNNING, "locked")
            locked_status, _headers, locked_body = app.handle_request(
                "POST", f"/api/v1/tasks/{task.id}/strm-mode", {}, b"mode=shared"
            )

        self.assertEqual(status, 200)
        self.assertEqual(changed.metadata["strm_mode"], "direct")
        self.assertEqual(locked_status, 409)
        self.assertEqual(json.loads(locked_body)["code"], "strm_mode_locked")

    def test_default_mode_api_and_missing_frontend_are_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store, frontend_dist_path=Path(tmp) / "missing")
            status, _headers, body = app.handle_request(
                "POST", "/api/v1/settings/strm-mode", {"Content-Type": "application/json"}, b'{"mode":"direct"}'
            )
            frontend_status, _headers, frontend_body = app.handle_request("GET", "/app/", {}, b"")
            self.assertEqual(store.get_default_strm_mode(), "direct")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["strm_default_mode"], "direct")
        self.assertEqual(frontend_status, 404)
        self.assertIn(b"Frontend asset not found", frontend_body)

    def test_settings_api_exposes_three_strm_modes_and_program_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(store)

            status, _headers, body = app.handle_request("GET", "/api/v1/settings", {}, b"")
            payload = json.loads(body)

        self.assertEqual(status, 200)
        self.assertEqual(payload["app_name"], "cms-tg-ingest")
        self.assertRegex(payload["version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual(
            [item["value"] for item in payload["strm_modes"]],
            ["shared", "direct", "source_shared"],
        )

    def test_self_share_review_api_supports_ten_minutes_off_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(
                store,
                self_share_config=SimpleNamespace(
                    review_grace_seconds=86400,
                    review_checkpoints_seconds=(600, 3600, 21600, 86400),
                ),
            )
            waiting = store.upsert_task("review-wait", "", "https://115cdn.com/s/review-wait")
            store.record_event(
                waiting.id,
                TaskStage.CLEANED,
                TaskStatus.RUNNING,
                "等待分享审核",
                metadata_patch={"share_review_status": "pending"},
                next_run_at=9999999999.0,
            )

            initial_status, _headers, initial_body = app.handle_request("GET", "/api/v1/settings", {}, b"")
            ten_status, _headers, ten_body = app.handle_request(
                "POST",
                "/api/v1/settings/self-share-review",
                {"Content-Type": "application/json"},
                b'{"mode":"ten_minutes"}',
            )
            woken_next_run_at = store.find_task(waiting.id).next_run_at
            off_status, _headers, off_body = app.handle_request(
                "POST",
                "/api/v1/settings/self-share-review",
                {"Content-Type": "application/json"},
                b'{"mode":"off"}',
            )
            env_status, _headers, env_body = app.handle_request(
                "POST",
                "/api/v1/settings/self-share-review",
                {"Content-Type": "application/json"},
                b'{"mode":"env"}',
            )

        initial = json.loads(initial_body)["self_share_review"]
        ten_minutes = json.loads(ten_body)["self_share_review"]
        off = json.loads(off_body)["self_share_review"]
        env = json.loads(env_body)["self_share_review"]
        self.assertEqual(initial_status, 200)
        self.assertEqual(initial["mode"], "env")
        self.assertEqual(initial["seconds"], 86400)
        self.assertEqual(ten_status, 200)
        self.assertEqual(ten_minutes, {"mode": "ten_minutes", "seconds": 600, "source": "web"})
        self.assertLess(woken_next_run_at, 9999999999.0)
        self.assertEqual(off_status, 200)
        self.assertEqual(off, {"mode": "off", "seconds": 0, "source": "web"})
        self.assertEqual(env_status, 200)
        self.assertEqual(env, {"mode": "env", "seconds": 86400, "source": "env"})

    def test_self_share_review_api_rejects_invalid_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            status, _headers, body = app.handle_request(
                "POST",
                "/api/v1/settings/self-share-review",
                {"Content-Type": "application/json"},
                b'{"mode":"invalid"}',
            )

        self.assertEqual(status, 400)
        self.assertIn("审核观察", json.loads(body)["error"])

    def test_emby_credentials_api_save_clear_and_hot_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            client = SimpleNamespace(base_url="http://env:8096", api_key="env-key-0000")
            app = WebApp(store, emby_client=client)

            initial_status, _headers, initial_body = app.handle_request("GET", "/api/v1/settings", {}, b"")
            save_status, _headers, save_body = app.handle_request(
                "POST",
                "/api/v1/settings/emby-credentials",
                {"Content-Type": "application/json"},
                b'{"base_url":"http://web:8096","api_key":"web-key-0000000"}',
            )
            saved_payload = json.loads(save_body)["emby_credentials"]
            self.assertEqual(client.base_url, "http://web:8096")
            self.assertEqual(client.api_key, "web-key-0000000")

            clear_status, _headers, clear_body = app.handle_request(
                "POST",
                "/api/v1/settings/emby-credentials",
                {"Content-Type": "application/json"},
                b'{"clear":true}',
            )

        initial = json.loads(initial_body)["emby_credentials"]
        cleared = json.loads(clear_body)["emby_credentials"]
        self.assertEqual(initial_status, 200)
        self.assertEqual(initial["source"], "env")
        self.assertEqual(initial["base_url"], "http://env:8096")
        self.assertEqual(initial["api_key"], "env-****0000")
        self.assertEqual(save_status, 200)
        self.assertEqual(saved_payload["source"], "web")
        self.assertEqual(saved_payload["base_url"], "http://web:8096")
        self.assertEqual(saved_payload["api_key"], "web-****0000")
        self.assertEqual(clear_status, 200)
        self.assertEqual(cleared["source"], "env")
        self.assertEqual(client.base_url, "http://env:8096")
        self.assertEqual(client.api_key, "env-key-0000")

    def test_emby_credentials_api_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            status, _headers, body = app.handle_request(
                "POST",
                "/api/v1/settings/emby-credentials",
                {"Content-Type": "application/json"},
                b'{"base_url":"not-a-url","api_key":""}',
            )
            short_status, _headers, short_body = app.handle_request(
                "POST",
                "/api/v1/settings/emby-credentials",
                {"Content-Type": "application/json"},
                b'{"api_key":"short"}',
            )

        self.assertEqual(status, 400)
        self.assertIn("http", json.loads(body)["error"])
        self.assertEqual(short_status, 400)
        self.assertIn("长度不足", json.loads(short_body)["error"])

    def test_tmdb_credentials_api_save_clear_and_hot_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            resolver = SimpleNamespace(api_key="env-tmdb-key-0000000000", bearer_token="")
            app = WebApp(store, tmdb_resolver=resolver)

            initial_status, _headers, initial_body = app.handle_request("GET", "/api/v1/settings", {}, b"")
            save_status, _headers, save_body = app.handle_request(
                "POST",
                "/api/v1/settings/tmdb-credentials",
                {"Content-Type": "application/json"},
                b'{"api_key":"web-tmdb-0000","bearer_token":"web-bearer-0000"}',
            )
            saved_payload = json.loads(save_body)["tmdb_credentials"]
            self.assertEqual(resolver.api_key, "web-tmdb-0000")
            self.assertEqual(resolver.bearer_token, "web-bearer-0000")

            clear_status, _headers, clear_body = app.handle_request(
                "POST",
                "/api/v1/settings/tmdb-credentials",
                {"Content-Type": "application/json"},
                b'{"clear":true}',
            )

        initial = json.loads(initial_body)["tmdb_credentials"]
        cleared = json.loads(clear_body)["tmdb_credentials"]
        self.assertEqual(initial_status, 200)
        self.assertEqual(initial["source"], "env")
        self.assertEqual(initial["api_key"], "env-****0000")
        self.assertEqual(save_status, 200)
        self.assertEqual(saved_payload["source"], "web")
        self.assertEqual(saved_payload["api_key"], "web-****0000")
        self.assertEqual(saved_payload["bearer_token"], "web-****0000")
        self.assertEqual(clear_status, 200)
        self.assertEqual(cleared["source"], "env")
        self.assertEqual(resolver.api_key, "env-tmdb-key-0000000000")
        self.assertEqual(resolver.bearer_token, "")

    def test_ai_credentials_api_save_clear_and_hot_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            classifier = SimpleNamespace(
                enabled_flag=True,
                api_key="env-ai-key-000000",
                base_url="https://env.example/v1",
                model="gpt-env",
            )
            app = WebApp(store, ai_classifier=classifier)

            initial_status, _h, initial_body = app.handle_request("GET", "/api/v1/settings", {}, b"")
            save_status, _h, save_body = app.handle_request(
                "POST",
                "/api/v1/settings/ai-credentials",
                {"Content-Type": "application/json"},
                b'{"enabled":false,"base_url":"https://web.example/v1","model":"gpt-web","api_key":"web-ai-key-0000000"}',
            )
            saved = json.loads(save_body)["ai_credentials"]
            self.assertFalse(classifier.enabled_flag)
            self.assertEqual(classifier.base_url, "https://web.example/v1")
            self.assertEqual(classifier.model, "gpt-web")
            self.assertEqual(classifier.api_key, "web-ai-key-0000000")

            clear_status, _h, clear_body = app.handle_request(
                "POST",
                "/api/v1/settings/ai-credentials",
                {"Content-Type": "application/json"},
                b'{"clear":true}',
            )

        initial = json.loads(initial_body)["ai_credentials"]
        cleared = json.loads(clear_body)["ai_credentials"]
        self.assertEqual(initial_status, 200)
        self.assertEqual(initial["source"], "env")
        self.assertTrue(initial["enabled"])
        self.assertEqual(initial["api_key"], "env-****0000")
        self.assertEqual(save_status, 200)
        self.assertEqual(saved["source"], "web")
        self.assertFalse(saved["enabled"])
        self.assertEqual(clear_status, 200)
        self.assertEqual(cleared["source"], "env")
        self.assertTrue(classifier.enabled_flag)
        self.assertEqual(classifier.base_url, "https://env.example/v1")
        self.assertEqual(classifier.model, "gpt-env")
        self.assertEqual(classifier.api_key, "env-ai-key-000000")

    def test_ai_credentials_api_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            empty_status, _h, empty_body = app.handle_request(
                "POST",
                "/api/v1/settings/ai-credentials",
                {"Content-Type": "application/json"},
                b"{}",
            )
            url_status, _h, url_body = app.handle_request(
                "POST",
                "/api/v1/settings/ai-credentials",
                {"Content-Type": "application/json"},
                b'{"base_url":"not-a-url"}',
            )

        self.assertEqual(empty_status, 400)
        self.assertEqual(url_status, 400)
        self.assertIn("http", json.loads(url_body)["error"])

    def test_tmdb_credentials_api_rejects_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            status, _headers, body = app.handle_request(
                "POST",
                "/api/v1/settings/tmdb-credentials",
                {"Content-Type": "application/json"},
                b'{"api_key":"","bearer_token":""}',
            )

        self.assertEqual(status, 400)
        self.assertIn("至少", json.loads(body)["error"])

    def test_own_share_receive_code_api_masks_reads_and_supports_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            config = SimpleNamespace(
                cms_state_db_path=Path(tmp) / "missing-cms.db",
                own_share_receive_code="env7",
            )
            app = WebApp(store, self_share_config=config)

            initial_status, _headers, initial_body = app.handle_request("GET", "/api/v1/overview", {}, b"")
            set_status, _headers, set_body = app.handle_request(
                "POST",
                "/api/v1/settings/own-share-receive-code",
                {"Content-Type": "application/json"},
                b'{"receive_code":"web9"}',
            )
            clear_status, _headers, clear_body = app.handle_request(
                "POST",
                "/api/v1/settings/own-share-receive-code",
                {"Content-Type": "application/json"},
                b'{"clear":true}',
            )

        initial = json.loads(initial_body)["own_share_receive_code"]
        updated = json.loads(set_body)["own_share_receive_code"]
        cleared = json.loads(clear_body)["own_share_receive_code"]
        self.assertEqual(initial_status, 200)
        self.assertEqual(initial, {"configured": True, "masked": "****", "source": "env"})
        self.assertEqual(set_status, 200)
        self.assertEqual(updated, {"configured": True, "masked": "****", "source": "web"})
        self.assertEqual(clear_status, 200)
        self.assertEqual(cleared, initial)
        for body in (initial_body, set_body, clear_body):
            self.assertNotIn("env7", body.decode("utf-8"))
            self.assertNotIn("web9", body.decode("utf-8"))

    def test_own_share_receive_code_api_rejects_invalid_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            status, _headers, body = app.handle_request(
                "POST",
                "/api/v1/settings/own-share-receive-code",
                {"Content-Type": "application/json"},
                b'{"receive_code":"12-12"}',
            )

        self.assertEqual(status, 400)
        self.assertIn("字母和数字", json.loads(body)["error"])

    def test_self_share_receive_cid_api_reads_env_and_updates_runtime_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            app = WebApp(
                store,
                self_share_config=SimpleNamespace(self_share_receive_cid="3298928530653445613"),
            )

            initial_status, _headers, initial_body = app.handle_request("GET", "/api/v1/settings", {}, b"")
            set_status, _headers, set_body = app.handle_request(
                "POST",
                "/api/v1/settings/self-share-receive-cid",
                {"Content-Type": "application/json"},
                b'{"receive_cid":"3481694068122059860"}',
            )
            updated_status, _headers, updated_body = app.handle_request("GET", "/api/v1/settings", {}, b"")

        initial = json.loads(initial_body)["self_share_receive_cid"]
        updated = json.loads(updated_body)["self_share_receive_cid"]
        self.assertEqual(initial_status, 200)
        self.assertEqual(
            initial,
            {"configured": True, "masked": "3298****5613", "source": "env"},
        )
        self.assertEqual(set_status, 200)
        self.assertEqual(
            json.loads(set_body)["self_share_receive_cid"],
            {"configured": True, "masked": "3481****9860", "source": "web"},
        )
        self.assertEqual(updated_status, 200)
        self.assertEqual(updated, {"configured": True, "masked": "3481****9860", "source": "web"})
        # The raw receive CID must never be echoed back by the API.
        self.assertNotIn("value", initial)
        self.assertNotIn("value", updated)

    def test_self_share_receive_cid_api_rejects_invalid_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            status, _headers, body = app.handle_request(
                "POST",
                "/api/v1/settings/self-share-receive-cid",
                {"Content-Type": "application/json"},
                b'{"receive_cid":"3481x"}',
            )

        self.assertEqual(status, 400)
        self.assertIn("目录 ID", json.loads(body)["error"])

    def test_frontend_history_route_falls_back_to_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("<div id='app'>ok</div>", encoding="utf-8")
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"), frontend_dist_path=dist)
            status, _headers, body = app.handle_request("GET", "/app/tasks", {}, b"")

        self.assertEqual(status, 200)
        self.assertIn(b"id='app'", body)

    def test_root_redirects_to_vue_frontend_and_legacy_overview_remains_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = WebApp(TaskStore(Path(tmp) / "tasks.db"))

            root_status, root_headers, root_body = app.handle_request("GET", "/", {}, b"")
            legacy_status, _legacy_headers, legacy_body = app.handle_request("GET", "/legacy", {}, b"")

        self.assertEqual(root_status, 302)
        self.assertEqual(root_headers["Location"], "/app/")
        self.assertEqual(root_body, b"")
        self.assertEqual(legacy_status, 200)
        self.assertIn("运行概览".encode("utf-8"), legacy_body)

    def test_task_action_api_reuses_existing_transition_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("failed", "", "https://115cdn.com/s/failed")
            store.record_event(task.id, TaskStage.STRM_READY, TaskStatus.FAILED, "失败", error_summary="重试我")
            app = WebApp(store)

            status, _headers, body = app.handle_request("POST", f"/api/v1/tasks/{task.id}/actions/retry", {}, b"")
            missing_status, _headers, missing_body = app.handle_request("POST", "/api/v1/tasks/999/actions/retry", {}, b"")
            drain_task_commands(store)
            succeeded = store.find_task(task.id)

        self.assertEqual(status, 200)
        self.assertEqual(succeeded.status, TaskStatus.PENDING)
        self.assertEqual(missing_status, 404)
        self.assertEqual(json.loads(missing_body)["error"], "task_not_found")

    def test_task_action_api_uses_injected_retry_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("limited", "", "https://115cdn.com/s/limited")
            for _ in range(3):
                task = store.record_event(task.id, TaskStage.STRM_READY, TaskStatus.FAILED, "failed", increment_retry=True)
            app = WebApp(store, max_retries=3)

            status, _headers, body = app.handle_request("POST", f"/api/v1/tasks/{task.id}/actions/retry", {}, b"")

        self.assertEqual(status, 409)
        self.assertIn("重试次数超过限制", json.loads(body)["reason"])

    def test_task_action_api_allows_retry_when_configured_limit_is_higher(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("allowed", "", "https://115cdn.com/s/allowed")
            for _ in range(3):
                task = store.record_event(task.id, TaskStage.STRM_READY, TaskStatus.FAILED, "failed", increment_retry=True)
            app = WebApp(store, max_retries=5)

            status, _headers, body = app.handle_request("POST", f"/api/v1/tasks/{task.id}/actions/retry", {}, b"")
            drain_task_commands(store)
            self.assertEqual(status, 200)
            self.assertEqual(store.find_task(task.id).status, TaskStatus.PENDING)

    def test_history_and_quality_action_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            completed = store.upsert_task("completed", "", "https://115cdn.com/s/completed")
            store.record_event(completed.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "完成")
            quality = Mock()
            quality.status_snapshot.return_value = {"enabled": True, "time": "02:50"}
            quality.update_settings.return_value = {"enabled": True, "time": "03:10"}
            coordinator = BackgroundJobCoordinator()
            app = WebApp(store, quality_automation=quality, background_jobs=coordinator)

            clear_status, _headers, clear_body = app.handle_request("POST", "/api/v1/history/clear", {}, b"")
            settings_status, _headers, settings_body = app.handle_request(
                "POST",
                "/api/v1/quality/settings",
                {"Content-Type": "application/json"},
                b'{"enabled":true,"time":"03:10","timezone":"Asia/Shanghai","max_tasks":10,"check_limit":2}',
            )
            run_status, _headers, run_body = app.handle_request("POST", "/api/v1/quality/run", {}, b"")
            coordinator.shutdown(wait=True)

        self.assertEqual(clear_status, 200)
        self.assertEqual(json.loads(clear_body)["cleared"], 1)
        self.assertEqual(settings_status, 200)
        quality.update_settings.assert_called_once_with(
            enabled=True,
            run_time="03:10",
            timezone_name="Asia/Shanghai",
            max_tasks=10,
            check_limit=2,
        )
        self.assertEqual(run_status, 202)
        self.assertTrue(json.loads(run_body)["started"])
        quality.run_now.assert_called_once()

    def test_hdhive_action_api_delegates_to_existing_services(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            service = Mock()
            scheduler = Mock()
            scheduler.settings.return_value = {"enabled": True, "time": "01:30", "timezone": "Asia/Shanghai"}
            scheduler.update_settings.return_value = {"enabled": False, "time": "02:00", "timezone": "Asia/Shanghai"}
            coordinator = BackgroundJobCoordinator()
            app = WebApp(store, hdhive_service=service, hdhive_scheduler=scheduler, background_jobs=coordinator)

            pause_status, _headers, _body = app.handle_request("POST", "/api/v1/hdhive/subscriptions/7/pause", {}, b"")
            confirm_status, _headers, _body = app.handle_request("POST", "/api/v1/hdhive/items/8/confirm", {}, b"")
            settings_status, _headers, settings_body = app.handle_request(
                "POST",
                "/api/v1/hdhive/settings",
                {"Content-Type": "application/json"},
                b'{"enabled":false,"time":"02:00","timezone":"Asia/Shanghai"}',
            )
            run_status, _headers, run_body = app.handle_request("POST", "/api/v1/hdhive/run", {}, b"")
            coordinator.shutdown(wait=True)

        self.assertEqual(pause_status, 200)
        service.pause.assert_called_once_with(7)
        self.assertEqual(confirm_status, 202)
        service.confirm_item.assert_called_once_with(8)
        self.assertEqual(settings_status, 200)
        scheduler.update_settings.assert_called_once_with(enabled=False, run_time="02:00", timezone_name="Asia/Shanghai")
        self.assertEqual(json.loads(settings_body)["settings"]["time"], "02:00")
        self.assertEqual(run_status, 202)
        self.assertTrue(json.loads(run_body)["started"])
        scheduler.run_now.assert_called_once()

    def test_serialize_task_does_not_expose_secret_metadata(self):
        task = type(
            "Task",
            (),
            {
                "id": 1,
                "title": "x",
                "share_code": "x",
                "source_type": "share",
                "current_stage": TaskStage.RECEIVED,
                "status": TaskStatus.PENDING,
                "strm_mode": "shared",
                "category": "",
                "tmdb_id": "",
                "url": "https://115cdn.com/s/x?password=secret",
                "error_type": "",
                "error_summary": "",
                "retry_count": 0,
                "next_run_at": 0,
                "claimed_by": "",
                "metadata": {"own_share_url": "https://115cdn.com/s/x?password=secret", "source_path": "/safe"},
                "created_at": 0,
                "updated_at": 0,
            },
        )()
        payload = serialize_task(task)
        self.assertNotIn("secret", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["metadata"]["source_path"], "/safe")

    def test_serialize_task_exposes_organized_folder_as_display_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task(
                "folder-display",
                "",
                "https://115cdn.com/s/folder-display?password=secret",
            )
            store.record_event(
                task.id,
                TaskStage.MOVED,
                TaskStatus.SUCCEEDED,
                "moved",
                title="https://115cdn.com/s/folder-display?password=secret",
                metadata_patch={
                    "organized_folder": {
                        "file_name": "H-黑金-2011-[tmdb=77221]",
                    },
                },
            )

            payload = serialize_task(store.find_task(task.id))

        self.assertEqual(payload["title"], "https://115cdn.com/s/folder-display?password=***")
        self.assertEqual(payload["display_title"], "H-黑金-2011-[tmdb=77221]")

    def test_serialize_task_display_title_falls_back_without_folder_metadata(self):
        task = type(
            "Task",
            (),
            {
                "id": 2,
                "title": "原始电影标题",
                "share_code": "fallback-share",
                "source_type": "share",
                "current_stage": TaskStage.RECEIVED,
                "status": TaskStatus.PENDING,
                "strm_mode": "shared",
                "category": "",
                "tmdb_id": "",
                "url": "https://115cdn.com/s/fallback-share",
                "error_type": "",
                "error_summary": "",
                "retry_count": 0,
                "next_run_at": 0,
                "claimed_by": "",
                "metadata": {},
                "created_at": 0,
                "updated_at": 0,
            },
        )()

        payload = serialize_task(task)

        self.assertEqual(payload["display_title"], "原始电影标题")

    def test_api_recursively_redacts_task_event_and_hdhive_credentials(self):
        task = type(
            "Task",
            (),
            {
                "id": 1,
                "title": "safe title",
                "share_code": "safe",
                "source_type": "share",
                "current_stage": TaskStage.RECEIVED,
                "status": TaskStatus.FAILED,
                "strm_mode": "shared",
                "category": "",
                "tmdb_id": "",
                "url": "https://115cdn.com/s/safe",
                "error_type": "remote_error",
                "error_summary": 'Authorization: "Bearer summary-credential"',
                "retry_count": 0,
                "next_run_at": 0,
                "claimed_by": "",
                "metadata": {
                    "nested": [
                        {"own_share_receive_code": "metadata-credential"},
                        ('Cookie: "session=list-credential; csrf=list-csrf"',),
                    ]
                },
                "created_at": 0,
                "updated_at": 0,
            },
        )()
        event = serialize_event(
            {
                "id": 1,
                "stage": "received",
                "status": "failed",
                "message": 'Cookie: "session=event-credential"',
                "error_type": "remote_error",
                "created_at": 0,
            }
        )

        class Proxy:
            def account(self):
                raise RuntimeError('Authorization: "Bearer hdhive-credential"')

        hdhive = serialize_hdhive(SimpleNamespace(list=lambda: [], proxy=Proxy()))
        _status, _headers, body = api_response(
            {
                "task": serialize_task(task),
                "event": event,
                "hdhive": hdhive,
                "nested": [
                    {
                        "message": "Bearer boundary-credential",
                        "web_token": "web-token-credential",
                        "emby_api_key": "emby-key-credential",
                    }
                ],
                "own_share_receive_code": {
                    "configured": True,
                    "masked": "****",
                    "source": "env",
                    "value": "receive-code-credential",
                },
            }
        )
        encoded = body.decode("utf-8")
        decoded = json.loads(encoded)

        for secret in (
            "summary-credential",
            "metadata-credential",
            "list-credential",
            "list-csrf",
            "event-credential",
            "hdhive-credential",
            "boundary-credential",
            "web-token-credential",
            "emby-key-credential",
            "receive-code-credential",
        ):
            self.assertNotIn(secret, encoded)
        self.assertEqual(
            decoded["own_share_receive_code"],
            {"configured": True, "masked": "****", "source": "env"},
        )

    def test_serialize_task_rejects_non_normalizable_ed2k_url_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task(
                "ed2k-safe-url",
                "",
                "ed2k://|file|攻壳机动队：崛起4.mkv|16804289284|ED2K-TEST-HASH|/",
            )

            payload = serialize_task(task)

        self.assertEqual(payload["safe_url"], "")

    def test_serialize_task_reports_effective_shared_mode_for_cloud_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", default_strm_mode="direct")
            task = store.upsert_cloud_task("btih:web", "magnet:?xt=urn:btih:web")
            with store._connection() as conn:
                conn.execute(
                    "UPDATE tasks SET metadata_json = ? WHERE id = ?",
                    ('{"strm_mode":"direct"}', task.id),
                )

            payload = serialize_task(store.find_task(task.id))

        self.assertEqual(payload["strm_mode"], "shared")


class FakeDockerLogReader:
    def __init__(self, logs: str = ""):
        self.logs = logs
        self.calls: list[tuple[str, int]] = []

    def read_logs(self, container: str, tail: int = 300) -> str:
        self.calls.append((container, tail))
        return self.logs


class CmsStrmGuardApiTests(unittest.TestCase):
    def setUp(self):
        from app.web_api import _reset_cms_guard_cache

        _reset_cms_guard_cache()

    def _check(self, reader, **kwargs):
        from app.web_api import check_cms_strm_guard

        return check_cms_strm_guard(log_reader=reader, cache_seconds=0, **kwargs)

    def test_guard_not_applicable_outside_self_share_sync(self):
        result = self._check(FakeDockerLogReader(), workflow_mode="direct")
        self.assertEqual(result["status"], "not_applicable")
        self.assertTrue(result["ok"])

    def test_guard_installed_when_marker_found(self):
        reader = FakeDockerLogReader(
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD installed on MediaSync.delete_local_file\n"
        )
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "installed")
        self.assertTrue(result["ok"])
        self.assertEqual(reader.calls, [("cloud-media-sync", 100000)])

    def test_guard_missing_when_marker_absent(self):
        reader = FakeDockerLogReader("some other logs without the marker\n")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "missing")
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["message"])

    def test_guard_unknown_when_docker_unavailable(self):
        reader = FakeDockerLogReader("")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["ok"])
        self.assertIn("无法读取", result["message"])

    def test_serialize_health_passes_through_cms_guard(self):
        guard = {"ok": True, "status": "installed", "message": "CMS STRM 删除守卫已安装"}
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            payload = serialize_health(store, enabled=True, now=100.0, cms_guard=guard)
        self.assertEqual(payload["cms_strm_guard"], guard)

    def test_serialize_health_cms_guard_none_when_not_provided(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            payload = serialize_health(store, enabled=True, now=100.0)
        self.assertIsNone(payload["cms_strm_guard"])
        self.assertIsNone(payload["cms_direct_strm_guard"])
        self.assertIsNone(payload["cms_os_strm_guard"])


class CmsDirectStrmGuardApiTests(unittest.TestCase):
    def setUp(self):
        from app.web_api import _reset_cms_guard_cache

        _reset_cms_guard_cache()

    def _check(self, reader, **kwargs):
        from app.web_api import check_cms_direct_strm_guard

        return check_cms_direct_strm_guard(log_reader=reader, cache_seconds=0, **kwargs)

    def test_guard_not_applicable_outside_self_share_sync(self):
        result = self._check(FakeDockerLogReader(), workflow_mode="direct")
        self.assertEqual(result["status"], "not_applicable")
        self.assertTrue(result["ok"])

    def test_guard_installed_when_marker_found(self):
        reader = FakeDockerLogReader(
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD direct-strm-suppressor installed on app.core.media_sync.create_strm_file\n"
        )
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "installed")
        self.assertTrue(result["ok"])
        self.assertEqual(reader.calls, [("cloud-media-sync", 100000)])

    def test_guard_missing_when_marker_absent(self):
        reader = FakeDockerLogReader("some other logs without the marker\n")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "missing")
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["message"])

    def test_guard_unknown_when_docker_unavailable(self):
        reader = FakeDockerLogReader("")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["ok"])
        self.assertIn("无法读取", result["message"])

    def test_serialize_health_passes_through_direct_guard(self):
        guard = {"ok": True, "status": "installed", "message": "CMS 直链 STRM 拦截守卫已安装"}
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            payload = serialize_health(store, enabled=True, now=100.0, cms_direct_guard=guard)
        self.assertEqual(payload["cms_direct_strm_guard"], guard)

    def test_custom_marker_via_env_style_override(self):
        reader = FakeDockerLogReader("custom marker line\n")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            marker="custom marker line",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "installed")


class CmsOsStrmGuardApiTests(unittest.TestCase):
    def setUp(self):
        from app.web_api import _reset_cms_guard_cache

        _reset_cms_guard_cache()

    def _check(self, reader, **kwargs):
        from app.web_api import check_cms_os_strm_guard

        return check_cms_os_strm_guard(log_reader=reader, cache_seconds=0, **kwargs)

    def test_guard_not_applicable_outside_self_share_sync(self):
        result = self._check(FakeDockerLogReader(), workflow_mode="direct")
        self.assertEqual(result["status"], "not_applicable")
        self.assertTrue(result["ok"])

    def test_guard_installed_when_marker_found(self):
        reader = FakeDockerLogReader(
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD os-level delete-protect installed on os.remove/os.unlink\n"
        )
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "installed")
        self.assertTrue(result["ok"])
        self.assertEqual(reader.calls, [("cloud-media-sync", 100000)])

    def test_guard_missing_when_marker_absent(self):
        reader = FakeDockerLogReader("some other logs without the marker\n")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "missing")
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["message"])

    def test_guard_unknown_when_docker_unavailable(self):
        reader = FakeDockerLogReader("")
        result = self._check(
            reader,
            workflow_mode="self_share_sync",
            container="cloud-media-sync",
            docker_socket="/var/run/docker.sock",
        )
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["ok"])
        self.assertIn("无法读取", result["message"])

    def test_serialize_health_passes_through_os_guard(self):
        guard = {"ok": True, "status": "installed", "message": "CMS STRM 删除兜底守卫已安装"}
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            payload = serialize_health(store, enabled=True, now=100.0, cms_os_guard=guard)
        self.assertEqual(payload["cms_os_strm_guard"], guard)


if __name__ == "__main__":
    unittest.main()

class OverviewQueueTests(unittest.TestCase):
    def test_overview_lists_open_tasks_instead_of_recent_succeeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            finished = store.upsert_task("done-recent", "", "https://115cdn.com/s/done-recent")
            store.record_event(finished.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "done", title="刚完成")
            failed = store.upsert_task("failed-old", "", "https://115cdn.com/s/failed-old")
            store.record_event(
                failed.id,
                TaskStage.CLOUD_DOWNLOADING,
                TaskStatus.FAILED,
                "failed",
                title="旧失败",
                error_summary="需要处理",
            )
            store.patch_metadata(finished.id, {"touched": "later"})

            app = WebApp(store)
            status, _headers, body = app.handle_request("GET", "/api/v1/overview", {}, b"")

        self.assertEqual(status, 200)
        items = json.loads(body)["tasks"]["items"]
        self.assertEqual([item["id"] for item in items], [failed.id])
        self.assertEqual(items[0]["status"], TaskStatus.FAILED.value)
        self.assertNotIn(finished.id, [item["id"] for item in items])


class ApiTasksMediaEnricherTests(unittest.TestCase):
    def test_overview_api_enriches_media_metadata(self):
        import tempfile
        from pathlib import Path

        from app.task_store import TaskStore
        from app.web import WebApp
        from app.web_api import api_tasks

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("enrich", "", "https://115cdn.com/s/enrich")
            store.patch_metadata(task.id, {"tmdb_id": "10974", "type": "movie", "title": "龙兄虎弟"})

            calls = []

            def fake_resolver_lookup(tmdb_id, media_type, name):
                calls.append((tmdb_id, media_type))
                return {
                    "ok": True,
                    "poster_path": "/i9zrfkod6qM3CWvNUmllJ104K7g.jpg",
                    "genres": ["冒险"],
                    "vote_average": 7.0,
                    "release_date": "1986-08-16",
                }

            class FakeResolver:
                enabled = True

                def lookup(self, *args):
                    return fake_resolver_lookup(*args)

            from app.media.classify import enrich_task_media_metadata

            enricher = lambda store, tasks: enrich_task_media_metadata(store, tasks, FakeResolver())
            payload = api_tasks(store, media_enricher=enricher)

            self.assertEqual(len(calls), 1)
            self.assertEqual(payload["items"][0]["metadata"]["poster_path"], "/i9zrfkod6qM3CWvNUmllJ104K7g.jpg")

            # second call is a no-op (already persisted)
            payload2 = api_tasks(store, media_enricher=enricher)
            self.assertEqual(len(calls), 1)

    def test_webapp_overview_does_not_enrich_text_only_queue(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        from app.task_store import TaskStore
        from app.web import WebApp

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")
            task = store.upsert_task("web", "", "https://115cdn.com/s/web")
            store.patch_metadata(task.id, {"tmdb_id": "10974", "type": "movie", "title": "龙兄虎弟"})
            enricher = Mock(side_effect=AssertionError("overview has no poster surface"))
            app = WebApp(store, media_enricher=enricher)
            status, _headers, body = app.handle_request("GET", "/api/v1/overview", {}, b"")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            item = next(i for i in payload["tasks"]["items"] if i["id"] == task.id)
            self.assertNotIn("poster_path", item["metadata"])
            enricher.assert_not_called()


class HealthRouteGuardFieldsTests(unittest.TestCase):
    """/api/v1/health 与 /api/v1/overview 都必须透传三个 CMS 守卫字段。

    回归：v0.3.7 曾只把 cms_os_guard 加进 overview 路由、漏掉 health 路由，
    导致 Health.vue（走 /api/v1/health）看不到 os 级删除兜底守卫状态。
    """

    def _make_app(self, tmp: str) -> WebApp:
        store = TaskStore(Path(tmp) / "tasks.db")
        app = WebApp(store)
        installed = {"ok": True, "status": "installed", "message": "installed"}
        app._cms_strm_guard = lambda: installed
        app._cms_direct_strm_guard = lambda: installed
        app._cms_os_strm_guard = lambda: installed
        return app

    def test_health_route_includes_all_three_guard_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_app(tmp)
            status, _headers, body = app.handle_request("GET", "/api/v1/health", {}, b"")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["cms_strm_guard"]["status"], "installed")
        self.assertEqual(payload["cms_direct_strm_guard"]["status"], "installed")
        self.assertEqual(payload["cms_os_strm_guard"]["status"], "installed")

    def test_overview_route_includes_all_three_guard_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_app(tmp)
            status, _headers, body = app.handle_request("GET", "/api/v1/overview", {}, b"")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["health"]["cms_strm_guard"]["status"], "installed")
        self.assertEqual(payload["health"]["cms_direct_strm_guard"]["status"], "installed")
        self.assertEqual(payload["health"]["cms_os_strm_guard"]["status"], "installed")


if __name__ == "__main__":
    unittest.main()


class EmbyDashboardTests(unittest.TestCase):
    def _make_emby(self):
        from app.clients.emby import EmbyClient

        client = EmbyClient.__new__(EmbyClient)
        client.base_url = "http://emby:8096"
        client.api_key = "secret-key"
        client.user_id = "user1"
        client._library_entries_cache = [
            {"name": "Strm外国电视", "path": "/mnt/strm/TV", "item_id": "lib1"},
            {"name": "Strm欧美电影", "path": "/mnt/strm/Movie", "item_id": "lib2"},
        ]
        client._library_roots = None
        client.http = None
        client.item_has_poster = lambda item_id: True
        return client

    def test_dashboard_aggregates_counts_libraries_and_recent(self):
        from app.web_api import api_emby_dashboard, _reset_emby_dashboard_cache

        _reset_emby_dashboard_cache()
        emby = self._make_emby()

        def fake_get(path, params=None):
            params = params or {}
            if path == "/Items/Counts":
                return {"MovieCount": 100, "SeriesCount": 20, "EpisodeCount": 5000}
            if path == "/Items":
                return {"TotalRecordCount": 42}
            if path == "/Users/user1/Items" and params.get("ParentId"):
                return {"Items": [{"Id": "lib1-new", "Name": "代表"}]}
            if path == "/Users/user1/Items":
                return {"Items": [{"Id": "recent1", "Name": "龙族", "Type": "Series", "ProductionYear": 2022, "CommunityRating": 8.2, "Genres": ["剧情", "奇幻"]}]}
            return {}
        emby._get = fake_get

        payload = api_emby_dashboard(emby)

        self.assertTrue(payload["available"])
        self.assertEqual(payload["emby_base"], "http://emby:8096")
        self.assertEqual(payload["stats"], {"movie_count": 100, "series_count": 20, "episode_count": 5000, "library_count": 2})
        self.assertEqual(len(payload["libraries"]), 2)
        names = [lib["name"] for lib in payload["libraries"]]
        self.assertEqual(names, sorted(names))
        lib = next(lib for lib in payload["libraries"] if lib["name"] == "Strm欧美电影")
        self.assertEqual(lib["count"], 42)
        self.assertNotIn("secret-key", json.dumps(payload))
        # Same-origin cover art names the virtual-folder root, not an item inside it.
        self.assertEqual(lib["poster_url"], "/api/v1/emby/images/lib2/280")
        self.assertIn("recent", payload)
        self.assertEqual(len(payload["recent"]), 1)
        recent = payload["recent"][0]
        self.assertEqual(recent["id"], "recent1")
        self.assertEqual(recent["name"], "龙族")
        self.assertEqual(recent["year"], 2022)
        self.assertEqual(recent["rating"], 8.2)
        self.assertEqual(recent["genres"], ["剧情", "奇幻"])
        self.assertEqual(recent["poster_url"], "/api/v1/emby/images/recent1/420")

    def test_dashboard_not_configured_and_caching(self):
        from app.web_api import api_emby_dashboard, _reset_emby_dashboard_cache

        _reset_emby_dashboard_cache()
        self.assertEqual(api_emby_dashboard(None)["reason"], "emby_not_configured")

        emby = self._make_emby()
        emby.api_key = ""
        self.assertEqual(api_emby_dashboard(emby)["reason"], "emby_not_configured")

        emby.api_key = "secret-key"
        calls = []
        emby._get = lambda path, params=None: calls.append(path) or {"MovieCount": 1, "SeriesCount": 1, "EpisodeCount": 1, "TotalRecordCount": 0, "Items": []}
        payload = api_emby_dashboard(emby)
        self.assertTrue(payload["available"])
        first_calls = len(calls)
        payload2 = api_emby_dashboard(emby)  # cached -> no new emby calls
        self.assertTrue(payload2["available"])
        self.assertEqual(len(calls), first_calls)

    def test_dashboard_emby_error_degrades_to_unreachable(self):
        from app.web_api import api_emby_dashboard, _reset_emby_dashboard_cache

        _reset_emby_dashboard_cache()
        emby = self._make_emby()
        emby._get = lambda path, params=None: (_ for _ in ()).throw(RuntimeError("emby down"))
        payload = api_emby_dashboard(emby)
        self.assertEqual(payload["reason"], "emby_unreachable")

    def test_emby_image_url_never_leaks_key_to_path(self):
        from app.web_api import emby_image_url

        url = emby_image_url("http://emby:8096", "id-1", max_height=280, api_key="k/secret")
        self.assertEqual(url, "/api/v1/emby/images/id-1/280")
        self.assertNotIn("k/secret", url)


if __name__ == "__main__":
    unittest.main()


class CmsPullRouteTests(unittest.TestCase):
    def test_pull_route_returns_upgrade_hint_via_api_serializer(self):
        import tempfile
        from pathlib import Path

        from app.task_store import TaskStore
        from app.web import WebApp

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            class FakeChecker:
                def __init__(self):
                    self.pulled = False
                    self.calls = 0

                def status(self):
                    return {
                        "enabled": True,
                        "current_version": "0.4.9.1",
                        "remote_version": "0.4.9.2",
                        "update_available": True,
                        "pull_result": "pulled" if self.pulled else "",
                        "message": "镜像已拉取" if self.pulled else "",
                    }

                def check(self):
                    self.calls += 1
                    return self.status()

                def pull(self):
                    self.pulled = True
                    return self.status()

            app = WebApp(store, cms_version_checker=FakeChecker())
            status, headers, body = app.handle_request("POST", "/api/v1/cms/version/pull", {}, b"")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["pull_result"], "pulled")
            self.assertIn("update-cms.sh", payload["upgrade_hint"])
            self.assertIn("0.4.9.2", payload["upgrade_hint"])

    def test_upgrade_route_submits_background_job(self):
        import tempfile
        from pathlib import Path

        from app.task_store import TaskStore
        from app.web import WebApp

        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db")

            class FakeChecker:
                def __init__(self):
                    self.upgraded = []

                def status(self):
                    return {
                        "enabled": True,
                        "current_version": "0.4.9.1",
                        "remote_version": "0.4.9.2",
                        "update_available": not self.upgraded,
                        "upgrade_status": "succeeded" if self.upgraded else "",
                        "upgrade_error": "",
                    }

                def upgrade(self, version=""):
                    self.upgraded.append(version or "0.4.9.2")
                    return self.status()

            checker = FakeChecker()
            app = WebApp(store, cms_version_checker=checker)
            status, _headers, body = app.handle_request("POST", "/api/v1/cms/version/upgrade", {}, b"")
            self.assertEqual(status, 202)
            payload = json.loads(body)
            self.assertTrue(payload["started"])
            self.assertEqual(payload["job"]["outcome"], "accepted")
            deadline = time.time() + 2
            while time.time() < deadline and not checker.upgraded:
                time.sleep(0.05)
            self.assertEqual(checker.upgraded, ["0.4.9.2"])
            status, _headers, body = app.handle_request("GET", "/api/v1/settings/cms-version", {}, b"")
            self.assertEqual(status, 200)
            page = json.loads(body)
            self.assertEqual(page["upgrade_status"], "succeeded")
            self.assertIn(page["background_job"]["state"], {"queued", "running", "succeeded"})


if __name__ == "__main__":
    unittest.main()
