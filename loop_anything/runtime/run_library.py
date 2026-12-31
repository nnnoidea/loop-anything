"""Run summaries and library management; execution state remains in Timeline."""
import json
import hashlib
import math
import shutil
import time
from pathlib import Path
from loop_anything.runtime.model import Invalid, Conflict


def user_name(value):
    if not isinstance(value, str):
        raise Invalid('created_by must be text')
    return value.strip()


def meaningful_event(kind, detail=None):
    if kind in ('observation', 'monitor_skipped', 'stale_monitor_report', 'agent_acquired', 'agent_released'):
        return False
    if kind == 'transition' and isinstance(detail, dict):
        return detail.get('from') != detail.get('to') or detail.get('event') not in ('progress', 'check_error')
    return True


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS loop_library (key TEXT PRIMARY KEY, archived_at REAL)')
    for name, fields in {
        'runs_activity': "json_extract(document,'$.last_activity_at') DESC, id",
        'runs_created': "json_extract(document,'$.created_at') DESC, id",
        'runs_author': "json_extract(document,'$.created_by'), json_extract(document,'$.last_activity_at') DESC, id",
        'runs_parent': "json_extract(document,'$.parent_call.run_id')",
        'runs_loop': "json_extract(document,'$.loop_key')",
        'runs_timeline': "json_extract(document,'$.timeline_id')",
    }.items():
        db.execute('CREATE INDEX IF NOT EXISTS '+name+' ON runs ('+fields+')')


