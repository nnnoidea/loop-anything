"""Read compact execution evidence for caller-selected Runs."""
import json
from collections import Counter, defaultdict
from statistics import median

from loop_anything.runtime.model import Invalid


def wall_seconds(intervals):
    """Elapsed time covered by measured attempts. Overlapping work counts once."""
    seconds, end = 0, 0
    for start, stop in sorted(intervals):
        seconds += max(0, stop - max(start, end))
        end = max(stop, end)
    return round(seconds, 2)


def read_attempt(store, run_id, execution_id):
    # The attempt PK resolves retries without opening the full Run or its command/prompt.
    fields=('task_id','node','attempt','status','created_at','started_at','completed_at','implementation_id',
            'error','observation_error','check_error_count','last_check_error','sources','record_refs','activity_progress','activity_progress_at')
    columns=','.join(f"json_extract(document,'$.{key}') AS {key}" for key in fields)
    with store.connection() as db:
        row=db.execute(f"SELECT {columns},json_extract(document,'$.implementation.kind') AS kind FROM timeline_parts WHERE run_id=? AND section='attempts' AND item=?",
                       (run_id,execution_id)).fetchone()
    if row is None:
        raise Invalid('Unknown execution in this Run')
    result=dict(row,run_id=run_id,execution_id=execution_id)
    for key in ('sources','record_refs','activity_progress'):
        if result[key] is not None:
            result[key]=json.loads(result[key])
    return result


def fields(*names):
    return {name: "json_extract(p.document,'$."+name+"')" for name in names}


# Each source exposes the facts it actually records. Filters and groupings use
# these same names, so a group can be opened with precisely the same selection.
PARTS = {
    'attempts': dict(fields('status','attempt','started_at','created_at','error','observation_error','task_id'),
                     execution_id='p.item', kind="json_extract(p.document,'$.implementation.kind')",
                     task_status="json_extract(t.document,'$.status')",
                     finished_at="coalesce(json_extract(p.document,'$.completed_at'),times.failed_at)",
                     submitted_at='times.submitted_at'),
    'tasks': dict(fields('status','budget_error'), task_id='p.item',
                  execution_id="json_extract(p.document,'$.execution_id')"),
    'history': dict(fields('kind','message','at'), execution_id="json_extract(p.document,'$.execution')",
                    event="json_extract(p.document,'$.detail.event')",
                    status="json_extract(p.document,'$.detail.to')",
                    subject="json_extract(p.document,'$.detail.name')",
                    reason="""coalesce(json_extract(p.document,'$.detail.detail.message'),
                        json_extract(p.document,'$.detail.error'))""",
                    diagnostic_snapshot="CASE WHEN json_extract(p.document,'$.kind')='diagnostics' THEN json_extract(p.document,'$.detail') END",
                    task_id="coalesce(json_extract(a.document,'$.task_id'),json_extract(p.document,'$.detail.task_id'))"),
    'notifications': dict(fields('status','error','task_id','execution_id')),
}
RUN_STATUS = "CASE WHEN json_extract(r.document,'$.superseded_by') IS NOT NULL THEN 'continued' ELSE json_extract(r.document,'$.status') END"


