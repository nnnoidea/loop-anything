"""Consolidated standalone collaboration, original-session assistance resume, and NAS/Base dispatch transport tests."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from loop_anything.interfaces.agent_tasks import RunTools, acquire, release_in_run
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime.collaboration import ensure_loop, start as start_collaboration
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.notifications import enqueue
from loop_anything.runtime.store import Store
from loop_anything.runtime.team_transport import core
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import RuntimeFixture

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/loop-anything-platform/scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from dispatch import Client, directory_result, wait_requests


def _start_fast_platform(store):
    """In-process Engine + HTTP endpoint + 10ms pump thread (replaces 2s idle ServiceHost sleep)."""
    engine = Engine(store)
    tools = PlatformTools(store)
    stopping = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _reply(self, payload, code=200):
            raw = json.dumps(payload).encode('utf-8')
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
                self._reply({'workspace_id': engine.communication.settings()['instance_id'], 'keep_awake': {'active': False}})
            elif len(parts) == 5 and parts[0] == 'communication' and parts[3:] == ['api', 'tools']:
                self._reply(engine.communication.scoped_definitions(parts[1], parts[2]))
            else:
                self._reply({'error': 'not found'}, 404)

        def do_POST(self):
            parts = self.path.split('?', 1)[0].strip('/').split('/')
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
            try:
                if len(parts) == 5 and parts[0] == 'communication' and parts[3:] == ['api', 'tools']:
                    res = engine.communication.scoped_tool(parts[1], parts[2], body['tool'], body.get('arguments', {}))
                    self._reply(dict(res, ok=not bool(res.get('pending'))))
                elif parts == ['api', 'tools']:
                    res = tools.respond(body['tool'], body.get('arguments', {}))
                    res['workspace_id'] = engine.communication.settings()['instance_id']
                    self._reply(res, 200 if res.get('ok') else 400)
                else:
                    self._reply({'error': 'not found'}, 404)
            except Conflict as exc:
                self._reply({'ok': False, 'error': {'code': 'conflict', 'message': str(exc)}}, 409)
            except Exception as exc:
                self._reply({'ok': False, 'error': {'code': 'invalid', 'message': str(exc)}}, 400)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    url = f'http://127.0.0.1:{server.server_port}'
    engine.platform_url = url
    engine.web_url = url

    def _pump():
        while not stopping.is_set():
            try:
                engine.communication.last_scan = 0
                engine.communication.tick()
                for item in engine.store.scheduling_list():
                    engine.tick(item['id'])
            except Exception:
                pass
            stopping.wait(0.015)

    http_thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    pump_thread = threading.Thread(target=_pump, daemon=True)
    http_thread.start()
    pump_thread.start()

    def close():
        stopping.set()
        pump_thread.join(timeout=3)
        server.shutdown()
        http_thread.join(timeout=3)
        server.server_close()
        engine.close()

    return engine, url, close


CALLER_CLI = r'''
import json,os,sys,time
from pathlib import Path
from urllib.request import Request,urlopen
mode,url,filename,native=sys.argv[1:5]
state=Path(filename)
def call(tool,args):
 r=Request(url+'/api/tools',data=json.dumps({'tool':tool,'arguments':args}).encode(),headers={'Content-Type':'application/json','X-Loop-Anything':'workspace'})
 with urlopen(r,timeout=10) as f:v=json.load(f)
 assert v.get('ok'),v
 return v
if mode=='initial':
 implementation={'kind':'agent','command':[sys.executable,__file__,'initial',url,filename,'original'],
  'resume_command':[sys.executable,__file__,'resume',url,filename,'{{session_id}}','{{prompt}}'],'prompt':'{{context}}'}
 c=call('collaborate',{'action':'start','message':'Analyse with paper evidence','caller':{'implementation':implementation,
  'native_session':{'provider':'custom','id':native},'process_id':os.getpid()}})
 state.write_text(json.dumps(dict(c,memory='private reasoning retained',calls=['initial'])))
 r=call('collaborate',{'action':'request','location':'local','agent_id':'papers','message':'Find papers',
  'source':{'run_id':c['run_id'],'task_id':c['task_id']},'token':c['token']})
 call('collaborate',{'action':'wait','run_id':c['run_id'],'task_id':c['task_id'],'token':c['token'],'request_ids':[r['request']['id']]})
 call('finish',{'run_id':c['run_id'],'token':c['token']})
 time.sleep(.05)
 saved=json.loads(state.read_text());assert saved['calls']==['initial'],'Resume overlapped old caller'
 saved['original_exited']=True;state.write_text(json.dumps(saved))
else:
 c=json.loads(sys.argv[5]);saved=json.loads(state.read_text())
 assert native=='original' and saved['original_exited']
 assert c['token']!=saved['token'] and c['run_id']==saved['run_id']
 assert c['assistance_results'][0]['result']=={'paper':'found'}
 saved['calls'].append('resume');state.write_text(json.dumps(saved))
 call('read_task',{'run_id':c['run_id'],'task_id':c['task_id'],'token':c['token']})
 call('report_task',{'run_id':c['run_id'],'task_id':c['task_id'],'token':c['token'],
  'report_id':'done','event':'completed',
  'envelope':{'settings':{'objective':'Analyse with paper evidence'},'outputs':{'result':{'memory':saved['memory'],'paper':'found'}}}})
 call('finish',{'run_id':c['run_id'],'token':c['token']})
'''

NODE_CLI = r'''import json,sys
from pathlib import Path
from urllib.request import Request,urlopen
state_path,mode,native,prompt=sys.argv[1:]
c=json.loads(prompt.split('Run context:'+chr(10),1)[-1]);remote=c.get('kind')=='node_execution'
if c.get('node_id')=='$flow_agent':assert c.get('flow_trigger',{}).get('event')=='completed','Flow trigger missing on this executor'
def call(name,args):
 if not remote and not (name=='collaborate' and args.get('action') in ('request','read')):args=dict(args,run_id=c['run_id'],token=c['token'])
 r=Request(c['platform_url']+'/api/tools',data=json.dumps({'tool':name,'arguments':args}).encode(),headers={'Content-Type':'application/json','X-Loop-Anything':'workspace'})
 with urlopen(r,timeout=15) as f:v=json.load(f)
 assert v.get('ok'),v
 return v
p=Path(state_path)
if mode=='new':
 assert not p.exists(),'Starting a new session again loses the conversation'
 state={'session':native,'memory':'reasoning-before-assistance','calls':['new'],'tokens':[c['token']]}
 p.write_text(json.dumps(state))
 call('control_run',{'action':'register_session','execution_id':c['execution_id'],'provider':'custom','session_id':native})
 args={'action':'request','location':'local','agent_id':'helper','message':'find paper'}
 if not remote:args.update(source={'run_id':c['run_id'],'task_id':c['task_id']},token=c['token'])
 created=call('collaborate',args);helper=created['request']
 call('collaborate',{'action':'wait','task_id':c['task_id'],'request_ids':[helper['id']],'seconds':30})
else:
 state=json.loads(p.read_text());assert native==state['session'],'Wrong session ID'
 assert c['token']!=state['tokens'][-1],'Old credential reused'
 assert c['assistance_resume']['native_session']['id']==native
 state['calls'].append(mode);state['tokens'].append(c['token']);p.write_text(json.dumps(state))
 if mode=='fail':sys.exit(4)
 assert c['assistance_results'][0]['result']['paper']=='paper-found',c
 assert not {'logs','last_sent','history','context'} & c['assistance_results'][0].keys(),c
 assert 'HELPER_LOG' not in json.dumps(c['assistance_results']),c
 lookup={'action':'read','request_id':c['assistance_results'][0]['id']}
 assert call('collaborate',lookup)['request']['result']['paper']=='paper-found'
 call('read_task',{'task_id':c['task_id']})
 envelope={'outputs':{'decision':{'memory':state['memory'],'paper':c['assistance_results'][0]['result']['paper']}}} if c.get('flow_trigger') else {'settings':{'objective':'continuous reasoning'},'outputs':{'a':state['memory'],'b':c['assistance_results'][0]['result']['paper']}}
 call('report_task',{'task_id':c['task_id'],'event':'completed','report_id':'after-assistance','envelope':envelope})
call('finish',{})
if remote:call('communication_execute',{'request_id':c['request_id'],'token':c['token'],'tool':'complete','arguments':{'result':{}}})
'''

HELPER_CLI = r'''import json,sys,time
from urllib.request import Request,urlopen
c=json.loads(sys.stdin.read());time.sleep(.02)
print('HELPER_LOG'*2000,flush=True)
r=Request(c['platform_url']+'/api/tools',data=json.dumps({'tool':'communication_execute','arguments':{'request_id':c['request_id'],'token':c['token'],'tool':'complete','arguments':{'result':{'paper':'paper-found'}}}}).encode(),headers={'Content-Type':'application/json','X-Loop-Anything':'workspace'})
with urlopen(r,timeout=10) as f:assert json.load(f)['ok']
'''


class FakeBase(core.Base):
    """Native v3 shortcut shapes, filtered offset paging and record matrices."""
    def __init__(self):
        super().__init__({'app_token': 'base-test', 'transport': 'feishu_base'})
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


class StandaloneCollaborationAndResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = patch.dict('os.environ', {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_standalone_event_followup_user_confirmation_and_managed_coordinator(self):
        engine = Engine(Store(self.root / 'workspace.db'))
        self.addCleanup(engine.close)
        comm = engine.communication

        # 1. Standalone event task + followup reuses Run
        first = comm.request({'location': 'local', 'agent_id': 'missing', 'message': 'find papers'})['request']
        link = first['collaboration']
        for _ in range(4):
            comm.tick()
            for r in engine.store.list():
                engine.tick(r['id'])
        run = engine.store.get(link['run_id'])
        self.assertEqual((run['status'], run['records']['result.' + first['id']][0]['value']['state']), ('completed', 'unavailable'))
        second = comm.control(first['id'], 'followup', message='try again', resume=False)['request']
        self.assertEqual(second['collaboration']['run_id'], run['id'])

        # 2. Group publication requires explicit task_confirmed; description change invalidates confirmation
        gid = next(iter(comm.config('team', link=str(self.root / 'group'), create=True)['configuration']['groups']))
        agent = {'name': 'Papers', 'description': 'Find papers', 'groups': [gid],
                 'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']}}
        with self.assertRaisesRegex(Invalid, 'Ask the user'):
            comm.config('agent', agent_id='papers', agent=agent)
        comm.config('agent', agent_id='papers', agent=agent, task_confirmed=True)
        self.assertTrue(comm.public_agent(comm.settings()['agents']['papers'], comm.settings(), 'group', gid)['enabled'])
        with self.assertRaisesRegex(Invalid, 'Ask the user'):
            comm.config('agent', agent_id='papers', agent={'description': 'Train models'})

        # 3. Managed coordinator capacity reservation, chat_context notification inheritance, and execution
        comm.config('agent', agent_id='coordinator', agent={
            'name': 'Coordinator', 'description': 'Coordinate collaboration', 'capacity': 1,
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass'], 'prompt': '{{context}}'},
        })
        source = {'platform': 'feishu', 'entry_project': 'entry', 'session_key': 'feishu:oc_chat:root:om_root'}
        created = start_collaboration(comm, {'message': 'Research', 'agent_id': 'coordinator', 'chat_context': source})
        self.assertEqual(created['mode'], 'managed')
        self.assertTrue(any(a['id'] == 'coordinator' and a['busy'] for a in comm.directory()['agents']))
        with self.assertRaises(Conflict):
            start_collaboration(comm, {'message': 'Second', 'agent_id': 'coordinator'})
        notice = enqueue(engine.store, engine.store.get(created['run_id']), 'result', {'message': 'done'})
        self.assertEqual((notice['route'], notice['conversation']['thread_root']), ('user', 'om_root'))

        def worker(command, prompt, *_a, **_kw):
            c = json.loads(prompt)
            rtools = RunTools(engine.store, c['run_id'], c['token'])
            rtools.call('read_task', {'task_id': c['task_id']})
            rtools.call('report_task', {'task_id': c['task_id'], 'event': 'completed', 'report_id': 'done',
                                        'envelope': {'settings': {'objective': 'Research'}, 'outputs': {'result': {'done': True}}}})
            rtools.call('finish', {})
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=worker):
            engine.tick(created['run_id'])
            for f in list(engine.futures):
                f.result(timeout=5)
            engine.tick(created['run_id'])
        self.assertEqual(engine.store.get(created['run_id'])['status'], 'completed')

    def test_adopted_caller_process_exit_guard_and_real_external_caller_resume(self):
        # 1. Adopted caller waits in waiting_user until original OS PID actually exits
        engine, url, close = _start_fast_platform(Store(self.root / 'collab.db'))
        self.addCleanup(close)
        comm = engine.communication

        sleeper = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'])
        self.addCleanup(lambda: (sleeper.terminate(), sleeper.wait()) if sleeper.poll() is None else None)
        impl = {'kind': 'agent', 'command': [sys.executable, '-c', 'pass'],
                'resume_command': [sys.executable, '-c', 'pass', '{{session_id}}', '{{prompt}}']}
        caller = {'implementation': impl, 'native_session': {'provider': 'custom', 'id': 'orig-pid'}, 'process_id': sleeper.pid}
        adopted = start_collaboration(comm, {'message': 'analyse', 'caller': caller})
        with self.assertRaises(Conflict):
            start_collaboration(comm, {'message': 'dup', 'caller': caller})
        req = comm.request({'location': 'local', 'agent_id': 'missing', 'message': 'find',
                            'source': {'run_id': adopted['run_id'], 'task_id': adopted['task_id']}, 'token': adopted['token']})['request']
        comm.wait_assistance(adopted['run_id'], adopted['token'], adopted['task_id'], [req['id']])
        RunTools(engine.store, adopted['run_id'], adopted['token']).call('finish', {})
        comm.wake_assistance()
        self.assertEqual(engine.store.get(adopted['run_id'])['tasks']['coordinate']['status'], 'waiting_user')
        sleeper.terminate()
        sleeper.wait(timeout=5)

        # 2. Real external caller subprocess exits and resumes exact native session through builtin collaboration loop
        helper_code = (
            'import json,sys\nfrom urllib.request import Request,urlopen\n'
            'c=json.loads(sys.stdin.read())\n'
            'r=Request(c["platform_url"]+"/api/tools",data=json.dumps({"tool":"communication_execute","arguments":{'
            '"request_id":c["request_id"],"token":c["token"],"tool":"complete","arguments":{"result":{"paper":"found"}}}}).encode(),'
            'headers={"Content-Type":"application/json","X-Loop-Anything":"workspace"})\n'
            'with urlopen(r,timeout=10) as f:assert json.load(f)["ok"]\n'
        )
        comm.config('agent', agent_id='papers', agent={
            'name': 'Papers', 'description': 'Find papers',
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', helper_code], 'prompt': '{{context}}'},
        })
        script = self.root / 'caller.py'
        script.write_text(CALLER_CLI)
        mem_file = self.root / 'memory.json'
        proc = subprocess.Popen([sys.executable, str(script), 'initial', url, str(mem_file), 'original'])
        self.assertEqual(proc.wait(timeout=10), 0)
        saved = json.loads(mem_file.read_text())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            run = engine.store.get(saved['run_id'])
            if run['status'] == 'completed':
                break
            time.sleep(0.02)
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(json.loads(mem_file.read_text())['calls'], ['initial', 'resume'])
        self.assertEqual(run['records']['collaboration.result'][0]['value'], {'memory': 'private reasoning retained', 'paper': 'found'})

    def _exercise_assistance_resume(self, tag, *, remote=False, fail=False, builtin=False):
        case_dir = self.root / tag
        case_dir.mkdir()
        script = case_dir / 'node.py'
        script.write_text(NODE_CLI)
        platforms = []
        urls = []
        for idx in range(2 if remote else 1):
            eng, url, close = _start_fast_platform(Store(case_dir / f'{idx}.db'))
            self.addCleanup(close)
            platforms.append(eng)
            urls.append(url)

        def call_tool(idx, name, args):
            req = Request(urls[idx] + '/api/tools', data=json.dumps({'tool': name, 'arguments': args}).encode(),
                          headers={'Content-Type': 'application/json', 'X-Loop-Anything': 'workspace'})
            with urlopen(req, timeout=10) as resp:
                val = json.load(resp)
            self.assertTrue(val.get('ok'), val)
            return val

        session_file = case_dir / 'session.json'
        impl = {
            'kind': 'agent',
            'command': [sys.executable, str(script), str(session_file), 'new', '{{session_id}}', '{{prompt}}'],
            'resume_command': [sys.executable, str(script), str(session_file), 'fail' if fail else 'resume', '{{session_id}}', '{{prompt}}'],
            'terminal': True, 'agent_cli': 'custom', 'prompt': '{{context}}',
        }
        executor_idx = 1 if remote else 0
        call_tool(executor_idx, 'communication', {
            'action': 'config', 'operation': 'agent', 'agent_id': 'helper',
            'agent': {'name': 'helper', 'description': 'Research assistance', 'local': True,
                      'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', HELPER_CLI], 'prompt': '{{context}}'}},
        })

        fixture = RuntimeFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        source_store = platforms[0].store
        if remote:
            cfg = call_tool(0, 'communication', {'action': 'config', 'operation': 'team', 'link': str(case_dir / 'nas'), 'create': True})['configuration']
            gid = next(iter(cfg['groups']))
            call_tool(1, 'communication', {'action': 'config', 'operation': 'team', 'link': str(case_dir / 'nas')})
            call_tool(1, 'communication', {
                'action': 'config', 'operation': 'agent', 'task_confirmed': True, 'agent_id': 'research',
                'agent': {'name': 'research', 'description': 'Research results', 'groups': [gid], 'implementation': impl},
            })
            # Deterministically ensure platform 1 publishes and platform 0 discovers 'research' before creating the Run
            for eng in (platforms[1], platforms[0]):
                eng.communication.last_scan = 0
                eng.communication.scan()
            fixture.implementations['init'] = {'options': {'default': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'research'}}}, 'default': 'default'}
        else:
            fixture.implementations['init'] = {'options': {'default': impl}, 'default': 'default'}

        if builtin:
            fixture.bp['flow_agent'] = fixture.implementations['init']['options']['default']
            fixture.bp['nodes']['init']['routes'] = [{'id': 'decide', 'event': 'completed', 'flow_agent': True}]
            init_env = {'settings': {'objective': 'Use help in flow decision'}, 'outputs': {'a': 'initial', 'b': 'initial'}}
            fixture.implementations['init'] = {
                'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', f'print({json.dumps({"event": "completed", "envelope": init_env})!r})']}},
                'default': 'default',
            }

        key = source_store.publish(fixture.bp, fixture.implementations)['key']
        if remote:
            call_tool(0, 'communication', {'action': 'config', 'operation': 'bind_loop', 'loop_key': key, 'group_id': gid})
        rid = source_store.create(key, 'wait and resume')['id']

        paused_admission = False
        deadline = time.monotonic() + 20
        task = None
        while time.monotonic() < deadline:
            run = source_store.get(rid)
            task = next((t for t in run['tasks'].values() if t.get('origin', {}).get('flow_agent')), None) if builtin else run['tasks']['init']
            if task is None:
                time.sleep(0.02)
                continue
            if remote and not fail and task.get('assistance_wait') and not paused_admission:
                call_tool(1, 'communication', {'action': 'config', 'operation': 'agent', 'agent_id': 'research', 'agent': {'enabled': False}})
                call_tool(1, 'communication', {'action': 'config', 'operation': 'leave', 'group_id': gid})
                call_tool(0, 'communication', {'action': 'config', 'operation': 'bind_loop', 'run_id': rid})
                paused_admission = True
            if task['status'] in ('completed', 'fault') and not run['agent_sessions'] and not platforms[executor_idx].communication.live:
                if not remote:
                    break
                comm_id = run['executions'][-1].get('communication_id')
                if not comm_id:
                    break
                req = call_tool(0, 'collaborate', {'action': 'read', 'request_id': comm_id})['request']
                if req['state'] in ('completed', 'failed'):
                    break
            time.sleep(0.02)

        self.assertEqual(task['status'], 'fault' if fail else 'completed', run['history'])
        state = json.loads(session_file.read_text())
        self.assertEqual(state['calls'], ['new', 'fail' if fail else 'resume'])
        self.assertNotEqual(state['tokens'][0], state['tokens'][1])
        self.assertEqual([e['native_session']['id'] for e in run['executions'] if e['implementation']['kind'] == 'agent'], [state['session']] * 2)
        if fail:
            self.assertEqual(run['records'], {})
        elif builtin:
            val = run['records'][task['spec']['outputs']['decision']['id']][0]['value']
            self.assertEqual(val, {'memory': 'reasoning-before-assistance', 'paper': 'paper-found'})
        else:
            self.assertEqual((run['records']['a'][0]['value'], run['records']['b'][0]['value']), ('reasoning-before-assistance', 'paper-found'))
        if remote:
            self.assertEqual(call_tool(1, 'list_runs', {})['runs'], [])

    def test_local_and_remote_session_resume_failure_guard_and_builtin_flow_resume(self):
        self._exercise_assistance_resume('local-ok', remote=False)
        self._exercise_assistance_resume('local-fail', remote=False, fail=True)
        self._exercise_assistance_resume('remote-builtin', remote=True, builtin=True)


class DispatchTransportAndWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = patch.dict('os.environ', {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_shared_nas_root_headless_dispatch_dedup_cancel_and_team_snapshot(self):
        # 1. One NAS root serves ToolMailbox API and named Agent dispatch without leaking SQLite/executors into agents/
        engine = Engine(Store(self.root / 'server/workspace.sqlite3'))
        self.addCleanup(engine.close)
        shared = self.root / 'shared'
        box = ToolMailbox(engine.store, shared, engine)
        comm = engine.communication
        gid = box.agent_team['id']
        url = 'nas://' + str(shared)

        client = Client(self.root / 'client')
        joined = client.configure(str(shared))
        self.assertEqual(joined['team']['link'], url)
        api = module('platform_transport')
        api.invoke(url, 'edit_loop', {'action': 'create', 'name': 'Same NAS root'}, 'api-shared', wait=0)
        box.tick()
        self.assertTrue(api.result(url, 'api-shared')['ok'])

        comm.config('agent', agent_id='papers', task_confirmed=True, agent={
            'name': 'Papers', 'description': 'Find papers', 'groups': [gid],
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
        })
        created = client.submit({'agent_name': 'Papers', 'message': 'Return full evidence', 'request_id': 'req-portable'})['request']
        packet = client.request_record('req-portable')
        calls = []

        def worker(command, prompt, *_a, **_k):
            info = json.loads(prompt.split('\n', 1)[1])
            calls.append(info['request_id'])
            comm.worker_call(info['request_id'], info['token'], 'read_context', {})
            comm.worker_call(info['request_id'], info['token'], 'complete', {'result': {'evidence': '完整结果' * 2000}})
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch('loop_anything.runtime.host_runtime.run_command', side_effect=worker):
            until = time.monotonic() + 8
            while time.monotonic() < until:
                comm.last_scan = 0
                comm.tick()
                if client.read('req-portable')['state'] == 'completed':
                    break
                time.sleep(0.01)
            self.assertEqual(client.read('req-portable')['result']['evidence'], '完整结果' * 2000)
            comm.receive(packet)
            comm.last_scan = 0
            comm.tick()
            self.assertEqual(calls, ['req-portable'])
            mutated = json.loads(json.dumps(packet))
            mutated['payload']['message'] = 'changed'
            with self.assertRaises(ValueError):
                comm.receive(mutated)

        # Standalone skill CLI reads result with no platform server needed
        cli_read = subprocess.run([sys.executable, str(SCRIPTS / 'dispatch.py'), 'read', '--config-dir', str(self.root / 'client'),
                                   '--arguments', '{"request_id":"req-portable"}'], capture_output=True, text=True)
        self.assertEqual(cli_read.returncode, 0, cli_read.stderr)
        self.assertEqual(json.loads(cli_read.stdout)['request']['state'], 'completed')

        # 2. Cancel before dispatch (even if cancel envelope arrives before request packet!) never launches worker
        req2 = client.submit({'agent_id': 'papers', 'message': 'cancel-me'})['request']
        pkt2 = client.request_record(req2['id'])
        cancel_env = core.envelope(pkt2['payload'], 'cancel', {'reason': 'withdrawn'})
        comm.receive(cancel_env)
        comm.receive(pkt2)
        comm.receive(cancel_env)
        self.assertEqual(comm.get(req2['id'])['state'], 'cancelled')
        self.assertFalse(comm.live)

        # 3. Default team snapshotted on Run creation while explicit None unbinding is preserved
        key = ensure_loop(comm.store)
        snap_run = comm.store.create(key, 'One', {'message': 'one'}, authorization='test')
        self.assertEqual(comm.run_group(snap_run), gid)
        comm.config('team', link=str(self.root / 'second-team'), create=True)
        self.assertEqual(comm.run_group(comm.store.get(snap_run['id'])), gid)
        comm.config('bind_loop', loop_key=key, group_id=None)
        self.assertIsNone(comm.run_group(comm.store.create(key, 'Two', {'message': 'two'}, authorization='test')))

        # 4. NAS path traversal & replaced group.json identity check
        nas_team = core.join(str(self.root / 'guard-nas'), create=True)
        nas_media = core.connect(nas_team)
        (self.root / 'outside').mkdir()
        (Path(nas_team['path']) / 'escape').symlink_to(self.root / 'outside', target_is_directory=True)
        for bad_key in ('../leak.json', 'escape/leak.json', '/tmp/leak.json'):
            with self.assertRaises(ValueError):
                nas_media.put(bad_key, {'private': True})
        manifest = Path(nas_team['path']) / 'group.json'
        manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()), id='different-team')))
        with self.assertRaises(ValueError):
            nas_media.check_identity()

    def test_feishu_base_media_contracts_attachments_heartbeats_and_headless_receiver(self):
        # 1. Lost create response idempotency, stringified numeric cells, null page items, stderr permission errors, relative attachment CLI
        media = FakeBase().ensure()
        orig_call = media.call

        def lose_once(op, **kw):
            res = orig_call(op, **kw)
            if op == '+record-upsert':
                raise ValueError('Response lost after commit')
            return res

        key = 'messages/worker/request-once.json'
        val = {'id': 'request-once', 'message': 'help'}
        with patch.object(media, 'call', side_effect=lose_once), self.assertRaises(ValueError):
            media.put(key, val, immutable=True)
        ids = set(media.records)
        media.put(key, val, immutable=True)
        self.assertEqual((set(media.records), media.get(key)), (ids, val))
        with self.assertRaises(ValueError):
            media.put(key, {'changed': 1}, immutable=True)

        media.put('members/worker.json', {'updated_at': 100.5, 'agents': []})
        for row in media.records.values():
            for fld in ('updated', 'part', 'count'):
                row['fields'][fld] = str(row['fields'][fld])
        self.assertEqual(media.get('members/worker.json')['updated_at'], 100.5)

        raw_base = core.Base({'app_token': 'test', 'table_id': 'tbl-test'})
        with patch.object(raw_base, 'call', return_value={'data': None, 'has_more': False}):
            self.assertEqual(raw_base.rows('key', 'absent'), [])
        perm_err = {'ok': False, 'error': {'type': 'permission', 'message': 'Denied',
                                           'detail': {'permission_violations': [{'subject': 'base:record:retrieve'}]}}}
        with patch.object(core.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', json.dumps(perm_err))):
            with self.assertRaisesRegex(ValueError, 'base:record:retrieve'):
                raw_base.call('+table-list', table=False)

        blob = b'complete artifact'

        def fake_native_attachment(args, **kw):
            flag = '--file' if '--file' in args else '--output'
            rel_name = args[args.index(flag) + 1]
            self.assertFalse(Path(rel_name).is_absolute())
            p = Path(kw['cwd']) / rel_name
            if flag == '--file':
                self.assertEqual(p.read_bytes(), blob)
            else:
                p.write_bytes(blob)
            return subprocess.CompletedProcess(args, 0, '{"ok":true}', '')

        with patch.object(core.subprocess, 'run', side_effect=fake_native_attachment):
            raw_base.upload_attachment('rec-1', blob)
            self.assertEqual(raw_base.download_attachment('file-1'), blob)

        # 2. Incomplete attachment upload does not expose partial result; emoji non-BMP spills to attachment; heartbeat updates single row
        upload = media.upload_attachment
        big_val = {'result': '完整证据' * 25000, 'updated_at': 1234.5}
        with patch.object(media, 'upload_attachment', side_effect=lambda rid, d: (upload(rid, d), (_ for _ in ()).throw(ValueError('lost')))):
            with self.assertRaises(ValueError):
                media.put('results/req.json', big_val)
        with self.assertRaises(FileNotFoundError):
            media.get('results/req.json')
        media.put('results/req.json', big_val)
        self.assertEqual(media.get('results/req.json'), big_val)

        emoji_ans = {'result': {'answer': '😀' * 50000}}
        media.put('results/emoji.json', emoji_ans)
        self.assertTrue(media.rows('key', 'results/emoji.json')[0]['fields']['payload'])
        self.assertEqual(media.get('results/emoji.json'), emoji_ans)

        hb_media = FakeBase().ensure()
        member = {'instance_id': 'worker', 'agents': [{'id': 'a', 'description': '任务说明' * 15000}], 'loops': [], 'updated_at': 100, 'revision': '1'}
        hb_media.put('members/worker.json', member)
        hb_ids = set(hb_media.records)
        with patch.object(hb_media, 'write_record', wraps=hb_media.write_record) as wcalls:
            hb_media.put('members/worker.json', dict(member, updated_at=115, revision='115'))
            self.assertEqual(set(hb_media.records), hb_ids)
            self.assertEqual(len(wcalls.call_args_list), 1)
            self.assertEqual(set(wcalls.call_args.args[0]), {'updated', '更新时间'})

        # 3. End-to-end Base receiver lifecycle without a sender platform
        rx_media = FakeBase().ensure()
        rx_media.interval = 0
        team_cfg = dict(rx_media.config, id='team-test', enabled=True, name='Team', transport='feishu_base', link='https://example.feishu.cn/base/base-test')
        with patch('loop_anything.runtime.team_transport.connect', return_value=rx_media), \
             patch('loop_anything.runtime.team_transport.join', return_value=team_cfg), \
             patch('dispatch.connect', return_value=rx_media):
            rx_engine = Engine(Store(self.root / 'receiver.db'))
            self.addCleanup(rx_engine.close)
            rx_comm = rx_engine.communication
            rx_comm.config('team', link=team_cfg['link'])
            rx_comm.config('agent', agent_id='a', task_confirmed=True, agent={
                'name': 'Agent', 'description': 'Help', 'groups': [team_cfg['id']],
                'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
            })
            b_client = Client(self.root / 'base-client')
            b_client.config = {'teams': {team_cfg['id']: team_cfg}, 'default_team': team_cfg['id'], 'origin': 'client-test'}
            b_req = b_client.submit({'message': 'test', 'agent_id': 'a'})['request']

            def rx_worker(command, prompt, *_a, **_k):
                info = json.loads(prompt.split('\n', 1)[1])
                rx_comm.worker_call(info['request_id'], info['token'], 'complete', {'result': {'full': '内容' * 13000}})
                return subprocess.CompletedProcess(command, 0, '', '')

            with patch('loop_anything.runtime.host_runtime.run_command', side_effect=rx_worker):
                until = time.monotonic() + 8
                while time.monotonic() < until:
                    rx_comm.last_scan = 0
                    rx_comm._team_scan_times = {}
                    rx_comm.tick()
                    if b_client.read(b_req['id'])['state'] == 'completed':
                        break
                    time.sleep(0.01)
            self.assertEqual(b_client.read(b_req['id'])['result']['full'], '内容' * 13000)

    def test_dispatch_wait_polling_directory_resolution_and_readable_base_projections(self):
        calls, clock = [], [0]

        def fake_read(ident):
            calls.append(ident)
            st = 'completed' if ident == 'a' or clock[0] >= 2 else 'running'
            return {'id': ident, 'state': st, 'result': {'answer': ident} if st == 'completed' else None}

        with patch('dispatch.time.monotonic', side_effect=lambda: clock[0]), \
             patch('dispatch.time.sleep', side_effect=lambda n: clock.__setitem__(0, clock[0] + n)):
            res = wait_requests(fake_read, ['a', 'b'], timeout=5, poll_interval=1)
        self.assertEqual((res['finished'], calls.count('a'), [r['result']['answer'] for r in res['requests']]), (True, 1, ['a', 'b']))

        failed = wait_requests(lambda i: {'id': i, 'state': 'failed', 'error': 'boom'}, ['r'], timeout=10)
        self.assertEqual((failed['finished'], failed['timed_out'], failed['request']['error']), (True, False, 'boom'))

        client = Client(self.root / 'wait-client')
        client.config = {'teams': {'t': {'id': 't', 'path': str(self.root), 'transport': 'nas'}}, 'default_team': 't'}
        with patch.object(client, 'read', return_value={'id': 'r', 'state': 'running'}):
            self.assertTrue(client.wait({'request_id': 'r', 'timeout': 0})['timed_out'])

        # Directory name resolution, offline privacy stripping, and named retry recipient lock
        agents = [{'id': 'papers', 'instance_id': 'machine-a', 'name': '论文 Agent', 'description': '查论文', 'online': False}]
        self.assertEqual(core.choose(agents, name='论文 Agent')['id'], 'papers')
        with self.assertRaises(ValueError):
            core.choose(agents + [dict(agents[0], instance_id='machine-b')], name='论文 Agent')
        self.assertEqual(directory_result({'agents': [dict(agents[0], notification_bot={'project': 'private'})]}, name='论文 Agent')['agents'], agents)

        named_client = Client(self.root / 'named-client')
        named_client.configure(str(self.root / 'named-nas'), create=True)
        named_client.media().put('members/machine.json', {'updated_at': 0, 'agents': [
            {'id': 'papers', 'instance_id': 'machine', 'name': '论文 Agent', 'description': '查论文'},
        ]})
        args = {'request_id': 'named-retry', 'agent_name': '论文 Agent', 'message': 'help'}
        first = named_client.submit(args)
        self.assertEqual(named_client.submit(args)['request']['id'], first['request']['id'])
        with self.assertRaisesRegex(ValueError, 'different Agent name'):
            named_client.submit(dict(args, agent_name='评审 Agent'))

        # Readable Base table projection for Agent rows and retired members
        media = FakeBase().ensure()
        member = {'instance_id': 'machine', 'updated_at': 1, 'agents': [
            {'id': 'papers', 'instance_id': 'machine', 'name': '论文 Agent', 'description': '查论文'},
            {'id': 'review', 'instance_id': 'machine', 'name': '评审 Agent', 'description': '评审实验'},
        ]}
        media.put('members/machine.json', member)
        self.assertEqual({r['fields']['主要任务'] for r in media.rows('bucket', 'agents/machine')}, {'查论文', '评审实验'})
        media.put('members/machine.json', dict(member, updated_at=2, agents=member['agents'][:1]))
        self.assertFalse(media.get('agents/machine/review.json')['enabled'])


if __name__ == '__main__':
    unittest.main()
