"""Consolidated tests for Loop authoring, capabilities, scenarios, guidance, configuration, and shared resources."""
import copy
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
import zipfile

from loop_anything.authoring_guidance import MECHANISMS, render_guide
from loop_anything.capabilities import CAPABILITIES, discover, require_supported, required_capabilities
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.configuration import TEMPLATE, apply, read, write
from loop_anything.packaging.packages import (
    import_draft, install, installed_assets, load_installed, make_archive, read_archive, smoke,
)
from loop_anything.packaging.scenarios import run_scenarios
from loop_anything.packaging.skill_bundle import bundle
from loop_anything.runtime.agent_models import launch_command
from loop_anything.runtime.agent_prompt import author_context, receiver_context
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.executors import Executors
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.model import Conflict, Invalid, check_schema, contract, record_refs, validate
from loop_anything.runtime.shared_resources import set_resource
from loop_anything.runtime.store import Store
from loop_anything.runtime.task_refs import resolve_task_references
from loop_anything.runtime.timeline_model import validate_v2
from loop_anything.runtime.timeline_plan import task_dependencies
from loop_anything.runtime.timeline_runtime import TimelineRuntime
from tests.runtime_fixture import agent_loop_definition, runtime_run, seeded_draft


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'skills/loop-anything-platform/scripts'


def equal(path, value):
    return {'op': 'eq', 'args': [{'path': path}, value]}


def _authored_definition():
    return {
        'schema_version': 2, 'id': 'authored-loop', 'name': 'Authored in workspace', 'version': '1', 'entry': 'input',
        'handbook': {'instructions': 'Build Tasks and submit results.'}, 'records': {'text': {'type': 'string'}},
        'nodes': {
            'input': {'instructions': 'Initialize', 'plan_nodes': ['finish'], 'inputs': {}, 'outputs': {'result': {'record_type': 'text'}}},
            'finish': {'instructions': 'Finish', 'inputs': {'message': {'type': 'string'}}, 'outputs': {'result': {'record_type': 'text'}}},
        },
        'seed': {'id': 'input', 'node': 'input', 'inputs': {}, 'outputs': {'result': {'id': 'source'}}},
        'plans': {},
        'layout': {'input': {'x': 30, 'y': 50}, 'finish': {'x': 290, 'y': 50}},
    }


_PORTABLE_HANDLER = b"""import json,sys
request=json.load(sys.stdin)
if sys.argv[1]=='initialize':
    print(json.dumps({'event':'completed','envelope':{'settings':{'objective':'Portable loop','completion_rule':{'op': 'and', 'args': [{'op': 'ge', 'args': [{'path': ['completed', 'finish']}, 1]}, {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}]}},'outputs':{'result':'portable'},'tasks':[{'id':'last','node':'finish','inputs':{'value':{'record':'result'}},'outputs':{'done':{'id':'done'}}}]}}))
else:
    print(json.dumps({'event':'completed','envelope':{'outputs':{'done':request['inputs']['value']=='portable'}}}))
"""


def _portable_doc():
    bp = {
        'schema_version': 2, 'id': 'portable', 'version': '1', 'name': 'Portable loop', 'entry': 'initialize',
        'handbook': {'instructions': 'Initialize intent, write result, finish after result.'},
        'records': {'text': {'type': 'string'}, 'flag': {'type': 'boolean'}},
        'nodes': {
            'initialize': {'instructions': 'Initialize', 'plan_nodes': ['finish'], 'inputs': {}, 'outputs': {'result': {'record_type': 'text'}}},
            'finish': {'instructions': 'Finish', 'inputs': {'value': {'type': 'string'}}, 'outputs': {'done': {'record_type': 'flag'}}},
        },
        'seed': {'id': 'first', 'node': 'initialize', 'inputs': {}, 'outputs': {'result': {'id': 'result'}}},
        'plans': {},
    }
    impls = {
        n: {'options': {'default': {'kind': 'command', 'command': ['python3', 'scripts/handler.py', n]}}, 'default': 'default'}
        for n in bp['nodes']
    }
    return {'loop_definition': bp, 'implementations': impls}


def _portable_assets():
    return {'scripts/handler.py': (_PORTABLE_HANDLER, False)}


