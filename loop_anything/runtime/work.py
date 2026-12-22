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
    if a.get('chat_context'):
        from loop_anything.runtime.communication_conversations import remember_owner_session
        remember_owner_session(store, a['chat_context'], owner=str(a.get('created_by') or '').strip())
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
        owner = str(a.get('created_by') or '').strip()
        if a.get('chat_context'):
            from loop_anything.runtime.communication_conversations import remember_owner_session
            remember_owner_session(store, a['chat_context'], owner=owner, _db=db)
        fields={k:a[k] for k in ('inputs','bindings','created_by','notification_route','notification_command','chat_context') if k in a}
        if 'config' in a:
            fields['run_config'] = a['config']
        if 'agent_executor' in a:
            fields['agent_executor'] = a['agent_executor']
        run=store.create(a['key'],a['title'],authorization=a.get('constraints',''),timeline_id=timeline_id,
                         continue_run_id=source,_db=db,**fields)
        if 'pre_burn_gate' in a and a['pre_burn_gate'] is not None:
            run['settings']['pre_burn_gate'] = copy.deepcopy(a['pre_burn_gate'])
        if not timeline_id and a.get('objective'):
            value=timelines.get(db,run['timeline_id'])
            timelines.update(db,value['id'],value['revision'],{'objective':a['objective']})
            timelines.project(run,timelines.get(db,value['id']))
        if not timeline_id and a.get('tags'):
            timelines.set_tags(db,run['timeline_id'],a['tags'])
        current_timeline=timelines.get(db,run['timeline_id'])
        current_timeline['active_run_id']=run['id']
        if owner and not current_timeline.get('owner'):
            current_timeline['owner'] = owner
        from loop_anything.runtime.notifications import normalize_topic_subscription
        explicit_sub = a.get('subscription') if isinstance(a.get('subscription'), dict) else None
        if explicit_sub is not None or not isinstance(current_timeline.get('subscription'), dict) or a.get('chat_context') or a.get('notification_route'):
            seed_sub = dict(explicit_sub or {})
            if a.get('notification_route') and 'route' not in seed_sub:
                seed_sub['route'] = a['notification_route']
            sub = normalize_topic_subscription(
                store,
                seed_sub if seed_sub else None,
                owner=current_timeline.get('owner') or owner,
                chat_context=a.get('chat_context') if not a.get('notification_route') else None,
                _db=db,
            )
            current_timeline['subscription'] = {k: sub[k] for k in ('route', 'preset', 'morning_digest')}
            if (
                sub['route']
                and sub['route'] != 'workspace'
                and 'notification_route' not in a
                and 'notification_command' not in a
                and not run.get('notification_conversation_id')
            ):
                run['settings']['notification_route'] = sub['route']
        timelines.save(db,current_timeline)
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


_OBSERVED_WEB_BASE_CACHE = {}
_OBSERVED_WEB_BASE_TTL = 30.0
_TEAM_WEB_BASES_CACHE = None
_TEAM_WEB_BASES_TTL = 5.0


def _observed_web_base_key(store):
    raw = getattr(store, 'filename', None)
    if not raw:
        return None
    s = str(raw)
    if s == ':memory:' or s.startswith('file::memory:'):
        return (s, id(store))
    from pathlib import Path
    resolved = str(Path(s).resolve())
    try:
        ino = os.stat(resolved).st_ino
    except OSError:
        ino = None
    return (resolved, ino)


def observed_web_base(store, *, _db=None):
    if store is None:
        return ''
    cache_key = _observed_web_base_key(store) if _db is None else None
    now_mono = time.monotonic()
    if cache_key is not None:
        cached = _OBSERVED_WEB_BASE_CACHE.get(cache_key)
        if cached is not None and now_mono < cached[0]:
            return cached[1]
    from contextlib import nullcontext
    with (nullcontext(_db) if _db is not None else store.connection()) as db:
        has_work = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
        row = db.execute("SELECT document FROM work_objects WHERE kind='platform_meta' AND id='web_origin'").fetchone() if has_work else None
    if not row:
        val = ''
    else:
        try:
            doc = json.loads(row[0])
        except (ValueError, TypeError):
            val = ''
        else:
            val = preferred_http_base(doc.get('base_url', '') if isinstance(doc, dict) else '', shareable_only=True)
    final_key = _observed_web_base_key(store)
    if final_key is not None:
        if len(_OBSERVED_WEB_BASE_CACHE) > 256:
            _OBSERVED_WEB_BASE_CACHE.clear()
        _OBSERVED_WEB_BASE_CACHE[final_key] = (time.monotonic() + _OBSERVED_WEB_BASE_TTL, val)
    return val


