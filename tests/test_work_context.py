import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.runtime.store import Store
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict,Invalid
from loop_anything.runtime import work


class WorkContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        env=patch.dict(os.environ,{'LOOP_ANYTHING_IDENTITY_DIR':str(self.root/'identity')})
        env.start();self.addCleanup(env.stop)
        self.store=Store(self.root/'test.db')
        self.engine=Engine(self.store);self.addCleanup(self.engine.close)
        self.tools=PlatformTools(self.store)
        self.session=self.tools.call('work_session',{
            'action':'register',
            'native_session':{'provider':'custom','id':'test-native','cwd':str(self.root)},
            'implementation':{'kind':'agent','command':[sys.executable,'-c','print("unused")'],
                'resume_command':[sys.executable,'-c','print("resumed")','{{session_id}}','{{prompt}}']},
            'process_id':os.getpid()})
        draft=self.tools.call('edit_loop',{'action':'create','name':'Continue work'})
        for name,args in [('set_loop',{'handbook':'Continue objective using existing evidence.'}),
                          ('put_node',{'node_id':'work','instructions':'Wait','outputs':[{'name':'value','type':'string'}]}),
                          ('set_implementation',{'node_id':'work','kind':'event','event':'result'})]:
            draft=self.tools.call('edit_loop',dict(action=name,draft_id=draft['draft_id'],revision=draft['revision'],**args))
        self.key=self.tools.call('manage_loop',{'action':'publish','draft_id':draft['draft_id'],'revision':draft['revision']})['key']

    def start(self,**kwargs):
        args=dict(self.session,key=self.key,title='work',request_id='start',objective='Finish the work',constraints='Local only',**kwargs)
        return self.tools.call('start_run',args)

    def initialize(self,receipt):
        self.tools.call('control_run',{'action':'submit_request','request_id':'arrange-'+receipt['run_id'],'run_id':receipt['run_id'],
                        'operation':'edit_tasks','arguments':{'changes':[{'tool':'add_task','arguments':
                        {'key':'work','node_id':'work','inputs':{}}}]}})

    def test_timeline_without_run_and_edit_does_not_schedule_or_pause(self):
        t=self.tools.call('manage_timeline',{'action':'create','objective':'old','constraints':'limit'})['timeline']
        self.tools.call('append_timeline',{'timeline_id':t['id'],'key':'progress-1','text':'recorded progress','kind':'progress'})
        r=self.start(timeline_id=t['id'])
        current=self.tools.call('read_timeline',{'run_id':r['run_id']})
        self.assertTrue(any(e['text']=='recorded progress' for e in current['entries']))
        self.assertNotIn('seed',self.store.get(r['run_id'])['loop_definition'])
        before=self.store.get(r['run_id'])
        result=self.tools.call('manage_timeline',{'action':'update','timeline_id':t['id'],'revision':t['revision'],'change':{'objective':'new'}})
        self.assertIn('告诉用户',result['notice'])
        after=self.store.get(r['run_id'])
        self.assertEqual(before['status'],after['status'])
        self.assertEqual(before['tasks'],after['tasks'])
        self.assertEqual(after['settings']['objective'],'new')
        self.assertNotIn('authorization',after['settings'])
        read=self.tools.call('read_timeline',{'timeline_id':t['id']})
        self.assertEqual(read['entries'][0]['text'],'recorded progress')

    def test_start_binds_current_session_and_deduplicates(self):
        r=self.start()
        self.assertEqual(r,self.start())
        self.assertIn('first business tasks',r['next'])
        run=self.store.get(r['run_id'])
        self.assertEqual(run['starter_session_id'],self.session['session_id'])
        self.engine.tick(run['id'])
        self.assertEqual(self.store.get(run['id'])['executions'],[])
        self.initialize(r)
        self.engine.tick(r['run_id'])

    def test_wait_completed_source_and_cancel_are_independent(self):
        r=self.start()
        with self.store.edit(r['run_id']) as run:run['status']='completed'
        a=dict(self.session,timeline_id=r['timeline_id'],key='done',
               sources={'job':{'kind':'run','id':r['run_id']}},
               condition={'op':'eq','args':[{'path':'job.status'},'completed']})
        first=self.tools.call('wait_for',a)['wait']
        second=self.tools.call('wait_for',dict(a,key='also-done'))['wait']
        self.assertEqual(first['state'],'ready')
        self.assertEqual(second['state'],'ready')
        self.tools.call('manage_wait',dict(self.session,action='cancel',wait_id=first['id']))
        self.assertEqual(self.tools.call('manage_wait',{'action':'read','wait_id':second['id']})['wait']['state'],'ready')
        self.assertEqual(self.store.get(r['run_id'])['status'],'completed')

    def test_monitor_registry_and_inline_instances_real_process(self):
        script={'command':[sys.executable,'-c',
            'import sys,json; p=json.load(sys.stdin); print(json.dumps({"gpu":p["parameters"]["gpu"]}))']}
        self.tools.call('manage_monitor',{'action':'register','script_id':'gpu','revision':0,'script':script})
        self.assertEqual(self.tools.call('read_monitor',{'view':'list'})['monitors'],[])
        first=self.tools.call('manage_monitor',{'action':'start','request_id':'first','script_id':'gpu','parameters':{'gpu':8},'interval':60})['monitor']
        second=self.tools.call('manage_monitor',{'action':'start','request_id':'second','script':script,'parameters':{'gpu':4},'interval':60})['monitor']
        self.engine.work.tick()
        for f in list(self.engine.futures):f.result(timeout=5)
        self.assertEqual(self.tools.call('read_monitor',{'monitor_id':first['id']})['monitor']['sample']['data']['gpu'],8)
        self.assertEqual(self.tools.call('read_monitor',{'monitor_id':second['id']})['monitor']['sample']['data']['gpu'],4)
        t=self.tools.call('manage_timeline',{'action':'create'})['timeline']
        wait=self.tools.call('wait_for',dict(self.session,timeline_id=t['id'],key='gpu',
            sources={'gpu':{'kind':'monitor','id':first['id']}},
            condition={'op':'ge','args':[{'path':'gpu.data.gpu'},8]}))['wait']
        self.assertEqual(wait['state'],'ready')
        self.tools.call('manage_monitor',{'action':'stop','monitor_id':first['id']})
        self.assertEqual(self.tools.call('read_monitor',{'monitor_id':second['id']})['monitor']['status'],'running')

    def test_unknown_monitor_never_matches_false_branch(self):
        t=self.tools.call('manage_timeline',{'action':'create'})['timeline']
        wait=self.tools.call('wait_for',dict(self.session,timeline_id=t['id'],key='missing',
            sources={'gpu':{'kind':'monitor','id':'missing'}},
            condition={'op':'eq','args':[{'op':'eq','args':[{'path':'gpu.data.gpu'},8]},False]}))['wait']
        self.assertEqual(wait['state'],'waiting')
        self.assertTrue(wait['error'])

    def test_recovery_keeps_external_identity_and_results(self):
        r=self.start();self.initialize(r);self.engine.tick(r['run_id'])
        old=self.store.get(r['run_id'])
        task=next(t for t in old['tasks'].values() if t['spec']['node']=='work')
        # Simulate a stopped original Agent; the event observer is still waiting.
        with self.store.edit(old['id']) as run:
            for e in run['executions']:e.pop('collaboration_caller_pid',None)
        recovered=self.tools.call('start_run',dict(self.session,key=self.key,title='continued',request_id='recover',
                                                continue_run_id=old['id']))
        new=self.store.get(recovered['run_id'])
        self.assertEqual(new['timeline_id'],old['timeline_id'])
        self.assertEqual(new['tasks'][task['id']]['continuation_source']['run_id'],old['id'])
        self.engine.event(old['id'],'event','result',{'value':'original result'})
        self.engine.tick(old['id']);self.engine.tick(new['id'])
        updated=self.store.get(new['id'])
        self.assertEqual(updated['tasks'][task['id']]['status'],'completed')
        self.assertEqual(updated['records'][task['spec']['outputs']['value']['id']][-1]['value'],'original result')
        self.assertTrue(all(e['implementation']['kind']=='event' for e in updated['executions'] if e['node']=='work'))
        self.assertFalse(any(t['spec']['node']=='$flow_agent' for t in updated['tasks'].values()))

    def test_real_session_wake_waits_for_original_process_and_uses_exact_id(self):
        import subprocess
        sleeper=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])
        self.addCleanup(lambda: sleeper.poll() is None and sleeper.kill())
        target=self.root/'wake.json'
        code='import sys,pathlib,json;pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))'
        registered=self.tools.call('work_session', {
            'action':'register',
            'native_session':{'provider':'custom','id':'exact-original','cwd':str(self.root)},
            'implementation':{'kind':'agent','command':[sys.executable,'-c','pass'],
                'resume_command':[sys.executable,'-c',code,str(target),'{{session_id}}','{{prompt}}']},
            'process_id':sleeper.pid})
        t=self.tools.call('manage_timeline',{'action':'create'})['timeline']
        monitor=self.tools.call('manage_monitor',{'action':'start','request_id':'wake-monitor','interval':60,
            'script':{'command':[sys.executable,'-c','print("{}")']}})['monitor']
        with work.transaction(self.store) as db:
            m=work.get(db,'monitor',monitor['id']);m['sample']={'at':time.time(),'data':{'ready':True}}
            m['next_at']=time.time()+60;work.put(db,'monitor',m)
        wait=self.tools.call('wait_for',dict(registered,timeline_id=t['id'],key='wake',
            sources={'m':{'kind':'monitor','id':monitor['id']}},
            condition={'op':'eq','args':[{'path':'m.data.ready'},True]}))['wait']
        self.engine.work.tick();self.assertFalse(target.exists())
        sleeper.terminate();sleeper.wait(timeout=5)
        self.engine.work.tick()
        for f in list(self.engine.futures):f.result(timeout=10)
        argv=json.loads(target.read_text())
        self.assertEqual(argv[0],'exact-original')
        self.assertIn(wait['id'],argv[1])
        self.tools.call('manage_wait',dict(registered,action='acknowledge',wait_id=wait['id']))
        self.assertEqual(self.tools.call('manage_wait',{'action':'read','wait_id':wait['id']})['wait']['state'],'handled')

    def test_plan_wait_records_next_action_and_wakes_only_when_source_changes(self):
        import subprocess
        sleeper=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])
        self.addCleanup(sleeper.wait,5)
        self.addCleanup(lambda: sleeper.poll() is None and sleeper.kill())
        calls=self.root/'resume-count'
        session=self.tools.call('work_session',{
            'action':'register',
            'native_session':{'provider':'custom','id':'plan-test','cwd':str(self.root)},
            'implementation':{'kind':'agent','command':[sys.executable,'-c','pass'],
                'resume_command':[sys.executable,'-c','import sys;open(sys.argv[1],"a").write("wake\\n")',str(calls),'{{session_id}}','{{prompt}}']},
            'process_id':sleeper.pid})
        source=self.start()
        message='等评测完成后比较基线，若提升再等 GPU。'
        wait=self.tools.call('wait_for',dict(session,timeline_id=source['timeline_id'],key='evaluate',
            sources={'job':{'kind':'run','id':source['run_id']}},
            condition={'op':'eq','args':[{'path':'job.status'},'completed']},message=message))['wait']
        self.assertEqual(wait['state'],'waiting')
        read=self.tools.call('read_timeline',{'timeline_id':source['timeline_id']})
        self.assertTrue(any(message in entry['text'] and {'wait_id':wait['id']} in entry['refs'] for entry in read['entries']))
        sleeper.terminate();sleeper.wait(timeout=5)
        for _ in range(3):self.engine.work.tick()
        self.assertFalse(calls.exists())
        with self.store.edit(source['run_id']) as run:run['status']='completed'
        self.engine.work.tick()
        for future in list(self.engine.futures):future.result(timeout=5)
        self.tools.call('manage_wait',dict(session,action='acknowledge',wait_id=wait['id']))
        self.engine.work.tick()
        self.assertEqual(calls.read_text().splitlines(),['wake'])

    def test_missing_timeline_is_checked_when_loading_that_run(self):
        import json
        receipt=self.start()
        with self.store.connection() as db:
            db.execute("UPDATE runs SET document=json_remove(document,'$.timeline_id') WHERE id=?",(receipt['run_id'],));db.commit()
            before=db.execute('SELECT document FROM runs WHERE id=?',(receipt['run_id'],)).fetchone()[0]
        with self.assertRaises(Invalid):Store(self.store.filename).get(receipt['run_id'])
        with self.store.connection() as db:
            self.assertEqual(before,db.execute('SELECT document FROM runs WHERE id=?',(receipt['run_id'],)).fetchone()[0])


    def test_timeline_rebind_after_finished_run(self):
        first=self.start();self.initialize(first)
        with self.store.edit(first['run_id']) as run:run['status']='completed'
        second=self.tools.call('start_run',dict(self.session,key=self.key,title='next',request_id='next',
                                               timeline_id=first['timeline_id']))
        timeline=self.tools.call('read_timeline',{'timeline_id':first['timeline_id']})['timeline']
        self.assertEqual(timeline['active_run_id'],second['run_id'])

    def test_continuation_keeps_wait_with_requesting_conversation(self):
        first=self.start();self.initialize(first);self.engine.tick(first['run_id'])
        wait=self.tools.call('wait_for',dict(self.session,timeline_id=first['timeline_id'],key='external-wait',
            sources={'original':{'kind':'run','id':first['run_id']}},
            condition={'op':'eq','args':[{'path':'original.status'},'completed']}))['wait']
        next_session=self.tools.call('work_session',{
            'action':'register',
            'native_session':{'provider':'custom','id':'replacement'},
            'implementation':{'kind':'agent','command':[sys.executable,'-c','pass'],
                              'resume_command':[sys.executable,'-c','pass','{{session_id}}','{{prompt}}']},
            'process_id':os.getpid()})
        with self.store.edit(first['run_id']) as run:
            for e in run['executions']:e.pop('collaboration_caller_pid',None)
        self.tools.call('start_run',dict(next_session,key=self.key,title='recover',request_id='handoff-recovery',
                                        continue_run_id=first['run_id']))
        moved=self.tools.call('manage_wait',{'action':'read','wait_id':wait['id']})['wait']
        self.assertEqual(moved['sources'],wait['sources'])
        self.assertEqual(moved['condition'],wait['condition'])
        self.assertEqual(moved['session_id'],self.session['session_id'])
        self.tools.call('manage_wait',dict(self.session,action='cancel',wait_id=wait['id']))
