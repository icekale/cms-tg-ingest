from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.hdhive_subscription_store import HdhiveSubscriptionStore
from app.hdhive_subscriptions import HdhiveSubscriptionService
from app.task_store import TaskStore
from app.web import WebApp
from app.web_api import (
    _reset_cms_guard_cache,
    api_tasks,
    check_cms_direct_strm_guard,
    check_cms_os_strm_guard,
    check_cms_strm_guard,
    serialize_hdhive,
    serialize_hdhive_subscription,
)
from scripts import assistant_read


class ReadPerformanceRegressionTests(unittest.TestCase):
    def _task_store(self, path: Path, count: int = 500) -> TaskStore:
        store = TaskStore(path)
        with store._connection() as connection:
            connection.executemany(
                """
                INSERT INTO tasks (source_type, source_key, share_code, current_stage, status,
                                  created_at, updated_at, metadata_json)
                VALUES ('share', ?, ?, 'received', ?, ?, ?, ?)
                """,
                (
                    (str(index), str(index), "pending" if index < count - 3 else "failed", index, index, "{}")
                    for index in range(count)
                ),
            )
        return store

    def _measure_sql(self, function):
        statements: list[str] = []
        connections = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connections.append(connection)
            connection.set_trace_callback(statements.append)
            return connection

        with patch("sqlite3.connect", side_effect=traced_connect):
            result = function()
        select_count = sum(statement.lstrip().upper().startswith("SELECT") for statement in statements)
        write_count = sum(
            statement.lstrip().upper().startswith(("CREATE", "DROP", "ALTER", "INSERT", "UPDATE", "DELETE"))
            for statement in statements
        )
        return result, len(connections), select_count, write_count, statements

    def test_open_task_limit_is_pushed_to_sql_and_facts_are_batched(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self._task_store(Path(directory) / "tasks.db")
            payload, connections, selects, _writes, statements = self._measure_sql(
                lambda: api_tasks(store, open_only=True, limit=20)
            )

        self.assertEqual(payload["count"], 20)
        self.assertEqual(connections, 1)
        self.assertEqual(selects, 7)  # one task query and one query per fact table
        task_query = next(statement for statement in statements if "FROM tasks INDEXED BY idx_tasks_next_run" in statement)
        self.assertIn("LIMIT 20", task_query.upper())

    def test_readonly_assistant_stats_uses_readonly_connection_without_schema_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.db"
            self._task_store(path)
            previous = os.environ.get("DATABASE_PATH")
            os.environ["DATABASE_PATH"] = str(path)
            try:
                output, connections, selects, writes, _statements = self._measure_sql(
                    lambda: self._capture_assistant_stats()
                )
            finally:
                if previous is None:
                    os.environ.pop("DATABASE_PATH", None)
                else:
                    os.environ["DATABASE_PATH"] = previous
            payload = json.loads(output)
            self.assertEqual(payload["total_recent"], 200)
            self.assertEqual(connections, 1)
            self.assertEqual(selects, 7)
            self.assertEqual(writes, 0)
            readonly = TaskStore(path, readonly=True)
            with readonly._connection() as connection:
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute("UPDATE tasks SET title = 'changed' WHERE id = 1")

    @staticmethod
    def _capture_assistant_stats() -> str:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assistant_read.cmd_stats(None)
        return output.getvalue()

    def test_readonly_listing_keeps_legacy_open_list_semantics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            connection = sqlite3.connect(path)
            connection.execute(
                "CREATE TABLE tasks (id INTEGER PRIMARY KEY, current_stage TEXT, status TEXT, "
                "created_at REAL, updated_at REAL, metadata_json TEXT DEFAULT '{}')"
            )
            connection.executemany(
                "INSERT INTO tasks (id, current_stage, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ((1, "received", "pending", 1, 1), (2, "cleaned", "succeeded", 2, 2)),
            )
            connection.commit()
            connection.close()

            store = TaskStore(path, readonly=True)
            self.assertEqual([task.id for task in store.list_open_tasks(limit=20)], [1])
            self.assertEqual([task.id for task in store.list_recent_tasks(limit=1)], [2])
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as verify:
                self.assertEqual(verify.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index'").fetchone()[0], 0)

    def test_overview_never_resolves_poster_metadata(self):
        from app.media.classify import enrich_task_media_metadata

        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / "tasks.db")
            task = store.upsert_task("overview", "", "https://115cdn.com/s/overview")
            store.record_event(task.id, __import__("app.models", fromlist=["TaskStage"]).TaskStage.RECEIVED,
                               __import__("app.models", fromlist=["TaskStatus"]).TaskStatus.PENDING, "pending",
                               metadata_patch={"tmdb_id": "10974", "type": "movie"})
            resolver = SimpleNamespace(enabled=True, lookup=lambda *_args: self.fail("overview called TMDB"))
            enricher = lambda task_store, tasks: enrich_task_media_metadata(task_store, tasks, resolver)
            app = WebApp(store, media_enricher=enricher)
            status, _headers, body = app.handle_request("GET", "/api/v1/overview", {}, b"")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["tasks"]["count"], 1)

    def test_cold_overview_reads_cms_guard_logs_once(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / "tasks.db")
            app = WebApp(store, cms_guard_workflow_mode="self_share_sync")
            _reset_cms_guard_cache()
            with patch("app.web_api._UnixDockerLogReader.read_logs", return_value=(
                "\n".join((
                    "STRM-GUARD installed on MediaSync.delete_local_file",
                    "STRM-GUARD direct-strm-suppressor installed on app.core.media_sync.create_strm_file",
                    "STRM-GUARD os-level delete-protect installed on os.remove",
                ))
            )) as read_logs:
                status, _headers, _body = app.handle_request("GET", "/api/v1/overview", {}, b"")

        self.assertEqual(status, 200)
        self.assertEqual(read_logs.call_count, 1)

    def test_hdhive_api_exposes_lightweight_status_for_one_job(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TaskStore(Path(directory) / "tasks.db")
            app = WebApp(store)
            job = SimpleNamespace(
                description="check one subscription", status="running", started_at=12, finished_at=None, error=""
            )
            app.background_jobs = SimpleNamespace(snapshot=lambda key: job if key == "hdhive:subscription:42" else None)
            status, _headers, body = app.handle_request(
                "GET", "/api/v1/hdhive/jobs/hdhive%3Asubscription%3A42", {}, b""
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["job"]["state"], "running")

            missing_status, _headers, missing_body = app.handle_request(
                "GET", "/api/v1/hdhive/jobs/hdhive%3Asubscription%3A404", {}, b""
            )
        self.assertEqual(missing_status, 404)
        self.assertIsNone(json.loads(missing_body)["job"])

    def test_hdhive_empty_service_keeps_empty_list_compatibility(self):
        service = SimpleNamespace(list=lambda: [], proxy=None)
        payload = serialize_hdhive(service)
        self.assertEqual(payload["subscriptions"], [])

    def test_single_hdhive_subscription_uses_id_lookup_and_one_item_query(self):
        with tempfile.TemporaryDirectory() as directory:
            store = HdhiveSubscriptionStore(Path(directory) / "hdhive.db")
            subscriptions = [
                store.create_subscription("chat", "tmdb_tv", str(index), f"Show {index}", str(index))
                for index in range(5)
            ]
            target = subscriptions[2]
            for subscription in subscriptions:
                store.upsert_item(subscription.id, "s01e01", f"resource-{subscription.id}", "valid", 1080, 0)
            service = HdhiveSubscriptionService(SimpleNamespace(), store, lambda *_args: None)
            with patch.object(service, "list", wraps=service.list) as list_subscriptions:
                payload, connections, selects, _writes, _statements = self._measure_sql(
                    lambda: serialize_hdhive_subscription(service, target.id)
                )

        self.assertEqual(payload["id"], target.id)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(list_subscriptions.call_count, 0)
        self.assertEqual(connections, 2)  # subscription by ID and its item batch
        self.assertEqual(selects, 2)

    def test_hdhive_overview_batches_all_subscription_items(self):
        with tempfile.TemporaryDirectory() as directory:
            store = HdhiveSubscriptionStore(Path(directory) / "hdhive.db")
            subscriptions = [
                store.create_subscription("chat", "tmdb_tv", str(index), f"Show {index}", str(index))
                for index in range(5)
            ]
            for subscription in subscriptions:
                store.upsert_item(subscription.id, "s01e01", f"resource-{subscription.id}", "valid", 1080, 0)
            service = HdhiveSubscriptionService(
                SimpleNamespace(account=lambda: SimpleNamespace(points=0)), store, lambda *_args: None
            )
            payload, connections, selects, _writes, _statements = self._measure_sql(lambda: serialize_hdhive(service))

        self.assertEqual(len(payload["subscriptions"]), 5)
        self.assertEqual(connections, 2)
        self.assertEqual(selects, 2)

    def test_three_guard_checks_share_one_log_read(self):
        class Reader:
            calls = 0

            def read_logs(self, _container, tail=100000):
                self.calls += 1
                return "all three guard markers"

        reader = Reader()
        _reset_cms_guard_cache()
        for check in (check_cms_strm_guard, check_cms_direct_strm_guard, check_cms_os_strm_guard):
            check(workflow_mode="self_share_sync", log_reader=reader, cache_seconds=60)
        self.assertEqual(reader.calls, 1)


if __name__ == "__main__":
    unittest.main()