def list_runs(store, query='', status='', created_by=None, loop_key='', loop_id='',
              created_from=None, created_to=None, active_from=None, active_to=None,
              sort='last_activity_at', order='desc', archived='exclude', parent_run_id=None,
              timeline_id=None, root_only=False, latest_per_timeline=False,
              limit=50, offset=0, run_ids=None, view='summary', known_revisions=None):
    if sort not in ('created_at', 'last_activity_at') or order not in ('asc', 'desc'):
        raise Invalid('Sort by created_at or last_activity_at, with asc or desc order')
    if archived not in ('exclude', 'include', 'only'):
        raise Invalid('archived must be exclude, include or only')
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
        raise Invalid('limit must be 1..200 and offset must be nonnegative')
    if type(root_only) is not bool or type(latest_per_timeline) is not bool:
        raise Invalid('Invalid root_only or latest_per_timeline')
    if timeline_id is not None and not isinstance(timeline_id, str):
        raise Invalid('timeline_id must be text')
    j = lambda key: "json_extract(r.document,'$."+key+"')"
    status_sql="CASE WHEN "+j('superseded_by')+" IS NOT NULL THEN 'continued' ELSE "+j('status')+" END"
    author = "coalesce("+j('created_by')+",'')"
    filters, args = [], []
    if run_ids is not None:
        filters.append('r.id IN (SELECT value FROM json_each(?))')
        args.append(json.dumps(run_ids))
    for key, value in [('status', status), ('loop_key', loop_key), ('parent_call.run_id', parent_run_id), ('timeline_id', timeline_id)]:
        if value is not None and value != '': filters.append((status_sql if key=='status' else j(key))+'=?'); args.append(value)
    if loop_id: filters.append('l.loop_id=?'); args.append(loop_id)
    if created_by is not None: filters.append(author+'=?'); args.append(user_name(created_by))
    if root_only: filters.append(j('parent_call.run_id')+' IS NULL')
    if archived != 'include': filters.append(j('archived_at')+(' IS NOT NULL' if archived == 'only' else ' IS NULL'))
    for field, value, op in [('created_at',created_from,'>='),('created_at',created_to,'<'),
                             ('last_activity_at',active_from,'>='),('last_activity_at',active_to,'<')]:
        if value is not None:
            if type(value) not in (int,float) or not math.isfinite(value):raise Invalid('Date bounds must be finite Unix timestamps')
            filters.append(j(field)+op+'?'); args.append(value)
    objective="coalesce(json_extract(w.document,'$.objective'),'')"
    if query:
        if not isinstance(query,str):raise Invalid('query must be text')
        filters.append("instr(lower(r.id||' '||coalesce("+j('title')+",'')||' '||"+author+
                       "||' '||coalesce(l.loop_name,'')||' '||"+objective+"),lower(?))>0")
        args.append(query)
    base=' FROM runs r LEFT JOIN loop_definition_meta l ON l.key='+j('loop_key')+' LEFT JOIN work_timelines w ON w.id='+j('timeline_id')
    where=' WHERE '+' AND '.join(filters) if filters else ''
    fields=['r.id AS id']+[(status_sql if k=='status' else j(k))+' AS '+k for k in ('title','status','loop_key','created_at','last_activity_at','archived_at','revision')]
    fields += [author+' AS created_by', "coalesce("+j('metadata_revision')+",0) AS metadata_revision",
               "l.loop_name AS loop_name", "l.loop_id AS loop_id",
               "l.version AS loop_version",
               j('parent_call.run_id')+' AS parent_run_id', "json_extract(w.document,'$.title') AS timeline_title",
               "json_extract(w.document,'$.active_run_id') AS active_run_id", objective+' AS objective', j('timeline_id')+' AS timeline_id']
    fold_by_timeline = bool(latest_per_timeline and not timeline_id and not parent_run_id and run_ids is None and view != 'revisions' and known_revisions is None)
    with store.connection() as db:
        db.execute('BEGIN')
        if not fold_by_timeline:
            total=db.execute('SELECT count(*)'+base+where,args).fetchone()[0]
        if view=='revisions' or known_revisions is not None:
            # Compare lightweight Run/observation identities, without reading task
            # or history partitions. Page changes after comparing the full scope.
            selection='SELECT r.id,'+j('revision')+' AS revision'+base+where+' ORDER BY '+j(sort)+' '+order+',r.id '+order
            selected_args=args
            if known_revisions is None:
                selection+=' LIMIT ? OFFSET ?'
                selected_args=args+[limit,offset]
            rows=[dict(row) for row in db.execute(selection,selected_args)]
            ids=json.dumps([row['id'] for row in rows])
            stamps={row['id']:[] for row in rows}
            observed=db.execute("""SELECT run_id,id,status FROM observation_jobs WHERE run_id IN (SELECT value FROM json_each(?))
                 UNION ALL SELECT run_id,job_id,'completed' FROM observation_views
                 WHERE run_id IN (SELECT value FROM json_each(?)) ORDER BY 1,2,3""",(ids,ids))
            for rid,job,status in observed:
                stamps[rid].append((job,status))
            for row in rows:
                jobs=stamps[row['id']]
                row['observation_stamp']=hashlib.sha256(json.dumps(jobs).encode()).hexdigest() if jobs else None
            result={}
            if known_revisions is not None:
                known={r['id']:r for r in known_revisions}
                result['removed_run_ids']=sorted(known.keys()-stamps.keys())
                changed=[r for r in rows if r!=known.get(r['id'])]
                total=len(changed)
                rows=changed[offset:offset+limit]
            return dict(result,runs=rows,total=total,next_offset=offset+len(rows) if offset+len(rows)<total else None)
        if fold_by_timeline:
            tl_group = "coalesce(NULLIF(" + j('timeline_id') + ",''), 'run:'||r.id)"
            active_rank = (
                "CASE "
                "WHEN " + j('timeline_id') + " IS NOT NULL AND r.id=json_extract(w.document,'$.active_run_id') AND " + status_sql + " IN ('running','paused') THEN 0 "
                "WHEN " + status_sql + " IN ('running','paused') THEN 1 "
                "WHEN " + j('timeline_id') + " IS NOT NULL AND r.id=json_extract(w.document,'$.active_run_id') THEN 2 "
                "ELSE 3 END"
            )
            cte = (
                "WITH ranked AS (SELECT " + ','.join(fields) + ", "
                + "count(*) OVER (PARTITION BY " + tl_group + ") AS timeline_run_count, "
                + "row_number() OVER (PARTITION BY " + tl_group + " ORDER BY " + active_rank + " ASC, "
                + "coalesce(" + j('last_activity_at') + "," + j('created_at') + ") DESC, " + j('created_at') + " DESC, r.id DESC) AS _rn"
                + base + where + ") "
            )
            all_folded = [dict(row) for row in db.execute(
                cte + f"SELECT * FROM ranked WHERE _rn=1 ORDER BY {sort} {order}, id {order}",
                args,
            )]
            total = len(all_folded)
            groups_map = {}
            loops_map = {}
            for row in all_folded:
                row.pop('_rn', None)
                cb = row['created_by']
                la = row['last_activity_at']
                g = groups_map.get(cb)
                if g is None:
                    groups_map[cb] = {'created_by': cb, 'count': 1, 'last_activity_at': la}
                else:
                    g['count'] += 1
                    if la is not None and (g['last_activity_at'] is None or la > g['last_activity_at']):
                        g['last_activity_at'] = la
                lid = row['loop_id']
                ca = row['created_at']
                lp = loops_map.get(lid)
                if lp is None:
                    loops_map[lid] = {'loop_id': lid, 'name': row['loop_name'], 'created_at': ca}
                else:
                    if ca is not None and (lp['created_at'] is None or ca > lp['created_at']):
                        lp['created_at'] = ca
                        lp['name'] = row['loop_name']
            groups = sorted(
                groups_map.values(),
                key=lambda g: (g['last_activity_at'] is None, -(g['last_activity_at'] or 0.0), g['created_by'] or ''),
            )
            loops = sorted(
                loops_map.values(),
                key=lambda lp: (lp['name'] is not None, lp['name'] or '', lp['loop_id'] is not None, lp['loop_id'] or ''),
            )
            rows = all_folded[offset:offset + limit]
        else:
            groups=[dict(row) for row in db.execute('SELECT '+author+' AS created_by,count(*) AS count,max('+j('last_activity_at')+') AS last_activity_at'+base+where+' GROUP BY '+author+' ORDER BY last_activity_at DESC,created_by',args)]
            loops=[dict(row) for row in db.execute('SELECT l.loop_id AS loop_id,l.loop_name AS name,max('+j('created_at')+') AS created_at'+base+where+' GROUP BY l.loop_id ORDER BY name,loop_id',args)]
            rows=[dict(row) for row in db.execute('SELECT '+','.join(fields)+base+where+' ORDER BY '+j(sort)+' '+order+',r.id '+order+' LIMIT ? OFFSET ?',args+[limit,offset])]
        if rows:
            page_ids = [row['id'] for row in rows]
            page_ids_json = json.dumps(page_ids)
            exec_counts = {
                r[0]: int(r[1])
                for r in db.execute(
                    "SELECT run_id, count(*) FROM timeline_parts "
                    "WHERE run_id IN (SELECT value FROM json_each(?)) AND section='attempts' GROUP BY run_id",
                    (page_ids_json,),
                )
            }
            task_counts_by_run = {}
            for r in db.execute(
                "SELECT run_id, json_extract(document,'$.status') AS st, count(*) FROM timeline_parts "
                "WHERE run_id IN (SELECT value FROM json_each(?)) AND section='tasks' GROUP BY 1, 2",
                (page_ids_json,),
            ):
                task_counts_by_run.setdefault(r[0], {})[r[1]] = int(r[2])
            child_counts = {
                r[0]: int(r[1])
                for r in db.execute(
                    "SELECT json_extract(document,'$.parent_call.run_id') AS pid, count(*) FROM runs "
                    "WHERE json_extract(document,'$.parent_call.run_id') IN (SELECT value FROM json_each(?)) GROUP BY 1",
                    (page_ids_json,),
                )
            }
            active_ids = [row['id'] for row in rows if row['status'] in ('running', 'paused')]
            user_actions = {}
            if active_ids:
                for urow in db.execute(
                    """WITH issues AS (
                           SELECT t.run_id, t.item AS task_id,
                               coalesce(json_extract(r.document,'$.task_dispositions.'||json_quote(t.item)||'.reason'),
                                        CASE WHEN json_extract(t.document,'$.contract_id') IS NOT NULL
                                             THEN coalesce(json_extract(r.document,'$.historical_contracts.'||json_quote(json_extract(t.document,'$.contract_id'))||'.node.label'),
                                                           json_extract(t.document,'$.spec.node'))
                                             ELSE coalesce(json_extract(l.document,'$.nodes.'||json_quote(json_extract(t.document,'$.spec.node'))||'.label'),
                                                           json_extract(t.document,'$.spec.node'))
                                        END) AS label,
                               row_number() OVER (PARTITION BY t.run_id ORDER BY t.position ASC) AS rn
                           FROM timeline_parts t JOIN runs r ON r.id=t.run_id
                           LEFT JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
                           WHERE t.run_id IN (SELECT value FROM json_each(?)) AND t.section='tasks'
                             AND json_extract(t.document,'$.status') IN ('waiting_user','approval')
                       )
                       SELECT run_id, task_id, label FROM issues WHERE rn=1""",
                    (json.dumps(active_ids),),
                ):
                    user_actions[urow['run_id']] = {'task_id': urow['task_id'], 'label': urow['label']}
            for row in rows:
                rid = row['id']
                row['execution_count'] = exec_counts.get(rid, 0)
                row['task_counts'] = task_counts_by_run.get(rid, {})
                if rid in user_actions:
                    row['user_action'] = user_actions[rid]
                row['child_count'] = child_counts.get(rid, 0)
        return {'runs':rows,'total':total,'groups':groups,'loops':loops,'limit':limit,'offset':offset,
                'next_offset':offset+len(rows) if offset+len(rows)<total else None}


