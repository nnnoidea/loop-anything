"""Consolidated multi-machine Agent communication, archive drainage, fast HTTP/NAS exchange, shared spaces, compact views, and Base v3 compaction tests."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from loop_anything.interfaces.agent_tasks import RunTools, acquire
from loop_anything.interfaces.communication_tools import call as comm_tool_call, definitions as comm_definitions
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install as install_pkg, make_archive
from loop_anything.runtime.agent_prompt import task_context
from loop_anything.runtime.communication import Communication, clean, publish_message, read_message, service as comm_service
from loop_anything.runtime.communication_archive import drain as archive_drain
from loop_anything.runtime.communication_spaces import MANIFEST, discover, join_instructions
from loop_anything.runtime.dispatch import publish_results
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.host_runtime import run_command
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.native_sessions import active_native
from loop_anything.runtime.store import Store
from loop_anything.runtime.team_transport import core
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import RuntimeFixture

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/loop-anything-platform/scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from dispatch import Client as DispatchClient


class _FakeBase(core.Base):
    def __init__(self):
        super().__init__({'app_token': 'base-comm-test', 'transport': 'feishu_base'})
        self.table_rows = []
        self.records = {}
        self.counter = 0
        self.files = {}

    def setup_views(self):
        pass

    def call(self, operation, *, table=True, body=None, **options):
        if operation == '+table-list':
            return {'tables': self.table_rows, 'total': len(self.table_rows)}
        if operation == '+table-create':
            self.table_rows.append({'id': 'tbl-test', 'name': options['name']})
            return {'table': self.table_rows[-1]}
        if operation == '+field-list':
            return {'fields': [{'name': n, 'type': t} for n, t in self.fields.items()]}
        if operation == '+record-delete':
            self.records.pop(options['record_id'], None)
            return {}
        if operation == '+record-upsert':
            rid = options.get('record_id')
            if rid:
                self.records[rid]['fields'].update(body)
            else:
                self.counter += 1
                rid = f'rec{self.counter}'
                self.records[rid] = {'record_id': rid, 'fields': dict(body)}
            return {'record': {'update': body} if options.get('record_id') else {'record_id_list': [rid]}}
        if operation == '+record-get':
            rows = [self.records[options['record_id']]]
        elif operation == '+record-list':
            rows = list(self.records.values())
            if options.get('filter_json'):
                field, operator, value = json.loads(options['filter_json'])['conditions'][0]
                assert operator == '=='
                rows = [r for r in rows if r['fields'].get(field) == value]
        else:
            raise AssertionError(operation)
        offset = int(options.get('offset', 0))
        end = offset + 2
        selected = rows[offset:end]
        names = list(self.fields)
        return {
            'fields': names,
            'record_id_list': [r['record_id'] for r in selected],
            'data': [[r['fields'].get(n) for n in names] for r in selected],
            'has_more': end < len(rows),
        }

    def upload_attachment(self, record_id, data):
        token = f'file-{record_id}'
        self.files[token] = data
        self.records[record_id]['fields']['payload'] = [{'file_token': token}]

    def download_attachment(self, token):
        return self.files[token]


HTTP_WORKER = '''import json,sys,subprocess
from pathlib import Path
from urllib.request import Request,urlopen
c=json.loads((sys.argv[1] if len(sys.argv)>1 else sys.stdin.read()).split("\\n",1)[1])
with urlopen(c["platform_url"]+"/api/tools",timeout=10) as f: catalog=json.load(f)
names=[d["name"] for d in catalog["tools"]]
assert len(names)==len(set(names)) and "read_capabilities" in names,catalog
if c["kind"]=="node_execution": assert "read_run" in names and "edit_tasks" in names
def call(tool,a):
 body={"tool":"communication_execute","arguments":{"request_id":c["request_id"],"token":c["token"],"tool":tool,"arguments":a}}
 r=Request(c["platform_url"]+"/api/tools",data=json.dumps(body).encode(),headers={"Content-Type":"application/json","X-Loop-Anything":"workspace"})
 with urlopen(r,timeout=10) as f: result=json.load(f)
 assert result.get("ok"),result
 return result
print("执行进度：正在检查",flush=True)
identity=call("communication",{"action":"status"})
assert identity["self"]==c["self"] and "instance_id" not in identity,identity
call("native_session",{"provider":"custom","id":sys.argv[2] if len(sys.argv)>2 else "session-"+c["request_id"]})
call("progress",{"message":"已读取任务"})
if c["kind"]=="node_execution":
 def source(tool,a):
  r=Request(c["platform_url"]+"/api/tools",data=json.dumps({"tool":tool,"arguments":a}).encode(),headers={"Content-Type":"application/json","X-Loop-Anything":"workspace"})
  with urlopen(r,timeout=15) as f: v=json.load(f)
  assert v.get("ok") and not v.get("pending"),v
  return v
 source("read_task",{"task_id":c["task_id"]})
 source("read_run",{"view":"refs"})
 source("report_task",{"task_id":c["task_id"],"event":"completed","report_id":"http-node-done","envelope":{"outputs":{"a":"A","b":"B"},"settings":{"objective":"HTTP remote node"}}})
 source("finish",{})
 call("complete",{"result":{}})
else:
 call("complete",{"result":{"papers":["example"],"message":c["message"],"context":c["context"]}})
'''


class CommunicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.engines = [Engine(Store(self.root / 'a.db'))]
        self.a = self.engines[0].communication
        self.b = None
        self.c = None

    def tearDown(self):
        for engine in self.engines:
            engine.close()

    def ensure_peers(self):
        if self.b is None:
            eb, ec = Engine(Store(self.root / 'b.db')), Engine(Store(self.root / 'c.db'))
            self.engines.extend([eb, ec])
            self.b, self.c = eb.communication, ec.communication
        return self.b, self.c

    def agent(self, comm, ident='papers', groups=(), local=True):
        comm.config('agent', agent_id=ident, task_confirmed=True, agent={
            'name': '论文助手', 'description': '查论文', 'capabilities': ['papers'],
            'local': local, 'groups': list(groups),
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
        })

    def groups(self):
        self.ensure_peers()
        cfg = self.a.config('team', link=str(self.root / 'nas'), create=True)['configuration']
        gid = next(iter(cfg['groups']))
        for comm in (self.b, self.c):
            comm.config('team', link=str(self.root / 'nas'))
        return gid

    def active_comms(self):
        return [c for c in (self.a, self.b, self.c) if c is not None]

    def cycle(self, predicate, timeout=12):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            for comm in self.active_comms():
                comm.last_scan = 0
                comm.tick()
            if predicate():
                return
            time.sleep(0.01)
        self.fail('Communication did not settle')

    def worker(self, command, prompt, *_a, **_kw):
        context = json.loads(prompt.split('\n', 1)[1])
        for comm in self.active_comms():
            if comm.authorized(context):
                comm.worker_call(context['request_id'], context['token'], 'complete', {'result': {'papers': ['one']}})
                return subprocess.CompletedProcess(command, 0, '', '')
        raise AssertionError('No worker identity')

    def test_local_dispatch_catalog_ambiguity_token_cleaning_and_startup_errors(self):
        self.assertEqual(clean({'access_token': 'secret', 'result': {'token': 'business-output'}, 'worker_token': 'secret'}),
                         {'result': {'token': 'business-output'}})
        self.assertEqual(self.a.directory()['agents'], [])
        self.agent(self.a)
        res = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': '查论文'})
        self.assertNotIn('request_token', res)
        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=self.worker):
            self.cycle(lambda: self.a.get(res['request']['id'])['state'] == 'completed')
        self.assertEqual(self.a.get(res['request']['id'])['result'], {'papers': ['one']})

        # Scoped tool catalogs for assistance vs node_execution
        rid = res['request']['id']
        for kind in ('assistance', 'node_execution'):
            with self.a.transaction() as db:
                cur = self.a.get(rid, db)
                cur.update(worker_token='test-worker', kind=kind, state='running')
                self.a.save(db, cur)
            names = [d['name'] for d in self.a.scoped_definitions(rid, 'test-worker')['tools']]
            self.assertEqual(len(names), len(set(names)))
            if kind == 'node_execution':
                self.assertTrue({d['name'] for d in RunTools(self.a.store, '').definitions()} <= set(names))
            else:
                self.assertNotIn('report_task', names)
        with self.a.transaction() as db:
            cur = self.a.get(rid, db)
            cur.update(kind='assistance', state='completed')
            self.a.save(db, cur)

        # Ambiguous local/group targets & unstartable agent admission error recording
        self.agent(self.a, 'second')
        with self.assertRaises(Invalid):
            self.a.request({'location': 'local', 'message': 'help'})
        with self.assertRaises(Invalid):
            self.a.request({'location': 'group', 'message': 'help'})

        self.a.config('agent', agent_id='broken', agent={
            'name': 'broken', 'description': 'Unavailable worker',
            'implementation': {'kind': 'agent', 'command': ['/definitely/missing/loop-agent']},
        })
        broken = self.a.request({'location': 'local', 'agent_id': 'broken', 'message': 'help'})['request']
        self.cycle(lambda: self.a.get(broken['id'])['state'] == 'failed')
        self.assertIn('broken', self.a.settings()['agent_errors'])

    def test_group_candidate_selection_context_shapes_leave_and_bound_loop_directory(self):
        gid = self.groups()
        self.agent(self.a)
        self.agent(self.b, groups=[gid])
        self.agent(self.c, groups=[gid])
        for comm in (self.b, self.c, self.a):
            comm.last_scan = 0
            comm.scan()

        # Ambiguous capability or agent_id across two machines requires explicit instance_id
        with self.assertRaises(Invalid):
            self.a.request({'location': 'group', 'group_id': gid, 'capability': 'papers', 'message': '查论文'})
        with self.assertRaises(Invalid):
            self.a.request({'location': 'group', 'group_id': gid, 'agent_id': 'papers', 'message': '查论文'})

        received = []

        def spy_worker(command, prompt, *a, **kw):
            received.append(json.loads(prompt.split('\n', 1)[1]))
            return self.worker(command, prompt, *a, **kw)

        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=spy_worker):
            for loc, ctx in (
                ('local', {'task': {'skills': ['paper-review'], 'instructions': 'Compare methods'}}),
                ('group', {'task': '分析实验结果'}),
            ):
                row = self.a.request({
                    'location': loc, 'group_id': gid, 'agent_id': 'papers',
                    'instance_id': self.b.settings()['instance_id'] if loc == 'group' else None,
                    'message': 'process context', 'context': ctx,
                })['request']
                self.cycle(lambda: self.a.get(row['id'])['state'] == 'completed')
                supplied = next(c for c in received if c['request_id'] == row['id'])
                self.assertEqual(supplied['context'], ctx)
                if isinstance(ctx['task'], dict):
                    self.assertEqual(supplied['skills'], ['paper-review'])

        # Leaving group disables group eligibility while keeping local; directory advertises only explicitly bound loops
        self.c.config('leave', group_id=gid)
        self.assertFalse(self.c.eligible(self.c.settings()['agents']['papers'], {'location': 'group', 'group_id': gid}, self.c.settings()))
        self.assertTrue(self.c.eligible(self.c.settings()['agents']['papers'], {'location': 'local'}, self.c.settings()))

        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        shared_key = self.a.store.publish(base.bp, base.implementations)['key']
        base.bp['id'] = 'private-loop'
        private_key = self.a.store.publish(base.bp, base.implementations)['key']
        self.a.config('bind_loop', loop_key=shared_key, group_id=gid)
        (self.root / 'nas/agents/members' / f"{self.a.settings()['instance_id']}.json").unlink(missing_ok=True)
        self.a.last_scan = 0
        self.a.scan()
        self.b.last_scan = 0
        self.b.scan()
        loop_keys = [x['loop_key'] for x in self.b.directory(gid)['loops']]
        self.assertTrue(shared_key in loop_keys and private_key not in loop_keys)

    def test_unknown_recovery_cancel_confirm_stopped_and_multipart_roundtrip(self):
        gid = self.groups()
        self.agent(self.a)
        self.agent(self.b, groups=[gid])

        # Local cancel before launch & multipart message idempotency
        cancelled = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'cancel'})['request']
        self.a.control(cancelled['id'], 'cancel')
        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=AssertionError('must not launch')):
            self.a.tick()
        self.assertEqual(self.a.get(cancelled['id'])['state'], 'cancelled')

        msg_file = self.root / 'transport/message.json'
        big_msg = {'text': 'large' * 280000}
        publish_message(msg_file, big_msg)
        mtime = msg_file.stat().st_mtime_ns
        publish_message(msg_file, big_msg)
        self.assertEqual((msg_file.stat().st_mtime_ns, read_message(msg_file)), (mtime, big_msg))

        # Crash recovery marks running request unknown, blocks followup/relaunch, and releases native session on confirm_stopped
        unk = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'help'})['request']
        native = {'provider': 'custom', 'id': 'unk-session'}
        term = self.engines[0].terminals.create('', unk['id'], 'unk-term', metadata={'native_session': native})
        term.doc['state'] = 'interrupted'
        term.save()
        with self.a.transaction() as db:
            r = self.a.get(unk['id'], db)
            r.update(state='running', native_session=native, terminal_id=term.doc['id'])
            self.a.save(db, r)
        self.a.recover()
        self.assertEqual(self.a.get(unk['id'])['state'], 'unknown')
        self.a.control(unk['id'], 'cancel')
        self.assertEqual(self.a.get(unk['id'])['state'], 'unknown')
        with self.assertRaises(Conflict):
            self.a.control(unk['id'], 'followup', message='resume')
        self.a.control(unk['id'], 'confirm_stopped', confirmed_stopped=True)
        with self.a.store.connection() as db:
            self.assertIsNone(active_native(db, 'custom', 'unk-session', self.a.store))

        # Remote cancel on unknown preserves uncertainty until confirm_stopped
        r_unk = self.a.request({'location': 'group', 'group_id': gid, 'agent_id': 'papers',
                                'instance_id': self.b.settings()['instance_id'], 'message': 'remote unknown'})['request']
        with self.a.transaction() as db:
            cur = self.a.get(r_unk['id'], db)
            self.a.assign(cur, self.b.settings()['instance_id'], 'papers')
            cur['state'] = 'unknown'
            self.a.save(db, cur)
        with self.b.transaction() as db:
            self.b.save(db, dict(cur))
        self.a.control(r_unk['id'], 'cancel')
        with self.a.store.connection() as db:
            c_msg = json.loads(db.execute("SELECT document FROM communication_outbox WHERE json_extract(document,'$.kind')='cancel'").fetchone()[0])
        self.b.receive(c_msg)
        self.assertEqual(self.b.get(r_unk['id'])['state'], 'unknown')
        self.a.control(r_unk['id'], 'confirm_stopped', confirmed_stopped=True)
        with self.a.store.connection() as db:
            cs_msg = json.loads(db.execute("SELECT document FROM communication_outbox WHERE json_extract(document,'$.kind')='confirm_stopped'").fetchone()[0])
        self.b.receive(cs_msg)
        self.assertEqual(self.b.get(r_unk['id'])['state'], 'failed')

    def test_group_scope_snapshot_rebinding_followup_and_nested_helper_scope(self):
        gid = self.groups()
        self.agent(self.a, 'papers')
        self.agent(self.a, 'parent', groups=[gid])
        self.agent(self.a, 'helper')
        self.agent(self.b, 'remote-helper', groups=[gid])

        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        key = self.a.store.publish(base.bp, base.implementations)['key']

        # Unbound Run snapshots None even if Loop is bound later; explicit Run rebind updates task_context
        self.a.config('bind_loop', loop_key=key, group_id=None)
        rid = self.a.store.create(key, 'initial title')['id']
        self.a.config('bind_loop', loop_key=key, group_id=gid)
        self.assertIsNone(self.a.run_group(self.a.store.get(rid)))
        self.engines[0].tick(rid)
        run = self.a.store.get(rid)
        token = run['agent_sessions'][0]['token']
        with self.assertRaises(Conflict):
            self.a.request({'location': 'group', 'group_id': gid, 'agent_id': 'remote-helper', 'message': 'help',
                            'source': {'run_id': rid, 'task_id': 'init'}, 'token': token})

        self.a.config('bind_loop', run_id=rid, group_id=gid)
        self.assertEqual(task_context(self.a.store, run, run['executions'][0], None, None)['communication']['group_id'], gid)

        # Followup preserves scope_group_id and reads fresh Run title via read_context RPC
        old = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'help',
                              'source': {'run_id': rid, 'task_id': 'init'}, 'token': token})['request']
        with self.a.transaction() as db:
            row = self.a.get(old['id'], db)
            row['state'] = 'completed'
            self.a.save(db, row)
        with self.a.store.edit(rid) as cur_run:
            cur_run['title'] = 'updated title'
        fup = self.a.control(old['id'], 'followup', message='continue', resume=False)['request']
        self.assertEqual(fup['scope_group_id'], gid)
        with self.a.transaction() as db:
            row = self.a.get(fup['id'], db)
            row.update(state='running', worker_token='fup-tok')
            self.a.save(db, row)
        rpc_id = self.a.worker_call(fup['id'], 'fup-tok', 'read_context', {})['call']['id']
        self.a.process_rpcs()
        ans = self.a.worker_call(fup['id'], 'fup-tok', 'source_result', {'id': rpc_id})['call']
        self.assertEqual(ans['result']['context']['run']['title'], 'updated title')

        # Local helper child inherits parent group scope without touching NAS outbox for local dispatch
        parent = self.a.request({'location': 'group', 'group_id': gid, 'agent_id': 'parent', 'message': 'parent'})['request']
        with self.a.transaction() as db:
            row = self.a.get(parent['id'], db)
            row.update(state='running', worker_token='p-tok')
            self.a.save(db, row)
        child = self.a.worker_call(parent['id'], 'p-tok', 'collaborate', {'action': 'request', 'location': 'local', 'agent_id': 'helper', 'message': 'help'})['request']
        self.assertIsNone(child['group_id'])
        with self.a.transaction() as db:
            row = self.a.get(child['id'], db)
            row.update(state='running', worker_token='h-tok')
            self.a.save(db, row)
        remote_child = self.a.worker_call(child['id'], 'h-tok', 'collaborate', {'action': 'request', 'location': 'group', 'agent_id': 'remote-helper', 'message': 'ask'})['request']
        self.assertEqual(remote_child['group_id'], gid)
        with self.assertRaises(Conflict):
            self.a.worker_call(child['id'], 'h-tok', 'collaborate', {'action': 'request', 'location': 'group', 'group_id': 'wrong', 'agent_id': 'remote-helper', 'message': 'x'})

    def test_session_guards_child_mirrors_notification_retry_and_assistance_wait_guards(self):
        self.ensure_peers()
        self.agent(self.a, 'papers')
        self.agent(self.a, 'other')

        # Session resume cannot cross agent or parent_request scope; mirrors never execute or reserve native sessions
        old = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'private'})['request']
        native = {'provider': 'custom', 'id': 'priv-sess'}
        with self.a.transaction() as db:
            row = self.a.get(old['id'], db)
            row.update(state='completed', native_session=native, parent_request='another-parent')
            self.a.save(db, row)
        for ag in ('papers', 'other'):
            hijacked = self.a.request({
                'location': 'local', 'agent_id': ag, 'message': 'hijack',
                'session': {'mode': 'resume', 'request_id': old['id'], 'instance_id': self.a.settings()['instance_id'], 'native_id': 'priv-sess'},
            })['request']
            with self.assertRaisesRegex(Conflict, 'same request source'):
                self.a.launch(hijacked['id'])

        parent = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'parent',
                                 'notification_route': 'missing', 'notification_level': 'attention'})['request']
        parent['executor'] = self.b.settings()['instance_id']
        mirror_child = dict(parent, id='child-mirror', origin=parent['executor'], parent_request=parent['id'],
                            executor=self.a.settings()['instance_id'], state='failed', error='boom', revision=1, native_session=native)
        with self.a.transaction() as db:
            self.a.import_children(db, parent, [mirror_child])
            self.assertIsNone(active_native(db, 'custom', 'priv-sess', self.a.store))
        with patch.object(self.a, 'prepare_resources', side_effect=AssertionError('Mirror must not launch')):
            self.a.launch('child-mirror')
        self.a.deliver_notifications()
        for f in list(self.engines[0].futures):
            f.result(timeout=3)
        notice = self.a.get('child-mirror')['notifications'][0]
        self.assertEqual(notice['status'], 'waiting_configuration')
        self.a.store.notification_channels({'missing': {'command': [sys.executable, '-c', 'print(\'{"delivered":true}\')']}}, revision=0)
        self.a.control('child-mirror', 'retry_notification', notification_id=notice['id'])
        self.a.deliver_notifications()
        for f in list(self.engines[0].futures):
            f.result(timeout=3)
        self.assertEqual(self.a.get('child-mirror')['notifications'][0]['status'], 'delivered')

        # Assistance wait requires registered native CLI session and blocks fresh retry without one
        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        key = self.a.store.publish(base.bp, base.implementations)['key']
        rid = self.a.store.create(key, 'missing session')['id']
        self.engines[0].tick(rid)
        tok = self.a.store.get(rid)['agent_sessions'][0]['token']
        req = self.a.request({'location': 'local', 'agent_id': 'papers', 'message': 'help', 'source': {'run_id': rid, 'task_id': 'init'}, 'token': tok})['request']
        with self.a.store.edit(rid) as cur:
            cur['executions'][0]['implementation']['command'] = [sys.executable, '-c', 'pass']
        with self.assertRaisesRegex(Invalid, 'native CLI session'):
            self.a.wait_assistance(rid, tok, 'init', [req['id']])

    def test_remote_node_source_tools_and_third_machine_helper_after_parent_exit(self):
        gid = self.groups()
        self.agent(self.b, 'research', groups=[gid])
        self.agent(self.c, 'helper', groups=[gid])
        res_impl = self.b.settings()['agents']['research']['implementation']
        self.b.config('agent', agent_id='research', agent={'implementation': dict(res_impl, resume_command=[sys.executable, '-c', 'pass', '{{session_id}}', '{{prompt}}'])})

        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        base.bp['nodes']['init']['inputs']['question'] = {'type': 'string'}
        base.bp['seed']['inputs']['question'] = {'literal': 'compare-trials'}
        base.implementations['init'] = {'options': {'default': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'research'}}}, 'default': 'default'}
        del base.bp['nodes']['init']['instructions']
        base.bp['nodes']['init']['skills'] = [{'name': 'method', 'path': 'skills/method/SKILL.md'}]
        skill_bytes = b'# Method\n' + b'x' * 300000
        key = install_pkg(self.a.store, make_archive({'loop_definition': base.bp, 'implementations': base.implementations},
                                                     {'skills/method/SKILL.md': (skill_bytes, False)}))['key']
        self.a.config('bind_loop', loop_key=key, group_id=gid)
        runid = self.a.store.create(key, 'remote wait & tools')['id']

        stopping = threading.Event()

        def _bg_scan():
            while not stopping.is_set():
                for cm in (self.a, self.b, self.c):
                    cm.last_scan = 0
                    cm.scan()
                    cm.process_rpcs()
                stopping.wait(0.01)

        scanner = threading.Thread(target=_bg_scan, daemon=True)
        scanner.start()
        self.addCleanup(lambda: (stopping.set(), scanner.join(2)))

        def remote_worker(command, prompt, *args, **kw):
            c = json.loads(prompt.split('\n', 1)[1])
            if c['kind'] == 'assistance':
                reply = self.c.worker_call(c['request_id'], c['token'], 'read_context', {})
                until = time.monotonic() + 6
                while reply['call']['state'] not in ('completed', 'failed') and time.monotonic() < until:
                    time.sleep(0.01)
                    reply = self.c.worker_call(c['request_id'], c['token'], 'source_result', {'id': reply['call']['id']})
                self.assertEqual(reply['call']['result']['context']['run']['id'], runid)
                return self.worker(command, prompt, *args, **kw)

            self.assertEqual(Path(c['context']['task']['skills'][0]['resolved_path']).read_bytes(), skill_bytes)
            self.assertEqual(c['inputs']['question'], 'compare-trials')
            self.b.worker_call(c['request_id'], c['token'], 'native_session', {'provider': 'custom', 'id': 'remote-wait-sess'})
            child = self.b.worker_call(c['request_id'], c['token'], 'collaborate', {
                'action': 'request', 'location': 'group', 'group_id': gid, 'agent_id': 'helper', 'message': '查论文',
            })['request']
            for tool, targs in [('collaborate', {'action': 'wait', 'task_id': 'init', 'request_ids': [child['id']], 'seconds': 10}), ('finish', {})]:
                cid = self.b.worker_call(c['request_id'], c['token'], 'source_call', {'tool': tool, 'arguments': targs})['call']['id']
                until = time.monotonic() + 6
                while time.monotonic() < until:
                    st = self.b.get(c['request_id'])['rpc'][cid]
                    if st['state'] == 'completed':
                        break
                    if st['state'] == 'failed':
                        raise AssertionError(st['error'])
                    time.sleep(0.01)
            self.b.worker_call(c['request_id'], c['token'], 'complete', {'result': {}})
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=remote_worker):
            self.engines[0].tick(runid)
            self.cycle(lambda: self.a.store.get(runid)['tasks']['init']['status'] == 'ready', timeout=15)

        stopping.set()
        scanner.join(2)
        run = self.a.store.get(runid)
        self.assertEqual(run['tasks']['init']['assistance_results'][0]['result']['papers'], ['one'])
        self.assertEqual((self.b.store.list(), self.c.store.list()), ([], []))


class CommunicationArchiveSpaceViewAndHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_archive_hot_drain_lost_receipt_wrong_scope_and_multipart_recovery(self):
        a, b = [Communication(Store(self.root / f'{n}.db')) for n in ('a', 'b')]
        gid = next(iter(a.config('team', link=str(self.root / 'nas'), create=True)['configuration']['groups']))
        b.config('team', link=str(self.root / 'nas'))
        aid, bid = a.settings()['instance_id'], b.settings()['instance_id']
        row = {'id': 'req-arch', 'origin': aid, 'executor': bid, 'group_id': gid, 'assignment_id': 'asg-1', 'state': 'assigned'}
        with a.transaction() as db:
            a.save(db, row)

        def scan(*comms):
            for cm in comms:
                cm.last_scan = 0
                cm.scan()

        def emit_prog(txt='working', seq=1):
            with b.transaction() as db:
                ident = b.emit(db, row, aid, 'progress', {'sequence': seq, 'state': 'running', 'progress': {'text': txt}})
                return json.loads(db.execute('SELECT document FROM communication_outbox WHERE id=?', (ident,)).fetchone()[0])

        scan(a, b)
        msgs = [emit_prog(seq=i) for i in range(1, 4)]
        scan(b, a, a, b, a, b)
        self.assertFalse(list((self.root / 'nas/agents/messages').glob('*/*.json')))
        with patch('loop_anything.runtime.communication.read_message', wraps=read_message) as reads:
            scan(a, b)
            self.assertEqual(reads.call_count, 0)

        # Wrong receipt scope rejected; lost ACK republished after restart; archive error does not block new delivery
        m4 = emit_prog('step-4', seq=4)
        scan(b, a)
        with a.store.connection() as db:
            ack4 = json.loads(db.execute("SELECT document FROM communication_outbox WHERE json_extract(document,'$.payload.message_id')=?", (m4['id'],)).fetchone()[0])
        for fld in ('group_id', 'request_id', 'assignment_id', 'sender', 'target'):
            with self.assertRaises(Conflict):
                b.receive(dict(ack4, **{fld: 'wrong'}))
        a = Communication(Store(a.store.filename))
        scan(a, b, a, b)

        # Multipart archive interruption recovers cleanly
        big = emit_prog('large' * 280000, seq=5)
        scan(b, a, a)
        with a.store.connection() as db:
            ack_big = json.loads(db.execute("SELECT document FROM communication_outbox WHERE json_extract(document,'$.payload.message_id')=?", (big['id'],)).fetchone()[0])
        b.receive(ack_big)
        with patch('loop_anything.runtime.communication.publish_message', side_effect=OSError('NAS unavailable')):
            archive_drain(b, self.root / 'nas/agents', gid)
        self.assertIn('NAS unavailable', b.transport_error)
        b = Communication(Store(b.store.filename))
        scan(b)
        self.assertEqual(len(list((self.root / 'nas/agents/archive').glob(f'*/*/{big["id"]}.json'))), 1)

    def test_shared_spaces_discovery_remount_standalone_dispatch_and_escape_guards(self):
        a, b = comm_service(Store(self.root / 'sa.db')), comm_service(Store(self.root / 'sb.db'))
        nas = self.root / 'space-nas'
        nas.mkdir()
        with self.assertRaisesRegex(Invalid, 'Mount'):
            a.config('space', path=str(self.root / 'missing'))

        sid = a.config('space', path=str(nas), name='Research')['space_id']
        grp = next(iter(a.config('group', space_id=sid, name='Papers', description='Paper help', create=True)['configuration']['groups'].values()))

        # Path escape & symlink escape rejected
        b.config('space', path=str(nas))
        for bad_rel in ('../outside', '/tmp/group', 'nested/group'):
            with self.assertRaises(Invalid):
                b.config('group', space_id=sid, relative_path=bad_rel, group_id=grp['id'])
        outside = self.root / 'outside'
        outside.mkdir()
        (nas / 'groups/symlink').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(Invalid):
            b.config('group', space_id=sid, relative_path='symlink', group_id=grp['id'])
        (nas / 'groups/symlink').unlink()

        # Broken sibling group does not hide valid group; join + explicit exposure works without leaking secret command
        (nas / 'groups/bad').mkdir()
        (nas / 'groups/bad/group.json').write_text('broken')
        rows = comm_tool_call(b.store, 'communication', {'action': 'workspace', 'discover': True})['shared_spaces']
        self.assertEqual((len(rows[0]['groups']), len(rows[0]['errors'])), (1, 1))
        b.config('group', space_id=sid, relative_path=grp['relative_path'], group_id=grp['id'])
        b.config('agent', agent_id='papers', task_confirmed=True, agent={
            'name': 'Paper Agent', 'description': 'Find papers', 'groups': [grp['id']],
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'print("local-secret-cmd")']},
        })
        b.last_scan = 0
        b.scan()
        a.last_scan = 0
        a.scan()
        self.assertNotIn('local-secret-cmd', json.dumps(a.directory()))

        # Remounting directory updates group path & accepts standalone DispatchClient
        renamed = self.root / 'remounted'
        nas.rename(renamed)
        a.config('space', space_id=sid, path=str(renamed))
        link = join_instructions(a, grp['id'])['team_link']
        client = DispatchClient(self.root / 'sender')
        self.assertEqual(client.configure(link)['team']['id'], grp['id'])

    def test_compact_views_bounded_followups_and_lossless_log_pagination(self):
        eng_a, eng_b = Engine(Store(self.root / 'va.db')), Engine(Store(self.root / 'vb.db'))
        self.addCleanup(eng_a.close)
        self.addCleanup(eng_b.close)
        a, b = eng_a.communication, eng_b.communication
        a.config('agent', agent_id='papers', task_confirmed=True, agent={
            'name': '论文助手', 'description': '查论文',
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
        })

        def make_noisy(ident):
            with a.transaction() as db:
                row = a.get(ident, db)
                row.update(state='completed', result={'answer': 42, 'token': 'business-value'},
                           history=[{'text': 'history-noise' * 5000}], last_sent='transport-noise' * 5000,
                           logs=['log-noise' * 5000])
                a.save(db, row)

        ident = a.request({'location': 'local', 'agent_id': 'papers', 'message': 'Analyze',
                           'context': {'task': 'Compare', 'dataset': 'shared/papers'}})['request']['id']
        make_noisy(ident)
        compact = comm_tool_call(a.store, 'collaborate', {'action': 'read', 'request_id': ident})['request']
        for fld in ('context', 'history', 'last_sent', 'logs'):
            self.assertNotIn(fld, compact)
        self.assertEqual(compact['result'], {'answer': 42, 'token': 'business-value'})

        lengths = []
        cur = ident
        for _ in range(4):
            make_noisy(cur)
            nxt = a.control(cur, 'followup', message='Explain', resume=False)['request']['id']
            ctx = a.get(nxt)['context']
            self.assertEqual(ctx['original_context']['dataset'], 'shared/papers')
            self.assertNotIn('noise', json.dumps(ctx))
            lengths.append(len(json.dumps(ctx)))
            cur = nxt
        self.assertLess(max(lengths) - min(lengths), 200)

        # Lossless Unicode + null-byte log pagination for both local terminal & remote communication_logs
        for local in (True, False):
            lid = a.request({'location': 'local', 'agent_id': 'papers', 'message': 'Logs'})['request']['id']
            expected = ['首段😀' * 1000 + '\0末尾', '\0开头', ''] + [f'part-{i}\n' for i in range(25)]
            with a.transaction() as db:
                if local:
                    eng_a.terminals.create('', lid, 'terminal-' + lid, _db=db)
                    tbl, col, owner = 'execution_output', 'session_id', 'terminal-' + lid
                else:
                    row = a.get(lid, db)
                    row['executor'] = b.settings()['instance_id']
                    a.save(db, row)
                    tbl, col, owner = 'communication_logs', 'request_id', lid
                db.executemany(f'INSERT INTO {tbl} ({col},sequence,text) VALUES (?,?,?)', [(owner, i, t) for i, t in enumerate(expected, 1)])
            after = offset = 0
            chunks = []
            for _ in range(40):
                page = comm_tool_call(a.store, 'collaborate', {'action': 'read', 'request_id': lid, 'include_logs': True, 'after': after, 'offset': offset, 'max_chars': 997})['request']
                chunks.append(''.join(x['text'] for x in page['logs']))
                after, offset = page['log_cursor'], page['log_offset']
                if not page['log_more']:
                    break
            self.assertEqual(''.join(chunks), ''.join(expected))

    def test_fast_two_platform_http_exchange_scoped_credentials_and_remote_node(self):
        worker_py = self.root / 'worker.py'
        worker_py.write_text(HTTP_WORKER)
        platforms, urls = [], []
        stopping = threading.Event()

        for name in ('ha', 'hb'):
            st = Store(self.root / f'{name}.db')
            eng = Engine(st)
            tools = PlatformTools(st)

            class Handler(BaseHTTPRequestHandler):
                def __init__(self, *a, _eng=eng, _tools=tools, **kw):
                    self._eng = _eng
                    self._tools = _tools
                    super().__init__(*a, **kw)

                def log_message(self, *_):
                    pass

                def _reply(self, obj, code=200):
                    raw = json.dumps(obj).encode('utf-8')
                    self.send_response(code)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(raw)))
                    try:
                        self.end_headers()
                        self.wfile.write(raw)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

                def do_GET(self):
                    parts = self.path.split('?', 1)[0].strip('/').split('/')
                    if parts == ['api', 'platform']:
                        self._reply({'workspace_id': self._eng.communication.settings()['instance_id'], 'keep_awake': {'active': False}})
                    elif len(parts) == 5 and parts[0] == 'communication' and parts[3:] == ['api', 'tools']:
                        self._reply(self._eng.communication.scoped_definitions(parts[1], parts[2]))
                    else:
                        self._reply({'error': 'not found'}, 404)

                def do_POST(self):
                    parts = self.path.split('?', 1)[0].strip('/').split('/')
                    body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                    if len(parts) == 5 and parts[0] == 'communication' and parts[3:] == ['api', 'tools']:
                        res = self._eng.communication.scoped_tool(parts[1], parts[2], body['tool'], body.get('arguments', {}))
                        self._reply(dict(res, ok=not bool(res.get('pending'))))
                    else:
                        res = self._tools.respond(body['tool'], body.get('arguments', {}))
                        res['workspace_id'] = self._eng.communication.settings()['instance_id']
                        self._reply(res, 200 if res.get('ok') else 400)

            srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            url = f'http://127.0.0.1:{srv.server_port}'
            eng.platform_url = url
            eng.web_url = url
            t = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            t.start()
            platforms.append((eng, srv, t))
            urls.append(url)

        def _pump():
            while not stopping.is_set():
                for eng, _, _ in platforms:
                    try:
                        eng.communication.last_scan = 0
                        eng.communication.tick()
                        for r in eng.store.scheduling_list():
                            eng.tick(r['id'])
                    except Exception:
                        pass
                stopping.wait(0.015)

        pumper = threading.Thread(target=_pump, daemon=True)
        pumper.start()

        def cleanup():
            stopping.set()
            pumper.join(2)
            for eng, srv, t in platforms:
                srv.shutdown()
                t.join(2)
                srv.server_close()
                eng.close()

        self.addCleanup(cleanup)

        def call_api(idx, name, args):
            req = Request(urls[idx] + '/api/tools', data=json.dumps({'tool': name, 'arguments': args}).encode(),
                          headers={'Content-Type': 'application/json', 'X-Loop-Anything': 'workspace'})
            with urlopen(req, timeout=10) as f:
                val = json.load(f)
            self.assertTrue(val.get('ok'), val)
            return val

        grp = call_api(0, 'communication', {'action': 'config', 'operation': 'team', 'link': str(self.root / 'http-nas'), 'create': True})
        gid = next(iter(grp['configuration']['groups']))
        call_api(1, 'communication', {'action': 'config', 'operation': 'team', 'link': str(self.root / 'http-nas')})
        call_api(1, 'notifications_config', {'action': 'set_channels', 'revision': 0, 'channels': {
            'test-outlet': {'label': '测试投递', 'command': [sys.executable, '-c', 'import json;print(json.dumps({"delivered":True,"channel":"test"}))']},
        }})
        binding = call_api(1, 'communication', {'action': 'config', 'operation': 'group_notifications', 'group_id': gid, 'notification_route': 'test-outlet'})['notification_binding']
        call_api(1, 'communication', {
            'action': 'config', 'operation': 'agent', 'task_confirmed': True, 'agent_id': 'papers',
            'agent': {'description': '查找研究论文', 'name': '论文助手', 'local': True, 'groups': [gid],
                      'implementation': {'kind': 'agent', 'command': [sys.executable, str(worker_py)], 'agent_cli': 'custom',
                                         'resume_command': [sys.executable, str(worker_py), '{{prompt}}', '{{session_id}}']}},
        })

        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            ginfo = next(g for g in call_api(0, 'communication', {'action': 'status', 'group_id': gid})['groups'] if g['id'] == gid)
            if ginfo.get('notification_bindings', {}).get(binding['sender_instance'], {}).get('id') == binding['id']:
                break
            time.sleep(0.015)

        # Group request + third-machine notification receipt + local followup session resume + remote node_execution
        created = call_api(0, 'collaborate', {'action': 'request', 'location': 'group', 'group_id': gid, 'agent_id': 'papers',
                                              'message': '查论文', 'context': {'task': '分析实验结果'}})['request']['id']
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            res = call_api(0, 'collaborate', {'action': 'read', 'request_id': created})['request']
            if res['state'] == 'completed' and any(n.get('state') == 'completed' and n.get('status') == 'delivered' for n in res.get('notifications', [])):
                break
            time.sleep(0.015)
        self.assertEqual((res['state'], res['result']['papers']), ('completed', ['example']))

        loc_id = call_api(1, 'collaborate', {'action': 'request', 'location': 'local', 'agent_id': 'papers', 'message': '本地查'})['request']['id']
        deadline = time.monotonic() + 8
        while call_api(1, 'collaborate', {'action': 'read', 'request_id': loc_id})['request']['state'] != 'completed' and time.monotonic() < deadline:
            time.sleep(0.015)
        loc_res = call_api(1, 'collaborate', {'action': 'read', 'request_id': loc_id})['request']
        resumed = call_api(1, 'collaborate', {'action': 'control', 'request_id': loc_id, 'operation': 'followup', 'message': '继续解释', 'resume': True})['request']['id']
        deadline = time.monotonic() + 8
        while call_api(1, 'collaborate', {'action': 'read', 'request_id': resumed})['request']['state'] != 'completed' and time.monotonic() < deadline:
            time.sleep(0.015)
        cont = call_api(1, 'collaborate', {'action': 'read', 'request_id': resumed})['request']
        self.assertEqual((cont['native_session']['id'], cont['result']['message']), (loc_res['native_session']['id'], '继续解释'))

        fixture = RuntimeFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.implementations['init'] = {'options': {'default': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'papers'}}}, 'default': 'default'}
        key = platforms[0][0].store.publish(fixture.bp, fixture.implementations)['key']
        call_api(0, 'communication', {'action': 'config', 'operation': 'bind_loop', 'loop_key': key, 'group_id': gid})
        runid = platforms[0][0].store.create(key, 'real remote node')['id']
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            actual = platforms[0][0].store.get(runid)
            if actual['tasks']['init']['status'] == 'completed' and not actual['agent_sessions'] and not platforms[1][0].communication.live:
                comm_id = actual['executions'][-1].get('communication_id')
                if not comm_id or call_api(0, 'collaborate', {'action': 'read', 'request_id': comm_id})['request']['state'] == 'completed':
                    break
            time.sleep(0.015)
        self.assertEqual((actual['tasks']['init']['status'], actual['records']['a'][0]['value']), ('completed', 'A'))


class BaseCompactionAndNativeCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_native_base_v3_views_record_matrix_and_no_legacy_retry(self):
        media = core.Base({'app_token': 'test', 'table_id': 'tbl-test', 'schema_version': 2})
        views = [{'id': 'view-default', 'name': 'Grid'}]
        visible = {}

        def fake_shortcut(args, **_kw):
            op = args[1]
            flag = lambda n: args[args.index('--' + n) + 1]
            if op == '+view-list':
                return {'data': {'views': list(views), 'total': len(views)}}
            if op == '+view-rename':
                views[0]['name'] = flag('name')
            elif op == '+view-create':
                views.append({'id': f'view-{len(views)}', 'name': json.loads(flag('json'))['name']})
            elif op == '+view-set-visible-fields':
                visible[flag('view-id')] = json.loads(flag('json'))['visible_fields']
            return {'data': {}}

        with patch.object(media, 'shortcut', side_effect=fake_shortcut):
            media.setup_views()
            media.setup_views()
        self.assertEqual((len(views), media.config['views']['请求与结果']), (3, 'view-default'))
        self.assertTrue(all('key' not in flds and 'value' not in flds for flds in visible.values()))

        payload = {'value': '完整回复' * 5000, 'count': 1}

        def fake_cli(args, **kw):
            op = args[2]
            if op == '+record-upsert':
                self.assertEqual(args[args.index('--json') + 1], '@./body.json')
                self.assertEqual(json.loads((Path(kw['cwd']) / 'body.json').read_text()), payload)
                ans = {'record': {'record_id_list': ['rec-one']}, 'created': True}
            elif op == '+record-list':
                offset = int(args[args.index('--offset') + 1])
                ans = {'fields': ['value', 'count'], 'record_id_list': [f'rec-{offset}'], 'data': [[payload['value'], 1]], 'has_more': offset == 0}
            else:
                ans = {'fields': ['value', 'count'], 'record_id_list': ['rec-one'], 'data': [[payload['value'], 1]], 'has_more': False}
            return subprocess.CompletedProcess(args, 0, json.dumps({'ok': True, 'data': ans}), '')

        with patch.object(core.subprocess, 'run', side_effect=fake_cli):
            self.assertEqual(media.write_record(payload)['record_id'], 'rec-one')
            self.assertEqual(len(media.rows('key', 'results/request-"quoted".json')), 2)
            self.assertEqual(media.get_record('rec-one')['fields'], payload)

        with self.assertRaisesRegex(ValueError, 'matrix'):
            media.matrix_records({'fields': ['value'], 'record_id_list': ['rec-one'], 'data': []})
        with patch.object(core.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', json.dumps({'ok': False, 'error': {'message': 'Missing base:record:read'}}))) as run_err:
            with self.assertRaisesRegex(ValueError, 'base:record:read'):
                media.rows('key', 'x')
            self.assertEqual(run_err.call_count, 1)

    def test_base_compaction_cloud_retention_progress_coalescing_and_file_references(self):
        media = _FakeBase().ensure()
        media.interval = 0
        team = dict(media.config, id='team-compact', name='Team', enabled=True, transport='feishu_base')
        with patch('loop_anything.runtime.team_transport.connect', return_value=media), \
             patch('loop_anything.runtime.team_transport.join', return_value=team), \
             patch('dispatch.connect', return_value=media):
            eng_a, eng_b = Engine(Store(self.root / 'ca.db')), Engine(Store(self.root / 'cb.db'))
            self.addCleanup(eng_a.close)
            self.addCleanup(eng_b.close)
            a, b = eng_a.communication, eng_b.communication
            for cm in (a, b):
                cm.config('team', link='unused')
            b.config('agent', agent_id='a', task_confirmed=True, agent={
                'name': 'Agent', 'description': 'Help', 'groups': [team['id']],
                'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
            })

            # Probe without delete permission; results stay in cloud without local mirror or delete permission
            with patch.object(media, 'delete', side_effect=AssertionError('No delete permission')):
                self.assertTrue(a.config('probe', group_id=team['id'])['read_write_verified'])
                self.assertTrue(a.config('probe', group_id=team['id'])['read_write_verified'])
            self.assertEqual(len(media.rows('bucket', 'checks')), 1)

            client = DispatchClient(self.root / 'client')
            client.config = {'teams': {team['id']: team}, 'default_team': team['id'], 'origin': 'client-test'}
            ident = client.submit({'agent_id': 'a', 'message': 'Full answer'})['request']['id']
            answer = {'evidence': '完整证据' * 2000}

            def worker(command, prompt, *_a, **_kw):
                c = json.loads(prompt.split('\n', 1)[1])
                b.worker_call(c['request_id'], c['token'], 'complete', {'result': answer})
                return subprocess.CompletedProcess(command, 0, '', '')

            with patch('loop_anything.runtime.host_runtime.run_command', side_effect=worker):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    b.last_scan = 0
                    b._team_scan_times = {}
                    b.tick()
                    if b.requests() and b.get(ident)['state'] == 'completed':
                        break
                    time.sleep(0.01)
            b.last_scan = 0
            b._team_scan_times = {}
            b.scan()
            with patch.object(media, 'delete', side_effect=AssertionError('No automatic cloud deletion')):
                self.assertEqual(client.read(ident)['result'], answer)
            self.assertFalse((self.root / 'client/results' / f'{ident}.json').exists())

            # Progress coalesces without automatic terminal log transfer; logs fetched only on demand
            log_id = 'request-log'
            row = {'id': log_id, 'origin': a.settings()['instance_id'], 'executor': b.settings()['instance_id'],
                   'group_id': team['id'], 'scope_group_id': team['id'], 'assignment_id': 'asg', 'kind': 'assistance',
                   'state': 'running', 'message': 'Work', 'source': {}, 'session': {'mode': 'new'}, 'result_schema': {'type': 'object'}}
            for cm in (a, b):
                with cm.transaction() as db:
                    cm.save(db, dict(row))
            with b.transaction() as db:
                db.execute('INSERT INTO communication_logs VALUES (?,?,?)', (log_id, 1, 'ABCDEFGHIJK'))
            for i in range(6):
                with b.transaction() as db:
                    cur = b.get(log_id, db)
                    cur['progress'] = {'text': str(i)}
                    b.save(db, cur)
                b.send_progress(log_id)
            with b.store.connection() as db:
                out_rows = [json.loads(r[0]) for r in db.execute('SELECT document FROM communication_outbox')]
            self.assertEqual((len(out_rows), out_rows[0]['payload']['logs']), (1, []))
            for cm in (b, a, a, b):
                cm.last_scan = 0
                cm._team_scan_times = {}
                cm.scan()
            self.assertTrue(a.read(log_id, include_logs=True, max_chars=4)['request']['logs_pending'])
            for cm in (a, b, b, a):
                cm.last_scan = 0
                cm._team_scan_times = {}
                cm.scan()
            self.assertEqual(a.read(log_id, include_logs=True, max_chars=4)['request']['logs'], [{'sequence': 1, 'text': 'ABCD'}])

            # Shared file references neither upload nor read/delete local artifact files
            artifact = self.root / 'report.txt'
            artifact.write_text('完整报告')
            ref_doc = {'id': 'req-ref', 'result': {'artifacts': [{'path': str(artifact), 'description': '报告'}]}}
            with patch.object(media, 'upload_attachment', side_effect=AssertionError('Unexpected upload')):
                media.put('results/req-ref.json', ref_doc)
                self.assertEqual(media.get('results/req-ref.json'), ref_doc)
                media.delete('results/req-ref.json')
            self.assertEqual(artifact.read_text(), '完整报告')


if __name__ == '__main__':
    unittest.main()
