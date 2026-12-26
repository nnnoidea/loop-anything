"""Tests for remote-executor file snapshots, central-override replay, and Loop optimization facts."""
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging import file_snapshots
from loop_anything.runtime import run_facts
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.timeline_plan import add_task


HTTP_HELPER_HEADER = """
import json, os, pathlib, re, sys, urllib.request
def parse_ctx(prompt):
    m = re.search(r'Run context:\\s*(\\{.*\\})', prompt, re.S)
    return json.loads(m.group(1))
def call_tool(ctx, tool, arguments):
    args = dict(run_id=ctx['run_id'], token=ctx['token'], **arguments)
    if tool == 'report_task' and 'task_id' not in args:
        args['task_id'] = ctx['task_id']
    req = urllib.request.Request(
        ctx['platform_url'] + '/api/tools',
        data=json.dumps({'tool': tool, 'arguments': args}).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        res = json.loads(resp.read().decode('utf-8'))
    assert res.get('ok'), res
    return res
""".strip()


class _BaseTempTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == 'nt'))
        self.addCleanup(self.tmp.cleanup)
        if os.name == 'nt':
            self.addCleanup(gc.collect)
        self.root = Path(self.tmp.name).resolve() if os.name == 'nt' else Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'central.sqlite3')
        self.store.identity_dir = self.root / 'identity'
        self.tools = PlatformTools(self.store)