def update_run(store, run_id, metadata_revision=None, title=None, created_by=None, archived=None):
    with store.edit(run_id) as run:
        return update_run_in_run(store, run, metadata_revision, title, created_by, archived)


def update_run_in_run(store, run, metadata_revision=None, title=None, created_by=None, archived=None):
    if metadata_revision is not None and metadata_revision != run.get('metadata_revision', 0):
        raise Conflict('Run metadata changed; reload and try again')
    if title is not None and (not isinstance(title,str) or not title.strip()):
        raise Invalid('title must be nonempty text')
    if created_by is not None:created_by=user_name(created_by)
    if archived is not None and type(archived) is not bool:raise Invalid('archived must be boolean')
    before=(run['title'],run.get('created_by',''),run.get('archived_at'))
    if title is not None:run['title']=title.strip()
    if created_by is not None:run['created_by']=created_by
    if archived is not None:run['archived_at']=(run.get('archived_at') or time.time()) if archived else None
    if before!=(run['title'],run.get('created_by',''),run.get('archived_at')):
        run['metadata_revision']=run.get('metadata_revision',0)+1
        store.log(run,'run_metadata','Run library information updated')
    result={k:run.get(k) for k in ('id','title','created_by','archived_at','last_activity_at','metadata_revision')}
    return result

