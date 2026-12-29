"""Core Engine scheduling, plans, transition calculation, execution guards, selection, and runtime smoke."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from loop_anything.interfaces.agent_tasks import RunTools, acquire, edit_tasks, release_in_run, task_list
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install, load_installed, make_archive, smoke
from loop_anything.packaging.runtime_smoke import runtime_smoke
from loop_anything.runtime import engine
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.native_sessions import confirm_stopped
from loop_anything.runtime.store import Store
from loop_anything.runtime.timeline_plan import add_task, build_plan
from loop_anything.runtime.transitions import CHECK_ERROR_BACKOFF_SECONDS, decide_transition, transition_effects
from tests.runtime_fixture import (
    RuntimeFixture,
    agent_loop_definition,
    agent_task_spec,
    node,
    seeded_draft,
    task_spec,
    update_work,
)


def _portable_document():
    bp = {
        'schema_version': 2, 'id': 'portable', 'version': '1', 'name': 'Portable loop', 'entry': 'initialize',
        'handbook': {'instructions': 'Initialize intent, write result, finish after result.'},
        'records': {'text': {'type': 'string'}, 'flag': {'type': 'boolean'}},
        'nodes': {
            'initialize': {'instructions': 'Initialize', 'plan_nodes': ['finish'],
                           'inputs': {}, 'outputs': {'result': {'record_type': 'text'}}},
            'finish': {'instructions': 'Finish',
                       'inputs': {'value': {'type': 'string'}}, 'outputs': {'done': {'record_type': 'flag'}}},
        },
        'seed': {'id': 'first', 'node': 'initialize', 'inputs': {}, 'outputs': {'result': {'id': 'result'}}},
        'plans': {},
    }
    return {
        'loop_definition': bp,
        'implementations': {
            n: {'options': {'default': {'kind': 'command', 'command': ['python3', 'scripts/handler.py', n]}}, 'default': 'default'}
            for n in bp['nodes']
        },
    }


def _plan_definition():
    text = {'type': 'string'}

    def _pnode(inputs, outputs, **extra):
        return dict(instructions='Process declared inputs.', inputs=inputs,
                    outputs={p: {'record_type': 'text'} for p in outputs}, **extra)

    bp = dict(
        schema_version=2, id='batch-test', version='1', entry='init',
        handbook={'instructions': 'Build a round, reuse data if present.'}, records={'text': text},
        nodes={
            'init': _pnode({}, ['data'], plan_nodes=['prepare', 'train', 'judge']),
            'prepare': _pnode({}, ['data']),
            'train': _pnode({'data': text, 'experiment': text}, ['result']),
            'judge': _pnode({'results': {'type': 'array', 'items': text}}, ['summary']),
        },
        seed={'id': 'init', 'node': 'init', 'inputs': {}, 'outputs': {'data': {'id': 'cached'}}},
        plans={'round': {
            'parameters': {'type': 'object', 'required': ['experiments'],
                           'properties': {'experiments': {'type': 'array', 'items': text}}},
            'steps': {
                'prepare': {'node': 'prepare', 'inputs': {}},
                'train': {'node': 'train', 'each': 'experiments', 'after': ['prepare'],
                          'inputs': {'data': {'from': 'prepare', 'port': 'data'},
                                     'experiment': {'literal': {'$': 'item'}}}},
                'judge': {'node': 'judge', 'inputs': {'results': {'from': 'train', 'port': 'result', 'collect': True}}},
            },
        }},
    )
    script = (
        "import json,sys; r=json.load(sys.stdin); "
        "print(json.dumps({'event':'completed','envelope':{'outputs': {'data': 'fresh'}}} "
        "if r['timeline']['tasks'][r['task_id']]['spec']['node']=='prepare' "
        "else {'event':'completed','envelope':{'outputs': {'result': r['inputs']['data']+':'+r['inputs']['experiment']}}}))"
    )
    implementations = {n: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for n in bp['nodes']}
    for n in ('prepare', 'train'):
        implementations[n] = {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', script]}}, 'default': 'default'}
    return bp, implementations


class EngineRuntimeTests(RuntimeFixture):
    def test_atomic_commit_rollbacks_and_pinned_record_revisions(self):
        e = self.start()
        for bad_outputs in ({'a': 'A'}, {'b': 3}):
            with self.assertRaises(Invalid):
                self.submit(e, {'settings': {'objective': 'x'}, 'outputs': bad_outputs})
        self.assertEqual({}, self.read()['records'])
        self.assertEqual(self.read()['tasks']['init']['status'], 'decision')

        # Cycle and double-writer / undeclared node batches roll back cleanly
        with self.assertRaises(Invalid):
            self.submit(e, {'settings': {'objective': 'Cycle'}, 'outputs': {'a': 'A', 'b': 'B'},
                            'tasks': [task_spec('x', 'produce', {'source': {'record': 'y'}}, {'text': 'x'}),
                                      task_spec('y', 'produce', {'source': {'record': 'x'}}, {'text': 'y'})]})
        with self.assertRaises(Conflict):
            self.submit(e, {'settings': {'objective': 'x'}, 'outputs': {'a': 'A', 'b': 'B'},
                            'tasks': [task_spec('bad', 'produce', {'source': {'literal': 'x'}}, {'text': 'a'})]})
        with self.assertRaises(Invalid):
            self.submit(e, {'settings': {'objective': 'x'}, 'outputs': {'a': 'A', 'b': 'B'},
                            'tasks': [task_spec('bad', 'undeclared', outputs={'a': 'x', 'b': 'y'})]})
        self.assertEqual({}, self.read()['records'])

        # Pinned revision 1 survives when a planned producer writes revision 2
        planned = task_spec('update', 'produce', {'source': {'record': 'a'}}, {'text': 'a'})
        planned['outputs']['text']['expected_revision'] = 1
        pinned = self.join()
        pinned['inputs']['a']['revision'] = 1
        self.submit(e, {'settings': {'objective': 'x'}, 'outputs': {'a': 'A', 'b': 'B'}, 'tasks': [planned, pinned]})
        self.engine.tick(self.id)

        update = self.task('update')
        self.assertEqual(e['id'], update['sources']['source']['execution'])
        self.submit(update, {'outputs': {'text': 'A2'}})
        self.engine.tick(self.id)
        self.assertEqual(['A', 'A2'], [v['value'] for v in self.read()['records']['a']])

        join = self.task('join')
        self.assertEqual('A', join['inputs']['a'])
        self.assertEqual(1, join['sources']['a']['revision'])
        self.submit(join, {'outputs': {'ok': True}})
        self.engine.tick(self.id)
        self.assertEqual('completed', self.read()['status'])
        with self.assertRaises(Conflict):
            self.submit(join, {'outputs': {'ok': True}})

    def test_dependency_gaps_distinguish_missing_from_pending_and_enter_attention_once(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                consumer = task_spec('consumer', 'produce', {'source': {'record': 'a', 'revision': 2}}, {'text': 'read-v2'})
                producer = task_spec('writer', 'wait', outputs={'text': 'a'})
                producer['outputs']['text']['expected_revision'] = 1
                self.initialize([consumer] + ([producer] if pending else []))
                gaps = [d for d in self.read()['diagnostics'] if d['kind'] == 'dependency_gap']
                self.assertEqual(not pending, bool(gaps))
                if gaps:
                    self.assertEqual(2, gaps[0]['revision'])
                    run = self.read()
                    run['diagnostics'] = []
                    before = copy.deepcopy(run)
                    view = task_list(run, self.engine.timeline_runtime)
                    self.assertTrue(any(item.get('task_id') == 'consumer' and item['reason']['kind'] == 'dependency_gap'
                                        for item in view['items'] if item['kind'] == 'unexpected'))
                    self.assertEqual(run, before)
                    for _ in range(3):
                        self.engine.tick(self.id)
                    self.assertEqual(1, len(self.read()['executions']))
                    self.assertEqual('dependency_gap', self.read()['diagnostics'][0]['kind'])

    def test_hooks_gates_notifications_and_non_replanning_timeline_updates(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        self.id = self.store.create(key, 'Gated')['id']
        hooks = [
            {'id': 'gate', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'join'}},
            {'id': 'notice', 'action': 'notify', 'route': 'workspace', 'phase': 'before', 'frequency': 'always', 'target': {'node': 'join'}},
            {'id': 'unconfigured', 'action': 'notify', 'route': 'user', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'join'}},
        ]
        self.engine.change_settings(self.id, 1, {'hooks': hooks})
        self.engine.tick(self.id)
        init_exec = self.read()['executions'][0]

        # Updating timeline constraints while init is active does not recreate initializer
        update_work(self.store, self.id, {'constraints': 'New initial instructions'})
        self.engine.tick(self.id)
        self.assertEqual(init_exec['id'], self.read()['executions'][-1]['id'])

        self.submit(init_exec, {'settings': {'objective': 'x'}, 'outputs': {'a': 'A', 'b': 'B'}, 'tasks': [self.join()]})
        for _ in range(2):
            self.engine.tick(self.id)
        self.assertEqual('held', self.read()['tasks']['join']['status'])
        self.assertEqual(1, len(self.read()['executions']))
        for f in list(self.engine.futures):
            f.result()
        statuses = {n['id']: n['status'] for n in self.read()['notifications']}
        self.assertEqual(statuses['notice:join'], 'delivered')
        self.assertEqual(statuses['unconfigured:join'], 'waiting_configuration')

        self.engine.command(self.id, 'release_gate', hook_firing='gate:join')
        self.engine.tick(self.id)
        self.assertEqual('decision', self.read()['tasks']['join']['status'])

        # Active task owner can read updated timeline revision and submit without becoming stale
        e = self.task('join')
        update_work(self.store, self.id, {'constraints': 'Updated constraints'})
        self.assertEqual(4, RunTools(self.store, self.id, e['token']).call('read_timeline', {})['timeline']['revision'])
        self.submit(e, {'outputs': {'ok': True}})
        self.assertTrue(self.read()['records']['done'][-1]['value'])

    def test_event_correlation_and_restart_token_persistence(self):
        self.initialize([
            task_spec('wait', 'wait', outputs={'text': 'signal'}, parameters={'event_key': 'wanted'}),
            task_spec('consume', 'produce', {'source': {'record': 'signal'}}, {'text': 'copy'}),
            self.join(),
        ])
        self.assertEqual([], self.read()['diagnostics'])
        self.engine.event(self.id, 'other', 'signal', {'text': 'wrong'}, key='other')
        self.engine.tick(self.id)
        self.assertNotIn('signal', self.read()['records'])

        self.engine.event(self.id, 'right', 'signal', {'text': 'right'}, key='wanted')
        self.engine.tick(self.id)
        self.engine.tick(self.id)
        self.assertEqual('right', self.read()['executions'][-1]['inputs']['source'])
        self.engine.event(self.id, 'right', 'signal', {'text': 'right'}, key='wanted')
        with self.assertRaises(Conflict):
            self.engine.event(self.id, 'right', 'signal', {'text': 'different'}, key='wanted')

        e = next(x for x in self.read()['executions'] if x['task_id'] == 'join')
        self.engine.close()
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.engine = engine.Engine(self.store)
        self.engine.recover()
        self.assertEqual(e['token'], next(x['token'] for x in self.read()['executions'] if x['id'] == e['id']))
        self.engine.command(self.id, 'terminate')
        with self.assertRaises(Conflict):
            self.submit(e, {'outputs': {'ok': True}})


class PlanSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'test.db')
        self.engine = Engine(self.store)
        self.bp, self.implementations = _plan_definition()

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def start(self):
        key = self.store.publish(self.bp, self.implementations)['key']
        self.run_id = self.store.create(key, 'Test')['id']
        self.engine.tick(self.run_id)
        self.e = self.store.get(self.run_id)['executions'][0]
        self.tools = RunTools(self.store, self.run_id, self.e['token'])

    def complete(self, task_id, outputs, settings=None):
        original = self.tools
        run = self.store.get(self.run_id)
        owner = next((o for o in run['agent_sessions'] if o.get('task_id') == task_id), None)
        worker = RunTools(self.store, self.run_id, owner['token']) if owner else original
        envelope = {'outputs': outputs}
        if settings is not None:
            envelope['settings'] = dict(settings, completion_rule={
                'op': 'and', 'args': [{'op': 'ge', 'args': [{'path': ['completed', 'judge']}, 1]},
                                      {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}]})
        result = worker.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': task_id, 'envelope': envelope})
        if worker.token != original.token:
            worker.call('finish', {})
        return result

    def until_judge(self, count=1):
        for _ in range(150):
            self.engine.tick(self.run_id)
            r = self.store.get(self.run_id)
            self.assertFalse(any(w['status'] == 'fault' for w in r['tasks'].values()), r['executions'])
            found = [w for w in r['tasks'].values() if w['spec']['node'] == 'judge' and w['status'] in ('ready', 'decision')]
            if len(found) >= count:
                return r, [self.tools.call('read_task', {'task_id': w['id']}) for w in found]
            time.sleep(.005)
        self.fail('Judge did not become ready')

    def test_plan_builder_isolation_validation_and_parameter_overrides(self):
        first = build_plan(self.bp, 'round', 'one', {'experiments': ['a', 'b']})
        second = build_plan(self.bp, 'round', 'two', {'experiments': ['c']})
        self.assertEqual(2, len(first[-1]['inputs']['results']['records']))
        self.assertEqual(1, len(second[-1]['inputs']['results']['records']))
        self.assertFalse(set(first[-1]['inputs']['results']['records']) & set(second[-1]['inputs']['results']['records']))

        with self.assertRaises(Invalid):
            build_plan(self.bp, 'round', 'empty', {'experiments': []})
        for overrides in ({'train': {'when': 'maybe'}},
                          {'train': {'inputs': {'data': {'from': 'prepare', 'port': 'data', 'path': 'hidden'}}}}):
            with self.assertRaises(Invalid):
                build_plan(self.bp, 'round', 'bad', {'experiments': ['a']}, overrides)

        self.bp['plans']['round']['steps']['train']['parameters'] = {'batch': {'$': 'values.absent'}, 'rate': .1}
        tasks = build_plan(self.bp, 'round', 'override', {'experiments': ['a']}, {'train': {'parameters': {'batch': 8}}})
        self.assertEqual(next(t for t in tasks if t['node'] == 'train')['parameters'], {'batch': 8, 'rate': .1})

        self.bp['plans']['round']['steps']['train']['parameters'] = {'$': 'values.options'}
        with self.assertRaises(Invalid):
            build_plan(self.bp, 'round', 'bad-object', {'experiments': ['a'], 'options': 4})

        self.bp['plans']['round']['steps']['train'].pop('parameters')
        self.bp['plans']['round']['steps']['train']['each'] = 'experiments.9'
        with self.assertRaises(Invalid):
            build_plan(self.bp, 'round', 'bad-each', {'experiments': ['x']})

        self.bp['plans']['round']['steps']['train']['each'] = 'experiments'
        self.bp['plans']['round']['steps']['prepare']['after'] = ['judge']
        with self.assertRaises(Invalid):
            build_plan(self.bp, 'round', 'cycle', {'experiments': ['a']})

    def test_skip_reuse_default_execution_and_completion_barrier(self):
        self.bp['nodes']['init']['plan_nodes'] = []  # Plan tools are not restricted to wakeup node plan_nodes
        self.start()
        # Omitted input source requires explicit reuse; changed batch key is rejected
        bad = self.tools.respond('edit_tasks', {'action': 'build_plan', 'name': 'round', 'key': 'missing',
                                                'values': {'experiments': ['a']}, 'steps': {'prepare': {'skip': True}}})
        self.assertFalse(bad['ok'])
        self.assertIn('bind an existing record', bad['error']['message'])

        args = {'name': 'round', 'key': 'first', 'values': {'experiments': ['a', 'b']},
                'steps': {'prepare': {'skip': True}, 'train': {'inputs': {'data': {'record': 'cached', 'revision': 1}}}}}
        self.tools.call('edit_tasks', dict(action='build_plan', **args))
        self.tools.call('edit_tasks', dict(action='build_plan', **args))  # Idempotent
        self.assertFalse(self.tools.respond('edit_tasks', dict(args, action='build_plan', values={'experiments': ['c']}))['ok'])

        # Also build a default round that executes prepare
        self.tools.call('edit_tasks', {'action': 'build_plan', 'name': 'round', 'key': 'default', 'values': {'experiments': ['x']}})
        self.complete('init', {'data': 'cached-data'}, {'objective': 'Test'})
        update_work(self.store, self.run_id, {'constraints': 'New intent'})

        run, judges = self.until_judge(count=2)
        by_id = {j['task']['id']: j['inputs']['results'] for j in judges}
        self.assertEqual(len(by_id), 2)
        self.assertIn(['cached-data:a', 'cached-data:b'], by_id.values())
        self.assertIn(['fresh:x'], by_id.values())
        for jid in by_id:
            self.complete(jid, {'summary': 'done'})
        self.tools.call('finish', {})
        self.engine.tick(self.run_id)
        self.assertEqual('completed', self.store.get(self.run_id)['status'])

    def test_aggregate_waits_for_all_inputs_and_empty_run_stays_running(self):
        self.implementations['train'] = {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}
        self.start()
        self.complete('init', {'data': 'cached-data'}, {'objective': 'Test'})
        self.engine.tick(self.run_id)
        self.assertEqual('running', self.store.get(self.run_id)['status'])

        self.tools.call('edit_tasks', {
            'action': 'build_plan', 'name': 'round', 'key': 'join', 'values': {'experiments': ['a', 'b']},
            'steps': {'prepare': {'skip': True}, 'train': {'inputs': {'data': {'record': 'cached'}}}}})
        self.engine.tick(self.run_id)
        run = self.store.get(self.run_id)
        train_ids = [w['id'] for w in run['tasks'].values() if w['spec']['node'] == 'train']
        judge_id = next(w['id'] for w in run['tasks'].values() if w['spec']['node'] == 'judge')
        self.assertTrue(self.tools.call('read_task', {'task_id': judge_id})['missing'])
        for index, task_id in enumerate(train_ids):
            self.complete(task_id, {'result': str(index)})
            info = self.tools.call('read_task', {'task_id': judge_id})
            self.assertEqual(index == 0, bool(info['missing']))
        self.assertEqual(['0', '1'], info['inputs']['results'])

    def test_conditional_omission_composed_preview_and_budget_rollback(self):
        self.bp['plans']['round']['steps']['prepare']['when'] = {'path': 'values.fresh'}
        self.bp['plans']['round']['steps']['train']['parameters'] = {'$': 'values.options'}
        self.bp['limits'] = {'max_tasks': 8}
        self.start()
        platform = PlatformTools(self.store)
        auth = {'run_id': self.run_id, 'token': self.e['token']}
        before = self.store.get(self.run_id)

        # Non-boolean condition values and missing reuse are rejected without partial writes
        for bad_val in (None, 'false', 0):
            resp = self.tools.respond('edit_tasks', {
                'action': 'build_plan', 'name': 'round', 'key': 'bad',
                'values': {'experiments': ['a'], 'fresh': bad_val, 'options': {}},
                'steps': {'train': {'inputs': {'data': {'record': 'cached'}}}}})
            self.assertFalse(resp['ok'])
        self.assertEqual(self.store.get(self.run_id), before)

        changes = [{'tool': 'build_plan', 'arguments': {
            'name': 'round', 'key': 'composed',
            'values': {'experiments': ['a', 'b'], 'fresh': False, 'options': {'batch': 4, 'rate': .1}},
            'steps': {'train': {'implementation': 'default', 'parameters': {'batch': 8},
                                'inputs': {'data': {'record': 'cached'}}}}}}]
        preview = platform.call('edit_tasks', dict(auth, changes=changes, preview=True))
        self.assertEqual(self.store.get(self.run_id), before)
        self.assertEqual(preview['omitted'][0]['step'], 'prepare')
        tasks = [c['after']['spec'] for c in preview['changes']]
        trained = [t for t in tasks if t['node'] == 'train']
        judge = next(t for t in tasks if t['node'] == 'judge')
        self.assertTrue(all(t['parameters'] == {'batch': 8, 'rate': .1} for t in trained))

        changes.append({'tool': 'add_task', 'arguments': {
            'key': 'followup', 'node_id': 'judge',
            'inputs': {'results': {'records': [judge['outputs']['summary']['id']]}}, 'after': [judge['id']]}})
        committed = platform.call('edit_tasks', dict(auth, changes=changes, preview=False))
        self.assertTrue(committed['applied'])
        after = self.store.get(self.run_id)
        self.assertEqual(len(after['tasks']), 5)
        self.assertFalse(any(t['status'] == 'skipped' for t in after['tasks'].values()))

        # Budget failure and expired token roll back cleanly
        over_budget = [{'tool': 'build_plan', 'arguments': {
            'name': 'round', 'key': 'over', 'values': {'experiments': ['a', 'b', 'c'], 'fresh': True, 'options': {}}}}]
        with self.assertRaises(Invalid):
            edit_tasks(self.store, self.run_id, over_budget, token=self.e['token'])
        self.assertEqual(after, self.store.get(self.run_id))
        with self.assertRaises(Conflict):
            platform.call('edit_tasks', dict(auth, token='expired', changes=changes))


class TransitionCalculationTests(unittest.TestCase):
    def calculate(self, lifecycle, state, event, *, kind='external', external_id='job-1',
                  context=None, parameters=None, issue=None, report_extra=None,
                  check_errors=0, check_error_backoff=()):
        context = context or {'inputs': {}, 'parameters': {}, 'settings': {}, 'detail': {},
                              'outputs': {}, 'attempt': 1, 'task_revision': 1}
        parameters = parameters or {'batch': 4}
        report = {'event': event, 'report_id': 'report-1', 'detail': context['detail'], **(report_extra or {})}
        before = copy.deepcopy((lifecycle, context, parameters, report))
        decision = decide_transition(lifecycle, state, event, context, parameters)
        effects = transition_effects(
            decision, report, kind, external_id, 60, 1000, issue=issue,
            check_errors=check_errors, check_error_backoff=check_error_backoff,
        )
        self.assertEqual((lifecycle, context, parameters, report), before)
        return decision, effects

    def test_pure_transition_effects_retry_handoff_and_error_handling(self):
        for event, state in [('submitted', 'submitting'), ('progress', 'waiting'), ('check_error', 'waiting')]:
            _, effects = self.calculate(template('external'), state, event)
            self.assertTrue(effects['accepted'])
            self.assertEqual(effects['execution']['wake_at'], 1060)
            self.assertEqual(effects['task']['status'], 'waiting')
            if event == 'check_error':
                self.assertIn('observation_error', effects['execution'])
                self.assertEqual(effects['execution']['check_error_count'], 1)
                self.assertEqual(effects['remove_execution'], ['last_check_error'])
            else:
                self.assertEqual(effects['remove_execution'], ['observation_error', 'check_error_count', 'last_check_error'])

        # Bounded check_error backoff retries before latching observation_error
        self.assertEqual(CHECK_ERROR_BACKOFF_SECONDS, (15, 30, 60, 120, 300))
        for idx, expected_backoff in enumerate(CHECK_ERROR_BACKOFF_SECONDS):
            _, transient = self.calculate(
                template('external'), 'waiting', 'check_error',
                context={'inputs': {}, 'parameters': {}, 'settings': {}, 'detail': {'message': f'blip-{idx}'},
                         'outputs': {}, 'attempt': 1, 'task_revision': 1},
                check_errors=idx, check_error_backoff=CHECK_ERROR_BACKOFF_SECONDS,
            )
            self.assertTrue(transient['accepted'])
            self.assertNotIn('observation_error', transient['execution'])
            self.assertEqual(transient['execution']['check_error_count'], idx + 1)
            self.assertEqual(transient['execution']['last_check_error'], f'blip-{idx}')
            self.assertEqual(transient['execution']['poll_after'], 60)
            self.assertEqual(transient['execution']['wake_at'], 1000 + expected_backoff)
            self.assertEqual(transient['execution']['status'], 'waiting')
            self.assertEqual(transient['task']['status'], 'waiting')
            self.assertEqual(transient['remove_execution'], [])

        # Retry-After (report['poll_after']) extends wake_at without clobbering normal poll_after
        _, retry_after = self.calculate(
            template('external'), 'waiting', 'check_error',
            report_extra={'poll_after': 120},
            check_errors=0, check_error_backoff=CHECK_ERROR_BACKOFF_SECONDS,
        )
        self.assertEqual(retry_after['execution']['wake_at'], 1120)
        self.assertEqual(retry_after['execution']['poll_after'], 60)
        _, short_retry_after = self.calculate(
            template('external'), 'waiting', 'check_error',
            report_extra={'poll_after': 5},
            check_errors=0, check_error_backoff=CHECK_ERROR_BACKOFF_SECONDS,
        )
        self.assertEqual(short_retry_after['execution']['wake_at'], 1015)
        self.assertEqual(short_retry_after['execution']['poll_after'], 60)

        # 6th consecutive check_error latches observation_error and removes transient last_check_error
        _, latched = self.calculate(
            template('external'), 'waiting', 'check_error',
            context={'inputs': {}, 'parameters': {}, 'settings': {}, 'detail': {'message': 'still down'},
                     'outputs': {}, 'attempt': 1, 'task_revision': 1},
            check_errors=len(CHECK_ERROR_BACKOFF_SECONDS),
            check_error_backoff=CHECK_ERROR_BACKOFF_SECONDS,
        )
        self.assertEqual(latched['execution']['check_error_count'], 6)
        self.assertEqual(latched['execution']['observation_error'], 'still down')
        self.assertNotIn('last_check_error', latched['execution'])
        self.assertEqual(latched['remove_execution'], ['last_check_error'])
        self.assertEqual(latched['execution']['wake_at'], 1060)

        # Explicit check_error -> agent latches observation_error immediately even with backoff enabled
        agent_matrix = template('external')
        next(r for r in agent_matrix['transitions'] if r['event'] == 'check_error')['to'] = 'agent'
        _, check_agent = self.calculate(
            agent_matrix, 'waiting', 'check_error',
            check_errors=0, check_error_backoff=CHECK_ERROR_BACKOFF_SECONDS,
        )
        self.assertTrue(check_agent['accepted'])
        self.assertEqual(check_agent['execution']['lifecycle_state'], 'agent')
        self.assertEqual(check_agent['execution']['status'], 'fault')
        self.assertEqual(check_agent['task']['status'], 'fault')
        self.assertIn('observation_error', check_agent['execution'])
        self.assertEqual(check_agent['remove_execution'], ['last_check_error'])

        _, done = self.calculate(template('command'), 'executing', 'completed', kind='command', external_id=None)
        self.assertTrue(done['complete'])
        self.assertEqual(done['task'], {})
        self.assertEqual(done['remove_execution'], ['observation_error', 'check_error_count', 'last_check_error'])

        matrix = {'initial': 'waiting', 'transitions': [
            {'from': 'waiting', 'event': 'failed', 'to': 'retry',
             'when': {'op': 'le', 'args': [{'path': 'attempt'}, 2]}, 'parameters': {'batch': {'$': 'detail.batch'}},
             'notify': [{'message': 'Attempt {attempt} failed'}]},
            {'from': 'waiting', 'event': 'failed', 'to': 'agent',
             'when': {'op': 'ge', 'args': [{'path': 'attempt'}, 3]}}]}
        decision, retry = self.calculate(matrix, 'waiting', 'failed', context={'attempt': 1, 'detail': {'batch': 2}})
        self.assertEqual(decision['notices'], [{'message': 'Attempt 1 failed'}])
        self.assertEqual(retry['execution']['retry'], {'status': 'pending', 'report_id': 'report-1', 'parameters': {'batch': 2}})
        self.assertEqual(retry['task']['status'], 'retrying')

        _, handoff = self.calculate(matrix, 'waiting', 'failed', context={'attempt': 3, 'detail': {}})
        self.assertEqual(handoff['execution']['lifecycle_state'], 'agent')
        self.assertEqual(handoff['task']['status'], 'fault')

        row = {'from': 'review', 'event': 'reply', 'to': 'approved'}
        for rows, msg in [([], 'Uncovered'), ([row, row], 'Ambiguous'),
                          ([dict(row, when={'path': 'absent'})], 'Invalid transition condition'),
                          ([dict(row, when={'op': 'eq', 'args': [1, 2]})], 'No matching')]:
            dec, eff = self.calculate({'transitions': rows}, 'review', 'reply', kind='event', external_id=None)
            self.assertIn(msg, dec['issue'])
            self.assertFalse(eff['accepted'])
            self.assertEqual(eff['task']['status'], 'fault')

        bad_notify = {'transitions': [{'from': 'waiting', 'event': 'failed', 'to': 'retry', 'notify': [{'message': {'$': 'missing'}}]}]}
        dec, eff = self.calculate(bad_notify, 'waiting', 'failed', issue='Invalid retry parameters: batch')
        self.assertIn('Invalid notification parameters', dec['notice_issue'])
        self.assertEqual(eff['execution']['error'], 'Invalid retry parameters: batch')


class ExecutionGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'run.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        bp, impl = agent_loop_definition()
        bp['global_agent_node'] = 'finish'
        key = self.store.publish(bp, impl)['key']
        run = self.store.create(key, 'Concurrent decisions', acquire=True)
        self.ident = run['id']
        self.platform = PlatformTools(self.store)
        root = RunTools(self.store, self.ident, run['agent_sessions'][0]['token'])
        root.call('read_task', {'task_id': 'init'})
        root.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': 'init', 'envelope': {
            'settings': {'objective': 'Concurrent decisions'}, 'outputs': {'result': 'start'},
            'tasks': [agent_task_spec('a', 'reason'), agent_task_spec('b', 'reason'), agent_task_spec('pending', 'reason', after=['a'])]}})
        root.call('finish', {})
        self.engine.tick(self.ident)
        self.a = RunTools(self.store, self.ident, next(o['token'] for o in self.store.get(self.ident)['agent_sessions'] if o.get('task_id') == 'a'))

    def global_agent(self):
        return RunTools(self.store, self.ident, acquire(self.store, self.ident)['token'])

    def test_concurrent_decisions_read_purity_and_idempotent_writes(self):
        caller = self.global_agent()
        acquire(self.store, self.ident, 'init')
        with self.assertRaises(Conflict):
            acquire(self.store, self.ident, 'a')

        # Reads are pure and client reads do not grant write authority
        before = self.store.get(self.ident)
        for name, args in [('read_task', {'task_id': 'pending'}), ('read_run', {}), ('read_timeline', {}), ('read_run', {'view': 'next'})]:
            view = caller.call(name, args)
            self.assertNotIn('basis', view)
        self.assertEqual(before, self.store.get(self.ident))
        with self.assertRaises(Invalid):
            self.platform.call('edit_tasks', {'action': 'change_task', 'run_id': self.ident, 'task_id': 'pending', 'operation': 'cancel', 'reason': 'no token'})

        # Atomic batch rollback when one task in batch is already executing
        with self.assertRaises(Conflict):
            caller.call('edit_tasks', {'changes': [
                {'tool': 'change_task', 'arguments': {'task_id': 'pending', 'operation': 'update', 'parameters': {'v': 1}, 'reason': 'valid'}},
                {'tool': 'change_task', 'arguments': {'task_id': 'a', 'operation': 'update', 'reason': 'already executing'}}]})
        self.assertEqual(self.store.get(self.ident), before)

        # Idempotent append and idempotent report_task; successor dispatches before predecessor calls finish
        append_args = {'action': 'add_task', 'run_id': self.ident, 'token': caller.token, 'key': 'stable-append', 'node_id': 'reason', 'inputs': {}}
        first = self.platform.call('edit_tasks', append_args)
        self.assertEqual(first, self.platform.call('edit_tasks', append_args))

        report = {'task_id': 'a', 'report_id': 'stable', 'event': 'completed', 'envelope': {'outputs': {'result': 'a'}}}
        self.assertTrue(self.a.call('report_task', report)['accepted'])
        self.assertTrue(self.a.call('report_task', report)['duplicate'])
        self.engine.tick(self.ident)
        self.assertEqual(self.store.get(self.ident)['tasks']['pending']['status'], 'decision')

        # Superseded attempt cannot write
        b_token = next(o['token'] for o in self.store.get(self.ident)['agent_sessions'] if o.get('task_id') == 'b')
        with self.store.edit(self.ident) as run:
            run['tasks']['b']['execution_id'] = None
        res = RunTools(self.store, self.ident, b_token).respond('report_task', {'task_id': 'b', 'report_id': 'old', 'event': 'completed', 'envelope': {'outputs': {'result': 'old'}}})
        self.assertFalse(res['ok'])
        self.assertIn('superseded', res['error']['message'])

    def test_unconfirmed_remote_historical_and_external_claims_protect_task(self):
        caller = self.global_agent()
        # 1. Active worker_active claim blocks retry until cleared
        with self.store.edit(self.ident) as run:
            attempt = next(e for e in run['executions'] if e['task_id'] == 'a')
            attempt.update(worker_active='live-worker', status='fault')
            run['tasks']['a']['status'] = 'fault'
            release_in_run(run, self.a.token)
        with self.assertRaises(Conflict):
            caller.call('edit_tasks', {'action': 'change_task', 'task_id': 'a', 'operation': 'retry', 'reason': 'Worker still active'})
        with self.store.edit(self.ident) as run:
            next(e for e in run['executions'] if e['task_id'] == 'a').pop('worker_active', None)
        caller.call('edit_tasks', {'action': 'change_task', 'task_id': 'a', 'operation': 'retry', 'reason': 'Worker exited'})

        # 2. Interrupted historical process claim survives restart until confirm_stopped
        with self.store.edit(self.ident) as run:
            attempt = next(e for e in run['executions'] if e['task_id'] == 'a')
            attempt_id = attempt['id']
            attempt.update(worker_active='old-terminal', token=None)
            run['tasks']['a']['execution_id'] = None
        self.engine.terminals.create(self.ident, attempt_id, 'old-terminal')
        self.engine.recover()
        with self.assertRaises(Conflict):
            acquire(self.store, self.ident, 'a')
        confirm_stopped(self.engine, self.ident, attempt_id, 'old-terminal')
        self.assertTrue(acquire(self.store, self.ident, 'a')['token'])


class ImplementationSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.engine = Engine(self.store)
        self.bp, self.impl = agent_loop_definition()

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def start(self, bindings=None):
        self.key = self.store.publish(self.bp, self.impl)['key']
        r = self.store.create(self.key, 'Selection', acquire=True, bindings=bindings)
        self.id = r['id']
        self.tools = RunTools(self.store, self.id, r['agent_sessions'][0]['token'])
        self.complete('init', settings={'objective': 'Select implementations'})

    def complete(self, task_id, **extra):
        self.tools.call('read_task', {'task_id': task_id})
        return self.tools.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': task_id,
                                               'envelope': {'outputs': {'result': 'done'}, **extra}})

    def settings(self, **change):
        r = self.store.get(self.id)
        self.tools.call('control_run', {'action': 'change_settings', 'revision': r['settings']['revision'], 'change': change})

    def add(self, spec):
        with self.store.edit(self.id) as r:
            add_task(r, spec, {'test': True})

    def until(self, predicate):
        for _ in range(200):
            self.engine.tick(self.id)
            r = self.store.get(self.id)
            if predicate(r):
                return r
            time.sleep(.005)
        self.fail(str(self.store.get(self.id)['diagnostics']))

    def test_task_revisions_candidate_validation_rebinding_and_retry(self):
        common = {'type': 'object', 'properties': {'count': {'type': 'integer', 'minimum': 1}}, 'required': ['count']}
        local = {'type': 'object', 'properties': {'file': {'type': 'string', 'nonempty': True}}, 'required': ['file']}
        remote = {'type': 'object', 'properties': {'queue': {'type': 'string', 'enum': ['gpu']}}, 'required': ['queue']}
        command = copy.deepcopy(self.impl['script']['options']['default'])
        self.bp['nodes']['script']['parameter_schema'] = common
        self.impl['script'] = {'default': 'local', 'options': {'local': dict(command, parameter_schema=local),
                                                               'remote': dict(command, parameter_schema=remote)}}
        self.start()
        with self.assertRaises(Invalid):
            self.tools.call('edit_tasks', {'action': 'add_task', 'node_id': 'script', 'key': 'bad', 'inputs': {}, 'parameters': {'count': 1}})

        task = self.tools.call('edit_tasks', {'action': 'add_task', 'node_id': 'script', 'key': 'work', 'inputs': {},
                                              'parameters': {'count': 1, 'file': 'data'}})['tasks'][0]
        self.add(agent_task_spec('downstream', 'finish', inputs={'value': {'record': task['outputs']['result']['id']}}, after=[task['id']]))
        downstream_before = copy.deepcopy(self.store.get(self.id)['tasks']['downstream'])

        # Rebinding to remote blocks dispatch until parameters match remote schema
        self.settings(bindings={'script': 'remote'})
        self.engine.tick(self.id)
        self.assertEqual(self.store.get(self.id)['tasks'][task['id']]['status'], 'blocked')
        self.assertTrue(any(m['reason'] == 'invalid_parameters' for m in self.tools.call('read_task', {'task_id': task['id']})['missing']))

        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': task['id'], 'operation': 'update',
                                       'reason': 'Choose remote', 'parameters': {'count': 1, 'queue': 'gpu', 'fail': True}})
        run = self.until(lambda r: r['tasks'][task['id']]['status'] == 'fault' and not any(e.get('worker_active') for e in r['executions'] if e['task_id'] == task['id']))
        first_attempt = copy.deepcopy(next(e for e in run['executions'] if e['task_id'] == task['id']))

        # Same-parameter retry keeps revision; switching candidate + fixing parameters increments revision and preserves old attempt snapshot
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': task['id'], 'operation': 'retry', 'reason': 'Transient'})
        self.until(lambda r: len([e for e in r['executions'] if e['task_id'] == task['id']]) == 2 and r['tasks'][task['id']]['status'] == 'fault' and not any(e.get('worker_active') for e in r['executions'] if e['task_id'] == task['id']))

        with self.assertRaises(Invalid):
            self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': task['id'], 'operation': 'retry',
                                           'reason': 'Use local', 'implementation': 'local', 'parameters': {'count': 1}})
        self.tools.call('edit_tasks', {'action': 'change_task', 'task_id': task['id'], 'operation': 'retry',
                                       'reason': 'Use local', 'implementation': 'local', 'parameters': {'count': 1, 'file': 'data', 'fail': False}})
        done = self.until(lambda r: r['tasks'][task['id']]['status'] == 'completed')
        attempts = [e for e in done['executions'] if e['task_id'] == task['id']]
        self.assertEqual([(e['attempt'], e['task_revision']) for e in attempts], [(1, 2), (2, 2), (3, 3)])
        self.assertEqual(attempts[-1]['implementation_id'], 'local')
        self.assertEqual(attempts[0]['implementation'], first_attempt['implementation'])
        self.assertEqual(done['tasks']['downstream']['spec'], downstream_before['spec'])

    def test_overrides_inflight_snapshot_missing_selection_and_contracts(self):
        def cmd(val):
            return {'kind': 'command', 'command': [sys.executable, '-c', f'import json;print(json.dumps({{"event":"completed","envelope":{{"outputs":{{"result":{val!r}}}}}}}))']}

        self.impl['script'] = {'default': 'local', 'options': {'local': cmd('local'), 'remote': cmd('remote')}}
        self.impl['wait'] = {'default': 'first', 'options': {'first': {'kind': 'event', 'event': 'first'}, 'second': {'kind': 'event', 'event': 'second'}}}
        self.impl['reason'] = {'options': {'a': {'kind': 'agent'}, 'b': {'kind': 'agent'}}}
        self.bp['plans'] = {'pair': {'steps': {'a': {'node': 'script', 'inputs': {}}, 'b': {'node': 'script', 'inputs': {}}}}}
        self.start({'script': 'remote'})

        # Run override + step override execute without publishing new loop
        specs = self.tools.call('edit_tasks', {'action': 'build_plan', 'name': 'pair', 'key': 'choose', 'values': {}, 'steps': {'b': {'implementation': 'local'}}})['tasks']
        ids = [s['id'] for s in specs]
        r = self.until(lambda r: all(r['tasks'][k]['status'] == 'completed' for k in ids))
        self.assertEqual(['remote', 'local'], [r['records'][k + '.result'][0]['value'] for k in ids])

        # Inflight event retains original candidate after default binding switches
        self.add(agent_task_spec('wa', 'wait'))
        first_wait = self.until(lambda r: r['tasks']['wa']['status'] == 'waiting')['executions'][-1]
        self.settings(bindings={'wait': 'second'})
        self.add(agent_task_spec('wb', 'wait'))
        self.until(lambda r: r['tasks']['wb']['status'] == 'waiting')
        self.engine.event(self.id, 'evt-1', 'first', {'result': 'old'})
        r = self.until(lambda r: r['tasks']['wa']['status'] == 'completed')
        self.assertEqual('waiting', r['tasks']['wb']['status'])
        self.assertEqual(first_wait['implementation'], next(e for e in r['executions'] if e['id'] == first_wait['id'])['implementation'])

        # Missing default selection reports diagnostic until bound
        self.add(agent_task_spec('choose', 'reason'))
        self.engine.tick(self.id)
        self.assertTrue(any(d['kind'] == 'missing_implementation' for d in self.store.get(self.id)['diagnostics']))
        self.settings(bindings={'reason': 'b'})
        self.complete('choose')
        self.assertEqual('b', self.store.get(self.id)['executions'][-1]['implementation_id'])

        # Entry requires selected contract; fallback cannot require parameters
        self.impl['init'] = {'default': 'needs_q', 'options': {'needs_q': {'kind': 'agent', 'parameter_schema': {'type': 'object', 'required': ['queue']}}, 'ok': {'kind': 'agent'}}}
        key = self.store.publish(self.bp, self.impl)['key']
        with self.assertRaises(Invalid):
            self.store.create(key, 'Missing params')
        self.assertEqual(self.store.create(key, 'Bound', bindings={'init': 'ok'})['settings']['bindings']['init'], 'ok')
        self.bp['fallback_node'] = 'init'
        with self.assertRaises(Invalid):
            self.store.publish(self.bp, self.impl)

    def test_author_candidates_roundtrip_installed_smoke(self):
        tools = PlatformTools(self.store)
        draft = seeded_draft(tools, {'id': 'variants', 'name': 'Variants'})
        draft = tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'], 'handbook': 'Initialize.'})
        draft = tools.call('edit_loop', dict(action='set_implementation', draft_id=draft['draft_id'], revision=draft['revision'], node_id='initialize', unbind=True))
        for ident, default in [('one', True), ('two', False)]:
            draft = tools.call('edit_loop', dict(action='set_implementation', draft_id=draft['draft_id'], revision=draft['revision'], node_id='initialize', implementation_id=ident, kind='agent', default=default))
        key = tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']})['key']
        packed, root = load_installed(self.store.filename, key)
        self.assertEqual({'one', 'two'}, set(packed['implementations']['initialize']['options']))
        self.assertTrue(smoke(packed, root)['startable'])


class RuntimeSmokeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'runs.db')

    def tearDown(self):
        self.tmp.cleanup()

    def installed(self, implementations, assets=None):
        doc = _portable_document()
        doc['implementations'] = implementations
        result = install(self.store, make_archive(doc, assets or {}))
        loaded, root = load_installed(self.store.filename, result['key'])
        return loaded, root, result['key']

    def test_installed_agent_fallback_echo_timeout_and_asset_integrity(self):
        script = b'import pathlib,sys\nassert pathlib.Path("probe.py").exists()\nprint(sys.stdin.read().split("exactly: ")[-1])\n'
        doc = _portable_document()
        doc['loop_definition']['nodes']['finish']['inputs'] = {}
        doc['loop_definition']['fallback_node'] = 'finish'
        doc['implementations'] = {
            'initialize': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, 'probe.py']}}, 'default': 'default'},
            'finish': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', 'import sys;sys.stderr.write("directory not trusted");sys.exit(7)']}}, 'default': 'default'},
        }
        result = install(self.store, make_archive(doc, {'probe.py': (script, False)}))
        report = PlatformTools(self.store).call('check_loop', {'mode': 'smoke', 'key': result['key'], 'timeout': 2})
        rows = {r['node']: r for r in report['checks']}
        self.assertEqual(rows['initialize']['status'], 'pass')
        self.assertEqual(rows['finish']['status'], 'fail')
        self.assertIn('directory not trusted', rows['finish']['detail'])
        self.assertFalse(report['ready'])

        if os.name == 'posix':
            echo_cfg = {'kind': 'agent', 'terminal': True, 'command': [sys.executable, '-u', '-c', 'import sys,time;print(sys.argv[1]);time.sleep(20)', '{{prompt}}']}
            edoc, eroot, _ = self.installed({'initialize': {'options': {'default': echo_cfg}, 'default': 'default'}})
            ereport = runtime_smoke(edoc, eroot, node_id='initialize', timeout=0.5)
            self.assertEqual('unknown', next(c for c in ereport['checks'] if c['kind'] == 'agent_probe')['status'])
            self.assertFalse(ereport['verified'])
            self.assertTrue(ereport['ready'])

        tdoc, troot, _ = self.installed({'initialize': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', 'import time;time.sleep(5)']}}, 'default': 'default'}})
        self.assertFalse(runtime_smoke(tdoc, troot, timeout=.05)['ready'])

        cdoc, croot, _ = self.installed({'initialize': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, 'probe.py']}}, 'default': 'default'}},
                                        {'probe.py': (b'raise AssertionError("must not execute")', False)})
        (croot / 'probe.py').write_text('changed')
        self.assertFalse(runtime_smoke(cdoc, croot)['ready'])

    def test_lifecycle_missing_events_retry_observation_and_conditional_cases(self):
        matrix = template('external')
        next(r for r in matrix['transitions'] if r['from'] == 'waiting' and r['event'] == 'failed')['to'] = 'retry'
        config = {'kind': 'external', 'command': [sys.executable, '-c', 'raise AssertionError("no submit")'],
                  'observe': [sys.executable, '-c', 'raise AssertionError("no observe")'], 'lifecycle': matrix}
        doc, root, _ = self.installed({'finish': {'options': {'default': config}, 'default': 'default'}})
        report = runtime_smoke(doc, root)
        self.assertTrue(report['ready'])
        self.assertFalse(report['verified'])

        matrix['transitions'] = [r for r in matrix['transitions'] if r['event'] != 'check_error']
        doc, root, _ = self.installed({'finish': {'options': {'default': config}, 'default': 'default'}})
        self.assertFalse(runtime_smoke(doc, root)['ready'])

        matrix['transitions'].append({'from': 'waiting', 'event': 'check_error', 'to': 'waiting'})
        retry_rule = next(r for r in matrix['transitions'] if r['from'] == 'waiting' and r['event'] == 'failed')
        retry_rule['when'] = {'op': 'le', 'args': [{'path': 'attempt'}, 2]}
        matrix['transitions'].append({'from': 'waiting', 'event': 'failed', 'to': 'agent', 'when': {'op': 'ge', 'args': [{'path': 'attempt'}, 3]}})
        doc, root, _ = self.installed({'finish': {'options': {'default': config}, 'default': 'default'}})
        cases = [{'node': 'finish', 'implementation': 'default', 'state': 'waiting', 'event': 'failed', 'attempt': n, 'expected': to}
                 for n, to in [(1, 'retry'), (3, 'agent')]]
        self.assertTrue(runtime_smoke(doc, root, cases=cases)['ready'])
        cases[-1]['expected'] = 'retry'
        self.assertFalse(runtime_smoke(doc, root, cases=cases)['ready'])


if __name__ == '__main__':
    unittest.main()
