"""Slim read-only L0 companion watch registry and polling host.

Delegates probing to `companion_probe.py` (manifest -> probe_command -> built-in `probes/` -> domain-free fallback),
event-level alerts to `topic_alerts.py`, and unified read views to `topic_view.py`.
Zero domain-specific keywords in core.
"""
import copy
import json
import os
from pathlib import Path
import time

from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import uid
from loop_anything.runtime import timelines, work
from loop_anything.runtime.companion_probe import (
    PROBE_FILENAMES,
    PROBE_SCHEMA_VERSION,
    build_l1_loop_draft,
    list_builtin_probes,
    match_builtin_probe,
    normalize_probe_payload,
    probe_directory,
    validate_probe_command,
)
from loop_anything.runtime.topic_alerts import (
    DEFAULT_DEBOUNCE_SECONDS,
    MAX_NOTICES_PER_HOUR,
    STALL_COOLDOWN_SECONDS,
    STATUS_LABELS,
    available_outlets,
    deliver_notices,
    extract_alert_candidates,
    format_alert_message,
    normalize_subscription,
    send_topic_test_notice,
    step_incidents_and_notices,
)
from loop_anything.runtime.topic_view import (
    CANONICAL_TOPIC_FIELDS,
    read_unified_topic,
    subscribe_unified_topic,
)

_SENSITIVE_NAMES = frozenset({'.ssh', '.aws', '.gnupg', '.kube', '.config', 'etc', 'proc', 'sys', 'dev'})


def _is_forbidden_path(resolved: Path) -> bool:
    if resolved == resolved.parent:
        return True
    try:
        if resolved == Path.home().resolve():
            return True
    except OSError:
        pass
    parts_low = {p.lower() for p in resolved.parts}
    if parts_low & {'.ssh', '.aws', '.gnupg', '.kube'}:
        return True
    if len(resolved.parts) <= 2 and resolved.name.lower() in _SENSITIVE_NAMES:
        return True
    return False


def validate_watch_path(path_str) -> Path:
    if not isinstance(path_str, str) or not path_str.strip() or '\0' in path_str:
        raise Invalid('Provide an absolute directory path')
    raw = Path(path_str.strip()).expanduser()
    if not raw.is_absolute():
        raise Invalid('Provide an absolute directory path')
    try:
        resolved = raw.resolve(strict=False)
    except OSError as exc:
        raise Invalid('Invalid directory path: ' + str(exc)) from exc
    if _is_forbidden_path(resolved):
        raise Invalid('Refusing to mount system root, home root, or sensitive credential directory')
    allowed_env = os.environ.get('LOOP_COMPANION_ALLOWED_ROOTS', '').strip()
    if allowed_env:
        allowed_roots = [Path(p.strip()).expanduser().resolve(strict=False) for p in allowed_env.split(os.pathsep) if p.strip()]
        if allowed_roots and not any(resolved == ar or resolved.is_relative_to(ar) for ar in allowed_roots):
            raise Invalid('Directory path is outside LOOP_COMPANION_ALLOWED_ROOTS')
    if not raw.exists() or not raw.is_dir():
        raise Invalid('Directory does not exist or is not readable: ' + str(raw))
    return resolved


def inspect_directory(path_str, *, stall_minutes=30.0, now=None, probe_command=None, probe_plugin=None, disable_builtin_probes=False):
    resolved = validate_watch_path(path_str)
    return probe_directory(
        resolved,
        probe_command=probe_command,
        probe_plugin=probe_plugin,
        disable_builtin_probes=disable_builtin_probes,
        stall_minutes=stall_minutes,
        now=now,
    )


def _compact_watch(store, comp, *, db=None):
    snap = comp.get('snapshot') or {}
    sub = normalize_subscription(store, comp.get('subscription'), owner=comp.get('owner', ''), _db=db)
    active_inc = list((comp.get('active_incidents') or {}).values())
    top_anom = active_inc[0]['summary'] if active_inc else ((snap.get('incidents') or [{}])[0].get('summary', '') if snap.get('incidents') else '')
    st = snap.get('overall_status', 'pending')
    tl_tags = list(comp.get('tags') or [])
    ext_ref = None
    if db is not None and comp.get('timeline_id'):
        try:
            tl = timelines.get(db, comp['timeline_id'])
            tl_tags = list(tl.get('tags') or tl_tags)
            ext_ref = tl.get('external_ref')
        except Invalid:
            pass
    return {
        'id': comp['id'],
        'timeline_id': comp.get('timeline_id', ''),
        'path': comp.get('path', ''),
        'title': comp.get('title') or snap.get('inferred_title') or comp['id'],
        'owner': comp.get('owner', ''),
        'tags': tl_tags,
        'external_ref': ext_ref,
        'status': comp.get('status', 'active'),
        'overall_status': st,
        'state_label': STATUS_LABELS.get(st, st),
        'probe_source': snap.get('probe_source', 'fallback'),
        'probe_plugin': snap.get('probe_plugin'),
        'probe_label': snap.get('probe_label', '外部目录'),
        'headline': snap.get('headline', ''),
        'primary_metric': snap.get('primary_metric'),
        'sparkline': snap.get('sparkline'),
        'top_anomaly': top_anom,
        'open_incident_count': len(active_inc),
        'failure_count': int(comp.get('failure_count') or len(active_inc)),
        'stopped_seconds': int(snap.get('stopped_seconds') or 0),
        'subscribed': sub['subscribed'],
        'subscription_label': sub['label'],
        'subscription': sub,
        'last_activity_at': snap.get('last_activity_at') or comp.get('updated_at') or comp.get('created_at') or 0.0,
    }


