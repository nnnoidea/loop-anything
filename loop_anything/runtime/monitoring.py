"""Read-only Workbench projection: unified Runs, L0 companion topics, Tag groups, and observation charts."""
import json
from loop_anything.runtime.model import Invalid

RUN_STATUS = "CASE WHEN json_extract(document,'$.superseded_by') IS NOT NULL THEN 'continued' ELSE json_extract(document,'$.status') END"
RUN_GROUPS = {
    'active': "('running','paused')",
    'finished': "('completed','terminated','continued')",
}
VISIBLE_RUNS = " FROM runs WHERE json_extract(document,'$.archived_at') IS NULL"
RUN_ACTIVITY = "coalesce(json_extract(document,'$.last_activity_at'),json_extract(document,'$.created_at'))"
RUN_HEADER = """SELECT id,json_extract(document,'$.title') AS title,
    json_extract(document,'$.status') AS status,json_extract(document,'$.timeline_id') AS timeline_id,
    json_extract(document,'$.superseded_by') AS superseded_by,""" + RUN_ACTIVITY + " AS last_activity_at"
ATTENTION_COUNT = """(SELECT count(*) FROM timeline_parts WHERE run_id=runs.id AND section='tasks'
    AND json_extract(timeline_parts.document,'$.status') IN ('fault','stale','waiting_user')) AS attention_count"""

WORKBENCH_EXTRA = """,coalesce(json_extract(runs.document,'$.created_by'),'') AS created_by,
    coalesce(json_extract(runs.document,'$.attention_error'),'') AS attention_error,
    coalesce(json_extract(runs.document,'$.agent_failures'),0) AS agent_failures,
    coalesce(json_extract(runs.document,'$.settings.notification_route'),'') AS notification_route,
    (SELECT coalesce(nullif(json_extract(document,'$.name'),''),json_extract(document,'$.id'))
     FROM loop_definitions WHERE key=json_extract(runs.document,'$.loop_key')) AS loop_name,
    (SELECT json_extract(document,'$.state')
     FROM loop_definitions WHERE key=json_extract(runs.document,'$.loop_key')) AS state_def"""


def run_charts(db, run):
    charts = []
    for chart in db.execute("""
            SELECT v.name,json_extract(v.document,'$.at') AS at,
                   json_extract(v.document,'$.view.summary') AS summary,
                   json_extract(v.document,'$.view.series') AS series
            FROM observation_views v JOIN observations o ON o.run_id=v.run_id AND o.name=v.name WHERE v.run_id=?
            AND EXISTS (SELECT 1 FROM json_each(v.document,'$.view.series') l
                        WHERE json_array_length(l.value,'$.points')>0)
            ORDER BY v.name
            """, (run['id'],)):
        series = [line for line in json.loads(chart['series']) if line['points']]
        if series:
            charts.append(dict(run_id=run['id'], run_title=run['title'], timeline_id=run['timeline_id'],
                               name=chart['name'], at=chart['at'], summary=chart['summary'], series=series))
    return charts


def charts_for_run(store, run_id):
    with store.connection() as db:
        db.execute('BEGIN')
        run = db.execute(RUN_HEADER + " FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise Invalid('Unknown Run')
        return run_charts(db, run)


def _primary_project_tag(tags, owner=''):
    skip = {'外部伴随', 'companion', 'external', str(owner or '').strip().lower()}
    cleaned = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip() and t.strip().lower() not in skip]
    for t in cleaned:
        if t.lower().startswith('project:'):
            return t
    return cleaned[0] if cleaned else ''


def _extract_sparkline_from_charts(charts):
    for ch in (charts or []):
        for s in (ch.get('series') or []):
            pts = [p.get('y') for p in (s.get('points') or []) if isinstance(p, dict) and isinstance(p.get('y'), (int, float))]
            if len(pts) >= 2:
                return {'label': s.get('label') or ch.get('name') or 'metric', 'values': pts[-20:], 'latest': pts[-1]}
    return None


def _companion_triage_item(c):
    top_anom_obj = c.get('top_anomaly') if isinstance(c.get('top_anomaly'), dict) else None
    top_anom_str = (
        str(top_anom_obj.get('root_cause') or top_anom_obj.get('message') or '').strip()
        if top_anom_obj
        else (str(c.get('top_anomaly') or '').strip())
    )
    st = c.get('overall_status', 'pending')
    has_issue = bool(c.get('open_incident_count', 0) > 0 or top_anom_str or st in ('failed', 'stalled'))
    bucket = 'attention' if has_issue else ('completed' if st == 'completed' else 'active')
    owner = c.get('owner', '')
    tags = list(c.get('tags') or [])
    ptag = _primary_project_tag(tags, owner=owner)
    subscribed = bool(c.get('subscribed'))
    fail_count = int(c.get('failure_count') or c.get('open_incident_count') or (1 if st == 'failed' else 0))
    return {
        'id': c.get('timeline_id') or c['id'],
        'timeline_id': c.get('timeline_id') or '',
        'companion_id': c['id'],
        'active_run_id': None,
        'run_id': None,
        'source_kind': 'companion',
        'topic_kind': 'companion',
        'source_badge': 'L0 外部伴随',
        'read_only': True,
        'title': c.get('title') or c['id'],
        'loop_name': c.get('probe_label') or '外部目录',
        'owner': owner,
        'tags': tags,
        'primary_tag': ptag,
        'external_ref': c.get('external_ref'),
        'urgency_bucket': bucket,
        'status': st,
        'overall_status': st,
        'state_label': c.get('state_label', ''),
        'stopped_seconds': int(c.get('stopped_seconds') or 0),
        'top_anomaly': top_anom_str,
        'failure_count': fail_count,
        'sparkline': c.get('sparkline'),
        'primary_metric': c.get('primary_metric'),
        'progress_text': c.get('headline') or '',
        'subscribed': subscribed,
        'subscription_label': c.get('subscription_label', ''),
        'subscription': c.get('subscription'),
        'last_activity_at': c.get('last_activity_at') or 0.0,
    }