class RemoteExecutorSnapshotTests(_BaseTempTestCase):
    def _register_executor(self, engine, exec_id='teammate-box'):
        engine.executors.register({
            'id': exec_id,
            'name': 'Teammate Workstation',
            'owner': 'teammate',
            'machine': 'workstation-1',
            'capacity': 2,
            'receiver_revision': 2,
            'accept_kinds': ['agent', 'command', 'external'],
        })

    def test_remote_executor_captures_before_and_after_shared_snapshots_and_skips_private_paths(self):
        shared_kb = self.root / 'nas_shared_kb'
        shared_kb.mkdir()
        (shared_kb / 'state.yaml').write_text('stage: r1\nscore: 0.70\n', encoding='utf-8')
        kb_skill = shared_kb / 'SKILL.md'
        kb_skill.write_text('Read state.yaml before deciding.', encoding='utf-8')

        shared_metrics = self.root / 'nas_metrics.json'
        shared_metrics.write_text('{"f1": 0.70, "source": "shared_nas"}\n', encoding='utf-8')

        private_cwd = str(self.root / 'client_private_missing_repo')
        private_ref = str(self.root / 'client_private_missing_file.txt')

        self.tools.call('resources', {
            'action': 'set', 'resource_id': 'shared-kb', 'revision': 0,
            'name': 'Shared KB', 'location': str(shared_kb), 'skill': str(kb_skill),
        })

        bp = {
            'schema_version': 2, 'id': 'team-loop', 'name': 'Team Loop', 'version': '1',
            'handbook': {'instructions': 'Use shared KB to decide next step.'},
            'records': {'decision': {'type': 'object'}},
            'nodes': {
                'decide': {
                    'label': 'Decide', 'instructions': 'Decide next step.',
                    'resources': ['shared-kb'],
                    'inputs': {
                        'metrics_file': {'type': 'string'},
                        'private_note': {'type': 'string'},
                    },
                    'outputs': {'decision': {'record_type': 'decision'}},
                },
            },
            'entry': 'decide',
            'seed': {
                'id': 'd-remote-1', 'node': 'decide',
                'inputs': {
                    'metrics_file': {'literal': str(shared_metrics)},
                    'private_note': {'literal': private_ref},
                },
                'outputs': {'decision': {'id': 'd-remote-1.decision'}},
            },
        }
        impls = {
            'decide': {
                'options': {
                    'default': {
                        'kind': 'agent',
                        'command': ['/nonexistent/teammate/agent-cli'],
                        'cwd': private_cwd,
                    },
                },
                'default': 'default',
            },
        }
        loop_key = self.store.publish(bp, impls)['key']

        engine = Engine(self.store)
        self.addCleanup(engine.close)
        self._register_executor(engine, 'teammate-box')

        started = self.tools.call('start_run', {
            'request_id': 'remote-snap-1', 'key': loop_key, 'title': 'Teammate Remote Run',
            'agent_executor': 'teammate-box',
        })
        run_id = started['run_id']
        engine.tick(run_id)

        # Wait until the durable remote executor call is queued (deferred via RemotePending)
        deadline = time.time() + 10
        jobs = []
        while time.time() < deadline:
            jobs = engine.executors.calls()
            cur = self.store.get(run_id)
            if jobs and cur['executions'] and jobs[0]['id'] in engine.executors.waiting:
                break
            time.sleep(0.02)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        cur = self.store.get(run_id)
        exec_doc = cur['executions'][0]
        exec_id = exec_doc['id']

        # Before snapshot must already be captured on central server, skipping client-private paths
        before_snap = file_snapshots.read_execution_snapshot(self.store, run_id, exec_id, 'before')
        self.assertIsNotNone(before_snap)
        self.assertEqual(before_snap['source'], 'execution_before')
        self.assertEqual(before_snap.get('executor'), 'teammate-box')
        self.assertEqual(len(before_snap['roots']), 1)
        self.assertIn('state.yaml', before_snap['roots'][0]['files'])
        self.assertTrue(any(r['path'] == private_cwd and r['reason'] == 'missing' for r in before_snap['skipped_roots']))
        self.assertEqual([f['path'] for f in before_snap['files']], [str(shared_metrics)])

        # After snapshot must NOT exist while remote job is still pending
        self.assertIsNone(file_snapshots.read_execution_snapshot(self.store, run_id, exec_id, 'after'))

        # Simulate remote execution writing to shared NAS + reporting completion via central API
        (shared_kb / 'state.yaml').write_text('stage: r2\nscore: 0.86\n', encoding='utf-8')
        (shared_kb / 'decision_summary.md').write_text('Switched to distilled data.\n', encoding='utf-8')
        rt = RunTools(self.store, run_id, exec_doc['token'])
        rt.call('report_task', {
            'task_id': 'd-remote-1', 'report_id': 'rep-remote-1', 'event': 'completed',
            'envelope': {'outputs': {'decision': {'action': 'distill', 'score': 0.86}}},
        })
        rt.call('finish', {})

        # Report remote process exit -> engine.resume_remote runs execute(..., reconnect=True)
        engine.executors.report(job['id'], job['token'], {
            'state': 'completed',
            'sequence': 1,
            'result': {'returncode': 0, 'stdout': '', 'stderr': ''},
        })
        deadline = time.time() + 10
        while time.time() < deadline:
            after_snap = file_snapshots.read_execution_snapshot(self.store, run_id, exec_id, 'after')
            latest = self.store.get(run_id)
            if after_snap is not None and not latest['executions'][0].get('worker_active'):
                break
            time.sleep(0.02)
        self.assertEqual(self.store.get(run_id)['tasks']['d-remote-1']['status'], 'completed')

        after_snap = file_snapshots.read_execution_snapshot(self.store, run_id, exec_id, 'after')
        self.assertIsNotNone(after_snap)
        self.assertEqual(after_snap['source'], 'execution_after')
        self.assertEqual(after_snap.get('executor'), 'teammate-box')
        self.assertIn('decision_summary.md', after_snap['roots'][0]['files'])

        # Capturing an eval case preserves executor metadata and baseline file changes
        cap = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': run_id, 'task_id': 'd-remote-1', 'name': 'Remote teammate decision',
        })
        doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': cap['case_id']})['case']
        self.assertEqual(doc['source']['executor'], 'teammate-box')
        self.assertEqual(doc['snapshot']['files']['source'], 'execution_before')
        changes = {(Path(c['path']).name, c['kind']) for c in doc['baseline']['file_changes']}
        self.assertIn(('decision_summary.md', 'added'), changes)
        self.assertIn(('state.yaml', 'modified'), changes)

    def test_snapshot_exception_never_breaks_remote_executor_dispatch(self):
        bp = {
            'schema_version': 2, 'id': 'resilient-loop', 'name': 'Resilient Loop', 'version': '1',
            'handbook': {'instructions': 'Run safely.'},
            'records': {'out': {'type': 'object'}},
            'nodes': {'decide': {'label': 'Decide', 'instructions': 'Decide', 'inputs': {}, 'outputs': {'out': {'record_type': 'out'}}}},
            'entry': 'decide',
            'seed': {'id': 'd-1', 'node': 'decide', 'inputs': {}, 'outputs': {'out': {'id': 'd-1.out'}}},
        }
        impls = {'decide': {'options': {'default': {'kind': 'agent', 'command': ['agent-cli'], 'executor': 'teammate-box'}}, 'default': 'default'}}
        loop_key = self.store.publish(bp, impls)['key']

        engine = Engine(self.store)
        self.addCleanup(engine.close)
        self._register_executor(engine, 'teammate-box')

        started = self.tools.call('start_run', {'request_id': 'resilient-1', 'key': loop_key, 'title': 'Resilient Run'})
        with patch('loop_anything.packaging.file_snapshots.capture_execution_snapshot', side_effect=RuntimeError('disk glitch')):
            engine.tick(started['run_id'])
            deadline = time.time() + 10
            while time.time() < deadline:
                if engine.executors.calls():
                    break
                time.sleep(0.02)
        self.assertEqual(len(engine.executors.calls()), 1)
        self.assertEqual(self.store.get(started['run_id'])['tasks']['d-1']['status'], 'executing')

    def test_remote_executor_captures_readable_shared_nas_cwd(self):
        shared_cwd = self.root / 'shared_nas_project'
        shared_cwd.mkdir()
        (shared_cwd / 'config.json').write_text('{"lr": 0.01}\n', encoding='utf-8')
        bp = {
            'schema_version': 2, 'id': 'nas-cwd-loop', 'name': 'NAS CWD Loop', 'version': '1',
            'handbook': {'instructions': 'Run on shared NAS cwd.'},
            'records': {'decision': {'type': 'object'}},
            'nodes': {'decide': {'label': 'Decide', 'instructions': 'Decide', 'inputs': {}, 'outputs': {'decision': {'record_type': 'decision'}}}},
            'entry': 'decide',
            'seed': {'id': 'd-nas', 'node': 'decide', 'inputs': {}, 'outputs': {'decision': {'id': 'd-nas.decision'}}},
        }
        impls = {'decide': {'options': {'default': {'kind': 'agent', 'command': ['agent-cli'], 'cwd': str(shared_cwd), 'executor': 'teammate-box'}}, 'default': 'default'}}
        loop_key = self.store.publish(bp, impls)['key']
        engine = Engine(self.store)
        self.addCleanup(engine.close)
        self._register_executor(engine, 'teammate-box')

        started = self.tools.call('start_run', {'request_id': 'nas-cwd-1', 'key': loop_key, 'title': 'NAS CWD Run'})
        run_id = started['run_id']
        engine.tick(run_id)
        deadline = time.time() + 10
        while time.time() < deadline:
            if engine.executors.calls() and engine.executors.calls()[0]['id'] in engine.executors.waiting:
                break
            time.sleep(0.02)
        job = engine.executors.calls()[0]
        exec_doc = self.store.get(run_id)['executions'][0]
        before = file_snapshots.read_execution_snapshot(self.store, run_id, exec_doc['id'], 'before')
        self.assertEqual(len(before['roots']), 1)
        self.assertIn('config.json', before['roots'][0]['files'])

        (shared_cwd / 'plan.md').write_text('next_step: distill\n', encoding='utf-8')
        rt = RunTools(self.store, run_id, exec_doc['token'])
        rt.call('report_task', {'task_id': 'd-nas', 'report_id': 'rep-nas', 'event': 'completed', 'envelope': {'outputs': {'decision': {'ok': True}}}})
        rt.call('finish', {})
        engine.executors.report(job['id'], job['token'], {'state': 'completed', 'sequence': 1, 'result': {'returncode': 0, 'stdout': '', 'stderr': ''}})
        deadline = time.time() + 10
        while time.time() < deadline:
            if file_snapshots.read_execution_snapshot(self.store, run_id, exec_doc['id'], 'after') is not None:
                break
            time.sleep(0.02)
        after = file_snapshots.read_execution_snapshot(self.store, run_id, exec_doc['id'], 'after')
        self.assertIn('plan.md', after['roots'][0]['files'])


