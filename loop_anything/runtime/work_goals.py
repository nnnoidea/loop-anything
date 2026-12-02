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


def goal_list(store):
    with store.connection() as db:
        return {'goals': work.rows(db, 'goal')}


def read_goal(store, goal_id):
    with store.connection() as db:
        db.execute('BEGIN')
        goal = work.get(db, 'goal', goal_id)
        parents = lineage(db, goal)
        tree_goals = [dict(row) for row in db.execute("""SELECT id, json_extract(document,'$.title') AS title,
            json_extract(document,'$.parent_goal_id') AS parent_goal_id FROM work_objects
            WHERE kind='goal' AND json_extract(document,'$.root_id')=? ORDER BY rowid""", (goal['root_id'],))]
        results = related(db, 'goal_result', 'root_id', goal['root_id'])
        notices = related(db, 'goal_notice', 'goal_id', goal_id)
        linked = [timelines.get(db,ident) for ident in goal['timeline_ids']]
        timelines.mark_duplicate_titles(db,linked)
        for timeline in linked:
            timeline['activity'] = timeline_activity(db,timeline)
        return dict(goal=goal, ancestors=parents[:-1], tree_goals=tree_goals, goals=related(db, 'goal', 'parent_goal_id', goal_id),
                    timelines=linked,
                    results=results, needs=need_summaries(db, goal_id=goal_id),
                    notices=[{k: n[k] for k in ('id','need_id','route','status','error','revision')}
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
    return dict(progress,scope='timeline') if progress else None


def timeline_activity(db, timeline):
    run_id = timeline.get('active_run_id')
    run = db.execute("SELECT json_extract(document,'$.status') FROM runs WHERE id=?", (run_id,)).fetchone()
    return dict(run_id=run_id,run_status=run[0] if run else None,progress=recent_timeline_progress(db,timeline))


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


def need_summaries(db, *, goal_id=None, consumer_timeline_id=None, limit=None):
    query = """SELECT n.document, json_extract(g.document,'$.title') AS goal_title FROM work_objects n
        JOIN work_objects g ON g.kind='goal' AND g.id=json_extract(n.document,'$.goal_id')
        WHERE n.kind='need'"""
    args = []
    if goal_id:
        query += " AND g.id=?"
        args.append(goal_id)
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
        if need.get('consumer_timeline_id'):
            card['consumer_timeline_id'] = need['consumer_timeline_id']
        if card['target']:
            card['report'] = output_report(db,card['target'])
            card['status'] = 'reported' if card['report'] is not None else 'waiting'
            if consumer_timeline_id or card['report'] is None:
                producer = current_producer(db,card['target'])
                if card['report'] is None and producer:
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


def require_revision(row, revision):
    if row['revision'] != revision:
        raise Conflict('记录已更新，请刷新后重试')


def set_fields(db, store, goal, fields):
    for key in ('title', 'objective', 'constraints', 'group_route', 'timeline_ids', 'members'):
        if key in fields:
            goal[key] = fields[key]
    for ident in fields.get('timeline_ids', []):
        timelines.get(db, ident)
    names = [m['name'] for m in goal['members']]
    if len(set(names)) != len(names):
        raise Invalid('成员署名需要唯一')
    channels = store.notification_channels()['channels']
    routes = [m['route'] for m in fields.get('members', []) if m.get('route')]
    if fields.get('group_route') not in (None, '', 'workspace'):
        routes.append(fields['group_route'])
    for route in routes:
        if route not in channels:
            raise Invalid('请选用已配置的通知出口：' + route)
        if 'cc_connect' in channels[route] and not channels[route].get('destination','').strip():
            raise Invalid('协作通知需要在出口中指定接收会话')


def save_goal(store, args, create):
    with work.transaction(store) as db:
        if create:
            ident, old = new_key(db, 'goal', args, args.get('parent_goal_id', ''))
            if old:
                return {'goal': old}
            parent = work.get(db, 'goal', args['parent_goal_id']) if args.get('parent_goal_id') else None
            goal = dict(id=ident, root_id=parent['root_id'] if parent else ident, revision=0,
                        parent_goal_id=parent['id'] if parent else None, constraints='', members=[],
                        timeline_ids=[], group_route='', creation_digest=digest(args))
            fields = args
        else:
            goal = work.get(db, 'goal', args['goal_id'])
            require_revision(goal, args['revision'])
            fields = args['change']
        set_fields(db, store, goal, fields)
        goal['revision'] += 1
        work.put(db, 'goal', goal)
        return {'goal': goal}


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


def timeline_outputs(store, timeline_id):
    with store.connection() as db:
        db.execute('BEGIN')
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
        return dict(timeline_id=timeline_id, outputs=sorted(outputs.values(), key=lambda r:r['ready']))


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
                old['status'] = 'reported' if old['report'] is not None else 'waiting'
            return {'need':old}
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


def observe(db, ident):
    need = work.get(db, 'need', ident)
    target = need.get('target')
    report = output_report(db,target) if target else None
    return dict(id=ident, goal_id=need['goal_id'], status='reported' if report is not None else need['status'],
                ready=report is not None, target=target, report=report)
