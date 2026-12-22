"""Read-only, compact monitoring overview. Never starts scripts or advances Runs."""
import json
import time
from loop_anything.runtime.model import Invalid, path
from loop_anything.runtime import work


RUN_STATUS = "CASE WHEN json_extract(document,'$.superseded_by') IS NOT NULL THEN 'continued' ELSE json_extract(document,'$.status') END"
RUN_GROUPS = {
    'active': "('running','paused')",
    'finished': "('completed','terminated','continued')",
}
VISIBLE_RUNS = " FROM runs WHERE json_extract(document,'$.archived_at') IS NULL"
RUN_ACTIVITY = "coalesce(json_extract(document,'$.last_activity_at'),json_extract(document,'$.created_at'))"
RUN_HEADER = """SELECT id,json_extract(document,'$.title') AS title,
    json_extract(document,'$.status') AS status,json_extract(document,'$.timeline_id') AS timeline_id,
    json_extract(document,'$.superseded_by') AS superseded_by,"""+RUN_ACTIVITY+" AS last_activity_at"
ATTENTION_COUNT = """(SELECT count(*) FROM timeline_parts WHERE run_id=runs.id AND section='tasks'
    AND json_extract(timeline_parts.document,'$.status') IN ('fault','stale','waiting_user')) AS attention_count"""


def data_state(m, now):
    if m.get('error'):return 'error'
    if not m.get('sample'):return 'empty'
    if m.get('status')=='unknown':return 'unknown'
    if m.get('status')=='stopped':return 'stopped'
    if m.get('status')!='completed' and now-m['sample']['at']>m['interval']*2+m['script']['script'].get('timeout',60):
        return 'stale'
    return 'fresh'


def run_charts(db, run):
    charts=[]
    for chart in db.execute("""
            SELECT v.name,json_extract(v.document,'$.at') AS at,
                   json_extract(v.document,'$.view.summary') AS summary,
                   json_extract(v.document,'$.view.series') AS series
            FROM observation_views v JOIN observations o ON o.run_id=v.run_id AND o.name=v.name WHERE v.run_id=?
            AND EXISTS (SELECT 1 FROM json_each(v.document,'$.view.series') l
                        WHERE json_array_length(l.value,'$.points')>0)
            ORDER BY v.name
            """,(run['id'],)):
        series=[line for line in json.loads(chart['series']) if line['points']]
        if series:
            charts.append(dict(run_id=run['id'],run_title=run['title'],timeline_id=run['timeline_id'],
                               name=chart['name'],at=chart['at'],summary=chart['summary'],series=series))
    return charts


def charts_for_run(store, run_id):
    with store.connection() as db:
        db.execute('BEGIN')
        run=db.execute(RUN_HEADER+" FROM runs WHERE id=?",(run_id,)).fetchone()
        if run is None:
            raise Invalid('Unknown Run')
        return run_charts(db,run)


WORKBENCH_EXTRA = """,coalesce(json_extract(runs.document,'$.created_by'),'') AS created_by,
    coalesce(json_extract(runs.document,'$.attention_error'),'') AS attention_error,
    coalesce(json_extract(runs.document,'$.agent_failures'),0) AS agent_failures,
    json_extract(runs.document,'$.notification_conversation_id') AS notification_conversation_id,
    coalesce(json_extract(runs.document,'$.settings.notification_route'),'') AS notification_route,
    (SELECT coalesce(nullif(json_extract(document,'$.name'),''),json_extract(document,'$.id'))
     FROM loop_definitions WHERE key=json_extract(runs.document,'$.loop_key')) AS loop_name,
    (SELECT json_extract(document,'$.state')
     FROM loop_definitions WHERE key=json_extract(runs.document,'$.loop_key')) AS state_def"""


def _primary_triage_tag(tags, owner=''):
    skip = {'外部伴随', 'companion', 'external', str(owner or '').strip().lower()}
    for t in (tags or []):
        if isinstance(t, str) and t.strip() and t.strip().lower() not in skip:
            return t.strip()
    return ''


def _topic_group_key(owner, tags):
    ptag = _primary_triage_tag(tags, owner=owner)
    if not ptag:
        return '', ''
    return f"{(str(owner or '').strip() or '_unsigned_').lower()}::{ptag.lower()}", ptag


