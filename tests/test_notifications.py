"""Consolidated cc-connect bridge, conversation/group notification routing, persistent wait/reply notifications, and unified 2026-12-22 topic notification tests."""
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

from loop_anything.interfaces.agent_tasks import RunTools, change_task_in_run
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import (
    cc_connect,
    communication_conversations,
    companion_watch,
    engine as engine_mod,
    goal_notices,
    notifications,
    timelines,
    work,
    work_goals,
)
from loop_anything.runtime.communication import service as comm_service
from loop_anything.runtime.communication_conversations import bot_binding, from_source, resolve
from loop_anything.runtime.communication_notifications import deliver as deliver_comm_notifications
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.notifications import NotificationNotSent, deliver_command, enqueue, sender_for
from loop_anything.runtime.store import Store
from loop_anything.runtime.team_transport import connect as team_connect
from loop_anything.runtime.timeline_runtime import agent_exited
from tests.runtime_fixture import RuntimeFixture, client_work, runtime_run, task_spec

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/loop-anything-platform/scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import cc_connect_context as bridge
import notify_cc_connect as adapter


def _setup_notification_groups(case):
    """Self-contained replacement for communication_helpers.notification_groups."""
    cfg = case.a.config('team', link=str(case.root / 'nas'), create=True)['configuration']
    gid = next(iter(cfg['groups']))
    for comm in (case.b, case.c):
        comm.config('team', link=str(case.root / 'nas'))
    team_connect(case.a.settings()['groups'][gid]).put('members/notification-fixture.json', {
        'instance_id': 'notification-fixture', 'revision': 'fixture', 'updated_at': 0,
        'agents': [{'id': 'papers', 'instance_id': 'notification-fixture', 'name': 'Notification fixture',
                    'description': 'Return notification test result', 'enabled': True}],
    })
    return gid


def _minimal_compute_loop(loop_id='exp-loop'):
    bp = {
        'id': loop_id,
        'name': '通用实验闭环',
        'version': '1',
        'handbook': {'instructions': 'Run reproducible generic experiments.'},
        'entry': 'train',
        'seed': {
            'id': 'r1', 'node': 'train', 'round': 'r1',
            'inputs': {}, 'parameters': {'lr': 0.0002, 'batch_size': 32},
            'outputs': {'metrics': {'id': 'train.metrics'}},
        },
        'records': {
            'train.metrics': {'type': 'object', 'properties': {'f1': {'type': 'number'}}, 'required': ['f1']},
        },
        'nodes': {
            'train': {
                'label': '训练与评测', 'instructions': 'Train model and output evaluation metrics.',
                'inputs': {}, 'outputs': {'metrics': {'record_type': 'train.metrics'}},
                'parameter_schema': {'type': 'object', 'properties': {'lr': {'type': 'number'}, 'batch_size': {'type': 'integer'}, 'rationale': {'type': 'string'}}},
                'readout': [{'path': 'outputs.metrics.f1', 'label': 'F1'}],
            },
        },
        'completion_rule': None,
    }
    implementations = {
        'train': {
            'options': {
                'script': {
                    'kind': 'command',
                    'command': [
                        sys.executable, '-c',
                        'import json,sys; req=json.load(sys.stdin); print(json.dumps({"event":"completed","envelope":{"outputs":{"metrics":{"f1":0.842}},"settings":{"termination_signal":"done:"+str(req["parameters"].get("lr"))}}}))',
                    ],
                },
            },
            'default': 'script',
        },
    }
    return bp, implementations


class CCConnectAndAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'identity'))
        env.start()
        self.addCleanup(env.stop)
        self.tools = PlatformTools(Store(self.root / 'a.db'))
        self.other = PlatformTools(Store(self.root / 'b.db'))
        self.config = self.root / 'bridge.toml'
        self.capture = self.root / 'sent.json'
        self.cli = self.root / 'cc-connect'
        self.cli.write_text(
            f'#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n'
            f'Path({str(self.capture)!r}).write_text(json.dumps({{"args":sys.argv[1:],"body":sys.stdin.read()}}))\n'
        )
        self.cli.chmod(0o700)
        self.write_config()

    def write_config(self, extra='', options='thread_isolation=true'):
        self.config.write_text(
            'data_dir=' + json.dumps(str(self.root / 'actual-data')) + '\n'
            + ''.join(
                f'\n[[projects]]\nname={json.dumps(name)}\n[[projects.platforms]]\ntype="feishu"\n'
                f'[projects.platforms.options]\napp_id="app"\napp_secret="SECRET-DO-NOT-EXPOSE"\n{options}\n'
                for name in ('entry', 'papers')
            ) + extra
        )

    def connect(self):
        return self.tools.call('notifications_config', {
            'action': 'configure_cc_connect', 'revision': 0,
            'connection': {'executable': str(self.cli), 'config_path': str(self.config)},
        })

    def test_machine_shared_discovery_bot_mapping_send_and_secret_redaction(self):
        with self.assertRaises(Invalid):
            self.tools.call('notifications_config', {'action': 'configure_cc_connect', 'revision': 0, 'connection': {'executable': str(self.cli)}})
        comm = comm_service(self.tools.store)
        pre_entry = from_source(comm, {'platform': 'feishu', 'entry_project': 'entry', 'session_key': 'opaque'})
        self.assertIn('configure_cc_connect', resolve(comm, pre_entry['id'], include_sender=True)['sender']['configuration_error'])

        info = self.connect()
        self.assertEqual(info, self.other.call('notifications_config', {'action': 'read_cc_connect'}))
        self.assertEqual(len(info['bots']), 2)
        self.assertNotIn('SECRET', json.dumps(info))

        bot = {'project': 'papers', 'platform': 'feishu'}
        self.tools.call('communication', {'action': 'config', 'operation': 'agent', 'agent_id': 'papers', 'agent': {
            'name': 'Papers', 'description': 'Confirmed research assistant',
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']}, 'notification_bot': bot,
        }})
        mapped = bot_binding(comm, comm.settings()['agents']['papers'], freeze=True)
        self.assertEqual(mapped['identity'], 'papers')
        self.assertNotIn('command', mapped)

        ctx = {'platform': 'feishu', 'entry_project': 'entry', 'session_key': 'feishu:chat:root:root-message'}
        self.tools.call('notifications_config', {'action': 'set_channels', 'revision': 0, 'channels': {'updates': {'cc_connect': bot, 'destination': ctx['session_key']}}})
        _, sender_cfg = sender_for(self.tools.store, {'settings': {}}, 'updates')
        payload = {
            'id': 'ntc-internal', 'run_id': 'run-1234', 'title': '主动学习方案', 'message': '第 5 轮完成，F1 0.906',
            'web_url': 'http://team.example/#work/timelines/tl-1',
            'compare_url': 'http://team.example/#work/compare?tag=benchmark',
            'outlet': sender_cfg,
        }
        res = subprocess.run(sender_cfg['command'], input=json.dumps(payload), text=True, capture_output=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)
        sent = json.loads(self.capture.read_text())
        self.assertEqual(sent['args'], ['send', '--project', 'papers', '--session', ctx['session_key'], '--data-dir', str(self.root / 'actual-data'), '--stdin'])
        self.assertIn('查看进展：http://team.example/#work/timelines/tl-1', sent['body'])
        self.assertIn('专题对比：http://team.example/#work/compare?tag=benchmark', sent['body'])
        self.assertNotIn('ntc-internal', sent['body'])

        # Removed/broken config does not block delivery or leak secrets
        self.config.write_text('app_secret = SECRET-DO-NOT-EXPOSE invalid syntax')
        bad_info = self.tools.call('notifications_config', {'action': 'read_cc_connect'})
        self.assertIn('error', bad_info)
        self.assertNotIn('SECRET', json.dumps(bad_info))

    def test_adapter_error_classification_and_client_chat_context_forwarding(self):
        # 1. Definite unsent (socket missing/refused, project missing, bot outside chat 230002) vs unknown (EOF, reset, 999999)
        errors = {
            'Error: cc-connect is not running (socket not found: /data/run/api.sock)': True,
            'Error: failed to connect: Post "http://unix/send": dial unix /data/run/api.sock: connect: connection refused': True,
            'Error: project "removed-bot" not found': True,
            'Error: feishu: reply failed code=230002 msg=Bot/User can NOT be out of the chat.': True,
            'Error: feishu: reply failed code=999999 msg=unknown failure': False,
            'Error: failed to connect: Post "http://unix/send": EOF': False,
        }
        payload = {'id': 'n', 'message': 'result', 'outlet': {'identity': 'helper', 'destination': 'feishu:chat:root:msg'}}
        for err_msg, expected_unsent in errors.items():
            with patch.object(sys, 'argv', ['adapter']), patch.object(sys, 'stdin', StringIO(json.dumps(payload))), \
                 patch.object(sys, 'stdout', new_callable=StringIO) as out, \
                 patch.object(adapter.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', err_msg)):
                with self.assertRaises(SystemExit):
                    adapter.main()
                self.assertEqual(json.loads(out.getvalue())['not_sent'], expected_unsent, err_msg)
                if expected_unsent:
                    with self.assertRaises(NotificationNotSent):
                        deliver_command({'command': ['adapter']}, payload, lambda *_a: subprocess.CompletedProcess([], 2, out.getvalue(), ''))

        # 2. Client call.py carries CC_PROJECT/CC_SESSION_KEY only on top-level creation calls, never probing local bridge
        import call as call_client
        for tool, base, extra, expect_ctx in (
            ('collaborate', {'action': 'request'}, {}, True),
            ('start_run', {}, {}, True),
            ('start_run', {}, {'notification_route': 'workspace'}, False),
            ('collaborate', {'action': 'request'}, {'source': {'run_id': 'run-a'}}, False),
            ('control_run', {'action': 'submit_request', 'request_id': 'r1', 'run_id': 'existing-run', 'operation': 'command', 'arguments': {'action': 'pause'}}, {}, False),
        ):
            calls = []
            argv = ['call', tool, '--url', 'http://remote.example:1', '--arguments', json.dumps(dict(message='help', **base, **extra) if tool != 'control_run' else base)]
            with client_work('http://remote.example:1', [('run', 'run-a'), ('run', 'existing-run')]), \
                 patch.object(sys, 'argv', argv), patch.object(sys, 'stdout', new_callable=StringIO), \
                 patch.dict(os.environ, {'CC_PROJECT': 'entrance', 'CC_SESSION_KEY': 'feishu:oc_chat:ou_user', 'PATH': ''}), \
                 patch.object(bridge, 'catalog', side_effect=AssertionError('Client must not probe bridge')), \
                 patch.object(call_client, 'fetch', side_effect=lambda u, data=None, **k: {'workspace_id': 'test-workspace'} if data is None else (calls.append(json.loads(data)) or {'ok': True})):
                with self.assertRaises(SystemExit) as ex:
                    call_client.main()
                self.assertEqual(ex.exception.code, 0)
            self.assertEqual('chat_context' in calls[0]['arguments'], expect_ctx)


class ConversationAndGroupNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'identity'))
        env.start()
        self.addCleanup(env.stop)
        self.engines = [Engine(Store(self.root / f'{n}.db')) for n in ('a', 'b', 'c')]
        for e in self.engines:
            self.addCleanup(e.close)
        self.a, self.b, self.c = [e.communication for e in self.engines]

    def agent(self, comm, ident='papers', groups=(), local=True):
        comm.config('agent', agent_id=ident, task_confirmed=True, agent={
            'name': '论文助手', 'description': '查论文', 'capabilities': ['papers'],
            'local': local, 'groups': list(groups),
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
        })

    def cycle(self, predicate, timeout=15):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            for cm in (self.a, self.b, self.c):
                cm.last_scan = 0
                cm.tick()
            if predicate():
                return
            time.sleep(0.01)
        self.fail('Notification cycle timed out')

    def entry(self, private=False):
        session = 'feishu:oc_chat:ou_user' if private else 'feishu:oc_chat:root:om_topic'
        return from_source(self.a, {
            'platform': 'feishu', 'chat_id': 'oc_chat', 'chat_type': 'p2p' if private else 'group',
            'session_key': session, 'thread_root': None if private else 'om_topic', 'entry_project': 'entrance',
        })['id']

    def test_conversation_routing_presend_fallback_and_nested_inheritance(self):
        def fake_sender(bot, destination=''):
            return {'command': [sys.executable, '-c', 'pass'], 'channel': 'cc-connect', 'identity': bot['project'], 'destination': destination, 'timeout': 60}

        with patch('loop_anything.runtime.cc_connect.sender', side_effect=fake_sender), \
             patch('loop_anything.runtime.cc_connect.validate_bot', return_value=None):
            gid = _setup_notification_groups(self)
            self.c.store.notification_channels({'bot': {'channel': 'cc-connect', 'identity': 'papers-bot', 'destination': 'unused', 'command': [sys.executable, '-c', 'pass']}}, revision=0)
            self.agent(self.c, groups=[gid])
            self.c.config('agent', agent_id='papers', agent={'notification_bot': {'project': 'papers-bot', 'platform': 'feishu'}})
            for cm in (self.a, self.b, self.c):
                cm.last_scan = 0
                cm.scan()

            def complete_req(conv_id, **extra):
                rid = self.a.request(dict(location='group', group_id=gid, agent_id='papers', instance_id=self.c.settings()['instance_id'],
                                          message='original body', conversation_id=conv_id, **extra))['request']['id']
                with self.a.transaction() as db:
                    r = self.a.get(rid, db)
                    r.update(state='completed', executor=self.c.settings()['instance_id'], result={'answer': 42})
                    self.a.save(db, r)
                return rid

            # 1. P2P uses entry bot; group uses agent bot in exact topic; definite not_sent falls back to entry bot, unknown TimeoutError does NOT!
            sent = []

            def ok_send(cmd, text, *_a):
                sent.append(json.loads(text))
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'delivered': True}), '')

            with patch('loop_anything.runtime.host_runtime.run_command', side_effect=ok_send):
                priv_id = complete_req(self.entry(True))
                self.cycle(lambda: self.a.get(priv_id).get('notifications', [{}])[-1].get('status') == 'delivered')
                self.assertEqual(sent[-1]['outlet']['identity'], 'entrance')

                grp_id = complete_req(self.entry(False))
                self.cycle(lambda: self.a.get(grp_id).get('notifications', [{}])[-1].get('status') == 'delivered')
                self.assertEqual((sent[-1]['outlet']['identity'], sent[-1]['outlet']['destination']), ('papers-bot', 'feishu:oc_chat:root:om_topic'))

            def reject_agent_bot(cmd, text, *a):
                p = json.loads(text)
                if p['outlet']['identity'] == 'papers-bot':
                    return subprocess.CompletedProcess(cmd, 2, json.dumps({'delivered': False, 'not_sent': True, 'error': 'not in chat'}), '')
                return ok_send(cmd, text, *a)

            sent.clear()
            with patch('loop_anything.runtime.host_runtime.run_command', side_effect=reject_agent_bot):
                fb_id = complete_req(self.entry(False))
                self.cycle(lambda: self.a.get(fb_id).get('notifications', [{}])[-1].get('status') == 'delivered')
            self.assertEqual((len(sent), sent[0]['outlet']['identity'], self.a.get(fb_id)['notifications'][0]['routing']['reason']),
                             (1, 'entrance', 'entry_bot_fallback'))

            sent.clear()
            with patch('loop_anything.runtime.host_runtime.run_command', side_effect=lambda c, t, *a: (sent.append(json.loads(t)), (_ for _ in ()).throw(TimeoutError('unknown')))):
                unk_id = complete_req(self.entry(False))
                self.cycle(lambda: self.a.get(unk_id).get('notifications', [{}])[-1].get('status') == 'fault')
            self.assertEqual((len(sent), sent[-1]['outlet']['identity']), (1, 'papers-bot'))

            # 2. Nested remote assistance inherits original conversation (ignoring forged chat_context) unless explicit notification_route is set; Run creation captures sender
            conv = self.entry(False)
            pid = self.a.request({'location': 'group', 'group_id': gid, 'agent_id': 'papers', 'instance_id': 'notification-fixture', 'message': 'p', 'conversation_id': conv})['request']['id']
            with self.a.transaction() as db:
                p_row = self.a.get(pid, db)
                p_row.update(executor=self.b.settings()['instance_id'], state='running')
                self.a.save(db, p_row)
            with self.b.transaction() as db:
                self.b.save(db, dict(p_row, worker_token='w'))
            inherited = self.b.worker_call(pid, 'w', 'collaborate', {
                'action': 'request', 'location': 'group', 'agent_id': 'papers', 'instance_id': 'notification-fixture',
                'message': 'c', 'conversation_id': 'forged', 'chat_context': {'platform': 'feishu', 'entry_project': 'forged', 'session_key': 'feishu:wrong'},
            })['request']
            self.assertEqual(inherited['notification_conversation'], p_row['notification_conversation'])
            explicit = self.b.worker_call(pid, 'w', 'collaborate', {
                'action': 'request', 'location': 'group', 'agent_id': 'papers', 'instance_id': 'notification-fixture',
                'message': 'quiet', 'notification_route': 'workspace',
            })['request']
            self.assertEqual(explicit['notification_policy'], 'explicit')

            case = RuntimeFixture()
            case.setUp()
            self.addCleanup(case.tearDown)
            key = self.a.store.publish(case.bp, case.implementations)['key']
            started = runtime_run(self.a.store, {'key': key, 'title': 'chat run', 'authorization': 'test', 'conversation_id': conv})
            node_req = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'node help',
                                       'source': {'run_id': started['run_id'], 'task_id': started['entry_task_id']}, 'token': started['token']})['request']
            self.assertEqual(node_req['notification_conversation']['id'], conv)

    def test_group_notifications_real_subprocess_receipt_actor_priority_formatting_and_identity_guard(self):
        gid = _setup_notification_groups(self)
        log_file = self.root / 'group-messages.jsonl'
        exec_bin = self.root / 'cc-connect-group'
        exec_bin.write_text(
            f'#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n'
            f'with Path({str(log_file)!r}).open("a") as f:f.write(json.dumps({{"argv":sys.argv[1:],"text":sys.stdin.read()}})+"\\n")\n'
        )
        exec_bin.chmod(0o700)
        adapter_py = SCRIPTS / 'notify_cc_connect.py'

        def bind_machine(comm, level='key', real_subprocess=False):
            cmd = ([sys.executable, str(adapter_py), '--executable', str(exec_bin), '--data-dir', str(self.root / 'cc-data')]
                   if real_subprocess else ['in-memory-group-sender'])
            comm.store.notification_channels({
                'feishu': {'label': '研究群', 'channel': '飞书', 'identity': 'research-project', 'destination': 'feishu-chat', 'command': cmd},
            }, revision=comm.store.notification_channels()['revision'])
            b = comm.config('group_notifications', group_id=gid, notification_route='feishu', notification_level=level)['notification_binding']
            for cm in (self.a, self.b, self.c):
                cm.last_scan = 0
                cm.scan()
            return b

        def finish_req(executor_comm=None, result=None, **extra):
            target_exec = (executor_comm or self.c).settings()['instance_id']
            row = self.a.request(dict(location='group', group_id=gid, agent_id='papers', instance_id='notification-fixture',
                                      message='论文分析完成', **extra))['request']
            with self.a.transaction() as db:
                cur = self.a.get(row['id'], db)
                cur.update(state='completed', executor=target_exec, result=result or {'summary': '实验支持该结论'})
                self.a.save(db, cur)
            return row['id']

        # 1. Real third-machine adapter subprocess delivery + duplicate delivery idempotency + structured result summary formatting
        c_bind = bind_machine(self.c, real_subprocess=True)
        rid1 = finish_req(result={'workflows': [{'name': '完整业务内容' * 50}], 'summary': {'nested': 'not-text'}})
        self.cycle(lambda: any(n['status'] == 'delivered' for n in self.a.get(rid1).get('notifications', [])))
        sent_lines = [json.loads(x) for x in log_file.read_text().splitlines()]
        self.assertEqual(len(sent_lines), 1)
        self.assertIn('结果已返回。', sent_lines[0]['text'])
        self.assertNotIn('workflows', sent_lines[0]['text'])
        shared_json = ''.join(p.read_text() for p in (self.root / 'nas').rglob('*.json'))
        self.assertNotIn('"command"', shared_json)

        # 2. Fast spy: actor preferred over origin, fallback to direct origin (never unrelated machine or root ledger), failure retry & crash unknown guard, copied identity queue block
        a_bind = bind_machine(self.a)
        b_bind = bind_machine(self.b)
        c_fast = bind_machine(self.c)
        fast_sent = []
        fail_send = [False]

        def fast_runner(cmd, text, *_a, **_kw):
            fast_sent.append(json.loads(text))
            if fail_send[0]:
                return subprocess.CompletedProcess(cmd, 1, '', 'send error')
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'delivered': True}), '')

        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=fast_runner):
            # Actor B preferred when both A (origin) and B (executor) have bindings
            on_b = finish_req(executor_comm=self.b)
            self.cycle(lambda: any(n['status'] == 'delivered' for n in self.a.get(on_b).get('notifications', [])))
            self.assertEqual(self.a.get(on_b)['notifications'][0]['routing']['reason'], 'action_machine')

            # Disable C's binding -> request executed on C falls back to request_origin A (not unrelated B)
            self.c.config('group_notifications', group_id=gid, binding_id=c_fast['id'], enabled=False)
            for cm in (self.a, self.b, self.c):
                cm.last_scan = 0
                cm.scan()
            on_c_fb = finish_req(executor_comm=self.c)
            self.cycle(lambda: any(n['status'] == 'delivered' for n in self.a.get(on_c_fb).get('notifications', [])))
            self.assertEqual((self.a.get(on_c_fb)['notifications'][0]['group_binding']['id'],
                              self.a.get(on_c_fb)['notifications'][0]['routing']['reason']), (a_bind['id'], 'request_origin'))

            # Nested child on C (spawned by B under root A) falls back to direct origin B, NOT root A!
            parent = self.a.request({'location': 'group', 'group_id': gid, 'agent_id': 'papers', 'instance_id': 'notification-fixture', 'message': 'p'})['request']['id']
            with self.a.transaction() as db:
                prow = self.a.get(parent, db)
                prow.update(executor=self.b.settings()['instance_id'], state='running')
                self.a.save(db, prow)
            with self.b.transaction() as db:
                self.b.save(db, dict(prow, worker_token='nw'))
            child = self.b.request({'location': 'group', 'group_id': gid, 'agent_id': 'papers', 'instance_id': 'notification-fixture', 'message': 'c', '_parent_request': parent})['request']['id']
            with self.b.transaction() as db:
                crow = self.b.get(child, db)
                crow.update(executor=self.c.settings()['instance_id'], state='completed', result={'summary': 'ok'})
                self.b.save(db, crow)
                views = self.b.child_views(parent, db)
            with self.a.transaction() as db:
                self.a.import_children(db, prow, views)
            self.cycle(lambda: any(n['status'] == 'delivered' for n in self.a.get(child).get('notifications', [])))
            self.assertEqual(self.a.get(child)['notifications'][0]['group_binding']['id'], b_bind['id'])

            # Re-enable C: failed delivery stays on actor C (no blind resend to A) until explicit retry_notification
            c_fast2 = bind_machine(self.c)
            fail_send[0] = True
            before_n = len(fast_sent)
            failed_req = finish_req(executor_comm=self.c)
            self.cycle(lambda: any(n['status'] == 'fault' for n in self.a.get(failed_req).get('notifications', [])))
            self.assertEqual(len(fast_sent), before_n + 1)
            fail_send[0] = False
            nid = self.a.get(failed_req)['notifications'][0]['id']
            self.a.control(failed_req, 'retry_notification', notification_id=nid)
            self.cycle(lambda: self.a.get(failed_req)['notifications'][0]['status'] == 'delivered')
            self.assertEqual(self.a.get(failed_req)['notifications'][0]['group_binding']['id'], c_fast2['id'])

        # Regenerated identity on copied machine C drops old delivery queue without sending
        queued_req = finish_req(executor_comm=self.c)
        self.a.deliver_notifications()
        self.a.last_scan = 0
        self.a.scan()
        self.c.last_scan = 0
        self.c.scan()
        self.c.identity_conflict = True
        self.c.config('identity', name='new-copy', regenerate=True)
        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=AssertionError('Copied queue must not send')):
            deliver_comm_notifications(self.c)


