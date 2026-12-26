"""Consolidated tests for offline decision-node replay, eval suites, and sandboxed file snapshots."""
from contextlib import closing
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import change_task_in_run
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging import file_snapshots
from loop_anything.packaging.replay import _compute_diff
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.machine_identity import MachineIdentity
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


class FileSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == 'nt'))
        self.addCleanup(self.tmp.cleanup)
        if os.name == 'nt':
            self.addCleanup(gc.collect)
        self.root = Path(self.tmp.name).resolve() if os.name == 'nt' else Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.db_path = self.root / 'data' / 'platform.sqlite3'
        self.store = Store(self.db_path)

    def test_capture_dedup_guardrails_nested_subpath_large_passthrough_and_venv_remap(self):
        ws = self.root / 'project'
        kb = ws / 'knowledge'
        venv_bin = ws / '.venv' / 'bin'
        kb.mkdir(parents=True)
        venv_bin.mkdir(parents=True)
        (ws / 'config.yaml').write_text('lr: 0.01\n', encoding='utf-8')
        (kb / 'notes.md').write_text('lr: 0.01\n', encoding='utf-8')  # identical bytes -> deduplicated blob
        (ws / 'rules.md').write_text('ROOT_RULES\n', encoding='utf-8')
        (kb / 'rules.md').write_text('KNOWLEDGE_SUBDIR_RULES\n', encoding='utf-8')
        (ws / '.env').write_text('SECRET=topsecret\n', encoding='utf-8')
        (ws / '.git').mkdir()
        (ws / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        big_devset = ws / 'devset.jsonl'
        big_devset.write_bytes(b'{"id":1}\n' * ((file_snapshots.MAX_FILE_BYTES // 9) + 1024))
        os.symlink(ws / 'config.yaml', ws / 'link.txt')
        fake_py = venv_bin / 'python'
        fake_py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        fake_py.chmod(0o755)

        ext_dir = self.root / 'external'
        ext_dir.mkdir()
        ext_small = ext_dir / 'metrics.json'
        ext_small.write_text('{"f1": 0.88}\n', encoding='utf-8')
        ext_big = ext_dir / 'checkpoint.pt'
        ext_big.write_bytes(b'y' * (file_snapshots.MAX_FILE_BYTES + 64))

        snap = file_snapshots._capture_targets(
            self.store.filename,
            [
                {'path': str(ws), 'role': 'cwd'},
                {'path': str(kb), 'role': 'shared_resource', 'resource_id': 'exp-kb'},
                {'path': str(Path.home()), 'role': 'cwd'},
                {'path': str(self.db_path.parent), 'role': 'cwd'},
            ],
            [
                {'path': str(ext_small), 'role': 'referenced_file'},
                {'path': str(ext_big), 'role': 'referenced_file'},
            ],
            source='execution_before',
        )

        self.assertEqual(len(snap['roots']), 1)
        root_entry = snap['roots'][0]
        self.assertEqual(set(root_entry['files'].keys()), {'config.yaml', 'knowledge/notes.md', 'rules.md', 'knowledge/rules.md'})
        self.assertEqual(root_entry['files']['config.yaml']['sha256'], root_entry['files']['knowledge/notes.md']['sha256'])
        self.assertEqual(set(root_entry['roles']), {'cwd', 'shared_resource'})
        skipped_reasons = {s['path']: s['reason'] for s in root_entry['skipped']}
        self.assertEqual(skipped_reasons.get('.env'), 'excluded')
        self.assertEqual(skipped_reasons.get('devset.jsonl'), 'too_large')
        self.assertEqual(skipped_reasons.get('link.txt'), 'symlink')
        self.assertTrue(any(r['reason'] == 'unsafe_root' for r in snap['skipped_roots']))
        self.assertTrue(any(r['reason'] == 'platform_data_dir' for r in snap['skipped_roots']))
        self.assertEqual([f['path'] for f in snap['files']], [str(ext_small)])

        blobs = [p for p in (self.db_path.parent / 'file_blobs').rglob('*') if p.is_file()]
        self.assertEqual(len(blobs), 4)  # config.yaml/notes.md deduplicated + 2 rules.md + ext_small

        sb = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sb_nested')
        fwd = sb['forward']
        sb_root = Path(sb['root_mounts'][0]['sandbox_path'])
        mapped_kb = Path(fwd(str(kb)))
        self.assertEqual(mapped_kb, sb_root / 'knowledge')
        self.assertEqual((mapped_kb / 'rules.md').read_text(encoding='utf-8'), 'KNOWLEDGE_SUBDIR_RULES\n')
        self.assertEqual((sb_root / 'rules.md').read_text(encoding='utf-8'), 'ROOT_RULES\n')

        # >2 MiB devset.jsonl copied into sandbox for write isolation and omitted from untouched diff
        sb_devset = sb_root / 'devset.jsonl'
        orig_host_size = big_devset.stat().st_size
        self.assertTrue(sb_devset.is_file() and not sb_devset.is_symlink())
        self.assertEqual(file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb), [])
        sb_devset.write_text('{"id":999,"overwritten_in_sandbox":true}\n', encoding='utf-8')
        self.assertEqual(big_devset.stat().st_size, orig_host_size)
        p_changes = file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb)
        self.assertEqual([(c['path'], c['kind']) for c in p_changes], [(f'{ws}/devset.jsonl', 'modified')])

        # .venv interpreter path is preserved without rewriting into sandbox, while .venv symlink exists
        self.assertEqual(fwd(str(fake_py)), str(fake_py))
        self.assertTrue((sb_root / '.venv' / 'bin' / 'python').is_file())

    def test_materialize_remap_unmap_sandbox_diff_and_candidate_code_overlay(self):
        ws = self.root / 'proj'
        ws.mkdir()
        (ws / 'cfg.yaml').write_text('mode: old\n', encoding='utf-8')
        (ws / 'runner.py').write_text('import helper\nprint("v1")\n', encoding='utf-8')
        (ws / 'service.py').write_text('BUGGY_ROUND_1 = True\n', encoding='utf-8')
        (ws / 'old_helper.py').write_text('STALE = 1\n', encoding='utf-8')
        ext = self.root / 'ext'
        ext.mkdir()
        ext_file = ext / 'metrics.json'
        ext_file.write_text('{"score": 0.5}\n', encoding='utf-8')
        ext_ai_cli = self.root / 'fake_codex_cli.py'
        ext_ai_cli.write_text('print("external ai cli")\n', encoding='utf-8')

        snap = file_snapshots.capture_live_snapshot(
            self.store.filename, cwd=str(ws),
            context_values={'report': f'Read {ext_file} and {ws}/cfg.yaml; ignore {ws}2/other.yaml'},
            source='execution_before',
        )
        sb = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sandbox')
        self.assertTrue(sb['active'])
        sb_root = sb['root_mounts'][0]['sandbox_path']
        sb_ext = sb['file_mounts'][0]['sandbox_path']

        payload = {
            'cwd': str(ws), 'cfg': f'{ws}/cfg.yaml', 'sibling_dir': f'{ws}2/cfg.yaml',
            'ext_small': str(ext_file), 'ext_sibling': f'{ext}/checkpoint.pt',
            'prose': f'file://{ws}/cfg.yaml --metrics={ext_file} other={ws}2/x',
        }
        remapped = file_snapshots.remap_value(payload, sb['forward'])
        self.assertEqual(remapped['cwd'], sb_root)
        self.assertEqual(remapped['cfg'], f'{sb_root}/cfg.yaml')
        self.assertEqual(remapped['sibling_dir'], f'{ws}2/cfg.yaml')
        self.assertEqual(remapped['ext_small'], sb_ext)
        self.assertEqual(remapped['ext_sibling'], f'{ext}/checkpoint.pt')
        self.assertIn(f'file://{sb_root}/cfg.yaml', remapped['prose'])
        self.assertIn(f'other={ws}2/x', remapped['prose'])

        ws_res = str(ws.resolve())
        restored = file_snapshots.remap_value(remapped, sb['reverse'])
        self.assertEqual(restored['cwd'], ws_res)
        self.assertEqual(restored['sibling_dir'], f'{ws}2/cfg.yaml')
        self.assertEqual(restored['ext_small'], str(ext_file))

        (Path(sb_root) / 'cfg.yaml').write_text(f'mode: new\nref: {sb_root}/note.md\n', encoding='utf-8')
        (Path(sb_root) / 'note.md').write_text('added note\n', encoding='utf-8')
        Path(sb_ext).write_text('{"score": 0.9}\n', encoding='utf-8')
        self.assertEqual((ws / 'cfg.yaml').read_text(encoding='utf-8'), 'mode: old\n')
        self.assertEqual(ext_file.read_text(encoding='utf-8'), '{"score": 0.5}\n')

        by_path = {c['path']: c for c in file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb)}
        self.assertEqual(set(by_path.keys()), {f'{ws}/cfg.yaml', f'{ws}/note.md', str(ext_file)})
        self.assertIn(f'+ref: {ws_res}/note.md', by_path[f'{ws}/cfg.yaml']['diff'])
        self.assertEqual(by_path[f'{ws}/note.md']['kind'], 'added')

        # Candidate code overlay: AI CLI keeps historical repo; local runner overlays v2 scripts & deletes removed helper
        (ws / 'runner.py').write_text('print("v2")\n', encoding='utf-8')
        (ws / 'service.py').write_text('BUGGY_ROUND_1 = False\n', encoding='utf-8')
        (ws / 'old_helper.py').unlink()

        sb_ai = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sb_ai')
        file_snapshots.overlay_candidate_code(self.store.filename, sb_ai, argv=['/usr/bin/python3', str(ext_ai_cli)], raw_cwd=str(ws))
        sb_ai_root = Path(sb_ai['root_mounts'][0]['sandbox_path'])
        self.assertEqual((sb_ai_root / 'service.py').read_text(encoding='utf-8'), 'BUGGY_ROUND_1 = True\n')
        self.assertTrue((sb_ai_root / 'old_helper.py').is_file())

        sb_local = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sb_local')
        file_snapshots.overlay_candidate_code(self.store.filename, sb_local, argv=['/bin/sh', '-c', 'python3 runner.py'], raw_cwd=str(ws))
        sb_local_root = Path(sb_local['root_mounts'][0]['sandbox_path'])
        self.assertEqual((sb_local_root / 'runner.py').read_text(encoding='utf-8'), 'print("v2")\n')
        self.assertEqual((sb_local_root / 'service.py').read_text(encoding='utf-8'), 'BUGGY_ROUND_1 = False\n')
        self.assertFalse((sb_local_root / 'old_helper.py').exists())
        self.assertEqual(file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb_local), [])


class OfflineReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == 'nt'))
        self.addCleanup(self.tmp.cleanup)
        if os.name == 'nt':
            self.addCleanup(gc.collect)
        self.root = Path(self.tmp.name).resolve() if os.name == 'nt' else Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'replay_host.sqlite3')
        self.store.identity_dir = self.root / 'identity'
        self.tools = PlatformTools(self.store)

        self.agent_script = self.root / 'fake_agent.py'
        self.agent_script.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent("""
            prompt = sys.stdin.read()
            ctx = parse_ctx(prompt)
            marker = 'USE_NEW_STRATEGY' if 'prefer-distill' in prompt else 'OLD_STRATEGY'
            state = call_tool(ctx, 'read_timeline_data', {'collection': 'state'})
            seen_metrics = [r['value'] for r in state.get('records', []) if r.get('type') == 'experiment_result']
            call_tool(ctx, 'report_task', {
                'report_id': 'rep-replay-1', 'event': 'completed',
                'envelope': {
                    'outputs': {'decision': {'strategy': marker, 'seen_count': len(seen_metrics)}},
                    'state': [{'type': 'judgment', 'id': 'j-replay', 'value': {'strategy': marker}}],
                    'operations': [{'tool': 'add_task', 'arguments': {'node_id': 'train', 'key': 'next-exp', 'inputs': {'plan': {'literal': marker}}}}],
                },
            })
            call_tool(ctx, 'finish', {})
        """).strip(), encoding='utf-8')

        bp = {
            'schema_version': 2, 'id': 'iter-opt', 'name': 'Iterative Optimization', 'version': '1',
            'handbook': {'instructions': 'Use baseline strategy.'},
            'state': {'types': {'experiment_result': {'summary': ['f1']}, 'judgment': {'summary': ['strategy']}}},
            'records': {'decision': {'type': 'object'}, 'metrics': {'type': 'object'}},
            'nodes': {
                'decide': {
                    'label': 'Choose Next Experiment', 'instructions': 'Choose the next strategy.',
                    'inputs': {'summary': {'type': 'string'}}, 'outputs': {'decision': {'record_type': 'decision'}},
                    'plan_nodes': ['train'],
                },
                'train': {
                    'label': 'Run Training', 'instructions': 'External training job',
                    'inputs': {'plan': {'type': 'string'}}, 'outputs': {'metrics': {'record_type': 'metrics'}},
                },
            },
        }
        impls = {
            'decide': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, str(self.agent_script)]}}, 'default': 'default'},
            'train': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', 'raise SystemExit(99)']}}, 'default': 'default'},
        }
        draft = self.store.save_draft(bp, impls)
        self.loop_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['id'], 'revision': draft['revision']})['key']

        started = self.tools.call('start_run', {
            'request_id': 'hist-1', 'key': self.loop_key, 'title': 'Baseline Study',
            'objective': 'Maximize validation score', 'constraints': 'Fixed budget', 'tags': ['benchmark-a'],
        })
        self.run_id = started['run_id']
        self.timeline_id = started['timeline_id']
        self.t0 = time.time() - 100.0
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            for r in db.execute('SELECT key, document FROM work_entries WHERE timeline_id=?', (self.timeline_id,)).fetchall():
                edoc = json.loads(r['document'])
                edoc['at'] = self.t0
                db.execute('UPDATE work_entries SET document=? WHERE timeline_id=? AND key=?', (json.dumps(edoc, ensure_ascii=False), self.timeline_id, r['key']))
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (
                self.timeline_id, 'experiment_result', 'r1', 1,
                json.dumps({'type': 'experiment_result', 'id': 'r1', 'revision': 1, 'value': {'f1': 0.80}, 'refs': [], 'run_id': self.run_id, 'task_id': 'train-0', 'at': self.t0 + 10.0}),
            ))
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (
                self.timeline_id, 'judgment', 'j-orig', 1,
                json.dumps({'type': 'judgment', 'id': 'j-orig', 'revision': 1, 'value': {'strategy': 'OLD_STRATEGY'}, 'refs': [], 'run_id': self.run_id, 'task_id': 'decide-1', 'at': self.t0 + 25.0}),
            ))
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

    def test_point_in_time_capture_intent_rewind_crud_pagination_and_bulk_dry_run(self):
        # Post-cutoff Timeline edits must rewind to pre-cutoff objective/constraints
        tl_before = self.tools.call('read_timeline', {'timeline_id': self.timeline_id})['timeline']
        self.tools.call('manage_timeline', {
            'action': 'update', 'timeline_id': self.timeline_id, 'revision': tl_before['revision'],
            'change': {'objective': 'LATER_OBJECTIVE_SHOULD_NOT_LEAK', 'constraints': 'LATER_BUDGET_100K'},
        })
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
        self.assertEqual(full['snapshot']['timeline']['objective'], 'Maximize validation score')
        self.assertEqual(full['snapshot']['timeline']['constraints'], 'Fixed budget')
        self.assertEqual([s['id'] for s in full['snapshot']['work_state']], ['r1'])
        self.assertEqual(full['baseline']['outputs']['decision']['strategy'], 'OLD_STRATEGY')
        self.assertEqual([s['id'] for s in full['baseline']['state_updates']], ['j-orig'])
        self.assertEqual([t['node'] for t in full['baseline']['planned_tasks']], ['train'])

        listed = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'iter-opt', 'tag': 'decision-skill'})
        self.assertEqual([c['id'] for c in listed['cases']], [case_id])
        updated = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'update', 'case_id': case_id, 'notes': 'Updated note'})
        self.assertEqual(updated['case']['notes'], 'Updated note')

        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        self.tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'instructions': 'Always prefer-distill when f1 <= 0.82.',
        })
        dry = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': case_id, 'dry_run': True})
        self.assertTrue(dry['passed'] and dry['results'][0]['dry_run'])
        self.assertIn('prefer-distill', dry['results'][0]['prompt'])
        self.assertNotIn('LATER_BUDGET_100K', dry['results'][0]['prompt'])
        self.assertEqual(dry['results'][0]['context_summary']['state_count'], 1)

        # Bulk 51-case tag dry_run (no 50-case truncation) + pagination
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            for i in range(51):
                clone = json.loads(json.dumps(full))
                clone['id'] = f'eval-bulk-{i:03d}'
                clone['name'] = f'Bulk Case {i}'
                clone['tags'] = ['bulk-51']
                db.execute('INSERT INTO loop_eval_cases VALUES (?,?,?,?,?,?)',
                           (clone['id'], clone['loop_id'], clone['node_id'], 1000.0 + i, 1000.0 + i, json.dumps(clone, ensure_ascii=False)))
            db.commit()
        with patch('loop_anything.packaging.replay._run_single_replay', return_value={'case_id': 'c', 'passed': True, 'dry_run': True, 'diff': {'changed': False}}) as single_mock:
            bulk_dry = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'tag': 'bulk-51', 'dry_run': True})
            self.assertEqual(single_mock.call_count, 51)
        self.assertEqual(bulk_dry['summary']['total'], 51)
        page1 = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'iter-opt', 'tag': 'bulk-51', 'limit': 50})
        self.assertEqual((len(page1['cases']), page1['total'], page1['has_more']), (50, 51, True))
        page2 = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'iter-opt', 'tag': 'bulk-51', 'limit': 50, 'offset': 50})
        self.assertEqual((len(page2['cases']), page2['total'], page2['has_more']), (1, 51, False))

        self.assertTrue(self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'delete', 'case_id': case_id})['deleted'])

    def test_isolated_replay_executes_platform_client_blocks_disallowed_tools_and_preserves_host(self):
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

        # End-to-end check using real platform_client (call.py) CLI subprocess
        cli_probe = self.root / 'cli_probe_agent.py'
        cli_probe.write_text(textwrap.dedent("""
            import json, re, subprocess, sys
            prompt = sys.stdin.read()
            marker = 'USE_NEW_STRATEGY' if 'prefer-distill' in prompt else 'OLD_STRATEGY'
            client = re.search(r'"platform_client"\\s*:\\s*"([^"]+)"', prompt).group(1)
            tl = json.loads(subprocess.check_output([sys.executable, client, 'read_timeline', '--arguments', '{}'], text=True))
            entries = tl.get('entries') or tl.get('timeline', {}).get('entries', [])
            has_prior = any('data pipeline is clean' in str(e.get('text', '')) for e in entries)
            state = json.loads(subprocess.check_output([sys.executable, client, 'read_timeline_data', '--arguments', '{"collection":"state"}'], text=True))
            seen = [r['value'] for r in state.get('records', []) if r.get('type') == 'experiment_result']
            blocked = subprocess.run([sys.executable, client, 'notifications_config', '--arguments', '{"action":"list"}'], capture_output=True, text=True)
            assert blocked.returncode != 0, f'Expected notifications_config to be blocked: {blocked.stdout}'
            rep = subprocess.run([sys.executable, client, 'report_task', '--arguments', json.dumps({
                'report_id': 'rep-cli-1', 'event': 'completed',
                'envelope': {
                    'outputs': {'decision': {'strategy': marker, 'seen_count': len(seen), 'saw_entry': has_prior}},
                    'state': [{'type': 'judgment', 'id': 'j-replay', 'value': {'strategy': marker}}],
                    'operations': [{'tool': 'add_task', 'arguments': {'node_id': 'train', 'key': 'next-exp', 'inputs': {'plan': {'literal': marker}}}}],
                },
            })], capture_output=True, text=True)
            assert rep.returncode == 0, rep.stderr + rep.stdout
            subprocess.check_call([sys.executable, client, 'finish', '--arguments', '{}'], stdout=subprocess.DEVNULL)
        """).strip(), encoding='utf-8')

        captured = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': self.run_id, 'task_id': 'decide-1', 'name': 'Distill & isolation check',
            'assertions': [
                {'message': 'Uses new strategy', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.strategy'}, 'USE_NEW_STRATEGY']}},
                {'message': 'Saw 1 pre-cutoff metric', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.seen_count'}, 1]}},
                {'message': 'Saw pre-cutoff work_entry', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.saw_entry'}, True]}},
                {'message': 'Plans downstream train task without executing it', 'test': {'op': 'eq', 'args': [{'path': 'candidate.planned_tasks.0.node'}, 'train']}},
            ],
        })
        case_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': captured['case_id']})['case']
        self.assertEqual(len(case_doc['baseline']['planned_tasks']), 2)

        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        rev = self.tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': copied['draft_id'], 'revision': copied['revision'],
            'node_id': 'decide', 'instructions': 'Please prefer-distill for round 2.',
        })['revision']
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': rev,
            'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(cli_probe)],
        })

        host_id_dir = self.root / 'host_identity'
        sentinel_spaces = str(self.root / 'sentinel-spaces.json')
        with patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(host_id_dir), 'LOOP_ANYTHING_SPACES': sentinel_spaces}):
            MachineIdentity()
            with closing(sqlite3.connect(host_id_dir / 'identity.sqlite3')) as id_db:
                before_ws = id_db.execute('SELECT count(*) FROM workspaces').fetchone()[0]
            res = self.tools.call('check_loop', {
                'mode': 'replay', 'draft_id': copied['draft_id'], 'timeout': 30,
                'notes': 'Prefer distill when f1 <= 0.82',
            })
            self.assertTrue(res['passed'] and res['isolated'], res)
            self.assertEqual(os.environ.get('LOOP_ANYTHING_SPACES'), sentinel_spaces)
            with closing(sqlite3.connect(host_id_dir / 'identity.sqlite3')) as id_db:
                self.assertEqual(id_db.execute('SELECT count(*) FROM workspaces').fetchone()[0], before_ws)

        item = res['results'][0]
        self.assertTrue(item['diff']['changed'] and item['diff']['outputs_changed'])
        self.assertEqual(set(self.store.get(self.run_id)['tasks']), {'decide-1', 'train-next', 'train-exec-origin'})

        runs = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list_runs', 'loop_id': 'iter-opt'})
        self.assertEqual(runs['eval_runs'][0]['notes'], 'Prefer distill when f1 <= 0.82')
        detail = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read_run', 'eval_run_id': res['eval_run_id']})
        self.assertEqual(detail['eval_run']['summary']['passed'], 1)

    def test_package_skill_assets_downstream_input_diff_missing_finish_and_interactive_tui(self):
        # 1. Diff symmetry unit checks: cross-record state order & parallel task ID swaps do not trigger false diffs
        diff = _compute_diff(
            {
                'outputs': {'decision': {'ok': True}},
                'state_updates': [{'type': 'experiment_result', 'id': 'a', 'value': {'f1': 0.8}}, {'type': 'judgment', 'id': 'j1', 'value': {'step': 1}}, {'type': 'judgment', 'id': 'j1', 'value': {'step': 2}}],
                'planned_tasks': [{'id': 't1-a', 'node': 'train', 'ref': 'exp-a', 'inputs': {'plan': {'literal': 'A'}}}, {'id': 't1-b', 'node': 'train', 'ref': 'exp-b', 'inputs': {'plan': {'literal': 'B'}}}],
            },
            {
                'outputs': {'decision': {'ok': True}},
                'state_updates': [{'type': 'judgment', 'id': 'j1', 'value': {'step': 1}}, {'type': 'experiment_result', 'id': 'a', 'value': {'f1': 0.8}}, {'type': 'judgment', 'id': 'j1', 'value': {'step': 2}}],
                'planned_tasks': [{'id': 't2-b', 'node': 'train', 'ref': 'exp-b', 'inputs': {'plan': {'literal': 'B'}}}, {'id': 't2-a', 'node': 'train', 'ref': 'exp-a', 'inputs': {'plan': {'literal': 'A'}}}],
            },
        )
        self.assertFalse(diff['changed'])

        # 2. Packaged Loop with handbook.path, node skills[].path, and flow_agent
        pkg_agent = self.root / 'pkg_agent.py'
        pkg_agent.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent("""
            prompt = sys.stdin.read()
            ctx = parse_ctx(prompt)
            skill_paths = re.findall(r'"resolved_path"\\s*:\\s*"([^"]+)"', prompt)
            texts = [pathlib.Path(p).read_text(encoding='utf-8') for p in skill_paths if pathlib.Path(p).exists()]
            marker = 'ASSET_V2' if 'UPDATED_SKILL_RULE' in '\\n'.join(texts) else 'ASSET_V1'
            call_tool(ctx, 'report_task', {'report_id': 'rep-pkg-1', 'event': 'completed', 'envelope': {'outputs': {'decision': {'marker': marker, 'files_read': len(texts)}}}})
            call_tool(ctx, 'finish', {})
        """).strip(), encoding='utf-8')
        pkg_bp = {
            'schema_version': 2, 'id': 'pkg-loop', 'name': 'Packaged Loop', 'version': '1',
            'handbook': {'path': 'skills/loop/SKILL.md'},
            'flow_agent': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
            'records': {'decision': {'type': 'object'}},
            'nodes': {'decide': {'label': 'Decide', 'instructions': 'Follow skill file.', 'skills': [{'name': 'method', 'path': 'skills/node/SKILL.md'}], 'inputs': {}, 'outputs': {'decision': {'record_type': 'decision'}}}},
        }
        pkg_draft = self.store.save_draft(pkg_bp, {'decide': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, str(pkg_agent)]}}, 'default': 'default'}})
        d_id, rev = pkg_draft['id'], pkg_draft['revision']
        rev = self.tools.call('edit_loop', {'action': 'put_asset', 'draft_id': d_id, 'revision': rev, 'path': 'skills/loop/SKILL.md', 'content': 'Loop handbook v1'})['revision']
        rev = self.tools.call('edit_loop', {'action': 'put_asset', 'draft_id': d_id, 'revision': rev, 'path': 'skills/node/SKILL.md', 'content': 'ORIGINAL_SKILL_RULE'})['revision']
        pkg_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': d_id, 'revision': rev})['key']
        pkg_run = self.tools.call('start_run', {'request_id': 'pkg-hist-1', 'key': pkg_key, 'title': 'Pkg Study'})
        with self.store.edit(pkg_run['run_id']) as run:
            t_dec = add_task(run, {'id': 'decide-pkg', 'node': 'decide', 'inputs': {}, 'outputs': {'decision': {'id': 'decide-pkg.decision'}}}, {'user': True})
            t_dec['status'] = 'completed'
            t_dec['execution_id'] = 'exec-pkg-1'
            run['executions'].append({
                'id': 'exec-pkg-1', 'task_id': 'decide-pkg', 'node': 'decide', 'attempt': 1, 'status': 'completed',
                'lifecycle_state': 'completed', 'implementation': {'kind': 'agent', 'command': [sys.executable, str(pkg_agent)]},
                'inputs': {}, 'outputs': {'decision': {'marker': 'ASSET_V1'}}, 'started_at': 100.0, 'completed_at': 110.0,
            })
        pkg_cap = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'capture', 'run_id': pkg_run['run_id'], 'task_id': 'decide-pkg'})
        pkg_copy = self.tools.call('edit_loop', {'action': 'copy', 'key': pkg_key, 'new_version': True})
        self.tools.call('edit_loop', {'action': 'put_asset', 'draft_id': pkg_copy['draft_id'], 'revision': pkg_copy['revision'], 'path': 'skills/node/SKILL.md', 'content': 'UPDATED_SKILL_RULE'})
        pkg_res = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': pkg_copy['draft_id'], 'case_id': pkg_cap['case_id'], 'timeout': 20})
        self.assertTrue(pkg_res['passed'], pkg_res)
        self.assertEqual(pkg_res['results'][0]['candidate']['outputs']['decision']['marker'], 'ASSET_V2')
        self.assertGreaterEqual(pkg_res['results'][0]['candidate']['outputs']['decision']['files_read'], 2)

        # 3. Same-execution self-revision preserved while later manual edit ignored, chained plan diff, missing finish, and interactive PTY finish
        with self.store.edit(self.run_id) as run:
            run['tasks'].pop('train-next', None)
            t_step1 = add_task(run, {'id': 'task-orig-step1', 'node': 'train', 'round': 'round-2', 'inputs': {'plan': {'literal': 'INIT_A'}}, 'outputs': {'metrics': {'id': 'task-orig-step1.metrics'}}}, {'agent': 'exec-dec-1'})
            add_task(run, {'id': 'task-orig-step2', 'node': 'train', 'round': 'round-2', 'after': ['task-orig-step1'], 'inputs': {'plan': {'literal': 'STEP2_B'}}, 'outputs': {'metrics': {'id': 'task-orig-step2.metrics'}}}, {'agent': 'exec-dec-1'})
            change_task_in_run(run, {'task_id': t_step1['id'], 'operation': 'update', 'reason': 'Agent self-refinement', 'inputs': {'plan': {'literal': 'ORIGINAL_A'}}}, actor={'kind': 'background', 'execution_id': 'exec-dec-1'})
            change_task_in_run(run, {'task_id': t_step1['id'], 'operation': 'update', 'reason': 'Manual post-decision tweak', 'inputs': {'plan': {'literal': 'MANUAL_B'}}}, actor={'kind': 'user'})

        chained_cap = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'capture', 'run_id': self.run_id, 'task_id': 'decide-1', 'name': 'Chained plan & TUI'})
        chained_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': chained_cap['case_id']})['case']
        self.assertEqual(chained_doc['baseline']['planned_tasks'][0]['inputs']['plan'], {'literal': 'ORIGINAL_A'})
        self.assertEqual(chained_doc['baseline']['planned_tasks'][1]['after'], ['task-orig-step1'])

        # Missing finish fails replay
        no_finish = self.root / 'no_finish.py'
        no_finish.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent("""
            ctx = parse_ctx(sys.stdin.read())
            call_tool(ctx, 'report_task', {'report_id': 'rep-nofin', 'event': 'completed', 'envelope': {'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}}}})
        """).strip(), encoding='utf-8')
        copied = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
        rev = self.tools.call('edit_loop', {'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': copied['revision'], 'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(no_finish)]})['revision']
        no_fin_res = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': chained_cap['case_id'], 'timeout': 20})
        self.assertFalse(no_fin_res['passed'])
        self.assertFalse(no_fin_res['results'][0]['candidate']['finished'])
        self.assertIn('finish', no_fin_res['results'][0]['error'])

        # Downstream task input diff reports planned_tasks_changed=True while outputs_changed=False
        input_diff = self.root / 'input_diff.py'
        input_diff.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent("""
            ctx = parse_ctx(sys.stdin.read())
            call_tool(ctx, 'report_task', {
                'report_id': 'rep-inp', 'event': 'completed',
                'envelope': {
                    'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}},
                    'state': [{'type': 'judgment', 'id': 'j-orig', 'value': {'strategy': 'OLD_STRATEGY'}}],
                    'operations': [{'tool': 'add_task', 'arguments': {'node_id': 'train', 'key': 'only-one', 'round': 'round-2', 'inputs': {'plan': {'literal': 'CHANGED_DATASET_V2'}}}}],
                },
            })
            call_tool(ctx, 'finish', {})
        """).strip(), encoding='utf-8')
        rev = self.tools.call('edit_loop', {'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': rev, 'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(input_diff)]})['revision']
        diff_res = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': chained_cap['case_id'], 'timeout': 20})
        self.assertTrue(diff_res['passed'], diff_res)
        self.assertFalse(diff_res['results'][0]['diff']['outputs_changed'])
        self.assertTrue(diff_res['results'][0]['diff']['planned_tasks_changed'] and diff_res['results'][0]['diff']['changed'])

        # Interactive TUI agent (terminal=True) staying open after finish closes cleanly with planned_tasks_changed=False
        tui_agent = self.root / 'tui_agent.py'
        tui_agent.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent("""
            import time
            prompt_src = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8') if len(sys.argv) > 1 and pathlib.Path(sys.argv[1]).is_file() else sys.stdin.read()
            ctx = parse_ctx(prompt_src)
            t1 = call_tool(ctx, 'edit_tasks', {'action': 'add_task', 'node_id': 'train', 'key': 'step1', 'round': 'round-2', 'inputs': {'plan': {'literal': 'ORIGINAL_A'}}})
            call_tool(ctx, 'edit_tasks', {'action': 'add_task', 'node_id': 'train', 'key': 'step2', 'round': 'round-2', 'after': [t1['tasks'][0]['id']], 'inputs': {'plan': {'literal': 'STEP2_B'}}})
            call_tool(ctx, 'report_task', {
                'report_id': 'rep-tui-1', 'event': 'completed',
                'envelope': {
                    'outputs': {'decision': {'strategy': 'OLD_STRATEGY', 'seen_count': 1}},
                    'state': [{'type': 'judgment', 'id': 'j-orig', 'value': {'strategy': 'OLD_STRATEGY'}}],
                },
            })
            call_tool(ctx, 'finish', {})
            time.sleep(30)
        """).strip(), encoding='utf-8')
        self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': copied['draft_id'], 'revision': rev,
            'node_id': 'decide', 'kind': 'agent', 'terminal': (os.name == 'posix'),
            'command': [sys.executable, '-u', str(tui_agent), '{{prompt_file}}'],
        })
        tui_res = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': copied['draft_id'], 'case_id': chained_cap['case_id'], 'timeout': 10})
        self.assertTrue(tui_res['passed'], tui_res)
        self.assertFalse(tui_res['results'][0]['diff']['planned_tasks_changed'] or tui_res['results'][0]['diff']['changed'])
        self.assertLess(tui_res['results'][0]['elapsed_seconds'], 8)

    def test_live_auto_file_snapshot_candidate_code_overlay_and_paired_ab_regression_tracking(self):
        # Part A: Single live Engine execution auto-captures file snapshot with .venv runner, nested KB, >2MiB file, and external metrics
        proj = self.root / 'real_proj'
        kb_sub = proj / 'knowledge'
        venv_bin = proj / '.venv' / 'bin'
        kb_sub.mkdir(parents=True)
        venv_bin.mkdir(parents=True)
        if os.name == 'nt':
            venv_py = venv_bin / 'python.cmd'
            venv_py.write_text(f'@echo off\r\n"{sys.executable}" %*\r\n', encoding='utf-8')
        else:
            venv_py = venv_bin / 'python'
            venv_py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding='utf-8')
            venv_py.chmod(0o755)

        (proj / 'config.yaml').write_text('lr: 0.01\nstage: r1\n', encoding='utf-8')
        (proj / 'rules.md').write_text('ROOT_WRONG_RULE', encoding='utf-8')
        (kb_sub / 'rules.md').write_text('SUBDIR_RIGHT_RULE', encoding='utf-8')
        kb_skill = kb_sub / 'SKILL.md'
        kb_skill.write_text('Read rules.md in this resource folder.', encoding='utf-8')
        devset = proj / 'devset.jsonl'
        devset.write_bytes(b'{"x": 1}\n' * ((2 * 1024 * 1024 // 9) + 1024))
        ext_dir = self.root / 'ext_outputs'
        ext_dir.mkdir()
        ext_metrics = ext_dir / 'metrics.json'
        ext_metrics.write_text('{"f1": 0.71, "tag": "ORIGINAL_METRICS"}', encoding='utf-8')

        self.tools.call('resources', {'action': 'set', 'resource_id': 'nested-kb', 'revision': 0, 'name': 'Nested KB', 'location': str(kb_sub), 'skill': str(kb_skill)})

        def write_runner(impl_tag):
            (proj / 'decision.py').write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent(f"""
                ctx = parse_ctx(sys.stdin.read())
                cfg_path = pathlib.Path('config.yaml')
                cfg_text = cfg_path.read_text(encoding='utf-8')
                kb_dir = pathlib.Path(ctx['resources'][0]['location'])
                kb_rule = (kb_dir / 'rules.md').read_text(encoding='utf-8').strip()
                m_tag = json.loads(pathlib.Path(ctx['inputs']['metrics_file']).read_text(encoding='utf-8'))['tag']
                devset_ok = pathlib.Path('devset.jsonl').stat().st_size > 2 * 1024 * 1024
                out_note = pathlib.Path(os.getcwd()) / 'decision_note.md'
                out_note.write_text('note from ' + os.getcwd() + '\\n', encoding='utf-8')
                call_tool(ctx, 'report_task', {{
                    'report_id': 'rep-fs-1', 'event': 'completed',
                    'envelope': {{'outputs': {{'decision': {{
                        'impl': {impl_tag!r}, 'cfg': cfg_text.strip(), 'kb_rule': kb_rule,
                        'metrics': m_tag, 'devset_ok': devset_ok, 'note_path': str(out_note),
                    }}}}}},
                }})
                call_tool(ctx, 'finish', {{}})
            """).strip(), encoding='utf-8')

        write_runner('implementation A')
        fs_bp = {
            'schema_version': 2, 'id': 'fs-loop', 'name': 'FS Loop', 'version': '1',
            'handbook': {'instructions': 'Run local decision.'}, 'records': {'decision': {'type': 'object'}},
            'nodes': {'decide': {'label': 'Decide', 'instructions': 'Inspect files', 'resources': ['nested-kb'], 'inputs': {'metrics_file': {'type': 'string'}}, 'outputs': {'decision': {'record_type': 'decision'}}}},
            'entry': 'decide',
            'seed': {'id': 'd-1', 'node': 'decide', 'inputs': {'metrics_file': {'literal': str(ext_metrics)}}, 'outputs': {'decision': {'id': 'd-1.decision'}}},
        }
        fs_key = self.store.publish(fs_bp, {'decide': {'options': {'default': {'kind': 'agent', 'command': [str(venv_py), 'decision.py'], 'cwd': str(proj)}}, 'default': 'default'}})['key']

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
        th = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        th.start()
        try:
            st_run = self.tools.call('start_run', {'request_id': 'fs-live-1', 'key': fs_key, 'title': 'Live FS Run'})
            engine.tick(st_run['run_id'])
            deadline = time.time() + 15
            while time.time() < deadline:
                cur = self.store.get(st_run['run_id'])
                exs = cur.get('executions') or []
                if cur['tasks']['d-1']['status'] in ('completed', 'fault') and exs and not exs[0].get('worker_active'):
                    break
                time.sleep(0.02)
            self.assertEqual(self.store.get(st_run['run_id'])['tasks']['d-1']['status'], 'completed')
        finally:
            httpd.shutdown()
            th.join(timeout=5)
            httpd.server_close()
            engine.close()

        # Mutate live disk files AND update candidate runner script to implementation B
        (proj / 'config.yaml').write_text('lr: 0.99\nstage: LATER_SPOILER_R5\n', encoding='utf-8')
        (kb_sub / 'rules.md').write_text('LATER_MUTATED_KB_SPOILER', encoding='utf-8')
        ext_metrics.write_text('{"f1": 0.99, "tag": "LATER_SPOILER_METRICS"}', encoding='utf-8')
        (proj / 'decision_note.md').write_text('HOST_NOTE_DO_NOT_TOUCH\n', encoding='utf-8')
        write_runner('implementation B')

        fs_cap = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'capture', 'run_id': st_run['run_id'], 'task_id': 'd-1', 'name': 'FS case'})
        fs_doc = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': fs_cap['case_id']})['case']
        self.assertEqual(fs_doc['snapshot']['files']['source'], 'execution_before')
        self.assertTrue(any(fc['path'].endswith('decision_note.md') and fc['kind'] == 'added' for fc in fs_doc['baseline']['file_changes']))

        fs_draft = self.tools.call('edit_loop', {'action': 'copy', 'key': fs_key, 'new_version': True})
        rep_b = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': fs_draft['draft_id'], 'case_id': fs_cap['case_id'], 'timeout': 20})
        self.assertTrue(rep_b['passed'], rep_b)
        dec = rep_b['results'][0]['candidate']['outputs']['decision']
        self.assertEqual(dec['impl'], 'implementation B')
        self.assertEqual(dec['cfg'], 'lr: 0.01\nstage: r1')
        self.assertEqual(dec['kb_rule'], 'SUBDIR_RIGHT_RULE')
        self.assertEqual(dec['metrics'], 'ORIGINAL_METRICS')
        self.assertTrue(dec['devset_ok'])
        self.assertEqual(dec['note_path'], str((proj / 'decision_note.md').resolve()))
        self.assertFalse(rep_b['results'][0]['diff']['files_changed'])
        self.assertEqual((proj / 'config.yaml').read_text(encoding='utf-8'), 'lr: 0.99\nstage: LATER_SPOILER_R5\n')
        self.assertEqual((proj / 'decision_note.md').read_text(encoding='utf-8'), 'HOST_NOTE_DO_NOT_TOUCH\n')

        # Part B: Paired A/B/C replay on legacy unsnapshotted cases (live_fallback -> paired_baseline input stability,
        # file diff tracking, fix/regressed classification, and threshold-only assertion change guard)
        ab_ws = self.root / 'ab_workspace'
        ab_ws.mkdir()
        (ab_ws / 'metrics.json').write_text('{"score": 0.9}\n', encoding='utf-8')
        c1 = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture', 'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Case 1 strategy', 'tags': ['ab-suite'],
            'assertions': [{'message': 'Must adopt NEW_STRATEGY', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.strategy'}, 'NEW_STRATEGY']}}],
        })
        c2 = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture', 'run_id': self.run_id, 'task_id': 'decide-1',
            'name': 'Case 2 disk score', 'tags': ['ab-suite'],
            'assertions': [{'message': 'score >= 0.8', 'test': {'op': 'ge', 'args': [{'path': 'candidate.outputs.decision.score'}, 0.8]}}],
        })

        def make_ab_agent(filename, strategy, score_override, policy_body):
            p = self.root / filename
            p.write_text(HTTP_HELPER_HEADER + '\n' + textwrap.dedent(f"""
                ctx = parse_ctx(sys.stdin.read())
                sc = {score_override!r}
                if sc is None:
                    sc = json.loads(pathlib.Path('metrics.json').read_text(encoding='utf-8'))['score']
                pathlib.Path('policy.txt').write_text({policy_body!r}, encoding='utf-8')
                call_tool(ctx, 'report_task', {{
                    'report_id': 'rep-ab', 'event': 'completed',
                    'envelope': {{'outputs': {{'decision': {{'strategy': {strategy!r}, 'score': sc}}}}}},
                }})
                call_tool(ctx, 'finish', {{}})
            """).strip(), encoding='utf-8')
            return p

        def make_draft(script_path):
            d = self.tools.call('edit_loop', {'action': 'copy', 'key': self.loop_key, 'new_version': True})
            self.tools.call('edit_loop', {
                'action': 'set_implementation', 'draft_id': d['draft_id'], 'revision': d['revision'],
                'node_id': 'decide', 'kind': 'agent', 'command': [sys.executable, str(script_path)], 'cwd': str(ab_ws),
            })
            return d['draft_id']

        run_a = self.tools.call('check_loop', {'mode': 'replay', 'draft_id': make_draft(make_ab_agent('a.py', 'OLD_STRATEGY', None, 'from_A\n')), 'tag': 'ab-suite', 'notes': 'Baseline A', 'timeout': 20})
        self.assertEqual((run_a['summary']['passed'], run_a['summary']['failed']), (1, 1))
        self.assertEqual(run_a['results'][0]['sandbox']['source'], 'live_fallback')
        self.assertNotIn('_reusable_input_snapshot', run_a['results'][0])
        self.assertFalse((ab_ws / 'policy.txt').exists())

        # Mutate live disk metrics.json to 0.1 -> paired Run B must reuse Run A's 0.9 snapshot ('paired_baseline')
        (ab_ws / 'metrics.json').write_text('{"score": 0.1}\n', encoding='utf-8')
        draft_b_id = make_draft(make_ab_agent('b.py', 'NEW_STRATEGY', None, 'from_B\n'))
        run_b = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': draft_b_id, 'tag': 'ab-suite',
            'baseline_eval_run_id': run_a['eval_run_id'], 'notes': 'Candidate B fixes strategy', 'timeout': 20,
        })
        self.assertTrue(run_b['passed'], run_b)
        self.assertEqual((run_b['summary']['fixed'], run_b['summary']['still_pass'], run_b['summary']['regressed']), (1, 1, 0))
        by_b = {r['case_id']: r for r in run_b['results']}
        self.assertEqual(by_b[c1['case_id']]['regression'], 'fixed')
        self.assertEqual(by_b[c2['case_id']]['regression'], 'still_pass')
        self.assertEqual(by_b[c2['case_id']]['candidate']['outputs']['decision']['score'], 0.9)
        self.assertEqual(by_b[c2['case_id']]['sandbox']['source'], 'paired_baseline')
        self.assertTrue(by_b[c1['case_id']]['diff']['files_changed'])

        # Raise c1 assertion threshold without changing c1 behavior (still_fail, NOT regressed) while breaking c2 score=0.0 (regressed)
        self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update', 'case_id': c1['case_id'],
            'assertions': [{'message': 'score >= 0.99', 'test': {'op': 'ge', 'args': [{'path': 'candidate.outputs.decision.score'}, 0.99]}}],
        })
        run_c = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': make_draft(make_ab_agent('c.py', 'NEW_STRATEGY', 0.0, 'from_B\n')), 'tag': 'ab-suite',
            'baseline_eval_run_id': run_b['eval_run_id'], 'notes': 'Candidate C regresses c2', 'timeout': 20,
        })
        self.assertFalse(run_c['passed'])
        by_c = {r['case_id']: r for r in run_c['results']}
        self.assertTrue(by_c[c1['case_id']]['assertions_changed'])
        self.assertEqual(by_c[c2['case_id']]['regression'], 'regressed')
        self.assertFalse(by_c[c1['case_id']]['diff']['files_changed'])

        listed_runs = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list_runs', 'loop_id': 'iter-opt'})
        run_b_meta = next(r for r in listed_runs['eval_runs'] if r['id'] == run_b['eval_run_id'])
        self.assertEqual(run_b_meta['baseline_run']['eval_run_id'], run_a['eval_run_id'])


if __name__ == '__main__':
    unittest.main()
