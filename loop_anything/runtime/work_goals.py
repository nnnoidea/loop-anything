"""Shared goals, contributions and explicit requests, independent of Run execution."""
import time
import json

from loop_anything.runtime import events, timelines, work
from loop_anything.runtime.model import Conflict, Invalid, digest


def related(db, kind, field, value):
    return [json.loads(row[0]) for row in db.execute(
        'SELECT document FROM work_objects WHERE kind=? AND json_extract(document,?)=? ORDER BY rowid',
        (kind, '$.' + field, value))]


def lineage(db, goal):
    parents = [goal]
    while parents[-1].get('parent_goal_id'):
        parents.append(work.get(db, 'goal', parents[-1]['parent_goal_id']))
    return list(reversed(parents))


def for_timeline(db, timeline_id):
    linked = db.execute("""SELECT document FROM work_objects WHERE kind='goal' AND EXISTS (
        SELECT 1 FROM json_each(document,'$.timeline_ids') WHERE value=?) ORDER BY rowid""", (timeline_id,))
    goals = []
    for row in linked:
        path = [{k:level[k] for k in ('id','title','objective','constraints')}
                for level in lineage(db,json.loads(row[0]))]
        goals.append(dict(path[-1],ancestors=path[:-1]))
    return goals


def is_need_open(card):
    return card.get('status') not in ('resolved', 'withdrawn') and card.get('report') is None


def latest_composite_result(results, root_id):
    composites = [r for r in results
                  if r.get('goal_id') == root_id and r.get('kind', 'result') == 'result' and r.get('source_result_ids')]
    if not composites:
        return None
    return max(enumerate(composites), key=lambda pair: (pair[1].get('at') or 0, pair[0]))[1]


_ACTIVE_COMPANION_STATUSES = frozenset({
    'running', 'in_progress', 'executing', 'training', 'stalled', 'incomplete',
})


