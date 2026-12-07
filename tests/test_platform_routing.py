"""Origin affinity across independent client processes, default changes and retries."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from loop_anything.runtime.tool_client import module

ROOT=Path(__file__).resolve().parents[1]
CLIENT=ROOT/'skills/loop-anything-platform/scripts/call.py'

class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.env=dict(LOOP_ANYTHING_SPACES=str(self.root/'spaces.json'),LOOP_ANYTHING_IDENTITY_DIR=str(self.root/'identity'),LOOP_ANYTHING_WORK='')
        env=patch.dict(os.environ,self.env);env.start();self.addCleanup(env.stop)
        self.spaces=module('spaces');self.routing=module('routing');self.ledger=self.routing.Ledger();self.addCleanup(self.ledger.close)
        self.spaces.configure({'local_url':'http://127.0.0.1:1111','team_url':'http://127.0.0.1:2222','default_space':'local'})

    def test_affinity_keeps_existing_work_and_allows_explicit_space_for_unseen_ids(self):
        local=self.ledger.choose('create_timeline',{},request_id='first',save_request=True)
        self.ledger.finish(local['id'],'create_timeline',{}, {'ok':True,'timeline':{'id':'timeline-one'},'workspace_id':'local-ws'})
        self.spaces.configure({'default_space':'team'})
        self.assertEqual(self.ledger.choose('read_work_timeline',{'timeline_id':'timeline-one'})['url'],local['url'])
        with self.assertRaisesRegex(ValueError,'cannot override'):
            self.ledger.choose('read_work_timeline',{'timeline_id':'timeline-one'},space='team')
        # Unseen resource IDs work directly on an explicit --space / --url without prior discovery.
        self.assertEqual(self.ledger.choose('read_run',{'run_id':'unseen-run'},space='team')['url'],'http://127.0.0.1:2222')
        self.assertEqual(self.ledger.choose('future_tool',{},space='team')['url'],'http://127.0.0.1:2222')
        team=self.ledger.choose('create_timeline',{},space='team')
        self.ledger.finish(team['id'],'create_timeline',{}, {'ok':True,'timeline':{'id':'timeline-one'},'workspace_id':'team-ws'})
        with self.assertRaisesRegex(ValueError,'Ambiguous'):
            self.ledger.choose('read_work_timeline',{'timeline_id':'timeline-one'})
        self.assertEqual(self.ledger.choose('read_work_timeline',{'timeline_id':'timeline-one'},space='local')['url'],local['url'])
        self.assertEqual(self.ledger.choose('read_work_timeline',{'timeline_id':'timeline-one'},work=local['id'])['url'],local['url'])
        self.ledger.remember(local['id'],[('timeline','local-only')])
        self.ledger.remember(team['id'],[('session','team-session')]);self.ledger.db.commit()
        with self.assertRaisesRegex(ValueError,'another work'):
            self.ledger.choose('wait_for',{'timeline_id':'local-only','session_id':'team-session'},work=local['id'])
        with self.assertRaisesRegex(ValueError,'Ambiguous'):
            self.ledger.choose('wait_for',{'timeline_id':'local-only','session_id':'team-session'})

    def test_workspace_identity_mismatch_and_request_id_affinity(self):
        first=self.ledger.choose('create_timeline',{'title':'one'},request_id='retry',save_request=True)
        self.spaces.configure({'default_space':'team','local_url':'http://127.0.0.1:3333'})
        self.assertEqual(self.ledger.choose('create_timeline',{'title':'one'},request_id='retry')['url'],first['url'])
        with self.assertRaisesRegex(ValueError,'different arguments'):
            self.ledger.choose('create_timeline',{'title':'two'},request_id='retry')
        self.assertEqual(self.ledger.choose('result',{},request_id='retry')['id'],first['id'])
        self.ledger.verify(first['id'],'workspace-one')
        with self.assertRaisesRegex(ValueError,'different platform'):
            self.ledger.verify(first['id'],'workspace-two')

    def test_run_id_list_uses_the_original_platform(self):
        local=self.ledger.choose('list_runs',{},space='local')
        team=self.ledger.choose('list_runs',{},space='team')
        for work, identity, ids in [(local,'local-id',['run-a','run-b']), (team,'team-id',['run-c'])]:
            self.ledger.verify(work['id'],identity)
            with self.ledger.db:
                self.ledger.remember(work['id'],[('run',ident) for ident in ids])
        self.spaces.configure({'default_space':'team'})
        self.assertEqual(self.ledger.choose('list_runs',{'run_ids':['run-a','run-b']})['url'],local['url'])
        with self.assertRaisesRegex(ValueError,'Ambiguous|platform'):
            self.ledger.choose('list_runs',{'run_ids':['run-a','run-c']})

    def test_wake_context_binds_wait_sources_and_assistance(self):
        work=self.routing.bind_context({'platform_url':'http://127.0.0.1:1111','session_id':'session',
            'waits':[{'id':'wait','timeline_id':'timeline','sources':{'a':{'kind':'run','id':'prior-run'},'b':{'kind':'monitor','id':'monitor'}}}],
            'assistance_results':[{'id':'assistance'}]})
        self.spaces.configure({'default_space':'team'})
        for tool,args in [('read_run',{'run_id':'prior-run'}),('read_monitor',{'monitor_id':'monitor'}),('read_assistance',{'request_id':'assistance'})]:
            self.assertEqual(self.ledger.choose(tool,args,work=work)['url'],'http://127.0.0.1:1111')

    def test_goal_need_wake_keeps_target_timeline_on_its_original_platform(self):
        work=self.routing.bind_context({'platform_url':'http://127.0.0.1:1111','workspace_id':'origin','waits':[{
            'id':'wait','timeline_id':'tl','sources':{'price':{'kind':'need','id':'need-a'}},
            'evidence':{'price':{'id':'need-a','goal_id':'goal-a','target':{'timeline_id':'training','id':'model','revision':2}}}}]})
        self.spaces.configure({'default_space':'team'})
        args={'timeline_id':'training','id':'model','revision':2}
        self.assertEqual(self.ledger.choose('read_work_result',args,work=work)['url'],'http://127.0.0.1:1111')

    def test_nested_cross_platform_references_cannot_escape_work(self):
        a=self.ledger.choose('list',{},space='local');b=self.ledger.choose('list',{},space='team')
        self.ledger.remember(a['id'],[('draft','draft'),('session','session'),('timeline','timeline')])
        self.ledger.remember(b['id'],[('loop','remote-loop'),('run','remote-run')]);self.ledger.db.commit()
        for tool,args in [('set_implementation',{'draft_id':'draft','loop':{'key':'remote-loop'}}),('wait_for',{'session_id':'session','timeline_id':'timeline','sources':{'x':{'kind':'task','id':'remote-run','task_id':'x'}}})]:
            with self.subTest(tool=tool),self.assertRaises(ValueError):self.ledger.choose(tool,args,work=a['id'])

class RoutingHTTPTests(unittest.TestCase):
    def test_clients_runtime_export_and_retries_stay_on_original_platform(self):
        from loop_anything.runtime.store import Store
        from test_packages import document
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);processes=[]
            env=dict(os.environ,LOOP_ANYTHING_SPACES=str(root/'spaces.json'),LOOP_ANYTHING_IDENTITY_DIR=str(root/'identity'),LOOP_ANYTHING_WORK='')
            store=Store(root/'local.db');doc=document();key=store.publish(doc['loop_definition'],doc['implementations'])['key'];run=store.create(key,'existing')
            with store.edit(run['id']) as current:current['status']='paused'
            def start(kind):
                stream=(root/(kind+'.log')).open('w');mail=root/(kind+'-nas')
                p=subprocess.Popen([sys.executable,'-m','loop_anything','--db',str(root/(kind+'.db')),'serve','--port','0','--space',kind,'--allow-sleep','--team-dir',str(mail)],env=env,cwd=ROOT,stdout=stream,stderr=stream);processes.append((p,stream))
                deadline=time.monotonic()+15
                while time.monotonic()<deadline:
                    match=re.search(r'Health check: (http://127.0.0.1:\d+)/api/health',(root/(kind+'.log')).read_text())
                    if match:return match.group(1),mail.as_uri().replace('file:','nas:')
                    self.assertIsNone(p.poll(),(root/(kind+'.log')).read_text());time.sleep(.05)
                self.fail('startup timeout')
            def invoke(tool,args=None,flags=(),client=CLIENT,ok=True):
                cmd=[sys.executable,str(client),tool,'--arguments',json.dumps(args or {}),*flags]
                response=subprocess.run(cmd,env=env,cwd=ROOT,text=True,capture_output=True)
                if ok:self.assertEqual(response.returncode,0,response.stderr+'\n'+response.stdout)
                else:self.assertNotEqual(response.returncode,0,response.stdout)
                return json.loads(response.stdout) if response.stdout else response.stderr
            def configure(**change):
                with patch.dict(os.environ,env):return module('spaces').configure(change)
            try:
                local,local_nas=start('local');team,team_nas=start('team')
                configure(local_url=local,team_url=team,default_space='local')
                flags=['--request-id','monitor-help']
                invoke('list',flags=[*flags,'--url',team_nas,'--name','read_monitor','--wait','0'])
                deadline=time.monotonic()+10
                monitor_help=invoke('result',flags=flags)
                while monitor_help.get('pending') and time.monotonic()<deadline:
                    time.sleep(.1)
                    monitor_help=invoke('result',flags=flags)
                self.assertEqual(monitor_help['name'],'read_monitor')
                self.assertIn('history',monitor_help['inputSchema']['properties']['view']['enum'])
                self.assertNotIn('tools',monitor_help)
                add_help = invoke('list', flags=['--url',local,'--name','add_task'])
                self.assertIn('token', add_help['required'])
                self.assertIn('submit_run_request', add_help['inputSchema']['properties']['token']['description'])
                control = invoke('list', flags=['--url',local,'--name','control_assistance'])['inputSchema']['properties']
                self.assertEqual(set(control['action']['enum']), {'cancel','input','followup','confirm_stopped','retry_notification'})
                self.assertIn('retry_notification', control['notification_id']['description'])
                t=invoke('create_timeline',{'title':'local'})
                script={'command':[sys.executable,'-c','print("{}")'],'description':'original'}
                monitor=invoke('register_monitor',{'script_id':'same-name','revision':0,'script':script})
                draft=invoke('create_loop',{'name':'local draft'})
                configure(default_space='team')
                changed=invoke('update_timeline',{'timeline_id':t['timeline']['id'],'revision':t['timeline']['revision'],'change':{'objective':'kept local'}})
                self.assertEqual(changed['platform_url'],local)
                script['description']='local edit'
                self.assertEqual(invoke('register_monitor',{'script_id':'same-name','revision':1,'script':script})['platform_url'],local)
                self.assertEqual(invoke('set_loop',{'draft_id':draft['draft_id'],'revision':draft['revision'],'description':'kept local'})['platform_url'],local)
                invoke('read_work_timeline',{'timeline_id':t['timeline']['id']},['--space','team'],ok=False)
                invoke('register_monitor',{'script_id':'same-name','revision':0,'script':script},['--space','team'])
                invoke('register_monitor',{'script_id':'same-name','revision':2,'script':script},ok=False)
                self.assertEqual(invoke('register_monitor',{'script_id':'same-name','revision':2,'script':script},['--work',monitor['work_id']])['platform_url'],local)
                # CLI and exported Skills share durable origin knowledge.
                from loop_anything.packaging.skill_bundle import install_skills,bundle
                install_skills(bundle(team),root/'skills')
                exported=root/'skills/loop-anything-platform/scripts/call.py'
                self.assertEqual(invoke('read_work_timeline',{'timeline_id':t['timeline']['id']},client=exported)['platform_url'],local)
                # A managed Agent needs neither --url nor --work.
                from loop_anything.runtime.host_runtime import run_command
                with patch.dict(os.environ,env):
                    from loop_anything.runtime.process_session import ProcessSession
                    for session in (None,ProcessSession('routing-probe',{'kind':'agent'})):
                        process=run_command([sys.executable,str(CLIENT),'read_run','--arguments',json.dumps({'run_id':run['id']})],'',10,session=session,context={'platform_url':local,'run_id':run['id'],'loop_key':key})
                        self.assertEqual(process.returncode,0,process.stderr)
                        self.assertEqual(json.loads(process.stdout)['platform_url'],local)
                    from loop_anything.runtime.agent_prompt import tool_context
                    from loop_anything.interfaces.platform_tools import PlatformTools
                    context = {'platform_url':local, 'run_id':run['id'], 'timeline_id':run['timeline_id'],
                               'token':'unusable-as-a-run-token', 'instructions':'read_business_state',
                               'handbook':{}, 'skills':[], 'output_contract':{}}
                    context.update(tool_context(PlatformTools(store).definitions(), context))
                    for name in ('read_business_state', 'read_capabilities'):
                        self.assertNotIn('token', context['tools'][name].get('bound', []))
                        process = run_command([sys.executable,str(CLIENT),name],'',10,context=context)
                        self.assertEqual(process.returncode,0,process.stderr)
                        self.assertTrue(json.loads(process.stdout)['ok'])
                    def describe(name):
                        return run_command([sys.executable,str(CLIENT),'list','--name',name],'',10,context=context)
                    info = describe('change_settings')
                    self.assertEqual(info.returncode,0,info.stderr)
                    detail = json.loads(info.stdout)
                    self.assertNotIn('arguments',context['tools']['change_settings'])
                    self.assertEqual(detail['name'],'change_settings')
                    self.assertEqual(set(detail['bound']),{'run_id','token'})
                    self.assertEqual(detail['required'],['revision','change'])
                    self.assertIn('change',detail['inputSchema']['properties'])
                    self.assertNotIn(context['token'],info.stdout)
                    self.assertNotIn('tools',detail)
                    task_help = json.loads(describe('add_task').stdout)
                    self.assertIn('token', task_help['bound'])
                    self.assertNotIn('token', task_help['required'])
                    self.assertNotEqual(describe('missing_tool').returncode,0)
                    self.assertEqual(os.environ['LOOP_ANYTHING_WORK'],'')
                    missing=run_command([sys.executable,str(CLIENT),'create_timeline','--arguments','{"title":"must not leak"}'],'',10,context={'run_id':'unroutable'})
                    self.assertNotEqual(missing.returncode,0)
                    self.assertIn('Unknown work reference',missing.stderr)

                # Actual NAS service, not a simulated receipt: retry and result use original mailbox.
                configure(team_url=local_nas)
                first=invoke('create_timeline',{'title':'nas once'},['--request-id','nas-once','--wait','0'])
                configure(team_url=team_nas)
                again=invoke('create_timeline',{'title':'nas once'},['--request-id','nas-once','--wait','5'])
                receipt=invoke('retry',flags=['--request-id','nas-once'])
                invoke('retry',flags=['--request-id','unknown-retry'],ok=False)
                self.assertEqual(again['timeline']['id'],receipt['timeline']['id']);self.assertEqual(again['platform_url'],local_nas)
                self.assertFalse((root/'team-nas/api/requests/nas-once.json').exists());self.assertFalse((root/'team-nas/api/history/nas-once.json').exists())
                # A server-committed Timeline import is idempotent on its original platform.
                import io
                client=module('call');real_fetch=client.fetch
                def lose_response(url,data=None,**kwargs):
                    result=real_fetch(url,data,**kwargs)
                    return {'ok':False,'transport_error':True,'error':'simulated lost response after commit'} if data else result
                listed=invoke('list_timelines',flags=['--work',t['work_id']])
                exported = invoke('export_timeline', {'timeline_id': t['timeline']['id']})
                args = {'request_id': 'same-import', 'document': exported['document']}
                before = listed['total']
                argv = ['call', 'import_timeline', '--work', t['work_id'], '--request-id', 'lost-import',
                        '--arguments', json.dumps(args)]
                with patch.dict(os.environ, env), patch.object(sys, 'argv', argv), patch.object(client, 'fetch', side_effect=lose_response), patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as lost:
                        client.main()
                    self.assertEqual(lost.exception.code, 2)
                retried = invoke('retry', flags=['--request-id', 'lost-import'])
                self.assertTrue(retried['duplicate'])
                self.assertEqual(retried['platform_url'], local)
                self.assertEqual(invoke('list_timelines', flags=['--work', t['work_id']])['total'], before + 1)

            finally:
                for p,stream in processes:
                    p.terminate()
                    try:p.wait(timeout=10)
                    except subprocess.TimeoutExpired:p.kill();p.wait()
                    stream.close()
