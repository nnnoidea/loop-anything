"""Tests for slimmed domain-free companion watch, built-in probes, L0->L1 same-Timeline upgrade,
unified generic notifications, Timeline external_ref, and zero-input tag group aggregation.
"""
import gc
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import companion_probe, companion_watch, monitoring, notifications, topic_alerts, topic_view
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store


class SlimmedPlatformAndProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == 'nt'))
        self.addCleanup(self.tmp.cleanup)
        if os.name == 'nt':
            self.addCleanup(gc.collect)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'test.sqlite3')
        self.store.identity_dir = self.root / 'identity'
        self.tools = PlatformTools(self.store)

    def test_zero_domain_or_im_keywords_in_core_runtime_and_clean_module_ownership(self):
        self.assertIs(companion_watch.read_unified_topic, topic_view.read_unified_topic)
        self.assertIs(companion_watch.step_incidents_and_notices, topic_alerts.step_incidents_and_notices)
        self.assertIs(companion_watch.build_l1_loop_draft, companion_probe.build_l1_loop_draft)

        runtime_dir = Path(companion_watch.__file__).resolve().parent
        forbidden = re.compile(r'\b(loss|epoch|checkpoint|wandb|tensorboard|gpu|f1|auc|feishu|cc_connect|open_id|chat_id)\b', re.I)
        for fname in ('companion_watch.py', 'companion_probe.py', 'topic_alerts.py', 'topic_view.py', 'notifications.py', 'monitoring.py', 'work.py'):
            text = (runtime_dir / fname).read_text(encoding='utf-8')
            self.assertIsNone(forbidden.search(text), f'Unexpected domain/IM keyword found in {fname}')

    def test_manifest_and_builtin_probes_for_both_training_and_non_training_teams(self):
        # 1. Explicit manifest takes priority
        m_dir = self.root / 'manifest_proj'
        m_dir.mkdir()
        (m_dir / 'topic_status.json').write_text(json.dumps({
            'schema_version': 1, 'title': 'Custom Pipeline', 'status': 'running',
            'primary_metric': {'name': 'throughput', 'value': 1250.5, 'higher_is_better': True},
            'rounds': [{'id': 'r1', 'status': 'completed', 'metric': 1100.0}, {'id': 'r2', 'status': 'completed', 'metric': 1250.5}],
        }), encoding='utf-8')
        snap_m = companion_watch.inspect_directory(str(m_dir), now=5000.0)
        self.assertEqual(snap_m['probe_source'], 'manifest')
        self.assertEqual(snap_m['primary_metric']['value'], 1250.5)
        self.assertEqual(snap_m['sparkline']['values'], [1100.0, 1250.5])

        # 2. Non-training eval suite auto-matches built-in `pytest_eval` probe
        eval_dir = self.root / 'eval_suite_proj'
        eval_dir.mkdir()
        (eval_dir / 'eval_summary.json').write_text(json.dumps({
            'title': 'Nightly Eval Suite',
            'summary': {'passed': 48, 'failed': 2, 'total': 50, 'baseline_pass_rate': 92.0},
            'failures': [{'nodeid': 'test_latency', 'message': 'p99 exceeded 120ms'}],
            'history': [{'id': 'r1', 'pass_rate': 92.0}, {'id': 'r2', 'pass_rate': 96.0}],
        }), encoding='utf-8')
        snap_eval = companion_watch.inspect_directory(str(eval_dir), now=5000.0)
        self.assertEqual(snap_eval['probe_source'], 'builtin')
        self.assertEqual(snap_eval['probe_plugin'], 'pytest_eval')
        self.assertEqual(snap_eval['overall_status'], 'failed')
        self.assertEqual(snap_eval['primary_metric']['name'], 'pass_rate')
        self.assertEqual(snap_eval['primary_metric']['value'], 96.0)
        self.assertEqual(snap_eval['incidents'][0]['kind'], 'fault')
        self.assertTrue(any(ev['kind'] == 'highlight' for ev in snap_eval['events']))

        # 3. Non-training batch pipeline auto-matches built-in `batch_log` probe
        batch_dir = self.root / 'data_cleaning_job'
        batch_dir.mkdir()
        (batch_dir / 'progress.json').write_text(json.dumps({
            'title': 'Daily Data Cleaning', 'processed': 8500, 'total': 10000, 'failed': 0,
            'checkpoints': [{'id': 'b1', 'processed': 4000}, {'id': 'b2', 'processed': 8500}],
        }), encoding='utf-8')
        snap_batch = companion_watch.inspect_directory(str(batch_dir), now=5000.0)
        self.assertEqual(snap_batch['probe_plugin'], 'batch_log')
        self.assertEqual(snap_batch['primary_metric']['value'], 85.0)

        # 4. HF Trainer directory auto-matches built-in `hf_trainer` probe (and can be disabled)
        hf_dir = self.root / 'hf_run'
        hf_dir.mkdir()
        (hf_dir / 'trainer_state.json').write_text(json.dumps({
            'global_step': 200, 'max_steps': 500,
            'log_history': [{'step': 100, 'eval_score': 0.72}, {'step': 200, 'eval_score': 0.81}],
        }), encoding='utf-8')
        snap_hf = companion_watch.inspect_directory(str(hf_dir), now=5000.0)
        self.assertEqual(snap_hf['probe_plugin'], 'hf_trainer')
        self.assertEqual(snap_hf['primary_metric']['value'], 0.81)
        snap_disabled = companion_watch.inspect_directory(str(hf_dir), now=5000.0, disable_builtin_probes=True)
        self.assertEqual(snap_disabled['probe_source'], 'fallback')
        self.assertIsNone(snap_disabled['probe_plugin'])

    def test_generic_domain_free_fallback_detects_log_errors_and_stall(self):
        job_dir = self.root / 'bare_script_dir'
        job_dir.mkdir()
        (job_dir / 'run.log').write_text('starting job\nTraceback (most recent call last):\nRuntimeError: Out of memory\n', encoding='utf-8')
        (job_dir / 'metrics.json').write_text(json.dumps({'score': 0.91}), encoding='utf-8')
        snap = companion_watch.inspect_directory(str(job_dir), now=9999999999.0)
        self.assertEqual(snap['probe_source'], 'fallback')
        self.assertEqual(snap['overall_status'], 'failed')
        self.assertEqual(snap['primary_metric']['name'], 'score')
        self.assertEqual(snap['incidents'][0]['kind'], 'fault')

    def test_l0_to_l1_draft_preserves_timeline_id_and_includes_deterministic_retry(self):
        exp_dir = self.root / 'data_pipeline_l0'
        exp_dir.mkdir()
        (exp_dir / 'run.py').write_text('print("ok")\n', encoding='utf-8')
        (exp_dir / 'progress.json').write_text(json.dumps({'title': 'ETL Pipeline', 'processed': 50, 'total': 100, 'failed': 1}), encoding='utf-8')

        reg = self.tools.call('manage_monitor', {
            'action': 'watch_dir', 'path': str(exp_dir), 'title': 'ETL Pipeline', 'owner': 'alice',
            'tags': ['project:data-etl'], 'external_ref': {'url': 'https://github.com/org/etl/issues/7', 'label': 'ETL-7'},
        })
        comp_id = reg['companion']['id']
        orig_tl_id = reg['timeline_id']

        drafted = self.tools.call('manage_monitor', {'action': 'draft_loop', 'companion_id': comp_id, 'max_retries': 3})
        self.assertTrue(drafted['validation']['valid'], drafted['validation'])
        self.assertEqual(drafted['timeline_id'], orig_tl_id)
        self.assertEqual(drafted['max_retries'], 3)

        # Verify lifecycle on run_external has deterministic retry rules
        loop_doc = self.tools.call('read_loop', {'draft_id': drafted['draft_id']})['loop']
        transitions = loop_doc['implementations']['run_external']['options']['local_script']['lifecycle']['transitions']
        self.assertTrue(any(tr.get('to') == 'retry' and tr.get('event') == 'failed' for tr in transitions))

        # Publish and start_run reusing the exact same Timeline ID -> zero history loss!
        pub = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': drafted['draft_id'], 'revision': drafted['revision']})
        started = self.tools.call('start_run', {'request_id': 'l1-upgrade-1', 'key': pub['key'], 'title': 'ETL L1 Run', 'timeline_id': orig_tl_id})
        self.assertEqual(started['timeline_id'], orig_tl_id)
        snap_run = self.tools.call('read_run', {'run_id': started['run_id'], 'view': 'snapshot'})
        self.assertGreaterEqual(len(snap_run.get('tasks') or {}), 1)

        # Verify workbench tag_groups auto-aggregates project:data-etl with external_ref
        wb = monitoring.workbench_runs(self.store)
        proj = next((g for g in wb['tag_groups'] if g['tag'] == 'project:data-etl'), None)
        self.assertIsNotNone(proj)
        self.assertEqual(proj['display_name'], 'data-etl')
        self.assertTrue(any(r['url'] == 'https://github.com/org/etl/issues/7' for r in proj['external_refs']))

    def test_unified_notification_pipeline_and_probe_http_security_gate(self):
        # 1. Generic command outlet delivers fault + highlight events through single notifications pipeline
        out_log = self.root / 'delivered.jsonl'
        adapter = self.root / 'mock_transport.py'
        adapter.write_text(
            f"import json, pathlib, sys\n"
            f"p = json.loads(sys.stdin.read())\n"
            f"with open({str(out_log)!r}, 'a', encoding='utf-8') as f: f.write(json.dumps(p) + '\\n')\n"
            f"print(json.dumps({{'delivered': True}}))\n",
            encoding='utf-8',
        )
        notifications.upsert_named_outlet(self.store, {
            'id': 'team-hook', 'label': 'Team Alerts', 'command': [sys.executable, str(adapter)], 'owner': 'bob',
        })
        eval_dir = self.root / 'notify_eval'
        eval_dir.mkdir()
        (eval_dir / 'eval_summary.json').write_text(json.dumps({
            'title': 'Regression Suite',
            'summary': {'passed': 9, 'failed': 1, 'total': 10, 'baseline_pass_rate': 80.0},
            'failures': [{'nodeid': 'test_x', 'message': 'assertion failed'}],
        }), encoding='utf-8')
        reg = companion_watch.register_watch(self.store, {
            'path': str(eval_dir), 'owner': 'bob', 'debounce_seconds': 0,
            'subscription': {'route': 'team-hook', 'preset': 'core', 'highlight': True},
        })
        synced = companion_watch.sync_watch(self.store, reg['companion']['id'])
        self.assertTrue(any(n['delivered'] for n in synced['notices']))
        lines = [json.loads(ln) for ln in out_log.read_text(encoding='utf-8').splitlines() if ln.strip()]
        kinds = {ln['event_kind'] for ln in lines}
        self.assertIn('fault', kinds)
        self.assertIn('highlight', kinds)

        # 2. Remote HTTP gate blocks probe_command unless LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1
        from loop_anything.interfaces.server import serve
        from loop_anything.runtime import engine as engine_mod
        old_roots = os.environ.get('LOOP_COMPANION_ALLOWED_ROOTS')
        old_probe = os.environ.get('LOOP_COMPANION_ALLOW_PROBE_COMMANDS')
        os.environ['LOOP_COMPANION_ALLOWED_ROOTS'] = str(self.root)
        os.environ.pop('LOOP_COMPANION_ALLOW_PROBE_COMMANDS', None)
        team_store = Store(self.root / 'team_gate.sqlite3')
        team_store.space = 'team'
        team_store.identity_dir = self.root / 'identity'
        eng = engine_mod.Engine(team_store)
        captured = {}
        ready = threading.Event()
        orig_serve = ThreadingHTTPServer.serve_forever

        def _cap(srv_self, *a, **kw):
            captured['server'] = srv_self
            ready.set()
            return orig_serve(srv_self, *a, **kw)

        th = None
        try:
            with patch.object(ThreadingHTTPServer, 'serve_forever', _cap):
                th = threading.Thread(target=serve, kwargs={'store': team_store, 'engine': eng, 'port': 0, 'host': '127.0.0.1'}, daemon=True)
                th.start()
                self.assertTrue(ready.wait(timeout=5))
                port = captured['server'].server_port

                def _post(path, payload):
                    req = urllib.request.Request(
                        f'http://127.0.0.1:{port}{path}',
                        data=json.dumps(payload).encode('utf-8'),
                        headers={'Content-Type': 'application/json', 'Host': 'team.example:8765'},
                        method='POST',
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode('utf-8'))

                with self.assertRaises(urllib.error.HTTPError) as c1:
                    _post('/api/companions', {'path': str(eval_dir), 'probe_command': [sys.executable, '-c', 'print("{}")'], 'preview_only': True})
                self.assertEqual(c1.exception.code, 403)

                os.environ['LOOP_COMPANION_ALLOW_PROBE_COMMANDS'] = '1'
                st, payload = _post('/api/companions', {'path': str(eval_dir), 'probe_command': [sys.executable, '-c', 'print("{}")'], 'preview_only': True})
                self.assertEqual(st, 200)
                self.assertIn('preview', payload)
        finally:
            if 'server' in captured:
                captured['server'].shutdown()
            if th is not None:
                th.join(timeout=5)
            eng.close()
            if old_roots is None:
                os.environ.pop('LOOP_COMPANION_ALLOWED_ROOTS', None)
            else:
                os.environ['LOOP_COMPANION_ALLOWED_ROOTS'] = old_roots
            if old_probe is None:
                os.environ.pop('LOOP_COMPANION_ALLOW_PROBE_COMMANDS', None)
            else:
                os.environ['LOOP_COMPANION_ALLOW_PROBE_COMMANDS'] = old_probe


if __name__ == '__main__':
    unittest.main()
