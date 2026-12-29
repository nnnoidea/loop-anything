"""Canonical unified Topic view directly over `work_timelines` (native Loop Runs + external Push Timelines)."""
import json
import re

from loop_anything.runtime.model import Invalid
from loop_anything.runtime import external_reports, notifications, timelines, work
from loop_anything.runtime.topic_alerts import STATUS_LABELS

_TRACEBACK_RE = re.compile(r'Traceback \(most recent call last\):|File "[^"]+", line \d+')
_UNDERLINE_NOISE_RE = re.compile(r'^[\s^~`|=\-]+$')


def extract_error_root_cause(error, limit=200):
    """Extract the most informative single line from an error string.

    For stack traces (Python Traceback / File "...", line N), pick the bottom-most
    meaningful line (skipping caret/tilde underline noise). For plain errors, pick
    the first non-empty line. Pass limit=None to skip truncation (for pre-truncation redaction).
    """
    text = str(error or '').strip()
    if not text:
        return ''
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ''
    if _TRACEBACK_RE.search(text):
        picked = ''
        for line in reversed(lines):
            if not _UNDERLINE_NOISE_RE.match(line):
                picked = line
                break
        line = picked or lines[-1]
    else:
        line = lines[0]
    if limit is None or len(line) <= limit:
        return line
    return line[:limit - 1] + '…'


def _sanitize_incident(incident):
    if not isinstance(incident, dict):
        return incident
    summary = incident.get('summary')
    if isinstance(summary, str) and _TRACEBACK_RE.search(summary):
        excerpt = incident.get('excerpt')
        source = excerpt if (isinstance(excerpt, str) and excerpt.strip()) else summary
        return dict(incident, summary=extract_error_root_cause(source))
    return incident


def _extract_sparkline(charts):
    for ch in (charts or []):
        for s in (ch.get('series') or []):
            pts = []
            for p in (s.get('points') or []):
                if isinstance(p, list) and len(p) >= 2 and isinstance(p[1], (int, float)) and not isinstance(p[1], bool):
                    pts.append(float(p[1]))
                elif isinstance(p, dict) and isinstance(p.get('y'), (int, float)) and not isinstance(p.get('y'), bool):
                    pts.append(float(p['y']))
            if pts:
                return {'label': s.get('label') or ch.get('name') or 'metric', 'values': pts[-20:], 'latest': pts[-1]}
    return None


def _external_charts(db, timeline_id, title):
    charts = []
    for row in db.execute(
        """SELECT name, json_extract(document,'$.at') AS at,
                  json_extract(document,'$.view.summary') AS summary,
                  json_extract(document,'$.view.series') AS series
           FROM observation_views WHERE run_id=? ORDER BY name""",
        (f'external:{timeline_id}',),
    ):
        series = [line for line in json.loads(row['series'] or '[]') if line.get('points')]
        if series:
            charts.append({
                'run_id': f'external:{timeline_id}', 'run_title': title, 'timeline_id': timeline_id,
                'name': row['name'], 'at': row['at'], 'summary': row['summary'], 'series': series,
            })
    return charts


