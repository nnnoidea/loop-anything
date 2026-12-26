"""Core Timeline/Run start, web URL resolution, and background WorkRuntime ticks."""
import copy
import json
import os
import time
from contextlib import contextmanager

from loop_anything.runtime.model import Invalid, Conflict, digest
from loop_anything.runtime.store import uid
from loop_anything.runtime import observations, timelines


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS work_objects(kind TEXT NOT NULL,id TEXT NOT NULL,document TEXT NOT NULL,
            PRIMARY KEY(kind,id));
    """)


def get(db, kind, ident):
    row = db.execute('SELECT document FROM work_objects WHERE kind=? AND id=?', (kind, ident)).fetchone()
    if row is None:
        raise Invalid('Unknown ' + kind)
    return json.loads(row[0])


def put(db, kind, value):
    db.execute('INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
               (kind, value['id'], json.dumps(value, ensure_ascii=False)))


def rows(db, kind):
    return [json.loads(r[0]) for r in db.execute('SELECT document FROM work_objects WHERE kind=?', (kind,))]


@contextmanager
def transaction(store):
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.commit()


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def retry_session(session, confirmed_stopped=False, *, follow_up=False):
    retryable = ('failed', 'unknown', 'needs_input')
    if follow_up:
        retryable += ('idle', 'stopped', 'completed')
    if session.get('assignment') and session['state'] not in retryable:
        raise Conflict('当前复盘没有等待重试或补充说明')
    if session['state'] == 'unknown' and not confirmed_stopped:
        raise Conflict('请先确认原 Agent 进程已停止')
    if alive(session.get('process_id')):
        raise Conflict('原 Agent 进程仍在运行')
    session.update(state='queued' if session.get('assignment') else 'idle', wake=None, error=None, process_id=None)


def start_run(store, a):
    with transaction(store) as db:
        fingerprint = digest(a)
        prior = db.execute('SELECT run_id,fingerprint,receipt FROM run_requests WHERE id=?', (a['request_id'],)).fetchone()
        if prior:
            if prior[1] != fingerprint:
                raise Conflict('Request ID already used')
            return json.loads(prior[2])
        timeline_id = a.get('timeline_id')
        source = a.get('continue_run_id')
        if timeline_id and not source:
            source = timelines.get(db, timeline_id).get('active_run_id')
        if source:
            old = store._load(db, source)
            if timeline_id and timeline_id != old['timeline_id']:
                raise Invalid('Continuation must retain the original Timeline')
            timeline_id = old['timeline_id']
        if timeline_id:
            timeline = timelines.get(db, timeline_id)
            if timeline.get('active_run_id'):
                current = store._load(db, timeline['active_run_id'])
                if current['status'] not in ('completed', 'terminated') and source != current['id']:
                    raise Conflict('This Timeline already has a Run; explicitly continue that Run after interruption')
        if a.get('agent_executor') not in (None, ''):
            import re
            agent_exec = a['agent_executor']
            if not isinstance(agent_exec, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', agent_exec):
                raise Invalid('executor must be an ID returned by executors(action=list)')
            has_exec_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executors'").fetchone()
            if not has_exec_table or not db.execute('SELECT 1 FROM executors WHERE id=? LIMIT 1', (agent_exec,)).fetchone():
                raise Invalid(f'Unknown executor: {agent_exec}; register a receiver on this platform first (see executors(action=list))')
        owner = str(a.get('created_by') or '').strip()
        fields = {k: a[k] for k in ('inputs', 'bindings', 'created_by', 'notification_route', 'notification_command') if k in a}
        if 'config' in a:
            fields['run_config'] = a['config']
        if 'agent_executor' in a:
            fields['agent_executor'] = a['agent_executor']
        run = store.create(a['key'], a['title'], authorization=a.get('constraints', ''), timeline_id=timeline_id,
                           continue_run_id=source, _db=db, **fields)
        if 'pre_burn_gate' in a and a['pre_burn_gate'] is not None:
            run['settings']['pre_burn_gate'] = copy.deepcopy(a['pre_burn_gate'])
        if not timeline_id and a.get('objective'):
            value = timelines.get(db, run['timeline_id'])
            timelines.update(db, value['id'], value['revision'], {'objective': a['objective']})
            timelines.project(run, timelines.get(db, value['id']))
        if not timeline_id and a.get('tags'):
            timelines.set_tags(db, run['timeline_id'], a['tags'])
        if a.get('external_ref') is not None:
            timelines.set_external_ref(db, run['timeline_id'], a['external_ref'])
        current_timeline = timelines.get(db, run['timeline_id'])
        current_timeline['active_run_id'] = run['id']
        if owner and not current_timeline.get('owner'):
            current_timeline['owner'] = owner
        from loop_anything.runtime.notifications import normalize_topic_subscription
        explicit_sub = a.get('subscription') if isinstance(a.get('subscription'), dict) else None
        if explicit_sub is not None or not isinstance(current_timeline.get('subscription'), dict) or a.get('notification_route'):
            seed_sub = dict(explicit_sub or {})
            if a.get('notification_route') and 'route' not in seed_sub:
                seed_sub['route'] = a['notification_route']
            sub = normalize_topic_subscription(
                store,
                seed_sub if seed_sub else None,
                owner=current_timeline.get('owner') or owner,
                _db=db,
            )
            current_timeline['subscription'] = {k: sub[k] for k in ('route', 'preset', 'highlight') if k in sub}
            if sub['route'] and sub['route'] != 'workspace' and 'notification_route' not in a and 'notification_command' not in a:
                run['settings']['notification_route'] = sub['route']
        timelines.save(db, current_timeline)
        timelines.project(run, current_timeline)
        result = dict(run_id=run['id'], timeline_id=run['timeline_id'], request_id=a['request_id'], status='started')
        if not run['tasks']:
            result['next'] = 'Read the Timeline and Loop handbook. Arrange the first business tasks if work should begin.'
        seed = run['tasks'].get(run['loop_definition'].get('seed', {}).get('id'))
        if seed and seed['status'] == 'planned':
            from loop_anything.runtime.implementations import selected
            impl = selected(run, seed)[1] or {}
            if impl.get('kind') == 'agent' and not any(impl.get(k) for k in ('command', 'executor')):
                from loop_anything.interfaces.agent_tasks import acquire_in_run
                owner_rec = acquire_in_run(run, 'interactive', task_id=seed['id'])
                result.update(entry_task_id=seed['id'], token=owner_rec['token'])
        store._save(db, run)
        db.execute('INSERT INTO run_requests VALUES (?,?,?,?)', (a['request_id'], run['id'], fingerprint, json.dumps(result)))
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
        platform_url, team_web_url, team_url, observed, request_base, shareable_only=True,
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


class WorkRuntime:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        with transaction(self.store) as db:
            observations.recover(db, self.store)
            for value in rows(db, 'companion'):
                if value.get('syncing'):
                    value['syncing'] = False
                    put(db, 'companion', value)
            for value in rows(db, 'session'):
                if value.get('wake'):
                    value['state'] = 'unknown'
                    value['error'] = 'Service interrupted; inspect the recorded process before confirming stopped'
                    put(db, 'session', value)

    def tick(self):
        with self.store.connection() as db:
            sessions = db.execute("""SELECT id,json_extract(document,'$.state') AS state FROM work_objects
                WHERE kind='session' AND json_extract(document,'$.state')='queued'
                  AND json_extract(document,'$.assignment.kind')='review'""").fetchall()
        observations.release_receipts(self.engine)
        for job in observations.collect(self.store):
            self.engine.futures.add(self.engine.pool.submit(observations.execute, self.engine, job))
        for session in sessions:
            self.wake_review(session['id'])
        from loop_anything.runtime import companion_watch
        companion_watch.tick(self.engine)

    def wake_review(self, ident):
        with transaction(self.store) as db:
            session = get(db, 'session', ident)
            if session['state'] != 'queued' or session.get('wake') or alive(session.get('process_id')):
                return
            call = uid('wake')
            session.update(state='running', wake=call)
            put(db, 'session', session)
        self.engine.futures.add(self.engine.pool.submit(self.run_review, session))

    def run_review(self, session):
        from loop_anything.runtime.process_session import ProcessSession
        from loop_anything.runtime.host_runtime import run_command, CommandNotStopped
        from loop_anything.paths import platform_skill_directory
        from loop_anything.runtime import web_assignments
        from pathlib import Path
        ident = session['id']
        call = session['wake']

        def changed(doc):
            with transaction(self.store) as db:
                current = get(db, 'session', ident)
                if current.get('wake') == call:
                    current['process'] = doc
                    if doc.get('pid'):
                        current['process_id'] = doc['pid']
                    if doc.get('native_session'):
                        current['native_session'] = doc['native_session']
                    put(db, 'session', current)

        context = {
            'workspace_id': self.engine.workspace_id,
            'session_id': ident,
            'session_token': session['token'],
            'platform_url': getattr(self.engine, 'platform_url', None),
            'platform_client': str(platform_skill_directory() / 'scripts/call.py'),
        }
        unknown = False
        try:
            config, prompt = web_assignments.launch(self.store, session, context)
            directory = Path(self.store.filename).resolve().parent / 'agent-work' / ident
            directory.mkdir(parents=True, exist_ok=True)
            config['cwd'] = str(directory)
            process = ProcessSession(call, config, changed, secrets=(session.get('token'),))
            result = run_command(config['command'], prompt, config.get('timeout'), config.get('cwd'), self.engine.stopping, process, context=context)
            error = None if result.returncode == 0 else ('Agent exited: ' + str(result.returncode) + ' ' + result.stderr[-500:]).strip()
        except Exception as exc:
            error = str(exc)
            unknown = isinstance(exc, CommandNotStopped)
        with transaction(self.store) as db:
            current = get(db, 'session', ident)
            if current.get('wake') != call:
                return
            current.update(state='unknown' if unknown else 'failed' if error else 'idle',
                           wake=call if unknown else None, error=error)
            if not unknown:
                current['process_id'] = None
            if not error:
                current['state'], current['error'] = web_assignments.finished(db, current)
            if current['state'] not in ('failed', 'unknown'):
                current.pop('reply', None)
                current.pop('reply_sequence', None)
            put(db, 'session', current)