def projection(source):
    columns = dict(run_id='r.id', version="json_extract(l.document,'$.version')")
    joins = ''
    condition = ''
    if source == 'runs':
        columns.update(fact_id='r.id', status=RUN_STATUS, error="json_extract(r.document,'$.attention_error')",
                       created_at="json_extract(r.document,'$.created_at')")
    elif source == 'diagnostics':
        joins = "JOIN json_each(r.document,'$.diagnostics') d"
        columns.update(fact_id='CAST(d.key AS TEXT)', kind="json_extract(d.value,'$.kind')",
                       task_id="json_extract(d.value,'$.tasks')", detail='d.value')
    elif source == 'observations':
        joins = """JOIN (
            SELECT run_id,id,name,status,error,NULL AS at,NULL AS summary FROM observation_jobs
              WHERE run_id IN (SELECT value FROM json_each(:ids))
            UNION ALL SELECT run_id,job_id,name,'completed',NULL,
              json_extract(document,'$.at'),json_extract(document,'$.view.summary') FROM observation_views
              WHERE run_id IN (SELECT value FROM json_each(:ids))
        ) j ON j.run_id=r.id"""
        columns.update(fact_id='CAST(j.id AS TEXT)', subject='j.name', status='j.status',
                       reason='j.error', at='j.at', summary='j.summary')
    else:
        joins = "JOIN timeline_parts p ON p.run_id=r.id AND p.section='"+source+"'"
        columns.update(fact_id='p.item', **PARTS[source])
        if source == 'history':
            joins += """ LEFT JOIN timeline_parts a ON a.run_id=r.id AND a.section='attempts'
                         AND a.item=json_extract(p.document,'$.execution')"""
        if source in ('attempts','tasks','history'):
            node = {'attempts':"json_extract(p.document,'$.node')",'tasks':"json_extract(p.document,'$.spec.node')",
                    'history':"json_extract(a.document,'$.node')"}[source]
            cid = {'attempts':"json_extract(p.document,'$.contract_id')",'tasks':"json_extract(p.document,'$.contract_id')",
                   'history':"json_extract(a.document,'$.contract_id')"}[source]
            hc_base = "CASE WHEN "+cid+" IS NOT NULL THEN json_extract(r.document,'$.historical_contracts.'||json_quote("+cid+")"
            hc_key = hc_base+"||'.loop_key') END"
            hc_label = hc_base+"||'.node.label') END"
            hc_version = hc_base+"||'.loop_version') END"
            columns['node'] = node
            stamped = {'attempts':"json_extract(p.document,'$.loop_key')",'tasks':"json_extract(p.document,'$.loop_key')",
                       'history':"json_extract(a.document,'$.loop_key')"}[source]
            joins += " LEFT JOIN loop_definitions prior ON prior.key=coalesce("+hc_key+","+stamped+")"
            columns['label'] = (
                "CASE WHEN "+cid+" IS NOT NULL THEN coalesce("+hc_label+","+node+") "
                "ELSE coalesce(json_extract(l.document,'$.nodes.'||json_quote("+node+")||'.label'),"+node+") END"
            )
            columns['version'] = "coalesce(NULLIF("+hc_version+",''),json_extract(prior.document,'$.version'),json_extract(l.document,'$.version'))"
        if source == 'attempts':
            joins += """ LEFT JOIN timeline_parts t ON t.run_id=r.id AND t.section='tasks'
                         AND t.item=json_extract(p.document,'$.task_id')
                         LEFT JOIN times ON times.run_id=r.id AND times.execution_id=p.item"""
            condition = " AND json_type(p.document,'$.continuation_record_refs') IS NULL"
    sql = 'SELECT '+','.join(expr+' AS '+name for name,expr in columns.items())
    sql += " FROM runs r JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key') "+joins
    sql += ' WHERE r.id IN (SELECT value FROM json_each(:ids))'+condition
    return columns, sql


# Transitions contain the external submission and the end of failed attempts.
# Select only the requested Runs, including failures which later recovered.
TIMES = """times AS (
    SELECT run_id,json_extract(document,'$.execution') AS execution_id,
      min(CASE WHEN json_extract(document,'$.detail.event')='submitted'
               AND json_extract(document,'$.detail.accepted')=1
               AND json_extract(document,'$.detail.to') NOT IN ('fault','retry','agent')
               THEN json_extract(document,'$.at') END) AS submitted_at,
      min(CASE WHEN json_extract(document,'$.detail.to') IN ('fault','retry','agent')
                 OR json_extract(document,'$.detail.accepted')=0 THEN json_extract(document,'$.at') END) AS failed_at
    FROM timeline_parts WHERE section='history' AND run_id IN (SELECT value FROM json_each(:ids))
      AND json_extract(document,'$.kind')='transition' GROUP BY run_id,execution_id), """


class Median:
    def __init__(self):
        self.values = []

    def step(self, value):
        if value is not None:
            self.values.append(value)

    def finalize(self):
        return round(median(self.values), 2) if self.values else None


class RunWallTime:
    def __init__(self):
        self.spans = defaultdict(list)

    def step(self, run_id, start, stop):
        if start is not None and stop is not None and stop >= start:
            self.spans[run_id].append((start, stop))

    def finalize(self):
        if self.spans:
            return round(median(wall_seconds(spans) for spans in self.spans.values()), 2)


