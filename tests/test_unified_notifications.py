"""Unified outlet pool, shareable deep links, public/private topic routing, 15m soft gate, 09:30 digest, and call.py chat_context."""
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import (
    cc_connect,
    communication_conversations,
    engine as engine_mod,
    goal_notices,
    notifications,
    timelines,
    work,
    work_goals,
)
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/loop-anything-platform/scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _minimal_compute_loop(loop_id='exp-loop'):
    bp = {
        'id': loop_id,
        'name': '通用实验闭环',
        'version': '1',
        'handbook': {'instructions': 'Run reproducible generic experiments.'},
        'entry': 'train',
        'seed': {
            'id': 'r1',
            'node': 'train',
            'round': 'r1',
            'inputs': {},
            'parameters': {'lr': 0.0002, 'batch_size': 32},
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
                'label': '训练与评测',
                'instructions': 'Train model and output evaluation metrics.',
                'inputs': {},
                'outputs': {'metrics': {'record_type': 'train.metrics'}},
                'parameter_schema': {
                    'type': 'object',
                    'properties': {
                        'lr': {'type': 'number'},
                        'batch_size': {'type': 'integer'},
                        'rationale': {'type': 'string'},
                    },
                },
                'readout': [{'path': 'outputs.metrics.f1', 'label': 'F1'}],
            }
        },
        'completion_rule': None,
    }
    implementations = {
        'train': {
            'options': {
                'script': {
                    'kind': 'command',
                    'command': [
                        sys.executable,
                        '-c',
                        'import json,sys; req=json.load(sys.stdin); print(json.dumps({"event":"completed","envelope":{"outputs":{"metrics":{"f1":0.842}},"settings":{"termination_signal":"done:"+str(req["parameters"].get("lr"))}}}))',
                    ],
                }
            },
            'default': 'script',
        }
    }
    return bp, implementations


class UnifiedNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.spaces_file = self.root / 'spaces.json'
        self.profile_file = self.root / 'profile.json'
        env = patch.dict(
            os.environ,
            {
                'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
                'LOOP_ANYTHING_SPACES': str(self.spaces_file),
                'LOOP_ANYTHING_PROFILE': str(self.profile_file),
                'LOOP_ANYTHING_TIMEZONE': 'Asia/Shanghai',
            },
        )
        env.start()
        self.addCleanup(env.stop)

        self.store = Store(self.root / 'platform.db')
        self.tools = PlatformTools(self.store)
        self.engine = engine_mod.Engine(self.store)
        self.addCleanup(self.engine.close)

        self.capture_dir = self.root / 'sent'
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        self.cli = self.root / 'fake-cc-connect'
        self.cli.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys, time\n'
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

    def test_shareable_web_url_priority_and_goal_notice_conversation_route(self):
        self.engine.web_url = 'http://127.0.0.1:8765'
        self.engine.platform_url = 'http://127.0.0.1:8765'

        # 1) Loopback only -> empty when shareable_only=True, local when shareable_only=False
        self.assertEqual(work.resolve_shareable_web_url(self.store, engine=self.engine, shareable_only=True), '')
        self.assertEqual(work.resolve_shareable_web_url(self.store, engine=self.engine, shareable_only=False), 'http://127.0.0.1:8765')
        self.assertEqual(work.topic_deep_link(self.store, 'timeline-demo', focus='diagnosis', engine=self.engine), '')

        # 2) Loopback observed URL is ignored; non-local gateway URL is persisted
        self.assertEqual(work.record_observed_web_base(self.store, 'http://localhost:8765'), '')
        self.assertEqual(work.record_observed_web_base(self.store, 'https://gateway.team.example'), 'https://gateway.team.example')
        self.assertEqual(
            work.topic_deep_link(self.store, 'timeline-demo', focus='diagnosis', engine=self.engine),
            'https://gateway.team.example/#work/timelines/timeline-demo?focus=diagnosis',
        )

        # 3) spaces.json team_web_url overrides observed gateway URL
        self.spaces_file.write_text(
            json.dumps({'default_space': 'team', 'team_url': 'nas:///mnt/shared', 'team_web_url': 'https://spaces.team.example'}),
            encoding='utf-8',
        )
        self.assertEqual(
            work.resolve_shareable_web_url(self.store, engine=self.engine, request_base='https://req.team.example'),
            'https://spaces.team.example',
        )

        # 4) HTTP(S) team_url (when team_web_url is absent) also outranks observed gateway URL
        self.spaces_file.write_text(
            json.dumps({'default_space': 'team', 'team_url': 'https://http-team.example:8765'}),
            encoding='utf-8',
        )
        self.assertEqual(
            work.resolve_shareable_web_url(self.store, engine=self.engine, request_base='https://req.team.example'),
            'https://http-team.example:8765',
        )

        # 5) Explicit non-local --public-url (engine.platform_url) has highest priority
        self.spaces_file.write_text(
            json.dumps({'default_space': 'team', 'team_url': 'nas:///mnt/shared', 'team_web_url': 'https://spaces.team.example'}),
            encoding='utf-8',
        )
        self.engine.platform_url = 'https://public.team.example'
        self.assertEqual(
            work.resolve_shareable_web_url(self.store, engine=self.engine, request_base='https://req.team.example'),
            'https://public.team.example',
        )

        # 5) goal_notices supports conversation:<binding_id> on goal.group_route and uses resolve_shareable_web_url
        self.engine.platform_url = 'http://127.0.0.1:8765'  # falls back to spaces.team.example!
        grp_session = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_team_goal:root:om_100'},
            owner='lead',
        )
        goal = work_goals.save_goal(
            self.store,
            {'key': 'q4-release', 'title': '模型迭代总目标', 'group_route': grp_session['route']},
            True,
        )['goal']
        work_goals.open_need(
            self.store,
            {'goal_id': goal['id'], 'key': 'need-eval', 'requester': 'bob', 'text': '请求最新评测集基准'},
        )
        with work.transaction(self.store) as db:
            notice_rows = work.rows(db, 'goal_notice')
        self.assertEqual(len(notice_rows), 1)
        goal_notices.deliver(self.engine, notice_rows[0])
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        self.assertIn('https://spaces.team.example/#work/goals/', sent[0]['body'])
        self.assertIn('feishu:oc_team_goal:root:om_100', sent[0]['argv'])

    def test_unified_outlet_pool_owner_defaults_and_subscription_rules(self):
        # Empty-destination cc_connect channel must not appear as selectable outlet
        self.store.notification_channels(
            {
                'empty-chan': {'label': '未填会话空渠道', 'cc_connect': {'project': 'research-bot', 'platform': 'feishu'}, 'destination': ''},
                'team-hall': {'label': '研发团队大群', 'cc_connect': {'project': 'research-bot', 'platform': 'feishu'}, 'destination': 'feishu:oc_hall'},
            },
            revision=0,
        )

        # Group session recorded for bob -> MUST NEVER become bob's personal owner_default!
        grp = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_group_chat:root:om_topic9'},
            owner='bob',
        )
        self.assertEqual(grp['chat_type'], 'group')

        # P2P session recorded for alice -> becomes alice's personal default
        dm = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_dm'},
            owner='alice',
        )
        self.assertEqual(dm['chat_type'], 'p2p')

        pool = notifications.available_outlets(self.store)
        outlet_ids = {o['id'] for o in pool['outlets']}
        self.assertIn('team-hall', outlet_ids)
        self.assertNotIn('empty-chan', outlet_ids)
        self.assertIn(grp['route'], outlet_ids)
        self.assertIn(dm['route'], outlet_ids)

        self.assertIn('alice', pool['owner_defaults'])
        self.assertEqual(pool['owner_defaults']['alice']['route'], dm['route'])
        self.assertEqual(pool['owner_defaults']['alice']['preset'], 'core')
        self.assertNotIn('bob', pool['owner_defaults'])

        # Web/CLI creation for alice auto-prefills her remembered DM + core
        sub_alice = notifications.normalize_topic_subscription(self.store, None, owner='alice')
        self.assertEqual(sub_alice['route'], dm['route'])
        self.assertEqual(sub_alice['preset'], 'core')
        self.assertTrue(sub_alice['morning_digest'])
        self.assertTrue(sub_alice['subscribed'])

        # Web/CLI creation for bob (only has group history) stays unsubscribed (route='')
        sub_bob = notifications.normalize_topic_subscription(self.store, None, owner='bob')
        self.assertEqual(sub_bob['route'], '')
        self.assertFalse(sub_bob['subscribed'])

        # Group chat_context auto-locks original thread + stop_loss
        sub_grp = notifications.normalize_topic_subscription(
            self.store,
            None,
            owner='bob',
            chat_context={'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_group_chat:root:om_topic9'},
        )
        self.assertEqual(sub_grp['route'], grp['route'])
        self.assertEqual(sub_grp['preset'], 'stop_loss')
        self.assertTrue(sub_grp['is_group'])

        # Hard cap: requesting preset='core' on a group route is forced down to 'stop_loss'
        capped = notifications.normalize_topic_subscription(self.store, {'route': 'team-hall', 'preset': 'core'})
        self.assertEqual(capped['preset'], 'stop_loss')
        self.assertTrue(capped['is_group'])

        # Reject fake empty destination="" bindings
        with self.assertRaises(Invalid):
            notifications.normalize_topic_subscription(
                self.store,
                {'route': 'cc_connect', 'cc_connect': {'project': 'research-bot', 'platform': 'feishu'}, 'destination': ''},
            )
        with self.assertRaises(Invalid):
            notifications.normalize_topic_subscription(self.store, {'route': 'empty-chan'})

    def test_public_private_dual_routing_and_role_trimming(self):
        work.record_observed_web_base(self.store, 'https://lab.team.example')
        alice_dm = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_dm'},
            owner='alice',
        )
        team_grp = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_team_sync:root:om_root1'},
            owner='lead',
        )
        with work.transaction(self.store) as db:
            tl = timelines.create(db, title='Stage2 蒸馏探索', owner='alice')
        root_goal = work_goals.save_goal(
            self.store,
            {'key': 'distill-root', 'title': '模型联合蒸馏目标', 'group_route': team_grp['route']},
            True,
        )['goal']
        sub_goal = work_goals.save_goal(
            self.store,
            {'key': 'distill-s2', 'title': 'Stage2 子项', 'parent_goal_id': root_goal['id'], 'timeline_ids': [tl['id']]},
            True,
        )['goal']
        self.assertEqual(sub_goal['root_id'], root_goal['id'])

        topic_meta = {
            'timeline_id': tl['id'],
            'title': 'Stage2 蒸馏探索',
            'owner': 'alice',
            'subscription': {'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
        }

        # 1) Personal P1 completion -> ONLY owner DM, 0 group messages
        self._clear_sent()
        res_done = notifications.deliver_topic_notice(
            self.store,
            topic_meta,
            {'id': 'n-done', 'kind': 'complete', 'message': '📦 [阶段收官 100%] Stage2 蒸馏探索 全部完成'},
        )
        self.assertEqual(res_done['status'], 'sent')
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        self.assertIn('feishu:ou_alice_dm', sent[0]['argv'])

        # 2) New Champion with linked Goal group_route -> ONLY 1 public card to group_route (@alice), 0 duplicate DM!
        self._clear_sent()
        res_champ = notifications.deliver_topic_notice(
            self.store,
            topic_meta,
            {
                'id': 'n-champ',
                'kind': 'champion',
                'message': '🏆 [新擂主 +2.8%] Stage2 蒸馏探索 · coverage_first 刷新 F1 0.842 (护栏 ✓)\n关键增益：vs baseline +0.023\n💬 原地回复：回「查日志」看详情 [ref:c-123456]',
            },
        )
        self.assertEqual(res_champ['status'], 'sent')
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        self.assertIn('feishu:oc_team_sync:root:om_root1', sent[0]['argv'])
        first_line = sent[0]['body'].splitlines()[0]
        self.assertIn('@alice', first_line)
        self.assertNotIn('[ref:', sent[0]['body'])
        self.assertNotIn('💬', sent[0]['body'])

        # 3) Public upstream P0 degradation (blast_radius > 0) -> Owner DM gets [ref:...] controls; Group gets 3-line control-free warning!
        self._clear_sent()
        res_deg = notifications.deliver_topic_notice(
            self.store,
            topic_meta,
            {
                'id': 'n-deg',
                'kind': 'public_degradation',
                'blast_radius': 2,
                'message': (
                    '🟠 [质量退化 67.6%] Stage2 蒸馏探索 (@alice) · 32.4% 格式回退\n'
                    '根因与态势：schema fallback 跌穿 80% 红线；16 分片停滞 >45m\n'
                    '爆炸半径：下游 2 项蒸馏存在脏数据风险（勿拉取 latest: r5_ablation）\n'
                    '💬 原地回复：回「查日志」取栈底与补跑命令｜回「休眠」静默本事故 [ref:c-998877]'
                ),
            },
        )
        self.assertEqual(res_deg['status'], 'sent')
        sent = self._sent_messages()
        self.assertEqual(len(sent), 2)
        by_dest = {m['argv'][m['argv'].index('--session') + 1]: m['body'] for m in sent}
        dm_body = by_dest['feishu:ou_alice_dm']
        grp_body = by_dest['feishu:oc_team_sync:root:om_root1']
        self.assertIn('[ref:c-998877]', dm_body)
        self.assertIn('?focus=diagnosis', dm_body)
        self.assertNotIn('[ref:', grp_body)
        self.assertNotIn('💬', grp_body)
        self.assertLessEqual(len(grp_body.splitlines()), 3)

    def test_notify_cc_connect_triple_fix_and_receipt_backoff_vs_circuit_breaker(self):
        script = str(SCRIPTS / 'notify_cc_connect.py')

        # Fix ① & ②: notification_id (no 'id') + lockscreen_text=True -> no KeyError('id'), no double title/link
        self._clear_sent()
        lockscreen_payload = {
            'notification_id': 'cnotice-only-nid',
            'title': '会被重复拼接的旧标题',
            'message': (
                '🔴 [停摆 6h38m] 1M 蒸馏实验 (@alice) · 缺权重报错退出\n'
                '根因：[FileNotFoundError] Missing checkpoint step-4000\n'
                '直达诊断：https://lab.team.example/#work/timelines/timeline-1?focus=diagnosis\n'
                '💬 原地回复：回「查日志」取栈底与补跑命令 [ref:c-112233]'
            ),
            'web_url': 'https://lab.team.example/#work/timelines/timeline-1?focus=diagnosis',
            'compare_url': 'https://lab.team.example/#work/compare?tag=distill',
            'format': 'lockscreen',
            'lockscreen_text': True,
            'outlet': {'identity': 'research-bot', 'destination': 'feishu:ou_alice'},
        }
        proc = subprocess.run(
            [sys.executable, script, '--executable', str(self.cli)],
            input=json.dumps(lockscreen_payload),
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        receipt = json.loads(proc.stdout)
        self.assertTrue(receipt['delivered'])
        self.assertEqual(receipt['reference'], 'cnotice-only-nid')
        body = self._sent_messages()[0]['body']
        self.assertNotIn('会被重复拼接的旧标题', body)
        self.assertNotIn('专题对比：', body)
        self.assertEqual(body.count('https://lab.team.example/#work/timelines/timeline-1?focus=diagnosis'), 1)
        self.assertEqual(len(body.splitlines()), 4)

        # Fix ③: empty destination="" -> definite not_sent=True before send
        empty_dest_proc = subprocess.run(
            [sys.executable, script, '--executable', str(self.cli)],
            input=json.dumps({'notification_id': 'cnotice-empty', 'message': 'hello', 'outlet': {'identity': 'research-bot', 'destination': ''}}),
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertNotEqual(empty_dest_proc.returncode, 0)
        err_receipt = json.loads(empty_dest_proc.stdout)
        self.assertFalse(err_receipt['delivered'])
        self.assertTrue(err_receipt['not_sent'])

        # Receipt safety in deliver_topic_notice: 1m->5m->30m backoff for not_sent, circuit-breaker for delivery_unknown
        alice_dm = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice'},
            owner='alice',
        )
        topic_meta = {
            'timeline_id': 'timeline-r1',
            'title': '测试课题',
            'owner': 'alice',
            'subscription': {'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
        }
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            for attempt_idx, expected_delay in enumerate((60, 300, 1800)):
                t0 = time.time()
                r = notifications.deliver_topic_notice(
                    self.store,
                    topic_meta,
                    {'id': f'retry-{attempt_idx}', 'kind': 'p0', 'attempt': attempt_idx, 'message': '🔴 [停摆] 测试故障'},
                )
                self.assertEqual(r['status'], 'failed')
                self.assertTrue(r['retryable_not_sent'])
                self.assertGreaterEqual(r['next_retry_at'], t0 + expected_delay - 2)
            exhausted = notifications.deliver_topic_notice(
                self.store,
                topic_meta,
                {'id': 'retry-3', 'kind': 'p0', 'attempt': 3, 'message': '🔴 [停摆] 测试故障'},
            )
            self.assertEqual(exhausted['status'], 'failed')
            self.assertFalse(exhausted['retryable_not_sent'])

        with patch.dict(os.environ, {'FAKE_CC_MODE': 'eof'}):
            unk = notifications.deliver_topic_notice(
                self.store,
                topic_meta,
                {'id': 'unk-1', 'kind': 'p0', 'attempt': 0, 'message': '🔴 [停摆] 发送后断连'},
            )
            self.assertEqual(unk['status'], 'delivery_unknown')
            self.assertFalse(unk['retryable_not_sent'])

    def test_native_run_15m_pre_burn_soft_gate_auto_release_and_event_controls(self):
        work.record_observed_web_base(self.store, 'https://lab.team.example')
        bp, impls = _minimal_compute_loop()
        loop_key = self.store.publish(bp, impls)['key']
        alice_ctx = {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_gate'}

        # Case A: 15m (900s) soft gate holds task, sends ⏭ preview card, and auto-releases after 900s!
        self._clear_sent()
        started = work.start_run(
            self.store,
            {
                'request_id': 'req-gate-auto',
                'key': loop_key,
                'title': '双路决策实验',
                'created_by': 'alice',
                'chat_context': alice_ctx,
                'pre_burn_gate': {'enabled': True, 'seconds': 900, 'gpu_label': '16×GPU', 'why_pivoted': 'R6 长尾召回见顶'},
            },
        )
        run_id = started['run_id']
        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)

        held_run = self.store.get(run_id)
        self.assertEqual(held_run['tasks']['r1']['status'], 'held')
        gate_info = timelines.active_soft_gate(held_run)
        self.assertIsNotNone(gate_info)
        self.assertTrue(gate_info['ref'].startswith('r-'))
        self.assertIn('/gate-r1', gate_info['ref'])
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        self.assertIn('⏭ [15m 后上卡 16×GPU]', sent[0]['body'])
        self.assertIn(f"[ref:{gate_info['ref']}]", sent[0]['body'])
        self.assertIn('?focus=next-move', sent[0]['body'])

        # Advance time past expires_at -> auto-releases without hanging overnight!
        future_ts = gate_info['expires_at'] + 5.0
        with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=future_ts):
            self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)

        finished_run = self.store.get(run_id)
        self.assertEqual(finished_run['status'], 'completed')
        self.assertEqual(finished_run['hook_firings'][0]['status'], 'auto_released')

        # Case B: Web/CLI Run by alice auto-inherits owner_defaults DM, and adjust_gate event tweaks lr & releases immediately!
        started2 = work.start_run(
            self.store,
            {
                'request_id': 'req-gate-event',
                'key': loop_key,
                'title': '参数微调实验',
                'created_by': 'alice',
                'pre_burn_gate': {'enabled': True, 'seconds': 900},
            },
        )
        run2_id = started2['run_id']
        self.engine.timeline_runtime.tick(run2_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        run2 = self.store.get(run2_id)
        gate2 = timelines.active_soft_gate(run2)
        self.assertIsNotNone(gate2)

        # User replies "改 lr=0.0001" -> Agent sends adjust_gate event with ref
        self.tools.call(
            'send_event',
            {
                'run_id': run2_id,
                'event_id': 'ev-adjust-1',
                'name': 'adjust_gate',
                'key': gate2['ref'],
                'payload': {'parameters': {'lr': 0.0001}, 'release': True},
            },
        )
        self.engine.timeline_runtime.tick(run2_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        self.engine.timeline_runtime.tick(run2_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)

        done2 = self.store.get(run2_id)
        self.assertEqual(done2['status'], 'completed')
        self.assertEqual(done2['tasks']['r1']['spec']['parameters']['lr'], 0.0001)
        self.assertIn('0.0001', done2['completion']['reason'])

        # Case C: User replies "暂停" -> pause event intercepts soft gate and pauses Run before dispatch!
        started3 = work.start_run(
            self.store,
            {
                'request_id': 'req-gate-pause',
                'key': loop_key,
                'title': '拦截暂停实验',
                'created_by': 'alice',
                'pre_burn_gate': True,
            },
        )
        run3_id = started3['run_id']
        self.engine.timeline_runtime.tick(run3_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        gate3 = timelines.active_soft_gate(self.store.get(run3_id))
        self.tools.call(
            'send_event',
            {'run_id': run3_id, 'event_id': 'ev-pause-1', 'name': 'pause', 'key': gate3['ref'], 'payload': {}},
        )
        self.engine.timeline_runtime.tick(run3_id)
        paused3 = self.store.get(run3_id)
        self.assertEqual(paused3['status'], 'paused')
        self.assertEqual(len(paused3['executions']), 0)

    def test_morning_0930_cross_topic_digest_and_silent_when_no_changes(self):
        work.record_observed_web_base(self.store, 'https://lab.team.example')
        alice_dm = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_digest'},
            owner='alice',
        )
        tz = ZoneInfo('Asia/Shanghai')
        day1_0930 = datetime(2026, 12, 22, 9, 30, 15, tzinfo=tz).timestamp()

        # Topic 1: External Companion with 1 open P0 incident + 12 folded shard events
        with work.transaction(self.store) as db:
            tl1 = timelines.create(
                db,
                title='Teacher 批量推理',
                owner='alice',
                subscription={'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
            )
            comp1 = {
                'id': 'companion-teacher1',
                'title': 'Teacher 批量推理',
                'owner': 'alice',
                'path': str(self.root / 'teacher'),
                'timeline_id': tl1['id'],
                'status': 'watching',
                'subscription': {'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
                'active_incidents': {
                    'inc-1': {'id': 'inc-1', 'status': 'open', 'summary': '16 分片停滞 (valid 67.6%)'}
                },
                'digest_events': [{'at': day1_0930 - 3600, 'kind': 'shard_done', 'summary': f'shard-{i}'} for i in range(12)],
                'snapshot': {'overall_status': 'running', 'counts': {'running': 4}, 'last_activity_at': day1_0930 - 1800},
                'created_at': day1_0930 - 40000,
            }
            work.put(db, 'companion', comp1)
            timelines.link_companion(db, tl1['id'], comp1['id'], owner='alice', subscription=comp1['subscription'])

            # Topic 2: External Companion with recent champion + >2h prepared idle stage
            tl2 = timelines.create(
                db,
                title='Stage3 蒸馏准备',
                owner='alice',
                subscription={'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
            )
            comp2 = {
                'id': 'companion-stage3',
                'title': 'Stage3 蒸馏准备',
                'owner': 'alice',
                'path': str(self.root / 'stage3'),
                'timeline_id': tl2['id'],
                'status': 'watching',
                'subscription': {'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
                'active_incidents': {},
                'snapshot': {
                    'overall_status': 'prepared',
                    'north_star': {
                        'summary_text': '🏆 当前最优: r6_debate (F1 0.842, +2.8%)',
                        'champion': {'name': 'r6_debate', 'metric': 'F1', 'value': 0.842, 'delta_vs_baseline': '+2.8%', 'completed_at': day1_0930 - 7200},
                    },
                    'up_next': {'title': '24表/120万行', 'idle_seconds': 9000},
                    'last_activity_at': day1_0930 - 9000,
                },
                'created_at': day1_0930 - 50000,
            }
            work.put(db, 'companion', comp2)
            timelines.link_companion(db, tl2['id'], comp2['id'], owner='alice', subscription=comp2['subscription'])

            # Topic 3: Native Timeline with recent entry progress
            tl3 = timelines.create(
                db,
                title='原生路由调优',
                owner='alice',
                subscription={'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True},
            )
            timelines.append(db, tl3['id'], 'p1', '完成 R4 基线对齐评测', 'progress', actor='agent')
            db.execute(
                "UPDATE work_entries SET document=json_set(document,'$.at',?) WHERE timeline_id=? AND key='p1'",
                (day1_0930 - 1200, tl3['id']),
            )

        # Check list_timelines clean metadata enrichment (no raw 'mode · training_dir' dump!)
        listed = timelines.list_timelines(self.store)
        by_tid = {item['id']: item for item in listed['timelines']}
        self.assertEqual(by_tid[tl1['id']]['companion_id'], 'companion-teacher1')
        self.assertTrue(by_tid[tl1['id']]['subscribed'])
        self.assertIn('alice', by_tid[tl1['id']]['subscription_label'])
        self.assertIn('67.6%', by_tid[tl1['id']]['top_anomaly'])
        self.assertIn('F1 0.842', by_tid[tl2['id']]['progress']['text'])

        # Fire Day 1 09:30 digest -> aggregates all 3 topics into ONE single <=5-line card!
        self._clear_sent()
        outcomes = work.dispatch_morning_digests(self.engine, now=day1_0930, timezone_name='Asia/Shanghai')
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]['status'], 'sent')
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        digest_body = sent[0]['body']
        self.assertIn('🌅 [早间巡检 12/22]', digest_body)
        self.assertIn('Teacher 批量推理', digest_body)
        self.assertIn('Stage3 蒸馏准备', digest_body)
        self.assertIn('https://lab.team.example/#work/overview?filter=attention', digest_body)
        self.assertLessEqual(len(digest_body.splitlines()), 5)

        # Re-ticking 1 minute later must NOT re-send
        self.assertEqual(work.dispatch_morning_digests(self.engine, now=day1_0930 + 60, timezone_name='Asia/Shanghai'), [])
        self.assertEqual(len(self._sent_messages()), 1)

        # Day 2 09:30: incident is dormant/resolved, stage3 completed >24h ago, 0 new 24h events -> 100% SILENT!
        with work.transaction(self.store) as db:
            c1 = work.get(db, 'companion', 'companion-teacher1')
            c1['active_incidents']['inc-1']['status'] = 'dormant'
            c1['snapshot']['overall_status'] = 'completed'
            c1['snapshot']['counts'] = {'running': 0}
            work.put(db, 'companion', c1)
            c2 = work.get(db, 'companion', 'companion-stage3')
            c2['snapshot']['overall_status'] = 'completed'
            c2['snapshot']['up_next'] = None
            work.put(db, 'companion', c2)

        self._clear_sent()
        day2_0930 = datetime(2026, 12, 23, 9, 30, 15, tzinfo=tz).timestamp()
        outcomes_day2 = work.dispatch_morning_digests(self.engine, now=day2_0930, timezone_name='Asia/Shanghai')
        self.assertEqual(len(outcomes_day2), 1)
        self.assertEqual(outcomes_day2[0]['status'], 'silent')
        self.assertEqual(len(self._sent_messages()), 0)
        with self.store.connection() as db:
            saved_state = work.get(db, 'morning_digest_state', alice_dm['route'])
        self.assertEqual(saved_state['last_checked_at'], day2_0930)
        self.assertEqual(saved_state['last_outcome'], 'silent_no_changes')

    def test_call_py_injects_chat_context_and_owner_for_watch_and_bind_tools(self):
        import call as client
        from tests.runtime_fixture import client_work

        self.profile_file.write_text(json.dumps({'user_name': 'alice'}), encoding='utf-8')
        feishu_env = {'CC_PROJECT': 'research-bot', 'CC_SESSION_KEY': 'feishu:ou_alice_demo'}

        for tool, args_payload in (
            ('manage_monitor', {'action': 'watch_dir', 'path': '/tmp/exp'}),
            ('manage_monitor', {'action': 'subscribe_dir', 'companion_id': 'companion-1'}),
            ('manage_timeline', {'action': 'bind_chat'}),
            ('manage_timeline', {'action': 'subscribe', 'timeline_id': 'timeline-1'}),
        ):
            captured = []

            def fake_fetch(url, data=None, **kwargs):
                if data is None:
                    return {'workspace_id': 'ws-test'}
                captured.append(json.loads(data))
                return {'ok': True}

            argv = ['call.py', tool, '--url', 'http://team.example:8765', '--arguments', json.dumps(args_payload)]
            with (
                client_work('http://team.example:8765', [('timeline', 'timeline-1')]),
                patch.object(sys, 'argv', argv),
                patch.object(sys, 'stdout', new_callable=StringIO),
                patch.dict(os.environ, feishu_env),
                patch.object(client, 'fetch', side_effect=fake_fetch),
            ):
                with self.assertRaises(SystemExit) as ex:
                    client.main()
                self.assertEqual(ex.exception.code, 0)
            self.assertEqual(len(captured), 1)
            sent_args = captured[0]['arguments']
            self.assertEqual(sent_args['owner'], 'alice')
            self.assertEqual(
                sent_args['chat_context'],
                {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_demo'},
            )

    def test_native_run_outbox_backoff_and_command_release_gate_without_firing_id(self):
        bp, impls = _minimal_compute_loop('gate-cmd-loop')
        loop_key = self.store.publish(bp, impls)['key']
        dm = communication_conversations.remember_owner_session(
            self.store,
            {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_cmd'},
            owner='alice',
        )

        # Verify sender_for directly resolves conversation:<binding_id>
        resolved_route, sender_cfg = notifications.sender_for(self.store, {'settings': {}}, dm['route'])
        self.assertEqual(resolved_route, dm['route'])
        self.assertEqual(sender_cfg['destination'], 'feishu:ou_alice_cmd')

        # Start Run while cc-connect is offline: soft_gate notification gets NotSent -> stays pending with 1m next_retry_at!
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            started = work.start_run(
                self.store,
                {
                    'request_id': 'req-outbox-backoff',
                    'key': loop_key,
                    'title': '回执退避与命令放行测试',
                    'created_by': 'alice',
                    'pre_burn_gate': {'enabled': True, 'seconds': 900},
                },
            )
            run_id = started['run_id']
            self.engine.timeline_runtime.tick(run_id)
            for f in list(self.engine.futures):
                f.result(timeout=10)

        after_offline = self.store.get(run_id)
        n0 = after_offline['notifications'][0]
        self.assertEqual(n0['status'], 'pending')
        self.assertTrue(n0['retryable_not_sent'])
        self.assertGreater(n0['next_retry_at'], time.time() + 45)

        # Release soft gate via command_in_run with hook_firing=None and parameter override
        self._clear_sent()
        self.engine.timeline_runtime.command(run_id, 'release_gate', hook_firing=None, parameters={'lr': 0.0005})
        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        self.engine.timeline_runtime.tick(run_id)
        for f in list(self.engine.futures):
            f.result(timeout=10)

        done_run = self.store.get(run_id)
        self.assertEqual(done_run['status'], 'completed')
        self.assertEqual(done_run['tasks']['r1']['spec']['parameters']['lr'], 0.0005)
        self.assertIn('0.0005', done_run['completion']['reason'])

    def test_bind_owner_chat_auto_protects_native_runs_and_work_goals_rejects_empty_destination_group_route(self):
        from loop_anything.runtime import companion_watch
        from loop_anything.runtime.model import Invalid

        # 1. work_goals rejects saving a group_route pointing to a cc_connect channel with empty destination=""
        self.store.notification_channels({
            'agent-bot-empty': {
                'label': 'Agent Bot Mapping',
                'destination': '',
                'cc_connect': {'project': 'research-bot', 'platform': 'feishu'},
            },
        })
        with self.assertRaises(Invalid) as ctx_goal:
            self.tools.call('goals', {
                'action': 'save',
                'key': 'goal-empty-dest',
                'title': '空出口拦截测试目标',
                'group_route': 'agent-bot-empty',
            })
        self.assertIn('destination', str(ctx_goal.exception))

        # 2. Start an unsubscribed faulted native Loop Run owned by 'alice', a running native Run owned by 'bob', and a completed Run owned by 'alice'
        bp_ok, impls_ok = _minimal_compute_loop('native-bind-ok')
        key_ok = self.store.publish(bp_ok, impls_ok)['key']

        bp_fail, impls_fail = _minimal_compute_loop('native-bind-fail')
        impls_fail['train']['options']['script']['command'] = [
            sys.executable, '-c', 'import sys; sys.stderr.write("RuntimeError: CUDA out of memory on GPU 3\\n"); sys.exit(1)',
        ]
        key_fail = self.store.publish(bp_fail, impls_fail)['key']

        alice_fault_run = work.start_run(self.store, {
            'request_id': 'req-bind-alice-fault',
            'key': key_fail,
            'title': 'Alice 原生训练故障课题',
            'created_by': 'alice',
        })
        bob_running_run = work.start_run(self.store, {
            'request_id': 'req-bind-bob-gate',
            'key': key_ok,
            'title': 'Bob 在途课题',
            'created_by': 'bob',
            'pre_burn_gate': {'enabled': True, 'seconds': 900},
        })
        alice_done_run = work.start_run(self.store, {
            'request_id': 'req-bind-alice-done',
            'key': key_ok,
            'title': 'Alice 已完结课题',
            'created_by': 'alice',
        })

        for rid in (alice_fault_run['run_id'], bob_running_run['run_id'], alice_done_run['run_id']):
            self.engine.timeline_runtime.tick(rid)
            for f in list(self.engine.futures):
                f.result(timeout=10)
            self.engine.timeline_runtime.tick(rid)
            for f in list(self.engine.futures):
                f.result(timeout=10)

        self.assertEqual(self.store.get(alice_fault_run['run_id'])['tasks']['r1']['status'], 'fault')
        self.assertEqual(self.store.get(alice_done_run['run_id'])['status'], 'completed')

        # 3. Alice sends "绑定" in Feishu DM -> auto-binds Alice's faulted native Run Timeline + pushes 1 synthesized open-fault status card!
        self._clear_sent()
        bound = self.tools.call('manage_timeline', {
            'action': 'bind_chat',
            'owner': 'alice',
            'chat_context': {
                'platform': 'feishu',
                'entry_project': 'research-bot',
                'session_key': 'feishu:ou_alice_bind_native',
            },
        })
        self.assertTrue(bound['bound'])
        bound_tl_ids = [t['timeline_id'] for t in bound['bound_topics']]
        self.assertIn(alice_fault_run['timeline_id'], bound_tl_ids)
        self.assertNotIn(bob_running_run['timeline_id'], bound_tl_ids)
        self.assertNotIn(alice_done_run['timeline_id'], bound_tl_ids)

        # Active Run notification_conversation_id & Timeline subscription are synced!
        updated_fault_run = self.store.get(alice_fault_run['run_id'])
        self.assertEqual(updated_fault_run['notification_conversation_id'], bound['binding']['binding_id'])
        self.assertEqual(updated_fault_run['settings']['notification_route'], 'user')
        topic_view = companion_watch.read_unified_topic(self.store, alice_fault_run['timeline_id'], engine=self.engine)
        self.assertTrue(topic_view['subscription']['subscribed'])
        self.assertEqual(topic_view['subscription']['preset'], 'core')

        # Exactly 1 open-fault status reminder card pushed with root cause & [ref:r-...] command!
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        self.assertIn('🔴 [绑定现状汇总] Alice 原生训练故障课题', sent[0]['body'])
        self.assertIn('CUDA out of memory', sent[0]['body'])
        self.assertIn('[ref:r-', sent[0]['body'])

        # Re-binding or re-subscribing to the same DM must NOT duplicate the open-fault snapshot push!
        self._clear_sent()
        self.tools.call('manage_timeline', {
            'action': 'subscribe',
            'timeline_id': alice_fault_run['timeline_id'],
            'route': bound['route'],
            'preset': 'core',
        })
        self.assertEqual(len(self._sent_messages()), 0)


if __name__ == '__main__':
    unittest.main()
