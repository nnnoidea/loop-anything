"""Comprehensive regression tests for Option B (Identity vs Contract Separation).

Covers hot-updates (v4 -> v5 -> v6), deleted/modified nodes and shared schemas,
all four terminal states + zero-attempt + multi-attempt retries, Run overlay
reconciliation & reload parity, atomic active-route validation, multi-Run
follow_loop_updates isolation, $flow_agent disable/fire/re-enable, budgets,
completion_rule, workspace/results/facts/replay/artifact read models,
same- and cross-version continue_from, delete protection, and Timeline transfer.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

from loop_anything.interfaces.agent_tasks import RunTools, run_snapshot
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.packaging import replay
from loop_anything.packaging.packages import install, load_installed, make_archive
from loop_anything.runtime import run_facts, run_methods, timelines
from loop_anything.runtime.agent_prompt import task_context, task_material
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.implementations import selected
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.run_library import list_runs, manage_loop
from loop_anything.runtime.store import Store
from loop_anything.runtime.task_scope import scope_for
from loop_anything.runtime.timeline_plan import task_dependencies
from loop_anything.runtime.timeline_transfer import export_timeline, import_timeline
from tests.runtime_fixture import task_spec


def _base_loop(version='4'):
    bp = {
        'schema_version': 2,
        'id': 'contract-sep-loop',
        'name': 'Contract Separation Loop',
        'version': version,
        'entry': 'init',
        'handbook': {'name': 'handbook', 'path': 'skills/handbook.md'},
        'records': {
            'init.out': {'type': 'object', 'properties': {'seed': {'type': 'string'}}, 'required': ['seed']},
            'shared.metrics': {
                'type': 'object',
                'properties': {
                    'values': {'type': 'object', 'properties': {'accuracy': {'type': 'number'}}},
                    'report': {'type': 'string', 'format': 'file', 'title': '训练报告'},
                    'summary': {'type': 'string'},
                },
                'required': ['values', 'report'],
            },
            'legacy.out': {
                'type': 'object',
                'properties': {
                    'artifact': {'type': 'string', 'format': 'file', 'title': '旧产物'},
                    'score': {'type': 'number'},
                },
                'required': ['artifact', 'score'],
            },
            'wait.out': {'type': 'object', 'properties': {'note': {'type': 'string'}}, 'required': ['note']},
            'approve.out': {'type': 'object', 'properties': {'approved': {'type': 'boolean'}}, 'required': ['approved']},
        },
        'nodes': {
            'init': {
                'label': '初始化 v4',
                'description': 'v4 入口节点',
                'instructions': 'v4 init instructions',
                'inputs': {},
                'outputs': {'out': {'record_type': 'init.out'}},
                'plan_nodes': ['train', 'legacy', 'wait_node', 'approve_node'],
            },
            'train': {
                'label': '训练 v4',
                'description': 'v4 训练职责说明',
                'instructions': 'v4 train instructions',
                'skills': [{'name': 'train-skill', 'path': 'skills/train.md'}],
                'inputs': {'cfg': {'type': 'string'}},
                'outputs': {'metrics': {'record_type': 'shared.metrics'}},
                'parameter_schema': {'type': 'object', 'properties': {'lr': {'type': 'number'}}},
                'readout': [{'label': '准确率v4', 'path': 'outputs.metrics.values.accuracy'}],
                'details': [{'title': '训练详情 v4', 'fields': [{'label': '摘要v4', 'format': 'text', 'sources': [{'path': 'outputs.metrics.summary'}]}]}],
                'assertions': [{'message': 'v4 accuracy must be positive', 'test': {'op': 'ge', 'args': [{'path': 'outputs.metrics.values.accuracy'}, 0.1]}}],
            },
            'legacy': {
                'label': '旧评估 v4',
                'description': 'v4 旧评估说明',
                'instructions': 'v4 legacy instructions',
                'skills': [{'name': 'legacy-skill', 'path': 'skills/legacy.md'}],
                'inputs': {'tag': {'type': 'string'}},
                'outputs': {'result': {'record_type': 'legacy.out'}},
                'readout': [{'label': '旧分数', 'path': 'outputs.result.score'}],
                'details': [{'title': '旧评估面板', 'fields': [{'label': '旧分数', 'sources': [{'path': 'outputs.result.score'}]}]}],
            },
            'wait_node': {
                'label': '等待事件 v4',
                'description': '等待外部事件',
                'instructions': 'v4 wait instructions',
                'inputs': {},
                'outputs': {'res': {'record_type': 'wait.out'}},
                'routes': [{'id': 'after-wait', 'event': 'completed', 'plan': 'follow_plan', 'values': {'tag': 'from-route'}}],
            },
            'approve_node': {
                'label': '旧审批 v4',
                'description': 'v4 审批节点',
                'instructions': 'v4 approval instructions',
                'inputs': {},
                'outputs': {'verdict': {'record_type': 'approve.out'}},
            },
        },
        'plans': {
            'follow_plan': {
                'parameters': {'type': 'object', 'properties': {'tag': {'type': 'string'}}, 'required': ['tag'], 'additionalProperties': False},
                'steps': {
                    'step1': {'node': 'train', 'inputs': {'cfg': {'literal': {'$': 'values.tag'}}}},
                },
            },
        },
        'seed': {'id': 'init', 'node': 'init', 'inputs': {}, 'outputs': {'out': {'id': 'init.out'}}},
        'limits': {'attempts_by_node': {'train': 3}},
    }
    impls = {
        'init': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'},
        'train': {
            'options': {
                'impl_a': {'kind': 'agent', 'prompt': 'A v4 {{context}}', 'cwd': 'work_v4', 'parameter_schema': {'type': 'object', 'properties': {'lr': {'type': 'number'}}}},
                'impl_b': {'kind': 'agent', 'prompt': 'B v4 {{context}}', 'cwd': 'work_v4', 'parameter_schema': {'type': 'object', 'properties': {'lr': {'type': 'number'}}}},
            },
            'default': 'impl_a',
        },
        'legacy': {'options': {'default': {'kind': 'agent', 'cwd': 'work_v4'}}, 'default': 'default'},
        'wait_node': {'options': {'default': {'kind': 'event', 'event': 'v4_evt', 'wait': {'key': 'k1'}}}, 'default': 'default'},
        'approve_node': {'options': {'default': {'kind': 'approval'}}, 'default': 'default'},
    }
    assets = {
        'skills/handbook.md': (b'Handbook v4 content', False),
        'skills/train.md': (b'Train skill v4 content', False),
        'skills/legacy.md': (b'Legacy skill v4 content', False),
        'work_v4/train_report_v4.txt': (b'v4 train artifact body', False),
        'work_v4/legacy_v4.txt': (b'v4 legacy artifact body', False),
    }
    return bp, impls, assets


def _open_artifact_check(store, run, attempt, port, path_parts=()):
    """Mirror server.py /api/runs/<id>/artifact contract + boundary resolution."""
    node = timelines.node_for_attempt(run, attempt)
    schemas = timelines.schemas_for_attempt(run, attempt)
    schema = schemas[node['outputs'][port]['record_type']]
    value = attempt['outputs'][port]
    for key in path_parts:
        if schema['type'] == 'array' and type(key) is int:
            schema, value = schema['items'], value[key]
        elif schema['type'] == 'object' and isinstance(key, str):
            schema, value = schema['properties'][key], value[key]
        else:
            raise Invalid('Invalid artifact field')
    if schema.get('format') != 'file' or not isinstance(value, str):
        raise Invalid('This output is not a declared file')
    resource_key, _ = timelines.resources_for_attempt(run, attempt)
    _, package_root = load_installed(store.filename, resource_key)
    directory = Path(attempt['implementation'].get('cwd') or package_root)
    base = (directory if directory.is_absolute() else Path(package_root) / directory).resolve()
    target = (base / value).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        raise Invalid('Artifact is missing or outside this execution working directory')
    return target.read_bytes(), resource_key


class HotUpdateContractsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'run.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.platform = PlatformTools(self.store)

    def _install_pkg(self, bp, impls, assets=None, *, publish=False):
        raw = make_archive({'loop_definition': bp, 'implementations': impls}, assets or {})
        receipt = install(self.store, raw)
        if publish:
            receipt = run_methods.published(self.store, receipt)
        return receipt['key']

    def _complete_agent_attempt(self, run_id, task_id, outputs, *, tasks=(), report_id='done'):
        run = self.store.get(run_id)
        t = run['tasks'][task_id]
        attempt = next(e for e in run['executions'] if e['id'] == t['execution_id'])
        rt = RunTools(self.store, run_id, attempt['token'])
        rt.call('report_task', {
            'task_id': task_id,
            'report_id': report_id,
            'event': 'completed',
            'envelope': {'outputs': outputs, 'tasks': list(tasks)},
        })
        rt.call('finish', {})
        return attempt['id']

    def test_v4_to_v5_deletion_modification_shared_schema_all_states_and_read_models(self):
        """Full blast-radius verification across all 4 terminal states, zero-attempt, active/waiting, and 2-impl retry."""
        bp4, impl4, assets4 = _base_loop('4')
        v4_key = self._install_pkg(bp4, impl4, assets4)
        run = self.store.create(v4_key, 'v4-to-v5 comprehensive')
        rid = run['id']
        self.engine.tick(rid)

        # Schedule tasks covering all states:
        # 1) legacy_done (deleted node, completed with file artifact)
        # 2) legacy_cancelled_zero (deleted node, cancelled with 0 attempts)
        # 3) legacy_skipped_zero (deleted node, skipped with 0 attempts)
        # 4) legacy_stale (deleted node, stale after attempt — retryable!)
        # 5) train_retry (modified node + modified shared schema, 2 distinct impls: impl_a -> fault, impl_b -> completed)
        # 6) approve_active (deleted node, active approval waiting for user form)
        self._complete_agent_attempt(rid, 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('legacy_done', 'legacy', inputs={'tag': {'literal': 'done'}}, outputs={'result': 'legacy_done.result'}),
            task_spec('legacy_cancelled', 'legacy', inputs={'tag': {'literal': 'cancel'}}, outputs={'result': 'legacy_cancelled.result'}),
            task_spec('legacy_skipped', 'legacy', inputs={'tag': {'literal': 'skip'}}, outputs={'result': 'legacy_skipped.result'}),
            task_spec('legacy_stale', 'legacy', inputs={'tag': {'literal': 'stale'}}, outputs={'result': 'legacy_stale.result'}),
            task_spec('train_retry', 'train', inputs={'cfg': {'literal': 'exp-1'}}, outputs={'metrics': 'train_retry.metrics'}, implementation='impl_a', parameters={'lr': 0.01}),
            task_spec('approve_active', 'approve_node', inputs={}, outputs={'verdict': 'approve_active.verdict'}),
        ])
        # Cancel & skip zero-attempt tasks BEFORE tick dispatches them
        with self.store.edit(rid) as cur:
            cur['tasks']['legacy_cancelled']['status'] = 'cancelled'
            cur['tasks']['legacy_skipped']['status'] = 'skipped'
        self.engine.tick(rid)

        # Complete legacy_done with file artifact
        legacy_done_exec = self._complete_agent_attempt(
            rid, 'legacy_done', {'result': {'artifact': 'legacy_v4.txt', 'score': 91.5}}, report_id='leg-done',
        )
        # Mark legacy_stale as stale (with an executed attempt)
        with self.store.edit(rid) as cur:
            st_exec = next(e for e in cur['executions'] if e['task_id'] == 'legacy_stale')
            st_exec['status'] = 'stale'
            cur['tasks']['legacy_stale']['status'] = 'stale'
            cur['agent_sessions'] = [o for o in cur['agent_sessions'] if o.get('execution_id') != st_exec['id']]

        # train_retry: attempt 1 with impl_a fails, retry with impl_b succeeds
        cur = self.store.get(rid)
        attempt1 = next(e for e in cur['executions'] if e['task_id'] == 'train_retry')
        self.assertEqual(attempt1['implementation_id'], 'impl_a')
        self.assertEqual(attempt1['loop_key'], v4_key)
        rt1 = RunTools(self.store, rid, attempt1['token'])
        rt1.call('report_task', {'task_id': 'train_retry', 'report_id': 'fail-1', 'event': 'failed_requires_agent', 'detail': {'message': 'oom'}})
        # Retry with impl_b + different parameter (revokes attempt1 token)
        rt1.call('edit_tasks', {
            'action': 'change_task', 'task_id': 'train_retry', 'operation': 'retry',
            'implementation': 'impl_b', 'parameters': {'lr': 0.005}, 'reason': 'Switch to impl_b',
        })
        with self.store.edit(rid) as cur:
            cur['agent_sessions'] = [o for o in cur['agent_sessions'] if o.get('execution_id') != attempt1['id']]
        self.engine.tick(rid)
        attempt2_id = self._complete_agent_attempt(
            rid, 'train_retry',
            {'metrics': {'values': {'accuracy': 0.88}, 'report': 'train_report_v4.txt', 'summary': 'v4 summary ok'}},
            report_id='ok-2',
        )

        # Build v5:
        # - DELETE 'legacy' and 'approve_node' + their record schemas
        # - MODIFY 'train' (label, description, instructions, skill, readout, details, outputs) AND MODIFY 'shared.metrics' (remove format: 'file' from report, change required!)
        bp5, impl5, assets5 = _base_loop('5')
        bp5['limits'] = {'attempts_by_node': {'train': 25}}
        bp5['nodes'].pop('legacy')
        bp5['nodes'].pop('approve_node')
        bp5['nodes']['init']['plan_nodes'] = ['train', 'wait_node']
        bp5['records'].pop('legacy.out')
        bp5['records'].pop('approve.out')
        impl5.pop('legacy')
        impl5.pop('approve_node')
        bp5['records']['shared.metrics'] = {
            'type': 'object',
            'properties': {
                'values': {'type': 'object', 'properties': {'loss': {'type': 'number'}}},
                'report': {'type': 'string'},  # No longer format='file'!
            },
            'required': ['values'],
        }
        bp5['nodes']['train'].update(
            label='训练 v5 (已改版)',
            description='v5 全新训练职责',
            instructions='v5 train instructions',
            readout=[{'label': '损失v5', 'path': 'outputs.metrics.values.loss'}],
            details=[{'title': '训练详情 v5', 'fields': [{'label': '损失v5', 'sources': [{'path': 'outputs.metrics.values.loss'}]}]}],
        )
        impl5['train']['options']['impl_a']['cwd'] = 'work_v5'
        impl5['train']['options']['impl_b']['cwd'] = 'work_v5'
        assets5['skills/handbook.md'] = (b'Handbook v5 content', False)
        assets5['skills/train.md'] = (b'Train skill v5 content', False)
        assets5.pop('skills/legacy.md')
        assets5.pop('work_v4/train_report_v4.txt')
        assets5.pop('work_v4/legacy_v4.txt')
        assets5['work_v5/train_report_v4.txt'] = (b'WRONG v5 file must never be served to v4 attempt', False)
        v5_key = self._install_pkg(bp5, impl5, assets5)

        # Apply hot-update v4 -> v5
        owner = self.platform.call('acquire_run', {'run_id': rid})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v5_key, 'token': owner['token']})
        RunTools(self.store, rid, owner['token']).call('finish', {})

        after = self.store.get(rid)
        # 1. Identity vs Contract Separation invariants:
        #    - ZERO $retained:* anywhere in tasks, executions, loop_definition, implementations, records
        #    - Live loop_definition & implementations belong 100% purely to v5
        self.assertEqual(set(after['loop_definition']['nodes']), {'init', 'train', 'wait_node'})
        self.assertEqual(set(after['implementations']), {'init', 'train', 'wait_node'})
        self.assertNotIn('legacy', after['loop_definition']['nodes'])
        self.assertNotIn('approve_node', after['loop_definition']['nodes'])
        self.assertNotIn('retained_nodes', after)
        for t in after['tasks'].values():
            self.assertFalse(t['spec']['node'].startswith('$retained:'), t)
            self.assertIn(t['contract_id'], after['historical_contracts'])
        for ex in after['executions']:
            self.assertFalse(ex['node'].startswith('$retained:'), ex)
            self.assertIn(ex['contract_id'], after['historical_contracts'])
            self.assertEqual(ex['loop_key'], v4_key)

        # 2. Multi-attempt task preserves distinct contracts for attempt 1 (impl_a) vs attempt 2 (impl_b)!
        ex1 = next(e for e in after['executions'] if e['id'] == attempt1['id'])
        ex2 = next(e for e in after['executions'] if e['id'] == attempt2_id)
        self.assertNotEqual(ex1['contract_id'], ex2['contract_id'])
        self.assertEqual(after['historical_contracts'][ex1['contract_id']]['implementation_id'], 'impl_a')
        self.assertEqual(after['historical_contracts'][ex2['contract_id']]['implementation_id'], 'impl_b')
        self.assertEqual(ex1['implementation']['prompt'], 'A v4 {{context}}')
        self.assertEqual(ex2['implementation']['prompt'], 'B v4 {{context}}')

        # 3. run_snapshot works across all 4 terminal states + active, with zero live-impl pollution
        snap = run_snapshot(self.store, after, None)
        by_tid = {t['task_id']: t for t in snap['tasks']}
        self.assertEqual(by_tid['legacy_done']['node'], 'legacy')
        self.assertEqual(by_tid['legacy_done']['label'], '旧评估 v4')
        self.assertEqual(by_tid['legacy_cancelled']['node'], 'legacy')
        self.assertEqual(by_tid['legacy_skipped']['node'], 'legacy')
        self.assertEqual(by_tid['legacy_stale']['node'], 'legacy')
        self.assertEqual(by_tid['train_retry']['label'], '训练 v4')
        self.assertEqual(set(snap['implementations']), {'init', 'train', 'wait_node'})

        # 4. read_task returns v4 contract (instructions, skills from v4 package, v4 output schema, impl_options)
        for tid, expected_instr, expected_skill in [
            ('legacy_done', 'v4 legacy instructions', 'Legacy skill v4 content'),
            ('legacy_cancelled', 'v4 legacy instructions', 'Legacy skill v4 content'),
            ('legacy_skipped', 'v4 legacy instructions', 'Legacy skill v4 content'),
            ('legacy_stale', 'v4 legacy instructions', 'Legacy skill v4 content'),
            ('train_retry', 'v4 train instructions', 'Train skill v4 content'),
        ]:
            info = self.platform.call('read_task', {'run_id': rid, 'task_id': tid})
            self.assertEqual(info['instructions'], expected_instr)
            self.assertEqual(Path(info['skills'][0]['resolved_path']).read_text(), expected_skill)
            if tid == 'train_retry':
                self.assertEqual(info['outputs']['metrics']['properties']['report'].get('format'), 'file')
                self.assertEqual(info['implementation_id'], 'impl_b')
                self.assertEqual(list(info['implementation_options']), ['impl_b'])

        # 5. Execution snapshot output_contract works for BOTH attempts AND deleted node
        self.assertEqual(timelines.node_for_attempt(after, ex1)['outputs']['metrics']['record_type'], 'shared.metrics')
        self.assertEqual(timelines.node_for_attempt(after, ex2)['outputs']['metrics']['record_type'], 'shared.metrics')
        leg_ex = next(e for e in after['executions'] if e['id'] == legacy_done_exec)
        self.assertEqual(timelines.node_for_attempt(after, leg_ex)['outputs']['result']['record_type'], 'legacy.out')

        # 6. /artifact resolves v4 schema & v4 package_root (never serves v5 file, preserves path boundary)
        train_bytes, train_pkg = _open_artifact_check(self.store, after, ex2, 'metrics', ['report'])
        self.assertEqual(train_bytes, b'v4 train artifact body')
        self.assertEqual(train_pkg, v4_key)
        legacy_bytes, legacy_pkg = _open_artifact_check(self.store, after, leg_ex, 'result', ['artifact'])
        self.assertEqual(legacy_bytes, b'v4 legacy artifact body')
        self.assertEqual(legacy_pkg, v4_key)
        # Path traversal still blocked
        tampered = copy.deepcopy(leg_ex)
        tampered['outputs'] = {'result': {'artifact': '../skills/handbook.md', 'score': 1}}
        with self.assertRaises(Invalid):
            _open_artifact_check(self.store, after, tampered, 'result', ['artifact'])

        # 7. run_workspace: preserves .metrics readout, file links, node_details, historical metadata, waiting approval schema, zero live graph/hooks pollution!
        ws_train = read_workspace(self.store, self.engine.timeline_runtime, rid, {'task': 'train_retry'})
        self.assertEqual(set(ws_train['loop_definition']['nodes']), {'init', 'train', 'wait_node'})
        ws_ex2 = next(e for e in ws_train['executions'] if e['id'] == attempt2_id)
        # .metrics auto-readout preserved (record_type kept native 'shared.metrics')
        readout_labels = {r['label']: r['value'] for r in ws_ex2['output_readout']}
        self.assertEqual(readout_labels.get('准确率v4'), 0.88)
        self.assertTrue(any(f.get('file', {}).get('name') == 'train_report_v4.txt' for f in ws_ex2.get('result_content', [])))
        self.assertEqual(ws_train['tasks']['train_retry']['node_details']['title'], '训练详情 v4')
        self.assertEqual(ws_train['historical_contracts'][ws_train['tasks']['train_retry']['contract_id']]['label'], '训练 v4')

        ws_legacy = read_workspace(self.store, self.engine.timeline_runtime, rid, {'task': 'legacy_done'})
        ws_leg_ex = next(e for e in ws_legacy['executions'] if e['id'] == legacy_done_exec)
        self.assertEqual({r['label']: r['value'] for r in ws_leg_ex['output_readout']}.get('旧分数'), 91.5)
        self.assertTrue(any(f.get('file', {}).get('name') == 'legacy_v4.txt' for f in ws_leg_ex.get('result_content', [])))
        self.assertEqual(ws_legacy['tasks']['legacy_done']['node_details']['title'], '旧评估面板')

        ws_approve = read_workspace(self.store, self.engine.timeline_runtime, rid, {'task': 'approve_active'})
        approve_cid = ws_approve['tasks']['approve_active']['contract_id']
        self.assertIn('approve.out', ws_approve['historical_contracts'][approve_cid]['records'])

        ws_hooks = read_workspace(self.store, self.engine.timeline_runtime, rid, {'tab': 'hooks'})
        self.assertEqual(set(ws_hooks['implementations']), {'init', 'train', 'wait_node'})

        # list_runs user_action shows v4 approval label
        listed = list_runs(self.store, run_ids=[rid])['runs'][0]
        self.assertEqual(listed['user_action']['label'], '旧审批 v4')

        # 8. run_facts: exact logical node, exact v4 label (not v5!), exact v4 version
        task_facts = {row['task_id']: row for row in run_facts.query(self.store, [rid], 'tasks')['items']}
        self.assertEqual((task_facts['train_retry']['node'], task_facts['train_retry']['label'], task_facts['train_retry']['version']), ('train', '训练 v4', '4'))
        self.assertEqual((task_facts['legacy_done']['node'], task_facts['legacy_done']['label'], task_facts['legacy_done']['version']), ('legacy', '旧评估 v4', '4'))
        attempt_facts = {row['execution_id']: row for row in run_facts.query(self.store, [rid], 'attempts')['items']}
        self.assertEqual((attempt_facts[attempt1['id']]['node'], attempt_facts[attempt1['id']]['label'], attempt_facts[attempt1['id']]['version']), ('train', '训练 v4', '4'))
        self.assertEqual((attempt_facts[attempt2_id]['node'], attempt_facts[attempt2_id]['label'], attempt_facts[attempt2_id]['version']), ('train', '训练 v4', '4'))
        self.assertEqual(run_facts.read_attempt(self.store, rid, attempt1['id'])['node'], 'train')

        # 9. Replay capture distinguishes attempt 1 (impl_a) vs attempt 2 (impl_b) with v4 baseline, and rejects missing target node
        cap1 = replay.capture_case(self.store, rid, 'train_retry', execution_id=attempt1['id'])
        doc1 = replay.read_case(self.store, cap1['case_id'])['case']
        self.assertEqual((doc1['node_id'], doc1['node_label']), ('train', '训练 v4'))
        self.assertEqual((doc1['source']['loop_key'], doc1['source']['implementation_id']), (v4_key, 'impl_a'))
        self.assertEqual((doc1['baseline']['loop_key'], doc1['baseline']['loop_version'], doc1['baseline']['implementation_id']), (v4_key, '4', 'impl_a'))
        self.assertEqual(doc1['snapshot']['task']['spec']['parameters'], {'lr': 0.01})

        cap2 = replay.capture_case(self.store, rid, 'train_retry', execution_id=attempt2_id)
        doc2 = replay.read_case(self.store, cap2['case_id'])['case']
        self.assertEqual((doc2['source']['implementation_id'], doc2['baseline']['implementation_id']), ('impl_b', 'impl_b'))
        self.assertEqual(doc2['snapshot']['task']['spec']['parameters'], {'lr': 0.005})

        cap_leg = replay.capture_case(self.store, rid, 'legacy_done')
        doc_leg = replay.read_case(self.store, cap_leg['case_id'])['case']
        self.assertEqual((doc_leg['node_id'], doc_leg['node_label'], doc_leg['baseline']['loop_version']), ('legacy', '旧评估 v4', '4'))
        rep_missing = replay.replay(self.store, key=v5_key, case_id=cap_leg['case_id'])
        self.assertEqual(rep_missing['results'][0]['error'], "Node 'legacy' not found in target Loop")

        # Missing artifact file in v4 fails cleanly (never looks in v5 package_root)
        missing_art = copy.deepcopy(ex2)
        missing_art['outputs'] = {'metrics': {'values': {'accuracy': 0.88}, 'report': 'only_in_v5.txt'}}
        with self.assertRaises(Invalid):
            _open_artifact_check(self.store, after, missing_art, 'metrics', ['report'])

        # 10. Retrying stale & cancelled deleted-node v4 tasks uses their frozen v4 contract + stamps contract_id & v4 loop_key at birth!
        owner = self.platform.call('acquire_run', {'run_id': rid})
        RunTools(self.store, rid, owner['token']).call('edit_tasks', {'changes': [
            {'tool': 'change_task', 'arguments': {'task_id': 'legacy_stale', 'operation': 'retry', 'reason': 'retry stale v4'}},
            {'tool': 'change_task', 'arguments': {'task_id': 'legacy_cancelled', 'operation': 'retry', 'reason': 'retry cancelled v4'}},
        ]})
        # Live boundary anti-pollution: cannot add_task or change_settings for deleted 'legacy'
        with self.assertRaises(Invalid):
            RunTools(self.store, rid, owner['token']).call('edit_tasks', {
                'action': 'add_task', 'node_id': 'legacy', 'key': 'forbidden', 'inputs': {'tag': {'literal': 'x'}},
            })
        with self.assertRaises(Invalid):
            RunTools(self.store, rid, owner['token']).call('control_run', {
                'action': 'change_settings', 'revision': self.store.get(rid)['settings']['revision'],
                'change': {'hooks': [{'id': 'h1', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'legacy'}}]},
            })
        RunTools(self.store, rid, owner['token']).call('finish', {})
        self.engine.tick(rid)

        retried = self.store.get(rid)
        new_stale_exec = next(e for e in retried['executions'] if e['id'] == retried['tasks']['legacy_stale']['execution_id'])
        self.assertEqual(new_stale_exec['node'], 'legacy')
        self.assertEqual(new_stale_exec['contract_id'], retried['tasks']['legacy_stale']['contract_id'])
        self.assertEqual(new_stale_exec['loop_key'], v4_key)
        self._complete_agent_attempt(rid, 'legacy_stale', {'result': {'artifact': 'legacy_v4.txt', 'score': 99.0}}, report_id='stale-ok')
        final = self.store.get(rid)
        self.assertEqual(final['records']['legacy_stale.result'][0]['type'], 'legacy.out')

    def test_v4_v5_v6_repeated_updates_dedup_reload_parity_overlay_and_multi_run_follow(self):
        """v4 -> v5 -> v6: no collision with same node+impl, dedup across many tasks, overlay pruning & reload parity, multi-Run follow isolation."""
        bp4, impl4, assets4 = _base_loop('4')
        bp4['limits'] = {'attempts_by_node': {'train': 25}}
        bp4['nodes']['train'].pop('label')  # No explicit label in v4!
        bp4['nodes']['train'].pop('details')  # No details in v4; v5 adds details within same Loop ID!
        impl4['train']['options']['impl_a']['command'] = [sys.executable, '-c', 'pass']
        v4_key = self._install_pkg(bp4, impl4, assets4)

        # Register an executor and create Run with BOTH run_config overlay AND agent_executor
        self.engine.executors.register({'id': 'worker-optb', 'name': 'Worker OptB', 'owner': 'test', 'receiver_revision': 2})
        run_cfg = {
            'bindings': {'train': 'impl_b', 'legacy': 'default'},
            'implementations': {'legacy': {'default': {'timeout': 45}}, 'train': {'impl_b': {'timeout': 120}}},
            'skill_addendum': {'legacy': 'v4 legacy addendum', 'train': 'keep train addendum'},
            'agent_models': {'default': 'model-default', 'nodes': {'legacy': 'model-old', 'train': 'model-keep'}},
        }
        run = self.store.create(v4_key, 'v4-v5-v6 run', run_config=run_cfg, agent_executor='worker-optb')
        rid = run['id']
        self.engine.tick(rid)

        # Create 10 identical v4 train tasks (should deduplicate to ONE contract entry!) + 1 pending v4 train task dispatched under v5
        specs = [task_spec(f't4_{i}', 'train', inputs={'cfg': {'literal': f'c{i}'}}, outputs={'metrics': f't4_{i}.metrics'}) for i in range(10)]
        specs.append(task_spec('t4_delayed', 'train', inputs={'cfg': {'literal': 'delayed'}}, outputs={'metrics': 't4_delayed.metrics'}, after=['t4_0']))
        self._complete_agent_attempt(rid, 'init', {'out': {'seed': 'ok'}}, tasks=specs)
        self.engine.tick(rid)

        # v5: delete 'legacy', keep 'train' with SAME implementation ('impl_b') but DIFFERENT instructions/label/schema!
        bp5, impl5, assets5 = _base_loop('5')
        bp5['limits'] = {'attempts_by_node': {'train': 25}}
        bp5['nodes'].pop('legacy')
        bp5['nodes']['init']['plan_nodes'] = ['train', 'wait_node', 'approve_node']
        bp5['records'].pop('legacy.out')
        impl5.pop('legacy')
        bp5['nodes']['train'].update(label='训练 v5', instructions='v5 changed instructions')
        impl5['train']['options']['impl_a']['command'] = [sys.executable, '-c', 'pass']
        assets5['skills/train.md'] = (b'Train skill v5', False)
        v5_key = self._install_pkg(bp5, impl5, assets5)

        # Apply v4 -> v5 and verify in-memory vs Store.get() reload parity!
        with self.store.edit(rid) as cur:
            run_methods.apply(self.store, cur, v5_key)
            in_mem = copy.deepcopy(cur)
        reloaded = self.store.get(rid)
        self.assertEqual(in_mem['loop_definition'], reloaded['loop_definition'])
        self.assertEqual(in_mem['implementations'], reloaded['implementations'])
        self.assertEqual(in_mem['configuration'], reloaded['configuration'])
        self.assertEqual(in_mem['historical_contracts'], reloaded['historical_contracts'])
        self.assertEqual(reloaded.get('run_overlay'), {'agent_executor': 'worker-optb'})
        self.assertEqual(reloaded['implementations']['train']['options']['impl_a'].get('executor'), 'worker-optb')

        # Surviving overlay keys kept; deleted 'legacy' overlay keys pruned cleanly
        overlay = reloaded['configuration']['run_overlay']
        self.assertNotIn('legacy', overlay.get('bindings', {}))
        self.assertNotIn('legacy', overlay.get('implementations', {}))
        self.assertNotIn('legacy', overlay.get('skill_addendum', {}))
        self.assertNotIn('legacy', overlay.get('agent_models', {}).get('nodes', {}))
        self.assertEqual(overlay['bindings']['train'], 'impl_b')
        self.assertEqual(overlay['skill_addendum']['train'], 'keep train addendum')
        self.assertEqual(overlay['agent_models']['nodes']['train'], 'model-keep')
        self.assertEqual(reloaded['loop_definition']['skill_addendum']['train'], 'keep train addendum')

        # Deduplication: 10 started v4 train tasks share ONE contract_id (not 10!)
        t4_cids = {reloaded['tasks'][f't4_{i}']['contract_id'] for i in range(10)}
        self.assertEqual(len(t4_cids), 1)
        v4_train_cid = next(iter(t4_cids))

        # Complete t4_0 so t4_delayed (bound to v4) dispatches UNDER v5 -> must be born with v4 contract_id & v4 loop_key!
        self._complete_agent_attempt(rid, 't4_0', {'metrics': {'values': {'accuracy': 0.9}, 'report': 'train_report_v4.txt', 'summary': 'v4 inherited details'}})
        # Same-Loop node_details inheritance: v4 had no details, v5 added details -> read_workspace displays v5's panel for t4_0!
        ws_t4 = read_workspace(self.store, self.engine.timeline_runtime, rid, {'task': 't4_0'})
        self.assertEqual(ws_t4['tasks']['t4_0']['node_details']['title'], '训练详情 v4')
        self.engine.tick(rid)
        cur5 = self.store.get(rid)
        delayed_exec = next(e for e in cur5['executions'] if e['task_id'] == 't4_delayed')
        self.assertEqual(delayed_exec['loop_key'], v4_key)
        self.assertEqual(delayed_exec['contract_id'], cur5['tasks']['t4_delayed']['contract_id'])

        # Schedule a brand-new v5 train task with the SAME impl_b
        owner = self.platform.call('acquire_run', {'run_id': rid})
        t5_id = RunTools(self.store, rid, owner['token']).call('edit_tasks', {
            'action': 'add_task', 'node_id': 'train', 'key': 'v5-job', 'inputs': {'cfg': {'literal': 'from-v5'}},
        })['tasks'][0]['id']
        RunTools(self.store, rid, owner['token']).call('finish', {})
        self.engine.tick(rid)
        self.assertEqual(self.store.get(rid)['tasks'][t5_id].get('contract_id'), None)

        # v6: change train instructions & label AGAIN while keeping impl_b!
        bp6, impl6, assets6 = copy.deepcopy(bp5), copy.deepcopy(impl5), copy.deepcopy(assets5)
        bp6['version'] = '6'
        bp6['nodes']['train'].update(label='训练 v6', instructions='v6 changed instructions')
        assets6['skills/train.md'] = (b'Train skill v6', False)
        v6_key = self._install_pkg(bp6, impl6, assets6)

        owner = self.platform.call('acquire_run', {'run_id': rid})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v6_key, 'token': owner['token']})
        RunTools(self.store, rid, owner['token']).call('finish', {})

        after6 = self.store.get(rid)
        # v4 and v5 contracts NEVER collide or overwrite each other!
        v5_train_cid = after6['tasks'][t5_id]['contract_id']
        self.assertNotEqual(v4_train_cid, v5_train_cid)
        self.assertEqual(after6['historical_contracts'][v4_train_cid]['node']['instructions'], 'v4 train instructions')
        self.assertEqual(after6['historical_contracts'][v5_train_cid]['node']['instructions'], 'v5 changed instructions')
        self.assertEqual(after6['loop_definition']['nodes']['train']['instructions'], 'v6 changed instructions')
        # t4_delayed attempt dispatched during v5 STILL keeps loop_key == v4_key after v5 -> v6!
        delayed_exec_6 = next(e for e in after6['executions'] if e['id'] == delayed_exec['id'])
        self.assertEqual(delayed_exec_6['loop_key'], v4_key)
        # run_facts: v4 task without explicit label does NOT inherit v5/v6 label!
        facts_t = {r['task_id']: r for r in run_facts.query(self.store, [rid], 'tasks')['items']}
        self.assertEqual((facts_t['t4_0']['label'], facts_t['t4_0']['version']), ('train', '4'))
        self.assertEqual((facts_t[t5_id]['label'], facts_t[t5_id]['version']), ('训练 v5', '5'))

        # Multi-Run follow_loop_updates isolation: one incompatible Run does not block another compatible Run
        run_a = self.store.create(v6_key, 'follow-blocked')
        run_b = self.store.create(v6_key, 'follow-ok')
        self.engine.tick(run_a['id'])
        self.engine.tick(run_b['id'])
        # Put an active wait_node (which routes to 'follow_plan') on run_a, while run_b has no active wait_node
        self._complete_agent_attempt(run_a['id'], 'init', {'out': {'seed': 'a'}}, tasks=[
            task_spec('active_wait', 'wait_node', inputs={}, outputs={'res': 'active_wait.res'}),
        ])
        self.engine.tick(run_a['id'])
        for r_id in (run_a['id'], run_b['id']):
            ow = self.platform.call('acquire_run', {'run_id': r_id})
            self.platform.call('control_run', {'action': 'update_method', 'run_id': r_id, 'follow': True, 'token': ow['token']})
            RunTools(self.store, r_id, ow['token']).call('finish', {})

        # Publish v7 deleting 'follow_plan' -> run_a skipped atomically, run_b updated to v7!
        bp7, impl7, assets7 = copy.deepcopy(bp6), copy.deepcopy(impl6), copy.deepcopy(assets6)
        bp7['version'] = '7'
        bp7['nodes']['wait_node']['routes'] = []
        bp7['plans'].pop('follow_plan')
        v7_key = self._install_pkg(bp7, impl7, assets7, publish=True)

        after_a = self.store.get(run_a['id'])
        after_b = self.store.get(run_b['id'])
        self.assertEqual(after_a['loop_key'], v6_key)
        self.assertTrue(any(h['kind'] == 'method_update_skipped' and 'follow_plan' in h['message'] for h in after_a['history']))
        self.assertEqual(after_b['loop_key'], v7_key)

    def test_flow_agent_disable_fire_commit_and_reenable_without_overwrite(self):
        """$flow_agent disabled -> retained route fires & commits -> re-enabled with new impl -> never overwritten."""
        bp4, impl4, assets4 = _base_loop('4')
        bp4['flow_agent'] = {'kind': 'agent', 'prompt': 'FLOW V4 {{context}}'}
        bp4['nodes']['wait_node']['routes'] = [{'id': 'decide-route', 'event': 'completed', 'flow_agent': True, 'instructions': 'Decide from v4'}]
        v4_key = self._install_pkg(bp4, impl4, assets4)

        run = self.store.create(v4_key, 'flow-agent lifecycle')
        rid = run['id']
        self.engine.tick(rid)
        self._complete_agent_attempt(rid, 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('w1', 'wait_node', inputs={}, outputs={'res': 'w1.res'}),
        ])
        self.engine.tick(rid)

        # v5: disable flow_agent completely
        bp5, impl5, assets5 = copy.deepcopy(bp4), copy.deepcopy(impl4), copy.deepcopy(assets4)
        bp5['version'] = '5'
        bp5['flow_agent'] = None
        bp5['nodes']['wait_node']['routes'] = []
        assets5['skills/handbook.md'] = (b'Handbook v5', False)
        v5_key = self._install_pkg(bp5, impl5, assets5)

        owner = self.platform.call('acquire_run', {'run_id': rid})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v5_key, 'token': owner['token']})
        RunTools(self.store, rid, owner['token']).call('finish', {})

        mid = self.store.get(rid)
        self.assertNotIn('$flow_agent', mid['loop_definition']['nodes'])
        self.assertIn(mid['tasks']['w1']['flow_agent_contract_id'], mid['historical_contracts'])

        # Complete w1 under v5 -> retained flow_agent route fires!
        self.engine.event(rid, 'evt-1', 'v4_evt', {'res': {'note': 'done'}}, key='k1')
        self.engine.tick(rid)
        self.engine.tick(rid)
        after_fire = self.store.get(rid)
        dec_task = next(t for t in after_fire['tasks'].values() if t['origin'].get('flow_agent'))
        self.assertEqual(dec_task['spec']['node'], '$flow_agent')
        self.assertEqual(dec_task['status'], 'decision')
        self.assertIsNone(scope_for(after_fire, dec_task))

        # run_snapshot marks it kind='decision'; task_material gets v4 handbook + pure v5 available_nodes
        snap = run_snapshot(self.store, after_fire, None)
        dec_snap = next(t for t in snap['tasks'] if t['task_id'] == dec_task['id'])
        self.assertEqual(dec_snap['kind'], 'decision')
        dec_exec = next(e for e in after_fire['executions'] if e['id'] == dec_task['execution_id'])
        mat = task_material(self.store, after_fire, dec_exec)
        self.assertIn('Handbook v4 content', mat['handbook']['text'])
        self.assertEqual(set(mat['available_nodes']), {'init', 'train', 'legacy', 'wait_node', 'approve_node'})
        self.assertEqual(dec_exec['implementation']['prompt'], 'FLOW V4 {{context}}')

        # Active $flow_agent blocks continue_from if worker_active!
        with self.store.edit(rid) as cur:
            next(e for e in cur['executions'] if e['id'] == dec_exec['id'])['worker_active'] = 'live-proc'
        with self.assertRaises(Conflict):
            self.store.create(v5_key, 'blocked continue', timeline_id=after_fire['timeline_id'], continue_run_id=rid)
        with self.store.edit(rid) as cur:
            next(e for e in cur['executions'] if e['id'] == dec_exec['id']).pop('worker_active')

        # Commit decision via RunTools
        ow = self.platform.call('acquire_run', {'run_id': rid, 'task_id': dec_task['id']})
        self.assertIsNone(ow['scope_task'])
        rt = RunTools(self.store, rid, ow['token'])
        rt.call('report_task', {
            'task_id': dec_task['id'], 'report_id': 'dec-ok', 'event': 'completed',
            'envelope': {'outputs': {'decision': {'conclusion': 'proceed'}}},
        })
        rt.call('finish', {})
        self.assertEqual(self.store.get(rid)['tasks'][dec_task['id']]['status'], 'completed')

        # v6: RE-ENABLE flow_agent with brand-new implementation -> must NEVER be overwritten by v4!
        bp6, impl6, assets6 = copy.deepcopy(bp4), copy.deepcopy(impl4), copy.deepcopy(assets4)
        bp6['version'] = '6'
        bp6['flow_agent'] = {'kind': 'agent', 'prompt': 'FLOW V6 NEW {{context}}'}
        impl6['wait_node']['options']['default']['event'] = 'v6_evt'
        bp6['nodes']['wait_node']['routes'] = [{'id': 'decide-v6', 'event': 'completed', 'flow_agent': True}]
        v6_key = self._install_pkg(bp6, impl6, assets6)

        ow2 = self.platform.call('acquire_run', {'run_id': rid})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v6_key, 'token': ow2['token']})
        w2 = RunTools(self.store, rid, ow2['token']).call('edit_tasks', {
            'action': 'add_task', 'node_id': 'wait_node', 'key': 'w2', 'inputs': {},
        })['tasks'][0]['id']
        RunTools(self.store, rid, ow2['token']).call('finish', {})

        after6 = self.store.get(rid)
        self.assertEqual(after6['implementations']['$flow_agent']['options']['default']['prompt'], 'FLOW V6 NEW {{context}}')
        self.engine.tick(rid)
        self.engine.event(rid, 'evt-2', 'v6_evt', {'res': {'note': 'done-6'}}, key='k1')
        self.engine.tick(rid)
        self.engine.tick(rid)
        after6_fire = self.store.get(rid)
        v6_dec = next(t for t in after6_fire['tasks'].values() if t['origin'].get('flow_agent', {}).get('task_id') == w2)
        v6_dec_exec = next(e for e in after6_fire['executions'] if e['id'] == v6_dec['execution_id'])
        self.assertIsNone(v6_dec.get('contract_id'))
        self.assertEqual(v6_dec_exec['implementation']['prompt'], 'FLOW V6 NEW {{context}}')
        # Earlier v4 decision still reads v4 contract
        self.assertEqual(self.platform.call('read_task', {'run_id': rid, 'task_id': dec_task['id']})['implementation']['prompt'], 'FLOW V4 {{context}}')

    def test_incompatible_active_route_rejected_atomically_and_late_duplicate_reports(self):
        """Missing or broken plan in new Loop rejects apply() atomically; compatible plan fires once on duplicate report."""
        bp4, impl4, assets4 = _base_loop('4')
        v4_key = self._install_pkg(bp4, impl4, assets4)
        run = self.store.create(v4_key, 'route-check')
        rid = run['id']
        self.engine.tick(rid)
        self._complete_agent_attempt(rid, 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('w1', 'wait_node', inputs={}, outputs={'res': 'w1.res'}),
        ])
        self.engine.tick(rid)
        snapshot_before = self.store.get(rid)

        # Case A: v5 deletes 'follow_plan' -> atomic rejection naming route & plan
        bp_del, impl_del, assets_del = copy.deepcopy(bp4), copy.deepcopy(impl4), copy.deepcopy(assets4)
        bp_del['version'] = '5-del'
        bp_del['nodes']['wait_node']['routes'] = []
        bp_del['plans'].pop('follow_plan')
        k_del = self._install_pkg(bp_del, impl_del, assets_del)
        owner = self.platform.call('acquire_run', {'run_id': rid})
        with self.assertRaises(Conflict) as ctx_a:
            self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': k_del, 'token': owner['token']})
        self.assertIn('after-wait', str(ctx_a.exception))
        self.assertIn('follow_plan', str(ctx_a.exception))
        # Run state completely untouched
        self.assertEqual(self.store.get(rid)['loop_key'], v4_key)
        self.assertEqual(self.store.get(rid)['tasks'], snapshot_before['tasks'])

        # Case B: v5 keeps 'follow_plan' name but adds a new required parameter 'extra_req' -> atomic rejection!
        bp_bad, impl_bad, assets_bad = copy.deepcopy(bp4), copy.deepcopy(impl4), copy.deepcopy(assets4)
        bp_bad['version'] = '5-bad-params'
        bp_bad['plans']['follow_plan']['parameters'] = {
            'type': 'object',
            'properties': {'tag': {'type': 'string'}, 'extra_req': {'type': 'string'}},
            'required': ['tag', 'extra_req'],
        }
        bp_bad['nodes']['wait_node']['routes'][0]['values'] = {'tag': 'ok', 'extra_req': 'yes'}
        k_bad = self._install_pkg(bp_bad, impl_bad, assets_bad)
        with self.assertRaises(Conflict) as ctx_b:
            self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': k_bad, 'token': owner['token']})
        self.assertIn('after-wait', str(ctx_b.exception))
        self.assertIn('follow_plan', str(ctx_b.exception))
        self.assertEqual(self.store.get(rid)['loop_key'], v4_key)

        # Case C: v5 keeps compatible 'follow_plan' (updating step parameter to v5 value) -> succeeds, fires once on duplicate report!
        bp_ok, impl_ok, assets_ok = copy.deepcopy(bp4), copy.deepcopy(impl4), copy.deepcopy(assets4)
        bp_ok['version'] = '5-ok'
        bp_ok['plans']['follow_plan']['steps']['step1']['parameters'] = {'lr': 0.123}
        k_ok = self._install_pkg(bp_ok, impl_ok, assets_ok)
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': k_ok, 'token': owner['token']})
        RunTools(self.store, rid, owner['token']).call('finish', {})

        # Late report + duplicate report_id must arrange the downstream v5 task exactly once
        cur = self.store.get(rid)
        w1_exec = next(e for e in cur['executions'] if e['task_id'] == 'w1')
        rep = {'event': 'completed', 'report_id': 'late-rep-1', 'envelope': {'outputs': {'res': {'note': 'late'}}}}
        with self.store.edit(rid) as run_edit:
            e_edit = next(e for e in run_edit['executions'] if e['id'] == w1_exec['id'])
            r1 = self.engine.timeline_runtime.report_in_run(run_edit, e_edit, rep, 'event')
            r2 = self.engine.timeline_runtime.report_in_run(run_edit, e_edit, rep, 'event')
        self.assertTrue(r1['accepted'])
        self.assertTrue(r2['duplicate'])
        done = self.store.get(rid)
        routed = [t for t in done['tasks'].values() if t['origin'].get('route_id') == 'after-wait']
        self.assertEqual(len(routed), 1)
        self.assertIsNone(routed[0].get('contract_id'))  # New arrangement uses v5!
        self.assertEqual(routed[0]['spec']['parameters'], {'lr': 0.123})

    def test_budgets_completion_rule_dependencies_continue_delete_protection_and_transfer(self):
        """Verify completed_counts, completion_rule, attempts_by_node, dependencies, output_records, continue_from, delete protection, and export/import."""
        bp4, impl4, assets4 = _base_loop('4')
        v4_key = self._install_pkg(bp4, impl4, assets4)
        run = self.store.create(v4_key, 'invariants-run')
        rid = run['id']
        self.engine.tick(rid)

        # Run 2 v4 train tasks (attempts_by_node['train'] == 3) + 1 v4 legacy task feeding a downstream train task
        self._complete_agent_attempt(rid, 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('leg1', 'legacy', inputs={'tag': {'literal': 'L1'}}, outputs={'result': 'leg1.result'}),
            task_spec('tr1', 'train', inputs={'cfg': {'literal': 'T1'}}, outputs={'metrics': 'tr1.metrics'}, after=['leg1']),
            task_spec('tr2', 'train', inputs={'cfg': {'literal': 'T2'}}, outputs={'metrics': 'tr2.metrics'}),
        ])
        self.engine.tick(rid)
        self._complete_agent_attempt(rid, 'leg1', {'result': {'artifact': 'legacy_v4.txt', 'score': 80}})
        self._complete_agent_attempt(rid, 'tr2', {'metrics': {'values': {'accuracy': 0.75}, 'report': 'train_report_v4.txt'}})
        self.engine.tick(rid)
        self._complete_agent_attempt(rid, 'tr1', {'metrics': {'values': {'accuracy': 0.85}, 'report': 'train_report_v4.txt'}})

        # Hot-update to v5 (delete 'legacy'), THEN hot-update to v5_unused (zero tasks), THEN v6
        bp5, impl5, assets5 = copy.deepcopy(bp4), copy.deepcopy(impl4), copy.deepcopy(assets4)
        bp5['version'] = '5'
        bp5['nodes'].pop('legacy')
        bp5['nodes']['init']['plan_nodes'] = ['train', 'wait_node', 'approve_node']
        bp5['records'].pop('legacy.out')
        impl5.pop('legacy')
        v5_key = self._install_pkg(bp5, impl5, assets5)

        bp5_unused = copy.deepcopy(bp5)
        bp5_unused['version'] = '5-unused'
        v5_unused_key = self._install_pkg(bp5_unused, impl5, assets5)

        bp6 = copy.deepcopy(bp5)
        bp6['version'] = '6'
        v6_key = self._install_pkg(bp6, impl5, assets5)

        owner = self.platform.call('acquire_run', {'run_id': rid})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v5_key, 'token': owner['token']})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v5_unused_key, 'token': owner['token']})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v6_key, 'token': owner['token']})

        # Delete protection:
        # - v4 CANNOT be deleted even though ALL v4 tasks were already completed!
        with self.assertRaises(Conflict):
            manage_loop(self.store, key=v4_key, delete=True)
        # - Archiving v4 IS allowed and historical reads still work
        manage_loop(self.store, key=v4_key, archived=True)
        self.assertEqual(self.platform.call('read_task', {'run_id': rid, 'task_id': 'leg1'})['node_id'], 'legacy')
        # - v5_unused (zero tasks ever ran under it) CAN be deleted cleanly!
        self.assertTrue(manage_loop(self.store, key=v5_unused_key, delete=True)['deleted'])

        # Dependencies & output_records preserved with native business types
        after = self.store.get(rid)
        self.assertEqual(task_dependencies(after)['tr1'], ['leg1'])
        self.assertEqual(timelines.output_records(after, after['tasks']['tr1'])['metrics']['type'], 'shared.metrics')
        self.assertEqual(timelines.output_records(after, after['tasks']['leg1'])['result']['type'], 'legacy.out')

        # completed_counts has true logical keys only (zero synthetic aliases, zero-count for uncompleted current nodes)
        counts = timelines.completed_counts(after, after['tasks'].values(), lambda t: t['spec']['node'])
        self.assertEqual(counts['train'], 2)
        self.assertEqual(counts['legacy'], 1)
        self.assertEqual(counts['wait_node'], 0)
        self.assertFalse(any(k.startswith('$retained:') for k in counts))

        # attempts_by_node budget counts v4 attempts (2) + 1 v6 attempt = 3 -> 4th train task hits budget!
        rt = RunTools(self.store, rid, owner['token'])
        t3 = rt.call('edit_tasks', {'action': 'add_task', 'node_id': 'train', 'key': 'tr3', 'inputs': {'cfg': {'literal': 'T3'}}})['tasks'][0]['id']
        t4 = rt.call('edit_tasks', {'action': 'add_task', 'node_id': 'train', 'key': 'tr4', 'inputs': {'cfg': {'literal': 'T4'}}})['tasks'][0]['id']
        rt.call('finish', {})
        self.engine.tick(rid)
        cur = self.store.get(rid)
        self.assertEqual(cur['tasks'][t3]['status'], 'decision')
        self.assertEqual(cur['tasks'][t4]['status'], 'fault')
        self.assertIn('budget', cur['tasks'][t4]['budget_error'])

        # Same-version continue_from (v6 -> v6) AND cross-version continue_from (v6 -> v7) on a hot-updated Run with deleted v4 nodes!
        # Complete active decision task t3 so continue_from proceeds cleanly
        self._complete_agent_attempt(rid, t3, {'metrics': {'values': {'accuracy': 0.91}, 'report': 'train_report_v4.txt'}})
        cur = self.store.get(rid)

        same_cont = self.store.create(v6_key, 'same-ver-continue', timeline_id=cur['timeline_id'], continue_run_id=rid)
        self.assertEqual(same_cont['tasks']['leg1']['spec']['node'], 'legacy')
        self.assertIn(same_cont['tasks']['leg1']['contract_id'], same_cont['historical_contracts'])
        self.assertEqual(self.platform.call('read_task', {'run_id': same_cont['id'], 'task_id': 'leg1'})['instructions'], 'v4 legacy instructions')

        bp7 = copy.deepcopy(bp6)
        bp7['version'] = '7'
        v7_key = self._install_pkg(bp7, impl5, assets5)
        cross_cont = self.store.create(v7_key, 'cross-ver-continue', timeline_id=same_cont['timeline_id'], continue_run_id=same_cont['id'])
        self.assertEqual(cross_cont['tasks']['leg1']['spec']['node'], 'legacy')
        self.assertEqual(cross_cont['tasks']['leg1']['contract_id'], same_cont['tasks']['leg1']['contract_id'])
        self.assertEqual(self.platform.call('read_task', {'run_id': cross_cont['id'], 'task_id': 'leg1'})['instructions'], 'v4 legacy instructions')

        # completion_rule evaluates logical completed count on continued Run
        ow3 = self.platform.call('acquire_run', {'run_id': cross_cont['id']})
        RunTools(self.store, cross_cont['id'], ow3['token']).call('control_run', {
            'action': 'change_settings',
            'revision': self.store.get(cross_cont['id'])['settings']['revision'],
            'change': {'completion_rule': {'op': 'ge', 'args': [{'path': 'completed.train'}, 2]}},
        })
        RunTools(self.store, cross_cont['id'], ow3['token']).call('finish', {})
        self.engine.tick(cross_cont['id'])
        self.assertEqual(self.store.get(cross_cont['id'])['status'], 'completed')

        # Timeline export/import preserves native business result types after hot-updates
        exported = export_timeline(self.store, cur['timeline_id'])['document']
        result_types = {r['id']: r['type'] for r in exported['results']}
        self.assertEqual(result_types['tr1.metrics'], 'shared.metrics')
        self.assertEqual(result_types['leg1.result'], 'legacy.out')
        imported = import_timeline(self.store, exported, 'req-import-1')
        self.assertFalse(imported['duplicate'])

    def test_frontend_workspace_notifications_terminal_and_hooks_render_historical_contracts_cleanly(self):
        """End-to-end verification that frontend JS helpers render historical deleted/modified nodes with zero errors or graph pollution."""
        import subprocess
        bp4, impl4, assets4 = _base_loop('4')
        v4_key = self._install_pkg(bp4, impl4, assets4)
        run = self.store.create(v4_key, 'web-render-test')
        rid = run['id']
        self.engine.tick(rid)
        self._complete_agent_attempt(rid, 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('legacy_done', 'legacy', inputs={'tag': {'literal': 'done'}}, outputs={'result': 'legacy_done.result'}),
            task_spec('approve_active', 'approve_node', inputs={}, outputs={'verdict': 'approve_active.verdict'}),
        ])
        self.engine.tick(rid)
        self._complete_agent_attempt(rid, 'legacy_done', {'result': {'artifact': 'legacy_v4.txt', 'score': 95.0}})

        bp5, impl5, assets5 = _base_loop('5')
        bp5['nodes'].pop('legacy')
        bp5['nodes'].pop('approve_node')
        bp5['nodes']['init']['plan_nodes'] = ['train', 'wait_node']
        bp5['records'].pop('legacy.out')
        bp5['records'].pop('approve.out')
        impl5.pop('legacy')
        impl5.pop('approve_node')
        v5_key = self._install_pkg(bp5, impl5, assets5)
        owner = self.platform.call('acquire_run', {'run_id': rid})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': rid, 'key': v5_key, 'token': owner['token']})
        RunTools(self.store, rid, owner['token']).call('finish', {})

        ws_approve = read_workspace(self.store, self.engine.timeline_runtime, rid, {'task': 'approve_active'})
        ws_hooks = read_workspace(self.store, self.engine.timeline_runtime, rid, {'tab': 'hooks'})

        js_check = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const wsApprove = JSON.parse(process.argv[1]);
const wsHooks = JSON.parse(process.argv[2]);
const ctx = vm.createContext({
  run: wsApprove,
  wsApprove,
  wsHooks,
  assert,
  esc: v => String(v ?? ''),
  pretty: v => JSON.stringify(v),
  labels: {completed: '已完成', approval: '等你确认', executing: '执行中', waiting: '等待中'},
  badge: s => `[${s}]`,
  routeHash: r => `#run/${r.id}/task/${r.task}`,
  TaskHistory: {readings: () => []},
  nodePurposeHTML: n => n?.description ? `<p>${n.description}</p>` : '',
  lifecycleOf: c => c?.lifecycle || {},
  lifecycleName: x => x,
  lifecycleEventName: (c, e) => e,
  lifecycleEvents: {},
  chosenImplementation: (item, id) => item.implementations?.[id]?.options?.[item.implementations?.[id]?.default],
  hasTransitionCondition: () => false,
});
const appSrc = fs.readFileSync('loop_anything/web/app.js', 'utf8');
vm.runInContext(appSrc.slice(appSrc.indexOf('const nodeLabel ='), appSrc.indexOf('async function api(')), ctx);
vm.runInContext(fs.readFileSync('loop_anything/web/run_cockpit.js', 'utf8'), ctx);
const wsSrc = fs.readFileSync('loop_anything/web/workspace.js', 'utf8');
vm.runInContext(wsSrc.slice(wsSrc.indexOf('const taskTime='), wsSrc.indexOf('function taskCard(')), ctx);
const lgSrc = fs.readFileSync('loop_anything/web/loop_graph.js', 'utf8');
vm.runInContext(lgSrc.slice(lgSrc.indexOf('function nodeNotices('), lgSrc.indexOf('function nodeSignalsHTML(')), ctx);
vm.runInContext(lgSrc.slice(lgSrc.indexOf('function noticeScheduleHTML('), lgSrc.indexOf('function nodeInputRows(')), ctx);
const notifSrc = fs.readFileSync('loop_anything/web/notifications.js', 'utf8');
vm.runInContext(notifSrc.slice(notifSrc.indexOf('function notificationCards('), notifSrc.indexOf('function waitDetails(')), ctx);

vm.runInContext(`
  assert.equal(taskLabel(wsApprove.tasks.legacy_done), '旧评估 v4');
  assert.equal(taskLabel(wsApprove.tasks.approve_active), '旧审批 v4');
  assert.equal(taskNode(wsApprove.tasks.legacy_done).description, 'v4 旧评估说明');

  const approveAttempt = wsApprove.executions.find(e => e.task_id === 'approve_active');
  assert.equal(attemptNode(approveAttempt).label, '旧审批 v4');
  assert.ok(attemptNode(approveAttempt).outputs.verdict);
  assert.ok(attemptRecords(approveAttempt)['approve.out']);

  // Historical task readout uses frozen contract readout without crashing
  const legAttempt = wsApprove.executions.find(e => e.task_id === 'legacy_done');
  const ro = taskReadout({tasks: wsApprove.tasks.legacy_done, attempts: [legAttempt]}, legAttempt);
  assert.equal(ro[0].label, '旧分数');
  assert.equal(ro[0].value, 95);

  // Notification card for deleted historical task shows v4 label cleanly
  wsApprove.notifications = [{id: 'n1', tasks: 'legacy_done', message: 'Check legacy', status: 'delivered', route: 'workspace', at: 1700000000}];
  const nHtml = notificationCards();
  assert.ok(nHtml.includes('旧评估 v4'));

  // Unified Cockpit preserves historical v4 contract labels on legacy tasks and exposes historical_contracts audit
  const cockpitModel = RunCockpit.adaptRunToCockpit(wsApprove);
  assert.ok(cockpitModel.delivery.historicalContracts.length > 0);
  assert.ok(cockpitModel.hardFaults.some(f => f.taskId === 'approve_active' && f.title === '旧审批 v4'));
  assert.ok(!cockpitModel.livePulse.activeTasks.some(t => t.label === '旧评估 v4'));

  // Hooks tab noticeScheduleHTML must NOT render ghost rows for deleted v4 nodes
  const hooksHtml = noticeScheduleHTML(wsHooks, wsHooks.settings.bindings || {});
  assert.ok(!hooksHtml.includes('旧评估 v4'));
  assert.ok(!hooksHtml.includes('旧审批 v4'));
`, ctx);
"""
        proc = subprocess.run(['node', '-e', js_check, json.dumps(ws_approve), json.dumps(ws_hooks)],
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_cross_run_continuation_fires_source_plan_and_reported_tasks_with_frozen_contracts(self):
        """Cross-Run continuation onto a different Loop fires source Run's original plan and preserves logical node IDs."""
        bp1, impl1, assets1 = _base_loop('1')
        bp1['plans']['follow_plan']['steps']['step1']['inputs']['cfg'] = {'literal': 'from-source-v1'}
        k1 = self._install_pkg(bp1, impl1, assets1)
        old = self.store.create(k1, 'source-run')
        self.engine.tick(old['id'])
        self._complete_agent_attempt(old['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('w_orig', 'wait_node', inputs={}, outputs={'res': 'w_orig.res'}),
        ])
        self.engine.tick(old['id'])

        # Target Loop has a different ID, renames follow_plan, and removes wait_node's route
        bp2, impl2, assets2 = _base_loop('2')
        bp2['id'] = 'other-loop-id'
        bp2['plans']['renamed_plan'] = bp2['plans'].pop('follow_plan')
        bp2['nodes']['wait_node']['routes'] = []
        k2 = self._install_pkg(bp2, impl2, assets2)

        new = self.store.create(k2, 'continued-other-loop', timeline_id=old['timeline_id'], continue_run_id=old['id'])
        self.engine.tick(new['id'])
        # Complete wait_node on original Run -> proxy completes on new Run -> fires source Run's 'follow_plan'!
        self.engine.event(old['id'], 'evt-cont', 'v4_evt', {'res': {'note': 'done'}}, key='k1')
        self.engine.tick(old['id'])
        self.engine.tick(new['id'])
        self.engine.tick(new['id'])
        done = self.store.get(new['id'])
        follow = next(e for e in done['executions'] if e['node'] == 'train')
        self.assertIn(follow['contract_id'], done['historical_contracts'])
        self.assertEqual(follow['loop_key'], k1)
        self.assertEqual(follow['inputs']['cfg'], 'from-source-v1')
        self.assertEqual(done['tasks']['w_orig']['status'], 'completed')

    def test_verifier_regressions_hooks_pbg_pruning_plan_dry_run_cross_run_guards_and_flow_agent_after_delete(self):
        """Regression tests for verifier findings #1-#5:
        1) settings.hooks & pre_burn_gate pruning on deleted nodes (never bricks change_settings or widens gate);
        2) _validate_active_routes rejects renamed values keys, broken step params/schemas (both static & dynamic);
        3) Cross-Run reported_tasks & prepare_routes reject malformed specs cleanly (Invalid) and unknown implementation IDs;
        4) continue_from freezes $flow_agent when target disables flow_agent so firing works even after delete_run(source);
        5) file_snapshots never swallows Conflict on missing historical contract.
        """
        from loop_anything.packaging import file_snapshots
        from loop_anything.runtime.run_library import delete_run

        # --- Case 1: hooks & pre_burn_gate referencing deleted node pruned safely ---
        bp4, impl4, assets4 = _base_loop('4')
        v4_key = self._install_pkg(bp4, impl4, assets4)
        run1 = self.store.create(v4_key, 'hooks-pbg-prune')
        r1 = run1['id']
        self.engine.tick(r1)
        ow = self.platform.call('acquire_run', {'run_id': r1})
        rt = RunTools(self.store, r1, ow['token'])
        rt.call('control_run', {
            'action': 'change_settings',
            'revision': self.store.get(r1)['settings']['revision'],
            'change': {
                'hooks': [
                    {'id': 'h-del', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'legacy'}},
                    {'id': 'h-keep', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'train'}},
                    {'id': 'h-task', 'action': 'pause', 'phase': 'before', 'frequency': 'once', 'target': {'tasks': 'init'}},
                ],
                'pre_burn_gate': {'enabled': True, 'seconds': 60, 'nodes': ['legacy']},
            },
        })
        bp5, impl5, assets5 = _base_loop('5')
        bp5['nodes'].pop('legacy')
        bp5['nodes']['init']['plan_nodes'] = ['train', 'wait_node', 'approve_node']
        bp5['records'].pop('legacy.out')
        impl5.pop('legacy')
        v5_key = self._install_pkg(bp5, impl5, assets5)
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r1, 'key': v5_key, 'token': ow['token']})
        after1 = self.store.get(r1)
        self.assertEqual([h['id'] for h in after1['settings']['hooks']], ['h-keep', 'h-task'])
        # Emptied pre_burn_gate.nodes must disable the gate instead of widening to all nodes!
        self.assertIs(after1['settings']['pre_burn_gate'].get('enabled'), False)
        self.assertNotIn('nodes', after1['settings']['pre_burn_gate'])
        # Subsequent change_settings succeeds cleanly (not bricked by stale deleted-node hook!)
        rt.call('control_run', {
            'action': 'change_settings',
            'revision': after1['settings']['revision'],
            'change': {'termination_signal': 'done-after-prune'},
        })
        rt.call('finish', {})

        # Partial pre_burn_gate.nodes pruning keeps surviving node and stays enabled
        run1b = self.store.create(v4_key, 'pbg-partial-prune')
        r1b = run1b['id']
        self.engine.tick(r1b)
        ow1b = self.platform.call('acquire_run', {'run_id': r1b})
        RunTools(self.store, r1b, ow1b['token']).call('control_run', {
            'action': 'change_settings',
            'revision': self.store.get(r1b)['settings']['revision'],
            'change': {'pre_burn_gate': {'enabled': True, 'seconds': 60, 'nodes': ['legacy', 'train']}},
        })
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r1b, 'key': v5_key, 'token': ow1b['token']})
        RunTools(self.store, r1b, ow1b['token']).call('finish', {})
        pbg_b = self.store.get(r1b)['settings']['pre_burn_gate']
        self.assertIs(pbg_b['enabled'], True)
        self.assertEqual(pbg_b['nodes'], ['train'])

        # Fix #3: pre_burn_gate with nodes=['legacy'] AND tasks=['init'] keeps gate enabled for 'init' after deleting 'legacy'
        run1c = self.store.create(v4_key, 'pbg-tasks-survive')
        r1c = run1c['id']
        self.engine.tick(r1c)
        ow1c = self.platform.call('acquire_run', {'run_id': r1c})
        RunTools(self.store, r1c, ow1c['token']).call('control_run', {
            'action': 'change_settings',
            'revision': self.store.get(r1c)['settings']['revision'],
            'change': {'pre_burn_gate': {'enabled': True, 'seconds': 60, 'nodes': ['legacy'], 'tasks': ['init']}},
        })
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r1c, 'key': v5_key, 'token': ow1c['token']})
        RunTools(self.store, r1c, ow1c['token']).call('finish', {})
        after1c = self.store.get(r1c)
        pbg_c = after1c['settings']['pre_burn_gate']
        self.assertIs(pbg_c['enabled'], True)
        self.assertNotIn('nodes', pbg_c)
        self.assertEqual(pbg_c['tasks'], ['init'])
        self.assertIsNotNone(self.engine.timeline_runtime._soft_gate_spec(after1c, after1c['tasks']['init']))

        # --- Case 2: Simplified structural _validate_active_routes (#1 bool schema + #5 no false rejections) ---
        bp_s4, impl_s4, assets_s4 = _base_loop('4')
        bp_s4['plans']['bool_true_plan'] = {
            'parameters': True,
            'steps': {
                'base': {'node': 'train', 'inputs': {'cfg': {'literal': 'ok'}}},
                'opt': {
                    'node': 'train',
                    'when': {'path': 'values.fresh'},
                    'inputs': {'cfg': {'literal': {'$': 'values.opt_cfg'}}},
                },
            },
        }
        bp_s4['nodes']['wait_node']['routes'] = [
            {
                'id': 'r-bool-and-valid', 'event': 'completed', 'plan': 'bool_true_plan',
                'values': {'fresh': False, 'lit_path': {'path': 'values.not_a_ref'}},
                'steps': {'base': {'implementation': ''}},
            },
        ]
        ks4 = self._install_pkg(bp_s4, impl_s4, assets_s4)
        rs_a = self.store.create(ks4, 'follow-bool-true')
        rs_b = self.store.create(ks4, 'follow-peer')
        for r_item in (rs_a, rs_b):
            self.engine.tick(r_item['id'])
            ow_tmp = self.platform.call('acquire_run', {'run_id': r_item['id']})
            self.platform.call('control_run', {'action': 'update_method', 'run_id': r_item['id'], 'follow': True, 'token': ow_tmp['token']})
            RunTools(self.store, r_item['id'], ow_tmp['token']).call('finish', {})
        self._complete_agent_attempt(rs_a['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('w_bool', 'wait_node', inputs={}, outputs={'res': 'w_bool.res'}),
        ])
        self.engine.tick(rs_a['id'])

        # Publishing v5 with parameters: True + when=False + implementation="" + literal {"path": ...} succeeds for BOTH Runs!
        bp_s5 = copy.deepcopy(bp_s4)
        bp_s5['version'] = '5-bool-true'
        ks5 = self._install_pkg(bp_s5, impl_s4, assets_s4, publish=True)
        self.assertEqual(self.store.get(rs_a['id'])['loop_key'], ks5)
        self.assertEqual(self.store.get(rs_b['id'])['loop_key'], ks5)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM published_methods WHERE key=?', (ks5,)).fetchone()[0], 1)

        # Structural rejections still reject atomically: parameters=False, unknown step override, undeclared additionalProperties=False key
        ow_sa = self.platform.call('acquire_run', {'run_id': rs_a['id']})
        bp_s6_false = copy.deepcopy(bp_s5)
        bp_s6_false['version'] = '6-bool-false'
        bp_s6_false['plans']['bool_true_plan']['parameters'] = False
        ks6_false = self._install_pkg(bp_s6_false, impl_s4, assets_s4)
        with self.assertRaises(Conflict) as exc_false:
            self.platform.call('control_run', {'action': 'update_method', 'run_id': rs_a['id'], 'key': ks6_false, 'token': ow_sa['token']})
        self.assertIn('bool_true_plan', str(exc_false.exception))

        bp_s6_step = copy.deepcopy(bp_s5)
        bp_s6_step['version'] = '6-missing-step'
        bp_s6_step['plans']['bool_true_plan']['steps'].pop('base')
        bp_s6_step['nodes']['wait_node']['routes'][0]['steps'] = {}
        ks6_step = self._install_pkg(bp_s6_step, impl_s4, assets_s4)
        with self.assertRaises(Conflict) as exc_step:
            self.platform.call('control_run', {'action': 'update_method', 'run_id': rs_a['id'], 'key': ks6_step, 'token': ow_sa['token']})
        self.assertIn('base', str(exc_step.exception))

        bp_s6_extra = copy.deepcopy(bp_s5)
        bp_s6_extra['version'] = '6-extra-key'
        bp_s6_extra['plans']['bool_true_plan']['parameters'] = {
            'type': 'object', 'properties': {'fresh': {'type': 'boolean'}}, 'additionalProperties': False,
        }
        bp_s6_extra['nodes']['wait_node']['routes'][0]['values'] = {'fresh': False}
        ks6_extra = self._install_pkg(bp_s6_extra, impl_s4, assets_s4)
        with self.assertRaises(Conflict) as exc_extra:
            self.platform.call('control_run', {'action': 'update_method', 'run_id': rs_a['id'], 'key': ks6_extra, 'token': ow_sa['token']})
        self.assertIn('lit_path', str(exc_extra.exception))
        self.assertEqual(self.store.get(rs_a['id'])['loop_key'], ks5)
        RunTools(self.store, rs_a['id'], ow_sa['token']).call('finish', {})

        # --- Case 3: Cross-Run reported_tasks rejects malformed spec cleanly & nonexistent implementation ---
        bp_c1, impl_c1, assets_c1 = _base_loop('1')
        kc1 = self._install_pkg(bp_c1, impl_c1, assets_c1)
        old_c = self.store.create(kc1, 'src-reported')
        self.engine.tick(old_c['id'])
        self._complete_agent_attempt(old_c['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('tr_planned', 'train', inputs={'cfg': {'literal': 'x'}}, outputs={'metrics': 'tr_planned.metrics'}),
        ])
        bp_c2 = copy.deepcopy(bp_c1)
        bp_c2['id'] = 'other-reported-loop'
        bp_c2['version'] = '2'
        kc2 = self._install_pkg(bp_c2, impl_c1, assets_c1)
        new_c = self.store.create(kc2, 'cont-reported', timeline_id=old_c['timeline_id'], continue_run_id=old_c['id'])
        self.engine.tick(new_c['id'])
        cur_c = self.store.get(new_c['id'])
        tr_exec = next(e for e in cur_c['executions'] if e['task_id'] == 'tr_planned')
        tr_rt = RunTools(self.store, new_c['id'], tr_exec['token'])
        # 3a: Malformed reported task missing 'id' raises clean Invalid (not raw KeyError/AttributeError)
        with self.assertRaises(Invalid):
            tr_rt.call('report_task', {
                'task_id': 'tr_planned', 'report_id': 'bad-missing-id', 'event': 'completed',
                'envelope': {'outputs': {'metrics': {'values': {'accuracy': 0.9}, 'report': 'train_report_v4.txt'}},
                             'tasks': [{'node': 'train', 'inputs': {'cfg': {'literal': 'a'}}, 'outputs': {'metrics': {'id': 'm1'}}}]},
            })
        # 3b: Nonexistent implementation in cross-Run reported task raises Invalid (never silently accepted!)
        with self.assertRaises(Invalid):
            tr_rt.call('report_task', {
                'task_id': 'tr_planned', 'report_id': 'bad-impl', 'event': 'completed',
                'envelope': {'outputs': {'metrics': {'values': {'accuracy': 0.9}, 'report': 'train_report_v4.txt'}},
                             'tasks': [task_spec('bad_child', 'train', inputs={'cfg': {'literal': 'a'}},
                                                 outputs={'metrics': 'bad_child.metrics'}, implementation='nonexistent_impl')]},
            })

        # --- Case 4: continue_from preserves $flow_agent when target disables it and source Run is deleted ---
        bp_f4, impl_f4, assets_f4 = _base_loop('4')
        bp_f4['flow_agent'] = {'kind': 'agent', 'prompt': 'FLOW CONT V4 {{context}}'}
        bp_f4['nodes']['wait_node']['routes'] = [{'id': 'fa-r', 'event': 'completed', 'flow_agent': True}]
        kf4 = self._install_pkg(bp_f4, impl_f4, assets_f4)
        src_fa = self.store.create(kf4, 'src-flow-cont')
        self.engine.tick(src_fa['id'])
        # Schedule w_planned (status='planned', NOT dispatched yet)
        self._complete_agent_attempt(src_fa['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('w_planned', 'wait_node', inputs={}, outputs={'res': 'w_planned.res'}),
        ])
        bp_f5, impl_f5, assets_f5 = copy.deepcopy(bp_f4), copy.deepcopy(impl_f4), copy.deepcopy(assets_f4)
        bp_f5['version'] = '5-no-fa'
        bp_f5['flow_agent'] = None
        bp_f5['nodes']['wait_node']['routes'] = []
        kf5 = self._install_pkg(bp_f5, impl_f5, assets_f5)
        cont_fa = self.store.create(kf5, 'cont-no-fa', timeline_id=src_fa['timeline_id'], continue_run_id=src_fa['id'])
        # Mark superseded source Run ended and delete it (succeeds because w_planned had no active continuation_source!)
        with self.store.edit(src_fa['id']) as ended_src:
            ended_src['status'] = 'terminated'
        delete_run(self.store, src_fa['id'])
        # Now tick cont_fa to dispatch w_planned, complete it -> $flow_agent route must fire cleanly!
        self.engine.tick(cont_fa['id'])
        self.engine.event(cont_fa['id'], 'evt-fa-cont', 'v4_evt', {'res': {'note': 'ok'}}, key='k1')
        self.engine.tick(cont_fa['id'])
        self.engine.tick(cont_fa['id'])
        after_fa = self.store.get(cont_fa['id'])
        dec_fa = next(t for t in after_fa['tasks'].values() if t['origin'].get('flow_agent'))
        self.assertEqual(dec_fa['spec']['node'], '$flow_agent')
        self.assertEqual(dec_fa['status'], 'decision')
        dec_fa_exec = next(e for e in after_fa['executions'] if e['id'] == dec_fa['execution_id'])
        self.assertEqual(dec_fa_exec['implementation']['prompt'], 'FLOW CONT V4 {{context}}')

        # --- Case 5: file_snapshots never swallows Conflict('Missing historical contract') ---
        broken_run = copy.deepcopy(after_fa)
        broken_exec = copy.deepcopy(dec_fa_exec)
        broken_exec['contract_id'] = 'hc_nonexistent_contract_id'
        with self.assertRaises(Conflict):
            file_snapshots.discover_targets_for_execution(self.store, broken_run, broken_exec)

    def test_codex_triaged_fixes_bindings_settings_overlay_counts_idempotency_bool_schema_artifact_and_replay(self):
        """Regression tests for triaged surgical fixes #4, #7, #9, #10, #13, #15, #16, #17."""
        from loop_anything.interfaces.run_results import display_results
        from loop_anything.interfaces.server import resolve_artifact_file

        # --- Fix #4: explicit bindings[node]=None preserved across hot-update (never reverts to auto-executing default) ---
        bp4, impl4, assets4 = _base_loop('4')
        k4 = self._install_pkg(bp4, impl4, assets4)
        bp5, impl5, assets5 = _base_loop('5')
        k5 = self._install_pkg(bp5, impl5, assets5)
        r_bind = self.store.create(k4, 'null-binding-run')
        self.engine.tick(r_bind['id'])
        ow_b = self.platform.call('acquire_run', {'run_id': r_bind['id']})
        rt_b = RunTools(self.store, r_bind['id'], ow_b['token'])
        rt_b.call('control_run', {
            'action': 'change_settings',
            'revision': self.store.get(r_bind['id'])['settings']['revision'],
            'change': {'bindings': {'train': None}},
        })
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r_bind['id'], 'key': k5, 'token': ow_b['token']})
        after_b = self.store.get(r_bind['id'])
        self.assertIn('train', after_b['settings']['bindings'])
        self.assertIsNone(after_b['settings']['bindings']['train'])
        rt_b.call('edit_tasks', {'action': 'add_task', 'key': 'tr-unbound', 'node_id': 'train', 'inputs': {'cfg': {'literal': 'x'}}})
        rt_b.call('finish', {})
        self.engine.tick(r_bind['id'])
        tr_unbound = next(t for t in self.store.get(r_bind['id'])['tasks'].values() if t['spec']['node'] == 'train')
        self.assertEqual(tr_unbound['status'], 'blocked')
        self.assertTrue(any(w.get('reason') == 'missing_implementation' for w in tr_unbound['wait_reasons']))

        # --- Fix #7: same-name node switching agent->approval resets global_agent_node/fallback_node cleanly ---
        bp_g4, impl_g4, assets_g4 = _base_loop('4')
        bp_g4['nodes']['helper'] = {
            'label': 'Helper Agent', 'instructions': 'help', 'inputs': {},
            'outputs': {'out': {'record_type': 'init.out'}},
        }
        impl_g4['helper'] = {'default': 'default', 'options': {'default': {'kind': 'agent', 'prompt': 'HELP {{context}}'}}}
        bp_g4['global_agent_node'] = 'helper'
        bp_g4['fallback_node'] = 'helper'
        kg4 = self._install_pkg(bp_g4, impl_g4, assets_g4)
        bp_g5, impl_g5, assets_g5 = copy.deepcopy(bp_g4), copy.deepcopy(impl_g4), copy.deepcopy(assets_g4)
        bp_g5['version'] = '5-helper-approval'
        bp_g5['global_agent_node'] = None
        bp_g5['fallback_node'] = None
        impl_g5['helper'] = {'default': 'default', 'options': {'default': {'kind': 'approval'}}}
        kg5 = self._install_pkg(bp_g5, impl_g5, assets_g5)
        r_g = self.store.create(kg4, 'kind-switch-settings')
        self.engine.tick(r_g['id'])
        ow_g = self.platform.call('acquire_run', {'run_id': r_g['id']})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r_g['id'], 'key': kg5, 'token': ow_g['token']})
        after_g = self.store.get(r_g['id'])
        self.assertIsNone(after_g['settings'].get('global_agent_node'))
        self.assertIsNone(after_g['settings'].get('fallback_node'))
        # Subsequent unrelated change_settings must succeed (not fail with "must name a declared Agent node")
        RunTools(self.store, r_g['id'], ow_g['token']).call('control_run', {
            'action': 'change_settings',
            'revision': after_g['settings']['revision'],
            'change': {'termination_signal': 'ok-after-kind-switch'},
        })
        RunTools(self.store, r_g['id'], ow_g['token']).call('finish', {})

        # --- Fix #9: same-loop_key continuation preserves source task's run_overlay cwd ---
        r_ov_src = self.store.create(
            k4, 'overlay-src',
            run_config={'implementations': {'init': {'default': {'cwd': 'original-dir'}}}},
        )
        r_ov_cont = self.store.create(
            k4, 'overlay-cont',
            timeline_id=r_ov_src['timeline_id'],
            continue_run_id=r_ov_src['id'],
        )
        cont_init = r_ov_cont['tasks']['init']
        self.assertIn(cont_init['contract_id'], r_ov_cont['historical_contracts'])
        self.assertEqual(r_ov_cont['historical_contracts'][cont_init['contract_id']]['implementation'].get('cwd'), 'original-dir')
        self.engine.tick(r_ov_cont['id'])
        init_exec = next(e for e in self.store.get(r_ov_cont['id'])['executions'] if e['task_id'] == 'init')
        self.assertEqual(init_exec['implementation'].get('cwd'), 'original-dir')

        # --- Fix #10: deleted node with assertion `completed.<node> == 0` commits its first completion cleanly ---
        bp_a4, impl_a4, assets_a4 = _base_loop('4')
        bp_a4['nodes']['legacy']['assertions'] = [
            {'message': 'first legacy must see completed.legacy == 0',
             'test': {'op': 'eq', 'args': [{'path': 'completed.legacy'}, 0]}},
        ]
        ka4 = self._install_pkg(bp_a4, impl_a4, assets_a4)
        bp_a5, impl_a5, assets_a5 = _base_loop('5')
        bp_a5['nodes'].pop('legacy')
        bp_a5['nodes']['init']['plan_nodes'] = ['train', 'wait_node', 'approve_node']
        bp_a5['records'].pop('legacy.out')
        impl_a5.pop('legacy')
        ka5 = self._install_pkg(bp_a5, impl_a5, assets_a5)
        r_a = self.store.create(ka4, 'deleted-zero-count-assertion')
        self.engine.tick(r_a['id'])
        self._complete_agent_attempt(r_a['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('leg_first', 'legacy', inputs={'tag': {'literal': 'L0'}}, outputs={'result': 'leg_first.result'}),
        ])
        self.engine.tick(r_a['id'])
        ow_a = self.platform.call('acquire_run', {'run_id': r_a['id']})
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r_a['id'], 'key': ka5, 'token': ow_a['token']})
        RunTools(self.store, r_a['id'], ow_a['token']).call('finish', {})
        # Completing leg_first AFTER v5 deleted 'legacy' must see completed.legacy == 0 and commit!
        self._complete_agent_attempt(r_a['id'], 'leg_first', {'result': {'artifact': 'legacy_v4.txt', 'score': 99.0}})
        self.assertEqual(self.store.get(r_a['id'])['tasks']['leg_first']['status'], 'completed')

        # --- Fix #13: add_task key idempotency survives hot-update version bump ---
        r_id = self.store.create(k4, 'idempotent-task-key')
        self.engine.tick(r_id['id'])
        ow_i = self.platform.call('acquire_run', {'run_id': r_id['id']})
        rt_i = RunTools(self.store, r_id['id'], ow_i['token'])
        req_add = {'action': 'add_task', 'key': 'same-key-1', 'node_id': 'train', 'inputs': {'cfg': {'literal': 'v'}}}
        first_res = rt_i.call('edit_tasks', req_add)
        self.platform.call('control_run', {'action': 'update_method', 'run_id': r_id['id'], 'key': k5, 'token': ow_i['token']})
        frozen_cid = self.store.get(r_id['id'])['tasks'][first_res['tasks'][0]['id']]['contract_id']
        self.assertIsNotNone(frozen_cid)
        second_res = rt_i.call('edit_tasks', req_add)
        self.assertEqual(second_res['tasks'][0]['id'], first_res['tasks'][0]['id'])
        self.assertEqual(self.store.get(r_id['id'])['tasks'][first_res['tasks'][0]['id']]['contract_id'], frozen_cid)
        rt_i.call('finish', {})

        # --- Fix #15: boolean `true` record schema renders workspace & display_results without crashing ---
        bp_b4, impl_b4, assets_b4 = _base_loop('4')
        bp_b4['records']['legacy.out'] = True
        kb4 = self._install_pkg(bp_b4, impl_b4, assets_b4)
        r_bool = self.store.create(kb4, 'bool-record-schema')
        self.engine.tick(r_bool['id'])
        self._complete_agent_attempt(r_bool['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('leg_bool', 'legacy', inputs={'tag': {'literal': 'b'}}, outputs={'result': 'leg_bool.result'}),
        ])
        self.engine.tick(r_bool['id'])
        self._complete_agent_attempt(r_bool['id'], 'leg_bool', {'result': {'summary': 'anything goes'}})
        ws_bool = read_workspace(self.store, self.engine.timeline_runtime, r_bool['id'], {'task': 'leg_bool'})
        self.assertEqual(ws_bool['tasks']['leg_bool']['status'], 'completed')
        readings, content = display_results(bp_b4['nodes']['legacy'], bp_b4['records'], {'result': {'summary': 'ok'}})
        self.assertIsInstance(readings, list)
        self.assertIsInstance(content, list)

        # --- Fix #16: continuation proxy `/artifact` serves file from original producer's cwd subdir (and enforces boundary) ---
        bp_p4, impl_p4, assets_p4 = _base_loop('4')
        impl_p4['train']['options']['impl_a']['cwd'] = 'subdir'
        assets_p4['report.pdf'] = (b'WRONG_ROOT_PDF', False)
        assets_p4['subdir/report.pdf'] = (b'RIGHT_SUBDIR_PDF', False)
        kp4 = self._install_pkg(bp_p4, impl_p4, assets_p4)
        r_psrc = self.store.create(kp4, 'artifact-src')
        self.engine.tick(r_psrc['id'])
        self._complete_agent_attempt(r_psrc['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('tr_art', 'train', inputs={'cfg': {'literal': 'a'}}, outputs={'metrics': 'tr_art.metrics'}),
        ])
        self.engine.tick(r_psrc['id'])
        # Continue into a second Run while tr_art is in-flight
        r_pcont = self.store.create(k5, 'artifact-cont', timeline_id=r_psrc['timeline_id'], continue_run_id=r_psrc['id'])
        # Complete tr_art in source Run (writing relative 'report.pdf' inside subdir)
        self._complete_agent_attempt(r_psrc['id'], 'tr_art', {'metrics': {'values': {'accuracy': 0.9}, 'report': 'report.pdf'}})
        self.engine.tick(r_pcont['id'])
        after_pcont = self.store.get(r_pcont['id'])
        proxy_exec = next(e for e in after_pcont['executions'] if e['task_id'] == 'tr_art')
        origin_meta = proxy_exec['continuation_record_refs']['metrics']['artifact_origin']
        self.assertEqual(origin_meta, {'loop_key': kp4, 'cwd': 'subdir'})
        # Call server.py resolve_artifact_file directly (the exact /api/runs/<id>/artifact code path)
        target_ok = resolve_artifact_file(self.store, after_pcont, proxy_exec, 'metrics', ['report'])
        self.assertEqual(target_ok.read_bytes(), b'RIGHT_SUBDIR_PDF')
        # Path traversal '../report.pdf' outside subdir MUST still be blocked!
        bad_proxy = copy.deepcopy(proxy_exec)
        bad_proxy['outputs']['metrics']['report'] = '../report.pdf'
        with self.assertRaises(Invalid):
            resolve_artifact_file(self.store, after_pcont, bad_proxy, 'metrics', ['report'])

        # --- Fix #17: cross-Loop continued attempt replay case indexes source loop_id & loop_name ---
        bp_alpha, impl_alpha, assets_alpha = _base_loop('4')
        bp_alpha['id'] = 'loop-alpha'
        bp_alpha['name'] = 'Alpha Loop'
        k_alpha = self._install_pkg(bp_alpha, impl_alpha, assets_alpha)
        bp_beta, impl_beta, assets_beta = _base_loop('1')
        bp_beta['id'] = 'loop-beta'
        bp_beta['name'] = 'Beta Loop'
        k_beta = self._install_pkg(bp_beta, impl_beta, assets_beta)
        r_alpha = self.store.create(k_alpha, 'alpha-src')
        self.engine.tick(r_alpha['id'])
        self._complete_agent_attempt(r_alpha['id'], 'init', {'out': {'seed': 'ok'}}, tasks=[
            task_spec('tr_alpha', 'train', inputs={'cfg': {'literal': 'alpha'}}, outputs={'metrics': 'tr_alpha.metrics'}),
        ])
        r_beta = self.store.create(k_beta, 'beta-cont', timeline_id=r_alpha['timeline_id'], continue_run_id=r_alpha['id'])
        self.engine.tick(r_beta['id'])
        self._complete_agent_attempt(r_beta['id'], 'tr_alpha', {'metrics': {'values': {'accuracy': 0.91}, 'report': 'train_report_v4.txt'}})
        tr_alpha_exec = next(e for e in self.store.get(r_beta['id'])['executions'] if e['task_id'] == 'tr_alpha')
        cap = replay.capture_case(self.store, r_beta['id'], 'tr_alpha', execution_id=tr_alpha_exec['id'])
        doc_alpha = replay.read_case(self.store, cap['case_id'])['case']
        self.assertEqual(doc_alpha['loop_id'], 'loop-alpha')
        self.assertEqual(doc_alpha['loop_name'], 'Alpha Loop')
        self.assertEqual(doc_alpha['source']['loop_key'], k_alpha)
        self.assertEqual(doc_alpha['baseline']['loop_version'], '4')
        listed = replay.list_cases(self.store, loop_id='loop-alpha')['cases']
        self.assertTrue(any(c['id'] == cap['case_id'] for c in listed))


if __name__ == '__main__':
    unittest.main()
