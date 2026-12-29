"""Read-only Workbench projection: unified Runs, External-Push Timelines, Tag groups, and observation charts."""
import json
from loop_anything.runtime.topic_alerts import STATUS_LABELS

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
    json_extract(runs.document,'$.loop_key') AS loop_key,
    (SELECT coalesce(nullif(loop_name,''),loop_id)
     FROM loop_definition_meta WHERE key=json_extract(runs.document,'$.loop_key')) AS loop_name"""


def run_charts(db, run):
    charts = []
    for chart in db.execute("""
            SELECT v.name,json_extract(v.document,'$.at') AS at,
                   json_extract(v.document,'$.view.summary') AS summary,
                   json_extract(v.document,'$.view.series') AS series
            FROM observation_views v WHERE v.run_id=?
            AND EXISTS (SELECT 1 FROM json_each(v.document,'$.view.series') l
                        WHERE json_array_length(l.value,'$.points')>0)
            ORDER BY v.name
            """, (run['id'],)):
        series = [line for line in json.loads(chart['series']) if line['points']]
        if series:
            charts.append(dict(run_id=run['id'], run_title=run['title'], timeline_id=run['timeline_id'],
                               name=chart['name'], at=chart['at'], summary=chart['summary'], series=series))
    return charts


def run_charts_batch(db, run_rows):
    by_run = {r['id']: r for r in run_rows}
    result = {rid: [] for rid in by_run}
    if not by_run:
        return result
    for chart in db.execute("""
            SELECT v.run_id, v.name, json_extract(v.document,'$.at') AS at,
                   json_extract(v.document,'$.view.summary') AS summary,
                   json_extract(v.document,'$.view.series') AS series
            FROM observation_views v
            WHERE v.run_id IN (SELECT value FROM json_each(?))
              AND EXISTS (SELECT 1 FROM json_each(v.document,'$.view.series') l
                          WHERE json_array_length(l.value,'$.points')>0)
            ORDER BY v.run_id, v.name
            """, (json.dumps(sorted(by_run)),)):
        series = [line for line in json.loads(chart['series']) if line['points']]
        if series:
            run = by_run[chart['run_id']]
            result[chart['run_id']].append(dict(
                run_id=run['id'], run_title=run['title'], timeline_id=run['timeline_id'],
                name=chart['name'], at=chart['at'], summary=chart['summary'], series=series,
            ))
    return result


def _primary_project_tag(tags, owner=''):
    skip = {'外部上报', 'external', str(owner or '').strip().lower()}
    cleaned = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip() and t.strip().lower() not in skip]
    for t in cleaned:
        if t.lower().startswith('project:'):
            return t
    return cleaned[0] if cleaned else ''


def _extract_sparkline_from_charts(charts):
    for ch in (charts or []):
        for s in (ch.get('series') or []):
            pts = []
            for p in (s.get('points') or []):
                if isinstance(p, list) and len(p) >= 2 and isinstance(p[1], (int, float)) and not isinstance(p[1], bool):
                    pts.append(float(p[1]))
                elif isinstance(p, dict) and isinstance(p.get('y'), (int, float)) and not isinstance(p.get('y'), bool):
                    pts.append(float(p['y']))
            if len(pts) >= 2:
                return {'label': s.get('label') or ch.get('name') or 'metric', 'values': pts[-20:], 'latest': pts[-1]}
    return None


def _external_timeline_triage_item(store, db, tl_doc, *, outlets_pool=None):
    from loop_anything.runtime import external_reports
    from loop_anything.runtime.notifications import outlet_info
    ext = tl_doc.get('external') or {}
    st = str(ext.get('status') or 'running')
    active_inc = list((ext.get('active_incidents') or {}).values())
    top_anom = ''
    if active_inc:
        top_anom = str(active_inc[0].get('summary') or '').strip()
    elif st == 'failed' and isinstance(ext.get('last_error'), dict):
        top_anom = str(ext['last_error'].get('summary') or '').strip()

    has_issue = bool(active_inc or top_anom or st in ('failed', 'stalled', 'waiting_user'))
    bucket = 'attention' if has_issue else ('completed' if st == 'completed' else 'active')
    owner = str(tl_doc.get('owner') or '').strip()
    tags = list(tl_doc.get('tags') or [])
    ptag = _primary_project_tag(tags, owner=owner)

    raw_sub = tl_doc.get('subscription') if isinstance(tl_doc.get('subscription'), dict) else {}
    o_info = outlet_info(store, raw_sub.get('route', ''), _db=db, _pool=outlets_pool)
    subscribed = bool(o_info.get('subscribed'))
    sub_obj = {
        'route': o_info['route'],
        'preset': 'stop_loss' if raw_sub.get('preset') == 'stop_loss' else 'core',
        'highlight': bool(raw_sub.get('highlight', False)),
        'subscribed': subscribed,
        'label': o_info.get('label', ''),
    }
    fail_count = int(ext.get('failure_count') or len(active_inc) or (1 if st == 'failed' else 0))
    sparkline = ext.get('sparkline')
    pm = ext.get('primary_metric') or ({'name': sparkline['label'], 'value': sparkline['latest']} if sparkline else None)
    stage = str(ext.get('stage') or '').strip()
    loop_label = f"外部上报 · {stage}" if stage else '外部上报'
    steps = external_reports.resolve_steps(ext)
    step_progress = external_reports.summarize_steps(steps)

    return {
        'id': tl_doc['id'],
        'timeline_id': tl_doc['id'],
        'external_key': tl_doc.get('external_key') or '',
        'active_run_id': None,
        'run_id': None,
        'source_kind': 'external_push',
        'topic_kind': 'external_push',
        'source_badge': '外部上报',
        'read_only': False,
        'title': tl_doc.get('title') or tl_doc.get('external_key') or tl_doc['id'],
        'loop_name': loop_label,
        'owner': owner,
        'tags': tags,
        'primary_tag': ptag,
        'external_ref': tl_doc.get('external_ref'),
        'urgency_bucket': bucket,
        'status': st,
        'overall_status': st,
        'state_label': STATUS_LABELS.get(st, st),
        'top_anomaly': top_anom,
        'failure_count': fail_count,
        'steps': steps,
        'step_progress': step_progress,
        'sparkline': sparkline,
        'primary_metric': pm,
        'progress_text': str(ext.get('headline') or tl_doc.get('objective') or ''),
        'subscribed': subscribed,
        'subscription_label': o_info.get('label', ''),
        'subscription': sub_obj,
        'can_migrate_to_loop': True,
        'last_activity_at': float(ext.get('last_report_at') or tl_doc.get('created_at') or 0.0),
    }


def _native_run_item(store, db, row, tl_doc, charts=None, run_count=1, *, outlets_pool=None):
    """Project a native Run using its exact deterministic state machine status."""
    from loop_anything.runtime.notifications import outlet_info
    tl_doc = tl_doc or {}
    owner = str(tl_doc.get('owner') or row.get('created_by') or '').strip()
    tags = list(tl_doc.get('tags') or [])
    ptag = _primary_project_tag(tags, owner=owner)

    raw_sub = tl_doc.get('subscription')
    if not isinstance(raw_sub, dict):
        n_rt = row.get('notification_route') or ''
        raw_sub = {'route': n_rt if n_rt not in ('user', 'default') else '', 'preset': 'core', 'highlight': False}
    o_info = outlet_info(store, raw_sub.get('route', ''), _db=db, _pool=outlets_pool)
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
        'external_key': tl_doc.get('external_key') or '',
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
        'top_anomaly': top_anom,
        'failure_count': att_cnt,
        'steps': [],
        'step_progress': None,
        'sparkline': sparkline,
        'primary_metric': {'name': sparkline['label'], 'value': sparkline['latest']} if sparkline else None,
        'progress_text': prog,
        'subscribed': subscribed,
        'subscription_label': o_info.get('label', ''),
        'subscription': sub_obj,
        'can_migrate_to_loop': False,
        'run_count': int(run_count or 1),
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
            'external_count': 0,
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
        if it.get('source_kind') == 'external_push':
            g['external_count'] += 1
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
    return sorted(
        groups.values(),
        key=lambda g: (0 if g['attention_count'] else 1, 0 if g['is_project'] else 1, -g['last_activity_at'], g['tag']),
    )


def workbench_runs(store):
    from loop_anything.runtime import notifications, timelines
    active = VISIBLE_RUNS + " AND (" + RUN_STATUS + ") IN " + RUN_GROUPS['active']
    finished = VISIBLE_RUNS + " AND (" + RUN_STATUS + ") IN " + RUN_GROUPS['finished'] + " AND json_extract(runs.document,'$.superseded_by') IS NULL"
    with store.connection() as db:
        db.execute('BEGIN')
        outlets_pool = notifications.available_outlets(store, _db=db)
        header = RUN_HEADER + ',' + ATTENTION_COUNT + WORKBENCH_EXTRA
        total = db.execute("SELECT count(*)" + active).fetchone()[0]
        all_active = [dict(r) for r in db.execute(header + active + " ORDER BY last_activity_at DESC,id LIMIT 30")]
        if total <= 30:
            attention = [dict(r) for r in all_active if int(r.get('attention_count') or 0) > 0][:8]
        else:
            attention = [dict(r) for r in db.execute(header + active + " AND attention_count>0 ORDER BY last_activity_at DESC,id LIMIT 8")]
        all_recent = [dict(r) for r in db.execute(
            "WITH ranked_recent AS (" + RUN_HEADER + ",0 AS attention_count" + WORKBENCH_EXTRA
            + ", row_number() OVER (PARTITION BY coalesce(NULLIF(json_extract(runs.document,'$.timeline_id'),''), runs.id) "
            + "ORDER BY " + RUN_ACTIVITY + " DESC, id DESC) AS _rn"
            + finished + ") SELECT * FROM ranked_recent WHERE _rn=1 ORDER BY last_activity_at DESC, id LIMIT 24"
        )]
        for row in all_recent:
            row.pop('_rn', None)

        tl_ids = {r['timeline_id'] for r in (all_active + attention + all_recent) if r.get('timeline_id')}
        tl_docs = {}
        tl_run_counts = {}
        if tl_ids:
            tl_ids_json = json.dumps(sorted(tl_ids))
            for trow in db.execute(
                "SELECT id, document FROM work_timelines WHERE id IN (SELECT value FROM json_each(?))",
                (tl_ids_json,),
            ):
                tl_docs[trow[0]] = json.loads(trow[1])
            for crow in db.execute(
                "SELECT json_extract(document,'$.timeline_id'), count(*) FROM runs "
                "WHERE json_extract(document,'$.archived_at') IS NULL "
                "AND json_extract(document,'$.timeline_id') IN (SELECT value FROM json_each(?)) GROUP BY 1",
                (tl_ids_json,),
            ):
                if crow[0]:
                    tl_run_counts[crow[0]] = int(crow[1])

        active_and_recent = all_active + all_recent
        loop_keys = sorted({r.get('loop_key') for r in active_and_recent if r.get('loop_key')})
        state_defs_by_key = {}
        if loop_keys:
            for lrow in db.execute(
                "SELECT key, json_extract(document,'$.state') FROM loop_definitions "
                "WHERE key IN (SELECT value FROM json_each(?)) AND json_type(document,'$.state')='object'",
                (json.dumps(loop_keys),),
            ):
                state_defs_by_key[lrow[0]] = json.loads(lrow[1])

        defs_by_tl = {
            r['timeline_id']: state_defs_by_key.get(r.get('loop_key'))
            for r in reversed(active_and_recent) if r.get('timeline_id')
        }
        progress_by_tl = timelines.latest_progress_batch(db, defs_by_tl.keys(), defs_by_tl)
        charts_by_run = run_charts_batch(db, active_and_recent + attention)

        for row in active_and_recent:
            row.pop('loop_key', None)
            tl_id = row.get('timeline_id')
            progress = progress_by_tl.get(tl_id) if tl_id else None
            if progress and progress.get('text') is not None:
                row['latest_progress'] = str(progress.get('text') or '')[:300]
        for row in attention:
            row.pop('loop_key', None)

        # Native Runs always take precedence over external push state on migrated Timelines
        triage_items = []
        seen_tl = set()
        for row in active_and_recent:
            tl_id = row.get('timeline_id')
            item = _native_run_item(store, db, row, tl_docs.get(tl_id), charts=charts_by_run.get(row['id']),
                                    run_count=tl_run_counts.get(tl_id, 1) if tl_id else 1,
                                    outlets_pool=outlets_pool)
            dedup_key = tl_id or row['id']
            if dedup_key not in seen_tl:
                seen_tl.add(dedup_key)
                triage_items.append(item)

        # Project external-push Timelines directly from work_timelines (no shadow table!)
        ext_rows = db.execute(
            """SELECT document FROM work_timelines
               WHERE json_extract(document,'$.active_run_id') IS NULL
                 AND json_type(document,'$.external')='object'
               ORDER BY coalesce(json_extract(document,'$.external.last_report_at'), json_extract(document,'$.created_at')) DESC
               LIMIT 40"""
        ).fetchall()
        for erow in ext_rows:
            doc = json.loads(erow[0])
            if doc['id'] not in seen_tl:
                seen_tl.add(doc['id'])
                triage_items.append(_external_timeline_triage_item(store, db, doc, outlets_pool=outlets_pool))

        for row in attention:
            _native_run_item(store, db, row, tl_docs.get(row.get('timeline_id')), charts=charts_by_run.get(row['id']),
                             outlets_pool=outlets_pool)
            for k in ('notification_route', 'agent_failures'):
                row.pop(k, None)
        for row in active_and_recent:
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
            topics_triage=triage_items,
            outlets=outlets_pool,
        )