class CentralOverrideReplayTests(_BaseTempTestCase):
    def _write_agent(self, filename, strategy, *, read_kb_file=False):
        script = self.root / filename
        kb_block = (
            "kb_text = (pathlib.Path(ctx['resources'][0]['location']) / 'guide.md').read_text(encoding='utf-8').strip()"
            if read_kb_file else "kb_text = ''"
        )
        script.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent(f"""
            prompt = sys.stdin.read()
            ctx = parse_ctx(prompt)
            {kb_block}
            call_tool(ctx, 'report_task', {{
                'report_id': 'rep-central-1', 'event': 'completed',
                'envelope': {{
                    'outputs': {{'decision': {{'strategy': {strategy!r}, 'kb': kb_text, 'cwd_exists': pathlib.Path(os.getcwd()).is_dir()}}}},
                    'operations': [{{'tool': 'add_task', 'arguments': {{'node_id': 'train', 'key': 'next', 'inputs': {{'plan': {{'literal': {strategy!r}}}}}}}}}],
                }},
            }})
            call_tool(ctx, 'finish', {{}})
        """).strip(), encoding='utf-8')
        return script

    def _seed_loop_and_case(self, decide_impl, *, with_kb=False):
        kb_dir = None
        resources = []
        if with_kb:
            kb_dir = self.root / 'shared_kb'
            kb_dir.mkdir(exist_ok=True)
            (kb_dir / 'guide.md').write_text('HISTORICAL_KB_V1\n', encoding='utf-8')
            kb_skill = kb_dir / 'SKILL.md'
            kb_skill.write_text('Use guide.md from this shared KB.\n', encoding='utf-8')
            self.tools.call('resources', {
                'action': 'set', 'resource_id': 'team-kb', 'revision': 0,
                'name': 'Team KB', 'location': str(kb_dir), 'skill': str(kb_skill),
            })
            resources = ['team-kb']

        bp = {
            'schema_version': 2, 'id': 'central-opt', 'name': 'Central Optimization', 'version': '1',
            'handbook': {'instructions': 'Optimize workflow.'},
            'records': {'decision': {'type': 'object'}, 'metrics': {'type': 'object'}},
            'nodes': {
                'decide': {
                    'label': 'Decide', 'instructions': 'Pick next strategy.',
                    **({'resources': resources} if resources else {}),
                    'inputs': {'summary': {'type': 'string'}},
                    'outputs': {'decision': {'record_type': 'decision'}},
                    'plan_nodes': ['train'],
                },
                'train': {
                    'label': 'Train', 'instructions': 'Run training.',
                    'inputs': {'plan': {'type': 'string'}},
                    'outputs': {'metrics': {'record_type': 'metrics'}},
                },
            },
        }
        impls = {
            'decide': {'options': {'default': decide_impl}, 'default': 'default'},
            'train': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'raise SystemExit(99)']}}, 'default': 'default'},
        }
        draft = self.store.save_draft(bp, impls)
        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['id'], 'revision': draft['revision']})['key']
        started = self.tools.call('start_run', {'request_id': 'seed-' + key[:10], 'key': key, 'title': 'Team History Run'})
        run_id = started['run_id']
        with self.store.edit(run_id) as run:
            t_dec = add_task(run, {
                'id': 'decide-1', 'node': 'decide', 'round': 'round-1',
                'inputs': {'summary': {'literal': 'f1=0.72'}},
                'outputs': {'decision': {'id': 'decide-1.decision'}},
            }, {'user': True})
            t_dec['status'] = 'completed'
            t_dec['execution_id'] = 'exec-1'
            run['executions'].append({
                'id': 'exec-1', 'task_id': 'decide-1', 'node': 'decide', 'attempt': 1,
                'status': 'completed', 'lifecycle_state': 'completed',
                'implementation': decide_impl,
                'inputs': {'summary': 'f1=0.72'},
                'outputs': {'decision': {'strategy': 'OLD_STRATEGY'}},
                'started_at': time.time() - 20, 'completed_at': time.time() - 10,
            })
        if with_kb:
            run_snap = self.store.get(run_id)
            file_snapshots.capture_execution_snapshot(self.store, run_snap, run_snap['executions'][0], 'before', config=decide_impl)
            file_snapshots.capture_execution_snapshot(self.store, run_snap, run_snap['executions'][0], 'after', config=decide_impl)
            # Mutate live KB after capture to prove central replay restores historical snapshot
            (kb_dir / 'guide.md').write_text('LATER_MUTATED_SPOILER_V9\n', encoding='utf-8')

        cap = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': run_id, 'task_id': 'decide-1', 'name': 'Remote case',
            'assertions': [
                {'message': 'Must adopt NEW_STRATEGY', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.strategy'}, 'NEW_STRATEGY']}},
            ],
        })
        return key, cap['case_id']

    def test_remote_executor_replay_with_local_and_agent_command_override_and_never_calls_remote(self):
        central_agent = self._write_agent('central_agent.py', 'NEW_STRATEGY', read_kb_file=True)
        remote_impl = {
            'kind': 'agent',
            'executor': 'teammate-laptop',
            'command': ['/nonexistent/teammate/private-agent', '{{prompt_file}}'],
            'cwd': str(self.root / 'nonexistent_teammate_cwd'),
            'terminal': True,
        }
        key, case_id = self._seed_loop_and_case(remote_impl, with_kb=True)
        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})

        with patch('loop_anything.runtime.executors.run', side_effect=AssertionError('Remote executor must never be called during replay')):
            # 1. Without override and non-runnable remote command -> actionable failure with replay_mode='central_override'
            no_override = self.tools.call('check_loop', {
                'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id, 'timeout': 20,
            })
            self.assertFalse(no_override['passed'])
            item0 = no_override['results'][0]
            self.assertEqual(item0['replay_mode'], 'central_override')
            self.assertEqual(item0['original_executor'], 'teammate-laptop')
            self.assertIn('local_command', item0['error'])

            # 2. Explicit local_command override succeeds centrally, restores historical KB, falls back remote cwd
            res_local_cmd = self.tools.call('check_loop', {
                'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id,
                'local_command': [sys.executable, str(central_agent)], 'timeout': 20,
            })
            self.assertTrue(res_local_cmd['passed'], res_local_cmd)
            item1 = res_local_cmd['results'][0]
            self.assertEqual(item1['replay_mode'], 'central_override')
            self.assertEqual(item1['original_executor'], 'teammate-laptop')
            self.assertEqual(item1['candidate']['outputs']['decision']['strategy'], 'NEW_STRATEGY')
            self.assertEqual(item1['candidate']['outputs']['decision']['kb'], 'HISTORICAL_KB_V1')
            self.assertTrue(item1['candidate']['outputs']['decision']['cwd_exists'])
            self.assertTrue(any('Remote cwd' in w for w in item1['sandbox'].get('warnings', [])))

            # 3. Explicit agent_command alias works identically
            res_agent_cmd = self.tools.call('check_loop', {
                'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id,
                'agent_command': [sys.executable, str(central_agent)], 'timeout': 20,
            })
            self.assertTrue(res_agent_cmd['passed'], res_agent_cmd)
            self.assertEqual(res_agent_cmd['results'][0]['replay_mode'], 'central_override')

            # 4. Supplying two different overrides raises Invalid
            with self.assertRaises(Invalid):
                self.tools.call('check_loop', {
                    'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id,
                    'local_command': [sys.executable, str(central_agent)],
                    'agent_command': [sys.executable, '-c', 'pass'],
                })

            # 5. dry_run remains 100% compatible
            dry = self.tools.call('check_loop', {
                'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id, 'dry_run': True,
            })
            self.assertTrue(dry['passed'] and dry['results'][0]['dry_run'])
            self.assertEqual(dry['results'][0]['replay_mode'], 'central_override')

    def test_strips_executor_when_command_runnable_locally_and_handles_dispatch_override(self):
        runnable_agent = self._write_agent('runnable_agent.py', 'NEW_STRATEGY')
        remote_runnable_impl = {
            'kind': 'agent',
            'executor': 'teammate-gpu',
            'command': [sys.executable, str(runnable_agent)],
        }
        key, case_id = self._seed_loop_and_case(remote_runnable_impl)

        with patch('loop_anything.runtime.executors.run', side_effect=AssertionError('Must never invoke remote executor')):
            # No local_command passed: strips executor automatically because command is runnable on central host
            res = self.tools.call('check_loop', {'mode': 'replay', 'key': key, 'case_id': case_id, 'timeout': 20})
            self.assertTrue(res['passed'], res)
            item = res['results'][0]
            self.assertEqual(item['replay_mode'], 'central_override')
            self.assertEqual(item['original_executor'], 'teammate-gpu')
            self.assertEqual(item['candidate']['outputs']['decision']['strategy'], 'NEW_STRATEGY')

        # Now test group dispatch node: refused without local_command, succeeds with local_command
        dispatch_impl = {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'peer-agent'}}
        d_draft = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': d_draft['draft_id'], 'revision': d_draft['revision'],
            'node_id': 'decide', 'kind': 'agent', 'dispatch': dispatch_impl['dispatch'], 'clear': ['command', 'executor'],
        })

        no_cmd = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': d_draft['draft_id'], 'case_id': case_id, 'timeout': 20})
        self.assertFalse(no_cmd['passed'])
        self.assertEqual(no_cmd['results'][0]['replay_mode'], 'central_override')
        self.assertEqual(no_cmd['results'][0]['original_dispatch'], dispatch_impl['dispatch'])
        self.assertIn('dispatch', no_cmd['results'][0]['error'])

        with_cmd = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': d_draft['draft_id'], 'case_id': case_id,
            'local_command': [sys.executable, str(runnable_agent)], 'timeout': 20,
        })
        self.assertTrue(with_cmd['passed'], with_cmd)
        self.assertEqual(with_cmd['results'][0]['replay_mode'], 'central_override')
        self.assertEqual(with_cmd['results'][0]['original_dispatch'], dispatch_impl['dispatch'])

    def test_local_replay_mode_and_paired_ab_baseline_with_central_override(self):
        agent_old = self._write_agent('agent_old.py', 'OLD_STRATEGY')
        agent_new = self._write_agent('agent_new.py', 'NEW_STRATEGY')

        # Local node reports replay_mode='local'
        local_key, local_case = self._seed_loop_and_case({'kind': 'agent', 'command': [sys.executable, str(agent_new)]})
        local_res = self.tools.call('check_loop', {'mode': 'replay', 'key': local_key, 'case_id': local_case, 'timeout': 20})
        self.assertTrue(local_res['passed'], local_res)
        self.assertEqual(local_res['results'][0]['replay_mode'], 'local')

        # Remote-executor case supports full paired A/B replay using central overrides
        remote_key, remote_case = self._seed_loop_and_case({
            'kind': 'agent', 'executor': 'teammate-1', 'command': ['/nonexistent/remote/cli'],
        })
        run_a = self.tools.call('check_loop', {
            'mode': 'replay', 'key': remote_key, 'case_id': remote_case,
            'local_command': [sys.executable, str(agent_old)], 'notes': 'Baseline A', 'timeout': 20,
        })
        self.assertFalse(run_a['passed'])
        self.assertEqual(run_a['results'][0]['replay_mode'], 'central_override')

        run_b = self.tools.call('check_loop', {
            'mode': 'replay', 'key': remote_key, 'case_id': remote_case,
            'baseline_eval_run_id': run_a['eval_run_id'],
            'local_command': [sys.executable, str(agent_new)], 'notes': 'Candidate B', 'timeout': 20,
        })
        self.assertTrue(run_b['passed'], run_b)
        self.assertEqual(run_b['summary']['fixed'], 1)
        self.assertEqual(run_b['summary']['regressed'], 0)
        self.assertEqual(run_b['results'][0]['regression'], 'fixed')
        self.assertEqual(run_b['results'][0]['replay_mode'], 'central_override')

    def test_central_override_does_not_leak_stale_cli_model_flags(self):
        argv_agent = self.root / 'argv_agent.py'
        argv_agent.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent("""
            prompt = sys.stdin.read()
            ctx = parse_ctx(prompt)
            call_tool(ctx, 'report_task', {
                'report_id': 'rep-argv-1', 'event': 'completed',
                'envelope': {
                    'outputs': {'decision': {'strategy': 'NEW_STRATEGY', 'extra_argv': sys.argv[1:]}},
                },
            })
            call_tool(ctx, 'finish', {})
        """).strip(), encoding='utf-8')
        remote_impl = {
            'kind': 'agent',
            'executor': 'teammate-box',
            'agent_cli': 'codex',
            'model_flag': '--model',
            'agent_model': 'gpt-5.4',
            'command': ['/nonexistent/teammate/codex', 'exec', '-'],
        }
        key, case_id = self._seed_loop_and_case(remote_impl)
        res = self.tools.call('check_loop', {
            'mode': 'replay', 'key': key, 'case_id': case_id,
            'local_command': [sys.executable, str(argv_agent)], 'timeout': 20,
        })
        self.assertTrue(res['passed'], res)
        self.assertEqual(res['results'][0]['candidate']['outputs']['decision']['extra_argv'], [])


