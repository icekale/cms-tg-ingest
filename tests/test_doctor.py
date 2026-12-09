import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import doctor
from app.hdhive_subscription_store import HdhiveSubscriptionStore
from app.sqlite_utils import sqlite_connection


class DoctorConfigTests(unittest.TestCase):
    def test_reports_missing_required_environment_without_secret_values(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "CMS_PASSWORD": "secret-password",
        }

        report = doctor.run_checks(env=env, filesystem=doctor.MemoryFilesystem(existing_paths=set()))

        self.assertFalse(report.ok)
        self.assertTrue(any(item.name == "required_env" and not item.ok for item in report.items))
        text = report.to_text()
        self.assertIn("TG_ALLOWED_CHAT_ID", text)
        self.assertIn("CMS_BASE_URL", text)
        self.assertNotIn("secret-token", text)
        self.assertNotIn("secret-password", text)

    def test_valid_self_share_config_checks_expected_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            strm = root / "strm"
            share = strm / "share"
            movie = strm / "movie"
            cookie = root / "115-cookies.txt"
            for path in (data, share, movie):
                path.mkdir(parents=True)
            cookie.write_text("UID=1;CID=2", encoding="utf-8")
            from app.task_store import TaskStore
            database = data / "cms-tg-ingest.db"
            runner_store = TaskStore(database)
            runner_store.acquire_runner_lease("fixture")
            runner_store.set_runtime_state("task_runner", "running")
            env = {
                "TG_BOT_TOKEN": "123456:secret-token",
                "TG_ALLOWED_CHAT_ID": "464100862",
                "CMS_BASE_URL": "http://cms:9527",
                "CMS_USERNAME": "user",
                "CMS_PASSWORD": "secret-password",
                "DATABASE_PATH": str(database),
                "BACKUP_DIR": str(data / "backups"),
                "WORKFLOW_MODE": "self_share_sync",
                "P115_COOKIE_PATH": str(cookie),
                "SELF_SHARE_RECEIVE_CID": "pending-cid",
                "SELF_SHARE_STRM_ROOT": str(share),
                "STRM_SOURCE_ROOTS": str(strm),
                "STRM_LIBRARY_MAP": "欧美电影=" + str(movie),
                "EMBY_BASE_URL": "http://emby:8096",
                "EMBY_API_KEY": "emby-secret",
            }

            report = doctor.run_checks(env=env)

            self.assertTrue(report.ok, report.to_text())
            text = report.to_text()
            self.assertIn("OK required_env", text)
            self.assertIn("OK filesystem", text)
            self.assertNotIn("secret-token", text)
            self.assertNotIn("secret-password", text)
            self.assertNotIn("emby-secret", text)

    def test_main_returns_nonzero_when_required_config_missing(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(1, doctor.main([]))

    def test_web_enabled_requires_valid_port_and_task_db_directory(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "WEB_ENABLED": "true",
            "WEB_PORT": "not-a-port",
        }

        report = doctor.run_checks(env=env, filesystem=doctor.MemoryFilesystem(existing_paths={"/data"}))

        self.assertFalse(report.ok)
        text = report.to_text()
        self.assertIn("WEB_PORT", text)

    def test_hdhive_enabled_requires_mounted_oauth_token_file(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "DB_PATH": "/data/submissions.db",
            "STRM_SOURCE_ROOTS": "/data",
            "HDHIVE_ENABLED": "true",
            "HDHIVE_TOKEN_CONFIG_PATH": "/config/hdhive-openapi.json",
        }

        report = doctor.run_checks(
            env=env,
            filesystem=doctor.MemoryFilesystem(existing_paths={"/data"}),
        )

        self.assertFalse(report.ok)
        self.assertIn("HDHive token file does not exist", report.to_text())
        self.assertIn("hdhive_subscriptions", report.to_text())

    def test_hdhive_subscription_health_reports_schedule_and_pending_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            token = root / "hdhive-openapi.json"
            data.mkdir()
            token.write_text("{}", encoding="utf-8")
            from app.task_store import TaskStore
            database = data / "cms-tg-ingest.db"
            runner_store = TaskStore(database)
            runner_store.acquire_runner_lease("fixture")
            runner_store.set_runtime_state("task_runner", "running")
            store = HdhiveSubscriptionStore(database)
            subscription = store.create_subscription("chat", "hdhive_tv", "slug", "剧集", "255358")
            item = store.upsert_item(subscription.id, "s01e01", "resource", "valid", 1080, 21)
            store.mark_item_pending(item.id, "需要确认")
            env = {
                "TG_BOT_TOKEN": "123456:secret-token",
                "TG_ALLOWED_CHAT_ID": "464100862",
                "CMS_BASE_URL": "http://cms:9527",
                "CMS_USERNAME": "user",
                "CMS_PASSWORD": "secret-password",
                "DATABASE_PATH": str(database),
                "BACKUP_DIR": str(data / "backups"),
                "STRM_SOURCE_ROOTS": str(data),
                "HDHIVE_ENABLED": "true",
                "HDHIVE_TOKEN_CONFIG_PATH": str(token),
                "HDHIVE_SUBSCRIPTION_TIME": "01:30",
                "HDHIVE_SUBSCRIPTION_TIMEZONE": "Asia/Shanghai",
            }

            report = doctor.run_checks(env=env)

        self.assertTrue(report.ok, report.to_text())
        text = report.to_text()
        self.assertIn("hdhive_subscriptions", text)
        self.assertIn("schedule=01:30 Asia/Shanghai", text)
        self.assertIn("active=1", text)
        self.assertIn("pending_confirmation=1", text)

    def test_web_exposure_without_token_is_a_blocking_failure(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "DB_PATH": "/data/submissions.db",
            "STRM_SOURCE_ROOTS": "/data",
            "WEB_ENABLED": "true",
            "WEB_HOST": "0.0.0.0",
            "WEB_TOKEN": "",
            "TASK_MAX_CONCURRENT": "2",
        }

        report = doctor.run_checks(env=env, filesystem=doctor.MemoryFilesystem(existing_paths={"/data"}))

        # WEB exposed on all interfaces without WEB_TOKEN is refused at startup,
        # so doctor must report it as a blocking failure (not a warning).
        self.assertFalse(report.ok, report.to_text())
        text = report.to_text()
        self.assertIn("WEB_TOKEN", text)
        self.assertIn("without WEB_TOKEN", text)
        self.assertIn("TASK_MAX_CONCURRENT", text)

    def test_web_loopback_without_token_is_non_blocking(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "DB_PATH": "/data/submissions.db",
            "STRM_SOURCE_ROOTS": "/data",
            "WEB_ENABLED": "true",
            "WEB_HOST": "127.0.0.1",
            "WEB_TOKEN": "",
        }

        report = doctor.run_checks(env=env, filesystem=doctor.MemoryFilesystem(existing_paths={"/data"}))

        self.assertTrue(report.ok, report.to_text())

    def test_backup_settings_require_valid_time_timezone_and_retention(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "DB_PATH": "/data/submissions.db",
            "STRM_SOURCE_ROOTS": "/data",
            "BACKUP_ENABLED": "true",
            "BACKUP_TIME": "bad",
            "BACKUP_TIMEZONE": "Not/AZone",
            "BACKUP_RETENTION_DAYS": "0",
        }

        report = doctor.run_checks(env=env, filesystem=doctor.MemoryFilesystem(existing_paths={"/data"}))

        self.assertFalse(report.ok)
        text = report.to_text()
        self.assertIn("BACKUP_TIME", text)
        self.assertIn("BACKUP_TIMEZONE", text)
        self.assertIn("BACKUP_RETENTION_DAYS", text)

    def test_backup_directory_parent_must_be_a_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_file = root / "backup-parent"
            parent_file.write_text("not a directory", encoding="utf-8")
            env = {
                "TG_BOT_TOKEN": "123456:secret-token",
                "TG_ALLOWED_CHAT_ID": "464100862",
                "CMS_BASE_URL": "http://cms:9527",
                "CMS_USERNAME": "user",
                "CMS_PASSWORD": "secret-password",
                "DB_PATH": str(root / "submissions.db"),
                "STRM_SOURCE_ROOTS": str(root),
                "BACKUP_DIR": str(parent_file / "backups"),
                "BACKUP_ENABLED": "true",
            }

            report = doctor.run_checks(env=env)

        self.assertFalse(report.ok)
        self.assertIn("backup directory parent is not a directory", report.to_text())

    def test_task_engine_requires_positive_worker_interval(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "DB_PATH": "/data/submissions.db",
            "TASK_ENGINE_ENABLED": "true",
            "TASK_WORKER_INTERVAL_SECONDS": "0",
            "WORKFLOW_MODE": "self_share_sync",
            "P115_COOKIE_PATH": "/config/115-cookies.txt",
            "SELF_SHARE_RECEIVE_CID": "pending-cid",
            "SELF_SHARE_STRM_ROOT": "/mnt/share",
            "STRM_SOURCE_ROOTS": "/mnt/share",
        }
        filesystem = doctor.MemoryFilesystem(existing_paths={"/data", "/config/115-cookies.txt", "/mnt/share"})

        report = doctor.run_checks(env=env, filesystem=filesystem)

        self.assertFalse(report.ok)
        self.assertIn("TASK_WORKER_INTERVAL_SECONDS must be a positive number", report.to_text())

    def test_self_share_cloud_download_requires_safe_poll_and_timeout(self):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "DB_PATH": "/data/submissions.db",
            "WORKFLOW_MODE": "self_share_sync",
            "TASK_ENGINE_ENABLED": "true",
            "P115_COOKIE_PATH": "/config/115-cookies.txt",
            "SELF_SHARE_RECEIVE_CID": "pending-cid",
            "SELF_SHARE_STRM_ROOT": "/mnt/share",
            "STRM_SOURCE_ROOTS": "/mnt/share",
            "SELF_SHARE_CLOUD_POLL_SECONDS": "5",
            "SELF_SHARE_CLOUD_TIMEOUT_SECONDS": "0",
        }
        filesystem = doctor.MemoryFilesystem(existing_paths={"/data", "/config/115-cookies.txt", "/mnt/share"})

        report = doctor.run_checks(env=env, filesystem=filesystem)

        self.assertFalse(report.ok)
        text = report.to_text()
        self.assertIn("SELF_SHARE_CLOUD_POLL_SECONDS must be at least 30 seconds", text)
        self.assertIn("SELF_SHARE_CLOUD_TIMEOUT_SECONDS must be a positive number", text)

    def test_audit_db_reports_tmdb_mismatch_direct_and_unexpected_strm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "submissions.db"
            mismatch_dest = root / "library" / "D-得闲谨制-2025-[tmdb=1356454]"
            direct_dest = root / "library" / "direct"
            unexpected_dest = root / "library" / "unexpected"
            for path in (mismatch_dest, direct_dest, unexpected_dest):
                path.mkdir(parents=True)
            (direct_dest / "direct.strm").write_text("http://cms/d/direct.mkv", encoding="utf-8")
            (unexpected_dest / "wrong.strm").write_text("http://cms/s/othershare_1212_file.mkv", encoding="utf-8")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE submissions (
                        id INTEGER PRIMARY KEY,
                        title TEXT,
                        recognition_json TEXT,
                        dest_path TEXT,
                        source_path TEXT,
                        emby_path TEXT,
                        own_share_code TEXT,
                        own_share_receive_code TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO submissions
                    (id, title, recognition_json, dest_path, source_path, emby_path, own_share_code, own_share_receive_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        1,
                        "双喜",
                        '{"tmdb_id":"1570664"}',
                        str(mismatch_dest),
                        "",
                        str(mismatch_dest / "x.strm"),
                        "ownshare",
                        "1212",
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO submissions
                    (id, title, recognition_json, dest_path, source_path, emby_path, own_share_code, own_share_receive_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (2, "直链", "{}", str(direct_dest), "", "", "ownshare", "1212"),
                )
                conn.execute(
                    """
                    INSERT INTO submissions
                    (id, title, recognition_json, dest_path, source_path, emby_path, own_share_code, own_share_receive_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (3, "错分享", "{}", str(unexpected_dest), "", "", "ownshare", "1212"),
                )
                conn.commit()

            issues = doctor.audit_submission_db(db_path)
            text = "\n".join(issue.to_text() for issue in issues)

            self.assertIn("tmdb_mismatch", text)
            self.assertIn("任务 TMDB 1570664", text)
            self.assertIn("路径 TMDB 1356454", text)
            self.assertIn("direct_strm", text)
            self.assertIn("unexpected_strm", text)

    def test_audit_db_closes_sqlite_connection(self):
        class FakeCursor:
            def __init__(self, row=None):
                self.row = row

            def fetchone(self):
                return self.row

            def fetchall(self):
                return []

        class FakeConnection:
            def __init__(self):
                self.closed = False
                self.row_factory = None

            def execute(self, sql):
                if "sqlite_master" in sql:
                    return FakeCursor({"name": "submissions"})
                return FakeCursor()

            def close(self):
                self.closed = True

        fake = FakeConnection()
        with tempfile.TemporaryDirectory() as tmp, patch("doctor.sqlite3.connect", return_value=fake):
            db_path = Path(tmp) / "submissions.db"
            db_path.write_text("", encoding="utf-8")

            doctor.audit_submission_db(db_path)

        self.assertTrue(fake.closed)

    def test_audit_summary_groups_counts_and_limits_samples(self):
        issues = [
            doctor.AuditIssue(1, "direct_strm", "one"),
            doctor.AuditIssue(1, "direct_strm", "two"),
            doctor.AuditIssue(2, "tmdb_mismatch", "three"),
        ]

        text = doctor.format_audit_summary(issues, sample_limit=2)

        self.assertIn("issues=3", text)
        self.assertIn("affected_rows=2", text)
        self.assertIn("direct_strm: 2", text)
        self.assertIn("tmdb_mismatch: 1", text)
        self.assertIn("direct_strm row=1: one", text)
        self.assertIn("direct_strm row=1: two", text)
        self.assertNotIn("tmdb_mismatch row=2: three", text)

    def test_main_audit_summary_prints_condensed_report(self):
        report = doctor.DoctorReport([
            doctor.CheckItem("required_env", True, "ok"),
            doctor.CheckItem("optional_env", True, "ok"),
            doctor.CheckItem("filesystem", True, "ok"),
        ])
        issues = [
            doctor.AuditIssue(1, "direct_strm", "one"),
            doctor.AuditIssue(2, "direct_strm", "two"),
            doctor.AuditIssue(3, "tmdb_mismatch", "three"),
        ]
        output = StringIO()

        with (
            patch("doctor.run_checks", return_value=report),
            patch("doctor.audit_submission_db", return_value=issues),
            redirect_stdout(output),
        ):
            exit_code = doctor.main(["--audit-db", "/tmp/submissions.db", "--audit-summary"])

        text = output.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertIn("issues=3", text)
        self.assertIn("direct_strm: 2", text)
        self.assertIn("tmdb_mismatch: 1", text)
        self.assertNotIn("FAIL direct_strm row=2: two", text)

    def test_audit_summary_can_group_samples_by_row(self):
        issues = [
            doctor.AuditIssue(6, "direct_strm", "first episode"),
            doctor.AuditIssue(6, "direct_strm", "second episode"),
            doctor.AuditIssue(22, "tmdb_mismatch", "wrong folder"),
            doctor.AuditIssue(22, "direct_strm", "direct file"),
            doctor.AuditIssue(24, "direct_strm", "another movie"),
        ]

        text = doctor.format_audit_summary(issues, sample_limit=2, group_by_row=True)

        self.assertIn("issues=5", text)
        self.assertIn("affected_rows=3", text)
        self.assertIn("row_samples(first 2)", text)
        self.assertIn("row=6 issues=2 direct_strm=2 sample=first episode", text)
        self.assertIn("row=22 issues=2 direct_strm=1, tmdb_mismatch=1 sample=wrong folder", text)
        self.assertNotIn("row=24", text)


class FakeDockerLogReader:
    def __init__(self, logs: str = ""):
        self.logs = logs
        self.calls: list[tuple[str, int]] = []

    def read_logs(self, container: str, tail: int = 300) -> str:
        self.calls.append((container, tail))
        return self.logs


class CmsStrmGuardCheckTests(unittest.TestCase):
    def _env(self, **extra):
        env = {
            "TG_BOT_TOKEN": "123456:secret-token",
            "TG_ALLOWED_CHAT_ID": "464100862",
            "CMS_BASE_URL": "http://cms:9527",
            "CMS_USERNAME": "user",
            "CMS_PASSWORD": "secret-password",
            "WORKFLOW_MODE": "self_share_sync",
        }
        env.update(extra)
        return env

    def test_guard_skipped_for_direct_workflow(self):
        env = self._env(WORKFLOW_MODE="direct")
        item = doctor.run_checks(env=env, filesystem=doctor.MemoryFilesystem(existing_paths=set())).items
        guard = next(i for i in item if i.name == "cms_strm_guard")
        direct_guard = next(i for i in item if i.name == "cms_direct_strm_guard")
        os_guard = next(i for i in item if i.name == "cms_os_strm_guard")
        self.assertTrue(guard.ok)
        self.assertIn("only relevant for self_share_sync", guard.message)
        self.assertTrue(direct_guard.ok)
        self.assertIn("only relevant for self_share_sync", direct_guard.message)
        self.assertTrue(os_guard.ok)
        self.assertIn("only relevant for self_share_sync", os_guard.message)

    def test_guard_ok_when_marker_found_in_logs(self):
        reader = FakeDockerLogReader(
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD installed on MediaSync.delete_local_file\n"
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD direct-strm-suppressor installed on app.core.media_sync.create_strm_file\n"
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD os-level delete-protect installed on os.remove/os.unlink\n"
        )
        env = self._env(CMS_GUARD_CONTAINER="cloud-media-sync", CMS_GUARD_DOCKER_SOCKET="/var/run/docker.sock")
        item = doctor.run_checks(
            env=env,
            filesystem=doctor.MemoryFilesystem(existing_paths=set()),
            log_reader=reader,
        ).items
        guard = next(i for i in item if i.name == "cms_strm_guard")
        direct_guard = next(i for i in item if i.name == "cms_direct_strm_guard")
        os_guard = next(i for i in item if i.name == "cms_os_strm_guard")
        self.assertTrue(guard.ok)
        self.assertIn("已安装", guard.message)
        self.assertTrue(direct_guard.ok)
        self.assertIn("已安装", direct_guard.message)
        self.assertTrue(os_guard.ok)
        self.assertIn("已安装", os_guard.message)
        # 三个守卫检查共享同一次日志读取，避免重复读 docker 日志。
        self.assertEqual(reader.calls, [("cloud-media-sync", 100000)])

    def test_guard_fails_when_marker_missing(self):
        reader = FakeDockerLogReader("some other logs without the marker\n")
        env = self._env(CMS_GUARD_CONTAINER="cloud-media-sync")
        item = doctor.run_checks(
            env=env,
            filesystem=doctor.MemoryFilesystem(existing_paths=set()),
            log_reader=reader,
        ).items
        guard = next(i for i in item if i.name == "cms_strm_guard")
        direct_guard = next(i for i in item if i.name == "cms_direct_strm_guard")
        os_guard = next(i for i in item if i.name == "cms_os_strm_guard")
        self.assertFalse(guard.ok)
        self.assertIn("未找到", guard.message)
        self.assertIn("静默失效", guard.message)
        self.assertFalse(direct_guard.ok)
        self.assertIn("未找到", direct_guard.message)
        self.assertIn("静默失效", direct_guard.message)
        self.assertFalse(os_guard.ok)
        self.assertIn("未找到", os_guard.message)
        self.assertIn("静默失效", os_guard.message)
        self.assertEqual(reader.calls, [("cloud-media-sync", 100000)])

    def test_guard_warns_when_docker_unavailable(self):
        reader = FakeDockerLogReader("")  # empty logs => docker unavailable
        env = self._env(CMS_GUARD_CONTAINER="cloud-media-sync")
        item = doctor.run_checks(
            env=env,
            filesystem=doctor.MemoryFilesystem(existing_paths=set()),
            log_reader=reader,
        ).items
        guard = next(i for i in item if i.name == "cms_strm_guard")
        direct_guard = next(i for i in item if i.name == "cms_direct_strm_guard")
        os_guard = next(i for i in item if i.name == "cms_os_strm_guard")
        self.assertTrue(guard.ok)
        self.assertIn("无法读取", guard.message)
        self.assertTrue(direct_guard.ok)
        self.assertIn("无法读取", direct_guard.message)
        self.assertTrue(os_guard.ok)
        self.assertIn("无法读取", os_guard.message)

    def test_direct_guard_ok_when_only_delete_marker_missing(self):
        # 删除守卫标记缺失但直链拦截守卫标记存在：两者应独立判定。
        reader = FakeDockerLogReader(
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD direct-strm-suppressor installed on app.core.media_sync.create_strm_file\n"
            "2026-08-08 20:18:17 WARNING sitecustom STRM-GUARD os-level delete-protect installed on os.remove/os.unlink\n"
        )
        env = self._env(CMS_GUARD_CONTAINER="cloud-media-sync")
        item = doctor.run_checks(
            env=env,
            filesystem=doctor.MemoryFilesystem(existing_paths=set()),
            log_reader=reader,
        ).items
        guard = next(i for i in item if i.name == "cms_strm_guard")
        direct_guard = next(i for i in item if i.name == "cms_direct_strm_guard")
        os_guard = next(i for i in item if i.name == "cms_os_strm_guard")
        self.assertFalse(guard.ok)
        self.assertTrue(direct_guard.ok)
        self.assertTrue(os_guard.ok)

    def test_unified_database_reports_schema_and_nonrunnable_legacy_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            from app.unified_migration import migrate_legacy_databases
            from tests.fixtures.legacy_databases import build_legacy_databases

            fixture = build_legacy_databases(tmp)
            unified = Path(tmp) / "cms-tg-ingest.db"
            migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, unified)
            env = {
                "TG_BOT_TOKEN": "123456:secret-token",
                "TG_ALLOWED_CHAT_ID": "464100862",
                "CMS_BASE_URL": "http://cms:9527",
                "CMS_USERNAME": "user",
                "CMS_PASSWORD": "secret-password",
                "DATABASE_PATH": str(unified),
                "BACKUP_DIR": str(Path(tmp) / "backups"),
                "STRM_SOURCE_ROOTS": tmp,
            }
            Path(tmp, "backups").mkdir()
            report = doctor.run_checks(env=env)
            item = next(entry for entry in report.items if entry.name == "unified_database")
            self.assertTrue(item.ok, item.message)
            self.assertIn("schema=1", item.message)
            self.assertIn("legacy_import_executable=0", item.message)
            self.assertIn("write_gate=closed", item.message)

    def test_open_gate_requires_fresh_runner_and_lease(self):
        from app.task_store import TaskStore

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "runtime.db"
            store = TaskStore(db)
            env = {"DATABASE_PATH": str(db)}
            store.set_runtime_state("task_runner", "running", updated_at=1)
            with patch("doctor.time.time", return_value=1000):
                self.assertFalse(doctor._check_unified_database(env, doctor.RealFilesystem()).ok)
                store.acquire_runner_lease("worker", now=1000)
                self.assertFalse(doctor._check_unified_database(env, doctor.RealFilesystem()).ok)
                store.set_runtime_state("task_runner", "running", updated_at=1000)
                self.assertTrue(doctor._check_unified_database(env, doctor.RealFilesystem()).ok)
                store.set_runtime_state("task_runner", "stopped", updated_at=1000)
                self.assertFalse(doctor._check_unified_database(env, doctor.RealFilesystem()).ok)

    def test_unified_database_check_survives_tuple_runtime_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            from app.unified_migration import migrate_legacy_databases
            from tests.fixtures.legacy_databases import build_legacy_databases

            fixture = build_legacy_databases(tmp)
            unified = Path(tmp) / "cms-tg-ingest.db"
            migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, unified)
            import sqlite3

            with sqlite_connection(unified) as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO runtime_state (key, value, updated_at) VALUES ('task_runner', '{}', 1)"
                )
            env = {
                "TG_BOT_TOKEN": "123456:secret-token",
                "TG_ALLOWED_CHAT_ID": "464100862",
                "CMS_BASE_URL": "http://cms:9527",
                "CMS_USERNAME": "user",
                "CMS_PASSWORD": "secret-password",
                "DATABASE_PATH": str(unified),
                "BACKUP_DIR": str(Path(tmp) / "backups"),
                "STRM_SOURCE_ROOTS": tmp,
            }
            Path(tmp, "backups").mkdir()
            report = doctor.run_checks(env=env)
            item = next(entry for entry in report.items if entry.name == "unified_database")
            self.assertTrue(item.ok, item.message)
            self.assertIn("write_gate=closed", item.message)
            self.assertIn("runner_heartbeat=1", item.message)


if __name__ == "__main__":
    unittest.main()
