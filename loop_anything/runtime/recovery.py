"""Object-scoped opt-in Run recovery; never dispatch a business command to repair a reading."""
import json
import os
import sqlite3
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import uid

VIEW_MODES = ('agent_view', 'agent_view_and_tasks')
TASK_MODES = ('agent_tasks', 'agent_view_and_tasks')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(request, timeout):
    endpoint = urlsplit(request.full_url)
    if endpoint.scheme != 'https' and not (endpoint.scheme == 'http' and endpoint.hostname in ('localhost', '127.0.0.1', '::1')):
        raise Invalid('恢复服务仅支持 HTTPS 或本机回环地址')
    return build_opener(NoRedirect()).open(request, timeout=timeout)


def sqlite_busy(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, 'sqlite_errorcode', None)
    return ((code & 255) in (5, 6) if code is not None else
            str(error).lower() in ('database is locked', 'database table is locked', 'database is busy'))


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS run_recovery_policy(
            run_id TEXT PRIMARY KEY, version TEXT NOT NULL, mode TEXT NOT NULL, notify TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS view_repairs(
            job_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, generation TEXT NOT NULL, version TEXT NOT NULL,
            name TEXT NOT NULL, detected REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS view_repairs_state ON view_repairs(state,detected);
        CREATE INDEX IF NOT EXISTS view_repairs_run ON view_repairs(run_id,job_id DESC);
        CREATE INDEX IF NOT EXISTS observation_jobs_generation_id ON observation_jobs(generation,id);
        CREATE TABLE IF NOT EXISTS recovery_notices(id TEXT PRIMARY KEY, run_id TEXT NOT NULL, message TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS task_reviews(id TEXT PRIMARY KEY,run_id TEXT NOT NULL,task_id TEXT NOT NULL,
            execution_id TEXT,version TEXT NOT NULL,detected REAL NOT NULL,state TEXT NOT NULL,detail TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS task_reviews_queue ON task_reviews(state,detected);
        CREATE INDEX IF NOT EXISTS task_reviews_run ON task_reviews(run_id,detected DESC);
        CREATE TRIGGER IF NOT EXISTS fence_run_recovery AFTER UPDATE OF document ON runs
        WHEN EXISTS(SELECT 1 FROM run_recovery_policy WHERE run_id=new.id) AND
            (json_extract(new.document,'$.status')!='running' OR json_extract(new.document,'$.superseded_by') IS NOT NULL)
        BEGIN
            UPDATE view_repairs SET state='cancelled',detail='Run 已暂停、结束或接续'
            WHERE run_id=new.id AND state IN ('pending','claimed');
            UPDATE task_reviews SET state='cancelled',detail='Run 已暂停、结束或接续'
            WHERE run_id=new.id AND state IN ('pending','claimed');
        END;
        CREATE TRIGGER IF NOT EXISTS remove_run_recovery AFTER DELETE ON runs BEGIN
            DELETE FROM run_recovery_policy WHERE run_id=old.id;
            DELETE FROM view_repairs WHERE run_id=old.id;
            DELETE FROM recovery_notices WHERE run_id=old.id;
            DELETE FROM task_reviews WHERE run_id=old.id;
        END;
    """)


def policy(db, run_id):
    row = db.execute('SELECT * FROM run_recovery_policy WHERE run_id=?', (run_id,)).fetchone()
    return dict(row) if row else {'mode': 'off', 'notify': 'existing', 'version': None}


def configure_run(db, run, options):
    if not isinstance(options, dict) or set(options) - {'mode', 'notify'}:
        raise Invalid('故障策略需要 mode 和可选的 notify')
    mode, notify = options.get('mode'), options.get('notify', 'existing')
    if mode not in ('off', *VIEW_MODES, *TASK_MODES) or notify not in ('existing', 'immediate', 'unverified'):
        raise Invalid('不支持的故障处理或通知策略')
    if mode == 'off' and notify == 'unverified':
        raise Invalid('延后至修复未验证时通知需要先开启修复')
    if mode != 'off' and (run.get('superseded_by') or run.get('identity_read_only') or
                          run['settings'].get('fallback_node') or run['settings'].get('global_agent_node')):
        raise Invalid('此 Run 不可接手，或已有 Loop 恢复者')
    old = policy(db, run['id'])
    if (mode, notify) != (old['mode'], old['notify']):
        db.execute('INSERT OR REPLACE INTO run_recovery_policy VALUES(?,?,?,?)', (run['id'], uid('policy'), mode, notify))
        db.execute("UPDATE view_repairs SET state='cancelled', detail='策略已修改' WHERE run_id=? AND state IN ('pending','claimed')", (run['id'],))
        db.execute("UPDATE task_reviews SET state='cancelled', detail='策略已修改' WHERE run_id=? AND state IN ('pending','claimed')", (run['id'],))
    return policy(db, run['id'])


def queue_notice(db, run_id, key, message):
    db.execute('INSERT OR IGNORE INTO recovery_notices VALUES(?,?,?)', (key, run_id, message))


def drain_notices(store):
    from loop_anything.runtime.work import transaction
    from loop_anything.runtime.notifications import enqueue
    with store.connection() as db:
        pending = db.execute('SELECT id FROM recovery_notices ORDER BY rowid LIMIT 10').fetchall()
    for item in pending:
        with transaction(store) as db:
            row = db.execute('SELECT * FROM recovery_notices WHERE id=?', (item['id'],)).fetchone()
            if row:
                writable = db.execute(
                    "SELECT 1 FROM runs WHERE id=? AND NOT coalesce(json_extract(document,'$.identity_read_only'),0)",
                    (row['run_id'],),
                ).fetchone()
                if writable:
                    with store.edit(row['run_id'], _db=db) as run:
                        enqueue(store, run, row['id'], {'message': row['message']})
                db.execute('DELETE FROM recovery_notices WHERE id=?', (item['id'],))


def notice(db, event, phase, message):
    queue_notice(db, event['run_id'], f"view-repair:{event['job_id']}:{phase}", f"观测「{event['name']}」：{message}")


def record_failure(db, job, detected):
    options = policy(db, job['run_id'])
    enabled = options['mode'] in VIEW_MODES
    if not enabled and not (options['mode'] == 'off' and options['notify'] == 'immediate'):
        return False
    state = 'pending' if enabled else 'recorded'
    added = db.execute('INSERT OR IGNORE INTO view_repairs VALUES(?,?,?,?,?,?,?,?)',
                       (job['id'], job['run_id'], job['generation'], options['version'], job['name'], detected, state, '观测失败'))
    if added.rowcount and options['notify'] == 'immediate':
        notice(db, dict(run_id=job['run_id'], job_id=job['id'], name=job['name']), 'detected', '观测失败')
    return enabled


def checkpoint(db, event, *, output=False):
    from loop_anything.runtime.observations import validate_view
    fields = 's.timeline_id,j.input' if output else 's.timeline_id'
    row = db.execute('SELECT ' + fields + """ FROM observation_jobs j
        JOIN observations s ON s.run_id=j.run_id AND s.name=j.name AND s.generation=j.generation
        JOIN runs r ON r.id=j.run_id JOIN work_timelines t ON t.id=s.timeline_id
        WHERE j.id=? AND j.run_id=? AND j.generation=? AND j.status='failed'
        AND json_extract(r.document,'$.status')='running' AND NOT coalesce(json_extract(r.document,'$.identity_read_only'),0)
        AND NOT coalesce(length(json_extract(r.document,'$.superseded_by')),0)
        AND NOT coalesce(length(json_extract(r.document,'$.settings.fallback_node')),0)
        AND NOT coalesce(length(json_extract(r.document,'$.settings.global_agent_node')),0)
        AND j.remote_call IS NULL AND NOT EXISTS(SELECT 1 FROM json_each(s.config,'$.notify_on') WHERE value=j.reason)
        AND j.input IS NOT NULL AND length(CAST(j.input AS BLOB))<=1048576
        AND json_extract(j.input,'$.step')=json_array_length(s.config,'$.steps')
        AND json_extract(t.document,'$.active_run_id')=r.id
        AND NOT EXISTS(SELECT 1 FROM observation_jobs n WHERE n.generation=j.generation AND n.id>j.id)
        AND NOT EXISTS(SELECT 1 FROM observation_views v WHERE v.run_id=j.run_id AND v.name=j.name AND v.job_id>=j.id)""",
        (event['job_id'], event['run_id'], event['generation'])).fetchone()
    if not row or not output:
        return row
    saved = json.loads(row['input'])
    if not isinstance(saved.get('previous'), dict):
        return None
    try:
        validate_view(saved['previous'])
    except (Invalid, ValueError, TypeError, AttributeError):
        return None
    return json.dumps({'run_id': event['run_id'], 'at': time.time(), 'view': saved['previous']}, ensure_ascii=False)


def model_choice(evidence, actions):
    endpoint = os.environ.get('LOOP_REPAIR_AGENT_URL', '')
    model = os.environ.get('LOOP_REPAIR_AGENT_MODEL', '')
    if not endpoint or not model:
        return 'manual'
    headers = {'Content-Type': 'application/json'}
    if os.environ.get('LOOP_REPAIR_AGENT_KEY'):
        headers['Authorization'] = 'Bearer ' + os.environ['LOOP_REPAIR_AGENT_KEY']
    payload = {'model': model, 'messages': [
        {'role': 'system', 'content': 'Choose one of ' + ', '.join(actions) + '. Return only JSON with one action key. No tools.'},
        {'role': 'user', 'content': evidence}],
        'response_format': {'type': 'json_object'}}
    request = Request(endpoint, data=json.dumps(payload).encode(), headers=headers, method='POST')
    with post(request, timeout=10) as response:
        message = json.loads(response.read(32768))['choices'][0]['message']['content']
    choice = json.loads(message)
    return choice['action'] if isinstance(choice, dict) and set(choice) == {'action'} and choice['action'] in actions else 'manual'


def propose():
    return model_choice('View persistence failed. A complete validated checkpoint exists, no notification or execution is needed. Restore the view?',
                        ('publish_view', 'manual'))


def settle(db, event, state, detail):
    db.execute('UPDATE view_repairs SET state=?, detail=? WHERE job_id=?', (state, detail, event['job_id']))
    setting = policy(db, event['run_id'])
    if setting['version'] == event['version'] and (setting['notify'] == 'immediate' or
                                                    (setting['notify'] == 'unverified' and state != 'verified')):
        notice(db, event, state, detail)


def expire_claims(store):
    from loop_anything.runtime.work import transaction
    cutoff = time.time() - 30
    for table in ('view_repairs', 'task_reviews'):
        with store.connection() as db:
            due = db.execute(f"SELECT 1 FROM {table} WHERE state IN ('pending','claimed') AND detected<=? LIMIT 1", (cutoff,)).fetchone()
        if due:
            with transaction(store) as db:
                for event in db.execute(f"SELECT * FROM {table} WHERE state IN ('pending','claimed') AND detected<=? LIMIT 32", (cutoff,)).fetchall():
                    if table == 'view_repairs':
                        settle(db, event, 'manual', '已超时，未重跑任务')
                    else:
                        db.execute("UPDATE task_reviews SET state='manual',detail='诊断超时，未重新提交' WHERE id=?", (event['id'],))
                        setting = policy(db, event['run_id'])
                        if setting['version'] == event['version'] and setting['notify'] in ('immediate', 'unverified'):
                            queue_notice(db, event['run_id'], event['id'] + ':manual', f"节点 {event['task_id']}：诊断超时，需人工查看")


def advance(store, decide=propose):
    from loop_anything.runtime.work import transaction
    with store.connection() as db:
        pending = db.execute("""SELECT * FROM view_repairs WHERE state IN ('pending','applied') OR
            (state='claimed' AND detected<=?) ORDER BY detected LIMIT 16""", (time.time() - 30,)).fetchall()
    for candidate in pending:
        with transaction(store) as db:
            event = db.execute('SELECT * FROM view_repairs WHERE job_id=?', (candidate['job_id'],)).fetchone()
            if not event or event['state'] != candidate['state']:
                continue
            if event['state'] == 'applied':
                receipt = db.execute("""SELECT v.job_id FROM observation_views v JOIN observations s
                    ON s.run_id=v.run_id AND s.name=v.name WHERE v.run_id=? AND v.name=? AND s.generation=?""",
                    (event['run_id'], event['name'], event['generation'])).fetchone()
                verified = receipt and receipt[0] >= event['job_id']
                settle(db, event, 'verified' if verified else 'manual', '已验证：观测视图已恢复' if verified else '视图恢复未确认')
                continue
            if policy(db, event['run_id'])['version'] != event['version']:
                settle(db, event, 'cancelled', '策略已修改')
                continue
            if time.time() >= event['detected'] + 30:
                settle(db, event, 'manual', '已超时，未重跑任务')
                continue
            db.execute("UPDATE view_repairs SET state='claimed' WHERE job_id=?", (event['job_id'],))
        with store.connection() as db:
            document = checkpoint(db, event, output=True)
        try:
            action = decide() if document else 'manual'
        except Exception:
            action = 'manual'
        with transaction(store) as db:
            current = db.execute('SELECT * FROM view_repairs WHERE job_id=?', (event['job_id'],)).fetchone()
            if not current or current['state'] != 'claimed' or policy(db, event['run_id'])['version'] != event['version']:
                continue
            proof = checkpoint(db, event) if action == 'publish_view' and time.time() < event['detected'] + 30 else None
            if not proof:
                settle(db, event, 'manual', 'Agent 未能安全修复，需人工查看' if document else '无可安全重用的检查点，未重跑脚本')
                continue
            db.execute('INSERT OR REPLACE INTO observation_views VALUES(?,?,?,?,?)',
                       (event['run_id'], event['name'], proof[0], event['job_id'], document))
            db.execute('DELETE FROM observation_jobs WHERE id=?', (event['job_id'],))
            db.execute("UPDATE view_repairs SET state='applied',detail='已写入，待核验' WHERE job_id=?", (event['job_id'],))


TASK_ADVICE = {
    'check_receipt': '先核对原执行回执，再决定是否重试',
    'check_inputs': '检查节点输入和配置',
    'check_budget': '检查节点预算与资源限制',
    'manual': '请人工查看节点诊断',
}


def record_task_fault(db, run, task):
    setting = policy(db, run['id'])
    enabled = setting['mode'] in TASK_MODES
    if (not enabled and not (setting['mode'] == 'off' and setting['notify'] == 'immediate')) or run['status'] != 'running' or run.get('superseded_by'):
        return
    owned = run['settings'].get('fallback_node') or run['settings'].get('global_agent_node')
    key = uid('task-review')
    state, detail = ('cancelled', 'Loop 正在处理') if owned else (('pending', '等待只读诊断') if enabled else ('recorded', '仅通知，未派 Agent'))
    db.execute('INSERT INTO task_reviews VALUES(?,?,?,?,?,?,?,?)', (key, run['id'], task['id'], task.get('execution_id'),
               setting['version'], time.time(), state, detail))
    if setting['notify'] == 'immediate':
        queue_notice(db, run['id'], key + ':detected', f"节点 {task['id']} 失败；未重新提交")


def task_evidence(db, event):
    row = db.execute("""SELECT json_extract(t.document,'$.budget_error') IS NOT NULL AS budget,
        json_extract(e.document,'$.external_id') IS NOT NULL AS external_receipt
        FROM runs r JOIN timeline_parts t ON t.run_id=r.id AND t.section='tasks'
        LEFT JOIN timeline_parts e ON e.run_id=r.id AND e.section='attempts' AND e.item=?
        WHERE r.id=? AND t.item=? AND json_extract(t.document,'$.execution_id') IS ?
        AND json_extract(t.document,'$.status')='fault' AND json_extract(r.document,'$.status')='running'
        AND json_extract(r.document,'$.superseded_by') IS NULL
        AND NOT coalesce(json_extract(r.document,'$.identity_read_only'),0)
        AND NOT coalesce(length(json_extract(r.document,'$.settings.fallback_node')),0)
        AND NOT coalesce(length(json_extract(r.document,'$.settings.global_agent_node')),0)""",
        (event['execution_id'], event['run_id'], event['task_id'], event['execution_id'])).fetchone()
    return dict(row) if row else None


def review_tasks(store, decide=model_choice):
    from loop_anything.runtime.work import transaction
    with store.connection() as db:
        rows = db.execute("""SELECT * FROM task_reviews WHERE state='pending' OR (state='claimed' AND detected<=?)
            ORDER BY detected LIMIT 8""", (time.time() - 30,)).fetchall()
    for event in rows:
        with transaction(store) as db:
            changed = db.execute("UPDATE task_reviews SET state='claimed' WHERE id=? AND state=?", (event['id'], event['state']))
            if not changed.rowcount:
                continue
            evidence = task_evidence(db, event)
        action = 'manual'
        if evidence is not None and time.time() < event['detected'] + 30:
            try:
                action = decide('Task failed, no safe replay adapter. Recommend one operator check: ' + json.dumps(evidence), tuple(TASK_ADVICE))
            except Exception:
                pass
        with transaction(store) as db:
            setting = policy(db, event['run_id'])
            current = setting['version'] == event['version'] and task_evidence(db, event) is not None
            detail = TASK_ADVICE.get(action, TASK_ADVICE['manual']) + '；未重新提交' if current else '节点或策略已改变'
            changed = db.execute("UPDATE task_reviews SET state=?,detail=? WHERE id=? AND state='claimed'",
                                 ('manual' if current else 'cancelled', detail, event['id']))
            if changed.rowcount and current and setting['notify'] in ('immediate', 'unverified'):
                queue_notice(db, event['run_id'], event['id'] + ':manual', f"节点 {event['task_id']}：{detail}")