def query(store, run_ids, source, filters=None, group_by=None, order_by=None, descending=False, offset=0, limit=100):
    columns, sql = projection(source)
    params = dict(ids=json.dumps(run_ids), offset=offset, limit=limit+1)
    conditions = []
    for i, (field, value) in enumerate((filters or {}).items()):
        if field not in columns or isinstance(value, (list, dict)):
            raise Invalid('Filter by a scalar field from '+source+': '+', '.join(columns))
        param = 'f'+str(i)
        conditions.append(field+' IS :'+param)
        params[param] = value
    prefix = 'WITH '+(TIMES if source == 'attempts' else '')+'facts AS ('+sql+') '
    where = ' WHERE '+' AND '.join(conditions) if conditions else ''
    if group_by is None:
        select = 'SELECT * FROM facts'+where
        sortable = columns
        default_order = 'run_id,fact_id'
    else:
        if any(field not in columns for field in group_by):
            raise Invalid('Group by fields from '+source+': '+', '.join(columns))
        keys = ','.join(dict.fromkeys(group_by))
        measures = ['count(*) AS count','count(DISTINCT run_id) AS run_count']
        if source == 'attempts':
            duration = 'CASE WHEN finished_at>=started_at THEN finished_at-started_at END'
            measures += ['count('+duration+') AS measured','median('+duration+') AS median_seconds',
                         'max('+duration+') AS max_seconds','count(CASE WHEN attempt>1 THEN 1 END) AS retries',
                         'median(CASE WHEN finished_at>=submitted_at THEN finished_at-submitted_at END) AS median_external_seconds',
                         'run_wall(run_id,started_at,finished_at) AS median_run_wall_seconds']
        select = 'SELECT '+(keys+',' if keys else '')+','.join(measures)+' FROM facts'+where
        if keys:
            select += ' GROUP BY '+keys
        sortable = list(group_by)+[m.rsplit(' AS ',1)[1] for m in measures]
        default_order = 'count DESC'+(','+keys if keys else '')
    if order_by is not None and order_by not in sortable:
        raise Invalid('Order by a returned field: '+', '.join(sortable))
    order = order_by+(' DESC' if descending else ' ASC')+',' if order_by else ''
    select += ' ORDER BY '+order+default_order
    with store.connection() as db:
        db.execute('BEGIN')
        db.create_aggregate('median',1,Median)
        db.create_aggregate('run_wall',3,RunWallTime)
        found = {r[0] for r in db.execute('SELECT id FROM runs WHERE id IN (SELECT value FROM json_each(:ids))',params)}
        rows = [dict(row) for row in db.execute(prefix+select+' LIMIT :limit OFFSET :offset',params)]
        summary_extra = {}
        if source == 'runs' and offset == 0 and group_by is None:
            if filters:
                scoped_ids = [r[0] for r in db.execute(prefix + 'SELECT run_id FROM facts' + where, params)]
            else:
                scoped_ids = sorted(found)
            scoped_rows, _ = _resolve_target_runs(db, scoped_ids)
            summary_extra['version_efficiency'] = _version_efficiency_in_db(db, scoped_rows)
            summary_extra['route_graduation_hints'] = _route_graduation_hints_in_db(db, scoped_rows)['candidates']
    if group_by is None:
        for row in rows:
            for key in ('detail','diagnostic_snapshot'):
                if row.get(key) is not None:
                    row[key] = json.loads(row[key])
    return dict(source=source, fields=list(columns), items=rows[:limit],
                next_offset=offset+limit if len(rows)>limit else None, missing_run_ids=sorted(set(run_ids)-found),
                **summary_extra)


def _version_sort_key(version):
    text = str(version or '')
    if text.isdigit():
        return (0, int(text), text)
    return (1, 0, text)


def _resolve_target_runs(db, run_ids=None, *, loop_id=None):
    sql = (
        "SELECT r.id AS run_id, l.loop_id AS loop_id,"
        " coalesce(l.loop_name, l.loop_id) AS loop_name,"
        " l.version AS version,"
        " " + RUN_STATUS + " AS status,"
        " json_extract(r.document,'$.created_at') AS created_at,"
        " json_extract(r.document,'$.timeline_id') AS timeline_id"
        " FROM runs r JOIN loop_definition_meta l ON l.key=json_extract(r.document,'$.loop_key')"
    )
    where = []
    params = {}
    missing = []
    if run_ids is not None:
        if not isinstance(run_ids, list) or any(not isinstance(rid, str) or not rid for rid in run_ids):
            raise Invalid('run_ids must be an array of non-empty Run IDs')
        if not run_ids:
            return [], []
        where.append('r.id IN (SELECT value FROM json_each(:ids))')
        params['ids'] = json.dumps(run_ids)
    if loop_id is not None:
        if not isinstance(loop_id, str) or not loop_id.strip():
            raise Invalid('loop_id must be a non-empty string')
        where.append('l.loop_id=:loop_id')
        params['loop_id'] = loop_id.strip()
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY coalesce(created_at, 0) ASC, r.id ASC'
    rows = [dict(row) for row in db.execute(sql, params)]
    if run_ids is not None:
        found = {r['run_id'] for r in rows}
        if loop_id is None:
            missing = sorted(set(run_ids) - found)
        else:
            existing = {r[0] for r in db.execute('SELECT id FROM runs WHERE id IN (SELECT value FROM json_each(:ids))', {'ids': params['ids']})}
            missing = sorted(set(run_ids) - existing)
    return rows, missing


