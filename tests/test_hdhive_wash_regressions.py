from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.clients.hdhive import HdhiveProxyClient, HdhiveResource, HdhiveUnlockItem
from app.hdhive_subscription_store import HdhiveSubscriptionStore
from app.hdhive_subscriptions import HdhiveSubscriptionService
from app.release_quality import parse_release_quality


class FakeProxy:
    def __init__(self, resource: HdhiveResource, url: str = "https://115.com/s/share?password=1212"):
        self.current = resource
        self.url = url
        self.unlock_calls: list[list[str]] = []

    def resources(self, *_args):
        return [self.current]

    def unlock(self, slugs):
        self.unlock_calls.append(list(slugs))
        return [HdhiveUnlockItem(slugs[0], True, self.url, "", "", False)]


class EmptyEmby:
    enabled = True

    def existing_episode_keys_by_tmdb(self, _tmdb_id):
        return set()


def make_resource(points: int | None, *, is_unlocked: bool = False) -> HdhiveResource:
    return HdhiveResource(
        slug="candidate",
        title="Example S01E01 2160p REMUX",
        pan_type="115",
        share_size="1GB",
        video_resolution=("2160P",),
        source=("REMUX",),
        subtitle_language=(),
        subtitle_type=(),
        unlock_points=points,
        validate_status="valid",
        validate_message="",
        is_unlocked=is_unlocked,
        episode_key="S01E01",
    )


class HdhiveWashQuoteTests(unittest.TestCase):
    def make_service(self, directory: str, proxy: FakeProxy, enqueue=None):
        store = HdhiveSubscriptionStore(Path(directory) / "hdhive.db")
        service = HdhiveSubscriptionService(
            proxy=proxy,
            store=store,
            enqueue_links=enqueue or (lambda _urls, _chat: 123),
            emby=EmptyEmby(),
        )
        return store, service

    def unlock(self, service, *, points, token="", expected=None, confirmed=False, source_task_id=7):
        return service.wash_unlock(
            slug="candidate",
            media_type="tv",
            tmdb_id="123",
            current_quality=parse_release_quality("Example S01E01 1080p WEB-DL"),
            chat_id="chat-1",
            confirmed=confirmed,
            expected_unlock_points=points if expected is None else expected,
            confirmation_token=token,
            source_task_id=source_task_id,
        )

    def test_quote_must_match_latest_price_and_token_is_one_time(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(21))
            store, service = self.make_service(directory, proxy)

            first = self.unlock(service, points=21)
            self.assertTrue(first["requires_confirmation"])
            self.assertEqual(first["unlock_points"], 21)
            self.assertEqual(proxy.unlock_calls, [])

            # A price change invalidates the old quote and produces a new token.
            proxy.current = make_resource(29)
            changed = self.unlock(
                service,
                points=29,
                expected=21,
                token=first["confirmation_token"],
                confirmed=True,
            )
            self.assertTrue(changed["requires_confirmation"])
            self.assertTrue(changed["price_changed"])
            self.assertEqual(changed["unlock_points"], 29)
            self.assertEqual(proxy.unlock_calls, [])

            # The current displayed quote is accepted exactly once.
            confirmed = self.unlock(
                service,
                points=29,
                token=changed["confirmation_token"],
                confirmed=True,
            )
            self.assertTrue(confirmed["enqueued"])
            self.assertEqual(confirmed["task_id"], 123)
            self.assertEqual(proxy.unlock_calls, [["candidate"]])

            replay = self.unlock(
                service,
                points=29,
                token=changed["confirmation_token"],
                confirmed=True,
            )
            self.assertTrue(replay["requires_confirmation"])
            self.assertEqual(proxy.unlock_calls, [["candidate"]])

    def test_unknown_price_requires_refresh_and_never_unlocks(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(None))
            _store, service = self.make_service(directory, proxy)

            result = self.unlock(service, points=None, token="forged", confirmed=True)

            self.assertTrue(result["requires_confirmation"])
            self.assertTrue(result["quote_unavailable"])
            self.assertIsNone(result["unlock_points"])
            self.assertEqual(proxy.unlock_calls, [])

    def test_confirmation_is_bound_to_source_task_and_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(25))
            _store, service = self.make_service(directory, proxy)
            quote = self.unlock(service, points=25, source_task_id=7)

            other_task = self.unlock(
                service,
                points=25,
                token=quote["confirmation_token"],
                confirmed=True,
                source_task_id=8,
            )

            self.assertTrue(other_task["requires_confirmation"])
            self.assertEqual(proxy.unlock_calls, [])

    def test_legacy_confirmation_and_free_to_paid_quote_cannot_charge(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(0))
            _store, service = self.make_service(directory, proxy)
            displayed = service.wash_candidates(None, 'tv', '123')[0]['unlock_points']
            proxy.current = make_resource(2)
            result = self.unlock(service, points=displayed, confirmed=True)
            self.assertTrue(result['price_changed'])
            self.assertEqual(result['unlock_points'], 2)
            legacy = service.wash_unlock(slug='candidate', media_type='tv', tmdb_id='123',
                                         current_quality=None, chat_id='chat-1', confirmed=True)
            self.assertTrue(legacy['requires_confirmation'])
            self.assertEqual(proxy.unlock_calls, [])
            for resource in [make_resource(0), make_resource(None, is_unlocked=True)]:
                proxy.current = resource
                self.assertTrue(self.unlock(service, points=0)['enqueued'])

    def test_one_paid_confirmation_is_consumed_once_across_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(5))
            _, first = self.make_service(directory, proxy)
            _, second = self.make_service(directory, proxy)
            quote = self.unlock(first, points=5)
            ready = threading.Barrier(2)

            def confirm(service):
                ready.wait(2)
                return self.unlock(service, points=5, token=quote['confirmation_token'], confirmed=True)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(confirm, (first, second)))
            self.assertEqual(sum(bool(result.get('enqueued')) for result in results), 1)
            self.assertEqual(proxy.unlock_calls, [['candidate']])

    def test_real_web_route_passes_the_displayed_quote(self):
        from app.models import TaskStage, TaskStatus
        from app.task_store import TaskStore
        from app.web import WebApp

        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(0))
            _, service = self.make_service(directory, proxy)
            tasks = TaskStore(Path(directory) / 'tasks.db')
            task = tasks.upsert_task('wash', '', 'https://115.com/s/wash', chat_id='chat')
            tasks.record_event(task.id, TaskStage.CLEANED, TaskStatus.SUCCEEDED, 'done', tmdb_id='123')
            app = WebApp(tasks, hdhive_service=service)
            url = f'/api/v1/tasks/{task.id}/wash'
            status, _, body = app.handle_request('GET', url, {}, b'')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['candidates'][0]['unlock_points'], 0)

            def post(**kwargs):
                status, _, body = app.handle_request('POST', url, {'Content-Type': 'application/json'},
                    json.dumps({'slug': 'candidate', **kwargs}).encode())
                self.assertEqual(status, 200)
                return json.loads(body)['wash']

            proxy.current = make_resource(8)
            quote = post(confirmed=True)  # legacy caller: a boolean alone cannot approve the new price
            self.assertTrue(quote['requires_confirmation'])
            self.assertEqual(proxy.unlock_calls, [])
            result = post(confirmed=True, expected_unlock_points=8, confirmation_token=quote['quote_id'])
            self.assertTrue(result['enqueued'])
            self.assertEqual(proxy.unlock_calls, [['candidate']])

    def test_confirmation_persists_across_store_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(26))
            store, service = self.make_service(directory, proxy)
            quote = self.unlock(service, points=26)
            reopened = HdhiveSubscriptionStore(Path(directory) / "hdhive.db")
            restarted = HdhiveSubscriptionService(
                proxy=proxy, store=reopened, enqueue_links=lambda _urls, _chat: 456, emby=EmptyEmby()
            )

            confirmed = self.unlock(
                restarted,
                points=26,
                token=quote["confirmation_token"],
                confirmed=True,
            )

            self.assertTrue(confirmed["enqueued"])
            self.assertEqual(confirmed["task_id"], 456)
            self.assertEqual(proxy.unlock_calls, [["candidate"]])


