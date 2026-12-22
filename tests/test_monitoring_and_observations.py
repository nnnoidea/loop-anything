"""Consolidated monitoring dashboard, script sampling, and durable observation tests."""
import copy
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys
import threading
import time
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install, load_installed, make_archive
from loop_anything.runtime import events, monitoring, observations, work
from loop_anything.runtime.business_state import apply as apply_state
from loop_anything.runtime.executor_client import Receiver
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.run_library import manage_loop
from loop_anything.runtime.run_methods import published
from loop_anything.runtime.timeline_plan import add_task
from tests.runtime_fixture import RuntimeFixture, WorkContextFixture, node


READ_HELPER = """import json,subprocess,sys
d=json.load(sys.stdin)
def read(tool, **args):
    args['timeline_id']=d['timeline_id']
    answer=subprocess.check_output([sys.executable,d['platform_client'],tool,'--arguments',json.dumps(args)])
    return json.loads(answer)['records']
"""


def chart(title):
    code = READ_HELPER + """scores=[r['value'] for r in read('read_timeline_data', collection='results') if r['value'] in ('measured','old','new')]
print(json.dumps({'summary':sys.argv[1]+str(len(scores)), 'series':[{'label':'score','points':[[i,len(v)] for i,v in enumerate(scores)]}]}))
"""
    return {
        'description': title,
        'steps': [{'kind': 'command', 'command': [sys.executable, '-c', code, title]}],
        'on': {'kind': 'result', 'node': 'work'},
    }


