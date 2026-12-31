"""Core Timeline/Run start, web URL resolution, and background WorkRuntime ticks."""
import copy
import json
import os
import time
from contextlib import contextmanager

from loop_anything.runtime.model import Invalid, Conflict, digest
from loop_anything.runtime import observations, recovery, recovery_guardian, timelines
from loop_anything.runtime.store import emit_slow_lock, slow_lock_threshold_ms


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS work_objects(kind TEXT NOT NULL,id TEXT NOT NULL,document TEXT NOT NULL,
            PRIMARY KEY(kind,id));
    """)


def put(db, kind, value):
    db.execute('INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
               (kind, value['id'], json.dumps(value, ensure_ascii=False)))


def rows(db, kind):
    return [json.loads(r[0]) for r in db.execute('SELECT document FROM work_objects WHERE kind=?', (kind,))]


@contextmanager
def transaction(store):
    t_start = time.monotonic()
    wait_ms = 0.0
    body_ms = 0.0
    commit_ms = 0.0
    t_acquired = None
    outcome = 'commit'
    try:
        with store.connection() as db:
            t_w0 = time.monotonic()
            try:
                db.execute('BEGIN IMMEDIATE')
            finally:
                t_w1 = time.monotonic()
                wait_ms = (t_w1 - t_w0) * 1000.0
            t_acquired = t_w1
            t_b0 = t_acquired
            yield db
            body_ms = (time.monotonic() - t_b0) * 1000.0
            t_c0 = time.monotonic()
            db.commit()
            commit_ms = (time.monotonic() - t_c0) * 1000.0
    except Exception as exc:
        outcome = 'busy' if recovery.sqlite_busy(exc) else 'error'
        raise
    finally:
        t_end = time.monotonic()
        total_ms = (t_end - t_start) * 1000.0
        hold_ms = (t_end - t_acquired) * 1000.0 if t_acquired is not None else 0.0
        threshold = slow_lock_threshold_ms()
        if outcome == 'busy' or (threshold > 0.0 and total_ms >= threshold):
            emit_slow_lock(
                'work.transaction',
                outcome=outcome,
                wait_ms=wait_ms,
                body_ms=body_ms,
                commit_ms=commit_ms,
                hold_ms=hold_ms,
                total_ms=total_ms,
                nested=False,
            )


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
            old = store._load(db, source, include_history=False, include_arrangements=False, include_business_state=False, include_records=False)
            if timeline_id and timeline_id != old['timeline_id']:
                raise Invalid('Continuation must retain the original Timeline')
            timeline_id = old['timeline_id']
        if timeline_id:
            timeline = timelines.get(db, timeline_id)
            if timeline.get('active_run_id'):
                current = store._load(db, timeline['active_run_id'], include_history=False, include_arrangements=False, include_business_state=False, include_records=False)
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
        raw_key = a.get('key')
        raw_alias = a.get('alias')
        if raw_alias is not None:
            if not isinstance(raw_alias, str) or not raw_alias.strip():
                raise Invalid('alias must be nonempty text')
            if raw_key is not None and str(raw_key).strip():
                raise Invalid('Supply either key or alias, not both')
            target_key = raw_alias.strip()
            if not target_key.startswith('alias:'):
                target_key = 'alias:' + target_key
        elif isinstance(raw_key, str) and raw_key.strip():
            target_key = raw_key.strip()
        else:
            raise Invalid('Supply key or alias')
        fields = {k: a[k] for k in ('inputs', 'bindings', 'created_by', 'notification_route', 'notification_command', 'draft_only') if k in a}
        if 'config' in a:
            fields['run_config'] = a['config']
        if 'agent_executor' in a:
            fields['agent_executor'] = a['agent_executor']
        run = store.create(target_key, a['title'], authorization=a.get('constraints', ''), timeline_id=timeline_id,
                           continue_run_id=source, _db=db, **fields)
        if 'recovery_policy' in a:
            recovery.configure_run(db, run, a['recovery_policy'])
        if 'pre_burn_gate' in a and a['pre_burn_gate'] is not None:
            from loop_anything.runtime.timeline_runtime import validate_pre_burn_gate
            validate_pre_burn_gate(a['pre_burn_gate'], run['loop_definition']['nodes'])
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
        result = dict(run_id=run['id'], timeline_id=run['timeline_id'], request_id=a['request_id'], status='started', key=run['loop_key'])
        if run.get('resolved_from_alias'):
            result['resolved_from_alias'] = run['resolved_from_alias']
        if run.get('draft_only'):
            result['draft_only'] = True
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


_TEAM_WEB_BASES_CACHE = None
_TEAM_WEB_BASES_TTL = 5.0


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
    shareable = preferred_http_base(
        platform_url, team_web_url, team_url, request_base, shareable_only=True,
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
        recovery_guardian.run_guarded(recovery_guardian.reconcile_receipts, self.store)
        self._receipt_check = time.monotonic()
        with transaction(self.store) as db:
            observations.recover(db, self.store)

    def tick(self):
        if time.monotonic() - self._receipt_check >= 5:
            self._receipt_check = time.monotonic()
            recovery_guardian.run_guarded(recovery_guardian.reconcile_receipts, self.store)
            recovery.expire_claims(self.store)
        recovery.drain_notices(self.store)
        observations.release_receipts(self.engine)
        for job in observations.collect(self.store):
            self.engine.spawn(observations.execute, self.engine, job)
        from loop_anything.runtime import external_reports
        external_reports.tick_watchdog(self.store, engine=self.engine)
