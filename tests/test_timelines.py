"""Independent Timelines: business state, Loop/Run continuation, library, comparison, and workspace transfer."""
import base64
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from loop_anything.examples.loops import NUMBER, TEXT, array, node as ex_node, obj, ref, value
from loop_anything.interfaces.agent_tasks import RunTools, edit_tasks
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install, make_archive
from loop_anything.runtime import business_state, timelines, work
from loop_anything.runtime.agent_prompt import task_context, task_material
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.executor_resources import snapshot
from loop_anything.runtime.implementations import selected
from loop_anything.runtime.model import Conflict, Invalid, contract
from loop_anything.runtime.run_library import delete_run, list_runs
from loop_anything.runtime.store import Store
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import RuntimeFixture, task_spec


class _ResearchTimelineCase:
    def __init__(self):
        self.base = RuntimeFixture()
        self.base.setUp()
        self.store = self.base.store
        self.engine = self.base.engine
        self.base.bp['state'] = {'id': 'research', 'types': {
            'question': {
                'mode': 'current',
                'schema': {'type': 'object', 'properties': {'text': {'type': 'string'}, 'status': {'type': 'string'}},
                           'required': ['text', 'status'], 'additionalProperties': False},
                'summary': ['text', 'status'],
            },
            'judgment': {'mode': 'append', 'schema': {'type': 'string'}},
        }}
        self.base.bp['plans'] = {'experiment': {'parameters': {'type': 'object'}, 'steps': {'observe': {'node': 'wait', 'inputs': {}}}}}

    def close(self):
        self.base.tearDown()

    def question(self, status='open'):
        return {'type': 'question', 'id': 'q1', 'value': {'text': 'Does A improve recall?', 'status': status}}

    def first(self, waiting=False, extra_tasks=()):
        e = self.base.start()
        tasks = ([task_spec('experiment', 'wait', outputs={'text': 'result'})] if waiting else []) + list(extra_tasks)
        self.base.submit(e, {'settings': {'objective': 'Compare methods', 'constraints': 'Keep evaluation fixed'},
                             'outputs': {'a': 'A', 'b': 'B'}, 'state': [self.question()], 'tasks': tasks})
        self.engine.tick(self.base.id)
        return self.store.get(self.base.id)

    def second(self, old, bp_mutator=None):
        bp = copy.deepcopy(self.base.bp)
        bp['version'] = '2'
        bp['id'] = 'optimized-research'
        bp['nodes']['reason'] = bp['nodes'].pop('init')
        bp['entry'] = 'reason'
        bp['seed']['node'] = 'reason'
        bp['seed']['id'] = 'reason'
        impl = copy.deepcopy(self.base.implementations)
        impl['reason'] = impl.pop('init')
        if bp_mutator:
            bp_mutator(bp, impl)
        key = self.store.publish(bp, impl)['key']
        run = self.store.create(key, 'same research', timeline_id=old['timeline_id'], continue_run_id=old['id'])
        self.base.id = run['id']
        self.engine.tick(run['id'])
        return self.store.get(run['id'])