def register_watch(store, body, *, base_url='', engine=None):
    path_str = body.get('path')
    stall_minutes = body.get('stall_minutes', 30)
    interval = body.get('interval', 45)
    debounce_seconds = body.get('debounce_seconds', DEFAULT_DEBOUNCE_SECONDS)
    if type(stall_minutes) not in (int, float) or not 1 <= stall_minutes <= 1440:
        raise Invalid('stall_minutes must be between 1 and 1440')
    if type(interval) not in (int, float) or not 5 <= interval <= 3600:
        raise Invalid('interval must be between 5 and 3600')
    if type(debounce_seconds) not in (int, float) or not 0 <= debounce_seconds <= 3600:
        raise Invalid('debounce_seconds must be between 0 and 3600')

    probe_command = validate_probe_command(body.get('probe_command'))
    probe_plugin = str(body['probe_plugin']).strip() if isinstance(body.get('probe_plugin'), str) and body['probe_plugin'].strip() else None
    disable_builtin = bool(body.get('disable_builtin_probes', False))
    now = float(body['now']) if type(body.get('now')) in (int, float) else time.time()

    snap = inspect_directory(
        path_str,
        stall_minutes=stall_minutes,
        now=now,
        probe_command=probe_command,
        probe_plugin=probe_plugin,
        disable_builtin_probes=disable_builtin,
    )
    if body.get('preview_only') is True:
        return {'preview': snap, 'builtin_probes': list_builtin_probes()}

    norm_path = snap['root_path']
    title = str(body.get('title') or '').strip() or snap.get('inferred_title') or Path(norm_path).name
    raw_owner = body.get('owner') if body.get('owner') is not None else body.get('created_by')
    owner = str(raw_owner or '').strip() or snap.get('inferred_owner', '')
    raw_tags = body.get('tags') if isinstance(body.get('tags'), list) else []
    tags = timelines.normalize_tags(['外部伴随', *raw_tags])

    with work.transaction(store) as db:
        existing = next((c for c in work.rows(db, 'companion') if c.get('path') == norm_path), None)
        sub = normalize_subscription(store, body.get('subscription'), owner=owner, _db=db)
        persisted_sub = {'route': sub['route'], 'preset': sub['preset'], 'highlight': sub['highlight']}
        if existing is not None:
            comp_id = existing['id']
            tl_id = existing['timeline_id']
            if body.get('tags'):
                timelines.set_tags(db, tl_id, tags)
            if body.get('external_ref') is not None:
                timelines.set_external_ref(db, tl_id, body['external_ref'])
            timelines.set_subscription(db, tl_id, persisted_sub, owner=owner or None, companion_id=comp_id)
            comp = dict(
                existing,
                title=title, owner=owner, tags=tags, stall_minutes=float(stall_minutes),
                interval=float(interval), debounce_seconds=float(debounce_seconds),
                probe_command=probe_command, probe_plugin=probe_plugin,
                disable_builtin_probes=disable_builtin, subscription=persisted_sub,
                snapshot=snap, updated_at=now, next_sync_at=now + float(interval),
            )
            work.put(db, 'companion', comp)
        else:
            comp_id = uid('companion')
            tl = timelines.create(
                db,
                objective=f'L0 read-only watch for {norm_path}',
                constraints='Read-only observation; never modifies watched directory or processes.',
                title=title, tags=tags, owner=owner, subscription=persisted_sub,
                companion_id=comp_id, external_ref=body.get('external_ref'),
            )
            tl_id = tl['id']
            timelines.append(db, tl_id, 'watch:registered', f'Attached L0 directory ({snap["probe_label"]}): {norm_path}', 'action', actor='platform')
            comp = {
                'id': comp_id, 'timeline_id': tl_id, 'path': norm_path,
                'title': title, 'owner': owner, 'tags': tags, 'status': 'active',
                'stall_minutes': float(stall_minutes), 'interval': float(interval),
                'debounce_seconds': float(debounce_seconds),
                'probe_command': probe_command, 'probe_plugin': probe_plugin,
                'disable_builtin_probes': disable_builtin,
                'subscription': persisted_sub,
                'active_incidents': {}, 'sent_events': {}, 'recent_notice_times': [],
                'failure_count': len(snap.get('incidents') or []),
                'last_overall_status': snap.get('overall_status', 'running'),
                'snapshot': snap, 'created_at': now, 'updated_at': now,
                'next_sync_at': now + float(interval), 'syncing': False, 'dormant': False,
            }
            work.put(db, 'companion', comp)

    return {'companion': comp, 'timeline_id': tl_id, 'topic': read_unified_topic(store, tl_id, engine=engine)}


