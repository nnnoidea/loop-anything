"""Loop-defined business records owned by a Timeline, independent of Run topology."""
import copy
import json
import time

from loop_anything.runtime.model import Invalid, digest


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS work_state(
            timeline_id TEXT NOT NULL,type TEXT NOT NULL,id TEXT NOT NULL,revision INTEGER NOT NULL,
            document TEXT NOT NULL,PRIMARY KEY(timeline_id,type,id,revision));
        CREATE INDEX IF NOT EXISTS work_state_time ON work_state(timeline_id,json_extract(document,'$.at') DESC,type,id,revision);
        CREATE TABLE IF NOT EXISTS work_arrangements(
            timeline_id TEXT NOT NULL,key TEXT NOT NULL,document TEXT NOT NULL,PRIMARY KEY(timeline_id,key));
        CREATE TABLE IF NOT EXISTS work_results(
            timeline_id TEXT NOT NULL,id TEXT NOT NULL,revision INTEGER NOT NULL,document TEXT NOT NULL,
            PRIMARY KEY(timeline_id,id,revision));
        CREATE INDEX IF NOT EXISTS work_results_at ON work_results(timeline_id,json_extract(document,'$.at') DESC);
        CREATE INDEX IF NOT EXISTS work_results_type ON work_results(timeline_id,json_extract(document,'$.type'));
    ''')


def validate_definition(definition):
    """Check only the metadata structure needed to display Loop-owned state."""
    if definition is None:return
    if not isinstance(definition,dict) or not isinstance(definition.get('types',{}),dict):
        raise Invalid('state.types must be an object')
    for name,spec in definition.get('types',{}).items():
        if not isinstance(name,str) or not name or not isinstance(spec,dict):raise Invalid('State types need a name and description object')
        if not isinstance(spec.get('summary',[]),list) or any(not isinstance(k,str) for k in spec.get('summary',[])):
            raise Invalid('State summary must name fields')


def load(db,timeline):
    query,args = record_query(timeline['id'],'state')
    rows = db.execute('SELECT s.document'+query+' ORDER BY s.type,s.id',args)
    records=[json.loads(r[0]) for r in rows]
    return {'records':records}


def overview(state,definition=None,limit=50):
    types=(definition or {}).get('types',{})
    ordered=sorted(state['records'],key=lambda r:(types.get(r['type'],{}).get('mode')!='current',-r['at'],r['type'],r['id']))
    records=[]
    for row in ordered[:limit]:
        fields=types.get(row['type'],{}).get('summary',[])
        value=row['value']
        summary={k:copy.deepcopy(value[k]) for k in fields if isinstance(value,dict) and k in value} if fields else {'value':copy.deepcopy(value)}
        records.append({k:copy.deepcopy(row.get(k)) for k in ('type','id','revision','refs','run_id','task_id','at')} | {'summary':summary})
    return {'records':records,'total':len(ordered),'complete':len(records)==len(ordered),
            'next_offset':len(records) if len(records)<len(ordered) else None}


def timeline_overview(db,timeline_id,definition,limit=50):
    query,args = record_query(timeline_id,'state',time_order=True)
    total = db.execute('SELECT count(*)'+query,args).fetchone()[0]
    current = [k for k,v in (definition or {}).get('types',{}).items() if v.get('mode')=='current']
    ranked = query + """ ORDER BY s.type IN (SELECT value FROM json_each(?)) DESC,
                  json_extract(s.document,'$.at') DESC,s.type,s.id LIMIT ?"""
    rows = db.execute('SELECT document FROM work_state WHERE rowid IN (SELECT s.rowid'+ranked+')',
                      [*args,json.dumps(current),limit])
    result = overview({'records':[json.loads(row[0]) for row in rows]},definition,limit)
    result.update(total=total,complete=total<=limit,next_offset=limit if total>limit else None)
    return result


def record_query(timeline_id, collection, *, type=None, id=None, revision=None, time_order=False):
    state = collection == 'state'
    table = 'work_state' if state else 'work_results'
    filters, args = ['s.timeline_id=?'], [timeline_id]
    for column, value in (('s.type' if state else "json_extract(s.document,'$.type')", type),
                          ('s.id', id), ('s.revision', revision)):
        if value is not None:
            filters.append(column+'=?')
            args.append(value)
    if state and revision is None:
        filters.append('NOT EXISTS (SELECT 1 FROM work_state n WHERE n.timeline_id=s.timeline_id AND n.type=s.type AND n.id=s.id AND n.revision>s.revision)')
    source = table+' s INDEXED BY work_state_time' if time_order else table+' s'
    return ' FROM '+source+' WHERE '+' AND '.join(filters), args


def record_page(db, timeline_id, collection, offset=0, limit=50, **filters):
    query,args = record_query(timeline_id,collection,**filters)
    total = db.execute('SELECT count(*)'+query,args).fetchone()[0]
    order = 's.type,s.id' if collection == 'state' else 's.rowid'
    rows = db.execute('SELECT s.document'+query+' ORDER BY '+order+' LIMIT ? OFFSET ?', [*args,limit,offset])
    records = [json.loads(row[0]) for row in rows]
    end = offset + len(records)
    return {'timeline_id':timeline_id,'records':records,'total':total,'next_offset':end if end < total else None}


def read(store,timeline_id,type=None,id=None,revision=None,offset=0,limit=50,*,collection='state'):
    from loop_anything.runtime import timelines
    if offset.__class__ is not int or offset<0 or limit.__class__ is not int or not 1<=limit<=200:
        raise Invalid('Invalid record page')
    if revision is not None and (not id or revision.__class__ is not int or revision < 1 or (collection == 'state' and not type)):
        raise Invalid('A historical state read needs type, id and positive revision' if collection == 'state' else 'A historical result read needs id and positive revision')
    with store.connection() as db:
        db.execute('BEGIN')
        timelines.get(db,timeline_id)
        page = record_page(db,timeline_id,collection,offset,limit,type=type,id=id,revision=revision)
        if revision is not None and not page['total']:
            raise Invalid('Unknown business record revision')
        return page


def apply(run,execution,updates):
    """Stage a batch in the existing report transaction; the Store commits it with tasks/results."""
    if not isinstance(updates,list):raise Invalid('envelope.state must be an array')
    if not updates:return
    state=run['business_state']
    indexed={(r['type'],r['id']):r for r in state['records']}
    changed=[]
    for update in updates:
        if not isinstance(update,dict) or set(update)-{'type','id','value','refs'} or not {'type','id','value'}<=set(update):
            raise Invalid('State update needs type, id, value and optional refs')
        kind=update['type'];ident=update['id']
        if not isinstance(kind,str) or not kind or not isinstance(ident,str) or not ident:
            raise Invalid('State needs a nonempty type and id')
        key=(kind,ident);old=indexed.get(key)
        refs=update.get('refs',[])
        if not isinstance(refs,list) or any(not isinstance(r,(dict,str)) for r in refs):
            raise Invalid('State refs must be a list of objects or strings')
        if old and digest(old['value'])==digest(update['value']) and old['refs']==refs:continue
        row=dict(type=kind,id=ident,revision=old['revision']+1 if old else 1,value=copy.deepcopy(update['value']),refs=copy.deepcopy(refs),
                 run_id=run['id'],task_id=execution['task_id'],execution_id=execution['id'],at=time.time())
        indexed[key]=row;changed.append(row)
    state['records']=list(indexed.values())
    run.setdefault('_state_updates',[]).extend(changed)


def persist(db,run,timeline):
    updates=run.pop('_state_updates',[])
    if not updates:return
    for row in updates:
        from loop_anything.runtime.events import emit
        emit(db,'state',timeline['id'],run['id'],row['id'],{'type':row['type'],'revision':row['revision']})
        db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)',(timeline['id'],row['type'],row['id'],row['revision'],json.dumps(row,ensure_ascii=False,allow_nan=False)))


def results(db,timeline_id):
    result={}
    for row in db.execute('SELECT document FROM work_results WHERE timeline_id=? ORDER BY id,revision',(timeline_id,)):
        record=json.loads(row[0]);result.setdefault(record['id'],[]).append(record)
    return result


def results_meta(db,timeline_id,*,full_ids=None):
    result={}
    full_list=sorted({rid for rid in (full_ids or ()) if isinstance(rid,str) and rid})
    if full_list:
        rows=db.execute(
            "SELECT id,revision,json_extract(document,'$.tasks') AS tasks,json_extract(document,'$.producer') AS producer,"
            "CASE WHEN id IN (SELECT value FROM json_each(?)) THEN document END AS full_doc "
            "FROM work_results WHERE timeline_id=? ORDER BY id,revision",
            (json.dumps(full_list),timeline_id),
        )
    else:
        rows=db.execute(
            "SELECT id,revision,json_extract(document,'$.tasks') AS tasks,json_extract(document,'$.producer') AS producer,NULL AS full_doc "
            "FROM work_results WHERE timeline_id=? ORDER BY id,revision",
            (timeline_id,),
        )
    for row in rows:
        item=json.loads(row['full_doc']) if row['full_doc'] is not None else {
            'id':row['id'],'revision':row['revision'],'tasks':row['tasks'],'producer':row['producer'],
        }
        result.setdefault(row['id'],[]).append(item)
    return result


def read_result(store,timeline_id,id,revision=None):
    from loop_anything.runtime import timelines
    with store.connection() as db:
        timelines.get(db,timeline_id)
        query,args=record_query(timeline_id,'results',id=id,revision=revision)
        row=db.execute('SELECT s.document'+query+' ORDER BY s.revision DESC LIMIT 1',args).fetchone()
        if row is None:raise Invalid('Result not found')
        return {'timeline_id':timeline_id,'record':json.loads(row[0])}


def save_results(db,run,store):
    for record in run.pop('_new_records',[]):
        from loop_anything.runtime.events import emit
        task=run['tasks'].get(record.get('tasks'),{})
        node=task.get('spec',{}).get('node')
        emit(db,'result',run['timeline_id'],run['id'],record['id'],{
            'type':record['type'],'revision':record['revision'],'task_id':record.get('tasks'),
            'node':node})
        db.execute('INSERT INTO work_results VALUES (?,?,?,?)',(run['timeline_id'],record['id'],record['revision'],json.dumps(record,ensure_ascii=False,allow_nan=False)))


def arrangements(db,timeline_id,tasks=None):
    entries={r[0]:json.loads(r[1]) for r in db.execute('SELECT key,document FROM work_arrangements WHERE timeline_id=?',(timeline_id,))}
    if tasks is None:return entries
    return {k:v for k,v in entries.items() if all(t['id'] in tasks for t in v['result']['tasks'])}


def save_arrangements(db,run):
    # New arrangements have already been checked by build_plan in this transaction.
    # Receipts inherited from another Run are read-only here.
    for key,value in run.get('arrangements',{}).items():
        if value['run_id']==run['id'] and not run.get('superseded_by'):
            db.execute("""INSERT INTO work_arrangements VALUES (?,?,?) ON CONFLICT(timeline_id,key)
                       DO UPDATE SET document=excluded.document WHERE document!=excluded.document""",
                       (run['timeline_id'],key,json.dumps(value,ensure_ascii=False,allow_nan=False)))
