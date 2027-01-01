"""Run-wide operator & branch Agent scopes, Flow Agent routing, workspace views, and nested Loop calls."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch

from loop_anything.capabilities import required_capabilities
from loop_anything.interfaces.agent_tasks import (
    RunTools,
    acquire,
    agent_calls,
    recover_owner,
    release_in_run,
    task_list,
    user_request,
)
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.interfaces.run_results import display_results
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.packaging.scenarios import run_scenarios
from loop_anything.runtime.agent_prompt import task_context
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.host_runtime import CommandNotStopped, run_command
from loop_anything.runtime.implementations import options, validate_implementation
from loop_anything.runtime.model import Conflict, Invalid, digest
from loop_anything.runtime.node_details import specifications
from loop_anything.runtime.store import Store
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import (
    RuntimeFixture,
    agent_loop_definition,
    agent_task_spec,
    enable_fallback,
    node,
    runtime_run,
    seeded_draft,
    task_spec,
    update_work,
)


class RunAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.engine = Engine(self.store)
        self.bp, self.implementations = agent_loop_definition()

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def create(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        self.id = self.store.create(key, 'Operator', authorization='May fix failed scripts; do not change budget.')['id']
        return self.id

    def read(self):
        return self.store.get(self.id)

    def start(self):
        self.create()
        self.engine.tick(self.id)
        self.tools = RunTools(self.store, self.id, self.read()['agent_sessions'][0]['token'])
        return self.tools

    def complete(self, task_id, value='done', **envelope):
        if 'settings' in envelope:
            envelope['settings'].setdefault('completion_rule', {
                'op': 'and', 'args': [{'op': 'ge', 'args': [{'path': ['completed', 'finish']}, 1]},
                                      {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}]})
        original = self.tools
        current = self.read()
        claimed = next((o for o in current['agent_sessions'] if o.get('task_id') == task_id), None)
        worker = RunTools(self.store, self.id, claimed['token']) if claimed else original
        worker.call('read_task', {'task_id': task_id})
        res = worker.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': task_id,
                                          'envelope': dict(outputs={'result': value}, **envelope)})
        if worker.token != original.token:
            worker.call('finish', {})
        return res

    def until(self, predicate):
        for _ in range(250):
            self.engine.tick(self.id)
            run = self.read()
            if predicate(run):
                return run
            time.sleep(.005)
        self.fail(str(self.read()['executions']))

    def test_executor_protection_concurrent_acquire_parallel_progress_and_call_budget(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        res = runtime_run(self.store, {'key': key, 'title': 'Fixture', 'authorization': 'Init'})
        self.id = res['run_id']
        with self.assertRaises(Conflict):
            acquire(self.store, self.id, 'init')
        self.engine.tick(self.id)
        self.assertEqual([], self.read()['executions'])
        self.tools = RunTools(self.store, self.id, res['token'])
        update_work(self.store, self.id, {'constraints': 'User requested change'})
        self.assertEqual('User requested change', self.tools.call('read_run', {'view': 'snapshot'})['settings']['constraints'])

        # Scripts and events complete while Agent session remains active
        self.complete('init', settings={'objective': 'Continue'}, tasks=[
            agent_task_spec('script', 'script'), agent_task_spec('wait', 'wait'), agent_task_spec('reason', 'reason')])
        self.until(lambda r: r['tasks']['script']['status'] == 'completed')
        self.engine.event(self.id, 'sig-1', 'signal', {'result': 'event-result'})
        self.engine.tick(self.id)
        self.assertEqual(('script-result', 'event-result'),
                         (self.read()['records']['script.result'][-1]['value'], self.read()['records']['wait.result'][-1]['value']))
        self.tools.call('finish', {})
        for operation in (lambda: self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'guidance': 'stale'}}),
                          lambda: self.engine.command(self.id, 'pause', operator_token=self.tools.token)):
            with self.assertRaises(Conflict):
                operation()

        # Concurrent acquire grants exactly one Agent
        self.create()
        barrier = Barrier(2)

        def attempt():
            barrier.wait()
            try:
                return acquire(self.store, self.id, 'init')['token']
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            granted = [t for t in pool.map(lambda _: attempt(), range(2)) if t]
        self.assertEqual(len(granted), 1)

        # max_agent_calls counts wakeups, not completed tasks
        self.bp['version'] = 'budget'
        self.bp['limits'] = {'max_agent_calls': 1}
        self.start()
        self.complete('init', settings={'objective': 'One Agent'}, tasks=[
            agent_task_spec('reason', 'reason'), agent_task_spec('wait', 'wait'),
            agent_task_spec('finish', 'finish', {'value': {'record': 'wait.result'}})])
        self.complete('reason')
        self.assertEqual(1, agent_calls(self.read()))
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        self.engine.event(self.id, 'new', 'signal', {'result': 'ready'})
        self.engine.tick(self.id)
        self.assertEqual(('completed', 'fault', 1),
                         (self.read()['tasks']['wait']['status'], self.read()['tasks']['finish']['status'], agent_calls(self.read())))

    def test_fallback_defer_authorization_and_user_requests(self):
        self.bp['nodes']['approve'] = copy.deepcopy(self.bp['nodes']['reason'])
        self.implementations['approve'] = {'options': {'default': {'kind': 'approval'}}, 'default': 'default'}
        enable_fallback(self.bp, self.implementations)
        self.start()

        # Cannot expand constraints via change_settings, nor fabricate script/approval outputs
        with self.assertRaises(Invalid):
            self.tools.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'authorization': 'Do anything'}})
        req = user_request(self.store, self.id, 'Adjust plan', operator_token=self.tools.token)
        self.assertTrue(any(t['id'] == req['id'] for t in self.tools.call('read_run', {'view': 'next'})['items']))
        self.tools.call('finish', {'action': 'resolve_request', 'resolve_request_id': req['id']})
        self.assertFalse(any(t['id'] == req['id'] for t in self.tools.call('read_run', {'view': 'next'})['items']))

        self.complete('init', settings={'objective': 'Test'}, tasks=[
            agent_task_spec('script', 'script', parameters={'fail': True}),
            agent_task_spec('approve', 'approve'),
            agent_task_spec('wait', 'wait', parameters={'event_key': 'wanted'})])
        for tid in ('script', 'approve'):
            with self.assertRaises(Invalid):
                self.tools.call('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': tid, 'envelope': {'outputs': {'result': 'fake'}}})
        self.tools.call('finish', {})

        # Fault wakes fallback once; deferring stops spinning until a new uncovered event arrives
        self.until(lambda r: any(e['node'] == 'fallback' for e in r['executions']))
        fb_tools = RunTools(self.store, self.id, self.read()['agent_sessions'][0]['token'])
        for item in fb_tools.call('read_run', {'view': 'next'})['items']:
            fb_tools.call('defer_task', {'task_id': item['id'], 'reason': 'Need user approval'})
        fb_tools.call('finish', {})
        for _ in range(4):
            self.engine.tick(self.id)
        self.assertEqual(1, sum(e['node'] == 'fallback' for e in self.read()['executions']))
        self.engine.event(self.id, 'new-problem', 'new-uncovered-event', {})
        self.until(lambda r: sum(e['node'] == 'fallback' for e in r['executions']) == 2)

        # Paused ready tasks do not become immediate agent work
        self.bp['version'] = 'paused'
        self.create()
        self.engine.command(self.id, 'pause')
        owner = acquire(self.store, self.id)
        ptools = RunTools(self.store, self.id, owner['token'])
        self.assertFalse(ptools.call('read_run', {'view': 'next'})['has_tasks'])
        with self.assertRaises(Conflict):
            ptools.call('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': 'init',
                                        'envelope': {'settings': {'objective': 'x'}, 'outputs': {'result': 'done'}}})

    def test_background_finish_exit_without_finish_platform_stop_and_worker_start(self):
        # 1. Background finish releases token before process exits; late failure cannot affect next owner
        marker = Path(self.tmp.name) / 'finished'
        allow_exit = Path(self.tmp.name) / 'exit'
        script = (
            "import json,sys,time\nfrom pathlib import Path\n"
            "from loop_anything.interfaces.agent_tasks import RunTools\nfrom loop_anything.runtime.store import Store\n"
            "r=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1]);t=RunTools(Store(sys.argv[-1]),r['run_id'],r['token'])\n"
            "t.call('report_task',{'event':'completed','report_id':'complete','task_id':'init','envelope':{'settings':{'objective':'Wait'},'outputs':{'result':'committed'},'tasks':[{'id':'wait','node':'wait','inputs':{},'outputs':{'result':{'id':'signal'}}}]}})\n"
            "t.call('finish',{});Path(sys.argv[1]).write_text('finished')\n"
            "while not Path(sys.argv[2]).exists(): time.sleep(.005)\n"
            "print(json.dumps({'event':'completed','envelope':{'outputs':{'result':'fabricated'}}}))\n"
            "raise RuntimeError('failure after finish')\n"
        )
        self.implementations['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', script, str(marker), str(allow_exit), str(self.store.filename)], 'cwd': str(Path(__file__).resolve().parents[1])}}, 'default': 'default'}
        self.create()
        try:
            self.until(lambda r: marker.exists())
            old_token = self.read()['executions'][0]['token']
            self.assertEqual([], self.read()['agent_sessions'])
            owner = acquire(self.store, self.id)
            with self.assertRaises(Conflict):
                RunTools(self.store, self.id, old_token).call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'guidance': 'late'}})
            allow_exit.write_text('exit')
            for f in list(self.engine.futures):
                f.result(timeout=5)
            self.assertEqual(('committed', owner['token']), (self.read()['records']['init.result'][-1]['value'], self.read()['agent_sessions'][0]['token']))
        finally:
            allow_exit.write_text('exit')

        # 2. Platform engine.close() stops running Agent subprocess cleanly without recording failure
        self.bp['version'] = 'stop'
        pid_file = Path(self.tmp.name) / 'pid'
        code = f"import os,time;from pathlib import Path;Path({str(pid_file)!r}).write_text(str(os.getpid()));time.sleep(30)"
        self.implementations['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', code]}}, 'default': 'default'}
        self.create()
        self.until(lambda r: pid_file.exists())
        self.engine.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        self.assertEqual(([], 0), (self.read()['agent_sessions'], self.read()['agent_failures']))
        self.engine = Engine(self.store)

    def test_workspace_projections_security_dispositions_rounds_and_display_results(self):
        # Pure display_results unit verification
        node_def = {'outputs': {'metrics': {'record_type': 'score_outputs.metrics'}}}
        schemas = {'score_outputs.metrics': {'type': 'object', 'properties': {'action_id': {'type': 'string'}, 'stderr': {'type': 'string'}}}}
        readings, content = display_results(node_def, schemas, {'metrics': {'primary': {'name': 'f1', 'value': .67}, 'values': {'loss': .2}, 'action_id': 'x', 'stderr': 'log'}})
        self.assertEqual(([(r['label'], r['value']) for r in readings], content), ([('f1', .67), ('loss', .2)], []))
        _, fcontent = display_results({'outputs': {'d': {'record_type': 'd'}}},
                                      {'d': {'type': 'object', 'properties': {'summary': {'type': 'string'}, 'report': {'type': 'string', 'format': 'file', 'title': '报告'}}}},
                                      {'d': {'summary': '保留', 'report': 'artifacts/report.md'}})
        self.assertEqual(fcontent[1]['file']['name'], 'report.md')

        # Workspace view: approval token scoping, prompt/stdout redaction, dispositions, rounds, cancellation reasons, details & readout
        self.bp['nodes']['approve'] = copy.deepcopy(self.bp['nodes']['reason'])
        self.implementations['approve'] = {'options': {'default': {'kind': 'approval'}}, 'default': 'default'}
        self.bp['nodes']['wait']['readout'] = [{'label': '样本', 'path': 'inputs.sample.count', 'unit': '条'}]
        self.bp['nodes']['wait']['details'] = [{'title': '质检摘要', 'fields': [
            {'label': '样本', 'sources': [{'path': 'inputs.sample.count'}], 'unit': '条'},
            {'label': '总容量', 'sources': [{'op': 'multiply', 'args': [{'path': 'parameters.workers'}, 2]}]},
        ]}]
        self.start()
        self.complete('init', settings={'objective': 'Review'}, tasks=[
            agent_task_spec('approve', 'approve', round='第 2 轮'),
            agent_task_spec('script', 'script', parameters={'fail': True}),
            agent_task_spec('replaced', 'reason'),
            agent_task_spec('no-note', 'reason'),
            agent_task_spec('quality', 'wait'),
        ])
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': 'replaced', 'operation': 'cancel', 'reason': '  已由新结果接替。  '})
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': 'no-note', 'operation': 'cancel', 'reason': '取消任务'})
        self.until(lambda r: r['tasks']['script']['status'] == 'fault')
        fault_item = next(item for item in self.tools.call('read_run', {'view': 'next'})['items'] if item.get('task_id') == 'script')
        self.tools.call('defer_task', {'task_id': fault_item['id'], 'reason': '请确认预算'})
        self.engine.tick(self.id)

        with self.store.edit(self.id) as run:
            run['executions'][0]['prompt_text'] = 'Raw Agent prompt'
            self.store.log(run, 'observation', 'Raw output', run['executions'][0]['id'], {'stdout': 'Private marker'})
            q = next(e for e in run['executions'] if e['task_id'] == 'quality')
            q.update(status='completed', started_at=1, completed_at=60, parameters={'workers': 4},
                     inputs={'sample': {'count': 100}, 'dataset_ref': '/private/data'}, outputs={'result': 'ok'})

        platform = PlatformTools(self.store)
        platform.call('control_run', {'action': 'submit_request', 'run_id': self.id, 'operation': 'set_task_rounds',
                                      'request_id': 'round-1', 'arguments': {'rounds': {'init': '批次 1'}}})
        with self.assertRaises(Invalid):
            platform.call('control_run', {'action': 'submit_request', 'run_id': self.id, 'operation': 'set_task_rounds',
                                          'request_id': 'round-bad', 'arguments': {'rounds': {'approve': '覆盖'}}})

        overview = read_workspace(self.store, self.engine.timeline_runtime, self.id, {})
        self.assertTrue(all('token' not in e for e in overview['executions']))
        self.assertEqual(overview['tasks']['init']['spec']['round'], '批次 1')
        self.assertEqual(overview['tasks']['replaced']['cancellation_reason'], '已由新结果接替。')
        self.assertNotIn('cancellation_reason', overview['tasks']['no-note'])
        self.assertEqual(overview['task_dispositions'], {'script': {'reason': '请确认预算'}})
        q_exec = next(e for e in overview['executions'] if e['task_id'] == 'quality')
        self.assertEqual(q_exec['input_readout'], [{'label': '样本', 'value': 100, 'source': 'inputs', 'unit': '条'}])
        self.assertNotIn('/private/data', json.dumps(overview))

        selected_app = read_workspace(self.store, self.engine.timeline_runtime, self.id, {'task': 'approve'})
        self.assertTrue(next(e for e in selected_app['executions'] if e['task_id'] == 'approve')['token'])
        self.assertNotIn('Raw Agent prompt', json.dumps(selected_app))

        detail = read_workspace(self.store, self.engine.timeline_runtime, self.id, {'task': 'quality'})
        self.assertEqual([(f['label'], f['value']) for f in detail['tasks']['quality']['node_details']['facts']],
                         [('样本', 100), ('总容量', 8)])

        # Historical node details fallback stays within the same Loop id
        prev_key = self.store.publish(self.bp, self.implementations)['key']
        other_key = self.store.publish(dict(self.bp, id='another-loop'), self.implementations)['key']
        specs = [{'title': '结果', 'fields': [{'label': '结果', 'sources': [{'path': 'outputs.result'}]}]}]
        n_reason = self.bp['nodes']['reason']
        fake_run = {'loop_definition': dict(self.bp, nodes={'reason': dict(n_reason, details=specs)}),
                    'loop_key': 'new',
                    'historical_contracts': {
                        'older': {'node_id': 'reason', 'loop_key': prev_key, 'node': n_reason},
                        'other': {'node_id': 'reason', 'loop_key': other_key, 'node': n_reason},
                    }}
        with self.store.connection() as db:
            res_specs = specifications(db, fake_run)
        self.assertEqual(res_specs['older'], specs)
        self.assertNotIn('other', res_specs)


class FlowAndBranchAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'run.db')
        self.platform = PlatformTools(self.store)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)

    def test_flow_agent_decide_wait_wake_handbook_context_and_deterministic_bypass(self):
        draft = seeded_draft(self.platform, {'name': 'Skill to Loop'})
        content = '# Existing business method\nKeep constraints.\n'

        def edit(action, **kw):
            nonlocal draft
            draft = self.platform.call('edit_loop', dict(action=action, draft_id=draft['draft_id'], revision=draft['revision'], **kw))

        routes = [{'id': 'decide', 'event': 'completed', 'plan': 'decide_next', 'values': {
            'record': {'$': 'task.outputs.result.id'}, 'trigger': {'task_id': {'$': 'task.id'}, 'transition': {'$': 'transition'}}}}]
        edit('put_asset', path='guide/SKILL.md', content=content)
        edit('put_node', node_id='flow_agent', instructions='Read handbook and decide.',
             inputs=[{'name': 'trigger', 'type': 'object'}, {'name': 'result', 'type': 'object'}],
             outputs=[{'name': 'decision', 'type': 'object'}])
        edit('set_implementation', node_id='flow_agent', kind='agent')
        edit('set_loop', global_agent_node='flow_agent', handbook_path='guide/SKILL.md')
        edit('put_step', plan='decide_next', step='decide', node_id='flow_agent',
             inputs={'trigger': {'literal': {'$': 'values.trigger'}}, 'result': {'record': {'$': 'values.record'}}})
        edit('put_node', node_id='initialize', outputs=[{'name': 'result', 'type': 'object'}], routes=routes)
        edit('put_node', node_id='wait', instructions='Wait', outputs=[{'name': 'result', 'type': 'object'}], routes=routes)
        edit('set_implementation', node_id='wait', kind='event', event='result', wait={'key': 'work'})

        key = self.platform.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']})['key']
        started = runtime_run(self.store, {'key': key, 'title': 'Skill', 'authorization': 'Test'})
        rid = started['run_id']
        init_tools = RunTools(self.store, rid, started['token'])
        init_tools.call('report_task', {'task_id': started['entry_task_id'], 'report_id': 'c0', 'event': 'completed',
                                        'envelope': {'outputs': {'result': {'stage': 'initial'}}, 'settings': {'objective': 'Decide'}}})
        init_tools.call('finish', {})

        self.engine.tick(rid)
        run = self.store.get(rid)
        exec1 = next(e for e in reversed(run['executions']) if e['node'] == 'flow_agent' and e['status'] == 'decision')
        ctx = task_context(self.store, run, exec1, 'http://127.0.0.1:8767', None)
        self.assertEqual(ctx['handbook']['text'], content)

        agent1 = RunTools(self.store, rid, exec1['token'])
        wait_id = agent1.call('edit_tasks', {'action': 'add_task', 'key': 'ext', 'node_id': 'wait', 'inputs': {}})['tasks'][0]['id']
        agent1.call('report_task', {'task_id': exec1['task_id'], 'report_id': 'c1', 'event': 'completed',
                                    'envelope': {'outputs': {'decision': {'action': 'wait'}}}})
        agent1.call('finish', {})
        self.engine.tick(rid)
        self.assertEqual(self.store.get(rid)['tasks'][wait_id]['status'], 'waiting')

        self.platform.call('send_event', {'run_id': rid, 'name': 'result', 'key': 'work', 'event_id': 'm1', 'payload': {'result': {'score': 42}}})
        self.engine.tick(rid)
        exec2 = next(e for e in reversed(self.store.get(rid)['executions']) if e['node'] == 'flow_agent' and e['status'] == 'decision')
        agent2 = RunTools(self.store, rid, exec2['token'])
        self.assertEqual(agent2.call('read_task', {'task_id': exec2['task_id']})['inputs']['result'], {'score': 42})
        agent2.call('report_task', {'task_id': exec2['task_id'], 'report_id': 'c2', 'event': 'completed',
                                    'envelope': {'outputs': {'decision': {'action': 'stop'}}}})
        rev = agent2.call('read_run', {'view': 'snapshot'})['settings']['revision']
        agent2.call('control_run', {'action': 'change_settings', 'revision': rev, 'change': {'termination_signal': 'Goal satisfied'}})
        agent2.call('finish', {})
        self.engine.tick(rid)
        self.assertEqual(self.store.get(rid)['status'], 'completed')

        # Deterministic timer path completes without waking flow_agent
        edit('put_node', node_id='wait', routes=[], outputs=[])
        edit('set_implementation', node_id='wait', kind='timer', wait={'seconds': 0}, clear=['event', 'lifecycle'])
        edit('put_step', plan='wait_only', step='wait', node_id='wait', inputs={})
        edit('put_node', node_id='initialize', routes=[{'id': 'w', 'event': 'completed', 'plan': 'wait_only', 'values': {}}])
        dkey = self.platform.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']})['key']
        dstart = runtime_run(self.store, {'key': dkey, 'title': 'Det', 'authorization': 'Test'})
        dtools = RunTools(self.store, dstart['run_id'], dstart['token'])
        dtools.call('report_task', {'task_id': dstart['entry_task_id'], 'report_id': 'cd', 'event': 'completed',
                                    'envelope': {'outputs': {'result': {}}, 'settings': {'objective': 'Det', 'completion_rule': {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}}}})
        dtools.call('finish', {})
        for _ in range(4):
            self.engine.tick(dstart['run_id'])
        drun = self.store.get(dstart['run_id'])
        self.assertEqual(drun['status'], 'completed')
        self.assertFalse(any(e['node'] == 'flow_agent' for e in drun['executions']))

    def test_branch_scope_isolation_recovery_and_concurrent_process_overlap(self):
        bp, impl = agent_loop_definition()
        bp['global_agent_node'] = 'finish'
        key = self.store.publish(bp, impl)['key']
        rid = self.store.create(key, 'Branches', acquire=True)['id']
        root = RunTools(self.store, rid, self.store.get(rid)['agent_sessions'][0]['token'])
        root.call('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': 'init', 'envelope': {
            'settings': {'objective': 'Branches'}, 'outputs': {'result': 'start'},
            'tasks': [agent_task_spec('a', 'reason'), agent_task_spec('b', 'reason'),
                      agent_task_spec('join', 'finish', {'value': {'record': 'a.result'}}, after=['a', 'b'])]}})
        root.call('finish', {})
        self.engine.tick(rid)
        agents = {o['task_id']: RunTools(self.store, rid, o['token']) for o in self.store.get(rid)['agent_sessions']}
        a, b = agents['a'], agents['b']

        for ident in ('b', 'join', 'init'):
            with self.assertRaises(Conflict):
                a.call('edit_tasks', {'action': 'change_task', 'task_id': ident, 'operation': 'cancel', 'reason': 'out of scope'})
        with self.assertRaises(Conflict):
            a.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'objective': 'steal'}})
        child_a = a.call('edit_tasks', {'action': 'add_task', 'key': 'next', 'node_id': 'reason', 'inputs': {}})['tasks'][0]
        child_b = b.call('edit_tasks', {'action': 'add_task', 'key': 'next', 'node_id': 'reason', 'inputs': {}})['tasks'][0]
        self.assertNotEqual(child_a['id'], child_b['id'])

        # Scope recovery on branch 'a' preserves branch 'b'
        with self.store.edit(rid) as run:
            next(o for o in run['agent_sessions'] if o['token'] == a.token)['recovery_required'] = True
        recover_owner(self.store, rid, a.token, confirmed_stopped=True)
        self.assertEqual([b.token], [o['token'] for o in self.store.get(rid)['agent_sessions']])
        a = RunTools(self.store, rid, acquire(self.store, rid, 'a')['token'])
        for worker, tid in ((a, 'a'), (b, 'b')):
            worker.call('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': tid, 'envelope': {'outputs': {'result': tid}}})
            worker.call('finish', {})
        self.engine.tick(rid)
        join_owner = next(o for o in self.store.get(rid)['agent_sessions'] if o['task_id'] == 'join')
        self.assertEqual((join_owner['task_id'], join_owner['scope_task']), ('join', None))

        # Two real branch agent commands overlap concurrently without sharing tokens
        directory = Path(self.tmp.name)
        script = directory / 'agent.py'
        script.write_text(
            "import json,sys,time\nfrom pathlib import Path\n"
            "sys.path.insert(0, sys.argv[3])\n"
            "from loop_anything.runtime.store import Store\nfrom loop_anything.interfaces.agent_tasks import RunTools\n"
            "p=json.loads(sys.stdin.read().split('Run context:\\n',1)[1])\n"
            "root=Path(sys.argv[1]);root.joinpath(p['task_id']+'.started').write_text(p['token'])\n"
            "limit=time.time()+5\n"
            "while len(list(root.glob('*.started')))<2 and time.time()<limit:time.sleep(.005)\n"
            "assert len(list(root.glob('*.started')))==2\n"
            "t=RunTools(Store(sys.argv[2]),p['run_id'],p['token'])\n"
            "t.call('report_task',{'event':'completed','report_id':'c','task_id':p['task_id'],'envelope':{'outputs':{'result':p['task_id']}}})\n"
            "t.call('finish',{})\n"
        )
        bp2, impl2 = agent_loop_definition()
        impl2['reason'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, str(script), str(directory), str(self.store.filename), str(Path.cwd())],
                                                   'cwd': str(Path.cwd()), 'timeout': 8}}, 'default': 'default'}
        rid2 = self.store.create(self.store.publish(bp2, impl2)['key'], 'Overlap', acquire=True)['id']
        r2 = RunTools(self.store, rid2, self.store.get(rid2)['agent_sessions'][0]['token'])
        r2.call('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': 'init',
                                'envelope': {'settings': {'objective': 'Overlap'}, 'outputs': {'result': 's'},
                                             'tasks': [agent_task_spec('a', 'reason'), agent_task_spec('b', 'reason')]}})
        r2.call('finish', {})
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.engine.tick(rid2)
            if all(self.store.get(rid2)['tasks'][k]['status'] == 'completed' for k in ('a', 'b')):
                break
            time.sleep(.005)
        self.assertNotEqual((directory / 'a.started').read_text(), (directory / 'b.started').read_text())


class LoopCallTests(unittest.TestCase):
    def setUp(self):
        self.base = RuntimeFixture()
        self.base.setUp()
        self.addCleanup(self.base.tearDown)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_SPACES': str(Path(self.base.tmp.name) / 'spaces.json'),
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = self.base.store
        self.engine = self.base.engine
        self.effect = Path(self.base.tmp.name) / 'effects'
        self.child_bp = {
            'schema_version': 2, 'id': 'child', 'version': '1', 'entry': 'init',
            'handbook': {'instructions': 'Return request and finish.'}, 'records': {'text': {'type': 'string'}},
            'nodes': {'init': node({'request': {'type': 'string'}}, {'answer': 'text'})},
            'seed': task_spec('init', 'init', {'request': {'run': 'request'}}, {'answer': 'answer'}), 'rules': [],
        }
        code = (f'import json,sys;from pathlib import Path;c=json.load(sys.stdin);p=Path({str(self.effect)!r});'
                'p.open("a").write("x");print(json.dumps({"event":"completed","envelope":{"settings":'
                '{"objective":"Child","termination_signal":"Done"},"outputs":{"answer":c["inputs"]["request"]+"!"}}}))')
        self.child_impl = {'init': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', code]}}, 'default': 'default'}}
        self.key = self.store.publish(self.child_bp, self.child_impl)['key']

    def config(self):
        return {'kind': 'loop', 'loop': {'key': self.key, 'inputs': {'request': {'$': 'inputs.source'}},
                                         'result': {'outputs': {'text': {'$': 'records.answer'}}}}}

    def start(self, config=None, two=False, candidates=None):
        self.base.implementations['produce'] = candidates if candidates is not None else {'options': {'default': config or self.config()}, 'default': 'default'}
        tasks = [task_spec('call', 'produce', {'source': {'record': 'a'}}, {'text': 'result'})]
        if two:
            tasks.append(task_spec('second', 'produce', {'source': {'record': 'b'}}, {'text': 'other'}))
        self.base.initialize(tasks)
        return self.base.id

    def tick(self):
        for item in self.store.scheduling_list():
            self.engine.tick(item['id'])

    def until(self, predicate):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            self.tick()
            if predicate():
                return
            time.sleep(.005)
        self.fail('Timed out: ' + json.dumps(self.base.read()['history'][-5:]))

    def child(self, task='call'):
        return self.store.get(self.base.read()['tasks'][task]['child_call']['run_id'])

    def test_seeded_and_seedless_calls_mapping_retry_and_continuation(self):
        # 1. Seedless child missing loop.seed faults; retrying with candidate supplying seed completes
        seedless_bp = dict(self.child_bp, version='seedless')
        seed = seedless_bp.pop('seed')
        seedless_bp.pop('entry')
        self.key = self.store.publish(seedless_bp, self.child_impl)['key']
        with_seed = self.config()
        with_seed['loop']['seed'] = seed
        self.start(candidates={'options': {'empty': self.config(), 'with-seed': with_seed}, 'default': 'empty'})
        self.until(lambda: self.base.read()['tasks']['call']['status'] == 'fault')
        owner = acquire(self.store, self.base.id)
        RunTools(self.store, self.base.id, owner['token']).call('edit_tasks', {
            'action': 'change_task', 'task_id': 'call', 'operation': 'retry', 'implementation': 'with-seed', 'reason': 'Supply seed'})
        self.until(lambda: self.base.read()['tasks']['call']['status'] == 'completed')
        self.assertEqual((self.base.read()['records']['result'][-1]['value'], self.effect.read_text()), ('A!', 'x'))

        # 2. Two tasks create distinct child Runs, inherit created_by/constraints, and reuse child on mapping retry
        self.effect.unlink()
        self.key = self.store.publish(self.child_bp, self.child_impl)['key']
        bad_map = self.config()
        bad_map['loop']['result'] = {'outputs': {'text': {'$': 'records.absent'}}}
        self.base.bp['version'] = 'v2'
        self.start(two=True, candidates={'default': 'bad', 'options': {'bad': bad_map, 'good': self.config()}})
        with self.store.edit(self.base.id) as p:
            p['created_by'] = 'tdh'
        self.until(lambda: all(self.base.read()['tasks'][t]['status'] == 'fault' for t in ('call', 'second')))
        cid = self.child()['id']
        self.assertNotEqual(cid, self.child('second')['id'])
        self.assertEqual(self.effect.read_text(), 'xx')
        tok = acquire(self.store, self.base.id)['token']
        for tid in ('call', 'second'):
            PlatformTools(self.store).call('edit_tasks', {'action': 'change_task', 'run_id': self.base.id, 'token': tok,
                                                          'task_id': tid, 'operation': 'retry', 'implementation': 'good', 'reason': 'Fix map'})
        self.until(lambda: all(self.base.read()['tasks'][t]['status'] == 'completed' for t in ('call', 'second')))
        self.assertEqual((self.child()['id'], self.effect.read_text()), (cid, 'xx'))  # Child work was NOT re-executed

        # 3. Parent follows child continuation without second submission
        self.effect.unlink()
        self.base.bp['version'] = 'v3'
        self.start()
        self.engine.tick(self.base.id)
        orig = self.child()
        repl = self.store.create(orig['loop_key'], 'continued child', timeline_id=orig['timeline_id'], continue_run_id=orig['id'])
        self.until(lambda: self.base.read()['tasks']['call']['status'] == 'completed')
        self.assertEqual((self.store.get(repl['id'])['status'], self.effect.read_text()), ('completed', 'x'))

    def test_child_agents_mailbox_and_agent_executor_inheritance(self):
        # Child agent via ToolMailbox (nas://) uses its own registered implementation
        self.child_impl['init'] = {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', r'''import json,sys
from pathlib import Path
c=json.loads(sys.stdin.read().rsplit('Run context:\n',1)[1]);sys.path.insert(0,str(Path(c['platform_client']).parent))
from call import fetch
def call(name,args):
 args.update(run_id=c['run_id'],token=c['token']);r=fetch(c['platform_url']+'/api/tools',json.dumps({'tool':name,'arguments':args}).encode());assert r.get('ok'),r;return r
i=call('read_task',{'task_id':c['task_id']})
call('report_task',{'task_id':c['task_id'],'event':'completed','report_id':'child','envelope':{'settings':{'objective':'Child','termination_signal':'done'},'outputs':{'answer':i['inputs']['request']+'!'}}})
call('finish',{})
''']}}, 'default': 'default'}
        self.key = self.store.publish(self.child_bp, self.child_impl)['key']
        box = ToolMailbox(self.store, Path(self.base.tmp.name) / 'team', self.engine)
        self.engine.platform_url = 'nas://' + str(box.root)
        self.start()
        orig_tick = self.tick
        self.tick = lambda: (box.tick(), orig_tick())
        self.until(lambda: self.base.read()['tasks']['call']['status'] == 'completed')
        self.assertEqual(self.base.read()['records']['result'][-1]['value'], 'A!')

        # agent_executor overlay inherits only for unbound child agents and $flow_agent
        self.engine.executors.register({'id': 'laptop-exec', 'name': 'Laptop', 'owner': 'tester'})
        cbp = copy.deepcopy(self.child_bp)
        cbp.update(version='with-agents', flow_agent={'kind': 'agent', 'command': ['codex', 'exec', '-']})
        for n in ('manual', 'pinned', 'script'):
            cbp['nodes'][n] = node({'request': {'type': 'string'}}, {'answer': 'text'})
        cimpl = {
            'init': {'options': {'default': {'kind': 'agent', 'command': ['codex', 'exec', '-']}}, 'default': 'default'},
            'manual': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'},
            'pinned': {'options': {'default': {'kind': 'agent', 'command': ['codex', 'exec', '-'], 'executor': 'cluster-agent'}}, 'default': 'default'},
            'script': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'print(1)']}}, 'default': 'default'},
        }
        ckey = self.store.publish(cbp, cimpl)['key']
        pbp = dict(self.child_bp, id='parent-overlay')
        call_cfg = {'kind': 'loop', 'loop': {'key': ckey, 'inputs': {'request': {'$': 'inputs.request'}}, 'result': {'outputs': {'answer': {'$': 'records.answer'}}}}}
        pkey = self.store.publish(pbp, {'init': {'options': {'default': call_cfg}, 'default': 'default'}})['key']
        started = PlatformTools(self.store).call('start_run', {'request_id': 'p-inh', 'key': pkey, 'title': 'Parent', 'inputs': {'request': 'hi'}, 'agent_executor': 'laptop-exec'})
        self.engine.tick(started['run_id'])
        self.engine.tick(started['run_id'])
        child = Store(self.store.filename).get(self.store.get(started['run_id'])['tasks']['init']['child_call']['run_id'])
        self.assertEqual(child['implementations']['init']['options']['default']['executor'], 'laptop-exec')
        self.assertEqual(child['implementations']['$flow_agent']['options']['default']['executor'], 'laptop-exec')
        self.assertNotIn('executor', child['implementations']['manual']['options']['default'])
        self.assertEqual(child['implementations']['pinned']['options']['default']['executor'], 'cluster-agent')
        self.assertNotIn('executor', child['implementations']['script']['options']['default'])

    def test_parent_child_independence_concurrency_recursion_and_scenarios(self):
        # Concurrent ticks create one child; parent pause leaves child independent; terminated child faults parent without replacement
        self.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            for job in [pool.submit(self.engine.tick, self.base.id) for _ in range(2)]:
                job.result(timeout=5)
        cid = self.child()['id']
        self.engine.command(self.base.id, 'pause')
        self.until(lambda: self.child()['status'] == 'completed')
        self.assertEqual(self.base.read()['tasks']['call']['status'], 'waiting')
        self.engine.command(self.base.id, 'resume')
        self.until(lambda: self.base.read()['tasks']['call']['status'] == 'completed')

        # Recursive call detection
        rec_bp = copy.deepcopy(self.child_bp)
        rec_impl = {'init': {'options': {'default': {'kind': 'loop', 'loop': {'key': 'recursive'}}}, 'default': 'default'}}
        with self.store.connection() as db:
            db.execute('INSERT INTO loop_definitions VALUES (?,?,?,?)', ('recursive', digest(rec_bp), json.dumps(rec_bp), json.dumps(rec_impl)))
            db.commit()
        rec_run = self.store.create('recursive', 'Recursive', {'request': 'test'})
        self.engine.tick(rec_run['id'])
        self.engine.tick(rec_run['id'])
        self.assertEqual(self.store.get(rec_run['id'])['tasks']['init']['status'], 'fault')

        # Scenarios simulate child result without launching child Runs; capability & schema validation
        pbp = dict(self.child_bp, id='parent-scen')
        cfg = {'kind': 'loop', 'loop': {'key': self.key, 'result': {'settings': {'objective': 'P', 'termination_signal': 'Done'}, 'outputs': {'answer': {'$': 'records.answer'}}}}}
        before_runs = self.store.list()
        scen = run_scenarios({'loop_definition': pbp, 'implementations': {'init': {'options': {'default': cfg}, 'default': 'default'}}}, [{
            'name': 'Called result', 'inputs': {'request': 'Input'},
            'steps': [{'task_id': 'init', 'report': {'event': 'completed', 'envelope': {'settings': {'objective': 'S', 'termination_signal': 'Done'}, 'outputs': {'answer': 'Sample'}}}}],
            'assertions': [{'message': 'Finished', 'test': {'op': 'eq', 'args': [{'path': 'status'}, 'completed']}}],
        }])
        self.assertTrue(scen['passed'])
        self.assertEqual(self.store.list(), before_runs)
        self.assertIn('loop_calls', required_capabilities(self.base.bp, {'produce': {'options': {'default': self.config()}, 'default': 'default'}}))
        for bad in ({'kind': 'loop'}, {'kind': 'loop', 'loop': {'key': self.key, 'unknown': 1}}, dict(self.config(), command=['unused'])):
            with self.assertRaises(Invalid):
                validate_implementation(bad)


class RunWorkspaceCockpitPayloadTests(unittest.TestCase):
    def setUp(self):
        self.base = RuntimeFixture()
        self.base.setUp()
        self.addCleanup(self.base.tearDown)
        self.store = self.base.store
        self.engine = self.base.engine

    def test_failure_summary_stack_bottom_and_cockpit_workspace_fields(self):
        from loop_anything.interfaces.run_workspace import _extract_error_root_cause, failure_summary, read_workspace
        from loop_anything.runtime import flow_agent, timelines, work
        from loop_anything.runtime.transitions import CHECK_ERROR_BACKOFF_SECONDS

        # 1. Stack-bottom extraction skips caret/tilde underline noise; plain errors keep first line
        tb = (
            'Traceback (most recent call last):\n'
            '  File "/workspace/eval_job.py", line 88, in main\n'
            '    result = runner.execute(batch)\n'
            '             ^^^^^^^^^^^^^^^^^^^^^\n'
            'RuntimeError: Worker out of memory (limit=16GiB)\n'
        )
        self.assertEqual(
            _extract_error_root_cause(tb),
            'RuntimeError: Worker out of memory (limit=16GiB)',
        )
        self.assertEqual(
            failure_summary({'error': tb}),
            'RuntimeError: Worker out of memory (limit=16GiB)',
        )
        self.assertEqual(
            failure_summary({'error': 'Plain first line error\nsecond context line'}),
            'Plain first line error',
        )

        # 2. Prepare a Run with flow_agent, deliverable file output, chart, soft gate, hot update, fault & transient check error
        bp = {
            'schema_version': 2,
            'id': 'cockpit-demo',
            'version': '4',
            'name': 'Cockpit Demo',
            'entry': 'init',
            'handbook': {'instructions': 'Run demo.'},
            'flow_agent': {'kind': 'agent', 'command': [sys.executable, '-c', 'print(1)']},
            'records': {
                'report': {
                    'type': 'object',
                    'properties': {
                        'score': {'type': 'number', 'title': 'Score'},
                        'artifact': {'type': 'string', 'format': 'file', 'title': 'Summary Report'},
                    },
                },
            },
            'nodes': {
                'init': node({}, {'report': 'report'}),
                'worker': node({}, {'report': 'report'}),
            },
            'seed': task_spec('init', 'init', {}, {'report': 'init.report'}),
            'rules': [],
        }
        impl = {
            'init': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'print(1)']}}, 'default': 'default'},
            'worker': {'options': {'default': {'kind': 'external', 'command': [sys.executable, '-c', 'print(1)']}}, 'default': 'default'},
        }
        key_v4 = self.store.publish(bp, impl)['key']
        bp_v5 = copy.deepcopy(bp)
        bp_v5['version'] = '5'
        key_v5 = self.store.publish(bp_v5, impl)['key']

        self.store.notification_channels(
            {'team-hook': {'label': 'Team Alerts', 'webhook_url': 'https://example.com/hook'}},
            revision=0,
        )
        created = self.store.create(key_v5, 'Cockpit Run')
        run_id = created['id']
        tl_id = created['timeline_id']

        with work.transaction(self.store) as db:
            tl = timelines.get(db, tl_id)
            tl['tags'] = ['project:cockpit', 'ab-test']
            tl['owner'] = 'alice'
            tl['external_ref'] = {'label': 'PR #42', 'url': 'https://example.com/pr/42'}
            tl['subscription'] = {'route': 'team-hook', 'preset': 'core', 'highlight': True}
            timelines.save(db, tl)
        PlatformTools(self.store).call('observations', {
            'action': 'put_view',
            'run_id': run_id,
            'name': 'Primary Metric',
            'view': {
                'summary': 'Improved across 2 rounds',
                'series': [{'label': 'quality_score', 'points': [[1, 0.72], [2, 0.85]]}],
            },
        })

        with self.store.edit(run_id) as r:
            r['created_at'] = 900.0
            r['attention_error'] = 'Node worker failed'
            r['completion'] = {'reason': 'Target reached', 'at': 1200.0, 'settings_revision': 2}
            r['historical_contracts'] = {
                'hc-v4': {
                    'node_id': 'worker',
                    'loop_key': key_v4,
                    'loop_version': '4',
                    'node': bp['nodes']['worker'],
                    'schemas': bp['records'],
                },
            }
            self.store.log(r, 'method_updated', 'Applied Loop version to future work', detail={'previous': key_v4, 'key': key_v5})
            r['tasks']['t-fault'] = {
                'id': 't-fault', 'status': 'fault', 'created_at': 910.0, 'execution_id': 'e-fault',
                'spec': {'id': 't-fault', 'node': 'worker', 'round': 'R1', 'inputs': {}, 'outputs': {'report': {'id': 'r1'}}},
                'origin': {},
            }
            r['tasks']['t-retry'] = {
                'id': 't-retry', 'status': 'waiting', 'created_at': 920.0, 'execution_id': 'e-retry',
                'spec': {'id': 't-retry', 'node': 'worker', 'round': 'R2', 'inputs': {}, 'outputs': {'report': {'id': 'r2'}}},
                'origin': {},
            }
            r['tasks']['t-flow'] = {
                'id': 't-flow', 'status': 'completed', 'created_at': 930.0, 'execution_id': 'e-flow',
                'spec': {'id': 't-flow', 'node': flow_agent.NODE, 'round': 'R2', 'inputs': {}, 'outputs': {'decision': {'id': 'd1'}}},
                'origin': {'flow_agent': {'task_id': 't-retry'}},
            }
            r['tasks']['t-done'] = {
                'id': 't-done', 'status': 'completed', 'created_at': 940.0, 'execution_id': 'e-done',
                'spec': {'id': 't-done', 'node': 'init', 'round': 'R2', 'inputs': {}, 'outputs': {'report': {'id': 'r3'}}},
                'origin': {},
            }
            r['executions'].extend([
                {
                    'id': 'e-fault', 'task_id': 't-fault', 'node': 'worker', 'attempt': 1, 'status': 'fault',
                    'created_at': 910.0, 'started_at': 911.0, 'completed_at': 915.0,
                    'implementation': {'kind': 'external'}, 'error': tb, 'inputs': {}, 'outputs': {},
                },
                {
                    'id': 'e-retry', 'task_id': 't-retry', 'node': 'worker', 'attempt': 1, 'status': 'waiting',
                    'created_at': 920.0, 'started_at': 921.0, 'activity_progress_at': 925.0,
                    'activity_progress': {'phase': 'polling', 'external_status': 'RUNNING'},
                    'implementation': {'kind': 'external'}, 'inputs': {}, 'outputs': {},
                    'check_error_count': 2, 'wake_at': 960.0,
                    'last_check_error': 'HTTP 503 https://api.example.com/status?token=secret123&sig=xyz Bearer tok_abc',
                },
                {
                    'id': 'e-flow', 'task_id': 't-flow', 'node': flow_agent.NODE, 'attempt': 1, 'status': 'completed',
                    'created_at': 930.0, 'started_at': 931.0, 'completed_at': 933.0,
                    'implementation': {'kind': 'agent'}, 'inputs': {},
                    'outputs': {'decision': {'conclusion': 'Switch to schedule B', 'next_step': 'Run R3', 'rationale': 'R2 converged faster'}},
                },
                {
                    'id': 'e-done', 'task_id': 't-done', 'node': 'init', 'attempt': 1, 'status': 'completed',
                    'created_at': 940.0, 'started_at': 941.0, 'completed_at': 942.0,
                    'implementation': {'kind': 'command'}, 'inputs': {},
                    'outputs': {'report': {'score': 0.85, 'artifact': '/private/dir/report.md'}},
                },
            ])
            r['hook_firings'].append({
                'id': 'pre_burn_gate:t-retry:r1', 'hook': 'pre_burn_gate', 'tasks': 't-retry',
                'action': 'soft_gate', 'status': 'held', 'at': 950.0, 'expires_at': 1850.0,
                'paused_at': None, 'seconds': 900.0, 'ref': 'r-abc/gate-R2', 'title': 'R2 Worker',
                'why_pivoted': 'Verify high-cost batch before launch', 'recipe_diff': ['batch_size=64'],
            })

        ws = read_workspace(self.store, self.engine.timeline_runtime, run_id, {})
        self.assertEqual(ws['created_at'], 900.0)
        self.assertEqual(ws['attention_error'], 'Node worker failed')
        self.assertEqual(ws['completion'], {'reason': 'Target reached', 'at': 1200.0, 'settings_revision': 2})
        self.assertEqual(len(ws['charts']), 1)
        self.assertEqual(ws['charts'][0]['name'], 'Primary Metric')
        self.assertEqual(len(ws['hot_updates']), 1)
        self.assertEqual((ws['hot_updates'][0]['from_version'], ws['hot_updates'][0]['to_version']), ('4', '5'))

        # Enriched timeline metadata + normalized subscription
        self.assertEqual(ws['timeline']['tags'], ['project:cockpit', 'ab-test'])
        self.assertEqual(ws['timeline']['owner'], 'alice')
        self.assertEqual(ws['timeline']['external_ref']['label'], 'PR #42')
        self.assertEqual(ws['timeline']['subscription']['route'], 'team-hook')
        self.assertTrue(ws['timeline']['subscription']['subscribed'])
        self.assertEqual(ws['timeline']['subscription']['label'], 'Team Alerts')

        # Held hook_firings exposed on default task-history tab AND hooks tab
        self.assertEqual(len(ws['hook_firings']), 1)
        hf = ws['hook_firings'][0]
        self.assertEqual(hf['action'], 'soft_gate')
        self.assertEqual(hf['why_pivoted'], 'Verify high-cost batch before launch')
        self.assertEqual(hf['recipe_diff'], ['batch_size=64'])
        ws_hooks = read_workspace(self.store, self.engine.timeline_runtime, run_id, {'tab': 'hooks'})
        self.assertEqual(ws_hooks['hook_firings'][0]['ref'], 'r-abc/gate-R2')

        # Attempt projections: stack-bottom fault + lazy redacted error_tail, sanitized check_error_summary (no last_check_error), flow_agent decision_summary, result_files
        by_id = {e['id']: e for e in ws['executions']}
        self.assertEqual(by_id['e-fault']['failure_summary'], 'RuntimeError: Worker out of memory (limit=16GiB)')
        self.assertTrue(by_id['e-fault']['has_error_tail'])
        self.assertNotIn('error_tail', by_id['e-fault'])
        ws_fault = read_workspace(self.store, self.engine.timeline_runtime, run_id, {'task': 't-fault'})
        self.assertEqual(ws_fault['workspace_view']['task'], 't-fault')
        fault_detail = next(e for e in ws_fault['executions'] if e['id'] == 'e-fault')
        self.assertIn('File "/workspace/eval_job.py"', fault_detail['error_tail'])
        self.assertEqual(by_id['e-retry']['activity_progress_at'], 925.0)
        self.assertEqual(by_id['e-retry']['check_error_limit'], len(CHECK_ERROR_BACKOFF_SECONDS))
        self.assertNotIn('last_check_error', by_id['e-retry'])
        self.assertIn('https://api.example.com/status', by_id['e-retry']['check_error_summary'])
        self.assertNotIn('secret123', by_id['e-retry']['check_error_summary'])
        self.assertNotIn('tok_abc', by_id['e-retry']['check_error_summary'])
        self.assertEqual(by_id['e-flow']['decision_summary'], {
            'conclusion': 'Switch to schedule B',
            'next_step': 'Run R3',
            'rationale': 'R2 converged faster',
        })
        self.assertEqual(by_id['e-done']['result_files'], [
            {'label': 'Summary Report', 'file': {'port': 'report', 'path': ['artifact'], 'name': 'report.md'}},
        ])

    def test_secret_redaction_before_truncation_soft_gate_privacy_resume_shift_and_unfrozen_hot_updates(self):
        from loop_anything.interfaces.run_workspace import _redact_secrets, failure_summary, read_workspace

        # 1. Pre-truncation redaction catches access_token, quoted api_key, Basic auth, URL userinfo/query
        long_prefix = 'A' * 170
        raw_secret_err = (
            f'{long_prefix} access_token=tok_hidden_999 api_key="quoted secret key" '
            'Basic dXNlcjpwYXNz https://alice:pw123@api.example.com/v1?sig=s99'
        )
        redacted = _redact_secrets(raw_secret_err)
        for leak in ('tok_hidden_999', 'quoted secret key', 'dXNlcjpwYXNz', 'alice:pw123', 'sig=s99'):
            self.assertNotIn(leak, redacted)
        summary = failure_summary({'error': 'HTTP 401 Basic dXNlcjpwYXNz api_key="secret val" ' + ('x' * 220)})
        self.assertNotIn('dXNlcjpwYXNz', summary)
        self.assertNotIn('secret val', summary)

        # 2. Protected failure kinds (command_start / agent_command / observation_error) NEVER emit error_tail or has_error_tail
        bp = {
            'schema_version': 2, 'id': 'sec-demo', 'version': '1', 'name': 'Sec Demo', 'entry': 'init',
            'handbook': {'instructions': 'Demo.'}, 'records': {'text': {'type': 'string'}},
            'nodes': {
                'init': {
                    **node({'visible_in': {'type': 'string'}, 'private_secret': {'type': 'string'}}, {'out': 'text'}),
                    'readout': [{'path': 'inputs.visible_in', 'label': 'Visible Input'}],
                },
            },
            'seed': task_spec('init', 'init', {'visible_in': {'literal': 'pub-1'}, 'private_secret': {'literal': 'super-secret-val'}}, {'out': 'init.out'}),
            'rules': [],
        }
        impl = {'init': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'print(1)']}}, 'default': 'default'}}
        k1 = self.store.publish(bp, impl)['key']
        bp2 = copy.deepcopy(bp)
        bp2['version'] = '2'
        k2 = self.store.publish(bp2, impl)['key']
        created = self.store.create(k2, 'Sec Run')
        run_id = created['id']

        with self.store.edit(run_id) as r:
            # Hot update logged with NO historical_contracts yet
            self.store.log(r, 'method_updated', 'Applied Loop version', detail={'previous': k1, 'key': k2})
            r['tasks']['t-cmd'] = {'id': 't-cmd', 'status': 'fault', 'created_at': 10.0, 'execution_id': 'e-cmd', 'spec': {'id': 't-cmd', 'node': 'init', 'inputs': {}, 'outputs': {}}, 'origin': {}}
            r['tasks']['t-sec'] = {'id': 't-sec', 'status': 'fault', 'created_at': 11.0, 'execution_id': 'e-sec', 'spec': {'id': 't-sec', 'node': 'init', 'inputs': {}, 'outputs': {}}, 'origin': {}}
            r['executions'].extend([
                {
                    'id': 'e-cmd', 'task_id': 't-cmd', 'node': 'init', 'attempt': 1, 'status': 'fault',
                    'failure_kind': 'command_start', 'implementation': {'kind': 'command'},
                    'error': 'argv=["/bin/secret", "--token=abc"]\nFileNotFoundError', 'inputs': {}, 'outputs': {},
                },
                {
                    'id': 'e-sec', 'task_id': 't-sec', 'node': 'init', 'attempt': 1, 'status': 'fault',
                    'implementation': {'kind': 'command'},
                    'error': 'Traceback (most recent call last):\n  File "a.py", line 1\n    call(access_token="xyz_secret")\nRuntimeError: auth_token=leak_me Basic Zm9vOmJhcg==',
                    'inputs': {}, 'outputs': {},
                },
            ])
            # Trigger _apply_soft_gate with undeclared private input + sensitive param
            r['tasks']['init']['spec']['parameters'] = {'api_key': 'raw_param_secret'}
            self.engine.timeline_runtime._apply_soft_gate(r, r['tasks']['init'], 'pre_burn_gate', {'seconds': 600})

        # Overview hides error_tail, omits has_error_tail on command_start, returns hot_updates even with empty historical_contracts
        ws = read_workspace(self.store, self.engine.timeline_runtime, run_id, {})
        self.assertTrue(ws['tasks']['init']['origin'].get('entry'))
        self.assertNotIn('entry', ws['tasks']['t-sec']['origin'])
        self.assertEqual(len(ws['hot_updates']), 1)
        self.assertEqual((ws['hot_updates'][0]['from_version'], ws['hot_updates'][0]['to_version']), ('1', '2'))
        by_id = {e['id']: e for e in ws['executions']}
        self.assertNotIn('has_error_tail', by_id['e-cmd'])
        self.assertNotIn('error_tail', by_id['e-cmd'])
        self.assertTrue(by_id['e-sec']['has_error_tail'])
        self.assertNotIn('error_tail', by_id['e-sec'])
        self.assertNotIn('leak_me', by_id['e-sec']['failure_summary'])
        self.assertNotIn('Zm9vOmJhcg==', by_id['e-sec']['failure_summary'])

        # Auto-derived recipe_diff uses declared input readings ONLY (never private_secret or api_key)
        self.assertEqual(len(ws['hook_firings']), 1)
        diff = ws['hook_firings'][0]['recipe_diff']
        self.assertIn('Visible Input=pub-1', diff)
        self.assertFalse(any('super-secret-val' in x or 'raw_param_secret' in x for x in diff))

        # Selecting t-cmd still omits error_tail; selecting t-sec returns redacted error_tail
        ws_cmd = read_workspace(self.store, self.engine.timeline_runtime, run_id, {'task': 't-cmd'})
        self.assertNotIn('error_tail', next(e for e in ws_cmd['executions'] if e['id'] == 'e-cmd'))
        ws_sec = read_workspace(self.store, self.engine.timeline_runtime, run_id, {'task': 't-sec'})
        sec_tail = next(e for e in ws_sec['executions'] if e['id'] == 'e-sec')['error_tail']
        self.assertNotIn('xyz_secret', sec_tail)
        self.assertNotIn('leak_me', sec_tail)
        self.assertNotIn('Zm9vOmJhcg==', sec_tail)

        # Pause -> Resume shifts soft-gate expires_at forward by paused duration
        before_exp = ws['hook_firings'][0]['expires_at']
        self.engine.command(run_id, 'pause')
        with self.store.edit(run_id) as r:
            r['hook_firings'][0]['paused_at'] = time.time() - 120.0
        self.engine.command(run_id, 'resume')
        after_ws = read_workspace(self.store, self.engine.timeline_runtime, run_id, {})
        self.assertGreaterEqual(after_ws['hook_firings'][0]['expires_at'], before_exp + 115.0)
        self.assertNotIn('paused_at', after_ws['hook_firings'][0])


if __name__ == '__main__':
    unittest.main()
