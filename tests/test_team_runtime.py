"""Consolidated team NAS/HTTP runtime, remote executor Receiver, routing workspace rebind, skill sync, and cached wheel upgrade tests."""
import base64
import copy
import csv
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError
import venv
import zipfile

from loop_anything.capabilities import LOADED_BUILD, VERSION, service_info
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install as install_pkg, load_installed, make_archive
from loop_anything.packaging.skill_bundle import build_wheel, bundle, install_skills
from loop_anything.paths import platform_skill_directory
from loop_anything.runtime.agent_prompt import process_prompt, receiver_context
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.executor_client import RECEIVER_REVISION, Receiver
from loop_anything.runtime.executor_resources import materialize, platform_skill_bundle
from loop_anything.runtime.executors import MIN_RECEIVER_REVISION, RemotePending, run as remote_run
from loop_anything.runtime.host_runtime import CommandNotStopped, lock_database, run_command
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.local_tasks import LocalRuntime, TaskRegistry
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.process_session import ProcessSession
from loop_anything.runtime.service import definition as service_definition
from loop_anything.runtime.store import Store
from loop_anything.runtime.team_transport import core
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import RuntimeFixture, seeded_draft, task_spec

ROOT = Path(__file__).resolve().parents[1]


NAS_NODE_CLI = r'''import json,sys
from pathlib import Path
state_path,mode,native,prompt=sys.argv[1:]
c=json.loads(prompt.split('Run context:'+chr(10),1)[-1])
sys.path.insert(0,str(Path(c['platform_client']).parent))
from call import fetch
def call(name,args):
 if not (name=='collaborate' and args.get('action') in ('request','read')):args=dict(args,run_id=c['run_id'],token=c['token'])
 v=fetch(c['platform_url']+'/api/tools',json.dumps({'tool':name,'arguments':args}).encode())
 assert v.get('ok'),v
 return v
p=Path(state_path)
if mode=='new':
 p.write_text(json.dumps({'session':native,'memory':'reasoning-before-assistance','calls':['new']}))
 call('control_run',{'action':'register_session','execution_id':c['execution_id'],'provider':'custom','session_id':native})
 helper=call('collaborate',{'action':'request','location':'local','agent_id':'helper','message':'find paper','source':{'run_id':c['run_id'],'task_id':c['task_id']},'token':c['token']})['request']
 call('collaborate',{'action':'wait','task_id':c['task_id'],'request_ids':[helper['id']],'seconds':30})
else:
 state=json.loads(p.read_text());assert native==state['session']
 state['calls'].append(mode);p.write_text(json.dumps(state))
 call('read_task',{'task_id':c['task_id']})
 call('report_task',{'task_id':c['task_id'],'event':'completed','report_id':'after-assistance',
  'envelope':{'settings':{'objective':'continuous reasoning'},'outputs':{'a':state['memory'],'b':c['assistance_results'][0]['result']['paper']}}})
call('finish',{})
'''

NAS_HELPER_CLI = r'''import json,sys
from pathlib import Path
c=json.loads(sys.stdin.read())
sys.path.insert(0,str(Path(c['platform_client']).parent))
from call import fetch
body=json.dumps({'tool':'communication_execute','arguments':{'request_id':c['request_id'],'token':c['token'],'tool':'complete','arguments':{'result':{'paper':'paper-found'}}}}).encode()
assert fetch(c['platform_url']+'/api/tools',body)['ok']
'''


class TeamRuntimeAndExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = patch.dict(
            os.environ,
            LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'identity'),
            LOOP_ANYTHING_SPACES=str(self.root / 'spaces.json'),
            LOOP_ANYTHING_WORK='',
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def pump(self, fn, predicate, timeout=12):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            fn()
            if predicate():
                return
            time.sleep(0.01)
        self.fail('Timed out waiting for team runtime condition')

    @staticmethod
    def settled(engine):
        return not engine.executors.waiting and not engine.executors.completing and all(f.done() for f in engine.futures)

    def setup_service(self, database_on_nas=False):
        store = Store(self.root / ('team' if database_on_nas else 'server') / 'platform.sqlite3', journal_mode='DELETE')
        store.hosting_team = True
        engine = Engine(store)
        self.addCleanup(engine.close)
        box = ToolMailbox(store, self.root / 'team', engine)
        engine.platform_url = 'nas://' + str(box.root)
        engine.executors.root = box.root
        return store, engine, box, module('platform_transport')

    def test_local_runtime_deadlines_conditions_outage_retry_and_surviving_pid_guard(self):
        registry = TaskRegistry(self.root / 'personal')
        ran = self.root / 'ran'
        ident = registry.register({
            'name': 'Backup', 'every': 0.02, 'repeat': False,
            'command': [sys.executable, '-c', f'from pathlib import Path; Path({str(ran)!r}).write_text("done")'],
        })['id']
        self.assertEqual(registry.list()[0]['runtime']['status'], 'registered')
        LocalRuntime(registry, [ident]).run()
        self.assertEqual((ran.read_text(), registry.show(ident)['runtime']['status']), ('done', 'completed'))

        # Deadline cutoff between check and action expires without launching action; started action before cutoff completes then expires
        checked, agent = self.root / 'checked', self.root / 'agent'
        mark = lambda p: [sys.executable, '-c', 'import pathlib,sys;pathlib.Path(sys.argv[1]).touch()', str(p)]
        cut_id = registry.register({'name': 'Cut', 'every': 1, 'check': mark(checked), 'command': mark(agent),
                                    'until': '1970-01-01T00:25:00+00:00'})['id']
        with patch('loop_anything.runtime.local_tasks.time', wraps=time) as clock:
            clock.time.side_effect = lambda: 2000 if checked.exists() else 1000
            rt = LocalRuntime(registry, [cut_id])
            try:
                rt.tick()
                rt.items[cut_id]['future'].result(timeout=5)
                self.assertTrue(checked.exists() and not agent.exists())
                self.assertEqual(registry.show(cut_id)['runtime']['status'], 'expired')
            finally:
                rt.close()

        # Receiver outage retries cleanly and stop closes receiver while other schedules remain registered
        recv_id = registry.register({'name': 'Receiver', 'every': 0.01, 'receiver': {'server': 'http://127.0.0.1:1'}})['id']
        rt2 = LocalRuntime(registry, [recv_id])
        self.addCleanup(rt2.close)
        with patch.object(Receiver, 'tick', side_effect=OSError('offline')):
            rt2.move(rt2.items[recv_id], 'due')
            rt2.execute(recv_id)
        self.assertEqual(registry.show(recv_id)['runtime']['status'], 'waiting')
        registry.stop(recv_id)
        rt2.last_control = 0
        rt2.tick()
        self.assertTrue(rt2.items[recv_id]['receiver'].closed)

        # Killed scheduler cannot restart a surviving action PID until confirm_stopped
        pids = self.root / 'pids'
        survive_id = registry.register({
            'name': 'Controlled', 'every': 0.01, 'repeat': False,
            'command': [sys.executable, '-c', f'import os,time;from pathlib import Path;Path({str(pids)!r}).write_text(str(os.getpid()));time.sleep(30)'],
        })['id']
        argv = [sys.executable, '-m', 'loop_anything', 'client', 'local', '--root', str(registry.root), 'start', survive_id]
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.pump(lambda: None, lambda: pids.exists() and bool(pids.read_text().strip()) and bool((registry.show(survive_id).get('execution') or {}).get('pid')))
            proc.kill()
            proc.wait(5)
            pid = int(pids.read_text().strip())
            with self.assertRaisesRegex(Exception, 'Previous action|confirm'):
                LocalRuntime(registry, [survive_id])
            exec_id = registry.show(survive_id)['execution']['id']
            os.killpg(pid, signal.SIGTERM)
            registry.confirm_stopped(survive_id, exec_id, True)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
            if pids.exists():
                try:
                    os.killpg(int(pids.read_text().strip()), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def test_nas_tool_mailbox_idempotency_team_defaults_workspace_guard_and_mount_relocation(self):
        store, engine, box, client = self.setup_service(database_on_nas=True)
        # 1. Idempotent NAS invocation, malformed request resilience, DELETE journal mode
        (box.root / 'api/requests/aaa-bad.json').write_text('{')
        pending = client.invoke(engine.platform_url, 'edit_loop', {'action': 'create', 'name': 'Shared'}, 'api-once', wait=0)
        self.assertTrue(pending['pending'])
        box.tick()
        self.assertFalse(client.result(engine.platform_url, 'aaa-bad')['ok'])
        ans = client.result(engine.platform_url, 'api-once')
        self.assertTrue(ans['ok'])
        self.assertEqual(client.invoke(engine.platform_url, 'edit_loop', {'action': 'create', 'name': 'Shared'}, 'api-once', 0), ans)
        with self.assertRaises(ValueError):
            client.invoke(engine.platform_url, 'edit_loop', {'action': 'create', 'name': 'Different'}, 'api-once', 0)
        with store.connection() as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'delete')

        # 2. Mailbox cannot be claimed by an unrelated workspace; restart respects left or custom default_team
        other_store = Store(self.root / 'other-server/workspace.sqlite3')
        other_store.hosting_team = True
        other_engine = Engine(other_store)
        self.addCleanup(other_engine.close)
        with self.assertRaisesRegex(Invalid, 'another workspace'):
            ToolMailbox(other_store, box.root, other_engine)

        gid = box.agent_team['id']
        engine.communication.config('leave', group_id=gid)
        ToolMailbox(store, box.root, engine)
        self.assertIsNone(engine.communication.settings()['default_team'])
        custom_team = engine.communication.config('team', link=str(self.root / 'custom-agents'), create=True)['team']
        ToolMailbox(store, box.root, engine)
        self.assertEqual(engine.communication.settings()['default_team'], custom_team['id'])

        # 3. Client mount symlink & service mount directory move preserve workspace identity and verbatim business text
        tools = PlatformTools(store)
        draft = seeded_draft(tools, {'name': 'Portable'})
        draft = tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'], 'handbook': 'Portable.'})
        saved = tools.call('edit_loop', {'action': 'set_implementation', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
                                         'node_id': 'initialize', 'kind': 'agent', 'executor': 'exec-1', 'command': ['my-cli']})
        key = tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': saved['revision']})['key']

        alias = self.root / 'client-mount'
        alias.symlink_to(box.root, target_is_directory=True)
        literal_name = str(alias / 'literal-name')
        client.invoke('nas://' + str(alias), 'edit_loop', {'action': 'create', 'name': literal_name}, 'lit-req', wait=0)
        box.tick()
        self.assertTrue(any(d['loop_definition']['name'] == literal_name for d in store.drafts()))

        ws_id = engine.communication.settings()['instance_id']
        old_root = str(box.root)
        engine.close()
        moved = self.root / 'new-service-mount'
        box.root.rename(moved)
        with patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'other-machine')):
            rep_store = Store(moved / 'platform.sqlite3')
            rep_store.hosting_team = True
            rep_engine = Engine(rep_store)
            self.addCleanup(rep_engine.close)
            ToolMailbox(rep_store, moved, rep_engine)
            self.assertFalse(rep_engine.communication.identity_conflict)
            self.assertEqual(rep_engine.communication.settings()['instance_id'], ws_id)
            _, pkg_dir = load_installed(rep_store.filename, key)
            self.assertTrue(pkg_dir.is_dir() and str(moved) in str(pkg_dir))
            self.assertEqual(rep_engine.mounted_path(old_root + '/file'), str(moved.resolve() / 'file'))

    def test_receiver_command_external_cancel_offline_queue_and_package_transfer(self):
        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        base.store.hosting_team = True
        engine = base.engine
        box = ToolMailbox(base.store, self.root / 'team', engine)
        engine.platform_url = 'nas://' + str(box.root)
        engine.executors.root = box.root

        # 1. NAS Receiver deduplicates replayed packets & honors pre-launch cancellation
        receiver = Receiver({'server': engine.platform_url, 'name': 'CPU'}, self.root / 'receiver')
        self.addCleanup(receiver.close)
        receiver.tick()
        engine.executors.sync()

        effect = self.root / 'effects'
        cmd = [sys.executable, '-c', f'from pathlib import Path;p=Path({str(effect)!r});p.write_text((p.read_text() if p.exists() else "")+"x");print("complete")']
        call_once = lambda: remote_run(engine, {'kind': 'command', 'executor': receiver.ident}, cmd, '', 10, None, engine.stopping, None, 'call-once', {})
        with self.assertRaises(RemotePending):
            call_once()
        self.pump(lambda: (engine.executors.sync(), receiver.tick()), lambda: engine.executors.get('call-once')['state'] == 'completed')
        self.assertEqual((call_once().stdout.strip(), effect.read_text()), ('complete', 'x'))
        pkt = engine.executors.packet(engine.executors.get('call-once'))
        self.pump(lambda: (engine.executors.sync(), receiver.tick()), lambda: not receiver.jobs)
        core.publish_message(box.root / 'executors' / receiver.ident / 'inbox/call-once.json', pkt)
        receiver.tick()
        self.assertEqual(effect.read_text(), 'x')

        never = self.root / 'never'
        cancel_call = lambda: remote_run(engine, {'kind': 'command', 'executor': receiver.ident},
                                         [sys.executable, '-c', f'from pathlib import Path;Path({str(never)!r}).touch()'],
                                         '', 5, None, engine.stopping, None, 'cancel-pre', {})
        with self.assertRaises(RemotePending):
            cancel_call()
        engine.executors.control('cancel-pre', reason='revoked')
        engine.executors.sync()
        orig_submit = receiver.pool.submit
        with patch.object(receiver.pool, 'submit', side_effect=lambda *a, **k: (f := orig_submit(*a, **k), f.result(timeout=5))[0]):
            receiver.tick()
        engine.executors.sync()
        self.assertFalse(never.exists())
        self.assertEqual(engine.executors.get('cancel-pre')['execution_state'], 'not_started')
        self.assertEqual(cancel_call().returncode, 0)

        # 2. Private server package + external submit/observe over NAS Receiver
        bp = copy.deepcopy(base.bp)
        bp['handbook'] = {'path': 'skills/main.md', 'instructions': 'Read handbook.'}
        impls = copy.deepcopy(base.implementations)
        impls['init'] = {'options': {'default': {'kind': 'command', 'executor': receiver.ident, 'command': [sys.executable, 'scripts/worker.py']}}, 'default': 'default'}
        worker_py = (
            "import json,sys\nfrom pathlib import Path\n"
            "c=json.load(sys.stdin)\nassert Path(c['handbook']['resolved_path']).read_text()=='Portable handbook'\n"
            "print(json.dumps({'event':'completed','envelope':{'settings':{'objective':'Transport'},'outputs':{'a':'pkg-ok','b':'done'}}}))\n"
        ).encode()
        key = install_pkg(base.store, make_archive({'loop_definition': bp, 'implementations': impls},
                                                   {'skills/main.md': (b'Portable handbook', False), 'scripts/worker.py': (worker_py, False)}))['key']
        rid = base.store.create(key, 'Private package')['id']
        self.pump(lambda: (engine.tick(rid), engine.executors.sync(), receiver.tick()),
                  lambda: base.store.get(rid)['tasks']['init']['status'] in ('completed', 'fault') and self.settled(engine), timeout=15)
        self.assertEqual(base.store.get(rid)['records']['a'][-1]['value'], 'pkg-ok')

        base.implementations['produce'] = {'options': {'default': {
            'kind': 'external', 'executor': receiver.ident,
            'command': [sys.executable, '-c', 'print(\'{"external_id":"ext-1","poll_after":0.01,"event":"submitted"}\')'],
            'observe': [sys.executable, '-c', 'import json,sys;c=json.load(sys.stdin);assert c["external_id"]=="ext-1";print(\'{"event":"completed","envelope":{"outputs":{"text":"ext-ok"}}}\')'],
        }}, 'default': 'default'}
        base.initialize([task_spec('ext', 'produce', {'source': {'record': 'a'}}, {'text': 'ext.out'})])
        self.pump(lambda: (engine.executors.sync(), receiver.tick(), engine.tick(base.id)),
                  lambda: base.read()['tasks']['ext']['status'] == 'completed' and self.settled(engine), timeout=15)
        self.assertEqual(base.read()['records']['ext.out'][-1]['value'], 'ext-ok')

        # 3. Offline executor calls release all service pool threads without blocking local tasks
        engine.executors.register({'id': 'offline', 'name': 'Offline', 'owner': 'one', 'heartbeat': 0, 'receiver_revision': RECEIVER_REVISION})
        futs = [engine.pool.submit(remote_run, engine, {'kind': 'command', 'executor': 'offline'},
                                   ['must-not-run'], '', None, None, engine.stopping, None, f'p-{i}', {}) for i in range(12)]
        for f in futs:
            with self.assertRaises(RemotePending):
                f.result(timeout=5)
        self.assertEqual(engine.pool.submit(lambda: 'local-ok').result(timeout=2), 'local-ok')

    def test_service_restart_reattach_unknown_claim_confirm_and_large_payload_spillover(self):
        # 1. Service restart reattaches running remote command AND reconnects finished agent before recover()
        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        base.store.hosting_team = True
        engine = base.engine
        box = ToolMailbox(base.store, self.root / 'team', engine)
        engine.platform_url = 'nas://' + str(box.root)
        engine.executors.root = box.root
        receiver = Receiver({'server': engine.platform_url}, self.root / 'receiver')
        self.addCleanup(receiver.close)
        receiver.tick()
        engine.executors.sync()

        began, release = self.root / 'began', self.root / 'release'
        code = (f'import time,json;from pathlib import Path;p=Path({str(began)!r});p.write_text((p.read_text() if p.exists() else "")+"x")\n'
                f'while not Path({str(release)!r}).exists():time.sleep(.01)\n'
                'print(json.dumps({"event":"completed","envelope":{"outputs":{"text":"survived"}}}))')
        base.implementations['produce'] = {'options': {'default': {'kind': 'command', 'executor': receiver.ident, 'command': [sys.executable, '-c', code]}}, 'default': 'default'}
        base.initialize([task_spec('job', 'produce', {'source': {'record': 'a'}}, {'text': 'out'})])
        self.pump(lambda: (engine.executors.sync(), receiver.tick()), lambda: began.exists())
        engine.close()

        rep = Engine(base.store)
        self.addCleanup(rep.close)
        rep.platform_url = 'nas://' + str(box.root)
        rep.executors.root = box.root
        rep.recover()
        release.touch()
        self.pump(lambda: (rep.executors.sync(), receiver.tick()), lambda: base.read()['tasks']['job']['status'] == 'completed')
        self.assertEqual((began.read_text(), base.read()['records']['out'][-1]['value']), ('x', 'survived'))

        # 2. Interrupted 'starting' receipt becomes 'unknown' and blocks retry until confirm_stopped=True
        effect = self.root / 'must-not-run'
        icall = lambda: remote_run(rep, {'kind': 'command', 'executor': receiver.ident},
                                   [sys.executable, '-c', f'from pathlib import Path;Path({str(effect)!r}).touch()'],
                                   '', 10, None, rep.stopping, None, 'call-interrupted', {})
        with self.assertRaises(RemotePending):
            icall()
        self.pump(rep.executors.sync, lambda: (box.root / 'executors' / receiver.ident / 'inbox/call-interrupted.json').exists())
        pkt = rep.executors.packet(rep.executors.get('call-interrupted'))
        core.atomic_json(receiver.file('call-interrupted'), {'packet': pkt, 'update': {'state': 'starting', 'sequence': 1, 'control_cursor': 0}})
        self.pump(lambda: (receiver.tick(), rep.executors.sync()), lambda: rep.executors.get('call-interrupted')['state'] == 'unknown')
        with self.assertRaises(CommandNotStopped):
            icall()
        self.assertFalse(effect.exists())
        self.assertTrue(rep.executors.confirm_stopped('call-interrupted')['confirmed'])

        # 3. 2MB NAS result larger than inline limit survives Receiver restart without re-execution
        size = 2 * 1024 * 1024
        large_eff = self.root / 'large-eff'
        lcode = f'from pathlib import Path;p=Path({str(large_eff)!r});p.write_text((p.read_text() if p.exists() else "")+"x");print("z"*{size},end="")'
        lcall = lambda: remote_run(rep, {'kind': 'command', 'executor': receiver.ident}, [sys.executable, '-c', lcode],
                                   '', 10, None, rep.stopping, None, 'large-nas', {})
        with self.assertRaises(RemotePending):
            lcall()
        rep.executors.sync()
        receiver.tick()
        self.pump(lambda: None, lambda: receiver.jobs['large-nas']['future'].done())
        receiver.close()
        receiver2 = Receiver({'server': rep.platform_url}, self.root / 'receiver')
        self.addCleanup(receiver2.close)
        rep.executors.sync()
        self.pump(lambda: (receiver2.tick(), rep.executors.sync()), lambda: rep.executors.get('large-nas')['state'] == 'completed', 15)
        self.assertEqual((lcall().stdout, large_eff.read_text()), ('z' * size, 'x'))

    def test_remote_agent_session_resume_over_nas_and_http_pty_terminal(self):
        # 1. Remote Agent assistance wait + exact session resume over NAS ToolMailbox + Receiver
        base = RuntimeFixture()
        base.setUp()
        self.addCleanup(base.tearDown)
        base.store.hosting_team = True
        engine = base.engine
        box = ToolMailbox(base.store, self.root / 'team', engine)
        engine.platform_url = 'nas://' + str(box.root)
        engine.executors.root = box.root
        receiver = Receiver({'server': engine.platform_url, 'capacity': 2}, self.root / 'receiver')
        self.addCleanup(receiver.close)
        receiver.tick()
        engine.executors.sync()

        script = self.root / 'nas_node.py'
        script.write_text(NAS_NODE_CLI)
        state_file = self.root / 'session.json'
        PlatformTools(base.store).call('communication', {
            'action': 'config', 'operation': 'agent', 'agent_id': 'helper',
            'agent': {'name': 'helper', 'description': 'Find paper', 'local': True,
                      'implementation': {'kind': 'agent', 'executor': receiver.ident, 'command': [sys.executable, '-c', NAS_HELPER_CLI], 'prompt': '{{context}}'}},
        })
        base.implementations['init'] = {'options': {'default': {
            'kind': 'agent', 'executor': receiver.ident, 'terminal': True, 'agent_cli': 'custom', 'prompt': '{{context}}',
            'command': [sys.executable, str(script), str(state_file), 'new', '{{session_id}}', '{{prompt}}'],
            'resume_command': [sys.executable, str(script), str(state_file), 'resume', '{{session_id}}', '{{prompt}}'],
        }}, 'default': 'default'}
        key = base.store.publish(base.bp, base.implementations)['key']
        rid = base.store.create(key, 'wait remotely')['id']
        self.pump(lambda: (box.tick(), engine.executors.sync(), receiver.tick(), engine.communication.tick(), engine.tick(rid)),
                  lambda: base.store.get(rid)['tasks']['init']['status'] in ('completed', 'fault') and self.settled(engine), 25)
        run = base.store.get(rid)
        self.assertEqual(run['tasks']['init']['status'], 'completed', run['history'])
        mem = json.loads(state_file.read_text())
        self.assertEqual(mem['calls'], ['new', 'resume'])
        self.assertEqual([e['native_session']['id'] for e in run['executions']], [mem['session']] * 2)

        # 2. HTTP Receiver interactive PTY terminal input + resize + local PTY \x1b[6n cursor query
        platform = PlatformTools(base.store)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.path == '/api/executors/poll':
                    res = dict(ok=True, **engine.executors.poll(data['worker']))
                elif self.path == '/api/executors/report':
                    res = dict(ok=True, **engine.executors.report(data['id'], data['token'], data['update']))
                else:
                    res = platform.respond(data['tool'], data['arguments'])
                raw = json.dumps(res).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(lambda: (server.shutdown(), srv_thread.join(), server.server_close()))

        http_recv = Receiver({'server': f'http://127.0.0.1:{server.server_port}'}, self.root / 'http-receiver')
        self.addCleanup(http_recv.close)
        http_recv.tick()
        session = engine.terminals.create('run', 'attempt', 'term-remote', True)
        tcmd = [sys.executable, '-u', '-c', "import os;print('ready');print('received:'+input());print(os.get_terminal_size())", '{{prompt}}']
        tcall = lambda: remote_run(engine, {'kind': 'agent', 'terminal': True, 'executor': http_recv.ident},
                                   tcmd, 'hello', 10, None, engine.stopping, session, 'term-remote', {})
        with self.assertRaises(RemotePending):
            tcall()
        self.pump(http_recv.tick, lambda: 'ready' in str(engine.terminals.read('run', 'attempt')['output']) and session.writable())
        engine.terminals.control('run', 'attempt', 'term-remote', cols=121, rows=39, data='from-user\n')
        self.pump(http_recv.tick, lambda: engine.executors.get('term-remote')['state'] == 'completed')
        out_txt = str(engine.terminals.read('run', 'attempt')['output'])
        self.assertTrue('received:from-user' in out_txt and 'columns=121' in out_txt)

        pty_session = ProcessSession('local-pty', {'terminal': True})
        qres = run_command([sys.executable, '-c', "import os,tty;tty.setraw(0);os.write(1,b'abc\\x1b[6n');assert os.read(0,64)==b'\\x1b[1;4R';print('query-ok')"],
                           '', 3, session=pty_session)
        self.assertIn('query-ok', qres.stdout)


