"""Canonical unified Topic view for both native Loop Timelines and L0 external companion directories."""
import json

from loop_anything.runtime.model import Invalid
from loop_anything.runtime import notifications, timelines, work
from loop_anything.runtime.topic_alerts import STATUS_LABELS, available_outlets, normalize_subscription

CANONICAL_TOPIC_FIELDS = (
    'topic_id', 'timeline_id', 'companion_id', 'run_id', 'source_kind', 'title',
    'owner', 'tags', 'external_ref', 'status', 'status_label', 'headline',
    'primary_metric', 'sparkline', 'rounds', 'incidents', 'deliverables',
    'subscription', 'last_activity_at', 'can_draft_loop',
)


def _find_companion(db, target_id):
    for row in work.rows(db, 'companion'):
        if row.get('id') == target_id or row.get('timeline_id') == target_id:
            return row
    return None


def read_unified_topic(store, target_id, *, engine=None):
    """Return a single normalized read model whether `target_id` is a Timeline ID or Companion ID."""
    with store.connection() as db:
        db.execute('BEGIN')
        comp = _find_companion(db, target_id)
        tl_id = (comp or {}).get('timeline_id') or target_id
        tl = None
        try:
            tl = timelines.get(db, tl_id)
        except Invalid:
            if comp is None:
                raise Invalid('Unknown topic or timeline: ' + str(target_id))

        run_doc = None
        if tl and tl.get('active_run_id'):
            row = db.execute('SELECT document FROM runs WHERE id=?', (tl['active_run_id'],)).fetchone()
            if row:
                run_doc = json.loads(row[0])

        if comp is not None and run_doc is None:
            snap = comp.get('snapshot') or {}
            st = snap.get('overall_status', 'pending')
            active_inc = list((comp.get('active_incidents') or {}).values())
            sub = normalize_subscription(store, comp.get('subscription'), owner=comp.get('owner', ''), _db=db)
            return {
                'topic_id': tl_id,
                'timeline_id': tl_id,
                'companion_id': comp['id'],
                'run_id': None,
                'source_kind': 'companion',
                'title': comp.get('title') or (tl or {}).get('title') or comp['id'],
                'owner': comp.get('owner') or (tl or {}).get('owner') or '',
                'tags': list((tl or {}).get('tags') or comp.get('tags') or []),
                'external_ref': (tl or {}).get('external_ref'),
                'path': comp.get('path', ''),
                'probe_source': snap.get('probe_source', 'fallback'),
                'probe_plugin': snap.get('probe_plugin'),
                'probe_label': snap.get('probe_label', '外部目录'),
                'probe_command': comp.get('probe_command'),
                'status': st,
                'status_label': STATUS_LABELS.get(st, st),
                'headline': snap.get('headline', ''),
                'primary_metric': snap.get('primary_metric'),
                'sparkline': snap.get('sparkline'),
                'rounds': snap.get('rounds') or [],
                'incidents': active_inc or (snap.get('incidents') or []),
                'deliverables': snap.get('deliverables') or [],
                'log_excerpt': snap.get('log_excerpt', ''),
                'resume_command': snap.get('resume_command'),
                'subscription': sub,
                'last_activity_at': snap.get('last_activity_at') or comp.get('updated_at') or comp.get('created_at') or 0.0,
                'can_draft_loop': True,
                'outlets': available_outlets(store, _db=db),
            }

        # Native Loop Timeline (including L0->L1 upgraded Timelines that now have an active_run_id)
        tl = tl or {}
        st = (run_doc or {}).get('status') or 'completed'
        if (run_doc or {}).get('superseded_by'):
            st = 'continued'
        sub = normalize_subscription(store, tl.get('subscription'), owner=tl.get('owner', ''), _db=db)
        from loop_anything.runtime.monitoring import run_charts
        charts = run_charts(db, {'id': run_doc['id'], 'title': run_doc.get('title', ''), 'timeline_id': tl_id}) if run_doc else []
        sparkline = None
        primary_metric = None
        for ch in charts:
            for s in (ch.get('series') or []):
                pts = [p.get('y') for p in (s.get('points') or []) if isinstance(p, dict) and isinstance(p.get('y'), (int, float))]
                if len(pts) >= 2:
                    sparkline = {'label': s.get('label') or ch.get('name') or 'metric', 'values': pts[-20:], 'latest': pts[-1]}
                    primary_metric = {'name': sparkline['label'], 'value': sparkline['latest']}
                    break
            if sparkline:
                break
        return {
            'topic_id': tl_id,
            'timeline_id': tl_id,
            'companion_id': (comp or {}).get('id'),
            'run_id': (run_doc or {}).get('id'),
            'source_kind': 'native_run',
            'title': tl.get('title') or (run_doc or {}).get('title') or tl_id,
            'owner': tl.get('owner') or (run_doc or {}).get('created_by') or '',
            'tags': list(tl.get('tags') or []),
            'external_ref': tl.get('external_ref'),
            'status': st,
            'status_label': STATUS_LABELS.get(st, st),
            'headline': (run_doc or {}).get('attention_error') or tl.get('objective') or '',
            'primary_metric': primary_metric,
            'sparkline': sparkline,
            'rounds': [],
            'incidents': [],
            'deliverables': [],
            'charts': charts,
            'subscription': sub,
            'last_activity_at': (run_doc or {}).get('last_activity_at') or (run_doc or {}).get('created_at') or tl.get('created_at') or 0.0,
            'can_draft_loop': False,
            'outlets': available_outlets(store, _db=db),
        }