def read_unified_topic(store, target_id, *, engine=None, include_detail=False):
    """Return a single normalized read model for any Timeline (native Run or external Push)."""
    with store.connection() as db:
        db.execute('BEGIN')
        tl = timelines.get(db, target_id)
        tl_id = tl['id']
        run_doc = None
        if tl.get('active_run_id'):
            row = db.execute('SELECT document FROM runs WHERE id=?', (tl['active_run_id'],)).fetchone()
            if row:
                run_doc = json.loads(row[0])

        outlets_pool = notifications.available_outlets(store, _db=db)
        ext = tl.get('external') if isinstance(tl.get('external'), dict) else None
        sub = notifications.normalize_topic_subscription(
            store, tl.get('subscription'), owner=tl.get('owner', ''), _db=db, _pool=outlets_pool,
        )

        if ext is not None and run_doc is None:
            st = ext.get('status') or 'running'
            rounds = external_reports.list_external_rounds(db, tl_id, limit=50)
            charts = _external_charts(db, tl_id, tl.get('title') or tl_id)
            sparkline = _extract_sparkline(charts) or ext.get('sparkline')
            primary_metric = ext.get('primary_metric') or (
                {'name': sparkline['label'], 'value': sparkline['latest']} if sparkline else None
            )
            incidents = [_sanitize_incident(inc) for inc in (ext.get('active_incidents') or {}).values()]
            if not incidents and ext.get('last_error') and st == 'failed':
                incidents = [_sanitize_incident(ext['last_error'])]
            headline = ext.get('headline') or tl.get('objective') or ''
            if isinstance(headline, str) and _TRACEBACK_RE.search(headline):
                inc_sum = next((inc.get('summary') for inc in incidents if isinstance(inc, dict) and inc.get('summary')), '')
                headline = inc_sum or extract_error_root_cause(headline)
            resolved_steps = external_reports.resolve_steps(ext)
            step_progress = external_reports.summarize_steps(resolved_steps)
            topic = {
                'topic_id': tl_id,
                'timeline_id': tl_id,
                'run_id': None,
                'source_kind': 'external_push',
                'external_key': tl.get('external_key') or '',
                'title': tl.get('title') or tl_id,
                'objective': tl.get('objective') or '',
                'constraints': tl.get('constraints') or '',
                'created_at': float(tl.get('created_at') or 0.0),
                'owner': tl.get('owner') or '',
                'tags': list(tl.get('tags') or []),
                'external_ref': tl.get('external_ref'),
                'status': st,
                'status_label': STATUS_LABELS.get(st, st),
                'stage': ext.get('stage') or '',
                'steps': resolved_steps,
                'step_progress': step_progress,
                'headline': headline,
                'primary_metric': primary_metric,
                'sparkline': sparkline,
                'rounds': rounds,
                'config': dict(ext.get('config') or {}),
                'incidents': incidents,
                'artifacts': list(ext.get('artifacts') or []),
                'source_hint': ext.get('source_hint'),
                'observed_stages': list(ext.get('observed_stages') or []),
                'observed_metrics': list(ext.get('observed_metrics') or []),
                'observed_failure_modes': list(ext.get('observed_failure_modes') or []),
                'failure_count': int(ext.get('failure_count') or 0),
                'heartbeat_ttl_seconds': ext.get('heartbeat_ttl_seconds'),
                'stall_deadline_at': ext.get('stall_deadline_at'),
                'dormant': bool(ext.get('dormant')),
                'charts': charts,
                'subscription': sub,
                'last_activity_at': float(ext.get('last_report_at') or tl.get('created_at') or 0.0),
                'can_migrate_to_loop': True,
                'handoff_url': f'/api/topics/{tl_id}/handoff',
                'outlets': outlets_pool,
            }
        else:
            # Native Loop Timeline (or migrated Timeline now owned by active_run_id)
            st = (run_doc or {}).get('status') or 'completed'
            if (run_doc or {}).get('superseded_by'):
                st = 'continued'
            from loop_anything.runtime.monitoring import run_charts
            charts = run_charts(db, {'id': run_doc['id'], 'title': run_doc.get('title', ''), 'timeline_id': tl_id}) if run_doc else []
            if ext:
                ext_charts = _external_charts(db, tl_id, tl.get('title') or (run_doc or {}).get('title') or tl_id)
                seen_names = {c.get('name') for c in charts}
                charts = charts + [c for c in ext_charts if c.get('name') not in seen_names]
            sparkline = _extract_sparkline(charts) or (ext.get('sparkline') if ext else None)
            primary_metric = {'name': sparkline['label'], 'value': sparkline['latest']} if sparkline else None
            ext_steps = external_reports.resolve_steps(ext) if ext else []
            ext_step_progress = external_reports.summarize_steps(ext_steps) if ext_steps else None
            topic = {
                'topic_id': tl_id,
                'timeline_id': tl_id,
                'run_id': (run_doc or {}).get('id'),
                'source_kind': 'native_run',
                'external_key': tl.get('external_key') or '',
                'title': tl.get('title') or (run_doc or {}).get('title') or tl_id,
                'owner': tl.get('owner') or (run_doc or {}).get('created_by') or '',
                'tags': list(tl.get('tags') or []),
                'external_ref': tl.get('external_ref'),
                'status': st,
                'status_label': STATUS_LABELS.get(st, st),
                'stage': '',
                'steps': ext_steps,
                'step_progress': ext_step_progress,
                'headline': (run_doc or {}).get('attention_error') or tl.get('objective') or '',
                'primary_metric': primary_metric,
                'sparkline': sparkline,
                'rounds': external_reports.list_external_rounds(db, tl_id, limit=50) if ext else [],
                'config': dict((ext or {}).get('config') or {}),
                'incidents': [],
                'artifacts': list((ext or {}).get('artifacts') or []),
                'source_hint': (ext or {}).get('source_hint'),
                'failure_count': 0,
                'heartbeat_ttl_seconds': None,
                'dormant': False,
                'charts': charts,
                'subscription': sub,
                'last_activity_at': float((run_doc or {}).get('last_activity_at') or (run_doc or {}).get('created_at') or tl.get('created_at') or 0.0),
                'can_migrate_to_loop': False,
                'handoff_url': None,
                'outlets': outlets_pool,
            }

        if not include_detail:
            return topic

        tl_detail = timelines._read_in_db(
            store, db, tl_id, after=0, limit=15, newest_first=True,
            outlets_pool=outlets_pool, timeline_doc=tl, run_header=run_doc,
        )
        merged = dict(tl_detail, **topic)
        if tl.get('import_source') is not None:
            merged['import_source'] = tl['import_source']
        if merged['source_kind'] != 'external_push':
            active_run_id = (
                (merged.get('timeline') or {}).get('active_run_id')
                or merged.get('run_id')
                or (merged['runs'][0]['id'] if merged.get('runs') else None)
            )
            if active_run_id and engine is not None:
                from loop_anything.interfaces.run_workspace import read_workspace
                try:
                    merged['workspace_run'] = read_workspace(
                        store, engine.timeline_runtime, active_run_id, {'tab': 'task-history'},
                        _db=db, _outlets_pool=outlets_pool,
                    )
                except Invalid:
                    pass
        return merged