def _native_run_item(store, db, row, tl_doc, charts=None):
    """Project a native Run using its exact deterministic state machine status (never heuristic)."""
    from loop_anything.runtime.notifications import outlet_info
    tl_doc = tl_doc or {}
    owner = str(tl_doc.get('owner') or row.get('created_by') or '').strip()
    tags = list(tl_doc.get('tags') or [])
    ptag = _primary_project_tag(tags, owner=owner)

    raw_sub = tl_doc.get('subscription')
    if not isinstance(raw_sub, dict):
        n_rt = row.get('notification_route') or ''
        raw_sub = {'route': n_rt if n_rt not in ('user', 'default') else '', 'preset': 'core', 'highlight': False}
    o_info = outlet_info(store, raw_sub.get('route', ''), _db=db)
    subscribed = bool(o_info.get('subscribed'))
    sub_obj = {
        'route': o_info['route'],
        'preset': 'stop_loss' if raw_sub.get('preset') == 'stop_loss' else 'core',
        'highlight': bool(raw_sub.get('highlight', False)),
        'subscribed': subscribed,
        'label': o_info.get('label', ''),
    }

    att_cnt = int(row.get('attention_count') or 0)
    att_err = str(row.get('attention_error') or '').strip()
    st = 'continued' if row.get('superseded_by') else row.get('status', 'running')
    top_anom = att_err or (f'{att_cnt} 个节点待处理或排障' if att_cnt > 0 else '')
    if not top_anom and st == 'paused' and int(row.get('agent_failures') or 0) >= 3:
        top_anom = 'Agent 连续失败已暂停'

    if top_anom or att_cnt > 0:
        bucket = 'attention'
        st_lbl = '待处理'
    elif st in ('completed', 'terminated', 'continued'):
        bucket = 'completed'
        st_lbl = '已完成' if st == 'completed' else ('已接续' if st == 'continued' else '已终止')
    else:
        bucket = 'active'
        st_lbl = '已暂停' if st == 'paused' else '运行中'

    prog = str(row.get('latest_progress') or '').strip()
    sparkline = _extract_sparkline_from_charts(charts)
    row.update(owner=owner, tags=tags, urgency_bucket=bucket, subscribed=subscribed,
               subscription_label=o_info.get('label', ''), top_anomaly=top_anom)
    return {
        'id': row.get('timeline_id') or row['id'],
        'timeline_id': row.get('timeline_id') or '',
        'companion_id': None,
        'active_run_id': row['id'],
        'run_id': row['id'],
        'source_kind': 'native_run',
        'topic_kind': 'native_run',
        'source_badge': '托管 Loop',
        'read_only': False,
        'title': row.get('title') or tl_doc.get('title') or row['id'],
        'loop_name': row.get('loop_name') or '',
        'owner': owner,
        'tags': tags,
        'primary_tag': ptag,
        'external_ref': tl_doc.get('external_ref'),
        'urgency_bucket': bucket,
        'status': st,
        'overall_status': st,
        'state_label': st_lbl,
        'stopped_seconds': 0,
        'top_anomaly': top_anom,
        'failure_count': att_cnt,
        'sparkline': sparkline,
        'primary_metric': {'name': sparkline['label'], 'value': sparkline['latest']} if sparkline else None,
        'progress_text': prog,
        'subscribed': subscribed,
        'subscription_label': o_info.get('label', ''),
        'subscription': sub_obj,
        'last_activity_at': row.get('last_activity_at') or 0.0,
    }