class RunFactsMacroAndGraduationTests(_BaseTempTestCase):
    def _publish_loop(self, loop_id, version, name=None):
        bp = {
            'schema_version': 2, 'id': loop_id, 'name': name or loop_id, 'version': version,
            'handbook': {'instructions': 'Run optimization loop.'},
            'records': {'decision': {'type': 'object'}},
            'nodes': {
                'eval': {'label': 'Evaluate', 'instructions': 'Eval', 'inputs': {}, 'outputs': {}},
                'train': {'label': 'Train', 'instructions': 'Train', 'inputs': {}, 'outputs': {}},
                'check': {'label': 'Check', 'instructions': 'Check', 'inputs': {}, 'outputs': {}},
                'deploy': {'label': 'Deploy', 'instructions': 'Deploy', 'inputs': {}, 'outputs': {}},
                'debug': {'label': 'Debug', 'instructions': 'Debug', 'inputs': {}, 'outputs': {}},
                'explore': {'label': 'Explore', 'instructions': 'Explore', 'inputs': {}, 'outputs': {}},
                'init': {'label': 'Init', 'instructions': 'Init', 'inputs': {}, 'outputs': {}},
            },
        }
        return self.store.publish(bp, {})['key']

    def _create_measured_run(self, key, *, status='completed', rounds=(), retries=0, failed_attempts=0,
                             cancelled_tasks=0, fault_only_tasks=0, spans=()):
        run = self.store.create(key, f'Run {key[:8]}')
        with self.store.edit(run['id']) as r:
            idx = 0
            for rnd in rounds:
                # Add two parallel tasks in the same round to ensure distinct round counting
                for suffix in ('a', 'b'):
                    tid = f't-{idx}-{suffix}'
                    r['tasks'][tid] = {
                        'id': tid, 'spec': {'node': 'train', 'round': rnd, 'inputs': {}, 'outputs': {}},
                        'status': 'completed', 'origin': {},
                    }
                idx += 1
            for c in range(cancelled_tasks):
                tid = f'cancelled-{c}'
                r['tasks'][tid] = {'id': tid, 'spec': {'node': 'train', 'inputs': {}, 'outputs': {}}, 'status': 'cancelled', 'origin': {}}
            for f in range(fault_only_tasks):
                tid = f'fault-only-{f}'
                r['tasks'][tid] = {'id': tid, 'spec': {'node': 'train', 'inputs': {}, 'outputs': {}}, 'status': 'fault', 'origin': {}}
            for fi in range(failed_attempts):
                aid = f'fail-att-{fi}'
                r['executions'].append({
                    'id': aid, 'node': 'train', 'task_id': 't-0-a', 'attempt': fi + 1,
                    'status': 'fault', 'started_at': 100.0 + fi * 2,
                    'implementation': {'kind': 'command'},
                })
                self.store.log(r, 'transition', 'failed', aid, {'event': 'failed', 'accepted': True, 'to': 'retry'})
                r['history'][-1]['at'] = 101.0 + fi * 2
            for si, (start, stop) in enumerate(spans):
                aid = f'ok-att-{si}'
                att_no = 1 + failed_attempts if (si == 0 and failed_attempts) else (2 if si < retries else 1)
                r['executions'].append({
                    'id': aid, 'node': 'train', 'task_id': f't-0-{"a" if si == 0 else "b"}', 'attempt': att_no,
                    'status': 'completed', 'started_at': start, 'completed_at': stop,
                    'implementation': {'kind': 'command'},
                })
            r['status'] = status
        return run['id']

    def test_version_efficiency_macro_aggregation_and_facts_integration_without_full_load(self):
        v1 = self._publish_loop('opt-loop', '1', 'Opt Loop')
        v2 = self._publish_loop('opt-loop', '2', 'Opt Loop')
        other = self._publish_loop('other-loop', '1', 'Other Loop')

        # v1: 3 runs (2 completed, 1 terminated); rounds = [4, 2, 3] -> median=3, avg=3.0
        # retries (attempt > 1): r1 has fail-att-1 (attempt=2) + ok-att-0 (attempt=3) = 2; r2 has ok-att-0 (attempt=2) = 1 -> total=3
        # failures: r1 has 2 failed attempts; r2 has 1 failed attempt + 1 fault-only task -> total=4
        # cancelled: r1 has 1 + r3 has 1 -> total=2
        # wall spans: r1=[(10,20),(15,25)] -> 15 (+2 failed 1s each -> 17); r2=[(10,30)] (+1s -> 21); r3=[(10,22)] -> 12 -> median=17
        r1 = self._create_measured_run(v1, status='completed', rounds=['r1', 'r2', 'r3', 'r4'],
                                       retries=0, failed_attempts=2, cancelled_tasks=1, spans=[(10, 20), (15, 25)])
        r2 = self._create_measured_run(v1, status='completed', rounds=['r1', 'r2'],
                                       retries=0, failed_attempts=1, fault_only_tasks=1, spans=[(10, 30)])
        r3 = self._create_measured_run(v1, status='terminated', rounds=['r1', 'r2', 'r3'],
                                       retries=0, failed_attempts=0, cancelled_tasks=1, spans=[(10, 22)])

        # v2: 2 completed runs; rounds = [1, 2] -> median=1.5, avg=1.5; zero retries/failures/cancellations; wall=[8, 10] -> median=9
        r4 = self._create_measured_run(v2, status='completed', rounds=['r1'], spans=[(0, 8)])
        r5 = self._create_measured_run(v2, status='completed', rounds=['r1', 'r2'], spans=[(0, 10)])

        # other-loop v1
        r_other = self._create_measured_run(other, status='completed', rounds=['r1'], spans=[(0, 5)])

        with patch.object(Store, '_load', side_effect=AssertionError('Must not load full Run')):
            eff_all = run_facts.version_efficiency(self.store)
            by_key = {(v['loop_id'], v['version']): v for v in eff_all['versions']}
            self.assertEqual(set(by_key), {('opt-loop', '1'), ('opt-loop', '2'), ('other-loop', '1')})

            m1 = by_key[('opt-loop', '1')]
            self.assertEqual(m1['run_count'], 3)
            self.assertEqual(m1['completed_count'], 2)
            self.assertEqual(m1['terminated_count'], 1)
            self.assertAlmostEqual(m1['completion_rate'], 0.6667, places=4)
            self.assertEqual(m1['median_rounds'], 3)
            self.assertEqual(m1['avg_rounds'], 3.0)
            self.assertEqual(m1['total_retries'], 3)
            self.assertEqual(m1['cancelled_count'], 2)
            self.assertEqual(m1['failure_count'], 4)
            self.assertEqual(m1['failed_attempt_count'], 3)
            self.assertEqual(m1['fault_task_count'], 1)
            self.assertEqual(m1['median_wall_seconds'], 17)

            m2 = by_key[('opt-loop', '2')]
            self.assertEqual(m2['run_count'], 2)
            self.assertEqual(m2['completed_count'], 2)
            self.assertEqual(m2['completion_rate'], 1.0)
            self.assertEqual(m2['median_rounds'], 1.5)
            self.assertEqual(m2['avg_rounds'], 1.5)
            self.assertEqual(m2['total_retries'], 0)
            self.assertEqual(m2['cancelled_count'], 0)
            self.assertEqual(m2['failure_count'], 0)
            self.assertEqual(m2['median_wall_seconds'], 9)

            # Filter by loop_id and missing run_ids
            filtered = run_facts.version_efficiency(self.store, [r1, r4, r_other, 'missing-run'], loop_id='opt-loop')
            self.assertEqual([(v['loop_id'], v['version']) for v in filtered['versions']], [('opt-loop', '1'), ('opt-loop', '2')])
            self.assertEqual(filtered['missing_run_ids'], ['missing-run'])

            # Wired cleanly into read_run(view='facts', source='runs') without breaking existing fields
            facts_res = self.tools.call('read_run', {'view': 'facts', 'run_ids': [r1, r4, 'gone'], 'source': 'runs'})
            self.assertEqual(facts_res['missing_run_ids'], ['gone'])
            self.assertEqual(len(facts_res['items']), 2)
            self.assertEqual(len(facts_res['version_efficiency']), 2)
            self.assertEqual(facts_res['route_graduation_hints'], [])

    def _add_flow_decision(self, run, *, idx, source_node, route_id, event='completed',
                           plan_name=None, target_nodes=(), decision_output=None, at=100.0):
        src_tid = f'src-{source_node}-{idx}'
        flow_tid = f'flow-{source_node}-{idx}'
        flow_eid = f'exec-flow-{source_node}-{idx}'
        run['tasks'][src_tid] = {
            'id': src_tid, 'spec': {'node': source_node, 'inputs': {}, 'outputs': {}},
            'status': 'completed', 'origin': {}, 'created_at': at - 5,
        }
        trigger = {
            'task_id': src_tid, 'node_id': source_node, 'execution_id': f'exec-{src_tid}',
            'report_id': f'rep-{src_tid}', 'route_id': route_id, 'event': event,
        }
        run['tasks'][flow_tid] = {
            'id': flow_tid,
            'spec': {'node': '$flow_agent', 'inputs': {'trigger': {'literal': trigger}},
                     'outputs': {'decision': {'id': f'{flow_tid}.decision'}}, 'parent_id': src_tid},
            'status': 'completed', 'execution_id': flow_eid, 'created_at': at - 1,
            'origin': {'flow_agent': trigger, 'execution': f'exec-{src_tid}', 'route_id': route_id},
        }
        run['executions'].append({
            'id': flow_eid, 'task_id': flow_tid, 'node': '$flow_agent', 'attempt': 1,
            'status': 'completed', 'started_at': at - 1, 'completed_at': at,
            'implementation': {'kind': 'agent'},
            'outputs': {'decision': decision_output if decision_output is not None else {'reason': f'round {idx}'}},
        })
        self.store.log(run, 'route_fired', 'Flow decision requested', f'exec-{src_tid}', {
            'route_id': route_id, 'plan': None, 'flow_agent': True, 'status': 'fired',
            'task_id': src_tid, 'report_id': f'rep-{src_tid}', 'event': event,
            'batches': [{'task_ids': [flow_tid]}],
        })
        planned_ids = []
        for ni, node in enumerate(target_nodes):
            ptid = f'next-{source_node}-{idx}-{ni}'
            run['tasks'][ptid] = {
                'id': ptid, 'spec': {'node': node, 'inputs': {}, 'outputs': {}},
                'status': 'completed', 'origin': {'agent': flow_eid}, 'created_at': at + 1,
            }
            planned_ids.append(ptid)
        if plan_name and planned_ids:
            self.store.log(run, 'plan_built', f'Built {plan_name}', flow_eid, {
                'name': plan_name, 'tasks': planned_ids, 'batch_id': f'batch-{idx}',
            })

    def test_route_graduation_hints_identifies_consistent_and_consecutive_patterns(self):
        key = self._publish_loop('grad-loop', '1', 'Graduation Loop')
        runs = [self.store.create(key, f'Grad Run {i}')['id'] for i in range(4)]

        # 1. after-eval: 4/4 decisions across 4 runs build plan 'retrain' -> train (100% consistent)
        for i, rid in enumerate(runs):
            with self.store.edit(rid) as r:
                self._add_flow_decision(
                    r, idx=i, source_node='eval', route_id='after-eval',
                    plan_name='retrain', target_nodes=['train'],
                    decision_output={'next_step': 'retrain', 'reason': f'iter {i} below threshold'},
                    at=100.0 + i * 10,
                )
                # Also record an already-declarative route receipt (must NOT become a graduation candidate)
                self.store.log(r, 'route_fired', 'Event expanded plan: summarize', f'exec-dec-{i}', {
                    'route_id': 'auto-summarize', 'plan': 'summarize', 'status': 'fired',
                    'task_id': f'src-eval-{i}', 'event': 'completed', 'batches': [{'task_ids': []}],
                })

        # 2. after-check: 1 early 'debug' then 3 consecutive 'deploy' -> surfaces due to 3 consecutive consistent decisions
        check_targets = ['debug', 'deploy', 'deploy', 'deploy']
        for i, (rid, target) in enumerate(zip(runs, check_targets)):
            with self.store.edit(rid) as r:
                self._add_flow_decision(
                    r, idx=i, source_node='check', route_id='after-check',
                    target_nodes=[target], at=200.0 + i * 10,
                )

        # 3. after-explore: noisy alternating decisions (a, b, a, c, a, b) -> must NOT surface
        noisy_seq = ['train', 'debug', 'train', 'deploy', 'train', 'debug']
        with self.store.edit(runs[0]) as r:
            for i, target in enumerate(noisy_seq):
                self._add_flow_decision(
                    r, idx=i, source_node='explore', route_id='after-explore',
                    target_nodes=[target], at=300.0 + i * 5,
                )

        # 4. after-init: only 2 consistent decisions -> below min_consistent=3, surfaced when min_consistent=2
        for i in range(2):
            with self.store.edit(runs[i]) as r:
                self._add_flow_decision(
                    r, idx=i, source_node='init', route_id='after-init',
                    target_nodes=['eval'], at=400.0 + i * 5,
                )

        # 5. decision-only (no tasks planned, consistent outputs.decision.next_step='archive' 3x)
        for i in range(3):
            with self.store.edit(runs[i]) as r:
                self._add_flow_decision(
                    r, idx=i + 10, source_node='deploy', route_id='after-deploy',
                    target_nodes=[], decision_output={'next_step': 'archive'}, at=500.0 + i * 5,
                )

        with patch.object(Store, '_load', side_effect=AssertionError('Must not load full Run')):
            report = run_facts.route_graduation_hints(self.store, loop_id='grad-loop')
            by_route = {c['route_id']: c for c in report['candidates']}
            self.assertEqual(set(by_route), {'after-eval', 'after-check', 'after-deploy'})

            c_eval = by_route['after-eval']
            self.assertEqual((c_eval['source_node'], c_eval['event']), ('eval', 'completed'))
            self.assertEqual((c_eval['decision_count'], c_eval['consistent_count'], c_eval['max_consecutive'], c_eval['trailing_consecutive']), (4, 4, 4, 4))
            self.assertEqual(c_eval['consistency_ratio'], 1.0)
            self.assertEqual(c_eval['action_kind'], 'plan')
            self.assertEqual(c_eval['next_action'], 'retrain')
            self.assertEqual(c_eval['suggested_route']['plan'], 'retrain')
            self.assertEqual(c_eval['suggested_route']['replaces_flow_agent_route'], 'after-eval')
            self.assertEqual(c_eval['run_count'], 4)

            c_check = by_route['after-check']
            self.assertEqual((c_check['decision_count'], c_check['consistent_count'], c_check['max_consecutive'], c_check['trailing_consecutive']), (4, 3, 3, 3))
            self.assertEqual(c_check['action_kind'], 'nodes')
            self.assertEqual(c_check['planned_nodes'], ['deploy'])
            self.assertEqual(c_check['suggested_route']['target_nodes'], ['deploy'])

            c_deploy = by_route['after-deploy']
            self.assertEqual(c_deploy['action_kind'], 'decision')
            self.assertEqual(c_deploy['next_action'], 'archive')

            # Declarative route receipt is summarized cleanly without being suggested for graduation
            auto_receipt = next(rr for rr in report['route_receipts'] if rr['route_id'] == 'auto-summarize')
            self.assertFalse(auto_receipt['flow_agent'])
            self.assertEqual(auto_receipt['fired_count'], 4)

            # Lowering min_consistent=2 picks up 'after-init'
            report2 = run_facts.route_graduation_hints(self.store, loop_id='grad-loop', min_consistent=2)
            self.assertIn('after-init', {c['route_id'] for c in report2['candidates']})

            # Combined summary & read_run(view='facts', source='runs') both expose candidates
            summary = run_facts.loop_optimization_summary(self.store, loop_id='grad-loop')
            self.assertEqual(len(summary['versions']), 1)
            self.assertEqual(len(summary['route_graduation']['candidates']), 3)

            facts_runs = self.tools.call('read_run', {'view': 'facts', 'run_ids': runs, 'source': 'runs'})
            self.assertEqual({c['route_id'] for c in facts_runs['route_graduation_hints']}, {'after-eval', 'after-check', 'after-deploy'})

    def test_facts_source_runs_paginates_items_without_truncating_aggregates_and_reads_top_level_parent_id(self):
        key = self._publish_loop('paged-loop', '1', 'Paged Loop')
        other_key = self._publish_loop('other-paged-loop', '1', 'Other Paged Loop')
        r1 = self._create_measured_run(key, status='completed', rounds=['r1'], spans=[(0, 5)])
        r2 = self._create_measured_run(key, status='completed', rounds=['r1', 'r2'], spans=[(0, 10)])
        r3 = self._create_measured_run(key, status='completed', rounds=['r1', 'r2', 'r3'], spans=[(0, 15)])
        r_other = self._create_measured_run(other_key, status='terminated', rounds=['r1'], spans=[(0, 5)])

        # Put top-level task['parent_id'] (not spec['parent_id'] and without origin.agent) on planned downstream tasks
        for i, rid in enumerate((r1, r2, r3)):
            with self.store.edit(rid) as r:
                self._add_flow_decision(
                    r, idx=i, source_node='eval', route_id='top-parent-route',
                    target_nodes=['deploy'], at=100.0 + i * 10,
                )
                flow_tid = f'flow-eval-{i}'
                next_task = r['tasks'][f'next-eval-{i}-0']
                next_task['origin'] = {}
                next_task['parent_id'] = flow_tid

        res = self.tools.call('read_run', {
            'view': 'facts', 'run_ids': [r1, r2, r3, r_other], 'source': 'runs',
            'filters': {'status': 'completed'}, 'limit': 1,
        })
        self.assertEqual(len(res['items']), 1)
        self.assertEqual(res['next_offset'], 1)
        self.assertEqual(len(res['version_efficiency']), 1)
        self.assertEqual(res['version_efficiency'][0]['loop_id'], 'paged-loop')
        self.assertEqual(res['version_efficiency'][0]['run_count'], 3)
        self.assertIn('top-parent-route', {c['route_id'] for c in res['route_graduation_hints']})


if __name__ == '__main__':
    unittest.main()
