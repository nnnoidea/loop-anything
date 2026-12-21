"""Tests for offline single-decision-node replay and regression eval suites."""
import json
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime.store import Store
from loop_anything.runtime.timeline_plan import add_task


FAKE_AGENT_SCRIPT = textwrap.dedent("""
import json, os, re, subprocess, sys
prompt = sys.stdin.read()
marker = 'USE_NEW_STRATEGY' if 'prefer-distill' in prompt else 'OLD_STRATEGY'
match = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt)
assert match, 'platform_client not found in prompt'
client = match.group(1)
# Verify agent can read frozen timeline state via read_timeline_data
state = json.loads(subprocess.check_output([
    sys.executable, client, 'read_timeline_data', '--arguments', json.dumps({'collection': 'state'})
], text=True))
seen_metrics = [r['value'] for r in state.get('records', []) if r.get('type') == 'experiment_result']
# Submit decision output + state update + plan a downstream train task (must NOT execute in replay)
report_args = {
    'report_id': 'rep-replay-1',
    'event': 'completed',
    'envelope': {
        'outputs': {'decision': {'strategy': marker, 'seen_count': len(seen_metrics)}},
        'state': [{'type': 'judgment', 'id': 'j-replay', 'value': {'strategy': marker}}],
        'operations': [{
            'tool': 'add_task',
            'arguments': {
                'node_id': 'train',
                'key': 'next-exp',
                'inputs': {'plan': {'literal': marker}},
            },
        }],
    },
}
proc = subprocess.run([
    sys.executable, client, 'report_task', '--arguments', json.dumps(report_args)
], capture_output=True, text=True)
assert proc.returncode == 0, f'rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}'
res = json.loads(proc.stdout)
assert res.get('ok') and res.get('accepted'), res
fin = json.loads(subprocess.check_output([
    sys.executable, client, 'finish', '--arguments', '{}'
], text=True))
assert fin.get('ok'), fin
""").strip()


class OfflineReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'replay_host.sqlite3')
        self.store.identity_dir = self.root / 'identity'
        self.tools = PlatformTools(self.store)
        self.agent_script = self.root / 'fake_agent.py'
        self.agent_script.write_text(FAKE_AGENT_SCRIPT, encoding='utf-8')

        bp = {
            'schema_version': 2,
            'id': 'iter-opt',
            'name': 'Iterative Optimization',
            'version': '1',
            'handbook': {'instructions': 'Use baseline strategy.'},
            'state': {'types': {'experiment_result': {'summary': ['f1']}, 'judgment': {'summary': ['strategy']}}},
            'records': {
                'decision': {'type': 'object'},
                'metrics': {'type': 'object'},
            },
            'nodes': {
                'decide': {
                    'label': 'Choose Next Experiment',
                    'instructions': 'Choose the next strategy.',
                    'inputs': {'summary': {'type': 'string'}},
                    'outputs': {'decision': {'record_type': 'decision'}},
                    'plan_nodes': ['train'],
                },
                'train': {
                    'label': 'Run Training',
                    'instructions': 'External training job',
                    'inputs': {'plan': {'type': 'string'}},
                    'outputs': {'metrics': {'record_type': 'metrics'}},
                },
            },
        }
        impls = {
            'decide': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, str(self.agent_script)]}}, 'default': 'default'},
            'train': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'raise SystemExit(99)']}}, 'default': 'default'},
        }
        draft = self.store.save_draft(bp, impls)
        self.loop_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['id'], 'revision': draft['revision']})['key']

        # Seed a realistic historical Run with a completed decision task & downstream planned task
        started = self.tools.call('start_run', {
            'request_id': 'hist-1', 'key': self.loop_key, 'title': 'Baseline Study',
            'objective': 'Maximize validation score', 'constraints': 'Fixed budget', 'tags': ['benchmark-a'],
        })
        self.run_id = started['run_id']
        self.timeline_id = started['timeline_id']
        self.t0 = time.time() - 100.0
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            # Backdate start_run's initial work_entries to t0 so decide-1 (t0+20) chronologically follows start_run
            for r in db.execute('SELECT key, document FROM work_entries WHERE timeline_id=?', (self.timeline_id,)).fetchall():
                edoc = json.loads(r['document'])
                edoc['at'] = self.t0
                db.execute('UPDATE work_entries SET document=? WHERE timeline_id=? AND key=?', (json.dumps(edoc, ensure_ascii=False), self.timeline_id, r['key']))
            # State committed BEFORE decision task (t0+10)
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (
                self.timeline_id, 'experiment_result', 'r1', 1,
                json.dumps({'type': 'experiment_result', 'id': 'r1', 'revision': 1, 'value': {'f1': 0.80}, 'refs': [], 'run_id': self.run_id, 'task_id': 'train-0', 'at': self.t0 + 10.0}),
            ))
            # State committed BY the decision task itself (t0+25) -> becomes baseline.state_updates, excluded from pre-snapshot!
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (
                self.timeline_id, 'judgment', 'j-orig', 1,
                json.dumps({'type': 'judgment', 'id': 'j-orig', 'revision': 1, 'value': {'strategy': 'OLD_STRATEGY'}, 'refs': [], 'run_id': self.run_id, 'task_id': 'decide-1', 'at': self.t0 + 25.0}),
            ))
            # State committed AFTER the decision task (t0+50) -> must NOT leak into point-in-time snapshot!
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (
                self.timeline_id, 'experiment_result', 'r-future', 1,
                json.dumps({'type': 'experiment_result', 'id': 'r-future', 'revision': 1, 'value': {'f1': 0.99}, 'refs': [], 'run_id': self.run_id, 'task_id': 'train-9', 'at': self.t0 + 50.0}),
            ))
            db.commit()

        with self.store.edit(self.run_id) as run:
            t_dec = add_task(run, {
                'id': 'decide-1', 'node': 'decide', 'round': 'round-1',
                'inputs': {'summary': {'literal': 'round 1 f1=0.80'}},
                'outputs': {'decision': {'id': 'decide-1.decision'}},
            }, {'user': True})
            t_dec['status'] = 'completed'
            t_dec['execution_id'] = 'exec-dec-1'
            run['executions'].append({
                'id': 'exec-dec-1', 'task_id': 'decide-1', 'node': 'decide', 'attempt': 1,
                'status': 'completed', 'lifecycle_state': 'completed',
                'implementation': {'kind': 'agent', 'command': [sys.executable, str(self.agent_script)]},
                'inputs': {'summary': 'round 1 f1=0.80'},
                'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}},
                'started_at': self.t0 + 20.0, 'completed_at': self.t0 + 30.0,
            })
            t_next = add_task(run, {
                'id': 'train-next', 'node': 'train', 'round': 'round-2',
                'inputs': {'plan': {'literal': 'OLD_STRATEGY'}},
                'outputs': {'metrics': {'id': 'train-next.metrics'}},
            }, {'agent': 'exec-dec-1'})
            t_next['status'] = 'completed'

    def test_capture_crud_and_dry_run_respects_point_in_time_cutoff(self):
        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Round 1 decision regression',
            'notes': 'Should switch to distill instead of repeating old strategy',
            'tags': ['benchmark-a', 'decision-skill'],
            'assertions': [{'message': 'Must pick USE_NEW_STRATEGY', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.strategy'}, 'USE_NEW_STRATEGY']}}],
        })
        case_id = captured['case_id']
        full = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': case_id})['case']
        # Point-in-time snapshot has r1 (t=100), excludes decision's own state (j-orig) and future state (r-future at t=500)
        snap_state_ids = [s['id'] for s in full['snapshot']['work_state']]
        self.assertEqual(snap_state_ids, ['r1'])
        self.assertEqual(full['baseline']['outputs']['decision']['strategy'], 'OLD_STRATEGY')
        self.assertEqual([s['id'] for s in full['baseline']['state_updates']], ['j-orig'])
        self.assertEqual(len(full['baseline']['planned_tasks']), 1)
        self.assertEqual(full['baseline']['planned_tasks'][0]['node'], 'train')

        # List, filter by tag, update, and dry-run against a modified draft
        listed = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'iter-opt', 'tag': 'decision-skill'})
        self.assertEqual([c['id'] for c in listed['cases']], [case_id])

        updated = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'update', 'case_id': case_id, 'notes': 'Updated note'})
        self.assertEqual(updated['case']['notes'], 'Updated note')

        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key})
        edited = self.tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'instructions': 'Always prefer-distill when f1 <= 0.82.',
        })
        dry = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id, 'dry_run': True,
        })
        self.assertTrue(dry['passed'])
        self.assertTrue(dry['results'][0]['dry_run'])
        self.assertIn('prefer-distill', dry['results'][0]['prompt'])
        self.assertEqual(dry['results'][0]['context_summary']['state_count'], 1)

        deleted = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'delete', 'case_id': case_id})
        self.assertTrue(deleted['deleted'])

    def test_real_isolated_replay_runs_draft_skill_and_records_regression_run(self):
        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Distill regression check',
            'assertions': [
                {'message': 'Uses new strategy', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.strategy'}, 'USE_NEW_STRATEGY']}},
                {'message': 'Saw exactly 1 pre-cutoff metric', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.seen_count'}, 1]}},
                {'message': 'Plans downstream train task without executing it', 'test': {'op': 'eq', 'args': [{'path': 'candidate.planned_tasks.0.node'}, 'train']}},
            ],
        })
        case_id = captured['case_id']

        # Create modified draft (new_version=True keeps loop_id='iter-opt') whose node instructions trigger the new strategy
        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'instructions': 'Please prefer-distill for round 2.',
        })

        # Replay entire saved suite against the modified draft with iteration notes
        res = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': copied['draft_id'], 'timeout': 30,
            'notes': 'Prefer distill when f1 <= 0.82',
        })
        self.assertTrue(res['passed'], res)
        self.assertTrue(res['isolated'])
        self.assertIsNotNone(res['eval_run_id'])
        item = res['results'][0]
        self.assertEqual(item['case_id'], case_id)
        self.assertTrue(item['passed'])
        self.assertTrue(item['diff']['changed'])
        self.assertTrue(item['diff']['outputs_changed'])
        self.assertEqual(item['candidate']['outputs']['decision']['strategy'], 'USE_NEW_STRATEGY')
        self.assertEqual(item['candidate']['outputs']['decision']['seen_count'], 1)
        self.assertEqual(item['candidate']['planned_tasks'][0]['node'], 'train')
        self.assertTrue(all(a['passed'] for a in item['assertions']))

        # Real host Run must remain 100% untouched (no new tasks or state added)
        live_run = self.store.get(self.run_id)
        self.assertEqual(set(live_run['tasks']), {'decide-1', 'train-next'})

        # Eval run history is persisted with notes and readable
        runs = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list_runs', 'loop_id': 'iter-opt'})
        self.assertEqual(len(runs['eval_runs']), 1)
        self.assertEqual(runs['eval_runs'][0]['notes'], 'Prefer distill when f1 <= 0.82')
        detail = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read_run', 'eval_run_id': res['eval_run_id']})
        self.assertEqual(detail['eval_run']['summary']['passed'], 1)
        self.assertEqual(detail['eval_run']['notes'], 'Prefer distill when f1 <= 0.82')

    def test_replay_isolation_work_entries_identity_allowlist_and_env(self):
        import os
        import sqlite3
        from unittest.mock import patch
        from loop_anything.runtime.machine_identity import MachineIdentity

        # Seed pre-cutoff work_entries (at=150.0 < decide-1 started_at=200.0) and a task planned via origin.execution (P0-1, P1-2)
        self.tools.call('append_timeline', {
            'timeline_id': self.timeline_id, 'key': 'dec-prior', 'kind': 'decision',
            'text': 'Prior round confirmed data pipeline is clean.',
        })
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT document FROM work_entries WHERE timeline_id=? AND key=?', (self.timeline_id, 'dec-prior')).fetchone()
            edoc = json.loads(row[0])
            edoc['at'] = self.t0 + 15.0
            db.execute('UPDATE work_entries SET document=? WHERE timeline_id=? AND key=?', (json.dumps(edoc, ensure_ascii=False), self.timeline_id, 'dec-prior'))
            db.commit()
        with self.store.edit(self.run_id) as run:
            t_exec = add_task(run, {
                'id': 'train-exec-origin', 'node': 'train', 'round': 'round-2',
                'inputs': {'plan': {'literal': 'EXEC_ORIGIN'}},
                'outputs': {'metrics': {'id': 'train-exec-origin.metrics'}},
            }, {'execution': 'exec-dec-1'})
            t_exec['status'] = 'completed'

        probe_script = self.root / 'probe_agent.py'
        probe_script.write_text(textwrap.dedent("""
            import json, re, subprocess, sys
            prompt = sys.stdin.read()
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            # 1. Verify seeded work_entries are visible through read_timeline (P0-1)
            tl = json.loads(subprocess.check_output([
                sys.executable, client, 'read_timeline', '--arguments', '{}'
            ], text=True))
            entries = tl.get('entries') or tl.get('timeline', {}).get('entries', [])
            has_prior = any('data pipeline is clean' in str(e.get('text', '')) for e in entries)
            # 2. Verify non-allowlisted tools are blocked by _ReplayHandler (P0-2)
            blocked = subprocess.run([
                sys.executable, client, 'notifications_config', '--arguments', '{"action":"list"}'
            ], capture_output=True, text=True)
            assert blocked.returncode != 0, f'Expected notifications_config to be blocked: {blocked.stdout}'
            # 3. Submit decision & finish
            rep = subprocess.run([
                sys.executable, client, 'report_task', '--arguments', json.dumps({
                    'report_id': 'rep-probe-1', 'event': 'completed',
                    'envelope': {'outputs': {'decision': {'strategy': 'PROBE_OK', 'saw_entry': has_prior}}},
                })
            ], capture_output=True, text=True)
            assert rep.returncode == 0, rep.stderr + rep.stdout
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
        """).strip(), encoding='utf-8')

        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1', 'name': 'Isolation probe',
        })
        case_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': captured['case_id']})['case']
        # P1-2: both origin.agent and origin.execution tasks are captured in baseline.planned_tasks
        self.assertEqual(len(case_doc['baseline']['planned_tasks']), 2)

        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(probe_script)],
        })

        host_id_dir = self.root / 'host_identity'
        sentinel_spaces = str(self.root / 'sentinel-spaces.json')
        with patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(host_id_dir), 'LOOP_ANYTHING_SPACES': sentinel_spaces}):
            MachineIdentity()
            with sqlite3.connect(host_id_dir / 'identity.sqlite3') as id_db:
                before_ws = id_db.execute('SELECT count(*) FROM workspaces').fetchone()[0]

            res = self.tools.call('check_loop', {
                'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': captured['case_id'], 'timeout': 30,
            })
            self.assertTrue(res['passed'], res)
            self.assertTrue(res['results'][0]['candidate']['outputs']['decision']['saw_entry'])
            # P1-1: global env not mutated
            self.assertEqual(os.environ.get('LOOP_ANYTHING_SPACES'), sentinel_spaces)
            # P0-2: host identity.sqlite3 has zero new workspace rows from isolated replay
            with sqlite3.connect(host_id_dir / 'identity.sqlite3') as id_db:
                after_ws = id_db.execute('SELECT count(*) FROM workspaces').fetchone()[0]
            self.assertEqual(before_ws, after_ws)

    def test_replay_supports_package_assets_and_flow_agent(self):
        pkg_agent = self.root / 'pkg_agent.py'
        pkg_agent.write_text(textwrap.dedent("""
            import json, pathlib, re, subprocess, sys
            prompt = sys.stdin.read()
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            skill_paths = re.findall(r'"resolved_path"\\s*:\\s*"([^"]+)"', prompt)
            texts = [pathlib.Path(p).read_text(encoding='utf-8') for p in skill_paths if pathlib.Path(p).exists()]
            combined = '\\n'.join(texts)
            marker = 'ASSET_V2' if 'UPDATED_SKILL_RULE' in combined else 'ASSET_V1'
            rep = subprocess.run([
                sys.executable, client, 'report_task', '--arguments', json.dumps({
                    'report_id': 'rep-pkg-1', 'event': 'completed',
                    'envelope': {'outputs': {'decision': {'marker': marker, 'files_read': len(texts)}}},
                })
            ], capture_output=True, text=True)
            assert rep.returncode == 0, rep.stderr + rep.stdout
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
        """).strip(), encoding='utf-8')

        bp = {
            'schema_version': 2,
            'id': 'pkg-loop',
            'name': 'Packaged Loop',
            'version': '1',
            'handbook': {'path': 'skills/loop/SKILL.md'},
            'flow_agent': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
            'records': {'decision': {'type': 'object'}},
            'nodes': {
                'decide': {
                    'label': 'Decide',
                    'instructions': 'Follow skill file.',
                    'skills': [{'name': 'method', 'path': 'skills/node/SKILL.md'}],
                    'inputs': {},
                    'outputs': {'decision': {'record_type': 'decision'}},
                },
            },
        }
        impls = {
            'decide': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, str(pkg_agent)]}}, 'default': 'default'},
        }
        draft = self.store.save_draft(bp, impls)
        d_id, rev = draft['id'], draft['revision']
        rev = self.tools.call('edit_loop', {'action': 'put_asset', 'draft_id': d_id, 'revision': rev, 'path': 'skills/loop/SKILL.md', 'content': 'Loop handbook v1'})['revision']
        rev = self.tools.call('edit_loop', {'action': 'put_asset', 'draft_id': d_id, 'revision': rev, 'path': 'skills/node/SKILL.md', 'content': 'ORIGINAL_SKILL_RULE'})['revision']
        pkg_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': d_id, 'revision': rev})['key']

        started = self.tools.call('start_run', {'request_id': 'pkg-hist-1', 'key': pkg_key, 'title': 'Pkg Study'})
        with self.store.edit(started['run_id']) as run:
            t_dec = add_task(run, {'id': 'decide-pkg', 'node': 'decide', 'inputs': {}, 'outputs': {'decision': {'id': 'decide-pkg.decision'}}}, {'user': True})
            t_dec['status'] = 'completed'
            t_dec['execution_id'] = 'exec-pkg-1'
            run['executions'].append({
                'id': 'exec-pkg-1', 'task_id': 'decide-pkg', 'node': 'decide', 'attempt': 1,
                'status': 'completed', 'lifecycle_state': 'completed',
                'implementation': {'kind': 'agent', 'command': [sys.executable, str(pkg_agent)]},
                'inputs': {}, 'outputs': {'decision': {'marker': 'ASSET_V1'}},
                'started_at': 100.0, 'completed_at': 110.0,
            })

        captured = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'capture', 'run_id': started['run_id'], 'task_id': 'decide-pkg'})
        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': pkg_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'put_asset', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'path': 'skills/node/SKILL.md', 'content': 'UPDATED_SKILL_RULE',
        })

        res = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': captured['case_id'], 'timeout': 30})
        self.assertTrue(res['passed'], res)
        self.assertEqual(res['results'][0]['candidate']['outputs']['decision']['marker'], 'ASSET_V2')
        self.assertGreaterEqual(res['results'][0]['candidate']['outputs']['decision']['files_read'], 2)

    def test_replay_detects_downstream_input_change_missing_finish_rewinds_intent_and_runs_over_50_cases(self):
        # 1. Modify Timeline objective & constraints AFTER decide-1's cutoff (t=200.0):
        #    capture must rewind to the pre-cutoff objective & constraints, NOT leak the later budget!
        tl_before = self.tools.call('read_timeline', {'timeline_id': self.timeline_id})['timeline']
        self.tools.call('manage_timeline', {
            'action': 'update', 'timeline_id': self.timeline_id, 'revision': tl_before['revision'],
            'change': {'objective': 'LATER_OBJECTIVE_SHOULD_NOT_LEAK', 'constraints': 'LATER_BUDGET_100K'},
        })
        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1', 'name': 'Intent rewind & diff check',
        })
        case_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': captured['case_id']})['case']
        self.assertEqual(case_doc['snapshot']['timeline']['objective'], 'Maximize validation score')
        self.assertEqual(case_doc['snapshot']['timeline']['constraints'], 'Fixed budget')

        # 2. Downstream task inputs changed (same outputs, same state, same node='train', ONLY inputs changed) -> must report changed=True!
        input_diff_agent = self.root / 'input_diff_agent.py'
        input_diff_agent.write_text(textwrap.dedent("""
            import json, re, subprocess, sys
            prompt = sys.stdin.read()
            assert 'LATER_BUDGET_100K' not in prompt, 'Later budget leaked into replay prompt!'
            assert 'Fixed budget' in prompt, 'Original constraints missing from replay prompt!'
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            rep = subprocess.run([
                sys.executable, client, 'report_task', '--arguments', json.dumps({
                    'report_id': 'rep-inp-1', 'event': 'completed',
                    'envelope': {
                        'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}},
                        'state': [{'type': 'judgment', 'id': 'j-orig', 'value': {'strategy': 'OLD_STRATEGY'}}],
                        'operations': [{
                            'tool': 'add_task',
                            'arguments': {
                                'node_id': 'train', 'key': 'train-next', 'round': 'round-2',
                                'inputs': {'plan': {'literal': 'CHANGED_DATASET_V2'}},
                            },
                        }],
                    },
                })
            ], capture_output=True, text=True)
            assert rep.returncode == 0, rep.stderr + rep.stdout
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
        """).strip(), encoding='utf-8')
        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        rev = self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(input_diff_agent)],
        })['revision']
        res = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': captured['case_id'], 'timeout': 30})
        self.assertTrue(res['passed'], res)
        item = res['results'][0]
        self.assertFalse(item['diff']['outputs_changed'])
        self.assertFalse(item['diff']['state_changed'])
        self.assertTrue(item['diff']['planned_tasks_changed'])
        self.assertTrue(item['diff']['changed'])
        self.assertTrue(item['candidate']['finished'])

        # 3. Agent forgets to call finish -> replay must FAIL just like production runtime!
        no_finish_agent = self.root / 'no_finish_agent.py'
        no_finish_agent.write_text(textwrap.dedent("""
            import json, re, subprocess, sys
            prompt = sys.stdin.read()
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            rep = subprocess.run([
                sys.executable, client, 'report_task', '--arguments', json.dumps({
                    'report_id': 'rep-nofin-1', 'event': 'completed',
                    'envelope': {'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}}},
                })
            ], capture_output=True, text=True)
            assert rep.returncode == 0, rep.stderr + rep.stdout
            # Intentionally exit 0 without calling finish
        """).strip(), encoding='utf-8')
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': rev,
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(no_finish_agent)],
        })
        no_fin = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': captured['case_id'], 'timeout': 30})
        self.assertFalse(no_fin['passed'])
        self.assertFalse(no_fin['results'][0]['passed'])
        self.assertFalse(no_fin['results'][0]['candidate']['finished'])
        self.assertIn('finish', no_fin['results'][0]['error'])

        # 4. Batch replay by tag must execute all 51+ matching cases (no silent 50-case truncation)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            for i in range(51):
                clone = json.loads(json.dumps(case_doc))
                clone['id'] = f'eval-bulk-{i:03d}'
                clone['name'] = f'Bulk Case {i}'
                clone['tags'] = ['bulk-51']
                db.execute(
                    'INSERT INTO loop_eval_cases VALUES (?,?,?,?,?,?)',
                    (clone['id'], clone['loop_id'], clone['node_id'], 1000.0 + i, 1000.0 + i, json.dumps(clone, ensure_ascii=False)),
                )
            db.commit()
        bulk_dry = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': copied['draft_id'], 'tag': 'bulk-51', 'dry_run': True,
        })
        self.assertEqual(bulk_dry['summary']['total'], 51)
        self.assertEqual(len(bulk_dry['results']), 51)
        # 5. list_cases reports true total=51 matching tag count and supports offset pagination
        page1 = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'iter-opt', 'tag': 'bulk-51', 'limit': 50})
        self.assertEqual(len(page1['cases']), 50)
        self.assertEqual(page1['total'], 51)
        self.assertTrue(page1['has_more'])
        page2 = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'iter-opt', 'tag': 'bulk-51', 'limit': 50, 'offset': 50})
        self.assertEqual(len(page2['cases']), 1)
        self.assertEqual(page2['total'], 51)
        self.assertFalse(page2['has_more'])

    def test_interactive_finish_original_task_spec_and_chained_plan_diff(self):
        import os
        from loop_anything.interfaces.agent_tasks import change_task_in_run

        # 1. Baseline preserves creation-time task spec even after a pending task is manually updated later
        with self.store.edit(self.run_id) as run:
            run['tasks'].pop('train-next', None)
            t_step1 = add_task(run, {
                'id': 'task-orig-step1', 'node': 'train', 'round': 'round-2',
                'inputs': {'plan': {'literal': 'ORIGINAL_A'}},
                'outputs': {'metrics': {'id': 'task-orig-step1.metrics'}},
            }, {'agent': 'exec-dec-1'})
            t_step2 = add_task(run, {
                'id': 'task-orig-step2', 'node': 'train', 'round': 'round-2',
                'after': ['task-orig-step1'],
                'inputs': {'plan': {'literal': 'STEP2_B'}},
                'outputs': {'metrics': {'id': 'task-orig-step2.metrics'}},
            }, {'agent': 'exec-dec-1'})
            # Simulate human/operator updating step 1 from ORIGINAL_A to MANUAL_B before capture
            change_task_in_run(run, {
                'task_id': t_step1['id'], 'operation': 'update', 'reason': 'Manual post-decision tweak',
                'inputs': {'plan': {'literal': 'MANUAL_B'}},
            })

        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1', 'name': 'Chained plan & interactive TUI check',
        })
        case_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': captured['case_id']})['case']
        self.assertEqual(case_doc['baseline']['planned_tasks'][0]['inputs']['plan'], {'literal': 'ORIGINAL_A'})
        self.assertEqual(case_doc['baseline']['planned_tasks'][1]['after'], ['task-orig-step1'])

        # 2. Interactive (terminal=True) agent stays alive after finish AND produces the exact same 2-step chained plan
        #    with different Run-scoped task IDs -> replay must close cleanly, pass, AND report planned_tasks_changed=False!
        tui_agent = self.root / 'tui_agent.py'
        tui_agent.write_text(textwrap.dedent("""
            import json, pathlib, re, subprocess, sys, time
            prompt = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            t1 = json.loads(subprocess.check_output([
                sys.executable, client, 'edit_tasks', '--arguments', json.dumps({
                    'action': 'add_task', 'node_id': 'train', 'key': 'step1', 'round': 'round-2',
                    'inputs': {'plan': {'literal': 'ORIGINAL_A'}},
                })
            ], text=True))
            t1_id = t1['tasks'][0]['id']
            subprocess.check_call([
                sys.executable, client, 'edit_tasks', '--arguments', json.dumps({
                    'action': 'add_task', 'node_id': 'train', 'key': 'step2', 'round': 'round-2',
                    'after': [t1_id], 'inputs': {'plan': {'literal': 'STEP2_B'}},
                })
            ], stdout=subprocess.DEVNULL)
            subprocess.check_call([
                sys.executable, client, 'report_task', '--arguments', json.dumps({
                    'report_id': 'rep-tui-1', 'event': 'completed',
                    'envelope': {
                        'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}},
                        'state': [{'type': 'judgment', 'id': 'j-orig', 'value': {'strategy': 'OLD_STRATEGY'}}],
                    },
                })
            ], stdout=subprocess.DEVNULL)
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
            # Simulate an interactive CLI staying open in its TUI after calling finish
            time.sleep(30)
        """).strip(), encoding='utf-8')

        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'kind': 'agent', 'terminal': (os.name == 'posix'),
            'command': [sys.executable, '-u', str(tui_agent), '{{prompt_file}}'],
        })
        res = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': captured['case_id'], 'timeout': 10,
        })
        self.assertTrue(res['passed'], res)
        item = res['results'][0]
        self.assertTrue(item['candidate']['finished'])
        self.assertIsNone(item['error'])
        self.assertFalse(item['diff']['planned_tasks_changed'])
        self.assertFalse(item['diff']['changed'])
        self.assertLess(item['elapsed_seconds'], 8)

    def test_diff_symmetry_same_exec_revision_state_order_and_parallel_swap(self):
        from loop_anything.interfaces.agent_tasks import change_task_in_run
        from loop_anything.packaging.replay import _compute_diff

        # 1. Same-execution revision before finish IS captured in baseline, while later user edit is ignored
        with self.store.edit(self.run_id) as run:
            run['tasks'].pop('train-next', None)
            t_rev = add_task(run, {
                'id': 'task-self-rev', 'node': 'train', 'round': 'round-2',
                'inputs': {'plan': {'literal': 'INIT_A'}},
                'outputs': {'metrics': {'id': 'task-self-rev.metrics'}},
            }, {'agent': 'exec-dec-1'})
            change_task_in_run(run, {
                'task_id': t_rev['id'], 'operation': 'update', 'reason': 'Agent self-refinement before finish',
                'inputs': {'plan': {'literal': 'SELF_REVISED_B'}},
            }, actor={'kind': 'background', 'execution_id': 'exec-dec-1'})
            change_task_in_run(run, {
                'task_id': t_rev['id'], 'operation': 'update', 'reason': 'Later manual edit',
                'inputs': {'plan': {'literal': 'HUMAN_C'}},
            }, actor={'kind': 'user'})

        cap = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1', 'name': 'Self-revision baseline',
        })
        doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': cap['case_id']})['case']
        self.assertEqual(doc['baseline']['planned_tasks'][0]['inputs']['plan'], {'literal': 'SELF_REVISED_B'})

        # 2. Cross-record state_updates ordering & swapped independent parallel tasks must NOT trigger false diffs
        baseline = {
            'outputs': {'decision': {'ok': True}},
            'state_updates': [
                {'type': 'experiment_result', 'id': 'a', 'value': {'f1': 0.8}},
                {'type': 'judgment', 'id': 'j1', 'value': {'step': 1}},
                {'type': 'judgment', 'id': 'j1', 'value': {'step': 2}},
            ],
            'planned_tasks': [
                {'id': 't1-a', 'node': 'train', 'ref': 'exp-a', 'inputs': {'plan': {'literal': 'A'}}},
                {'id': 't1-b', 'node': 'train', 'ref': 'exp-b', 'inputs': {'plan': {'literal': 'B'}}},
            ],
        }
        candidate = {
            'outputs': {'decision': {'ok': True}},
            'state_updates': [
                {'type': 'judgment', 'id': 'j1', 'value': {'step': 1}},
                {'type': 'experiment_result', 'id': 'a', 'value': {'f1': 0.8}},
                {'type': 'judgment', 'id': 'j1', 'value': {'step': 2}},
            ],
            'planned_tasks': [
                {'id': 't2-b', 'node': 'train', 'ref': 'exp-b', 'inputs': {'plan': {'literal': 'B'}}},
                {'id': 't2-a', 'node': 'train', 'ref': 'exp-a', 'inputs': {'plan': {'literal': 'A'}}},
            ],
        }
        diff = _compute_diff(baseline, candidate)
        self.assertFalse(diff['state_changed'])
        self.assertFalse(diff['planned_tasks_changed'])
        self.assertFalse(diff['changed'])

    def test_auto_file_snapshot_restores_historical_files_and_isolates_replay_writes(self):
        from loop_anything.runtime.engine import Engine

        ws = self.root / 'exp_workspace'
        ws.mkdir()
        (ws / 'config.yaml').write_text('lr: 0.01\nstage: r1\n', encoding='utf-8')

        kb = self.root / 'shared_kb'
        kb.mkdir()
        (kb / 'rules.md').write_text('KB_RULE_AT_EXECUTION_TIME', encoding='utf-8')
        kb_skill = kb / 'SKILL.md'
        kb_skill.write_text('Read rules.md before deciding.', encoding='utf-8')
        self.tools.call('resources', {
            'action': 'set', 'resource_id': 'exp-kb', 'revision': 0,
            'name': 'Exp KB', 'location': str(kb), 'skill': str(kb_skill),
        })

        ext_dir = self.root / 'ext_outputs'
        ext_dir.mkdir()
        ext_metrics = ext_dir / 'metrics.json'
        ext_metrics.write_text('{"f1": 0.71, "tag": "ORIGINAL_METRICS"}', encoding='utf-8')
        ext_big = ext_dir / 'weights.bin'
        ext_big.write_bytes(b'B' * (2 * 1024 * 1024 + 32))

        fs_agent = self.root / 'fs_agent.py'
        fs_agent.write_text(textwrap.dedent("""
            import json, os, pathlib, re, subprocess, sys
            prompt = sys.stdin.read()
            m_ctx = re.search(r'Run context:\\s*(\\{.*\\})', prompt, re.S)
            ctx = json.loads(m_ctx.group(1))
            client = ctx['platform_client']
            cfg_path = pathlib.Path(os.getcwd()) / 'config.yaml'
            cfg_text = cfg_path.read_text(encoding='utf-8')
            kb_dir = pathlib.Path(ctx['resources'][0]['location'])
            kb_text = (kb_dir / 'rules.md').read_text(encoding='utf-8')
            metrics_path = pathlib.Path(ctx['inputs']['metrics_file'])
            metrics_text = metrics_path.read_text(encoding='utf-8')
            big_exists = pathlib.Path(ctx['inputs']['big_file']).is_file()
            # Mutate local workspace & write a new report file during execution
            cfg_path.write_text(cfg_text + 'touched: true\\n', encoding='utf-8')
            out_note = pathlib.Path(os.getcwd()) / 'decision_note.md'
            out_note.write_text('Written from cwd=' + os.getcwd() + '\\n', encoding='utf-8')
            rep = subprocess.run([
                sys.executable, client, 'report_task', '--arguments', json.dumps({
                    'report_id': 'rep-fs-1', 'event': 'completed',
                    'envelope': {
                        'outputs': {'decision': {
                            'cfg': cfg_text.strip(),
                            'kb': kb_text.strip(),
                            'metrics': json.loads(metrics_text)['tag'],
                            'big_exists': big_exists,
                            'note_path': str(out_note),
                        }},
                    },
                })
            ], capture_output=True, text=True)
            assert rep.returncode == 0, rep.stderr + rep.stdout
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
        """).strip(), encoding='utf-8')

        bp = {
            'schema_version': 2,
            'id': 'fs-loop',
            'name': 'File Snapshot Loop',
            'version': '1',
            'handbook': {'instructions': 'Read local files and decide.'},
            'records': {'decision': {'type': 'object'}},
            'nodes': {
                'decide': {
                    'label': 'Decide',
                    'instructions': 'Inspect files and write note.',
                    'resources': ['exp-kb'],
                    'inputs': {
                        'metrics_file': {'type': 'string'},
                        'big_file': {'type': 'string'},
                    },
                    'outputs': {'decision': {'record_type': 'decision'}},
                },
            },
            'entry': 'decide',
            'seed': {
                'id': 'decide-fs',
                'node': 'decide',
                'inputs': {
                    'metrics_file': {'literal': str(ext_metrics)},
                    'big_file': {'literal': str(ext_big)},
                },
                'outputs': {'decision': {'id': 'decide-fs.decision'}},
            },
        }
        impls = {
            'decide': {'options': {'default': {
                'kind': 'agent', 'command': [sys.executable, str(fs_agent)], 'cwd': str(ws),
            }}, 'default': 'default'},
        }
        key = self.store.publish(bp, impls)['key']

        # Execute real live Run via Engine + loopback HTTP so timeline_runtime auto-captures before/after snapshots
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        tools_ref = self.tools

        class _LiveHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))).decode('utf-8'))
                res = tools_ref.respond(req['tool'], req.get('arguments') or {})
                body = json.dumps(res, ensure_ascii=False).encode('utf-8')
                self.send_response(200 if res.get('ok') else 400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        engine = Engine(self.store)
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), _LiveHandler)
        engine.platform_url = f'http://127.0.0.1:{httpd.server_port}'
        srv_thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        srv_thread.start()
        try:
            started = self.tools.call('start_run', {'request_id': 'fs-live-1', 'key': key, 'title': 'Live FS Run'})
            engine.tick(started['run_id'])
            deadline = time.time() + 15
            while time.time() < deadline:
                cur = self.store.get(started['run_id'])
                execs = cur.get('executions') or []
                if cur['tasks']['decide-fs']['status'] == 'completed' and execs and not execs[0].get('worker_active'):
                    break
                time.sleep(0.05)
            cur = self.store.get(started['run_id'])
            self.assertEqual(cur['tasks']['decide-fs']['status'], 'completed', cur['executions'])
        finally:
            httpd.shutdown()
            srv_thread.join(timeout=5)
            httpd.server_close()
            engine.close()

        # Now corrupt/overwrite ALL host files AFTER the live Run finished (simulating later rounds!)
        (ws / 'config.yaml').write_text('lr: 0.99\nstage: LATER_SPOILER_R5\n', encoding='utf-8')
        (kb / 'rules.md').write_text('LATER_MUTATED_KB_SPOILER', encoding='utf-8')
        ext_metrics.write_text('{"f1": 0.99, "tag": "LATER_SPOILER_METRICS"}', encoding='utf-8')
        (ws / 'decision_note.md').write_text('HOST_NOTE_DO_NOT_TOUCH\n', encoding='utf-8')

        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': started['run_id'], 'task_id': 'decide-fs', 'name': 'Historical FS snapshot case',
        })
        self.assertGreaterEqual(captured['case']['file_snapshot']['file_count'], 3)
        case_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': captured['case_id']})['case']
        self.assertEqual(case_doc['snapshot']['files']['source'], 'execution_before')
        self.assertTrue(any(fc['path'].endswith('decision_note.md') and fc['kind'] == 'added' for fc in case_doc['baseline']['file_changes']))

        # Replay: must restore ORIGINAL pre-execution files (zero spoiler), keep big file accessible,
        # normalize output paths back to logical paths, and leave host files 100% UNTOUCHED!
        res = self.tools.call('check_loop', {'mode': 'replay', 'key': key, 'case_id': captured['case_id'], 'timeout': 30})
        self.assertTrue(res['passed'], res)
        item = res['results'][0]
        dec = item['candidate']['outputs']['decision']
        self.assertEqual(dec['cfg'], 'lr: 0.01\nstage: r1')
        self.assertEqual(dec['kb'], 'KB_RULE_AT_EXECUTION_TIME')
        self.assertEqual(dec['metrics'], 'ORIGINAL_METRICS')
        self.assertTrue(dec['big_exists'])
        self.assertEqual(dec['note_path'], str((ws / 'decision_note.md').resolve()))
        self.assertEqual(item['sandbox']['source'], 'execution_before')
        self.assertFalse(item['diff']['outputs_changed'], item['diff'])
        self.assertFalse(item['diff']['files_changed'], (case_doc['baseline'].get('file_changes'), item['candidate'].get('file_changes')))
        self.assertFalse(item['diff']['changed'], item['diff'])

        # Host files must still hold the post-run values untouched by replay!
        self.assertEqual((ws / 'config.yaml').read_text(encoding='utf-8'), 'lr: 0.99\nstage: LATER_SPOILER_R5\n')
        self.assertEqual((ws / 'decision_note.md').read_text(encoding='utf-8'), 'HOST_NOTE_DO_NOT_TOUCH\n')
        self.assertEqual((kb / 'rules.md').read_text(encoding='utf-8'), 'LATER_MUTATED_KB_SPOILER')

    def test_paired_ab_replay_baseline_eval_run_tracks_fixes_regressions_and_file_diffs(self):
        # Create two cases with assertions: case1 fails under old agent, case2 passes under old agent.
        c1 = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Case 1 needs NEW_STRATEGY', 'tags': ['ab-suite'],
            'assertions': [{'message': 'Must adopt NEW_STRATEGY', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.strategy'}, 'NEW_STRATEGY']}}],
        })
        c2 = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Case 2 needs seen_count >= 1', 'tags': ['ab-suite'],
            'assertions': [{'message': 'Must read prior result', 'test': {'op': 'ge', 'args': [{'path': 'candidate.outputs.decision.seen_count'}, 1]}}],
        })

        # Set up an external local directory to verify live_fallback sandbox isolation on legacy (unsnapshotted) cases too!
        ab_ws = self.root / 'ab_workspace'
        ab_ws.mkdir()
        (ab_ws / 'policy.txt').write_text('initial\n', encoding='utf-8')

        def _make_agent(filename, strategy, seen_count, write_text):
            p = self.root / filename
            p.write_text(textwrap.dedent(f"""
                import json, os, pathlib, re, subprocess, sys
                prompt = sys.stdin.read()
                client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
                (pathlib.Path(os.getcwd()) / 'policy.txt').write_text({write_text!r}, encoding='utf-8')
                rep = subprocess.run([
                    sys.executable, client, 'report_task', '--arguments', json.dumps({{
                        'report_id': 'rep-ab', 'event': 'completed',
                        'envelope': {{'outputs': {{'decision': {{'strategy': {strategy!r}, 'seen_count': {seen_count}}}}}}},
                    }})
                ], capture_output=True, text=True)
                assert rep.returncode == 0, rep.stderr + rep.stdout
                subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{{}}'], stdout=subprocess.DEVNULL)
            """).strip(), encoding='utf-8')
            return p

        # Run Baseline A (v1 draft with OLD_STRATEGY): Case 1 fails, Case 2 passes
        agent_a = _make_agent('agent_a.py', 'OLD_STRATEGY', 1, 'from_A\n')
        draft_a = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft_a['draft_id'], 'revision': draft_a['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(agent_a)], 'cwd': str(ab_ws),
        })
        run_a = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': draft_a['draft_id'], 'tag': 'ab-suite',
            'notes': 'Baseline A', 'timeout': 30,
        })
        self.assertEqual(run_a['summary']['passed'], 1)
        self.assertEqual(run_a['summary']['failed'], 1)
        # Live fallback sandbox must have protected ab_ws/policy.txt on disk!
        self.assertEqual((ab_ws / 'policy.txt').read_text(encoding='utf-8'), 'initial\n')
        self.assertEqual(run_a['results'][0]['sandbox']['source'], 'live_fallback')

        # Run Candidate B (v2 draft with NEW_STRATEGY) paired against Baseline A -> 1 fixed, 1 still_pass, 0 regressed!
        agent_b = _make_agent('agent_b.py', 'NEW_STRATEGY', 1, 'from_B\n')
        draft_b = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft_b['draft_id'], 'revision': draft_b['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(agent_b)], 'cwd': str(ab_ws),
        })
        run_b = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': draft_b['draft_id'], 'tag': 'ab-suite',
            'baseline_eval_run_id': run_a['eval_run_id'],
            'notes': 'Candidate B fixes strategy', 'timeout': 30,
        })
        self.assertTrue(run_b['passed'], run_b)
        self.assertEqual(run_b['baseline_run']['eval_run_id'], run_a['eval_run_id'])
        self.assertEqual(run_b['summary']['fixed'], 1)
        self.assertEqual(run_b['summary']['still_pass'], 1)
        self.assertEqual(run_b['summary']['regressed'], 0)
        by_cid = {r['case_id']: r for r in run_b['results']}
        self.assertEqual(by_cid[c1['case_id']]['regression'], 'fixed')
        self.assertEqual(by_cid[c2['case_id']]['regression'], 'still_pass')
        self.assertEqual(by_cid[c1['case_id']]['comparison_mode'], 'eval_run')
        self.assertTrue(by_cid[c1['case_id']]['diff']['files_changed'])
        self.assertIn('historical_baseline', by_cid[c1['case_id']])
        self.assertEqual((ab_ws / 'policy.txt').read_text(encoding='utf-8'), 'initial\n')

        # Run Candidate C that breaks Case 2 (seen_count=0) against Candidate B -> 1 regressed!
        agent_c = _make_agent('agent_c.py', 'NEW_STRATEGY', 0, 'from_B\n')
        draft_c = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft_c['draft_id'], 'revision': draft_c['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(agent_c)], 'cwd': str(ab_ws),
        })
        run_c = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': draft_c['draft_id'], 'tag': 'ab-suite',
            'baseline_eval_run_id': run_b['eval_run_id'],
            'notes': 'Candidate C regresses Case 2', 'timeout': 30,
        })
        self.assertFalse(run_c['passed'])
        self.assertEqual(run_c['summary']['regressed'], 1)
        self.assertEqual(run_c['summary']['still_pass'], 1)
        by_cid_c = {r['case_id']: r for r in run_c['results']}
        self.assertEqual(by_cid_c[c2['case_id']]['regression'], 'regressed')
        # Same policy.txt content as B -> files_changed must be False!
        self.assertFalse(by_cid_c[c1['case_id']]['diff']['files_changed'])

        # list_runs exposes baseline_run metadata
        listed_runs = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list_runs', 'loop_id': 'iter-opt'})
        run_b_meta = next(r for r in listed_runs['eval_runs'] if r['id'] == run_b['eval_run_id'])
        self.assertEqual(run_b_meta['baseline_run']['eval_run_id'], run_a['eval_run_id'])

    def test_candidate_code_overlay_venv_large_relative_file_nested_kb_default_pkg_diff_and_ab_guards(self):
        # Covers all 7 everyday offline replay edge cases:
        # 1) candidate local script updated in cwd runs NEW code against HISTORICAL data inputs
        # 2) nested knowledge/ shared resource inside project root maps to knowledge/rules.md (not root rules.md)
        # 3) > 2 MiB relative devset.jsonl in cwd remains readable in sandbox
        # 4) project .venv/bin/python interpreter launches cleanly
        # 5) default package cwd (no explicit cwd) tracks report.txt file_changes across A/B
        # 6) legacy unsnapshotted case paired A/B reuses Run A's input snapshot when disk mutates in between
        # 7) raising assertion threshold alone does NOT falsely mark identical candidate B as 'regressed'
        proj = self.root / 'real_proj'
        kb_sub = proj / 'knowledge'
        venv_bin = proj / '.venv' / 'bin'
        kb_sub.mkdir(parents=True)
        venv_bin.mkdir(parents=True)

        # Wrapper interpreter inside .venv/bin/python delegating to real sys.executable
        venv_py = venv_bin / 'python'
        venv_py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding='utf-8')
        venv_py.chmod(0o755)

        (proj / 'rules.md').write_text('ROOT_WRONG_RULE', encoding='utf-8')
        (kb_sub / 'rules.md').write_text('SUBDIR_RIGHT_RULE', encoding='utf-8')
        kb_sub_skill = kb_sub / 'SKILL.md'
        kb_sub_skill.write_text('Read rules.md in this resource folder.', encoding='utf-8')
        (proj / 'metrics.json').write_text('{"score": 0.9}', encoding='utf-8')
        devset = proj / 'devset.jsonl'
        devset.write_bytes(b'{"x": 1}\n' * ((2 * 1024 * 1024 // 9) + 1024))  # > 2 MiB

        self.tools.call('resources', {
            'action': 'set', 'resource_id': 'nested-kb', 'revision': 0,
            'name': 'Nested KB', 'location': str(kb_sub), 'skill': str(kb_sub_skill),
        })

        def _write_decision_py(impl_tag):
            (proj / 'decision.py').write_text(textwrap.dedent(f"""
                import json, os, pathlib, re, subprocess, sys
                prompt = sys.stdin.read()
                ctx = json.loads(re.search(r'Run context:\\s*(\\{{\\s*.*\\}})', prompt, re.S).group(1))
                client = ctx['platform_client']
                kb_dir = pathlib.Path(ctx['resources'][0]['location'])
                kb_rule = (kb_dir / 'rules.md').read_text(encoding='utf-8').strip()
                score = json.loads(pathlib.Path('metrics.json').read_text(encoding='utf-8'))['score']
                devset_size = pathlib.Path('devset.jsonl').stat().st_size
                rep = subprocess.run([
                    sys.executable, client, 'report_task', '--arguments', json.dumps({{
                        'report_id': 'rep-p1', 'event': 'completed',
                        'envelope': {{'outputs': {{'decision': {{
                            'impl': {impl_tag!r},
                            'kb_rule': kb_rule,
                            'score': score,
                            'devset_ok': devset_size > 2 * 1024 * 1024,
                        }}}}}},
                    }})
                ], capture_output=True, text=True)
                assert rep.returncode == 0, rep.stderr + rep.stdout
                subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{{}}'], stdout=subprocess.DEVNULL)
            """).strip(), encoding='utf-8')

        _write_decision_py('implementation A')
        bp = {
            'schema_version': 2,
            'id': 'everyday-loop',
            'name': 'Everyday Loop',
            'version': '1',
            'handbook': {'instructions': 'Run local decision.'},
            'records': {'decision': {'type': 'object'}},
            'nodes': {
                'decide': {
                    'label': 'Decide',
                    'instructions': 'Run decision.py',
                    'resources': ['nested-kb'],
                    'inputs': {},
                    'outputs': {'decision': {'record_type': 'decision'}},
                },
            },
            'entry': 'decide',
            'seed': {'id': 'd-1', 'node': 'decide', 'inputs': {}, 'outputs': {'decision': {'id': 'd-1.decision'}}},
        }
        impls = {
            'decide': {'options': {'default': {
                'kind': 'agent', 'command': [str(venv_py), 'decision.py'], 'cwd': str(proj),
            }}, 'default': 'default'},
        }
        key = self.store.publish(bp, impls)['key']

        # Run historical online execution (captures implementation A + metrics.json=0.9 + nested-kb + >2MB devset)
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from loop_anything.runtime.engine import Engine
        tools_ref = self.tools

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))).decode('utf-8'))
                res = tools_ref.respond(req['tool'], req.get('arguments') or {})
                body = json.dumps(res, ensure_ascii=False).encode('utf-8')
                self.send_response(200 if res.get('ok') else 400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        engine = Engine(self.store)
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), _H)
        engine.platform_url = f'http://127.0.0.1:{httpd.server_port}'
        th = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        th.start()
        try:
            st_run = self.tools.call('start_run', {'request_id': 'ev-1', 'key': key, 'title': 'Everyday Run'})
            engine.tick(st_run['run_id'])
            deadline = time.time() + 15
            while time.time() < deadline:
                cur = self.store.get(st_run['run_id'])
                exs = cur.get('executions') or []
                if cur['tasks']['d-1']['status'] == 'completed' and exs and not exs[0].get('worker_active'):
                    break
                time.sleep(0.05)
            self.assertEqual(self.store.get(st_run['run_id'])['tasks']['d-1']['status'], 'completed')
        finally:
            httpd.shutdown()
            th.join(timeout=5)
            httpd.server_close()
            engine.close()

        cap = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': st_run['run_id'], 'task_id': 'd-1', 'name': 'Everyday Case',
        })

        # Now update decision.py on disk to implementation B AND corrupt live metrics.json to 0.1!
        _write_decision_py('implementation B')
        (proj / 'metrics.json').write_text('{"score": 0.1}', encoding='utf-8')
        draft = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})
        rep_b = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': draft['draft_id'], 'case_id': cap['case_id'], 'timeout': 30,
        })
        self.assertTrue(rep_b['passed'], rep_b)
        out_b = rep_b['results'][0]['candidate']['outputs']['decision']
        self.assertEqual(out_b['impl'], 'implementation B')        # Candidate code B executed!
        self.assertEqual(out_b['score'], 0.9)                      # Historical input 0.9 restored!
        self.assertEqual(out_b['kb_rule'], 'SUBDIR_RIGHT_RULE')    # Nested knowledge/ preserved!
        self.assertTrue(out_b['devset_ok'])                        # > 2 MiB relative devset readable!
        self.assertEqual(rep_b['results'][0]['candidate']['file_changes'], [])  # Code overlay not reported as diff!

        # Default package directory (no explicit cwd) report.txt diff + Legacy unsnapshotted paired A/B + Threshold change
        legacy_ws = self.root / 'legacy_ab_ws'
        legacy_ws.mkdir()
        (legacy_ws / 'metrics.json').write_text('{"score": 0.9}', encoding='utf-8')
        legacy_case = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Legacy Unsnapshotted Case',
            'assertions': [{'message': 'score >= 0.8', 'test': {'op': 'ge', 'args': [{'path': 'candidate.outputs.decision.score'}, 0.8]}}],
        })

        # First test default package directory (no explicit cwd!) writing report.txt = "A" vs "B"
        def _make_pkg_writer(filename, report_body):
            p = self.root / filename
            p.write_text(textwrap.dedent(f"""
                import json, pathlib, re, subprocess, sys
                prompt = sys.stdin.read()
                client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
                pathlib.Path('report.txt').write_text({report_body!r}, encoding='utf-8')
                txt = pathlib.Path('report.txt').read_text(encoding='utf-8')
                subprocess.check_call([sys.executable, client, 'report_task', '--arguments', json.dumps({{
                    'report_id': 'rep-pkg', 'event': 'completed',
                    'envelope': {{'outputs': {{'decision': {{'score': 0.9, 'len': len(txt)}}}}}},
                }})], stdout=subprocess.DEVNULL)
                subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{{}}'], stdout=subprocess.DEVNULL)
            """).strip(), encoding='utf-8')
            return p

        pkg_script_a = _make_pkg_writer('pkg_a.py', 'A')
        pkg_script_b = _make_pkg_writer('pkg_b.py', 'B')
        d_pkg_a = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': d_pkg_a['draft_id'], 'revision': d_pkg_a['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(pkg_script_a)],
        })
        d_pkg_b = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': d_pkg_b['draft_id'], 'revision': d_pkg_b['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(pkg_script_b)],
        })
        pkg_run_a = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': d_pkg_a['draft_id'], 'case_id': legacy_case['case_id'], 'timeout': 30})
        self.assertEqual(len(pkg_run_a['results'][0]['candidate']['file_changes']), 1)
        self.assertEqual(pkg_run_a['results'][0]['candidate']['file_changes'][0]['path'], '@package/report.txt')
        pkg_run_b = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': d_pkg_b['draft_id'], 'case_id': legacy_case['case_id'],
            'baseline_eval_run_id': pkg_run_a['eval_run_id'], 'timeout': 30,
        })
        self.assertEqual(pkg_run_b['summary']['changed'], 1)
        self.assertTrue(pkg_run_b['results'][0]['diff']['files_changed'])

        # Next test legacy unsnapshotted paired A/B input stability + threshold-only update (0.8 -> 0.95)
        reader_script = self.root / 'legacy_reader.py'
        reader_script.write_text(textwrap.dedent("""
            import json, pathlib, re, subprocess, sys
            prompt = sys.stdin.read()
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            sc = json.loads(pathlib.Path('metrics.json').read_text(encoding='utf-8'))['score']
            subprocess.check_call([sys.executable, client, 'report_task', '--arguments', json.dumps({
                'report_id': 'rep-leg', 'event': 'completed',
                'envelope': {'outputs': {'decision': {'score': sc}}},
            })], stdout=subprocess.DEVNULL)
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
        """).strip(), encoding='utf-8')
        d_leg = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': d_leg['draft_id'], 'revision': d_leg['revision'],
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(reader_script)], 'cwd': str(legacy_ws),
        })
        leg_run_a = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': d_leg['draft_id'], 'case_id': legacy_case['case_id'], 'timeout': 30})
        self.assertTrue(leg_run_a['passed'])
        # Reusable snapshot is persisted in SQLite, NEVER leaked into tool stdout or eval_run results payload!
        self.assertNotIn('input_files_snapshot', leg_run_a['results'][0])
        self.assertNotIn('_reusable_input_snapshot', leg_run_a['results'][0])

        # Mutate live disk metrics.json to 0.6 between A and B -> paired Run B must reuse Run A's 0.9 snapshot!
        (legacy_ws / 'metrics.json').write_text('{"score": 0.6}', encoding='utf-8')
        leg_run_b = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': d_leg['draft_id'], 'case_id': legacy_case['case_id'],
            'baseline_eval_run_id': leg_run_a['eval_run_id'], 'timeout': 30,
        })
        self.assertTrue(leg_run_b['passed'], leg_run_b)
        self.assertEqual(leg_run_b['results'][0]['candidate']['outputs']['decision']['score'], 0.9)
        self.assertEqual(leg_run_b['results'][0]['sandbox']['source'], 'paired_baseline')
        self.assertEqual(leg_run_b['summary']['regressed'], 0)

        # Chained A -> B -> D: pairing against Run B must STILL inherit the pinned 0.9 input snapshot,
        # and assertions referencing `baseline` / `diff` must keep a stable historical reference frame across standalone and paired runs!
        hist_strategy = leg_run_a['results'][0]['baseline']['outputs']['decision']['strategy']
        self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update', 'case_id': legacy_case['case_id'],
            'assertions': [
                {'message': 'historical baseline frame stable', 'test': {'op': 'eq', 'args': [{'path': 'baseline.outputs.decision.strategy'}, hist_strategy]}},
                {'message': 'historical diff frame stable', 'test': {'op': 'eq', 'args': [{'path': 'diff.outputs_changed'}, True]}},
                {'message': 'ab diff sees identical candidate', 'test': {'op': 'eq', 'args': [{'path': 'ab_diff.outputs_changed'}, False]}},
                {'message': 'score >= 0.8', 'test': {'op': 'ge', 'args': [{'path': 'candidate.outputs.decision.score'}, 0.8]}},
            ],
        })
        leg_run_d = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': d_leg['draft_id'], 'case_id': legacy_case['case_id'],
            'baseline_eval_run_id': leg_run_b['eval_run_id'], 'timeout': 30,
        })
        self.assertTrue(leg_run_d['passed'], leg_run_d)
        self.assertEqual(leg_run_d['results'][0]['candidate']['outputs']['decision']['score'], 0.9)

        # Now raise assertion threshold from 0.8 to 0.95 without changing code/input/output -> regressed MUST be 0!
        self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update', 'case_id': legacy_case['case_id'],
            'assertions': [{'message': 'score >= 0.95', 'test': {'op': 'ge', 'args': [{'path': 'candidate.outputs.decision.score'}, 0.95]}}],
        })
        leg_run_c = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': d_leg['draft_id'], 'case_id': legacy_case['case_id'],
            'baseline_eval_run_id': leg_run_a['eval_run_id'], 'timeout': 30,
        })
        self.assertFalse(leg_run_c['passed'])
        self.assertEqual(leg_run_c['summary']['changed'], 0)
        self.assertEqual(leg_run_c['summary']['regressed'], 0)
        self.assertEqual(leg_run_c['summary']['still_fail'], 1)
        self.assertEqual(leg_run_c['summary']['assertions_changed'], 1)
        self.assertTrue(leg_run_c['results'][0]['assertions_changed'])


if __name__ == '__main__':
    unittest.main()