def _timeline_running_map(db, timeline_ids):
    ids = list(dict.fromkeys(t for t in timeline_ids if t))
    if not ids:
        return {}
    rows = db.execute("""SELECT w.id AS timeline_id,
        json_extract(r.document,'$.status') AS run_status,
        json_extract(r.document,'$.superseded_by') AS superseded_by,
        json_extract(c.document,'$.status') AS comp_status,
        json_extract(c.document,'$.dormant') AS comp_dormant,
        json_extract(c.document,'$.snapshot.overall_status') AS comp_overall
        FROM work_timelines w
        LEFT JOIN runs r ON r.id=json_extract(w.document,'$.active_run_id')
        LEFT JOIN work_objects c ON c.kind='companion' AND c.id=json_extract(w.document,'$.companion_id')
        WHERE w.id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),)).fetchall()
    out = {}
    for row in rows:
        native_running = (row['run_status'] == 'running' and row['superseded_by'] is None)
        comp_running = (
            row['comp_status'] == 'watching'
            and not bool(row['comp_dormant'])
            and row['comp_overall'] in _ACTIVE_COMPANION_STATUSES
        )
        out[row['timeline_id']] = bool(native_running or comp_running)
    return out


def derive_status(goal, *, needs_by_goal, results_by_goal, merged_result_ids, running_timelines):
    gid = goal['id']
    if any(is_need_open(n) for n in needs_by_goal.get(gid, ())):
        return 'blocked'
    goal_results = [r for r in results_by_goal.get(gid, ()) if r.get('kind', 'result') == 'result']
    if any(r['id'] in merged_result_ids for r in goal_results):
        return 'merged'
    if goal_results:
        return 'ready'
    if any(running_timelines.get(tid, False) for tid in goal.get('timeline_ids', ())):
        return 'running'
    return 'todo'


def summarize_counts(statuses):
    counts = {'blocked': 0, 'running': 0, 'ready': 0, 'merged': 0, 'todo': 0, 'total': len(statuses)}
    for st in statuses:
        counts[st] = counts.get(st, 0) + 1
    return counts


def _tree_status_context(db, goals, results=None, needs=None):
    if results is None:
        results = work.rows(db, 'goal_result')
    if needs is None:
        needs = need_summaries(db)
    needs_by_goal = {}
    for n in needs:
        needs_by_goal.setdefault(n['goal_id'], []).append(n)
    results_by_goal = {}
    results_by_root = {}
    for r in results:
        results_by_goal.setdefault(r['goal_id'], []).append(r)
        results_by_root.setdefault(r['root_id'], []).append(r)
    merged_by_root = {}
    for root_id, items in results_by_root.items():
        comp = latest_composite_result(items, root_id)
        merged_by_root[root_id] = set(comp.get('source_result_ids', ())) if comp else set()
    all_tids = [tid for g in goals for tid in g.get('timeline_ids', ())]
    running_timelines = _timeline_running_map(db, all_tids)
    return needs_by_goal, results_by_goal, merged_by_root, running_timelines


def _annotate_goal_with_children(goal, children, ctx):
    needs_by_goal, results_by_goal, merged_by_root, running_timelines = ctx
    merged_ids = merged_by_root.get(goal['root_id'], set())
    own_status = derive_status(goal, needs_by_goal=needs_by_goal, results_by_goal=results_by_goal,
                               merged_result_ids=merged_ids, running_timelines=running_timelines)
    for child in children:
        child['derived_status'] = derive_status(
            child, needs_by_goal=needs_by_goal, results_by_goal=results_by_goal,
            merged_result_ids=merged_by_root.get(child['root_id'], set()), running_timelines=running_timelines)
    goal['child_count'] = len(children)
    if children:
        counts = summarize_counts([c['derived_status'] for c in children])
        goal['counts'] = counts
        if own_status == 'blocked' or counts['blocked'] > 0:
            goal['derived_status'] = 'blocked'
        elif counts['running'] > 0 or own_status == 'running':
            goal['derived_status'] = 'running'
        elif counts['total'] > 0 and counts['merged'] == counts['total']:
            goal['derived_status'] = 'merged'
        elif counts['ready'] + counts['merged'] > 0 or own_status in ('ready', 'merged'):
            goal['derived_status'] = 'ready'
        else:
            goal['derived_status'] = 'todo'
    else:
        goal['derived_status'] = own_status
        goal['counts'] = summarize_counts([own_status])
    return goal


def hydrated_timelines(db, timeline_ids):
    linked = [timelines.get(db, ident) for ident in timeline_ids]
    timelines.mark_duplicate_titles(db, linked)
    for timeline in linked:
        timeline['activity'] = timeline_activity(db, timeline)
        timeline['outputs'] = timeline_outputs_in_db(db, timeline['id'], timeline)
    return linked


def goal_list(store, include_needs=False):
    with store.connection() as db:
        db.execute('BEGIN')
        goals = work.rows(db, 'goal')
        needs = need_summaries(db)
        ctx = _tree_status_context(db, goals, needs=needs)
        children_by_parent = {}
        for g in goals:
            if g.get('parent_goal_id'):
                children_by_parent.setdefault(g['parent_goal_id'], []).append(g)
        for g in goals:
            if not g.get('parent_goal_id'):
                _annotate_goal_with_children(g, children_by_parent.get(g['id'], []), ctx)
            else:
                g.setdefault('derived_status', derive_status(
                    g, needs_by_goal=ctx[0], results_by_goal=ctx[1],
                    merged_result_ids=ctx[2].get(g['root_id'], set()), running_timelines=ctx[3]))
                g['child_count'] = len(children_by_parent.get(g['id'], []))
        result = {'goals': goals}
        if include_needs:
            result['needs'] = needs
        return result


def read_goal(store, goal_id):
    with store.connection() as db:
        db.execute('BEGIN')
        goal = work.get(db, 'goal', goal_id)
        parents = lineage(db, goal)
        tree_goals = [dict(row) for row in db.execute("""SELECT id, json_extract(document,'$.title') AS title,
            json_extract(document,'$.parent_goal_id') AS parent_goal_id FROM work_objects
            WHERE kind='goal' AND json_extract(document,'$.root_id')=? ORDER BY rowid""", (goal['root_id'],))]
        results = related(db, 'goal_result', 'root_id', goal['root_id'])
        needs = need_summaries(db, root_id=goal['root_id'])
        notices = [json.loads(r[0]) for r in db.execute("""SELECT n.document FROM work_objects n
            JOIN work_objects g ON g.kind='goal' AND g.id=json_extract(n.document,'$.goal_id')
            WHERE n.kind='goal_notice' AND json_extract(g.document,'$.root_id')=? ORDER BY n.rowid""",
            (goal['root_id'],))]
        children = related(db, 'goal', 'parent_goal_id', goal_id)
        ctx = _tree_status_context(db, [goal, *children], results=results, needs=needs)
        _annotate_goal_with_children(goal, children, ctx)
        linked = hydrated_timelines(db, goal['timeline_ids'])
        for child in children:
            child['timelines'] = hydrated_timelines(db, child.get('timeline_ids', []))
        return dict(goal=goal, ancestors=parents[:-1], tree_goals=tree_goals, goals=children,
                    timelines=linked,
                    results=results, needs=needs,
                    notices=[{k: n[k] for k in ('id', 'goal_id', 'need_id', 'route', 'status', 'error', 'revision') if k in n}
                             for n in notices])


def needs_board(store):
    with store.connection() as db:
        db.execute('BEGIN')
        goals = [dict(r) for r in db.execute("""SELECT id, json_extract(document,'$.title') AS title,
            json_extract(document,'$.parent_goal_id') AS parent_goal_id FROM work_objects WHERE kind='goal' ORDER BY rowid""")]
        return dict(needs=need_summaries(db), goals=goals)


def output_report(db, target):
    """A receipt for an immutable output; preserve the producer's own conclusion."""
    row = db.execute("""SELECT json_extract(document,'$.at') AS at,
        json_extract(document,'$.source_run_id') AS run_id,json_extract(document,'$.tasks') AS task_id,
        CASE WHEN json_type(document,'$.value.status')='text' THEN json_extract(document,'$.value.status') END AS status,
        substr(coalesce(nullif(json_extract(document,'$.summary'),''),
                        CASE WHEN json_type(document,'$.value.summary')='text' THEN json_extract(document,'$.value.summary') END,
                        CASE json_type(document,'$.value') WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' END,
                        CASE WHEN json_type(document,'$.value') IN ('text','integer','real')
                             THEN json_extract(document,'$.value') END),1,300) AS summary,
        CASE WHEN json_type(document,'$.value.result_ref')='text' THEN json_extract(document,'$.value.result_ref') END AS result_ref,
        CASE WHEN json_type(document,'$.value.artifacts')='array' THEN json_extract(document,'$.value.artifacts') END AS artifacts
        FROM work_results WHERE timeline_id=? AND id=? AND revision=?""",
        (target['timeline_id'],target['id'],target['revision'])).fetchone()
    if row is None:
        return None
    report = {key:row[key] for key in ('at','run_id','task_id','status','summary') if row[key] is not None}
    # Only explicit references are locations. Other Loop-specific values remain in the full record.
    if row['artifacts'] is not None or row['result_ref'] is not None:
        artifacts = json.loads(row['artifacts']) if row['artifacts'] is not None else []
        references = [row['result_ref'], *artifacts]
        locations = list(dict.fromkeys(v for v in references if isinstance(v,str) and v.strip()))
        if locations or not artifacts:
            report['locations'] = locations[:5]
    return report


def recent_timeline_progress(db, timeline):
    progress = timelines.latest_progress(db,timeline['id'],timeline.get('state_definition'))
    progress = dict(at=progress['at'],text=progress['text'][:300]) if progress else None
    # Members can also post an update from the goal page and attach it to this Timeline.
    posted = db.execute("""SELECT json_extract(document,'$.at') AS at,
        substr(json_extract(document,'$.summary'),1,300) AS text,json_extract(document,'$.author') AS author,
        json_extract(document,'$.goal_id') AS goal_id FROM work_objects
        WHERE kind='goal_result' AND json_extract(document,'$.timeline_id')=?
        ORDER BY at DESC,rowid DESC LIMIT 1""", (timeline['id'],)).fetchone()
    if posted and (not progress or posted['at']>=(progress['at'] or 0)):
        progress = dict(posted)
    if not progress and timeline.get('north_star_summary'):
        ns_text = str(timeline['north_star_summary']).strip()
        if ns_text:
            progress = dict(at=timeline.get('updated_at') or timeline.get('created_at'), text=ns_text[:300])
    return dict(progress,scope='timeline') if progress else None


def timeline_activity(db, timeline):
    run_id = timeline.get('active_run_id')
    run = db.execute("SELECT json_extract(document,'$.status') FROM runs WHERE id=?", (run_id,)).fetchone() if run_id else None
    run_status = run[0] if run else None
    if not run_id and timeline.get('companion_id'):
        comp_row = db.execute(
            "SELECT document FROM work_objects WHERE kind='companion' AND id=?",
            (timeline['companion_id'],),
        ).fetchone()
        if comp_row:
            comp = json.loads(comp_row[0])
            c_status = comp.get('status')
            c_dormant = bool(comp.get('dormant'))
            overall = ((comp.get('snapshot') or {}).get('overall_status'))
            if c_status == 'paused':
                run_status = 'paused'
            elif overall == 'completed':
                run_status = 'completed'
            elif c_status == 'watching' and not c_dormant and overall in _ACTIVE_COMPANION_STATUSES:
                run_status = 'running'
            elif c_dormant:
                run_status = 'paused'
    return dict(run_id=run_id,run_status=run_status,progress=recent_timeline_progress(db,timeline))


def current_producer(db, target):
    """Find the current Run and the task declaring this exact output version."""
    return db.execute("""SELECT r.id AS run_id,json_extract(r.document,'$.status') AS run_status,
        task.item AS task_id,json_extract(task.document,'$.status') AS task_status,
        json_extract(task.document,'$.execution_id') AS execution_id
        FROM work_timelines w JOIN runs r ON r.id=json_extract(w.document,'$.active_run_id')
        LEFT JOIN timeline_parts task ON task.run_id=r.id AND task.section='tasks' AND EXISTS (
            SELECT 1 FROM json_each(task.document,'$.spec.outputs') port
            WHERE json_extract(port.value,'$.id')=?
              AND coalesce(json_extract(port.value,'$.expected_revision'),0)+1=?)
        WHERE w.id=? ORDER BY task_status IN ('cancelled','stale','skipped'),task.position DESC LIMIT 1""",
        (target['id'],target['revision'],target['timeline_id'])).fetchone()


def upstream_progress(db, target, producer):
    timeline = timelines.get(db,target['timeline_id'])
    source = dict(title=timeline['title'] or timeline['objective'] or timeline['id'],
                  run_id=producer['run_id'] if producer else None,
                  run_status=producer['run_status'] if producer else None,task=None,progress=None)
    if producer and producer['task_id']:
        task = dict(id=producer['task_id'],status=producer['task_status'],error=None)
        source['task'] = task
        attempt = db.execute("""SELECT json_extract(document,'$.activity_progress') AS activity,
            json_extract(document,'$.activity_progress_at') AS at,
            substr(coalesce(json_extract(document,'$.error'),json_extract(document,'$.observation_error')),1,300) AS error
            FROM timeline_parts WHERE run_id=? AND section='attempts' AND item=?""",
            (producer['run_id'],producer['execution_id'])).fetchone()
        if attempt:
            task['error'] = attempt['error']
            if attempt['activity'] and attempt['at']:
                activity = json.loads(attempt['activity'])
                metrics = activity.get('metrics')
                text = ' · '.join(filter(None,(timelines.state_preview(activity),
                                  timelines.state_preview(metrics) if isinstance(metrics,dict) else '')))
                if text:
                    source['progress'] = dict(scope='task',at=attempt['at'],text=text[:300])
    if source['progress'] is None:
        source['progress'] = recent_timeline_progress(db,timeline)
    return source


def need_summaries(db, *, goal_id=None, root_id=None, consumer_timeline_id=None, limit=None):
    query = """SELECT n.document, json_extract(g.document,'$.title') AS goal_title FROM work_objects n
        JOIN work_objects g ON g.kind='goal' AND g.id=json_extract(n.document,'$.goal_id')
        WHERE n.kind='need'"""
    args = []
    if goal_id:
        query += " AND g.id=?"
        args.append(goal_id)
    if root_id:
        query += " AND json_extract(g.document,'$.root_id')=?"
        args.append(root_id)
    if consumer_timeline_id:
        query += " AND json_extract(n.document,'$.consumer_timeline_id')=?"
        args.append(consumer_timeline_id)
    query += " ORDER BY json_extract(n.document,'$.updated_at') DESC, n.id"
    if limit is not None:
        query += ' LIMIT ?'
        args.append(limit)
    cards = []
    for document, title in db.execute(query, args):
        need = json.loads(document)
        card = {k:need[k] for k in ('id','goal_id','requester','text','status','revision','updated_at')}
        card.update(goal_title=title, target=need.get('target'))
        if need.get('resolution'):
            card['resolution'] = need['resolution']
        if need.get('consumer_timeline_id'):
            card['consumer_timeline_id'] = need['consumer_timeline_id']
        closed = need['status'] in ('resolved', 'withdrawn')
        if card['target']:
            card['report'] = output_report(db,card['target'])
            if not closed:
                card['status'] = 'reported' if card['report'] is not None else 'waiting'
            if consumer_timeline_id or (card['report'] is None and not closed):
                producer = current_producer(db,card['target'])
                if card['report'] is None and not closed and producer:
                    card['producer_stopped'] = (producer['run_status'] in ('completed','terminated') or
                                                producer['task_status'] in ('cancelled','skipped'))
                if consumer_timeline_id:
                    card['upstream'] = upstream_progress(db,card['target'],producer)
        if need.get('result_id'):
            card['result_id'] = need['result_id']
        cards.append(card)
    return cards


def new_key(db, kind, args, scope=''):
    ident = kind + '-' + digest([scope, args['key']])[:24]
    row = db.execute('SELECT document FROM work_objects WHERE kind=? AND id=?', (kind, ident)).fetchone()
    previous = json.loads(row[0]) if row else None
    if previous and previous['creation_digest'] != digest(args):
        raise Conflict('This key already belongs to a different submission')
    return ident, previous


def set_fields(db, store, goal, fields):
    if 'group_route' in fields:
        grp_route = str(fields.get('group_route') or '').strip()
        if grp_route and grp_route != 'workspace':
            from loop_anything.runtime import notifications
            info = notifications.outlet_info(store, grp_route, _db=db)
            if grp_route == 'cc_connect' or info.get('empty_destination'):
                raise Invalid('所选通知渠道未配置有效 destination；' + notifications.BIND_CHAT_HINT)
            if not info.get('exists'):
                raise Invalid('未知或未捕获的协作目标通知出口：' + grp_route)
        fields = dict(fields, group_route=grp_route)
    for key in ('title', 'objective', 'constraints', 'group_route', 'timeline_ids', 'members'):
        if key in fields:
            goal[key] = fields[key]
    for ident in fields.get('timeline_ids', []):
        timelines.get(db, ident)
    names = [m['name'] for m in goal['members']]
    if len(set(names)) != len(names):
        raise Invalid('成员署名需要唯一')


def save_goal(store, args, create):
    with work.transaction(store) as db:
        if create:
            parent_id = args.get('parent_goal_id') or ''
            ident, old = new_key(db, 'goal', args, parent_id)
            if old:
                return {'goal': old}
            parent = work.get(db, 'goal', parent_id) if parent_id else None
            goal = dict(id=ident, root_id=parent['root_id'] if parent else ident, revision=0,
                        parent_goal_id=parent['id'] if parent else None, objective='', constraints='', members=[],
                        timeline_ids=[], group_route='', creation_digest=digest(args))
            fields = args
        else:
            goal = work.get(db, 'goal', args['goal_id'])
            if args.get('revision') is not None and args['revision'] != goal['revision']:
                raise Conflict('协作目标已更新，请刷新后再保存')
            fields = args['change']
        set_fields(db, store, goal, fields)
        goal['revision'] += 1
        work.put(db, 'goal', goal)
        return {'goal': goal}


def link_timeline(db, goal_id, timeline_id):
    goal = work.get(db, 'goal', goal_id)
    timelines.get(db, timeline_id)
    if timeline_id not in goal['timeline_ids']:
        goal['timeline_ids'] = [*goal['timeline_ids'], timeline_id]
        goal['revision'] += 1
        work.put(db, 'goal', goal)
    return goal


def result_in_tree(db, goal, ident):
    result = work.get(db, 'goal_result', ident)
    if result['root_id'] != goal['root_id'] or result['kind'] == 'progress':
        raise Invalid('请选择同一协作目标下的成果')
    return result


def publish(store, args):
    with work.transaction(store) as db:
        goal = work.get(db, 'goal', args['goal_id'])
        return {'result': publish_in(db, goal, args)}


def publish_in(db, goal, args):
    ident, old = new_key(db, 'goal_result', args, goal['id'])
    if old:
        return old
    for source in args.get('source_result_ids', []):
        result_in_tree(db, goal, source)
    ref = args.get('record')
    if ref and not db.execute('SELECT 1 FROM work_results WHERE timeline_id=? AND id=? AND revision=?',
                              (ref['timeline_id'], ref['id'], ref['revision'])).fetchone():
        raise Invalid('找不到此 Timeline 的指定结果版本')
    if args.get('timeline_id'):
        timelines.get(db, args['timeline_id'])
        if ref and ref['timeline_id'] != args['timeline_id']:
            raise Invalid('结果版本与来源 Timeline 不一致')
    row = dict(args, id=ident, root_id=goal['root_id'], creation_digest=digest(args),
               kind=args.get('kind','result'), at=time.time())
    work.put(db, 'goal_result', row)
    return row


def timeline_outputs_in_db(db, timeline_id, timeline=None):
    if timeline is None:
        timeline = timelines.get(db, timeline_id)
    records = db.execute("""SELECT id,revision FROM work_results WHERE timeline_id=?
        ORDER BY rowid DESC""", (timeline_id,))
    outputs = {(r['id'],r['revision']):dict(r, ready=True) for r in records}
    planned = db.execute("""SELECT json_extract(output.value,'$.id') AS id,
        coalesce(json_extract(output.value,'$.expected_revision'),0)+1 AS revision,
        json_extract(task.document,'$.spec.node') AS node, output.key AS port
        FROM timeline_parts task, json_each(task.document,'$.spec.outputs') output
        WHERE task.run_id=? AND task.section='tasks'
          AND json_extract(task.document,'$.status') NOT IN ('completed','stale','cancelled')
        ORDER BY task.position,port""", (timeline.get('active_run_id'),))
    for row in planned:
        outputs.setdefault((row['id'],row['revision']), dict(row, ready=False))
    return sorted(outputs.values(), key=lambda r:r['ready'])


def timeline_outputs(store, timeline_id):
    with store.connection() as db:
        db.execute('BEGIN')
        return dict(timeline_id=timeline_id, outputs=timeline_outputs_in_db(db, timeline_id))


def mark_reported(db, store, need, report):
    from loop_anything.runtime.goal_notices import enqueue
    need.update(status='reported', revision=need['revision']+1, updated_at=time.time())
    work.put(db, 'need', need)
    events.emit(db, 'need', None, None, need['id'], {'status':'reported'})
    goal = work.get(db, 'goal', need['goal_id'])
    target = need['target']
    note = f"{target['id']} · v{target['revision']}"
    if report.get('status'):
        note += ' · ' + str(report['status'])
    enqueue(db, store, goal, need, need['requester'], '上游已回报', note)


def result_committed(db, store, timeline_id, record):
    waiting = db.execute("""SELECT document FROM work_objects WHERE kind='need'
        AND json_extract(document,'$.status')='waiting'
        AND json_extract(document,'$.target.timeline_id')=?
        AND json_extract(document,'$.target.id')=?
        AND json_extract(document,'$.target.revision')=?""", (timeline_id,record['id'],record['revision']))
    matches = waiting.fetchall()
    if matches:
        report = output_report(db,dict(timeline_id=timeline_id,id=record['id'],revision=record['revision']))
        for row in matches:
            mark_reported(db, store, json.loads(row[0]), report)


def open_need(store, args):
    from loop_anything.runtime.goal_notices import enqueue
    with work.transaction(store) as db:
        goal = work.get(db, 'goal', args['goal_id'])
        ident, old = new_key(db, 'need', args, goal['id'])
        if old:
            if old.get('target'):
                old['report'] = output_report(db,old['target'])
                if old.get('status') not in ('resolved', 'withdrawn'):
                    old['status'] = 'reported' if old['report'] is not None else 'waiting'
            return {'need':old}
        if args.get('result_id'):
            result_in_tree(db, goal, args['result_id'])
        target = args.get('target')
        if args.get('consumer_timeline_id'):
            if not target:
                raise Invalid('关联下游任务时需要指定上游结果版本')
            timelines.get(db,args['consumer_timeline_id'])
        need = dict(args, id=ident, creation_digest=digest(args), revision=1, updated_at=time.time(),
                    status='waiting' if target else 'posted')
        if target:
            timelines.get(db, target['timeline_id'])
            report = output_report(db,target)
            if report is not None:
                mark_reported(db, store, need, report)
                return {'need': dict(need, report=report)}
        work.put(db, 'need', need)
        if not target:
            enqueue(db, store, goal, need, '', '团队发布了需求')
        return {'need':dict(need,report=None) if target else need}


def close_need(store, args):
    status = args.get('status') or 'resolved'
    if status not in ('resolved', 'withdrawn'):
        raise Invalid('需求关闭状态须为 resolved 或 withdrawn')
    with work.transaction(store) as db:
        need = work.get(db, 'need', args['need_id'])
        goal = work.get(db, 'goal', need['goal_id'])
        if args.get('result_id'):
            result_in_tree(db, goal, args['result_id'])
            need['result_id'] = args['result_id']
        need['status'] = status
        need['resolution'] = args.get('resolution', '')
        need['revision'] = need.get('revision', 1) + 1
        need['updated_at'] = time.time()
        work.put(db, 'need', need)
        events.emit(db, 'need', None, None, need['id'], {'status': status})
        out = dict(need)
        if out.get('target'):
            out['report'] = output_report(db, out['target'])
        return {'need': out}


def retry_notice(store, notice_id, goal_id=None):
    from loop_anything.runtime import goal_notices
    if not goal_id:
        with store.connection() as db:
            goal_id = work.get(db, 'goal_notice', notice_id)['goal_id']
    return goal_notices.retry(store, goal_id, notice_id)


def observe(db, ident):
    need = work.get(db, 'need', ident)
    target = need.get('target')
    report = output_report(db,target) if target else None
    status = 'reported' if (report is not None and need['status'] not in ('resolved', 'withdrawn')) else need['status']
    return dict(id=ident, goal_id=need['goal_id'], status=status,
                ready=report is not None, target=target, report=report)