class TimelineStateAndContinuationTests(unittest.TestCase):
    def setUp(self):
        self.c = _ResearchTimelineCase()
        self.addCleanup(self.c.close)
        self.store = self.c.store
        self.engine = self.c.engine

    def test_business_state_validation_deduplication_paging_and_json_types(self):
        e = self.c.base.start()
        tools = RunTools(self.store, self.c.base.id, e['token'])
        bad_env = {'settings': {'objective': 'Compare'}, 'outputs': {'a': 'A', 'b': 'B'},
                   'state': [dict(self.c.question(), refs=[123])],
                   'operations': [{'tool': 'build_plan', 'arguments': {'name': 'experiment', 'key': 'one', 'work_key': 'experiment:one', 'values': {}}}]}
        with self.assertRaises(Invalid):
            tools.call('report_task', {'task_id': e['task_id'], 'report_id': 'bad', 'event': 'completed', 'envelope': bad_env})
        run = self.store.get(self.c.base.id)
        self.assertEqual((run['business_state']['records'], run['records'], run['arrangements']), ([], {}, {}))

        ok_args = {'task_id': e['task_id'], 'report_id': 'decision', 'event': 'completed',
                   'envelope': {'settings': {'objective': 'Compare'}, 'outputs': {'a': 'A', 'b': 'B'},
                                'state': [dict(self.c.question(), refs=[{'artifact': 'report.md'}, 'note:custom'])],
                                'operations': [{'tool': 'build_plan', 'arguments': {'name': 'experiment', 'key': 'one', 'work_key': 'experiment:one', 'values': {}}}]}}
        self.assertTrue(tools.call('report_task', copy.deepcopy(ok_args))['accepted'])
        self.assertTrue(tools.call('report_task', copy.deepcopy(ok_args))['duplicate'])
        run = self.store.get(self.c.base.id)
        self.assertEqual(run['business_state']['records'][0]['revision'], 1)
        self.assertEqual(run['business_state']['records'][0]['refs'], [{'artifact': 'report.md'}, 'note:custom'])
        self.assertEqual(len(run['arrangements']), 1)

        # Summary, detail provenance, transcript rejection, and JSON 1 vs True distinction + filtered page decode
        ptools = PlatformTools(self.store)
        tid = run['timeline_id']
        summary = ptools.call('read_timeline', {'timeline_id': tid})
        self.assertEqual(summary['business_state']['records'][0]['summary']['status'], 'open')
        self.assertEqual(ptools.call('read_timeline_data', {'collection': 'state', 'timeline_id': tid, 'type': 'question', 'id': 'q1'})['records'][0]['run_id'], run['id'])
        with self.assertRaises(Invalid):
            ptools.call('append_timeline', {'timeline_id': tid, 'key': 'chat', 'text': 'raw chat', 'kind': 'user'})

        with self.store.edit(run['id']) as current:
            attempt = current['executions'][0]
            business_state.apply(current, attempt, [{'type': 'flag', 'id': 'f', 'value': 1}])
            business_state.apply(current, attempt, [{'type': 'flag', 'id': 'f', 'value': True}])
            business_state.apply(current, attempt, [{'type': 'metric', 'id': str(i), 'value': f'probe-body-{i}'} for i in range(5)])
        flag_row = business_state.read(self.store, tid, type='flag', id='f')['records'][0]
        self.assertIs(flag_row['value'], True)
        self.assertEqual(flag_row['revision'], 2)

        real_loads = json.loads
        with patch.object(business_state.json, 'loads', wraps=real_loads) as decode:
            page = business_state.read(self.store, tid, type='metric', offset=2, limit=1)
            loaded = [c.args[0] for c in decode.call_args_list if 'probe-body-' in c.args[0]]
        self.assertEqual((page['records'][0]['value'], page['total'], page['next_offset'], len(loaded)), ('probe-body-2', 5, 3, 1))

    def test_continuation_across_loop_changes_retains_state_inflight_work_and_work_keys(self):
        # Inflight wait + downstream consumer + work_key deduplication across Loop change
        e = self.c.base.start()
        tools = RunTools(self.store, self.c.base.id, e['token'])
        op = {'tool': 'build_plan', 'arguments': {'name': 'experiment', 'key': 'one', 'work_key': 'experiment:one', 'values': {}}}
        tools.call('report_task', {
            'task_id': e['task_id'], 'report_id': 'plan', 'event': 'completed',
            'envelope': {'settings': {'objective': 'Compare methods', 'constraints': 'Keep evaluation fixed'},
                         'outputs': {'a': 'A', 'b': 'B'}, 'state': [self.c.question()], 'operations': [op],
                         'tasks': [task_spec('reason', 'wait', outputs={'text': 'seed_collision_safe'}, parameters={'event_key': 'seed-safe'})]}})
        tools.call('finish', {})
        self.engine.tick(self.c.base.id)
        old = self.store.get(self.c.base.id)
        wait_task_id = old['arrangements']['experiment:one']['result']['tasks'][0]['id']

        new = self.c.second(old)
        # New seed id ('reason') does not overwrite retained task named 'reason'
        entry_id = new['loop_definition']['seed']['id']
        self.assertNotEqual(entry_id, 'reason')
        self.assertEqual(new['tasks']['reason']['continuation_source'], {'run_id': old['id'], 'task_id': 'reason'})
        self.assertEqual(new['records']['a'][0]['source_run_id'], old['id'])

        owner = next(x for x in new['executions'] if x['task_id'] == entry_id)
        cur_tools = RunTools(self.store, new['id'], owner['token'])
        # Shared work_key deduplicates without adding duplicate tasks
        reused = cur_tools.call('edit_tasks', dict(action='build_plan', **op['arguments']))
        self.assertEqual(reused, old['arrangements']['experiment:one']['result'])
        scheduled = cur_tools.call('edit_tasks', {
            'action': 'add_task', 'node_id': 'join', 'key': 'judge',
            'inputs': {'a': {'record': 'a'}, 'b': {'record': 'b'}},
            'after_work': [{'key': 'experiment:one', 'step': 'observe'}]})
        self.assertEqual(scheduled['tasks'][0]['after'], reused['steps']['observe'])

        self.c.base.submit(owner, {
            'settings': {'objective': 'Compare methods', 'constraints': 'Keep evaluation fixed'},
            'outputs': {'a': 'A', 'b': 'B'},
            'state': [self.c.question('resolved'), {'type': 'judgment', 'id': 'j1', 'value': 'A wins', 'refs': [{'record': 'a', 'revision': 1}]}]})

        # Event completing on original Run propagates result to continued Run without duplicate execution
        self.engine.event(old['id'], 'ext-seed', 'signal', {'text': 'seed-ok'}, key='seed-safe')
        self.engine.tick(old['id'])
        self.engine.tick(new['id'])
        after = self.store.get(new['id'])
        self.assertEqual(after['tasks']['reason']['status'], 'completed')
        self.assertEqual(after['records']['seed_collision_safe'][0]['value'], 'seed-ok')
        self.assertEqual(business_state.read(self.store, old['timeline_id'], type='question', id='q1', revision=1)['records'][0]['value']['status'], 'open')
        self.assertEqual(business_state.read(self.store, old['timeline_id'], type='question', id='q1')['records'][0]['value']['status'], 'resolved')

    def test_loop_owned_schema_evolution_and_deleted_run_preserve_timeline_state(self):
        old = self.c.first(waiting=True)
        # Schema/mode/missing-state changes in successor Loop never block continuation; retained execution can still commit state
        bp = copy.deepcopy(self.c.base.bp)
        bp['version'] = 'no-state'
        bp.pop('state')
        key = self.store.publish(bp, self.c.base.implementations)['key']
        new = self.store.create(key, 'continued', timeline_id=old['timeline_id'], continue_run_id=old['id'],
                                bindings={}, inputs={'override': 'after'}, notification_route='workspace')
        self.assertEqual(self.store.get(old['id'])['superseded_by'], new['id'])
        self.assertEqual(new['settings']['notification_route'], 'workspace')
        self.assertEqual(new['inputs'], {'override': 'after'})

        with self.store.edit(old['id']) as run:
            e = next(x for x in run['executions'] if x['node'] == 'wait')
            self.engine.timeline_runtime.report_in_run(
                run, e, {'event': 'completed', 'report_id': 'state-result',
                         'envelope': {'outputs': {'text': 'result'}, 'state': [{'type': 'judgment', 'id': 'j', 'value': {'arbitrary': 'loop-defined'}}]}}, 'engine')
        self.engine.tick(new['id'])
        self.assertEqual(business_state.read(self.store, old['timeline_id'], type='judgment', id='j')['records'][0]['value'], {'arbitrary': 'loop-defined'})
        self.assertEqual(self.store.get(new['id'])['tasks']['experiment']['status'], 'completed')

        # Deleting ended Run keeps Timeline results and state intact
        self.engine.command(new['id'], 'terminate')
        delete_run(self.store, new['id'], 0)
        exported = PlatformTools(self.store).call('manage_timeline', {'action': 'export', 'timeline_id': old['timeline_id']})['document']
        self.assertTrue(exported['results'] and exported['state'])

    def test_pause_resume_retained_candidates_routes_and_input_version_pinning(self):
        self.c.base.implementations['produce'] = {
            'options': {'a': {'kind': 'agent', 'prompt': 'A {{context}}'}, 'b': {'kind': 'agent', 'prompt': 'B {{context}}'}},
            'default': 'a'}
        self.c.base.bp['nodes']['join']['inputs'] = {'items': {'type': 'array', 'items': {'type': 'string'}}}
        self.c.base.bp['plans']['follow'] = {'parameters': {'type': 'object'}, 'steps': {'measure': {'node': 'produce', 'inputs': {'source': {'literal': 'original'}}}}}
        self.c.base.bp['nodes']['wait']['routes'] = [{'id': 'after-wait', 'event': 'completed', 'plan': 'follow', 'values': {}}]

        e = self.c.base.start()
        self.c.base.submit(e, {
            'settings': {'objective': 'Keep provenance'}, 'outputs': {'a': 'A1', 'b': 'B'},
            'tasks': [
                task_spec('experiment', 'wait', outputs={'text': 'future'}),
                task_spec('cand_b', 'produce', inputs={'source': {'record': 'a'}}, outputs={'text': 'b-out'}, implementation='b'),
                task_spec('join', 'join', inputs={'items': {'records': ['a', 'future']}}, outputs={'ok': 'joined'}),
            ]})
        self.engine.tick(self.c.base.id)
        old = self.store.get(self.c.base.id)

        # Pause while event arrives, then continue in an optimized Loop with flow_agent and changed follow plan
        self.engine.command(old['id'], 'pause')
        self.engine.command(old['id'], 'resume')

        def mutate(bp, _impl):
            bp['flow_agent'] = {'kind': 'agent'}
            bp['nodes']['reason']['routes'] = [{'id': 'next', 'event': 'completed', 'flow_agent': True}]
            bp['plans']['new-follow'] = bp['plans'].pop('follow')
            bp['plans']['new-follow']['steps']['measure']['inputs']['source'] = {'literal': 'optimized'}
            bp['nodes']['wait']['routes'][0]['plan'] = 'new-follow'

        new = self.c.second(old, mutate)
        self.assertEqual(selected(new, new['tasks']['cand_b'])[1]['prompt'], 'B {{context}}')

        # Whole-work wait follows current Run while task observe stays exact; old Run status is 'continued'
        with work.transaction(self.store) as db:
            work.put(db, 'w1', dict(id='w1', timeline_id=old['timeline_id'], session_id='test',
                                    sources={'r': {'kind': 'run', 'id': old['id']}},
                                    condition={'op': 'eq', 'args': [{'path': 'r.status'}, 'completed']}, state='waiting'))
        self.assertEqual(work.observe(self.store, {'kind': 'run', 'id': old['id']})['id'], new['id'])
        self.assertEqual(list_runs(self.store, status='continued')['runs'][0]['id'], old['id'])

        # New entry writes revision 2 of 'a', yet dispatched cand_b and mixed-input join keep revision 1 ('A1')
        root = next(x for x in new['executions'] if x['node'] == 'reason')
        self.c.base.submit(root, {'settings': {'objective': 'Keep provenance'}, 'outputs': {'a': 'A2', 'b': 'B'}})
        self.engine.tick(new['id'])
        cur = self.store.get(new['id'])
        flow_exec = next(x for x in cur['executions'] if x['node'] == '$flow_agent')
        material = task_material(self.store, cur, flow_exec)
        self.assertIn('wait', material['available_nodes'])

        # Dispatched cand_b still reads 'A1' (revision 1) despite 'A2' existing
        cand_exec = next(x for x in old['executions'] if x['task_id'] == 'cand_b')
        view = RunTools(self.store, old['id'], cand_exec['token']).call('read_task', {'task_id': 'cand_b'})
        self.assertEqual((view['inputs']['source'], view['sources']['source']['revision']), ('A1', 1))

        # Completing wait fires retained original 'follow' plan ('original') and join receives ['A1', 'future']
        self.engine.event(old['id'], 'done', 'signal', {'text': 'future'})
        self.engine.tick(old['id'])
        self.engine.tick(new['id'])
        self.engine.tick(new['id'])
        done = self.store.get(new['id'])
        joined = next(x for x in done['executions'] if x['task_id'] == 'join')
        self.assertEqual(joined['inputs']['items'], ['A1', 'future'])
        follow = next(x for x in done['executions'] if x['node'] == 'produce' and x['task_id'] != 'cand_b')
        self.assertIn(follow.get('contract_id'), done.get('historical_contracts', {}))
        self.assertEqual(follow['inputs']['source'], 'original')

    def test_retained_package_resources_follow_original_loop_after_removal(self):
        bp = copy.deepcopy(self.c.base.bp)
        bp['nodes']['produce']['skills'] = [{'name': 'worker', 'path': 'skills/worker.md'}]
        bp['handbook'] = {'name': 'manual', 'path': 'skills/manual.md'}
        first = install(self.store, make_archive(
            {'loop_definition': bp, 'implementations': self.c.base.implementations},
            {'skills/worker.md': (b'Original worker', False), 'skills/manual.md': (b'Original manual', False)}))['key']
        old = self.store.create(first, 'old')
        self.c.base.id = old['id']
        self.engine.tick(old['id'])
        self.c.base.submit(self.store.get(old['id'])['executions'][0], {
            'settings': {'objective': 'Keep work'}, 'outputs': {'a': 'A', 'b': 'B'},
            'tasks': [task_spec('pending', 'produce', inputs={'source': {'literal': 'data'}}, outputs={'text': 'prepared'})]})

        bp2 = copy.deepcopy(bp)
        bp2['version'] = '2'
        bp2['nodes'].pop('produce')
        bp2['nodes']['init']['plan_nodes'].remove('produce')
        impl2 = copy.deepcopy(self.c.base.implementations)
        impl2.pop('produce')
        second = install(self.store, make_archive(
            {'loop_definition': bp2, 'implementations': impl2},
            {'skills/manual.md': (b'New manual', False)}))['key']
        new = self.store.create(second, 'optimized', timeline_id=old['timeline_id'], continue_run_id=old['id'])
        self.engine.tick(new['id'])
        new = self.store.get(new['id'])
        attempt = next(x for x in new['executions'] if x['task_id'] == 'pending')
        info = RunTools(self.store, new['id'], attempt['token']).call('read_task', {'task_id': 'pending'})
        self.assertEqual(Path(info['skills'][0]['resolved_path']).read_text(), 'Original worker')
        ctx = task_context(self.store, new, attempt, 'http://example.invalid', 'pending')
        self.assertEqual(Path(ctx['handbook']['resolved_path']).read_text(), 'Original manual')
        bundle = snapshot(self.store, {'kind': 'task', 'run_id': new['id'], 'execution_id': attempt['id']})
        self.assertEqual(bundle['key'], first)
        self.assertEqual({f['path']: base64.b64decode(f['base64']) for f in bundle['files']}['skills/worker.md'], b'Original worker')


class TimelineStorageAndToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'run.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        text = {'type': 'string'}
        self.bp = {
            'schema_version': 2, 'id': 'tools', 'version': '1', 'entry': 'init',
            'handbook': {'instructions': 'Write intent and results with tools.'},
            'records': {'text': text},
            'nodes': {
                'init': {'instructions': 'Initialize', 'inputs': {}, 'outputs': {'result': {'record_type': 'text'}},
                         'plan_nodes': ['finish'],
                         'assertions': [{'message': 'Must use evidence', 'test': {'op': 'eq', 'args': [{'path': 'outputs.result'}, 'evidence']}}]},
                'finish': {'instructions': 'Finish', 'inputs': {'value': text}, 'outputs': {'result': {'record_type': 'text'}}},
            },
            'seed': {'id': 'initial', 'node': 'init', 'inputs': {}, 'outputs': {'result': {'id': 'initial-result'}}},
            'rules': [],
        }
        self.implementations = {k: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for k in self.bp['nodes']}

    def test_assertions_bounds_partitioned_storage_and_task_edits(self):
        for val, schema in [(True, {'type': 'integer'}), (float('nan'), {'type': 'number'}),
                            (3, {'type': 'number', 'maximum': 2}), ([1, 2, 3], {'type': 'array', 'maxItems': 2}),
                            ({'extra': 1}, {'type': 'object', 'additionalProperties': False})]:
            with self.assertRaises(Invalid):
                contract(val, schema)

        key = self.store.publish(self.bp, self.implementations)['key']
        run_id = self.store.create(key, 'Typed')['id']
        self.engine.tick(run_id)
        before = self.store.get(run_id)
        self.engine.tick(run_id)  # Noop tick does not rewrite
        self.assertEqual(before, self.store.get(run_id))

        e = before['executions'][0]
        tools = RunTools(self.store, run_id, e['token'])
        for bad_out in (3, 'guess'):
            self.assertFalse(tools.respond('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': 'initial',
                                                           'envelope': {'settings': {'objective': 'Task'}, 'outputs': {'result': bad_out}}})['ok'])
        self.assertEqual(before, self.store.get(run_id))
        self.assertTrue(tools.respond('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': 'initial',
                                                      'envelope': {'settings': {'objective': 'Store'}, 'outputs': {'result': 'evidence'}}})['ok'])

        # Partitioned storage layout, rollback atomicity, and structural validity over _storage markers
        run = self.store.get(run_id)
        with self.store.connection() as db:
            header = json.loads(db.execute('SELECT document FROM runs WHERE id=?', (run_id,)).fetchone()[0])
            for k in ('tasks', 'executions', 'records', 'history', 'loop_definition'):
                self.assertNotIn(k, header)
            self.assertGreater(db.execute('SELECT count(*) FROM work_results').fetchone()[0], 0)
            header['_storage'] = 999
            db.execute('UPDATE runs SET document=? WHERE id=?', (json.dumps(header), run_id))
            db.commit()
        self.assertEqual(Store(self.store.filename).get(run_id), run)

        with self.assertRaises(RuntimeError):
            with self.store.edit(run_id) as edited:
                edited['records']['bad'] = []
                raise RuntimeError('rollback')
        self.assertEqual(run, self.store.get(run_id))

        # Visual and agent task edits share cycle checks, preview purity, and finished-task conflict protection
        a = tools.call('edit_tasks', {'action': 'add_task', 'key': 'a', 'node_id': 'finish', 'inputs': {'value': {'record': 'initial-result'}}})['tasks'][0]
        b = tools.call('edit_tasks', {'action': 'add_task', 'key': 'b', 'node_id': 'finish', 'inputs': {'value': {'record': a['outputs']['result']['id']}}})['tasks'][0]
        cycle = {'tool': 'change_task', 'arguments': {'task_id': a['id'], 'operation': 'update', 'after': [b['id']], 'reason': 'cycle'}}
        with self.assertRaises(Invalid):
            edit_tasks(self.store, run_id, [cycle], token=e['token'])
        upd = {'tool': 'change_task', 'arguments': {'task_id': a['id'], 'operation': 'update', 'after': [], 'parameters': {'threshold': 0.5}, 'reason': 'ok'}}
        self.assertEqual(0.5, edit_tasks(self.store, run_id, [upd], token=e['token'], preview=True)['changes'][0]['after']['spec']['parameters']['threshold'])
        edit_tasks(self.store, run_id, [upd], token=e['token'])
        tools.call('report_task', {'event': 'completed', 'report_id': 'ca', 'task_id': a['id'], 'envelope': {'outputs': {'result': 'A'}}})
        with self.assertRaises(Conflict):
            edit_tasks(self.store, run_id, [upd], token=e['token'])

    def test_initialization_links_batch_outputs_before_submitting_result(self):
        candidate = obj(id=TEXT, x=NUMBER, dropout=NUMBER)
        plan = obj(experiments=array(candidate), metric_ids=array(TEXT))
        self.bp['nodes']['init'].pop('assertions')
        self.bp['records'].update(plan=plan, metric=TEXT)
        self.bp['nodes']['init']['outputs'] = {'plan': {'record_type': 'plan'}}
        self.bp['nodes']['init']['plan_nodes'] = ['evaluate', 'reason']
        self.bp['seed']['outputs'] = {'plan': {'id': 'plan.initial'}}
        self.bp['nodes']['evaluate'] = ex_node('Evaluate', {'experiment': candidate}, {'metric': 'metric'}, 'Produce metric.')
        self.bp['nodes']['reason'] = ex_node('Review', {'plan': plan, 'metrics': array(TEXT)}, {'plan': 'plan'}, 'Review.')
        self.bp['plans'] = {'round': {'parameters': obj(experiments=array(candidate), plan_record=TEXT), 'steps': {
            'evaluate': {'node': 'evaluate', 'each': 'experiments', 'inputs': {'experiment': {'literal': value('item')}}},
            'reason': {'node': 'reason', 'inputs': {'plan': ref(value('values.plan_record')), 'metrics': {'from': 'evaluate', 'port': 'metric', 'collect': True}}},
        }}}
        impl = {k: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for k in self.bp['nodes']}
        key = self.store.publish(self.bp, impl)['key']
        rid = self.store.create(key, 'Batch')['id']
        self.engine.tick(rid)
        e = self.store.get(rid)['executions'][0]
        tools = RunTools(self.store, rid, e['token'])
        candidates = [{'id': 'a', 'x': .3, 'dropout': .1}, {'id': 'b', 'x': .6, 'dropout': .1}]
        batch = tools.call('edit_tasks', {'action': 'build_plan', 'name': 'round', 'key': 'one',
                                          'values': {'experiments': candidates, 'plan_record': 'plan.initial'}})['tasks']
        metric_ids = [w['outputs']['metric']['id'] for w in batch if w['node'] == 'evaluate']
        tools.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': e['task_id'],
                                   'envelope': {'settings': {'objective': 'Compare'}, 'outputs': {'plan': {'experiments': candidates, 'metric_ids': metric_ids}}}})
        self.assertEqual(metric_ids, self.store.get(rid)['records']['plan.initial'][-1]['value']['metric_ids'])


class TimelineLibraryAndCompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=self.tmp.name + '/identity')
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(self.tmp.name) / 'workspace.db')
        self.tools = PlatformTools(self.store)
        bp = {
            'schema_version': 2, 'id': 'iter-opt', 'name': '迭代寻优', 'version': '1',
            'handbook': {'instructions': 'Iterate until metric improves.'},
            'state': {'types': {
                'judgment': {'mode': 'append', 'summary': ['effect', 'conclusion']},
                'experiment_result': {'summary': ['action_id', 'metrics', 'result_ref']},
                'summary_only': {'summary': ['score', 'priority']},
            }},
            'records': {'out': {'type': 'object'}},
            'nodes': {'work': {'label': '执行', 'instructions': 'Run.', 'inputs': {}, 'outputs': {'out': {'record_type': 'out'}}}},
        }
        draft = self.store.save_draft(bp, {})
        self.loop_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['id'], 'revision': draft['revision']})['key']

    def _publish_loop(self, ident, version='1', name='Research'):
        bp = {'schema_version': 2, 'id': ident, 'version': version, 'name': name,
              'handbook': {'instructions': 'Run.'}, 'records': {},
              'nodes': {'work': {'instructions': 'Work', 'inputs': {}, 'outputs': {}}}}
        return self.store.publish(bp, {'work': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}})['key']

    def _add_state(self, timeline_id, typ, ident, val, run_id=None, task_id=None, at=100.0):
        row = {'type': typ, 'id': ident, 'revision': 1, 'value': val, 'refs': [], 'run_id': run_id, 'task_id': task_id, 'at': at}
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (timeline_id, typ, ident, 1, json.dumps(row, ensure_ascii=False)))
            db.commit()

    def test_library_grouping_duplicate_titles_association_and_cursor_history(self):
        first = self._publish_loop('research', '1')
        second = self._publish_loop('research', '2')
        ids = [self.store.create(first if i % 2 else second, '训练模型' if i < 2 else f'Trial {i}')['timeline_id'] for i in range(4)]
        temp = self.tools.call('manage_timeline', {'action': 'create', 'title': '训练模型', 'objective': 'Keep goal'})['timeline']['id']

        with patch.object(self.store, '_load', side_effect=AssertionError('Must not load Run archives')):
            root = self.tools.call('list_timelines', {'limit': 2})
            self.assertEqual(root['total'], 5)
            self.assertEqual({g['loop_id']: g['count'] for g in root['groups']}, {'research': 4, None: 1})
            self.assertEqual([t['id'] for t in self.tools.call('list_timelines', {'unbound': True})['timelines']], [temp])
            page = self.tools.call('list_timelines', {'loop_id': 'research', 'limit': 10})
            self.assertEqual(set(t['id'] for t in page['timelines']), set(ids))
            for t in self.tools.call('list_timelines', {'limit': 10})['timelines']:
                self.assertEqual(t['duplicate_title'], t['title'] == '训练模型')

        # Associating unbound timeline moves it out of unbound; newest_first cursor stays stable on new append
        self.store.create(first, 'Associated', timeline_id=temp)
        self.assertEqual(self.tools.call('list_timelines', {'unbound': True})['total'], 0)
        for i, kind in enumerate(['progress', 'decision', 'progress']):
            self.tools.call('append_timeline', {'timeline_id': temp, 'key': str(i), 'kind': kind, 'text': f'Update {i}'})
        start = self.tools.call('read_timeline', {'timeline_id': temp, 'newest_first': True, 'limit': 2})
        self.assertEqual([e['text'] for e in start['entries']], ['Update 2', 'Update 1'])
        self.tools.call('append_timeline', {'timeline_id': temp, 'key': 'new', 'kind': 'note', 'text': 'Later'})
        older = self.tools.call('read_timeline', {'timeline_id': temp, 'newest_first': True, 'after': start['cursor']})
        self.assertEqual(older['entries'][0]['text'], 'Update 0')
        self.assertNotIn('Later', [e['text'] for e in older['entries']])

        for bad in ({'loop_id': 'x', 'unbound': True}, {'limit': 0}, {'limit': 101}, {'offset': -1}):
            with self.assertRaises(Invalid):
                self.tools.call('list_timelines', bad)

    def test_tags_search_and_compare_across_state_results_and_multi_run_observations(self):
        run_a = self.tools.call('start_run', {
            'request_id': 'cmp-a', 'key': self.loop_key, 'title': '伪标签方案',
            'objective': '难例采样 30% 提升召回', 'tags': [' 基线对比 ', '消融实验', '基线对比']})
        self.assertEqual(self.tools.call('read_timeline', {'timeline_id': run_a['timeline_id']})['timeline']['tags'], ['基线对比', '消融实验'])

        run_b = self.tools.call('start_run', {
            'request_id': 'cmp-b', 'key': self.loop_key, 'title': 'Round 300 蒸馏',
            'objective': '教师模型蒸馏', 'tags': ['基线对比']})
        self.tools.call('manage_timeline', {'action': 'set_tags', 'timeline_id': run_b['timeline_id'], 'tags': ['基线对比', '主动学习']})
        with self.assertRaises(Invalid):
            self.tools.call('manage_timeline', {'action': 'set_tags', 'timeline_id': run_b['timeline_id'], 'tags': ['x' * 61]})

        self._add_state(run_a['timeline_id'], 'experiment_result', 'e1', {'action_id': 'round-1', 'metrics': {'f1': 0.81, 'fpr': 0.045}}, run_id=run_a['run_id'], at=101.0)
        self._add_state(run_a['timeline_id'], 'experiment_result', 'e2', {'action_id': 'round-2', 'metrics': {'f1': 0.79, 'fpr': 0.06}}, run_id=run_a['run_id'], at=102.0)
        self.tools.call('append_timeline', {'timeline_id': run_a['timeline_id'], 'key': 'dec-a', 'kind': 'decision', 'text': '难例采样比例 30% 最稳定'})

        self._add_state(run_b['timeline_id'], 'experiment_result', 'e1', {'action_id': 'distill-1', 'metrics': {'f1': 0.91, 'fpr': 0.021}, 'result_ref': 's3://models/b-r2'}, run_id=run_b['run_id'], at=101.0)
        self._add_state(run_b['timeline_id'], 'summary_only', 's1', {'score': 95.5, 'priority': 1}, at=102.0)

        # Continue run_b into run_b2 and add cross-run observations + work_results deduplication on run_a
        with self.store.edit(run_b['run_id']) as r:
            r['status'] = 'paused'
            r['progress'] = {'step': 2}
        run_b2 = self.tools.call('start_run', {'request_id': 'cmp-b2', 'key': self.loop_key, 'title': '蒸馏 v2', 'continue_run_id': run_b['run_id']})
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO work_results VALUES (?,?,?,?)",
                       (run_a['timeline_id'], 'r-dup', 1, '{"id":"r-dup","revision":1,"at":101,"value":{"metrics":{"f1":0.81,"result_only":0.77}}}'))
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)", (run_b['run_id'], 'eval-curve', run_b['timeline_id'], 'g1', '{}', 0, None))
            db.execute("INSERT INTO observation_views VALUES (?,?,?,?,?)",
                       (run_b['run_id'], 'eval-curve', run_b['timeline_id'], 1, '{"at":100,"view":{"series":[{"label":"pr_auc","points":[[100,0.88],[200,0.95]]}]}}'))
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)", (run_b2['run_id'], 'eval-curve', run_b['timeline_id'], 'g2', '{}', 0, None))
            db.execute("INSERT INTO observation_views VALUES (?,?,?,?,?)",
                       (run_b2['run_id'], 'eval-curve', run_b['timeline_id'], 1, '{"at":200,"view":{"series":[{"label":"pr_auc","points":[[100,0.70],[200,0.93]]}]}}'))
            db.commit()

        # Search treats '%' literally and ignores JSON envelope keys
        found = self.tools.call('list_timelines', {'view': 'search', 'query': '30%'})
        self.assertEqual([t['timeline_id'] for t in found['timelines']], [run_a['timeline_id']])
        self.assertEqual(self.tools.call('list_timelines', {'view': 'search', 'query': 'revision'})['total'], 0)
        self.assertEqual([t['timeline_id'] for t in self.tools.call('list_timelines', {'status': 'continued'})['timelines']], [run_b['timeline_id']])

        with self.assertRaises(Invalid):
            self.tools.call('compare_timelines', {'timeline_ids': [run_a['timeline_id']], 'tag': '基线对比'})
        compared = self.tools.call('compare_timelines', {'tag': '基线对比'})
        self.assertEqual(compared['metric_keys'][:2], ['f1', 'fpr'])
        self.assertIn('score', compared['metric_keys'])
        self.assertNotIn('priority', compared['metric_keys'])
        by_id = {t['timeline_id']: t for t in compared['timelines']}
        a, b = by_id[run_a['timeline_id']], by_id[run_b['timeline_id']]
        self.assertEqual((a['metrics']['f1']['count'], a['metrics']['f1']['max']['value'], a['metrics']['result_only']['latest']), (2, 0.81, 0.77))
        self.assertEqual((b['metrics']['pr_auc']['max']['value'], b['metrics']['pr_auc']['max']['run_id'], b['metrics']['pr_auc']['latest']), (0.95, run_b['run_id'], 0.93))
        self.assertEqual([pt[0] for pt in b['metrics']['pr_auc']['points']], [100, 200, 300, 400])


