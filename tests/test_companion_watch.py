import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import companion_watch, timeline_compare
from loop_anything.runtime.store import Store


class CompanionWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        self._env.start()
        self.store = Store(self.root / 'platform.sqlite3')

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def test_batch_shards_adaptive_inspection_timeline_projection_and_notifications(self):
        exp = self.root / 'batch_infer'
        s1_sm1 = exp / 'shard-01' / 'smoke-v1'
        s1_sm2 = exp / 'shard-01' / 'smoke-v2'
        s1_full = exp / 'shard-01' / 'full-v1'
        for d in (s1_sm1, s1_sm2, s1_full):
            d.mkdir(parents=True)
        (s1_sm1 / 'manifest.json').write_text(json.dumps({'row_count': 0}), encoding='utf-8')
        (s1_sm2 / 'manifest.json').write_text(json.dumps({'row_count': 16, 'infer_error_distribution': {'none': 16}}), encoding='utf-8')
        (s1_full / 'manifest.json').write_text(json.dumps({
            'input': '/mnt/nas/team-vol/alice/proj_a/exp_1/shard-01/in.gz',
            'output': '/mnt/nas/team-vol/alice/proj_a/exp_1/shard-01/predictions.schema-v2.jsonl.gz',
            'row_count': 1000,
            'response_format_counts': {'valid': 650, 'fallback_fmt': 350},
            'infer_error_distribution': {'none': 999, 'truncated': 1},
        }), encoding='utf-8')

        # Shard 2: smoke-v1 done, full-v1 stalled (old mtime on state.sqlite)
        s2_sm = exp / 'shard-02' / 'smoke-v1'
        s2_full = exp / 'shard-02' / 'full-v1'
        s2_sm.mkdir(parents=True)
        s2_full.mkdir(parents=True)
        (s2_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        sq = s2_full / 'state.sqlite'
        sq.write_bytes(b'')
        old_ts = time.time() - 7200
        os.utime(sq, (old_ts, old_ts))
        os.utime(s2_full, (old_ts, old_ts))

        outbox_file = self.root / 'sent_notices.jsonl'
        sender_script = self.root / 'notify_sink.py'
        sender_script.write_text(
            'import json, pathlib, sys\n'
            f'p = pathlib.Path({str(outbox_file)!r})\n'
            'payload = json.loads(sys.stdin.read())\n'
            'with p.open("a", encoding="utf-8") as fh: fh.write(json.dumps(payload, ensure_ascii=False) + "\\n")\n'
            'print(json.dumps({"delivered": True, "channel": "test"}))\n',
            encoding='utf-8',
        )
        self.store.notification_channels({
            'team-bot': {'label': 'Team Bot', 'command': [sys.executable, str(sender_script)]},
        })

        preview = companion_watch.register_watch(self.store, {'path': str(exp), 'preview_only': True})['preview']
        self.assertEqual(preview['mode'], 'batch_shards')
        self.assertEqual(preview['inferred_owner'], 'alice')
        self.assertEqual(preview['stage_summary']['smoke']['completed'], 2)
        self.assertEqual(preview['stage_summary']['full']['completed'], 1)
        self.assertEqual(preview['stage_summary']['full']['stalled'], 1)

        reg = companion_watch.register_watch(
            self.store,
            {'path': str(exp), 'stall_minutes': 30, 'subscription': {'route': 'team-bot'}},
            base_url='http://127.0.0.1:8768',
        )['companion']
        self.assertEqual(reg['owner'], 'alice')
        self.assertIn('外部伴随', reg['tags'])

        # Complete Shard 2 -> notification includes exact deliverable output path & row count!
        s2_out = '/mnt/nas/team-vol/alice/proj_a/exp_1/shard-02/predictions.schema-v2.jsonl.gz'
        (s2_full / 'manifest.json').write_text(json.dumps({
            'output': s2_out,
            'row_count': 1000,
            'response_format_counts': {'valid': 950, 'fallback_fmt': 50},
            'infer_error_distribution': {'none': 1000},
        }), encoding='utf-8')
        synced = companion_watch.sync_watch(self.store, reg['id'], base_url='http://127.0.0.1:8768')['companion']
        self.assertEqual(synced['overall_status'], 'completed')
        self.assertEqual(synced['metrics']['processed_rows'], 2000)
        self.assertTrue(outbox_file.is_file())
        delivered = [json.loads(line) for line in outbox_file.read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertGreaterEqual(len(delivered), 1)
        self.assertIn(s2_out, delivered[-1]['message'])
        self.assertNotIn('#work/companions/', delivered[-1]['message'])
        self.assertIn('#work/timelines/' + reg['timeline_id'], delivered[-1]['message'])

        comp = timeline_compare.compare_timelines(self.store, timeline_ids=[reg['timeline_id']])
        self.assertEqual(len(comp['timelines']), 1)

    def test_user_centric_queries_latest_completion_incomplete_init_and_1m_filter(self):
        # Simulate real NAS structure under .../1m/<shard>/<stage> with unpacked directory mtimes touched to "now"
        exp = self.root / '1m'
        now = time.time()
        three_days_ago = now - 3 * 86400
        one_hour_ago = now - 3600

        # 1. Old completed task (3 days ago)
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
        # Touch directory mtime to "now" (simulating tar extract) — must NOT override file mtime!
        os.utime(old_full, (now, now))

        # 2. Newly completed task (1 hour ago, took 3.5h from state.sqlite -> manifest.json)
        new_full = exp / 'slice-20261101-sample200k' / 'full-v1'
        new_sm = exp / 'slice-20261101-sample200k' / 'smoke-v1'
        new_full.mkdir(parents=True)
        new_sm.mkdir(parents=True)
        (new_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        new_sq = new_full / 'state.sqlite'
        new_sq.write_bytes(b'')
        os.utime(new_sq, (one_hour_ago - 12600, one_hour_ago - 12600))
        new_mf = new_full / 'manifest.json'
        new_out = '/mnt/nas/vol/dana/distill/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz'
        new_mf.write_text(json.dumps({'output': new_out, 'row_count': 200000}), encoding='utf-8')
        os.utime(new_mf, (one_hour_ago, one_hour_ago))

        # 3. Skipped dated shard (smoke done, full missing while 1110/1112 started)
        skip_sm = exp / 'slice-20261103-sample200k' / 'smoke-v1'
        skip_sm.mkdir(parents=True)
        (skip_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')

        # 4. Incomplete init shard (only state/skip_keys.txt, missing state.sqlite!)
        inc_sm = exp / 'slice-20261110-sample200k' / 'smoke-v1'
        inc_state = exp / 'slice-20261110-sample200k' / 'full-v1' / 'state'
        inc_sm.mkdir(parents=True)
        inc_state.mkdir(parents=True)
        (inc_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        sk = inc_state / 'skip_keys.txt'
        sk.write_text('', encoding='utf-8')
        os.utime(sk, (now - 3600, now - 3600))

        # 5. Active running shard (started 2h ago — within calibrated 3.5h * 1.25 reference duration!)
        run_sm = exp / 'slice-20261112-sample200k' / 'smoke-v1'
        run_full = exp / 'slice-20261112-sample200k' / 'full-v1'
        run_sm.mkdir(parents=True)
        run_full.mkdir(parents=True)
        (run_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        run_sq = run_full / 'state.sqlite'
        run_sq.write_bytes(b'')
        os.utime(run_sq, (now - 7200, now - 7200))

        # 6. Two "1m" tasks that only completed smoke days ago and never started full
        for name in ('eval-corpus-1m', 'hard-neg-extra1m'):
            sm = exp / name / 'smoke-v1'
            sm.mkdir(parents=True)
            mf = sm / 'manifest.json'
            mf.write_text(json.dumps({'output': f'/mnt/nas/vol/dana/distill/1m/{name}/smoke-v1/out.gz', 'row_count': 16}), encoding='utf-8')
            os.utime(mf, (three_days_ago, three_days_ago))

        tools = PlatformTools(self.store)
        watched = tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(exp)})['companion']

        # Prompt 1: "啥进度了，任务们状态正常吗"
        overview_q = tools.call('read_monitor', {'view': 'companions', 'companion_id': watched['id'], 'refresh': False})
        health = overview_q['companions'][0]['health']
        self.assertFalse(health['normal'])
        self.assertEqual(health['counts']['completed'], 2)
        self.assertEqual(health['counts']['incomplete'], 1)
        self.assertEqual(health['counts']['running'], 1)
        self.assertEqual(health['counts']['waiting_primary'], 3)

        # Prompt 2: "20261101是新完成的吧，它结果路径发我"
        q_latest = tools.call('read_monitor', {'view': 'companions', 'query': '20261101', 'refresh': False})
        self.assertEqual(len(q_latest['tasks']), 1)
        t_1101 = q_latest['tasks'][0]
        self.assertTrue(t_1101['is_latest_completion'])
        self.assertEqual(t_1101['output_path'], new_out)
        self.assertEqual(t_1101['row_count'], 200000)

        # Verify 20261028 was NOT marked latest even though its directory mtime was touched to now!
        q_1028 = tools.call('read_monitor', {'view': 'companions', 'query': '20261028', 'refresh': False})
        self.assertFalse(q_1028['tasks'][0]['is_latest_completion'])

        # Prompt 4: "总结一下这两个数据的路径和数据量"
        q_pair = tools.call('read_monitor', {'view': 'companions', 'query': '20261028 20261101', 'refresh': False})
        self.assertEqual(q_pair['summary']['total_matched'], 2)
        self.assertEqual(q_pair['summary']['total_rows'], 400000)
        self.assertIn(new_out, q_pair['summary']['digest_markdown'])

        # Prompt 5: "两个1m任务跑的怎么样啦啊" -> matches ONLY the 2 1m tasks, not all 7 tasks under .../1m/!
        q_1m = tools.call('read_monitor', {'view': 'companions', 'query': '1m', 'refresh': False})
        self.assertEqual([t['name'] for t in q_1m['tasks']], ['eval-corpus-1m', 'hard-neg-extra1m'])
        for t in q_1m['tasks']:
            self.assertEqual(t['status'], 'waiting_primary')
            self.assertEqual(t['output_path'], '')  # Must never leak 16-row smoke output as full output!
            self.assertEqual(t['smoke_row_count'], 16)

        # Verify inferred research_graph splits 3-days-ago Wave 1 vs today Wave 2 and links them
        full_watch = companion_watch.read_watch(self.store, watched['id'])
        rg = full_watch['snapshot']['research_graph']
        self.assertEqual(rg['kind'], 'batch_rounds')
        self.assertEqual(len(rg['rounds']), 2)
        self.assertEqual(len(rg['cross_edges']), 1)
        r1_names = set(rg['rounds'][0]['task_names'])
        self.assertIn('slice-20261028-sample200k', r1_names)
        self.assertIn('eval-corpus-1m', r1_names)
        r2_names = set(rg['rounds'][1]['task_names'])
        self.assertIn('slice-20261101-sample200k', r2_names)
        self.assertIn('slice-20261110-sample200k', r2_names)

    def test_iterative_research_graph_detects_parent_lineage_regression_and_crashed_round(self):
        ws = self.root / 'ar_rounds'
        ws.mkdir()
        (ws / 'scope_authority.json').write_text(json.dumps({'identity': {'owner': 'carol'}}), encoding='utf-8')

        r0 = ws / 'round_0_baseline'
        r1a = ws / 'round_1_focal'
        r1b = ws / 'round_1_high_lr'
        r2 = ws / 'round_2_hardneg_oom'
        r3 = ws / 'round_3_distill'
        for d in (r0, r1a, r1b, r2, r3):
            d.mkdir()

        (r0 / 'metrics.json').write_text(json.dumps({'round': 0, 'eval_f1': 0.780, 'hypothesis': 'Baseline CE'}), encoding='utf-8')
        (r1a / 'metrics.json').write_text(json.dumps({'round': 1, 'parent_id': 'round_0_baseline', 'eval_f1': 0.840, 'hypothesis': 'Focal loss gamma=2'}), encoding='utf-8')
        (r1b / 'metrics.json').write_text(json.dumps({'round': 1, 'parent_id': 'round_0_baseline', 'eval_f1': 0.710, 'hypothesis': 'LR 5e-4 aggressive'}), encoding='utf-8')
        # Round 2 crashed mid-training without writing metrics.json!
        (r2 / 'action.json').write_text(json.dumps({'round': 2, 'parent_id': 'round_1_focal', 'hypothesis': 'Hard negative batch=64'}), encoding='utf-8')
        (r2 / 'train.log').write_text('Epoch 1...\nRuntimeError: CUDA out of memory\n', encoding='utf-8')
        # Round 3 branched from Round 1 best and hit SOTA
        (r3 / 'metrics.json').write_text(json.dumps({'round': 3, 'parent_id': 'round_1_focal', 'eval_f1': 0.875, 'hypothesis': 'Teacher distillation'}), encoding='utf-8')

        snap = companion_watch.inspect_directory(str(ws))
        self.assertEqual(snap['mode'], 'research_workspace')
        rg = snap['research_graph']
        self.assertEqual(rg['kind'], 'iterative_rounds')
        self.assertEqual(rg['primary_metric'], 'eval_f1')
        self.assertEqual(len(rg['rounds']), 4)

        # Round 1 has 2 parallel branches: r1a (completed) & r1b (regressed!)
        r1_lanes = {l['label']: l for l in rg['rounds'][1]['lanes']}
        self.assertEqual(r1_lanes['round_1_focal']['status'], 'completed')
        self.assertEqual(r1_lanes['round_1_high_lr']['status'], 'regressed')
        self.assertTrue(rg['rounds'][1]['has_issue'])

        # Round 2 crashed without metrics.json -> explicitly detected as failed round!
        r2_lane = rg['rounds'][2]['lanes'][0]
        self.assertEqual(r2_lane['label'], 'round_2_hardneg_oom')
        self.assertEqual(r2_lane['status'], 'failed')
        self.assertTrue(rg['rounds'][2]['has_issue'])

        # Round 3 is SOTA
        r3_lane = rg['rounds'][3]['lanes'][0]
        self.assertTrue(r3_lane['is_sota'])
        self.assertEqual(rg['reference_lane_id'], r3_lane['id'])

    def test_training_and_research_dir_extracts_trainer_curves_and_log_anomalies(self):
        tdir = self.root / 'swift_train'
        tdir.mkdir()
        (tdir / 'scope_authority.json').write_text(json.dumps({'identity': {'owner': 'bob'}}), encoding='utf-8')
        (tdir / 'trainer_state.json').write_text(json.dumps({
            'log_history': [
                {'step': 100, 'loss': 1.2, 'eval_f1': 0.72},
                {'step': 200, 'loss': 0.8, 'eval_f1': 0.85},
            ],
        }), encoding='utf-8')
        (tdir / 'train.log').write_text('step 210...\nRuntimeError: CUDA out of memory\n', encoding='utf-8')

        snap = companion_watch.inspect_directory(str(tdir))
        self.assertEqual(snap['inferred_owner'], 'bob')
        self.assertEqual(snap['metrics']['best_eval_f1'], 0.85)
        self.assertEqual(snap['metrics']['best_loss'], 0.8)
        self.assertTrue(any(a['kind'] == 'log_error' for a in snap['anomalies']))

    def test_topic_workspace_file_content_causal_graph_and_agent_semantic_analysis(self):
        distill_ws = self.root / 'distill_topic'
        distill_ws.mkdir()
        (distill_ws / 'README.md').write_text(
            '# VisionLM 9B to 2B Distillation\n\n'
            '### 2026-12-14 Random 1M Teacher 20261101 表\n'
            '使用 `infer_teacher_batch_20261211/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz`。\n'
            '源任务临时连接中断已重读恢复。\n'
            '| `warehouse.team_exp.teacher_random1m_slice_20261101_v1` | 128,846 |\n',
            encoding='utf-8',
        )

        # Stage 1: SFT Base (random_1m_sft initially wrote "也未启动训练", later proven completed by downstream checkpoint citation!)
        sft_2b = distill_ws / 'random_1m_sft'
        (sft_2b / 'exp_dir').mkdir(parents=True)
        (sft_2b / 'README.md').write_text('# 十表随机 100 万条 SFT\n选出 1,000,000 个不同 key。尚未执行实时核对，也未启动训练。\n', encoding='utf-8')
        (sft_2b / 'exp_dir' / 'data_recipe.yaml').write_text('sources:\n  - uri: warehouse.shared.base_sft_corpus_20260515\n', encoding='utf-8')
        (sft_2b / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=31250\n', encoding='utf-8')

        sft_9b = distill_ws / 'random_1m_9b_sft'
        (sft_9b / 'exp_dir').mkdir(parents=True)
        (sft_9b / 'README.md').write_text('# 9B 原始答案 SFT\n把 `../random_1m_sft/data/` 的 1,000,000 个选样 key 直接复用。\n', encoding='utf-8')
        (sft_9b / 'exp_dir' / 'data_recipe.yaml').write_text('sources:\n  - uri: warehouse.shared.base_sft_corpus_20260515\n', encoding='utf-8')
        (sft_9b / 'run_16gpu.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=7813\n', encoding='utf-8')

        # Stage 2: Completed batch infer + ongoing nested 1m batch infer with 1110 startup fault
        inf_done = distill_ws / 'infer_random1m_9b_20261123_baseline_full' / 'subset_a' / 'full-v1'
        inf_done.mkdir(parents=True)
        (inf_done / 'manifest.json').write_text(json.dumps({'row_count': 3416, 'output': '/mnt/nas/vol/dana/distill/subset_a/out.gz'}), encoding='utf-8')

        inf_trip = distill_ws / 'infer_teacher_batch_20261211' / '1m'
        s_ok = inf_trip / 'slice-20261101-sample200k' / 'full-v1'
        s_ok_sm = inf_trip / 'slice-20261101-sample200k' / 'smoke-v1'
        s_bad_sm = inf_trip / 'slice-20261110-sample200k' / 'smoke-v1'
        s_bad_st = inf_trip / 'slice-20261110-sample200k' / 'full-v1' / 'state'
        for p in (s_ok, s_ok_sm, s_bad_sm, s_bad_st):
            p.mkdir(parents=True)
        (s_ok_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        (s_ok / 'manifest.json').write_text(json.dumps({
            'row_count': 200000,
            'output': '/mnt/nas/vol/dana/proj_v1/distill/infer_teacher_batch_20261211/1m/slice-20261101-sample200k/full-v1/predictions.schema-v2.jsonl.gz',
        }), encoding='utf-8')
        (s_bad_sm / 'manifest.json').write_text(json.dumps({'row_count': 16}), encoding='utf-8')
        sk = s_bad_st / 'skip_keys.txt'
        sk.write_text('', encoding='utf-8')
        old_t = time.time() - 3600
        os.utime(sk, (old_t, old_t))

        # Stage 3: Materialize with summary.json producing catalog teacher tables
        mat_log = distill_ws / 'materialize_9b_mm' / 'logs' / 'random1m_batch'
        mat_log.mkdir(parents=True)
        (mat_log / 'summary.json').write_text(json.dumps({
            'subset_a': {'status': 'done', 'full': {'table': 'warehouse.team_exp.teacher_random1m_subset_a_v1', 'rows': 3416}},
            's1101': {'status': 'done', 'full': {'table': 'warehouse.team_exp.teacher_random1m_slice_20261101_v1', 'rows': 128846}},
        }), encoding='utf-8')

        # Stage 4: Distill progressive scaling + newest prepared ("尚未启动训练") experiment!
        kd_1 = distill_ws / 'kd_1m_9bteacher_1m_student_stage1'
        (kd_1 / 'exp_dir').mkdir(parents=True)
        (kd_1 / 'README.md').write_text(
            '# Random 1M KD (Stage 1)\n'
            'teacher：`random_1m_9b_sft/results/checkpoints/checkpoint-7500`。\n'
            '| 表 | 原行数 | 入选 |\n| --- | ---: | ---: |\n| **合计** | **1,589,143** | **1,000,000** |\n',
            encoding='utf-8',
        )
        (kd_1 / 'exp_dir' / 'data_recipe.yaml').write_text(
            'sources:\n  - uri: warehouse.team_exp.teacher_random1m_subset_a_v1\n',
            encoding='utf-8',
        )
        (kd_1 / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')

        kd_full = distill_ws / 'kd_1m_9bteacher_1m_student_merged_20261214'
        (kd_full / 'exp_dir').mkdir(parents=True)
        (kd_full / 'README.md').write_text(
            '# 合并伪标签 KD\n'
            '仿照 `kd_1m_9bteacher_1m_student_stage1` 配置。\n'
            '- student：`../random_1m_sft/results/random_1m_sft_8gpu/checkpoints/checkpoint-31250`。\n'
            '- teacher：`../random_1m_9b_sft/results/random_1m_9b_sft_16gpu/checkpoints/checkpoint-7500`。\n'
            '已完成本地清单与脚本检查，尚未启动训练。测试记录键 sample_record:20260608:1234567890123456789 应脱敏。\n'
            '| 表 | 行数 |\n| --- | ---: |\n| **合计（2 张）** | **4,730,000** |\n',
            encoding='utf-8',
        )
        (kd_full / 'exp_dir' / 'data_recipe.yaml').write_text(
            'sources:\n'
            '  - uri: warehouse.team_exp.teacher_random1m_subset_a_v1\n'
            '  - uri: warehouse.team_exp.teacher_random1m_slice_20261101_v1\n',
            encoding='utf-8',
        )
        (kd_full / 'run_8gpu.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=73908\n', encoding='utf-8')

        tools = PlatformTools(self.store)
        watched = tools.call('manage_monitor', {'action': 'watch_dir', 'path': str(distill_ws)})['companion']
        self.assertEqual(watched['mode'], 'topic_workspace')
        self.assertEqual(watched['owner'], 'dana')

        rg = watched['snapshot']['research_graph']
        self.assertEqual(rg['kind'], 'topic_pipeline')
        self.assertEqual(len(rg['rounds']), 4)

        rounds_by_name = {r['name']: r for r in watched['snapshot']['rounds']}
        # Cross-reference checkpoint proof marks random_1m_sft & random_1m_9b_sft completed!
        self.assertEqual(rounds_by_name['random_1m_sft']['status'], 'completed')
        self.assertEqual(rounds_by_name['random_1m_9b_sft']['status'], 'completed')
        # Nested 1m batch fault surfaced on infer_teacher_batch_20261211
        self.assertEqual(rounds_by_name['infer_teacher_batch_20261211']['status'], 'incomplete')
        # Explicit unstarted experiment marked prepared with accurate row count 4,730,000
        self.assertEqual(rounds_by_name['kd_1m_9bteacher_1m_student_merged_20261214']['status'], 'prepared')
        self.assertEqual(rounds_by_name['kd_1m_9bteacher_1m_student_merged_20261214']['row_count'], 4730000)
        self.assertEqual(rounds_by_name['kd_1m_9bteacher_1m_student_stage1']['row_count'], 1000000)

        # Querying "20261101" on the top-level watch finds the inner completed shard and its exact deliverable path!
        q_1101 = tools.call('read_monitor', {'view': 'companions', 'companion_id': watched['id'], 'query': '20261101', 'refresh': False})
        self.assertTrue(any('predictions.schema-v2.jsonl.gz' in (t.get('output_path') or '') for t in q_1101['tasks']))

        # Semantic evidence strictly scrubs sensitive entity sample keys!
        ev_resp = tools.call('read_monitor', {'view': 'companions', 'companion_id': watched['id'], 'include_evidence': True, 'refresh': False})
        ev_json = json.dumps(ev_resp['companions'][0]['semantic_evidence'], ensure_ascii=False)
        self.assertNotIn('1234567890123456789', ev_json)
        self.assertIn('<REDACTED>', ev_json)

        # Trigger automatic read-only analysis + Agent-pushed semantic analysis via manage_monitor(action="analyze_dir")
        auto_an = tools.call('manage_monitor', {'action': 'analyze_dir', 'companion_id': watched['id']})
        self.assertIn('4,730,000', auto_an['analysis']['semantic_summary'])
        self.assertIn('state.sqlite', auto_an['analysis']['bottleneck_diagnosis'])

        agent_an = tools.call('manage_monitor', {
            'action': 'analyze_dir',
            'companion_id': watched['id'],
            'semantic_summary': 'Agent 复核：1M 四阶段主线清晰，配方已就绪。',
            'bottleneck_diagnosis': 'slice-20261110 启动中断缺少 state.sqlite。',
            'next_action': '上 8 卡节点启动 kd_1m_9bteacher_1m_student_merged_20261214/run_8gpu.sh。',
            'lane_notes': {'infer_teacher_batch_20261211': '1110 需重拉'},
        })
        self.assertEqual(agent_an['analysis']['source'], 'agent_tool')
        self.assertEqual(agent_an['companion']['agent_analysis']['lane_notes']['infer_teacher_batch_20261211'], '1110 需重拉')

    def test_status_accuracy_time_progression_dedup_and_non_stopping_poll(self):
        # 1. Round regex never misclassifies deepseek_r1_sft or ckpt-step500 as iterative rounds
        self.assertIsNone(companion_watch._explicit_round_num('deepseek_r1_sft'))
        self.assertIsNone(companion_watch._explicit_round_num('qwen-r1-distill'))
        self.assertIsNone(companion_watch._explicit_round_num('ckpt-step500'))
        self.assertEqual(companion_watch._explicit_round_num('round_2_focal'), 2)

        # 2. Expanded credential redaction & sensitive path guard
        leaked = 'AK=LTAI5tSecretKey123456 HF_TOKEN=hf_abcdefghijklmnopqrstuv --password supersecret https://alice:pw12345@internal.host/repo'
        scrubbed = companion_watch._scrub_sensitive_text(leaked)
        for secret in ('LTAI5tSecretKey123456', 'hf_abcdefghijklmnopqrstuv', 'supersecret', 'pw12345'):
            self.assertNotIn(secret, scrubbed)
        with self.assertRaises(Exception):
            companion_watch.inspect_directory('/etc')

        # 3. Model loading grace (180s -> running, 1200s -> incomplete) + startup manifest while predictions still writing + manifest error
        batch = self.root / 'live_batch'
        t0 = 1_800_000_000.0
        sh_load = batch / 'shard-loading' / 'full-v1' / 'state'
        sh_write = batch / 'shard-writing' / 'full-v1'
        sh_err = batch / 'shard-failed' / 'full-v1'
        for p in (sh_load, sh_write, sh_err):
            p.mkdir(parents=True)

        sk = sh_load / 'skip_keys.txt'
        sk.write_text('', encoding='utf-8')
        os.utime(sk, (t0 - 180, t0 - 180))  # 3 min model loading -> still running!

        mf_early = sh_write / 'manifest.json'
        mf_early.write_text(json.dumps({'output': '/mnt/nas/v/out.gz'}), encoding='utf-8')  # placeholder without row_count
        os.utime(mf_early, (t0 - 120, t0 - 120))
        pred_live = sh_write / 'predictions.jsonl.gz'
        pred_live.write_bytes(b'1234')
        os.utime(pred_live, (t0 - 5, t0 - 5))

        mf_err = sh_err / 'manifest.json'
        mf_err.write_text(json.dumps({'status': 'failed', 'error': 'CUDA OOM'}), encoding='utf-8')
        os.utime(mf_err, (t0 - 30, t0 - 30))

        snap_early = companion_watch.inspect_directory(str(batch), stall_minutes=30, now=t0)
        by_name = {s['name']: s['status'] for s in snap_early['shards']}
        self.assertEqual(by_name['shard-loading'], 'running')
        self.assertEqual(by_name['shard-writing'], 'running')
        self.assertEqual(by_name['shard-failed'], 'failed')

        # Advance 25 minutes without state.sqlite -> shard-loading transitions to incomplete
        snap_late = companion_watch.inspect_directory(str(batch), stall_minutes=30, now=t0 + 1500)
        by_name_late = {s['name']: s['status'] for s in snap_late['shards']}
        self.assertEqual(by_name_late['shard-loading'], 'incomplete')

        # 4. Training silent 40m during eval -> stalled (NOT completed!), then finishes max_steps -> completed while watch stays 'watching'
        tdir = self.root / 'train_job'
        tdir.mkdir()
        ts_file = tdir / 'trainer_state.json'
        ts_file.write_text(json.dumps({
            'global_step': 200,
            'max_steps': 1000,
            'log_history': [{'step': 200, 'loss': 0.9}],
        }), encoding='utf-8')
        now = time.time()
        os.utime(ts_file, (now - 2400, now - 2400))  # 40 min silent

        sink_out = self.root / 'train_notices.jsonl'
        sink_py = self.root / 'train_sink.py'
        sink_py.write_text(
            'import json, pathlib, sys\n'
            f'p = pathlib.Path({str(sink_out)!r})\n'
            'with p.open("a", encoding="utf-8") as fh: fh.write(sys.stdin.read().strip() + "\\n")\n'
            'print(json.dumps({"ok": True}))\n',
            encoding='utf-8',
        )
        self.store.notification_channels({'bot': {'label': 'Bot', 'command': [sys.executable, str(sink_py)]}})

        reg = companion_watch.register_watch(self.store, {'path': str(tdir), 'stall_minutes': 30, 'subscription': {'route': 'bot'}})['companion']
        self.assertEqual(reg['overall_status'], 'stalled')
        self.assertEqual(reg['status'], 'watching')

        # Resume active writing -> emits recovery milestone
        ts_file.write_text(json.dumps({'global_step': 500, 'max_steps': 1000, 'log_history': [{'step': 500, 'loss': 0.6}]}), encoding='utf-8')
        s_resumed = companion_watch.sync_watch(self.store, reg['id'])['companion']
        self.assertEqual(s_resumed['overall_status'], 'running')

        # Finish max_steps -> overall_status == 'completed', but watch['status'] stays 'watching' (never permanently stops polling!)
        ts_file.write_text(json.dumps({'global_step': 1000, 'max_steps': 1000, 'log_history': [{'step': 1000, 'loss': 0.4}]}), encoding='utf-8')
        s_done = companion_watch.sync_watch(self.store, reg['id'])['companion']
        self.assertEqual(s_done['overall_status'], 'completed')
        self.assertEqual(s_done['status'], 'watching')

    def test_non_gkd_heterogeneous_topic_workspace_and_dedup_totals(self):
        # Verify an RLHF/DPO workspace with an unknown auxiliary folder, prefix-overlapping sibling names, and 2 batch wrappers
        ws = self.root / 'rlhf_project'
        ws.mkdir()

        sft = ws / 'sft_base'
        sft.mkdir()
        (sft / 'run_train.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=100\n', encoding='utf-8')
        (sft / 'results.json').write_text(json.dumps({'loss': 0.5}), encoding='utf-8')

        overlap = ws / 'post_sft_base'
        overlap.mkdir()
        (overlap / 'run_train.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (overlap / 'README.md').write_text('# Post SFT\n尚未启动训练。\n', encoding='utf-8')

        # DPO cites post_sft_base/checkpoints/checkpoint-500 — must NOT falsely mark or link 'sft_base'!
        dpo = ws / 'dpo_align'
        dpo.mkdir()
        (dpo / 'README.md').write_text('# DPO Align\n基于 `../post_sft_base/checkpoints/checkpoint-500` 对齐，尚未启动训练。\n', encoding='utf-8')
        (dpo / 'run_dpo.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')

        # Multi-wrapper batch inference (100k/ and 500k/)
        for w_name, rows in (('100k', 100000), ('500k', 500000)):
            sh = ws / 'rollout_infer' / w_name / f'part-{w_name}' / 'full-v1'
            sh.mkdir(parents=True)
            (sh / 'manifest.json').write_text(json.dumps({'row_count': rows, 'output': f'/mnt/nas/v/{w_name}.gz'}), encoding='utf-8')

        # Auxiliary folder without train/infer/materialize signals -> must be 'unclassified', NEVER forced into distillation!
        misc = ws / 'notes_and_plots'
        misc.mkdir()
        (misc / 'memo.txt').write_text('human review notes', encoding='utf-8')

        snap = companion_watch.inspect_directory(str(ws))
        self.assertEqual(snap['mode'], 'topic_workspace')
        by_name = {r['name']: r for r in snap['rounds']}
        self.assertEqual(by_name['notes_and_plots']['stage_role'], 'unclassified')
        self.assertEqual(by_name['post_sft_base']['status'], 'completed')  # proven via checkpoint-500 citation!
        self.assertEqual(by_name['rollout_infer']['row_count'], 600000)  # both 100k and 500k wrappers merged!

        # Ensure 'sft_base' was NOT falsely linked to 'dpo_align' via substring match inside 'post_sft_base'
        edges = snap['research_graph']['cross_edges']
        sft_lane_ids = {ln['id'] for r in snap['research_graph']['rounds'] for ln in r['lanes'] if ln['label'] == 'sft_base'}
        dpo_lane_ids = {ln['id'] for r in snap['research_graph']['rounds'] for ln in r['lanes'] if ln['label'] == 'dpo_align'}
        self.assertFalse(any(e['from_lane'] in sft_lane_ids and e['to_lane'] in dpo_lane_ids for e in edges))

        # Verify query_companions deduplicates parent rollout_infer (600,000) + its 2 nested shards (100k + 500k) -> 600,000, NOT 1,200,000!
        reg = companion_watch.register_watch(self.store, {'path': str(ws)})['companion']
        q_all = companion_watch.query_companions(self.store, companion_id=reg['id'], refresh=False)
        self.assertEqual(q_all['summary']['total_rows'], 600000)

    def test_timeline_observation_contract_cache_invalidation_and_symlink_escape(self):
        import subprocess
        from loop_anything.runtime import observations, timeline_compare

        ws = self.root / 'live_contract_ws'
        ws.mkdir()

        # External secret target outside watched root: symlink inside watched dir MUST be ignored
        outside_secret = self.root / 'outside_secret.txt'
        outside_secret.write_text('TOP_SECRET_OUTSIDE_ROOT_PAYLOAD\n', encoding='utf-8')

        sft_dir = ws / 'sft_exp'
        run_sub = sft_dir / 'results' / 'run_01'
        run_sub.mkdir(parents=True)
        (sft_dir / 'run_train.sh').write_text('#!/usr/bin/env bash\nMAX_STEPS=1000\n', encoding='utf-8')
        try:
            (sft_dir / 'README.md').symlink_to(outside_secret)
        except OSError:
            pass

        shard_parent = ws / 'batch_infer' / '1m' / 'slice-01'
        full_v1 = shard_parent / 'full-v1'
        full_v1.mkdir(parents=True)

        # Sync 1: pre-existing subdirectories are empty -> prepared / waiting_primary
        reg = companion_watch.register_watch(self.store, {'path': str(ws), 'stall_minutes': 30})['companion']
        tl_id = reg['timeline_id']
        self.assertNotIn('TOP_SECRET_OUTSIDE_ROOT_PAYLOAD', json.dumps(reg, ensure_ascii=False))

        # Now write training completion & shard manifest INSIDE pre-existing child dirs while preserving parent dir mtimes!
        sft_stat = sft_dir.stat()
        shard_stat = shard_parent.stat()
        (run_sub / 'trainer_state.json').write_text(json.dumps({
            'global_step': 1000,
            'max_steps': 1000,
            'log_history': [
                {'step': 100, 'loss': 1.25, 'eval_loss': 1.10},
                {'step': 1000, 'loss': 0.42, 'eval_loss': 0.39},
            ],
        }), encoding='utf-8')
        (run_sub / 'results.json').write_text(json.dumps({'eval_loss': 0.39}), encoding='utf-8')
        (full_v1 / 'manifest.json').write_text(json.dumps({'row_count': 200000, 'output': str(full_v1 / 'out.jsonl.gz')}), encoding='utf-8')
        os.utime(sft_dir, ns=(sft_stat.st_atime_ns, sft_stat.st_mtime_ns))
        os.utime(shard_parent, ns=(shard_stat.st_atime_ns, shard_stat.st_mtime_ns))

        # Sync 2: caches MUST invalidate on child subdir mtime changes, and sft_exp MUST immediately become 'completed' (not stuck 'running' for 30m!)
        synced = companion_watch.sync_watch(self.store, reg['id'])['companion']
        snap = synced['snapshot']
        by_round = {r['name']: r for r in snap['rounds']}
        self.assertEqual(by_round['sft_exp']['status'], 'completed')
        self.assertEqual(snap['nested_shards'][0]['status'], 'completed')

        # Cross-module contract check: register training_dir watch so _sync_timeline_projection writes observation_views;
        # verify rows pass observations.validate_view, timeline_compare.compare, AND frontend work.js observationFigure()!
        t_reg = companion_watch.register_watch(self.store, {'path': str(run_sub)})['companion']
        t_tl_id = t_reg['timeline_id']
        with self.store.connection() as db:
            obs_rows = db.execute('SELECT name, document FROM observation_views WHERE timeline_id=?', (t_tl_id,)).fetchall()
        self.assertGreaterEqual(len(obs_rows), 1)
        obs_docs = []
        for r in obs_rows:
            doc = json.loads(r['document'])
            observations.validate_view(doc['view'])
            self.assertTrue(all(isinstance(s.get('label'), str) and isinstance(s['points'][0], list) for s in doc['view']['series']))
            obs_docs.append(doc)

        cmp_res = timeline_compare.compare_timelines(self.store, timeline_ids=[t_tl_id])
        self.assertEqual(len(cmp_res['timelines']), 1)

        repo_root = Path(__file__).resolve().parents[1]
        node_script = (
            "const fs=require('fs'),vm=require('vm');"
            "const ctx=vm.createContext({console,Math,Number,String,Array,Object,JSON,Intl,WeakMap,Map,Set,"
            "document:{addEventListener(){}},esc:s=>String(s??''),attr:s=>String(s??'')});"
            f"vm.runInContext(fs.readFileSync({json.dumps(str(repo_root / 'loop_anything/web/work.js'))},'utf8'),ctx);"
            f"const docs={json.dumps(obs_docs)};"
            "for(const d of docs){const html=ctx.observationFigure(d.view.series);if(!html.includes('<svg'))throw new Error('missing svg');}"
        )
        subprocess.check_call(['node', '-e', node_script])

        # Deleting watch must also clean up observation_views rows
        companion_watch.delete_watch(self.store, t_reg['id'])
        with self.store.connection() as db:
            rem = db.execute('SELECT COUNT(*) AS n FROM observation_views WHERE timeline_id=?', (t_tl_id,)).fetchone()['n']
        self.assertEqual(rem, 0)


if __name__ == '__main__':
    unittest.main()
