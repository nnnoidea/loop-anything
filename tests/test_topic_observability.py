"""Consolidated external companion directory inspection, unified 3-layer topic observability, and full-stack HTTP/digest seam tests."""
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile
from zoneinfo import ZoneInfo

os.environ.setdefault('LOOP_ANYTHING_IDENTITY_DIR', os.path.join(tempfile.gettempdir(), 'loop-anything-topic-obs-id'))

from loop_anything.interfaces import server as server_mod
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging import skill_bundle
from loop_anything.runtime import (
    communication_conversations,
    companion_watch,
    monitoring,
    observations,
    service_host,
    timeline_compare,
    timelines,
    work,
)
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store


def _install_sink_channel(store, root_dir, channel_id='feishu-dm', label='Alice DM', is_group=False):
    outbox_file = root_dir / f'{channel_id}_outbox.jsonl'
    sender_script = root_dir / f'{channel_id}_sink.py'
    sender_script.write_text(
        'import json, pathlib, sys\n'
        f'p = pathlib.Path({str(outbox_file)!r})\n'
        'payload = json.loads(sys.stdin.read())\n'
        'with p.open("a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps(payload, ensure_ascii=False) + "\\n")\n'
        'print(json.dumps({"delivered": True, "channel": "sink"}))\n',
        encoding='utf-8',
    )
    existing = dict(store.notification_channels().get('channels') or {})
    existing[channel_id] = {
        'label': label,
        'command': [sys.executable, str(sender_script)],
        'is_group': is_group,
    }
    store.notification_channels(existing)
    return outbox_file


def _read_outbox(outbox_file):
    if not outbox_file.is_file():
        return []
    return [json.loads(ln) for ln in outbox_file.read_text(encoding='utf-8').splitlines() if ln.strip()]


def _make_gated_loop(loop_id='gated-topic-loop'):
    bp = {
        'id': loop_id,
        'name': 'Gated Compute Loop',
        'version': '1',
        'handbook': {'instructions': 'Run gated GPU training step.'},
        'entry': 'train',
        'seed': {
            'id': 'r1', 'node': 'train', 'round': 'r1',
            'inputs': {}, 'parameters': {'lr': 2e-4, 'batch_size': 32},
            'outputs': {'metrics': {'id': 'train.metrics'}},
        },
        'records': {
            'train.metrics': {'type': 'object', 'properties': {'f1': {'type': 'number'}}, 'required': ['f1']},
        },
        'nodes': {
            'train': {
                'label': 'GPU 训练与评测', 'instructions': 'Train and evaluate.',
                'inputs': {}, 'outputs': {'metrics': {'record_type': 'train.metrics'}},
                'parameter_schema': {'type': 'object', 'properties': {'lr': {'type': 'number'}, 'batch_size': {'type': 'integer'}}},
                'readout': [{'path': 'outputs.metrics.f1', 'label': 'F1'}],
            },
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
                        sys.executable, '-c',
                        'import json,sys; req=json.load(sys.stdin); print(json.dumps({"event":"completed","envelope":{"outputs":{"metrics":{"f1":0.861}},"settings":{"termination_signal":"done:"+str(req["parameters"].get("lr"))}}}))',
                    ],
                },
            },
        },
    }
    return bp, impls


def _build_memory_http_caller(store, engine, host='127.0.0.1', port=8765):
    captured = {}

    class _StopServe(Exception):
        pass

    def _fake_bind(srv_self):
        srv_self.server_name = host
        srv_self.server_port = port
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
            server_mod.serve(store, engine, port, host=host)
        except _StopServe:
            pass

    handler_cls = captured['handler_cls']
    srv_obj = captured['server']

    class _MemSock:
        def __init__(self, raw_bytes):
            self._r = io.BytesIO(raw_bytes)
            self._w = io.BytesIO()

        def makefile(self, mode, *_a, **_kw):
            return self._r if 'r' in mode else self._w

        def sendall(self, data):
            self._w.write(data)

        def close(self):
            pass

    def call(method, path, body=None, headers=None, client_ip='127.0.0.1'):
        hdrs = {'Host': f'127.0.0.1:{port}', **(headers or {})}
        raw_body = b''
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
            hdrs['Content-Length'] = str(len(raw_body))
        head_str = f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in hdrs.items()) + '\r\n'
        sock = _MemSock(head_str.encode('utf-8') + raw_body)
        handler_cls(sock, (client_ip, 51234), srv_obj)
        head_bytes, _, payload_bytes = sock._w.getvalue().partition(b'\r\n\r\n')
        return int(head_bytes.splitlines()[0].split()[1]), json.loads(payload_bytes.decode('utf-8'))

    return call, srv_obj