def _load_flow_renderer():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location('flow_renderer', SCRIPTS / 'render_flow.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if str(SCRIPTS) in sys.path:
            sys.path.remove(str(SCRIPTS))


class AuthoringCapabilitiesAndScenariosTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(root / 'run.db')
        self.tools = PlatformTools(self.store)
        self.draft = seeded_draft(self.tools, {'name': 'Selective batch review'})
        self.edit('set_loop', handbook='Submit parameters, let declared routes arrange tasks.')
        self.edit('put_node', node_id='initialize', outputs=[{'name': 'jobs', 'type': 'array'}, {'name': 'groups', 'type': 'array'}])
        self.edit('put_node', node_id='work', instructions='Execute chosen parameters', inputs=[], outputs=[{'name': 'result', 'type': 'number'}])
        self.schema = {
            'type': 'object',
            'properties': {'value': {'type': 'integer'}, 'mode': {'enum': ['a', 'b']}, 'source': {'type': 'string'}, 'template': {'type': 'string'}},
            'required': ['value', 'mode'],
            'if': {'properties': {'mode': {'const': 'a'}}, 'required': ['mode']},
            'then': {'required': ['source']},
            'else': {'required': ['template']},
            'additionalProperties': False,
        }
        self.edit('set_implementation', node_id='work', kind='command', command=['must-never-run-scenario'], parameter_schema=self.schema)
        self.edit('put_node', node_id='review', instructions='Review selected work', inputs=[{'name': 'results', 'type': 'array'}], outputs=[{'name': 'done', 'type': 'boolean'}])
        self.edit('set_implementation', node_id='review', kind='agent')
        self.edit('put_step', plan='work', step='work', node_id='work', inputs={}, each='jobs', parameters={'$': 'item.params'}, ref='work:{item.id}')
        self.edit('put_step', plan='review', step='review', node_id='review', inputs={'results': {'task_refs': {'$': 'values.members'}, 'port': 'result'}},
                  after_refs={'$': 'values.members'}, ref='review:{values.id}')
        self.routes = [
            {'id': 'work', 'event': 'completed', 'plan': 'work', 'values': {'jobs': {'$': 'outputs.jobs'}}},
            {'id': 'review', 'event': 'completed', 'plan': 'review', 'each': 'outputs.groups', 'values': {'$': 'item'}},
        ]
        self.edit('put_node', node_id='initialize', routes=self.routes)

    def edit(self, name, **args):
        self.draft = self.tools.call('edit_loop', dict(action=name, draft_id=self.draft['draft_id'], revision=self.draft['revision'], **args))
        return self.draft

    def target(self, **args):
        return dict(draft_id=self.draft['draft_id'], **args)

    def report(self):
        return {
            'event': 'completed', 'report_id': 'initial',
            'envelope': {
                'settings': {
                    'objective': 'Review A and C',
                    'completion_rule': {'op': 'and', 'args': [equal('active_tasks', 0), equal(['completed', 'review'], 1)]},
                },
                'outputs': {
                    'jobs': [{'id': v, 'params': {'value': i, 'mode': 'a', 'source': 'input'}} for i, v in enumerate(['A', 'B', 'C'])],
                    'groups': [{'id': 'chosen', 'members': ['work:A', 'work:C']}],
                },
            },
        }

    def scenario(self):
        return {
            'name': 'selected group',
            'steps': [
                {'node': 'initialize', 'report': self.report(), 'duplicate': True},
                *[{'ref': 'work:' + v, 'report': {'event': 'completed', 'envelope': {'outputs': {'result': i}}}} for i, v in enumerate(['A', 'B', 'C'])],
                {'ref': 'review:chosen', 'report': {'event': 'completed', 'envelope': {'outputs': {'done': True}}}},
            ],
            'assertions': [
                {'message': 'Run ended', 'test': equal('status', 'completed')},
                {'message': 'Exactly one initializer, three work and one review', 'test': equal('task_count', 5)},
                {'message': 'Selected results preserve order', 'test': equal(['by_ref', 'review:chosen', 'resolved_inputs', 'results'], [0, 2])},
            ],
        }

    def test_scenarios_refs_omission_and_no_side_effects(self):
        bp = {'schema_version': 2, 'id': 'method', 'version': '1', 'handbook': {'instructions': 'Read progress and act'}, 'records': {}, 'nodes': {}}
        seedless = run_scenarios({'loop_definition': bp, 'implementations': {}}, [{
            'name': 'goal-only', 'steps': [{'ticks': 1}],
            'assertions': [{'message': 'No artificial business tasks', 'test': equal('task_count', 0)}],
        }])
        self.assertTrue(seedless['passed'], seedless)

        guide = self.tools.call('read_capabilities', {'capability': 'scenarios'})
        self.assertIn('check_loop', guide['guide']['scenarios']['tools'])
        self.edit('set_loop', scenarios=[self.scenario()])
        before_drafts, before_runs = self.store.drafts(), self.store.list()
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('No external command in scenario')):
            result = self.tools.call('check_loop', self.target(mode='test'))
        self.assertTrue(result['passed'], result)
        self.assertTrue(result['simulated'])
        self.assertEqual(self.store.drafts(), before_drafts)
        self.assertEqual(self.store.list(), before_runs)
        state = result['scenarios'][0]['state']
        self.assertEqual(state['by_ref']['review:chosen']['after'], [state['by_ref']['work:A']['id'], state['by_ref']['work:C']['id']])
        self.assertNotIn('token', json.dumps(result))
        self.assertNotIn('must-never-run', json.dumps(result))

        key = self.tools.call('manage_loop', self.target(action='publish', revision=self.draft['revision']))['key']
        started = runtime_run(self.tools.store, {'key': key, 'title': 'Verify refs', 'authorization': 'Only create tasks'})
        owner = RunTools(self.store, started['run_id'], started['token'])
        owner.call('read_task', {'task_id': started['entry_task_id']})
        owner.call('report_task', dict(self.report(), task_id=started['entry_task_id']))
        refs = owner.call('read_run', {'view': 'refs', 'refs': ['work:A', 'review:chosen']})['references']
        self.assertEqual(refs['work:A']['node'], 'work')
        preview = owner.call('edit_tasks', {'preview': True, 'changes': [{
            'tool': 'add_task',
            'arguments': {'key': 'later', 'node_id': 'review', 'ref': 'review:later', 'after_refs': ['work:A'],
                          'inputs': {'results': {'task_refs': ['work:A'], 'port': 'result'}}},
        }]})
        self.assertEqual(preview['changes'][0]['after']['spec']['after'], [refs['work:A']['task_id']])

        # Conditional step omission creates no placeholder and finishes cleanly
        self.edit('put_step', plan='work', step='work', node_id='work', when={'path': 'values.enabled'})
        route = dict(self.routes[0], values={'jobs': {'$': 'outputs.jobs'}, 'enabled': False})
        self.edit('put_node', node_id='initialize', routes=[route])
        rep = self.report()
        rep['envelope']['settings']['completion_rule'] = equal('active_tasks', 0)
        omitted = self.tools.call('check_loop', self.target(mode='test', scenarios=[{
            'name': 'omitted', 'steps': [{'node': 'initialize', 'report': rep, 'duplicate': True}],
            'assertions': [
                {'message': 'Only initializer', 'test': equal('task_count', 1)},
                {'message': 'No work placeholder', 'test': equal(['counts', 'work', 'total'], 0)},
                {'message': 'Explicit completion applied', 'test': equal('status', 'completed')},
            ],
        }]))
        self.assertTrue(omitted['passed'], omitted)
        self.assertEqual(omitted['scenarios'][0]['receipts'][0]['routes'][0]['batches'][0]['omitted'][0]['reason'], 'condition_false')

    def test_external_retry_scenario_and_ref_error_checks(self):
        missing = self.scenario()
        missing['steps'][0]['report']['envelope']['outputs']['groups'][0]['members'] = ['work:missing']
        res = self.tools.call('check_loop', self.target(mode='test', scenarios=[missing]))
        self.assertFalse(res['passed'])
        self.assertIn('Unknown Task ref', res['scenarios'][0]['error'])

        dup = self.scenario()
        dup['steps'][0]['report']['envelope']['outputs']['jobs'][1]['id'] = 'A'
        res = self.tools.call('check_loop', self.target(mode='test', scenarios=[dup]))
        self.assertFalse(res['passed'])
        self.assertIn('Duplicate Task ref', res['scenarios'][0]['error'])

        self.edit('put_node', node_id='initialize', routes=list(reversed(self.routes)))
        self.assertTrue(self.tools.call('check_loop', self.target(mode='test', scenarios=[self.scenario()]))['passed'])

        bad_assert = self.scenario()
        bad_assert['assertions'][0]['test'] = equal('status', 'paused')
        res = self.tools.call('check_loop', self.target(mode='test', scenarios=[bad_assert]))
        self.assertFalse(res['passed'])
        self.assertFalse(res['scenarios'][0]['assertions'][0]['passed'])

        # External monitor retry reuses original Task and keeps sibling results
        self.edit('put_node', node_id='initialize', routes=self.routes)
        matrix = template('external')
        for rule in matrix['transitions']:
            if rule['event'] == 'failed':
                rule['to'] = 'retry'
        self.edit('set_implementation', node_id='work', kind='external', command=['no-submit'], observe=['no-observe'], lifecycle=matrix)
        case = self.scenario()
        steps = [case['steps'][0]]
        for i, key in enumerate(['A', 'B', 'C']):
            steps.append({'ref': 'work:' + key, 'report': {'event': 'submitted', 'external_id': 'external-' + key}})
            if key == 'A':
                steps.append({'ref': 'work:A', 'report': {'event': 'failed', 'detail': {'message': 'temporary'}}})
                steps.append({'ref': 'work:A', 'report': {'event': 'submitted', 'external_id': 'replacement-A'}, 'attempt': 2})
            steps.append({'ref': 'work:' + key, 'report': {'event': 'completed', 'envelope': {'outputs': {'result': i}}}, 'duplicate': True})
        case['steps'] = steps + [case['steps'][-1]]
        case['assertions'].append({'message': 'Retry used original Task', 'test': equal(['by_ref', 'work:A', 'attempt'], 2)})
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('No external command')):
            retried = self.tools.call('check_loop', self.target(mode='test', scenarios=[case]))
        self.assertTrue(retried['passed'], [(r['error'], r['failed_step']) for r in retried['scenarios']])

    def test_parameter_contracts_record_revisions_and_plan_preview(self):
        result = self.tools.call('check_loop', self.target(mode='validate_parameters', node_id='work', parameters={'value': 3, 'mode': 'a'}))
        self.assertFalse(result['valid'])
        self.assertIn('source', result['errors'][0])
        good = {'value': 3, 'mode': 'b', 'template': 'T'}
        self.assertTrue(self.tools.call('check_loop', self.target(mode='validate_parameters', node_id='work', parameters=good))['valid'])
        original = copy.deepcopy(good)
        contract(good, self.schema)
        self.assertEqual(good, original)
        for bad in ({'value': False, 'mode': 'b', 'template': 'T'}, dict(good, extra=True), {'value': 3, 'mode': 'b'}):
            with self.assertRaises(Invalid):
                contract(bad, self.schema)

        union = {'type': ['array', 'string'], 'oneOf': [{'type': 'string', 'minLength': 2}, {'type': 'array', 'items': {'type': 'integer'}}]}
        check_schema(union)
        contract('ok', union)
        contract([1, 2], union)
        with self.assertRaises(Invalid):
            contract([True], union)
        for bad in ({'type': 'object', 'requred': ['x']}, {'type': 'object', 'if': {'properties': {'x': {'wat': 1}}}}, {'type': 'string', 'pattern': '['}):
            with self.assertRaises(Invalid):
                check_schema(bad)

        condition = {'type': 'object', 'oneOf': [{'required': ['preset']}, {'required': ['template']}], 'dependentRequired': {'path': ['format']}}
        check_schema(condition)
        contract({'preset': 'p'}, condition)
        for value in ({}, {'preset': 'p', 'template': 't'}, {'preset': 'p', 'path': 'x'}):
            with self.assertRaises(Invalid):
                contract(value, condition)

        p = self.tools.call('check_loop', self.target(mode='preview_plan', name='work', batch_key='demo', values={'jobs': [{'id': 'A', 'params': good}]}))
        self.assertEqual(p['tasks'][0]['parameters'], good)
        self.assertIn('work:A', p['references'])
        with self.assertRaises(Invalid):
            self.tools.call('check_loop', self.target(mode='preview_plan', name='work', batch_key='bad', values={'jobs': [{'id': 'A', 'params': {'value': 1, 'mode': 'a'}}]}))

        self.assertEqual(record_refs({'records': ['a', 'b'], 'revisions': [1, 2]}), [('a', 1), ('b', 2)])
        for source in ({'records': ['a'], 'revisions': [1, 2]}, {'record': 'a', 'revisions': [1]},
                       {'records': ['a'], 'revisions': [True]}, {'records': ['a'], 'revisions': [1], 'revision': 1}):
            with self.assertRaises(Invalid):
                record_refs(source)
        self.assertIn('record_versions', required_capabilities({'plans': {'p': {'steps': {'s': {'inputs': {'port': {'records': ['a'], 'revisions': [1]}}}}}}}))

        doc = self.tools.call('read_loop', self.target())['loop']
        manifest = read_archive(make_archive({k: doc[k] for k in ('loop_definition', 'implementations')}))[0]
        self.assertTrue({'event_routes', 'task_refs', 'conditional_contracts'} <= set(manifest['requires']))
        self.edit('set_loop', requires=['future-capability'])
        self.assertFalse(self.tools.call('check_loop', self.target(mode='validate'))['valid'])
        self.assertIn('future-capability', str(self.draft['validation']))

    def test_capability_discovery_guidance_and_discovered_recipe_composition(self):
        defs = {d['name']: d for d in self.tools.definitions()}
        mapped = {name for value in discover()['guide'].values() for name in value['tools']}
        self.assertEqual(set(defs), mapped)
        for definition in defs.values():
            check_schema(definition['inputSchema'])
        self.assertIn('task_refs', RunTools(self.store, 'not-a-run').call('read_capabilities', {})['capabilities'])

        created = self.tools.call('edit_loop', {'action': 'create', 'name': 'Use platform mechanisms'})
        context = created['authoring_context']
        read_doc = self.tools.call('read_loop', {'draft_id': created['draft_id']})
        self.assertEqual(read_doc['authoring_context'], context)
        guide = self.tools.call(context['details']['tool'], context['details']['arguments'])
        self.assertEqual(set(guide['guide']), set(MECHANISMS))
        self.assertEqual(set(CAPABILITIES), set(MECHANISMS))
        for value in guide['guide'].values():
            self.assertTrue(value['platform_handles'] and value['author_provides'] and value['configuration'] and value['limits'])
        self.assertEqual(guide['guide']['timeline_storage']['activation'], 'automatic')
        selected = self.tools.call('read_capabilities', {'capability': 'task_scheduler'})
        self.assertEqual(set(selected['guide']), {'task_scheduler'})
        self.assertEqual(author_context(self.store, None, read_doc['loop']['loop_definition'])['platform_responsibilities'], context)
        self.assertEqual((ROOT / 'skills/loop-anything-platform/references/platform-capabilities.md').read_text(), render_guide())
        with zipfile.ZipFile(io.BytesIO(bundle('http://127.0.0.1:8769'))) as archive:
            self.assertEqual(archive.read('platform/loop-anything-platform/references/platform-capabilities.md').decode(), render_guide())

        pattern = self.tools.call('read_capabilities', {'capability': 'event_routes'})['patterns']['result_to_batch_and_review']
        self.edit('put_node', node_id='initialize', outputs=[{'name': 'jobs', 'type': 'array'}], routes=pattern['source_routes'])
        for name, step in pattern['plan']['steps'].items():
            args = dict(step)
            args['node_id'] = args.pop('node')
            self.edit('put_step', plan='work_and_review', step=name, plan_parameters=pattern['plan']['parameters'], **args)
        jobs = [{'id': name, 'params': {'value': i, 'mode': 'a', 'source': 'input'}} for i, name in enumerate(['A', 'B'])]
        case = {
            'name': 'discovered recipe',
            'steps': [
                {'node': 'initialize', 'report': {'event': 'completed', 'envelope': {'settings': {'objective': 'Review this batch', 'completion_rule': equal('active_tasks', 0)}, 'outputs': {'jobs': jobs}}}, 'duplicate': True},
                {'ref': 'work:A', 'report': {'event': 'completed', 'envelope': {'outputs': {'result': 10}}}},
                {'ref': 'work:B', 'report': {'event': 'completed', 'envelope': {'outputs': {'result': 20}}}},
                {'ref': 'review:batch', 'report': {'event': 'completed', 'envelope': {'outputs': {'done': True}}}},
            ],
            'assertions': [
                {'message': 'Automatically arranged batch', 'test': equal('task_count', 4)},
                {'message': 'Collected the supplied facts', 'test': equal(['by_ref', 'review:batch', 'resolved_inputs', 'results'], [10, 20])},
                {'message': 'Run ended using platform rule', 'test': equal('status', 'completed')},
            ],
        }
        self.edit('set_loop', scenarios=[case])
        self.assertTrue(self.tools.call('check_loop', self.target(mode='test'))['passed'])
        key = self.tools.call('manage_loop', self.target(action='publish', revision=self.draft['revision']))['key']
        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})
        self.assertEqual(copied['authoring_context'], self.tools.call('read_capabilities', {})['authoring_context'])

    def test_ref_collect_uses_each_producers_version_and_literals_do_not_reexpand(self):
        specs = [
            {'id': ident, 'node': 'work', 'ref': ref, 'inputs': {}, 'outputs': {'result': {'id': record, 'expected_revision': rev}}}
            for ident, ref, record, rev in [('old', 'old', 'shared', 0), ('new', 'new', 'shared', 1), ('other', 'other', 'other-record', 1)]
        ]
        consumer = resolve_task_references([{
            'id': 'review', 'node': 'review',
            'inputs': {'results': {'task_refs': ['old', 'other'], 'port': 'result'}},
            'outputs': {'done': {'id': 'done'}},
        }], specs)[0]
        records = {
            'shared': [
                {'id': 'shared', 'revision': 1, 'value': 10, 'producer': 'e-old', 'tasks': 'old'},
                {'id': 'shared', 'revision': 2, 'value': 99, 'producer': 'e-new', 'tasks': 'new'},
            ],
            'other-record': [{'id': 'other-record', 'revision': 2, 'value': 20, 'producer': 'e-other', 'tasks': 'other'}],
        }
        bp = self.tools.call('read_loop', self.target())['loop']['loop_definition']
        run = {
            'loop_definition': bp,
            'implementations': {'review': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}},
            'settings': {'bindings': {}},
            'records': records,
            'tasks': {s['id']: {'id': s['id'], 'spec': s, 'status': 'completed'} for s in specs},
            'executions': [],
        }
        task = {'id': 'review', 'spec': consumer, 'status': 'planned'}
        run['tasks']['review'] = task
        values, sources, missing = TimelineRuntime(SimpleNamespace(store=self.store)).resolve_inputs(run, task)
        self.assertFalse(missing)
        self.assertEqual(values['results'], [10, 20])
        self.assertEqual([r['revision'] for r in sources['results']], [1, 2])
        self.assertEqual(set(task_dependencies(run)['review']), {'old', 'other'})

        # Routed parameter data containing template syntax is preserved literally without second expansion
        route = copy.deepcopy(self.routes[0])
        route['steps'] = {'work': {'parameters': {'source': {'$': 'outputs.jobs.0.params.source'}}}}
        self.edit('put_node', node_id='initialize', routes=[route, self.routes[1]])
        case = self.scenario()
        case['steps'][0]['report']['envelope']['outputs']['jobs'][0]['params']['source'] = 'literal {user.name}'
        result = self.tools.call('check_loop', self.target(mode='test', scenarios=[case]))
        self.assertTrue(result['passed'], [(r['error'], r['failed_step']) for r in result['scenarios']])
        self.assertEqual(result['scenarios'][0]['state']['by_ref']['work:A']['parameters']['source'], 'literal {user.name}')


class DraftAndFlowAuthoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'db.sqlite')
        self.tools = PlatformTools(self.store)

    def test_draft_persistence_revision_locks_validation_guide_and_version_immutability(self):
        incomplete = {'id': 'draft', 'version': '1', 'entry': '', 'nodes': {}, 'transitions': []}
        saved = self.store.save_draft(incomplete, {})
        restored = Store(self.store.filename).drafts()
        self.assertEqual(restored[0]['id'], saved['id'])
        self.assertEqual(restored[0]['loop_definition'], incomplete)
        with self.assertRaises(Invalid):
            self.store.publish(incomplete, {})
        self.assertEqual(self.store.catalog(), [])

        updated = self.store.save_draft(_authored_definition(), {}, saved['id'], 1)
        self.assertEqual(updated['revision'], 2)
        with self.assertRaises(Conflict):
            self.store.save_draft(_authored_definition(), {}, saved['id'], 1)
        with self.assertRaises(Conflict):
            self.store.save_draft(_authored_definition(), {}, 'absent', 1)

        # Direct edit_loop revision lock and unsupported capability gate
        bp_op, impl_op = agent_loop_definition()
        op_draft = self.store.save_draft(bp_op, impl_op)
        change = {'action': 'set_loop', 'draft_id': op_draft['id'], 'revision': op_draft['revision'], 'name': 'Edited directly'}
        self.assertTrue(self.tools.respond('edit_loop', change)['ok'])
        with self.assertRaises(Conflict):
            self.tools.call('edit_loop', change)
        with self.assertRaises(Invalid):
            require_supported(['unknown_capability'])

        with self.assertRaises(Invalid):
            make_archive({'loop_definition': bp_op, 'implementations': impl_op, 'requires': ['unknown_capability']})
        base_raw = make_archive({'loop_definition': bp_op, 'implementations': impl_op})
        tampered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(base_raw)) as src, zipfile.ZipFile(tampered, 'w') as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == 'loop.json':
                    manifest = json.loads(data)
                    manifest['requires'] = sorted(set(manifest.get('requires', [])) | {'unknown_capability'})
                    data = json.dumps(manifest).encode()
                dst.writestr(info, data)
        with self.assertRaises(Invalid):
            install(self.store, tampered.getvalue())
        with self.assertRaises(Invalid):
            import_draft(self.store, tampered.getvalue())

        # Publish -> Run execution -> New version leaves running/completed Run definition immutable
        bp = _authored_definition()
        impls = {n: {'options': {'default': {'kind': 'agent'}}, 'default': 'default'} for n in bp['nodes']}
        draft = self.store.save_draft(bp, impls)
        key = self.store.publish(draft['loop_definition'], draft['implementations'])['key']
        run_id = self.store.create(key, 'Visual authoring run')['id']
        self.assertEqual(self.store.get(run_id)['executions'], [])
        engine = Engine(self.store)
        try:
            for result in ('hello', 'done'):
                engine.tick(run_id)
                current = self.store.get(run_id)
                task_id = bp['seed']['id'] if result == 'hello' else 'finish'
                owner = next(o for o in current['agent_sessions'] if o.get('task_id') == task_id)
                rt = RunTools(self.store, run_id, owner['token'])
                rt.call('read_task', {'task_id': task_id})
                envelope = {'outputs': {'result': result}}
                if result == 'hello':
                    envelope.update(
                        settings={'objective': 'Finish', 'completion_rule': {'op': 'and', 'args': [
                            {'op': 'ge', 'args': [{'path': ['completed', 'finish']}, 1]},
                            {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]},
                        ]}},
                        tasks=[{'id': 'finish', 'node': 'finish', 'inputs': {'message': {'record': 'source'}}, 'outputs': {'result': {'id': 'done'}}}],
                    )
                rt.call('report_task', {'event': 'completed', 'report_id': 'complete', 'task_id': task_id, 'envelope': envelope})
            for owner in self.store.get(run_id)['agent_sessions']:
                RunTools(self.store, run_id, owner['token']).call('finish', {})
            engine.tick(run_id)
            self.assertEqual(self.store.get(run_id)['status'], 'completed')
            self.assertEqual(self.store.get(run_id)['executions'][1]['inputs']['message'], 'hello')
        finally:
            engine.close()

        bp['nodes']['input']['label'] = 'Changed label'
        changed_key = self.store.publish(bp, impls)['key']
        self.assertNotEqual(key, changed_key)
        bp['version'] = '2'
        self.store.publish(bp, impls)
        self.assertNotIn('label', self.store.get(run_id)['loop_definition']['nodes']['input'])

        # Validation rejects malformed implementations, deleted record types, and malformed optional guides
        bad_bp = _authored_definition()
        self.assertFalse(validate(bad_bp, {'input': {'options': {'default': {'kind': 'command', 'command': 'python script.py'}}, 'default': 'default'}})['valid'])
        del bad_bp['records']['text']
        self.assertFalse(validate(bad_bp, impls)['valid'])
        for invalid_bp, invalid_impl in [(None, {}), ({'nodes': {'a': None}}, {}), (_authored_definition(), [])]:
            self.assertFalse(validate(invalid_bp, invalid_impl)['valid'])

        doc = _portable_doc()
        seed_before = copy.deepcopy(doc['loop_definition']['seed'])
        self.assertTrue(validate_v2(doc['loop_definition'], doc['implementations'])['valid'])
        doc['loop_definition']['guide'] = {
            'purpose': 'For people receiving this loop',
            'effects': 'Scripts execute locally',
            'parameters': {'request': {'label': '研究目标', 'description': 'What to investigate'}},
        }
        unpacked, _, _, _ = read_archive(make_archive(doc))
        self.assertEqual(unpacked['loop_definition']['guide'], doc['loop_definition']['guide'])
        self.assertEqual(unpacked['loop_definition']['seed'], seed_before)
        for bad_guide in [None, [], {'purpose': {}}, {'parameters': []}]:
            bad_doc = _portable_doc()
            bad_doc['loop_definition']['guide'] = bad_guide
            self.assertFalse(validate_v2(bad_doc['loop_definition'], bad_doc['implementations'])['valid'])
            bad_def = _authored_definition()
            bad_def['guide'] = bad_guide
            self.assertFalse(validate(bad_def, impls)['valid'])

    def test_flow_diagram_bundle_offline_render_and_revisioned_upload(self):
        renderer = _load_flow_renderer()
        with zipfile.ZipFile(io.BytesIO(bundle('http://localhost:8769'))) as archive:
            prefix = 'platform/loop-anything-platform/'
            for name in ('scripts/render_flow.py', 'scripts/vendor/answer-me-with-html/am.mjs',
                         'scripts/vendor/answer-me-with-html/LICENSE.txt', 'assets/flow.md',
                         'references/flow-diagram.md'):
                self.assertIn(prefix + name, archive.namelist())
        source = SCRIPTS.parent / 'assets/flow.md'
        output = self.root / 'flow.html'
        renderer.render(source, output)
        html = output.read_text()
        self.assertIn('<svg', html)
        self.assertIn('Plan work', html)
        writes = []

        def accept(url, data):
            args = json.loads(data)['arguments']
            writes.append(args)
            return {'ok': True, 'revision': args['revision'] + 1}

        with patch.object(renderer, 'fetch', side_effect=accept):
            self.assertEqual(renderer.upload(source, output, 'draft-a', 7, 'http://localhost:8769'), 9)
        self.assertEqual([(w['path'], w['revision']) for w in writes], [('docs/flow.md', 7), ('docs/flow.html', 8)])
        self.assertEqual(writes[1]['content'], html)
        with patch.object(renderer, 'fetch', return_value={'ok': False, 'error': 'conflict'}) as rejected:
            with self.assertRaisesRegex(ValueError, 'docs/flow.md'):
                renderer.upload(source, output, 'draft-a', 7, 'http://localhost:8769')
            self.assertEqual(rejected.call_count, 1)


class LoopConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'one' / 'runs.db')
        self.doc = _portable_doc()
        self.doc['loop_definition']['defaults'] = {'service_url': 'author.example', 'dataset': 'author/data', 'untouched': 4}
        self.raw = make_archive(self.doc, _portable_assets())
        self.key = install(self.store, self.raw)['key']

    def save(self, value):
        return write(self.store, self.key, value, read(self.store, self.key)['revision'])

    def test_recipient_config_isolation_custom_template_and_smoke(self):
        _, files, _, _ = read_archive(self.raw)
        self.assertIn(TEMPLATE, files)
        original = copy.deepcopy(self.doc)
        saved = read(self.store, self.key)
        self.assertTrue(saved['exists'])
        self.assertNotIn('packages', Path(saved['path']).parts[-2:])

        config = {
            'inputs': {'dataset': '/receiver/dataset', 'service_url': 'https://receiver.example'},
            'implementations': {'initialize': {'default': {'cwd': str(self.root), 'command': [sys.executable, '-c', 'print("configured")']}}},
        }
        self.save(config)
        run = self.store.create(self.key, 'configured', inputs={'dataset': '/one-run/override'})
        self.assertEqual(run['inputs'], {'dataset': '/one-run/override', 'service_url': 'https://receiver.example', 'untouched': 4})
        self.assertEqual(run['implementations']['initialize']['options']['default']['cwd'], str(self.root))
        self.assertEqual(run['configuration']['config'], config)
        self.assertEqual(self.doc, original)

        doc, pkg_root = load_installed(self.store.filename, self.key)
        report = smoke(doc, pkg_root, configuration=config)
        self.assertEqual(next(c for c in report['checks'] if c['kind'] == 'manifest')['status'], 'pass')
        self.assertTrue(any(c['kind'] == 'cwd' and c['target'] == str(self.root) for c in report['checks']))

        self.save({'inputs': {'dataset': '/next'}})
        self.assertEqual(self.store.get(run['id'])['configuration']['config'], config)
        self.assertEqual(Store(self.store.filename).create(self.key, 'next')['inputs']['dataset'], '/next')
        exported = make_archive(doc, installed_assets(doc, pkg_root))
        self.assertEqual(exported, self.raw)

        second = Store(self.root / 'two' / 'runs.db')
        install(second, exported)
        self.assertEqual(second.create(self.key, 'other')['inputs']['dataset'], 'author/data')
        install(self.store, self.raw)
        self.assertEqual(read(self.store, self.key)['config'], {'inputs': {'dataset': '/next'}})

        custom = dict(_portable_assets(), **{TEMPLATE: (json.dumps({'inputs': {'service_url': 'template.example'}}).encode(), False)})
        tpl_key = install(self.store, make_archive(self.doc, custom))['key']
        self.assertEqual(self.store.create(tpl_key, 'from template')['inputs']['service_url'], 'template.example')

        tools = PlatformTools(self.store)
        draft = seeded_draft(tools, {'name': 'Config template'})
        draft_cfg = tools.call('loop_config', {'action': 'read_config', 'draft_id': draft['draft_id']})
        self.assertEqual(draft_cfg['path'], TEMPLATE)
        self.assertFalse(draft_cfg['exists'])
        self.assertEqual(draft_cfg['config']['implementations'], {})

    def test_agent_model_precedence_pinning_and_launch_command(self):
        argv = ['codex', 'exec', '-c', 'other=true', 'resume', '{{session_id}}', '-m', 'old', '--', '--model', 'literal prompt']
        self.assertEqual(launch_command(argv, 'gpt-5.4'), [
            'codex', 'exec', '-c', 'other=true', 'resume', '--model', 'gpt-5.4', '{{session_id}}', '--', '--model', 'literal prompt',
        ])

        doc = _portable_doc()
        doc['implementations']['initialize']['options']['default'] = {'kind': 'agent', 'command': ['codex', '-a', 'never', 'exec', '--model=gpt-5.4-mini', '-']}
        doc['implementations']['initialize']['options']['plain'] = {'kind': 'agent', 'command': ['codex', 'exec', '-']}
        doc['implementations']['finish']['options']['default'] = {'kind': 'agent'}
        key = install(self.store, make_archive(doc, _portable_assets()))['key']
        write(self.store, key, {'inputs': {'dataset': '/data'}}, read(self.store, key)['revision'])
        tools = PlatformTools(self.store)
        with patch.dict(os.environ, {'LOOP_ANYTHING_DEFAULT_MODEL': ''}):
            baseline = tools.call('loop_config', {'action': 'read_models', 'key': key})
            self.assertIsNone(baseline['default'])
            self.assertIsNone(baseline['fallback'])
            self.assertEqual(baseline['nodes']['initialize']['models']['default'], 'gpt-5.4-mini')
            self.assertIsNone(baseline['nodes']['initialize']['models']['plain'])
            self.assertEqual(baseline['nodes']['finish']['candidates'], {'default': 'manual'})

            first = self.store.create(key, 'default')
            saved = tools.call('loop_config', {
                'action': 'set_models', 'key': key, 'revision': baseline['revision'],
                'models': {'default': 'gpt-5.4-mini', 'nodes': {'initialize': 'claude-sonnet-4-6'}},
            })
            self.assertEqual(saved['nodes']['initialize']['override'], 'claude-sonnet-4-6')
            self.assertEqual(read(self.store, key)['config']['inputs'], {'dataset': '/data'})
            self.assertEqual(self.store.get(first['id'])['implementations']['initialize']['options']['default']['agent_model'], 'gpt-5.4-mini')
            second = self.store.create(key, 'overridden')
            engine = Engine(self.store)
            try:
                initial = first['implementations']['initialize']['options']
                self.assertIn('--model=gpt-5.4-mini', engine.implementation(initial['default'])['command'])
                self.assertEqual(engine.implementation(initial['plain'])['command'], ['codex', 'exec', '-'])
                actual = engine.implementation(second['implementations']['initialize']['options']['default'])
                self.assertEqual(actual['command'], ['codex', '-a', 'never', 'exec', '--model', 'claude-sonnet-4-6', '-'])
            finally:
                engine.close()
            self.assertNotIn('agent_model', second['implementations']['finish']['options']['default'])
            with self.assertRaises(Invalid):
                tools.call('loop_config', {'action': 'set_models', 'key': key, 'revision': saved['revision'], 'models': {'default': '--config some.invalid.value'}})
            tools.call('loop_config', {'action': 'set_models', 'key': key, 'revision': saved['revision'], 'models': {'default': 'claude-sonnet-4-6'}})
            third = self.store.create(key, 'inherit')
            self.assertEqual(third['implementations']['initialize']['options']['default']['agent_model'], 'claude-sonnet-4-6')

    def test_candidate_bindings_clear_dispatch_and_flow_agent_override(self):
        unbound = _portable_doc()
        unbound['implementations'] = {}
        unbound['loop_definition']['flow_agent'] = {'kind': 'agent', 'command': ['author-cli']}
        key = install(self.store, make_archive(unbound))['key']
        cfg = {
            'implementations': {'initialize': {'codex_here': {'kind': 'agent', 'command': ['codex', 'exec', '-'], 'cwd': '/not-mounted-yet'}}},
            'bindings': {'initialize': 'codex_here'},
            'flow_agent': {'command': ['recipient-cli']},
        }
        write(self.store, key, cfg, read(self.store, key)['revision'])
        run = self.store.create(key, 'new')
        self.assertEqual(run['settings']['bindings']['initialize'], 'codex_here')
        self.assertEqual(run['implementations']['initialize']['options']['codex_here']['kind'], 'agent')
        self.assertNotIn('default', run['implementations']['initialize'])
        self.assertEqual(run['implementations']['$flow_agent']['options']['default']['command'], ['recipient-cli'])
        self.assertEqual(load_installed(self.store.filename, key)[0]['implementations'], {})
        self.assertEqual(self.store.create(key, 'explicit bindings', bindings={})['settings']['bindings'], {})

        dispatched = _portable_doc()
        dispatched['implementations']['initialize'] = {
            'options': {'default': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'remote'}}},
            'default': 'default',
        }
        configured = apply(dispatched, {'implementations': {'initialize': {'default': {'clear': ['dispatch'], 'command': ['codex', 'exec', '-']}}}})
        self.assertNotIn('dispatch', configured['implementations']['initialize'])
        self.assertIn('dispatch', dispatched['implementations']['initialize']['options']['default'])
        for bad_cfg in (
            {'nodes': {}}, {'implementations': {'missing': {}}}, {'bindings': {'finish': 'unknown'}},
            {'implementations': {'initialize': {'default': {'lifecycle': {}}}}},
            {'implementations': {'initialize': {'default': {'kind': 'command'}}}},
        ):
            with self.assertRaises(Invalid):
                apply(dispatched, bad_cfg)

    def test_configured_script_receives_mapped_inputs_after_json_repair(self):
        doc = _portable_doc()
        doc['loop_definition']['defaults'] = {'service_url': 'original'}
        doc['loop_definition']['nodes']['initialize']['inputs'] = {'service': {'type': 'string'}}
        doc['loop_definition']['seed']['inputs'] = {'service': {'run': 'service_url'}}
        key = install(self.store, make_archive(doc, _portable_assets()))['key']
        saved = read(self.store, key)
        Path(saved['path']).write_text('{broken JSON')
        damaged = read(self.store, key)
        self.assertIn('error', damaged)
        command = [sys.executable, '-c', 'import sys,json; x=json.load(sys.stdin); print(json.dumps({"event":"completed","envelope":{"settings":{"objective":"config input"},"outputs":{"result":x["inputs"]["service"]}}}))']
        write(self.store, key, {'inputs': {'service_url': 'receiver'}, 'implementations': {'initialize': {'default': {'command': command}}}}, damaged['revision'])
        run = self.store.create(key, 'real script')
        write(self.store, key, {'inputs': {'service_url': 'next'}}, read(self.store, key)['revision'])
        engine = Engine(self.store)
        self.addCleanup(engine.close)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            engine.tick(run['id'])
            loaded = self.store.get(run['id'])
            if loaded['tasks']['first']['status'] in ('completed', 'fault'):
                break
            time.sleep(0.01)
        self.assertEqual(loaded['tasks']['first']['status'], 'completed', loaded['executions'])
        self.assertEqual(loaded['records']['result'][-1]['value'], 'receiver')
        self.assertEqual(loaded['executions'][0]['implementation']['command'], command)

    def test_start_run_config_overlay_and_agent_executor_isolation(self):
        doc = _portable_doc()
        doc['loop_definition']['defaults'] = {'dataset': '/author/default', 'lr': 1e-4}
        doc['loop_definition']['flow_agent'] = {'kind': 'agent', 'command': ['codex', 'exec', '-']}
        doc['loop_definition']['nodes']['train'] = {'instructions': 'Train on cluster', 'inputs': {}, 'outputs': {'done': {'record_type': 'flag'}}}
        doc['implementations'] = {
            'initialize': {'options': {'default': {'kind': 'agent', 'command': ['codex', 'exec', '-']}, 'alt': {'kind': 'agent', 'command': ['codex', 'exec', '-']}}, 'default': 'default'},
            'finish': {'options': {'default': {'kind': 'agent', 'command': ['codex', 'exec', '-'], 'executor': 'cluster-agent'}, 'delegated': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'specialist'}}}, 'default': 'default'},
            'train': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'print(1)']}}, 'default': 'default'},
        }
        key = install(self.store, make_archive(doc))['key']
        disk_config = {'inputs': {'dataset': '/recipient/shared'}}
        write(self.store, key, disk_config, read(self.store, key)['revision'])
        config_file = Path(read(self.store, key)['path'])
        disk_bytes_before = config_file.read_bytes()

        tools = PlatformTools(self.store)
        with self.assertRaises(Invalid):
            tools.call('start_run', {'request_id': 'bad-exec', 'key': key, 'title': 'Bad executor', 'agent_executor': 'bad id!'})
        with self.assertRaisesRegex(Invalid, 'Unknown executor: unregistered-exec'):
            tools.call('start_run', {'request_id': 'missing-exec', 'key': key, 'title': 'Unregistered executor', 'agent_executor': 'unregistered-exec'})
        self.assertEqual(self.store.list(), [])

        Executors(self.store).register({'id': 'alice-mac', 'name': 'Alice Mac', 'owner': 'alice'})
        overlay = {
            'inputs': {'dataset': '/alice/run-1'},
            'bindings': {'initialize': 'alt'},
            'implementations': {'initialize': {'alt': {'cwd': str(self.root)}}},
            'agent_models': {'default': 'gpt-5.4-mini'},
        }
        started = tools.call('start_run', {'request_id': 'run-overlay-1', 'key': key, 'title': 'Alice isolated run', 'config': overlay, 'agent_executor': 'alice-mac'})
        self.assertEqual(config_file.read_bytes(), disk_bytes_before)

        reloaded = Store(self.store.filename).get(started['run_id'])
        self.assertEqual(reloaded['inputs'], {'dataset': '/alice/run-1', 'lr': 1e-4})
        self.assertEqual(reloaded['settings']['bindings']['initialize'], 'alt')
        self.assertEqual(reloaded['implementations']['initialize']['options']['alt']['cwd'], str(self.root))
        self.assertEqual(reloaded['implementations']['initialize']['options']['alt']['executor'], 'alice-mac')
        self.assertEqual(reloaded['implementations']['initialize']['options']['default']['executor'], 'alice-mac')
        self.assertEqual(reloaded['implementations']['initialize']['options']['alt']['agent_model'], 'gpt-5.4-mini')
        self.assertEqual(reloaded['implementations']['$flow_agent']['options']['default']['executor'], 'alice-mac')
        self.assertEqual(reloaded['implementations']['finish']['options']['default']['executor'], 'cluster-agent')
        self.assertNotIn('executor', reloaded['implementations']['finish']['options']['delegated'])
        self.assertNotIn('executor', reloaded['implementations']['train']['options']['default'])
        self.assertEqual(reloaded['run_overlay'], {'agent_executor': 'alice-mac'})
        self.assertEqual(reloaded['configuration']['config'], disk_config)
        self.assertEqual(reloaded['configuration']['run_overlay'], overlay)

        started_priority = tools.call('start_run', {
            'request_id': 'run-overlay-2', 'key': key, 'title': 'Priority check',
            'inputs': {'dataset': '/explicit/arg'}, 'bindings': {'initialize': 'default'},
            'config': {
                'inputs': {'dataset': '/from/overlay'}, 'bindings': {'initialize': 'alt'},
                'implementations': {'initialize': {'default': {'executor': 'bob-devbox'}, 'alt': {'clear': ['executor']}}},
            },
            'agent_executor': 'alice-mac',
        })
        prio_run = Store(self.store.filename).get(started_priority['run_id'])
        self.assertEqual(prio_run['inputs']['dataset'], '/explicit/arg')
        self.assertEqual(prio_run['settings']['bindings']['initialize'], 'default')
        self.assertEqual(prio_run['implementations']['initialize']['options']['default']['executor'], 'bob-devbox')
        self.assertNotIn('executor', prio_run['implementations']['initialize']['options']['alt'])

        for req_id, val in (('opt-out-empty', ''), ('opt-out-null', None)):
            plain = tools.call('start_run', {'request_id': req_id, 'key': key, 'title': 'No agent executor', 'agent_executor': val})
            plain_run = self.store.get(plain['run_id'])
            self.assertNotIn('executor', plain_run['implementations']['initialize']['options']['default'])
            self.assertEqual(plain_run['inputs']['dataset'], '/recipient/shared')
        self.assertEqual(config_file.read_bytes(), disk_bytes_before)

        manual_doc = _portable_doc()
        manual_doc['loop_definition']['flow_agent'] = {'kind': 'agent'}
        manual_doc['implementations'] = {'initialize': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}}
        manual_key = install(self.store, make_archive(manual_doc))['key']
        interactive = tools.call('start_run', {'request_id': 'manual-entry-with-exec', 'key': manual_key, 'title': 'Interactive entry', 'agent_executor': 'alice-mac'})
        self.assertEqual(interactive['entry_task_id'], 'first')
        self.assertTrue(interactive['token'])
        manual_run = self.store.get(interactive['run_id'])
        self.assertNotIn('executor', manual_run['implementations']['initialize']['options']['default'])
        self.assertNotIn('executor', manual_run['implementations']['$flow_agent']['options']['default'])

        explicit_exec_doc = _portable_doc()
        explicit_exec_doc['implementations'] = {'initialize': {'options': {'default': {'kind': 'agent', 'executor': 'alice-mac'}}, 'default': 'default'}}
        explicit_exec_key = install(self.store, make_archive(explicit_exec_doc))['key']
        not_interactive = tools.call('start_run', {'request_id': 'pinned-exec-entry', 'key': explicit_exec_key, 'title': 'Pinned executor entry'})
        self.assertNotIn('entry_task_id', not_interactive)
        self.assertNotIn('token', not_interactive)


class SharedResourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(root / 'platform.sqlite3')
        self.tools = PlatformTools(self.store)

    def test_resource_registration_revision_locks_and_evidence_preview(self):
        fields = {
            'resource_id': 'team-guide', 'revision': 0, 'name': 'Team guide',
            'location': 'https://example.invalid/guides', 'skill': '/unmounted/team/SKILL.md',
        }
        preview = {'summary': 'A curated excerpt', 'facts': [{'label': 'Pages', 'value': '5'}]}
        created = set_resource(self.store, dict(fields, preview=preview))
        self.assertEqual(created['location_kind'], 'url')
        self.assertEqual(created['skill_kind'], 'path')
        self.assertNotIn('preview', self.tools.call('resources', {})['resources'][0])
        revision = set_resource(self.store, dict(fields, revision=1, name='New name'))
        self.assertEqual(revision['preview'], preview)
        self.assertEqual(revision['revision'], 2)
        with self.assertRaises(Conflict):
            set_resource(self.store, dict(fields, revision=1))
        with self.assertRaises(Invalid):
            set_resource(self.store, dict(fields, revision=2, location='javascript:alert(1)'))
        self.assertFalse(self.tools.respond('set_resource', dict(fields, revision=2))['ok'])
        self.assertEqual(self.tools.call('resources', {'resource_id': fields['resource_id']})['resource'], revision)

        pb = self.tools.call('resources', {
            'action': 'set', 'resource_id': 'exp-playbook', 'revision': 0,
            'name': 'Experience Playbook', 'description': 'Empirical lessons across runs',
            'location': '/shared/playbook', 'skill': '/shared/playbook/SKILL.md',
        })['resource']
        self.assertEqual(pb['revision'], 1)
        updated = self.tools.call('resources', {
            'action': 'update_preview', 'resource_id': 'exp-playbook', 'revision': 1,
            'preview': {
                'summary': '12 lessons distilled',
                'facts': [{'label': 'Lessons', 'value': '12'}],
                'sections': [{'title': 'Recent findings', 'items': [{
                    'title': 'Prefer disagreement sampling under tight budget',
                    'text': 'Outperformed self-training across 4 runs.',
                    'timeline_id': 'timeline-abc',
                    'link': '#work/compare?tag=budget-5k',
                    'link_label': 'Compare chart',
                }]}],
            },
        })['resource']
        self.assertEqual(updated['revision'], 2)
        self.assertEqual(updated['preview']['sections'][0]['items'][0]['timeline_id'], 'timeline-abc')
        with self.assertRaises(Conflict):
            self.tools.call('resources', {'action': 'update_preview', 'resource_id': 'exp-playbook', 'revision': 1, 'preview': {}})
        with self.assertRaises(Invalid):
            self.tools.call('resources', {
                'action': 'update_preview', 'resource_id': 'exp-playbook', 'revision': 2,
                'preview': {'sections': [{'title': 'Bad', 'items': [{'title': 'X', 'text': 'Y', 'link': 'javascript:alert(1)'}]}]},
            })

    def test_package_resource_ids_runtime_resolution_and_replay_inheritance(self):
        draft = seeded_draft(self.tools, {'name': 'Uses a shared resource'})
        draft = self.tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
                                              'handbook': 'Consult the registered resource when relevant.'})
        args = {'action': 'put_node', 'draft_id': draft['draft_id'], 'revision': draft['revision'], 'node_id': 'initialize'}
        self.assertFalse(self.tools.respond('edit_loop', dict(args, resources=['inventory', 'inventory']))['ok'])
        edited = self.tools.call('edit_loop', dict(args, resources=['inventory', 'elsewhere']))
        edited = self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft['draft_id'], 'revision': edited['revision'],
            'node_id': 'initialize', 'implementation_id': 'default', 'default': True, 'kind': 'agent', 'command': ['echo', 'ok'],
        })
        item = self.tools.call('read_loop', {'draft_id': draft['draft_id']})['loop']
        manifest = read_archive(make_archive({k: item[k] for k in ('loop_definition', 'implementations')}))[0]
        self.assertIn('shared_resources', manifest['requires'])
        self.assertEqual(manifest['loop_definition']['nodes']['initialize']['resources'], ['inventory', 'elsewhere'])

        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': edited['revision']})['key']
        started = runtime_run(self.store, {'key': key, 'title': 'Resolve source references'})
        task_args = {'run_id': started['run_id'], 'token': started['token'], 'task_id': started['entry_task_id']}
        before = self.tools.call('read_task', task_args)['resources']
        self.assertEqual([entry['status'] for entry in before], ['missing', 'missing'])

        set_resource(self.store, {
            'resource_id': 'inventory', 'revision': 0, 'name': 'Inventory',
            'location': '/source/team/inventory', 'skill': 'https://example.invalid/SKILL.md',
            'preview': {'summary': 'Only present in the browser preview'},
        })
        resources = self.tools.call('read_task', task_args)['resources']
        self.assertEqual([entry['status'] for entry in resources], ['registered', 'missing'])
        self.assertNotIn('preview', resources[0])
        remote = receiver_context({'resources': resources}, '/source/team', '/receiver/team')
        self.assertEqual(remote['resources'][0]['location'], '/receiver/team/inventory')
        self.assertEqual(remote['resources'][0]['skill'], resources[0]['skill'])
        self.assertEqual(resources[0]['location'], '/source/team/inventory')

        detail = self.tools.call('resources', {'resource_id': 'inventory'})
        self.assertEqual(len(detail['used_by']), 2)
        self.assertTrue(any(u['kind'] == 'installed' and u['nodes'][0]['id'] == 'initialize' for u in detail['used_by']))
        self.assertEqual(self.tools.call('resources', {})['usage']['inventory'], 1)

        # Offline dry-run replay inherits registered shared resource paths read-only
        with self.store.edit(started['run_id']) as run:
            tid = started['entry_task_id']
            run['tasks'][tid]['status'] = 'completed'
            run['tasks'][tid]['execution_id'] = 'exec-init-1'
            run['executions'].append({
                'id': 'exec-init-1', 'task_id': tid, 'node': 'initialize', 'attempt': 1,
                'status': 'completed', 'implementation': {'kind': 'agent', 'command': ['echo', 'ok']},
                'outputs': {}, 'started_at': 100.0, 'completed_at': 101.0,
            })
        cap = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': started['run_id'], 'task_id': started['entry_task_id'], 'name': 'Resource context check',
        })
        dry = self.tools.call('check_loop', {'mode': 'replay', 'key': key, 'case_id': cap['case_id'], 'dry_run': True})
        self.assertTrue(dry['passed'])
        self.assertIn('/source/team/inventory', dry['results'][0]['prompt'])


if __name__ == '__main__':
    unittest.main()