def _version_efficiency_in_db(db, run_rows):
    if not run_rows:
        return []
    ids_json = json.dumps([r['run_id'] for r in run_rows])
    task_rounds = defaultdict(set)
    cancelled_tasks = defaultdict(set)
    fault_tasks = defaultdict(set)
    for row in db.execute(
        "SELECT run_id, item AS task_id,"
        " json_extract(document,'$.status') AS status,"
        " json_extract(document,'$.spec.round') AS round_label"
        " FROM timeline_parts WHERE section='tasks' AND run_id IN (SELECT value FROM json_each(:ids))",
        {'ids': ids_json},
    ):
        rid = row['run_id']
        rlabel = row['round_label']
        if rlabel is not None and str(rlabel).strip():
            task_rounds[rid].add(str(rlabel).strip())
        if row['status'] == 'cancelled':
            cancelled_tasks[rid].add(row['task_id'])
        elif row['status'] == 'fault':
            fault_tasks[rid].add(row['task_id'])

    retries_by_run = defaultdict(int)
    failed_attempts_by_run = defaultdict(int)
    failed_attempt_tasks = defaultdict(set)
    cancelled_attempt_tasks = defaultdict(set)
    intervals_by_run = defaultdict(list)
    attempt_sql = (
        "WITH failed_times AS ("
        " SELECT run_id, json_extract(document,'$.execution') AS execution_id,"
        " min(json_extract(document,'$.at')) AS failed_at"
        " FROM timeline_parts WHERE section='history' AND run_id IN (SELECT value FROM json_each(:ids))"
        " AND json_extract(document,'$.kind')='transition'"
        " AND (json_extract(document,'$.detail.to') IN ('fault','retry','agent')"
        " OR json_extract(document,'$.detail.accepted')=0)"
        " GROUP BY run_id, execution_id) "
        "SELECT p.run_id, p.item AS execution_id,"
        " json_extract(p.document,'$.task_id') AS task_id,"
        " json_extract(p.document,'$.status') AS status,"
        " json_extract(p.document,'$.attempt') AS attempt,"
        " json_extract(p.document,'$.started_at') AS started_at,"
        " coalesce(json_extract(p.document,'$.completed_at'), failed_times.failed_at) AS finished_at"
        " FROM timeline_parts p"
        " LEFT JOIN failed_times ON failed_times.run_id=p.run_id AND failed_times.execution_id=p.item"
        " WHERE p.section='attempts' AND p.run_id IN (SELECT value FROM json_each(:ids))"
        " AND json_type(p.document,'$.continuation_record_refs') IS NULL"
    )
    for row in db.execute(attempt_sql, {'ids': ids_json}):
        rid = row['run_id']
        attempt_no = row['attempt'] or 1
        if attempt_no > 1:
            retries_by_run[rid] += 1
        status = row['status']
        if status == 'fault':
            failed_attempts_by_run[rid] += 1
            if row['task_id']:
                failed_attempt_tasks[rid].add(row['task_id'])
        elif status == 'cancelled' and row['task_id']:
            cancelled_attempt_tasks[rid].add(row['task_id'])
        start, stop = row['started_at'], row['finished_at']
        if start is not None and stop is not None and stop >= start:
            intervals_by_run[rid].append((start, stop))

    groups = defaultdict(list)
    group_names = {}
    for r in run_rows:
        key = (r['loop_id'], r['version'])
        groups[key].append(r)
        group_names[key] = r['loop_name']

    items = []
    for (loop_id, version), members in sorted(groups.items(), key=lambda kv: (kv[0][0] or '', _version_sort_key(kv[0][1]))):
        run_count = len(members)
        completed_count = sum(1 for m in members if m['status'] == 'completed')
        terminated_count = sum(1 for m in members if m['status'] == 'terminated')
        rounds_list = [len(task_rounds[m['run_id']]) for m in members]
        total_retries = sum(retries_by_run[m['run_id']] for m in members)
        failed_attempt_count = sum(failed_attempts_by_run[m['run_id']] for m in members)
        fault_task_count = sum(len(fault_tasks[m['run_id']]) for m in members)
        failure_count = sum(
            failed_attempts_by_run[m['run_id']] + len(fault_tasks[m['run_id']] - failed_attempt_tasks[m['run_id']])
            for m in members
        )
        cancelled_count = sum(
            len(cancelled_tasks[m['run_id']]) + len(cancelled_attempt_tasks[m['run_id']] - cancelled_tasks[m['run_id']])
            for m in members
        )
        run_walls = [wall_seconds(intervals_by_run[m['run_id']]) for m in members if intervals_by_run[m['run_id']]]
        items.append({
            'loop_id': loop_id,
            'loop_name': group_names[(loop_id, version)],
            'version': version,
            'run_count': run_count,
            'completed_count': completed_count,
            'completion_rate': round(completed_count / run_count, 4) if run_count else 0.0,
            'terminated_count': terminated_count,
            'median_rounds': round(median(rounds_list), 2) if rounds_list else None,
            'avg_rounds': round(sum(rounds_list) / run_count, 2) if run_count else None,
            'total_retries': total_retries,
            'cancelled_count': cancelled_count,
            'failure_count': failure_count,
            'failed_attempt_count': failed_attempt_count,
            'fault_task_count': fault_task_count,
            'median_wall_seconds': round(median(run_walls), 2) if run_walls else None,
            'avg_wall_seconds': round(sum(run_walls) / len(run_walls), 2) if run_walls else None,
        })
    return items


