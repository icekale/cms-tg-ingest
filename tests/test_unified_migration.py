from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from app.database import Database
from app.sqlite_utils import sqlite_connection
from app.unified_migration import MigrationError, migrate_legacy_databases, validate_unified_database
from tests.fixtures.legacy_databases import build_legacy_databases

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI = REPO_ROOT / "scripts" / "migrate_unified_db.py"


def load_task_ids(path: Path) -> set[int]:
    with sqlite_connection(path) as conn:
        return {int(row[0]) for row in conn.execute("SELECT id FROM tasks")}


def load_task(path: Path, task_id: int) -> dict:
    with sqlite_connection(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return dict(row)


def load_legacy_map(path: Path, legacy_submission_id: int) -> int:
    with sqlite_connection(path) as conn:
        row = conn.execute(
            "SELECT task_id FROM legacy_submission_map WHERE legacy_submission_id = ?",
            (legacy_submission_id,),
        ).fetchone()
    return int(row[0])


class UnifiedMigrationTests(unittest.TestCase):
    def test_imports_matched_and_synthetic_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            output = Path(tmp) / "cms-tg-ingest.db"
            report = migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, output)
            self.assertEqual(report.matched_submissions, 2)
            self.assertEqual(report.synthetic_tasks, 1)
            self.assertEqual(report.unmapped_rows, 0)
            self.assertEqual(report.foreign_key_errors, ())
            self.assertEqual(load_task_ids(output), {10, 20, 30, 31})
            matched = load_task(output, 10)
            self.assertEqual(matched["tmdb_id"], "100")
            self.assertEqual(matched["category"], "华语电影")
            metadata = json.loads(matched["metadata_json"])
            self.assertEqual(metadata["submission_id"], 10)
            self.assertIsNone(matched["submission_id"])
            with sqlite_connection(output) as conn:
                media = conn.execute("SELECT cms_submission_status FROM task_media WHERE task_id = 10").fetchone()
                share = conn.execute("SELECT workflow_phase FROM task_shares WHERE task_id = 10").fetchone()
                mapped_id = conn.execute("SELECT legacy_submission_id FROM legacy_submission_map WHERE task_id = 10").fetchone()[0]
            self.assertEqual(media[0], "cleaned")
            self.assertEqual(share[0], "")
            self.assertEqual(mapped_id, 1)
            synthetic = load_task(output, 31)
            self.assertFalse(synthetic["is_executable"])
            self.assertEqual(synthetic["category"], "华语电影")
            self.assertEqual(synthetic["title"], "History Only")
            self.assertEqual(load_legacy_map(output, legacy_submission_id=9), 31)
            with sqlite_connection(output) as conn:
                conn.row_factory = sqlite3.Row
                archive = conn.execute(
                    "SELECT payload_json, checksum FROM legacy_submission_archive WHERE legacy_submission_id = 9"
                ).fetchone()
                event_ids = [int(row[0]) for row in conn.execute("SELECT id FROM task_events")]
                operation = conn.execute("SELECT id, operation_key, request_json FROM task_operations").fetchone()
            payload = json.loads(archive["payload_json"])
            self.assertEqual(payload["share_code"], "xyz")
            self.assertEqual(archive["checksum"], report.logical_checksums["legacy_submission_archive_row:9"])
            self.assertEqual(event_ids, [100])
            self.assertEqual(int(operation["id"]), 7)
            self.assertEqual(json.loads(operation["request_json"])["share_code"], "abc")

    def test_concurrent_publish_preserves_winner_and_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            output = Path(tmp) / "published.db"
            original_link = os.link
            publishers = Barrier(2)

            def publish(source, target):
                self.assertEqual(Path(target), output)
                self.assertFalse(output.exists())
                self.assertEqual(validate_unified_database(source)["write_gate"], "closed")
                publishers.wait(timeout=10)
                original_link(source, target)

            with patch("app.unified_migration.os.link", side_effect=publish), ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(migrate_legacy_databases, fixture.tasks_db, fixture.submissions_db, output) for _ in range(2)]
                successes = [f.result() for f in futures if f.exception() is None]
                failures = [f.exception() for f in futures if f.exception() is not None]
            self.assertEqual(len(successes), 1)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], MigrationError)
            self.assertEqual(validate_unified_database(output)["migration_id"], successes[0].migration_id)
            self.assertEqual(load_task_ids(output), {10, 20, 30, 31})

    def test_crash_before_publication_leaves_final_path_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            output = Path(tmp) / "published.db"
            script = (
                "import os, sys\nfrom app.unified_migration import migrate_legacy_databases\n"
                "os.link = lambda *args: os._exit(37)\nmigrate_legacy_databases(*sys.argv[1:])"
            )
            result = subprocess.run([sys.executable, "-B", "-c", script, str(fixture.tasks_db), str(fixture.submissions_db), str(output)], cwd=REPO_ROOT)
            self.assertEqual(result.returncode, 37)
            self.assertFalse(output.exists())
            report = migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, output)
            self.assertEqual(report.destination_counts["tasks"], 4)

    def test_swapped_inputs_and_missing_required_column_fail_before_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            output = Path(tmp) / "published.db"
            with self.assertRaisesRegex(MigrationError, "missing required legacy table"):
                migrate_legacy_databases(fixture.submissions_db, fixture.tasks_db, output)
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute("ALTER TABLE tasks RENAME COLUMN source_key TO wrong_key")
            with self.assertRaisesRegex(MigrationError, "source_key"):
                migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, output)
            self.assertFalse(output.exists())

    def test_migration_id_tracks_committed_wal_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            with sqlite_connection(fixture.tasks_db) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                before = migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, Path(tmp) / "before.db")
                main_bytes = fixture.tasks_db.read_bytes()
                writer.execute("UPDATE tasks SET title='only in WAL' WHERE id=10")
                writer.commit()
                self.assertEqual(fixture.tasks_db.read_bytes(), main_bytes)
                after = migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, Path(tmp) / "after.db")
                again = migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, Path(tmp) / "again.db")
            self.assertNotEqual(before.migration_id, after.migration_id)
            self.assertEqual(after.migration_id, again.migration_id)
            self.assertEqual(after.source_hashes["submissions"], before.source_hashes["submissions"])
            self.assertEqual(load_task(Path(tmp) / "after.db", 10)["title"], "only in WAL")

    def test_legacy_phase_and_accepted_status_survive_without_share_or_cms_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            with sqlite_connection(fixture.submissions_db) as conn:
                conn.execute("UPDATE submissions SET workflow_phase='auto_organize_submitted', status='submitted_no_task_id', cms_task_id=NULL, own_share_file_id=NULL, own_share_code=NULL WHERE id=1")
            output = Path(tmp) / "unified.db"
            migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, output)
            with sqlite_connection(output) as conn:
                self.assertEqual(conn.execute("SELECT workflow_phase FROM task_shares WHERE task_id=10").fetchone()[0], "auto_organize_submitted")
                statuses = dict(conn.execute("SELECT task_id, cms_submission_status FROM task_media"))
            self.assertEqual(statuses[10], "submitted_no_task_id")
            self.assertEqual(statuses[30], "")
            self.assertEqual(statuses[31], "")

    def test_fresh_db_reports_same_gate_as_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Database(Path(tmp) / "fresh.db")
            database.initialize()
            self.assertEqual(validate_unified_database(database.path)["write_gate"], database.write_gate())

    def _migrate_expecting_abort(self, mutate) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            mutate(fixture)
            output = Path(tmp) / "cms-tg-ingest.db"
            with self.assertRaises(MigrationError):
                migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, output)
            self.assertFalse(output.exists())

    def test_aborts_duplicate_source_identity(self):
        def mutate(fixture):
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute("CREATE TABLE tasks_copy AS SELECT * FROM tasks")
                conn.execute("DROP TABLE tasks")
                conn.execute("ALTER TABLE tasks_copy RENAME TO tasks")
                conn.execute("UPDATE tasks SET source_key = 'share:abc:1111' WHERE id = 20")

        self._migrate_expecting_abort(mutate)

    def test_aborts_conflicting_typed_and_json_links(self):
        def mutate(fixture):
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute("UPDATE tasks SET submission_id = 2, metadata_json = '{\"submission_id\": 1}' WHERE id = 10")

        self._migrate_expecting_abort(mutate)

    def test_aborts_two_tasks_claiming_one_submission(self):
        def mutate(fixture):
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute("UPDATE tasks SET submission_id = 1 WHERE id IN (10, 20)")

        self._migrate_expecting_abort(mutate)

    def test_aborts_linked_identity_mismatch(self):
        def mutate(fixture):
            with sqlite_connection(fixture.submissions_db) as conn:
                conn.execute("UPDATE submissions SET share_code = 'nope' WHERE id = 1")

        self._migrate_expecting_abort(mutate)

    def test_aborts_orphan_event(self):
        def mutate(fixture):
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute(
                    "INSERT INTO task_events (id, task_id, stage, status, message, created_at) VALUES (101, 999, 'received', 'pending', 'x', 1)"
                )

        self._migrate_expecting_abort(mutate)

    def test_aborts_malformed_source_identity(self):
        def mutate(fixture):
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute("UPDATE tasks SET source_key = '' WHERE id = 30")

        self._migrate_expecting_abort(mutate)

    def test_aborts_duplicate_operation_key_with_different_request(self):
        def mutate(fixture):
            with sqlite_connection(fixture.tasks_db) as conn:
                conn.execute("ALTER TABLE task_operations RENAME TO task_operations_old")
                conn.execute(
                    """
                    CREATE TABLE task_operations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id INTEGER NOT NULL,
                        operation_key TEXT NOT NULL,
                        operation_type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        request_json TEXT NOT NULL DEFAULT '{}',
                        result_json TEXT NOT NULL DEFAULT '{}',
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        started_at REAL NOT NULL DEFAULT 0,
                        finished_at REAL NOT NULL DEFAULT 0,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute("INSERT INTO task_operations SELECT * FROM task_operations_old")
                conn.execute(
                    """
                    INSERT INTO task_operations (
                        id, task_id, operation_key, operation_type, status, request_json, created_at, updated_at
                    ) VALUES (8, 10, 'receive:abc', 'receive_share', 'succeeded', '{"share_code":"other"}', 1, 1)
                    """
                )

        self._migrate_expecting_abort(mutate)

    def test_aborts_unmapped_legacy_submission_column(self):
        def mutate(fixture):
            with sqlite_connection(fixture.submissions_db) as conn:
                conn.execute("ALTER TABLE submissions ADD COLUMN mystery_flag TEXT")

        self._migrate_expecting_abort(mutate)

    def test_aborts_if_synthetic_task_would_be_runnable(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            output = Path(tmp) / "cms-tg-ingest.db"
            with patch("app.unified_migration.SYNTHETIC_EXECUTABLE", 1):
                with self.assertRaises(MigrationError):
                    migrate_legacy_databases(fixture.tasks_db, fixture.submissions_db, output)
            self.assertFalse(output.exists())


class UnifiedMigrationCliTests(unittest.TestCase):
    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        return subprocess.run(
            [sys.executable, str(CLI), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
        )

    def test_cli_writes_report_and_one_way_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            output = Path(tmp) / "cms-tg-ingest.db"
            report = Path(tmp) / "report.json"
            result = self._run(
                [
                    "--tasks",
                    str(fixture.tasks_db),
                    "--submissions",
                    str(fixture.submissions_db),
                    "--output",
                    str(output),
                    "--report",
                    str(report),
                ]
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(report.is_file())
            self.assertEqual(oct(report.stat().st_mode & 0o777), oct(0o600))
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["matched_submissions"], 2)
            self.assertNotIn("115cdn.com", result.stdout)
            self.assertNotIn("115cdn.com", result.stderr)
            refused = self._run(
                [
                    "--tasks",
                    str(fixture.tasks_db),
                    "--submissions",
                    str(fixture.submissions_db),
                    "--output",
                    str(output),
                    "--report",
                    str(Path(tmp) / "report2.json"),
                ]
            )
            self.assertEqual(refused.returncode, 2)
            printed = self._run(["--validate", str(output), "--print-migration-id"])
            self.assertEqual(printed.returncode, 0, printed.stderr)
            migration_id = printed.stdout.strip()
            self.assertTrue(migration_id)
            self.assertEqual(self._run(["--open-runner-gate", str(output), "--migration-id", migration_id]).returncode, 0)
            self.assertEqual(self._run(["--open-intake-gate", str(output), "--migration-id", migration_id]).returncode, 0)
            self.assertEqual(self._run(["--open-runner-gate", str(output), "--migration-id", migration_id]).returncode, 2)

    def test_report_cannot_clobber_database_aliases_or_existing_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = build_legacy_databases(tmp)
            output = root / "unified.db"
            symlink = root / "soft-link"
            symlink.symlink_to(fixture.tasks_db)
            hardlink = root / "hard-link"
            os.link(fixture.submissions_db, hardlink)
            existing = root / "existing.json"
            existing.write_text("preserve me", encoding="utf-8")
            original = [path.read_bytes() for path in (fixture.tasks_db, fixture.submissions_db)]
            for path in (fixture.tasks_db, fixture.submissions_db, symlink, hardlink, output, Path(f"{output}-wal"), existing):
                with self.subTest(report=path.name):
                    result = self._run(["--tasks", str(fixture.tasks_db), "--submissions", str(fixture.submissions_db), "--output", str(output), "--report", str(path)])
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(output.exists())
            self.assertEqual(existing.read_text(encoding="utf-8"), "preserve me")
            self.assertEqual([path.read_bytes() for path in (fixture.tasks_db, fixture.submissions_db)], original)

    def test_cli_exits_nonzero_on_ambiguous_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = build_legacy_databases(tmp)
            with sqlite_connection(fixture.submissions_db) as conn:
                conn.execute("ALTER TABLE submissions ADD COLUMN mystery_flag TEXT")
            output = Path(tmp) / "cms-tg-ingest.db"
            result = self._run(
                [
                    "--tasks",
                    str(fixture.tasks_db),
                    "--submissions",
                    str(fixture.submissions_db),
                    "--output",
                    str(output),
                    "--report",
                    str(Path(tmp) / "report.json"),
                ]
            )
            self.assertEqual(result.returncode, 2)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