def list_watches(store, *, compact=True, db=None):
    if db is not None:
        items = work.rows(db, 'companion')
        out = [_compact_watch(store, c, db=db) for c in items] if compact else items
    else:
        with store.connection() as conn:
            items = work.rows(conn, 'companion')
            out = [_compact_watch(store, c, db=conn) for c in items] if compact else items
    out.sort(key=lambda c: float(c.get('last_activity_at') or c.get('updated_at') or 0.0), reverse=True)
    return out


def read_watch(store, companion_id):
    with store.connection() as db:
        comp = next((c for c in work.rows(db, 'companion') if c.get('id') == companion_id or c.get('timeline_id') == companion_id), None)
    if comp is None:
        raise Invalid('Unknown companion watch: ' + str(companion_id))
    return comp


def sync_watch(store, companion_id, *, base_url='', engine=None, now=None, runner=None):
    now = time.time() if now is None else float(now)
    comp = read_watch(store, companion_id)
    snap = inspect_directory(
        comp['path'],
        stall_minutes=comp.get('stall_minutes', 30),
        now=now,
        probe_command=comp.get('probe_command'),
        probe_plugin=comp.get('probe_plugin'),
        disable_builtin_probes=bool(comp.get('disable_builtin_probes', False)),
    )
    deep_link = work.topic_deep_link(store, comp.get('timeline_id', ''), engine=engine, request_base=base_url, shareable_only=True)
    patch, notices = step_incidents_and_notices(comp, snap, now=now, deep_link=deep_link)
    fail_inc = sum(1 for inc in (snap.get('incidents') or []) if inc.get('kind') == 'fault')
    prev_fail_keys = set((comp.get('active_incidents') or {}).keys())
    new_fail_keys = {f"inc:{inc.get('key')}" for inc in (snap.get('incidents') or [])} - prev_fail_keys

    with work.transaction(store) as db:
        latest = work.get(db, 'companion', comp['id'])
        latest.update(patch)
        latest['snapshot'] = snap
        latest['updated_at'] = now
        latest['syncing'] = False
        latest['next_sync_at'] = now + float(latest.get('interval') or 45)
        if new_fail_keys or (fail_inc and not latest.get('failure_count')):
            latest['failure_count'] = int(latest.get('failure_count') or 0) + max(1, len(new_fail_keys))
        work.put(db, 'companion', latest)

    deliveries = deliver_notices(store, latest, notices, engine=engine, base_url=base_url, runner=runner)
    return {'companion': latest, 'notices': deliveries, 'topic': read_unified_topic(store, latest['timeline_id'], engine=engine)}


def reroot_watch(store, target_id, *, new_path, base_url='', engine=None):
    comp = read_watch(store, target_id)
    now = time.time()
    snap = inspect_directory(
        new_path,
        stall_minutes=comp.get('stall_minutes', 30),
        now=now,
        probe_command=None,
        probe_plugin=comp.get('probe_plugin'),
        disable_builtin_probes=bool(comp.get('disable_builtin_probes', False)),
    )
    with work.transaction(store) as db:
        current = work.get(db, 'companion', comp['id'])
        current['path'] = snap['root_path']
        current['probe_command'] = None
        current['snapshot'] = snap
        current['active_incidents'] = {}
        current['updated_at'] = now
        current['next_sync_at'] = now + float(current.get('interval') or 45)
        work.put(db, 'companion', current)
        if current.get('timeline_id'):
            timelines.append(db, current['timeline_id'], f'reroot:{int(now)}', f'Switched watched directory to {snap["root_path"]}', 'action', actor='user')
    return {'companion': current}