def version_efficiency(store, run_ids=None, *, loop_id=None):
    """Aggregate macro Loop efficiency metrics grouped by (loop_id, version)."""
    with store.connection() as db:
        db.execute('BEGIN')
        run_rows, missing = _resolve_target_runs(db, run_ids, loop_id=loop_id)
        versions = _version_efficiency_in_db(db, run_rows)
    return {'versions': versions, 'missing_run_ids': missing}


def _extract_decision_branch(decision_val):
    if isinstance(decision_val, str) and decision_val.strip():
        return decision_val.strip()
    if isinstance(decision_val, dict):
        for key in ('plan', 'next_node', 'target_node', 'next_step', 'branch', 'action', 'decision'):
            val = decision_val.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                for sub in ('plan', 'node', 'next_node', 'action', 'branch', 'name'):
                    sval = val.get(sub)
                    if isinstance(sval, str) and sval.strip():
                        return sval.strip()
    return None


def _max_and_trailing_streak(keys, target):
    best = 0
    cur = 0
    for k in keys:
        if k == target:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    trailing = 0
    for k in reversed(keys):
        if k == target:
            trailing += 1
        else:
            break
    return best, trailing


def _route_graduation_hints_in_db(db, run_rows, *, min_consistent=3, min_consistency_ratio=0.75):
    if type(min_consistent) is not int or min_consistent < 2:
        raise Invalid('min_consistent must be an integer >= 2')
    if type(min_consistency_ratio) not in (int, float) or not (0 < min_consistency_ratio <= 1.0):
        raise Invalid('min_consistency_ratio must be in (0, 1]')
    if not run_rows:
        return {
            'candidates': [],
            'route_receipts': [],
            'scanned_runs': 0,
            'scanned_decisions': 0,
            'min_consistent': min_consistent,
        }

    run_meta = {}
    timeline_by_run = {}
    for r in run_rows:
        rid = r['run_id']
        run_meta[rid] = r
        timeline_by_run[rid] = r.get('timeline_id') or ''

    ids_json = json.dumps(list(run_meta))
    tasks_by_run = defaultdict(dict)
    flow_tasks = []
    children_by_exec = defaultdict(list)
    children_by_parent = defaultdict(list)
    for row in db.execute(
        "SELECT run_id, document FROM timeline_parts WHERE section='tasks' AND run_id IN (SELECT value FROM json_each(:ids)) ORDER BY position ASC",
        {'ids': ids_json},
    ):
        rid = row['run_id']
        tdoc = json.loads(row['document'])
        tid = tdoc.get('id')
        if not tid:
            continue
        tasks_by_run[rid][tid] = tdoc
        origin = tdoc.get('origin') or {}
        spec = tdoc.get('spec') or {}
        is_flow = isinstance(origin.get('flow_agent'), dict) or spec.get('node') == '$flow_agent'
        if is_flow:
            flow_tasks.append((rid, tdoc))
        if tdoc.get('status') != 'cancelled' and spec.get('node') != '$flow_agent':
            agent_exec = origin.get('agent')
            orig_exec = origin.get('execution')
            if agent_exec:
                children_by_exec[(rid, agent_exec)].append(tdoc)
            if orig_exec and orig_exec != agent_exec:
                children_by_exec[(rid, orig_exec)].append(tdoc)
            if not agent_exec and not orig_exec:
                parent_val = tdoc.get('parent_id') or spec.get('parent_id')
                if parent_val:
                    children_by_parent[(rid, parent_val)].append(tdoc)

    attempts_by_run_id = defaultdict(dict)
    attempts_by_run_task = defaultdict(lambda: defaultdict(list))
    if flow_tasks:
        flow_run_ids = sorted({rid for rid, _ in flow_tasks})
        flow_exec_ids = sorted({t['execution_id'] for _, t in flow_tasks if t.get('execution_id')})
        flow_task_ids = sorted({t['id'] for _, t in flow_tasks})
        for row in db.execute(
            "SELECT run_id, document FROM timeline_parts WHERE section='attempts'"
            " AND run_id IN (SELECT value FROM json_each(:fids))"
            " AND (item IN (SELECT value FROM json_each(:eids))"
            "      OR json_extract(document,'$.task_id') IN (SELECT value FROM json_each(:tids)))"
            " ORDER BY position ASC",
            {'fids': json.dumps(flow_run_ids), 'eids': json.dumps(flow_exec_ids), 'tids': json.dumps(flow_task_ids)},
        ):
            adoc = json.loads(row['document'])
            aid = adoc.get('id')
            if aid:
                attempts_by_run_id[row['run_id']][aid] = adoc
            tid = adoc.get('task_id')
            if tid:
                attempts_by_run_task[row['run_id']][tid].append(adoc)

    plan_by_task = {}
    route_receipt_stats = {}
    history_flow_receipts = []
    for row in db.execute(
        "SELECT run_id, document FROM timeline_parts WHERE section='history'"
        " AND run_id IN (SELECT value FROM json_each(:ids))"
        " AND json_extract(document,'$.kind') IN ('route_fired', 'route_skipped', 'plan_built')"
        " ORDER BY position ASC",
        {'ids': ids_json},
    ):
        rid = row['run_id']
        hdoc = json.loads(row['document'])
        kind = hdoc.get('kind')
        det = hdoc.get('detail') or {}
        if kind == 'plan_built':
            pname = det.get('name')
            if isinstance(pname, str) and pname:
                for tid in (det.get('tasks') or []):
                    if isinstance(tid, str) and tid:
                        plan_by_task[(rid, tid)] = pname
        elif kind in ('route_fired', 'route_skipped'):
            src_task_id = det.get('task_id')
            src_task = tasks_by_run[rid].get(src_task_id) if src_task_id else None
            src_node = (src_task or {}).get('spec', {}).get('node') or det.get('node_id') or ''
            event = det.get('event') or 'completed'
            route_id = det.get('route_id') or ''
            is_flow = bool(det.get('flow_agent'))
            plan_name = det.get('plan')
            meta = run_meta[rid]
            skey = (meta['loop_id'], src_node, event, route_id, is_flow, plan_name or '')
            stat = route_receipt_stats.setdefault(skey, {
                'loop_id': meta['loop_id'],
                'loop_name': meta['loop_name'],
                'source_node': src_node,
                'event': event,
                'route_id': route_id,
                'flow_agent': is_flow,
                **({'plan': plan_name} if plan_name else {}),
                'fired_count': 0,
                'skipped_count': 0,
                '_runs': set(),
            })
            if kind == 'route_fired':
                stat['fired_count'] += 1
            else:
                stat['skipped_count'] += 1
            stat['_runs'].add(rid)
            if kind == 'route_fired' and is_flow:
                history_flow_receipts.append((rid, hdoc, src_node))

    # Optional fallback lookup for decision records committed to work_results (only when needed)
    needed_result_tids = set()
    needed_result_ids = set()
    for rid, task in flow_tasks:
        tl_id = timeline_by_run.get(rid, '')
        if not tl_id:
            continue
        exec_id = task.get('execution_id')
        attempt = attempts_by_run_id[rid].get(exec_id) if exec_id else None
        if attempt is None:
            task_attempts = attempts_by_run_task[rid].get(task['id']) or []
            completed_attempts = [a for a in task_attempts if a.get('status') == 'completed']
            attempt = completed_attempts[-1] if completed_attempts else (task_attempts[-1] if task_attempts else None)
        if ((attempt or {}).get('outputs') or {}).get('decision') is None:
            rec_id = (((task.get('spec') or {}).get('outputs') or {}).get('decision') or {}).get('id')
            if rec_id:
                needed_result_tids.add(tl_id)
                needed_result_ids.add(rec_id)
    results_by_tl_record = {}
    if needed_result_tids:
        for row in db.execute(
            "SELECT timeline_id, id, document FROM work_results"
            " WHERE timeline_id IN (SELECT value FROM json_each(:tids))"
            " AND id IN (SELECT value FROM json_each(:rids)) ORDER BY revision ASC",
            {'tids': json.dumps(sorted(needed_result_tids)), 'rids': json.dumps(sorted(needed_result_ids))},
        ):
            rdoc = json.loads(row['document'])
            results_by_tl_record[(row['timeline_id'], row['id'])] = rdoc.get('value')

    observations_by_key = defaultdict(list)
    seen_flow_task_ids = set()

    for rid, task in flow_tasks:
        tasks_map = tasks_by_run[rid]
        meta = run_meta[rid]
        tl_id = timeline_by_run.get(rid, '')
        origin = task.get('origin') or {}
        trigger = origin.get('flow_agent') if isinstance(origin.get('flow_agent'), dict) else None
        spec = task.get('spec') or {}
        if trigger is None:
            trigger = (spec.get('inputs') or {}).get('trigger', {}).get('literal')
            if not isinstance(trigger, dict):
                trigger = {}
        task_id = task['id']
        seen_flow_task_ids.add((rid, task_id))
        exec_id = task.get('execution_id')
        attempt = attempts_by_run_id[rid].get(exec_id) if exec_id else None
        if attempt is None:
            task_attempts = attempts_by_run_task[rid].get(task_id) or []
            completed_attempts = [a for a in task_attempts if a.get('status') == 'completed']
            attempt = completed_attempts[-1] if completed_attempts else (task_attempts[-1] if task_attempts else None)
            if attempt and not exec_id:
                exec_id = attempt.get('id')
        if task.get('status') != 'completed' and not (attempt and attempt.get('status') == 'completed'):
            continue

        src_node_raw = trigger.get('node_id')
        if not src_node_raw and trigger.get('task_id') in tasks_map:
            src_node_raw = (tasks_map[trigger['task_id']].get('spec') or {}).get('node')
        src_node = src_node_raw or ''
        event = trigger.get('event') or 'completed'
        route_id = trigger.get('route_id') or origin.get('route_id') or ''

        # Collect downstream tasks planned by this decision in O(children)
        planned = []
        seen_planned = {task_id}
        if exec_id:
            for cand in children_by_exec.get((rid, exec_id), ()):
                if cand['id'] not in seen_planned:
                    seen_planned.add(cand['id'])
                    planned.append(cand)
        for cand in children_by_parent.get((rid, task_id), ()):
            if cand['id'] not in seen_planned:
                seen_planned.add(cand['id'])
                planned.append(cand)

        planned_plans = sorted({
            p for p in (
                plan_by_task.get((rid, t['id'])) or (t.get('origin') or {}).get('plan')
                for t in planned
            )
            if isinstance(p, str) and p
        })
        planned_nodes = sorted({
            (t.get('spec') or {}).get('node')
            for t in planned
            if (t.get('spec') or {}).get('node')
        })
        decision_val = ((attempt or {}).get('outputs') or {}).get('decision')
        if decision_val is None and tl_id:
            rec_id = ((spec.get('outputs') or {}).get('decision') or {}).get('id')
            if rec_id:
                decision_val = results_by_tl_record.get((tl_id, rec_id))
        branch_hint = _extract_decision_branch(decision_val)

        if planned_plans:
            action_kind = 'plan'
            action_key = ('plan', tuple(planned_plans), tuple(planned_nodes))
            next_action = planned_plans[0] if len(planned_plans) == 1 else '+'.join(planned_plans)
        elif planned_nodes:
            action_kind = 'nodes'
            action_key = ('nodes', tuple(planned_nodes))
            next_action = planned_nodes[0] if len(planned_nodes) == 1 else '+'.join(planned_nodes)
        elif branch_hint:
            action_kind = 'decision'
            action_key = ('decision', branch_hint.casefold())
            next_action = branch_hint
        else:
            action_kind = 'noop'
            action_key = ('noop',)
            next_action = 'stop'

        at = (
            (attempt or {}).get('completed_at')
            or (attempt or {}).get('started_at')
            or task.get('created_at')
            or meta.get('created_at')
            or 0
        )
        observations_by_key[(meta['loop_id'], src_node, event, route_id)].append({
            'run_id': rid,
            'loop_name': meta['loop_name'],
            'source_task_id': trigger.get('task_id'),
            'decision_task_id': task_id,
            'execution_id': exec_id,
            'at': at,
            'run_created_at': meta.get('created_at') or 0,
            'action_kind': action_kind,
            'action_key': action_key,
            'next_action': next_action,
            'planned_plans': planned_plans,
            'planned_nodes': planned_nodes,
        })

    # Also support standalone flow_agent route_fired receipts that embed a next_action/decision without a task row
    for rid, hdoc, src_node in history_flow_receipts:
        det = hdoc.get('detail') or {}
        batch_tids = [tid for b in (det.get('batches') or []) for tid in (b.get('task_ids') or [])]
        if any((rid, tid) in seen_flow_task_ids for tid in batch_tids):
            continue
        branch_hint = _extract_decision_branch(det.get('decision') or det.get('next_action') or det.get('branch'))
        if not branch_hint:
            continue
        meta = run_meta[rid]
        event = det.get('event') or 'completed'
        route_id = det.get('route_id') or ''
        observations_by_key[(meta['loop_id'], src_node, event, route_id)].append({
            'run_id': rid,
            'loop_name': meta['loop_name'],
            'source_task_id': det.get('task_id'),
            'decision_task_id': batch_tids[0] if batch_tids else None,
            'execution_id': hdoc.get('execution'),
            'at': hdoc.get('at') or meta.get('created_at') or 0,
            'run_created_at': meta.get('created_at') or 0,
            'action_kind': 'decision',
            'action_key': ('decision', branch_hint.casefold()),
            'next_action': branch_hint,
            'planned_plans': [],
            'planned_nodes': [],
        })

    scanned_decisions = sum(len(v) for v in observations_by_key.values())
    candidates = []
    for (loop_id, src_node, event, route_id), obs_list in observations_by_key.items():
        obs_list.sort(key=lambda o: (o['at'], o['run_created_at'], o['run_id'], o.get('decision_task_id') or ''))
        counts = Counter(o['action_key'] for o in obs_list)
        last_index = {}
        for idx, o in enumerate(obs_list):
            last_index[o['action_key']] = idx
        dominant_key, dominant_count = max(counts.items(), key=lambda kv: (kv[1], last_index[kv[0]]))
        total_count = len(obs_list)
        ratio = dominant_count / total_count
        keys_seq = [o['action_key'] for o in obs_list]
        max_consec, trailing_consec = _max_and_trailing_streak(keys_seq, dominant_key)
        if not (max_consec >= min_consistent or (dominant_count >= min_consistent and ratio >= min_consistency_ratio)):
            continue
        matching = [o for o in obs_list if o['action_key'] == dominant_key]
        rep = matching[-1]
        suggested_id = route_id or f'auto-{src_node or "node"}-{event}'
        if rep['action_kind'] == 'plan' and len(rep['planned_plans']) == 1:
            suggested_route = {
                'id': suggested_id,
                'event': event,
                'plan': rep['planned_plans'][0],
                'values': {},
            }
        elif rep['action_kind'] == 'nodes':
            suggested_route = {
                'id': suggested_id,
                'event': event,
                'plan': 'auto_' + '_'.join(rep['planned_nodes']),
                'values': {},
            }
        else:
            suggested_route = {
                'id': suggested_id,
                'event': event,
                'plan': 'auto_' + str(rep['next_action']).replace(' ', '_'),
                'values': {},
            }
        distinct_runs = sorted({o['run_id'] for o in matching})
        candidates.append({
            'loop_id': loop_id,
            'loop_name': rep['loop_name'],
            'source_node': src_node,
            'event': event,
            'route_id': route_id,
            'replaces_flow_agent_route': route_id or None,
            'decision_count': total_count,
            'consistent_count': dominant_count,
            'max_consecutive': max_consec,
            'trailing_consecutive': trailing_consec,
            'consistency_ratio': round(ratio, 4),
            'run_count': len(distinct_runs),
            'run_ids': distinct_runs,
            'action_kind': rep['action_kind'],
            'next_action': rep['next_action'],
            'planned_plans': list(rep['planned_plans']),
            'planned_nodes': list(rep['planned_nodes']),
            'target_nodes': list(rep['planned_nodes']),
            'suggested_route': suggested_route,
            'sample_decisions': [
                {
                    'run_id': o['run_id'],
                    'source_task_id': o['source_task_id'],
                    'decision_task_id': o['decision_task_id'],
                    'execution_id': o['execution_id'],
                }
                for o in matching[-5:]
            ],
        })

    candidates.sort(key=lambda c: (-c['consistent_count'], -c['consistency_ratio'], c['loop_id'] or '', c['source_node'] or '', c['event'] or '', c['route_id'] or ''))
    receipts_summary = []
    for stat in sorted(route_receipt_stats.values(), key=lambda s: (-s['fired_count'], s['loop_id'] or '', s['source_node'] or '', s['route_id'] or '')):
        entry = {k: v for k, v in stat.items() if k != '_runs'}
        entry['run_count'] = len(stat['_runs'])
        receipts_summary.append(entry)

    return {
        'candidates': candidates,
        'route_receipts': receipts_summary,
        'scanned_runs': len(run_rows),
        'scanned_decisions': scanned_decisions,
        'min_consistent': min_consistent,
    }


