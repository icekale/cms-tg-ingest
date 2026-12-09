from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.models import StageResult, TaskStage, TaskStatus
from app.task_runner import TaskRunner
from app.task_store import TaskStore


class RunnerRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "tasks.db"
        self.store = TaskStore(self.db)
        self.clock = 100.0

    def new_task(self, code="one"):
        return self.store.upsert_task(code, "", f"fixture://{code}")

    def command_row(self, command_id):
        with self.store._connection() as conn:
            return dict(conn.execute("SELECT * FROM task_commands WHERE id=?", (command_id,)).fetchone())

    def runner(self, workflow=None, owner="a", store=None):
        return TaskRunner(store or self.store, workflow or Mock(), worker_id=owner, now=lambda: self.clock)

    def test_takeover_stops_old_heartbeat_and_discards_inflight_stage(self):
        first, second = self.new_task(), self.new_task("two")
        for task in (first, second):
            self.store.enqueue_task(task.id, TaskStage.ORGANIZING, next_run_at=0)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def stage(task):
            calls.append(task.id)  # Represents an already-issued external request.
            entered.set()
            self.assertTrue(release.wait(4))
            return StageResult.complete("late result")

        a = self.runner(SimpleNamespace(run_stage=stage))
        b = TaskStore(self.db)
        with patch("app.task_runner._HEARTBEAT_INTERVAL_SECONDS", 0.02):
            a.start()
            try:
                self.assertTrue(entered.wait(2))
                self.store.enqueue_command(second.id, "retry", {}, idempotency_key="new-work")
                self.assertIsNotNone(b.acquire_runner_lease("b", now=self.clock + 31))
                self.assertTrue(a._stop.wait(2), "old heartbeat did not stop the runner")
            finally:
                release.set()
                a.stop(join_timeout=2)
        self.assertFalse(a._thread.is_alive())
        self.assertEqual(calls, [first.id])
        self.assertEqual(b.find_task(first.id).status, TaskStatus.NEEDS_ACTION)
        self.assertEqual(b.find_task(second.id).status, TaskStatus.PENDING)
        self.assertEqual(b.claim_next_command("b", now=self.clock + 32)["idempotency_key"], "new-work")
        self.assertFalse(any(e["message"] == "late result" for e in b.list_events(first.id)))

    def test_expired_runner_without_successor_cannot_renew_or_commit(self):
        task = self.new_task()
        self.store.enqueue_task(task.id, next_run_at=0)
        def stage(_):
            self.clock += 40
            return StageResult.complete("must not commit")
        a = self.runner(SimpleNamespace(run_stage=stage))
        token = self.store.acquire_runner_lease("a", now=self.clock)
        self.assertTrue(token)
        a._runner_lease_token = token
        self.assertFalse(a.run_once())
        self.assertFalse(self.store.renew_runner_lease("a", token, now=self.clock))
        self.assertEqual(self.store.find_task(task.id).status, TaskStatus.NEEDS_ACTION)
        self.assertFalse(a.run_once())

    def test_stopped_runner_keeps_lease_until_blocked_stage_exits(self):
        task = self.new_task()
        self.store.enqueue_task(task.id, next_run_at=0)
        entered, release = threading.Event(), threading.Event()
        def block(_):
            entered.set()
            self.assertTrue(release.wait(4))
            return StageResult.complete("drained")
        a = self.runner(SimpleNamespace(run_stage=block))
        a.start()
        try:
            self.assertTrue(entered.wait(2))
            a.stop(join_timeout=0)
            self.assertIsNone(self.store.acquire_runner_lease("b", now=self.clock))
        finally:
            release.set()
            a.stop(join_timeout=2)
        self.assertIsNotNone(self.store.acquire_runner_lease("b", now=self.clock))

    def test_crash_during_database_command_rolls_back_task_and_ack(self):
        task = self.new_task()
        self.store.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, "previous")
        self.store.write_facts(task.id, share={"own_share_code":"previous"})
        c = self.store.enqueue_command(task.id, "reprocess", {}, idempotency_key="retry-one")
        a = self.runner()
        with patch.object(self.store, "complete_command", side_effect=SystemExit("before ack")):
            with self.assertRaises(SystemExit):
                a.run_once()
        old = self.command_row(c["id"])
        b = TaskStore(self.db)
        self.assertEqual(b.find_task(task.id).status, TaskStatus.SUCCEEDED)
        self.assertEqual(b.workflow_facts(task.id)["own_share_code"], "previous")
        self.assertIsNone(b.claim_next_command("b", now=self.clock + 1))
        self.clock += 301
        self.assertTrue(self.runner(owner="b", store=b).run_once())
        self.assertEqual(b.find_task(task.id).metadata["operation_generation"], 1)
        self.assertEqual(self.command_row(c["id"])["status"], "completed")
        self.assertFalse(b.complete_command(c["id"], old["claim_token"], result={"late": True}))
        self.assertFalse(b.fail_command(c["id"], old["claim_token"], "late"))

    def create_invalidation(self, *, requested_code="old", destination=None):
        task = self.new_task()
        library = self.root / "library"
        dest = destination or library / "Series"
        dest.mkdir(parents=True, exist_ok=True)
        old, live = dest / "E01.strm", dest / "E02.strm"
        old.write_text("http://cms/s/old_1212_episode1", encoding="utf-8")
        live.write_text("http://cms/s/live_3434_episode2", encoding="utf-8")
        self.store.write_facts(task.id, share={"own_share_code": "old", "own_share_receive_code": "1212"},
                               move={"dest_path": str(dest), "move_status":"moved"})
        c = self.store.enqueue_command(task.id, "invalidate_share", {
            "observed_state":"unavailable", "own_share_code":requested_code, "own_share_receive_code":"1212",
        }, idempotency_key="invalid-one")
        workflow = SimpleNamespace(move_config=SimpleNamespace(library_roots={"tv": library}))
        return task, c, old, live, self.runner(workflow)

    def test_crash_after_external_effect_requires_review_without_replay(self):
        task, c, old, live, a = self.create_invalidation()
        invalidate = a._invalidate_share
        def crash(facts):
            self.assertEqual(invalidate(facts), 1)
            raise SystemExit("after unlink")
        with patch.object(a, "_invalidate_share", side_effect=crash):
            with self.assertRaises(SystemExit):
                a.run_once()
        self.assertFalse(old.exists())
        self.assertTrue(live.exists())
        old.write_text("http://cms/s/old_1212_rebuilt", encoding="utf-8")
        self.clock += 301
        b = TaskStore(self.db)
        self.assertFalse(self.runner(a.workflow, "b", b).run_once())
        self.assertTrue(old.exists(), "an uncertain effect must not be replayed")
        row = self.command_row(c["id"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(json.loads(row["result_json"])["reason"], "manual_review_required")
        self.assertEqual(b.workflow_facts(task.id)["move_status"], "moved")

    def test_observation_of_old_identity_cannot_invalidate_replacement(self):
        task, c, old, live, a = self.create_invalidation(requested_code="retired")
        self.assertTrue(a.run_once())
        self.assertEqual(json.loads(self.command_row(c["id"])["result_json"])["reason"], "obsolete_observation")
        self.assertTrue(old.is_file() and live.is_file())
        self.assertEqual(self.store.workflow_facts(task.id)["move_status"], "moved")

    def test_library_root_itself_is_never_cleaned(self):
        task, c, old, live, a = self.create_invalidation(destination=self.root / "library")
        self.assertTrue(a.run_once())
        self.assertTrue(old.is_file() and live.is_file())
        self.assertEqual(self.command_row(c["id"])["status"], "failed")
        self.assertEqual(self.store.workflow_facts(task.id)["move_status"], "moved")