class TopicObservabilityTests(unittest.TestCase):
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
        self.store = Store(self.root / 'platform.sqlite3')
        self.tools = PlatformTools(self.store)

    def test_batch_shards_preview_completion_queries_and_1m_filter(self):
        exp = self.root / '1m'
        now = time.time()
        three_days_ago = now - 3 * 86400
        one_hour_ago = now - 3600

        # 1. Old completed shard (3 days ago, tar directory mtime touched to now)
        old_full = exp / 'slice-20261028-sample200k' / 'full-v1'
        old_sm = exp / 'slice-20261028-sample200k' / 'smoke-v1'
        old_full.mkdir(parents=True)
        old_sm.mkdir(parents=True)
        (old_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        old_mf = old_full / 'manifest.json'
        old_mf.write_text(json.dumps({
            'output': '/mnt/nas/vol/dana/distill/1m/slice-20261028-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
            'row_count': 200000,
        }), encoding='utf-8')
        os.utime(old_mf, (three_days_ago, three_days_ago))
        os.utime(old_sm / 'manifest.json', (three_days_ago, three_days_ago))
        os.utime(old_full, (now, now))

        # 2. Newly completed shard (1 hour ago)
        new_full = exp / 'slice-20261101-sample200k' / 'full-v1'
        new_sm = exp / 'slice-20261101-sample200k' / 'smoke-v1'
        new_full.mkdir(parents=True)
        new_sm.mkdir(parents=True)
        (new_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        new_sq = new_full / 'state.sqlite'
        new_sq.write_bytes(b'')
        os.utime(new_sq, (one_hour_ago - 12600, one_hour_ago - 12600))
        new_out = '/mnt/nas/vol/dana/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz'
        new_mf = new_full / 'manifest.json'
        new_mf.write_text(json.dumps({'output': new_out, 'row_count': 200000}), encoding='utf-8')
        os.utime(new_mf, (one_hour_ago, one_hour_ago))

        # 3. Skipped dated shard, incomplete init shard, active running shard, and two smoke-only "1m" shards
        (exp / 'slice-20261103-sample200k' / 'smoke-v1').mkdir(parents=True)
        (exp / 'slice-20261103-sample200k' / 'smoke-v1' / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')

        inc_sm = exp / 'slice-20261110-sample200k' / 'smoke-v1'
        inc_state = exp / 'slice-20261110-sample200k' / 'full-v1' / 'state'
        inc_sm.mkdir(parents=True)
        inc_state.mkdir(parents=True)
        (inc_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        sk = inc_state / 'skip_keys.txt'
        sk.write_text('', encoding='utf-8')
        os.utime(sk, (now - 3600, now - 3600))

        run_sm = exp / 'slice-20261112-sample200k' / 'smoke-v1'
        run_full = exp / 'slice-20261112-sample200k' / 'full-v1'
        run_sm.mkdir(parents=True)
        run_full.mkdir(parents=True)
        (run_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        run_sq = run_full / 'state.sqlite'
        run_sq.write_bytes(b'')
        os.utime(run_sq, (now - 7200, now - 7200))

        for name in ('eval-corpus-1m', 'hard-neg-extra1m'):
            sm = exp / name / 'smoke-v1'
            sm.mkdir(parents=True)
            mf = sm / 'manifest.json'
            mf.write_text(json.dumps({'output': f'/mnt/nas/vol/dana/distill/1m/{name}/smoke-v1/out.gz', 'row_count': 16}), encoding='utf-8')
            os.utime(mf, (three_days_ago, three_days_ago))

        preview = companion_watch.register_watch(self.store, {'path': str(exp), 'preview_only': True})['preview']
        self.assertEqual(preview['mode'], 'batch_shards')
        self.assertEqual(preview['inferred_owner'], 'dana')
        self.assertEqual(preview['spine']['kind'], 'throughput_funnel')

        watched = self.tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(exp)})['companion']
        self.assertIn('外部伴随', watched['tags'])
        health = self.tools.call('read_monitor', {'view': 'companions', 'companion_id': watched['id'], 'refresh': False})['companions'][0]['health']
        self.assertFalse(health['normal'])
        self.assertEqual((health['counts']['completed'], health['counts']['incomplete'], health['counts']['running'], health['counts']['waiting_primary']),
                         (2, 1, 1, 3))

        q_latest = self.tools.call('read_monitor', {'view': 'companions', 'query': '20261101', 'refresh': False})['tasks'][0]
        self.assertTrue(q_latest['is_latest_completion'])
        self.assertEqual((q_latest['output_path'], q_latest['row_count']), (new_out, 200000))
        self.assertFalse(self.tools.call('read_monitor', {'view': 'companions', 'query': '20261028', 'refresh': False})['tasks'][0]['is_latest_completion'])

        q_pair = self.tools.call('read_monitor', {'view': 'companions', 'query': '20261028 20261101', 'refresh': False})['summary']
        self.assertEqual((q_pair['total_matched'], q_pair['total_rows']), (2, 400000))
        self.assertIn(new_out, q_pair['digest_markdown'])

        q_1m = self.tools.call('read_monitor', {'view': 'companions', 'query': '1m', 'refresh': False})['tasks']
        self.assertEqual([t['name'] for t in q_1m], ['eval-corpus-1m', 'hard-neg-extra1m'])
        self.assertTrue(all(t['status'] == 'waiting_primary' and t['output_path'] == '' for t in q_1m))

        rg = companion_watch.read_watch(self.store, watched['id'])['snapshot']['research_graph']
        self.assertEqual((rg['kind'], len(rg['rounds']), len(rg['cross_edges'])), ('batch_rounds', 2, 1))
        self.assertEqual(len(timeline_compare.compare_timelines(self.store, timeline_ids=[watched['timeline_id']])['timelines']), 1)

        # Two-shard batch completion notice includes deliverable output path & unified timeline link
        outbox = _install_sink_channel(self.store, self.root, 'team-bot', 'Team Bot')
        mini = self.root / 'mini_batch'
        (mini / 'shard-1' / 'full-v1').mkdir(parents=True)
        (mini / 'shard-2' / 'full-v1').mkdir(parents=True)
        s1_mf = mini / 'shard-1' / 'full-v1' / 'manifest.json'
        s1_mf.write_text(json.dumps({
            'output': '/mnt/nas/team-vol/alice/exp/s1.jsonl.gz', 'row_count': 500,
            'response_format_counts': {'valid': 325, 'fallback': 175},
        }), encoding='utf-8')
        os.utime(s1_mf, (now - 120, now - 120))
        sq = mini / 'shard-2' / 'full-v1' / 'state.sqlite'
        sq.write_bytes(b'live')
        reg2 = companion_watch.register_watch(self.store, {'path': str(mini), 'subscription': {'route': 'team-bot'}}, base_url='https://lab.team.example')['companion']
        s2_out = '/mnt/nas/team-vol/alice/exp/s2.jsonl.gz'
        (mini / 'shard-2' / 'full-v1' / 'manifest.json').write_text(json.dumps({'output': s2_out, 'row_count': 500, 'response_format_counts': {'valid': 480, 'fallback': 20}}), encoding='utf-8')
        synced = companion_watch.sync_watch(self.store, reg2['id'], base_url='https://lab.team.example')['companion']
        self.assertEqual((synced['overall_status'], synced['metrics']['processed_rows']), ('completed', 1000))
        delivered = _read_outbox(outbox)
        self.assertIn('/mnt/nas/team-vol/alice/exp/', delivered[-1]['message'])
        self.assertIn('#work/timelines/' + reg2['timeline_id'], delivered[-1]['message'])

    def test_single_leaf_self_healing_parent_sniffing_and_reroot_security_boundaries(self):
        with patch.dict(os.environ, {'LOOP_COMPANION_ALLOWED_ROOTS': '/mnt/nas:/tmp'}):
            for bad_root in ('/', '/Users', '/home', '/tmp', '/mnt', '/mnt/nas', '/mnt/nas/team_bucket', str(self.root)):
                with self.assertRaises(Invalid):
                    companion_watch._validate_watch_path(bad_root)

        alice_root = self.root / 'nas_bucket' / 'alice' / 'proj_alpha'
        ws = alice_root / 'vision_distill_workspace'
        ws.mkdir(parents=True)
        (ws / 'README.md').write_text('# Vision Distillation Topic\n', encoding='utf-8')
        for sub, score in (('stage1_sft_base', 0.79), ('stage2_kd_pilot', 0.82)):
            (ws / sub).mkdir()
            (ws / sub / 'metrics.json').write_text(json.dumps({'eval_f1': score}), encoding='utf-8')

        leaf = ws / 'stage3_kd_active_leaf'
        leaf.mkdir()
        (leaf / 'run_train.sh').write_text('#!/usr/bin/env bash\npython3 train.py --lr 2e-5\n', encoding='utf-8')
        (leaf / 'trainer_state.json').write_text(json.dumps({
            'global_step': 400, 'max_steps': 1000,
            'log_history': [{'step': 100, 'loss': 1.15, 'eval_f1': 0.72}, {'step': 400, 'loss': 0.68, 'eval_f1': 0.85}],
        }), encoding='utf-8')
        (leaf / 'train.log').write_text('Training started\n 40%|████      | 400/1000 [12:00<18:00, 1.80s/it]\n', encoding='utf-8')

        bob_ws = self.root / 'nas_bucket' / 'bob' / 'other_workspace'
        bob_ws.mkdir(parents=True)

        reg = companion_watch.register_watch(self.store, {'path': str(leaf), 'owner': 'alice'})['companion']
        tl_id = reg['timeline_id']
        self.assertTrue(reg['is_single_leaf'])
        self.assertNotIn('notify', reg)
        self.assertEqual((reg['owner'], reg['health']['counts']['total'], reg['vitals'][0]['five_state']), ('alice', 1, 'healthy'))
        self.assertAlmostEqual(reg['vitals'][0]['progress_pct'], 40.0, places=1)
        self.assertEqual(Path(reg['suggested_parent_workspace']['path']).resolve(), ws.resolve())

        child_dir = leaf / 'checkpoints'
        child_dir.mkdir()
        for invalid_target in (bob_ws, child_dir, leaf, alice_root.parent, self.root):
            with self.assertRaises(Invalid):
                companion_watch.reroot_watch(self.store, reg['id'], new_path=str(invalid_target))

        rerooted = self.tools.call('manage_monitor', {'action': 'reroot_dir', 'companion_id': reg['id']})['companion']
        self.assertEqual(rerooted['timeline_id'], tl_id)
        self.assertEqual(Path(rerooted['path']).resolve(), ws.resolve())
        self.assertFalse(rerooted['is_single_leaf'])
        self.assertEqual(len(rerooted['snapshot']['rounds']), 3)

    def test_reverse_stack_bottom_root_cause_five_state_vitals_and_blast_radius(self):
        ws = self.root / 'crash_diagnosis_ws'
        u1, u2 = ws / 'round_1_missing_ckpt', ws / 'round_2_cuda_oom'
        u1.mkdir(parents=True)
        u2.mkdir(parents=True)
        traceback_body = (
            '2026-12-22 10:00:01 INFO Starting worker...\n'
            + '\n'.join(f'2026-12-22 10:00:{i:02d} INFO Shard {i}' for i in range(2, 22))
            + '\nTraceback (most recent call last):\n  File "load.py", line 42\nKeyError: "adapter_v1"\n\n'
            'During handling of the above exception, another exception occurred:\n\n'
            'Traceback (most recent call last):\n  File "model.py", line 89\n'
            'FileNotFoundError: Missing checkpoint: /data/models/teacher-7500/model.safetensors\n'
        )
        (u1 / 'infer.log').write_text(traceback_body, encoding='utf-8')
        (u1 / 'prediction.stdout.log').write_text(traceback_body, encoding='utf-8')
        (u1 / 'run_infer.sh').write_text('#!/usr/bin/env bash\npython3 main.py\n', encoding='utf-8')
        (u2 / 'train.log').write_text(
            'Traceback (most recent call last):\n  File "train.py", line 204\n'
            'torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.50 GiB\n',
            encoding='utf-8',
        )
        (u2 / 'run_train.sh').write_text('#!/usr/bin/env bash\npython3 train.py --batch_size 64\n', encoding='utf-8')

        snap = companion_watch.inspect_directory(str(ws))
        serialized = json.dumps({
            'anomalies': [{k: v for k, v in a.items() if k != 'log_tail'} for a in snap['anomalies']],
            'vitals_causes': [v['root_cause'] for v in snap['vitals']],
        }, ensure_ascii=False)
        self.assertNotIn('Traceback (most recent call last)', serialized)
        u1_anoms = [a for a in snap['anomalies'] if a.get('unit') == 'round_1_missing_ckpt' and a.get('kind') == 'log_error']
        self.assertEqual((len(u1_anoms), len(u1_anoms[0]['merged_files'])), (1, 2))
        self.assertIn('[FileNotFoundError]', u1_anoms[0]['root_cause'])
        self.assertIn('run_infer.sh', u1_anoms[0]['rerun_hint'])
        u2_vital = next(v for v in snap['vitals'] if v['name'] == 'round_2_cuda_oom')
        self.assertIn('[CUDA OOM]', u2_vital['root_cause'])

        # 5-state vitals: 67.6% format degradation, dynamic 1M threshold, 6h38m stopped, NaN loss, and downstream blast radius
        now = 1_800_100_000.0
        deg_batch = self.root / 'silent_degraded_batch'
        s1 = deg_batch / 'shard-01-sample200k' / 'full-v1'
        s2 = deg_batch / 'shard-02-corpus-1m' / 'full-v1'
        s3 = deg_batch / 'shard-03-stalled' / 'full-v1'
        for p in (s1, s2, s3):
            p.mkdir(parents=True)
        (s1 / 'manifest.json').write_text(json.dumps({
            'row_count': 1000, 'output': str(s1 / 'predictions.jsonl.gz'),
            'response_format_counts': {'valid_schema': 676, 'fallback_raw_text': 324},
        }), encoding='utf-8')
        (s2 / 'state.sqlite').write_bytes(b'active')
        os.utime(s2 / 'state.sqlite', (now - 2700, now - 2700))
        (s3 / 'state.sqlite').write_bytes(b'dead')
        os.utime(s3 / 'state.sqlite', (now - 23880, now - 23880))
        os.utime(s3, (now - 23880, now - 23880))

        deg_snap = companion_watch.inspect_directory(str(deg_batch), stall_minutes=30, min_valid_rate=0.80, now=now)
        self.assertAlmostEqual(deg_snap['valid_rate'], 0.676, places=3)
        self.assertFalse(deg_snap['north_star']['guardrail']['ok'])
        vitals_by_unit = {v.get('unit_name') or v['name']: v for v in deg_snap['vitals']}
        self.assertEqual(vitals_by_unit['shard-01-sample200k']['five_state'], 'degraded')
        self.assertIn(vitals_by_unit['shard-02-corpus-1m']['five_state'], ('healthy', 'slow'))
        self.assertEqual(vitals_by_unit['shard-03-stalled']['five_state'], 'stopped')
        self.assertIn('6h38m', vitals_by_unit['shard-03-stalled']['state_label'])

        nan_dir = self.root / 'nan_train_leaf'
        nan_dir.mkdir()
        (nan_dir / 'trainer_state.json').write_text(json.dumps({
            'global_step': 150, 'max_steps': 500,
            'log_history': [{'step': 50, 'loss': 1.1}, {'step': 150, 'loss': 12.5}],
        }), encoding='utf-8')
        (nan_dir / 'train.log').write_text('step=150 loss=nan grad_norm=nan\n', encoding='utf-8')
        self.assertEqual(companion_watch.inspect_directory(str(nan_dir), now=now)['vitals'][0]['five_state'], 'degraded')

        pipe_ws = self.root / 'blast_topic_ws'
        up_fail = pipe_ws / 'infer_teacher_upstream' / 'slice-01' / 'full-v1'
        up_fail.mkdir(parents=True)
        (up_fail / 'manifest.json').write_text(json.dumps({'status': 'failed', 'error': 'NCCL timeout'}), encoding='utf-8')
        down_prep = pipe_ws / 'kd_student_downstream'
        down_prep.mkdir(parents=True)
        (down_prep / 'README.md').write_text('# Student KD\n依赖 `../infer_teacher_upstream/slice-01/full-v1/out.gz`，尚未启动训练。\n', encoding='utf-8')
        (down_prep / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\npython3 kd.py\n', encoding='utf-8')
        up_vital = next(v for v in companion_watch.inspect_directory(str(pipe_ws), now=now)['vitals'] if v['name'] == 'infer_teacher_upstream')
        self.assertIn('kd_student_downstream', up_vital['blast_radius']['downstream_names'])

    def test_north_star_champion_vs_regressed_latest_iterative_lineage_and_research_spine(self):
        now = time.time()
        ws = self.root / 'research_evolution_ws'
        ws.mkdir()
        r0, r1a, r1b, r2, r3, r4 = [ws / n for n in (
            'round_0_baseline', 'round_1_coverage', 'round_1_high_lr',
            'round_2_high_temp_drop', 'round_3_oom_fault', 'round_4_next_prepared',
        )]
        for p in (r0, r1a, r1b, r2, r3, r4):
            p.mkdir()

        (r0 / 'config.json').write_text(json.dumps({'learning_rate': 2e-5, 'sampling': 'uniform', 'temperature': 1.0}), encoding='utf-8')
        (r0 / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.780, 'output_path': '/data/exp/r0/ckpt'}), encoding='utf-8')
        os.utime(r0 / 'metrics.json', (now - 7200, now - 7200))

        (r1a / 'config.json').write_text(json.dumps({'learning_rate': 2e-5, 'sampling': 'coverage_first', 'temperature': 0.7}), encoding='utf-8')
        (r1a / 'metrics.json').write_text(json.dumps({'round': 1, 'parent_id': 'round_0_baseline', 'eval_f1': 0.808, 'output_path': '/data/exp/r1_best/ckpt'}), encoding='utf-8')
        os.utime(r1a / 'metrics.json', (now - 3600, now - 3600))

        (r1b / 'metrics.json').write_text(json.dumps({'round': 1, 'parent_id': 'round_0_baseline', 'eval_f1': 0.710}), encoding='utf-8')
        os.utime(r1b / 'metrics.json', (now - 3500, now - 3500))

        (r2 / 'config.json').write_text(json.dumps({'learning_rate': 5e-4, 'sampling': 'coverage_first', 'temperature': 1.5}), encoding='utf-8')
        (r2 / 'metrics.json').write_text(json.dumps({'round': 2, 'parent_id': 'round_1_coverage', 'eval_f1': 0.762, 'output_path': '/data/exp/r2_drop/ckpt'}), encoding='utf-8')
        os.utime(r2 / 'metrics.json', (now - 600, now - 600))

        (r3 / 'action.json').write_text(json.dumps({'round': 3, 'parent_id': 'round_1_coverage'}), encoding='utf-8')
        (r3 / 'train.log').write_text('RuntimeError: CUDA out of memory. Tried to allocate 4.00 GiB\n', encoding='utf-8')

        (r4 / 'README.md').write_text('# Round 4\n已完成配置，尚未启动训练。\n', encoding='utf-8')
        (r4 / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\npython3 train.py --lr 1e-5\n', encoding='utf-8')
        os.utime(r4 / 'run_8gpu.sh', (now - 9000, now - 9000))
        os.utime(r4 / 'README.md', (now - 9000, now - 9000))

        reg = companion_watch.register_watch(self.store, {'path': str(ws), 'owner': 'carol'})['companion']
        rg = reg['snapshot']['research_graph']
        self.assertEqual((rg['kind'], rg['primary_metric']), ('iterative_rounds', 'eval_f1'))
        r1_lanes = {ln['label']: ln for ln in rg['rounds'][1]['lanes']}
        self.assertEqual((r1_lanes['round_1_coverage']['status'], r1_lanes['round_1_high_lr']['status']), ('completed', 'regressed'))
        self.assertTrue(r1_lanes['round_1_coverage']['is_sota'])

        ns = reg['north_star']
        self.assertEqual((ns['mode'], ns['champion']['name'], ns['primary_copy_path']),
                         ('research', 'round_1_coverage', '/data/exp/r1_best/ckpt'))
        self.assertTrue(ns['latest_is_regressed'])
        self.assertEqual(ns['latest_completion']['name'], 'round_2_high_temp_drop')
        self.assertIn('sampling=coverage_first', ' '.join(ns['champion']['recipe_diff']))

        spine = reg['spine']
        self.assertEqual(spine['kind'], 'research_spine')
        self.assertIn('round_2_high_temp_drop', [x['name'] for x in spine['falsified_hypotheses']])
        self.assertIn('round_3_oom_fault', [x['name'] for x in spine['engineering_faults']])
        self.assertNotIn('round_3_oom_fault', [x['name'] for x in spine['falsified_hypotheses']])

        tl_row = next(t for t in self.tools.call('list_timelines', {})['timelines'] if t['id'] == reg['timeline_id'])
        self.assertEqual(tl_row['companion_id'], reg['id'])
        self.assertNotIn('mode ·', (tl_row.get('progress') or {}).get('text') or '')

    def test_topic_workspace_causal_pipeline_heterogeneous_dedup_and_semantic_analysis(self):
        ws = self.root / 'hetero_topic_ws'
        ws.mkdir()
        (ws / 'README.md').write_text(
            '# Distillation & Alignment Workspace\n'
            '使用 `rollout_infer/1m/slice-20261101/full-v1/predictions.schema-v2.jsonl.gz`。\n',
            encoding='utf-8',
        )

        # Prefix-overlapping stages: post_sft_base cited by downstream checkpoint-500, sft_base independent
        sft = ws / 'sft_base'
        sft.mkdir()
        (sft / 'run_train.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=100\n', encoding='utf-8')
        (sft / 'results.json').write_text(json.dumps({'loss': 0.5}), encoding='utf-8')

        post_sft = ws / 'post_sft_base'
        (post_sft / 'exp_dir').mkdir(parents=True)
        (post_sft / 'README.md').write_text('# Post SFT\n尚未启动训练。\n', encoding='utf-8')
        (post_sft / 'run_train.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=500\n', encoding='utf-8')

        # Multi-wrapper batch inference (1m with completed + incomplete init shard, plus 500k wrapper)
        s_ok = ws / 'rollout_infer' / '1m' / 'slice-20261101' / 'full-v1'
        s_bad = ws / 'rollout_infer' / '1m' / 'slice-20261110' / 'full-v1' / 'state'
        s_500k = ws / 'rollout_infer' / '500k' / 'part-a' / 'full-v1'
        for p in (s_ok, s_bad, s_500k):
            p.mkdir(parents=True)
        (s_ok / 'manifest.json').write_text(json.dumps({
            'row_count': 200000,
            'output': '/mnt/nas/vol/dana/proj/rollout_infer/1m/slice-20261101/full-v1/predictions.schema-v2.jsonl.gz',
        }), encoding='utf-8')
        (s_500k / 'manifest.json').write_text(json.dumps({'row_count': 500000, 'output': '/mnt/nas/vol/dana/proj/500k.gz'}), encoding='utf-8')
        sk = s_bad / 'skip_keys.txt'
        sk.write_text('', encoding='utf-8')
        os.utime(sk, (time.time() - 3600, time.time() - 3600))

        # Prepared KD stage citing post_sft_base checkpoint & containing sample key to redact
        kd_prep = ws / 'kd_merged_20261214'
        (kd_prep / 'exp_dir').mkdir(parents=True)
        (kd_prep / 'README.md').write_text(
            '# 合并 KD\n基于 `../post_sft_base/checkpoints/checkpoint-500`。\n'
            '已完成本地清单与脚本检查，尚未启动训练。样本 sample_record:20260608:1234567890123456789 应脱敏。\n'
            '| 表 | 行数 |\n| --- | ---: |\n| **合计** | **4,730,000** |\n',
            encoding='utf-8',
        )
        (kd_prep / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=73908\n', encoding='utf-8')

        # Unclassified auxiliary notes directory
        (ws / 'notes_and_plots').mkdir()
        (ws / 'notes_and_plots' / 'memo.txt').write_text('human notes', encoding='utf-8')

        watched = self.tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(ws)})['companion']
        self.assertEqual((watched['mode'], watched['owner']), ('topic_workspace', 'dana'))
        rounds_by_name = {r['name']: r for r in watched['snapshot']['rounds']}
        self.assertEqual(rounds_by_name['notes_and_plots']['stage_role'], 'unclassified')
        self.assertEqual(rounds_by_name['post_sft_base']['status'], 'completed')
        self.assertEqual(rounds_by_name['rollout_infer']['status'], 'incomplete')
        self.assertEqual(rounds_by_name['rollout_infer']['row_count'], 700000)
        self.assertEqual((rounds_by_name['kd_merged_20261214']['status'], rounds_by_name['kd_merged_20261214']['row_count']),
                         ('prepared', 4730000))

        # Prefix overlap guard: sft_base must NOT falsely link to kd_merged_20261214
        edges = watched['snapshot']['research_graph']['cross_edges']
        sft_ids = {ln['id'] for r in watched['snapshot']['research_graph']['rounds'] for ln in r['lanes'] if ln['label'] == 'sft_base'}
        kd_ids = {ln['id'] for r in watched['snapshot']['research_graph']['rounds'] for ln in r['lanes'] if ln['label'] == 'kd_merged_20261214'}
        self.assertFalse(any(e['from_lane'] in sft_ids and e['to_lane'] in kd_ids for e in edges))

        # Deduplicated row total across parent rollout_infer (700k) + nested shards (700k) + kd_merged (4,730k) == 5,430,000 (not double-counted 6,130,000!)
        q_all = companion_watch.query_companions(self.store, companion_id=watched['id'], refresh=False)
        self.assertEqual(q_all['summary']['total_rows'], 5430000)

        ev_resp = self.tools.call('read_monitor', {'view': 'companions', 'companion_id': watched['id'], 'include_evidence': True, 'refresh': False})
        ev_json = json.dumps(ev_resp['companions'][0]['semantic_evidence'], ensure_ascii=False)
        self.assertNotIn('1234567890123456789', ev_json)
        self.assertIn('<REDACTED>', ev_json)

        auto_an = self.tools.call('manage_monitor', {'action': 'analyze_dir', 'companion_id': watched['id']})
        self.assertIn('4,730,000', auto_an['analysis']['semantic_summary'])
        agent_an = self.tools.call('manage_monitor', {
            'action': 'analyze_dir', 'companion_id': watched['id'],
            'semantic_summary': 'Agent 复核：主线清晰。',
            'lane_notes': {'rollout_infer': '1110 需重拉'},
        })
        self.assertEqual(agent_an['analysis']['source'], 'agent_tool')

    def test_polling_lifecycle_cache_invalidation_symlink_guard_and_observation_views_contract(self):
        self.assertIsNone(companion_watch._explicit_round_num('deepseek_r1_sft'))
        self.assertIsNone(companion_watch._explicit_round_num('ckpt-step500'))
        self.assertEqual(companion_watch._explicit_round_num('round_2_focal'), 2)

        scrubbed = companion_watch._scrub_sensitive_text(
            'AK=LTAI5tSecretKey123456 HF_TOKEN=hf_abcdefghijklmnopqrstuv --password supersecret https://alice:pw12345@internal.host/repo'
        )
        for secret in ('LTAI5tSecretKey123456', 'hf_abcdefghijklmnopqrstuv', 'supersecret', 'pw12345'):
            self.assertNotIn(secret, scrubbed)

        # Model loading grace (180s -> running, 1500s -> incomplete) & early manifest while writing
        batch = self.root / 'live_batch'
        t0 = 1_800_000_000.0
        sh_load = batch / 'shard-loading' / 'full-v1' / 'state'
        sh_write = batch / 'shard-writing' / 'full-v1'
        sh_load.mkdir(parents=True)
        sh_write.mkdir(parents=True)
        (sh_load / 'skip_keys.txt').write_text('', encoding='utf-8')
        os.utime(sh_load / 'skip_keys.txt', (t0 - 180, t0 - 180))
        (sh_write / 'manifest.json').write_text(json.dumps({'output': '/mnt/nas/v/out.gz'}), encoding='utf-8')
        os.utime(sh_write / 'manifest.json', (t0 - 120, t0 - 120))
        (sh_write / 'predictions.jsonl.gz').write_bytes(b'1234')
        os.utime(sh_write / 'predictions.jsonl.gz', (t0 - 5, t0 - 5))

        by_early = {s['name']: s['status'] for s in companion_watch.inspect_directory(str(batch), stall_minutes=30, now=t0)['shards']}
        self.assertEqual((by_early['shard-loading'], by_early['shard-writing']), ('running', 'running'))
        by_late = {s['name']: s['status'] for s in companion_watch.inspect_directory(str(batch), stall_minutes=30, now=t0 + 1500)['shards']}
        self.assertEqual(by_late['shard-loading'], 'incomplete')

        # Symlink escape guard, child subdir mtime cache invalidation, non-stopping poll, and observation_views cleanup
        outside = self.root / 'outside_secret.txt'
        outside.write_text('TOP_SECRET_OUTSIDE_ROOT_PAYLOAD\n', encoding='utf-8')
        ws = self.root / 'cache_ws'
        run_sub = ws / 'sft_exp' / 'results' / 'run_01'
        full_v1 = ws / 'batch_infer' / '1m' / 'slice-01' / 'full-v1'
        run_sub.mkdir(parents=True)
        full_v1.mkdir(parents=True)
        (ws / 'sft_exp' / 'run_train.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=1000\n', encoding='utf-8')
        try:
            (ws / 'sft_exp' / 'README.md').symlink_to(outside)
        except OSError:
            pass
        reg = companion_watch.register_watch(self.store, {'path': str(ws), 'stall_minutes': 30})['companion']
        self.assertNotIn('TOP_SECRET_OUTSIDE_ROOT_PAYLOAD', json.dumps(reg, ensure_ascii=False))

        sft_stat = (ws / 'sft_exp').stat()
        shard_stat = full_v1.parent.stat()
        (run_sub / 'trainer_state.json').write_text(json.dumps({
            'global_step': 1000, 'max_steps': 1000,
            'log_history': [{'step': 100, 'loss': 1.25}, {'step': 1000, 'loss': 0.42}],
        }), encoding='utf-8')
        (run_sub / 'results.json').write_text(json.dumps({'eval_loss': 0.39}), encoding='utf-8')
        (full_v1 / 'manifest.json').write_text(json.dumps({'row_count': 200000, 'output': str(full_v1 / 'out.jsonl.gz')}), encoding='utf-8')
        os.utime(ws / 'sft_exp', ns=(sft_stat.st_atime_ns, sft_stat.st_mtime_ns))
        os.utime(full_v1.parent, ns=(shard_stat.st_atime_ns, shard_stat.st_mtime_ns))
        synced = companion_watch.sync_watch(self.store, reg['id'])['companion']
        by_round = {r['name']: r['status'] for r in synced['snapshot']['rounds']}
        self.assertEqual((by_round['sft_exp'], synced['snapshot']['nested_shards'][0]['status'], synced['status']),
                         ('completed', 'completed', 'watching'))

        t_reg = companion_watch.register_watch(self.store, {'path': str(run_sub)})['companion']
        with self.store.connection() as db:
            obs_rows = db.execute('SELECT document FROM observation_views WHERE timeline_id=?', (t_reg['timeline_id'],)).fetchall()
        self.assertGreaterEqual(len(obs_rows), 1)
        for r in obs_rows:
            observations.validate_view(json.loads(r['document'])['view'])
        companion_watch.delete_watch(self.store, t_reg['id'])
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM observation_views WHERE timeline_id=?', (t_reg['timeline_id'],)).fetchone()[0], 0)

    def test_anti_bombardment_state_machine_avalanche_icebreaker_and_rate_limits(self):
        dm_outbox = _install_sink_channel(self.store, self.root, 'feishu-dm', 'Alice DM', is_group=False)
        t0 = 1_800_200_000.0

        # 1. Unsubscribed open incidents -> post-facto subscribe pushes 1 synthesized 4~5 line card without '暂停'
        ws = self.root / 'incident_machine_ws'
        s1, s2, s3, s4 = [ws / f'shard-{i}' / 'full-v1' for i in range(1, 5)]
        for p in (s1, s2, s3, s4):
            p.mkdir(parents=True)
        (s1 / 'manifest.json').write_text(json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 676, 'fallback': 324}}), encoding='utf-8')
        (s2 / 'infer.log').write_text('Traceback (most recent call last):\nFileNotFoundError: Missing vocab.json\n', encoding='utf-8')
        for p in (s3, s4):
            (p / 'state.sqlite').write_bytes(b'run')
            os.utime(p / 'state.sqlite', (t0 - 60, t0 - 60))

        reg = companion_watch.register_watch(self.store, {
            'path': str(ws), 'title': 'Batch Teacher 1M', 'owner': 'alice',
            'stall_minutes': 30, 'debounce_seconds': 90, 'now': t0,
        })['companion']
        self.assertEqual(len(_read_outbox(dm_outbox)), 0)
        self.assertTrue(all(inc['notified_routes'] == [] for inc in reg['active_incidents']))

        companion_watch.subscribe_unified_topic(self.store, reg['timeline_id'], {'route': 'feishu-dm', 'preset': 'core', 'morning_digest': True})
        sent = _read_outbox(dm_outbox)
        self.assertEqual(len(sent), 1)
        lines = [ln for ln in sent[0]['message'].splitlines() if ln.strip()]
        self.assertTrue(4 <= len(lines) <= 5)
        self.assertIn('[ref:c-', lines[-1])
        self.assertNotIn('暂停', lines[-1])

        # Mid-batch shard completion folds into digest_events (0 instant push); bucket escalation pushes; hysteresis [80,85)% holds; >=85% for 15m emits recovery
        (s3 / 'manifest.json').write_text(json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 680, 'fallback': 320}}), encoding='utf-8')
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 120)
        self.assertEqual(len(_read_outbox(dm_outbox)), 1)

        (s1 / 'manifest.json').write_text(json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 200, 'fallback': 800}}), encoding='utf-8')
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 240)
        self.assertEqual(len(_read_outbox(dm_outbox)), 2)

        for p in (s1, s3):
            (p / 'manifest.json').write_text(json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 820, 'fallback': 180}}), encoding='utf-8')
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 1200, hysteresis_seconds=900)
        self.assertEqual(len(_read_outbox(dm_outbox)), 2)

        for p in (s1, s3):
            (p / 'manifest.json').write_text(json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 920, 'fallback': 80}}), encoding='utf-8')
        os.utime(s4 / 'state.sqlite', (t0 + 1950, t0 + 1950))
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 2000, hysteresis_seconds=900)
        self.assertEqual(len(_read_outbox(dm_outbox)), 2)
        os.utime(s4 / 'state.sqlite', (t0 + 2900, t0 + 2900))
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 2950, hysteresis_seconds=900)
        self.assertEqual(len(_read_outbox(dm_outbox)), 3)
        self.assertIn('🟢 [故障已恢复]', _read_outbox(dm_outbox)[-1]['message'])

        # 2. 90s cross-tick debounce + 48h auto-dormant/wake + 10m >=3 topic cluster jitter fold
        deb_dir = self.root / 'debounce_ws'
        d1, d2 = deb_dir / 'exp_a', deb_dir / 'exp_b'
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)
        (d1 / 'trainer_state.json').write_text(json.dumps({'global_step': 50, 'max_steps': 200, 'log_history': [{'step': 50, 'loss': 0.9}]}), encoding='utf-8')
        os.utime(d1 / 'trainer_state.json', (t0, t0))
        deb_outbox = _install_sink_channel(self.store, self.root, 'bob-dm', 'Bob DM')
        deb_reg = companion_watch.register_watch(self.store, {
            'path': str(deb_dir), 'owner': 'bob', 'stall_minutes': 30, 'debounce_seconds': 90,
            'subscription': {'route': 'bob-dm', 'preset': 'core'}, 'now': t0,
        })['companion']
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2400, debounce_seconds=90)
        (d2 / 'train.log').write_text('RuntimeError: CUDA out of memory\n', encoding='utf-8')
        os.utime(d2 / 'train.log', (t0 + 2430, t0 + 2430))
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2430, debounce_seconds=90)
        self.assertEqual(len(_read_outbox(deb_outbox)), 0)
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2500, debounce_seconds=90)
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2540, debounce_seconds=90)
        self.assertEqual(len(_read_outbox(deb_outbox)), 1)
        self.assertTrue(companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2500 + 49 * 3600)['companion']['dormant'])

        jit_outbox = _install_sink_channel(self.store, self.root, 'ops-dm', 'Ops DM')
        tj = 1_800_500_000.0
        for idx in range(1, 5):
            jd = self.root / f'jitter_{idx}'
            jd.mkdir()
            (jd / 'trainer_state.json').write_text(json.dumps({'global_step': 10, 'max_steps': 100, 'log_history': [{'step': 10, 'loss': 1.0}]}), encoding='utf-8')
            os.utime(jd / 'trainer_state.json', (tj - 3600, tj - 3600))
            companion_watch.register_watch(self.store, {
                'path': str(jd), 'title': f'Topic-{idx}', 'stall_minutes': 30, 'debounce_seconds': 0,
                'subscription': {'route': 'ops-dm', 'preset': 'core'}, 'now': tj + idx * 10,
            })
        jit_msgs = [m['message'] for m in _read_outbox(jit_outbox)]
        self.assertEqual(len(jit_msgs), 3)
        self.assertIn('集群/存储抖动', jit_msgs[2])

        # 3. Avalanche ice-breaker (25% -> 50% pushes, 75% suppressed) & <=3 msgs/hour rate limit with prepared_idle >2h
        ava_outbox = _install_sink_channel(self.store, self.root, 'ava-dm', 'Avalanche DM')
        b_ws = self.root / 'ava_batch'
        shards = []
        for idx in range(1, 5):
            sd = b_ws / f'shard-{idx}' / 'full-v1'
            sd.mkdir(parents=True)
            (sd / 'state.sqlite').write_bytes(b'live')
            os.utime(sd / 'state.sqlite', (tj - 60, tj - 60))
            shards.append(sd)
        os.utime(shards[0] / 'state.sqlite', (tj - 3600, tj - 3600))
        os.utime(shards[0], (tj - 3600, tj - 3600))
        ava_reg = companion_watch.register_watch(self.store, {
            'path': str(b_ws), 'stall_minutes': 30, 'debounce_seconds': 0,
            'subscription': {'route': 'ava-dm', 'preset': 'core'}, 'now': tj,
        })['companion']
        self.assertEqual(len(_read_outbox(ava_outbox)), 1)
        os.utime(shards[1] / 'state.sqlite', (tj - 3300, tj - 3300))
        os.utime(shards[1], (tj - 3300, tj - 3300))
        for alive in shards[2:]:
            os.utime(alive / 'state.sqlite', (tj + 270, tj + 270))
        companion_watch.sync_watch(self.store, ava_reg['id'], now=tj + 300, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(ava_outbox)), 2)
        os.utime(shards[2] / 'state.sqlite', (tj - 3000, tj - 3000))
        os.utime(shards[2], (tj - 3000, tj - 3000))
        os.utime(shards[3] / 'state.sqlite', (tj + 570, tj + 570))
        companion_watch.sync_watch(self.store, ava_reg['id'], now=tj + 600, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(ava_outbox)), 2)

        rl_outbox = _install_sink_channel(self.store, self.root, 'rl-dm', 'RateLimit DM')
        p_ws = self.root / 'rl_ws'
        (p_ws / 'stage1_base').mkdir(parents=True)
        (p_ws / 'stage1_base' / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.70}), encoding='utf-8')
        prep_d = p_ws / 'stage2_prepared'
        prep_d.mkdir(parents=True)
        (prep_d / 'README.md').write_text('# Stage 2\n尚未启动训练。\n', encoding='utf-8')
        (prep_d / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\npython3 train.py\n', encoding='utf-8')
        os.utime(prep_d / 'README.md', (tj - 8000, tj - 8000))
        os.utime(prep_d / 'run_8gpu.sh', (tj - 8000, tj - 8000))
        p_reg = companion_watch.register_watch(self.store, {
            'path': str(p_ws), 'debounce_seconds': 0, 'subscription': {'route': 'rl-dm', 'preset': 'core'}, 'now': tj,
        })['companion']
        self.assertIn('⏳ [待上卡', _read_outbox(rl_outbox)[0]['message'])
        # Regressed round emits 0 push; 3 consecutive new champions hit <=3 msgs/h cap
        (p_ws / 'round_drop').mkdir()
        (p_ws / 'round_drop' / 'metrics.json').write_text(json.dumps({'round': 1, 'eval_f1': 0.65}), encoding='utf-8')
        companion_watch.sync_watch(self.store, p_reg['id'], now=tj + 60, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(rl_outbox)), 1)
        for r_idx, score in ((2, 0.75), (3, 0.80), (4, 0.85)):
            rd = p_ws / f'round_{r_idx}'
            rd.mkdir()
            (rd / 'metrics.json').write_text(json.dumps({'round': r_idx, 'eval_f1': score}), encoding='utf-8')
            companion_watch.sync_watch(self.store, p_reg['id'], now=tj + 100 * r_idx, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(rl_outbox)), 3)

    def test_three_command_loop_unified_http_routes_soft_gate_and_remote_403_gate(self):
        # Skill bundle includes references/monitoring.md
        with zipfile.ZipFile(io.BytesIO(skill_bundle.bundle('https://lab.example.org'))) as zf:
            self.assertIn('platform/loop-anything-platform/references/monitoring.md', set(zf.namelist()))

        _install_sink_channel(self.store, self.root, 'feishu-p2p', 'Feishu P2P')
        broken_dir = self.root / 'evan_broken_exp'
        broken_dir.mkdir()
        (broken_dir / 'run_train.sh').write_text('#!/usr/bin/env bash\npython3 train.py\n', encoding='utf-8')
        (broken_dir / 'train.log').write_text('Traceback (most recent call last):\nValueError: Invalid tokenizer vocab size 0\n', encoding='utf-8')
        reg = self.tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(broken_dir), 'owner': 'evan', 'tags': ['distill-v2']})['companion']
        short_ref = 'c-' + reg['id'].removeprefix('companion-')[:8]

        insp = self.tools.call('manage_monitor', {'action': 'incident_action', 'ref': short_ref, 'op': 'inspect_logs'})
        self.assertTrue(insp['applied'])
        self.assertIn('[ValueError]', insp['root_cause'])
        honest_pause = self.tools.call('manage_monitor', {'action': 'incident_action', 'ref': short_ref, 'operation': 'pause'})
        self.assertEqual((honest_pause['applied'], honest_pause['error_code']), (False, 'readonly_companion_cannot_pause_process'))
        self.assertTrue(self.tools.call('manage_monitor', {'action': 'incident_action', 'ref': short_ref, 'op': 'snooze', 'hours': 4})['applied'])
        self.assertTrue(self.tools.call('manage_monitor', {'action': 'incident_action', 'ref': short_ref, 'op': 'wake'})['applied'])
        thresh = self.tools.call('manage_monitor', {'action': 'incident_action', 'ref': short_ref, 'op': 'set_threshold', 'stall_minutes': 90, 'min_valid_rate': 0.85})
        self.assertEqual((thresh['subscription']['stall_minutes'], thresh['subscription']['min_valid_rate']), (90.0, 0.85))

        bound = self.tools.call('manage_timeline', {
            'action': 'bind_chat', 'owner': 'evan',
            'chat_context': {'platform': 'feishu', 'entry_project': 'research-assistant', 'session_key': 'feishu:p2p:ou_evan_001'},
        })
        self.assertEqual((bound['bound'], len(bound['bound_topics'])), (True, 1))

        for idx in (1, 2):
            cd = self.root / f'evan_done_{idx}'
            cd.mkdir()
            (cd / 'metrics.json').write_text(json.dumps({'eval_f1': 0.80 + idx * 0.02}), encoding='utf-8')
            self.tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(cd), 'owner': 'evan', 'tags': ['distill-v2']})

        wb = monitoring.workbench_runs(self.store)
        self.assertEqual(wb['topics_triage'][0]['urgency_bucket'], 'attention')
        done_items = [it for it in wb['topics_triage'] if it['urgency_bucket'] == 'completed']
        self.assertEqual((len(done_items), done_items[0]['topic_group_key']), (2, 'evan::distill-v2'))

        bp, impls = _make_gated_loop()
        pub = self.store.publish(bp, impls)
        engine = Engine(self.store)
        self.addCleanup(engine.close)

        started = work.start_run(self.store, {
            'request_id': 'req-gate-seam', 'key': pub['key'], 'title': '软闸门闭环实验',
            'created_by': 'alice', 'pre_burn_gate': {'enabled': True, 'seconds': 900, 'why_pivoted': '扩充难负例'},
        })
        run_id, tl_id = started['run_id'], started['timeline_id']
        engine.timeline_runtime.tick(run_id)
        for f in list(engine.futures):
            f.result(timeout=10)

        http_call, srv_obj = _build_memory_http_caller(self.store, engine)
        self.addCleanup(srv_obj.socket.close)

        # Bidirectional unified topic HTTP read + observed gateway base + subscribe + incident + workbench + channels
        st1, by_tl = http_call('GET', f"/api/topics/{reg['timeline_id']}", headers={'Host': 'research-gateway.example.org', 'X-Forwarded-Proto': 'https'})
        st2, by_comp = http_call('GET', f"/api/topics/{reg['id']}")
        self.assertEqual((st1, st2, by_tl['timeline_id'], by_comp['timeline_id']), (200, 200, reg['timeline_id'], reg['timeline_id']))
        self.assertEqual(work.observed_web_base(self.store), 'https://research-gateway.example.org')
        self.assertEqual(http_call('POST', f"/api/topics/{reg['timeline_id']}/subscribe", {'route': 'feishu-p2p', 'preset': 'stop_loss'})[0], 200)
        self.assertIn('[ValueError]', http_call('POST', f"/api/companions/{reg['id']}/incident", {'op': 'inspect_logs'})[1]['root_cause'])
        self.assertGreaterEqual(len(http_call('GET', '/api/workbench')[1]['topics_triage']), 3)
        self.assertIn('outlets', http_call('GET', '/api/notification-channels')[1])

        # Soft gate pause -> does not auto-release while paused -> release_gate resumes & completes Run
        _, topic0 = http_call('GET', f'/api/topics/{tl_id}')
        gate0 = topic0['canonical_view']['up_next']['gate']
        self.assertEqual((gate0['paused'], gate0['can_pause'], gate0['can_release']), (False, True, True))
        self.assertEqual(http_call('POST', f'/api/runs/{run_id}/command', {'action': 'pause', 'ref': gate0['ref']})[0], 200)
        with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=self.store.get(run_id)['hook_firings'][0]['expires_at'] + 300):
            engine.timeline_runtime.tick(run_id)
        self.assertEqual((self.store.get(run_id)['status'], self.store.get(run_id)['hook_firings'][0]['status']), ('paused', 'held'))
        self.assertEqual(http_call('POST', f'/api/runs/{run_id}/command', {'action': 'release_gate', 'hook_firing': gate0['hook_firing']})[1]['result']['status'], 'running')
        for _ in range(2):
            engine.timeline_runtime.tick(run_id)
            for f in list(engine.futures):
                f.result(timeout=10)
        self.assertEqual(self.store.get(run_id)['status'], 'completed')

        # Remote HTTP 403 gate across all 5 mount/reroot routes when LOOP_COMPANION_ALLOWED_ROOTS is unset
        remote_ws = self.root / 'remote_guard_ws'
        remote_leaf = remote_ws / 'round_1'
        remote_leaf.mkdir(parents=True)
        (remote_leaf / 'metrics.json').write_text(json.dumps({'eval_f1': 0.81}), encoding='utf-8')
        r_reg = companion_watch.register_watch(self.store, {'path': str(remote_leaf), 'owner': 'alice'})['companion']

        remote_call, remote_srv = _build_memory_http_caller(self.store, engine, host='0.0.0.0')
        self.addCleanup(remote_srv.socket.close)
        with patch.dict(os.environ, {'LOOP_COMPANION_ALLOWED_ROOTS': ''}):
            for path, payload in (
                ('/api/companions', {'path': str(remote_ws)}),
                (f"/api/topics/{r_reg['timeline_id']}/reroot", {'new_path': str(remote_ws)}),
                (f"/api/companions/{r_reg['id']}/reroot", {'new_path': str(remote_ws)}),
                ('/api/tools', {'tool': 'manage_monitor', 'arguments': {'action': 'watch_dir', 'path': str(remote_ws)}}),
                ('/api/tools', {'tool': 'manage_monitor', 'arguments': {'action': 'reroot_dir', 'companion_id': r_reg['id'], 'new_path': str(remote_ws)}}),
            ):
                code, _ = remote_call('POST', path, payload, headers={'Host': 'team.example:8765'}, client_ip='10.12.34.56')
                self.assertEqual(code, 403, path)

        other_dir = self.root / 'other_team_dir'
        other_dir.mkdir()
        with patch.dict(os.environ, {'LOOP_COMPANION_ALLOWED_ROOTS': str(self.root)}):
            self.assertEqual(remote_call('POST', f"/api/topics/{r_reg['timeline_id']}/reroot", {'new_path': str(other_dir)}, headers={'Host': 'team.example:8765'}, client_ip='10.12.34.56')[0], 400)
            st_ok, ok_body = remote_call('POST', f"/api/topics/{r_reg['timeline_id']}/reroot", {'new_path': str(remote_ws)}, headers={'Host': 'team.example:8765'}, client_ip='10.12.34.56')
            self.assertEqual((st_ok, Path(ok_body['companion']['path']).resolve()), (200, remote_ws.resolve()))

    def test_delivery_unknown_circuit_breaker_and_dormant_exclusion_in_morning_digest(self):
        capture_dir = self.root / 'cc_sent'
        capture_dir.mkdir()
        cli = self.root / 'fake-cc'
        cli.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys\nfrom pathlib import Path\n'
            'mode = os.environ.get("FAKE_CC_MODE", "ok")\n'
            'if mode == "offline":\n    print("Error: cc-connect is not running (socket not found: /tmp/offline.sock)", file=sys.stderr); sys.exit(1)\n'
            'if mode == "eof":\n    print("Error: failed to connect: Post \\"http://unix/send\\": EOF", file=sys.stderr); sys.exit(1)\n'
            f'd = Path({str(capture_dir)!r})\n'
            '(d / f"{len(list(d.glob(\'*.json\'))):03d}.json").write_text(json.dumps({"body": sys.stdin.read()}), encoding="utf-8")\n',
            encoding='utf-8',
        )
        cli.chmod(0o700)
        toml = self.root / 'bridge.toml'
        toml.write_text(f'data_dir = {json.dumps(str(self.root / "cc-data"))}\n[[projects]]\nname = "research-bot"\n[[projects.platforms]]\ntype = "feishu"\n', encoding='utf-8')
        self.tools.call('notifications_config', {'action': 'configure_cc_connect', 'revision': 0, 'connection': {'executable': str(cli), 'config_path': str(toml)}})

        work.record_observed_web_base(self.store, 'https://workbench.example.org')
        alice_dm = communication_conversations.remember_owner_session(
            self.store, {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_seam'}, owner='alice',
        )
        t_0930 = datetime(2026, 12, 22, 9, 30, 10, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()

        batch_ws = self.root / 'batch_distill'
        s1, s2 = batch_ws / 'shard-01' / 'full-v1', batch_ws / 'shard-02' / 'full-v1'
        s1.mkdir(parents=True)
        s2.mkdir(parents=True)
        (s1 / 'manifest.json').write_text(json.dumps({'row_count': 1000, 'response_format_counts': {'valid': 676, 'fallback': 324}}), encoding='utf-8')
        os.utime(s1 / 'manifest.json', (t_0930 - 7200, t_0930 - 7200))
        (s2 / 'state.sqlite').write_bytes(b'running')
        os.utime(s2 / 'state.sqlite', (t_0930 - 3700, t_0930 - 3700))

        # Offline NotSent leaves notified_routes unlocked; EOF delivery_unknown locks notified_routes permanently
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            c1 = companion_watch.register_watch(self.store, {'path': str(batch_ws), 'title': '批量蒸馏推理', 'owner': 'alice', 'debounce_seconds': 0, 'now': t_0930 - 3700})['companion']
        with self.store.connection() as db:
            self.assertTrue(all(inc['notified_routes'] == [] for inc in work.get(db, 'companion', c1['id'])['active_incidents'].values()))

        with patch.dict(os.environ, {'FAKE_CC_MODE': 'eof'}):
            companion_watch.sync_watch(self.store, c1['id'], now=t_0930 - 3600, debounce_seconds=0)
        with self.store.connection() as db:
            raw_unk = work.get(db, 'companion', c1['id'])
        self.assertEqual(raw_unk['notifications'][-1]['status'], 'delivery_unknown')
        self.assertTrue(all(alice_dm['route'] in inc['notified_routes'] for inc in raw_unk['active_incidents'].values()))

        # Dormant old companion is excluded from 09:30 morning digest
        old_ws = self.root / 'dormant_old_ws'
        (old_ws / 'round_0').mkdir(parents=True)
        (old_ws / 'round_0' / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.91}), encoding='utf-8')
        os.utime(old_ws / 'round_0' / 'metrics.json', (t_0930 - 5 * 86400, t_0930 - 5 * 86400))
        c_dorm = companion_watch.register_watch(self.store, {'path': str(old_ws), 'title': '已休眠旧课题', 'owner': 'alice', 'now': t_0930 - 5 * 86400})['companion']
        companion_watch.companion_incident_action(self.store, {'companion_id': c_dorm['id'], 'op': 'dormant'})

        engine = Engine(self.store)
        self.addCleanup(engine.close)
        outcomes = work.dispatch_morning_digests(engine, now=t_0930, timezone_name='Asia/Shanghai')
        self.assertEqual((len(outcomes), outcomes[0]['status']), (1, 'sent'))
        sent = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(capture_dir.glob('*.json'))]
        self.assertIn('批量蒸馏推理', sent[-1]['body'])
        self.assertNotIn('已休眠旧课题', sent[-1]['body'])

    def test_shared_bot_outlets_http_notify_test_origin_route_and_native_autoresearch_spine(self):
        capture_dir = self.root / 'shared_bot_sent'
        capture_dir.mkdir()
        cli = self.root / 'fake-shared-cc'
        cli.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys\nfrom pathlib import Path\n'
            'if os.environ.get("FAKE_CC_MODE") == "offline":\n'
            '    print("Error: cc-connect is not running (socket not found: /tmp/down.sock)", file=sys.stderr); sys.exit(1)\n'
            f'd = Path({str(capture_dir)!r})\n'
            '(d / f"{len(list(d.glob(\'*.json\'))):03d}.json").write_text('
            'json.dumps({"argv": sys.argv[1:], "body": sys.stdin.read()}, ensure_ascii=False), encoding="utf-8")\n',
            encoding='utf-8',
        )
        cli.chmod(0o700)
        toml = self.root / 'shared_bridge.toml'
        toml.write_text(
            f'data_dir = {json.dumps(str(self.root / "cc-data"))}\n'
            '[[projects]]\nname = "research-bot"\n[[projects.platforms]]\ntype = "feishu"\n',
            encoding='utf-8',
        )
        self.tools.call('notifications_config', {
            'action': 'configure_cc_connect', 'revision': 0,
            'connection': {'executable': str(cli), 'config_path': str(toml)},
        })
        work.record_observed_web_base(self.store, 'https://research.team.example')

        engine = Engine(self.store)
        self.addCleanup(engine.close)
        http_call, srv_obj = _build_memory_http_caller(self.store, engine)
        self.addCleanup(srv_obj.socket.close)

        # 1. POST /api/notification-outlets creates shared-Bot user DM & group outlets
        st_out, out_body = http_call('POST', '/api/notification-outlets', {
            'label': '赵六 飞书私聊',
            'destination': 'ou_zhaoliu_88',
            'owner': 'zhaoliu',
        })
        self.assertEqual((st_out, out_body['ok'], out_body['outlet']['destination']), (200, True, 'feishu:ou_zhaoliu_88'))
        zl_route = out_body['outlet_id']
        self.assertEqual(out_body['outlets']['owner_defaults']['zhaoliu']['route'], zl_route)

        _, grp_body = http_call('POST', '/api/notification-outlets', {
            'label': 'AutoResearch 讨论群',
            'destination': 'oc_autoresearch_grp',
        })
        grp_route = grp_body['outlet_id']
        self.assertTrue(grp_body['outlet']['is_group'])

        # 2. Native Run initiated from Feishu preserves origin_route & origin_outlet_label even after switching outlets,
        #    and builds full multi-round mainline + falsified_hypotheses + latest_is_regressed!
        bp, impls = _make_gated_loop('autoresearch-native-loop')
        pub = self.store.publish(bp, impls)
        origin_ctx = {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_init_topic:root:om_init01'}
        started = work.start_run(self.store, {
            'request_id': 'req-native-ar',
            'key': pub['key'],
            'title': '原生多轮检索增强课题',
            'created_by': 'alice',
            'chat_context': origin_ctx,
            'pre_burn_gate': {'enabled': True, 'seconds': 900, 'why_pivoted': '验证难负例采样比例'},
        })
        run_id, tl_id = started['run_id'], started['timeline_id']
        engine.timeline_runtime.tick(run_id)
        for f in list(engine.futures):
            f.result(timeout=10)

        # Record 4 completed evaluation rounds (r0=0.750 baseline -> r1=0.812 promoted -> r2=0.865 champion -> r3=0.795 regressed)
        # plus an engineering fault task on the Run
        now_ts = time.time()
        rounds_data = [
            ('round_0_baseline', 0.750, {'lr': 2e-5, 'sampling': 'uniform'}, '/mnt/nas/vol/alice/ar/r0/ckpt', '初始基线'),
            ('round_1_hardneg', 0.812, {'lr': 2e-5, 'sampling': 'hard_negative'}, '/mnt/nas/vol/alice/ar/r1/ckpt', '引入难负例挖掘'),
            ('round_2_temp07', 0.865, {'lr': 1e-5, 'sampling': 'hard_negative', 'temp': 0.7}, '/mnt/nas/vol/alice/ar/r2/ckpt', '降温蒸馏提升精度'),
            ('round_3_high_lr_drop', 0.795, {'lr': 8e-4, 'sampling': 'hard_negative', 'temp': 0.7}, '/mnt/nas/vol/alice/ar/r3/ckpt', '激进大步长学习率'),
        ]
        with work.transaction(self.store) as db:
            for idx, (r_name, f1_val, params, ckpt, hyp) in enumerate(rounds_data, start=1):
                srow = {
                    'type': 'experiment_eval',
                    'id': r_name,
                    'revision': 1,
                    'value': {
                        'name': r_name,
                        'metrics': {'f1': f1_val},
                        'parameters': params,
                        'hypothesis': hyp,
                        'checkpoint_ref': ckpt,
                    },
                    'refs': [],
                    'run_id': run_id,
                    'task_id': None,
                    'execution_id': None,
                    'at': now_ts - (5 - idx) * 600,
                }
                db.execute(
                    'INSERT INTO work_state VALUES (?,?,?,?,?)',
                    (tl_id, 'experiment_eval', r_name, 1, json.dumps(srow, ensure_ascii=False)),
                )
            with self.store.edit(run_id, _db=db) as editable:
                editable['tasks']['r_fault'] = {
                    'id': 'r_fault',
                    'status': 'fault',
                    'revision': 1,
                    'attempts': 1,
                    'execution_id': 'exec-fault-1',
                    'origin': {'entry': False},
                    'spec': {'id': 'r_fault', 'node': 'train', 'ref': 'round_fault_oom', 'inputs': {}, 'outputs': {}, 'parameters': {'batch_size': 128}},
                }
                editable['executions'].append({
                    'id': 'exec-fault-1',
                    'task_id': 'r_fault',
                    'node': 'train',
                    'status': 'fault',
                    'attempt': 1,
                    'implementation': {'kind': 'command', 'command': ['true']},
                    'error': 'Traceback (most recent call last):\nRuntimeError: CUDA out of memory',
                    'started_at': now_ts - 120,
                    'completed_at': now_ts - 60,
                })

        st_tp, tp_payload = http_call('GET', f'/api/topics/{tl_id}')
        self.assertEqual(st_tp, 200)
        self.assertTrue(tp_payload['origin_route'].startswith('conversation:'))
        self.assertIn('research-bot', tp_payload['origin_outlet_label'])
        orig_route = tp_payload['origin_route']

        cv = tp_payload['canonical_view']
        ns = cv['north_star']
        self.assertEqual((ns['champion']['name'], ns['champion']['value'], ns['primary_copy_path']),
                         ('round_2_temp07', 0.865, '/mnt/nas/vol/alice/ar/r2/ckpt'))
        self.assertTrue(ns['latest_is_regressed'])
        self.assertEqual((ns['latest_completion']['name'], ns['latest_completion']['value']), ('round_3_high_lr_drop', 0.795))
        self.assertIn('round_3_high_lr_drop 掉点已归档', ns['summary_text'])

        spine = cv['spine']
        self.assertEqual(spine['primary_metric'], 'f1')
        self.assertEqual(
            [(m['name'], m['role']) for m in spine['mainline']],
            [
                ('round_0_baseline', 'baseline'),
                ('round_1_hardneg', 'promoted'),
                ('round_2_temp07', 'champion'),
                ('r1', 'in_flight'),
            ],
        )
        self.assertEqual([f['name'] for f in spine['falsified_hypotheses']], ['round_3_high_lr_drop'])
        self.assertIn('激进大步长学习率', spine['falsified_hypotheses'][0]['hypothesis'])
        self.assertEqual([e['name'] for e in spine['engineering_faults']], ['round_fault_oom'])
        self.assertTrue(any(s['name'] == 'f1' and len(s['points']) == 4 for s in spine['series']))

        # Switch native Run outlet away from origin_route -> origin_route MUST remain preserved!
        http_call('POST', f'/api/topics/{tl_id}/subscribe', {'route': grp_route, 'preset': 'core'})
        _, tp_after_switch = http_call('GET', f'/api/topics/{run_id}')
        self.assertEqual(tp_after_switch['subscription']['route'], grp_route)
        self.assertEqual(tp_after_switch['origin_route'], orig_route)
        self.assertIn('research-bot', tp_after_switch['origin_outlet_label'])

        # 3. Companion initiated with chat_context also preserves origin_route & supports one-click notify-test
        comp_dir = self.root / 'companion_origin_exp'
        comp_dir.mkdir()
        (comp_dir / 'metrics.json').write_text(json.dumps({'eval_f1': 0.88}), encoding='utf-8')
        comp_reg = companion_watch.register_watch(self.store, {
            'path': str(comp_dir),
            'title': '伴随连通测试课题',
            'owner': 'zhaoliu',
            'chat_context': {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_origin_dm'},
        })['companion']
        http_call('POST', f"/api/topics/{comp_reg['timeline_id']}/subscribe", {'route': ''})
        _, comp_topic = http_call('GET', f"/api/topics/{comp_reg['id']}")
        self.assertEqual(comp_topic['subscription']['route'], '')
        self.assertTrue(comp_topic['origin_route'].startswith('conversation:'))
        self.assertIn('zhaoliu', comp_topic['origin_outlet_label'])

        # Missing / workspace route -> HTTP 400 clear message
        st_err1, err_b1 = http_call('POST', f"/api/topics/{comp_reg['timeline_id']}/notify-test", {})
        st_err2, err_b2 = http_call('POST', f"/api/topics/{comp_reg['timeline_id']}/notify-test", {'route': 'workspace'})
        self.assertEqual((st_err1, st_err2), (400, 400))
        self.assertIn('请先选择或配置一个飞书通知出口', err_b1['error'])
        self.assertIn('请先选择或配置一个飞书通知出口', err_b2['error'])

        # Unsaved route in modal body -> immediate test delivery succeeds across timeline-*, run-*, and companions/<id>/notify-test!
        for f_p in capture_dir.glob('*.json'):
            f_p.unlink()
        st_t1, res_t1 = http_call('POST', f'/api/topics/{tl_id}/notify-test', {'route': zl_route, 'preset': 'core'})
        self.assertEqual((st_t1, res_t1['ok'], res_t1['delivered'], res_t1['route'], res_t1['outlet_label']),
                         (200, True, True, zl_route, '👤 赵六 飞书私聊'))
        st_t2, res_t2 = http_call('POST', f"/api/companions/{comp_reg['id']}/notify-test", {'route': zl_route})
        self.assertEqual((st_t2, res_t2['ok'], res_t2['delivered']), (200, True, True))
        sent_tests = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(capture_dir.glob('*.json'))]
        self.assertEqual(len(sent_tests), 2)
        test_lines = [ln for ln in sent_tests[0]['body'].splitlines() if ln.strip()]
        self.assertEqual(len(test_lines), 4)
        self.assertIn('🔔 [通知连通测试] 原生多轮检索增强课题 (@alice)', test_lines[0])
        self.assertIn('接收出口：👤 赵六 飞书私聊', test_lines[2])
        self.assertIn(f'https://research.team.example/#work/timelines/{tl_id}', test_lines[3])

        # Transport failure -> HTTP 200 with ok=False, delivered=False and concrete error message for modal display
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            st_fail, res_fail = http_call('POST', f'/api/topics/{run_id}/notify-test', {'route': zl_route})
        self.assertEqual((st_fail, res_fail['ok'], res_fail['delivered']), (200, False, False))
        self.assertTrue(bool(res_fail.get('error')))

    def test_inplace_resume_checkpoint_overrides_old_completed_root_state_and_stalls_on_timeout(self):
        exp = self.root / 'inplace_resume_sft'
        exp.mkdir()
        t0 = time.time() - 7200

        root_ts = exp / 'trainer_state.json'
        root_ts.write_text(json.dumps({
            'global_step': 100,
            'max_steps': 100,
            'log_history': [
                {'step': 50, 'loss': 1.42},
                {'step': 100, 'loss': 0.91},
            ],
        }), encoding='utf-8')
        ckpt100 = exp / 'checkpoint-100'
        ckpt100.mkdir()
        (ckpt100 / 'trainer_state.json').write_text(root_ts.read_text(encoding='utf-8'), encoding='utf-8')
        eval_fp = exp / 'eval_results.json'
        eval_fp.write_text(json.dumps({'eval_loss': 0.90}), encoding='utf-8')
        done_fp = exp / '_SUCCESS'
        done_fp.write_text('', encoding='utf-8')
        for p in (root_ts, ckpt100 / 'trainer_state.json', eval_fp, done_fp, ckpt100):
            os.utime(p, (t0, t0))

        reg = companion_watch.register_watch(self.store, {
            'path': str(exp),
            'title': '原地续训单实验',
            'stall_minutes': 30,
            'now': t0 + 30,
        })['companion']
        self.assertEqual(reg['overall_status'], 'completed')
        self.assertEqual(reg['snapshot']['rounds'][0]['status'], 'completed')

        # Resume training in-place to 400 steps: write checkpoint-200/trainer_state.json while root trainer_state.json stays at 100/100
        t1 = t0 + 3600
        ckpt200 = exp / 'checkpoint-200'
        ckpt200.mkdir()
        ckpt200_ts = ckpt200 / 'trainer_state.json'
        ckpt200_ts.write_text(json.dumps({
            'global_step': 200,
            'max_steps': 400,
            'log_history': [
                {'step': 50, 'loss': 1.42},
                {'step': 100, 'loss': 0.91},
                {'step': 200, 'loss': 0.64, 'train_steps_per_second': 2.0},
            ],
        }), encoding='utf-8')
        os.utime(ckpt200_ts, (t1, t1))
        os.utime(ckpt200, (t1, t1))

        resumed = companion_watch.sync_watch(self.store, reg['id'], now=t1 + 15)['companion']
        self.assertEqual(resumed['overall_status'], 'running')
        r0 = resumed['snapshot']['rounds'][0]
        self.assertEqual(r0['status'], 'running')
        self.assertEqual((r0['trainer_meta']['global_step'], r0['trainer_meta']['max_steps'], r0['trainer_meta']['completed']), (200, 400, False))
        self.assertEqual(len(resumed['vitals']), 1)
        self.assertEqual((resumed['vitals'][0]['progress']['step'], resumed['vitals'][0]['progress']['max_steps']), (200, 400))
        self.assertAlmostEqual(resumed['vitals'][0]['progress_pct'], 50.0, places=1)
        self.assertIn('200/400 步', resumed['vitals'][0]['progress_text'])

        # Timeout without new writes transitions resumed run to stalled (slow -> stopped past hard threshold)
        stalled = companion_watch.sync_watch(self.store, reg['id'], now=t1 + 2400)['companion']
        self.assertEqual(stalled['overall_status'], 'stalled')
        self.assertEqual(stalled['snapshot']['rounds'][0]['status'], 'stalled')
        self.assertEqual(stalled['vitals'][0]['five_state'], 'slow')
        self.assertEqual((stalled['vitals'][0]['progress']['step'], stalled['vitals'][0]['progress']['max_steps']), (200, 400))
        self.assertTrue(any(a.get('kind') == 'stalled' and '200/400' in a.get('message', '') for a in stalled['anomalies']))
        hard_stalled = companion_watch.sync_watch(self.store, reg['id'], now=t1 + 6000)['companion']
        self.assertEqual((hard_stalled['overall_status'], hard_stalled['vitals'][0]['five_state']), ('stalled', 'stopped'))

        # Multi-round workspace where a child round only writes checkpoint-*/trainer_state.json
        multi = self.root / 'multi_round_ckpt_only'
        (multi / 'round_1' / 'checkpoint-100').mkdir(parents=True)
        r1_ts = multi / 'round_1' / 'checkpoint-100' / 'trainer_state.json'
        r1_ts.write_text(json.dumps({'global_step': 100, 'max_steps': 100, 'log_history': [{'step': 100, 'loss': 0.5}]}), encoding='utf-8')
        os.utime(r1_ts, (t0, t0))
        (multi / 'round_2' / 'checkpoint-150').mkdir(parents=True)
        r2_ts = multi / 'round_2' / 'checkpoint-150' / 'trainer_state.json'
        r2_ts.write_text(json.dumps({'global_step': 150, 'max_steps': 300, 'log_history': [{'step': 150, 'loss': 0.7}]}), encoding='utf-8')
        os.utime(r2_ts, (t1, t1))
        multi_snap = companion_watch.inspect_directory(str(multi), stall_minutes=30, now=t1 + 10)
        by_round = {r['name']: r for r in multi_snap['rounds']}
        self.assertEqual((by_round['round_1']['status'], by_round['round_2']['status'], multi_snap['overall_status']), ('completed', 'running', 'running'))

    def test_compare_timelines_projects_external_companion_metrics_labels_and_champion_artifacts(self):
        exp_a = self.root / 'compare_companion_a'
        (exp_a / 'round_1').mkdir(parents=True)
        (exp_a / 'round_2').mkdir(parents=True)
        (exp_a / 'round_1' / 'metrics.json').write_text(json.dumps({'f1': 0.72, 'loss': 0.61}), encoding='utf-8')
        (exp_a / 'round_2' / 'metrics.json').write_text(json.dumps({'f1': 0.78, 'loss': 0.48}), encoding='utf-8')

        exp_b = self.root / 'compare_companion_b'
        for r_name, f1_val, ts_offset in (('round_1', 0.75, -1800), ('round_2', 0.82, -1200), ('round_3', 0.79, -600)):
            r_dir = exp_b / r_name
            r_dir.mkdir(parents=True)
            mf = r_dir / 'metrics.json'
            mf.write_text(json.dumps({'f1': f1_val}), encoding='utf-8')
            ts = time.time() + ts_offset
            os.utime(mf, (ts, ts))

        comp_a = companion_watch.register_watch(self.store, {'path': str(exp_a), 'title': '外部检索方案 A'})['companion']
        comp_b = companion_watch.register_watch(self.store, {'path': str(exp_b), 'title': '外部检索方案 B'})['companion']

        compared = timeline_compare.compare_timelines(self.store, timeline_ids=[comp_a['timeline_id'], comp_b['timeline_id']])
        self.assertIn('f1', compared['metric_keys'])
        by_tl = {item['timeline_id']: item for item in compared['timelines']}

        entry_a = by_tl[comp_a['timeline_id']]
        self.assertEqual(entry_a['loop_name'], '外部伴随')
        self.assertEqual(entry_a['metrics']['f1']['max']['value'], 0.78)
        self.assertEqual(entry_a['metrics']['f1']['max']['label'], 'round_2')
        self.assertEqual(entry_a['metrics']['f1']['points'], [[1.0, 0.72, 'round_1'], [2.0, 0.78, 'round_2']])
        self.assertEqual(len(entry_a['artifacts']), 1)
        self.assertEqual(Path(entry_a['artifacts'][0]['ref']).resolve(), (exp_a / 'round_2').resolve())

        entry_b = by_tl[comp_b['timeline_id']]
        self.assertEqual(entry_b['loop_name'], '外部伴随')
        self.assertEqual(entry_b['metrics']['f1']['max']['value'], 0.82)
        self.assertEqual(entry_b['metrics']['f1']['max']['label'], 'round_2')
        self.assertEqual((entry_b['metrics']['f1']['latest'], entry_b['metrics']['f1']['latest_label']), (0.79, 'round_3'))
        self.assertEqual(len(entry_b['artifacts']), 1)
        self.assertEqual(Path(entry_b['artifacts'][0]['ref']).resolve(), (exp_b / 'round_2').resolve())

        # Deleting watch cleans up companion observation_views projection
        companion_watch.delete_watch(self.store, comp_a['id'])
        with self.store.connection() as db:
            rem = db.execute('SELECT count(*) FROM observation_views WHERE run_id=?', (comp_a['id'],)).fetchone()[0]
        self.assertEqual(rem, 0)


if __name__ == '__main__':
    unittest.main()
