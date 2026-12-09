import json
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bridge
from app.clients.emby import EmbyClient
from app.config import Config
from app.database import Database
from app.hdhive_subscription_store import HdhiveSubscriptionStore
from app.integration_credentials import IntegrationCredentials
from app.task_store import TaskStore
from app.web import WebApp


class WebIntegrationRegressionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / 'tasks.sqlite'
        self.store = TaskStore(self.db)

    def post(self, app, path, values):
        status, _, body = app.handle_request('POST', path, {'Content-Type': 'application/json'}, json.dumps(values).encode())
        return status, json.loads(body)

    def save(self, app, group, values, expected_status=200):
        status, payload = self.post(app, f'/api/v1/settings/{group}-credentials', values)
        self.assertEqual(status, expected_status, payload)
        return payload.get(f'{group}_credentials', payload)

    def test_bridge_applies_saved_credentials_before_worker_start_and_reset_survives_restart(self):
        config = Config('bot', 'chat', 'http://cms.fixture', 'user', 'pass', database_path=str(self.db),
                        emby_base_url='http://env.fixture', emby_api_key='env-emby-secret',
                        openai_classify_enabled=True, openai_base_url='https://ai.fixture/v1',
                        openai_model='env-model', openai_api_key='env-ai-secret',
                        web_enabled=False, backup_enabled=False)
        app = WebApp(self.store)
        self.save(app, 'emby', {'base_url': 'http://web.fixture', 'api_key': 'web-emby-secret'})
        self.save(app, 'ai', {'model': 'web-model', 'enabled': False, 'api_key': 'web-ai-secret'})
        self.save(app, 'tmdb', {'bearer_token': 'web-tmdb-secret'})
        database = Database(self.db)
        database.set_write_gate('closed')
        database.set_write_gate('runner_open')
        stopped = threading.Event()
        stopped.set()

        def boot_and_capture():
            fallback = Mock(enabled=True)
            fallback.lookup.return_value = {'source': 'web'}
            fallback.search.return_value = {'source': 'web-search'}
            with (patch.object(bridge, 'CmsClient'), patch.object(bridge, 'TelegramClient'),
                  patch.object(bridge, 'normalize_emby_parents'), patch.object(bridge, 'write_metrics_snapshot'),
                  patch.object(bridge, 'start_cms_version_check_loop', return_value=None),
                  patch.object(bridge, 'TmdbWebResolver', return_value=fallback),
                  patch.object(bridge, 'SourceShareTaskWorkflow', wraps=bridge.SourceShareTaskWorkflow) as workflow,
                  patch.object(bridge, 'TaskRunner') as runner,
                  patch.object(bridge, 'call_maybe_start_web_server', return_value=None) as web):
                worker_settings = []
                def worker_start():
                    clients = workflow.call_args.kwargs
                    worker_settings.append((clients['emby'].base_url, clients['tmdb_resolver'].bearer_token))
                runner.return_value.start.side_effect = worker_start
                bridge.run_forever(config, stop_event=stopped)
                settings = web.call_args.kwargs
                self.assertIs(settings['emby'], workflow.call_args.kwargs['emby'])
                self.assertIs(settings['tmdb_resolver'], workflow.call_args.kwargs['tmdb_resolver'])
                interface = WebApp(web.call_args.args[1], emby_client=settings['emby'],
                                   tmdb_resolver=settings['tmdb_resolver'], ai_classifier=settings['openai_classifier'],
                                   integration_credentials=settings['integration_credentials'])
                return interface, worker_settings

        first, observed = boot_and_capture()
        self.assertEqual(observed, [('http://web.fixture', 'web-tmdb-secret')])
        self.assertEqual((first.ai_classifier.enabled_flag, first.ai_classifier.model, first.ai_classifier.api_key),
                         (False, 'web-model', 'web-ai-secret'))
        first.emby_client.http = Mock()
        first.emby_client._get('/Items/Counts')
        args, kwargs = first.emby_client.http.request.call_args
        self.assertEqual(args, ('http://web.fixture/Items/Counts',))
        self.assertEqual(kwargs['headers']['X-Emby-Token'], 'web-emby-secret')
        first.tmdb_resolver.http = Mock()
        first.tmdb_resolver.http.request.return_value = {'id': 123, 'title': 'Fixture Movie'}
        self.assertEqual(first.tmdb_resolver.lookup('123', 'movie', '')['title'], 'Fixture Movie')
        self.assertEqual(first.tmdb_resolver.http.request.call_args.kwargs['headers']['Authorization'], 'Bearer web-tmdb-secret')
        for group in ('emby', 'tmdb', 'ai'):
            self.save(first, group, {'clear': True})
        self.assertEqual(first.tmdb_resolver.lookup('123', 'movie', ''), {'source': 'web'})
        self.assertEqual(first.tmdb_resolver.search('Fixture'), {'source': 'web-search'})
        self.assertEqual((first.emby_client.base_url, first.emby_client.api_key), ('http://env.fixture', 'env-emby-secret'))
        second, observed = boot_and_capture()
        self.assertEqual(observed, [('http://env.fixture', '')])
        self.assertEqual(second.emby_client.api_key, 'env-emby-secret')
        self.assertEqual((second.ai_classifier.enabled_flag, second.ai_classifier.model, second.ai_classifier.api_key),
                         (True, 'env-model', 'env-ai-secret'))
        self.assertEqual(second.integration_credentials.payload('tmdb')['source'], 'unset')

    def test_invalid_field_and_failed_sql_preserve_every_previous_value(self):
        emby = EmbyClient('http://env.fixture', 'env-emby-secret')
        ai = SimpleNamespace(enabled_flag=True, base_url='https://ai.fixture/v1', api_key='env-ai-secret', model='original')
        app = WebApp(self.store, emby_client=emby, ai_classifier=ai)
        self.save(app, 'emby', {'base_url': 'http://saved.fixture', 'api_key': 'saved-secret'})
        self.save(app, 'emby', {'base_url': 'http://other.fixture', 'api_key': 'short'}, expected_status=400)
        self.assertEqual((emby.base_url, emby.api_key), ('http://saved.fixture', 'saved-secret'))
        self.assertEqual(self.store.get_emby_base_url_override(), 'http://saved.fixture')
        self.save(app, 'ai', {'enabled': False, 'model': 'new', 'api_key': 'short'}, expected_status=400)
        self.assertIsNone(self.store.get_openai_enabled_override())
        self.assertIsNone(self.store.get_openai_model_override())
        self.assertEqual((ai.enabled_flag, ai.model), (True, 'original'))
        self.assertEqual(app.integration_credentials.payload('tmdb')['source'], 'unset')
        with self.store._connection() as conn:
            conn.execute("CREATE TRIGGER fail_second_field BEFORE INSERT ON runtime_state "
                         "WHEN NEW.key = 'emby_api_key_override' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            app.integration_credentials.update('emby', {'base_url': 'http://other.fixture', 'api_key': 'other-secret'})
        self.assertEqual((self.store.get_emby_base_url_override(), self.store.get_emby_api_key_override()),
                         ('http://saved.fixture', 'saved-secret'))
        self.assertEqual(emby.base_url, 'http://saved.fixture')

    def test_legacy_stores_may_expose_only_single_field_getters(self):
        app = WebApp(HdhiveSubscriptionStore(self.db))
        self.assertEqual(app.integration_credentials.payload('emby')['source'], 'unset')
        legacy = SimpleNamespace(get_emby_base_url_override=lambda: 'http://legacy.fixture')
        client = EmbyClient('http://env.fixture', 'env-emby-secret')
        credentials = IntegrationCredentials(legacy, client, None, None)
        self.assertEqual((client.base_url, client.api_key), ('http://legacy.fixture', 'env-emby-secret'))
        self.assertEqual(credentials.payload('emby')['source'], 'web')

    def test_dashboard_poster_requires_login_and_fetches_only_the_fixed_upstream_image(self):
        emby = EmbyClient('http://emby.fixture:8096/prefix', 'fixture-emby-secret')
        app = WebApp(self.store, emby_client=emby, web_token='admin-token')
        headers = {'Cookie': 'cms_web_token=admin-token'}
        with (patch.object(emby, '_get', return_value={}),
              patch.object(emby, 'library_summary', return_value=[{'item_id': 'lib_42', 'name': 'Shelf'}]),
              patch.object(emby, 'recent_items', return_value=[])):
            status, _, dashboard = app.handle_request('GET', '/api/v1/emby/dashboard', headers, b'')
        self.assertEqual(status, 200)
        self.assertNotIn(b'fixture-emby-secret', dashboard)
        poster = json.loads(dashboard)['libraries'][0]['poster_url']
        self.assertEqual(poster, '/api/v1/emby/images/lib_42/280')
        with patch('app.web.http.client.HTTPConnection') as transport:
            self.assertEqual(app.handle_request('GET', poster, {}, b'')[0], 403)
            for path in (poster.replace('lib_42', '..'), poster.replace('280', '600'), poster + '/other'):
                self.assertEqual(app.handle_request('GET', path, headers, b'')[0], 400)
            transport.assert_not_called()
            connection = transport.return_value
            response = Mock(status=200)
            response.getheader.return_value = 'image/jpeg; charset=binary'
            response.read.return_value = b'fixture-image'
            connection.getresponse.return_value = nullcontext(response)
            status, response_headers, body = app.handle_request('GET', poster, headers, b'')
            self.assertEqual((status, response_headers['Content-Type'], body), (200, 'image/jpeg', b'fixture-image'))
            transport.assert_called_once_with('emby.fixture', 8096, timeout=10)
            connection.request.assert_called_once_with('GET', '/prefix/emby/Items/lib_42/Images/Primary?maxHeight=280',
                                                       headers={'X-Emby-Token': 'fixture-emby-secret', 'Accept': 'image/*'})
            self.assertNotIn('fixture-emby-secret', str(response_headers))
            connection.close.assert_called_once()
            response.status = 302
            status, response_headers, _ = app.handle_request('GET', poster, headers, b'')
            self.assertEqual(status, 502)
            self.assertNotIn('Location', response_headers)
            self.assertEqual(transport.call_count, 2)
            response.status = 200
            response.getheader.return_value = 'image/svg+xml'
            self.assertEqual(app.handle_request('GET', poster, headers, b'')[0], 502)
            response.getheader.return_value = 'image/png'
            response.read.side_effect = lambda limit: b'x' * limit
            self.assertEqual(app.handle_request('GET', poster, headers, b'')[0], 502)

    def test_task_ids_and_purge_flags_are_validated_before_store_access(self):
        app = WebApp(self.store)
        too_large = 2**63
        for method, suffix in [('GET', ''), ('DELETE', ''), ('POST', '/actions/retry'), ('POST', '/strm-mode'), ('GET', '/wash')]:
            for raw in (too_large, -1, '1.0'):
                path = f'/api/v1/tasks/{raw}{suffix}'
                with self.subTest(method=method, path=path):
                    status, _, body = app.handle_request(method, path, {}, b'')
                    self.assertEqual((status, json.loads(body)['error']), (400, 'invalid_task_id'))
        with patch('app.web.delete_task_record_and_submission') as delete:
            for ids in (1, '12', None, True, [1, True], [1, 1.5], [1, too_large], [1, 1e100]):
                self.assertEqual(self.post(app, '/api/v1/tasks/purge', {'ids': ids})[0], 400)
            self.assertEqual(self.post(app, '/api/v1/tasks/purge', {'ids': [1], 'dry_run': 'maybe'})[0], 400)
            delete.assert_not_called()
        status, empty_result = self.post(app, '/api/v1/tasks/purge', {'ids': [], 'dry_run': 'false'})
        self.assertEqual(status, 200)
        self.assertFalse(empty_result['dry_run'])
        self.assertEqual(app.handle_request('GET', f'/api/v1/tasks/{too_large - 1}', {}, b'')[0], 404)

    @unittest.skipUnless(shutil.which('node'), 'Node.js needed for the Vue form model')
    def test_ai_form_submits_only_edited_fields_and_displays_reset_state(self):
        source = Path(__file__).resolve().parents[1] / 'frontend/src/views/Settings.vue'
        program = r'''
            const fs = require('node:fs'); const assert = require('node:assert/strict');
            const script = fs.readFileSync(process.argv[1], 'utf8').split('<script setup>')[1]
                .split('</script>')[0].replace(/^import .*$/gm, '');
            async function run() {
                let initialLoad; const sent = [];
                const api = {
                    settings: async () => ({ ai_credentials: {enabled: true}, self_share_review: {} }),
                    cmsVersion: async () => ({}),
                    setAiCredentials: async data => { sent.push({...data}); return {ai_credentials: {enabled: data.enabled ?? true}}; },
                    clearAiCredentials: async () => ({ai_credentials: {enabled: true}}),
                };
                const form = new Function('api', 'ref', 'onMounted', 'useMessage', script +
                    '\nreturn {aiEnabled, aiModel, saveAiCredentials, clearAiCredentials};')(
                    api, value => ({value}), fn => {initialLoad = fn}, () => ({success(){}, error(message){throw Error(message)}}));
                await initialLoad(); assert.equal(form.aiEnabled.value, true);
                form.aiModel.value = 'changed'; await form.saveAiCredentials();
                form.aiEnabled.value = false; await form.saveAiCredentials();
                await form.clearAiCredentials(); assert.equal(form.aiEnabled.value, true);
                await form.saveAiCredentials(); assert.deepEqual(sent, [{model: 'changed'}, {enabled: false}]);
            } run().catch(error => {console.error(error); process.exitCode = 1});
        '''
        result = subprocess.run(['node', '-e', program, str(source)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
