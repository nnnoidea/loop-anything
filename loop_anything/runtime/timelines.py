"""Durable work context, independent of a Loop or execution lifetime."""
import copy
import json
import time

from loop_anything.runtime.model import Invalid, Conflict, digest
from loop_anything.runtime.store import uid

CHECK_NOTICE = '目标|限制已修改，请重新检查 Timeline 是否仍然符合更新后的目标|限制，尤其是正在运行的任务，把检查结果告诉用户。检查供用户决定；用户未决定，不额外暂停、取消、重排或重跑任务。'


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS work_timelines(id TEXT PRIMARY KEY, document TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS work_entries(timeline_id TEXT NOT NULL, key TEXT NOT NULL,
            sequence INTEGER NOT NULL, document TEXT NOT NULL, PRIMARY KEY(timeline_id,key));
        CREATE INDEX IF NOT EXISTS work_entry_at ON work_entries(timeline_id,json_extract(document,'$.at') DESC);
        CREATE INDEX IF NOT EXISTS work_review_at ON work_entries(json_extract(document,'$.review.loop_id'),json_extract(document,'$.at') DESC)
            WHERE json_type(document,'$.review.loop_id')='text';
        CREATE TABLE IF NOT EXISTS work_review_html(timeline_id TEXT NOT NULL, key TEXT NOT NULL,
            html BLOB NOT NULL, PRIMARY KEY(timeline_id,key),
            FOREIGN KEY(timeline_id,key) REFERENCES work_entries(timeline_id,key) ON DELETE CASCADE);
    ''')


def get(db, ident):
    row = db.execute('SELECT document FROM work_timelines WHERE id=?', (ident,)).fetchone()
    if row is None: raise Invalid('Unknown Timeline')
    return json.loads(row[0])


def save(db, value):
    db.execute('INSERT INTO work_timelines VALUES (?,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document',
               (value['id'], json.dumps(value, ensure_ascii=False)))


def normalize_tags(tags):
    if tags is None:
        return []
    if not isinstance(tags, list) or len(tags) > 20:
        raise Invalid('tags must be a list of up to 20 short labels')
    result = []
    seen = set()
    for raw in tags:
        if not isinstance(raw, str):
            raise Invalid('Each tag must be text')
        tag = raw.strip()
        if not tag:
            continue
        if len(tag) > 60:
            raise Invalid('Each tag must be at most 60 characters')
        if tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


def normalize_external_ref(ref):
    if ref is None or ref == '':
        return None
    if isinstance(ref, str):
        url = ref.strip()
        if not url:
            return None
        if not url.startswith(('http://', 'https://')):
            raise Invalid('external_ref url must start with http:// or https://')
        return {'url': url}
    if not isinstance(ref, dict):
        raise Invalid('external_ref must be a URL string, object {url, label?, system?}, or null')
    url = str(ref.get('url') or '').strip()
    if not url:
        return None
    if not url.startswith(('http://', 'https://')):
        raise Invalid('external_ref.url must start with http:// or https://')
    out = {'url': url}
    for k in ('label', 'system'):
        if ref.get(k) is not None:
            v = str(ref[k]).strip()
            if v:
                out[k] = v[:80]
    return out


def create(db, objective='', constraints='', title='', ident=None, tags=None, *, owner='', subscription=None, companion_id=None, external_ref=None):
    if not all(isinstance(s, str) for s in (objective, constraints, title)):
        raise Invalid('Timeline objective and constraints must be natural-language text')
    value = dict(id=ident or uid('timeline'), title=title, objective=objective, constraints=constraints,
                 tags=normalize_tags(tags), revision=1, created_at=time.time(), active_run_id=None)
    if isinstance(owner, str) and owner.strip():
        value['owner'] = owner.strip()
    if companion_id:
        value['companion_id'] = str(companion_id)
    ext = normalize_external_ref(external_ref)
    if ext is not None:
        value['external_ref'] = ext
    if isinstance(subscription, dict):
        value['subscription'] = {
            'route': str(subscription.get('route') or ''),
            'preset': 'stop_loss' if subscription.get('preset') == 'stop_loss' else 'core',
            'highlight': bool(subscription.get('highlight', False)),
        }
    save(db, value)
    return value


def set_external_ref(db, ident, external_ref):
    value = get(db, ident)
    ext = normalize_external_ref(external_ref)
    if value.get('external_ref') == ext:
        return dict(timeline=value, changed=False)
    if ext is None:
        value.pop('external_ref', None)
    else:
        value['external_ref'] = ext
    save(db, value)
    return dict(timeline=value, changed=True)


def set_subscription(db, ident, subscription=None, *, owner=None, companion_id=None):
    value = get(db, ident)
    if subscription is not None:
        if not isinstance(subscription, dict):
            raise Invalid('subscription must be an object')
        value['subscription'] = {
            'route': str(subscription.get('route') or ''),
            'preset': 'stop_loss' if subscription.get('preset') == 'stop_loss' else 'core',
            'morning_digest': bool(subscription.get('morning_digest', True)),
        }
    if owner is not None:
        if not isinstance(owner, str):
            raise Invalid('owner must be text')
        value['owner'] = owner.strip()
    if companion_id is not None:
        if companion_id != '' and not isinstance(companion_id, str):
            raise Invalid('companion_id must be text')
        value['companion_id'] = companion_id or None
    save(db, value)
    return value


def link_companion(db, ident, companion_id, *, owner='', subscription=None):
    return set_subscription(
        db,
        ident,
        subscription,
        owner=owner if isinstance(owner, str) and owner.strip() else None,
        companion_id=companion_id,
    )


def active_soft_gate(run, now=None):
    if not isinstance(run, dict) or run.get('status') in ('completed', 'terminated'):
        return None
    current_now = time.time() if now is None else float(now)
    is_run_paused = run.get('status') == 'paused'
    for firing in reversed(run.get('hook_firings') or []):
        if firing.get('status') != 'held' or firing.get('action') not in ('soft_gate', 'pause'):
            continue
        is_paused = bool(is_run_paused or firing.get('paused_at'))
        expires_at = firing.get('expires_at')
        rem = None if is_paused else (max(0, int(round(expires_at - current_now))) if isinstance(expires_at, (int, float)) else None)
        return {
            'run_id': run.get('id', ''),
            'hook_firing': firing['id'],
            'action': firing['action'],
            'task_id': firing.get('tasks', ''),
            'ref': firing.get('ref', ''),
            'expires_at': expires_at,
            'remaining_seconds': rem,
            'paused': is_paused,
            'title': firing.get('title') or firing.get('tasks', ''),
            'why_pivoted': firing.get('why_pivoted', ''),
            'recipe_diff': list(firing.get('recipe_diff') or []),
            'can_release': True,
            'can_pause': not is_paused,
        }
    return None


def set_tags(db, ident, tags):
    value = get(db, ident)
    cleaned = normalize_tags(tags)
    if value.get('tags', []) == cleaned:
        return dict(timeline=value, changed=False)
    value['tags'] = cleaned
    save(db, value)
    return dict(timeline=value, changed=True)


def append(db, ident, key, text, kind='note', refs=None, actor='agent', review=None):
    get(db, ident)
    if not isinstance(key, str) or not key or not isinstance(text, str): raise Invalid('Entry needs key and text')
    if kind not in ('note', 'progress', 'decision', 'action', 'change'): raise Invalid('Unknown entry kind')
    body = dict(text=text, kind=kind, refs=refs or [], actor=actor)
    if review is not None:body['review']=review
    old = db.execute('SELECT document FROM work_entries WHERE timeline_id=? AND key=?', (ident,key)).fetchone()
    if old:
        entry=json.loads(old[0])
        if entry['fingerprint'] != digest(body): raise Conflict('Entry key already belongs to different content')
        return entry
    sequence=db.execute('SELECT coalesce(max(sequence),0)+1 FROM work_entries WHERE timeline_id=?',(ident,)).fetchone()[0]
    entry=dict(body, source_timeline_id=ident, key=key, sequence=sequence, at=time.time(), fingerprint=digest(body))
    db.execute('INSERT INTO work_entries VALUES (?,?,?,?)',(ident,key,sequence,json.dumps(entry,ensure_ascii=False)))
    return entry


def update(db, ident, revision=None, change=None, message=''):
    if not change or set(change)-{'objective','constraints'} or any(not isinstance(v,str) for v in change.values()):
        raise Invalid('Only objective and constraints may be edited; both are text')
    value=get(db,ident)
    before={k:value[k] for k in change}
    if before == change:return dict(timeline=value,changed=False)
    value.update(change);value['revision']+=1
    save(db,value)
    append(db,ident,'change:'+str(value['revision']),message or '目标／限制已修改','change',
           [{'before':before,'after':change,'revision':value['revision']}],actor='user')
    return dict(timeline=value,changed=True,notice=CHECK_NOTICE)


# Rank references before reading their contents. Result files, observation images
# and Run execution archives do not belong in a workbench listing.
_ENTRY_FILTER = """ AND json_extract(document,'$.kind') IN ('progress','decision','note')
    AND coalesce(json_extract(document,'$.actor'),'') != 'platform'"""
# One candidate per source and Timeline, even when a long-running job has
# thousands of historical results. Only the winning record needs its payload.
_PROGRESS = ' UNION ALL '.join(
    f"""SELECT t.id AS timeline_id,p.rowid AS ref,json_extract(p.document,'$.at') AS at,'{kind}' AS source
        FROM targets t JOIN {table} p ON p.rowid=(
            SELECT rowid FROM {table} WHERE timeline_id=t.id {condition}
            ORDER BY json_extract(document,'$.at') DESC,rowid DESC LIMIT 1)"""
    for kind,table,condition in [('entry','work_entries',_ENTRY_FILTER),('state','work_state',''),
                                 ('view','observation_views',''),('result','work_results','')]
)
_PROGRESS_ORDER = """at DESC,CASE source WHEN 'entry' THEN 0 WHEN 'state' THEN 1 WHEN 'view' THEN 2 ELSE 3 END,ref DESC"""


def state_preview(summary):
    value = summary.get('value') if set(summary)=={'value'} else summary
    if isinstance(value,dict):
        for key in ('north_star_text', 'summary_text', 'headline', 'summary'):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
        skip = {'mode', 'training_dir', 'root_path', 'path', 'overall_status', 'structure_fingerprint'}
        return ' · '.join(f'{k} · {v}' for k,v in value.items() if k not in skip and isinstance(v,(str,int,float)) and str(v).strip())
    return str(value) if isinstance(value,(str,int,float)) else ''


def _companion_maps(db):
    has_work = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_objects'").fetchone()
    if not has_work:
        return {}, {}
    by_id, by_tl = {}, {}
    for row in db.execute("SELECT document FROM work_objects WHERE kind='companion'"):
        doc = json.loads(row[0])
        by_id[doc['id']] = doc
        if doc.get('timeline_id'):
            by_tl[doc['timeline_id']] = doc
    return by_id, by_tl


def _extract_companion_anomaly(comp):
    incidents = comp.get('active_incidents')
    if isinstance(incidents, dict):
        items = list(incidents.values())
    elif isinstance(incidents, list):
        items = incidents
    else:
        items = []
    open_inc = [inc for inc in items if isinstance(inc, dict) and inc.get('status', 'open') == 'open']
    if open_inc:
        first = open_inc[0]
        return str(first.get('summary') or first.get('root_cause') or first.get('message') or '').strip()
    snap = comp.get('snapshot') or {}
    anomalies = snap.get('anomalies') or []
    if anomalies and isinstance(anomalies[0], dict):
        return str(anomalies[0].get('root_cause') or anomalies[0].get('message') or '').strip()
    return ''


def _enrich_topic_metadata(store, db, doc, *, comp=None, run_header=None):
    from loop_anything.runtime.notifications import outlet_info
    companion_id = (comp or {}).get('id') or doc.get('companion_id')
    owner = str(doc.get('owner') or (comp or {}).get('owner') or (run_header or {}).get('created_by') or '').strip()
    raw_sub = doc.get('subscription')
    if not isinstance(raw_sub, dict) and comp and isinstance(comp.get('subscription'), dict):
        raw_sub = comp.get('subscription')
    if not isinstance(raw_sub, dict) and run_header:
        conv_id = run_header.get('notification_conversation_id')
        r_route = (run_header.get('settings') or {}).get('notification_route', '')
        if conv_id and r_route in ('', 'user', 'default'):
            raw_sub = {'route': f'conversation:{conv_id}', 'preset': 'core', 'morning_digest': True}
        elif r_route and r_route not in ('user', 'default'):
            raw_sub = {'route': r_route, 'preset': 'core', 'morning_digest': True}
    raw_sub = raw_sub if isinstance(raw_sub, dict) else {}
    route = str(raw_sub.get('route') or '').strip()
    info = outlet_info(store, route, _db=db)
    preset = 'stop_loss' if info['is_group'] else ('stop_loss' if raw_sub.get('preset') == 'stop_loss' else 'core')
    subscription = {
        'route': info['route'],
        'preset': preset,
        'morning_digest': bool(raw_sub.get('morning_digest', True)),
    }
    top_anomaly = ''
    if comp:
        top_anomaly = _extract_companion_anomaly(comp)
    elif run_header:
        if run_header.get('attention_error'):
            top_anomaly = str(run_header['attention_error'])[:240]
        elif run_header.get('diagnostics'):
            d0 = run_header['diagnostics'][0]
            top_anomaly = str(d0.get('detail') or d0.get('kind') or '')[:240]
    doc['owner'] = owner
    if companion_id:
        doc['companion_id'] = companion_id
    doc['subscription'] = subscription
    doc['subscribed'] = info['subscribed']
    doc['subscription_label'] = info['label']
    doc['top_anomaly'] = top_anomaly
    return doc


def progress_preview(db, source, ref, definition):
    if not source:
        return None
    if source == 'view':
        row = db.execute("SELECT name,json_extract(document,'$.view.summary') FROM observation_views WHERE rowid=?", (ref,)).fetchone()
        return dict(kind='view',name=row[0],text=row[1] or row[0])
    if source == 'entry':
        row = db.execute('SELECT document FROM work_entries WHERE rowid=?',(ref,)).fetchone()
        entry = json.loads(row[0])
        return dict(kind=entry['kind'],text=entry['text'],source_timeline_id=entry.get('source_timeline_id'),refs=entry.get('refs',[]))
    if source == 'state':
        from loop_anything.runtime.business_state import overview
        raw = db.execute('SELECT document FROM work_state WHERE rowid=?',(ref,)).fetchone()
        state = overview({'records':[json.loads(raw[0])]},definition)['records'][0]
        return dict(kind=source,text=state_preview(state['summary']) or state['type']+' · '+state['id'],
                    run_id=state['run_id'],task_id=state['task_id'],evidence=state['refs'],refs=[{k:state[k] for k in ('type','id','revision')}])
    row = db.execute("""SELECT id,revision,
        coalesce(json_extract(document,'$.summary'),CASE WHEN json_type(document,'$.value') IN ('text','integer','real') THEN substr(json_extract(document,'$.value'),1,300) END),
        json_extract(document,'$.source_run_id'),json_extract(document,'$.tasks') FROM work_results WHERE rowid=?""",(ref,)).fetchone()
    return dict(kind='result',text=str(row[2]) if row[2] is not None else '节点已提交结果',run_id=row[3],task_id=row[4],refs=[dict(record=row[0],revision=row[1])])


def latest_progress(db, ident, definition=None):
    last=db.execute("WITH targets(id) AS (VALUES (?)) SELECT * FROM ("+_PROGRESS+") ORDER BY "+_PROGRESS_ORDER+" LIMIT 1",(ident,)).fetchone()
    progress=progress_preview(db,last['source'],last['ref'],definition) if last else None
    if progress:progress['at']=last['at']
    return progress


def mark_duplicate_titles(db, items):
    titles = {item['title'] for item in items if item.get('title')}
    if not titles:
        return
    duplicates = {row[0] for row in db.execute("""SELECT json_extract(document,'$.title') AS title
        FROM work_timelines WHERE json_extract(document,'$.title') IN (SELECT value FROM json_each(?))
        GROUP BY title HAVING count(*)>1""", (json.dumps(sorted(titles)),))}
    for item in items:
        item['duplicate_title'] = item.get('title') in duplicates


def list_timelines(store, loop_id=None, unbound=False, tag=None, query='', limit=20, offset=0):
    """Classify by the current method, retaining its label after the Run is deleted."""
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
        raise Invalid('limit must be 1..100 and offset must be nonnegative')
    if type(unbound) is not bool or loop_id is not None and (not isinstance(loop_id,str) or not loop_id):
        raise Invalid('Supply a Loop ID or unbound=true')
    if unbound and loop_id is not None:raise Invalid('Loop and temporary-work filters are mutually exclusive')
    if tag is not None and (not isinstance(tag,str) or not tag.strip()):
        raise Invalid('tag must be non-empty text')
    if not isinstance(query,str):
        raise Invalid('query must be text')
    tag_filter = tag.strip() if tag is not None else None
    needle = query.strip().lower()
    catalog = """WITH classified AS (
        SELECT w.id,w.document,json_extract(w.document,'$.created_at') AS created_at,
            coalesce(json_extract(l.document,'$.id'),json_extract(w.document,'$.loop_id')) AS loop_id,
            coalesce(nullif(json_extract(l.document,'$.name'),''),json_extract(l.document,'$.id'),
                     json_extract(w.document,'$.loop_name')) AS loop_name,
            coalesce(json_extract(l.document,'$.state'),json_extract(w.document,'$.state_definition')) AS state_definition
        FROM work_timelines w LEFT JOIN runs r ON r.id=json_extract(w.document,'$.active_run_id')
        LEFT JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
    ) """
    filters, args = [], []
    if unbound:
        filters.append('loop_id IS NULL')
    elif loop_id is not None:
        filters.append('loop_id=?')
        args.append(loop_id)
    if tag_filter is not None:
        filters.append("EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(document,'$.tags'),'[]')) WHERE value=?)")
        args.append(tag_filter)
    if needle:
        filters.append("""(instr(lower(coalesce(json_extract(document,'$.title'),'')), ?) > 0
            OR instr(lower(coalesce(json_extract(document,'$.objective'),'')), ?) > 0
            OR instr(lower(coalesce(json_extract(document,'$.constraints'),'')), ?) > 0
            OR instr(lower(coalesce(loop_name,'')), ?) > 0
            OR EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(document,'$.tags'),'[]')) WHERE instr(lower(value), ?) > 0))""")
        args.extend([needle] * 5)
    where = ' WHERE ' + ' AND '.join(filters) if filters else ''
    with store.connection() as db:
        db.execute('BEGIN')
        groups=[dict(r) for r in db.execute(catalog+"""SELECT loop_id,
            (SELECT loop_name FROM classified n WHERE n.loop_id IS c.loop_id
                ORDER BY created_at DESC,id DESC LIMIT 1) AS name,count(*) AS count
            FROM classified c GROUP BY loop_id ORDER BY loop_id IS NULL,name,loop_id""")]
        for group in groups:
            if group['loop_id'] is None:group['name']='临时工作'
        tag_counts=[dict(r) for r in db.execute("""SELECT t.value AS tag,count(DISTINCT w.id) AS count
            FROM work_timelines w,json_each(coalesce(json_extract(w.document,'$.tags'),'[]')) t
            WHERE typeof(t.value)='text' AND t.value!=''
            GROUP BY t.value ORDER BY count DESC,t.value""")]
        total=db.execute(catalog+'SELECT count(*) FROM classified'+where,args).fetchone()[0]
        ranked = catalog + ", targets AS (SELECT id FROM classified"+where+"), progress AS (" + _PROGRESS + f"""), latest AS (
            SELECT *,row_number() OVER(PARTITION BY timeline_id ORDER BY {_PROGRESS_ORDER}) AS pos
            FROM progress)
            SELECT c.*,p.at,p.source,p.ref FROM classified c LEFT JOIN latest p ON p.timeline_id=c.id AND p.pos=1"""
        rows=db.execute(ranked+where+' ORDER BY coalesce(p.at,c.created_at) DESC,c.id DESC LIMIT ? OFFSET ?',
                        args+args+[limit,offset]).fetchall()
        comp_by_id, comp_by_tl = _companion_maps(db)
        items=[]
        for row in rows:
            doc = json.loads(row['document'])
            doc.setdefault('tags', [])
            comp = comp_by_id.get(doc.get('companion_id')) or comp_by_tl.get(doc['id'])
            run_row = db.execute('SELECT document FROM runs WHERE id=?', (doc.get('active_run_id'),)).fetchone() if doc.get('active_run_id') else None
            run_header = json.loads(run_row[0]) if run_row else None
            _enrich_topic_metadata(store, db, doc, comp=comp, run_header=run_header)
            preview=progress_preview(db,row['source'],row['ref'],json.loads(row['state_definition'] or '{}'))
            if comp:
                snap = comp.get('snapshot') or {}
                ns_text = ((snap.get('north_star') or {}).get('summary_text')
                           or doc.get('top_anomaly')
                           or snap.get('headline')
                           or '')
                if ns_text and (not preview or row['source'] == 'state' or not str(preview.get('text') or '').strip()):
                    preview = {'kind': 'progress', 'text': str(ns_text)[:300], 'at': snap.get('last_activity_at') or comp.get('last_synced_at') or doc.get('created_at')}
            if preview:
                preview['at']=preview.get('at') or row['at']
                preview.pop('refs',None)
                preview.pop('evidence',None)
                preview['text']=str(preview.get('text') or '')[:300]
            source_kind = 'companion' if doc.get('companion_id') else ('native_run' if (row['loop_id'] or doc.get('active_run_id')) else 'timeline')
            items.append(dict(doc,loop_id=row['loop_id'],loop_name=row['loop_name'],source_kind=source_kind,progress=preview))
        mark_duplicate_titles(db,items)
        return dict(timelines=items,groups=groups,tags=tag_counts,total=total,offset=offset,limit=limit,
                    next_offset=offset+len(items) if offset+len(items)<total else None)


def read(store, ident, after=0, limit=100, newest_first=False):
    if type(after) is not int or after<0 or type(limit) is not int or not 1<=limit<=200:raise Invalid('Invalid entry page')
    with store.connection() as db:
        db.execute('BEGIN')
        value=get(db,ident)
        value.setdefault('tags',[])
        comp_by_id, comp_by_tl = _companion_maps(db)
        comp = comp_by_id.get(value.get('companion_id')) or comp_by_tl.get(ident)
        run_row = db.execute('SELECT document FROM runs WHERE id=?', (value.get('active_run_id'),)).fetchone() if value.get('active_run_id') else None
        _enrich_topic_metadata(store, db, value, comp=comp, run_header=json.loads(run_row[0]) if run_row else None)
        condition = ('AND sequence < ?' if after else '') if newest_first else 'AND sequence > ?'
        direction = 'DESC' if newest_first else 'ASC'
        rows=db.execute(f'SELECT document FROM work_entries WHERE timeline_id=? {condition} ORDER BY sequence {direction} LIMIT ?',
                        (ident,after,limit+1) if condition else (ident,limit+1)).fetchall()
        entries=[json.loads(r[0]) for r in rows[:limit]]
        recent_entries=[json.loads(r[0]) for r in db.execute(
            'SELECT document FROM work_entries WHERE timeline_id=?'+_ENTRY_FILTER+' ORDER BY sequence DESC LIMIT 5',(ident,))]

        runs=[]
        for row in db.execute("""SELECT r.document, json_extract(l.document,'$.id') AS loop_id,
                    json_extract(l.document,'$.name') AS loop_name
                FROM runs r LEFT JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
                WHERE json_extract(r.document,'$.timeline_id')=? ORDER BY json_extract(r.document,'$.created_at') DESC,r.id""",(ident,)):
            run=json.loads(row[0])
            item={k:run.get(k) for k in ('id','title','continued_from','superseded_by')}
            runs.append(dict(item,status=public_status(run),loop_id=row[1] or run.get('loop_key'),loop_name=row[2] or row[1]))
        from loop_anything.runtime import business_state
        current=db.execute("SELECT l.document FROM runs r JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key') WHERE r.id=?",(value.get('active_run_id'),)).fetchone()
        definition=(json.loads(current[0]).get('state') if current else None) or value.get('state_definition')
        progress=latest_progress(db,ident,definition)
        result_rows=db.execute("""SELECT id,revision,json_extract(document,'$.type') AS type,
                json_extract(document,'$.summary') AS summary,json_extract(document,'$.source_run_id') AS source_run_id,json_extract(document,'$.tasks') AS task_id,json_extract(document,'$.at') AS at
                FROM work_results WHERE timeline_id=? ORDER BY rowid DESC LIMIT 51""",(ident,)).fetchall()
        from loop_anything.runtime.observations import overview as view_overview
        return dict(timeline=value,progress=progress,recent_entries=recent_entries,observations=view_overview(db,ident),entries=entries,runs=runs,business_state=business_state.timeline_overview(db,ident,definition),
                    results={'records':[dict(r) for r in result_rows[:50]],
                             'complete':len(result_rows)<=50},
                    cursor=entries[-1]['sequence'] if entries else after,has_more=len(rows)>limit)


def attach(db, run, ident=None):
    value=get(db,ident) if ident else create(db,run['settings'].get('objective',''),
        run['settings'].get('constraints',''),run['title'])
    from loop_anything.runtime import business_state
    definition=run['loop_definition']
    value.update(loop_id=definition['id'],loop_name=definition.get('name') or definition['id'])
    run['timeline_id']=value['id']
    run['records']=business_state.results(db,value['id'])
    run['business_state']=business_state.load(db,value)
    run['arrangements']=business_state.arrangements(db,value['id']) if value.get('active_run_id') else {}
    for destination in run['tasks'].get(run['loop_definition'].get('seed',{}).get('id'),{}).get('spec',{}).get('outputs',{}).values():
        if destination['id'] in run['records']:destination['expected_revision']=run['records'][destination['id']][-1]['revision']
    save(db,value)
    project(run,value)
    if not value.get('active_run_id'):
        value['active_run_id']=run['id'];save(db,value)
    append(db,value['id'],'run:'+run['id'],'Run 已关联','action',[{'run_id':run['id']}],actor='platform')


def project(run, value):
    run['timeline']=copy.deepcopy(value)
    run['settings'].update(objective=value['objective'],constraints=value['constraints'])


def persist(db, run):
    """Support initialization writes in the same transaction, without duplicate semantic storage."""
    current=get(db,run['timeline_id'])
    loaded=run['timeline']
    changes={k:run['settings'][k] for k in ('objective','constraints') if run['settings'][k]!=loaded[k]}
    if changes:
        result=update(db,current['id'],loaded['revision'],changes)
        current=result['timeline']
    from loop_anything.runtime import business_state
    business_state.persist(db,run,current)
    save(db,current)
    project(run,current)


def continue_from(store, db, run, source_id):
    """Reuse committed work; in-flight actions remain observed at their original identities."""
    from loop_anything.runtime.task_scope import process_active, owner_for
    source=store._load(db,source_id)
    if source.get('superseded_by'):raise Conflict('Run already continued by '+source['superseded_by'])
    if source.get('identity_read_only'):raise Conflict('Copied workspace cannot take over a Run')
    for task in source['tasks'].values():
        if not (task['spec']['node']=='$flow_agent' or task['origin'].get('entry')):continue
        if any(e['implementation']['kind']=='agent' and process_active(e) and (e.get('worker_active') or owner_for(source,e.get('token')) or task['status'] not in ('completed','cancelled','skipped','stale')) for e in source['executions'] if e['task_id']==task['id']):
            raise Conflict('Original Agent is active or its stop is unconfirmed')
    run['continued_from']=source_id
    refreshed=source['loop_key']!=run['loop_key']
    if not refreshed:
        run['settings']=copy.deepcopy(source['settings'])
        run['inputs']=copy.deepcopy(source['inputs'])
        run['hook_firings']=copy.deepcopy(source['hook_firings'])
        run['task_dispositions']=copy.deepcopy(source.get('task_dispositions',{}))
    seed=copy.deepcopy(run['tasks'])
    run['tasks']=seed if refreshed else {}
    run['retained_nodes']={}
    seed_id=run['loop_definition'].get('seed',{}).get('id')
    if refreshed and seed_id in source['tasks']:
        entry=run['tasks'].pop(seed_id)
        from loop_anything.runtime.store import uid
        ident=uid('task');entry['id']=entry['spec']['id']=ident
        run['tasks'][ident]=entry;run['loop_definition']['seed']['id']=ident
    for ident,task in source['tasks'].items():
        item=copy.deepcopy(task)
        if refreshed:
            item['spec']['node']=retain_node(run,source,task['spec'],task.get('execution_id'))
            item['spec'].pop('implementation',None)

        if not refreshed and item['spec']['node'] in source.get('retained_nodes',{}):
            run['retained_nodes'][item['spec']['node']]=copy.deepcopy(source['retained_nodes'][item['spec']['node']])

        # Already arranged work retains the exact available input revisions.
        # New entry results must not silently replace an old experiment's inputs.
        from loop_anything.runtime.model import record_refs, path
        attempt=next((e for e in source['executions'] if e['id']==task.get('execution_id')), {})
        for input_name,input_source in item['spec']['inputs'].items():
            if 'run' in input_source:
                try:value=copy.deepcopy(path(source['inputs'],input_source['run']))
                except (KeyError,IndexError,TypeError):raise Conflict('Retained task has unresolved original Run inputs: '+ident)
                input_source.clear();input_source['literal']=value
            if ('record' in input_source or 'records' in input_source) and 'revision' not in input_source and 'revisions' not in input_source:
                refs=record_refs(input_source)
                versions=[]
                observed=attempt.get('sources',{}).get(input_name,[])
                observed=[observed] if isinstance(observed,dict) else observed
                for index,(rid,_) in enumerate(refs):
                    pinned=observed[index] if index<len(observed) else {}
                    if pinned.get('record')==rid:versions.append(pinned['revision'])
                    elif source['records'].get(rid):versions.append(source['records'][rid][-1]['revision'])
                    else:
                        producers={d.get('expected_revision',0)+1 for t in source['tasks'].values()
                                   for d in t['spec']['outputs'].values() if d['id']==rid and t['status'] not in ('cancelled','stale','skipped')}
                        if len(producers)>1:raise Conflict('Pending input has ambiguous producer versions: '+rid)
                        versions.append(next(iter(producers),1))
                if 'record' in input_source:input_source['revision']=versions[0]
                else:input_source['revisions']=versions
        if task['status']=='completed':
            item['origin']['retained_result_refs']={p:{'record':r['id'],'revision':r['revision']} for p,r in output_records(source,task).items()}
        item['execution_id']=None
        item.pop('assistance_wait',None);item.pop('assistance_resume',None)
        if task['status'] not in ('completed','cancelled','skipped','stale','planned','ready','blocked','held'):
            item['status']='waiting'
            item['continuation_source']=copy.deepcopy(task.get('continuation_source') or {'run_id':source_id,'task_id':ident})
        run['tasks'][ident]=item
    materialize_retained(run)
    # Keep observers alive but prevent the old run from dispatching or routing new work.
    source['superseded_by']=run['id']
    if any(t.get('continuation_source') for t in run['tasks'].values()):source['status']='running'
    source['settings']['termination_signal']='';source['settings']['completion_rule']=None
    store._save(db,source)
    value=get(db,run['timeline_id']);value['active_run_id']=run['id'];save(db,value)
    append(db,value['id'],'continue:'+run['id'],'新 Run 接续已有进度；在途工作沿原执行身份观察。','action',
           [{'run_id':run['id'],'source_run_id':source_id}],actor='platform')


def detach_source(db,source):
    """Keep method inputs for retained plan routes. Only outstanding execution observations need the actual Run."""
    for row in db.execute("SELECT id,document FROM runs WHERE json_extract(document,'$.timeline_id')=? AND id!=?",
                          (source['timeline_id'],source['id'])).fetchall():
        header=json.loads(row['document'])
        if db.execute("""SELECT 1 FROM timeline_parts WHERE run_id=? AND section='tasks'
                AND json_extract(document,'$.continuation_source.run_id')=?
                AND json_extract(document,'$.status')='waiting' LIMIT 1""",(row['id'],source['id'])).fetchone():
            raise Conflict('A continuation is still observing this Run')
        # Ended/cancelled proxies no longer observe the source. A future explicit
        # retry belongs to the successor and must not resurrect the deleted link.
        db.execute("""UPDATE timeline_parts SET document=json_remove(document,'$.continuation_source')
                      WHERE run_id=? AND section='tasks' AND json_extract(document,'$.continuation_source.run_id')=?""",
                   (row['id'],source['id']))


def advance_continuations(store, run, runtime):
    # Complete the proxy through the normal report path, so routes and the bound
    # Agent receive the result exactly once without executing the original job.
    for task in list(run['tasks'].values()):
        ref=task.get('continuation_source')
        if not ref or task['status']!='waiting':continue
        source=store.get(ref['run_id']);old=source['tasks'][ref['task_id']]
        attempt=next((e for e in source['executions'] if e['id']==old.get('execution_id')), {})
        if old['status']=='completed':
            committed=output_records(source,old)
            outputs={port:record['value'] for port,record in committed.items()}
            e=runtime.new_execution(run,task,{'kind':'event','event':'continuation-result'},
                                    attempt.get('inputs',{}),{'continuation':dict(ref,execution_id=attempt.get('id'))})
            e['continuation_record_refs']={port:{'record':r['id'],'revision':r['revision']} for port,r in committed.items()}
            e['status']='waiting';task['status']='waiting'
            runtime.report_in_run(run,e,{'event':'completed','report_id':'continued:'+str(attempt.get('id')),
                                        'envelope':{'outputs':outputs}},'continuation')
            task.pop('continuation_source')
        elif old['status'] in ('cancelled','skipped','stale'):
            task['status']=old['status'];task.pop('continuation_source')
        else:
            task['wait_reasons']=[{'reason':'original_execution','source':ref,'status':old['status'],
                                  'error':attempt.get('observation_error') or attempt.get('error')}]


def retain_node(run, source, spec, execution_id=None):
    """Keep an arranged task's execution contract and method source together."""
    from loop_anything.runtime.implementations import selected
    original=spec['node']
    prior=source.get('retained_nodes',{}).get(original)
    if prior:
        run.setdefault('retained_nodes',{})[original]=copy.deepcopy(prior)
        materialize_retained(run)
        return original
    _,implementation=selected(source,{'spec':spec,'execution_id':execution_id})
    name='$retained:'+digest([source.get('method_ref',source['id']),original,implementation])[:24]
    node=copy.deepcopy(source['loop_definition']['nodes'][original])
    output_types={p:v['record_type'] for p,v in node['outputs'].items()}
    schemas={}
    for port,destination in node['outputs'].items():
        old_type=destination['record_type'];new_type=name+':'+port
        schemas[new_type]=source['loop_definition']['records'][old_type]
        destination['record_type']=new_type
    run.setdefault('retained_nodes',{})[name]={'node':node,'schemas':schemas,'implementation':implementation,
        'loop_key':source['loop_key'],'source_run_id':source['id'],
        **({'method_ref':source['method_ref']} if 'method_ref' in source else {}),'node_id':original,'output_types':output_types,
        'handbook':copy.deepcopy(source['loop_definition'].get('handbook',{}))}
    materialize_retained(run)
    return name


def materialize_retained(run):
    """Existing work keeps its original contract, rules and resources."""
    for name,entry in run.get('retained_nodes',{}).items():
        run['loop_definition']['nodes'][name]=copy.deepcopy(entry['node'])
        run['loop_definition']['records'].update(copy.deepcopy(entry['schemas']))
        run['implementations'][name]={'options':{'retained':copy.deepcopy(entry['implementation'])},'default':'retained'} if entry['implementation'] else {'options':{}}


def output_records(run,task):
    """Read the exact results committed by this task's execution, never latest shared values."""
    from loop_anything.runtime.timeline_runtime import record_version
    if task['status']!='completed':return {}
    attempt=next((e for e in run['executions'] if e['id']==task.get('execution_id')),None)
    if attempt is None and task.get('origin',{}).get('retained_result_refs'):
        refs=task['origin']['retained_result_refs']
    else:refs=(attempt or {}).get('record_refs',{})
    results={}
    for port,destination in task['spec']['outputs'].items():
        ref=refs.get(port)
        if not ref or ref['record']!=destination['id']:raise Conflict('Task is missing its committed result reference')
        record=record_version(run,ref['record'],ref['revision'])
        if record is None:raise Conflict('Committed task result is missing')
        results[port]=record
    return results


def task_resources(run,node_id):
    """Existing tasks use their original installed package; new tasks use this Loop."""
    retained=run.get('retained_nodes',{}).get(node_id)
    return (retained['loop_key'],retained['handbook']) if retained else (run['loop_key'],run['loop_definition'].get('handbook',{}))


def logical_node(run,node):
    return run.get('retained_nodes',{}).get(node,{}).get('node_id',node)


def completed_counts(run,items,node_of):
    counts=dict.fromkeys(run['loop_definition']['nodes'],0)
    for item in items:
        if item['status']=='completed':
            node=node_of(item)
            for ident in {node,logical_node(run,node)}:
                counts[ident]=counts.get(ident,0)+1
    return counts


def public_status(run):
    return 'continued' if run.get('superseded_by') else run['status']


def current_run_id(db,run):
    return get(db,run['timeline_id'])['active_run_id'] or run['id']
