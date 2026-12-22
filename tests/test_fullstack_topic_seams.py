"""Cross-module integration seam tests across packaging, HTTP routes, 09:30 cross-topic digest, and receipt circuit-breaker."""
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from zoneinfo import ZoneInfo

os.environ.setdefault('LOOP_ANYTHING_IDENTITY_DIR', os.path.join(tempfile.gettempdir(), 'loop-anything-seam-identity'))

from loop_anything.interfaces import server as server_mod
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging import skill_bundle
from loop_anything.runtime import (
    communication_conversations,
    companion_watch,
    service_host,
    timelines,
    work,
)
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.store import Store


def _make_gated_loop(loop_id='seam-gated-loop'):
    bp = {
        'id': loop_id,
        'name': 'Seam Gated Loop',
        'version': '1',
        'handbook': {'instructions': 'Run gated compute step.'},
        'entry': 'train',
        'seed': {
            'id': 'r1',
            'node': 'train',
            'round': 'r1',
            'inputs': {},
            'parameters': {'lr': 2e-4, 'batch_size': 32},
            'outputs': {'metrics': {'id': 'train.metrics'}},
        },
        'records': {
            'train.metrics': {
                'type': 'object',
                'properties': {'f1': {'type': 'number'}},
                'required': ['f1'],
            }
        },
        'nodes': {
            'train': {
                'label': 'GPU 训练与评测',
                'instructions': 'Train and evaluate.',
                'inputs': {},
                'outputs': {'metrics': {'record_type': 'train.metrics'}},
                'parameter_schema': {
                    'type': 'object',
                    'properties': {'lr': {'type': 'number'}, 'batch_size': {'type': 'integer'}},
                },
                'readout': [{'path': 'outputs.metrics.f1', 'label': 'F1'}],
            }
        },
        'completion_rule': None,
    }
    impls = {
        'train': {
            'default': 'cmd',
            'options': {
                'cmd': {
                    'kind': 'command',
                    'command': [
                        sys.executable,
                        '-c',
                        'import json,sys; req=json.load(sys.stdin); print(json.dumps({"event":"completed","envelope":{"outputs":{"metrics":{"f1":0.861}},"settings":{"termination_signal":"done:"+str(req["parameters"].get("lr"))}}}))',
                    ],
                }
            },
        }
    }
    return bp, impls


class FullstackTopicSeamsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env_patch = patch.dict(
            os.environ,
            {
                'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
                'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json'),
                'LOOP_ANYTHING_PROFILE': str(self.root / 'profile.json'),
                'LOOP_ANYTHING_TIMEZONE': 'Asia/Shanghai',
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.store = Store(self.root / 'platform.db')
        self.tools = PlatformTools(self.store)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)

        self.capture_dir = self.root / 'cc_sent'
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        self.cli = self.root / 'fake-cc-connect'
        self.cli.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'mode = os.environ.get("FAKE_CC_MODE", "ok")\n'
            'if mode == "offline":\n'
            '    print("Error: cc-connect is not running (socket not found: /tmp/offline.sock)", file=sys.stderr)\n'
            '    sys.exit(1)\n'
            'if mode == "eof":\n'
            '    print("Error: failed to connect: Post \\"http://unix/send\\": EOF", file=sys.stderr)\n'
            '    sys.exit(1)\n'
            'out_dir = Path(' + repr(str(self.capture_dir)) + ')\n'
            'idx = len(list(out_dir.glob("*.json")))\n'
            '(out_dir / f"{idx:03d}.json").write_text(json.dumps({"argv": sys.argv[1:], "body": sys.stdin.read()}, ensure_ascii=False), encoding="utf-8")\n',
            encoding='utf-8',
        )
        self.cli.chmod(0o700)
        self.bridge_toml = self.root / 'bridge.toml'
        self.bridge_toml.write_text(
            f'data_dir = {json.dumps(str(self.root / "cc-data"))}\n'
            '\n[[projects]]\nname = "research-bot"\n'
            '[[projects.platforms]]\ntype = "feishu"\n',
            encoding='utf-8',
        )
        self.tools.call(
            'notifications_config',
            {
                'action': 'configure_cc_connect',
                'revision': 0,
                'connection': {'executable': str(self.cli), 'config_path': str(self.bridge_toml)},
            },
        )

    def _sent_messages(self):
        return [json.loads(p.read_text(encoding='utf-8')) for p in sorted(self.capture_dir.glob('*.json'))]

    def _clear_sent(self):
        for p in self.capture_dir.glob('*.json'):
            p.unlink()

    def test_seam1_skill_bundle_and_wheel_include_monitoring_reference(self):
        zip_bytes = skill_bundle.bundle('https://lab.example.org')
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = set(zf.namelist())
            self.assertIn('platform/loop-anything-platform/SKILL.md', names)
            self.assertIn('platform/loop-anything-platform/references/monitoring.md', names)
            skill_text = zf.read('platform/loop-anything-platform/SKILL.md').decode('utf-8')
            self.assertIn('references/monitoring.md', skill_text)

        _, wheel_bytes = skill_bundle.build_wheel()
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as wz:
            wheel_names = wz.namelist()
            self.assertTrue(any(n.endswith('skills/loop-anything-platform/references/monitoring.md') for n in wheel_names))

    def test_seam2_http_routes_and_native_soft_gate_pause_then_release_closed_loop(self):
        bp, impls = _make_gated_loop()
        pub = self.store.publish(bp, impls)
        started = self.tools.call(
            'start_run',
            {
                'request_id': 'req-http-gate-loop',
                'key': pub['key'],
                'title': '软闸门闭环实验',
                'created_by': 'alice',
                'pre_burn_gate': {'enabled': True, 'seconds': 900, 'why_pivoted': '扩充难负例比例'},
                'subscription': {'preset': 'core', 'morning_digest': True},
            },
        )
        run_id = started['run_id']
        tl_id = started['timeline_id']
        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)

        # Build in-memory server handler to exercise exact server.py HTTP routes and payloads
        captured = {}

        class _StopServe(Exception):
            pass

        def _fake_bind(srv_self):
            srv_self.server_name = '127.0.0.1'
            srv_self.server_port = 8765
            captured['server'] = srv_self
            captured['handler_cls'] = srv_self.RequestHandlerClass

        class _DummyHost:
            def __init__(self, *_a, **_kw):
                pass

            def start(self):
                return self

            def close(self):
                pass

        with (
            patch.object(server_mod.TCPServer, 'server_bind', _fake_bind),
            patch.object(server_mod.ThreadingHTTPServer, 'server_activate', lambda self: None),
            patch.object(server_mod.ThreadingHTTPServer, 'server_close', lambda self: None),
            patch.object(server_mod.ThreadingHTTPServer, 'serve_forever', side_effect=_StopServe),
            patch.object(service_host, 'ServiceHost', _DummyHost),
            patch('builtins.print'),
        ):
            try:
                server_mod.serve(self.store, self.engine, 8765, host='127.0.0.1')
            except _StopServe:
                pass

        handler_cls = captured['handler_cls']
        srv_obj = captured['server']
        self.addCleanup(srv_obj.socket.close)

        class _MemSock:
            def __init__(self, raw):
                self._r = io.BytesIO(raw)
                self._w = io.BytesIO()

            def makefile(self, mode, *_a, **_kw):
                return self._r if 'r' in mode else self._w

            def sendall(self, data):
                self._w.write(data)

            def close(self):
                pass

        def http_call(method, path, body=None):
            hdrs = {'Host': '127.0.0.1:8765'}
            raw_body = b''
            if body is not None:
                raw_body = json.dumps(body, ensure_ascii=False).encode('utf-8')
                hdrs['Content-Type'] = 'application/json'
                hdrs['Content-Length'] = str(len(raw_body))
            req = (f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in hdrs.items()) + '\r\n').encode('utf-8') + raw_body
            sock = _MemSock(req)
            handler_cls(sock, ('127.0.0.1', 53000), srv_obj)
            head, _, payload = sock._w.getvalue().partition(b'\r\n\r\n')
            return int(head.splitlines()[0].split()[1]), json.loads(payload.decode('utf-8'))

        # 1) GET /api/topics/<timeline_id> returns held soft gate with can_pause=True, paused=False
        st0, topic0 = http_call('GET', f'/api/topics/{tl_id}')
        self.assertEqual(st0, 200)
        gate0 = topic0['canonical_view']['up_next']['gate']
        self.assertFalse(gate0['paused'])
        self.assertTrue(gate0['can_pause'])
        self.assertTrue(gate0['can_release'])

        # 2) Frontend [暂停拦截] button posts {action: 'pause'} (and verify optional ref is also accepted!)
        st_pause, pause_res = http_call('POST', f'/api/runs/{run_id}/command', {'action': 'pause', 'ref': gate0['ref']})
        self.assertEqual(st_pause, 200)
        self.assertEqual(pause_res['result']['status'], 'paused')

        # While paused, even if 20 minutes pass, soft gate MUST NOT auto-release!
        with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=self.store.get(run_id)['hook_firings'][0]['expires_at'] + 300):
            self.engine.timeline_runtime.tick(run_id)
        self.assertEqual(self.store.get(run_id)['status'], 'paused')
        self.assertEqual(self.store.get(run_id)['hook_firings'][0]['status'], 'held')

        # Refreshed GET /api/topics/<timeline_id> reflects paused=True, can_pause=False
        _, topic_paused = http_call('GET', f'/api/topics/{tl_id}')
        gate_paused = topic_paused['canonical_view']['up_next']['gate']
        self.assertTrue(gate_paused['paused'])
        self.assertFalse(gate_paused['can_pause'])

        # 3) Frontend [立即放行] button posts {action: 'release_gate', hook_firing: ...} -> releases gate AND resumes Run!
        st_rel, rel_res = http_call(
            'POST',
            f'/api/runs/{run_id}/command',
            {'action': 'release_gate', 'hook_firing': gate0['hook_firing']},
        )
        self.assertEqual(st_rel, 200)
        self.assertEqual(rel_res['result']['status'], 'running')

        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        self.assertEqual(self.store.get(run_id)['status'], 'completed')

    def test_seam3_real_1_native_run_plus_2_companions_0930_morning_digest_and_delivery_unknown_dedup(self):
        work.record_observed_web_base(self.store, 'https://workbench.example.org')
        alice_dm = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_seam3'},
            owner='alice',
        )
        tz = ZoneInfo('Asia/Shanghai')
        t_0930 = datetime(2026, 12, 22, 9, 30, 10, tzinfo=tz).timestamp()

        # 1. Real External Companion #1: batch shards with 67.6% valid degradation + 1 mid-batch shard completion in last 24h
        batch_ws = self.root / 'batch_distill_1m'
        s1 = batch_ws / 'shard-01' / 'full-v1'
        s2 = batch_ws / 'shard-02' / 'full-v1'
        s3 = batch_ws / 'shard-03' / 'full-v1'
        for p in (s1, s2, s3):
            p.mkdir(parents=True)
        (s1 / 'manifest.json').write_text(
            json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 676, 'fallback': 324}}),
            encoding='utf-8',
        )
        os.utime(s1 / 'manifest.json', (t_0930 - 7200, t_0930 - 7200))
        for running_sd in (s2, s3):
            sq = running_sd / 'state.sqlite'
            sq.write_bytes(b'running')
            os.utime(sq, (t_0930 - 3700, t_0930 - 3700))

        # Test receipt contract on Companion #1 registration/sync:
        # First, cc-connect is offline (NotificationNotSent -> retryable_not_sent=True) -> incident NOT locked!
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            comp1_pub = companion_watch.register_watch(
                self.store,
                {
                    'path': str(batch_ws),
                    'title': '批量蒸馏推理',
                    'owner': 'alice',
                    'debounce_seconds': 0,
                    'now': t_0930 - 3700,
                },
            )['companion']
        with self.store.connection() as db:
            raw_c1 = work.get(db, 'companion', comp1_pub['id'])
        self.assertTrue(raw_c1['subscription']['subscribed'])
        self.assertEqual(raw_c1['subscription']['route'], alice_dm['route'])
        for inc in raw_c1['active_incidents'].values():
            self.assertEqual(inc['notified_routes'], [])

        # Second, cc-connect drops with EOF after send_attempted (status='delivery_unknown', retryable_not_sent=False) -> MUST lock notified_routes and NEVER roll back!
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'eof'}):
            companion_watch.sync_watch(self.store, comp1_pub['id'], now=t_0930 - 3600, debounce_seconds=0)
        with self.store.connection() as db:
            raw_c1_unk = work.get(db, 'companion', comp1_pub['id'])
        self.assertEqual(raw_c1_unk['notifications'][-1]['status'], 'delivery_unknown')
        self.assertFalse(raw_c1_unk['notifications'][-1]['retryable_not_sent'])
        for inc in raw_c1_unk['active_incidents'].values():
            self.assertIn(alice_dm['route'], inc['notified_routes'])

        # Third, cc-connect recovers + shard-02 finishes mid-batch (2/3) while shard-03 keeps running -> 0 duplicate P0 resend, 1 folded digest_event recorded!
        self._clear_sent()
        (s2 / 'manifest.json').write_text(
            json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 680, 'fallback': 320}}),
            encoding='utf-8',
        )
        os.utime(s2 / 'manifest.json', (t_0930 - 1800, t_0930 - 1800))
        os.utime(s3 / 'state.sqlite', (t_0930 - 60, t_0930 - 60))
        companion_watch.sync_watch(self.store, comp1_pub['id'], now=t_0930 - 60, debounce_seconds=0)
        self.assertEqual(len(self._sent_messages()), 0)

        # 2. Real External Companion #2: research workspace with fresh 24h Champion + >2h prepared idle round
        res_ws = self.root / 'ranking_evolution_ws'
        r0 = res_ws / 'round_0_base'
        r1 = res_ws / 'round_1_champion'
        r2 = res_ws / 'round_2_prepared'
        for p in (r0, r1, r2):
            p.mkdir(parents=True)
        (r0 / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.790}), encoding='utf-8')
        os.utime(r0 / 'metrics.json', (t_0930 - 50000, t_0930 - 50000))
        (r1 / 'metrics.json').write_text(json.dumps({'round': 1, 'parent_id': 'round_0_base', 'eval_f1': 0.845}), encoding='utf-8')
        os.utime(r1 / 'metrics.json', (t_0930 - 5400, t_0930 - 5400))
        (r2 / 'README.md').write_text('# Round 2\n配置已就绪，尚未启动训练。\n', encoding='utf-8')
        (r2 / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\npython3 train.py\n', encoding='utf-8')
        os.utime(r2 / 'README.md', (t_0930 - 9600, t_0930 - 9600))
        os.utime(r2 / 'run_8gpu.sh', (t_0930 - 9600, t_0930 - 9600))

        comp2_pub = companion_watch.register_watch(
            self.store,
            {'path': str(res_ws), 'title': '多轮排序演进', 'owner': 'alice', 'debounce_seconds': 90, 'now': t_0930 - 120},
        )['companion']
        self.assertIsNotNone(comp2_pub['north_star']['champion']['completed_at'])

        # 3. Real Managed Native Run: auto-inherits alice's DM and completes with 24h progress entry
        bp, impls = _make_gated_loop('digest-native-loop')
        pub_key = self.store.publish(bp, impls)['key']
        native_started = work.start_run(
            self.store,
            {
                'request_id': 'req-digest-native',
                'key': pub_key,
                'title': '原生托管重排',
                'created_by': 'alice',
                'pre_burn_gate': {'enabled': True, 'seconds': 900},
            },
        )
        self.engine.timeline_runtime.tick(native_started['run_id'])
        for f in list(self.engine.futures):
            f.result(timeout=10)
        with work.transaction(self.store) as db:
            timelines.append(db, native_started['timeline_id'], 'prog-r1', '完成 R1 评测 F1=0.861', 'progress', actor='agent')
            db.execute(
                "UPDATE work_entries SET document=json_set(document,'$.at',?) WHERE timeline_id=? AND key='prog-r1'",
                (t_0930 - 900, native_started['timeline_id']),
            )

        # 3b. Real External Companion #3: dormant workspace with a 5-day-old Champion and old prepared script -> MUST be 100% ignored by 09:30 digest!
        old_ws = self.root / 'dormant_old_ws'
        (old_ws / 'round_0_old').mkdir(parents=True)
        (old_ws / 'round_0_old' / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.910}), encoding='utf-8')
        os.utime(old_ws / 'round_0_old' / 'metrics.json', (t_0930 - 5 * 86400, t_0930 - 5 * 86400))
        (old_ws / 'round_1_abandoned_prep').mkdir(parents=True)
        (old_ws / 'round_1_abandoned_prep' / 'README.md').write_text('# Abandoned\n尚未启动训练。\n', encoding='utf-8')
        (old_ws / 'round_1_abandoned_prep' / 'run.sh').write_text('#!/usr/bin/env bash\necho hi\n', encoding='utf-8')
        os.utime(old_ws / 'round_1_abandoned_prep' / 'README.md', (t_0930 - 5 * 86400, t_0930 - 5 * 86400))
        os.utime(old_ws / 'round_1_abandoned_prep' / 'run.sh', (t_0930 - 5 * 86400, t_0930 - 5 * 86400))
        comp3_pub = companion_watch.register_watch(
            self.store,
            {'path': str(old_ws), 'title': '已休眠旧课题', 'owner': 'alice', 'now': t_0930 - 5 * 86400},
        )['companion']
        companion_watch.companion_incident_action(self.store, {'companion_id': comp3_pub['id'], 'op': 'dormant'})

        # 4. Dispatch 09:30 morning digest -> synthesizes 1 Native Run + 2 active External Companions into ONE <=5 line card (ignoring dormant #3)!
        self._clear_sent()
        outcomes = work.dispatch_morning_digests(self.engine, now=t_0930, timezone_name='Asia/Shanghai')
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]['status'], 'sent')
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        card = sent[0]['body']
        lines = card.splitlines()
        self.assertLessEqual(len(lines), 5)
        self.assertIn('🌅 [早间巡检 12/22] 活跃 3', lines[0])
        self.assertIn('待止损 1', lines[0])
        self.assertIn('批量蒸馏推理', card)
        self.assertIn('多轮排序演进', card)
        self.assertIn('round_1_champion', card)
        self.assertIn('round_2_prepared', card)
        self.assertNotIn('已休眠旧课题', card)
        self.assertIn('https://workbench.example.org/#work/overview?filter=attention', card)

    def test_seam4_remote_http_403_gate_across_all_companion_mount_and_reroot_routes(self):
        ws = self.root / 'remote_guard_ws'
        leaf = ws / 'round_1'
        leaf.mkdir(parents=True)
        (leaf / 'metrics.json').write_text(json.dumps({'eval_f1': 0.81}), encoding='utf-8')
        reg = companion_watch.register_watch(self.store, {'path': str(leaf), 'owner': 'alice'})['companion']

        captured = {}

        class _StopServe(Exception):
            pass

        def _fake_bind(srv_self):
            srv_self.server_name = '0.0.0.0'
            srv_self.server_port = 8765
            captured['server'] = srv_self
            captured['handler_cls'] = srv_self.RequestHandlerClass

        class _DummyHost:
            def __init__(self, *_a, **_kw):
                pass

            def start(self):
                return self

            def close(self):
                pass

        with (
            patch.object(server_mod.TCPServer, 'server_bind', _fake_bind),
            patch.object(server_mod.ThreadingHTTPServer, 'server_activate', lambda self: None),
            patch.object(server_mod.ThreadingHTTPServer, 'server_close', lambda self: None),
            patch.object(server_mod.ThreadingHTTPServer, 'serve_forever', side_effect=_StopServe),
            patch.object(service_host, 'ServiceHost', _DummyHost),
            patch('builtins.print'),
        ):
            try:
                server_mod.serve(self.store, self.engine, 8765, host='0.0.0.0')
            except _StopServe:
                pass

        handler_cls = captured['handler_cls']
        srv_obj = captured['server']
        self.addCleanup(srv_obj.socket.close)

        class _MemSock:
            def __init__(self, raw):
                self._r = io.BytesIO(raw)
                self._w = io.BytesIO()

            def makefile(self, mode, *_a, **_kw):
                return self._r if 'r' in mode else self._w

            def sendall(self, data):
                self._w.write(data)

            def close(self):
                pass

        def remote_post(path, body):
            raw_body = json.dumps(body, ensure_ascii=False).encode('utf-8')
            hdrs = {
                'Host': 'team.example:8765',
                'Content-Type': 'application/json',
                'Content-Length': str(len(raw_body)),
            }
            req = (f'POST {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in hdrs.items()) + '\r\n').encode('utf-8') + raw_body
            sock = _MemSock(req)
            handler_cls(sock, ('10.12.34.56', 54000), srv_obj)
            head, _, payload = sock._w.getvalue().partition(b'\r\n\r\n')
            return int(head.splitlines()[0].split()[1]), json.loads(payload.decode('utf-8'))

        # Without LOOP_COMPANION_ALLOWED_ROOTS, EVERY remote mount / reroot entry point MUST return 403!
        with patch.dict(os.environ, {'LOOP_COMPANION_ALLOWED_ROOTS': ''}):
            st1, b1 = remote_post('/api/companions', {'path': str(ws)})
            self.assertEqual(st1, 403)
            self.assertIn('LOOP_COMPANION_ALLOWED_ROOTS', b1['error'])

            st2, b2 = remote_post(f"/api/topics/{reg['timeline_id']}/reroot", {'new_path': str(ws)})
            self.assertEqual(st2, 403)
            self.assertIn('LOOP_COMPANION_ALLOWED_ROOTS', b2['error'])

            st3, b3 = remote_post(f"/api/companions/{reg['id']}/reroot", {'new_path': str(ws)})
            self.assertEqual(st3, 403)
            self.assertIn('LOOP_COMPANION_ALLOWED_ROOTS', b3['error'])

            st4, b4 = remote_post('/api/tools', {'tool': 'manage_monitor', 'arguments': {'action': 'watch_dir', 'path': str(ws)}})
            self.assertEqual(st4, 403)
            self.assertFalse(b4['ok'])
            self.assertEqual(b4['error']['code'], 'forbidden')

            st5, b5 = remote_post('/api/tools', {'tool': 'manage_monitor', 'arguments': {'action': 'reroot_dir', 'companion_id': reg['id'], 'new_path': str(ws)}})
            self.assertEqual(st5, 403)
            self.assertFalse(b5['ok'])
            self.assertEqual(b5['error']['code'], 'forbidden')

        # Once LOOP_COMPANION_ALLOWED_ROOTS permits self.root, valid 1-level parent reroot succeeds while sibling outside ws fails with 400!
        other_dir = self.root / 'other_team_dir'
        other_dir.mkdir()
        with patch.dict(os.environ, {'LOOP_COMPANION_ALLOWED_ROOTS': str(self.root)}):
            st_bad, _ = remote_post(f"/api/topics/{reg['timeline_id']}/reroot", {'new_path': str(other_dir)})
            self.assertEqual(st_bad, 400)

            st_ok, ok_body = remote_post(f"/api/topics/{reg['timeline_id']}/reroot", {'new_path': str(ws)})
            self.assertEqual(st_ok, 200)
            self.assertEqual(Path(ok_body['companion']['path']).resolve(), ws.resolve())


if __name__ == '__main__':
    unittest.main()