def delete_run(store, run_id, metadata_revision=None, _db=None):
    from loop_anything.runtime.task_scope import process_active
    from contextlib import nullcontext
    with (nullcontext(_db) if _db is not None else store.connection()) as db:
        if not db.in_transaction:db.execute('BEGIN IMMEDIATE')
        run=store._load(db,run_id,include_history=False,include_arrangements=False,include_business_state=False,include_records=False)
        if metadata_revision is not None and metadata_revision != run.get('metadata_revision', 0):
            raise Conflict('Run metadata changed; reload and try again')
        if run['status'] not in ('completed','terminated') or any(process_active(e) for e in run['executions']):
            raise Conflict('End this Run and its active executions before deleting it')
        if db.execute("SELECT 1 FROM runs WHERE json_extract(document,'$.parent_call.run_id')=? LIMIT 1",(run_id,)).fetchone():
            raise Conflict('Delete or retain child Runs explicitly before deleting their parent')
        parent=run.get('parent_call',{}).get('run_id')
        if parent:
            row=db.execute('SELECT document FROM runs WHERE id=?',(parent,)).fetchone()
            if row and json.loads(row[0])['status'] not in ('completed','terminated'):
                raise Conflict('The parent Run still needs this child result')
        from loop_anything.runtime import timelines
        timelines.detach_source(db,run)
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'execution_sessions' in tables and db.execute("SELECT 1 FROM execution_sessions WHERE run_id=? AND json_extract(document,'$.state') IN ('starting','running','interrupted') LIMIT 1",(run_id,)).fetchone():
            raise Conflict('Run still has an active or unconfirmed execution session')
        if 'executor_calls' in tables:
            for job in db.execute("SELECT json_extract(document,'$.metadata.run_id') AS run_id FROM executor_calls WHERE json_extract(document,'$.applied') IS NOT 1"):
                if job['run_id']==run_id:
                    raise Conflict('Wait for the remote execution receipt to be applied before deleting this Run')
        if run.get('timeline_id'):
            timeline=timelines.get(db,run['timeline_id'])
            if timeline.get('active_run_id')==run_id:
                definition=run['loop_definition']
                timeline.update(active_run_id=None,loop_id=definition['id'],loop_name=definition.get('name') or definition['id'])
                if definition.get('state'):
                    timeline['state_definition']=definition['state']
                timelines.save(db,timeline)
                db.execute('DELETE FROM work_arrangements WHERE timeline_id=?',(timeline['id'],))
            timelines.append(db,timeline['id'],'deleted:'+run_id,'用户删除了此 Run 的执行记录；Timeline 保留。','action',
                             [{'run_id':run_id,'deleted':True}],actor='platform')
        if 'execution_file_snapshots' in tables:
            db.execute('DELETE FROM execution_file_snapshots WHERE run_id=?',(run_id,))
        db.execute('DELETE FROM timeline_parts WHERE run_id=?',(run_id,))
        db.execute('DELETE FROM runs WHERE id=?',(run_id,))
        if _db is None:db.commit()
    return {'deleted':True,'run_id':run_id}


