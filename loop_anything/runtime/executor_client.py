"""Headless receiver driven by the same local scheduler as personal tasks."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import threading
import time
import uuid

from loop_anything.runtime.host_runtime import run_command, CommandNotStopped
from loop_anything.runtime.process_session import ProcessSession
from loop_anything.runtime.team_transport import core
from loop_anything.runtime.tool_client import module


RECEIVER_REVISION = 2
ACCEPTABLE_KINDS = {'agent', 'command', 'external'}


def http_post(url, path, payload):
    return module('call').fetch(url.rstrip('/') + path, json.dumps(payload).encode())


class Receiver:
    def __init__(self, config, root):
        self.config=config;self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True)
        identity=self.root/'receiver.json'
        if not identity.exists():core.atomic_json(identity,{'id':'executor-'+uuid.uuid4().hex})
        self.ident=json.loads(identity.read_text())['id'];self.owner=uuid.uuid4().hex
        self.url=config['server'];self.nas=module('platform_transport').endpoint(self.url)[0] if self.url.startswith('nas:') else None
        self.capacity=config.get('capacity',1)
        if type(self.capacity) is not int or not 1<=self.capacity<=8:raise ValueError('receiver capacity must be 1–8')
        self.accept_kinds=None
        if 'accept_kinds' in config and config['accept_kinds'] is not None:
            kinds=config['accept_kinds']
            if not isinstance(kinds,list) or not kinds or any(not isinstance(k,str) or k not in ACCEPTABLE_KINDS for k in kinds):
                raise ValueError('receiver accept_kinds must be a nonempty list of agent, command or external')
            self.accept_kinds=list(dict.fromkeys(kinds))
        self.pool=ThreadPoolExecutor(max_workers=self.capacity)
        self.lock=threading.RLock();self.jobs={};self.last_heartbeat=0
        self.upgrade_required=False;self.min_receiver_revision=None
        self.closed=False

    def metadata(self):
        meta={'id':self.ident,'owner':self.owner,'name':self.config.get('name') or self.ident,
              'machine':socket.gethostname(),'capacity':self.capacity,'heartbeat':time.time(),
              'receiver_revision':RECEIVER_REVISION}
        if self.accept_kinds is not None:
            meta['accept_kinds']=list(self.accept_kinds)
        return meta

    def file(self, ident):return self.root/'receipts'/(core.address(ident)+'.json')

    def save(self, job):
        # This is local state, not a network envelope; a near-limit request still needs room for its receipt.
        core.atomic_json(self.file(job['packet']['id']),{'packet':job['packet'],'update':job['update']})

    def read_receipt(self, path):
        value=json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value,dict) or 'transport' in value:raise ValueError('Unsupported local execution receipt')
        return value

    def deliver(self, job):
        ident=job['packet']['id']
        with self.lock:
            content=copy.deepcopy({k:v for k,v in job['update'].items() if k!='sequence'})
            folder=self.nas/'executors'/self.ident if self.nas else None
            if content==job.get('delivered') and (not folder or (folder/'reports'/(ident+'.json')).exists()):
                return (folder/'acks'/(ident+'.json')).exists() if folder else job.get('accepted',False)
            job['update']['sequence']+=1
            self.save(job)
            payload={'token':job['packet']['token'],'update':copy.deepcopy(job['update'])}
        if self.nas:
            core.Nas({'path':str(folder)}).put('reports/'+ident+'.json',payload)
            job['delivered']=content
            return (folder/'acks'/(ident+'.json')).exists()
        answer=http_post(self.url,'/api/executors/report',{'id':ident,**payload})
        if not answer.get('ok'):raise ValueError(str(answer))
        job['delivered']=content;job['accepted']=answer.get('terminal',False)
        return job['accepted']

    def controls(self, job, controls):
        for control in controls:
            if control['id']<=job['update']['control_cursor']:continue
            if control.get('reason'):
                job['reason']=control['reason']
                if not job.get('session'):job['stop'].set()
            session=job.get('session')
            if control.get('data'):
                if not session:continue
                session.inputs.put_nowait(control['data'].encode())
            if control.get('cols') and session and session.master is not None:
                from loop_anything.runtime.terminal import resize
                resize(session.master,control['cols'],control['rows'])
                if session.screen:session.screen.resize(lines=control['rows'],columns=control['cols'])
            job['update']['control_cursor']=control['id']

    def tick(self):
        if self.closed:return
        if self.nas:
            folder=self.nas/'executors'/self.ident
            if time.time()-self.last_heartbeat>=5:
                core.atomic_json(folder/'worker.json',self.metadata());self.last_heartbeat=time.time()
            packets=[core.read_message(p) for p in sorted((folder/'inbox').glob('*.json'))]
            controls={p.stem:core.read_message(p) for p in (folder/'controls').glob('*.json')}
        else:
            response=http_post(self.url,'/api/executors/poll',{'worker':self.metadata()})
            if not response.get('ok'):raise ValueError(str(response))
            self.upgrade_required=bool(response.get('upgrade_required'))
            self.min_receiver_revision=response.get('min_receiver_revision')
            packets=response['jobs'];controls=response['controls']
        for packet in packets:
            ident=core.address(packet['id'])
            if packet['executor']!=self.ident:continue
            if ident in self.jobs:continue
            receipt=self.file(ident)
            if receipt.exists():
                previous=self.read_receipt(receipt)
                if previous.get('acknowledged'):continue
                if previous['packet']!=packet:raise ValueError('Execution ID content changed')
                update=previous['update']
                if update['state'] not in ('completed','failed','unknown'):
                    update.update(state='unknown',error='Previous receiver ended; verify its process. Recorded executions are never automatically restarted.')
                self.jobs[ident]={'packet':packet,'update':update,'stop':threading.Event(),'future':None,'reason':None}
            elif sum(bool(j.get('future') and not j['future'].done()) for j in self.jobs.values())<self.capacity:
                job={'packet':packet,'update':{'state':'starting','sequence':0,'events':[],'control_cursor':0},
                     'stop':threading.Event(),'future':None,'reason':None}
                # Publish acceptance durably before launching. A lost reply cannot cause another spawn.
                self.save(job);self.jobs[ident]=job
                self.controls(job,controls.get(ident,[]))
                job['future']=self.pool.submit(self.execute,job)
        for ident,job in list(self.jobs.items()):
            self.controls(job,controls.get(ident,[]))
            accepted=self.deliver(job)
            if accepted and job['update']['state'] in ('completed','failed','unknown') and (not job.get('future') or job['future'].done()):
                core.atomic_json(self.file(ident),{'acknowledged':True,'id':ident,'state':job['update']['state'],
                    'native_session':job['update'].get('session',{}).get('native_session')})
                if self.nas:
                    files=core.Nas({'path':str(self.nas/'executors'/self.ident)})
                    files.delete('reports/'+ident+'.json');files.delete('controls/'+ident+'.json')
                self.jobs.pop(ident,None)

    def execute(self, job):
        try:
            spec=copy.deepcopy(job['packet']['payload'])
            team=spec.pop('team_root',None)
            resource_root=None
            platform_skill_root=None
            if spec.get('resources'):
                from loop_anything.runtime.executor_resources import materialize
                bundle=spec.pop('resources')
                if isinstance(bundle,dict) and bundle.get('platform_skill'):
                    with self.lock:platform_skill_root=materialize(bundle['platform_skill'],self.root/'platform_skills')
                if isinstance(bundle,dict) and 'files' in bundle and 'digest' in bundle:
                    with self.lock:resource_root=materialize(bundle,self.root/'resources')
                    spec['cwd']=module('platform_transport').mount_path(spec.get('cwd'),bundle['roots'],str(resource_root))
                    if bundle.get('workdir'):
                        from loop_anything.packaging.packages import member_path
                        directory = resource_root.resolve() / member_path(bundle['workdir'])
                        if directory.resolve() != directory:
                            raise ValueError('Invalid cached working directory')
                        directory.mkdir(parents=True,exist_ok=True)
                        spec['cwd']=str(directory)
                    paths = {str(Path(root) / f['path']):str(resource_root / f['path'])
                             for root in bundle['roots'] for f in bundle['files']}
                    spec['command'] = [paths.get(arg,arg) for arg in spec['command']]
            if team and self.nas:
                spec['cwd']=module('platform_transport').mount_path(spec.get('cwd'),[team],str(self.nas))
            if team:
                spec['command']=[arg.replace('{{team_root}}',str(self.nas or team)) for arg in spec['command']]
            context=None
            if 'prompt_context' in spec:
                from loop_anything.runtime.agent_prompt import receiver_context
                context=receiver_context(spec['prompt_context'],team,str(self.nas) if self.nas else None,resource_root,
                                         server_url=None if self.nas else self.url,
                                         platform_skill_root=platform_skill_root)
                encoded=json.dumps(context,ensure_ascii=False,indent=spec.get('prompt_indent'))
                template=spec.get('prompt_template')
                spec['prompt']=encoded if template is None else template.replace('{{context}}',encoded)
            if job['stop'].is_set() or job['reason']:
                job['update'].update(state='completed',execution_state='not_started',result={'returncode':0,'stdout':'','stderr':''})
                return
            if spec['kind']=='agent' or spec.get('terminal'):
                def changed(doc):
                    with self.lock:
                        job['update']['session']=doc
                        if doc['state']=='running':job['update']['state']='running'
                def output(stream,text):
                    with self.lock:
                        events=job['update']['events'];number=job.get('event_id',0)+1;job['event_id']=number
                        events.append({'id':number,'stream':stream,'text':text[-8192:]});del events[:-64]
                job_secrets=tuple(v for v in ((context or {}).get('token'), (context or {}).get('session_token')) if isinstance(v,str) and v)
                session=ProcessSession(job['packet']['id'],spec,changed,output,secrets=job_secrets)
                session.native_id=spec.get('native_id') or session.native_id
                session.check=lambda:job['reason']
                job['session']=session
            else:session=None
            if job['stop'].is_set() or job['reason']:
                job['update'].update(state='completed',execution_state='not_started',result={'returncode':0,'stdout':'','stderr':''})
                return
            with self.lock:job['update']['state']='running'
            result=run_command(spec['command'],spec['prompt'],spec.get('timeout'),spec.get('cwd'),job['stop'],session,context=context)
            with self.lock:
                job['update'].update(state='completed',execution_state='completed',
                    result={'returncode':result.returncode,'stdout':result.stdout,'stderr':result.stderr})
                self.save(job)
        except Exception as exc:
            with self.lock:
                job['update'].update(state='unknown' if isinstance(exc,CommandNotStopped) else 'failed',error=str(exc))
        finally:
            with self.lock:self.save(job)

    def close(self):
        if self.closed:return
        self.closed=True
        for job in self.jobs.values():job['stop'].set()
        self.pool.shutdown(wait=True)
        for job in list(self.jobs.values()):
            try:self.deliver(job)
            except (OSError,ValueError):pass  # Durable receipts are reconciled on an explicit next start.
        if self.nas:core.atomic_json(self.nas/'executors'/self.ident/'worker.json',dict(self.metadata(),heartbeat=0))