class TimelineTransferTests(unittest.TestCase):
    def setUp(self):
        self.case = _ResearchTimelineCase()
        self.addCleanup(self.case.close)
        self.source = self.case.store
        self.tools = PlatformTools(self.source)
        self.run = self.case.first(waiting=True)
        self.timeline = self.run['timeline_id']
        with self.source.edit(self.run['id']) as r:
            e = next(x for x in r['executions'] if x['node'] == 'wait')
            e['external_id'] = json.dumps({'job_run_id': 'training-123', 'execution_profile': {'token': 'private-profile'}})
            e['implementation']['command'] = ['private-command']
            business_state.apply(r, r['executions'][0], [{'type': 'question', 'id': 'q1',
                                                          'value': {'text': 'Does A improve recall?', 'status': 'partly answered'},
                                                          'refs': [{'record': 'a', 'revision': 1}]}])
        for i in range(5):
            self.tools.call('append_timeline', {'timeline_id': self.timeline, 'key': f'note-{i}', 'kind': 'progress', 'text': f'Progress {i}'})
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.target = Store(Path(self.temp.name) / 'target.db')
        self.target_tools = PlatformTools(self.target)
        self.package = self.tools.call('manage_timeline', {'action': 'export', 'timeline_id': self.timeline})['document']

    def imported(self, request='import-one'):
        return self.target_tools.call('manage_timeline', {'action': 'import', 'document': self.package, 'request_id': request})['timeline']

    def test_transfer_continues_with_another_method_without_leaking_authority_or_reading_external_files(self):
        encoded = json.dumps(self.package)
        for secret in ('private-profile', 'private-command', 'training-123'):
            self.assertNotIn(secret, encoded)
        for attempt in self.source.get(self.run['id'])['executions']:
            self.assertNotIn(attempt['token'], encoded)

        # Export does not need original Loop or external log files on disk
        self.tools.call('append_timeline', {'timeline_id': self.timeline, 'key': 'detail', 'text': 'Logs optional', 'refs': [{'path': '/missing/train.log'}]})
        with self.source.connection() as db:
            db.execute('DELETE FROM loop_definitions WHERE key=?', (self.run['loop_key'],))
            db.commit()
        with patch('pathlib.Path.read_bytes', side_effect=AssertionError('No file reads')):
            re_exported = self.tools.call('manage_timeline', {'action': 'export', 'timeline_id': self.timeline})['document']
        self.assertEqual(re_exported['entries'][-1]['refs'], [{'path': '/missing/train.log'}])

        # Malformed or duplicate import leaves no partial timeline
        bad = copy.deepcopy(self.package)
        bad['results'].append(copy.deepcopy(bad['results'][0]))
        with self.assertRaises(Invalid):
            self.target_tools.call('manage_timeline', {'action': 'import', 'document': bad, 'request_id': 'bad'})
        self.assertEqual(self.target_tools.call('list_timelines', {})['total'], 0)

        # Idempotent import + continuing with a completely different Loop method
        result = self.imported()
        ident = result['id']
        self.assertNotEqual(ident, self.timeline)
        self.assertIsNone(result['active_run_id'])
        self.target_tools.call('manage_timeline', {'action': 'update', 'timeline_id': ident, 'revision': result['revision'], 'change': {'objective': 'Local goal'}})
        self.assertEqual(self.imported()['objective'], 'Local goal')

        bp = {'schema_version': 2, 'id': 'different-method', 'version': '1',
              'handbook': {'instructions': 'Read progress'}, 'records': {'answer': {'type': 'string'}},
              'state': {'types': {'literature': {'summary': ['claim']}}},
              'nodes': {'analyze': {'instructions': 'Analyze', 'inputs': {'evidence': {'type': 'string'}}, 'outputs': {'answer': {'record_type': 'answer'}}}}}
        script = 'import json,sys;r=json.load(sys.stdin);print(json.dumps({"event":"completed","envelope":{"outputs":{"answer":r["inputs"]["evidence"]+" continued"},"state":[{"type":"literature","id":"new","value":{"claim":"Fresh"}}]}}))'
        key = self.target.publish(bp, {'analyze': {'options': {'local': {'kind': 'command', 'command': [sys.executable, '-c', script]}}, 'default': 'local'}})['key']
        run = self.target.create(key, 'Continue here', timeline_id=ident, acquire=True)
        caller = RunTools(self.target, run['id'], run['agent_sessions'][0]['token'])
        task = caller.call('edit_tasks', {'action': 'add_task', 'node_id': 'analyze', 'key': 'next', 'inputs': {'evidence': {'record': 'a', 'revision': 1}}})['tasks'][0]
        caller.call('finish', {})
        eng = Engine(self.target)
        self.addCleanup(eng.close)
        eng.tick(run['id'])
        for f in list(eng.futures):
            f.result(timeout=5)
        self.assertEqual(self.target.get(run['id'])['records'][task['outputs']['answer']['id']][0]['value'], 'A continued')
        again = self.target_tools.call('manage_timeline', {'action': 'export', 'timeline_id': ident})['document']
        self.assertEqual(again['source']['previous']['timeline_id'], self.timeline)

    def test_run_snapshots_and_pending_nas_export(self):
        snap = self.tools.call('read_run', {'run_id': self.run['id'], 'view': 'snapshot'})
        self.assertEqual(snap['counts'], {'completed': 1, 'waiting': 1})
        self.assertNotIn('private-profile', json.dumps(snap))

        with self.source.edit(self.run['id']) as run:
            next(x for x in run['executions'] if x['node'] == 'wait')['observation_error'] = 'Observer unavailable'
        snap = self.tools.call('read_run', {'run_id': self.run['id'], 'view': 'snapshot'})
        self.assertEqual(next(t for t in snap['tasks'] if t['task_id'] == 'experiment')['observation_error'], 'Observer unavailable')

        new = self.case.second(self.source.get(self.run['id']))
        new_snap = self.tools.call('read_run', {'run_id': new['id'], 'view': 'snapshot'})
        self.assertEqual(next(t for t in new_snap['tasks'] if t['task_id'] == 'experiment')['continuation_source'],
                         {'run_id': self.run['id'], 'task_id': 'experiment'})

        # Pending NAS export writes output file when result arrives
        root = Path(self.temp.name)
        destination = root / 'download.json'
        client = Path(__file__).resolve().parents[1] / 'skills/loop-anything-platform/scripts/call.py'
        mailbox = ToolMailbox(self.source, root / 'nas', self.case.engine)
        url = mailbox.root.as_uri().replace('file:', 'nas:')
        env = dict(os.environ, LOOP_ANYTHING_SPACES=str(root / 'nas_spaces.json'),
                   LOOP_ANYTHING_IDENTITY_DIR=str(root / 'identity'), LOOP_ANYTHING_WORK='')
        with patch.dict(os.environ, env):
            ledger = module('routing').Ledger()
            try:
                with ledger.db:
                    w = ledger.create(url)
                    ledger.remember(w, [('timeline', self.timeline)])
                ledger.verify(w, self.case.engine.communication.settings()['instance_id'])
            finally:
                ledger.close()

            def call(*args):
                proc = subprocess.run([sys.executable, str(client), *args, '--request-id', 'export-once', '--output', str(destination)],
                                      env=env, capture_output=True, text=True, check=True)
                return json.loads(proc.stdout)

            pending = call('manage_timeline', '--arguments', json.dumps({'action': 'export', 'timeline_id': self.timeline}), '--wait', '0')
            self.assertTrue(pending['pending'])
            mailbox.tick()
            receipt = call('result')
            self.assertEqual(Path(receipt['file']), destination.resolve())
            self.assertEqual(json.loads(destination.read_text())['state'], self.package['state'])

    def test_http_client_imports_large_document_and_exports_file(self):
        root = Path(self.temp.name)
        project = Path(__file__).resolve().parents[1]
        env = dict(os.environ, LOOP_ANYTHING_SPACES=str(root / 'spaces.json'),
                   LOOP_ANYTHING_IDENTITY_DIR=str(root / 'identity'), LOOP_ANYTHING_WORK='')
        log = root / 'server.log'
        with log.open('w') as stream:
            process = subprocess.Popen(
                [sys.executable, '-m', 'loop_anything', '--db', self.target.filename, 'serve', '--port', '0', '--allow-sleep'],
                cwd=project, env=env, stdout=stream, stderr=stream)
            try:
                deadline = time.monotonic() + 15
                url = None
                while time.monotonic() < deadline:
                    match = re.search(r'Health check: (http://127.0.0.1:\d+)/api/health', log.read_text())
                    if match:
                        url = match.group(1)
                        break
                    self.assertIsNone(process.poll(), log.read_text())
                    time.sleep(.02)
                self.assertIsNotNone(url, log.read_text())
                self.package['entries'][0]['text'] = 'x' * 2_100_000
                args = root / 'args.json'
                args.write_text(json.dumps({'action': 'import', 'document': self.package, 'request_id': 'large-import'}))
                client = project / 'skills/loop-anything-platform/scripts/call.py'

                def call(tool, arguments, extra=()):
                    res = subprocess.run([sys.executable, str(client), tool, '--arguments', arguments, *extra],
                                         cwd=project, env=env, text=True, capture_output=True, timeout=30)
                    self.assertEqual(res.returncode, 0, res.stderr + res.stdout[:500])
                    return json.loads(res.stdout)

                first = call('manage_timeline', '@' + str(args), ['--url', url])
                self.assertEqual(first['timeline']['id'], call('manage_timeline', '@' + str(args))['timeline']['id'])
                out_file = root / 'export.timeline.json'
                call('manage_timeline', json.dumps({'action': 'export', 'timeline_id': first['timeline']['id']}), ['--output', str(out_file)])
                self.assertEqual(len(json.loads(out_file.read_text())['entries'][0]['text']), 2_100_000)

                large_int = 9007199254740993
                self.package['results'][0]['value'] = large_int
                req = Request(url + '/api/timelines/import', data=json.dumps(self.package).encode(),
                              headers={'X-Loop-Anything': 'workspace', 'Content-Type': 'application/json', 'X-Request-Id': 'web-import'})
                with urlopen(req) as resp:
                    imp_id = json.load(resp)['timeline_id']
                with urlopen(url + '/api/timelines/' + imp_id + '/file') as resp:
                    self.assertEqual(json.load(resp)['results'][0]['value'], large_int)
            finally:
                process.terminate()
                process.wait(timeout=10)


if __name__ == '__main__':
    unittest.main()
