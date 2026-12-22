"""Task lifecycle transitions, report deduplication, end rules, and bounded Agent recovery."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from loop_anything.interfaces.agent_tasks import RunTools, acquire, agent_calls, change_task_in_run, recover_owner
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.host_runtime import CommandNotStopped, run_command
from loop_anything.runtime.lifecycle import materialize, revoke_execution_token, template, validate
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.timeline_runtime import end_condition
from tests.runtime_fixture import (
    RuntimeFixture,
    agent_loop_definition,
    agent_task_spec,
    enable_fallback,
    node,
    task_spec,
)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.base = RuntimeFixture()
        self.base.setUp()
        self.store, self.engine = self.base.store, self.base.engine

    def tearDown(self):
        self.base.tearDown()

    def settle(self):
        for future in list(self.engine.futures):
            future.result(timeout=5)

    def call(self, context, event, report_id, **fields):
        return RunTools(self.store, self.base.id, context['token']).call(
            'report_task', dict(task_id=context['task_id'], execution_id=context['execution_id'], event=event, report_id=report_id, **fields))

    def external(self, handler):
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'external', 'command': ['submit'], 'observe': ['check']}}, 'default': 'default'}
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=handler):
            self.base.initialize([task_spec('job', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
            self.settle()
        return next(e for e in self.base.read()['executions'] if e['task_id'] == 'job')

    def retry_matrix(self, kind, event='failed', parameters=None):
        matrix = template(kind)
        state = 'waiting' if kind == 'external' else 'executing'
        matrix['transitions'] = [r for r in matrix['transitions'] if (r['from'], r['event']) != (state, event)]
        matrix['transitions'] += [
            {'from': state, 'event': event, 'when': {'op': 'le', 'args': [{'path': 'attempt'}, 2]}, 'to': 'retry',
             **({'parameters': parameters} if parameters is not None else {})},
            {'from': state, 'event': event, 'when': {'op': 'ge', 'args': [{'path': 'attempt'}, 3]}, 'to': 'agent'},
        ]
        return matrix

    def advance(self, predicate):
        for _ in range(150):
            self.engine.tick(self.base.id)
            self.settle()
            run = self.base.read()
            if predicate(run):
                return run
            time.sleep(.005)
        self.fail(str(run['history'][-8:]))

    def test_external_waiting_does_not_block_ready_work_and_stdout_requires_explicit_event(self):
        external = {'kind': 'external', 'command': ['submit'], 'observe': ['check']}
        self.base.implementations['produce']['options']['default'] = external
        jobs = [task_spec('job-' + str(i), 'produce', {'source': {'record': 'a'}}, {'text': 'model-' + str(i)}) for i in range(2)]
        gate = task_spec('gate', 'wait', outputs={'text': 'evidence'})
        analysis = self.base.join()
        analysis['inputs']['a'] = {'record': 'evidence'}

        def submitted(command, request, *args, **kwargs):
            return subprocess.CompletedProcess(command, 0, json.dumps({'event': 'submitted', 'external_id': json.loads(request)['task_id'], 'poll_after': 3600}), '')

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=submitted):
            self.base.initialize([*jobs, gate, analysis])
            self.settle()
        self.assertEqual(self.base.read()['tasks']['join']['status'], 'blocked')
        self.engine.event(self.base.id, 'evidence-arrived', 'signal', {'text': 'ready'})
        self.engine.tick(self.base.id)
        tasks = self.base.read()['tasks']
        self.assertEqual([tasks[job['id']]['status'] for job in jobs], ['waiting', 'waiting'])
        self.assertEqual(tasks['join']['status'], 'decision')

        # Stdout without an explicit 'event' report must fault and never commit outputs or external_id
        for payload in ({'outputs': {'text': 'must-not-commit'}}, {'status': 'waiting', 'external_id': 'old-job', 'poll_after': 100}):
            with self.subTest(payload=payload):
                case = RuntimeFixture()
                case.setUp()
                try:
                    case.implementations['produce'] = {'options': {'default': external}, 'default': 'default'}
                    with patch('loop_anything.runtime.timeline_runtime.run_command', return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), '')):
                        case.initialize([task_spec('job', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
                        for f in list(case.engine.futures):
                            f.result(timeout=5)
                    run = case.read()
                    self.assertEqual(run['tasks']['job']['status'], 'fault')
                    self.assertNotIn('out', run['records'])
                    self.assertNotIn('external_id', next(e for e in run['executions'] if e['task_id'] == 'job'))
                finally:
                    case.tearDown()

    def test_agent_and_script_reports_are_atomic_idempotent_and_preserve_committed_result(self):
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'command', 'command': ['script']}}, 'default': 'default'}
        e = self.base.start()
        tools = RunTools(self.store, self.base.id, e['token'])
        tools.call('read_task', {'task_id': 'init'})
        with self.assertRaises(Invalid):
            tools.call('report_task', {'task_id': 'init', 'event': 'completed', 'report_id': 'bad', 'envelope': {'outputs': {'a': 'A'}}})
        self.assertFalse(self.base.read()['records'])

        progress = {'task_id': 'init', 'report_id': 'progress-1', 'event': 'progress'}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: tools.call('report_task', progress), range(2)))
        self.assertEqual(sum(r.get('duplicate', False) for r in results), 1)

        completed = {'task_id': 'init', 'event': 'completed', 'report_id': 'final',
                     'envelope': {'outputs': {'a': 'A', 'b': 'B'}, 'settings': {'objective': 'One commit'},
                                  'tasks': [task_spec('job', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})]}}
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: tools.call('report_task', completed), range(2)))
        self.assertEqual(len(self.base.read()['records']['a']), 1)
        self.assertTrue(self.base.read()['agent_sessions'])
        with self.assertRaises(Conflict):
            tools.call('report_task', dict(progress, report_id='late'))
        tools.call('finish', {})
        self.assertFalse(self.base.read()['agent_sessions'])

        # Direct script report survives non-zero exit cleanup error and rejects late report
        captured = {}

        def handler(command, request, *args, **kw):
            context = json.loads(request)
            captured.update(context)
            self.call(context, 'completed', 'final', envelope={'outputs': {'text': 'done'}})
            return subprocess.CompletedProcess(command, 1, 'ordinary logs', 'cleanup failed')

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=handler):
            self.engine.tick(self.base.id)
            self.settle()
        run = self.base.read()
        self.assertEqual(run['tasks']['job']['status'], 'completed')
        self.assertEqual(run['records']['out'][0]['value'], 'done')
        self.assertTrue(any(h['kind'] == 'process_error' and h['detail']['result_preserved'] for h in run['history']))
        with self.assertRaises(Conflict):
            self.call(captured, 'progress', 'late', detail={'percent': 10})

    def test_monitor_observation_error_stale_terminal_reports_and_handoff(self):
        calls = []

        def handler(command, request, *args, **kw):
            context = json.loads(request)
            calls.append(command[0])
            if command[0] == 'submit':
                self.call(context, 'submitted', 'submit', external_id='remote-42', poll_after=.01)
            elif len(calls) == 2:
                raise Invalid('Network unavailable')
            else:
                self.assertEqual(context['external_id'], 'remote-42')
                self.call(context, 'completed', 'result', envelope={'outputs': {'text': 'done'}})
            return subprocess.CompletedProcess(command, 0, 'ordinary logs', '')

        attempt = self.external(handler)
        time.sleep(.02)
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=handler):
            self.engine.tick(self.base.id)
            self.settle()
        run = self.base.read()
        e = next(x for x in run['executions'] if x['id'] == attempt['id'])
        self.assertEqual(e['lifecycle_state'], 'waiting')
        self.assertIn('Network unavailable', e['observation_error'])
        old_token = e['token']
        with self.store.edit(self.base.id) as saved:
            change_task_in_run(saved, {'task_id': 'job', 'operation': 'retry', 'reason': 'Connection restored'})
        stale = RunTools(self.store, self.base.id, old_token).call('report_task', dict(task_id='job', execution_id=e['id'], event='progress', report_id='stale'))
        self.assertTrue(stale['stale'])
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=handler):
            self.engine.tick(self.base.id)
            self.settle()
        self.assertEqual(calls, ['submit', 'check', 'check'])
        self.assertEqual(self.base.read()['records']['out'][0]['value'], 'done')

    def test_monitor_handoff_stops_polling_and_resumes_prior_state(self):
        self.base.bp['nodes']['recover'] = node()
        self.base.bp['fallback_node'] = 'recover'
        self.base.implementations['recover'] = {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}
        matrix = template('external')
        next(r for r in matrix['transitions'] if r['event'] == 'check_error')['to'] = 'agent'
        validate(matrix)
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'external', 'command': ['submit'], 'observe': ['check'], 'lifecycle': matrix}}, 'default': 'default'}

        with patch('loop_anything.runtime.timeline_runtime.run_command',
                   return_value=subprocess.CompletedProcess(['submit'], 0, json.dumps({'event': 'submitted', 'external_id': 'remote-1', 'poll_after': 100}), '')):
            self.base.initialize([task_spec('job', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
            self.settle()
        original = self.base.read()
        attempt = next(e for e in original['executions'] if e['task_id'] == 'job')
        entered, release = threading.Event(), threading.Event()
        captured = {}

        def monitor(command, request, *args, **kwargs):
            captured.update(json.loads(request))
            entered.set()
            release.wait(3)
            return subprocess.CompletedProcess(command, 1, '', 'late network failure')

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=monitor), ThreadPoolExecutor() as pool:
            future = pool.submit(self.engine.timeline_runtime.execute, self.base.id, attempt, original, True)
            self.assertTrue(entered.wait(2))
            self.assertTrue(self.call(captured, 'check_error', 'handoff', detail={'message': 'observer unhealthy'})['accepted'])
            release.set()
            future.result(timeout=5)
        run = self.base.read()
        e = next(x for x in run['executions'] if x['task_id'] == 'job')
        self.assertEqual((e['lifecycle_state'], e['external_id']), ('agent', 'remote-1'))
        self.assertTrue(any(h['kind'] == 'stale_monitor_report' for h in run['history']))
        for owner in run['agent_sessions']:
            RunTools(self.store, self.base.id, owner['token']).call('finish', {})
        for _ in range(2):
            self.engine.tick(self.base.id)
        self.assertEqual(len([x for x in self.base.read()['executions'] if x['node'] == 'recover']), 1)
        with self.store.edit(self.base.id) as saved:
            change_task_in_run(saved, {'task_id': 'job', 'operation': 'retry', 'reason': 'Connection restored'})
        e = next(x for x in self.base.read()['executions'] if x['task_id'] == 'job')
        self.assertEqual((e['lifecycle_state'], e['status'], e['external_id']), ('waiting', 'waiting', 'remote-1'))
        self.assertTrue(self.call(captured, 'progress', 'retired-checker')['stale'])

    def test_command_and_external_retries_across_restart_and_fallback_repair(self):
        # 1. Command retries across Engine restart with parameter change and stable downstream spec
        matrix = self.retry_matrix('command')
        matrix['transitions'][-2]['when'] = {'op': 'eq', 'args': [{'path': 'attempt'}, 1]}
        matrix['transitions'].append({'from': 'executing', 'event': 'failed', 'to': 'retry',
                                      'when': {'op': 'eq', 'args': [{'path': 'attempt'}, 2]}, 'parameters': {'batch': 8}})
        script = ("import json,sys;c=json.load(sys.stdin);"
                  "print(json.dumps({'event':'failed','report_id':'failed','detail':{'message':'retryable'}} if c['attempt']<3 "
                  "else {'event':'completed','envelope':{'outputs':{'text':str(c['parameters'])}}}))")
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', script], 'lifecycle': matrix}}, 'default': 'default'}
        self.base.initialize([
            task_spec('work', 'produce', {'source': {'record': 'a'}}, {'text': 'out'}, parameters={'batch': 16, 'keep': 42}),
            task_spec('downstream', 'join', {'a': {'record': 'out'}, 'b': {'record': 'b'}}, {'ok': 'done'}, after=['work']),
        ])
        self.settle()
        first = next(e for e in self.base.read()['executions'] if e['task_id'] == 'work')
        self.assertTrue(RunTools(self.store, self.base.id, first['token']).call(
            'report_task', {'task_id': 'work', 'execution_id': first['id'], 'event': 'failed', 'report_id': 'failed', 'detail': {'message': 'retryable'}})['duplicate'])
        self.engine.close()
        self.base.engine = self.engine = Engine(self.store)
        self.engine.recover()
        run = self.advance(lambda r: r['tasks']['work']['status'] == 'completed')
        attempts = [e for e in run['executions'] if e['task_id'] == 'work']
        self.assertEqual([(e['attempt'], e['task_revision']) for e in attempts], [(1, 1), (2, 1), (3, 2)])
        self.assertEqual(attempts[-1]['parameters'], {'batch': 8, 'keep': 42})

        # 2. External retries then hands off to fallback Agent to repair original task
        self.base.bp['version'] = 'ext'
        self.base.bp['nodes']['recover'] = node()
        self.base.bp['fallback_node'] = 'recover'
        self.base.implementations['recover'] = {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}
        sub_cmd = "import json,sys;c=json.load(sys.stdin);print(json.dumps({'event':'submitted','external_id':'job-'+str(c['attempt']),'poll_after':.001}))"
        obs_cmd = "import json,sys;c=json.load(sys.stdin);print(json.dumps({'event':'failed','report_id':'failed'} if not c['parameters'].get('fixed') else {'event':'completed','envelope':{'outputs':{'text':'repaired'}}}))"
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'external', 'command': [sys.executable, '-c', sub_cmd], 'observe': [sys.executable, '-c', obs_cmd], 'lifecycle': self.retry_matrix('external')}}, 'default': 'default'}
        self.base.initialize([task_spec('work', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
        run = self.advance(lambda r: any(e['node'] == 'recover' for e in r['executions']))
        self.assertEqual([e['external_id'] for e in run['executions'] if e['task_id'] == 'work'], ['job-1', 'job-2', 'job-3'])
        fb = next(e for e in run['executions'] if e['node'] == 'recover')
        tools = RunTools(self.store, self.base.id, fb['token'])
        tools.call('edit_tasks', {'action': 'change_task', 'task_id': 'work', 'operation': 'retry', 'parameters': {'fixed': True}, 'reason': 'Repair original task'})
        tools.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': fb['task_id'], 'envelope': {'outputs': {}}})
        tools.call('finish', {})
        run = self.advance(lambda r: r['tasks']['work']['status'] == 'completed')
        self.assertEqual(run['records']['out'][0]['value'], 'repaired')

    def test_matrix_validation_uncovered_events_and_retry_guards(self):
        incomplete = {'b': {'options': {}}, 'c': {'options': {'draft': None}}}
        self.assertEqual(materialize(incomplete), incomplete)
        with self.assertRaises(Invalid):
            materialize({'b': {'options': None}})
        val = template('command')
        val['transitions'].append({'from': 'executing', 'event': 'done', 'to': 'completed'})
        with self.assertRaises(Invalid):
            validate(val)
        val = template('external')
        val['transitions'].append(val['transitions'][0])
        with self.assertRaises(Invalid):
            validate(val)

        # Missing cwd classified as command_start
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass'], 'cwd': str(self.store.filename) + '.missing'}}, 'default': 'default'}
        self.base.initialize([task_spec('job', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
        RunTools(self.store, self.base.id, self.base.read()['agent_sessions'][0]['token']).call('finish', {})
        self.engine.tick(self.base.id)
        self.settle()
        self.assertEqual(next(e for e in self.base.read()['executions'] if e['task_id'] == 'job')['failure_kind'], 'command_start')

        # Process retry does not bypass three-failure pause, and CommandNotStopped blocks retry even after finish
        self.base.bp['version'] = 'p2'
        m_agent = template('agent')
        for row in m_agent['transitions']:
            if row['event'] in ('failed', 'process_error'):
                row['to'] = 'retry'
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', 'raise SystemExit(1)'], 'lifecycle': m_agent}}, 'default': 'default'}
        self.base.initialize([task_spec('work', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
        RunTools(self.store, self.base.id, self.base.read()['agent_sessions'][0]['token']).call('finish', {})
        run = self.advance(lambda r: r['status'] == 'paused')
        self.assertEqual(run['tasks']['work']['attempts'], 3)

        self.base.bp['version'] = 'p3'

        def unstopped(command, request, *args, **kwargs):
            ctx = json.loads(request.split('Run context:\n', 1)[1])
            t = RunTools(self.store, self.base.id, ctx['token'])
            t.call('read_task', {'task_id': ctx['task_id']})
            t.call('report_task', {'task_id': ctx['task_id'], 'event': 'failed', 'report_id': 'failed'})
            t.call('finish', {})
            raise CommandNotStopped('Test: process still exists')

        self.base.implementations['produce'] = {'options': {'default': {'kind': 'agent', 'command': ['agent'], 'lifecycle': m_agent}}, 'default': 'default'}
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=unstopped):
            self.base.initialize([task_spec('unstopped', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
            self.settle()
        self.engine.tick(self.base.id)
        e = next(x for x in self.base.read()['executions'] if x['task_id'] == 'unstopped')
        self.assertEqual(e['retry']['status'], 'blocked')

    def test_report_client_uses_execution_token_over_real_http(self):
        script = Path(self.base.tmp.name) / 'handler.py'
        script.write_text(
            "import json,sys,importlib.util\n"
            "context=json.load(sys.stdin)\n"
            "spec=importlib.util.spec_from_file_location('reporter',context['report_client'])\n"
            "client=importlib.util.module_from_spec(spec);spec.loader.exec_module(client)\n"
            "client.notify(context,context['task_id']+':started','Starting',route='workspace')\n"
            "client.report(context,'completed',report_id='init',envelope={'settings':{'objective':'HTTP report'},'outputs':{'a':'A','b':'B'},'tasks':[{'id':'job','node':'produce','inputs':{'source':{'record':'a'}},'outputs':{'text':{'id':'out'}}}]})\n"
        )
        monitor = Path(self.base.tmp.name) / 'monitor.py'
        monitor.write_text(
            "import json,sys,importlib.util\n"
            "context=json.load(sys.stdin)\n"
            "spec=importlib.util.spec_from_file_location('reporter',context['report_client'])\n"
            "client=importlib.util.module_from_spec(spec);spec.loader.exec_module(client)\n"
            "client.report(context,'completed',report_id='done',envelope={'outputs':{'text':'done'}})\n"
            "assert client.report(context,'progress',report_id='late')['stale']\n"
        )
        self.base.implementations['produce'] = {'options': {'default': {
            'kind': 'external', 'command': [sys.executable, '-c', 'print(\'{"external_id": "remote-http", "poll_after": 0.01, "event": "submitted"}\')'],
            'observe': [sys.executable, str(monitor)]}}, 'default': 'default'}
        self.base.implementations['init'] = {'options': {'default': {'kind': 'command', 'command': [sys.executable, str(script)]}}, 'default': 'default'}
        key = self.store.publish(self.base.bp, self.base.implementations)['key']
        ident = self.store.create(key, 'HTTP')['id']
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = dict(os.environ)
        env.setdefault('LOOP_ANYTHING_IDENTITY_DIR', str(Path(self.base.tmp.name) / 'identity'))
        env.setdefault('LOOP_ANYTHING_SPACES', str(Path(self.base.tmp.name) / 'spaces.json'))
        log_path = Path(self.base.tmp.name) / 'server.log'
        with open(log_path, 'w+') as log:
            server = subprocess.Popen(
                [sys.executable, '-m', 'loop_anything', '--db', str(self.store.filename), 'serve', '--port', str(port), '--allow-sleep'],
                env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 12
                run = self.store.get(ident)
                while time.monotonic() < deadline:
                    run = self.store.get(ident)
                    if run['tasks'].get('job', {}).get('status') in ('completed', 'fault'):
                        break
                    time.sleep(.02)
                self.assertEqual(run.get('tasks', {}).get('job', {}).get('status'), 'completed', log_path.read_text())
                self.assertEqual(run['records']['out'][0]['value'], 'done')
                attempt = next(e for e in run['executions'] if e['task_id'] == 'job')
                with self.store.edit(ident) as saved:
                    revoke_execution_token(next(e for e in saved['executions'] if e['id'] == attempt['id']))
                body = {'tool': 'report_task', 'arguments': {'run_id': ident, 'task_id': 'job', 'execution_id': attempt['id'],
                                                             'token': attempt['token'], 'event': 'progress', 'report_id': 'revoked-late'}}

                def post():
                    return urlopen(Request(f'http://127.0.0.1:{port}/api/tools', data=json.dumps(body).encode(),
                                           headers={'Content-Type': 'application/json', 'X-Loop-Anything': 'workspace'}))

                with post() as response:
                    self.assertTrue(json.load(response)['stale'])
                body['arguments']['token'] = 'wrong'
                with self.assertRaises(HTTPError) as rejected:
                    post()
                self.assertEqual(rejected.exception.code, 409)
            finally:
                server.terminate()
                server.wait(timeout=10)


class EndAndRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'runs.db')
        self.engine = Engine(self.store)
        self.bp, self.implementations = agent_loop_definition()

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def create(self, owned=True):
        key = self.store.publish(self.bp, self.implementations)['key']
        run = self.store.create(key, 'Recovery test', acquire=owned)
        self.id = run['id']
        if owned:
            self.tools = RunTools(self.store, self.id, run['agent_sessions'][0]['token'])

    def complete(self, task_id, **envelope):
        original = self.tools
        current = self.store.get(self.id)
        claimed = next((o for o in current['agent_sessions'] if o.get('task_id') == task_id), None)
        worker = RunTools(self.store, self.id, claimed['token']) if claimed else original
        worker.call('read_task', {'task_id': task_id})
        worker.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': task_id,
                                    'envelope': dict(outputs={'result': 'done'}, **envelope)})
        if worker.token != original.token:
            worker.call('finish', {})

    def until(self, condition):
        for _ in range(300):
            self.engine.tick(self.id)
            run = self.store.get(self.id)
            if condition(run):
                return run
            time.sleep(.008)
        self.fail(str(self.store.get(self.id)))

    def test_completion_rules_short_circuit_and_termination_signal_ends_via_engine(self):
        self.create()
        run = self.store.get(self.id)
        missing = {'op': 'eq', 'args': [{'path': ['records', 'later']}, 'done']}
        run['settings']['completion_rule'] = {'op': 'or', 'args': [True, missing]}
        self.assertIsNotNone(end_condition(run)[0])
        run['settings']['completion_rule'] = {'op': 'and', 'args': [False, missing]}
        self.assertEqual((None, None), end_condition(run))

        rule = {'op': 'and', 'args': [
            {'op': 'ge', 'args': [{'path': ['completed', 'reason']}, 2]},
            {'op': 'eq', 'args': [{'path': ['records', 'round.2.result']}, 'done']}]}
        self.complete('init', settings={'objective': 'Two rounds', 'completion_rule': rule}, tasks=[agent_task_spec('round.1', 'reason')])
        self.complete('round.1', tasks=[agent_task_spec('round.2', 'reason')])
        self.engine.tick(self.id)
        self.assertEqual('running', self.store.get(self.id)['status'])
        self.complete('round.2')
        self.assertEqual('running', self.store.get(self.id)['status'])
        self.engine.tick(self.id)
        self.assertEqual('completed', self.store.get(self.id)['status'])
        self.tools.call('finish', {})

        # Explicit termination_signal ends even paused Run without a completion task
        self.bp['version'] = 'signal'
        self.create()
        self.complete('init', settings={'objective': 'User purpose'})
        self.tools.call('control_run', {'action': 'pause'})
        self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'termination_signal': 'Purpose achieved'}})
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        ended = self.store.get(self.id)
        self.assertEqual(('completed', 'Purpose achieved'), (ended['status'], ended['completion']['reason']))

    def test_disabled_and_selected_fallback_with_pause_hook(self):
        self.create()
        self.complete('init', settings={'objective': 'Wait for user choices'})
        self.tools.call('finish', {})
        self.engine.event(self.id, 'unknown', 'not-declared', {})
        for _ in range(3):
            self.engine.tick(self.id)
        run = self.store.get(self.id)
        self.assertEqual((0, 'unexpected'), (agent_calls(run), run['attention_state']))

        # Selected fallback uses node skill binding and respects pause hook
        self.bp['version'] = 'fb'
        marker = self.root / 'selected-agent.txt'
        script = (
            "import json,sys\nfrom pathlib import Path\n"
            "from loop_anything.runtime.store import Store\nfrom loop_anything.interfaces.agent_tasks import RunTools\n"
            "r=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1]);t=RunTools(Store(sys.argv[-1]),r['run_id'],r['token'])\n"
            "i=t.call('read_task',{'task_id':r['task_id']})\n"
            "assert i['skills'][0]['name']=='recovery' and i['task']['origin']['issues']\n"
            "for item in t.call('read_run',{'view':'next'})['items']:\n"
            " if item['kind']!='task':t.call('defer_task',{'task_id':item['id'],'reason':'User must classify'})\n"
            "t.call('report_task', {'event':'completed','report_id':'complete','task_id':r['task_id'],'envelope':{'outputs':{}}})\n"
            "t.call('finish',{});Path(sys.argv[1]).write_text(sys.argv[2])\n"
        )
        configs = {k: {'kind': 'agent', 'command': [sys.executable, '-c', script, str(marker), k, str(self.store.filename)],
                       'cwd': str(Path(__file__).resolve().parents[1])} for k in ('first', 'chosen')}
        enable_fallback(self.bp, self.implementations, {'options': configs, 'default': 'first'})
        self.create()
        self.complete('init', settings={'objective': 'Explicit fallback'})
        self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {
            'bindings': {'fallback': 'chosen'},
            'hooks': [{'id': 'fb-gate', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'fallback'}}]}})
        self.tools.call('finish', {})
        self.engine.event(self.id, 'unknown', 'not-declared', {})
        run = self.until(lambda r: any(w['status'] == 'held' for w in r['tasks'].values()))
        self.assertFalse(marker.exists())
        self.engine.command(self.id, 'release_gate', hook_firing=run['hook_firings'][0]['id'])
        run = self.until(lambda r: marker.exists() and r['agent_sessions'] == [])
        self.assertEqual('chosen', marker.read_text())

    def test_three_failures_pause_and_notify_once_and_successful_recovery_resets_counter(self):
        fail_cfg = {'kind': 'agent', 'command': [sys.executable, '-c', 'raise SystemExit(2)']}
        self.implementations['init'] = {'options': {'default': fail_cfg}, 'default': 'default'}
        enable_fallback(self.bp, self.implementations, {'options': {'default': fail_cfg}, 'default': 'default'})
        delivered = self.root / 'notification.json'
        sender = "import json,sys;from pathlib import Path;r=json.load(sys.stdin);Path(sys.argv[1]).write_text(json.dumps(r));print(json.dumps({'delivered':True}))"
        self.store.notification_channels({'test-chat': {'command': [sys.executable, '-c', sender, str(delivered)]}}, 0)
        self.create(owned=False)
        self.engine.change_settings(self.id, 1, {'notification_route': 'test-chat'})
        run = self.until(lambda r: r['status'] == 'paused' and r['notifications'] and r['notifications'][0]['status'] == 'delivered')
        self.assertEqual((3, 3), (run['agent_failures'], agent_calls(run)))
        self.assertEqual(self.id, json.loads(delivered.read_text())['run_id'])
        self.engine.recover()
        for _ in range(3):
            self.engine.tick(self.id)
        self.assertEqual(1, len(self.store.get(self.id)['notifications']))
        self.engine.command(self.id, 'resume')
        self.assertEqual(0, self.store.get(self.id)['agent_failures'])

        # Successful recovery resets consecutive failure count
        self.bp['version'] = 'rec'
        marker = self.root / 'calls.txt'
        script = (
            "import json,sys,time\nfrom pathlib import Path\n"
            "from loop_anything.runtime.store import Store\nfrom loop_anything.interfaces.agent_tasks import RunTools\n"
            "from loop_anything.runtime.model import Conflict\n"
            "p=Path(sys.argv[1]);n=int(p.read_text())+1 if p.exists() else 1;p.write_text(str(n))\n"
            "if n==1: raise SystemExit(2)\n"
            "r=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1]);t=RunTools(Store(sys.argv[-1]),r['run_id'],r['token'])\n"
            "if r['task_id']=='init':\n"
            " t.call('report_task', {'event':'completed','report_id':'complete','task_id':'init','envelope':{'outputs':{'result':'recovered'},'settings':{'objective':'Recovered'}}})\n"
            "else:\n"
            " for _ in range(100):\n"
            "  try: t.call('edit_tasks',{'action':'change_task','task_id':'init','operation':'retry','reason':'Retry exited init'}); break\n"
            "  except Conflict: time.sleep(.01)\n"
            " t.call('report_task', {'event':'completed','report_id':'complete','task_id':r['task_id'],'envelope':{'outputs':{}}})\n"
            "t.call('finish',{})\n"
        )
        rec_cfg = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', script, str(marker), str(self.store.filename)],
                                           'cwd': str(Path(__file__).resolve().parents[1])}}, 'default': 'default'}
        self.implementations['init'] = rec_cfg
        enable_fallback(self.bp, self.implementations, rec_cfg)
        self.create(owned=False)
        run = self.until(lambda r: r['records'] and r['agent_sessions'] == [] and r['agent_failures'] == 0)
        self.assertEqual((3, 'recovered', 'running'), (agent_calls(run), run['records']['init.result'][0]['value'], run['status']))

    def test_interactive_recovery_and_unconfirmed_stop_keep_single_owner(self):
        self.create()
        old = self.tools.token
        self.engine.recover()
        with self.assertRaises(Conflict):
            acquire(self.store, self.id, 'init')
        with self.assertRaises(Conflict):
            recover_owner(self.store, self.id, old)
        recover_owner(self.store, self.id, old, confirmed_stopped=True)
        new = acquire(self.store, self.id)
        self.assertNotEqual(old, new['token'])
        with self.assertRaises(Conflict):
            self.tools.call('read_timeline', {})
        process = Mock(pid=12345)
        process.communicate.side_effect = subprocess.TimeoutExpired(['test'], 1)
        with patch('loop_anything.runtime.host_runtime.subprocess.Popen', return_value=process), \
             patch('loop_anything.runtime.host_runtime.os.killpg', side_effect=PermissionError('denied')):
            with self.assertRaises(CommandNotStopped):
                run_command(['test'], '{}', 1)


if __name__ == '__main__':
    unittest.main()