def route_graduation_hints(store, run_ids=None, *, loop_id=None, min_consistent=3, min_consistency_ratio=0.75):
    """Scan historical flow_decisions and route_receipts to surface Agent-to-rule graduation candidates."""
    with store.connection() as db:
        db.execute('BEGIN')
        run_rows, missing = _resolve_target_runs(db, run_ids, loop_id=loop_id)
        report = _route_graduation_hints_in_db(
            db, run_rows, min_consistent=min_consistent, min_consistency_ratio=min_consistency_ratio,
        )
    report['missing_run_ids'] = missing
    return report


def loop_optimization_summary(store, run_ids=None, *, loop_id=None, min_consistent=3, min_consistency_ratio=0.75):
    """Combine Loop-version macro efficiency metrics and route-graduation hints in one read transaction."""
    with store.connection() as db:
        db.execute('BEGIN')
        run_rows, missing = _resolve_target_runs(db, run_ids, loop_id=loop_id)
        versions = _version_efficiency_in_db(db, run_rows)
        graduation = _route_graduation_hints_in_db(
            db, run_rows, min_consistent=min_consistent, min_consistency_ratio=min_consistency_ratio,
        )
    return {
        'versions': versions,
        'route_graduation': graduation,
        'missing_run_ids': missing,
    }