class ClientSyncHandshakeAndWheelUpgradeTests(unittest.TestCase):
    CACHED_WHEEL = None
    CACHED_SKILL_BUNDLE = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.CACHED_WHEEL = build_wheel()
        cls.CACHED_SKILL_BUNDLE = bundle(None)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.spaces_file = self.root / 'config/spaces.json'
        self.profile_file = self.root / 'config/profile.json'
        self.identity_dir = self.root / 'identity'
        self.env_vars = {
            'LOOP_ANYTHING_SPACES': str(self.spaces_file),
            'LOOP_ANYTHING_PROFILE': str(self.profile_file),
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.identity_dir),
            'LOOP_ANYTHING_WORK': '',
        }
        env = patch.dict(os.environ, self.env_vars)
        env.start()
        self.addCleanup(env.stop)
        self.spaces = module('spaces')
        self.routing = module('routing')
        self.call_mod = module('call')

    def test_agent_executor_injection_and_workspace_id_url_rebind(self):
        for bad in ('bad space', '../escape', 'exec@host', 'a' * 101, 123):
            with self.assertRaises(ValueError):
                self.spaces.configure({'agent_executor': bad})
        with patch('sys.stdout', new_callable=io.StringIO):
            self.spaces.main(['--local-url', 'http://127.0.0.1:8767', '--team-url', 'https://team.example', '--agent-executor', 'macbook_exec-01'])

        captured = []

        def fake_fetch(url, data=None, **_kw):
            pkt = json.loads(data)
            captured.append((url, pkt))
            ws = 'ws-local' if '127.0.0.1' in url else ('ws-team' if 'team.example' in url else 'ws-other')
            return {'ok': True, 'run_id': 'run-1', 'timeline_id': 'tl-1', 'workspace_id': ws}

        def run_call(tool, args_dict, flags=()):
            argv = ['call.py', tool, '--arguments', json.dumps(args_dict), *flags]
            with patch.object(sys, 'argv', argv), patch.object(self.call_mod, 'fetch', side_effect=fake_fetch), \
                 patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as ex:
                    self.call_mod.main()
                self.assertEqual(ex.exception.code, 0, out.getvalue())
            return json.loads(out.getvalue())

        run_call('start_run', {'key': 'demo', 'request_id': 'r1'}, ['--request-id', 'retry-1'])
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], 'macbook_exec-01')
        run_call('start_run', {'key': 'demo', 'request_id': 'r1'}, ['--request-id', 'retry-1'])
        run_call('start_run', {'key': 'local-demo', 'request_id': 'r-loc'}, ['--space', 'local'])
        self.assertNotIn('agent_executor', captured[-1][1]['arguments'])
        run_call('start_run', {'key': 'demo', 'request_id': 'r-empty', 'agent_executor': ''})
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], '')

        # Workspace ID routing rebind across HTTP <-> NAS <-> migrated Devbox URL & cross-workspace block
        team_store = Store(self.root / 'team/platform.sqlite3')
        team_store.hosting_team = True
        team_engine = Engine(team_store)
        self.addCleanup(team_engine.close)
        team_box = ToolMailbox(team_store, self.root / 'team-nas', team_engine)
        team_ws = team_engine.communication.settings()['instance_id']
        nas_url = 'nas://' + str(team_box.root)

        other_store = Store(self.root / 'other/platform.sqlite3')
        other_store.hosting_team = True
        other_engine = Engine(other_store)
        self.addCleanup(other_engine.close)
        other_box = ToolMailbox(other_store, self.root / 'other-nas', other_engine)
        other_ws = other_engine.communication.settings()['instance_id']

        old_url, new_url = 'https://old-devbox.example.org', 'https://new-devbox.example.org'
        self.spaces.configure({'team_url': old_url, 'default_space': 'team'})
        endpoints = {old_url: (team_store, team_ws)}

        def rebind_fetch(url, data=None, **_kw):
            if url.startswith('nas:'):
                res = module('platform_transport').fetch(url, data=data, wait=0)
                if res.get('pending'):
                    box = team_box if url.startswith(nas_url) else other_box
                    box.tick()
                    res = module('platform_transport').result(url.rsplit('/api/', 1)[0], res['request_id'])
                    res.setdefault('workspace_id', team_ws if box is team_box else other_ws)
                return res
            base = url.rsplit('/api/', 1)[0]
            if base not in endpoints:
                return {'ok': False, 'transport_error': True, 'error': 'unreachable'}
            st, ws = endpoints[base]
            if data is None:
                return {'ok': True, 'workspace_id': ws, 'tools': PlatformTools(st).definitions()}
            pkt = json.loads(data)
            if pkt.get('expected_workspace') is not None and pkt['expected_workspace'] != ws:
                return {'ok': False, 'error': {'code': 'conflict', 'message': 'Request belongs to another platform workspace'}}
            return dict(PlatformTools(st).respond(pkt['tool'], pkt.get('arguments', {})), workspace_id=ws)

        def fake_urlopen(req, timeout=None):
            req_url = req.full_url if hasattr(req, 'full_url') else str(req)
            base = req_url.rsplit('/api/', 1)[0]
            if base not in endpoints:
                raise URLError('unreachable')
            st, ws = endpoints[base]
            resp = io.BytesIO(json.dumps({'ok': True, 'workspace_id': ws, 'tools': PlatformTools(st).definitions()}).encode())
            resp.__enter__ = lambda: resp
            resp.__exit__ = lambda *a: None
            return resp

        def invoke(tool, args_dict=None, flags=(), expect_ok=True):
            argv = ['call.py', tool, '--arguments', json.dumps(args_dict or {}), *flags]
            with patch.object(sys, 'argv', argv), patch.object(self.call_mod, 'fetch', side_effect=rebind_fetch), \
                 patch('urllib.request.urlopen', side_effect=fake_urlopen), \
                 patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit) as ex:
                    self.call_mod.main()
                if expect_ok:
                    self.assertEqual(ex.exception.code, 0, err.getvalue() + out.getvalue())
                    return json.loads(out.getvalue())
                self.assertNotEqual(ex.exception.code, 0)
                return err.getvalue() + out.getvalue()

        created = invoke('manage_timeline', {'action': 'create', 'title': 'Devbox migration'})
        tl_id = created['timeline']['id']
        self.spaces.configure({'team_url': nas_url})
        self.assertEqual(invoke('read_timeline', {'timeline_id': tl_id})['platform_url'], nas_url)

        self.spaces.configure({'team_url': new_url})
        endpoints.pop(old_url, None)
        self.assertIn('original platform', invoke('read_timeline', {'timeline_id': tl_id}, ['--space', 'team'], expect_ok=False))
        endpoints[new_url] = (team_store, team_ws)
        self.assertEqual(invoke('read_timeline', {'timeline_id': tl_id})['platform_url'], new_url)

        err = invoke('read_timeline', {'timeline_id': tl_id}, ['--url', 'nas://' + str(other_box.root)], expect_ok=False)
        self.assertTrue('original platform' in err or 'another platform workspace' in err)

    def test_receiver_context_rewrite_accept_kinds_and_revision_handshake(self):
        pkg = platform_skill_bundle()
        self.assertEqual(pkg['key'], 'platform-skill-' + LOADED_BUILD)
        self.assertFalse(any(f['path'].startswith('scripts/vendor/') for f in pkg['files']))
        skill_cache = materialize(pkg, self.root / 'platform_skills')
        self.assertEqual(skill_cache, materialize(pkg, self.root / 'platform_skills'))

        rewritten = receiver_context({
            'platform_url': 'nas:///mnt/cluster/team#communication/req-42/tok-secret',
            'execution_url': 'nas:///mnt/cluster/team',
            'platform_client': '/server/skills/loop-anything-platform/scripts/call.py',
            'platform_guide': '/server/skills/loop-anything-platform/references/communication.md',
            'context': {'platform_url': 'http://127.0.0.1:8767/communication/req-42/tok-secret', 'execution_url': None},
        }, server_url='https://gateway.team.example/', platform_skill_root=skill_cache)
        self.assertEqual(rewritten['platform_url'], 'https://gateway.team.example/communication/req-42/tok-secret')
        self.assertEqual(rewritten['context']['execution_url'], 'https://gateway.team.example')
        self.assertEqual(rewritten['platform_client'], str(skill_cache / 'scripts/call.py'))

        reg = TaskRegistry(self.root / 'schedules')
        for bad in ([], ['gpu'], ['agent', 1]):
            with self.assertRaises(ValueError):
                reg.register({'name': 'Bad', 'every': 5, 'receiver': {'server': 'https://team.example', 'accept_kinds': bad}})

        engine = Engine(Store(self.root / 'server.sqlite3'))
        self.addCleanup(engine.close)
        receiver = Receiver({'server': 'https://team.example', 'name': 'Laptop', 'accept_kinds': ['agent', 'agent']}, self.root / 'laptop')
        self.addCleanup(receiver.close)
        meta = receiver.metadata()
        self.assertEqual((meta['receiver_revision'], meta['accept_kinds']), (RECEIVER_REVISION, ['agent']))
        engine.executors.poll(meta)

        with self.assertRaisesRegex(Invalid, 'only accepts agent tasks'):
            remote_run(engine, {'kind': 'command', 'executor': receiver.ident}, [sys.executable, '-c', 'pass'], '', 5, None, engine.stopping, None, 'cmd-rej', {})
        with self.assertRaises(RemotePending):
            remote_run(engine, {'kind': 'agent', 'executor': receiver.ident}, [sys.executable, '-c', 'pass'], '', 5, None, engine.stopping, None, 'agent-ok', {})

        outdated = engine.executors.poll(dict(meta, receiver_revision=MIN_RECEIVER_REVISION - 1))
        self.assertTrue(outdated['upgrade_required'] and outdated['jobs'] == [])
        upgraded = engine.executors.poll(meta)
        self.assertEqual([j['id'] for j in upgraded['jobs']], ['agent-ok'])

    def test_cached_wheel_pep427_pip_install_and_installer_team_url_service_skip(self):
        # 1. Verify cached bundle(None) & wheel PEP-427 RECORD hashes + real pip install --no-deps
        with zipfile.ZipFile(io.BytesIO(self.CACHED_SKILL_BUNDLE)) as zf:
            names = set(zf.namelist())
            self.assertIn('platform/loop-anything-platform/.platform-build.json', names)
            self.assertNotIn('platform/loop-anything-platform/platform-source.json', names)

        wheel_name, wheel_bytes = self.CACHED_WHEEL
        self.assertEqual(wheel_name, f'loop_anything-{VERSION}-py3-none-any.whl')
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as zf:
            dist_info = f'loop_anything-{VERSION}.dist-info'
            rows = list(csv.reader(io.StringIO(zf.read(f'{dist_info}/RECORD').decode('utf-8'))))
            for arcname, hash_spec, size_str in rows:
                if arcname == f'{dist_info}/RECORD':
                    continue
                payload = zf.read(arcname)
                exp = 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b'=').decode('ascii')
                self.assertEqual((hash_spec, int(size_str)), (exp, len(payload)))

        venv_dir = self.root / 'wheel-venv'
        venv.EnvBuilder(with_pip=True).create(venv_dir)
        vpy = venv_dir / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')
        wheel_path = self.root / wheel_name
        wheel_path.write_bytes(wheel_bytes)
        pip_res = subprocess.run([str(vpy), '-m', 'pip', '--disable-pip-version-check', 'install', '--no-deps', str(wheel_path)],
                                 capture_output=True, text=True)
        self.assertEqual(pip_res.returncode, 0, pip_res.stderr + pip_res.stdout)
        ver_res = subprocess.run([str(vpy), '-I', '-c',
                                  'import json;from loop_anything.paths import platform_skill_directory;'
                                  'd=platform_skill_directory();assert (d/"SKILL.md").is_file();'
                                  'print(json.loads((d/".platform-build.json").read_text())["version"])'],
                                 capture_output=True, text=True)
        self.assertEqual(ver_res.stdout.strip(), VERSION)

        # 2. 2026-12-21 semantics: install.py skips macOS local launchd service when team_url is configured unless service already exists
        import install as installer
        prefix1 = self.root / 'app1'
        (prefix1 / 'venv/bin').mkdir(parents=True)
        (prefix1 / 'venv/pyvenv.cfg').write_text('version = 3.9\n')
        printed = []
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(prefix1), '--package', str(wheel_path), '--team-url', 'https://team.example']), \
             patch.object(sys, 'platform', 'darwin'), \
             patch.object(installer, 'default_database', return_value=self.root / 'p1.db'), \
             patch.object(installer.subprocess, 'run') as run1, \
             patch('loop_anything.runtime.service.configuration', return_value=None), \
             patch('loop_anything.runtime.service.available') as avail1, \
             patch.object(installer, 'register', return_value={'command': 'loop-anything', 'current_terminal': 'ok'}), \
             patch('builtins.print', side_effect=lambda *a, **k: printed.append(' '.join(str(x) for x in a))):
            installer.main()
        self.assertFalse(any('service' in c.args[0] for c in run1.call_args_list))
        avail1.assert_not_called()
        self.assertIsNone(self.spaces.read()['local_url'])

        prefix3 = self.root / 'app3'
        (prefix3 / 'venv/bin').mkdir(parents=True)
        (prefix3 / 'venv/pyvenv.cfg').write_text('version = 3.9\n')
        prev_svc = service_definition(prefix3 / 'venv/bin/python', self.root / 'p3.db', 9876, '127.0.0.1', space='local')
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(prefix3), '--package', str(wheel_path), '--team-url', 'https://team2.example']), \
             patch.object(sys, 'platform', 'darwin'), \
             patch.object(installer.subprocess, 'run') as run3, \
             patch('loop_anything.runtime.service.configuration', return_value=prev_svc), \
             patch('loop_anything.runtime.service.manage') as manage3, \
             patch('loop_anything.runtime.service.available'), \
             patch.object(installer, 'register', return_value={'command': 'loop-anything', 'current_terminal': 'ok'}), \
             patch('builtins.print'):
            installer.main()
        manage3.assert_called_once_with('stop')
        self.assertTrue(any(c.args[0][-4:] == ['service', 'install', '--port', '9876'] for c in run3.call_args_list))

    def test_http_receiver_rewritten_callback_call_sync_and_cli_upgrade_over_http_and_nas(self):
        # Single lightweight HTTP+NAS team server with cached wheel/skill bundle (avoids 2 slow serve processes + 2 extra wheel builds!)
        team_db = self.root / 'server/team.sqlite3'
        team_store = Store(team_db)
        team_store.hosting_team = True
        team_store.space = 'team'
        team_engine = Engine(team_store)
        self.addCleanup(team_engine.close)
        nas_dir = self.root / 'server/nas'
        team_box = ToolMailbox(team_store, nas_dir, team_engine)
        team_engine.platform_url = 'nas://' + str(team_box.root)
        team_engine.executors.root = team_box.root
        tools = PlatformTools(team_store)
        cached_wheel = self.CACHED_WHEEL
        cached_skill = self.CACHED_SKILL_BUNDLE

        class TeamHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _send_json(self, obj, code=200):
                raw = json.dumps(obj).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == '/api/platform':
                    self._send_json({'workspace_id': team_engine.communication.settings()['instance_id'],
                                     'service': service_info(), 'space': 'team'})
                elif self.path == '/api/skills':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/zip')
                    self.send_header('X-Loop-Anything-Workspace', team_engine.communication.settings()['instance_id'])
                    self.send_header('X-Loop-Anything-Build', LOADED_BUILD)
                    self.send_header('Content-Length', str(len(cached_skill)))
                    self.end_headers()
                    self.wfile.write(cached_skill)
                elif self.path in ('/api/package', '/api/package.whl'):
                    fname, data = cached_wheel
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Disposition', f'attachment; filename="{fname}"')
                    self.send_header('X-Loop-Anything-Workspace', team_engine.communication.settings()['instance_id'])
                    self.send_header('X-Loop-Anything-Version', VERSION)
                    self.send_header('X-Loop-Anything-Build', LOADED_BUILD)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self._send_json({'error': 'not found'}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                if body.get('expected_workspace') is not None and body['expected_workspace'] != team_engine.communication.settings()['instance_id']:
                    self._send_json({'ok': False, 'error': {'code': 'conflict', 'message': 'Request belongs to another platform workspace'}}, 409)
                    return
                if self.path == '/api/executors/poll':
                    self._send_json(dict(ok=True, **team_engine.executors.poll(body['worker'])))
                elif self.path == '/api/executors/report':
                    self._send_json(dict(ok=True, **team_engine.executors.report(body['id'], body['token'], body['update'])))
                elif self.path == '/api/tools':
                    if body.get('tool') == '_skills':
                        self._send_json({'ok': True, 'workspace_id': team_engine.communication.settings()['instance_id'],
                                         'service': service_info(), 'service_build': LOADED_BUILD,
                                         'base64': base64.b64encode(cached_skill).decode('ascii'), 'bytes': len(cached_skill)})
                    elif body.get('tool') == '_package':
                        fname, data = cached_wheel
                        self._send_json({'ok': True, 'workspace_id': team_engine.communication.settings()['instance_id'],
                                         'service': service_info(), 'service_build': LOADED_BUILD, 'filename': fname,
                                         'base64': base64.b64encode(data).decode('ascii'), 'bytes': len(data)})
                    else:
                        res = tools.respond(body['tool'], body.get('arguments', {}))
                        res['workspace_id'] = team_engine.communication.settings()['instance_id']
                        res['service_build'] = LOADED_BUILD
                        self._send_json(res, 200 if res.get('ok') else 400)
                else:
                    self._send_json({'error': 'not found'}, 404)

        srv = ThreadingHTTPServer(('127.0.0.1', 0), TeamHandler)
        stopping = threading.Event()

        def _pump():
            while not stopping.is_set():
                with patch('loop_anything.packaging.skill_bundle.build_wheel', return_value=cached_wheel), \
                     patch('loop_anything.packaging.skill_bundle.bundle', return_value=cached_skill):
                    team_box.tick()
                for item in team_store.scheduling_list():
                    team_engine.tick(item['id'])
                stopping.wait(0.015)

        t_http = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        t_pump = threading.Thread(target=_pump, daemon=True)
        t_http.start()
        t_pump.start()
        self.addCleanup(lambda: (stopping.set(), t_pump.join(3), srv.shutdown(), t_http.join(3), srv.server_close()))
        http_url = f'http://127.0.0.1:{srv.server_port}'
        nas_url = 'nas://' + str(nas_dir)

        # 1. HTTP Receiver runs unbound Agent node against NAS-configured team server using rewritten HTTP URL & synced helpers
        receiver = Receiver({'server': http_url, 'name': 'LocalMac', 'accept_kinds': ['agent']}, self.root / 'mac-receiver')
        self.addCleanup(receiver.close)
        receiver.tick()

        observed_file = self.root / 'observed_ctx.json'
        agent_code = (
            'import json, subprocess, sys\nfrom pathlib import Path\n'
            'ctx = json.loads(sys.stdin.read().rsplit("Run context:\\n", 1)[1])\n'
            f'Path({str(observed_file)!r}).write_text(json.dumps({{"platform_url": ctx["platform_url"], "platform_client": ctx["platform_client"]}}))\n'
            'for name, payload in [("report_task", {"report_id": "d1", "event": "completed", "envelope": {"settings": {"objective": "HTTP recv", "completion_rule": {"op": "eq", "args": [{"path": "active_tasks"}, 0]}}, "outputs": {"answer": "ok"}}}), ("finish", {})]:\n'
            '    r = subprocess.run([sys.executable, ctx["platform_client"], name, "--arguments", json.dumps(payload)], capture_output=True, text=True)\n'
            '    assert r.returncode == 0, r.stderr + r.stdout\n'
        )
        bp = {
            'schema_version': 2, 'id': 'http-recv-loop', 'name': 'HTTP Recv', 'version': '1', 'entry': 'initialize',
            'seed': {'id': 'initialize', 'node': 'initialize', 'inputs': {}, 'outputs': {'answer': {'id': 'answer'}}},
            'handbook': {'instructions': 'Report answer.'}, 'defaults': {}, 'records': {'ans': {'type': 'string'}},
            'nodes': {'initialize': {'label': 'Init', 'instructions': 'Produce.', 'inputs': {}, 'outputs': {'answer': {'record_type': 'ans'}}}},
            'plans': {},
        }
        installed = install_pkg(team_store, make_archive({'loop_definition': bp, 'implementations': {
            'initialize': {'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', agent_code]}}, 'default': 'default'},
        }}, {}))
        started = tools.call('start_run', {'key': installed['key'], 'title': 'HTTP Receiver Run', 'request_id': 'start-http', 'agent_executor': receiver.ident})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            receiver.tick()
            if team_store.get(started['run_id'])['status'] == 'completed':
                break
            time.sleep(0.02)
        self.assertEqual(team_store.get(started['run_id'])['status'], 'completed')
        obs = json.loads(observed_file.read_text())
        self.assertEqual(obs['platform_url'], http_url)
        self.assertTrue(Path(obs['platform_client']).is_relative_to(receiver.root / 'platform_skills'))

        # 2. call.py build-mismatch stderr notice, sync over HTTP & NAS (with backup outside skills dir), and loop-anything upgrade
        self.spaces.configure({'team_url': http_url, 'default_space': 'team', 'agent_executor': 'my-mac'})
        self.profile_file.parent.mkdir(parents=True, exist_ok=True)
        self.profile_file.write_text(json.dumps({'user_name': 'Alice'}), encoding='utf-8')
        sub_env = dict(os.environ, **self.env_vars, PYTHONPATH=str(ROOT))

        skill_parent = self.root / 'agent-skills'
        install_skills(self.CACHED_SKILL_BUNDLE, skill_parent)
        skill_dir = skill_parent / 'loop-anything-platform'
        installed_call = skill_dir / 'scripts/call.py'
        (skill_dir / '.platform-build.json').write_text(json.dumps({'version': '0.0.1', 'build': 'outdated0000'}))
        (skill_dir / 'old-marker.txt').write_text('old')

        chk = subprocess.run([sys.executable, str(installed_call), 'list_loops'], env=sub_env, capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertIn(f'Notice: platform updated on server (build {LOADED_BUILD})', chk.stderr)

        sync_http = subprocess.run([sys.executable, str(installed_call), 'sync'], env=sub_env, capture_output=True, text=True)
        self.assertEqual(sync_http.returncode, 0, sync_http.stderr)
        self.assertEqual(json.loads(sync_http.stdout)['synced_build'], LOADED_BUILD)
        self.assertTrue((self.spaces_file.parent / 'skill-backup/old-marker.txt').is_file())
        self.assertFalse((skill_dir / 'old-marker.txt').exists())

        (skill_dir / '.platform-build.json').write_text(json.dumps({'version': '0.0.1', 'build': 'outdated-nas'}))
        sync_nas = subprocess.run([sys.executable, str(installed_call), 'sync', '--url', nas_url], env=sub_env, capture_output=True, text=True)
        self.assertEqual(json.loads(sync_nas.stdout)['synced_build'], LOADED_BUILD)

        # CLI upgrade blocks when local receiver is active, then downloads wheel from HTTP and NAS once stopped
        import loop_anything.__main__ as cli_main
        sched_dir = self.root / 'local-schedules'
        lreg = TaskRegistry(sched_dir)
        lreg.register({'name': 'Active receiver', 'every': 5, 'receiver': {'server': http_url}}, 'my-recv')
        (lreg.path('my-recv') / 'state.json').write_text(json.dumps({'status': 'waiting', 'owner': 'live', 'heartbeat': time.time()}))
        with patch.object(sys, 'argv', ['loop-anything', 'upgrade', '--url', http_url, '--root', str(sched_dir)]):
            with self.assertRaisesRegex(Invalid, 'client local stop'):
                cli_main.main()

        (lreg.path('my-recv') / 'state.json').write_text(json.dumps({'status': 'stopped', 'heartbeat': time.time()}))
        db_lock = lock_database(str(team_db))
        self.addCleanup(db_lock.close)
        for target in (http_url, nas_url):
            pip_calls = []

            def fake_pip(cmd, **_kw):
                pip_calls.append(list(cmd))
                self.assertTrue(Path(cmd[-1]).is_file())
                return subprocess.CompletedProcess(cmd, 0, 'Installed', '')

            with patch.object(sys, 'argv', ['loop-anything', 'upgrade', '--url', target, '--root', str(sched_dir)]), \
                 patch('subprocess.run', side_effect=fake_pip), \
                 patch('loop_anything.runtime.service.configuration', return_value=None), \
                 patch.object(cli_main, 'default_database', return_value=team_db), \
                 patch('sys.stdout', new_callable=io.StringIO) as up_out, \
                 patch('sys.stderr', new_callable=io.StringIO) as up_err:
                cli_main.main()
            doc = json.loads(up_out.getvalue())
            self.assertTrue(doc['ok'] and doc.get('restart_required'))
            self.assertIn('currently running; restart it', up_err.getvalue())
            self.assertEqual(len(pip_calls), 1)


if __name__ == '__main__':
    unittest.main()