def manage_loop(store, key=None, draft_id=None, revision=None, archived=None, delete=False):
    if bool(key)==bool(draft_id):raise Invalid('Supply exactly one key or draft_id')
    ident=key or draft_id; root=None; digest=None
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        table,field=('loop_definitions','key') if key else ('loop_drafts','id')
        row=db.execute('SELECT * FROM '+table+' WHERE '+field+'=?',(ident,)).fetchone()
        if row is None:raise Invalid('Unknown Loop')
        if draft_id and (type(revision) is not int or revision!=row['revision']):raise Conflict('Draft changed; read it again')
        if delete:
            if key:
                if db.execute("""SELECT 1 FROM runs WHERE json_extract(document,'$.loop_key')=? OR EXISTS
                        (SELECT 1 FROM json_each(document,'$.historical_contracts') WHERE json_extract(value,'$.loop_key')=?)
                        LIMIT 1""",(key,key)).fetchone():
                    raise Conflict('Runs still reference this Loop version; archive it to hide it while retaining history')
                def calls(implementations):
                    return any(candidate.get('kind')=='loop' and candidate['loop']['key']==key
                               for entry in implementations.values() for candidate in (entry or {}).get('options', {}).values())
                for other in db.execute('SELECT key,implementations FROM loop_definitions'):
                    if other['key']!=key and calls(json.loads(other['implementations'])):raise Conflict('Another Loop calls this version')
                for other in db.execute('SELECT document FROM loop_drafts'):
                    if calls(json.loads(other[0]).get('implementations',{})):raise Conflict('A draft calls this Loop version')
                package=db.execute('SELECT root,digest FROM loop_packages WHERE key=?',(key,)).fetchone()
                if package:root,digest=Path(package['root']),package['digest']
                db.execute('DELETE FROM loop_packages WHERE key=?',(key,))
                db.execute('DELETE FROM published_methods WHERE key=?',(key,))
            db.execute('DELETE FROM '+table+' WHERE '+field+'=?',(ident,))
            db.execute('DELETE FROM loop_library WHERE key=?',(ident,))
        else:
            if type(archived) is not bool:raise Invalid('archived must be boolean')
            db.execute('INSERT INTO loop_library VALUES (?,?) ON CONFLICT(key) DO UPDATE SET archived_at=excluded.archived_at',
                       (ident,time.time() if archived else None))
        db.commit()
    if delete and root and root.name==digest and not root.is_symlink() and root.parent.resolve()==(Path(store.filename).resolve().parent/'packages').resolve():
        shutil.rmtree(root,ignore_errors=True)
    return {'deleted':delete,'key':key,'draft_id':draft_id,
            **({'archived':archived} if not delete else {'package_files_retained':False})}