def _companion_triage_item(c):
    top_anom_obj = c.get('top_anomaly') if isinstance(c.get('top_anomaly'), dict) else None
    top_anom_str = (
        str(top_anom_obj.get('root_cause') or top_anom_obj.get('message') or '').strip()
        if top_anom_obj
        else (str(c.get('top_anomaly') or '').strip())
    )
    vr = c.get('valid_rate')
    min_vr = c.get('min_valid_rate', 0.80)
    is_degraded = bool(vr is not None and float(vr) < float(min_vr))
    if not top_anom_str and is_degraded:
        top_anom_str = f"质量护栏越界: valid {round(float(vr) * 100, 1)}%"
    st = c.get('overall_status', 'pending')
    fs = c.get('five_state') or ('degraded' if is_degraded else ('completed' if st == 'completed' else 'healthy'))
    has_issue = bool(
        c.get('open_incident_count', 0) > 0
        or top_anom_str
        or is_degraded
        or fs in ('stopped', 'degraded', 'slow')
        or st in ('failed', 'incomplete', 'stalled')
        or (isinstance(c.get('health'), dict) and c['health'].get('normal') is False and st != 'waiting_primary')
    )
    if has_issue:
        bucket = 'attention'
    elif st == 'completed':
        bucket = 'completed'
    else:
        bucket = 'active'

    owner = c.get('owner', '')
    tags = c.get('tags') or []
    grp_key, ptag = _topic_group_key(owner, tags)
    subscribed = bool(c.get('subscribed'))
    blast_cnt = int(c.get('blast_radius') or 0)
    return {
        'id': c.get('timeline_id') or c['id'],
        'timeline_id': c.get('timeline_id') or '',
        'companion_id': c['id'],
        'active_run_id': None,
        'run_id': None,
        'source_kind': 'companion',
        'topic_kind': 'companion',
        'source_badge': '外部目录 · 只读',
        'read_only': True,
        'title': c.get('title') or c['id'],
        'loop_name': c.get('mode_label', '外部目录'),
        'owner': owner,
        'tags': tags,
        'primary_tag': ptag,
        'topic_group_key': grp_key,
        'urgency_bucket': bucket,
        'status': st,
        'overall_status': st,
        'five_state': fs,
        'state_label': c.get('state_label', ''),
        'stopped_seconds': int(c.get('stopped_seconds') or 0),
        'valid_rate': vr,
        'min_valid_rate': min_vr,
        'top_anomaly': top_anom_str,
        'blast_radius': {'blocked_downstream_count': blast_cnt, 'downstream_names': []},
        'north_star': c.get('north_star'),
        'latest_completion': c.get('latest_completion'),
        'progress_text': c.get('headline') or ((c.get('north_star') or {}).get('summary_text') or ''),
        'subscribed': subscribed,
        'bare_running_unsubscribed': bool(not subscribed and bucket in ('attention', 'active')),
        'subscription_label': c.get('subscription_label', ''),
        'subscription': c.get('subscription'),
        'last_activity_at': c.get('last_activity_at') or 0.0,
    }