def subscribe_unified_topic(store, target_id, body, *, engine=None, base_url=''):
    """Update notification outlet subscription and optional watch settings on a Timeline or Companion."""
    from loop_anything.runtime.companion_probe import validate_probe_command
    body = body if isinstance(body, dict) else {}
    with work.transaction(store) as db:
        comp = _find_companion(db, target_id)
        tl_id = (comp or {}).get('timeline_id') or target_id
        tl = None
        try:
            tl = timelines.get(db, tl_id)
        except Invalid:
            if comp is None:
                raise Invalid('Unknown topic or timeline: ' + str(target_id))

        owner = str(body.get('owner') if body.get('owner') is not None else ((comp or {}).get('owner') or (tl or {}).get('owner') or '')).strip()
        raw_sub = dict((comp or {}).get('subscription') or (tl or {}).get('subscription') or {})
        if isinstance(body.get('subscription'), dict):
            raw_sub.update(body['subscription'])
        for k in ('route', 'preset', 'highlight'):
            if k in body and body[k] is not None:
                raw_sub[k] = body[k]
        sub = normalize_subscription(store, raw_sub, owner=owner, _db=db)
        persisted_sub = {'route': sub['route'], 'preset': sub['preset'], 'highlight': sub['highlight']}

        if comp is not None:
            comp['subscription'] = persisted_sub
            if owner:
                comp['owner'] = owner
            if isinstance(body.get('title'), str) and body['title'].strip():
                comp['title'] = body['title'].strip()
            if 'stall_minutes' in body and body['stall_minutes'] is not None:
                comp['stall_minutes'] = float(body['stall_minutes'])
            if 'debounce_seconds' in body and body['debounce_seconds'] is not None:
                comp['debounce_seconds'] = float(body['debounce_seconds'])
            if 'interval' in body and body['interval'] is not None:
                comp['interval'] = float(body['interval'])
            if 'probe_command' in body:
                comp['probe_command'] = validate_probe_command(body['probe_command'])
            if 'probe_plugin' in body:
                comp['probe_plugin'] = str(body['probe_plugin']).strip() if body['probe_plugin'] else None
            if 'disable_builtin_probes' in body:
                comp['disable_builtin_probes'] = bool(body['disable_builtin_probes'])
            work.put(db, 'companion', comp)
        if tl is not None:
            timelines.set_subscription(db, tl_id, persisted_sub, owner=owner or None)

    return {
        'ok': True,
        'topic': read_unified_topic(store, tl_id, engine=engine),
        'subscription': sub,
    }
