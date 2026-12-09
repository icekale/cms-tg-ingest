from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import shutil
import sqlite3
import tempfile
import unittest

from app.clients.p115 import P115RiskControlError, P115WebClient
from app.cms_cloud_index import CmsCloudDataIndex
from app.media.intake_identity import collect_file_ids_under_dest, snapshot_files
from app.models import StageOutcome, TaskStage, TaskStatus
from app.task_runner import TaskRunner
from tests import test_bridge_task_engine as fixtures


class IntakeIndexRegressionTests(unittest.TestCase):
    def test_item_501_is_visible_to_cloud_discovery_and_season_identity(self):
        rows = [{"fid": str(n), "cid": "season", "n": f"Episode {n}.mkv"} for n in range(1, 502)]
        offsets = []

        def request(url, *, params, **kwargs):
            self.assertTrue(url.endswith("/files"))
            parent, offset = params["cid"], params["offset"]
            if parent == "series":
                return {"state": True, "data": [{"cid": "season", "n": "Season 01", "pid": parent}]}
            offsets.append(offset)
            return {"state": True, "data": rows[offset:offset + params["limit"]]}

        client = P115WebClient("UID=fixture", http=SimpleNamespace(request=request), cache_ttl_seconds=0)
        outputs = client.discover_cloud_download_outputs({"file_id": "season"})
        self.assertEqual((len(outputs), outputs[-1]["file_id"]), (501, "501"))
        roots = [{"file_id": "series", "is_folder": True}]
        self.assertEqual(snapshot_files(roots, client.list_files)[-1]["id"], "501")
        self.assertIn("501", collect_file_ids_under_dest("series", client.list_files))
        self.assertEqual(offsets, [0, 500] * 3)

    def test_repeated_pending_page_is_not_complete_and_does_not_post(self):
        def request(url, *, method, params, **kwargs):
            self.assertEqual(method, "GET")
            if url.endswith("/share/snap"):
                return {"state": True, "data": {"list": [{"fid": "s", "n": "Movie [tmdb=100].mkv"}]}}
            self.assertTrue(url.endswith("/files"))
            return {"state": True, "data": [{"fid": str(n), "n": "old"} for n in range(1, 501)]}

        http = Mock(request=Mock(side_effect=request))
        client = P115WebClient("UID=fixture", http=http)
        result = client.receive_share_to_cid("code", "pw", "pending")
        self.assertFalse(result["received_snapshot_complete"])
        self.assertEqual(result["received_items"], [])
        self.assertEqual(http.request.call_count, 3)

    def test_unexpected_file_info_response_is_not_a_confirmed_miss(self):
        http = Mock()
        client = P115WebClient("UID=fixture", http=http, cache_ttl_seconds=0)
        for response in ({"state": True}, {"state": True, "data": {}}, {"data": [{"fid": "other"}]},
                         {"state": False, "error": "temporary error"}):
            with self.subTest(response=response):
                http.request.return_value = response
                with self.assertRaises(RuntimeError):
                    client.file_info("2")
        http.request.return_value = {"state": False, "error": "文件不存在"}
        self.assertIsNone(client.file_info("2"))

    @staticmethod
    def _organizing_fixture(tmp, num_files):
        fx = fixtures.BridgeSelfShareTaskWorkflowTests()
        workflow = fx._workflow(tmp)
        row = fx._row()
        fx.submissions.update_self_share(row["id"], workflow_mode="self_share_sync", workflow_phase="auto_organize_submitted")
        folder = {"cid": "series", "pid": "library", "n": "Series [tmdb=100]"}
        files = [{"id": str(n), "name": f"E{n}.mkv"} for n in range(1, num_files + 1)]
        fx.p115.search_hits["100"] = [folder]
        fx.p115.folder_paths["series"] = [folder]
        metadata = {"submission_id": row["id"], "tmdb_hint_id": "100", "tmdb_hint_normalized": True,
                    "intake_identity": {"root_ids": ["received"], "files": files}}
        return fx, workflow, metadata

    def test_timeout_defers_without_binding_or_shrinking_intake(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx, workflow, metadata = self._organizing_fixture(tmp, 2)
            fx.p115.files_by_parent["series"] = [{"fid": "1", "cid": "series", "n": "E1.mkv"}]
            fx.p115.file_info = Mock(side_effect=TimeoutError("temporary"))
            task = fx._claim_task("abc", "1234", TaskStage.ORGANIZING, metadata, metadata["submission_id"])
            original = deepcopy(task.metadata["intake_identity"])
            result = workflow.run_stage(task)
            self.assertEqual(result.outcome, StageOutcome.DEFER)
            self.assertFalse(fx.submissions.find_by_id(metadata["submission_id"])["own_share_file_id"])
            self.assertEqual(result.metadata.get("intake_identity", task.metadata["intake_identity"]), original)
            self.assertNotIn("intake_skip_names", result.metadata)
            fx.p115.file_info.assert_called_once_with("2")

    def test_stale_ordinary_parent_that_contradicts_listing_is_not_trusted_on_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx, workflow, metadata = self._organizing_fixture(tmp, 2)
            first = {"fid": "1", "cid": "series", "n": "E1.mkv"}
            fx.p115.files_by_parent["series"] = [first]
            fx.p115.search_hits["E2.mkv"] = [{"fid": "2", "cid": "series", "n": "E2.mkv"}]
            fx.p115.file_info = Mock(side_effect=TimeoutError("temporary"))
            status, targets, identity = workflow._resolve_intake_dest_folders(metadata, {}, receive_cid="pending-cid")
            self.assertEqual((status, targets, identity), ("incomplete", [], None))
            fx.p115.file_info.assert_called_once_with("2")

    def test_complete_directory_batch_locates_24_episodes_without_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx, workflow, metadata = self._organizing_fixture(tmp, 24)
            fx.p115.files_by_parent["series"] = [{"cid": "season", "pid": "series", "n": "Season 01"}]
            fx.p115.files_by_parent["season"] = [
                {"fid": f["id"], "cid": "season", "n": f["name"]} for f in metadata["intake_identity"]["files"]
            ]
            status, targets, _ = workflow._resolve_intake_dest_folders(metadata, {}, receive_cid="pending-cid")
            self.assertEqual(status, "series")
            self.assertEqual(len(targets[0]["file_ids"]), 24)
            self.assertEqual(fx.p115.file_info_calls, [])
            self.assertEqual(fx.p115.list_file_calls, [("series", 500), ("season", 500)])

    def test_first_risk_stops_intake_lookups_and_persists_runner_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx, workflow, metadata = self._organizing_fixture(tmp, 3)
            fx.p115.file_info = Mock(side_effect=P115RiskControlError("throttled", retry_after_seconds=123))
            task = fx.tasks.upsert_task("abc", "1234", "https://example.test/s/abc")
            fx.tasks.record_event(task.id, TaskStage.ORGANIZING, TaskStatus.PENDING, "fixture", metadata_patch=metadata,
                                  next_run_at=1, clear_claim=True)
            runner = TaskRunner(fx.tasks, workflow, worker_id="test", now=lambda: 1, risk_cooldown_seconds=60)
            self.assertTrue(runner.run_once())
            fx.p115.file_info.assert_called_once_with("1")
            current = fx.tasks.find_task(task.id)
            self.assertEqual(current.error_type, "p115_risk_control")
            self.assertEqual(current.metadata["intake_identity"], metadata["intake_identity"])
            self.assertEqual(current.metadata["p115_risk_cooldown_until"], 124)

    def test_wal_and_failed_queries_keep_cleanup_stage_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.db"
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE cloud_data (fid TEXT PRIMARY KEY)")
                writer.commit()
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                writer.execute("INSERT INTO cloud_data VALUES ('source')")
                writer.commit()
                self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)
                projection = Path(tmp) / "main-only.db"
                shutil.copyfile(path, projection)
                self.assertIs(CmsCloudDataIndex(projection).has_file_id("source"), False)
                index = CmsCloudDataIndex(path)
                self.assertIs(index.has_file_id("source"), True)
                fx = fixtures.BridgeSelfShareTaskWorkflowTests()
                workflow = fx._workflow(tmp, cms_cloud_index=index)
                row = fx._self_share_row()
                fx.submissions.update_cleanup(row["id"], "deleted", file_id="source")
                task = fx._claim_task("abc", "1234", TaskStage.CMS_DELETE_SETTLED, {"submission_id": row["id"]}, row["id"])
                self.assertEqual(workflow.run_stage(task).outcome, StageOutcome.DEFER)
                writer.execute("DELETE FROM cloud_data")
                writer.commit()
                self.assertIs(index.has_file_id("source"), False)
                self.assertEqual(workflow.run_stage(task).outcome, StageOutcome.COMPLETE)
                writer.execute("DROP TABLE cloud_data")
                writer.commit()
                self.assertIsNone(index.has_file_id("source"))
                self.assertEqual(workflow.run_stage(task).outcome, StageOutcome.DEFER)
            path.unlink()
            self.assertIsNone(index.has_file_id("source"))
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
