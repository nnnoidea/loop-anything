"""Shared monitor instances and durable waits for an exact server Agent session."""
import copy
import json
import math
import os
import time
from contextlib import contextmanager

from loop_anything.runtime.model import Invalid, Conflict, digest, contract
from loop_anything.runtime.store import uid
from loop_anything.runtime import events, observations, timelines


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS work_objects(kind TEXT NOT NULL,id TEXT NOT NULL,document TEXT NOT NULL,
            PRIMARY KEY(kind,id));
        CREATE TABLE IF NOT EXISTS monitor_samples(
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,monitor_id TEXT NOT NULL,call_id TEXT NOT NULL,
            document TEXT NOT NULL,UNIQUE(monitor_id,call_id));
    """)


def get(db, kind, ident):
    row=db.execute('SELECT document FROM work_objects WHERE kind=? AND id=?',(kind,ident)).fetchone()
    if row is None:raise Invalid('Unknown '+kind)
    return json.loads(row[0])


def put(db, kind, value):
    db.execute('INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
               (kind,value['id'],json.dumps(value,ensure_ascii=False)))


def rows(db, kind):
    return [json.loads(r[0]) for r in db.execute('SELECT document FROM work_objects WHERE kind=?',(kind,))]


@contextmanager
def transaction(store):
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.commit()


def session_auth(db, ident, token):
    session=get(db,'session',ident)
    if session['token']!=token:raise Conflict('Use your registered session token')
    return session


def public_session(value):
    result={k:v for k,v in value.items() if k not in ('token','implementation','process')}
    if value.get('process'):result['process']={k:value['process'].get(k) for k in ('pid','state','returncode')}
    if result.get('error'):result['error']=result['error'].replace(value['token'],'[REDACTED]')
    return result


def alive(pid):
    if not pid:return False
    try:os.kill(pid,0)
    except ProcessLookupError:return False
    except PermissionError:return True
    return True


def retry_session(session, confirmed_stopped=False, *, follow_up=False):
    retryable = ('failed','unknown','needs_input')
    if follow_up:
        retryable += ('idle','stopped','completed')
    if session.get('assignment') and session['state'] not in retryable:
        raise Conflict('当前工作没有等待重试或补充说明')
    if session['state']=='unknown' and not confirmed_stopped:
        raise Conflict('请先确认原 Agent 进程已停止')
    if alive(session.get('process_id')):raise Conflict('原 Agent 进程仍在运行')
    session.update(state='queued' if session.get('assignment') else 'idle',wake=None,error=None,process_id=None)


def register_session(store, a):
    from loop_anything.runtime.native_sessions import resume_config
    from loop_anything.runtime.implementations import validate_implementation
    config=copy.deepcopy(a['implementation'])
    validate_implementation(config)
    if config['kind']!='agent' or config.get('executor') or config.get('dispatch'):
        raise Invalid('Register the actual server Agent session')
    native=a['native_session']
    resume_config(config,native)
    if type(a['process_id']) is not int or a['process_id']<=0:
        raise Invalid('Supply a valid Agent process PID')
    ident='session-'+digest([native['provider'],native['id']])[:24]
    with transaction(store) as db:
        prior=next((r for r in rows(db,'session') if r['id']==ident),None)
        if prior:
            if prior['process_id']!=a['process_id']:
                raise Conflict('Session is already registered; use its token and resume/handoff tools')
            return {'session_id':ident,'session_token':prior['token']}
        value=dict(id=ident,token=uid('session-token'),native_session=native,implementation=config,
                   process_id=a['process_id'],state='active',created_at=time.time(),wake=None)
        put(db,'session',value)
    return {'session_id':ident,'session_token':value['token']}


def start_run(store, a):
    with transaction(store) as db:
        session=session_auth(db,a.get('session_id'),a.get('session_token')) if 'session_id' in a or 'session_token' in a else None
        fingerprint=digest({k:v for k,v in a.items() if k!='session_token'})
        prior=db.execute('SELECT run_id,fingerprint,receipt FROM run_requests WHERE id=?',(a['request_id'],)).fetchone()
        if prior:
            if prior[1]!=fingerprint:raise Conflict('Request ID already used')
            return json.loads(prior[2])
        timeline_id=a.get('timeline_id')
        source=a.get('continue_run_id')
        if timeline_id and not source:
            source=timelines.get(db,timeline_id).get('active_run_id')
        if source:
            old=store._load(db,source)
            if timeline_id and timeline_id!=old['timeline_id']:raise Invalid('Continuation must retain the original Timeline')
            timeline_id=old['timeline_id']
        if timeline_id:
            timeline=timelines.get(db,timeline_id)
            if timeline.get('active_run_id'):
                current=store._load(db,timeline['active_run_id'])
                if current['status'] not in ('completed','terminated') and source!=current['id']:
                    raise Conflict('This Timeline already has a Run; explicitly continue that Run after interruption')
        if a.get('goal_id'):
            get(db, 'goal', a['goal_id'])
        if a.get('agent_executor') not in (None, ''):
            import re
            agent_exec = a['agent_executor']
            if not isinstance(agent_exec, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', agent_exec):
                raise Invalid('executor must be an ID returned by executors(action=list)')
            has_exec_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executors'").fetchone()
            if not has_exec_table or not db.execute('SELECT 1 FROM executors WHERE id=? LIMIT 1', (agent_exec,)).fetchone():
                raise Invalid(f'Unknown executor: {agent_exec}; register a receiver on this platform first (see executors(action=list))')
        fields={k:a[k] for k in ('inputs','bindings','created_by','notification_route','notification_command','chat_context') if k in a}
        if 'config' in a:
            fields['run_config'] = a['config']
        if 'agent_executor' in a:
            fields['agent_executor'] = a['agent_executor']
        run=store.create(a['key'],a['title'],authorization=a.get('constraints',''),timeline_id=timeline_id,
                         continue_run_id=source,_db=db,**fields)
        if not timeline_id and a.get('objective'):
            value=timelines.get(db,run['timeline_id'])
            timelines.update(db,value['id'],value['revision'],{'objective':a['objective']})
            timelines.project(run,timelines.get(db,value['id']))
        if not timeline_id and a.get('tags'):
            timelines.set_tags(db,run['timeline_id'],a['tags'])
        current_timeline=timelines.get(db,run['timeline_id'])
        current_timeline['active_run_id']=run['id'];timelines.save(db,current_timeline)
        timelines.project(run,current_timeline)
        if a.get('goal_id'):
            from loop_anything.runtime import work_goals
            work_goals.link_timeline(db, a['goal_id'], run['timeline_id'])
        if session:run['starter_session_id']=session['id']
        result=dict(run_id=run['id'],timeline_id=run['timeline_id'],request_id=a['request_id'],status='started')
        if not run['tasks']:
            result['next']='Read the Timeline and Loop handbook. Arrange the first business tasks if work should begin.'
        # A commandless entry is actual business work performed by the starting Agent.
        seed = run['tasks'].get(run['loop_definition'].get('seed',{}).get('id'))
        if seed and seed['status'] == 'planned':
            from loop_anything.runtime.implementations import selected
            impl = selected(run,seed)[1] or {}
            if impl.get('kind') == 'agent' and not any(impl.get(k) for k in ('command','dispatch','executor')):
                from loop_anything.interfaces.agent_tasks import acquire_in_run
                owner=acquire_in_run(run,'interactive',task_id=seed['id'])
                result.update(entry_task_id=seed['id'],token=owner['token'])
        store._save(db,run)
        db.execute('INSERT INTO run_requests VALUES (?,?,?,?)',(a['request_id'],run['id'],fingerprint,json.dumps(result)))
        return result


def format_http_host(host, port):
    rendered = '127.0.0.1' if host in ('0.0.0.0', 'localhost', '::') else host
    if ':' in rendered and not rendered.startswith('['):
        rendered = f'[{rendered}]'
    return f'http://{rendered}:{port}'


def is_local_host(hostname):
    if not hostname:
        return True
    h = hostname.strip().lower().rstrip('.')
    if h == 'localhost':
        return True
    import ipaddress
    try:
        ip = ipaddress.ip_address(h)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def normalize_http_base(url):
    if not isinstance(url, str):
        return ''
    raw = url.strip().rstrip('/')
    if not raw or any(ord(c) <= 32 or ord(c) == 127 for c in raw):
        return ''
    from urllib.parse import urlsplit
    try:
        p = urlsplit(raw)
        _ = p.port
    except ValueError:
        return ''
    if p.scheme not in ('http', 'https') or not p.hostname or p.username is not None or p.password is not None or p.query or p.fragment:
        return ''
    return raw


def preferred_http_base(*candidates, shareable_only=False):
    from urllib.parse import urlsplit
    fallback = ''
    for cand in candidates:
        base = normalize_http_base(cand)
        if not base:
            continue
        if not is_local_host(urlsplit(base).hostname):
            return base
        if not fallback:
            fallback = base
    return '' if shareable_only else fallback


def validate_host_header(raw, scheme='http'):
    if not isinstance(raw, str):
        return ''
    host = raw.strip()
    if not host or any(ord(c) <= 32 or ord(c) == 127 for c in host) or '/' in host or '@' in host:
        return ''
    proto = 'https' if scheme == 'https' else 'http'
    candidate = f'{proto}://{host}'
    from urllib.parse import urlsplit
    try:
        p = urlsplit(candidate)
        _ = p.port
    except ValueError:
        return ''
    if not p.hostname or p.path or p.query or p.fragment or p.username is not None or p.password is not None:
        return ''
    return candidate


def attach_run_urls(store, result, base_url):
    base = normalize_http_base(base_url)
    tid = result.get('timeline_id') if isinstance(result, dict) else None
    if not result.get('ok') or not isinstance(tid, str) or not tid or not base:
        return result
    from urllib.parse import quote
    result['web_url'] = f"{base}/#work/timelines/{quote(tid, safe='')}"
    if isinstance(result.get('run_id'), str) and result['run_id']:
        result['run_url'] = f"{base}/#run/{quote(result['run_id'], safe='')}"
    tags = []
    try:
        with store.connection() as db:
            tags = timelines.get(db, tid).get('tags') or []
    except Invalid:
        tags = []
    if isinstance(tags, list) and tags and isinstance(tags[0], str) and tags[0].strip():
        result['compare_url'] = f"{base}/#work/compare?tag={quote(tags[0].strip(), safe='')}"
    return result


def validate_script(script):
    if not isinstance(script,dict) or set(script)-{'command','cwd','timeout','description','parameter_schema','metrics','display'}:
        raise Invalid('Monitor script accepts command, cwd, timeout, description, parameter_schema, metrics and display')
    if 'display' in script and script['display'] not in ('stat', 'table', 'bars', 'trend'):
        raise Invalid('Monitor display must be stat, table, bars or trend')
    metrics=script.get('metrics',[])
    if not isinstance(metrics,list):raise Invalid('metrics must be an array')
    keys=set()
    for metric in metrics:
        if not isinstance(metric,dict) or set(metric)-{'key','label','unit'} or not isinstance(metric.get('key'),str) or not metric['key']:
            raise Invalid('Metric needs key and optional label/unit')
        if metric['key'] in keys or any(not isinstance(metric.get(k,''),str) for k in ('label','unit')):raise Invalid('Invalid or duplicate metric')
        keys.add(metric['key'])
    from loop_anything.runtime.implementations import validate_implementation
    validate_implementation(dict(kind='command',**{k:v for k,v in script.items() if k in ('command','cwd','timeout','parameter_schema')}))


def register_monitor(store,a):
    validate_script(a['script'])
    with transaction(store) as db:
        old=next((r for r in rows(db,'monitor_script') if r['id']==a['script_id']),None)
        revision=old['revision'] if old else 0
        value=dict(id=a['script_id'],revision=revision+1,script=a['script'])
        put(db,'monitor_script',value)
        return value


def start_monitor(store,a):
    interval=a['interval']
    if type(interval) not in (int,float) or not math.isfinite(interval) or interval<=0:raise Invalid('Positive finite interval required')
    if bool(a.get('script_id'))==bool(a.get('script')):raise Invalid('Use registered script_id or inline script')
    if a.get('script'):validate_script(a['script'])
    with transaction(store) as db:
        script=get(db,'monitor_script',a['script_id']) if a.get('script_id') else {'script':a['script']}
        if a.get('run_id'):store._load(db,a['run_id'])
        if script['script'].get('parameter_schema'):contract(a.get('parameters',{}),script['script']['parameter_schema'],'parameters')
        ident='monitor-'+digest(a['request_id'])[:24]
        fingerprint=digest(a)
        prior=next((r for r in rows(db,'monitor') if r['id']==ident),None)
        if prior:
            if prior['fingerprint']!=fingerprint:raise Conflict('Monitor request already used')
            return prior
        value=dict(id=ident,fingerprint=fingerprint,script=script,parameters=a.get('parameters',{}),
                   run_id=a.get('run_id'),interval=interval,status='running',next_at=time.time(),
                   show_on_dashboard=a.get('show_on_dashboard',False),
                   sample=None,error=None,call_id=None,created_at=time.time())
        put(db,'monitor',value)
        return value


def result_columns(condition, alias, field):
    """Return the result names read by this condition, or None for the entire mapping."""
    names=set()
    for expr in expression_paths(condition):
        if not expr or expr == [alias] or expr == [alias,field]:
            return None
        if expr[:2] == [alias,field]:
            names.add(expr[2])
    return names


def expression_paths(expr):
    if isinstance(expr,dict):
        if 'path' in expr:
            path=expr['path']
            yield path.split('.') if isinstance(path,str) and path else list(path)
        for arg in expr.get('args',[]):
            yield from expression_paths(arg)


def retain_wait_sources(db,run,timeline):
    """Keep only deleted observations still needed by registered waits, in the deletion transaction."""
    for row in db.execute("SELECT document FROM work_objects WHERE kind='wait' AND json_extract(document,'$.state')='waiting'").fetchall():
        wait=json.loads(row[0])
        changed=False
        for alias,source in wait['sources'].items():
            kind=source['kind']
            if kind=='task' and source['id']==run['id']:
                task=run['tasks'].get(source.get('task_id'))
                if not task:continue
                state={'status':task['status'],'revision':task['revision']}
                field='outputs'
                records=timelines.output_records(run,task)
            elif kind=='run':
                old=wait.get('retained_sources',{}).get(alias)
                if source['id']!=run['id']:
                    if timeline['active_run_id']!=run['id']:continue
                    if old:
                        if old['timeline_id']!=timeline['id']:continue
                    elif not db.execute("SELECT 1 FROM runs WHERE id=? AND json_extract(document,'$.timeline_id')=?",
                                        (source['id'],timeline['id'])).fetchone():continue
                if old and timeline['active_run_id']!=run['id']:continue
                state={'id':run['id'],'timeline_id':timeline['id'],'status':run['status'],'revision':run['revision']}
                field='records'
                records={key:versions[-1] for key,versions in run['records'].items() if versions}
            else:
                continue
            needed=result_columns(wait['condition'],alias,field)
            refs={key:[r['id'],r['revision']] for key,r in records.items() if needed is None or key in needed}
            wait.setdefault('retained_sources',{})[alias]={'timeline_id':timeline['id'],'state':state,'refs':refs}
            changed=True
        if changed:put(db,'wait',wait)


def observe(store, source):
    with store.connection() as db:
        db.execute('BEGIN')
        return observe_in_db(store,db,source)


def schedule_directory(store):
    from loop_anything.runtime.local_tasks import registry_directory
    return registry_directory(store.filename,local=getattr(store,'space','local')=='local')


def observe_in_db(store,db,source,retained=None,registry=None):
    kind=source['kind']
    if retained:
        ident=timelines.get(db,retained['timeline_id'])['active_run_id'] if kind=='run' else None
        if not ident:
            field='records' if kind=='run' else 'outputs'
            values={}
            for key,(rid,revision) in retained['refs'].items():
                row=db.execute('SELECT document FROM work_results WHERE timeline_id=? AND id=? AND revision=?',
                               (retained['timeline_id'],rid,revision)).fetchone()
                values[key]=json.loads(row[0])['value']
            return dict(retained['state'],**{field:values})
        source=dict(source,id=ident)
    if kind=='need':
        from loop_anything.runtime.work_goals import observe as observe_need
        return observe_need(db,source['id'])
    if kind=='schedule':
        from loop_anything.runtime.local_tasks import TaskRegistry
        state=TaskRegistry(registry or schedule_directory(store)).show(source['id'])['runtime']
        return dict(status=state['status'],terminal=state['status'] in ('completed','failed','expired','stopped'),
                    last_result=state.get('last_result'),error=state.get('error') or state.get('notice'))
    if kind=='monitor':
        value=get(db,'monitor',source['id'])
        sample=value.get('sample')
        if not sample and value['status']=='running' and not value.get('error'):
            return None  # The first sample is still pending.
        if not sample or value.get('error'):raise Invalid(value.get('error') or 'No monitor sample yet')
        if (value['status']!='completed' or 'max_age' in source) and time.time()-sample['at']>source.get('max_age',value['interval']*2+value['script']['script'].get('timeout',60)):
            raise Invalid('Monitor sample is stale')
        return dict(sample,status=value['status'])
    run=store._load(db,source['id'])
    if kind=='run':
        current_id=timelines.current_run_id(db,run)
        if run['id']!=current_id:run=store._load(db,current_id)
        return {'id':run['id'],'timeline_id':run['timeline_id'],'status':run['status'],'revision':run['revision'],
                'records':{k:v[-1]['value'] for k,v in run['records'].items() if v}}
    if kind=='task':
        task=run['tasks'].get(source.get('task_id'))
        if task is None:raise Invalid('Unknown observed Task')
        return dict(status=task['status'],revision=task['revision'],
                    outputs={port:record['value'] for port,record in timelines.output_records(run,task).items()})
    raise Invalid('Wait source must be run, task, monitor or schedule')


def register_wait(store,a):
    from loop_anything.runtime.checks import validate_expression
    if not a['sources']:raise Invalid('Wait needs sources')
    validate_expression(a['condition'])
    for alias,source in a['sources'].items():
        if not isinstance(source,dict) or set(source)-{'kind','id','task_id','max_age'} or source.get('kind') not in ('run','task','monitor','schedule','need') or not source.get('id'):
            raise Invalid('Invalid wait source')
        if 'max_age' in source and (type(source['max_age']) not in (int,float) or source['max_age']<=0 or not math.isfinite(source['max_age'])):raise Invalid('Invalid max_age')
    with transaction(store) as db:
        session=session_auth(db,a['session_id'],a['session_token'])
        if session['state']=='stopped':raise Conflict('规划已停止，请先续接原会话')
        timelines.get(db,a['timeline_id'])
        ident='wait-'+digest([session['id'],a['key']])[:24]
        fingerprint=digest({k:v for k,v in a.items() if k!='session_token'})
        prior=next((r for r in rows(db,'wait') if r['id']==ident),None)
        if prior:
            if prior['fingerprint']!=fingerprint:raise Conflict('Wait key already used; cancel it before registering a new key')
            return prior
        for source in a['sources'].values():
            if source['kind']=='need' and not get(db,'need',source['id']).get('target'):
                raise Invalid('只有关联产物的需求可以登记等待')
        value=dict(id=ident,session_id=session['id'],timeline_id=a['timeline_id'],sources=a['sources'],
                   condition=a['condition'],message=a.get('message',''),fingerprint=fingerprint,
                   state='waiting',created_at=time.time(),next_at=0,error=None)
        if any(source['kind']=='schedule' for source in value['sources'].values()):
            value['schedule_directory']=session.get('assignment',{}).get('schedule_directory') or schedule_directory(store)
        put(db,'wait',value)
        description='已登记等待' + (' · '+a['message'] if a.get('message') else '')
        timelines.append(db,a['timeline_id'],ident,description,'action',[{'wait_id':ident}],actor='platform')
        return value


def poll_wait(store, ident):
    from loop_anything.runtime.checks import evaluate
    with transaction(store) as db:
        current=get(db,'wait',ident)
        if current['state']!='waiting':return current
        deadlines=[]
        for source in current['sources'].values():
            if source['kind']=='schedule':
                deadlines.append(time.time()+2)
            if source['kind']!='monitor':continue
            try:monitor=get(db,'monitor',source['id'])
            except Invalid:continue
            if monitor.get('sample') and (monitor['status']!='completed' or 'max_age' in source):
                expiry=monitor['sample']['at']+source.get('max_age',2*monitor['interval']+monitor['script']['script'].get('timeout',60))
                if expiry>time.time():deadlines.append(expiry)
        try:
            evidence={alias:observe_in_db(store,db,source,current.get('retained_sources',{}).get(alias),current.get('schedule_directory'))
                      for alias,source in current['sources'].items()}
            result=all(source is not None for source in evidence.values()) and evaluate(current['condition'],evidence)
            if type(result) is not bool:raise Invalid('Wait condition must return boolean')
            error=None
        except (Invalid,KeyError,IndexError,TypeError,ValueError) as exc:
            result=False;error=str(exc);evidence={}
        current.update(error=error,next_at=min(deadlines,default=None))
        if result:
            current.pop('retained_sources',None)
            current.update(state='ready',evidence=evidence,triggered_at=time.time())
            description='等待条件已满足' + (' · '+current['message'] if current.get('message') else '')
            timelines.append(db,current['timeline_id'],ident+':ready',description,'action',
                             [{'wait_id':ident,'evidence':evidence}],actor='platform')
        put(db,'wait',current)
        return current


class WorkRuntime:
    def __init__(self,engine):
        self.engine=engine;self.store=engine.store
        with transaction(self.store) as db:
            from loop_anything.runtime import goal_notices
            goal_notices.recover(db)
            observations.recover(db,self.store)
            for value in rows(db,'monitor'):
                if value.get('call_id'):
                    value.update(call_id=None,error=None)
                    put(db,'monitor',value)
            for value in rows(db,'companion'):
                if value.get('syncing'):
                    value['syncing']=False
                    put(db,'companion',value)
            for value in rows(db,'session'):
                if value.get('wake'):
                    value['state']='unknown'
                    value['error']='Service interrupted; inspect the recorded process before confirming stopped'
                    put(db,'session',value)

    def tick(self):
        with self.store.connection() as db:
            monitors=rows(db,'monitor');waits=rows(db,'wait')
            sessions=db.execute("""SELECT id,json_extract(document,'$.state') AS state FROM work_objects
                WHERE kind='session' AND json_extract(document,'$.state') IN ('active','idle','queued')""").fetchall()
        for item in monitors:
            if item['status']=='running' and not item.get('call_id') and item['next_at']<=time.time():
                with transaction(self.store) as db:
                    current=get(db,'monitor',item['id'])
                    if current['status']!='running' or current.get('call_id'):continue
                    current['call_id']=uid('monitor-call');put(db,'monitor',current)
                self.engine.futures.add(self.engine.pool.submit(self.monitor,current))
        for item in waits:
            if item['state']=='waiting':
                poll_wait(self.store,item['id'])
        from loop_anything.runtime import goal_notices
        goal_notices.dispatch(self.engine)
        observations.release_receipts(self.engine)
        for job in observations.collect(self.store):
            self.engine.futures.add(self.engine.pool.submit(observations.execute,self.engine,job))
        for session in sessions:
            self.wake(session['id'],queued=session['state']=='queued')
        from loop_anything.runtime import companion_watch
        companion_watch.tick(self.engine)

    def monitor(self,value):
        from loop_anything.runtime.host_runtime import run_command,CommandNotStopped
        from loop_anything.runtime.process_session import ProcessSession
        ident=value['id'];call_id=value['call_id'];script=value['script']['script']
        def changed(doc):
            with transaction(self.store) as db:
                current=get(db,'monitor',ident)
                if current.get('call_id')==call_id:current['process']=doc;put(db,'monitor',current)
        session=ProcessSession(call_id,script,changed)
        try:
            result=run_command(script['command'],json.dumps({'monitor_id':ident,'run_id':value['run_id'],'parameters':value['parameters']}),
                               script.get('timeout',60),script.get('cwd'),self.engine.stopping,session)
            if result.returncode:raise Invalid('Monitor failed: '+result.stderr[-2000:])
            data=json.loads(result.stdout)
            if not isinstance(data,dict):raise Invalid('Monitor must return a JSON object')
            error=None
        except Exception as exc:
            data=None;error=str(exc)
        with transaction(self.store) as db:
            current=get(db,'monitor',ident)
            if current.get('call_id')!=call_id:return
            from loop_anything.runtime.monitoring import record_sample
            record_sample(db,ident,call_id,data,error)
            current.update(call_id=None,error=error,next_at=time.time()+current['interval'])
            if data is not None:
                current['sample']={'at':time.time(),'data':data,'call_id':call_id}
                if data.get('done') is True:current['status']='completed'
            put(db,'monitor',current)


    def wake(self,ident,queued=False):
        with self.store.connection() as db:
            waits=[v for v in rows(db,'wait') if v['session_id']==ident and v['state']=='ready']
        if not waits and not queued:return
        with transaction(self.store) as db:
            session=get(db,'session',ident)
            if session['state'] not in ('queued','idle','active') or session.get('wake') or alive(session.get('process_id')):return
            if not waits and session['state']!='queued':return
            from loop_anything.runtime.native_sessions import active_native
            native=session['native_session']
            if native and active_native(db,native['provider'],native['id'],self.store):return
            queued=session['state']=='queued'
            call=uid('wake')
            session.update(state='running',wake=call)
            put(db,'session',session)
        self.engine.futures.add(self.engine.pool.submit(self.resume,session,waits,queued))

    def resume(self,session,waits,queued=False):
        from loop_anything.runtime.native_sessions import resume_config
        from loop_anything.runtime.process_session import ProcessSession
        from loop_anything.runtime.host_runtime import run_command,CommandNotStopped
        from loop_anything.paths import platform_skill_directory
        ident=session['id'];call=session['wake']
        assignment=session.get('assignment')
        with transaction(self.store) as db:
            current = get(db, 'session', ident)
            if current.get('wake') != call:
                return
            current_waits=[v for v in rows(db,'wait') if v['session_id']==ident]
            ready_ids={w['id'] for w in waits}
            waits=[w for w in current_waits if w['id'] in ready_ids and w['state']=='ready']
            if not waits and not (assignment and queued):
                current.update(state='idle',wake=None)
                put(db,'session',current)
                return
            pending_waits=[w for w in current_waits if w['state']=='waiting' or
                           (w['state']=='ready' and w['id'] not in ready_ids)]
            saved_steps = []
            if assignment and assignment['kind'] == 'plan' and (session.get('native_session') or session.get('reply') or waits):
                from loop_anything.runtime.web_assignments import plan_progress
                _, saved_steps, _ = plan_progress(db, assignment['timeline_id'])
        def changed(doc):
            with transaction(self.store) as db:
                current=get(db,'session',ident)
                if current.get('wake')==call:
                    current['process']=doc
                    if doc.get('pid'):current['process_id']=doc['pid']
                    if assignment and doc.get('native_session'):
                        current['native_session']=doc['native_session']
                    put(db,'session',current)
        context = {'waits': [{k: w[k] for k in ('id', 'timeline_id', 'message', 'sources', 'condition', 'evidence') if k in w}
                             for w in waits],
                   'workspace_id': self.engine.communication.settings()['instance_id'], 'session_id': ident,
                   'session_token': session['token'], 'platform_url': getattr(self.engine, 'platform_url', None),
                   'platform_client': str(platform_skill_directory() / 'scripts/call.py')}
        unknown=False
        try:
            if assignment:
                from loop_anything.runtime import web_assignments
                from pathlib import Path
                if assignment['kind']=='plan':
                    if saved_steps:
                        context['saved_steps'] = saved_steps
                    context['schedule_directory']=assignment.get('schedule_directory') or schedule_directory(self.store)
                    if session.get('reply'):
                        context['pending_waits']=pending_waits
                config,prompt=web_assignments.launch(self.store,session,context)
                directory=Path(self.store.filename).resolve().parent/'agent-work'/ident
                directory.mkdir(parents=True,exist_ok=True)
                config['cwd']=str(directory)
            else:
                prompt = ('等待条件已满足。根据 waits 中的条件和证据继续原会话，先核对关联 Timeline 的目标、限制与已有工作。'
                          '目标或限制有变化时向用户汇报，再按其决定调整。处理后用 manage_wait(action=acknowledge) 确认。\n'
                          + json.dumps(context, ensure_ascii=False))
                config=resume_config(session['implementation'],session['native_session'])
                config['native_session']=session['native_session']
            process=ProcessSession(call,config,changed,secrets=(session.get('token'),))
            result=run_command(config['command'],prompt,config.get('timeout'),config.get('cwd'),self.engine.stopping,process,context=context)
            error=None if result.returncode==0 else ('Agent exited: '+str(result.returncode)+' '+result.stderr[-500:]).strip()
        except Exception as exc:
            error=str(exc);unknown=isinstance(exc,CommandNotStopped)
        with transaction(self.store) as db:
            current=get(db,'session',ident)
            if current.get('wake')!=call:return
            current.update(state='unknown' if unknown else 'failed' if error else 'idle',
                           wake=call if unknown else None,error=error)
            if not unknown:current['process_id']=None
            if assignment and not error:
                current['state'],current['error']=web_assignments.finished(db,current)
            # Require an explicit retry for unacknowledged work after a successful but incomplete turn.
            if not error and any(get(db,'wait',w['id'])['state']=='ready' for w in waits):
                current.update(state='failed',error='Wake finished without acknowledging its waits; inspect before retry')
            if assignment and current['state'] not in ('failed','unknown'):
                current.pop('reply',None)
                current.pop('reply_sequence',None)
                current.pop('reply_after_stop',None)
            put(db,'session',current)