def record_observed_web_base(store, base_url):
    base = preferred_http_base(base_url, shareable_only=True)
    if not base or store is None:
        return ''
    if observed_web_base(store) == base:
        return base
    with transaction(store) as db:
        put(db, 'platform_meta', {'id': 'web_origin', 'base_url': base, 'updated_at': time.time()})
    cache_key = _observed_web_base_key(store)
    if cache_key is not None:
        _OBSERVED_WEB_BASE_CACHE[cache_key] = (time.monotonic() + _OBSERVED_WEB_BASE_TTL, base)
    return base


def _configured_team_web_bases():
    global _TEAM_WEB_BASES_CACHE
    from pathlib import Path
    env_val = os.environ.get('LOOP_ANYTHING_SPACES') or ''
    spaces_path = Path(env_val or (Path.home() / '.config/loop-anything/spaces.json')).expanduser()
    try:
        st = spaces_path.stat()
        file_sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        file_sig = None
    state_key = (env_val, str(spaces_path), file_sig)
    now_mono = time.monotonic()
    cached = _TEAM_WEB_BASES_CACHE
    if cached is not None and cached[0] == state_key and now_mono < cached[1]:
        return cached[2]
    try:
        from loop_anything.runtime.tool_client import module
        cfg = module('spaces').read()
    except Exception:
        val = ('', '')
    else:
        val = ((cfg.get('team_web_url') or '', cfg.get('team_url') or '') if isinstance(cfg, dict) else ('', ''))
    _TEAM_WEB_BASES_CACHE = (state_key, now_mono + _TEAM_WEB_BASES_TTL, val)
    return val


def resolve_shareable_web_url(store, engine=None, request_base='', *, shareable_only=True):
    platform_url = getattr(engine, 'platform_url', '') if engine is not None else ''
    web_url = getattr(engine, 'web_url', '') if engine is not None else ''
    team_web_url, team_url = _configured_team_web_bases()
    observed = observed_web_base(store) if store is not None else ''
    shareable = preferred_http_base(
        platform_url,
        team_web_url,
        team_url,
        observed,
        request_base,
        shareable_only=True,
    )
    if shareable or shareable_only:
        return shareable
    return preferred_http_base(request_base, platform_url, web_url, shareable_only=False)


def topic_deep_link(store, timeline_id, focus='', engine=None, request_base='', *, shareable_only=True):
    if not isinstance(timeline_id, str) or not timeline_id.strip():
        return ''
    base = resolve_shareable_web_url(store, engine=engine, request_base=request_base, shareable_only=shareable_only)
    if not base:
        return ''
    from urllib.parse import quote
    link = f"{base}/#work/timelines/{quote(timeline_id.strip(), safe='')}"
    if isinstance(focus, str) and focus.strip():
        link += f"?focus={quote(focus.strip(), safe='')}"
    return link


def attach_run_urls(store, result, base_url):
    base = resolve_shareable_web_url(store, request_base=base_url, shareable_only=True) or normalize_http_base(base_url)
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
        self._last_morning_digest_check=None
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
        now_mono = time.monotonic()
        if self._last_morning_digest_check is None or (now_mono - self._last_morning_digest_check) >= 30.0:
            self._last_morning_digest_check = now_mono
            dispatch_morning_digests(self.engine)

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


