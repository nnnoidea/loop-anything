"""Durable action reminders for work without a Run. The named outlet owns delivery."""
from urllib.parse import urlsplit

from loop_anything.runtime import work
from loop_anything.runtime.host_runtime import run_command
from loop_anything.runtime.model import Conflict
from loop_anything.runtime.notifications import deliver_command, resolve_outlet


def enqueue(db, store, goal, need, recipient, title, note=''):
    from loop_anything.runtime.work_goals import lineage
    route, group = None, ''
    for level in lineage(db, goal):
        if recipient:
            for member in level['members']:
                if member['name'] == recipient:
                    route = member.get('route','')
        if level.get('group_route'):
            group = level['group_route']
    route = group if route is None else route
    if route in ('', 'workspace'):
        return
    ident = f"{need['id']}-{need['revision']}"
    config = store.notification_channels()['channels'].get(route)
    message = f"{goal['title']} · {title}\n{need['text']}\n提出人：{need['requester']}"
    if recipient:
        message += '\n等待人：' + recipient
    if note:
        message += '\n' + note
    work.put(db, 'goal_notice', dict(id=ident, goal_id=goal['id'], need_id=need['id'], revision=need['revision'],
            route=route, config=config, message=message, status='pending', error=''))


def recover(db):
    db.execute("""UPDATE work_objects SET document=json_set(document,'$.status','unknown','$.error',
        '发送时服务中断，请核实送达情况后重试') WHERE kind='goal_notice' AND json_extract(document,'$.status')='sending'""")


def retry(store, goal_id, notice_id):
    with work.transaction(store) as db:
        row = work.get(db, 'goal_notice', notice_id)
        if row['goal_id'] != goal_id or row['status'] not in ('failed','unknown'):
            raise Conflict('这条提醒无法重试')
        need = work.get(db, 'need', row['need_id'])
        if need['revision'] != row['revision']:
            raise Conflict('需求已有新进展')
        if not row['config']:
            row['config'] = store.notification_channels()['channels'].get(row['route'])
        row.update(status='pending', error='')
        work.put(db, 'goal_notice', row)
    return {'notice_id': notice_id}


def dispatch(engine):
    if engine.communication.identity_conflict:
        return
    with engine.store.connection() as db:
        pending = [r[0] for r in db.execute("""SELECT id FROM work_objects WHERE kind='goal_notice'
                    AND json_extract(document,'$.status')='pending' ORDER BY rowid LIMIT 20""")]
    for ident in pending:
        with work.transaction(engine.store) as db:
            row = work.get(db, 'goal_notice', ident)
            if row['status'] != 'pending':
                continue
            need = work.get(db, 'need', row['need_id'])
            row['status'] = 'sending' if need['revision'] == row['revision'] else 'superseded'
            work.put(db, 'goal_notice', row)
        if row['status'] == 'sending':
            engine.futures.add(engine.pool.submit(deliver, engine, row))


def deliver(engine, row):
    from loop_anything.runtime.notifications import NotificationConfigurationError, NotificationNotSent
    try:
        if not row['config']:
            raise NotificationConfigurationError('通知出口尚未配置')
        sender = resolve_outlet(row['config'])
        base = getattr(engine, 'platform_url', '').rstrip('/')
        path = f"#work/goals/{row['goal_id']}/{row['need_id']}"
        url = urlsplit(base)
        shareable = url.scheme in ('https', 'http') and url.hostname not in (None,'localhost','127.0.0.1','::1','0.0.0.0')
        target = base + '/' + path if shareable else '协作目标 · ' + path
        payload = dict(id=row['id'], title='协作需求', message=row['message']+'\n'+target,
                       outlet={k:sender[k] for k in ('channel','identity','destination') if k in sender})
        row['receipt'] = deliver_command(sender, payload, run_command)
        row.update(status='delivered', error='')
    except (NotificationConfigurationError, NotificationNotSent) as exc:
        row.update(status='failed', error=str(exc))
    except Exception as exc:
        row.update(status='unknown', error=str(exc))
    with work.transaction(engine.store) as db:
        work.put(db, 'goal_notice', row)