class MonitoringTests(WorkContextFixture):
    def test_dashboard_defaults_and_monitor_script_validation(self):
        self.assertNotIn('read_monitor_dashboard', {d['name'] for d in self.tools.definitions()})
        first = monitoring.overview(self.store)
        second = monitoring.overview(self.store)
        for field in ('runs', 'monitors', 'result_charts', 'waits', 'scripts'):
            self.assertEqual(first[field], [])
            self.assertEqual(first[field], second[field])
        self.assertEqual(self.store.list(), [])

        with self.assertRaises(Invalid):
            self.tools.call('manage_monitor', {
                'action': 'register', 'script_id': 'bad', 'revision': 0,
                'script': {'command': ['unused'], 'metrics': [{'key': 'count'}, {'key': 'count'}]},
            })
        self.assertEqual(self.tools.call('read_monitor', {'view': 'scripts'})['scripts'], [])

        metrics = [{'key': f'metric{i}'} for i in range(20)]
        self.tools.call('manage_monitor', {
            'action': 'register', 'script_id': 'many', 'revision': 0,
            'script': {'command': ['unused'], 'metrics': metrics},
        })
        scripts = self.tools.call('read_monitor', {'view': 'scripts'})['scripts']
        self.assertEqual(scripts[0]['script']['metrics'], metrics)

    def test_run_summaries_workbench_progress_pagination_and_external_privacy(self):
        receipt = self.start()
        self.initialize(receipt)
        self.engine.tick(receipt['run_id'])
        self.tools.call('append_timeline', {
            'timeline_id': receipt['timeline_id'], 'key': 'p1', 'kind': 'progress', 'text': '完成第 2 轮验证',
        })
        with self.store.edit(receipt['run_id']) as run:
            next(iter(run['tasks'].values()))['status'] = 'fault'
        before = self.store.get(receipt['run_id'])

        data = monitoring.overview(self.store)
        self.assertEqual(data['counts']['running'], 1)
        self.assertEqual(data['runs'][0]['attention_count'], 1)
        self.assertEqual(data['runs'][0]['status'], 'running')
        wb = monitoring.workbench_runs(self.store)
        self.assertEqual(wb['active_total'], 1)
        self.assertEqual(wb['attention'][0]['id'], receipt['run_id'])
        self.assertEqual(wb['active'][0]['latest_progress'], '完成第 2 轮验证')
        self.assertTrue(wb['active'][0]['loop_name'])
        payload = json.dumps(data)
        self.assertNotIn(before['executions'][0]['token'], payload)
        self.assertNotIn('implementation', payload)
        self.assertEqual(before, self.store.get(receipt['run_id']))

        self.engine.command(receipt['run_id'], 'pause')
        self.assertEqual(monitoring.overview(self.store)['counts']['paused'], 1)

        # Pagination, archive exclusion, and loop-owned external observer projection
        archived = self.store.create(self.key, 'archived run')
        with self.store.edit(archived['id']) as current:
            current['archived_at'] = time.time()
        ext_run = self.store.create(self.key, 'Existing external work')
        with self.store.edit(ext_run['id']) as current:
            task = add_task(current, {'id': 'observed', 'node': 'work', 'inputs': {}, 'outputs': {'value': {'id': 'observed.value'}}}, {'test': True})
            task['execution_id'] = 'external-current'
            current['executions'].append({
                'id': 'external-current', 'task_id': task['id'], 'node': task['spec']['node'], 'external_id': 'batch-A',
                'implementation': {'kind': 'external', 'command': ['private-submit'], 'observe': ['private-check']},
                'status': 'waiting', 'token': 'private-token', 'observation_error': 'timeout',
                'activity_progress_at': 10,
                'activity_progress': {'external_status': 'RUNNING', 'progress': 0, 'metrics': {'loss': 0.25}},
            })

        page1 = monitoring.overview(self.store, limit=1)
        page2 = monitoring.overview(self.store, limit=1, offset=1)
        self.assertEqual(page1['total_runs'], 2)
        self.assertNotEqual(page1['runs'][0]['id'], page2['runs'][0]['id'])
        beyond = monitoring.overview(self.store, limit=1, offset=5)
        self.assertEqual(beyond['offset'], 1)
        self.assertEqual(beyond['runs'], page2['runs'])

        reading = page1['external'][0]
        self.assertEqual(reading['run_id'], ext_run['id'])
        self.assertEqual((reading['business_status'], reading['external_id'], reading['sampled_at']), ('RUNNING', 'batch-A', 10))
        self.assertEqual(reading['metrics'], {'loss': 0.25})
        self.assertNotIn('private-', json.dumps(page1))
        self.assertEqual(monitoring.overview(self.store, dashboard_only=True)['external'], [])

    def test_saved_chart_projection_and_continued_timeline_isolation(self):
        first = self.start()
        old_id, timeline_id = first['run_id'], first['timeline_id']
        series = [{'label': 'F1', 'points': [[1, 0.24], [2, 0.42]]}]

        with work.transaction(self.store) as db:
            for idx, (name, owner, view) in enumerate([
                ('Results', old_id, {'summary': 'Two scores', 'series': series, 'image_png': 'excluded'}),
                ('Text only', old_id, {'summary': 'no chart'}),
                ('Previous Run', 'continued-from', {'series': series}),
                ('Disabled', old_id, {'series': series}),
            ], 1):
                if name != 'Disabled':
                    db.execute('INSERT INTO observations VALUES(?,?,?,?,?,?,?)',
                               (old_id, name, timeline_id, f'gen-{idx}', '{}', 0, None))
                db.execute('INSERT INTO observation_views(run_id,name,timeline_id,job_id,document) VALUES(?,?,?,?,?)',
                           (owner, name, timeline_id, idx, json.dumps({'run_id': owner, 'at': 100, 'view': view})))

        expected = [{'run_id': old_id, 'run_title': 'work', 'timeline_id': timeline_id,
                     'name': 'Results', 'summary': 'Two scores', 'at': 100, 'series': series}]
        self.assertEqual(monitoring.overview(self.store)['result_charts'], expected)

        def charts(group):
            return monitoring.overview(self.store, run_group=group, charts_only=True, limit=1)

        self.engine.command(old_id, 'pause')
        self.assertEqual(charts('active')['result_charts'], expected)
        self.engine.command(old_id, 'terminate')
        unscored = self.store.create(self.key, 'No chart')
        self.engine.command(unscored['id'], 'terminate')
        self.assertEqual(charts('active')['total_runs'], 0)
        self.assertEqual(charts('finished')['total_runs'], 1)
        self.assertEqual(charts('finished')['result_charts'], expected)

        second = self.tools.call('start_run', {
            'key': self.key, 'timeline_id': timeline_id, 'title': 'Continued work', 'request_id': 'continued-chart',
        })
        new_view = {'at': 200, 'run_id': second['run_id'], 'view': {'series': [{'label': 'F1', 'points': [[1, 2]]}]}}
        with work.transaction(self.store) as db:
            db.execute('INSERT INTO observations VALUES(?,?,?,?,?,?,?)',
                       (second['run_id'], 'Results', timeline_id, 'gen-next', '{}', 0, None))
            db.execute('INSERT INTO observation_views(run_id,name,timeline_id,job_id,document) VALUES(?,?,?,?,?)',
                       (second['run_id'], 'Results', timeline_id, 99, json.dumps(new_view)))

        self.assertEqual(charts('finished')['result_charts'], expected)
        self.assertEqual(monitoring.charts_for_run(self.store, old_id), expected)
        self.assertEqual(charts('active')['result_charts'][0]['series'][0]['points'], [[1, 2]])
        views_by_name = {v['name']: v['run_id'] for v in self.tools.call('observations', {'action': 'read', 'timeline_id': timeline_id})['views']}
        self.assertEqual(views_by_name['Results'], second['run_id'])

    def test_sample_history_bounds_sampling_health_and_dashboard_visibility(self):
        m = self.tools.call('manage_monitor', {
            'action': 'start', 'request_id': 'history', 'interval': 10,
            'script': {'command': ['unused'], 'display': 'bars', 'metrics': [{'key': 'count', 'label': 'Count', 'unit': '个'}]},
        })['monitor']
        with work.transaction(self.store) as db:
            for i in range(245):
                monitoring.record_sample(db, m['id'], str(i), {'count': i, 'status': 'running'}, None)
            monitoring.record_sample(db, m['id'], 'error', None, 'timeout')
            monitoring.record_sample(db, m['id'], 'error', None, 'timeout')

        rows = self.tools.call('read_monitor', {'view': 'history', 'monitor_id': m['id'], 'limit': 240})['samples']
        self.assertEqual(len(rows), 240)
        self.assertEqual(rows[0]['data']['count'], 6)
        self.assertEqual((rows[-1]['data'], rows[-1]['error'], rows[-1]['call_id']), (None, 'timeout', 'error'))
        projected = self.tools.call('read_monitor', {'view': 'history', 'monitor_id': m['id'], 'metric': 'count', 'limit': 2})
        self.assertEqual(projected['points'], [{'at': rows[-2]['at'], 'value': 244}, {'at': rows[-1]['at'], 'value': None}])

        with work.transaction(self.store) as db:
            m.update(sample={'at': time.time() - 1000, 'data': {'status': 'running', 'count': 5}}, error=None)
            work.put(db, 'monitor', m)
        row = monitoring.overview(self.store)['monitors'][0]
        self.assertEqual((row['data_state'], row['sample']['data']['status']), ('stale', 'running'))
        with work.transaction(self.store) as db:
            m['error'] = 'timeout'
            work.put(db, 'monitor', m)
        row = monitoring.overview(self.store)['monitors'][0]
        self.assertEqual((row['data_state'], row['status'], row['display'], row['metrics'][0]['unit']), ('error', 'running', 'bars', '个'))

        # Visibility toggle & wait_for monitor condition
        self.tools.call('manage_monitor', {
            'action': 'register', 'script_id': 'shared', 'revision': 0,
            'script': {'command': [sys.executable, '-c', 'print(\'{"count":1}\')']},
        })
        visible = self.tools.call('manage_monitor', {
            'action': 'start', 'request_id': 'visible', 'script_id': 'shared', 'interval': 60, 'show_on_dashboard': True,
        })['monitor']
        run = self.start()
        internal = self.tools.call('manage_monitor', {
            'action': 'start', 'request_id': 'internal', 'script_id': 'shared', 'interval': 60, 'run_id': run['run_id'],
        })['monitor']
        self.engine.work.tick()
        for future in list(self.engine.futures):
            future.result(timeout=5)

        wait = self.tools.call('wait_for', dict(
            self.session, timeline_id=run['timeline_id'], key='internal',
            sources={'m': {'kind': 'monitor', 'id': internal['id']}},
            condition={'op': 'eq', 'args': [{'path': 'm.data.count'}, 1]},
        ))['wait']
        self.assertEqual(wait['state'], 'ready')
        public = monitoring.overview(self.store, dashboard_only=True)
        self.assertEqual([x['id'] for x in public['monitors']], [visible['id']])
        self.assertEqual(public['waits'], [])
        self.tools.call('manage_monitor', {'action': 'set_visibility', 'monitor_id': internal['id'], 'show_on_dashboard': True})
        self.assertEqual({x['id'] for x in monitoring.overview(self.store, dashboard_only=True)['monitors']},
                         {visible['id'], internal['id']})


