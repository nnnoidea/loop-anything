"""Public Run startup and explicit, evidence-bearing routing decisions."""
import sys
import unittest
from pathlib import Path
from tests import test_work_context as fixture
from loop_anything.runtime.model import Invalid


class BuiltinFlowTests(unittest.TestCase):
    def setUp(self):
        c=fixture.WorkContextTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.c=c
        self.draft=c.tools.call('edit_loop',{'action':'copy','key':c.key,'new_version':True})

    def edit(self,tool,**args):
        self.draft=self.c.tools.call('edit_loop',dict(action=tool,draft_id=self.draft['draft_id'],revision=self.draft['revision'],**args))

    def run_route(self,implementation,when=None,skill_path=None,hooks=None,instructions=None):
        c=self.c
        self.edit('set_loop',flow_agent=implementation)
        route={'id':'review','event':'completed','flow_agent':True}
        if when:route['when']=when
        if skill_path:route['skill_path']=skill_path
        if instructions:route['instructions']=instructions
        self.edit('put_node',node_id='work',routes=[route])
        key=c.tools.call('manage_loop',{'action':'publish','draft_id':self.draft['draft_id'],'revision':self.draft['revision']})['key']
        start=c.tools.call('start_run',{'key':key,'title':'Route evidence','request_id':'start'})
        self.assertNotIn('starter_session_id',c.store.get(start['run_id']))
        c.initialize(start)
        c.engine.tick(start['run_id'])
        if hooks:
            run = c.store.get(start['run_id'])
            c.engine.change_settings(run['id'], run['settings']['revision'], {'hooks': hooks})
        c.engine.event(start['run_id'],'fact','result',{'value':'scored'})
        c.engine.tick(start['run_id'])
        for job in list(c.engine.futures):job.result(timeout=15)
        return c.store.get(start['run_id'])

    def test_unmatched_route_creates_no_decision(self):
        run=self.run_route({'kind':'agent'},when={'op':'eq','args':[1,2]})
        self.assertEqual(len(run['tasks']),1)
        self.assertFalse(any(h['kind']=='route_fired' for h in run['history']))
        skipped = next(h for h in run['history'] if h['kind']=='route_skipped')
        view = self.c.tools.call('read_task',{'run_id':run['id'],'task_id':skipped['detail']['task_id']})
        self.assertEqual(view['route_receipts'][0]['status'],'skipped')
        self.assertEqual(view['flow_decisions'],[])

    def test_invalid_route_requires_configured_agent(self):
        self.edit('put_node',node_id='work',routes=[{'id':'review','event':'completed','flow_agent':True}])
        with self.assertRaises(Invalid):
            self.c.tools.call('manage_loop',dict(action='publish',draft_id=self.draft['draft_id'],revision=self.draft['revision']))

    def test_hot_update_preserves_route_on_inflight_task(self):
        c=self.c
        self.edit('set_loop',flow_agent={'kind':'agent'})
        self.edit('put_node',node_id='work',routes=[{'id':'review','event':'completed','flow_agent':True}])
        key=c.tools.call('manage_loop',dict(action='publish',draft_id=self.draft['draft_id'],revision=self.draft['revision']))['key']
        start=c.tools.call('start_run',dict(key=key,title='Pending decision',request_id='v1'))
        c.initialize(start)
        rid=start['run_id']
        c.engine.tick(rid)
        self.draft=c.tools.call('edit_loop',dict(action='copy',key=key,new_version=True))
        self.edit('put_node',node_id='work',routes=[])
        self.edit('set_loop',flow_agent=None)
        new=c.tools.call('manage_loop',dict(action='publish',draft_id=self.draft['draft_id'],revision=self.draft['revision']))['key']
        owner=c.tools.call('acquire_run',dict(run_id=rid))
        c.tools.call('control_run',dict(action='update_method',run_id=rid,key=new,token=owner['token']))
        from loop_anything.interfaces.agent_tasks import RunTools
        RunTools(c.store,rid,owner['token']).call('finish',{})
        c.engine.event(rid,'score','result',{'value':'ready'})
        c.engine.tick(rid)
        run=c.store.get(rid)
        decision=next(t for t in run['tasks'].values() if t['origin'].get('flow_agent'))
        self.assertEqual(decision['status'],'decision')
        scope=c.tools.call('acquire_run',dict(run_id=rid,task_id=decision['id']))
        self.assertIsNone(scope['scope_task'])

    def test_real_cli_receives_evidence_and_finishes(self):
        self.edit('put_asset',path='method/SKILL.md',
                  content='Use scored results only.')
        self.edit('put_asset',path='method/routing/review.md',content='Use the scored result to select the next experiment.')
        self.edit('set_loop',handbook_path='method/SKILL.md')
        code='''import json,re,sys
from pathlib import Path
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.runtime.store import Store
c=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1])
assert c['flow_trigger']['event']=='completed'
assert c['flow_trigger']['instructions']=='Choose after scoring.'
assert 'platform_responsibilities' not in c and 'platform' not in c
assert 'Use scored results only.' in c['handbook']['text']
policy=c['skills'][0]['text']
assert c['route_receipts'] and c['arrangements']
assert set(c['timeline']) == {'objective','constraints'}
assert c['available_nodes']['work'] == 'Wait'
assert set(c['available_nodes']) == {'work'}
assert isinstance(c['available_plans'],list)
from loop_anything.interfaces.platform_tools import PlatformTools
catalog = PlatformTools(None).definitions()
assert set(c['tools']) == {t['name'] for t in catalog}
assert 'list --name TOOL' in c['tool_help']
assert set(k for k,v in c['tools'].items() if 'arguments' in v) == {
    'report_task','finish','edit_tasks'}
for t in catalog:
    desc = c['tools'][t['name']]
    assert desc['description'] and t['description'].startswith(desc['description'])
    if 'arguments' in desc:
        assert set(desc['arguments']) == set(t['inputSchema']['properties'])
        assert set(desc['required']) == set(t['inputSchema']['required']) - set(desc['bound'])
assert 'bound' not in c['tools']['start_run']
assert 'token' in c['tools']['control_run']['bound']
assert c['tools']['edit_tasks']['arguments']['inputs']['examples'][0]['objective'] == {'settings':'objective'}
assert c['settings']['hooks'][0]['id'] == 'hold-next'
assert c['settings']['hooks'][1]['id'] == c['hook_firings'][0]['hook'] == 'scored'
assert c['hook_firings'][0]['status'] == 'published'
assert c['tools']['report_task']['arguments']['envelope']['properties']['outputs']['required']==['decision']
r=c['source_records']['value']
assert r['revision']==1 and r['record']==c['flow_trigger']['records']['value']['record']
v=r['value']
t=RunTools(Store(sys.argv[1]),c['run_id'],c['token'])
print(json.dumps({'type':'thread.started','thread_id':'builtin-real-cli-session'}),flush=True)
t.call('report_task',{'task_id':c['task_id'],'event':'completed','report_id':'cli-result','envelope':{'outputs':{'decision':{'evidence':v,'policy':policy,'answer':'complete answer'*500}}}})
t.call('finish',{})
'''
        run=self.run_route({'kind':'agent','command':[sys.executable,'-c',code,self.c.store.filename],
                            'agent_cli':'codex','cwd':str(Path(__file__).resolve().parents[1])},skill_path='method/routing/review.md',
                           instructions='Choose after scoring.',
                           hooks=[dict(id='hold-next',action='pause',phase='before',frequency='always',target={'node':'work'}),
                                  dict(id='scored',action='signal',name='scored',phase='after',frequency='once',target={'node':'work'})])
        decisions=[e for e in run['executions'] if e['node']=='$flow_agent']
        self.assertEqual(len(decisions),1)
        events = [h for h in run['history'] if h['kind']=='route_fired']
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['detail']['status'],'fired')
        self.assertEqual(events[0]['detail']['batches'][0]['task_ids'],[decisions[0]['task_id']])
        decision=decisions[0]
        self.assertEqual(decision['status'],'completed',decision.get('error'))
        task=self.c.tools.call('read_task',{'run_id':run['id'],'task_id':decision['task_id']})
        self.assertEqual(task['flow_trigger']['instructions'],'Choose after scoring.')
        self.assertEqual(decision['outputs']['decision']['evidence'],'scored')
        self.assertEqual(decision['outputs']['decision']['policy'],'Use the scored result to select the next experiment.')
        self.assertEqual(decision['native_session']['id'],'builtin-real-cli-session')