def subscribe_unified_topic(store, target_id, body, *, engine=None, base_url=''):
    """Update notification outlet subscription and optional heartbeat_ttl_seconds on a Timeline."""
    body = body if isinstance(body, dict) else {}
    with work.transaction(store) as db:
        tl = timelines.get(db, target_id)
        tl_id = tl['id']
        owner = str(body.get('owner') if body.get('owner') is not None else (tl.get('owner') or '')).strip()
        raw_sub = dict(tl.get('subscription') or {})
        if isinstance(body.get('subscription'), dict):
            raw_sub.update(body['subscription'])
        for k in ('route', 'preset', 'highlight'):
            if k in body and body[k] is not None:
                raw_sub[k] = body[k]
        sub = notifications.normalize_topic_subscription(store, raw_sub, owner=owner, _db=db)
        persisted_sub = {'route': sub['route'], 'preset': sub['preset'], 'highlight': sub['highlight']}
        timelines.set_subscription(db, tl_id, persisted_sub, owner=owner or None)

        # Update heartbeat_ttl_seconds on external push Timeline if provided
        if 'heartbeat_ttl_seconds' in body or 'stall_minutes' in body:
            tl_fresh = timelines.get(db, tl_id)
            if isinstance(tl_fresh.get('external'), dict):
                if 'heartbeat_ttl_seconds' in body:
                    raw_ttl = body['heartbeat_ttl_seconds']
                    ttl = None if raw_ttl is None else float(raw_ttl)
                else:
                    ttl = float(body['stall_minutes']) * 60.0 if body['stall_minutes'] is not None else None
                if ttl is not None and not (external_reports.MIN_HEARTBEAT_TTL <= ttl <= external_reports.MAX_HEARTBEAT_TTL):
                    raise Invalid('heartbeat_ttl_seconds must be between 30 and 86400 seconds')
                tl_fresh['external']['heartbeat_ttl_seconds'] = ttl
                if tl_fresh['external'].get('status') == 'running' and ttl:
                    import time as _t
                    tl_fresh['external']['stall_deadline_at'] = _t.time() + ttl
                elif ttl is None:
                    tl_fresh['external']['stall_deadline_at'] = None
                timelines.save(db, tl_fresh)

        # Keep active native Run notification_route in sync when changed on a native Timeline
        if tl.get('active_run_id') and persisted_sub['route']:
            row = db.execute('SELECT document FROM runs WHERE id=?', (tl['active_run_id'],)).fetchone()
            if row:
                run_preview = json.loads(row[0])
                if run_preview.get('status') not in ('completed', 'terminated'):
                    with store.edit(tl['active_run_id'], _db=db) as run_doc:
                        run_doc.setdefault('settings', {})['notification_route'] = persisted_sub['route']
                        store.log(run_doc, 'subscription_updated', 'Synced Timeline notification route to active Run',
                                  detail={'route': persisted_sub['route']})

    return {
        'ok': True,
        'topic': read_unified_topic(store, target_id, engine=engine),
        'subscription': sub,
    }