class ObservationTests(WorkContextFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._active_tools = None

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, value):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

            def do_GET(self):
                self._reply({'workspace_id': 'observation-test'})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self._reply(cls._active_tools.respond(body['tool'], body['arguments']))

        cls._http = ThreadingHTTPServer(('127.0.0.1', 0), Endpoint)
        cls._thread = threading.Thread(target=cls._http.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls._http.shutdown()
        cls._thread.join()
        cls._http.server_close()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        type(self)._active_tools = self.tools
        self.engine.platform_url = f'http://127.0.0.1:{self._http.server_port}'
        self.turn = self.start()
        self.initialize(self.turn)
        self.engine.tick(self.turn['run_id'])
        self.engine.event(self.turn['run_id'], 'fixture-state', 'result', {'value': 'fixture'})
        self.engine.tick(self.turn['run_id'])
        self.run_id = self.turn['run_id']
        self.tid = self.turn['timeline_id']
        self.claim()

    def update(self, **options):
        return self.tools.call('control_run', dict(action='update_method', run_id=self.run_id, token=self.turn['token'], **options))

    def views(self):
        return self.tools.call('observations', {'action': 'read', 'timeline_id': self.tid})

    def finish(self):
        self.rt.call('finish', {})

    def claim(self):
        self.turn.update(self.tools.call('acquire_run', {'run_id': self.run_id}))
        self.rt = RunTools(self.store, self.run_id, self.turn['token'])

    def drain(self):
        for _ in range(4):
            jobs = observations.collect(self.store)
            if not jobs:
                return
            for job in jobs:
                observations.execute(self.engine, job)
        self.fail('observation loop did not settle')

    def test_snapshot_fanout_refresh_method_update_and_failure_facts(self):
        self.update(observations={'a': chart('A'), 'b': chart('B')})
        initial = observations.collect(self.store)
        self.assertEqual(len(initial), 2)
        task = self.rt.call('edit_tasks', {'action': 'add_task', 'key': 'job', 'node_id': 'work', 'inputs': {}})['tasks'][0]['id']
        self.finish()
        self.engine.tick(self.run_id)
        self.engine.event(self.run_id, 'e', 'result', {'value': 'measured'})
        self.engine.tick(self.run_id)
        self.assertEqual(self.store.get(self.run_id)['tasks'][task]['status'], 'completed')

        for job in initial:
            observations.execute(self.engine, job)
        self.assertEqual({v['view']['summary'] for v in self.views()['views']}, {'A1', 'B1'})
        self.drain()
        self.claim()
        self.assertFalse(any(n['id'].startswith('observation:') for n in self.store.get(self.run_id)['notifications']))

        self.tools.call('observations', {'action': 'refresh', 'run_id': self.run_id, 'name': 'a', 'token': self.turn['token']})
        stale_job = observations.collect(self.store)[0]
        self.update(observations={'a': chart('new'), 'b': None})
        self.drain()
        observations.execute(self.engine, stale_job)
        data = self.views()
        self.assertEqual([r['name'] for r in data['arrangements']], ['a'])
        self.assertIn('new1', [v['view']['summary'] for v in data['views']])

        # Failure facts & recovery queryable via read_run(view='facts')
        bad = chart('metrics')
        bad['steps'][0]['command'] = [sys.executable, '-c', 'raise SystemExit("metrics unavailable")']
        self.update(observations={'metrics': bad})
        self.drain()
        failed = self.tools.call('read_run', {'view': 'facts', 'run_ids': [self.run_id], 'source': 'observations', 'filters': {'status': 'failed'}})['items']
        self.assertEqual(failed[0]['subject'], 'metrics')
        self.assertIn('metrics unavailable', failed[0]['reason'])

        self.update(observations={'metrics': chart('Recovered')})
        self.drain()
        hist = self.tools.call('read_run', {'view': 'facts', 'run_ids': [self.run_id], 'source': 'history', 'filters': {'kind': 'observation_failed'}})['items']
        self.assertEqual(len(hist), 1)
        ok_items = self.tools.call('read_run', {'view': 'facts', 'run_ids': [self.run_id], 'source': 'observations', 'filters': {'status': 'completed'}})['items']
        self.assertTrue(any(it['summary'] == 'Recovered1' for it in ok_items))

    def test_rollback_no_event_and_interrupted_claim_recovery(self):
        with self.store.connection() as db:
            pos = events.position(db)
            events.emit(db, 'state', self.tid, self.run_id, 'score', {})
            db.rollback()
            self.assertEqual(events.position(db), pos)
        self.update(observations={'a': chart('A')})
        with work.transaction(self.store) as db:
            db.execute("UPDATE observation_jobs SET status='running'")
        work.WorkRuntime(self.engine)
        self.assertEqual(self.views()['arrangements'][0]['status'], 'pending')
        self.drain()
        self.assertEqual(self.views()['views'][0]['view']['summary'], 'A0')

    def test_published_follow_preserves_local_overrides_inflight_views_and_roles(self):
        self.update(follow=True, observations={'local': chart('local')})
        task = self.rt.call('edit_tasks', {'action': 'add_task', 'key': 'one', 'node_id': 'work', 'inputs': {}})['tasks'][0]['id']
        self.finish()
        self.engine.tick(self.run_id)
        old_attempt = self.store.get(self.run_id)['tasks'][task]['execution_id']
        pinned = self.tools.call('start_run', dict(self.session, key=self.key, title='pinned', request_id='pinned'))

        doc, _ = load_installed(self.store.filename, self.key)
        bp = copy.deepcopy(doc['loop_definition'])
        bp.update(version='next', observations={'team': chart('team')})
        impl = copy.deepcopy(doc['implementations'])
        next(iter(impl['work']['options'].values()))['event'] = 'new-event'
        installed = install(self.store, make_archive({'loop_definition': bp, 'implementations': impl}, {}))
        self.store.publish(bp, impl)

        updated = self.store.get(self.run_id)
        self.assertEqual(updated['loop_key'], installed['key'])
        self.assertEqual(self.store.get(pinned['run_id'])['loop_key'], self.key)
        self.assertEqual(updated['tasks'][task]['execution_id'], old_attempt)
        self.assertEqual({r['name'] for r in self.views()['arrangements']}, {'team', 'local'})

        self.engine.event(self.run_id, 'old-finish', 'result', {'value': 'old'})
        self.engine.tick(self.run_id)
        self.claim()
        new_task = self.rt.call('edit_tasks', {'action': 'add_task', 'key': 'two', 'node_id': 'work', 'inputs': {}})['tasks'][0]['id']
        self.finish()
        self.engine.tick(self.run_id)
        self.engine.event(self.run_id, 'new-finish', 'new-event', {'value': 'new'})
        self.engine.tick(self.run_id)
        self.assertEqual(self.store.get(self.run_id)['tasks'][new_task]['status'], 'completed')
        self.drain()
        self.assertEqual({v['view']['summary'] for v in self.views()['views']}, {'team2', 'local2'})

        # Removing default observation keeps local arrangement & existing views; packaged script update redraws
        bp_removed = dict(bp, version='without-team', observations={})
        self.store.publish(bp_removed, impl)
        self.assertEqual([a['name'] for a in self.views()['arrangements']], ['local'])
        self.assertEqual({v['name'] for v in self.views()['views']}, {'team', 'local'})

        cfg = {'steps': [{'kind': 'command', 'command': [sys.executable, 'view.py']}], 'on': {'kind': 'state'}, 'each': True}
        old_pkg = published(self.store, install(self.store, make_archive(
            {'loop_definition': dict(bp_removed, version='pkg-1', observations={'chart': cfg}), 'implementations': impl},
            {'view.py': (b'import json; print(json.dumps({"summary": "pkg-v1"}))', False)},
        )))['key']
        self.drain()
        with self.store.edit(self.run_id) as run:
            apply_state(run, run['executions'][0], [{'type': 'score', 'id': 'test', 'value': 10}])
        published(self.store, install(self.store, make_archive(
            {'loop_definition': dict(bp_removed, version='pkg-2', observations={'chart': cfg}), 'implementations': impl},
            {'view.py': (b'import json; print(json.dumps({"summary": "pkg-v2"}))', False)},
        )))
        self.drain()
        self.assertTrue(any(v['view'].get('summary') == 'pkg-v2' for v in self.views()['views']))
        manage_loop(self.store, key=old_pkg, delete=True)

        # Follow update preserves disabled run roles and replaces removed node references
        case = RuntimeFixture()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.bp['nodes']['repair'] = node()
        case.implementations['repair'] = copy.deepcopy(case.implementations['produce'])
        case.bp.update(fallback_node='repair', global_agent_node='produce')
        entry = case.start()
        case_tools = PlatformTools(case.store)
        run_tools = RunTools(case.store, case.id, entry['token'])
        run_tools.call('control_run', {
            'action': 'change_settings', 'revision': case.read()['settings']['revision'],
            'change': {'global_agent_node': '', 'fallback_node': None},
        })
        case_tools.call('control_run', {'action': 'update_method', 'run_id': case.id, 'token': entry['token'], 'follow': True})
        case.store.publish(dict(case.bp, version='metadata'), case.implementations)
        self.assertFalse(case.read()['settings']['fallback_node'])
        self.assertFalse(case.read()['settings']['global_agent_node'])

        run_tools.call('control_run', {
            'action': 'change_settings', 'revision': case.read()['settings']['revision'],
            'change': {'global_agent_node': 'repair'},
        })
        trimmed = copy.deepcopy(case.bp)
        trimmed.update(version='remove-repair', fallback_node=None)
        del trimmed['nodes']['repair']
        case.store.publish(trimmed, {k: v for k, v in case.implementations.items() if k != 'repair'})
        self.assertEqual(case.read()['settings']['global_agent_node'], 'produce')
        self.assertFalse(case.read()['settings']['fallback_node'])

    def test_remote_observer_receipt_recovery_and_metadata_only_condition(self):
        worker = {'id': 'worker', 'name': 'Observation worker', 'owner': 'test', 'receiver_revision': 2}
        self.engine.executors.register(worker)
        self.update(observations={
            'clock': {
                'on': None,
                'condition': {'op': 'eq', 'args': [{'path': 'reason'}, 'initial']},
                'steps': [{'kind': 'command', 'executor': worker['id'], 'command': ['clock-view']}],
            },
        })
        with patch('loop_anything.runtime.business_state.record_query', side_effect=AssertionError('unexpected history query')):
            self.drain()
            clock_pkt, = self.engine.executors.poll(worker)['jobs']
            self.engine.executors.report(clock_pkt['id'], clock_pkt['token'], {
                'sequence': 1, 'state': 'completed',
                'result': {'returncode': 0, 'stdout': '{"summary":"Clock done"}', 'stderr': ''},
            })
            self.drain()

        self.update(observations={
            'clock': None,
            'remote': {
                'steps': [{'kind': 'command', 'executor': worker['id'], 'command': ['remote-view']}],
            },
        })
        self.drain()
        packet, = self.engine.executors.poll(worker)['jobs']
        with work.transaction(self.store) as db:
            db.execute("UPDATE observation_jobs SET status='running'")
        work.WorkRuntime(self.engine)
        self.drain()
        self.assertEqual([j['id'] for j in self.engine.executors.poll(worker)['jobs']], [packet['id']])
        self.engine.executors.report(packet['id'], packet['token'], {
            'sequence': 1, 'state': 'completed',
            'result': {'returncode': 0, 'stdout': '{"summary":"Remote result"}', 'stderr': ''},
        })
        self.drain()

        self.assertTrue(self.engine.executors.get(packet['id'])['applied'])
        self.assertEqual({v['name']: v['view']['summary'] for v in self.views()['views']}['remote'], 'Remote result')

        self.tools.call('observations', {'action': 'refresh', 'run_id': self.run_id, 'token': self.turn['token'], 'name': 'remote'})
        self.drain()
        late, = self.engine.executors.poll(worker)['jobs']
        self.update(observations={'remote': None})
        self.engine.executors.report(late['id'], late['token'], {
            'sequence': 1, 'state': 'completed',
            'result': {'returncode': 0, 'stdout': '{"summary":"Retired"}', 'stderr': ''},
        })
        observations.release_receipts(self.engine)
        self.assertTrue(self.engine.executors.get(late['id'])['applied'])
        self.assertFalse(self.views()['arrangements'])

    def test_hook_signal_schedule_notify_and_committed_state_revisions(self):
        definition = chart('Chart')
        definition.update(on={'kind': 'signal', 'subject': 'score-ready'}, every=3600,
                          notify_on=['schedule'], route='workspace', web_url='https://team.example')
        step2 = "import sys,json;d=json.load(sys.stdin);print(json.dumps({'summary':d['reason']+' '+d['previous']['summary']}))"
        definition['steps'].append({'kind': 'agent', 'command': [sys.executable, '-c', step2], 'prompt': '{{context}}'})

        rev_prog = READ_HELPER + """e=d['trigger']
r=read('read_timeline_data', collection='state', type=e['type'],id=e['subject'],revision=e['revision'])[0] if e else None
print(json.dumps({'summary':str(r['value']) if r else 'initial'}))
"""
        self.update(observations={
            'result': definition,
            'revisions': {
                'on': {'kind': 'state', 'type': 'metric'}, 'each': True, 'notify_on': ['event'],
                'condition': {'op': 'eq', 'args': [{'path': 'reason'}, 'event']},
                'steps': [{'kind': 'command', 'command': [sys.executable, '-c', rev_prog]}],
            },
        })
        run = self.store.get(self.run_id)
        hook = {'id': 'scored', 'action': 'signal', 'name': 'score-ready', 'target': {'node': 'work'},
                'frequency': 'always', 'phase': 'after'}
        self.rt.call('control_run', {'action': 'change_settings', 'revision': run['settings']['revision'], 'change': {'hooks': [hook]}})
        self.drain()

        for score in (12, 27):
            with self.store.edit(self.run_id) as current:
                apply_state(current, current['executions'][0], [{'type': 'metric', 'id': 'best', 'value': score}])
        self.rt.call('edit_tasks', {'action': 'add_task', 'key': 'score', 'node_id': 'work', 'inputs': {}})
        self.finish()
        self.engine.tick(self.run_id)
        self.engine.event(self.run_id, 'scored', 'result', {'value': 'measured'})
        self.engine.tick(self.run_id)
        self.drain()

        by_name = {v['name']: v['view']['summary'] for v in self.views()['views']}
        self.assertEqual(by_name['result'], 'event Chart1')
        self.assertEqual(by_name['revisions'], '27')
        obs_msgs = [n['message'] for n in self.store.get(self.run_id)['notifications'] if n['id'].startswith('observation:')]
        self.assertEqual(obs_msgs, ['12', '27'])

        with work.transaction(self.store) as db:
            db.execute("UPDATE observations SET due=0 WHERE name='result'")
        self.drain()
        sched_notices = [n for n in self.store.get(self.run_id)['notifications']
                         if n['id'].startswith('observation:') and 'schedule Chart1' in n['message']]
        self.assertEqual(len(sched_notices), 1)
        self.assertIn('/#work/timelines/' + self.tid, sched_notices[0]['message'])

    def test_platform_extracts_large_history_before_remote_render(self):
        team = self.root / 'team'
        team.mkdir()
        self.engine.executors.root = str(team)
        receiver = Receiver({'server': 'nas://' + str(team)}, self.root / 'receiver')
        self.addCleanup(receiver.close)
        receiver.tick()
        self.engine.executors.sync()

        private = 'LOCAL_EVIDENCE_ONLY'
        with self.store.edit(self.run_id) as run:
            history = [{'type': 'notes', 'id': str(i), 'value': private + 'x' * (64 * 1024)} for i in range(12)]
            history.append({'type': 'trial', 'id': 'candidate', 'value': {'latency': 37, 'notes': private}})
            apply_state(run, run['executions'][0], history)

        extract = READ_HELPER + """assert 'state' not in d and 'results' not in d
points=[[i,r['value']['latency']] for i,r in enumerate(read('read_timeline_data',collection='state',type='trial'))]
print(json.dumps({'points':points}))
"""
        render = """from helper import label
import json,subprocess,sys
d=json.load(sys.stdin)
request={'key':d['loop_key'],'asset_path':'units.txt'}
unit=json.loads(subprocess.check_output([sys.executable,d['platform_client'],'read_loop','--arguments',json.dumps(request)]))['value']['content']
assert unit=='ms' and not ({'results','state','trigger','timeline'} & d.keys())
print(json.dumps({'series':[{'label':label,'points':d['previous']['points']}]}))
"""
        doc, _ = load_installed(self.store.filename, self.key)
        bp = dict(doc['loop_definition'], version='plot-assets')
        assets = {
            'draw.py': (render.encode(), False),
            'helper.py': (b'label="latency"\n', False),
            'units.txt': (b'ms', False),
            'scratch/unused.bin': (b'UNUSED_RESOURCE' * 10000, False),
        }
        installed = install(self.store, make_archive({'loop_definition': bp, 'implementations': doc['implementations']}, assets))
        self.update(key=installed['key'], observations={
            'latency': {
                'on': {'kind': 'state', 'type': 'trial'},
                'condition': {'op': 'ge', 'args': [{'op': 'len', 'args': [{'path': 'state'}]}, 1]},
                'steps': [
                    {'kind': 'command', 'command': [sys.executable, '-c', extract]},
                    {'kind': 'agent', 'executor': receiver.ident, 'cwd': 'scratch',
                     'command': [sys.executable, '../draw.py'], 'asset_manifest': ['helper.py']},
                ],
            },
        })
        self.drain()
        packet, = self.engine.executors.poll(receiver.metadata())['jobs']
        self.assertEqual({f['path'] for f in packet['payload']['resources']['files']}, {'helper.py', 'draw.py'})
        context = packet['payload']['prompt_context']
        self.assertEqual(context['previous'], {'points': [[0, 37]]})
        self.assertNotIn(private, json.dumps(packet))
        self.assertLess(len(json.dumps(context)), 1024)

        work.WorkRuntime(self.engine)
        deadline = time.monotonic() + 10
        with patch('loop_anything.runtime.business_state.record_page', side_effect=AssertionError('re-read history on receipt')):
            while time.monotonic() < deadline:
                self.engine.executors.sync()
                receiver.tick()
                self.drain()
                if self.views()['views']:
                    break
                time.sleep(0.01)
        self.assertEqual(self.views()['views'][0]['view']['series'], [{'label': 'latency', 'points': [[0, 37]]}])
        self.assertTrue(self.engine.executors.get(packet['id'])['applied'])


if __name__ == '__main__':
    unittest.main()
