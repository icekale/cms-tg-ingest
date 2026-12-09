import gc
import sqlite3
import tempfile
import threading
import unittest
import warnings
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import bridge
from app.backup import BackupScheduler, backup_sqlite_databases, start_backup_loop
from app.config import Config
from app.cms_cloud_index import CmsCloudDataIndex
from app.hdhive_cards import TmdbDetailCache
from app.task_store import TaskStore


class _TrackingConnection:
    def __init__(self, path: str | Path, *, fail_backup: bool = False):
        self.path = Path(path)
        self.closed = False
        self.fail_backup = fail_backup

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def backup(self, target):
        if self.fail_backup:
            raise sqlite3.DatabaseError("forced backup failure")
        target.path.write_bytes(b"backup")

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        self.closed = True


class BackupTests(unittest.TestCase):
    def _make_database(self, path: Path, value: str = "ok") -> None:
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE values_table (value TEXT NOT NULL)")
            connection.execute("INSERT INTO values_table (value) VALUES (?)", (value,))
            connection.commit()

    def test_backup_closes_source_and_target_on_success_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            destination = root / "backups"
            self._make_database(source)
            connections = []
            fail_backup = False

            def connect(path, *args, **kwargs):
                tracked = _TrackingConnection(path, fail_backup=fail_backup)
                connections.append(tracked)
                return tracked

            with patch("app.backup.sqlite3.connect", side_effect=connect), patch(
                "app.backup.sqlite_quick_check", create=True
            ):
                succeeded = backup_sqlite_databases([source], destination, now=1_735_689_600.0)
                fail_backup = True
                failed = backup_sqlite_databases([source], destination, now=1_735_689_601.0)

            self.assertEqual(succeeded.status, "succeeded")
            self.assertEqual(failed.status, "failed")
            self.assertEqual(len(connections), 4)
            closed = [connection.closed for connection in connections]
            self.assertTrue(all(closed))

    def test_repeated_short_lived_sqlite_calls_do_not_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cms_db = root / "cms-online.db"
            with closing(sqlite3.connect(cms_db)) as connection:
                connection.execute(
                    "CREATE TABLE cloud_data (fid TEXT PRIMARY KEY, pid TEXT, name TEXT, is_dir INTEGER)"
                )
                connection.commit()
            source = root / "tasks.db"
            self._make_database(source)
            index = CmsCloudDataIndex(cms_db)
            cache = TmdbDetailCache(root / "cache.db")

            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)
                for _ in range(25):
                    index.has_file_id("missing")
                    cache.get("tv", "1416", lambda: {"id": 1416})
                    backup_sqlite_databases([source], root / "backups", now=1_735_689_600.0)
                gc.collect()

    def test_backup_creates_readable_online_sqlite_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            destination = root / "backups"
            self._make_database(source, "snapshot")

            result = backup_sqlite_databases(
                [source],
                destination,
                now=1_735_689_600.0,
                retention_days=14,
            )

            self.assertEqual(result.status, "succeeded")
            self.assertEqual(len(result.files), 1)
            backup_path = Path(result.files[0])
            self.assertTrue(backup_path.exists())
            with closing(sqlite3.connect(backup_path)) as connection:
                value = connection.execute("SELECT value FROM values_table").fetchone()[0]
            self.assertEqual(value, "snapshot")

    def test_backup_rejects_duplicate_derived_names_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "one" / "state.db"
            two = root / "two" / "state.db"
            destination = root / "backups"
            one.parent.mkdir()
            two.parent.mkdir()
            self._make_database(one, "one")
            self._make_database(two, "two")

            result = backup_sqlite_databases([one, two], destination, now=1_735_689_600.0)

            self.assertEqual(result.status, "failed")
            self.assertEqual(result.files, [])
            self.assertIn(str(one), result.error)
            self.assertIn(str(two), result.error)
            self.assertEqual(list(destination.glob("state-*.db")), [])

    def test_backup_uses_stable_mapping_names_for_same_stem_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "one" / "state.db"
            two = root / "two" / "state.db"
            destination = root / "backups"
            one.parent.mkdir()
            two.parent.mkdir()
            self._make_database(one, "one")
            self._make_database(two, "two")

            result = backup_sqlite_databases(
                {"submissions": one, "tasks": two},
                destination,
                now=1_735_689_600.0,
            )

            self.assertEqual(result.status, "succeeded")
            self.assertEqual(len(result.files), 2)
            backup_paths = [Path(path) for path in result.files]
            self.assertTrue(any(path.name.startswith("submissions-") for path in backup_paths))
            self.assertTrue(any(path.name.startswith("tasks-") for path in backup_paths))
            values = {}
            for path in backup_paths:
                with closing(sqlite3.connect(path)) as connection:
                    values[path.name.split("-", 1)[0]] = connection.execute(
                        "SELECT value FROM values_table"
                    ).fetchone()[0]
            self.assertEqual(values, {"submissions": "one", "tasks": "two"})

    def test_backup_does_not_publish_unverified_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            destination = root / "backups"
            self._make_database(source)

            with patch(
                "app.backup.sqlite_quick_check",
                side_effect=sqlite3.DatabaseError("corrupt snapshot"),
                create=True,
            ):
                result = backup_sqlite_databases([source], destination, now=1_735_689_600.0)

            self.assertEqual(result.status, "failed")
            self.assertEqual(result.files, [])
            self.assertIn("corrupt snapshot", result.error)
            self.assertEqual(list(destination.glob("tasks-*.db")), [])
            self.assertEqual(list(destination.glob("*.tmp")), [])

    def test_backup_reports_missing_source_without_discarding_existing_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            missing = root / "submissions.db"
            destination = root / "backups"
            self._make_database(source)

            result = backup_sqlite_databases(
                [source, missing],
                destination,
                now=1_735_689_600.0,
                retention_days=14,
            )

            self.assertEqual(result.status, "partial")
            self.assertEqual(result.skipped, [str(missing)])
            self.assertEqual(len(result.files), 1)

    def test_backup_retention_preserves_unrelated_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            destination = root / "backups"
            destination.mkdir()
            self._make_database(source)
            old_backup = destination / "tasks-20260101T000000Z.db"
            old_backup.write_bytes(b"old")
            unrelated = destination / "keep-me.db"
            unrelated.write_bytes(b"keep")

            backup_sqlite_databases(
                [source],
                destination,
                now=1_769_904_000.0,
                retention_days=14,
            )

            self.assertFalse(old_backup.exists())
            self.assertTrue(unrelated.exists())

    def test_failed_and_missing_sources_keep_last_snapshots_during_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "backups"
            sources = {name: root / f"{name}.db" for name in ("healthy", "broken", "missing")}
            for name, path in sources.items():
                self._make_database(path, name)
            start = 1_735_689_600.0
            first = backup_sqlite_databases(sources, destination, now=start)
            original = dict(zip(sources, map(Path, first.files)))
            sources["broken"].write_bytes(b"corrupt database")
            sources["missing"].unlink()
            later = start + 15 * 86400
            failed = backup_sqlite_databases({"broken": sources["broken"]}, destination, now=later)
            self.assertEqual(failed.status, "failed")
            self.assertTrue(all(path.is_file() for path in original.values()))
            partial = backup_sqlite_databases(sources, destination, now=later)
            self.assertEqual(partial.status, "partial")
            self.assertFalse(original["healthy"].exists())
            for name in ("missing", "broken"):
                with closing(sqlite3.connect(original[name])) as snapshot:
                    self.assertEqual(snapshot.execute("SELECT value FROM values_table").fetchone()[0], name)

    def test_failed_retries_reset_on_scheduler_local_midnight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.db"
            source.write_bytes(b"corrupt database")
            store = TaskStore(root / "state.db")
            scheduler = BackupScheduler(store, [source], root / "backup", run_time="00:00", timezone_name="Asia/Shanghai")
            # 15:59 UTC is 23:59 local. Calls on both sides of the local midnight share a UTC date.
            before_midnight = 1_735_689_600.0 + 15 * 3600 + 59 * 60
            for start in (before_midnight, before_midnight + 60):
                for second in range(4):
                    self.assertEqual(scheduler.run_if_due(now=start + second).status, "failed")
                self.assertIsNone(scheduler.run_if_due(now=start + 5))

    def test_scheduler_persists_last_backup_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            self._make_database(source)
            store = TaskStore(root / "state.db")
            scheduler = BackupScheduler(
                store,
                [source],
                root / "backups",
                run_time="03:30",
                timezone_name="Asia/Shanghai",
                retention_days=14,
            )

            result = scheduler.run_once(now=1_735_689_600.0)

            self.assertEqual(result.status, "succeeded")
            state = store.get_runtime_state("backup_last_result")
            self.assertIsNotNone(state)
            self.assertIn('"status": "succeeded"', state["value"])

    def test_scheduler_retries_after_failed_backup_on_the_same_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            self._make_database(source)
            destination = root / "backups"
            destination.write_text("not a directory", encoding="utf-8")
            store = TaskStore(root / "state.db")
            scheduler = BackupScheduler(
                store,
                [source],
                destination,
                run_time="03:30",
                timezone_name="Asia/Shanghai",
            )

            failed = scheduler.run_if_due(now=1_735_689_600.0)
            self.assertIsNotNone(failed)
            self.assertEqual(failed.status, "failed")

            scheduler.destination = root / "backups-fixed"
            retried = scheduler.run_if_due(now=1_735_689_600.0)
            self.assertIsNotNone(retried)
            self.assertEqual(retried.status, "succeeded")

    def test_scheduler_retries_after_partial_backup_on_the_same_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tasks.db"
            late_source = root / "submissions.db"
            self._make_database(source)
            store = TaskStore(root / "state.db")
            scheduler = BackupScheduler(
                store,
                {"tasks": source, "submissions": late_source},
                root / "backups",
                run_time="03:30",
                timezone_name="Asia/Shanghai",
            )

            partial = scheduler.run_if_due(now=1_735_689_600.0)
            self._make_database(late_source)
            retried = scheduler.run_if_due(now=1_735_689_600.0)

            self.assertEqual(partial.status, "partial")
            self.assertIsNotNone(retried)
            self.assertEqual(retried.status, "succeeded")

    def test_backup_loop_survives_failure_state_persistence_error(self):
        stop_event = threading.Event()

        class FailingStore:
            def set_runtime_state(self, *args, **kwargs):
                raise sqlite3.OperationalError("state database unavailable")

        class Scheduler:
            store = FailingStore()
            calls = 0

            def run_if_due(self):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("backup failed")
                stop_event.set()
                return None

        scheduler = Scheduler()
        with patch.object(stop_event, "wait", side_effect=lambda _timeout: stop_event.is_set()):
            thread = start_backup_loop(scheduler, stop_event, interval_seconds=1)
            thread.join(1)

        self.assertFalse(thread.is_alive())
        self.assertEqual(scheduler.calls, 2)

    def test_backup_loop_backs_off_after_partial_result(self):
        stop_event = threading.Event()
        wait_seconds = []

        class Scheduler:
            def run_if_due(self):
                return type("Result", (), {"status": "partial", "error": "missing source", "files": []})()

        def stop_after_wait(timeout):
            wait_seconds.append(timeout)
            stop_event.set()
            return True

        with patch.object(stop_event, "wait", side_effect=stop_after_wait):
            thread = start_backup_loop(Scheduler(), stop_event, interval_seconds=30)
            thread.join(1)

        self.assertFalse(thread.is_alive())
        self.assertEqual(wait_seconds, [3600])

    def test_bridge_builds_scheduler_for_unified_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = Config(
                tg_bot_token="token",
                tg_allowed_chat_id="chat",
                cms_base_url="http://cms",
                cms_username="user",
                cms_password="pass",
                database_path=str(root / "tasks.db"),
                backup_dir=str(root / "backups"),
                backup_time="04:10",
                backup_timezone="UTC",
                backup_retention_days=9,
                backup_enabled=True,
            )
            store = TaskStore(config.database_path)

            scheduler = bridge.create_backup_scheduler(config, store)

            self.assertEqual(scheduler.sources, (Path(config.database_path),))
            self.assertEqual(
                scheduler.named_sources,
                {"cms-tg-ingest": Path(config.database_path)},
            )
            self.assertEqual(scheduler.destination, Path(config.backup_dir))
            self.assertEqual(scheduler.run_time.hour, 4)
            self.assertEqual(scheduler.run_time.minute, 10)
            self.assertEqual(scheduler.retention_days, 9)
            self.assertTrue(scheduler.enabled)


if __name__ == "__main__":
    unittest.main()