def _native_run_triage_item(store, db, row, tl_doc):
    from loop_anything.runtime.notifications import outlet_info
    tl_doc = tl_doc or {}
    owner = str(tl_doc.get('owner') or row.get('created_by') or '').strip()
    tags = list(tl_doc.get('tags') or [])
    grp_key, ptag = _topic_group_key(owner, tags)

    raw_sub = tl_doc.get('subscription')
    if not isinstance(raw_sub, dict):
        conv_id = row.get('notification_conversation_id')
        n_rt = row.get('notification_route') or ''
        if conv_id and n_rt in ('', 'user', 'default'):
            raw_sub = {'route': f'conversation:{conv_id}', 'preset': 'core', 'morning_digest': True}
        elif n_rt and n_rt not in ('user', 'default'):
            raw_sub = {'route': n_rt, 'preset': 'core', 'morning_digest': True}
        else:
            raw_sub = {'route': '', 'preset': 'core', 'morning_digest': True}

    o_info = outlet_info(store, raw_sub.get('route', ''), _db=db)
    subscribed = bool(o_info.get('subscribed'))
    preset = 'stop_loss' if o_info.get('is_group') else ('stop_loss' if raw_sub.get('preset') == 'stop_loss' else 'core')
    sub_obj = {
        'route': o_info['route'],
        'preset': preset,
        'morning_digest': bool(raw_sub.get('morning_digest', True)),
        'subscribed': subscribed,
        'label': o_info.get('label', ''),
    }

    att_cnt = int(row.get('attention_count') or 0)
    att_err = str(row.get('attention_error') or '').strip()
    st = 'continued' if row.get('superseded_by') else row.get('status', 'running')
    top_anom = att_err or (f'{att_cnt} 项节点待排障或确认' if att_cnt > 0 else '')
    if not top_anom and st == 'paused' and int(row.get('agent_failures') or 0) >= 3:
        top_anom = 'Agent 连续异常已暂停'

    if top_anom or att_cnt > 0 or st in ('fault', 'unresolved'):
        bucket = 'attention'
        fs = 'stopped'
        st_lbl = '🔴 需介入排障'
    elif st in ('completed', 'terminated', 'continued'):
        bucket = 'completed'
        fs = 'completed'
        st_lbl = '✅ 已完成'
    else:
        bucket = 'active'
        fs = 'queued' if st == 'paused' else 'healthy'
        st_lbl = '⏳ 已暂停' if st == 'paused' else '🟢 健康推进'

    prog = str(row.get('latest_progress') or '').strip()
    row.update(
        owner=owner,
        tags=tags,
        topic_group_key=grp_key,
        urgency_bucket=bucket,
        subscribed=subscribed,
        subscription_label=o_info.get('label', ''),
        top_anomaly=top_anom,
    )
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
        'topic_group_key': grp_key,
        'urgency_bucket': bucket,
        'status': st,
        'overall_status': st,
        'five_state': fs,
        'state_label': st_lbl,
        'stopped_seconds': 0,
        'valid_rate': None,
        'min_valid_rate': 0.80,
        'top_anomaly': top_anom,
        'blast_radius': {'blocked_downstream_count': 0, 'downstream_names': []},
        'north_star': {'mode': 'research', 'summary_text': prog or (row.get('loop_name') or '托管 Loop 运行')} if prog else None,
        'progress_text': prog,
        'subscribed': subscribed,
        'bare_running_unsubscribed': bool(not subscribed and bucket in ('attention', 'active')),
        'subscription_label': o_info.get('label', ''),
        'subscription': sub_obj,
        'last_activity_at': row.get('last_activity_at') or 0.0,
    }


def workbench_runs(store):
    active=VISIBLE_RUNS+" AND ("+RUN_STATUS+") IN "+RUN_GROUPS['active']
    finished=VISIBLE_RUNS+" AND ("+RUN_STATUS+") IN "+RUN_GROUPS['finished']+" AND json_extract(runs.document,'$.superseded_by') IS NULL"
    with store.connection() as db:
        db.execute('BEGIN')
        header=RUN_HEADER+','+ATTENTION_COUNT+WORKBENCH_EXTRA
        total=db.execute("SELECT count(*)"+active).fetchone()[0]
        all_active=[dict(r) for r in db.execute(header+active+" ORDER BY last_activity_at DESC,id LIMIT 30")]
        attention=[dict(r) for r in db.execute(header+active+
            " AND attention_count>0 ORDER BY last_activity_at DESC,id LIMIT 8")]
        all_recent=[dict(r) for r in db.execute(RUN_HEADER+',0 AS attention_count'+WORKBENCH_EXTRA+finished+" ORDER BY last_activity_at DESC,id LIMIT 24")]
        from loop_anything.runtime import timelines, companion_watch
        tl_ids = {r['timeline_id'] for r in (all_active + attention + all_recent) if r.get('timeline_id')}
        tl_docs = {}
        if tl_ids:
            for trow in db.execute(
                "SELECT id, document FROM work_timelines WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(tl_ids)),),
            ):
                tl_docs[trow[0]] = json.loads(trow[1])

        for row in all_active + all_recent:
            state_def = row.pop('state_def', None)
            if row.get('timeline_id'):
                definition = json.loads(state_def) if isinstance(state_def, str) and state_def else None
                progress=timelines.latest_progress(db,row['timeline_id'],definition)
                if progress and progress.get('text') is not None:
                    row['latest_progress']=str(progress.get('text') or '')[:300]
        for row in attention:
            row.pop('state_def', None)

        companions = companion_watch.list_watches(store, compact=True, db=db)
        companion_tl_ids = {c['timeline_id'] for c in companions if c.get('timeline_id')}

        triage_items = [_companion_triage_item(c) for c in companions]
        seen_run_or_tl = set(companion_tl_ids)
        for row in all_active + all_recent:
            tl_id = row.get('timeline_id')
            item = _native_run_triage_item(store, db, row, tl_docs.get(tl_id))
            dedup_key = tl_id or row['id']
            if dedup_key not in seen_run_or_tl:
                seen_run_or_tl.add(dedup_key)
                triage_items.append(item)
        for row in attention:
            _native_run_triage_item(store, db, row, tl_docs.get(row.get('timeline_id')))
            for k in ('notification_conversation_id', 'notification_route', 'agent_failures'):
                row.pop(k, None)
        for row in all_active + all_recent:
            for k in ('notification_conversation_id', 'notification_route', 'agent_failures'):
                row.pop(k, None)

        bucket_rank = {'attention': 0, 'active': 1, 'completed': 2}
        triage_items.sort(key=lambda it: (bucket_rank.get(it['urgency_bucket'], 1), -(float(it.get('last_activity_at') or 0.0)), it['id']))

        current = all_active[:5]
        recent = all_recent[:4]
        active_charts=[]
        for row in current:
            for chart in run_charts(db,row):
                active_charts.append(chart)
                if len(active_charts)>=4:
                    break
            if len(active_charts)>=4:
                break
        from loop_anything.runtime.work_goals import need_summaries
        goal_count=db.execute("SELECT count(*) FROM work_objects WHERE kind='goal'").fetchone()[0]
        return dict(
            active=current,
            active_total=total,
            attention=attention[:4],
            recent=recent,
            active_charts=active_charts,
            goal_count=goal_count,
            goal_needs=need_summaries(db,limit=5),
            companions=companions,
            topics_triage=triage_items,
            outlets=companion_watch.available_outlets(store),
        )


