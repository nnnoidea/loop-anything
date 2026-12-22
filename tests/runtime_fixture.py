"""Internal runtime fixtures for scoped execution tests."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import RunTools, acquire
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import engine
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict
from loop_anything.runtime.store import Store


def runtime_run(store, arguments):
    run = store.create(acquire=True, **arguments)
    return {'run_id': run['id'], 'token': run['agent_sessions'][0]['token'],
            'entry_task_id': run['loop_definition']['seed']['id']}


def runtime_acquire(store, arguments):
    return acquire(store, **arguments)


def update_work(store, run_id, change, revision=None):
    """User semantic edits now use the independent Timeline, not Run settings."""
    run = store.get(run_id)
    return PlatformTools(store).call('manage_timeline', {
        'action': 'update',
        'timeline_id': run['timeline_id'],
        'revision': run['timeline']['revision'] if revision is None else revision,
        'change': change})


@contextmanager
def client_work(url, refs=()):
    """A previously discovered platform for tests of payloads, not routing itself."""
    from loop_anything.runtime.tool_client import module
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOOP_ANYTHING_SPACES=folder + '/spaces.json'):
        routing = module('routing')
        work = routing.bind_context({'platform_url': url, 'workspace_id': 'test-workspace'})
        ledger = routing.Ledger()
        try:
            with ledger.db:
                ledger.remember(work, refs)
        finally:
            ledger.close()
        with patch.dict(os.environ, LOOP_ANYTHING_WORK=work):
            yield work


def seeded_draft(tools, arguments):
    """Explicit ordinary entry for tests of ports, routing and standalone execution."""
    result = tools.call('edit_loop', dict(action='create', **arguments))
    draft = tools._draft(result['draft_id'])
    bp = draft['loop_definition']
    bp.update(entry='initialize', seed={'id': 'initialize', 'node': 'initialize', 'inputs': {}, 'outputs': {}})
    bp['nodes']['initialize'] = {'instructions': 'Read current progress and arrange the specified work.', 'inputs': {}, 'outputs': {}}
    impl = {'initialize': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}}
    return tools._summary(tools.store.save_draft(bp, impl, draft['id'], draft['revision']), authoring=True)


def node(inputs=None, outputs=None, **extra):
    return dict(instructions='Read declared inputs; commit every declared record.',
                inputs=inputs or {}, outputs={k: {'record_type': v} for k, v in (outputs or {}).items()}, **extra)


def task_spec(id, node_id, inputs=None, outputs=None, **extra):
    return dict(id=id, node=node_id, inputs=inputs or {},
                outputs={k: {'id': v} for k, v in (outputs or {}).items()}, **extra)


class RuntimeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.engine = engine.Engine(self.store)
        self.bp = {'schema_version': 2, 'id': 'neutral', 'version': '1', 'entry': 'init',
                   'handbook': {'instructions': 'Initialize objective, plan tasks, commit typed records.'},
                   'records': {'text': {'type': 'string'}, 'flag': {'type': 'boolean'}},
                   'nodes': {'init': node(outputs={'a': 'text', 'b': 'text'},
                                          plan_nodes=['join', 'produce', 'wait']),
                             'join': node({'a': {'type': 'string'}, 'b': {'type': 'string'}}, {'ok': 'flag'}),
                             'produce': node({'source': {'type': 'string'}}, {'text': 'text'}),
                             'wait': node(outputs={'text': 'text'})},
                   'seed': task_spec('init', 'init', outputs={'a': 'a', 'b': 'b'}), 'rules': []}
        self.implementations = {n: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for n in self.bp['nodes']}
        self.implementations['wait'] = {'options': {'default': {'kind': 'event', 'event': 'signal'}}, 'default': 'default'}

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def start(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        self.id = self.store.create(key, 'Neutral')['id']
        self.engine.tick(self.id)
        first = self.read()['executions'][0]
        RunTools(self.store, self.id, first['token']).call('read_task', {'task_id': first['task_id']})
        return first

    def read(self):
        return self.store.get(self.id)

    def task(self, task_id):
        run = self.read()
        owner = next((o for o in run['agent_sessions'] if o.get('task_id') == task_id), run['agent_sessions'][0])
        tools = RunTools(self.store, self.id, owner['token'])
        info = tools.call('read_task', {'task_id': task_id})
        return dict(task_id=task_id, id=info['task'].get('execution_id'), token=tools.token,
                    inputs=info['inputs'], sources=info['sources'], settings_revision=run['settings']['revision'])

    def submit(self, e, envelope):
        if 'settings' in envelope:
            envelope['settings'].setdefault('completion_rule', {'op': 'and', 'args': [{'op': 'ge', 'args': [{'path': ['completed', 'join']}, 1]}, {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}]})
        tools = RunTools(self.store, self.id, e['token'])
        owner = next((o for o in self.read()['agent_sessions'] if o['token'] == tools.token), None)
        if owner is None:
            raise Conflict('Agent execution has already finished')
        tools.call('read_task', {'task_id': e['task_id']})
        tools.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': e['task_id'], 'envelope': envelope})
        if not tools.call('read_run', {'view': 'next'})['has_tasks']:
            tools.call('finish', {})
        return self.read()

    def initialize(self, plans=None):
        e = self.start()
        self.submit(e, {'settings': {'objective': 'Complete bounded tasks'},
                        'outputs': {'a': 'A', 'b': 'B'}, 'tasks': plans or []})
        self.engine.tick(self.id)

    def join(self, **kw):
        return task_spec('join', 'join', {'a': {'record': 'a'}, 'b': {'record': 'b'}}, {'ok': 'done'}, **kw)


class WorkContextFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'test.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.tools = PlatformTools(self.store)
        self.session = self.tools.call('work_session', {
            'action': 'register',
            'native_session': {'provider': 'custom', 'id': 'test-native', 'cwd': str(self.root)},
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'print("unused")'],
                               'resume_command': [sys.executable, '-c', 'print("resumed")', '{{session_id}}', '{{prompt}}']},
            'process_id': os.getpid()})
        draft = self.tools.call('edit_loop', {'action': 'create', 'name': 'Continue work'})
        for name, args in [('set_loop', {'handbook': 'Continue objective using existing evidence.'}),
                           ('put_node', {'node_id': 'work', 'instructions': 'Wait', 'outputs': [{'name': 'value', 'type': 'string'}]}),
                           ('set_implementation', {'node_id': 'work', 'kind': 'event', 'event': 'result'})]:
            draft = self.tools.call('edit_loop', dict(action=name, draft_id=draft['draft_id'], revision=draft['revision'], **args))
        self.key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']})['key']

    def start(self, **kwargs):
        args = dict(self.session, key=self.key, title='work', request_id='start', objective='Finish the work', constraints='Local only', **kwargs)
        return self.tools.call('start_run', args)

    def initialize(self, receipt):
        self.tools.call('control_run', {'action': 'submit_request', 'request_id': 'arrange-' + receipt['run_id'], 'run_id': receipt['run_id'],
                                        'operation': 'edit_tasks', 'arguments': {'changes': [{'tool': 'add_task', 'arguments':
                                                                                              {'key': 'work', 'node_id': 'work', 'inputs': {}}}]}})


def agent_task_spec(id, node_name, inputs=None, **kw):
    return dict(id=id, node=node_name, inputs=inputs or {}, outputs={'result': {'id': id + '.result'}}, **kw)


def agent_loop_definition():
    text = {'type': 'string'}

    def _node(inputs=None, init=False):
        return {'instructions': 'Read the task and obey user authorization.', 'inputs': inputs or {},
                'outputs': {'result': {'record_type': 'text'}},
                'skills': [{'name': 'method', 'content': 'Use the declared evidence.'}],
                'plan_nodes': ['script', 'reason', 'finish', 'wait']}

    bp = {'schema_version': 2, 'id': 'operator-tests', 'version': '1', 'entry': 'init',
          'handbook': {'instructions': 'Read next_tasks; handle all tasks before finish.'},
          'records': {'text': text},
          'nodes': {'init': _node(init=True), 'script': _node(), 'reason': _node(),
                    'finish': _node({'value': text}), 'wait': _node()},
          'seed': agent_task_spec('init', 'init'), 'plans': {}}
    cmd = ("import json,sys; r=json.load(sys.stdin); assert not r['parameters'].get('fail'), 'fixture failure'; "
           "print(json.dumps({'event':'completed','envelope':{'outputs': {'result':'script-result'}}}))")
    implementations = {k: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for k in bp['nodes']}
    implementations['script'] = {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', cmd]}}, 'default': 'default'}
    implementations['wait'] = {'options': {'default': {'kind': 'event', 'event': 'signal'}}, 'default': 'default'}
    return bp, implementations


def enable_fallback(bp, implementations, config=None):
    bp['nodes']['fallback'] = {'instructions': 'Handle current issues with the Run tools, then complete this task.',
                               'inputs': {}, 'outputs': {},
                               'skills': [{'name': 'recovery', 'content': 'Inspect the actual failure.'}]}
    bp['fallback_node'] = 'fallback'
    implementations['fallback'] = config if config is not None else {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}
