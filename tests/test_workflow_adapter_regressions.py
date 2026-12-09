import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge
from app.config import MoveConfig, SelfShareConfig
from app.database import Database
from app.models import TaskStage, TaskStatus
from app.task_runner import StageOutcome, TaskRunner
from app.task_store import TaskStore, WorkflowRowAdapter
from app.workflows.direct import DirectTaskWorkflow
from app.workflows.self_share import BridgeSelfShareTaskWorkflow


class Cms:
    def __init__(self):
        self.add_calls = []
        self.organize_calls = 0
        self.lookup = []

    def run_auto_organize(self):
        self.organize_calls += 1

    def add_share_down(self, url):
        self.add_calls.append(url)
        return {"data": {"id": "cms-direct-1", "name": "Direct Movie"}}

    def get_share_down_by_key(self, _key):
        return self.lookup.pop(0) if self.lookup else {}


class WorkflowAdapterRegressions(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.tasks = TaskStore(self.root / "tasks.db")
        self.adapter = WorkflowRowAdapter(self.tasks)

    def tearDown(self):
        self.temporary.cleanup()

    def _completed_tv(self):
        url = "https://115cdn.com/s/old?password=1212"
        row = self.adapter.upsert_submission(bridge.ShareKey("old", "1212"), url, "done", title="Series {tmdb-273114}")
        recognition = {"ok": True, "title": "Series {tmdb-273114}", "tmdb_id": "273114", "type": "tv", "category": "国产电视"}
        self.adapter.update_recognition(int(row["id"]), recognition, "selected")
        self.adapter.update_self_share(int(row["id"]), workflow_phase="cleanup_completed", own_share_code="old-share")
        self.adapter.update_category(int(row["id"]), "国产电视", "selected")
        task = self.tasks.find_task(int(row["id"]))
        return self.tasks.record_event(
            task.id,
            TaskStage.CLEANED,
            TaskStatus.SUCCEEDED,
            "cleaned",
            title=recognition["title"],
            tmdb_id="273114",
            category="国产电视",
            metadata_patch={"strm_mode": "shared", "submission_id": int(row["id"])},
        )

    def test_direct_workflow_posts_once_with_real_adapter_and_no_row_id_precondition(self):
        cms = Cms()
        task = self.tasks.upsert_task(
            "new-direct", "1212", "https://115cdn.com/s/new-direct?password=1212", strm_mode="direct"
        )
        workflow = DirectTaskWorkflow(cms, self.adapter, MoveConfig(source_roots=[], library_roots={}), task_store=self.tasks)

        first = workflow.run_stage(task)
        second = workflow.run_stage(task)

        self.assertEqual(first.outcome, StageOutcome.COMPLETE)
        self.assertEqual(second.outcome, StageOutcome.COMPLETE)
        self.assertEqual(cms.add_calls, [task.url])
        facts = self.tasks.workflow_facts(task.id)
        self.assertEqual(facts["cms_task_id"], "cms-direct-1")
        self.assertEqual(facts["cms_submission_status"], "submitted")

    def test_phase_persists_and_unified_series_update_is_atomic_and_idempotent(self):
        target = self._completed_tv()
        self.assertEqual(self.adapter.find_by_id(target.id)["workflow_phase"], "cleanup_completed")
        key = bridge.ShareKey("new-episode", "3434")
        url = "https://115cdn.com/s/new-episode?password=3434"
        old_child = self.tasks.upsert_task(key.share_code, key.receive_code, url)
        self.tasks.patch_metadata(old_child.id, {
            "poster_path": "/old-poster.jpg",
            "backdrop_path": "/old-backdrop.jpg",
            "overview": "old description",
            "genres": ["old"],
            "vote_average": 9.9,
            "release_date": "2000-01-01",
            "type": "movie",
        })
        self.adapter.write_facts(old_child.id, media={
            "poster_path": "/old-poster.jpg",
            "backdrop_path": "/old-backdrop.jpg",
            "release_date": "2000-01-01",
            "genres_json": '["old"]',
            "media_type": "movie",
        })

        with self.tasks._connection() as conn:
            conn.execute(
                "CREATE TRIGGER fail_child_event BEFORE INSERT ON task_events WHEN NEW.task_id != ? "
                "BEGIN SELECT RAISE(ABORT, 'injected rollback'); END".replace("?", str(target.id))
            )
        with self.assertRaises(sqlite3.IntegrityError):
            bridge.start_series_update_from_link(
                target, key, url, "chat-1", self.adapter, self.tasks, source="regression"
            )
        with self.tasks._connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
            old_media = conn.execute("SELECT poster_path FROM task_media WHERE task_id = ?", (old_child.id,)).fetchone()
            self.assertEqual(old_media[0], "/old-poster.jpg")
            conn.execute("DROP TRIGGER fail_child_event")

        child, outcome = bridge.start_series_update_from_link(
            target, key, url, "chat-1", self.adapter, self.tasks, source="regression"
        )
        repeated, repeated_outcome = bridge.start_series_update_from_link(
            target, key, url, "chat-1", self.adapter, self.tasks, source="regression"
        )

        self.assertEqual(outcome, "started")
        self.assertEqual(repeated_outcome, "already_started")
        self.assertEqual(repeated.id, child.id)
        self.assertEqual(child.metadata["series_update_parent_task_id"], target.id)
        self.assertEqual(child.metadata["submission_id"], child.id)
        self.assertEqual(child.metadata["update_requested_run"], 1)
        self.assertEqual(child.title, "Series {tmdb-273114}")
        self.assertEqual(child.tmdb_id, "273114")
        self.assertEqual(child.category, "国产电视")

        reopened_store = TaskStore(self.tasks.db_path)
        reopened = WorkflowRowAdapter(reopened_store)
        persisted = reopened_store.find_task(child.id)
        self.assertEqual(persisted.submission_id, child.id)
        self.assertEqual(persisted.metadata["type"], "tv")
        old_media_keys = {"poster_path", "backdrop_path", "overview", "genres", "vote_average", "release_date"}
        self.assertTrue(old_media_keys.isdisjoint(persisted.metadata))
        with reopened_store._connection() as conn:
            media = conn.execute(
                "SELECT poster_path, backdrop_path, release_date, genres_json, media_type "
                "FROM task_media WHERE task_id = ?", (child.id,),
            ).fetchone()
        self.assertEqual(tuple(media), ("", "", "", "[]", "tv"))
        child_facts = reopened.find_by_id(child.id)
        self.assertEqual(child_facts["workflow_phase"], "")
        self.assertEqual(child_facts["tmdb_id"], "273114")
        self.assertEqual(reopened.find_by_id(target.id)["workflow_phase"], "cleanup_completed")

    def test_series_update_rejects_legacy_metadata_owned_child(self):
        target = self._completed_tv()
        child = self.tasks.upsert_task("new", "1212", "https://115cdn.com/s/new?password=1212")
        self.tasks.patch_metadata(child.id, {"own_share_code": "legacy-own"})
        original = self.tasks.find_task(child.id)

        updated, result = bridge.start_series_update_from_link(
            target,
            bridge.ShareKey("new", "1212"),
            "https://115cdn.com/s/new?password=1212",
            "chat-1",
            self.adapter,
            self.tasks,
            source="regression",
        )

        self.assertIsNone(updated)
        self.assertEqual(result, "source_conflict")
        self.assertEqual(self.tasks.find_task(child.id), original)

    def shared_workflow(self, cms):
        share_root = self.root / 'share'
        return BridgeSelfShareTaskWorkflow(
            cms, None, 'chat', self.adapter, self.tasks, object(),
            SelfShareConfig(enabled=True, strm_root=share_root, auto_organize_retry_seconds=30),
            MoveConfig(source_roots=[share_root], library_roots={'国产电视': self.root / 'library'}),
            None, None, None, receive_cid='0',
        )

    def test_organizing_deferral_records_auto_organize_phase_once(self):
        cms = Cms()
        task = self.tasks.upsert_task('organize', '1212', 'url')
        self.tasks.enqueue_task(task.id, TaskStage.ORGANIZING, next_run_at=0,
                                metadata_patch={'intake_identity': {'files': []}})
        self.adapter.update_self_share(task.id, workflow_phase='received_to_pending')
        with mock.patch('app.workflows.self_share.schedule_post_organize_restore_guard'):
            for _ in range(3):
                result = self.shared_workflow(cms).run_stage(self.tasks.find_task(task.id))
                self.assertEqual(result.outcome, StageOutcome.DEFER)
                self.assertEqual(self.adapter.find_by_id(task.id)['workflow_phase'], 'auto_organize_submitted')
                self.tasks = TaskStore(self.tasks.db_path)
                self.adapter = WorkflowRowAdapter(self.tasks)
        self.assertEqual(cms.organize_calls, 1)

    def test_legacy_submission_id_collision_is_normalized_once_and_map_is_preserved(self):
        first = self.tasks.upsert_task("first", "1", "https://115cdn.com/s/first")
        second = self.tasks.upsert_task("second", "2", "https://115cdn.com/s/second")
        with self.tasks._connection() as conn:
            conn.execute("INSERT INTO legacy_submission_map (legacy_submission_id, task_id, imported_at) VALUES (2, ?, 1)", (first.id,))
            conn.execute("INSERT INTO legacy_submission_map (legacy_submission_id, task_id, imported_at) VALUES (1, ?, 1)", (second.id,))
            conn.execute(
                "UPDATE tasks SET submission_id = ?, metadata_json = ? WHERE id = ?",
                (2, json.dumps({"submission_id": 2, "note": "keep"}), first.id),
            )
            conn.execute(
                "UPDATE tasks SET submission_id = ?, metadata_json = ? WHERE id = ?",
                (1, json.dumps({"submission_id": 1}), second.id),
            )
            conn.execute("DELETE FROM runtime_state WHERE key = 'legacy_submission_id_task_id_normalized_v1'")

        Database(self.tasks.db_path).initialize()
        Database(self.tasks.db_path).initialize()
        with self.tasks._connection() as conn:
            rows = conn.execute("SELECT id, submission_id, metadata_json FROM tasks ORDER BY id").fetchall()
            links = conn.execute("SELECT legacy_submission_id, task_id FROM legacy_submission_map ORDER BY legacy_submission_id").fetchall()
        self.assertEqual([(int(row["id"]), int(row["submission_id"])) for row in rows], [(first.id, first.id), (second.id, second.id)])
        self.assertEqual([json.loads(row["metadata_json"])["submission_id"] for row in rows], [first.id, second.id])
        self.assertEqual([(int(row[0]), int(row[1])) for row in links], [(1, second.id), (2, first.id)])
        adapter = WorkflowRowAdapter(TaskStore(self.tasks.db_path))
        self.assertEqual(adapter.row_for_task(adapter._tasks.find_task(first.id))["id"], first.id)
        self.assertEqual(adapter.row_for_task(adapter._tasks.find_task(second.id))["id"], second.id)

    def test_restore_marker_does_not_invalidate_live_claim_or_stage_cas(self):
        task = self.tasks.upsert_task("restore", "", "https://115cdn.com/s/restore")
        self.adapter.update_self_share(task.id, own_share_code="own", own_share_file_name="Movie",
                                       workflow_phase="share_sync_submitted")
        self.adapter.update_move(task.id, "moved", dest_path=str(self.root / "library" / "Movie"),
                                 category_final="国产电视")
        self.tasks.enqueue_task(task.id, TaskStage.MOVED, next_run_at=0)
        cms = mock.Mock()
        clock = [100.0]
        runner = TaskRunner(self.tasks, self.shared_workflow(cms), worker_id="runner", now=lambda: clock[0])
        for _ in range(2):
            self.assertTrue(runner.run_once())
            current = self.tasks.find_task(task.id)
            self.assertEqual(current.current_stage, TaskStage.MOVED)
            self.assertEqual(current.claimed_by, "")  # the DEFER result passed the stage CAS
            self.assertGreater(current.next_run_at, clock[0])
            clock[0] = current.next_run_at
        cms.add_share115_sync_task.assert_called_once()
        facts = self.adapter.find_by_id(task.id)
        self.assertEqual(facts["workflow_phase"], "restore_share_sync_submitted")
        self.assertGreater(facts["restore_sync_claimed_at"], 0)


if __name__ == "__main__":
    unittest.main()