def overview(store, offset=0, limit=20, run_group='', charts_only=False, include_charts=True, dashboard_only=False):
    if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=100:
        raise Invalid('Invalid Run page')
    if run_group not in ('','active','finished'):
        raise Invalid('Invalid Run monitoring group')
    if any(type(flag) is not bool for flag in (charts_only,include_charts,dashboard_only)):
        raise Invalid('Invalid monitoring projection')
    now=time.time()
    with store.connection() as db:
        db.execute('BEGIN')
        base=VISIBLE_RUNS
        if run_group:
            base+=" AND ("+RUN_STATUS+") IN "+RUN_GROUPS[run_group]
        if charts_only:
            base+=""" AND EXISTS (SELECT 1 FROM observation_views v JOIN observations o ON o.run_id=v.run_id AND o.name=v.name WHERE v.run_id=runs.id
                AND EXISTS (SELECT 1 FROM json_each(v.document,'$.view.series') l
                            WHERE json_array_length(l.value,'$.points')>0))"""
        counts={} if charts_only else {r[0]:r[1] for r in db.execute(
            "SELECT "+RUN_STATUS+",count(*)"+VISIBLE_RUNS+" GROUP BY 1")}
        total=db.execute('SELECT count(*)'+base).fetchone()[0] if run_group or charts_only else sum(counts.values())
        offset=min(offset,((max(total,1)-1)//limit)*limit)
        header=RUN_HEADER if charts_only else RUN_HEADER+','+ATTENTION_COUNT
        headers=db.execute(header+base+
            " ORDER BY CASE WHEN ("+RUN_STATUS+") IN "+RUN_GROUPS['active']+" THEN 0 ELSE 1 END,"
            "last_activity_at DESC,id LIMIT ? OFFSET ?",(limit,offset)).fetchall()
        run_rows=[];external=[];result_charts=[]
        for run in headers:
            if charts_only or include_charts:
                result_charts.extend(run_charts(db,run))
            if charts_only:
                run_rows.append({k:run[k] for k in ('id','status','superseded_by')})
                continue
            run_rows.append(dict(run))
            if dashboard_only:
                continue
            for observed in db.execute("""
                    SELECT t.item AS task_id,
                        json_extract(t.document,'$.spec.node') AS node,
                        json_extract(e.document,'$.status') AS status,
                        json_extract(e.document,'$.observation_error') AS error,
                        coalesce(json_extract(r.document,'$.retained_nodes.'||json_quote(json_extract(t.document,'$.spec.node'))||'.node.label'),
                                 json_extract(l.document,'$.nodes.'||json_quote(json_extract(t.document,'$.spec.node'))||'.label')) AS label,
                        coalesce(json_extract(r.document,'$.retained_nodes.'||json_quote(json_extract(t.document,'$.spec.node'))||'.node.readout'),
                                 json_extract(l.document,'$.nodes.'||json_quote(json_extract(t.document,'$.spec.node'))||'.readout')) AS readout,
                        json_extract(t.document,'$.spec.round') AS round,
                        json_extract(t.document,'$.spec.ref') AS ref,
                        json_extract(e.document,'$.external_id') AS external_id,
                        json_extract(e.document,'$.activity_progress') AS reading,
                        json_extract(e.document,'$.activity_progress_at') AS sampled_at,
                        json_extract(e.document,'$.started_at') AS started_at,
                        json_extract(e.document,'$.completed_at') AS completed_at
                    FROM timeline_parts t JOIN timeline_parts e ON e.run_id=t.run_id
                        AND e.section='attempts' AND e.item=json_extract(t.document,'$.execution_id')
                    JOIN runs r ON r.id=t.run_id
                    LEFT JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
                    WHERE t.run_id=? AND t.section='tasks'
                        AND json_extract(e.document,'$.implementation.kind')='external'
                    """,(run['id'],)):
                item=dict(observed,run_id=run['id'],run_title=run['title'])
                reading=json.loads(item.pop('reading') or '{}')
                item['readout']=json.loads(item['readout'] or '[]')
                item.update(business_status=reading.get('external_status'),phase=reading.get('phase'),
                            progress=reading.get('progress'),metrics=reading.get('metrics'))
                external.append(item)
        if charts_only:
            return dict(result_charts=result_charts,runs=run_rows,total_runs=total,offset=offset,limit=limit)
        monitors=[]
        for m in work.rows(db,'monitor'):
            visible=m.get('show_on_dashboard') is True
            if dashboard_only and not visible:
                continue
            script=m['script']['script']
            monitors.append(dict(id=m['id'],name=script.get('description') or m['script'].get('id') or m['id'],
                run_id=m.get('run_id'),script_id=m['script'].get('id'),script_revision=m['script'].get('revision'),
                status=m['status'],data_state=data_state(m,now),interval=m['interval'],
                sample=m.get('sample'),error=m.get('error'),parameters=m.get('parameters',{}),
                display=script.get('display'),metrics=script.get('metrics',[]),show_on_dashboard=visible))
        waits=[] if dashboard_only else [
            {k:w.get(k) for k in ('id','timeline_id','sources','condition','message','state','error','triggered_at')}
            for w in work.rows(db,'wait') if w['state'] in ('waiting','ready')]
        instance_counts={}
        for m in monitors:
            script_id=m['script_id']
            instance_counts[script_id]=instance_counts.get(script_id,0)+1
        scripts=[dict(id=s['id'],revision=s['revision'],description=s['script'].get('description',''),
                      parameter_schema=s['script'].get('parameter_schema',{}),
                      instances=instance_counts.get(s['id'],0))
                 for s in work.rows(db,'monitor_script') if not dashboard_only or s['id'] in instance_counts]
        return dict(at=now,counts=counts,runs=run_rows,total_runs=total,offset=offset,limit=limit,
                    monitors=monitors,external=external,result_charts=result_charts,waits=waits,scripts=scripts)


def history(store, monitor_id, limit=120, metric=None):
    if type(limit) is not int or not 1<=limit<=240:raise Invalid('History limit must be 1..240')
    with store.connection() as db:
        work.get(db,'monitor',monitor_id)
        samples=[json.loads(r[0]) for r in db.execute(
            'SELECT document FROM monitor_samples WHERE monitor_id=? ORDER BY sequence DESC LIMIT ?',(monitor_id,limit))]
        samples.reverse()
        if metric is not None:
            points = []
            for sample in samples:
                try:
                    value = path(sample['data'], metric) if not sample['error'] else None
                except (TypeError, KeyError, ValueError, IndexError):
                    value = None
                points.append({'at': sample['at'], 'value': value if type(value) in (float, int) else None})
            return {'monitor_id': monitor_id, 'metric': metric, 'points': points}
        return {'monitor_id':monitor_id,'samples':samples,'retention':240}


def record_sample(db, monitor_id, call_id, data, error):
    sample={'at':time.time(),'data':data,'error':error,'call_id':call_id}
    db.execute('INSERT OR IGNORE INTO monitor_samples(monitor_id,call_id,document) VALUES (?,?,?)',
               (monitor_id,call_id,json.dumps(sample,ensure_ascii=False)))
    db.execute('DELETE FROM monitor_samples WHERE monitor_id=? AND sequence NOT IN '
               '(SELECT sequence FROM monitor_samples WHERE monitor_id=? ORDER BY sequence DESC LIMIT 240)',
               (monitor_id,monitor_id))
