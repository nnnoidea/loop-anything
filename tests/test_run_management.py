"""Run library queries, deletion & cross-Run cleanup, direct Run controls, and composable Run facts."""
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install, installed_assets, load_installed, make_archive
from loop_anything.runtime import run_methods, work
from loop_anything.runtime.collaboration import ensure_loop, reconcile
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.run_library import delete_run, list_runs, manage_loop, update_run
from loop_anything.runtime.store import Store
from tests.runtime_fixture import RuntimeFixture, WorkContextFixture, client_work, seeded_draft, task_spec


class RunLibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=self.tmp.name + '/identity')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.tools = PlatformTools(self.store)
        self.draft = seeded_draft(self.tools, {'name': 'Research'})
        self.draft = self.tools.call('edit_loop', {'action': 'set_loop', 'draft_id': self.draft['draft_id'],
                                                   'revision': self.draft['revision'], 'handbook': 'Run the agreed task.'})
        self.key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': self.draft['draft_id'], 'revision': self.draft['revision']})['key']

    def create(self, name='tdh', title='Run', created=10, active=20):
        run = self.store.create(self.key, title, created_by=name)
        with self.store.edit(run['id']) as current:
            current['created_at'] = created
            current['last_activity_at'] = active
        return run['id']

    def end(self, ident):
        with self.store.edit(ident) as run:
            run['status'] = 'terminated'

    def test_summary_pagination_user_action_metadata_and_activity_tracking(self):
        ids = [self.create('tdh' if i % 2 else 'alice', f'Trial {i}', i, 100 - i) for i in range(6)]
        with patch.object(self.store, '_load', side_effect=AssertionError('Loaded a Timeline')):
            first = list_runs(self.store, limit=3)
            second = list_runs(self.store, limit=3, offset=first['next_offset'])
            self.assertEqual(first['total'], 6)
            self.assertFalse(set(r['id'] for r in first['runs']) & set(r['id'] for r in second['runs']))
            self.assertEqual({g['created_by']: g['count'] for g in first['groups']}, {'tdh': 3, 'alice': 3})
            subset = list_runs(self.store, created_by='tdh', created_from=1, created_to=4, sort='created_at', order='asc')
            self.assertEqual([r['id'] for r in subset['runs']], [ids[1], ids[3]])
            self.assertEqual(list_runs(self.store, query='alice')['total'], 3)

        # user_action is scoped to requested run_ids
        with self.store.edit(ids[0]) as run:
            task = next(iter(run['tasks'].values()))
            task['status'] = 'waiting_user'
            run['task_dispositions'] = {task['id']: {'reason': '确认本轮结果'}}
        self.assertEqual(self.tools.call('list_runs', {'run_ids': [ids[0]]})['runs'][0]['user_action']['label'], '确认本轮结果')
        self.assertNotIn('user_action', list_runs(self.store, run_ids=[ids[1]])['runs'][0])

        # Activity tracking ignores polling/reads while capturing real progress changes; metadata updates work after end
        with self.store.edit(ids[2]) as run:
            run['executions'].append({'id': 'fake', 'task_id': 'initialize', 'status': 'waiting', 'implementation': {'kind': 'external'}})
            with patch('time.time', return_value=30):
                Store.log(run, 'observation', 'Checking')
            self.assertEqual(run['last_activity_at'], 98)
            detail = {'from': 'waiting', 'to': 'waiting', 'event': 'progress', 'detail': {'progress': 10, 'observed_at': 30}}
            with patch('time.time', return_value=120):
                Store.log(run, 'transition', 'progress', 'fake', detail)
            self.assertEqual(run['last_activity_at'], 120)
            detail['detail']['observed_at'] = 130
            with patch('time.time', return_value=130):
                Store.log(run, 'transition', 'progress', 'fake', detail)
            self.assertEqual(run['last_activity_at'], 120)

        self.end(ids[2])
        updated = update_run(self.store, ids[2], 0, title='Renamed', created_by=' tao ', archived=True)
        self.assertEqual((updated['created_by'], updated['metadata_revision']), ('tao', 1))
        self.assertEqual(list_runs(self.store, archived='only')['runs'][0]['title'], 'Renamed')

    def test_delete_guards_for_children_workers_remote_receipts_sessions_and_collaborations(self):
        parent, child = self.create(), self.create()
        with self.store.edit(child) as run:
            run['parent_call'] = {'run_id': parent, 'task_id': 'call', 'execution_id': 'call-1'}
        self.assertEqual(list_runs(self.store, root_only=True)['total'], 1)
        with self.assertRaises(Conflict):
            delete_run(self.store, parent, 0)
        self.end(child)
        self.end(parent)
        with self.assertRaises(Conflict):
            delete_run(self.store, parent, 0)  # Child still exists

        # Worker active, unapplied executor_calls, interrupted execution_sessions, and running communication_requests block delete
        with self.store.edit(child) as run:
            run['executions'].append({'id': 'live', 'task_id': 'initialize', 'worker_active': 'worker', 'implementation': {'kind': 'agent'}})
        with self.assertRaises(Conflict):
            delete_run(self.store, child, 0)
        with self.store.edit(child) as run:
            run['executions'][0].pop('worker_active')

        with self.store.connection() as db:
            db.execute('CREATE TABLE communication_requests (id TEXT PRIMARY KEY,document TEXT)')
            req = {'id': 'req-1', 'state': 'completed', 'collaboration': {'run_id': child, 'task_id': 'collect'}, 'result': {'answer': 'ok'}}
            db.execute('INSERT INTO communication_requests VALUES (?,?)', ('req-1', json.dumps(req)))
            db.execute('CREATE TABLE executor_calls (id TEXT PRIMARY KEY,document TEXT NOT NULL)')
            job = {'state': 'completed', 'applied': False, 'metadata': {'kind': 'task', 'run_id': child}}
            db.execute('INSERT INTO executor_calls VALUES (?,?)', ('remote-1', json.dumps(job)))
            db.execute('CREATE TABLE execution_sessions (id TEXT PRIMARY KEY,run_id TEXT,document TEXT NOT NULL)')
            db.execute('INSERT INTO execution_sessions VALUES (?,?,?)', ('sess-1', child, json.dumps({'state': 'interrupted'})))
            db.commit()

        with self.assertRaises(Conflict):
            delete_run(self.store, child, 0)
        with self.store.connection() as db:
            job['applied'] = True
            db.execute('UPDATE executor_calls SET document=?', (json.dumps(job),))
            db.commit()
        with self.assertRaises(Conflict):
            delete_run(self.store, child, 0)  # Still blocked by interrupted native session
        with self.store.connection() as db:
            db.execute('UPDATE execution_sessions SET document=?', (json.dumps({'state': 'released', 'native_session': {'id': 'retained-native'}}),))
            db.commit()

        delete_run(self.store, child, 0)
        delete_run(self.store, parent, 0)
        with self.store.connection() as db:
            retained_req = json.loads(db.execute('SELECT document FROM communication_requests').fetchone()[0])
            self.assertTrue(retained_req['collaboration']['deleted'])
            self.assertIn('retained-native', db.execute('SELECT document FROM execution_sessions').fetchone()[0])
        reconcile(SimpleNamespace(store=self.store, requests=lambda: [dict(req, origin='local')],
                                  settings=lambda: {'instance_id': 'local'}, get=lambda _: retained_req))

    def test_loop_and_draft_deletion_package_cache_call_references_and_client_profile(self):
        # Draft revision conflict & deletion
        manage_loop(self.store, draft_id=self.draft['draft_id'], revision=self.draft['revision'], archived=True)
        self.assertEqual(self.store.drafts(False), [])
        with self.assertRaises(Conflict):
            manage_loop(self.store, draft_id=self.draft['draft_id'], revision=999, delete=True)

        # Real loop call references block deletion, while parameter schema examples do not
        caller = seeded_draft(self.tools, {'name': 'Caller'})
        caller = self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': caller['draft_id'], 'revision': caller['revision'],
            'node_id': 'initialize', 'kind': 'loop', 'loop': {'key': self.key}, 'clear': ['command', 'lifecycle']})
        with self.assertRaises(Conflict):
            manage_loop(self.store, key=self.key, delete=True)
        manage_loop(self.store, draft_id=caller['draft_id'], revision=caller['revision'], delete=True)
        manage_loop(self.store, draft_id=self.draft['draft_id'], revision=self.draft['revision'], delete=True)

        # Package cache cleanup & reinstallability + builtin collaboration recreation
        document, root = load_installed(self.store.filename, self.key)
        raw = make_archive(document, installed_assets(document, root))
        cache = root / '__pycache__' / 'mod.pyc'
        cache.parent.mkdir()
        cache.write_bytes(b'bytecode')
        res = manage_loop(self.store, key=self.key, delete=True)
        self.assertFalse(root.exists())
        self.assertFalse(res['package_files_retained'])
        self.assertEqual(install(self.store, raw)['key'], self.key)

        collab_key = ensure_loop(self.store)
        manage_loop(self.store, key=collab_key, delete=True)
        self.assertEqual(ensure_loop(self.store), collab_key)

        # Client profile inheritance and broken profile resilience
        spec = importlib.util.spec_from_file_location('run_profile_client', 'skills/loop-anything-platform/scripts/call.py')
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        profile = Path(self.tmp.name) / 'profile.json'
        profile.write_text('{broken')
        with patch.dict(os.environ, LOOP_ANYTHING_PROFILE=str(profile)), patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
            with client_work('http://example.invalid', [('loop', 'test')]), \
                 patch.object(client, 'fetch', return_value={'ok': True, 'workspace_id': 'test-workspace'}) as fetch, \
                 patch.object(sys, 'argv', ['call.py', 'start_run', '--url', 'http://example.invalid', '--arguments', '{}']):
                with self.assertRaises(SystemExit) as done:
                    client.main()
                self.assertEqual(done.exception.code, 0)
                self.assertNotIn('created_by', json.loads(fetch.call_args.kwargs['data'])['arguments'])

            with patch.object(sys, 'argv', ['call.py', 'profile', '--name', 'tdh']):
                client.main()
            with client_work('http://example.invalid', [('loop', 'test')]), \
                 patch.object(client, 'fetch', return_value={'ok': True, 'workspace_id': 'test-workspace'}) as fetch, \
                 patch.object(sys, 'argv', ['call.py', 'start_run', '--url', 'http://example.invalid', '--arguments', '{"key":"test","title":"Run"}']):
                with self.assertRaises(SystemExit):
                    client.main()
                self.assertEqual(json.loads(fetch.call_args.kwargs['data'])['arguments']['created_by'], 'tdh')


