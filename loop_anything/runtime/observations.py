"""Run-owned subscriptions and generation of Timeline observation views."""
import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loop_anything.runtime import checks, events, timelines
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import uid


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS published_methods(key TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS observations(
            run_id TEXT, name TEXT, timeline_id TEXT NOT NULL, generation TEXT NOT NULL,
            config TEXT NOT NULL, cursor INTEGER NOT NULL, due REAL, PRIMARY KEY(run_id,name));
        CREATE TABLE IF NOT EXISTS observation_jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, name TEXT NOT NULL,
            generation TEXT NOT NULL, reason TEXT NOT NULL, input TEXT, status TEXT NOT NULL, error TEXT, process_pid INTEGER, remote_call TEXT);
        CREATE INDEX IF NOT EXISTS observation_queue ON observation_jobs(status,run_id,name);
        CREATE INDEX IF NOT EXISTS observation_jobs_run ON observation_jobs(run_id,id);
        CREATE TABLE IF NOT EXISTS observation_views(
            run_id TEXT NOT NULL, name TEXT NOT NULL, timeline_id TEXT NOT NULL,
            job_id INTEGER NOT NULL, document TEXT NOT NULL, PRIMARY KEY(run_id,name));
        CREATE INDEX IF NOT EXISTS observation_views_timeline ON observation_views(timeline_id,name,job_id DESC);
        CREATE INDEX IF NOT EXISTS observation_views_tl_at ON observation_views(timeline_id,json_extract(document,'$.at') DESC);
        CREATE TRIGGER IF NOT EXISTS remove_observation_jobs AFTER DELETE ON observations BEGIN
            DELETE FROM observation_jobs WHERE run_id=old.run_id AND name=old.name;
        END;
        CREATE TRIGGER IF NOT EXISTS remove_run_observations AFTER DELETE ON runs BEGIN
            DELETE FROM observations WHERE run_id=old.id;
            DELETE FROM observation_views WHERE run_id=old.id;
        END;
    """)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def next_due(config, now):
    if 'every' in config:
        interval = config['every']
        if type(interval) not in (float, int) or not math.isfinite(interval) or interval <= 0:
            raise Invalid('every must be a positive interval in seconds')
        return now + interval
    if 'daily' in config:
        try:
            hour, minute = map(int, config['daily'].split(':'))
            local = datetime.fromtimestamp(now, ZoneInfo(config['timezone']))
            target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= local:
                target += timedelta(days=1)
            return target.timestamp()
        except (ValueError, KeyError, TypeError, AttributeError, ZoneInfoNotFoundError) as exc:
            raise Invalid('daily needs HH:MM and an IANA timezone') from exc
    return None


def validate(config):
    if not isinstance(config, dict):
        raise Invalid('Observation must be an object')
    steps = config.get('steps')
    if not isinstance(steps, list) or not steps:
        raise Invalid('Observation needs command or agent steps')
    for step in steps:
        if not isinstance(step, dict) or step.get('kind') not in ('command', 'agent'):
            raise Invalid('Observation steps use command or agent')
        from loop_anything.runtime.implementations import validate_implementation
        validate_implementation(step)
        if 'asset_manifest' in step and not (isinstance(step['asset_manifest'], list) and all(isinstance(p, str) for p in step['asset_manifest'])):
            raise Invalid('asset_manifest must list required package paths')
        if not step.get('command'):
            raise Invalid('Supply the observation command')
    match = config.get('on', {'kind': 'result'})
    if match is not None and (not isinstance(match, dict) or match.get('kind') not in
            ('result', 'state', 'task', 'run', 'monitor', 'current_run', 'signal', 'run_deleted')):
        raise Invalid('on must select a platform fact kind or be null')
    if 'condition' in config:
        checks.validate_expression(config['condition'])
    if 'every' in config and 'daily' in config:
        raise Invalid('Choose interval or daily schedule')
    next_due(config, time.time())
    if 'notify_on' in config and (not isinstance(config['notify_on'], list) or
                                  set(config['notify_on']) - {'event', 'schedule'}):
        raise Invalid('notify_on selects event or schedule')


def validate_defaults(definitions):
    if not isinstance(definitions, dict):
        raise Invalid('observations must map names to definitions')
    for name, config in definitions.items():
        if not isinstance(name, str) or not name.strip():
            raise Invalid('Observation needs a name')
        validate(config)


def snapshot(db, sub, trigger):
    timeline = timelines.get(db, sub['timeline_id'])
    return {'timeline': {k: timeline[k] for k in ('id', 'title', 'objective', 'constraints')},
            'run_id': sub['run_id'], 'trigger': trigger}


def queue(db, sub, reason, trigger=None):
    payload = encode(snapshot(db, sub, trigger))
    config = json.loads(sub['config'])
    if reason == 'event' and not config.get('each'):
        updated = db.execute("""UPDATE observation_jobs SET input=? WHERE run_id=? AND name=?
                AND generation=? AND reason='event' AND status='pending'
                AND remote_call IS NULL AND json_type(input,'$.step') IS NULL""",
                (payload, sub['run_id'], sub['name'], sub['generation']))
        if updated.rowcount:
            return
    db.execute("""INSERT INTO observation_jobs(run_id,name,generation,reason,input,status)
                  VALUES(?,?,?,?,?,'pending')""", (sub['run_id'], sub['name'], sub['generation'], reason, payload))


def overlay(defaults, patch):
    config = dict(defaults)
    if 'daily' in patch:
        config.pop('every', None)
    if 'every' in patch:
        config.pop('daily', None)
    config.update(patch)
    return config


def sync(db, run):
    defaults = run['loop_definition'].get('observations', {})
    overrides = run.get('observation_overrides', {})
    existing = {r['name']: r for r in db.execute('SELECT * FROM observations WHERE run_id=?', (run['id'],))}
    for name in set(defaults) | set(overrides) | set(existing):
        patch = overrides.get(name, {})
        config = overlay(defaults.get(name, {}), patch) if patch is not None else {}
        old = existing.get(name)
        if not config:
            if old:
                db.execute('DELETE FROM observations WHERE run_id=? AND name=?', (run['id'], name))
            continue
        validate(config)
        config['package_root'] = (run.get('configuration') or {}).get('package_root')
        config['loop_key'] = run['loop_key']
        packed = encode(config)
        now = time.time()
        if old:
            previous = json.loads(old['config'])
            if previous == config:
                continue
            metadata = {'loop_key', 'package_root', 'description'}
            changed = any(previous.get(k) != config.get(k) for k in (previous.keys() | config.keys()) - metadata)
            if not changed:
                db.execute('UPDATE observations SET config=? WHERE generation=?', (packed, old['generation']))
                continue
            db.execute('DELETE FROM observation_jobs WHERE generation=?', (old['generation'],))
            schedule_keys = ('every', 'daily', 'timezone')
            due = (next_due(config, now) if any(previous.get(k) != config.get(k) for k in schedule_keys)
                   else old['due'])
            db.execute('UPDATE observations SET config=?,generation=?,cursor=?,due=? WHERE generation=?',
                       (packed, uid('view'), events.position(db), due, old['generation']))
        else:
            db.execute('INSERT INTO observations VALUES(?,?,?,?,?,?,?)',
                       (run['id'], name, run['timeline_id'], uid('view'), packed, events.position(db), next_due(config, now)))
        sub = db.execute('SELECT * FROM observations WHERE run_id=? AND name=?', (run['id'], name)).fetchone()
        queue(db, sub, 'initial')


def dispatch(db, now, generation=None):
    high = events.position(db)
    query = """SELECT * FROM observations WHERE (
        (cursor<? AND coalesce(json_type(config,'$.on'), 'object') != 'null')
        OR due<=?
    )"""
    args = [high, now]
    if generation is not None:
        query += ' AND generation=?'
        args.append(generation)
    for sub in db.execute(query, args).fetchall():
        config = json.loads(sub['config'])
        match = config.get('on', {'kind': 'result'})
        due = sub['due']
        timeline = timelines.get(db, sub['timeline_id'])
        header = db.execute("SELECT json_extract(document,'$.status') FROM runs WHERE id=?", (sub['run_id'],)).fetchone()
        active = timeline.get('active_run_id') == sub['run_id'] and header and header[0] not in ('completed', 'terminated')
        last_match = None
        config_dirty = False
        if match:
            for event in db.execute("""SELECT * FROM platform_events WHERE (timeline_id=? OR
                    (kind='monitor' AND subject=?)) AND sequence>? AND sequence<=? ORDER BY sequence""",
                    (sub['timeline_id'], match.get('subject') if match.get('kind') == 'monitor' else None, sub['cursor'], high)):
                detail = json.loads(event['detail'])
                fact = dict(detail, sequence=event['sequence'], kind=event['kind'], subject=event['subject'], run_id=event['run_id'])
                if all(fact.get(k) == v for k, v in match.items()):
                    if config.get('each'):
                        queue(db, sub, 'event', fact)
                    else:
                        last_match = fact
                if ((fact['kind'] == 'run' and fact['run_id'] == sub['run_id'] and fact.get('status') in ('completed', 'terminated'))
                        or (fact['kind'] == 'current_run' and fact['run_id'] != sub['run_id'])):
                    config['on'] = None
                    config_dirty = True
                    break
            if not active and not config_dirty:
                config['on'] = None
                config_dirty = True
        if config_dirty:
            db.execute('UPDATE observations SET config=? WHERE generation=?', (encode(config), sub['generation']))
        if last_match is not None:
            queue(db, sub, 'event', last_match)
        if due is not None and due <= now and active:
            queue(db, sub, 'schedule')
            due = next_due(config, now)
        db.execute('UPDATE observations SET cursor=?,due=? WHERE generation=?',
                   (high, due if active else None, sub['generation']))


def condition_matches(db, expression, facts):
    from loop_anything.runtime import business_state
    from loop_anything.runtime.model import path
    tid = facts['timeline']['id']

    def read_path(key, size=False):
        parts = key.split('.') if isinstance(key, str) and key else list(key)
        root = parts[0] if parts else None
        if root in ('state', 'results'):
            query, args = business_state.record_query(tid, root)
            if len(parts) == 1 and size:
                return db.execute('SELECT count(*)' + query, args).fetchone()[0]
            order = ' ORDER BY s.type,s.id' if root == 'state' else ' ORDER BY s.rowid'
            if len(parts) > 1:
                index = int(parts[1])
                if index < 0:
                    index += db.execute('SELECT count(*)' + query, args).fetchone()[0]
                row = db.execute('SELECT s.document' + query + order + ' LIMIT 1 OFFSET ?', [*args, index]).fetchone()
                if index < 0 or row is None:
                    raise IndexError('Record outside observation snapshot')
                value = path(json.loads(row[0]), parts[2:])
            else:
                value = [json.loads(r[0]) for r in db.execute('SELECT s.document' + query + order, args)]
        elif root == 'trigger' and facts.get('trigger') and (len(parts) == 1 or parts[1] == 'record'):
            trigger = dict(facts['trigger'])
            if trigger['kind'] in ('state', 'result'):
                collection = 'state' if trigger['kind'] == 'state' else 'results'
                page = business_state.record_page(db, tid, collection, id=trigger['subject'], revision=trigger['revision'],
                                                  type=trigger.get('type'), limit=1)
                trigger['record'] = page['records'][0]
            value = path(trigger, parts[1:])
        else:
            value = path(facts, parts)
        return len(value) if size else value

    return checks.evaluate(expression, facts, read_path=read_path)


def recover(db, store):
    db.execute("""UPDATE observation_jobs SET status='failed',error='上次脚本执行结果未知，未自动重跑'
        WHERE status IN ('preparing','running') AND remote_call IS NULL AND json_type(input,'$.executing_step')='integer'""")
    db.execute("UPDATE observation_jobs SET status='pending',process_pid=NULL WHERE status IN ('claimed','preparing','running')")


def log_outcome(store, db, job, status, error=None):
    with store.edit(job['run_id'], _db=db) as run:
        store.log(run, 'observation_' + status, job['name'], detail=dict(name=job['name'], job=job['id'], error=error))


def release_receipts(engine):
    with engine.store.connection() as db:
        rows = db.execute("""SELECT id FROM executor_calls c
            WHERE json_extract(document,'$.metadata.kind')='observation'
            AND json_extract(document,'$.applied') IS NOT 1
            AND json_extract(document,'$.state') IN ('completed','failed')
            AND NOT EXISTS (SELECT 1 FROM observation_jobs j WHERE j.remote_call=c.id
                            AND j.status!='failed')""").fetchall()
    for row in rows:
        engine.executors.applied(row['id'])


def collect(store):
    from loop_anything.runtime.work import transaction
    now = time.time()
    with store.connection() as db:
        high = events.position(db)
        needs_work = bool(
            db.execute(
                "SELECT 1 FROM observations WHERE "
                "(cursor<? AND coalesce(json_type(config,'$.on'), 'object') != 'null') OR due<=? LIMIT 1",
                (high, now),
            ).fetchone()
            or db.execute("SELECT 1 FROM observation_jobs WHERE status='pending' LIMIT 1").fetchone()
            or db.execute(
                "SELECT 1 FROM observation_jobs j WHERE j.status='remote' AND EXISTS("
                "SELECT 1 FROM executor_calls c WHERE c.id=j.remote_call "
                "AND json_extract(c.document,'$.state') IN ('completed','failed','unknown')) LIMIT 1"
            ).fetchone()
        )
        if not needs_work:
            cursor = db.execute(
                "SELECT min(cursor) FROM observations WHERE coalesce(json_type(config,'$.on'), 'object') != 'null'"
            ).fetchone()[0]
            cutoff = high if cursor is None else cursor
            if not db.execute('SELECT 1 FROM platform_events WHERE sequence<=? LIMIT 1', (cutoff,)).fetchone():
                return []
    with transaction(store) as db:
        dispatch(db, time.time())
        db.execute("""UPDATE observation_jobs SET status='pending',error=NULL WHERE status='remote' AND EXISTS(
            SELECT 1 FROM executor_calls WHERE executor_calls.id=observation_jobs.remote_call
            AND json_extract(document,'$.state') IN ('completed','failed','unknown'))""")
        jobs = db.execute("""SELECT j.*,s.timeline_id,s.config AS config
            FROM observation_jobs j JOIN observations s ON s.run_id=j.run_id AND s.name=j.name WHERE j.status='pending' AND j.id=(
            SELECT min(p.id) FROM observation_jobs p WHERE p.generation=j.generation
            AND p.status IN ('pending','claimed','preparing','running','remote')) ORDER BY j.id""").fetchall()
        for job in jobs:
            db.execute("UPDATE observation_jobs SET status='claimed' WHERE id=?", (job['id'],))
        cursor = db.execute(
            "SELECT min(cursor) FROM observations WHERE coalesce(json_type(config,'$.on'), 'object') != 'null'"
        ).fetchone()[0]
        db.execute('DELETE FROM platform_events WHERE sequence<=?', (events.position(db) if cursor is None else cursor,))
    return jobs


def execute(engine, job):
    from loop_anything.paths import platform_skill_directory
    from loop_anything.runtime.executors import run, RemotePending
    from loop_anything.runtime.work import transaction
    config = json.loads(job['config'])
    try:
        with transaction(engine.store) as db:
            claimed = db.execute("UPDATE observation_jobs SET status='running' WHERE id=? AND status='claimed'", (job['id'],))
            if not claimed.rowcount:
                return
            active = timelines.get(db, job['timeline_id']).get('active_run_id')
            if active and active != job['run_id']:
                db.execute('DELETE FROM observation_jobs WHERE id=?', (job['id'],))
                return
        checkpoint = json.loads(job['input'])
        first = checkpoint.get('step', 0)
        previous = checkpoint.get('previous')
        remaining = config['steps'][first:]
        facts = {k: v for k, v in checkpoint.items() if k in ('timeline', 'trigger', 'run_id')}
        facts['reason'] = job['reason']
        if first == 0 and not job['remote_call'] and 'condition' in config:
            with engine.store.connection() as db:
                matches = condition_matches(db, config['condition'], facts)
            if not matches:
                with transaction(engine.store) as db:
                    db.execute('DELETE FROM observation_jobs WHERE id=?', (job['id'],))
                return
        for index, step in enumerate(remaining, first):
            with engine.store.connection() as db:
                if not db.execute('SELECT 1 FROM observation_jobs WHERE id=?', (job['id'],)).fetchone():
                    return
            step = engine.implementation(dict(step))
            from loop_anything.runtime.agent_prompt import process_prompt
            context = dict(run_id=job['run_id'], timeline_id=job['timeline_id'], loop_key=config['loop_key'],
                           platform_url=getattr(engine, 'platform_url', None), reason=job['reason'],
                           platform_client=str(platform_skill_directory() / 'scripts/call.py'))
            if not step.get('executor'):
                context.update(facts)
            if previous is not None:
                context['previous'] = previous
            template = step.get('prompt', '{{context}}') if step['kind'] == 'agent' else None
            prompt = process_prompt(step, context, template)
            cwd = step.get('cwd') or config.get('package_root')
            if cwd and config.get('package_root') and not Path(cwd).is_absolute():
                cwd = str(Path(config['package_root']) / cwd)
            ident = f"observation-{job['id']}-{index}"
            meta = {'kind': 'observation', 'loop_key': config['loop_key'], 'run_id': job['run_id'], 'job_id': job['id'], 'step': index}
            if step.get('executor'):
                with transaction(engine.store) as db:
                    if not db.execute('UPDATE observation_jobs SET remote_call=? WHERE id=?', (ident, job['id'])).rowcount:
                        return
                try:
                    process = run(engine, step, step['command'], prompt, step.get('timeout'), cwd, engine.stopping,
                                  ident=ident, metadata=meta)
                except RemotePending:
                    with transaction(engine.store) as db:
                        db.execute("UPDATE observation_jobs SET status='remote',remote_call=? WHERE id=?", (ident, job['id']))
                    with engine.executors.lock:
                        engine.executors.waiting.pop(ident, None)
                    return
            else:
                from loop_anything.runtime.host_runtime import run_command
                from loop_anything.runtime.process_session import ProcessSession
                session = ProcessSession(ident, step) if step['kind'] == 'agent' or step.get('terminal') else None
                with transaction(engine.store) as db:
                    if not db.execute("UPDATE observation_jobs SET input=json_set(input,'$.executing_step',?) WHERE id=? AND status='running'",
                                      (index, job['id'])).rowcount:
                        return
                process = run_command(step['command'], prompt, step.get('timeout'), cwd, engine.stopping, session, context)
            if process.returncode:
                raise Invalid(process.stderr.strip() or 'Observation command failed')
            output = json.loads(process.stdout)
            if not isinstance(output, dict):
                raise Invalid('Observation must return a JSON object')
            previous = output
            with transaction(engine.store) as db:
                changed = db.execute("""UPDATE observation_jobs
                    SET input=json_set(json_remove(input,'$.executing_step'),'$.step',?,'$.previous',json(?)),process_pid=NULL,remote_call=NULL WHERE id=?""",
                    (index + 1, encode(output), job['id'])).rowcount
            if step.get('executor'):
                engine.executors.applied(ident)
                with engine.executors.lock:
                    engine.executors.waiting.pop(ident, None)
            if not changed:
                return
        output = previous
        validate_view(output)
        with transaction(engine.store) as db:
            if not db.execute('SELECT 1 FROM observation_jobs WHERE id=?', (job['id'],)).fetchone():
                return
            active = timelines.get(db, job['timeline_id']).get('active_run_id')
            if active and active != job['run_id']:
                db.execute('DELETE FROM observation_jobs WHERE id=?', (job['id'],))
                return
            if db.execute('SELECT 1 FROM observations WHERE generation=?', (job['generation'],)).fetchone():
                view = {'run_id': job['run_id'], 'at': time.time(), 'view': output}
                db.execute("""INSERT INTO observation_views(run_id,name,timeline_id,job_id,document) VALUES(?,?,?,?,?)
                    ON CONFLICT(run_id,name) DO UPDATE SET timeline_id=excluded.timeline_id,
                    job_id=excluded.job_id,document=excluded.document WHERE job_id<excluded.job_id""",
                    (job['run_id'], job['name'], job['timeline_id'], job['id'], encode(view)))
            if job['reason'] in config.get('notify_on', []) and output.get('notify', True):
                from loop_anything.runtime.notifications import enqueue
                with engine.store.edit(job['run_id'], _db=db) as current:
                    message = output.get('summary') or job['name']
                    from loop_anything.runtime import work as work_runtime
                    base = work_runtime.preferred_http_base(config.get('web_url', ''), getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''), shareable_only=True)
                    if base:
                        message += '\n' + base + '/#work/timelines/' + job['timeline_id']
                    enqueue(engine.store, current, 'observation:' + str(job['id']), {'message': message, 'route': config.get('route', 'default')})
            if db.execute("SELECT 1 FROM observation_jobs WHERE run_id=? AND name=? AND status='failed' AND id<? LIMIT 1",
                          (job['run_id'], job['name'], job['id'])).fetchone():
                log_outcome(engine.store, db, job, 'recovered')
            db.execute("DELETE FROM observation_jobs WHERE run_id=? AND name=? AND (id=? OR (status='failed' AND id<?))",
                       (job['run_id'], job['name'], job['id'], job['id']))
    except Exception as exc:
        detected = time.time()
        from loop_anything.runtime import recovery, recovery_guardian
        shared_busy = recovery.sqlite_busy(exc)
        if shared_busy:
            recovery_guardian.run_guarded(recovery_guardian.record, engine.store.filename, 'sqlite_writer_busy')
        with recovery_guardian.persist_outcome(engine.store, 'observation', job['run_id'], job['id'], job['generation']), transaction(engine.store) as db:
            changed = db.execute("UPDATE observation_jobs SET status='failed',error=? WHERE id=?", (str(exc), job['id']))
            if changed.rowcount:
                if shared_busy or not recovery.record_failure(db, job, detected):
                    db.execute('UPDATE observation_jobs SET input=NULL WHERE id=?', (job['id'],))
                else:
                    db.execute("""UPDATE observation_jobs SET input=NULL WHERE id=? AND
                        (length(CAST(input AS BLOB))>1048576 OR coalesce(json_extract(input,'$.step'),0)!=?)""",
                        (job['id'], len(config['steps'])))
                log_outcome(engine.store, db, job, 'failed', str(exc))


def validate_view(view):
    if not isinstance(view.get('summary', ''), str) or not isinstance(view.get('series', []), list):
        raise Invalid('Return summary text and/or chart series')
    for line in view.get('series', []):
        if not isinstance(line, dict) or not isinstance(line.get('label'), str) or not isinstance(line.get('points'), list):
            raise Invalid('Chart series need label and points')
        for point in line['points']:
            if not isinstance(point, list) or len(point) != 2 or any(type(v) not in (int, float) or not math.isfinite(v) for v in point):
                raise Invalid('Chart points must be finite numeric [x,y] pairs')
    if 'notify' in view and type(view['notify']) is not bool:
        raise Invalid('notify must be a boolean')
    if 'image_png' in view and not isinstance(view['image_png'], str):
        raise Invalid('image_png needs base64 PNG text')
    if not any(view.get(k) for k in ('summary', 'series', 'image_png')):
        raise Invalid('Return a summary, series or image_png')
    encode(view)


def overview(db, timeline_id):
    views = [dict(name=r['name'], **json.loads(r['document'])) for r in db.execute(
        """WITH ranked AS (
               SELECT name,document,row_number() OVER(PARTITION BY name ORDER BY coalesce(json_extract(document,'$.at'),0) DESC, job_id DESC) AS rn
               FROM observation_views WHERE timeline_id=?)
           SELECT name,document FROM ranked WHERE rn=1 ORDER BY name""", (timeline_id,))]
    arrangements = []
    for row in db.execute("""SELECT s.* FROM observations s JOIN work_timelines t ON t.id=s.timeline_id
                    WHERE t.id=? AND json_extract(t.document,'$.active_run_id')=s.run_id ORDER BY s.name""", (timeline_id,)):
        config = json.loads(row['config'])
        job = db.execute("""SELECT status,error,process_pid,remote_call FROM observation_jobs WHERE run_id=? AND name=? ORDER BY
                       CASE status WHEN 'claimed' THEN 1 WHEN 'running' THEN 1 WHEN 'remote' THEN 1 WHEN 'pending' THEN 2 ELSE 3 END,id DESC LIMIT 1""",
                       (row['run_id'], row['name'])).fetchone()
        arrangements.append({'name': row['name'], 'run_id': row['run_id'], 'description': config.get('description', ''),
                             'on': config.get('on', {'kind': 'result'}), 'next_at': row['due'],
                             'status': job['status'] if job else 'idle', 'error': job['error'] if job else None,
                             'pid': job['process_pid'] if job else None, 'remote_call': job['remote_call'] if job else None})
    return {'views': views, 'arrangements': arrangements}


def refresh(db, run, name, confirmed_stopped=False):
    sub = db.execute('SELECT * FROM observations WHERE run_id=? AND name=?', (run['id'], name)).fetchone()
    if not sub:
        raise Invalid('Unknown observation')
    queue(db, sub, 'manual')
    return {'queued': True, 'run_id': run['id'], 'timeline_id': run['timeline_id']}


def put_view(db, run, name, view):
    """Push a derived observation view (summary, series, and/or image_png) directly onto a Run/Timeline."""
    from loop_anything.runtime.model import Conflict
    if run.get('status') in ('completed', 'terminated'):
        raise Conflict('Cannot push observation view onto an ended Run')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise Invalid('Observation name must be 1..120 characters')
    clean_name = name.strip()
    if not isinstance(view, dict):
        raise Invalid('view must be an object containing summary, series, and/or image_png')
    validate_view(view)
    now = time.time()
    prev = db.execute(
        'SELECT max(CASE WHEN typeof(job_id)=\'integer\' THEN job_id ELSE 0 END) FROM observation_views WHERE run_id=? AND name=?',
        (run['id'], clean_name),
    ).fetchone()
    max_job = db.execute('SELECT coalesce(max(id), 0) FROM observation_jobs').fetchone()
    next_id = max(int((prev[0] or 0) if prev else 0), int((max_job[0] or 0) if max_job else 0)) + 1
    doc = {'run_id': run['id'], 'at': now, 'source': 'push', 'view': view}
    db.execute(
        """INSERT INTO observation_views(run_id, name, timeline_id, job_id, document) VALUES (?,?,?,?,?)
           ON CONFLICT(run_id, name) DO UPDATE SET timeline_id=excluded.timeline_id,
           job_id=excluded.job_id, document=excluded.document""",
        (run['id'], clean_name, run['timeline_id'], next_id, encode(doc)),
    )
    return {'ok': True, 'run_id': run['id'], 'timeline_id': run['timeline_id'], 'name': clean_name, 'at': now, 'view': view}