class NotificationWaitTests(unittest.TestCase):
    def setUp(self):
        self.base = RuntimeFixture()
        self.base.setUp()
        self.addCleanup(self.base.tearDown)
        self.store = self.base.store
        self.engine = self.base.engine

    def settle(self):
        for f in list(self.engine.futures):
            f.result(timeout=5)

    def test_outlet_snapshot_missing_outlet_wait_retry_and_automatic_default_outlet(self):
        self.store.notification_channels({'chat': {'command': ['sender-a'], 'identity': 'bot-a', 'destination': 'room-a'}}, 0)
        e = self.base.start()
        owner = RunTools(self.store, self.base.id, e['token'])
        owner.call('control_run', {'action': 'change_settings', 'revision': 1, 'change': {'notification_route': 'chat'}})
        args = {'key': 'progress', 'message': 'one update'}
        self.assertEqual(owner.call('notify', args), owner.call('notify', args))
        with self.assertRaises(Conflict):
            owner.call('notify', dict(args, message='different'))
        self.store.notification_channels({'chat': {'command': ['sender-b'], 'identity': 'bot-b', 'destination': 'room-b'}}, 1)
        seen = []
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=lambda cmd, req, *a, **k: (seen.append((cmd, json.loads(req))), subprocess.CompletedProcess(cmd, 0, '{"delivered":true}', ''))[1]):
            self.engine.tick(self.base.id)
            self.settle()
        self.assertEqual((seen[0][0], seen[0][1]['outlet']['destination']), (['sender-a'], 'room-a'))

        # Missing outlet waits in waiting_configuration without triggering fallback node, then succeeds on retry
        owner.call('notify', {'key': 'missing-outlet', 'message': 'Configure delivery', 'route': 'missing'})
        self.engine.tick(self.base.id)
        self.settle()
        self.assertEqual(self.base.read()['notifications'][-1]['status'], 'waiting_configuration')
        self.store.notification_channels({'missing': {'command': ['fixed-sender']}}, 2)
        self.engine.command(self.base.id, 'retry_notification', notification_id='notice:missing-outlet', operator_token=owner.token)
        with patch('loop_anything.runtime.timeline_runtime.run_command', return_value=subprocess.CompletedProcess(['fixed-sender'], 0, '{"delivered":true}', '')):
            self.engine.tick(self.base.id)
            self.settle()
        self.assertEqual(self.base.read()['notifications'][-1]['status'], 'delivered')

        # Automatic agent failure & termination notifications share the default workspace outlet
        owner.call('control_run', {'action': 'change_settings', 'revision': 2, 'change': {'notification_route': 'workspace'}})
        with self.store.edit(self.base.id) as run:
            run['attention_error'] = 'isolated failure'
            for _ in range(3):
                agent_exited(run, self.engine.timeline_runtime, 'isolated failure')
        self.engine.tick(self.base.id)
        self.settle()
        self.assertEqual((self.base.read()['notifications'][-1]['route'], self.base.read()['notifications'][-1]['status']), ('workspace', 'delivered'))

    def test_persistent_question_reply_timer_restart_and_hook_template_fault_isolation(self):
        self.base.bp['nodes']['wait']['outputs'] = {}
        self.base.implementations['wait'] = {'options': {'default': {'kind': 'timer', 'wait': {'seconds': {'$': ['parameters', 'delays', 1]}}}}, 'default': 'default'}
        matrix = template('event')
        next(r for r in matrix['transitions'] if r['event'] == 'timeout')['notify'] = [{'message': 'Timed out', 'route': 'workspace'}]
        self.base.implementations['produce'] = {'options': {'default': {'kind': 'event', 'event': 'reply', 'wait': {'key': '{parameters.question}', 'timeout': 5}, 'lifecycle': matrix}}, 'default': 'default'}

        e = self.base.start()
        hooks = [
            {'id': 'bad-tpl', 'action': 'notify', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'wait'}, 'message': '{parameters.delays.9}', 'route': 'workspace'},
            {'id': 'good-tpl', 'action': 'notify', 'phase': 'before', 'frequency': 'once', 'target': {'node': 'produce'}, 'message': 'Starting {inputs.source}', 'route': 'workspace'},
        ]
        self.engine.change_settings(self.base.id, 1, {'hooks': hooks}, operator_token=e['token'])
        self.base.submit(e, {'settings': {'objective': 'waits'}, 'outputs': {'a': 'A', 'b': 'B'}, 'tasks': [
            task_spec('bad-timer', 'wait', parameters={'delays': [0]}),
            task_spec('good-timer', 'wait', parameters={'delays': [0, 10]}),
            task_spec('answer', 'produce', {'source': {'record': 'a'}}, {'text': 'answer'}, parameters={'question': 'budget'}),
        ]})
        self.engine.tick(self.base.id)
        self.settle()
        self.assertEqual(self.base.read()['tasks']['bad-timer']['status'], 'fault')

        user = RunTools(self.store, self.base.id)
        q = user.call('notify', {'key': 'budget', 'message': 'Approve?', 'reply': {'event': 'reply', 'key': 'budget', 'schema': {'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text']}}})
        reply = {'event_id': 'r1', 'name': 'reply', 'key': 'budget', 'notification_id': q['notification_id'], 'payload': {'text': 'approved'}}
        with self.assertRaises(Invalid):
            user.call('send_event', dict(reply, payload={'text': 12}))
        self.assertEqual(user.call('send_event', reply), user.call('send_event', reply))

        deadline = next(ex for ex in self.base.read()['executions'] if ex['task_id'] == 'good-timer')['wait']['until']
        self.engine.close()
        self.base.engine = self.engine = Engine(self.store)
        self.engine.recover()
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('Wait must not run commands')), \
             patch('time.time', return_value=deadline + 1):
            self.engine.tick(self.base.id)
            self.settle()
            self.engine.tick(self.base.id)
            self.settle()
        run = self.base.read()
        self.assertEqual((run['tasks']['good-timer']['status'], run['records']['answer'][0]['value']), ('completed', 'approved'))
        self.assertTrue(any(n['message'] == 'Starting A' and n['status'] == 'delivered' for n in run['notifications']))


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
            'import json, os, sys\nfrom pathlib import Path\n'
            'mode = os.environ.get("FAKE_CC_MODE", "ok")\n'
            'if mode == "offline":\n    print("Error: cc-connect is not running (socket not found: /tmp/offline.sock)", file=sys.stderr); sys.exit(1)\n'
            'if mode == "eof":\n    print("Error: failed to connect: Post \\"http://unix/send\\": EOF", file=sys.stderr); sys.exit(1)\n'
            'out_dir = Path(' + repr(str(self.capture_dir)) + ')\n'
            'idx = len(list(out_dir.glob("*.json")))\n'
            '(out_dir / f"{idx:03d}.json").write_text(json.dumps({"argv": sys.argv[1:], "body": sys.stdin.read()}, ensure_ascii=False), encoding="utf-8")\n',
            encoding='utf-8',
        )
        self.cli.chmod(0o700)
        self.bridge_toml = self.root / 'bridge.toml'
        self.bridge_toml.write_text(
            f'data_dir = {json.dumps(str(self.root / "cc-data"))}\n\n[[projects]]\nname = "research-bot"\n[[projects.platforms]]\ntype = "feishu"\n',
            encoding='utf-8',
        )
        self.tools.call('notifications_config', {
            'action': 'configure_cc_connect', 'revision': 0,
            'connection': {'executable': str(self.cli), 'config_path': str(self.bridge_toml)},
        })

    def _sent_messages(self):
        return [json.loads(p.read_text(encoding='utf-8')) for p in sorted(self.capture_dir.glob('*.json'))]

    def _clear_sent(self):
        for p in self.capture_dir.glob('*.json'):
            p.unlink()

    def test_shareable_web_url_priority_outlet_pool_owner_defaults_and_call_py_injection(self):
        self.engine.web_url = 'http://127.0.0.1:8765'
        self.engine.platform_url = 'http://127.0.0.1:8765'
        self.assertEqual(work.resolve_shareable_web_url(self.store, engine=self.engine, shareable_only=True), '')
        self.assertEqual(work.record_observed_web_base(self.store, 'https://gateway.team.example'), 'https://gateway.team.example')
        self.spaces_file.write_text(json.dumps({'default_space': 'team', 'team_url': 'nas:///mnt/shared', 'team_web_url': 'https://spaces.team.example'}))
        self.assertEqual(work.resolve_shareable_web_url(self.store, engine=self.engine), 'https://spaces.team.example')
        self.engine.platform_url = 'https://public.team.example'
        self.assertEqual(work.resolve_shareable_web_url(self.store, engine=self.engine), 'https://public.team.example')
        self.engine.platform_url = 'http://127.0.0.1:8765'

        # Goal notice conversation:<binding_id> route
        grp_session = communication_conversations.remember_owner_session(
            self.store, {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_team_goal:root:om_100'}, owner='lead',
        )
        goal = work_goals.save_goal(self.store, {'key': 'q4-release', 'title': '模型迭代总目标', 'group_route': grp_session['route']}, True)['goal']
        work_goals.open_need(self.store, {'goal_id': goal['id'], 'key': 'need-eval', 'requester': 'bob', 'text': '请求最新评测集基准'})
        with work.transaction(self.store) as db:
            notice_row = work.rows(db, 'goal_notice')[0]
        goal_notices.deliver(self.engine, notice_row)
        self.assertIn('https://spaces.team.example/#work/goals/', self._sent_messages()[0]['body'])

        # Empty-destination cc_connect channel excluded; group never becomes personal owner_default; group preset capped to stop_loss
        self.store.notification_channels({
            'empty-chan': {'label': '空渠道', 'cc_connect': {'project': 'research-bot', 'platform': 'feishu'}, 'destination': ''},
            'team-hall': {'label': '大群', 'cc_connect': {'project': 'research-bot', 'platform': 'feishu'}, 'destination': 'feishu:oc_hall'},
        }, revision=0)
        communication_conversations.remember_owner_session(
            self.store, {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_grp:root:om_9'}, owner='bob',
        )
        dm = communication_conversations.remember_owner_session(
            self.store, {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_dm'}, owner='alice',
        )
        pool = notifications.available_outlets(self.store)
        self.assertNotIn('empty-chan', {o['id'] for o in pool['outlets']})
        self.assertEqual(pool['owner_defaults']['alice']['route'], dm['route'])
        self.assertNotIn('bob', pool['owner_defaults'])
        self.assertEqual(notifications.normalize_topic_subscription(self.store, None, owner='alice')['route'], dm['route'])
        self.assertEqual(notifications.normalize_topic_subscription(self.store, None, owner='bob')['route'], '')
        self.assertEqual(notifications.normalize_topic_subscription(self.store, {'route': 'team-hall', 'preset': 'core'})['preset'], 'stop_loss')
        with self.assertRaises(Invalid):
            notifications.normalize_topic_subscription(self.store, {'route': 'empty-chan'})

        # call.py injects chat_context and owner for watch/subscribe/bind_chat tools
        import call as client
        self.profile_file.write_text(json.dumps({'user_name': 'alice'}))
        captured = []
        argv = ['call.py', 'manage_timeline', '--url', 'http://team.example:8765', '--arguments', '{"action":"bind_chat"}']
        with client_work('http://team.example:8765', []), patch.object(sys, 'argv', argv), \
             patch.object(sys, 'stdout', new_callable=StringIO), \
             patch.dict(os.environ, {'CC_PROJECT': 'research-bot', 'CC_SESSION_KEY': 'feishu:ou_alice_demo'}), \
             patch.object(client, 'fetch', side_effect=lambda u, data=None, **k: {'workspace_id': 'ws'} if data is None else (captured.append(json.loads(data)) or {'ok': True})):
            with self.assertRaises(SystemExit):
                client.main()
        self.assertEqual(captured[0]['arguments']['owner'], 'alice')
        self.assertEqual(captured[0]['arguments']['chat_context']['session_key'], 'feishu:ou_alice_demo')

    def test_public_private_dual_routing_lockscreen_fix_and_backoff_vs_circuit_breaker(self):
        work.record_observed_web_base(self.store, 'https://lab.team.example')
        alice_dm = communication_conversations.remember_owner_session(
            self.store, {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_dm'}, owner='alice',
        )
        team_grp = communication_conversations.remember_owner_session(
            self.store, {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:oc_team_sync:root:om_root1'}, owner='lead',
        )
        with work.transaction(self.store) as db:
            tl = timelines.create(db, title='Stage2 蒸馏探索', owner='alice')
        root_goal = work_goals.save_goal(self.store, {'key': 'distill-root', 'title': '联合蒸馏', 'group_route': team_grp['route']}, True)['goal']
        work_goals.save_goal(self.store, {'key': 'distill-s2', 'title': 'Stage2 子项', 'parent_goal_id': root_goal['id'], 'timeline_ids': [tl['id']]}, True)

        topic_meta = {'timeline_id': tl['id'], 'title': 'Stage2 蒸馏探索', 'owner': 'alice',
                      'subscription': {'route': alice_dm['route'], 'preset': 'core', 'morning_digest': True}}

        # Champion with linked Goal group_route -> ONLY 1 public card to group (@alice, no [ref:]), 0 duplicate DM
        self._clear_sent()
        notifications.deliver_topic_notice(self.store, topic_meta, {
            'id': 'n-champ', 'kind': 'champion',
            'message': '🏆 [新擂主 +2.8%] Stage2 蒸馏探索 · 刷新 F1 0.842\n💬 原地回复：回「查日志」看详情 [ref:c-123456]',
        })
        sent = self._sent_messages()
        self.assertEqual(len(sent), 1)
        self.assertIn('feishu:oc_team_sync:root:om_root1', sent[0]['argv'])
        self.assertIn('@alice', sent[0]['body'].splitlines()[0])
        self.assertNotIn('[ref:', sent[0]['body'])

        # Public upstream P0 degradation -> DM gets [ref:...], Group gets <=3 line control-free warning
        self._clear_sent()
        notifications.deliver_topic_notice(self.store, topic_meta, {
            'id': 'n-deg', 'kind': 'public_degradation', 'blast_radius': 2,
            'message': '🟠 [质量退化 67.6%] Stage2 蒸馏探索 (@alice)\n根因：schema fallback\n爆炸半径：下游 2 项风险\n💬 原地回复：回「查日志」 [ref:c-998877]',
        })
        by_dest = {m['argv'][m['argv'].index('--session') + 1]: m['body'] for m in self._sent_messages()}
        self.assertIn('[ref:c-998877]', by_dest['feishu:ou_alice_dm'])
        self.assertNotIn('[ref:', by_dest['feishu:oc_team_sync:root:om_root1'])
        self.assertLessEqual(len(by_dest['feishu:oc_team_sync:root:om_root1'].splitlines()), 3)

        # Lockscreen format (notification_id without 'id', no double title/link) & empty destination definite not_sent
        script = str(SCRIPTS / 'notify_cc_connect.py')
        self._clear_sent()
        proc = subprocess.run([sys.executable, script, '--executable', str(self.cli)], input=json.dumps({
            'notification_id': 'cnotice-only', 'title': '旧标题不重复',
            'message': '🔴 [停摆 6h] 实验\n根因：Missing ckpt\n直达：https://lab.team.example/#work/timelines/t1?focus=diagnosis\n💬 回查日志 [ref:c-1]',
            'web_url': 'https://lab.team.example/#work/timelines/t1?focus=diagnosis',
            'lockscreen_text': True, 'outlet': {'identity': 'research-bot', 'destination': 'feishu:ou_alice'},
        }), text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn('旧标题不重复', self._sent_messages()[0]['body'])

        empty_proc = subprocess.run([sys.executable, script, '--executable', str(self.cli)], input=json.dumps({
            'notification_id': 'cnotice-empty', 'message': 'hi', 'outlet': {'identity': 'research-bot', 'destination': ''},
        }), text=True, capture_output=True, timeout=15)
        self.assertTrue(json.loads(empty_proc.stdout)['not_sent'])

        # 1m->5m->30m backoff for offline not_sent vs circuit-breaker for EOF delivery_unknown
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            r0 = notifications.deliver_topic_notice(self.store, topic_meta, {'id': 'r0', 'kind': 'p0', 'attempt': 0, 'message': '🔴 [停摆]'})
            self.assertTrue(r0['retryable_not_sent'])
            r3 = notifications.deliver_topic_notice(self.store, topic_meta, {'id': 'r3', 'kind': 'p0', 'attempt': 3, 'message': '🔴 [停摆]'})
            self.assertFalse(r3['retryable_not_sent'])
        with patch.dict(os.environ, {'FAKE_CC_MODE': 'eof'}):
            unk = notifications.deliver_topic_notice(self.store, topic_meta, {'id': 'u1', 'kind': 'p0', 'attempt': 0, 'message': '🔴 [停摆]'})
            self.assertEqual((unk['status'], unk['retryable_not_sent']), ('delivery_unknown', False))

    def test_native_run_15m_soft_gate_outbox_backoff_morning_0930_digest_and_bind_chat_native_protection(self):
        work.record_observed_web_base(self.store, 'https://lab.team.example')
        bp, impls = _minimal_compute_loop()
        loop_key = self.store.publish(bp, impls)['key']
        alice_ctx = {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_alice_gate'}

        # 1. 15m soft gate holds task, sends ⏭ preview card, auto-releases after 900s; adjust_gate & pause events work; offline outbox backs off
        self._clear_sent()
        started = work.start_run(self.store, {
            'request_id': 'req-gate-auto', 'key': loop_key, 'title': '双路决策实验',
            'created_by': 'alice', 'chat_context': alice_ctx,
            'pre_burn_gate': {'enabled': True, 'seconds': 900, 'gpu_label': '16×GPU', 'why_pivoted': 'R6 见顶'},
        })
        rid = started['run_id']
        self.engine.timeline_runtime.tick(rid)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        gate_info = timelines.active_soft_gate(self.store.get(rid))
        self.assertIn('⏭ [15m 后上卡 16×GPU]', self._sent_messages()[0]['body'])
        with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=gate_info['expires_at'] + 5):
            self.engine.timeline_runtime.tick(rid)
        for f in list(self.engine.futures):
            f.result(timeout=10)
        self.engine.timeline_runtime.tick(rid)
        self.assertEqual(self.store.get(rid)['status'], 'completed')

        with patch.dict(os.environ, {'FAKE_CC_MODE': 'offline'}):
            s2 = work.start_run(self.store, {'request_id': 'req-gate-ev', 'key': loop_key, 'title': '参数微调', 'created_by': 'alice', 'pre_burn_gate': {'enabled': True, 'seconds': 900}})
            self.engine.timeline_runtime.tick(s2['run_id'])
            for f in list(self.engine.futures):
                f.result(timeout=10)
        n0 = self.store.get(s2['run_id'])['notifications'][0]
        self.assertTrue(n0['status'] == 'pending' and n0['retryable_not_sent'])
        g2 = timelines.active_soft_gate(self.store.get(s2['run_id']))
        self.tools.call('send_event', {'run_id': s2['run_id'], 'event_id': 'ev-adj', 'name': 'adjust_gate', 'key': g2['ref'], 'payload': {'parameters': {'lr': 0.0001}, 'release': True}})
        for _ in range(2):
            self.engine.timeline_runtime.tick(s2['run_id'])
            for f in list(self.engine.futures):
                f.result(timeout=10)
        self.assertEqual(self.store.get(s2['run_id'])['tasks']['r1']['spec']['parameters']['lr'], 0.0001)

        # 2. 09:30 cross-topic morning digest (<=5 lines) & Day 2 silent_no_changes
        tz = ZoneInfo('Asia/Shanghai')
        day1 = datetime(2026, 12, 22, 9, 30, 15, tzinfo=tz).timestamp()
        alice_dm = notifications.available_outlets(self.store)['owner_defaults']['alice']['route']
        with work.transaction(self.store) as db:
            tl1 = timelines.create(db, title='Teacher 批量推理', owner='alice', subscription={'route': alice_dm, 'preset': 'core', 'morning_digest': True})
            comp1 = {
                'id': 'companion-t1', 'title': 'Teacher 批量推理', 'owner': 'alice', 'path': str(self.root / 't1'),
                'timeline_id': tl1['id'], 'status': 'watching', 'subscription': {'route': alice_dm, 'preset': 'core', 'morning_digest': True},
                'active_incidents': {'inc-1': {'id': 'inc-1', 'status': 'open', 'summary': '16 分片停滞 (valid 67.6%)'}},
                'digest_events': [{'at': day1 - 3600, 'kind': 'shard_done', 'summary': 'shard-0'}],
                'snapshot': {'overall_status': 'running', 'counts': {'running': 4}, 'last_activity_at': day1 - 1800}, 'created_at': day1 - 40000,
            }
            work.put(db, 'companion', comp1)
            timelines.link_companion(db, tl1['id'], comp1['id'], owner='alice', subscription=comp1['subscription'])

        self._clear_sent()
        out1 = work.dispatch_morning_digests(self.engine, now=day1, timezone_name='Asia/Shanghai')
        self.assertEqual((len(out1), out1[0]['status']), (1, 'sent'))
        self.assertLessEqual(len(self._sent_messages()[0]['body'].splitlines()), 5)
        self.assertEqual(work.dispatch_morning_digests(self.engine, now=day1 + 60, timezone_name='Asia/Shanghai'), [])

        with work.transaction(self.store) as db:
            c1 = work.get(db, 'companion', 'companion-t1')
            c1['active_incidents']['inc-1']['status'] = 'dormant'
            c1['snapshot']['overall_status'] = 'completed'
            c1['snapshot']['counts'] = {'running': 0}
            work.put(db, 'companion', c1)
        day2 = datetime(2026, 12, 24, 9, 30, 15, tzinfo=tz).timestamp()
        self.assertEqual(work.dispatch_morning_digests(self.engine, now=day2, timezone_name='Asia/Shanghai')[0]['status'], 'silent')

        # 3. work_goals rejects empty destination="" group_route; bind_chat retroactively protects unsubscribed faulted native Run and pushes 1 status card
        self.store.notification_channels({'empty-bot': {'label': 'Empty', 'destination': '', 'cc_connect': {'project': 'research-bot', 'platform': 'feishu'}}})
        with self.assertRaises(Invalid):
            self.tools.call('goals', {'action': 'save', 'key': 'bad-goal', 'title': '空出口拦截', 'group_route': 'empty-bot'})

        bp_fail, impls_fail = _minimal_compute_loop('native-bind-fail')
        impls_fail['train']['options']['script']['command'] = [sys.executable, '-c', 'import sys; sys.stderr.write("RuntimeError: CUDA out of memory\\n"); sys.exit(1)']
        key_fail = self.store.publish(bp_fail, impls_fail)['key']
        carol_fault = work.start_run(self.store, {'request_id': 'req-carol-fault', 'key': key_fail, 'title': 'Carol 原生故障课题', 'created_by': 'carol'})
        for _ in range(2):
            self.engine.timeline_runtime.tick(carol_fault['run_id'])
            for f in list(self.engine.futures):
                f.result(timeout=10)
        self.assertEqual(self.store.get(carol_fault['run_id'])['tasks']['r1']['status'], 'fault')

        self._clear_sent()
        bound = self.tools.call('manage_timeline', {
            'action': 'bind_chat', 'owner': 'carol',
            'chat_context': {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_carol_bind'},
        })
        self.assertIn(carol_fault['timeline_id'], [t['timeline_id'] for t in bound['bound_topics']])
        sent_cards = self._sent_messages()
        self.assertEqual(len(sent_cards), 1)
        self.assertIn('🔴 [绑定现状汇总] Carol 原生故障课题', sent_cards[0]['body'])
        self.assertIn('CUDA out of memory', sent_cards[0]['body'])

    def test_upsert_named_outlet_shared_bot_normalization_owner_defaults_and_feishu_bind_signature(self):
        # 1. Validation & single selectable Feishu Bot auto-discovery + bare ou_/oc_ smart normalization
        for bad_body in (
            {'label': '   ', 'destination': 'ou_user1'},
            {'label': '张三私聊', 'destination': '   '},
            {'label': '保留词冲突', 'destination': 'ou_user1', 'channel_id': 'workspace'},
            {'label': '保留词冲突2', 'destination': 'ou_user1', 'channel_id': 'conversation-forged'},
            {'label': '非法注入', 'destination': 'ou_user1', 'command': ['echo', 'pwn']},
        ):
            with self.assertRaises(Invalid):
                notifications.upsert_named_outlet(self.store, bad_body)

        dm_res = notifications.upsert_named_outlet(self.store, {
            'label': '  张三 飞书私聊  ',
            'destination': '  ou_zhangsan_001  ',
            'owner': '  @张三  ',
        })
        self.assertTrue(dm_res['ok'])
        dm_id = dm_res['outlet_id']
        self.assertNotIn(dm_id, ('workspace', 'default', 'user', 'external'))
        self.assertEqual(dm_res['outlet']['destination'], 'feishu:ou_zhangsan_001')
        self.assertFalse(dm_res['outlet']['is_group'])
        self.assertEqual(dm_res['outlet']['owner'], '张三')
        self.assertEqual(dm_res['outlet']['project'], 'research-bot')
        self.assertEqual(dm_res['outlets']['owner_defaults']['张三']['route'], dm_id)
        self.assertEqual(notifications.normalize_topic_subscription(self.store, None, owner='张三')['route'], dm_id)

        with self.store.connection() as db:
            meta_doc = work.get(db, 'outlet_meta', dm_id)
        self.assertEqual((meta_doc['id'], meta_doc['owner'], meta_doc['is_group']), (dm_id, '张三', False))

        # Group oc_ auto-detected as is_group=True even if is_group=False passed; never pollutes owner_defaults
        grp_res = notifications.upsert_named_outlet(self.store, {
            'label': '模型训练团队群',
            'destination': 'oc_model_train_group',
            'bot': {'project': 'research-bot', 'platform': 'lark', 'label': 'research-bot · lark', 'selectable': True},
            'is_group': False,
            'owner': 'team-lead',
        })
        self.assertTrue(grp_res['outlet']['is_group'])
        self.assertEqual(grp_res['outlet']['destination'], 'lark:oc_model_train_group')
        self.assertNotIn('team-lead', grp_res['outlets']['owner_defaults'])
        self.assertEqual(notifications.normalize_topic_subscription(self.store, {'route': grp_res['outlet_id'], 'preset': 'core'})['preset'], 'stop_loss')

        # Existing session key / prefixed destination kept verbatim; explicit channel_id updates in place
        upd_res = notifications.upsert_named_outlet(self.store, {
            'channel_id': dm_id,
            'label': '张三 个人飞书',
            'destination': 'feishu:p2p:ou_zhangsan_v2',
            'owner': '张三',
        })
        self.assertEqual((upd_res['outlet_id'], upd_res['outlet']['destination'], upd_res['outlet']['label']),
                         (dm_id, 'feishu:p2p:ou_zhangsan_v2', '张三 个人飞书'))

        # Multiple selectable Feishu Bots without explicit bot -> clear Chinese error; unconfigured bridge -> clear Chinese error
        self.bridge_toml.write_text(
            f'data_dir = {json.dumps(str(self.root / "cc-data"))}\n'
            '[[projects]]\nname = "research-bot"\n[[projects.platforms]]\ntype = "feishu"\n'
            '[[projects]]\nname = "ops-bot"\n[[projects.platforms]]\ntype = "lark"\n',
            encoding='utf-8',
        )
        with self.assertRaises(Invalid) as multi_ctx:
            notifications.upsert_named_outlet(self.store, {'label': '李四私聊', 'destination': 'ou_lisi'})
        self.assertIn('多个', str(multi_ctx.exception))
        ok_explicit = notifications.upsert_named_outlet(self.store, {
            'label': '李四私聊', 'destination': 'ou_lisi', 'bot': {'project': 'ops-bot', 'platform': 'lark'}, 'owner': 'lisi',
        })
        self.assertEqual(ok_explicit['outlet']['destination'], 'lark:ou_lisi')

        self.tools.call('notifications_config', {'action': 'configure_cc_connect', 'revision': 1, 'connection': {}})
        with self.assertRaises(Invalid) as uncfg_ctx:
            notifications.upsert_named_outlet(self.store, {'label': '王五', 'destination': 'ou_wangwu'})
        self.assertIn('cc-connect', str(uncfg_ctx.exception))

        # Reconnect single bot and verify Feishu '绑定 张三' overrides central-machine default owner on shared Bot
        self.bridge_toml.write_text(
            f'data_dir = {json.dumps(str(self.root / "cc-data"))}\n[[projects]]\nname = "research-bot"\n[[projects.platforms]]\ntype = "feishu"\n',
            encoding='utf-8',
        )
        self.tools.call('notifications_config', {
            'action': 'configure_cc_connect', 'revision': 2,
            'connection': {'executable': str(self.cli), 'config_path': str(self.bridge_toml)},
        })
        shared_dm_ctx = {'platform': 'feishu', 'entry_project': 'research-bot', 'session_key': 'feishu:ou_teammate_zs'}
        communication_conversations.remember_owner_session(self.store, shared_dm_ctx, owner='machine-admin')

        d_other = self.root / 'other_unsigned_exp'
        d_zs = self.root / 'zs_exp'
        d_other.mkdir()
        d_zs.mkdir()
        (d_other / 'metrics.json').write_text(json.dumps({'eval_f1': 0.80}), encoding='utf-8')
        (d_zs / 'metrics.json').write_text(json.dumps({'eval_f1': 0.85}), encoding='utf-8')
        c_other = companion_watch.register_watch(self.store, {'path': str(d_other), 'owner': 'alice', 'subscription': {'route': ''}})['companion']
        c_zs = companion_watch.register_watch(self.store, {'path': str(d_zs), 'owner': 'zhangsan', 'subscription': {'route': ''}})['companion']

        bind_zs = self.tools.call('manage_timeline', {
            'action': 'bind_chat',
            'owner': '绑定 zhangsan',
            'chat_context': shared_dm_ctx,
        })
        self.assertEqual(bind_zs['owner'], 'zhangsan')
        self.assertEqual([t['companion_id'] for t in bind_zs['bound_topics']], [c_zs['id']])
        self.assertNotIn(c_other['id'], [t['companion_id'] for t in bind_zs['bound_topics']])
        pool_after = notifications.available_outlets(self.store)
        self.assertEqual(pool_after['owner_defaults']['zhangsan']['route'], bind_zs['route'])
        self.assertNotIn('machine-admin', pool_after['owner_defaults'])


if __name__ == '__main__':
    unittest.main()