class HdhiveSubscriptionIntakeRecoveryTests(unittest.TestCase):
    def test_missing_task_id_retries_saved_unlock_without_unlocking_again(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy = FakeProxy(make_resource(8))
            store = HdhiveSubscriptionStore(Path(directory) / "hdhive.db")
            subscription = store.create_subscription("chat", "tmdb_tv", "123", "Example", "123")
            first = HdhiveSubscriptionService(
                proxy=proxy, store=store, enqueue_links=lambda _urls, _chat: None, emby=EmptyEmby()
            )

            first_result = first.check(subscription.id)
            after_first = store.list_items(subscription.id)[0]
            self.assertEqual(first_result.enqueued, 0)
            self.assertEqual(first_result.failed, 1)
            self.assertEqual(after_first.status, "unlocked")
            self.assertTrue(after_first.unlocked_url)
            self.assertIsNone(after_first.task_id)
            self.assertEqual(proxy.unlock_calls, [["candidate"]])

            reopened = HdhiveSubscriptionStore(Path(directory) / "hdhive.db")
            second = HdhiveSubscriptionService(
                proxy=proxy, store=reopened, enqueue_links=lambda _urls, _chat: 88, emby=EmptyEmby()
            )
            second_result = second.check(subscription.id)
            after_second = reopened.list_items(subscription.id)[0]

            self.assertEqual(second_result.enqueued, 1)
            self.assertEqual(after_second.status, "enqueued")
            self.assertEqual(after_second.task_id, 88)
            self.assertEqual(proxy.unlock_calls, [["candidate"]])

    def test_completed_legacy_orphan_reopens_and_enqueues_saved_url(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hdhive.db'
            store = HdhiveSubscriptionStore(path)
            sub = store.create_subscription('chat', 'tmdb_tv', '123', 'Example', '123')
            proxy = FakeProxy(make_resource(8))
            item = store.upsert_item(sub.id, 'S01E01', 'candidate', 'valid', 2160, 8)
            store.mark_item_unlocked(item.id, proxy.url, 8, 'actual', 10)
            with store._connection() as db:
                db.execute("UPDATE hdhive_subscription_items SET status='enqueued',task_id=NULL WHERE id=?", (item.id,))
            store.set_status(sub.id, 'completed')
            reopened = HdhiveSubscriptionStore(path)
            self.assertEqual(reopened.get_subscription(sub.id).status, 'active')
            service = HdhiveSubscriptionService(proxy, reopened, lambda _urls, _chat: {'task_id': '91'})
            self.assertEqual(service.check(sub.id).enqueued, 1)
            self.assertEqual(reopened.get_item(item.id).task_id, 91)
            self.assertEqual(proxy.unlock_calls, [])

    def test_stale_enqueuing_recovers_after_restart_without_second_unlock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hdhive.db'
            store = HdhiveSubscriptionStore(path)
            sub = store.create_subscription('chat', 'tmdb_tv', '123', 'Example', '123')
            proxy = FakeProxy(make_resource(8))
            item = store.upsert_item(sub.id, 'S01E01', 'candidate', 'valid', 2160, 8)
            store.mark_item_unlocked(item.id, proxy.url, 8, 'actual', 1)
            store.mark_item_enqueue_started(item.id, now=100.0)
            store2 = HdhiveSubscriptionStore(path)
            reopened_item = store2.get_item(item.id)
            self.assertEqual(reopened_item.status, "unlocked")
            self.assertEqual(reopened_item.unlock_state, "unlocked")
            service = HdhiveSubscriptionService(proxy, store2, lambda _urls, _chat: 92)
            self.assertIsNotNone(service._enqueue_saved_item(sub, store2.get_item(item.id)))
            self.assertEqual(proxy.unlock_calls, [])
            self.assertEqual(store2.get_item(item.id).task_id, 92)

    def test_concurrent_checks_claim_unlocked_intake_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hdhive.db"
            first_store = HdhiveSubscriptionStore(path)
            subscription = first_store.create_subscription("chat", "tmdb_tv", "123", "Example", "123")
            item = first_store.upsert_item(subscription.id, "S01E01", "candidate", "valid", 2160, 8)
            first_store.mark_item_unlocked(item.id, "https://115.com/s/share?password=1212", 8, "actual", 1)
            second_store = HdhiveSubscriptionStore(path)
            entered = threading.Event()
            release = threading.Event()
            calls: list[int] = []

            def blocking_enqueue(_urls, _chat):
                calls.append(1)
                entered.set()
                self.assertTrue(release.wait(2))
                return 99

            first_service = HdhiveSubscriptionService(object(), first_store, blocking_enqueue)
            second_service = HdhiveSubscriptionService(object(), second_store, lambda _urls, _chat: calls.append(2) or 100)
            errors: list[Exception] = []

            def dispatch(service):
                try:
                    service._enqueue_saved_item(subscription, item)
                except Exception as exc:
                    errors.append(exc)

            thread = threading.Thread(target=dispatch, args=(first_service,))
            thread.start()
            self.assertTrue(entered.wait(1))
            dispatch(second_service)
            release.set()
            thread.join(2)

            self.assertFalse(thread.is_alive())
            self.assertEqual(calls, [1])
            self.assertEqual(errors, [])
            final = first_store.get_item(item.id)
            self.assertEqual(final.status, "enqueued")
            self.assertEqual(final.task_id, 99)


class HdhiveRefreshConcurrencyTests(unittest.TestCase):
    def test_expired_parallel_requests_refresh_once(self):
        with tempfile.TemporaryDirectory() as directory:
            token_path = Path(directory) / "token.json"
            token_path.write_text(json.dumps({"access_token": "expired"}), encoding="utf-8")
            rendezvous = threading.Barrier(2)
            refresh_count = 0
            refresh_lock = threading.Lock()

            class Http:
                def request(self, _url, *, method, payload, **_kwargs):
                    if method != "POST":
                        raise AssertionError(f"unexpected HTTP method: {method}")
                    if payload["access_token"] == "expired":
                        rendezvous.wait(2)
                        return {"success": False, "code": "OPENAPI_TOKEN_EXPIRED", "message": "expired"}
                    return {"success": True, "code": 200, "data": []}

            def refresh():
                nonlocal refresh_count
                with refresh_lock:
                    refresh_count += 1
                    token_path.write_text(json.dumps({"access_token": "fresh"}), encoding="utf-8")

            client = HdhiveProxyClient(
                "https://fixture.invalid", token_path, http=Http(), refresh_via_cms=refresh
            )
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _index: client.resources("tv", "123"), range(2)))

            self.assertEqual(results, [[], []])
            self.assertEqual(refresh_count, 1)


if __name__ == "__main__":
    unittest.main()