class RunCleanupAndControlTests(unittest.TestCase):
    def test_direct_controls_complete_without_agent_and_are_idempotent(self):
        case = WorkContextFixture()
        case.setUp()
        self.addCleanup(case.doCleanups)
        tools = case.tools
        start = tools.call('start_run', dict(key=case.key, title='Direct controls', request_id='start'))
        run = start['run_id']

        def control(key, op, **args):
            return tools.call('control_run', dict(action='submit_request', request_id=key, run_id=run, operation=op, arguments=args))

        self.assertEqual(control('pause', 'command', action='pause')['result']['status'], 'paused')
        self.assertEqual(control('resume', 'command', action='resume')['result']['status'], 'running')
        case.initialize(start)
        case.engine.tick(run)
        task = next(iter(case.store.get(run)['tasks']))
        changes = [{'tool': 'change_task', 'arguments': {'task_id': task, 'operation': 'cancel', 'reason': 'User request'}}]
        saved = control('cancel', 'edit_tasks', changes=changes)
        self.assertEqual(control('cancel', 'edit_tasks', changes=changes), saved)
        with self.assertRaises(Conflict):
            control('cancel', 'command', action='pause')
        control('end', 'command', action='terminate')
        deleted = control('delete', 'delete_run', metadata_revision=0)
        self.assertTrue(deleted['result']['deleted'])
        self.assertEqual(tools.call('control_run', {'action': 'read_request', 'request_id': 'delete'}), deleted)

    def test_cross_run_waits_and_rearrangements_survive_ended_run_deletion(self):
        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        base.bp['state'] = {'id': 'research', 'types': {'question': {'mode': 'current', 'summary': ['status'], 'schema': {'type': 'object'}}}}
        base.bp['plans'] = {'experiment': {'parameters': {'type': 'object'}, 'steps': {'observe': {'node': 'wait', 'inputs': {}}}}}
        tools = PlatformTools(base.store)
        session = tools.call('work_session', {
            'action': 'register', 'process_id': os.getpid(), 'native_session': {'provider': 'custom', 'id': 'test', 'cwd': os.getcwd()},
            'implementation': {'kind': 'agent', 'command': ['unused'], 'resume_command': ['unused', '{{session_id}}', '{{prompt}}']}})

        e = base.start()
        op = {'tool': 'build_plan', 'arguments': {'name': 'experiment', 'key': 'one', 'work_key': 'experiment:one', 'values': {}}}
        RunTools(base.store, base.id, e['token']).call('report_task', {
            'task_id': e['task_id'], 'report_id': 'init', 'event': 'completed',
            'envelope': {'settings': {'objective': 'Compare'}, 'outputs': {'a': 'A', 'b': 'B'},
                         'state': [{'type': 'question', 'id': 'q1', 'value': {'status': 'open'}}],
                         'operations': [op], 'tasks': [task_spec('experiment', 'wait', outputs={'text': 'result'})]}})
        RunTools(base.store, base.id, e['token']).call('finish', {})
        base.engine.tick(base.id)
        run = base.store.get(base.id)
        timeline = run['timeline_id']

        monitor = tools.call('manage_monitor', {'action': 'start', 'request_id': 'gpu', 'interval': 60, 'script': {'command': ['unused']}})['monitor']
        with work.transaction(base.store) as db:
            monitor['sample'] = {'at': time.time(), 'data': {'gpu': 4}}
            work.put(db, 'monitor', monitor)

        sources = {'job': {'kind': 'run', 'id': run['id']},
                   'task': {'kind': 'task', 'id': run['id'], 'task_id': 'experiment'},
                   'capacity': {'kind': 'monitor', 'id': monitor['id']}}
        exact = tools.call('wait_for', dict(session, timeline_id=timeline, key='exact', sources=sources, condition={
            'op': 'and', 'args': [
                {'op': 'eq', 'args': [{'path': 'task.outputs.text'}, 'original']},
                {'op': 'eq', 'args': [{'path': 'capacity.data.gpu'}, 8]},
                {'op': 'eq', 'args': [{'path': 'job.status'}, 'terminated']},
            ]}))['wait']['id']

        base.engine.event(run['id'], 'returned', 'signal', {'text': 'original'})
        base.engine.tick(run['id'])
        base.engine.command(run['id'], 'terminate')
        tools.call('control_run', {'action': 'submit_request', 'operation': 'delete_run', 'run_id': run['id'],
                                   'request_id': 'del-' + run['id'], 'arguments': {'metadata_revision': 0}})

        self.assertEqual(work.poll_wait(base.store, exact)['state'], 'waiting')
        with work.transaction(base.store) as db:
            monitor['sample'] = {'at': time.time(), 'data': {'gpu': 8}}
            work.put(db, 'monitor', monitor)
        state = work.poll_wait(base.store, exact)
        self.assertEqual(state['state'], 'ready')
        self.assertEqual(state['evidence']['task']['outputs'], {'text': 'original'})

        # Starting a new Run on the Timeline after predecessor deletion creates real tasks for work_key
        turn = tools.call('start_run', dict(session, key=run['loop_key'], title='Continue', request_id='restart', timeline_id=timeline))
        reply = RunTools(base.store, turn['run_id'], turn['token']).call('edit_tasks', dict(action='build_plan', **op['arguments']))
        actual = base.store.get(turn['run_id'])
        self.assertTrue(reply['tasks'] and all(t['id'] in actual['tasks'] for t in reply['tasks']))


class RunFactsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict('os.environ', {'LOOP_ANYTHING_IDENTITY_DIR': tmp.name + '/identity'})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'runs.db')
        self.tools = PlatformTools(self.store)
        self.timeline = self.tools.call('manage_timeline', {'action': 'create', 'objective': 'Reduce evaluation failures'})['timeline']['id']

    def method(self, version):
        bp = dict(schema_version=2, id='evaluation', version=version, handbook={'instructions': 'Evaluate inputs'},
                  nodes={'score': dict(label='核对结果', instructions='Score', inputs={}, outputs={})}, records={})
        return self.store.publish(bp, {})['key']

    def measured_run(self, key, failures, base=0):
        run = self.store.create(key, 'Measurement')
        with self.store.edit(run['id']) as r:
            for n in ('a', 'b'):
                r['tasks'][n] = dict(id=n, spec=dict(node='score', inputs={}, outputs={}), status='completed', origin={})
            for i in range(failures):
                ident = f'failed-{i}'
                r['executions'].append(dict(id=ident, node='score', task_id='a', attempt=i + 1, status='fault',
                                            created_at=base + 1, started_at=base + 1, implementation={'kind': 'command'},
                                            error="FileNotFoundError: '/tmp/score.json'"))
                self.store.log(r, 'transition', 'failed', ident, {'event': 'failed', 'accepted': True, 'to': 'retry'})
                r['history'][-1]['at'] = base + 2
            for task, start, end in [('a', 10, 20), ('b', 15, 25)]:
                start, end = base + start, base + end
                r['executions'].append(dict(id=task, node='score', task_id=task, attempt=1 + (failures if task == 'a' else 0),
                                            status='completed', created_at=start - 1, started_at=start, completed_at=end,
                                            implementation={'kind': 'external'}))
                self.store.log(r, 'transition', 'submitted', task, {'event': 'submitted', 'accepted': True, 'to': 'waiting'})
                r['history'][-1]['at'] = start + 1
                r['tasks'][task]['execution_id'] = task
            r['status'] = 'completed'
        return run['id']

    def facts(self, ids, source, **opts):
        return self.tools.call('read_run', dict(view='facts', run_ids=ids, source=source, **opts))

    def test_facts_grouping_drilldown_revision_deltas_and_retained_version(self):
        v1, v2 = self.method('1'), self.method('2')
        old, new = self.measured_run(v1, 2), self.measured_run(v2, 0)
        ids = [old, new]
        with patch.object(Store, '_load', side_effect=AssertionError('Full Run read')):
            groups = self.facts(ids, 'attempts', group_by=['version'], order_by='median_run_wall_seconds', descending=True)
            by_ver = {r['version']: r for r in groups['items']}
            self.assertEqual((by_ver['1']['count'], by_ver['2']['count']), (4, 2))
            self.assertEqual((by_ver['1']['median_run_wall_seconds'], by_ver['2']['median_run_wall_seconds']), (16, 15))
            faults = self.facts(ids, 'attempts', filters={'version': '1', 'status': 'fault'}, limit=1)
            self.assertEqual(faults['next_offset'], 1)
            exact = self.tools.call('read_run', dict(view='attempt', run_id=faults['items'][0]['run_id'], execution_id=faults['items'][0]['execution_id']))
            self.assertIn('score.json', exact['error'])
            self.assertEqual(self.facts([new, 'deleted'], 'runs')['missing_run_ids'], ['deleted'])

        with self.assertRaises(Invalid):
            self.facts(ids, 'history', group_by=['unrecognized'])

        # Revision deltas, history grouping by reason, and retained attempt keeping original version after method upgrade
        before = self.tools.call('list_runs', {'view': 'revisions', 'loop_id': 'evaluation'})['runs']
        with self.store.edit(new) as r:
            for _ in range(3):
                self.store.log(r, 'transition', 'check_error', 'a', {'event': 'check_error', 'detail': {'message': 'offline'}})
            r['status'] = 'paused'
            run_methods.apply(self.store, r, v1)
        self.assertEqual(self.facts([new], 'history', filters={'event': 'check_error'}, group_by=['reason'])['items'],
                         [{'reason': 'offline', 'count': 3, 'run_count': 1}])
        delta = self.tools.call('list_runs', {'loop_id': 'evaluation', 'known_revisions': before})
        self.assertEqual([r['id'] for r in delta['runs']], [new])
        self.assertEqual([(r['version'], r['node'], r['count']) for r in self.facts([new], 'attempts', group_by=['version', 'node'])['items']],
                         [('2', 'score', 2)])


if __name__ == '__main__':
    unittest.main()