def build_tag_groups(items):
    """Zero-input automatic grouping by tag (preferring `project:*` prefix) for team overview."""
    groups = {}
    for it in items:
        tag = it.get('primary_tag') or ''
        if not tag:
            continue
        g = groups.setdefault(tag, {
            'tag': tag,
            'display_name': tag[8:].strip() if tag.lower().startswith('project:') else tag,
            'is_project': tag.lower().startswith('project:'),
            'total_count': 0,
            'active_count': 0,
            'attention_count': 0,
            'completed_count': 0,
            'l0_count': 0,
            'native_count': 0,
            'last_activity_at': 0.0,
            'latest_title': '',
            'latest_progress': '',
            'external_refs': [],
            'timeline_ids': [],
        })
        g['total_count'] += 1
        bucket = it.get('urgency_bucket')
        if bucket == 'attention':
            g['attention_count'] += 1
        elif bucket == 'completed':
            g['completed_count'] += 1
        else:
            g['active_count'] += 1
        if it.get('source_kind') == 'companion':
            g['l0_count'] += 1
        else:
            g['native_count'] += 1
        act = float(it.get('last_activity_at') or 0.0)
        if act >= g['last_activity_at']:
            g['last_activity_at'] = act
            g['latest_title'] = it.get('title') or ''
            g['latest_progress'] = it.get('top_anomaly') or it.get('progress_text') or ''
        if it.get('timeline_id'):
            g['timeline_ids'].append(it['timeline_id'])
        ext = it.get('external_ref')
        if isinstance(ext, dict) and ext.get('url') and ext not in g['external_refs']:
            g['external_refs'].append(ext)
    ordered = sorted(
        groups.values(),
        key=lambda g: (0 if g['attention_count'] else 1, 0 if g['is_project'] else 1, -g['last_activity_at'], g['tag']),
    )
    return ordered


def workbench_runs(store):
    active = VISIBLE_RUNS + " AND (" + RUN_STATUS + ") IN " + RUN_GROUPS['active']
    finished = VISIBLE_RUNS + " AND (" + RUN_STATUS + ") IN " + RUN_GROUPS['finished'] + " AND json_extract(runs.document,'$.superseded_by') IS NULL"
    with store.connection() as db:
        db.execute('BEGIN')
        header = RUN_HEADER + ',' + ATTENTION_COUNT + WORKBENCH_EXTRA
        total = db.execute("SELECT count(*)" + active).fetchone()[0]
        all_active = [dict(r) for r in db.execute(header + active + " ORDER BY last_activity_at DESC,id LIMIT 30")]
        attention = [dict(r) for r in db.execute(header + active + " AND attention_count>0 ORDER BY last_activity_at DESC,id LIMIT 8")]
        all_recent = [dict(r) for r in db.execute(RUN_HEADER + ',0 AS attention_count' + WORKBENCH_EXTRA + finished + " ORDER BY last_activity_at DESC,id LIMIT 24")]
        from loop_anything.runtime import timelines, companion_watch
        tl_ids = {r['timeline_id'] for r in (all_active + attention + all_recent) if r.get('timeline_id')}
        tl_docs = {}
        if tl_ids:
            for trow in db.execute(
                "SELECT id, document FROM work_timelines WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(tl_ids)),),
            ):
                tl_docs[trow[0]] = json.loads(trow[1])

        charts_by_run = {}
        for row in all_active + all_recent:
            state_def = row.pop('state_def', None)
            if row.get('timeline_id'):
                definition = json.loads(state_def) if isinstance(state_def, str) and state_def else None
                progress = timelines.latest_progress(db, row['timeline_id'], definition)
                if progress and progress.get('text') is not None:
                    row['latest_progress'] = str(progress.get('text') or '')[:300]
            charts_by_run[row['id']] = run_charts(db, row)
        for row in attention:
            row.pop('state_def', None)

        companions = companion_watch.list_watches(store, compact=True, db=db)
        companion_tl_ids = {c['timeline_id'] for c in companions if c.get('timeline_id')}

        triage_items = [_companion_triage_item(c) for c in companions]
        seen_run_or_tl = set(companion_tl_ids)
        for row in all_active + all_recent:
            tl_id = row.get('timeline_id')
            item = _native_run_item(store, db, row, tl_docs.get(tl_id), charts=charts_by_run.get(row['id']))
            dedup_key = tl_id or row['id']
            if dedup_key not in seen_run_or_tl:
                seen_run_or_tl.add(dedup_key)
                triage_items.append(item)
        for row in attention:
            _native_run_item(store, db, row, tl_docs.get(row.get('timeline_id')), charts=charts_by_run.get(row['id']))
            for k in ('notification_route', 'agent_failures'):
                row.pop(k, None)
        for row in all_active + all_recent:
            for k in ('notification_route', 'agent_failures'):
                row.pop(k, None)

        bucket_rank = {'attention': 0, 'active': 1, 'completed': 2}
        triage_items.sort(key=lambda it: (bucket_rank.get(it['urgency_bucket'], 1), -(float(it.get('last_activity_at') or 0.0)), it['id']))

        current = all_active[:5]
        recent = all_recent[:4]
        active_charts = []
        for row in current:
            for chart in charts_by_run.get(row['id'], []):
                active_charts.append(chart)
                if len(active_charts) >= 4:
                    break
            if len(active_charts) >= 4:
                break

        return dict(
            active=current,
            active_total=total,
            attention=attention[:4],
            recent=recent,
            active_charts=active_charts,
            tag_groups=build_tag_groups(triage_items),
            companions=companions,
            topics_triage=triage_items,
            outlets=companion_watch.available_outlets(store),
        )
