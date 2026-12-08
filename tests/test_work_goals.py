import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import goal_notices, work_goals
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.monitoring import workbench_runs
from loop_anything.runtime.store import Store


class WorkGoalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=str(self.root/'identity'))
        env.start()
        self.addCleanup(env.stop)
        import test_timeline_runtime as fixture
        self.run = fixture.RuntimeTests()
        self.run.setUp()
        self.addCleanup(self.run.tearDown)
        self.store = self.run.store
        self.engine = self.run.engine
        self.call = PlatformTools(self.store).call
        self.goal = self.new_goal('Decision')

    def test_work_goals_tools_are_not_exposed_in_platform_tools(self):
        names = {d['name'] for d in PlatformTools(self.store).definitions()}
        for retired in ('list_work_goals','read_work_goal','create_work_goal','update_work_goal',
                        'publish_goal_result','list_goal_needs','open_goal_need','retry_goal_notice',
                        'list_timeline_outputs'):
            self.assertNotIn(retired, names)

    def new_goal(self, title, **fields):
        return work_goals.save_goal(self.store, dict(key=title,title=title,objective=title,**fields), True)['goal']

    def open(self, **fields):
        return work_goals.open_need(self.store, dict({'key':'ask','requester':'A','text':'Need evidence','goal_id':self.goal['id']},**fields))['need']

    def result(self, key, **fields):
        args = dict(goal_id=self.goal['id'],author='B',key=key,title=key,summary='Result')
        return work_goals.publish(self.store, dict(args,**fields))['result']

    def settle(self):
        self.engine.work.tick()
        for f in list(self.engine.futures):
            f.result(timeout=8)

    def test_publish_text_with_no_run(self):
        need = self.open()
        self.assertEqual(need,self.open())
        self.assertEqual(need['status'],'posted')
        self.assertNotIn('assignee',need)
        with self.assertRaises(Conflict):
            self.open(text='Different post')
        board = work_goals.needs_board(self.store)
        self.assertEqual([n['id'] for n in board['needs']],[need['id']])
        self.assertEqual(board['needs'],workbench_runs(self.store)['goal_needs'])
        self.assertEqual(work_goals.read_goal(Store(self.store.filename), self.goal['id'])['needs'],board['needs'])
        self.assertFalse(self.store.list())
        with self.assertRaises(Invalid):
            self.open(key='typo',target={'timeline_id':'missing','id':'a','revision':1})

    def test_exact_output_on_commit_and_late_subscription(self):
        execution = self.run.start()
        tl = self.run.read()['timeline_id']
        target = dict(timeline_id=tl,id='a',revision=1)
        planned = work_goals.timeline_outputs(self.store, tl)['outputs']
        self.assertIn(dict(id='a',revision=1,ready=False,node='init',port='a'),planned)
        expected = self.open(target=target)
        other_tl=self.call('manage_timeline',dict(action='create',objective='Different experiment'))['timeline']['id']
        self.open(key='other',target=dict(target,timeline_id=other_tl))
        self.open(key='next',target=dict(target,revision=2))
        self.open(key='public')
        with self.assertRaises(Invalid):
            self.run.submit(execution,{'settings':{'objective':'train'},'outputs':{'a':'partial'}})
        self.assertEqual(self.open(target=target)['status'],'waiting')
        self.run.submit(execution,{'settings':{'objective':'train'},'outputs':{'a':'checkpoint.bin','b':'metrics'}})
        ready=self.open(target=target)
        self.assertEqual(ready['id'],expected['id'])
        self.assertEqual(ready['status'],'reported')
        self.assertEqual(self.open(key='late',target=target)['status'],'reported')
        self.assertEqual(self.open(key='other',target=dict(target,timeline_id=other_tl))['status'],'waiting')
        self.assertEqual(self.open(key='next',target=dict(target,revision=2))['status'],'waiting')
        self.assertEqual(self.open(key='public')['status'],'posted')
        self.assertEqual(self.call('read_timeline_data',dict(collection='results',**ready['target']))['record']['value'],'checkpoint.bin')
        self.assertIn(dict(id='a',revision=1,ready=True),work_goals.timeline_outputs(self.store, tl)['outputs'])

    def test_consumer_sees_upstream_progress_and_actual_report(self):
        from loop_anything.runtime import work
        model = self.run.bp
        model['records']['training_report'] = {'type':'object'}
        for output in model['nodes']['init']['outputs'].values():
            output['record_type'] = 'training_report'
        execution = self.run.start()
        training = self.run.read()['timeline_id']
        consumer = self.call('manage_timeline',{'action':'create','objective':'评测最终权重'})['timeline']['id']
        self.call('append_timeline',dict(timeline_id=training,key='epoch',kind='progress',text='第 4 轮训练'))
        with self.assertRaises(Invalid):
            self.open(consumer_timeline_id=consumer)
        ref = dict(timeline_id=training,id='a',revision=1)
        args = dict(target=ref,consumer_timeline_id=consumer)
        ask = self.open(**args)
        self.assertEqual(ask,self.open(**args))
        self.open(key='alternate',target=dict(ref,id='b'),consumer_timeline_id=consumer)
        def deps():
            return {d['target']['id']:d for d in self.call('read_timeline',dict(timeline_id=consumer))['dependencies']}
        pending = deps()['a']
        self.assertEqual(pending['upstream']['progress']['scope'],'timeline')
        self.assertEqual(pending['upstream']['progress']['text'],'第 4 轮训练')
        self.assertEqual(pending['upstream']['task']['id'],'init')
        from loop_anything.interfaces.agent_tasks import RunTools
        RunTools(self.store,self.run.id,execution['token']).call('report_task',dict(
            task_id='init',report_id='training-step',event='progress',detail={'phase':'正在保存模型','progress':75}))
        self.assertIn('正在保存模型',deps()['a']['upstream']['progress']['text'])
        self.assertIsNone(pending['report'])
        self.result('latest',kind='progress',summary='甲在目标页记录：进入第 5 轮',timeline_id=training)
        progress = deps()['a']['upstream']['progress']
        self.assertEqual(progress['scope'],'task')
        self.assertIn('正在保存模型',progress['text'])
        self.assertEqual(self.call('read_timeline',dict(timeline_id=training))['dependencies'],[])
        skipped = dict(stage='train',status='skipped',result_ref='',artifacts=[])
        completed = dict(stage='train',status='completed',result_ref='/shared/final.bin',artifacts=['/shared/final.bin'])
        self.run.submit(execution,{'settings':{'objective':'train'},'outputs':{'a':skipped,'b':completed}})
        results = deps()
        self.assertEqual(results['a']['report']['status'],'skipped')
        self.assertEqual(results['a']['report']['locations'],[])
        self.assertEqual(results['b']['report']['locations'],['/shared/final.bin'])
        wake = work.observe(self.store,{'kind':'need','id':ask['id']})
        self.assertTrue(wake['ready'])
        self.assertEqual(wake['status'],'reported')
        self.assertEqual(wake['report'],results['a']['report'])
        self.assertEqual(self.call('read_timeline_data',dict(collection='results',**wake['target']))['record']['value'],skipped)
        board = {n['id']:n for n in work_goals.needs_board(self.store)['needs']}
        self.assertEqual(board[ask['id']]['report'],wake['report'])

    def test_sibling_result_and_termination_do_not_change_the_awaited_version(self):
        from test_timeline_runtime import task_spec
        from loop_anything.interfaces.agent_tasks import RunTools
        from loop_anything.runtime import work
        tasks = [task_spec(name,'produce',inputs={'source':{'literal':name}},outputs={'text':name})
                 for name in ('candidate','baseline')]
        self.run.initialize(tasks)
        upstream = self.run.read()['timeline_id']
        downstream = self.call('manage_timeline',dict(action='create',objective='评测候选权重'))['timeline']['id']
        for name in ('candidate','baseline'):
            self.open(key=name,text=name,target=dict(timeline_id=upstream,id=name,revision=1),
                      consumer_timeline_id=downstream)
        candidate = self.run.task('candidate')
        RunTools(self.store,self.run.id,candidate['token']).call('report_task',dict(task_id='candidate',
            report_id='training',event='progress',detail={'phase':'候选训练','progress':42}))
        self.run.submit(self.run.task('baseline'),{'outputs':{'text':'基线权重已导出'}})
        def cards(result):
            return {n['text']:n for n in result.get('dependencies',result.get('needs',[]))}
        deps = cards(self.call('read_timeline',dict(timeline_id=downstream)))
        progress = deps['candidate']['upstream']['progress']
        self.assertEqual(progress['scope'],'task')
        self.assertIn('42',progress['text'])
        self.assertNotIn('基线',progress['text'])
        self.engine.command(self.run.id,'pause')
        self.assertFalse(cards(work_goals.needs_board(self.store))['candidate']['producer_stopped'])
        self.engine.command(self.run.id,'terminate')
        for items in (cards(work_goals.needs_board(self.store)),cards(work_goals.read_goal(self.store, self.goal['id'])),
                      cards(self.call('read_timeline',dict(timeline_id=downstream)))):
            self.assertTrue(items['candidate']['producer_stopped'])
            self.assertIsNone(items['candidate']['report'])
            self.assertEqual(items['baseline']['status'],'reported')
            self.assertFalse(items['baseline'].get('producer_stopped'))
        wait = work.observe(self.store,dict(kind='need',id=deps['candidate']['id']))
        self.assertFalse(wait['ready'])

    def test_subgoal_exchange_and_pinned_run_result(self):
        base=self.run
        base.initialize()
        call=PlatformTools(base.store).call
        tl=base.read()['timeline_id']
        parent=work_goals.save_goal(base.store,dict(key='p',title='Research',objective='Research',constraints='48 GPU hours'),True)['goal']
        child=work_goals.save_goal(base.store,dict(key='e',title='Experiments',objective='Score',parent_goal_id=parent['id'],timeline_ids=[tl]),True)['goal']
        ref=dict(timeline_id=tl,id='a',revision=1)
        args=dict(key='score',goal_id=child['id'],author='Worker',title='Score',summary='Ready',record=ref)
        with self.assertRaises(Invalid):
            work_goals.publish(base.store, dict(args,record=dict(ref,revision=999)))
        score=work_goals.publish(base.store,args)['result']
        self.assertEqual(call('read_timeline_data',dict(collection='results',**score['record']))['record']['value'],'A')
        linked=call('read_timeline',{'timeline_id':tl})['goals']
        self.assertEqual(linked[0]['id'],child['id'])
        self.assertEqual(linked[0]['ancestors'][0]['constraints'],'48 GPU hours')
        self.assertEqual(work_goals.read_goal(base.store,child['id'])['ancestors'],[parent])
        work_goals.publish(base.store,dict(args,key='decision',goal_id=parent['id'],source_result_ids=[score['id']]))
        unrelated=work_goals.save_goal(base.store,dict(key='other',title='Trip',objective='Trip'),True)['goal']
        with self.assertRaises(Invalid):
            work_goals.publish(base.store,dict(args,goal_id=unrelated['id'],source_result_ids=[score['id']]))

    def test_need_wait_wakes_exact_session_with_delivered_version(self):
        tl = self.call('manage_timeline',dict(action='create',objective='Use a checkpoint'))['timeline']['id']
        capture = self.root/'wake'
        script = self.root / 'continue.py'
        script.write_text("""import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime.store import Store
database, capture, native, prompt = sys.argv[2:]
context = json.loads(prompt.split('\\n', 1)[1])
tool = PlatformTools(Store(database)).call
wait = context['waits'][0]
need = wait['evidence']['answer']
value = tool('read_timeline_data', dict(collection='results', **need['target']))['record']['value']
tool('manage_wait', dict(action='acknowledge', session_id=context['session_id'], session_token=context['session_token'], wait_id=wait['id']))
with open(capture,'a') as f:
    print(json.dumps([native, value]), file=f)
""")
        original=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(original.wait,5)
        self.addCleanup(lambda: original.poll() is None and original.terminate())
        session = self.call('work_session',dict(action='register',native_session={'provider':'custom','id':'analysis-A','cwd':str(self.root)},
            implementation={'kind':'agent','command':[sys.executable,'-c','pass'],'resume_command':[
                sys.executable,str(script),str(Path(__file__).resolve().parents[1]),self.store.filename,
                str(capture),'{{session_id}}','{{prompt}}']},process_id=original.pid))
        execution=self.run.start()
        target=dict(timeline_id=self.run.read()['timeline_id'],id='a',revision=1)
        need = self.open(target=target)
        with self.assertRaises(Invalid):
            self.call('wait_for',dict(session,timeline_id=tl,key='post',sources={'answer':{'kind':'need','id':self.open(key='announce')['id']}},
                                     condition={'path':'answer.ready'}))
        waiter=self.call('wait_for',dict(session,timeline_id=tl,key='model',sources={'answer':{'kind':'need','id':need['id']}},
            condition={'op':'eq','args':[{'path':'answer.ready'},True]}))['wait']
        self.assertEqual(waiter['state'],'waiting')
        self.settle()
        self.assertFalse(capture.exists())
        self.run.submit(execution,{'settings':{'objective':'train'},'outputs':{'a':'checkpoint.bin','b':'metrics'}})
        self.settle()
        self.assertFalse(capture.exists())
        original.terminate()
        original.wait(timeout=5)
        self.settle()
        self.settle()
        self.assertEqual([json.loads(line) for line in capture.read_text().splitlines()],[['analysis-A','checkpoint.bin']])
        self.assertEqual(self.open(target=target)['status'],'reported')
        self.assertEqual(self.call('work_session',dict(action='read',**session))['session']['state'],'idle')
        self.assertEqual(self.call('manage_wait',{'action':'read','wait_id':waiter['id']})['wait']['state'],'handled')

    def test_reminder_routes_receipts_dedup_and_retry(self):
        self.store.notification_channels({k:{'command':['test-sender'],'destination':k} for k in ('group','buyer')},0)
        work_goals.save_goal(self.store,dict(goal_id=self.goal['id'],revision=1,change={
            'group_route':'group','members':[{'name':'A','route':'buyer'}]}),False)
        self.engine.platform_url='https://team.example'
        seen=[]
        def send(cmd,text,*rest):
            seen.append(json.loads(text))
            return subprocess.CompletedProcess(cmd,0,'{"delivered":true}','')
        with patch('loop_anything.runtime.goal_notices.run_command',side_effect=send):
            need=self.open()
            self.settle()
            self.open()
            self.settle()
            self.assertEqual([x['outlet']['destination'] for x in seen],['group'])
            self.assertIn('#work/goals/'+self.goal['id']+'/'+need['id'],seen[0]['message'])
            execution=self.run.start()
            target=dict(timeline_id=self.run.read()['timeline_id'],id='a',revision=1)
            self.open(key='train',target=target)
            self.settle()
            self.assertEqual(len(seen),1)
        self.run.submit(execution,{'settings':{'objective':'train'},'outputs':{'a':'checkpoint.bin','b':'metrics'}})
        with patch('loop_anything.runtime.goal_notices.run_command',return_value=subprocess.CompletedProcess([],1,'','unconfirmed')):
            self.settle()
        view=work_goals.read_goal(self.store,self.goal['id'])
        notice=next(n for n in view['notices'] if n['status']=='failed')
        self.assertEqual(notice['route'],'buyer')
        self.assertEqual(self.open(key='train',target=target)['status'],'reported')
        goal_notices.retry(self.store,self.goal['id'],notice['id'])
        with patch('loop_anything.runtime.goal_notices.run_command',side_effect=send):
            self.settle()
        self.assertEqual([x['outlet']['destination'] for x in seen],['group','buyer'])
        self.assertTrue(all(n['status']=='delivered' for n in work_goals.read_goal(self.store,self.goal['id'])['notices']))
