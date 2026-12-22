import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

# Ensure sandboxed test runs use a writable local identity directory
os.environ.setdefault('LOOP_ANYTHING_IDENTITY_DIR', os.path.join(tempfile.gettempdir(), 'loop-anything-test-identity'))

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import companion_watch, monitoring, timelines, work
from loop_anything.runtime.engine import Engine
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


class TopicObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.id_dir = self.root / 'identity'
        self.id_dir.mkdir()
        self._prev_id_env = os.environ.get('LOOP_ANYTHING_IDENTITY_DIR')
        os.environ['LOOP_ANYTHING_IDENTITY_DIR'] = str(self.id_dir)
        self.store = Store(self.root / 'platform.sqlite3')
        self.tools = PlatformTools(self.store)

    def tearDown(self):
        if self._prev_id_env is None:
            os.environ.pop('LOOP_ANYTHING_IDENTITY_DIR', None)
        else:
            os.environ['LOOP_ANYTHING_IDENTITY_DIR'] = self._prev_id_env
        self.tmp.cleanup()

    def test_single_leaf_self_healing_bounded_parent_sniffing_and_reroot(self):
        ws = self.root / 'vision_distill_workspace'
        ws.mkdir()
        (ws / 'README.md').write_text('# Vision Distillation Topic\nMulti-stage workspace.\n', encoding='utf-8')

        sft = ws / 'stage1_sft_base'
        sft.mkdir()
        (sft / 'results.json').write_text(json.dumps({'eval_f1': 0.79}), encoding='utf-8')

        kd1 = ws / 'stage2_kd_pilot'
        kd1.mkdir()
        (kd1 / 'metrics.json').write_text(json.dumps({'eval_f1': 0.82}), encoding='utf-8')

        leaf = ws / 'stage3_kd_active_leaf'
        leaf.mkdir()
        (leaf / 'run_train.sh').write_text('#!/usr/bin/env bash\npython3 train.py --lr 2e-5 --batch_size 32\n', encoding='utf-8')
        (leaf / 'trainer_state.json').write_text(json.dumps({
            'global_step': 400,
            'max_steps': 1000,
            'log_history': [
                {'step': 100, 'loss': 1.15},
                {'step': 400, 'loss': 0.68},
            ],
        }), encoding='utf-8')
        (leaf / 'train.log').write_text('Training started\n 40%|████      | 400/1000 [12:00<18:00, 1.80s/it]\n', encoding='utf-8')

        # Mount the single leaf directory directly: must self-heal into 1/1 task unit (never 0/0!)
        reg = companion_watch.register_watch(self.store, {'path': str(leaf), 'owner': 'alice'})['companion']
        tl_id = reg['timeline_id']
        self.assertTrue(reg['is_single_leaf'])
        self.assertEqual(reg['health']['counts']['total'], 1)
        self.assertEqual(reg['health']['counts']['running'], 1)
        self.assertEqual(len(reg['vitals']), 1)
        self.assertEqual(reg['vitals'][0]['five_state'], 'healthy')
        self.assertAlmostEqual(reg['vitals'][0]['progress_pct'], 40.0, places=1)

        # Bounded parent workspace sniffing must detect vision_distill_workspace with >=2 sibling experiments
        suggested = reg['suggested_parent_workspace']
        self.assertIsNotNone(suggested)
        self.assertEqual(Path(suggested['path']).resolve(), ws.resolve())
        self.assertGreaterEqual(suggested['sibling_count'], 2)

        # Public mount boundary check: never cross /, /Users, /home, /tmp, /mnt, /mnt/nas
        for pub in ('/', '/Users', '/home', '/tmp', '/mnt', '/mnt/nas'):
            self.assertTrue(companion_watch._is_public_mount_boundary(Path(pub)))

        # One-click reroot via manage_monitor(action='reroot_dir') switches to parent workspace keeping same Timeline
        rerooted = self.tools.call('manage_monitor', {
            'action': 'reroot_dir',
            'companion_id': reg['id'],
        })['companion']
        self.assertEqual(rerooted['timeline_id'], tl_id)
        self.assertEqual(Path(rerooted['path']).resolve(), ws.resolve())
        self.assertFalse(rerooted['is_single_leaf'])
        self.assertIsNone(rerooted['suggested_parent_workspace'])
        self.assertEqual(len(rerooted['snapshot']['rounds']), 3)

    def test_reverse_stack_bottom_root_cause_and_dual_log_dedup(self):
        ws = self.root / 'crash_diagnosis_ws'
        u1 = ws / 'round_1_missing_ckpt'
        u2 = ws / 'round_2_cuda_oom'
        u1.mkdir(parents=True)
        u2.mkdir(parents=True)

        traceback_body = (
            '2026-12-22 10:00:01 INFO Starting inference worker...\n'
            + '\n'.join(f'2026-12-22 10:00:{i:02d} INFO Loading shard metadata {i}' for i in range(2, 22))
            + '\nTraceback (most recent call last):\n'
            '  File "/opt/runner/load.py", line 42, in load_raw\n'
            '    open_weights(path)\n'
            'KeyError: "adapter_v1"\n\n'
            'During handling of the above exception, another exception occurred:\n\n'
            'Traceback (most recent call last):\n'
            '  File "/opt/runner/main.py", line 118, in <module>\n'
            '    model = build_model(cfg)\n'
            '  File "/opt/runner/model.py", line 89, in build_model\n'
            '    raise FileNotFoundError("Missing checkpoint: /data/models/teacher-7500/model.safetensors")\n'
            'FileNotFoundError: Missing checkpoint: /data/models/teacher-7500/model.safetensors\n'
        )
        # Dual logs in the same task unit written within milliseconds (e.g. infer.log + prediction.stdout.log)
        (u1 / 'infer.log').write_text(traceback_body, encoding='utf-8')
        (u1 / 'prediction.stdout.log').write_text(traceback_body, encoding='utf-8')
        (u1 / 'run_infer.sh').write_text('#!/usr/bin/env bash\npython3 main.py\n', encoding='utf-8')

        oom_log = (
            'Epoch 1/3\n'
            'Traceback (most recent call last):\n'
            '  File "/opt/runner/train.py", line 204, in step\n'
            '    loss.backward()\n'
            'torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.50 GiB (GPU 0; 79.2 GiB total)\n'
        )
        (u2 / 'train.log').write_text(oom_log, encoding='utf-8')
        (u2 / 'run_train.sh').write_text('#!/usr/bin/env bash\npython3 train.py --batch_size 64\n', encoding='utf-8')

        snap = companion_watch.inspect_directory(str(ws))
        serialized = json.dumps({
            'anomalies': [{k: v for k, v in a.items() if k != 'log_tail'} for a in snap['anomalies']],
            'vitals_causes': [v['root_cause'] for v in snap['vitals']],
        }, ensure_ascii=False)
        self.assertNotIn('Traceback (most recent call last)', serialized)

        u1_anoms = [a for a in snap['anomalies'] if a.get('unit') == 'round_1_missing_ckpt' and a.get('kind') == 'log_error']
        # Same-unit dual logs must deduplicate into 1 single anomaly entry!
        self.assertEqual(len(u1_anoms), 1)
        self.assertIn('[FileNotFoundError]', u1_anoms[0]['root_cause'])
        self.assertIn('Missing checkpoint', u1_anoms[0]['root_cause'])
        self.assertEqual(len(u1_anoms[0]['merged_files']), 2)
        self.assertTrue(15 <= len(u1_anoms[0]['log_tail']) <= 50)
        self.assertIn('run_infer.sh', u1_anoms[0]['rerun_hint'])

        u2_vital = next(v for v in snap['vitals'] if v['name'] == 'round_2_cuda_oom')
        self.assertIn('[CUDA OOM]', u2_vital['root_cause'])
        self.assertIn('2.50 GiB', u2_vital['root_cause'])
        self.assertTrue(u2_vital['rerun_hint'])

    def test_five_state_vitals_dynamic_scale_silent_degradation_67_6_pct_and_blast_radius(self):
        now = 1_800_100_000.0
        # 1. Silent quality degradation: 67.6% valid (< 80% default guardrail) on >= 1,000 rows
        deg_batch = self.root / 'silent_degraded_batch'
        s1 = deg_batch / 'shard-01-sample200k' / 'full-v1'
        s2 = deg_batch / 'shard-02-corpus-1m' / 'full-v1'
        s3 = deg_batch / 'shard-03-stalled' / 'full-v1'
        for p in (s1, s2, s3):
            p.mkdir(parents=True)

        (s1 / 'manifest.json').write_text(json.dumps({
            'row_count': 1000,
            'output': str(s1 / 'predictions.jsonl.gz'),
            'response_format_counts': {'valid_schema': 676, 'fallback_raw_text': 324},
        }), encoding='utf-8')

        # Shard 2: 1M scale running actively, quiet for 45m -> dynamic 1M threshold keeps it 'healthy' or 'slow' (NOT stopped!)
        sq2 = s2 / 'state.sqlite'
        sq2.write_bytes(b'active')
        os.utime(sq2, (now - 2700, now - 2700))

        # Shard 3: stopped for 6h38m (23,880s) -> must be 'stopped' with exact stopped_seconds & '6h38m', NEVER '疑似停滞'!
        sq3 = s3 / 'state.sqlite'
        sq3.write_bytes(b'dead')
        os.utime(sq3, (now - 23880, now - 23880))
        os.utime(s3, (now - 23880, now - 23880))

        snap = companion_watch.inspect_directory(str(deg_batch), stall_minutes=30, min_valid_rate=0.80, now=now)
        self.assertAlmostEqual(snap['valid_rate'], 0.676, places=3)
        self.assertFalse(snap['north_star']['guardrail']['ok'])
        self.assertIn('67.6%', snap['north_star']['summary_text'])

        vitals_by_unit = {v.get('unit_name') or v['name']: v for v in snap['vitals']}
        self.assertEqual(vitals_by_unit['shard-01-sample200k']['five_state'], 'degraded')
        self.assertIn(vitals_by_unit['shard-02-corpus-1m']['five_state'], ('healthy', 'slow'))
        self.assertEqual(vitals_by_unit['shard-03-stalled']['five_state'], 'stopped')
        self.assertGreaterEqual(vitals_by_unit['shard-03-stalled']['stopped_seconds'], 23800)
        self.assertIn('6h38m', vitals_by_unit['shard-03-stalled']['state_label'])
        self.assertNotIn('疑似停滞', vitals_by_unit['shard-03-stalled']['state_label'])

        # 2. NaN loss silent degradation
        nan_dir = self.root / 'nan_train_leaf'
        nan_dir.mkdir()
        (nan_dir / 'trainer_state.json').write_text(json.dumps({
            'global_step': 150,
            'max_steps': 500,
            'log_history': [
                {'step': 50, 'loss': 1.1},
                {'step': 100, 'loss': 0.9},
                {'step': 150, 'loss': 12.5},
            ],
        }), encoding='utf-8')
        (nan_dir / 'train.log').write_text('step=150 loss=nan grad_norm=nan\n', encoding='utf-8')
        nan_snap = companion_watch.inspect_directory(str(nan_dir), now=now)
        self.assertEqual(nan_snap['vitals'][0]['five_state'], 'degraded')

        # 3. Blast radius: stopped upstream batch blocking prepared downstream KD stage
        pipe_ws = self.root / 'blast_topic_ws'
        up_fail = pipe_ws / 'infer_teacher_upstream' / 'slice-01' / 'full-v1'
        up_fail.mkdir(parents=True)
        (up_fail / 'manifest.json').write_text(json.dumps({'status': 'failed', 'error': 'NCCL timeout'}), encoding='utf-8')
        down_prep = pipe_ws / 'kd_student_downstream'
        down_prep.mkdir(parents=True)
        (down_prep / 'README.md').write_text('# Student KD\n依赖 `../infer_teacher_upstream/slice-01/full-v1/out.gz`，尚未启动训练。\n', encoding='utf-8')
        (down_prep / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\npython3 kd.py\n', encoding='utf-8')

        pipe_snap = companion_watch.inspect_directory(str(pipe_ws), now=now)
        up_vital = next(v for v in pipe_snap['vitals'] if v['name'] == 'infer_teacher_upstream')
        self.assertGreaterEqual(up_vital['blast_radius']['blocked_downstream_count'], 1)
        self.assertIn('kd_student_downstream', up_vital['blast_radius']['downstream_names'])

    def test_north_star_champion_vs_regressed_latest_recipe_diff_spine_and_clean_projection(self):
        now = time.time()
        ws = self.root / 'research_evolution_ws'
        ws.mkdir()

        r0 = ws / 'round_0_baseline'
        r1 = ws / 'round_1_coverage'
        r2 = ws / 'round_2_high_temp_drop'
        r3 = ws / 'round_3_oom_fault'
        r4 = ws / 'round_4_next_prepared'
        for p in (r0, r1, r2, r3, r4):
            p.mkdir()

        (r0 / 'config.json').write_text(json.dumps({'learning_rate': 2e-5, 'sampling': 'uniform', 'temperature': 1.0, 'batch_size': 32}), encoding='utf-8')
        (r0 / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.780, 'output_path': '/data/exp/r0/ckpt'}), encoding='utf-8')
        os.utime(r0 / 'metrics.json', (now - 7200, now - 7200))

        (r1 / 'config.json').write_text(json.dumps({'learning_rate': 2e-5, 'sampling': 'coverage_first', 'temperature': 0.7, 'batch_size': 32}), encoding='utf-8')
        (r1 / 'metrics.json').write_text(json.dumps({'round': 1, 'parent_id': 'round_0_baseline', 'eval_f1': 0.808, 'output_path': '/data/exp/r1_best/ckpt'}), encoding='utf-8')
        os.utime(r1 / 'metrics.json', (now - 3600, now - 3600))

        # Latest completed round regressed below r1!
        (r2 / 'config.json').write_text(json.dumps({'learning_rate': 5e-4, 'sampling': 'coverage_first', 'temperature': 1.5, 'batch_size': 32}), encoding='utf-8')
        (r2 / 'metrics.json').write_text(json.dumps({'round': 2, 'parent_id': 'round_1_coverage', 'eval_f1': 0.762, 'output_path': '/data/exp/r2_regressed/ckpt'}), encoding='utf-8')
        os.utime(r2 / 'metrics.json', (now - 600, now - 600))

        # Round 3 crashed (engineering fault, NOT falsified hypothesis!)
        (r3 / 'action.json').write_text(json.dumps({'round': 3, 'parent_id': 'round_1_coverage'}), encoding='utf-8')
        (r3 / 'train.log').write_text('RuntimeError: CUDA out of memory. Tried to allocate 4.00 GiB\n', encoding='utf-8')

        # Round 4 prepared and idle > 2h
        (r4 / 'README.md').write_text('# Round 4\n已完成配置，尚未启动训练。\n', encoding='utf-8')
        sh4 = r4 / 'run_8gpu.sh'
        sh4.write_text('#!/usr/bin/env bash\npython3 train.py --lr 1e-5\n', encoding='utf-8')
        os.utime(sh4, (now - 9000, now - 9000))
        os.utime(r4 / 'README.md', (now - 9000, now - 9000))

        reg = companion_watch.register_watch(self.store, {'path': str(ws), 'owner': 'carol'})['companion']
        ns = reg['north_star']
        self.assertEqual(ns['mode'], 'research')
        self.assertEqual(ns['champion']['name'], 'round_1_coverage')
        self.assertAlmostEqual(ns['champion']['value'], 0.808, places=3)
        self.assertEqual(ns['champion']['output_path'], '/data/exp/r1_best/ckpt')
        self.assertTrue(ns['latest_is_regressed'])
        self.assertEqual(ns['latest_completion']['name'], 'round_2_high_temp_drop')
        # Primary copy path MUST point to Champion, never the regressed latest round!
        self.assertEqual(ns['primary_copy_path'], '/data/exp/r1_best/ckpt')

        # Whitelist recipe diff on champion
        rcp_joined = ' '.join(ns['champion']['recipe_diff'])
        self.assertIn('sampling=coverage_first', rcp_joined)
        self.assertIn('0.7', rcp_joined)

        # L3 Research Spine separates falsified hypotheses vs engineering faults
        spine = reg['spine']
        self.assertEqual(spine['kind'], 'research_spine')
        falsified_names = [x['name'] for x in spine['falsified_hypotheses']]
        fault_names = [x['name'] for x in spine['engineering_faults']]
        self.assertIn('round_2_high_temp_drop', falsified_names)
        self.assertNotIn('round_3_oom_fault', falsified_names)
        self.assertIn('round_3_oom_fault', fault_names)
        self.assertNotIn('round_2_high_temp_drop', fault_names)

        # Batch shards workspace produces throughput_funnel (zero fake hypotheses!)
        b_dir = self.root / 'funnel_batch'
        for idx in (1, 2):
            sd = b_dir / f'shard-{idx}' / 'full-v1'
            sd.mkdir(parents=True)
            (sd / 'manifest.json').write_text(json.dumps({'row_count': 500}), encoding='utf-8')
        b_snap = companion_watch.inspect_directory(str(b_dir))
        self.assertEqual(b_snap['spine']['kind'], 'throughput_funnel')

        # Shadow Timeline projection must carry companion_id & clean human text (never 'mode · ...')
        tl_list = self.tools.call('list_timelines', {})['timelines']
        tl_row = next(t for t in tl_list if t['id'] == reg['timeline_id'])
        self.assertEqual(tl_row['companion_id'], reg['id'])
        prog_txt = (tl_row.get('progress') or {}).get('text') or ''
        self.assertTrue(prog_txt)
        self.assertNotIn('mode ·', prog_txt)
        self.assertNotIn('overall_status ·', prog_txt)

    def test_four_layer_anti_bombardment_state_machine_and_lockscreen_cards(self):
        dm_outbox = _install_sink_channel(self.store, self.root, 'feishu-dm', 'Alice DM', is_group=False)
        t0 = 1_800_200_000.0

        # 1. Unsubscribed watch records open incidents with notified_routes=[] (never swallows fault keys!)
        ws = self.root / 'incident_machine_ws'
        s1 = ws / 'shard-1' / 'full-v1'
        s2 = ws / 'shard-2' / 'full-v1'
        s3 = ws / 'shard-3' / 'full-v1'
        s4 = ws / 'shard-4' / 'full-v1'
        for p in (s1, s2, s3, s4):
            p.mkdir(parents=True)

        # Shard 1: 67.6% valid (<80% bucket 1); Shard 2: crashed with FileNotFoundError
        (s1 / 'manifest.json').write_text(json.dumps({
            'row_count': 1000,
            'response_format_counts': {'valid': 676, 'fallback': 324},
        }), encoding='utf-8')
        (s2 / 'infer.log').write_text('Traceback (most recent call last):\nFileNotFoundError: Missing vocab.json\n', encoding='utf-8')
        for p in (s3, s4):
            sq = p / 'state.sqlite'
            sq.write_bytes(b'run')
            os.utime(sq, (t0 - 60, t0 - 60))

        reg = companion_watch.register_watch(self.store, {
            'path': str(ws),
            'title': 'Batch Teacher 1M',
            'owner': 'alice',
            'stall_minutes': 30,
            'debounce_seconds': 90,
            'now': t0,
        })['companion']
        self.assertFalse(reg['subscribed'])
        self.assertGreaterEqual(reg['open_incident_count'], 2)
        self.assertEqual(len(_read_outbox(dm_outbox)), 0)
        for inc in reg['active_incidents']:
            self.assertEqual(inc['status'], 'open')
            self.assertEqual(inc['notified_routes'], [])

        # Post-facto binding Feishu outlet immediately pushes 1 synthesized '未解卡点' snapshot card!
        sub_res = companion_watch.subscribe_unified_topic(self.store, reg['timeline_id'], {
            'route': 'feishu-dm',
            'preset': 'core',
            'morning_digest': True,
        })
        self.assertTrue(sub_res['subscription']['subscribed'])
        sent = _read_outbox(dm_outbox)
        self.assertEqual(len(sent), 1)
        card1 = sent[0]['message']
        card1_lines = [ln for ln in card1.splitlines() if ln.strip()]
        self.assertTrue(4 <= len(card1_lines) <= 5, f'Expected 4~5 lines, got {len(card1_lines)}: {card1}')
        self.assertIn(f"#work/timelines/{reg['timeline_id']}?focus=diagnosis", card1)
        self.assertNotIn('127.0.0.1', card1)
        self.assertIn('查日志', card1_lines[-1])
        self.assertIn('休眠', card1_lines[-1])
        self.assertIn('[ref:c-', card1_lines[-1])
        # Read-only companion MUST NEVER print '回暂停' or '回「暂停」'!
        self.assertNotIn('暂停', card1_lines[-1])

        # 2. Mid-batch shard completion (2/4) while existing faults stay unchanged -> 0 instant push, recorded into digest_events!
        (s3 / 'manifest.json').write_text(json.dumps({
            'row_count': 1000,
            'response_format_counts': {'valid': 680, 'fallback': 320},
        }), encoding='utf-8')
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 120)
        # Valid rate is ~67.8% (still bucket 1 <80%), mid-batch shard 3 completed (2/4) -> 0 new push!
        self.assertEqual(len(_read_outbox(dm_outbox)), 1)
        with self.store.connection() as db:
            raw_w = work.get(db, 'companion', reg['id'])
        self.assertTrue(any(e['kind'] == 'shard_done' for e in raw_w['digest_events']))

        # 3. Quality bucket escalation (<60% bucket 2) -> 1 escalation push!
        (s1 / 'manifest.json').write_text(json.dumps({
            'row_count': 1000,
            'response_format_counts': {'valid': 200, 'fallback': 800},
        }), encoding='utf-8')
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 240)
        self.assertEqual(len(_read_outbox(dm_outbox)), 2)

        # 4. Hysteresis deadband [80%, 85%): keep s2 crashed for now and raise valid_rate across s1,s3 to ~82% -> stays open, 0 recovery push!
        for p in (s1, s3):
            (p / 'manifest.json').write_text(json.dumps({
                'row_count': 1000,
                'response_format_counts': {'valid': 820, 'fallback': 180},
            }), encoding='utf-8')
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 1200, hysteresis_seconds=900)
        self.assertEqual(len(_read_outbox(dm_outbox)), 2)

        # Raise valid_rate to 92% (>=85%) while s4 continues active writing -> hold for 15m (900s) before emitting 1 paired '🟢 [故障已恢复]'!
        for p in (s1, s3):
            (p / 'manifest.json').write_text(json.dumps({
                'row_count': 1000,
                'response_format_counts': {'valid': 920, 'fallback': 80},
            }), encoding='utf-8')
        os.utime(s4 / 'state.sqlite', (t0 + 1950, t0 + 1950))
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 2000, hysteresis_seconds=900)
        self.assertEqual(len(_read_outbox(dm_outbox)), 2)  # timer just started
        os.utime(s4 / 'state.sqlite', (t0 + 2900, t0 + 2900))
        companion_watch.sync_watch(self.store, reg['id'], now=t0 + 2950, hysteresis_seconds=900)
        sent_after_rec = _read_outbox(dm_outbox)
        self.assertEqual(len(sent_after_rec), 3)
        self.assertIn('🟢 [故障已恢复]', sent_after_rec[-1]['message'])

        # 5. 90s cross-tick micro-batch debounce + 48h dead-dir auto-dormant & wake
        deb_dir = self.root / 'debounce_ws'
        d1 = deb_dir / 'exp_a'
        d2 = deb_dir / 'exp_b'
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)
        (d1 / 'trainer_state.json').write_text(json.dumps({'global_step': 50, 'max_steps': 200, 'log_history': [{'step': 50, 'loss': 0.9}]}), encoding='utf-8')
        os.utime(d1 / 'trainer_state.json', (t0, t0))
        deb_outbox = _install_sink_channel(self.store, self.root, 'bob-dm', 'Bob DM', is_group=False)
        deb_reg = companion_watch.register_watch(self.store, {
            'path': str(deb_dir), 'owner': 'bob', 'stall_minutes': 30, 'debounce_seconds': 90,
            'subscription': {'route': 'bob-dm', 'preset': 'core'}, 'now': t0,
        })['companion']
        self.assertEqual(len(_read_outbox(deb_outbox)), 0)

        # At t0 + 2400 (40m silent -> stalled), first tick sets pending_notify_after = now + 90 -> 0 push!
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2400, debounce_seconds=90)
        self.assertEqual(len(_read_outbox(deb_outbox)), 0)
        # 30s later exp_b crashes -> still inside 90s debounce window, 0 push at t0 + 2430!
        (d2 / 'train.log').write_text('RuntimeError: CUDA out of memory\n', encoding='utf-8')
        os.utime(d2 / 'train.log', (t0 + 2430, t0 + 2430))
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2430, debounce_seconds=90)
        self.assertEqual(len(_read_outbox(deb_outbox)), 0)
        # At t0 + 2500 (past 90s window for stall) -> BOTH stall + CUDA OOM merged into 1 single stop-loss card!
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2500, debounce_seconds=90)
        deb_sent = _read_outbox(deb_outbox)
        self.assertEqual(len(deb_sent), 1)
        self.assertIn('CUDA OOM', deb_sent[0]['message'])
        # At t0 + 2540 (past 90s window for CUDA OOM too) -> 0 duplicate push because it was already merged!
        companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2540, debounce_seconds=90)
        self.assertEqual(len(_read_outbox(deb_outbox)), 1)

        # 48h without writes -> auto-dormant; new file write -> auto-wake!
        s_dorm = companion_watch.sync_watch(self.store, deb_reg['id'], now=t0 + 2500 + 49 * 3600)['companion']
        self.assertTrue(s_dorm['dormant'])
        (d1 / 'trainer_state.json').write_text(json.dumps({'global_step': 120, 'max_steps': 200, 'log_history': [{'step': 120, 'loss': 0.5}]}), encoding='utf-8')
        new_mtime = t0 + 2500 + 49 * 3600 + 60
        os.utime(d1 / 'trainer_state.json', (new_mtime, new_mtime))
        s_wake = companion_watch.sync_watch(self.store, deb_reg['id'], now=new_mtime + 5)['companion']
        self.assertFalse(s_wake['dormant'])

        # 6. Same-outlet 10m >= 3 topics reporting stall -> folded into 1 cluster/storage jitter card!
        jit_outbox = _install_sink_channel(self.store, self.root, 'ops-dm', 'Ops DM', is_group=False)
        tj = 1_800_500_000.0
        j_ids = []
        for idx in range(1, 5):
            jd = self.root / f'jitter_topic_{idx}'
            jd.mkdir()
            ts_f = jd / 'trainer_state.json'
            ts_f.write_text(json.dumps({'global_step': 10, 'max_steps': 100, 'log_history': [{'step': 10, 'loss': 1.0}]}), encoding='utf-8')
            os.utime(ts_f, (tj - 3600, tj - 3600))
            jw = companion_watch.register_watch(self.store, {
                'path': str(jd), 'title': f'Topic-{idx}', 'stall_minutes': 30, 'debounce_seconds': 0,
                'subscription': {'route': 'ops-dm', 'preset': 'core'}, 'now': tj + idx * 10,
            })['companion']
            j_ids.append(jw['id'])
        jit_msgs = [m['message'] for m in _read_outbox(jit_outbox)]
        # Topics 1 & 2 emit individual cards; Topic 3 emits 1 folded cluster jitter card; Topic 4 is absorbed!
        self.assertEqual(len(jit_msgs), 3)
        self.assertIn('集群/存储抖动', jit_msgs[2])

        # 7. P1 Champion vs Regressed Ablation: regressed ablation -> 0 push; new champion -> 1 push!
        ch_outbox = _install_sink_channel(self.store, self.root, 'research-dm', 'Research DM', is_group=False)
        r_ws = self.root / 'p1_champion_ws'
        (r_ws / 'round_0').mkdir(parents=True)
        (r_ws / 'round_0' / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.80}), encoding='utf-8')
        ch_reg = companion_watch.register_watch(self.store, {
            'path': str(r_ws), 'owner': 'dana', 'debounce_seconds': 0,
            'subscription': {'route': 'research-dm', 'preset': 'core'}, 'now': tj,
        })['companion']
        self.assertEqual(len(_read_outbox(ch_outbox)), 0)

        # Add regressed round_1 (0.75 < 0.80) -> 0 push!
        (r_ws / 'round_1_drop').mkdir()
        (r_ws / 'round_1_drop' / 'metrics.json').write_text(json.dumps({'round': 1, 'eval_f1': 0.75}), encoding='utf-8')
        companion_watch.sync_watch(self.store, ch_reg['id'], now=tj + 100)
        self.assertEqual(len(_read_outbox(ch_outbox)), 0)

        # Add new champion round_2 (0.86 > 0.80) -> 1 '🏆 [新擂主' push!
        (r_ws / 'round_2_best').mkdir()
        (r_ws / 'round_2_best' / 'metrics.json').write_text(json.dumps({'round': 2, 'eval_f1': 0.86, 'output_path': '/data/r2/ckpt'}), encoding='utf-8')
        companion_watch.sync_watch(self.store, ch_reg['id'], now=tj + 200)
        ch_msgs = _read_outbox(ch_outbox)
        self.assertEqual(len(ch_msgs), 1)
        self.assertIn('🏆 [新擂主', ch_msgs[0]['message'])

    def test_three_command_loop_tools_unified_topic_http_endpoints_and_workbench_triage(self):
        outbox = _install_sink_channel(self.store, self.root, 'feishu-p2p', 'Feishu P2P', is_group=False)

        # Create an unsubscribed broken watch owned by 'evan'
        broken_dir = self.root / 'evan_broken_exp'
        broken_dir.mkdir()
        (broken_dir / 'run_train.sh').write_text('#!/usr/bin/env bash\npython3 train.py\n', encoding='utf-8')
        (broken_dir / 'train.log').write_text(
            'Starting...\nTraceback (most recent call last):\n  File "train.py", line 12, in <module>\n'
            'ValueError: Invalid tokenizer vocab size 0\n',
            encoding='utf-8',
        )
        reg = self.tools.call('manage_monitor', {
            'action': 'watch_dir',
            'path': str(broken_dir),
            'owner': 'evan',
            'tags': ['distill-v2'],
        })['companion']
        short_ref = 'c-' + reg['id'].removeprefix('companion-')[:8]

        # 1) Feishu 3-command loop: inspect_logs, honest pause guard, snooze, set_threshold
        insp = self.tools.call('manage_monitor', {
            'action': 'incident_action',
            'ref': short_ref,
            'op': 'inspect_logs',
        })
        self.assertTrue(insp['applied'])
        self.assertIn('[ValueError]', insp['root_cause'])
        self.assertLessEqual(len(insp['log_tail']), 50)
        self.assertIn('run_train.sh', insp['rerun_hint'])

        honest_pause = self.tools.call('manage_monitor', {
            'action': 'incident_action',
            'ref': short_ref,
            'operation': 'pause',
        })
        self.assertFalse(honest_pause['applied'])
        self.assertFalse(honest_pause['paused'])
        self.assertTrue(honest_pause['read_only'])
        self.assertEqual(honest_pause['error_code'], 'readonly_companion_cannot_pause_process')

        snoozed = self.tools.call('manage_monitor', {
            'action': 'incident_action',
            'ref': short_ref,
            'op': 'snooze',
            'hours': 4,
        })
        self.assertTrue(snoozed['applied'])
        self.assertTrue(snoozed['affected_incidents'])

        woke = self.tools.call('manage_monitor', {
            'action': 'incident_action',
            'ref': short_ref,
            'op': 'wake',
        })
        self.assertTrue(woke['applied'])

        thresh = self.tools.call('manage_monitor', {
            'action': 'incident_action',
            'ref': short_ref,
            'op': 'set_threshold',
            'stall_minutes': 90,
            'min_valid_rate': 0.85,
        })
        self.assertEqual(thresh['subscription']['stall_minutes'], 90.0)
        self.assertAlmostEqual(thresh['subscription']['min_valid_rate'], 0.85)

        # 2) manage_timeline(action='bind_chat') remembers owner Feishu session
        bound = self.tools.call('manage_timeline', {
            'action': 'bind_chat',
            'owner': 'evan',
            'chat_context': {
                'platform': 'feishu',
                'entry_project': 'research-assistant',
                'session_key': 'feishu:p2p:ou_evan_001',
            },
        })
        self.assertTrue(bound['bound'])
        self.assertTrue(bound['route'].startswith('conversation:'))
        self.assertEqual(len(bound['bound_topics']), 1)

        # Also add two completed watches for the same owner + primary tag to verify workbench group keys
        for idx in (1, 2):
            cd = self.root / f'evan_done_{idx}'
            cd.mkdir()
            (cd / 'metrics.json').write_text(json.dumps({'eval_f1': 0.80 + idx * 0.02}), encoding='utf-8')
            self.tools.call('manage_monitor', {
                'action': 'watch_dir',
                'path': str(cd),
                'owner': 'evan',
                'tags': ['distill-v2'],
                'subscription': {'route': 'feishu-p2p', 'preset': 'core'},
            })

        wb = monitoring.workbench_runs(self.store)
        self.assertIn('topics_triage', wb)
        buckets = [it['urgency_bucket'] for it in wb['topics_triage']]
        self.assertEqual(buckets[0], 'attention')
        self.assertIn('[ValueError]', wb['topics_triage'][0]['top_anomaly'])
        done_items = [it for it in wb['topics_triage'] if it['urgency_bucket'] == 'completed']
        self.assertEqual(len(done_items), 2)
        self.assertEqual(done_items[0]['topic_group_key'], 'evan::distill-v2')

        # 3) Native Run soft gate release + parameter tweak via control_run
        bp = {
            'id': 'gate-loop',
            'name': 'Gate Loop',
            'version': '1',
            'handbook': {'instructions': 'Run gated GPU training.'},
            'entry': 'train',
            'seed': {
                'id': 'r1',
                'node': 'train',
                'round': 'r1',
                'inputs': {},
                'parameters': {'lr': 2e-4},
                'outputs': {'metrics': {'id': 'train.metrics'}},
            },
            'records': {
                'train.metrics': {
                    'type': 'object',
                    'properties': {'score': {'type': 'number'}},
                    'required': ['score'],
                },
            },
            'nodes': {
                'train': {
                    'label': 'Train GPU',
                    'instructions': 'Run GPU training step.',
                    'inputs': {},
                    'outputs': {'metrics': {'record_type': 'train.metrics'}},
                    'parameter_schema': {'type': 'object', 'properties': {'lr': {'type': 'number'}}},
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
                        'command': [sys.executable, '-c', 'import json; print(json.dumps({"outputs": {"metrics": {"score": 0.91}}}))'],
                    },
                },
            },
        }
        pub = self.store.publish(bp, impls)
        engine = Engine(self.store)
        try:
            started = work.start_run(self.store, {
                'request_id': 'req-gate-1',
                'key': pub['key'],
                'title': 'Managed Gate Run',
                'created_by': 'evan',
                'pre_burn_gate': {'enabled': True, 'seconds': 900, 'why_pivoted': 'Scale batch', 'gpu_label': '8xH100'},
            })
            run_id = started['run_id']
            engine.timeline_runtime.tick(run_id)
            for f in list(engine.futures):
                f.result(timeout=10)

            topic_native = companion_watch.read_unified_topic(self.store, started['timeline_id'], engine=engine)
            self.assertEqual(topic_native['topic_kind'], 'native_run')
            self.assertIsNotNone(topic_native['canonical_view']['up_next'])
            gate_info = topic_native['canonical_view']['up_next']['gate']
            self.assertTrue(gate_info['can_release'])

            # Tweak lr parameter and release gate via control_run without operator token!
            self.tools.call('control_run', {
                'action': 'release_gate',
                'ref': gate_info['ref'],
                'parameters': {'lr': 5e-5},
            })
            after_run = self.store.get(run_id)
            t_doc = next(iter(after_run['tasks'].values()))
            self.assertEqual(t_doc['spec']['parameters']['lr'], 5e-5)
            self.assertEqual(after_run['hook_firings'][-1]['status'], 'released')

            # 4) HTTP Server endpoints: exercise real server.py Handler over in-memory HTTP/1.1 streams (zero TCP bind required)
            from loop_anything.interfaces import server as server_mod
            from loop_anything.runtime import service_host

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

            with patch.object(server_mod.TCPServer, 'server_bind', _fake_bind), \
                 patch.object(server_mod.ThreadingHTTPServer, 'server_activate', lambda self: None), \
                 patch.object(server_mod.ThreadingHTTPServer, 'server_close', lambda self: None), \
                 patch.object(server_mod.ThreadingHTTPServer, 'serve_forever', side_effect=_StopServe), \
                 patch.object(service_host, 'ServiceHost', _DummyHost), \
                 patch('builtins.print'):
                try:
                    server_mod.serve(self.store, engine, 8765, host='127.0.0.1')
                except _StopServe:
                    pass

            handler_cls = captured['handler_cls']
            srv_obj = captured['server']

            class _MemorySocket:
                def __init__(self, raw_bytes):
                    self._r = io.BytesIO(raw_bytes)
                    self._w = io.BytesIO()

                def makefile(self, mode, *_a, **_kw):
                    return self._r if 'r' in mode else self._w

                def sendall(self, data):
                    self._w.write(data)

                def close(self):
                    pass

            def _http_call(method, path, body=None, headers=None):
                hdrs = {'Host': '127.0.0.1:8765', **(headers or {})}
                raw_body = b''
                if body is not None:
                    raw_body = json.dumps(body, ensure_ascii=False).encode('utf-8')
                    hdrs.setdefault('Content-Type', 'application/json')
                    hdrs['Content-Length'] = str(len(raw_body))
                head_str = f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in hdrs.items()) + '\r\n'
                sock = _MemorySocket(head_str.encode('utf-8') + raw_body)
                handler_cls(sock, ('127.0.0.1', 51234), srv_obj)
                resp_raw = sock._w.getvalue()
                head_bytes, _, payload_bytes = resp_raw.partition(b'\r\n\r\n')
                status_code = int(head_bytes.splitlines()[0].split()[1])
                return status_code, json.loads(payload_bytes.decode('utf-8'))

            # Send request with non-local gateway Host + X-Forwarded-Proto: https -> persists observed_web_base!
            st1, payload_by_tl = _http_call(
                'GET',
                f"/api/topics/{reg['timeline_id']}",
                headers={'Host': 'research-gateway.example.org', 'X-Forwarded-Proto': 'https'},
            )
            st2, payload_by_comp = _http_call('GET', f"/api/topics/{reg['id']}")
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)
            self.assertEqual(payload_by_tl['timeline_id'], reg['timeline_id'])
            self.assertEqual(payload_by_comp['timeline_id'], reg['timeline_id'])
            self.assertEqual(payload_by_tl['companion_id'], reg['id'])
            self.assertIsInstance(payload_by_tl['canonical_view']['vitals'], list)
            self.assertEqual(work.observed_web_base(self.store), 'https://research-gateway.example.org')

            # POST /api/topics/<timeline_id>/subscribe
            st_sub, sub_http = _http_call(
                'POST',
                f"/api/topics/{reg['timeline_id']}/subscribe",
                body={'route': 'feishu-p2p', 'preset': 'stop_loss', 'morning_digest': True},
            )
            self.assertEqual(st_sub, 200)
            self.assertEqual(sub_http['subscription']['route'], 'feishu-p2p')
            self.assertEqual(sub_http['subscription']['preset'], 'stop_loss')

            # POST /api/companions/<companion_id>/incident
            st_inc, inc_http = _http_call(
                'POST',
                f"/api/companions/{reg['id']}/incident",
                body={'op': 'inspect_logs'},
            )
            self.assertEqual(st_inc, 200)
            self.assertIn('[ValueError]', inc_http['root_cause'])

            # GET /api/workbench & GET /api/notification-channels
            st_wb, wb_http = _http_call('GET', '/api/workbench')
            self.assertEqual(st_wb, 200)
            self.assertTrue(len(wb_http['topics_triage']) >= 3)
            st_ch, ch_http = _http_call('GET', '/api/notification-channels')
            self.assertEqual(st_ch, 200)
            self.assertIn('outlets', ch_http)
            self.assertIn('owner_defaults', ch_http)

            # POST /api/runs/<run_id>/command with release_gate (no hook_firing required) & pause
            started2 = work.start_run(self.store, {
                'request_id': 'req-gate-http-2',
                'key': pub['key'],
                'title': 'HTTP Gate Run',
                'created_by': 'evan',
                'pre_burn_gate': {'enabled': True, 'seconds': 900},
            })
            r2_id = started2['run_id']
            engine.timeline_runtime.tick(r2_id)
            st_cmd, cmd_http = _http_call('POST', f'/api/runs/{r2_id}/command', body={'action': 'release_gate'})
            self.assertEqual(st_cmd, 200)
            self.assertEqual(self.store.get(r2_id)['hook_firings'][-1]['status'], 'released')

            # POST /api/companions/<id>/reroot over HTTP
            parent_ws = self.root / 'http_reroot_parent'
            (parent_ws / 'sib_1').mkdir(parents=True)
            (parent_ws / 'sib_1' / 'metrics.json').write_text(json.dumps({'eval_f1': 0.81}), encoding='utf-8')
            leaf_http = parent_ws / 'sib_2_leaf'
            leaf_http.mkdir(parents=True)
            (leaf_http / 'metrics.json').write_text(json.dumps({'eval_f1': 0.84}), encoding='utf-8')
            leaf_w = companion_watch.register_watch(self.store, {'path': str(leaf_http), 'owner': 'evan'})['companion']
            st_rr, rr_http = _http_call('POST', f"/api/companions/{leaf_w['id']}/reroot", body={})
            self.assertEqual(st_rr, 200)
            self.assertEqual(Path(rr_http['companion']['path']).resolve(), parent_ws.resolve())
            self.assertEqual(rr_http['topic']['timeline_id'], leaf_w['timeline_id'])
        finally:
            engine.close()

    def test_avalanche_icebreaker_hourly_rate_limit_and_prepared_idle_p1(self):
        outbox = _install_sink_channel(self.store, self.root, 'ava-dm', 'Avalanche DM', is_group=False)
        t0 = 1_800_800_000.0

        # 1. Batch of 4 shards: 1/4 stalled (25%, bucket=1) -> 1 push; 2/4 stalled (50% avalanche ice-breaker, bucket=2) -> 1 immediate push;
        # 3/4 stalled (75%, still bucket=2 within 6h cooldown) -> 0 push!
        b_ws = self.root / 'avalanche_batch'
        shards = []
        for idx in range(1, 5):
            sd = b_ws / f'shard-{idx}' / 'full-v1'
            sd.mkdir(parents=True)
            sq = sd / 'state.sqlite'
            sq.write_bytes(b'live')
            os.utime(sq, (t0 - 60, t0 - 60))
            shards.append(sd)
        # Stall shard-1 at registration
        os.utime(shards[0] / 'state.sqlite', (t0 - 3600, t0 - 3600))
        os.utime(shards[0], (t0 - 3600, t0 - 3600))

        reg = companion_watch.register_watch(self.store, {
            'path': str(b_ws), 'title': 'Shard Avalanche', 'owner': 'frank',
            'stall_minutes': 30, 'debounce_seconds': 0,
            'subscription': {'route': 'ava-dm', 'preset': 'core'}, 'now': t0,
        })['companion']
        self.assertEqual(len(_read_outbox(outbox)), 1)  # 1/4 stalled (bucket 1)

        # 5 minutes later, shard-2 also stalls -> 2/4 = 50% crosses avalanche ice-breaker (bucket 2) -> immediate push!
        t1 = t0 + 300
        os.utime(shards[1] / 'state.sqlite', (t1 - 3600, t1 - 3600))
        os.utime(shards[1], (t1 - 3600, t1 - 3600))
        for alive_sd in shards[2:]:
            os.utime(alive_sd / 'state.sqlite', (t1 - 30, t1 - 30))
        companion_watch.sync_watch(self.store, reg['id'], now=t1, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(outbox)), 2)

        # 5 minutes later, shard-3 also stalls -> 3/4 = 75% (still bucket 2 within 6h cooldown) -> 0 push!
        t2 = t1 + 300
        os.utime(shards[2] / 'state.sqlite', (t2 - 3600, t2 - 3600))
        os.utime(shards[2], (t2 - 3600, t2 - 3600))
        os.utime(shards[3] / 'state.sqlite', (t2 - 30, t2 - 30))
        companion_watch.sync_watch(self.store, reg['id'], now=t2, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(outbox)), 2)

        # 2. Prepared idle > 2h single P1 reminder + per-topic <= 3 msgs/hour rate limit
        rl_outbox = _install_sink_channel(self.store, self.root, 'rl-dm', 'RateLimit DM', is_group=False)
        p_ws = self.root / 'prepared_and_ratelimit_ws'
        (p_ws / 'stage1_base').mkdir(parents=True)
        (p_ws / 'stage1_base' / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.70}), encoding='utf-8')
        prep_d = p_ws / 'stage2_prepared'
        prep_d.mkdir(parents=True)
        (prep_d / 'README.md').write_text('# Stage 2\n尚未启动训练。\n', encoding='utf-8')
        (prep_d / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\npython3 train.py\n', encoding='utf-8')
        os.utime(prep_d / 'README.md', (t0 - 8000, t0 - 8000))
        os.utime(prep_d / 'run_8gpu.sh', (t0 - 8000, t0 - 8000))

        p_reg = companion_watch.register_watch(self.store, {
            'path': str(p_ws), 'title': 'RateLimit Topic', 'owner': 'grace',
            'debounce_seconds': 0, 'subscription': {'route': 'rl-dm', 'preset': 'core'}, 'now': t0,
        })['companion']
        # Msg #1 in this hour: prepared_idle > 2h reminder!
        self.assertEqual(len(_read_outbox(rl_outbox)), 1)
        self.assertIn('⏳ [待上卡', _read_outbox(rl_outbox)[0]['message'])

        # Subsequent sync without change must NOT re-send prepared_idle reminder!
        companion_watch.sync_watch(self.store, p_reg['id'], now=t0 + 60, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(rl_outbox)), 1)

        # Trigger 3 consecutive new champions within the same hour -> hourly cap (<= 3 msgs/h) stops at 3 total!
        for r_idx, score in ((1, 0.75), (2, 0.80), (3, 0.85)):
            rd = p_ws / f'round_{r_idx}_champ'
            rd.mkdir()
            (rd / 'metrics.json').write_text(json.dumps({'round': r_idx, 'eval_f1': score}), encoding='utf-8')
            companion_watch.sync_watch(self.store, p_reg['id'], now=t0 + 120 * r_idx, debounce_seconds=0)
        self.assertEqual(len(_read_outbox(rl_outbox)), 3)

    def test_reroot_parent_boundary_and_public_mount_validation_guards(self):
        from loop_anything.runtime.model import Invalid

        # 1. _validate_watch_path rejects public mount boundaries even if LOOP_COMPANION_ALLOWED_ROOTS matches!
        with patch.dict(os.environ, {'LOOP_COMPANION_ALLOWED_ROOTS': '/mnt/nas:/tmp'}):
            for bad_root in ('/', '/Users', '/home', '/tmp', '/mnt', '/mnt/nas', '/mnt/nas/team_bucket', str(self.root)):
                with self.assertRaises(Invalid):
                    companion_watch._validate_watch_path(bad_root)

        # 2. reroot_watch strictly enforces 1..2 parent levels (rejects sibling, child, same path, >2 levels, and public root)
        alice_root = self.root / 'nas_bucket' / 'alice' / 'proj_alpha'
        ws = alice_root / 'workspace_v1'
        nested = ws / '1m_wrapper'
        leaf = nested / 'round_1_leaf'
        leaf.mkdir(parents=True)
        (leaf / 'metrics.json').write_text(json.dumps({'eval_f1': 0.82}), encoding='utf-8')
        child_dir = leaf / 'checkpoints'
        child_dir.mkdir()

        bob_ws = self.root / 'nas_bucket' / 'bob' / 'other_workspace'
        bob_ws.mkdir(parents=True)
        (bob_ws / 'metrics.json').write_text(json.dumps({'eval_f1': 0.99}), encoding='utf-8')

        reg = companion_watch.register_watch(self.store, {'path': str(leaf), 'owner': 'alice'})['companion']
        self.assertNotIn('notify', reg)

        # Reject sibling / other user's directory
        with self.assertRaises(Invalid):
            companion_watch.reroot_watch(self.store, reg['id'], new_path=str(bob_ws))
        # Reject child directory
        with self.assertRaises(Invalid):
            companion_watch.reroot_watch(self.store, reg['id'], new_path=str(child_dir))
        # Reject identical path (0 parent levels)
        with self.assertRaises(Invalid):
            companion_watch.reroot_watch(self.store, reg['id'], new_path=str(leaf))
        # Reject >2 ancestor levels (3 levels up: alice_root, 4 levels up: nas_bucket)
        with self.assertRaises(Invalid):
            companion_watch.reroot_watch(self.store, reg['id'], new_path=str(alice_root))
        with self.assertRaises(Invalid):
            companion_watch.reroot_watch(self.store, reg['id'], new_path=str(self.root / 'nas_bucket'))

        # Allow 2 levels up (leaf -> nested -> ws)
        rerooted = companion_watch.reroot_watch(self.store, reg['id'], new_path=str(ws))['companion']
        self.assertEqual(Path(rerooted['path']).resolve(), ws.resolve())


if __name__ == '__main__':
    unittest.main()