def delete_watch(store, companion_id):
    comp = read_watch(store, companion_id)
    with work.transaction(store) as db:
        db.execute("DELETE FROM work_objects WHERE kind='companion' AND id=?", (comp['id'],))
    return {'deleted': True, 'companion_id': comp['id'], 'timeline_id': comp.get('timeline_id')}


def _resolve_companion_by_id_or_ref(db, companion_id='', timeline_id='', ref=''):
    for row in work.rows(db, 'companion'):
        if companion_id and row.get('id') == companion_id:
            return row
        if timeline_id and row.get('timeline_id') == timeline_id:
            return row
        if ref and (ref in row.get('id', '') or ref in row.get('timeline_id', '')):
            return row
    raise Invalid('Unknown companion watch')


def companion_incident_action(store, args):
    op = str(args.get('operation') or args.get('op') or '').strip().lower()
    now = time.time()
    with work.transaction(store) as db:
        comp = _resolve_companion_by_id_or_ref(
            db,
            companion_id=str(args.get('companion_id') or '').strip(),
            timeline_id=str(args.get('timeline_id') or '').strip(),
            ref=str(args.get('ref') or '').strip(),
        )
        if op == 'inspect_logs':
            return {'companion_id': comp['id'], 'log_excerpt': (comp.get('snapshot') or {}).get('log_excerpt', '')}
        if op == 'snooze':
            hours = float(args.get('snooze_hours') or args.get('hours') or 4.0)
            until = now + hours * 3600.0
            for inc in (comp.get('active_incidents') or {}).values():
                inc['snoozed_until'] = until
        elif op == 'dormant':
            comp['dormant'] = True
        elif op == 'wake':
            comp['dormant'] = False
            comp['status'] = 'active'
        elif op == 'pause':
            comp['status'] = 'paused'
        elif op == 'set_threshold':
            if args.get('stall_minutes') is not None:
                comp['stall_minutes'] = float(args['stall_minutes'])
        else:
            raise Invalid('Unknown incident operation: ' + op)
        comp['updated_at'] = now
        work.put(db, 'companion', comp)
    return {'ok': True, 'operation': op, 'companion': comp}


def query_companions(store, *, companion_id=None, query='', status='', limit=60, refresh=False, include_evidence=False):
    items = []
    with store.connection() as db:
        raw_list = work.rows(db, 'companion')
    for comp in raw_list:
        if companion_id and comp['id'] != companion_id and comp.get('timeline_id') != companion_id:
            continue
        if refresh and comp.get('status') != 'paused':
            try:
                comp = sync_watch(store, comp['id'])['companion']
            except Exception:
                pass
        snap = comp.get('snapshot') or {}
        st = snap.get('overall_status', 'pending')
        if status:
            if status == 'attention' and st not in ('failed', 'stalled') and not comp.get('active_incidents'):
                continue
            elif status not in ('attention', 'latest') and st != status:
                continue
        if query:
            hay = ' '.join([comp.get('title', ''), comp.get('owner', ''), comp.get('path', ''), snap.get('headline', ''), ' '.join(comp.get('tags') or [])]).lower()
            if query.lower() not in hay:
                continue
        entry = _compact_watch(store, comp)
        if include_evidence:
            entry['log_excerpt'] = snap.get('log_excerpt', '')
            entry['deliverables'] = snap.get('deliverables') or []
            entry['rounds'] = snap.get('rounds') or []
        items.append(entry)
    items.sort(key=lambda x: float(x.get('last_activity_at') or 0.0), reverse=True)
    return {'companions': items[:limit], 'total': len(items)}


def tick(engine):
    """Periodic non-blocking companion sync scheduled by WorkRuntime."""
    now = time.time()
    store = engine.store
    with store.connection() as db:
        due = [
            c['id'] for c in work.rows(db, 'companion')
            if c.get('status') != 'paused' and not c.get('syncing') and float(c.get('next_sync_at') or 0.0) <= now
        ]
    for cid in due[:4]:
        with work.transaction(store) as db:
            comp = work.get(db, 'companion', cid)
            if comp.get('syncing') or comp.get('status') == 'paused':
                continue
            comp['syncing'] = True
            work.put(db, 'companion', comp)
        engine.companion_pool.submit(_safe_sync, engine, cid)


def _safe_sync(engine, cid):
    try:
        sync_watch(engine.store, cid, engine=engine)
    except Exception:
        try:
            with work.transaction(engine.store) as db:
                comp = work.get(db, 'companion', cid)
                comp['syncing'] = False
                comp['next_sync_at'] = time.time() + float(comp.get('interval') or 45)
                work.put(db, 'companion', comp)
        except Exception:
            pass