def _morning_timezone(timezone_name=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    local_tz = getattr(datetime.now().astimezone().tzinfo, 'key', None)
    for cand in (timezone_name, os.environ.get('LOOP_ANYTHING_TIMEZONE'), os.environ.get('TZ'), local_tz, 'Asia/Shanghai', 'UTC'):
        if isinstance(cand, str) and cand.strip():
            try:
                ZoneInfo(cand.strip())
                return cand.strip()
            except ZoneInfoNotFoundError:
                continue
    return 'UTC'


def _collect_morning_digest_buckets(store, current_now):
    from loop_anything.runtime.notifications import outlet_info
    window_start = current_now - 86400.0
    buckets = {}

    def bucket_for(route):
        return buckets.setdefault(route, {
            'active_count': 0,
            'attention_items': [],
            'progress_items': [],
            'waiting_items': [],
            'folded_count': 0,
            'topic_count': 0,
        })

    with store.connection() as db:
        db.execute('BEGIN')
        companions = {c['id']: c for c in rows(db, 'companion') if c.get('status') != 'paused'}
        comp_by_tl = {c['timeline_id']: c for c in companions.values() if c.get('timeline_id')}
        tl_rows = [json.loads(r[0]) for r in db.execute('SELECT document FROM work_timelines')]
        handled_companions = set()

        def process_companion(comp, tl_doc=None):
            handled_companions.add(comp['id'])
            raw_sub = (
                comp.get('subscription')
                if isinstance(comp.get('subscription'), dict)
                else ((tl_doc or {}).get('subscription') if isinstance((tl_doc or {}).get('subscription'), dict) else None)
            )
            if not isinstance(raw_sub, dict) or not raw_sub.get('morning_digest', True):
                return
            info = outlet_info(store, raw_sub.get('route', ''), _db=db)
            if not info['subscribed']:
                return
            b = bucket_for(info['route'])
            b['topic_count'] += 1
            title = str(comp.get('title') or (tl_doc or {}).get('title') or comp['id']).strip()
            snap = comp.get('snapshot') or {}
            overall = snap.get('overall_status', '')
            health_counts = (snap.get('health') or {}).get('counts') if isinstance(snap.get('health'), dict) else None
            counts = snap.get('counts') if isinstance(snap.get('counts'), dict) else (health_counts if isinstance(health_counts, dict) else {})
            is_dormant = bool(comp.get('dormant'))
            if not is_dormant and (overall == 'running' or int(counts.get('running') or 0) > 0):
                b['active_count'] += 1

            # 1) Unresolved P0 incidents / silent degradations (skipping snoozed/dormant)
            incidents = comp.get('active_incidents')
            inc_list = list(incidents.values()) if isinstance(incidents, dict) else (incidents if isinstance(incidents, list) else None)
            if inc_list is not None:
                open_inc = [inc for inc in inc_list if isinstance(inc, dict) and inc.get('status', 'open') == 'open']
                if open_inc and not is_dormant:
                    summary = str(open_inc[0].get('summary') or open_inc[0].get('root_cause') or open_inc[0].get('message') or '异常待止损').strip()
                    b['attention_items'].append(f'{title} {summary}'[:90])
            elif not is_dormant:
                last_act = float(snap.get('last_activity_at') or comp.get('created_at') or 0.0)
                not_dormant = (last_act <= 0.0) or ((current_now - last_act) < 48 * 3600)
                anoms = snap.get('anomalies') or []
                v_rate = snap.get('valid_rate')
                min_vr = float(comp.get('min_valid_rate') or 0.80)
                if not_dormant and anoms:
                    msg = str(anoms[0].get('root_cause') or anoms[0].get('message') or '停摆/异常').strip()
                    b['attention_items'].append(f'{title} {msg}'[:90])
                elif not_dormant and isinstance(v_rate, (int, float)) and v_rate < min_vr:
                    b['attention_items'].append(f'🟠 {title} valid {v_rate * 100:.1f}%')

            # 2) Past-24h folded events & champion / milestone completions
            digest_evs = [ev for ev in (comp.get('digest_events') or []) if isinstance(ev, dict) and float(ev.get('at') or 0.0) >= window_start]
            b['folded_count'] += len(digest_evs)
            ns = snap.get('north_star') if isinstance(snap.get('north_star'), dict) else {}
            champ = ns.get('champion') or snap.get('champion')
            recent_done = [r for r in (snap.get('recent_completions') or []) if isinstance(r, dict) and float(r.get('completed_at') or 0.0) >= window_start]
            if recent_done:
                b['folded_count'] = max(b['folded_count'], len(recent_done))
            if isinstance(champ, dict):
                raw_champ_at = champ['completed_at'] if 'completed_at' in champ else snap.get('last_activity_at')
                champ_at = float(raw_champ_at or 0.0)
            else:
                champ_at = 0.0
            if isinstance(champ, dict) and champ.get('name') and champ_at >= window_start:
                metric_bit = f" {champ.get('metric') or champ.get('metric_name') or ''} {champ.get('value') or champ.get('metric_value') or ''}".strip()
                delta_bit = f" ({champ['delta_vs_baseline']})" if champ.get('delta_vs_baseline') else ''
                b['progress_items'].append(f"{title} {champ['name']} {metric_bit}{delta_bit}".strip()[:90])
            elif recent_done:
                latest_name = recent_done[0].get('name', '新阶段')
                b['progress_items'].append(f'{title} 完成 {latest_name} 等 {len(recent_done)} 项'[:90])
            elif digest_evs:
                ev_sum = str(digest_evs[-1].get('summary') or f'推进 {len(digest_evs)} 项').strip()
                b['progress_items'].append(f'{title} {ev_sum}'[:90])

            # 3) Prepared / waiting_primary idle > 2h (skipping dormant topics)
            if not is_dormant:
                up_next = snap.get('up_next') if isinstance(snap.get('up_next'), dict) else {}
                if float(up_next.get('idle_seconds') or 0.0) >= 7200:
                    b['waiting_items'].append(f"{title} ({up_next.get('title') or '待启动'}) 已就绪静置 >2h"[:90])
                elif overall in ('prepared', 'waiting_primary'):
                    ref_ts = float(snap.get('last_activity_at') or comp.get('created_at') or current_now)
                    if current_now - ref_ts >= 7200:
                        b['waiting_items'].append(f'{title} 已就绪静置 >2h 待启动'[:90])

        for tl in tl_rows:
            comp = companions.get(tl.get('companion_id')) or comp_by_tl.get(tl['id'])
            if comp is not None:
                process_companion(comp, tl)
                continue
            run_id = tl.get('active_run_id')
            run_row = db.execute('SELECT document FROM runs WHERE id=?', (run_id,)).fetchone() if run_id else None
            run_doc = json.loads(run_row[0]) if run_row else None
            raw_sub = tl.get('subscription')
            if not isinstance(raw_sub, dict) and run_doc:
                conv_id = run_doc.get('notification_conversation_id')
                r_route = (run_doc.get('settings') or {}).get('notification_route', '')
                if conv_id and r_route in ('', 'user', 'default'):
                    raw_sub = {'route': f'conversation:{conv_id}', 'preset': 'core', 'morning_digest': True}
                elif r_route and r_route not in ('user', 'default'):
                    raw_sub = {'route': r_route, 'preset': 'core', 'morning_digest': True}
            if not isinstance(raw_sub, dict) or not raw_sub.get('morning_digest', True):
                continue
            info = outlet_info(store, raw_sub.get('route', ''), _db=db)
            if not info['subscribed']:
                continue
            b = bucket_for(info['route'])
            b['topic_count'] += 1
            title = str(tl.get('title') or (run_doc or {}).get('title') or tl['id']).strip()
            if run_doc and run_doc.get('status') == 'running' and not run_doc.get('superseded_by'):
                b['active_count'] += 1

            # Check native Run unresolved P0
            fault_tasks = []
            if run_id:
                fault_tasks = [
                    json.loads(r[0]) for r in db.execute(
                        "SELECT document FROM timeline_parts WHERE run_id=? AND section='tasks' AND json_extract(document,'$.status')='fault'",
                        (run_id,),
                    )
                ]
            if run_doc and run_doc.get('attention_error'):
                b['attention_items'].append(f"{title} {run_doc['attention_error']}"[:90])
            elif fault_tasks:
                b['attention_items'].append(f"{title} 节点 {fault_tasks[0]['id']} 故障停摆"[:90])
            elif run_doc and run_doc.get('status') == 'paused' and int(run_doc.get('agent_failures') or 0) >= 3:
                b['attention_items'].append(f'{title} Agent 连续失败已暂停'[:90])

            # Check native Run 24h results / entries
            recent_results = db.execute(
                "SELECT count(*), coalesce(max(json_extract(document,'$.summary')), '') FROM work_results WHERE timeline_id=? AND json_extract(document,'$.at')>=?",
                (tl['id'], window_start),
            ).fetchone()
            res_cnt = int(recent_results[0] or 0) if recent_results else 0
            recent_entries = db.execute(
                """SELECT count(*), coalesce(max(json_extract(document,'$.text')), '') FROM work_entries
                   WHERE timeline_id=? AND json_extract(document,'$.at')>=?
                   AND json_extract(document,'$.kind') IN ('progress','decision','note')""",
                (tl['id'], window_start),
            ).fetchone()
            ent_cnt = int(recent_entries[0] or 0) if recent_entries else 0
            if res_cnt > 0 or ent_cnt > 0:
                b['folded_count'] += res_cnt + ent_cnt
                summary_txt = (recent_results[1] if res_cnt and recent_results[1] else (recent_entries[1] if ent_cnt else '')) or f'提交 {res_cnt} 项结果'
                b['progress_items'].append(f'{title} {summary_txt.splitlines()[0]}'[:90])
            elif run_doc and isinstance(run_doc.get('completion'), dict) and float(run_doc['completion'].get('at') or 0.0) >= window_start:
                b['progress_items'].append(f'{title} 已完成运行'[:90])

        for cid, comp in companions.items():
            if cid not in handled_companions:
                process_companion(comp, None)

    return buckets


def dispatch_morning_digests(engine, now=None, *, timezone_name=None, force=False, runner=None):
    """Zero-subprocess in-memory 09:30 cross-topic morning digest aggregator."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from loop_anything.runtime.host_runtime import run_command
    from loop_anything.runtime.notifications import (
        NotificationConfigurationError,
        NotificationNotSent,
        RETRY_BACKOFF_SECONDS,
        deliver_command,
        resolve_route_sender,
    )

    store = engine.store
    current_now = time.time() if now is None else float(now)
    tz = _morning_timezone(timezone_name)
    schedule_cfg = {'daily': '09:30', 'timezone': tz}
    local_dt = datetime.fromtimestamp(current_now, ZoneInfo(tz))
    today_0930_ts = local_dt.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()

    buckets = _collect_morning_digest_buckets(store, current_now)
    if not buckets:
        return []

    with store.connection() as db:
        saved_states = {s['id']: s for s in rows(db, 'morning_digest_state')}

    outcomes = []
    exec_runner = runner or run_command

    for route, summary in sorted(buckets.items()):
        state = saved_states.get(route)
        if not force:
            if state is None:
                if not (today_0930_ts <= current_now < today_0930_ts + 900):
                    init_state = {
                        'id': route,
                        'route': route,
                        'timezone': tz,
                        'next_due_at': observations.next_due(schedule_cfg, current_now),
                        'last_checked_at': current_now,
                        'last_sent_at': None,
                        'retry_attempt': 0,
                    }
                    with transaction(store) as db:
                        put(db, 'morning_digest_state', init_state)
                    continue
            else:
                due_at = state.get('next_due_at')
                if isinstance(due_at, (int, float)) and current_now < due_at:
                    continue

        has_attention = bool(summary['attention_items'])
        has_progress = bool(summary['progress_items']) or summary['folded_count'] > 0
        has_waiting = bool(summary['waiting_items'])

        if not (has_attention or has_progress or has_waiting):
            silent_state = dict(
                state or {'id': route, 'route': route, 'last_sent_at': None},
                timezone=tz,
                last_checked_at=current_now,
                next_due_at=observations.next_due(schedule_cfg, current_now),
                retry_attempt=0,
                last_outcome='silent_no_changes',
            )
            with transaction(store) as db:
                put(db, 'morning_digest_state', silent_state)
            outcomes.append({'route': route, 'status': 'silent', 'delivered': False})
            continue

        date_str = local_dt.strftime('%m/%d')
        fold_bit = f"（已折叠 {summary['folded_count']} 条分片/消融动态）" if summary['folded_count'] > 0 else ''
        lines = [
            f"🌅 [早间巡检 {date_str}] 活跃 {summary['active_count']} · 🔴/🟠 待止损 {len(summary['attention_items'])} · 夜间推进 {len(summary['progress_items'])} 课题{fold_bit}"
        ]
        if summary['attention_items']:
            lines.append('🔴 待介入：' + '；'.join(summary['attention_items'][:2]))
        if summary['progress_items']:
            lines.append('🏆 夜间推进：' + '；'.join(summary['progress_items'][:2]))
        if summary['waiting_items']:
            lines.append('⏳ 待上卡：' + '；'.join(summary['waiting_items'][:2]))
        base = resolve_shareable_web_url(store, engine=engine, shareable_only=True)
        overview_link = f'{base}/#work/overview?filter=attention' if base else '#work/overview?filter=attention'
        lines.append(f'直达巡检台：{overview_link} [回「查 <课题名>」看详情]')
        message = '\n'.join(lines[:5])
        digest_id = f"morning-digest:{local_dt.strftime('%Y-%m-%d')}:{digest(route)[:10]}"

        attempt = int((state or {}).get('retry_attempt') or 0)
        try:
            resolved_route, sender, meta = resolve_route_sender(store, route)
            payload = {
                'id': digest_id,
                'notification_id': digest_id,
                'title': f'早间巡检 {date_str}',
                'message': message,
                'route': resolved_route,
                'format': 'lockscreen',
                'lockscreen_text': True,
                'outlet': {k: sender[k] for k in ('channel', 'identity', 'destination') if k in sender},
                **({'conversation': meta['conversation']} if meta.get('conversation') else {}),
            }
            receipt = deliver_command(sender, payload, exec_runner)
            new_state = {
                'id': route,
                'route': resolved_route,
                'timezone': tz,
                'last_checked_at': current_now,
                'last_sent_at': current_now,
                'next_due_at': observations.next_due(schedule_cfg, current_now),
                'retry_attempt': 0,
                'last_outcome': 'sent',
                'last_message': message,
            }
            with transaction(store) as db:
                put(db, 'morning_digest_state', new_state)
            outcomes.append({'route': resolved_route, 'status': 'sent', 'delivered': True, 'message': message, 'receipt': receipt})
        except (NotificationNotSent, NotificationConfigurationError) as exc:
            if attempt < len(RETRY_BACKOFF_SECONDS):
                next_due = current_now + RETRY_BACKOFF_SECONDS[attempt]
                retry_cnt = attempt + 1
                outcome_tag = 'retry_pending'
            else:
                next_due = observations.next_due(schedule_cfg, current_now)
                retry_cnt = 0
                outcome_tag = 'not_sent_exhausted'
            err_state = dict(
                state or {'id': route, 'route': route, 'last_sent_at': None},
                timezone=tz,
                last_checked_at=current_now,
                next_due_at=next_due,
                retry_attempt=retry_cnt,
                last_outcome=outcome_tag,
                last_error=str(exc)[:500],
            )
            with transaction(store) as db:
                put(db, 'morning_digest_state', err_state)
            outcomes.append({'route': route, 'status': 'failed', 'delivered': False, 'retryable_not_sent': attempt < len(RETRY_BACKOFF_SECONDS), 'error': str(exc)})
        except Exception as exc:
            unk_state = dict(
                state or {'id': route, 'route': route, 'last_sent_at': None},
                timezone=tz,
                last_checked_at=current_now,
                next_due_at=observations.next_due(schedule_cfg, current_now),
                retry_attempt=0,
                last_outcome='delivery_unknown',
                last_error=str(exc)[:500],
            )
            with transaction(store) as db:
                put(db, 'morning_digest_state', unk_state)
            outcomes.append({'route': route, 'status': 'delivery_unknown', 'delivered': False, 'retryable_not_sent': False, 'error': str(exc)})

    return outcomes
