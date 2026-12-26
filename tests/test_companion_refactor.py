import json
from pathlib import Path
import sys
import tempfile
import unittest

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import companion_probe, companion_watch, topic_alerts, topic_view
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store


class CompanionRefactorAndProbeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / 'platform.sqlite3'
        self.store = Store(str(self.db_path))
        self.tools = PlatformTools(self.store)

    def tearDown(self):
        import gc, shutil
        self.tools = None
        self.store = None
        gc.collect()
        shutil.rmtree(self._tmp.name, ignore_errors=True)

    def test_module_split_exports_and_core_ownership(self):
        # Core functions live in topic_view and topic_alerts, and remain re-exported in companion_watch
        self.assertIs(companion_watch.read_unified_topic, topic_view.read_unified_topic)
        self.assertIs(companion_watch.subscribe_unified_topic, topic_view.subscribe_unified_topic)
        self.assertIs(companion_watch._build_native_run_canonical_view, topic_view._build_native_run_canonical_view)
        self.assertIs(companion_watch._attach_three_layer_observability, topic_alerts._attach_three_layer_observability)
        self.assertIs(companion_watch._step_incidents_and_build_notices, topic_alerts._step_incidents_and_build_notices)
        self.assertIs(companion_watch.bind_owner_chat, topic_alerts.bind_owner_chat)
        self.assertIs(companion_watch.probe_directory, companion_probe.probe_directory)
        self.assertIs(companion_watch.build_l1_loop_draft, companion_probe.build_l1_loop_draft)
        self.assertIn('canonical_view', topic_view.CANONICAL_TOPIC_FIELDS)

    def test_manifest_probe_takes_priority_over_heuristics(self):
        exp_dir = self.root / 'ext_research'
        exp_dir.mkdir()
        # Write a directory that would otherwise trigger heuristic fallback, plus a standard topic_status.json
        (exp_dir / 'round_0').mkdir()
        (exp_dir / 'round_0' / 'metrics.json').write_text(json.dumps({'f1': 0.50}), encoding='utf-8')
        manifest = {
            'schema_version': '1',
            'title': 'Probe Driven Multimodal Study',
            'owner': 'alice',
            'status': 'running',
            'primary_metric': {'name': 'macro_f1', 'value': 0.865, 'higher_is_better': True},
            'rounds': [
                {'id': 'r0', 'label': 'Baseline', 'parent_id': None, 'status': 'completed', 'metric': 0.781, 'output_path': str(exp_dir / 'r0/ckpt')},
                {'id': 'r1', 'label': 'HardNeg', 'parent_id': 'r0', 'status': 'completed', 'metric': 0.865, 'output_path': str(exp_dir / 'r1/ckpt'), 'recipe': {'lr': '1e-5'}},
                {'id': 'r2', 'label': 'Distill', 'parent_id': 'r1', 'status': 'running'},
            ],
            'incidents': [
                {'key': 'oom-r2', 'kind': 'error', 'summary': 'CUDA OOM on batch 64', 'rerun_hint': 'bash run.sh --bsz 32'},
            ],
            'artifacts': [{'label': 'best_ckpt', 'path': str(exp_dir / 'r1/ckpt')}],
            'entry_command': ['python3', 'run_study.py'],
        }
        (exp_dir / 'topic_status.json').write_text(json.dumps(manifest), encoding='utf-8')

        snap = companion_watch.inspect_directory(str(exp_dir))
        self.assertEqual(snap['mode'], 'probe')
        self.assertEqual(snap['probe_source'], 'manifest')
        self.assertEqual(snap['inferred_title'], 'Probe Driven Multimodal Study')
        self.assertEqual(snap['inferred_owner'], 'alice')
        self.assertEqual(snap['best_metric']['name'], 'macro_f1')
        self.assertAlmostEqual(snap['best_metric']['value'], 0.865)
        self.assertEqual(snap['champion']['name'], 'r1')
        self.assertEqual(len(snap['research_graph']['nodes']), 3)
        self.assertEqual(len(snap['research_graph']['edges']), 2)
        self.assertEqual(snap['upgrade_hint']['next_stage'], 'L1')

        # P0 candidate extraction surfaces probe incidents cleanly
        cands = topic_alerts._extract_raw_p0_candidates(snap)
        self.assertIn('incident:probe:oom-r2', cands)
        self.assertIn('CUDA OOM', cands['incident:probe:oom-r2']['root_cause'])

    def test_probe_command_execution_and_watch_registration(self):
        exp_dir = self.root / 'cmd_probe_exp'
        exp_dir.mkdir()
        probe_script = exp_dir / 'my_probe.py'
        probe_script.write_text(
            "import json\n"
            "print(json.dumps({\n"
            "  'title': 'Command Probe Topic',\n"
            "  'owner': 'bob',\n"
            "  'status': 'completed',\n"
            "  'primary_metric': {'name': 'val_loss', 'value': 0.24, 'higher_is_better': False},\n"
            "  'rounds': [\n"
            "    {'id': 'step1', 'label': 'Init', 'status': 'completed', 'metric': 0.41},\n"
            "    {'id': 'step2', 'label': 'Tuned', 'parent_id': 'step1', 'status': 'completed', 'metric': 0.24}\n"
            "  ],\n"
            "  'entry_command': ['python3', 'train_external.py']\n"
            "}))\n",
            encoding='utf-8',
        )

        reg = self.tools.call('manage_monitor', {
            'action': 'watch_dir',
            'path': str(exp_dir),
            'probe_command': [sys.executable, str(probe_script)],
        })
        comp = reg['companion']
        self.assertEqual(comp['title'], 'Command Probe Topic')
        self.assertEqual(comp['owner'], 'bob')
        self.assertEqual(comp['overall_status'], 'completed')

        # Unified topic reader works transparently from core topic_view
        topic = topic_view.read_unified_topic(self.store, comp['timeline_id'])
        self.assertEqual(topic['timeline_id'], comp['timeline_id'])
        self.assertEqual(topic['companion']['overall_status'], 'completed')
        self.assertEqual(topic['canonical_view']['overall_status'], 'completed')

        # Sync preserves probe_command
        synced = self.tools.call('manage_monitor', {'action': 'sync_dir', 'companion_id': comp['id']})
        self.assertEqual(synced['companion']['overall_status'], 'completed')

    def test_probe_command_validation_and_error_handling(self):
        with self.assertRaises(Invalid):
            companion_probe.validate_probe_command([])
        with self.assertRaises(Invalid):
            companion_probe.validate_probe_command([''])
        exp_dir = self.root / 'bad_probe_exp'
        exp_dir.mkdir()
        with self.assertRaises(Invalid):
            companion_probe.probe_directory(exp_dir, probe_command=[sys.executable, '-c', 'print("not-json")'])

    def test_l0_to_l1_draft_loop_generation_and_validation(self):
        exp_dir = self.root / 'l1_upgrade_exp'
        exp_dir.mkdir()
        (exp_dir / 'topic_status.json').write_text(json.dumps({
            'title': 'Multimodal Safety Model',
            'owner': 'carol',
            'status': 'completed',
            'primary_metric': {'name': 'f1', 'value': 0.88, 'higher_is_better': True},
            'rounds': [{'id': 'r0', 'label': 'Base', 'status': 'completed', 'metric': 0.88, 'output_path': str(exp_dir / 'ckpt')}],
            'entry_command': ['python3', 'run_external_loop.py'],
        }), encoding='utf-8')

        reg = self.tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(exp_dir)})
        comp = reg['companion']

        drafted = self.tools.call('manage_monitor', {
            'action': 'draft_loop',
            'companion_id': comp['id'],
            'agent_command': [sys.executable, '-c', 'pass'],
        })
        self.assertEqual(drafted['migration_stage'], 'L1')
        self.assertEqual(drafted['nodes'], ['run_external', 'review_and_decide'])
        self.assertEqual(drafted['entry_command'], ['python3', 'run_external_loop.py'])
        self.assertTrue(drafted['validation']['valid'], f"Expected valid L1 draft, got: {drafted['validation']}")

        # Draft is readable via standard read_loop, has entry+seed so start_run launches round 1, and plan_nodes for iteration
        loop_doc = self.tools.call('read_loop', {'draft_id': drafted['draft_id']})['loop']
        bp = loop_doc['loop_definition']
        self.assertEqual(bp.get('entry'), 'run_external')
        self.assertEqual((bp.get('seed') or {}).get('node'), 'run_external')
        nodes = bp['nodes']
        self.assertIn('run_external', nodes)
        self.assertIn('review_and_decide', nodes)
        self.assertEqual(nodes['review_and_decide'].get('plan_nodes'), ['run_external'])
        route_events = {r['event'] for r in nodes['run_external']['routes']}
        self.assertEqual(route_events, {'completed', 'failed'})

        # Publishing and starting a Run creates round 1 task automatically (not 0 tasks!)
        pub = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': drafted['draft_id'], 'revision': drafted['revision']})
        started = self.tools.call('start_run', {'request_id': 'l1-verify-1', 'key': pub['key'], 'title': 'L1 Run Verification'})
        snap_run = self.tools.call('read_run', {'run_id': started['run_id'], 'view': 'snapshot'})
        self.assertGreaterEqual(len(snap_run.get('tasks') or {}), 1)

    def test_probe_higher_is_better_false_and_error_card_and_last_activity_at(self):
        exp_dir = self.root / 'latency_probe_exp'
        exp_dir.mkdir()
        (exp_dir / 'topic_status.json').write_text(json.dumps({
            'title': 'Latency Study',
            'owner': 'dave',
            'status': 'failed',
            'primary_metric': {'name': 'latency', 'value': 12.0, 'higher_is_better': False},
            'rounds': [
                {'id': 'r0', 'label': 'Slow', 'status': 'completed', 'metric': 50.0, 'updated_at': 1000.0},
                {'id': 'r1', 'label': 'Fast', 'parent_id': 'r0', 'status': 'completed', 'metric': 12.0, 'updated_at': 2000.0},
            ],
            'incidents': [
                {'key': 'oom-1', 'kind': 'error', 'summary': 'CUDA OOM on batch 64'},
            ],
        }), encoding='utf-8')

        snap = companion_watch.inspect_directory(str(exp_dir), now=2500.0)
        self.assertEqual(snap.get('last_activity_at'), 2000.0)
        self.assertEqual((snap.get('champion') or {}).get('name'), 'r1')
        cands = topic_alerts._extract_raw_p0_candidates(snap)
        self.assertIn('incident:probe:oom-1', cands)
        self.assertEqual(cands['incident:probe:oom-1']['kind'], 'crash')
        card_dm, _ = topic_alerts._format_lockscreen_card(
            {'id': 'companion-test123', 'title': 'Latency Study', 'owner': 'dave', 'path': str(exp_dir)},
            snap,
            card_type='p0',
            incidents=[cands['incident:probe:oom-1']],
            deep_link='http://127.0.0.1:8767/#work/timelines/tl-1',
        )
        self.assertIn('报错停摆', card_dm)
        self.assertNotIn('超时无新写入', card_dm)

    def test_review_fixes_multi_cli_engine_replay_and_probe_http_gate(self):
        # Verify Engine.implementation does not double-inject model flag on built-in CLI with custom model_flag
        from loop_anything.runtime import agent_models, engine as engine_mod, implementations
        cfg = {
            'kind': 'agent',
            'command': ['claude', '-p', '-'],
            'model_flag': '--custom-model',
            'agent_cli': 'gemini',
        }
        implementations.validate_implementation(cfg)
        doc = {
            'loop_definition': {'nodes': {'n': {'label': 'N'}}},
            'implementations': {'n': {'default': 'd', 'options': {'d': dict(cfg)}}},
        }
        agent_models.annotate(doc, {'default': 'claude-opus-4-1'}, None)
        annotated = doc['implementations']['n']['options']['d']
        eng = engine_mod.Engine(self.store)
        try:
            resolved = eng.implementation(annotated)
            self.assertEqual(resolved['command'].count('claude-opus-4-1'), 1)
            self.assertIn('--custom-model', resolved['command'])
            self.assertNotIn('--model', resolved['command'])
        finally:
            eng.close()

        # Verify remote HTTP gate rejects probe_command unless LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1
        from http.server import ThreadingHTTPServer
        import os, threading, time, urllib.error, urllib.request
        from unittest.mock import patch
        from loop_anything.interfaces.server import serve
        old_roots = os.environ.get('LOOP_COMPANION_ALLOWED_ROOTS')
        old_probe = os.environ.get('LOOP_COMPANION_ALLOW_PROBE_COMMANDS')
        os.environ['LOOP_COMPANION_ALLOWED_ROOTS'] = str(self.root)
        os.environ.pop('LOOP_COMPANION_ALLOW_PROBE_COMMANDS', None)
        exp_dir = self.root / 'http_gate_exp'
        exp_dir.mkdir()
        team_store = Store(self.root / 'team_gate.sqlite3')
        team_store.space = 'team'
        eng2 = engine_mod.Engine(team_store)
        captured = {}
        ready = threading.Event()
        orig_serve_forever = ThreadingHTTPServer.serve_forever

        def _capture_serve(srv_self, *args, **kwargs):
            captured['server'] = srv_self
            ready.set()
            return orig_serve_forever(srv_self, *args, **kwargs)

        th = None
        try:
            with patch.object(ThreadingHTTPServer, 'serve_forever', _capture_serve):
                th = threading.Thread(
                    target=serve,
                    kwargs={'store': team_store, 'engine': eng2, 'port': 0, 'host': '127.0.0.1'},
                    daemon=True,
                )
                th.start()
                self.assertTrue(ready.wait(timeout=5), 'HTTP server did not start in time')
                port = captured['server'].server_port

                def _post(path, payload):
                    url = f'http://127.0.0.1:{port}{path}'
                    body = json.dumps(payload).encode('utf-8')
                    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json', 'Host': 'team.example:8765'}, method='POST')
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode('utf-8'))

                # 1. POST /api/companions with probe_command -> 403 when opt-in env is unset
                with self.assertRaises(urllib.error.HTTPError) as ctx1:
                    _post('/api/companions', {'path': str(exp_dir), 'probe_command': [sys.executable, '-c', 'print("{}")'], 'preview_only': True})
                self.assertEqual(ctx1.exception.code, 403)

                # 2. POST /api/tools manage_monitor(action="watch_dir") with probe_command -> 403 when opt-in env is unset
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    _post('/api/tools', {'tool': 'manage_monitor', 'arguments': {
                        'action': 'watch_dir', 'path': str(exp_dir),
                        'probe_command': [sys.executable, '-c', 'print("{}")'], 'preview_only': True,
                    }})
                self.assertEqual(ctx2.exception.code, 403)

                # 3. With LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1, preview_only succeeds with 200
                os.environ['LOOP_COMPANION_ALLOW_PROBE_COMMANDS'] = '1'
                status, payload = _post('/api/companions', {'path': str(exp_dir), 'probe_command': [sys.executable, '-c', 'print("{}")'], 'preview_only': True})
                self.assertEqual(status, 200)
                self.assertIn('preview', payload)
        finally:
            if 'server' in captured:
                captured['server'].shutdown()
            if th is not None:
                th.join(timeout=5)
            eng2.close()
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
