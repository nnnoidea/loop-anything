from tests.runtime_fixture import update_work
"""Run-wide operator and to-do protocol. Real Store/Engine; no model calls."""
import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from loop_anything.interfaces.agent_tasks import acquire, RunTools, task_list, agent_calls
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store


def definition():
    text = {'type': 'string'}
    def node(inputs=None, init=False):
        return {'instructions': 'Read the task and obey user authorization.', 'inputs': inputs or {},
                'outputs': {'result': {'record_type': 'text'}},
                'skills': [{'name': 'method', 'content': 'Use the declared evidence.'}],
                'plan_nodes': ['script', 'reason', 'finish', 'wait']}
    bp = {'schema_version': 2, 'id': 'operator-tests', 'version': '1', 'entry': 'init',
          'handbook': {'instructions': 'Read next_tasks; handle all tasks before finish.'},
          'records': {'text': text}, 'nodes': {'init': node(init=True), 'script': node(), 'reason': node(),
              'finish': node({'value': text}), 'wait': node()},
          'seed': task_spec('init', 'init'), 'plans': {}}
    cmd = "import json,sys; r=json.load(sys.stdin); assert not r['parameters'].get('fail'), 'fixture failure'; print(json.dumps({'event':'completed','envelope':{'outputs': {'result':'script-result'}}}))"
    implementations = {k: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for k in bp['nodes']}
    implementations['script'] = {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', cmd]}}, 'default': 'default'}
    implementations['wait'] = {'options': {'default': {'kind': 'event', 'event': 'signal'}}, 'default': 'default'}
    return bp, implementations


def enable_fallback(bp, implementations, config=None):
    bp['nodes']['fallback'] = {'instructions': 'Handle current issues with the Run tools, then complete this task.',
                               'inputs': {}, 'outputs': {}, 'skills': [{'name': 'recovery', 'content': 'Inspect the actual failure.'}]}
    bp['fallback_node'] = 'fallback'
    implementations['fallback'] = config if config is not None else {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}


def task_spec(id, node, inputs=None, **kw):
    return dict(id=id, node=node, inputs=inputs or {}, outputs={'result': {'id': id + '.result'}}, **kw)


class RunAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.engine = Engine(self.store)
        self.bp, self.implementations = definition()

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def create(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        self.id = self.store.create(key, 'Operator', authorization='May fix failed scripts and arrange experiments; do not change budget.')['id']
        return self.id

    def read(self):
        return self.store.get(self.id)

    def start(self):
        self.create()
        self.engine.tick(self.id)
        token = self.read()['agent_sessions'][0]['token']
        self.tools = RunTools(self.store, self.id, token)
        return self.tools

    def complete(self, id, value='done', **envelope):
        if 'settings' in envelope:
            envelope['settings'].setdefault('completion_rule', {'op': 'and', 'args': [{'op': 'ge', 'args': [{'path': ['completed', 'finish']}, 1]}, {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}]})
        original = self.tools
        current = self.read() if hasattr(self, 'read') else self.store.get(self.id)
        claimed = next((o for o in current['agent_sessions'] if o.get('task_id') == id), None)
        worker = RunTools(self.store, self.id, claimed['token']) if claimed else original
        info = worker.call('read_task', {'task_id': id})
        result = worker.call('report_task', {'event':'completed','report_id':'complete','task_id': id, 'envelope': dict(outputs={'result': value}, **envelope)})
        if worker.token != original.token:worker.call('finish', {})
        return result

    def until(self, predicate):
        for _ in range(150):
            self.engine.tick(self.id)
            run = self.read()
            if predicate(run):
                return run
            time.sleep(.02)
        self.fail(str(self.read()['executions']))

    def test_same_task_executor_protection_and_independent_runs(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        from tests.runtime_fixture import runtime_run
        result = runtime_run(self.store, {'key': key, 'title': 'Internal runtime fixture',
            'authorization': 'Initialize and continue'})
        self.id = result['run_id']
        owner = self.read()['agent_sessions'][0]
        self.assertEqual(result['token'], owner['token'])
        self.assertEqual('init', result['entry_task_id'])
        with self.assertRaises(Conflict):
            acquire(self.store, self.id, 'init')
        self.engine.tick(self.id)
        self.assertEqual([], self.read()['executions'])
        other = self.store.create(key, 'Other run')['id']
        self.engine.tick(other)
        self.assertEqual(1, len(self.store.get(other)['executions']))
        self.engine.command(self.id, 'pause')
        self.assertEqual('paused', self.read()['status'])
        self.engine.command(self.id, 'resume')
        self.tools = RunTools(self.store, self.id, owner['token'])
        update_work(self.store,self.id,{'constraints':'User requested change'})
        self.assertEqual('User requested change', self.tools.call('read_run', {'view':'snapshot'})['settings']['constraints'])
        self.complete('init', settings={'objective': 'User already discussed this'}, tasks=[task_spec('script', 'script'), task_spec('wait', 'wait')])
        self.assertTrue(self.read()['records'])
        self.assertEqual('completed', self.read()['tasks']['init']['status'])
        self.until(lambda r: r['tasks']['script']['status'] == 'completed')
        self.assertEqual(0, agent_calls(self.read()))
        self.assertEqual(1, sum(e['node'] == 'init' for e in self.read()['executions']))
        self.tools.call('finish', {})

    def test_concurrent_acquire_grants_exactly_one_agent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        self.create()
        barrier = Barrier(2)
        def attempt():
            barrier.wait()
            try:
                return acquire(self.store, self.id, 'init')['token']
            except Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(lambda _: attempt(), range(2)))
        granted = [t for t in tokens if t]
        self.assertEqual(1, len(granted))
        self.assertEqual(granted[0], self.read()['agent_sessions'][0]['token'])

    def test_agent_call_budget_counts_wakeups_not_completed_tasks(self):
        self.bp['limits'] = {'max_agent_calls': 1}
        self.start()
        self.complete('init', settings={'objective': 'One Agent'}, tasks=[task_spec('reason', 'reason'), task_spec('wait', 'wait'),
            task_spec('finish', 'finish', {'value': {'record': 'wait.result'}})])
        self.complete('reason')
        self.assertEqual(1, agent_calls(self.read()))
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        self.engine.event(self.id, 'new', 'signal', {'result': 'ready'})
        self.engine.tick(self.id)
        run = self.read()
        self.assertEqual('completed', run['tasks']['wait']['status'])
        self.assertEqual('fault', run['tasks']['finish']['status'])
        self.assertEqual(1, agent_calls(run))
        self.assertFalse(any(e['node'] == 'finish' for e in run['executions']))

    def test_ready_nodes_start_while_global_agent_is_still_active(self):
        self.start()
        self.complete('init', settings={'objective': 'Finish'}, tasks=[task_spec('reason', 'reason'), task_spec('finish', 'finish', {'value': {'record': 'reason.result'}})])
        self.engine.tick(self.id)
        self.assertEqual(2, len(self.read()['executions']))
        self.assertTrue(any(t.get('task_id') == 'reason' for t in self.tools.call('read_run', {'view': 'next'})['waiting']))
        self.complete('reason')
        self.tools.call('read_run', {'view': 'next'})
        self.complete('finish')
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        run = self.read()
        self.assertEqual('completed', run['status'])
        self.assertEqual(2, agent_calls(run))
        self.assertEqual([], run['agent_sessions'])

    def test_fault_in_other_node_is_handled_without_second_agent(self):
        enable_fallback(self.bp, self.implementations)
        self.start()
        self.complete('init', settings={'objective': 'Fix and finish'}, tasks=[task_spec('script', 'script', parameters={'fail': True}),
            task_spec('finish', 'finish', {'value': {'record': 'script.result'}})])
        self.until(lambda r: r['tasks']['script']['status'] == 'fault')
        tasks = self.tools.call('read_run', {'view': 'next'})
        self.assertEqual('unexpected', tasks['state'])
        self.assertTrue(any(t.get('task_id') == 'script' for t in tasks['items']))
        self.engine.tick(self.id)
        fallback = next(t for t in self.read()['tasks'].values() if t['origin'].get('fallback'))
        self.assertEqual(2, agent_calls(self.read()))
        self.tools.call('read_task', {'task_id': 'script'})
        self.tools.call('read_timeline', {})
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': 'script', 'operation': 'retry', 'parameters': {'fail': False}, 'reason': 'Known test failure; no side effect occurred'})
        self.until(lambda r: r['tasks']['script']['status'] == 'completed')
        helper = RunTools(self.store, self.id, next(o['token'] for o in self.read()['agent_sessions'] if o.get('task_id') == fallback['id']))
        info = helper.call('read_task', {'task_id': fallback['id']})
        helper.call('report_task', {'event':'completed','report_id':'complete','task_id': fallback['id'], 'envelope': {'outputs': {}}})
        helper.call('finish', {})
        self.complete('finish')
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        self.assertEqual('completed', self.read()['status'])

    def test_unexpected_state_wakes_one_agent_and_defer_does_not_spin(self):
        enable_fallback(self.bp, self.implementations)
        self.start()
        e = self.read()['executions'][0]
        self.tools = RunTools(self.store, self.id, e['token'])
        self.complete('init', settings={'objective': 'Test'}, tasks=[task_spec('script', 'script', parameters={'fail': True})])
        self.tools.call('finish', {})
        self.until(lambda r: any(e['node'] == 'fallback' for e in r['executions']))
        run = self.read()
        self.tools = RunTools(self.store, self.id, run['agent_sessions'][0]['token'])
        for task in self.tools.call('read_run', {'view': 'next'})['items']:
            self.tools.call('defer_task', {'task_id': task['id'], 'reason': 'Need user approval to retry'})
        self.tools.call('finish', {})
        for _ in range(6):
            self.engine.tick(self.id)
        self.assertEqual(1, sum(e['node'] == 'fallback' for e in self.read()['executions']))
        self.assertFalse(task_list(self.read(), self.engine.timeline_runtime)['has_tasks'])
        self.engine.event(self.id, 'new-problem', 'new-uncovered-event', {})
        self.until(lambda r: sum(e['node'] == 'fallback' for e in r['executions']) == 2)

    def test_known_event_wait_is_not_unexpected_but_unknown_event_is(self):
        enable_fallback(self.bp, self.implementations)
        self.start()
        self.complete('init', settings={'objective': 'Wait'}, tasks=[task_spec('wait', 'wait', parameters={'event_key': 'wanted'})])
        self.assertFalse(self.tools.call('read_run', {'view': 'next'})['has_tasks'])
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        self.assertEqual('normal', self.read()['attention_state'])
        self.engine.event(self.id, 'unknown-event', 'unregistered', {'value': 'unexpected'})
        self.until(lambda r: any(e['node'] == 'fallback' for e in r['executions']))
        self.assertEqual(1, sum(e['node'] == 'fallback' for e in self.read()['executions']))

    def test_authorization_is_text_and_background_cannot_expand_it(self):
        self.start()
        before = self.tools.call('read_run', {'view':'snapshot'})['settings']
        self.assertEqual(self.read()['settings']['constraints'], before['constraints'])
        with self.assertRaises(Invalid):
            self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'authorization': 'Do anything'}})
        self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'notification_route': 'workspace'}})
        self.assertEqual(2, self.tools.call('read_run', {'view':'snapshot'})['settings']['revision'])
        self.assertEqual(before['constraints'], self.read()['settings']['constraints'])
        self.complete('init', settings={'objective': 'Latest state'}, tasks=[task_spec('finish', 'finish', {'value': {'literal': 'ok'}})])
        self.complete('finish')
        self.tools.call('finish', {})

    def test_cli_read_is_nonmutating_and_reports_same_tasks(self):
        self.start()
        before = self.read()
        result = subprocess.run([sys.executable, '-m', 'loop_anything.interfaces.agent_tasks', '--db', str(self.store.filename), self.id], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(dict(ok=True, **RunTools(self.store, self.id).call('read_run', {})), json.loads(result.stdout))
        nxt = subprocess.run([sys.executable, '-m', 'loop_anything.interfaces.agent_tasks', '--db', str(self.store.filename), self.id, '--arguments', '{"view":"next"}'], capture_output=True, text=True)
        self.assertEqual(0, nxt.returncode, nxt.stderr)
        self.assertEqual(dict(ok=True, **RunTools(self.store, self.id).call('read_run', {'view': 'next'})), json.loads(nxt.stdout))
        self.assertEqual(before, self.read())

    def test_background_finish_releases_before_process_exit_and_old_token_cannot_write(self):
        marker = Path(self.tmp.name) / 'finished'
        allow_exit = Path(self.tmp.name) / 'exit'
        script = """import json,sys,time
from pathlib import Path
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.runtime.store import Store
assert len(sys.argv)==4, 'Platform appended unrequested arguments'
prompt=sys.stdin.read()
r=json.loads(prompt.split('Run context:'+chr(10),1)[1]); t=RunTools(Store(sys.argv[-1]),r['run_id'],r['token'])
i=t.call('read_task',{'task_id':'init'})
t.call('report_task', {'event':'completed','report_id':'complete','task_id':'init','envelope':{
 'settings':{'objective':'Wait'},'outputs':{'result':'done'},'tasks':[
 {'id':'wait','node':'wait','inputs':{},'outputs':{'result':{'id':'signal'}}}]}})
t.call('finish',{})
Path(sys.argv[1]).write_text('finished')
while not Path(sys.argv[2]).exists(): time.sleep(.01)
# A late process error must not change the next owner's tasks or operation right.
raise RuntimeError('failure after finish')
"""
        self.implementations['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', script, str(marker), str(allow_exit), str(self.store.filename)], 'cwd': str(Path(__file__).resolve().parents[1])}}, 'default': 'default'}
        self.create()
        try:
            self.until(lambda r: marker.exists())
            run = self.read()
            old_token = run['executions'][0]['token']
            self.assertEqual([], run['agent_sessions'])
            self.assertTrue(any(not f.done() for f in self.engine.futures))
            owner = acquire(self.store, self.id)
            old = RunTools(self.store, self.id, old_token)
            with self.assertRaises(Conflict):
                old.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'guidance': 'late write'}})
            allow_exit.write_text('exit')
            for future in list(self.engine.futures):
                future.result(timeout=5)
            self.assertEqual(owner['token'], self.read()['agent_sessions'][0]['token'])
            self.assertEqual({}, self.read()['task_dispositions'])
            self.assertEqual('completed', self.read()['tasks']['init']['status'])
        finally:
            allow_exit.write_text('exit')

    def test_queued_command_records_worker_start_and_has_no_default_agent_timeout(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from loop_anything.runtime.host_runtime import run_command
        self.engine.pool.shutdown()
        self.engine.pool = ThreadPoolExecutor(max_workers=1)
        release = Event()
        self.engine.pool.submit(release.wait, 5)
        self.implementations['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', 'raise SystemExit(2)']}}, 'default': 'default'}
        self.create()
        try:
            with patch('loop_anything.runtime.timeline_runtime.run_command', wraps=run_command) as command:
                self.engine.tick(self.id)
                queued = self.read()['executions'][0]
                self.assertIsNone(queued['started_at'])
                release.set()
                for future in list(self.engine.futures):
                    future.result(timeout=5)
                self.assertGreater(self.read()['executions'][0]['started_at'], queued['created_at'])
                self.assertIsNone(command.call_args.args[2])
        finally:
            release.set()

    def test_platform_exit_stops_an_agent_without_a_timeout(self):
        marker = Path(self.tmp.name) / 'pid'
        code = "import os,time;from pathlib import Path;Path(%r).write_text(str(os.getpid()));time.sleep(30)" % str(marker)
        self.implementations['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', code]}}, 'default': 'default'}
        self.create()
        self.until(lambda r: marker.exists())
        self.engine.close()
        import os
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)
        self.assertEqual([], self.read()['agent_sessions'])
        self.assertEqual(0, self.read()['agent_failures'])

    def test_exiting_without_finish_keeps_committed_results_and_allows_next_agent(self):
        script = """import json,sys
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.runtime.store import Store
r=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1]);t=RunTools(Store(sys.argv[-1]),r['run_id'],r['token'])
i=t.call('read_task',{'task_id':'init'})
t.call('report_task', {'event':'completed','report_id':'complete','task_id':'init','envelope':{
 'settings':{'objective':'Inspect failure'},'outputs':{'result':'committed'},'tasks':[
 {'id':'reason','node':'reason','inputs':{},'outputs':{'result':{'id':'reason.result'}}}]}})
# A final message neither writes this result nor proves that the Agent finished.
print(json.dumps({'event':'completed','envelope':{'outputs':{'result':'fabricated-final-result'}}}))
"""
        self.implementations['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', script, str(self.store.filename)], 'cwd': str(Path(__file__).resolve().parents[1])}}, 'default': 'default'}
        self.create()
        self.until(lambda r: any(e['node'] == 'reason' and e['status'] == 'decision' for e in r['executions']))
        for _ in range(3):
            self.engine.tick(self.id)
        run = self.read()
        self.assertEqual('committed', run['records']['init.result'][-1]['value'])
        self.assertEqual('completed', run['tasks']['init']['status'])
        self.assertNotIn('reason.result', run['records'])
        self.assertEqual(2, agent_calls(run))
        view = task_list(run, self.engine.timeline_runtime)
        self.assertTrue(any(t.get('task_id') == 'reason' for t in view['items'] + view['waiting']))

    def test_scripts_and_events_complete_during_agent_operation(self):
        self.start()
        self.complete('init', settings={'objective': 'Continue'}, tasks=[task_spec('script', 'script'), task_spec('wait', 'wait'),
            task_spec('reason', 'reason')])
        token = self.tools.token
        self.until(lambda r: r['tasks']['script']['status'] == 'completed')
        self.engine.event(self.id, 'signal-1', 'signal', {'result': 'event-result'})
        self.engine.tick(self.id)
        run = self.read()
        self.assertEqual('event-result', run['records']['wait.result'][-1]['value'])
        self.assertEqual('script-result', run['records']['script.result'][-1]['value'])
        self.assertEqual(token, run['agent_sessions'][0]['token'])
        self.assertTrue(any(i.get('task_id') == 'reason' for i in self.tools.call('read_run', {'view': 'next'})['waiting']))
        self.complete('reason')
        self.assertEqual(2, agent_calls(self.read()))

    def test_finish_revokes_token_on_all_write_entry_points(self):
        self.start()
        self.complete('init', settings={'objective': 'Wait'}, tasks=[task_spec('wait', 'wait')])
        self.tools.call('finish', {})
        before = self.read()
        for operation in (lambda: self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'guidance': 'stale'}}),
                          lambda: self.engine.change_settings(self.id, 1, {'guidance': 'stale'}, self.tools.token),
                          lambda: self.engine.command(self.id, 'pause', operator_token=self.tools.token)):
            with self.assertRaises(Conflict):
                operation()
            self.assertEqual(before, self.read())

    def test_user_request_waits_for_current_owner_and_is_resolved(self):
        from loop_anything.interfaces.agent_tasks import user_request
        self.start()
        user_request(self.store, self.id, 'An independent request during Agent thinking')
        request = user_request(self.store, self.id, 'Change the experiment', operator_token=self.tools.token)
        self.assertTrue(any(t['id'] == request['id'] for t in self.tools.call('read_run', {'view': 'next'})['items']))
        self.tools.call('finish', {'action': 'resolve_request', 'resolve_request_id': request['id']})
        self.assertFalse(any(t['id'] == request['id'] for t in self.tools.call('read_run', {'view': 'next'})['items']))

    def test_pending_manual_work_can_use_updated_parameters_without_read_proof(self):
        self.start()
        e = self.read()['executions'][0]
        before = self.read()
        with self.assertRaises(Invalid):
            self.engine.submit(self.id, e['id'], e['token'], {'outputs': {'result': 'bypass'}, 'settings': {'objective': 'bypass'}})
        self.assertEqual(before, self.read())
        self.complete('init', settings={'objective': 'Inspect'}, tasks=[task_spec('reason', 'reason')])
        task = self.tools.call('read_task', {'task_id': 'reason'})
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': 'reason', 'operation': 'update', 'parameters': {'new': True}, 'reason': 'Updated plan'})
        self.complete('reason')
        self.assertEqual('completed', self.read()['tasks']['reason']['status'])

    def test_failed_command_cleanup_retains_operation_right(self):
        from unittest.mock import patch
        from loop_anything.runtime.host_runtime import CommandNotStopped
        self.implementations['init']['options']['default']['command'] = [sys.executable, '-c', 'pass']
        self.create()
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=CommandNotStopped('Process tree is still alive')):
            self.engine.tick(self.id)
            for future in list(self.engine.futures):
                future.result(timeout=5)
        self.assertTrue(self.read()['agent_sessions'][0]['recovery_required'])
        with self.assertRaises(Conflict):
            acquire(self.store, self.id, 'init')
        self.engine.tick(self.id)
        self.assertEqual(1, agent_calls(self.read()))

    def test_recovery_never_automatically_grants_a_second_agent_access(self):
        from loop_anything.interfaces.agent_tasks import recover_owner
        self.start()
        with self.store.edit(self.id) as run:
            run['executions'][0]['implementation']['command'] = ['old-harness-process']
        self.engine.recover()
        with self.assertRaises(Conflict):
            acquire(self.store, self.id, 'init')
        with self.assertRaises(Conflict):
            recover_owner(self.store, self.id, self.tools.token)
        recover_owner(self.store, self.id, self.tools.token, confirmed_stopped=True)
        new = acquire(self.store, self.id)
        with self.assertRaises(Conflict):
            self.tools.call('read_timeline', {})
        self.assertNotEqual(self.tools.token, new['token'])

    def test_agent_cannot_submit_a_script_or_approval_result(self):
        self.bp['nodes']['approve'] = copy.deepcopy(self.bp['nodes']['reason'])
        self.implementations['approve'] = {'options': {'default': {'kind': 'approval'}}, 'default': 'default'}
        self.start()
        self.complete('init', settings={'objective': 'Inspect'}, tasks=[task_spec('script', 'script'), task_spec('approve', 'approve')])
        for id in ('script', 'approve'):
            info = self.tools.call('read_task', {'task_id': id})
            with self.assertRaises(Invalid):
                self.tools.call('report_task', {'event':'completed','report_id':'complete','task_id': id, 'envelope': {'outputs': {'result': 'fabricated'}}})
            self.assertNotIn(id + '.result', self.read()['records'])

    def test_paused_ready_tasks_are_waiting_not_immediate_agent_work(self):
        self.create()
        self.engine.command(self.id, 'pause')
        owner = acquire(self.store, self.id)
        tools = RunTools(self.store, self.id, owner['token'])
        self.assertFalse(tools.call('read_run', {'view': 'next'})['has_tasks'])
        task = tools.call('read_task', {'task_id': 'init'})
        with self.assertRaises(Conflict):
            tools.call('report_task', {'event':'completed','report_id':'complete','task_id': 'init', 'envelope': {'settings': {'objective': 'Test'}, 'outputs': {'result': 'done'}}})
        tools.call('finish', {})
        self.engine.tick(self.id)
        self.assertEqual([], self.read()['executions'])

    def test_workspace_sends_only_the_selected_approval_identity_and_schema(self):
        from loop_anything.interfaces.run_workspace import read_workspace

        self.bp['nodes']['approve'] = copy.deepcopy(self.bp['nodes']['reason'])
        self.implementations['approve'] = {'options': {'default': {'kind': 'approval'}}, 'default': 'default'}
        self.start()
        self.complete('init', settings={'objective': 'Review'}, tasks=[task_spec('approve', 'approve')])
        self.engine.tick(self.id)
        with self.store.edit(self.id) as run:
            run['executions'][0]['prompt_text'] = 'Raw Agent prompt for diagnosis'
            self.store.log(run, 'observation', 'Raw output for diagnosis', run['executions'][0]['id'],
                           {'stdout': 'Private diagnostic marker'})

        overview = read_workspace(self.store, self.engine.timeline_runtime, self.id, {})
        self.assertTrue(all('token' not in attempt for attempt in overview['executions']))
        self.assertEqual(overview['loop_definition']['records'], {})
        selected = read_workspace(self.store, self.engine.timeline_runtime, self.id, {'task': 'approve'})
        approval = next(attempt for attempt in selected['executions'] if attempt['task_id'] == 'approve')
        self.assertTrue(approval['token'])
        self.assertTrue(selected['loop_definition']['records'])
        response = json.dumps(selected)
        self.assertNotIn('Raw Agent prompt', response)
        self.assertNotIn('diagnostic marker', response)
        self.assertEqual(selected['history'], [])
        self.assertTrue(any(h['message'] == 'Raw output for diagnosis' for h in self.read()['history']))

    def test_workspace_shows_deferred_task_reason_and_links_legacy_activity(self):
        from loop_anything.interfaces.run_workspace import read_workspace

        self.start()
        note = '请确认第七轮预算上限。'
        self.tools.call('defer_task', {'task_id': 'task:init', 'reason': note})
        self.assertEqual(self.read()['history'][-1]['detail']['task_id'], 'init')
        with self.store.edit(self.id) as run:
            run['history'][-1]['detail'].pop('task_id')
        for tab in ('task-history', 'tasks', 'activity'):
            with self.subTest(tab=tab):
                view = read_workspace(self.store, self.engine.timeline_runtime, self.id, {'tab': tab})
                self.assertEqual(view['task_dispositions'], {'init': {'reason': note}})
                if tab == 'activity':
                    change = view['history'][0]
                    self.assertEqual((change['kind'], change['task_id'], change['note']), ('waiting_user', 'init', note))

    def test_workspace_round_annotations_do_not_edit_task_specs(self):
        from loop_anything.interfaces.platform_tools import PlatformTools
        from loop_anything.interfaces.run_workspace import read_workspace

        self.start()
        self.complete('init', settings={'objective': 'Review'},
                      tasks=[task_spec('declared', 'reason', round='第 2 轮')])
        before=self.read()
        platform=PlatformTools(self.store)
        request={'action':'submit_request','run_id':self.id,'operation':'set_task_rounds','request_id':'historical-round',
                 'arguments':{'rounds':{'init':'决策批次 1'}}}
        self.assertEqual(platform.call('control_run',request)['result'],{'tasks':1})
        view=read_workspace(self.store,self.engine.timeline_runtime,self.id,{})
        self.assertEqual(view['tasks']['init']['spec']['round'],'决策批次 1')
        self.assertEqual(view['tasks']['declared']['spec']['round'],'第 2 轮')
        self.assertEqual(self.read()['tasks'],before['tasks'])
        self.assertEqual(self.read()['executions'],before['executions'])
        with self.assertRaises(Invalid):
            platform.call('control_run',dict(request,request_id='override-declared',
                          arguments={'rounds':{'declared':'第 3 轮'}}))

    def test_workspace_shows_why_a_fault_is_waiting_for_user_input(self):
        from loop_anything.interfaces.run_workspace import read_workspace

        self.start()
        self.complete('init', settings={'objective': 'Review'}, tasks=[task_spec('script', 'script', parameters={'fail': True})])
        self.until(lambda run: run['tasks']['script']['status'] == 'fault')
        issue = next(item for item in self.tools.call('read_run', {'view': 'next'})['items'] if item.get('task_id') == 'script')
        note = '请确认故障前的外部提交是否需要保留。'
        self.tools.call('defer_task', {'task_id': issue['id'], 'reason': note})
        view = read_workspace(self.store, self.engine.timeline_runtime, self.id, {})
        self.assertEqual(view['tasks']['script']['status'], 'fault')
        self.assertEqual(view['task_dispositions'], {'script': {'reason': note}})

    def test_workspace_uses_only_the_current_task_cancellation_reason(self):
        from loop_anything.interfaces.run_workspace import read_workspace

        self.start()
        self.complete('init', settings={'objective': 'Review'}, tasks=[
            task_spec('replaced', 'reason', round='对照实验'), task_spec('retried', 'reason'),
            task_spec('no-note', 'reason'), task_spec('still-planned', 'reason'),
        ])
        for task_id, note in [('replaced', '旧安排'), ('retried', '已失效的旧取消说明'),
                              ('no-note', '取消任务'), ('replaced', '  已由新一轮结果接替。  ')]:
            self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': task_id, 'operation': 'cancel', 'reason': note})
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': 'retried', 'operation': 'retry', 'reason': '再次尝试'})
        self.tools.call('finish', {})
        self.engine.command(self.id, 'terminate')

        view = read_workspace(self.store, self.engine.timeline_runtime, self.id, {})
        tasks = view['tasks']
        self.assertEqual(tasks['replaced']['spec']['round'], '对照实验')
        self.assertEqual(tasks['replaced']['cancellation_reason'], '已由新一轮结果接替。')
        for task_id in ('retried', 'no-note', 'still-planned'):
            self.assertEqual(tasks[task_id]['status'], 'cancelled')
            self.assertNotIn('cancellation_reason', tasks[task_id])
        self.assertEqual(view['history'], [])
        self.assertNotIn('旧取消说明', json.dumps(view, ensure_ascii=False))

    def test_workspace_results_select_metrics_and_omit_execution_metadata(self):
        from loop_anything.interfaces.run_results import display_results

        node = {'outputs': {'metrics': {'record_type': 'score_outputs.metrics'}}}
        schemas = {'score_outputs.metrics': {'type': 'object', 'properties': {
            'action_id': {'type': 'string'}, 'result_ref': {'type': 'string'},
            'stderr': {'type': 'string', 'title': 'Log'}
        }}}
        primary = {'name': 'LV1.max_f1', 'value': .67}
        values = {'LV2.max_f1': 0, 'LV1.max_f1': .66, 'nested': {'other': .2, 'flag': False}}
        for envelope in ({'primary': primary, 'values': values}, {'metrics': {'primary': primary, 'values': values}}):
            result = dict(envelope, action_id='opaque-id', result_ref='/private/outputs', stderr='debug log')
            readings, content = display_results(node, schemas, {'metrics': result})
            self.assertEqual([(r['label'], r['value']) for r in readings],
                             [('LV1.max_f1', .67), ('LV2.max_f1', 0), ('nested.other', .2)])
            self.assertEqual(content, [])

        node = {'outputs': {'decision': {'record_type': 'decision'}}}
        schemas = {'decision': {'type': 'object', 'properties': {
            'summary': {'type': 'string'}, 'internal_id': {'type': 'string'},
            'report': {'type': 'string', 'format': 'file', 'title': '报告'}
        }}}
        result = {'summary': '保留这个方向', 'internal_id': 'opaque-id', 'report': 'artifacts/report.md'}
        readings, content = display_results(node, schemas, {'decision': result})
        self.assertEqual(readings, [])
        self.assertEqual(content, [{'label': '摘要', 'text': '保留这个方向'},
                                   {'label': '报告', 'file': {'port': 'decision', 'path': ['report'], 'name': 'report.md'}}])

    def test_workspace_projects_declared_details_for_selected_node(self):
        from loop_anything.interfaces.run_workspace import read_workspace

        def selection(path):
            return {'path': path}

        self.bp['nodes']['wait']['readout'] = [
            {'label':'样本','path':'inputs.sample.count','unit':'条'},
            {'label':'缺失','path':'inputs.absent'}, {'label':'对象','path':'inputs.sample'}]
        self.bp['nodes']['wait']['details'] = [{'title': '质检摘要', 'fields': [
            {'label': '样本', 'sources': [selection('inputs.missing'), selection('inputs.sample.count')], 'unit': '条'},
            {'label': '总容量', 'sources': [{'op': 'multiply', 'args': [selection('parameters.workers'), 2]}]},
            {'label': '时长', 'sources': [selection('timing.observed_seconds')], 'format': 'duration'},
            {'label': '决定', 'sources': [selection('outputs.result.reviews.*.message')], 'format': 'text'},
            {'label': '依据', 'sources': [selection('outputs.result.reason')], 'format': 'folded'},
        ], 'observation': {'key': 'phase', 'value': 'processing'}}]
        self.start()
        self.complete('init', settings={'objective': 'Review'}, tasks=[task_spec('quality', 'wait')])
        self.engine.tick(self.id)
        with self.store.edit(self.id) as run:
            attempt = next(e for e in run['executions'] if e['task_id'] == 'quality')
            attempt.update(status='completed', started_at=1, completed_at=180,
                           external_id='custom-job', parameters={'workers': 4, 'script': '/private/command'},
                           inputs={'sample': {'count': 360000}, 'dataset_ref': '/private/data'},
                           outputs={'result': {'reviews': [{'message': '已通过'}, {'message': '已通过'}], 'reason': '抽样一致'}})
            for stamp, status, accepted in [(10, 'queued', True), (20, 'processing', False), (60, 'processing', True)]:
                self.store.log(run, 'transition', status, attempt['id'],
                               {'accepted': accepted, 'detail': {'phase': status}})
                run['history'][-1]['at'] = stamp

        base = read_workspace(self.store, self.engine.timeline_runtime, self.id, {})
        quality = next(e for e in base['executions'] if e['task_id']=='quality')
        self.assertEqual(quality['input_readout'],[{'label':'样本','value':360000,'source':'inputs','unit':'条'}])
        self.assertNotIn('inputs',quality)
        self.assertNotIn('/private/data',json.dumps(base))
        self.assertTrue(base['tasks']['quality']['has_node_details'])
        self.assertNotIn('node_details', base['tasks']['quality'])
        detail = read_workspace(self.store, self.engine.timeline_runtime, self.id, {'task': 'quality'})
        self.assertEqual(detail['workspace_view']['task'], 'quality')
        panel = detail['tasks']['quality']['node_details']
        self.assertEqual([(f['label'], f['value']) for f in panel['facts']],
                         [('样本', 360000), ('总容量', 8), ('时长', 120)])
        self.assertEqual(panel['sections'], [{'label': '决定', 'items': ['已通过'], 'supplementary': False},
                                             {'label': '依据', 'items': ['抽样一致'], 'supplementary': True}])
        self.assertNotIn('/private/', json.dumps(detail))

    def test_retained_details_fallback_stays_within_the_same_loop(self):
        from loop_anything.runtime.node_details import specifications

        previous = self.store.publish(self.bp, self.implementations)['key']
        other = self.store.publish(dict(self.bp, id='another-loop'), self.implementations)['key']
        specs = [{'title': '任务结果', 'fields': [{'label': '结果', 'sources': [{'path': 'outputs.result'}]}]}]
        node = self.bp['nodes']['reason']
        self.bp['nodes'] = {'reason': dict(node, details=specs), 'older': node,
                            'other': node, 'with_original': dict(node, details=[{'title': '旧版本字段'}])}
        run = {'loop_definition': self.bp, 'loop_key': 'new', 'retained_nodes': {
            'older': {'node_id': 'reason', 'loop_key': previous},
            'other': {'node_id': 'reason', 'loop_key': other},
            'with_original': {'node_id': 'reason', 'loop_key': previous},
        }}
        with self.store.connection() as db:
            result = specifications(db, run)
        self.assertEqual(result['older'], specs)
        self.assertNotIn('other', result)
        self.assertEqual(result['with_original'], [{'title': '旧版本字段'}])


if __name__ == '__main__':
    unittest.main()
