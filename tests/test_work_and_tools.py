"""Consolidated tests for work sessions, waits, monitors, web assignments, builtin flow routing, and platform tools."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from loop_anything.examples.loops import research, trip
from loop_anything.interfaces.agent_tasks import RunTools, acquire
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install, load_installed
from loop_anything.packaging.skill_bundle import bundle
from loop_anything.runtime import web_assignments as web, work
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.local_tasks import TaskRegistry
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.tool_client import module
from tests.runtime_fixture import (
    WorkContextFixture, client_work, runtime_acquire, runtime_run, seeded_draft, update_work,
)


ROOT = Path(__file__).resolve().parents[1]


class WorkContextAndFlowTests(WorkContextFixture):
    def setUp(self):
        super().setUp()
        self.draft = self.tools.call('edit_loop', {'action': 'copy', 'key': self.key, 'new_version': True})

    def edit_draft(self, tool, **args):
        self.draft = self.tools.call('edit_loop', dict(action=tool, draft_id=self.draft['draft_id'], revision=self.draft['revision'], **args))

    def run_route(self, implementation, when=None, skill_path=None, hooks=None, instructions=None):
        self.edit_draft('set_loop', flow_agent=implementation)
        route = {'id': 'review', 'event': 'completed', 'flow_agent': True}
        if when:
            route['when'] = when
        if skill_path:
            route['skill_path'] = skill_path
        if instructions:
            route['instructions'] = instructions
        self.edit_draft('put_node', node_id='work', routes=[route])
        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': self.draft['draft_id'], 'revision': self.draft['revision']})['key']
        started = self.tools.call('start_run', {'key': key, 'title': 'Route evidence', 'request_id': 'route-start'})
        self.assertNotIn('starter_session_id', self.store.get(started['run_id']))
        self.initialize(started)
        self.engine.tick(started['run_id'])
        if hooks:
            run = self.store.get(started['run_id'])
            self.engine.change_settings(run['id'], run['settings']['revision'], {'hooks': hooks})
        self.engine.event(started['run_id'], 'fact', 'result', {'value': 'scored'})
        self.engine.tick(started['run_id'])
        for job in list(self.engine.futures):
            job.result(timeout=15)
        return self.store.get(started['run_id'])

    def test_timeline_binding_edit_notice_and_rebind_after_completion(self):
        t = self.tools.call('manage_timeline', {'action': 'create', 'objective': 'old', 'constraints': 'limit'})['timeline']
        self.tools.call('append_timeline', {'timeline_id': t['id'], 'key': 'progress-1', 'text': 'recorded progress', 'kind': 'progress'})
        r = self.start(timeline_id=t['id'])
        current = self.tools.call('read_timeline', {'run_id': r['run_id']})
        self.assertTrue(any(e['text'] == 'recorded progress' for e in current['entries']))
        self.assertNotIn('seed', self.store.get(r['run_id'])['loop_definition'])

        before = self.store.get(r['run_id'])
        result = self.tools.call('manage_timeline', {'action': 'update', 'timeline_id': t['id'], 'revision': t['revision'], 'change': {'objective': 'new'}})
        self.assertIn('告诉用户', result['notice'])
        after = self.store.get(r['run_id'])
        self.assertEqual((before['status'], before['tasks']), (after['status'], after['tasks']))
        self.assertEqual(after['settings']['objective'], 'new')
        self.assertNotIn('authorization', after['settings'])

        # Rebind Timeline to a new Run after the first completes
        self.initialize(r)
        with self.store.edit(r['run_id']) as run:
            run['status'] = 'completed'
        second = self.tools.call('start_run', dict(self.session, key=self.key, title='next', request_id='next', timeline_id=r['timeline_id']))
        self.assertEqual(self.tools.call('read_timeline', {'timeline_id': r['timeline_id']})['timeline']['active_run_id'], second['run_id'])

        # Loading a Run whose timeline_id was stripped fails validation without mutating SQLite
        with self.store.connection() as db:
            db.execute("UPDATE runs SET document=json_remove(document,'$.timeline_id') WHERE id=?", (second['run_id'],))
            db.commit()
            raw_before = db.execute('SELECT document FROM runs WHERE id=?', (second['run_id'],)).fetchone()[0]
        with self.assertRaises(Invalid):
            Store(self.store.filename).get(second['run_id'])
        with self.store.connection() as db:
            self.assertEqual(raw_before, db.execute('SELECT document FROM runs WHERE id=?', (second['run_id'],)).fetchone()[0])

    def test_start_session_dedup_and_independent_wait_cancellation(self):
        r = self.start()
        self.assertEqual(r, self.start())
        self.assertIn('first business tasks', r['next'])
        run = self.store.get(r['run_id'])
        self.assertEqual(run['starter_session_id'], self.session['session_id'])
        self.engine.tick(run['id'])
        self.assertEqual(self.store.get(run['id'])['executions'], [])

        with self.store.edit(r['run_id']) as editable:
            editable['status'] = 'completed'
        base_wait = dict(self.session, timeline_id=r['timeline_id'], key='done',
                         sources={'job': {'kind': 'run', 'id': r['run_id']}},
                         condition={'op': 'eq', 'args': [{'path': 'job.status'}, 'completed']})
        first = self.tools.call('wait_for', base_wait)['wait']
        second = self.tools.call('wait_for', dict(base_wait, key='also-done'))['wait']
        self.assertEqual((first['state'], second['state']), ('ready', 'ready'))
        self.tools.call('manage_wait', dict(self.session, action='cancel', wait_id=first['id']))
        self.assertEqual(self.tools.call('manage_wait', {'action': 'read', 'wait_id': second['id']})['wait']['state'], 'ready')
        self.assertEqual(self.store.get(r['run_id'])['status'], 'completed')

    def test_monitor_sampling_and_unknown_monitor_wait_guard(self):
        script = {'command': [sys.executable, '-c', 'import sys,json; p=json.load(sys.stdin); print(json.dumps({"gpu":p["parameters"]["gpu"]}))']}
        self.tools.call('manage_monitor', {'action': 'register', 'script_id': 'gpu', 'revision': 0, 'script': script})
        self.assertEqual(self.tools.call('read_monitor', {'view': 'list'})['monitors'], [])
        first = self.tools.call('manage_monitor', {'action': 'start', 'request_id': 'first', 'script_id': 'gpu', 'parameters': {'gpu': 8}, 'interval': 60})['monitor']
        second = self.tools.call('manage_monitor', {'action': 'start', 'request_id': 'second', 'script': script, 'parameters': {'gpu': 4}, 'interval': 60})['monitor']
        self.engine.work.tick()
        for f in list(self.engine.futures):
            f.result(timeout=5)
        self.assertEqual(self.tools.call('read_monitor', {'monitor_id': first['id']})['monitor']['sample']['data']['gpu'], 8)
        self.assertEqual(self.tools.call('read_monitor', {'monitor_id': second['id']})['monitor']['sample']['data']['gpu'], 4)

        t = self.tools.call('manage_timeline', {'action': 'create'})['timeline']
        ready_wait = self.tools.call('wait_for', dict(
            self.session, timeline_id=t['id'], key='gpu',
            sources={'gpu': {'kind': 'monitor', 'id': first['id']}},
            condition={'op': 'ge', 'args': [{'path': 'gpu.data.gpu'}, 8]},
        ))['wait']
        self.assertEqual(ready_wait['state'], 'ready')
        self.tools.call('manage_monitor', {'action': 'stop', 'monitor_id': first['id']})
        self.assertEqual(self.tools.call('read_monitor', {'monitor_id': second['id']})['monitor']['status'], 'running')

        missing_wait = self.tools.call('wait_for', dict(
            self.session, timeline_id=t['id'], key='missing',
            sources={'gpu': {'kind': 'monitor', 'id': 'missing'}},
            condition={'op': 'eq', 'args': [{'op': 'eq', 'args': [{'path': 'gpu.data.gpu'}, 8]}, False]},
        ))['wait']
        self.assertEqual(missing_wait['state'], 'waiting')
        self.assertTrue(missing_wait['error'])

    def test_continue_run_preserves_external_identity_results_and_caller_waits(self):
        r = self.start()
        self.initialize(r)
        self.engine.tick(r['run_id'])
        old = self.store.get(r['run_id'])
        task = next(t for t in old['tasks'].values() if t['spec']['node'] == 'work')
        wait = self.tools.call('wait_for', dict(
            self.session, timeline_id=r['timeline_id'], key='external-wait',
            sources={'original': {'kind': 'run', 'id': r['run_id']}},
            condition={'op': 'eq', 'args': [{'path': 'original.status'}, 'completed']},
        ))['wait']
        next_session = self.tools.call('work_session', {
            'action': 'register', 'native_session': {'provider': 'custom', 'id': 'replacement'},
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass'],
                               'resume_command': [sys.executable, '-c', 'pass', '{{session_id}}', '{{prompt}}']},
            'process_id': os.getpid(),
        })
        with self.store.edit(old['id']) as run:
            for e in run['executions']:
                e.pop('collaboration_caller_pid', None)

        recovered = self.tools.call('start_run', dict(next_session, key=self.key, title='continued', request_id='recover', continue_run_id=old['id']))
        new = self.store.get(recovered['run_id'])
        self.assertEqual(new['timeline_id'], old['timeline_id'])
        self.assertEqual(new['tasks'][task['id']]['continuation_source']['run_id'], old['id'])

        moved = self.tools.call('manage_wait', {'action': 'read', 'wait_id': wait['id']})['wait']
        self.assertEqual((moved['sources'], moved['condition'], moved['session_id']),
                         (wait['sources'], wait['condition'], self.session['session_id']))
        self.tools.call('manage_wait', dict(self.session, action='cancel', wait_id=wait['id']))

        self.engine.event(old['id'], 'event', 'result', {'value': 'original result'})
        self.engine.tick(old['id'])
        self.engine.tick(new['id'])
        updated = self.store.get(new['id'])
        self.assertEqual(updated['tasks'][task['id']]['status'], 'completed')
        self.assertEqual(updated['records'][task['spec']['outputs']['value']['id']][-1]['value'], 'original result')
        self.assertFalse(any(t['spec']['node'] == '$flow_agent' for t in updated['tasks'].values()))

    def test_session_wake_waits_for_original_process_and_source_change_with_exact_id(self):
        sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(lambda: sleeper.poll() is None and sleeper.kill())
        target = self.root / 'wake.jsonl'
        code = 'import sys,pathlib,json; f=open(sys.argv[1],"a"); f.write(json.dumps(sys.argv[2:])+"\\n"); f.close()'
        registered = self.tools.call('work_session', {
            'action': 'register',
            'native_session': {'provider': 'custom', 'id': 'exact-original', 'cwd': str(self.root)},
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass'],
                               'resume_command': [sys.executable, '-c', code, str(target), '{{session_id}}', '{{prompt}}']},
            'process_id': sleeper.pid,
        })
        source = self.start()
        message = '等评测完成后比较基线，若提升再等 GPU。'
        wait = self.tools.call('wait_for', dict(
            registered, timeline_id=source['timeline_id'], key='evaluate',
            sources={'job': {'kind': 'run', 'id': source['run_id']}},
            condition={'op': 'eq', 'args': [{'path': 'job.status'}, 'completed']}, message=message,
        ))['wait']
        self.assertEqual(wait['state'], 'waiting')
        entries = self.tools.call('read_timeline', {'timeline_id': source['timeline_id']})['entries']
        self.assertTrue(any(message in e['text'] and {'wait_id': wait['id']} in e['refs'] for e in entries))

        # Source ready while original process is still alive -> must NOT wake yet
        with self.store.edit(source['run_id']) as run:
            run['status'] = 'completed'
        self.engine.work.tick()
        self.assertFalse(target.exists())

        # Original process exits -> wakes once with exact native session ID and wait ID, then becomes handled
        sleeper.terminate()
        sleeper.wait(timeout=5)
        self.engine.work.tick()
        for f in list(self.engine.futures):
            f.result(timeout=10)
        lines = [json.loads(line) for line in target.read_text().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0][0], 'exact-original')
        self.assertIn(wait['id'], lines[0][1])
        self.tools.call('manage_wait', dict(registered, action='acknowledge', wait_id=wait['id']))
        self.assertEqual(self.tools.call('manage_wait', {'action': 'read', 'wait_id': wait['id']})['wait']['state'], 'handled')

    def test_flow_route_validation_unmatched_skip_and_inflight_hot_update(self):
        # Flow route without configured flow_agent cannot publish
        self.edit_draft('put_node', node_id='work', routes=[{'id': 'review', 'event': 'completed', 'flow_agent': True}])
        with self.assertRaises(Invalid):
            self.tools.call('manage_loop', dict(action='publish', draft_id=self.draft['draft_id'], revision=self.draft['revision']))

        # Unmatched route condition records route_skipped and creates no decision task
        unmatched = self.run_route({'kind': 'agent'}, when={'op': 'eq', 'args': [1, 2]})
        self.assertEqual(len(unmatched['tasks']), 1)
        self.assertFalse(any(h['kind'] == 'route_fired' for h in unmatched['history']))
        skipped = next(h for h in unmatched['history'] if h['kind'] == 'route_skipped')
        view = self.tools.call('read_task', {'run_id': unmatched['id'], 'task_id': skipped['detail']['task_id']})
        self.assertEqual(view['route_receipts'][0]['status'], 'skipped')
        self.assertEqual(view['flow_decisions'], [])

        # Hot update_method preserves route on already-inflight task
        self.draft = self.tools.call('edit_loop', {'action': 'copy', 'key': self.key, 'new_version': True})
        self.edit_draft('set_loop', flow_agent={'kind': 'agent'})
        self.edit_draft('put_node', node_id='work', routes=[{'id': 'review', 'event': 'completed', 'flow_agent': True}])
        v1_key = self.tools.call('manage_loop', dict(action='publish', draft_id=self.draft['draft_id'], revision=self.draft['revision']))['key']
        started = self.tools.call('start_run', dict(key=v1_key, title='Pending decision', request_id='v1-hot'))
        self.initialize(started)
        rid = started['run_id']
        self.engine.tick(rid)

        self.draft = self.tools.call('edit_loop', dict(action='copy', key=v1_key, new_version=True))
        self.edit_draft('put_node', node_id='work', routes=[])
        self.edit_draft('set_loop', flow_agent=None)
        v2_key = self.tools.call('manage_loop', dict(action='publish', draft_id=self.draft['draft_id'], revision=self.draft['revision']))['key']
        owner = self.tools.call('acquire_run', dict(run_id=rid))
        self.tools.call('control_run', dict(action='update_method', run_id=rid, key=v2_key, token=owner['token']))
        RunTools(self.store, rid, owner['token']).call('finish', {})
        self.engine.event(rid, 'score', 'result', {'value': 'ready'})
        self.engine.tick(rid)
        run = self.store.get(rid)
        decision = next(t for t in run['tasks'].values() if t['origin'].get('flow_agent'))
        self.assertEqual(decision['status'], 'decision')
        self.assertIsNone(self.tools.call('acquire_run', dict(run_id=rid, task_id=decision['id']))['scope_task'])

    def test_builtin_flow_real_cli_receives_evidence_and_finishes(self):
        self.edit_draft('put_asset', path='method/SKILL.md', content='Use scored results only.')
        self.edit_draft('put_asset', path='method/routing/review.md', content='Use the scored result to select the next experiment.')
        self.edit_draft('set_loop', handbook_path='method/SKILL.md')
        code = '''import json,sys
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime.store import Store
c=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1])
assert c['flow_trigger']['event']=='completed'
assert c['flow_trigger']['instructions']=='Choose after scoring.'
assert 'platform_responsibilities' not in c and 'platform' not in c
assert 'Use scored results only.' in c['handbook']['text']
policy=c['skills'][0]['text']
assert c['route_receipts'] and c['arrangements']
assert set(c['timeline']) == {'objective','constraints'}
assert c['available_nodes'] == {'work': 'Wait'}
catalog = PlatformTools(None).definitions()
assert set(c['tools']) == {t['name'] for t in catalog}
assert set(k for k,v in c['tools'].items() if 'arguments' in v) == {'report_task','finish','edit_tasks'}
assert c['settings']['hooks'][0]['id'] == 'hold-next'
assert c['settings']['hooks'][1]['id'] == c['hook_firings'][0]['hook'] == 'scored'
r=c['source_records']['value']
assert r['revision']==1 and r['record']==c['flow_trigger']['records']['value']['record']
t=RunTools(Store(sys.argv[1]),c['run_id'],c['token'])
print(json.dumps({'type':'thread.started','thread_id':'builtin-real-cli-session'}),flush=True)
t.call('report_task',{'task_id':c['task_id'],'event':'completed','report_id':'cli-result','envelope':{'outputs':{'decision':{'evidence':r['value'],'policy':policy}}}})
t.call('finish',{})
'''
        run = self.run_route(
            {'kind': 'agent', 'command': [sys.executable, '-c', code, self.store.filename], 'agent_cli': 'codex', 'cwd': str(ROOT)},
            skill_path='method/routing/review.md',
            instructions='Choose after scoring.',
            hooks=[
                dict(id='hold-next', action='pause', phase='before', frequency='always', target={'node': 'work'}),
                dict(id='scored', action='signal', name='scored', phase='after', frequency='once', target={'node': 'work'}),
            ],
        )
        decisions = [e for e in run['executions'] if e['node'] == '$flow_agent']
        self.assertEqual(len(decisions), 1)
        decision = decisions[0]
        self.assertEqual(decision['status'], 'completed', decision.get('error'))
        task = self.tools.call('read_task', {'run_id': run['id'], 'task_id': decision['task_id']})
        self.assertEqual(task['flow_trigger']['instructions'], 'Choose after scoring.')
        self.assertEqual(decision['outputs']['decision']['evidence'], 'scored')
        self.assertEqual(decision['outputs']['decision']['policy'], 'Use the scored result to select the next experiment.')
        self.assertEqual(decision['native_session']['id'], 'builtin-real-cli-session')


class WebAssignmentAndReviewTests(WorkContextFixture):
    def setUp(self):
        super().setUp()
        sp_env = patch.dict(os.environ, {'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json')})
        sp_env.start()
        self.addCleanup(sp_env.stop)
        self.call = self.tools.call

    def plan(self):
        plan = web.start(self.store, dict(kind='plan', text='等待 GPU 后继续', request_id='plan'))
        with self.store.connection() as db:
            return plan, work.get(db, 'session', plan['id'])

    def test_reviews_receive_their_workflow_and_plans_reference_their_guide(self):
        plan, session = self.plan()
        guides = self.root / 'references'
        guides.mkdir()
        marker = 'Contents of a long reference.'
        for kind, name in [('plan', 'work.md'), ('review', 'loop-review.md')]:
            reference = guides / name
            reference.write_text(marker)
            assignment = dict(session['assignment'], kind=kind, scope={'loop_id': self.key}, count=1)
            for native in (None, {'id': 'previous-session', 'cwd': str(self.root)}):
                with self.subTest(kind=kind, native=native), patch.object(web, 'platform_skill_directory', return_value=self.root):
                    context = {'waits': []}
                    command, prompt = web.launch(self.store, dict(session, assignment=assignment, native_session=native), context)
                    self.assertEqual(context['timeline_id'], plan['timeline_id'])
                    payload = json.loads(prompt.split('\n', 1)[1])
                    self.assertEqual(set(payload['tools']), {t['name'] for t in self.tools.definitions()})
                    if kind == 'review':
                        self.assertIn('run_ids', payload['tools']['read_run']['arguments'])
                        self.assertEqual(payload['tools']['observations']['required'], ['action'])
                        self.assertIn(marker, payload['instructions'])
                        self.assertNotIn('reference', payload)
                    else:
                        self.assertIn('arguments', payload['tools']['wait_for'])
                        self.assertNotIn('arguments', payload['tools']['read_run'])
                        self.assertEqual(payload['reference'], str(reference))
                        self.assertNotIn(marker, prompt)
                    self.assertEqual('resume' in command['command'], bool(native))

    def test_plan_overview_step_timestamps_and_agent_state(self):
        plan, s = self.plan()
        tid = plan['timeline_id']

        def report(key, at, steps):
            with patch('loop_anything.runtime.timelines.time.time', return_value=at):
                self.call('append_timeline', dict(timeline_id=tid, key=key, kind='progress', text=key, refs=[{'steps': steps}]))

        first = {'title': '第一步', 'status': 'done', 'completed_at': 42}
        second = {'title': '第二步', 'status': 'done'}
        report('first', 100, [first, dict(second, status='waiting')])
        report('second', 200, [second, first])
        report('note', 300, [dict(second, note='已复核'), first])
        self.assertEqual([st['completed_at'] for st in web.overview(self.store, 'plan')['items'][0]['steps']], [200, 100])
        report('reopen', 400, [dict(second, status='active', completed_at=200), first])
        self.assertNotIn('completed_at', web.overview(self.store, 'plan')['items'][0]['steps'][0])
        report('done-again', 500, [second, first, {'title': '跳过', 'status': 'skipped'}])
        self.assertEqual([st.get('completed_at') for st in web.overview(self.store, 'plan')['items'][0]['steps']], [500, 100, None])

        def state():
            return web.overview(self.store, 'plan')['items'][0]['agent_state']

        def update(**changes):
            with work.transaction(self.store) as db:
                s.update(changes)
                work.put(db, 'session', s)

        self.assertEqual(state(), 'starting')
        update(state='running')
        self.assertEqual(state(), 'starting')
        update(process_id=os.getpid(), process={'state': 'running'})
        self.assertEqual(state(), 'running')
        update(process={'state': 'exited'})
        self.assertEqual(state(), 'idle')
        update(state='unknown', process_id=None)
        self.assertEqual(state(), 'unknown')
        update(process_id=os.getpid())
        self.assertEqual(state(), 'running')

    def test_plan_waits_track_monitor_errors_and_pinned_schedule_registry(self):
        first_reg = self.root / 'original'
        second_reg = self.root / 'new'
        with patch.dict(os.environ, {'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json')}):
            spaces = module('spaces')
            spaces.configure({'local_registry': str(first_reg)}, 0)
            plan, s = self.plan()
            job = TaskRegistry(first_reg).register(dict(name='取样', every=30, command=['echo', '42']))
            spaces.configure({'local_registry': str(second_reg)}, 1)
            sched_wait = self.call('wait_for', dict(
                timeline_id=plan['timeline_id'], session_id=s['id'], session_token=s['token'],
                key='job', sources={'job': {'kind': 'schedule', 'id': job['id']}},
                condition={'op': 'eq', 'args': [{'path': 'job.status'}, 'registered']},
            ))['wait']
            self.assertEqual(work.poll_wait(self.store, sched_wait['id'])['state'], 'ready')

        tid = plan['timeline_id']
        monitor = self.call('manage_monitor', dict(
            action='start', request_id='watch', interval=60,
            script={'command': [sys.executable, '-c', 'raise SystemExit("采集失败")']},
        ))['monitor']

        def sample(command):
            with work.transaction(self.store) as db:
                m = work.get(db, 'monitor', monitor['id'])
                m['call_id'] = 'sample-' + str(time.time_ns())
                m['script']['script']['command'] = [sys.executable, '-c', command]
                work.put(db, 'monitor', m)
            self.engine.work.monitor(m)

        wait = self.call('wait_for', dict(
            timeline_id=tid, session_id=s['id'], session_token=s['token'], key='capacity',
            sources={'gpu': {'kind': 'monitor', 'id': monitor['id']}},
            condition={'op': 'ge', 'args': [{'path': 'gpu.data.free'}, 8]}, message='等待 8 张 GPU',
        ))['wait']
        self.call('append_timeline', dict(timeline_id=tid, key='steps', kind='progress', text='等待 8 张 GPU',
                                          refs=[dict(steps=[dict(title='等资源', status='waiting')])]))
        with work.transaction(self.store) as db:
            s['state'], s['error'] = web.finished(db, s)
            work.put(db, 'session', s)

        def card():
            return web.overview(self.store, 'plan')['items'][0]

        self.assertEqual((card()['state'], card()['wait_messages'], card()['wait_errors']), ('idle', ['等待 8 张 GPU'], []))
        sample('raise SystemExit("采集失败")')
        work.poll_wait(self.store, wait['id'])
        self.assertIn('采集失败', card()['wait_errors'][0]['error'])
        sample('print(\'{"free":4}\')')
        self.assertEqual(work.poll_wait(self.store, wait['id'])['state'], 'waiting')
        self.assertFalse(card()['wait_errors'])
        sample('print(\'{"free":8}\')')
        self.assertEqual(work.poll_wait(self.store, wait['id'])['state'], 'ready')
        self.assertFalse(card()['wait_messages'])

    def test_stop_plan_follow_up_and_dead_process_recovery_keep_native_session(self):
        plan, s = self.plan()
        tid = plan['timeline_id']
        native = {'provider': 'codex', 'id': 'original-plan-session', 'cwd': str(self.root)}
        auth = {'session_id': s['id'], 'session_token': s['token']}
        run = self.start()
        wait = self.call('wait_for', dict(
            auth, timeline_id=tid, key='ready', sources={'run': {'kind': 'run', 'id': run['run_id']}},
            condition={'op': 'eq', 'args': [{'path': 'run.status'}, 'running']}, message='等待运行',
        ))['wait']
        self.assertEqual(work.poll_wait(self.store, wait['id'])['state'], 'ready')
        other = self.call('wait_for', dict(
            auth, timeline_id=tid, key='waiting', sources=wait['sources'],
            condition={'op': 'eq', 'args': [{'path': 'run.status'}, 'paused']},
        ))['wait']
        self.call('append_timeline', dict(timeline_id=tid, key='original', kind='progress', text='旧进度',
                                          refs=[dict(steps=[dict(title='原规划', status='done')])]))
        with work.transaction(self.store) as db:
            s.update(state='idle', native_session=native)
            work.put(db, 'session', s)
        self.assertTrue(web.overview(self.store, 'plan')['items'][0]['can_stop'])
        self.assertEqual(web.stop_plan(self.store, s['id']), {'id': s['id'], 'state': 'stopped'})
        self.engine.work.wake(s['id'], queued=True)
        read_sess = self.call('work_session', dict(action='read', **auth))
        self.assertEqual(read_sess['session']['state'], 'stopped')
        self.assertEqual({(w['id'], w['state']) for w in read_sess['waits']}, {(wait['id'], 'cancelled'), (other['id'], 'cancelled')})
        self.assertEqual(self.store.get(run['run_id'])['status'], 'running')

        with self.assertRaises(Conflict):
            web.follow_up(self.store, s['id'], dict(text='旧入口未扩权'))
        web.follow_up(self.store, s['id'], dict(text='补充新指令'), instruction=True)
        with self.assertRaises(Conflict):
            web.follow_up(self.store, s['id'], dict(text='重复提交'), instruction=True)
        with self.store.connection() as db:
            resumed = work.get(db, 'session', s['id'])
            self.assertEqual(resumed['native_session'], native)
            self.assertEqual(web.finished(db, resumed)[0], 'failed')
        config, _ = web.launch(self.store, resumed, {})
        self.assertTrue('resume' in config['command'] and native['id'] in config['command'])
        self.call('append_timeline', dict(timeline_id=tid, key='reply-result', kind='progress', text='新指令已处理',
                                          refs=[dict(steps=[dict(title='新安排', status='done')])]))
        with self.store.connection() as db:
            self.assertEqual(web.finished(db, resumed)[0], 'completed')

        # Dead process recovery requires confirmation and exited PID before requeuing original native session
        with work.transaction(self.store) as db:
            resumed.update(state='running', wake='original', process_id=os.getpid(), native_session=native)
            work.put(db, 'session', resumed)
        work.WorkRuntime(self.engine)
        self.assertEqual(web.overview(self.store, 'plan')['items'][0]['state'], 'unknown')
        self.assertFalse(web.overview(self.store, 'plan')['items'][0]['can_recover'])
        with self.assertRaises(Conflict):
            web.follow_up(self.store, s['id'], dict(text='', confirmed_stopped=True))

        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child.wait()
        with work.transaction(self.store) as db:
            updated = work.get(db, 'session', s['id'])
            updated['process_id'] = child.pid
            work.put(db, 'session', updated)
        self.assertTrue(web.overview(self.store, 'plan')['items'][0]['can_recover'])
        with self.assertRaises(Conflict):
            web.follow_up(self.store, s['id'], dict(text='继续'))
        web.follow_up(self.store, s['id'], dict(text='', confirmed_stopped=True))
        self.assertEqual(web.overview(self.store, 'plan')['items'][0]['state'], 'queued')

    def test_external_reports_use_the_same_loop_and_timeline_as_web(self):
        run = self.start()
        loop = self.store.get(run['run_id'])['loop_definition']['id']
        tid = self.call('manage_timeline', {'action': 'create', 'title': '持续优化'})['timeline']['id']
        meta = dict(loop_id=loop, run_count=1)
        html = '<!DOCTYPE html><html lang="zh-CN"><title>回顾报告</title><p>面向用户的图文版</p></html>'

        def publish(key, text, **args):
            return self.call('append_timeline', dict(key=key, text=text, kind='progress', review=meta, timeline_id=tid, **args))

        self.assertEqual(publish('manual', '手动报告'), publish('manual', '手动报告'))
        new = web.start(self.store, dict(kind='review', request_id='web', loop_key=self.key, created_to=time.time() + 1))
        self.assertEqual(new['timeline_id'], tid)
        publish(new['id'] + ':report', '网页报告')
        with self.store.connection() as db:
            session = work.get(db, 'session', new['id'])
            self.assertEqual(web.finished(db, session)[0], 'failed')
        publish(new['id'] + ':report', '网页报告', review_html=html)
        with self.store.connection() as db:
            self.assertEqual(web.finished(db, session), ('completed', None))
        scheduled = publish('scheduled/最新', '定时回顾发现新问题', review_html=html)
        self.call('append_timeline', dict(timeline_id=tid, key='discussion', kind='progress', text='讨论一个改进'))
        items = web.overview(self.store, 'review')['items']
        self.assertEqual((items[0]['report_url'], items[0]['count']), (scheduled['report_url'], 1))
        self.assertEqual(web.read_report_html(self.store, tid, 'scheduled/最新'), html.encode())
        entry = next(e for e in self.call('read_timeline', dict(timeline_id=tid))['entries'] if e['key'] == 'scheduled/最新')
        self.assertEqual(entry['text'], '定时回顾发现新问题')
        self.assertNotIn('review_html', entry)


class PlatformLoopAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_IDENTITY_DIR': str(root / 'identity'),
            'LOOP_ANYTHING_SPACES': str(root / 'spaces.json'),
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(root / 'runs.db')
        self.engine = Engine(self.store)
        store = self.store

        class ToolsEndpoint(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, result):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            def do_GET(self):
                self.reply(store.get(self.path.split('/')[3]))

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.reply(RunTools(store, self.path.split('/')[3], body['token']).respond(body['tool'], body['arguments']))

        self.http = ThreadingHTTPServer(('127.0.0.1', 0), ToolsEndpoint)
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()
        self.engine.platform_url = 'http://127.0.0.1:%s' % self.http.server_port

    def tearDown(self):
        self.engine.close()
        self.http.shutdown()
        self.thread.join()
        self.http.server_close()

    def start_loop(self, factory):
        bp, implementations = factory()
        key = self.store.publish(bp, implementations)['key']
        self.id = self.store.create(key, 'Acceptance', bp['defaults'])['id']

    def read(self):
        return self.store.get(self.id)

    def until(self, predicate, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.engine.tick(self.id)
            run = self.read()
            if any(e['status'] == 'fault' for e in run['executions']):
                self.fail(str([(e['node'], e.get('error')) for e in run['executions'] if e['status'] == 'fault']))
            if predicate(run):
                return run
            time.sleep(0.01)
        self.fail('Timed out: ' + str([(w['id'], w['status'], w['wait_reasons']) for w in self.read()['tasks'].values()]))

    def pending(self, status):
        run = self.until(lambda r: any(e['status'] == status for e in r['executions']) and (status != 'approval' or not r.get('agent_sessions')))
        return next(e for e in run['executions'] if e['status'] == status)

    def approve(self, e, approved=True, **override):
        result = {'approved': approved, 'proposal_id': e['inputs']['proposal']['id'],
                  'proposal_record': e['parameters']['proposal_record'], **override}
        return self.engine.submit(self.id, e['id'], e['token'], envelope={'outputs': {'decision': result}})

    def event(self, e, status):
        payload = {'observation': {'status': status, 'detail': 'Simulated external event',
                                   'booking_record': e['parameters']['event_key'], 'sequence': e['parameters']['sequence']}}
        self.engine.event(self.id, 'evt-' + e['id'], 'trip-status', payload, key=e['parameters']['event_key'])

    def test_research_independent_groups_append_work_restart_and_finish(self):
        research()
        trip()
        self.assertEqual((self.store.list(), self.store.catalog()), ([], []))

        self.start_loop(research)
        run = self.until(lambda r: any(e['node'] == 'reason' and e['inputs']['group'] == 'GA' and e['status'] == 'completed' for e in r['executions']))
        slow = next(e for e in run['executions'] if e['node'] == 'train' and e['inputs']['experiment']['id'] == 'B1')
        self.assertNotEqual('completed', slow['status'])
        self.assertTrue(any(w['spec']['node'] == 'train' and w['spec']['inputs']['experiment'].get('literal', {}).get('id') == 'C1' for w in run['tasks'].values()))
        ga = next(e for e in run['executions'] if e['node'] == 'reason' and e['inputs']['group'] == 'GA')
        self.assertEqual(['A1', 'A2'], [m['experiment'] for m in ga['inputs']['metrics']])

        self.engine.close()
        self.engine = Engine(Store(Path(self.tmp.name) / 'runs.db'))
        self.engine.platform_url = 'http://127.0.0.1:%s' % self.http.server_port
        self.engine.recover()
        run = self.until(lambda r: r['status'] == 'completed')
        self.assertEqual(4, sum(e['node'] in ('initialize', 'reason') for e in run['executions']))
        self.assertEqual([], run['diagnostics'])
        self.assertEqual(21, len(run['executions']))
        metrics = [v[-1]['value']['experiment'] for v in run['records'].values() if v[-1]['type'] == 'metric']
        self.assertEqual({'A1', 'A2', 'B1', 'C1'}, set(metrics))

    def test_trip_change_gate_notification_events_restart_and_completion(self):
        self.start_loop(trip)
        old = self.pending('approval')
        with self.assertRaises(Invalid):
            self.approve(old, proposal_record='forged')
        owner = acquire(self.store, self.id)
        tools = RunTools(self.store, self.id, owner['token'])
        tools.call('control_run', {'action': 'pause'})
        tools.call('read_timeline', {})
        decision_record = self.read()['tasks'][old['task_id']]['spec']['outputs']['decision']['id']
        affected = [w['id'] for w in self.read()['tasks'].values()
                    if w['id'] == old['task_id'] or any(v.get('record') == decision_record for v in w['spec']['inputs'].values())]
        for task_id in affected:
            tools.call('edit_tasks', {'action': 'change_task', 'task_id': task_id, 'operation': 'cancel', 'reason': 'User replaces old approval'})
        update_work(self.store, self.id, {'constraints': '目的地北京，预算2200，预订必须确认'})
        with self.assertRaises(Conflict):
            self.approve(old)
        tools.call('read_timeline', {})
        tools.call('edit_tasks', {'action': 'build_plan', 'name': 'replan', 'key': 'changed-requirements', 'values': {'reason': 'User changed requirements'}})
        tools.call('finish', {})
        self.engine.command(self.id, 'resume')

        current = self.pending('approval')
        self.assertNotEqual(old['id'], current['id'])
        self.assertEqual('北京', current['inputs']['proposal']['destination'])
        hooks = [
            {'id': 'before-book', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'book'}},
            {'id': 'notify-book', 'action': 'notify', 'route': 'workspace', 'phase': 'after', 'frequency': 'always', 'target': {'node': 'book'}, 'message': '预订结果已写入'},
        ]
        self.engine.change_settings(self.id, self.store.get(self.id)['settings']['revision'], {'hooks': hooks})
        self.approve(current)
        run = self.until(lambda r: any(w['status'] == 'held' for w in r['tasks'].values()))
        self.assertFalse(any(e['node'] == 'book' for e in run['executions']))
        self.engine.command(self.id, 'release_gate', hook_firing=run['hook_firings'][0]['id'])
        waiting = self.pending('waiting')
        self.until(lambda r: len(r['notifications']) == 1 and r['notifications'][0]['status'] == 'delivered')

        self.engine.close()
        self.engine = Engine(Store(Path(self.tmp.name) / 'runs.db'))
        self.engine.platform_url = 'http://127.0.0.1:%s' % self.http.server_port
        self.engine.recover()
        self.event(waiting, 'cancelled')
        next_approval = self.pending('approval')
        self.approve(next_approval)
        waiting = self.pending('waiting')
        self.event(waiting, 'arrived')
        run = self.until(lambda r: r['status'] == 'completed' and len(r['notifications']) == 3 and all(n['status'] == 'delivered' for n in r['notifications']))
        self.assertEqual(1, sum(n['id'] == 'completed:' + self.id for n in run['notifications']))
        self.assertEqual(2, sum(e['node'] == 'book' for e in run['executions']))

    def test_trip_accepted_approval_stability_and_unchanged_event_no_wake(self):
        self.start_loop(trip)
        old = self.pending('approval')
        self.approve(old)
        update_work(self.store, self.id, {'constraints': 'Change destination'})
        self.engine.tick(self.id)
        run = self.until(lambda r: any(e['node'] == 'book' for e in r['executions']))
        self.assertEqual('completed', next(e for e in run['executions'] if e['id'] == old['id'])['status'])

        waiting = self.pending('waiting')
        agent_count = sum(e['implementation']['kind'] == 'agent' for e in self.read()['executions'])
        self.event(waiting, 'unchanged')
        run = self.until(lambda r: any(e['status'] == 'waiting' and e['id'] != waiting['id'] for e in r['executions']))
        self.assertEqual(agent_count, sum(e['implementation']['kind'] == 'agent' for e in run['executions']))
        self.assertEqual(1, next(e for e in run['executions'] if e['status'] == 'waiting')['parameters']['sequence'])


class PlatformToolsWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_IDENTITY_DIR': str(root / 'identity'),
            'LOOP_ANYTHING_SPACES': str(root / 'spaces.json'),
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(root / 'runs.db')
        self.tools = PlatformTools(self.store)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.draft = seeded_draft(self.tools, {'name': 'Tool-built Loop'})

    def edit(self, name, **arguments):
        self.draft = self.tools.call('edit_loop', dict(action=name, draft_id=self.draft['draft_id'], revision=self.draft['revision'], **arguments))
        return self.draft

    def build(self):
        self.edit('put_node', node_id='initialize', inputs=[{'name': 'request', 'type': 'string'}], outputs=[{'name': 'result', 'type': 'string'}])
        self.edit('set_loop', handbook='AUTHOR BUSINESS INSTRUCTIONS: transform the given text and report it.')
        for node_id, terminal in [('convert', False), ('finish', True)]:
            self.edit(
                'put_node', node_id=node_id, instructions='Complete the author task.',
                inputs=[{'name': 'value', 'type': 'string'}], outputs=[{'name': 'result', 'type': 'string'}],
                skills=[{'name': 'author-method', 'content': 'AUTHOR METHOD: preserve the supplied result.'}] if terminal else [],
            )
        self.edit('put_asset', path='scripts/convert.py',
                  content="import json,sys\nr=json.load(sys.stdin)\nprint(json.dumps({'event':'completed','envelope':{'outputs': {'result': r['inputs']['value'].upper()}}}))\n")
        self.edit('set_implementation', node_id='initialize', kind='agent')
        self.edit('set_implementation', node_id='convert', kind='command', command=[sys.executable, 'scripts/convert.py'])
        self.edit('set_implementation', node_id='finish', kind='agent')
        self.edit('put_step', plan='round', step='convert', node_id='convert', inputs={'value': {'record': 'initial.result'}})
        self.edit('put_step', plan='round', step='convert', node_id='convert', when={'path': 'values.enabled'})
        self.edit('put_step', plan='round', step='convert', node_id='convert', parameters={})
        current = self.tools.call('read_loop', {'draft_id': self.draft['draft_id']})['loop']
        self.assertEqual(current['loop_definition']['plans']['round']['steps']['convert']['when'], {'path': 'values.enabled'})
        self.edit('put_step', plan='round', step='convert', node_id='convert', when={})
        self.assertNotIn('when', self.tools.call('read_loop', {'draft_id': self.draft['draft_id']})['loop']['loop_definition']['plans']['round']['steps']['convert'])
        self.edit('put_step', plan='round', step='finish', node_id='finish')
        self.edit('connect_steps', plan='round', from_step='convert', output='result', to_step='finish', input='value')
        self.assertTrue(self.tools.call('check_loop', {'mode': 'validate', 'draft_id': self.draft['draft_id']})['valid'])
        return self.tools.call('manage_loop', {'action': 'publish', 'draft_id': self.draft['draft_id'], 'revision': self.draft['revision']})['key']

    def test_entry_node_conversation_description_and_skill_only_execution(self):
        draft_doc = self.tools.call('read_loop', {'draft_id': self.draft['draft_id']})['loop']
        self.assertEqual((draft_doc['loop_definition']['nodes']['initialize']['inputs'], draft_doc['loop_definition']['records']), ({}, {}))
        self.edit('set_loop', handbook='Discuss the objective, then initialize settings.')
        readout = [{'path': 'progress.metrics.count', 'label': 'Reviewed', 'unit': 'items'}]
        self.edit('put_node', node_id='initialize', instructions='Full execution instructions.',
                  skills=[{'name': 'Method', 'content': 'Keep this operational detail.'}],
                  description='Prepare the agreed work.', readout=readout)
        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': self.draft['draft_id'], 'revision': self.draft['revision']})['key']
        node = self.tools.call('read_loop', {'key': key})['loop']['loop_definition']['nodes']['initialize']
        self.assertEqual((node['description'], node['readout']), ('Prepare the agreed work.', readout))

        started = runtime_run(self.store, {'key': key, 'title': 'Agreed goal', 'authorization': 'Initialize only'})
        args = {'run_id': started['run_id'], 'token': started['token']}
        task = self.tools.call('read_task', dict(args, task_id=started['entry_task_id']))
        self.assertEqual((task['instructions'], task['skills'][0]['content']), ('Full execution instructions.', 'Keep this operational detail.'))
        self.tools.call('report_task', dict(args, event='completed', report_id='complete', task_id=started['entry_task_id'],
                                            envelope={'settings': {'objective': 'Goal from conversation'}, 'outputs': {}}))
        self.tools.call('finish', args)
        run = self.store.get(started['run_id'])
        self.assertEqual((run['settings']['objective'], run['records'], run['agent_sessions']), ('Goal from conversation', {}, []))

        # Skill-only entry validation & rescheduling
        self.edit('put_node', node_id='initialize', instructions='', description='', skills=[{'name': 'Method'}])
        self.assertFalse(self.tools.call('check_loop', {'mode': 'validate', 'draft_id': self.draft['draft_id']})['valid'])
        self.edit('put_node', node_id='initialize', skills=[{'name': 'Method', 'content': 'Deliver the result.'}])
        sk_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': self.draft['draft_id'], 'revision': self.draft['revision']})['key']
        sk_run = runtime_run(self.store, {'key': sk_key, 'title': 'Skill only'})
        scope = {'run_id': sk_run['run_id'], 'token': sk_run['token']}
        created = self.tools.call('edit_tasks', dict(scope, action='add_task', node_id='initialize', key='next', inputs={}))
        self.assertEqual(created['tasks'][0]['node'], 'initialize')
        self.assertTrue(self.tools.call('report_task', dict(scope, task_id=sk_run['entry_task_id'], event='completed', report_id='done', envelope={'outputs': {}}))['accepted'])

    def test_record_cleanup_and_candidate_partial_updates(self):
        from loop_anything.runtime.lifecycle import template
        self.edit('set_loop', handbook='A draft with shared output types.')
        for n in ('a', 'b'):
            self.edit('put_node', node_id=n, instructions='Work', outputs=[{'name': 'result', 'type': 'string'}])
        draft = self.tools.call('read_loop', {'draft_id': self.draft['draft_id']})['loop']
        bp = draft['loop_definition']
        bp['nodes']['b']['outputs']['result']['record_type'] = 'a.result'
        bp['records']['spare'] = {'type': 'string'}
        saved = self.store.save_draft(bp, draft['implementations'], draft['id'], draft['revision'])
        self.draft.update(revision=saved['revision'])
        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': saved['id'], 'revision': saved['revision']})['key']
        old_run = self.store.create(key, 'Original')

        self.edit('remove_node', node_id='a')
        doc = self.tools.call('read_loop', {'draft_id': saved['id']})['loop']
        self.assertIn('a.result', doc['loop_definition']['records'])
        self.assertFalse(self.tools.respond('edit_loop', dict(action='set_loop', draft_id=saved['id'], revision=doc['revision'], remove_records=['a.result', 'spare']))['ok'])
        self.edit('remove_node', node_id='b')
        report = self.tools.call('check_loop', {'mode': 'validate', 'draft_id': saved['id']})
        self.assertEqual(report['unused_records'], ['a.result', 'spare'])
        self.edit('set_loop', remove_records=report['unused_records'])
        self.assertEqual(self.tools.call('read_loop', {'draft_id': saved['id']})['loop']['loop_definition']['records'], {})
        self.assertEqual(old_run, self.store.get(old_run['id']))

        # Partial implementation updates preserve untouched fields, parameter_schema, and clear explicitly
        lifecycle = template('agent')
        lifecycle['transitions'].append({'from': 'executing', 'event': 'reviewed', 'to': 'executing'})
        self.edit('set_implementation', node_id='initialize', implementation_id='chosen', kind='agent',
                  command=['old'], cwd='/tmp', timeout=42, prompt='Author prompt', lifecycle=lifecycle)
        selected = dict(draft_id=self.draft['draft_id'], node_id='initialize', implementation_id='chosen')
        before = self.tools.call('read_loop', selected)['value']
        change = self.edit('set_implementation', node_id='initialize', implementation_id='chosen', command=['new'])
        self.assertEqual([c['path'] for c in change['changes']], [['implementations', 'initialize', 'options', 'chosen', 'command']])
        self.assertEqual(self.tools.call('read_loop', selected)['value'], dict(before, command=['new']))
        self.edit('set_implementation', node_id='initialize', implementation_id='chosen', clear=['prompt', 'timeout'])
        cleared = self.tools.call('read_loop', selected)['value']
        self.assertTrue('prompt' not in cleared and 'timeout' not in cleared and cleared['lifecycle'] == lifecycle)
        with self.assertRaises(Invalid):
            self.edit('set_implementation', node_id='$notifications', kind='command', command=['sender'])

        schema = {'type': 'object', 'properties': {'queue': {'type': 'string'}}, 'required': ['queue']}
        self.edit('set_implementation', node_id='initialize', implementation_id='chosen', parameter_schema=schema)
        self.edit('set_implementation', node_id='initialize', implementation_id='chosen', command=['preserve-contract'])
        self.assertEqual(self.tools.call('read_loop', selected)['value']['parameter_schema'], schema)
        invalid = self.tools.respond('edit_loop', dict(selected, action='set_implementation', revision=self.draft['revision'], parameter_schema={'type': 'string'}))
        self.assertFalse(invalid['ok'])
        self.edit('set_implementation', node_id='initialize', implementation_id='chosen', clear=['parameter_schema'])
        self.assertNotIn('parameter_schema', self.tools.call('read_loop', selected)['value'])

    def test_draft_targeted_reads_assets_error_atomicity_and_auto_versioning(self):
        with self.assertRaises(Conflict):
            self.tools.call('edit_loop', {'action': 'set_loop', 'draft_id': self.draft['draft_id'], 'revision': 0, 'name': 'overwrite'})
        key = self.build()
        draft_id = self.draft['draft_id']

        # Targeted node, step, and asset reads + updates without mutating installed package
        selected = self.tools.call('read_loop', {'draft_id': draft_id, 'node_id': 'convert'})
        self.assertNotIn('loop', selected)
        self.assertEqual(selected['value']['node']['outputs']['result']['record_type'], 'convert.result')
        step = self.tools.call('read_loop', {'draft_id': draft_id, 'plan': 'round', 'step': 'convert'})
        self.assertTrue(any(ref['path'][-2:] == ['inputs', 'value'] for ref in step['references']))
        listed = self.tools.call('list_loops', {})
        self.assertEqual(listed['drafts'][0]['loop_id'], listed['loops'][0]['loop_id'])

        path = 'scripts/convert.py'
        old_content = self.tools.call('read_loop', {'key': key, 'asset_path': path})['value']['content']
        self.edit('put_asset', path=path, content=old_content, executable=True)
        change = self.edit('put_asset', path=path, content='# updated\n' + old_content)
        file_view = self.tools.call('read_loop', {'draft_id': draft_id, 'asset_path': path})
        self.assertTrue(file_view['value']['executable'] and change['changes'][0]['content_changed'])
        self.assertFalse(self.tools.respond('read_loop', {'draft_id': draft_id, 'asset_path': '../outside'})['ok'])
        self.edit('put_asset', path=path, remove=True)
        self.assertFalse(self.tools.respond('read_loop', {'draft_id': draft_id, 'asset_path': path})['ok'])
        self.assertEqual(self.tools.call('read_loop', {'key': key, 'asset_path': path})['value']['content'], old_content)
        self.edit('put_asset', path=path, content=old_content)

        # Error localization without partial writes
        before = self.tools.call('read_loop', {'draft_id': draft_id})
        err = self.tools.respond('edit_loop', {'action': 'set_implementation', 'draft_id': draft_id, 'revision': self.draft['revision'], 'node_id': 'convert', 'timeout': -1})
        self.assertFalse(err['ok'])
        self.assertEqual(err['error']['path'], ['implementations', 'convert', 'options', 'default', 'timeout'])
        self.assertEqual(before, self.tools.call('read_loop', {'draft_id': draft_id}))

        edited = self.edit('put_step', plan='round', step='finish', node_id='finish', inputs={})
        self.assertFalse(edited['validation']['valid'])
        self.assertEqual(edited['validation']['issues'][0]['path'], ['plans', 'round', 'steps', 'finish', 'inputs', 'value'])
        self.edit('connect_steps', plan='round', from_step='convert', output='result', to_step='finish', input='value')

        # Unchanged publish reuses version; new versions auto-increment past installed versions
        current = self.tools.call('read_loop', {'draft_id': draft_id})['loop']
        pub1 = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': current['id'], 'revision': current['revision'], 'auto_version': True})
        pub2 = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': current['id'], 'revision': pub1['revision'], 'auto_version': True})
        self.assertEqual(pub1['key'], pub2['key'])

        second = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})
        self.tools.call('manage_loop', {'action': 'publish', 'draft_id': second['draft_id'], 'revision': second['revision'], 'auto_version': True})
        third = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})
        self.assertEqual('3', self.tools.call('read_loop', {'draft_id': third['draft_id']})['loop']['loop_definition']['version'])

    def test_author_tools_publish_then_user_tools_initialize_and_run(self):
        key = self.build()
        started = runtime_run(self.store, {'key': key, 'title': 'User run', 'inputs': {'request': 'uppercase'}, 'authorization': 'Run this example'})
        rid, token = started['run_id'], started['token']

        def call(tool_name, **arguments):
            return self.tools.call(tool_name, dict(run_id=rid, token=token, **arguments))

        self.engine.tick(rid)
        self.assertEqual([], self.store.get(rid)['executions'])
        call('read_task', task_id=started['entry_task_id'])
        call('report_task', event='completed', report_id='complete', task_id=started['entry_task_id'],
             envelope={'settings': {'objective': 'Use the author Loop', 'completion_rule': {'op': 'and', 'args': [
                 {'op': 'ge', 'args': [{'path': ['completed', 'finish']}, 1]},
                 {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]},
             ]}}, 'outputs': {'result': 'hello'}})
        batch_tasks = call('edit_tasks', action='build_plan', name='round', key='first', values={}, round='第1轮')['tasks']
        for _ in range(100):
            self.engine.tick(rid)
            if any(t['spec']['node'] == 'finish' and t['status'] == 'decision' for t in self.store.get(rid)['tasks'].values()):
                break
            time.sleep(0.01)
        finish = next(w for w in batch_tasks if w['node'] == 'finish')
        finish_owner = next(o for o in self.store.get(rid)['agent_sessions'] if o.get('task_id') == finish['id'])
        previous_token = token
        token = finish_owner['token']
        info = call('read_task', task_id=finish['id'])
        self.assertEqual('HELLO', info['inputs']['value'])
        call('report_task', event='completed', report_id='complete', task_id=finish['id'], envelope={'outputs': {'result': info['inputs']['value']}})
        call('finish')
        token = previous_token
        call('read_timeline')
        call('finish')
        self.engine.tick(rid)
        run = self.store.get(rid)
        self.assertEqual('completed', run['status'])
        self.assertEqual({'第1轮'}, {w['spec']['round'] for w in run['tasks'].values() if w['spec']['node'] != 'initialize'})
        with zipfile.ZipFile(io.BytesIO(bundle('http://localhost:1234'))) as archive:
            self.assertEqual(['platform/loop-anything-platform/SKILL.md'], [n for n in archive.namelist() if n.endswith('/SKILL.md')])
            self.assertEqual({'platform_url': 'http://localhost:1234'}, json.loads(archive.read('platform/loop-anything-platform/platform-source.json')))

    def test_notification_destination_survives_restart_retry_and_parallel_runs(self):
        key = self.build()
        root = Path(self.tmp.name)
        sender = root / 'sender.py'
        sender.write_text("import sys,json,pathlib\nn=json.load(sys.stdin)\np=pathlib.Path(sys.argv[1])\nwith p.open('a') as f:f.write(json.dumps(n)+'\\n')\nprint(json.dumps({'delivered':True}))\n")
        failure_code = "import json,sys;print(json.dumps({'delivered':False,'error':'bridge offline'}));sys.exit(2)"
        destinations = [root / 'first.jsonl', root / 'second.jsonl']
        commands = [[sys.executable, str(sender), str(path)] for path in destinations]
        started = [runtime_run(self.store, {'key': key, 'title': 'Chat ' + str(i), 'authorization': 'test', 'notification_command': commands[i]}) for i in range(2)]

        def agent(index, tool, **args):
            return self.tools.call(tool, dict(run_id=started[index]['run_id'], token=started[index]['token'], **args))

        for i in range(2):
            with self.store.edit(started[i]['run_id']) as run:
                run['notifications'].append({'id': 'notice', 'tasks': None, 'status': 'pending', 'message': 'Progress', 'route': 'user', 'attempt': 0, 'at': time.time()})

        original = sender.read_text()
        sender.write_text(failure_code)
        self.engine.tick(started[0]['run_id'])
        for f in list(self.engine.futures):
            f.result()
        self.assertEqual('fault', self.store.get(started[0]['run_id'])['notifications'][0]['status'])
        agent(0, 'control_run', action='change_settings', revision=1, change={'notification_command': commands[1]})

        self.engine.close()
        self.store = Store(root / 'runs.db')
        self.tools = PlatformTools(self.store)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        sender.write_text(original)
        self.engine.command(started[0]['run_id'], 'retry_notification', notification_id='notice', operator_token=started[0]['token'])
        for item in started:
            self.engine.tick(item['run_id'])
        for f in list(self.engine.futures):
            f.result()
        for i in range(2):
            messages = [json.loads(line) for line in destinations[i].read_text().splitlines()]
            self.assertEqual([started[i]['run_id']], [n['run_id'] for n in messages])
            self.assertEqual('delivered', self.store.get(started[i]['run_id'])['notifications'][0]['status'])

        agent(0, 'control_run', action='change_settings', revision=2, change={'termination_signal': 'User goal met'})
        agent(0, 'finish')
        for _ in range(3):
            self.engine.tick(started[0]['run_id'])
        for f in list(self.engine.futures):
            f.result()
        notices = self.store.get(started[0]['run_id'])['notifications']
        self.assertEqual(1, sum(n['id'].startswith('completed:') for n in notices))
        self.assertEqual('运行已完成', json.loads(destinations[1].read_text().splitlines()[-1])['message'])
        with self.store.edit(started[0]['run_id']) as run:
            run['notifications'][-1]['status'] = 'fault'
        self.assertEqual('completed', self.tools.call('control_run', {
            'action': 'submit_request', 'request_id': 'retry-ended-notice', 'run_id': started[0]['run_id'],
            'operation': 'command', 'arguments': {'action': 'retry_notification', 'notification_id': notices[-1]['id']},
        })['status'])

    def test_cc_connect_sender_and_client_notification_auth_host_guards(self):
        script = ROOT / 'skills/loop-anything-platform/scripts/notify_cc_connect.py'
        spec = importlib.util.spec_from_file_location('notify_sender_test', script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        root = Path(self.tmp.name)
        executable = root / 'cc-connect'
        capture = root / 'sent.json'
        executable.write_text('#!' + sys.executable + '\nimport sys,json,pathlib\npathlib.Path(' + repr(str(capture)) + ').write_text(json.dumps({"argv":sys.argv[1:],"text":sys.stdin.read()}))\n')
        executable.chmod(0o755)
        with patch.dict(os.environ, {'CC_PROJECT': 'project A', 'CC_SESSION_KEY': 'feishu:original', 'CC_DATA_DIR': str(root)}), \
             patch.object(mod.shutil, 'which', return_value=str(executable)):
            command = mod.sender_command()
        payload = {'id': 'n1', 'title': 'Run', 'run_id': 'r1', 'message': 'a "quote"\n$(touch bad) `echo nope`'}
        result = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True,
                                env=dict(os.environ, CC_PROJECT='wrong', CC_SESSION_KEY='wrong', CC_DATA_DIR='/wrong'))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(['send', '--project', 'project A', '--session', 'feishu:original', '--data-dir', str(root.resolve()), '--stdin'],
                         json.loads(capture.read_text())['argv'])
        switched = subprocess.run(command, input=json.dumps(dict(payload, outlet={'identity': 'project B', 'destination': 'weixin:next'})), text=True, capture_output=True)
        self.assertEqual(0, switched.returncode)
        self.assertEqual(['send', '--project', 'project B', '--session', 'weixin:next', '--data-dir', str(root.resolve()), '--stdin'],
                         json.loads(capture.read_text())['argv'])
        with patch.dict(os.environ, {'CC_PROJECT': '', 'CC_SESSION_KEY': ''}):
            with self.assertRaises(ValueError):
                mod.sender_command()

        # call.py --notification-command @file forwarding
        call_script = ROOT / 'skills/loop-anything-platform/scripts/call.py'
        c_spec = importlib.util.spec_from_file_location('platform_client_test', call_script)
        client = importlib.util.module_from_spec(c_spec)
        c_spec.loader.exec_module(client)
        custom_cmd = [sys.executable, '/custom bridge/send.py', '--destination', 'chosen-chat']
        cmd_file = root / 'command.json'
        cmd_file.write_text(json.dumps(custom_cmd))
        for tool, args in [('start_run', {'key': 'loop', 'title': 'Example', 'authorization': 'test'}),
                           ('control_run', {'action': 'change_settings', 'run_id': 'r', 'token': 'own-token', 'revision': 3, 'change': {'guidance': 'keep this'}})]:
            argv = [str(call_script), tool, '--url', 'http://127.0.0.1:8767', '--notification-command', '@' + str(cmd_file), '--arguments', json.dumps(args)]
            with client_work('http://127.0.0.1:8767', [('loop', 'loop'), ('run', 'r')]), \
                 patch.object(sys, 'argv', argv), patch.object(client, 'fetch', return_value={'ok': True, 'workspace_id': 'test-workspace'}) as send, \
                 patch('sys.stdout', new=io.StringIO()):
                with self.assertRaises(SystemExit) as done:
                    client.main()
            self.assertEqual(0, done.exception.code)
            posted = json.loads(send.call_args.kwargs['data'])['arguments']
            if tool == 'control_run':
                posted = posted['change']
            self.assertEqual(custom_cmd, posted['notification_command'])

        # Empty token notify guard & host header injection checks
        key = self.build()
        started = runtime_run(self.store, {'key': key, 'title': 'Token guard', 'inputs': {'request': 'x'}, 'authorization': 'test'})
        self.assertFalse(self.tools.respond('notify', {'run_id': started['run_id'], 'token': '', 'title': 'Injected', 'body': 'Should fail'})['ok'])
        self.assertEqual(work.validate_host_header('evil.example\r\nX-Injected: 1'), '')
        self.assertEqual(work.validate_host_header('evil.example/path'), '')
        self.assertEqual(work.validate_host_header('user@evil.example'), '')
        self.assertEqual(work.validate_host_header('demo.example:8443', scheme='https'), 'https://demo.example:8443')
        self.assertEqual(work.validate_host_header('[::1]:8767'), 'http://[::1]:8767')
        self.assertEqual(work.format_http_host('::1', 8767), 'http://[::1]:8767')
        self.assertEqual(work.preferred_http_base('http://127.0.0.1:8767', 'https://team.example.com/'), 'https://team.example.com')
        self.assertEqual(work.preferred_http_base('http://127.0.0.1:8767', 'http://[::1]:8767', shareable_only=True), '')

    def test_readonly_inspection_and_cross_entry_timeline_handoff(self):
        key = self.build()
        terminal = runtime_run(self.store, {
            'key': key, 'title': 'Shared research', 'inputs': {'request': 'compare'},
            'authorization': 'Edit this Run', 'notification_command': [sys.executable, 'sender-for-original-chat.py'],
        })
        rid = terminal['run_id']

        def write(session, tool_name, **args):
            return self.tools.call(tool_name, dict(run_id=rid, token=session['token'], **args))

        with patch.object(self.store, 'edit', side_effect=AssertionError('read entered a write transaction')):
            self.assertEqual([rid], [x['id'] for x in self.tools.call('list_runs', {'query': 'SHARED', 'status': 'running'})['runs']])
            snap = self.tools.call('read_run', {'run_id': rid, 'view': 'snapshot'})
            self.assertTrue(snap['read_only'] and snap['run_id'] == rid)
            self.tools.call('read_run', {'run_id': rid, 'view': 'next'})
            self.tools.call('read_run', {'run_id': rid, 'view': 'plans'})
            self.tools.call('read_task', {'run_id': rid, 'task_id': terminal['entry_task_id']})
            self.assertNotIn(terminal['token'], json.dumps(self.tools.call('read_run', {'run_id': rid, 'view': 'full'})))

        write(terminal, 'read_task', task_id=terminal['entry_task_id'])
        write(terminal, 'report_task', event='completed', report_id='complete', task_id=terminal['entry_task_id'],
              envelope={'settings': {'objective': 'Original objective'}, 'outputs': {'result': 'Evidence from terminal'}})
        batch = write(terminal, 'edit_tasks', action='build_plan', name='round', key='one', values={})['tasks']
        write(terminal, 'finish')
        with self.assertRaises(Conflict):
            write(terminal, 'read_timeline')

        feishu = runtime_acquire(self.store, {'run_id': rid})
        self.assertFalse(write(feishu, 'read_timeline')['read_only'])
        self.assertEqual('Evidence from terminal', self.tools.call('read_timeline_data', {'collection': 'results', 'run_id': rid, 'id': 'initial.result'})['record']['value'])
        update_work(self.store, rid, {'objective': 'Revised in Feishu', 'constraints': 'Use the saved evidence'})
        write(feishu, 'read_timeline')
        convert = next(t for t in batch if t['node'] == 'convert')
        write(feishu, 'edit_tasks', action='change_task', task_id=convert['id'], operation='update', inputs={'value': {'literal': 'new input'}}, reason='User changed the input')
        write(feishu, 'finish')
        self.assertEqual('Revised in Feishu', self.tools.call('read_timeline', {'run_id': rid})['timeline']['objective'])
        self.assertEqual({'value': 'new input'}, self.tools.call('read_task', {'run_id': rid, 'task_id': convert['id']})['inputs'])

        # Active background agent inspection & termination status filter
        inspected = self.store.create(key, 'Inspectable', inputs={'request': 'test'})
        irid = inspected['id']
        self.engine.tick(irid)
        next_view = self.tools.call('read_run', {'run_id': irid, 'view': 'next'})
        self.assertTrue(any(i.get('task_id') == 'initialize' for i in next_view['waiting']))
        bg_token = self.store.get(irid)['agent_sessions'][0]['token']
        self.assertTrue(any(i.get('task_id') == 'initialize' for i in self.tools.call('read_run', {'run_id': irid, 'token': bg_token, 'view': 'next'})['items']))
        self.assertFalse(self.tools.respond('read_timeline', {'run_id': irid, 'token': 'invalid'})['ok'])
        self.engine.command(irid, 'terminate', operator_token=bg_token)
        self.assertEqual([irid], [x['id'] for x in self.tools.call('list_runs', {'status': 'terminated'})['runs']])

    def test_skill_paths_resolve_resources_after_installing_on_another_machine(self):
        self.edit('set_loop', handbook_path='skills/loop/SKILL.md')
        self.edit('put_node', node_id='initialize', skills=[{'name': 'initializer', 'path': 'skills/node/SKILL.md'}])
        self.assertFalse(self.tools.call('check_loop', {'mode': 'validate', 'draft_id': self.draft['draft_id']})['valid'])
        resources = {
            'skills/loop/SKILL.md': 'Read [method](references/method.md).',
            'skills/loop/references/method.md': 'Loop business method',
            'skills/node/SKILL.md': 'Read [method](references/method.md); run scripts/check.py.',
            'skills/node/references/method.md': 'Node business method',
            'skills/node/scripts/check.py': "print('node script')",
        }
        for path, content in resources.items():
            self.edit('put_asset', path=path, content=content)
        self.edit('set_implementation', node_id='initialize', kind='agent')
        self.assertTrue(self.tools.call('check_loop', {'mode': 'validate', 'draft_id': self.draft['draft_id']})['valid'])
        archive = self.tools.call('manage_loop', {'action': 'export', 'draft_id': self.draft['draft_id']})
        target = Store(Path(self.tmp.name) / 'receiving machine' / 'runs.db')
        key = install(target, base64.b64decode(archive['base64']))['key']
        tools = PlatformTools(target)
        loop_entry = Path(tools.call('read_loop', {'key': key})['loop']['loop_definition']['handbook']['resolved_path'])
        self.assertEqual('Loop business method', (loop_entry.parent / 'references/method.md').read_text())
        run = runtime_run(target, {'key': key, 'title': 'Read skills', 'inputs': {'request': 'Read only'}, 'authorization': 'Read the fixture Skills'})
        task = tools.call('read_task', {'run_id': run['run_id'], 'token': run['token'], 'task_id': run['entry_task_id']})
        node_entry = Path(task['skills'][0]['resolved_path'])
        self.assertEqual('Node business method', (node_entry.parent / 'references/method.md').read_text())
        self.assertEqual('node script', subprocess.check_output([sys.executable, str(node_entry.parent / 'scripts/check.py')], text=True).strip())
        document, _ = load_installed(target.filename, key)
        self.assertEqual({'instructions': '', 'path': 'skills/loop/SKILL.md'}, document['loop_definition']['handbook'])
        copied = tools.call('edit_loop', {'action': 'copy', 'key': key})
        self.assertNotIn('resolved_path', tools.call('read_loop', {'draft_id': copied['draft_id']})['loop']['loop_definition']['handbook'])


if __name__ == '__main__':
    unittest.main()
