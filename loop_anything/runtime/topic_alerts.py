"""Unified event-level alert engine and durable async outbox for external-push and native Timelines.

Only recognizes 5 universal events: `fault`, `stall`, `waiting_user`, `completed`, `highlight`.
Zero domain-specific keywords and zero server-side polling assumptions.
"""
import time

from loop_anything.runtime import notifications, timelines, work
from loop_anything.runtime.store import uid

DEFAULT_DEBOUNCE_SECONDS = 0.0
STALL_COOLDOWN_SECONDS = 6 * 3600.0
MAX_NOTICES_PER_HOUR = 6

STATUS_LABELS = {
    'running': '运行中',
    'completed': '已完成',
    'failed': '异常停摆',
    'stalled': '超时停滞',
    'waiting_user': '待确认',
    'paused': '已暂停',
    'pending': '待启动',
}


def extract_alert_candidates(snap):
    """Extract normalized event-level alert candidates from a snapshot."""
    candidates = {}
    if not isinstance(snap, dict):
        return candidates
    for inc in (snap.get('incidents') or []):
        if not isinstance(inc, dict) or not inc.get('summary'):
            continue
        key = str(inc.get('key') or 'incident').strip()
        raw_kind = str(inc.get('kind') or 'fault').lower()
        kind = raw_kind if raw_kind in ('fault', 'stall', 'waiting_user') else 'fault'
        candidates[f'inc:{key}'] = {
            'id': f'inc:{key}',
            'event_kind': kind,
            'summary': str(inc['summary']).strip(),
            'excerpt': str(inc.get('excerpt') or snap.get('log_excerpt') or '').strip()[:800],
        }
    return candidates


def format_alert_message(watch, snap, *, event_kind, summary, excerpt='', deep_link=''):
    title = str(watch.get('title') or watch.get('id') or 'Loop Topic').strip()
    tag = {
        'fault': '[FAULT 异常报错]',
        'stall': '[STALL 超时停滞]',
        'waiting_user': '[ACTION 待你确认]',
        'completed': '[DONE 运行完成]',
        'highlight': '[HIGHLIGHT 里程碑]',
        'test': '[TEST 测试通知]',
    }.get(event_kind, '[NOTICE]')
    lines = [f'{tag} {title}', summary]
    if excerpt:
        tail = '\n'.join(excerpt.splitlines()[-6:])
        lines.append(f'日志尾段:\n{tail}')
    if deep_link:
        lines.append('直达详情: ' + deep_link)
    return '\n'.join(lines)


def step_incidents_and_notices(watch, snap, *, now=None, deep_link=''):
    """Advance per-topic incident state with single-open-incident dedupe, cooldown, and hourly rate cap."""
    now = time.time() if now is None else float(now)
    debounce = float(watch.get('debounce_seconds') if watch.get('debounce_seconds') is not None else DEFAULT_DEBOUNCE_SECONDS)
    active = dict(watch.get('active_incidents') or {})
    sent_events = dict(watch.get('sent_events') or {})
    recent_sends = [float(t) for t in (watch.get('recent_notice_times') or []) if now - float(t) < 3600.0]
    prev_status = str(watch.get('last_overall_status') or '')
    curr_status = str((snap or {}).get('overall_status') or 'running')

    notices = []
    if watch.get('dormant') or watch.get('status') == 'paused':
        return {'active_incidents': active, 'sent_events': sent_events, 'recent_notice_times': recent_sends, 'last_overall_status': curr_status}, notices

    def _can_send():
        return len(recent_sends) < MAX_NOTICES_PER_HOUR

    candidates = extract_alert_candidates(snap)
    for key in list(active.keys()):
        if key not in candidates:
            active.pop(key, None)

    any_open_sent = any(inc.get('notified_at') for inc in active.values())
    for key, cand in candidates.items():
        cur = active.get(key)
        if cur is None:
            cur = {
                'id': key,
                'event_kind': cand['event_kind'],
                'summary': cand['summary'],
                'excerpt': cand['excerpt'],
                'status': 'open',
                'first_seen_at': now,
                'last_seen_at': now,
                'notified_at': None,
                'snoozed_until': None,
            }
            active[key] = cur
        else:
            cur['last_seen_at'] = now
            cur['summary'] = cand['summary']
            cur['excerpt'] = cand['excerpt']

        snoozed_until = cur.get('snoozed_until')
        if isinstance(snoozed_until, (int, float)) and now < snoozed_until:
            continue
        if debounce > 0 and (now - float(cur['first_seen_at'])) < debounce:
            continue
        last_sent = cur.get('notified_at')
        if last_sent is not None:
            if (now - float(last_sent)) < STALL_COOLDOWN_SECONDS:
                continue
        elif any_open_sent:
            continue

        if _can_send():
            msg = format_alert_message(
                watch, snap,
                event_kind=cur['event_kind'],
                summary=cur['summary'],
                excerpt=cur['excerpt'],
                deep_link=deep_link,
            )
            notices.append({
                'id': f"{watch['id']}:{key}:{int(now)}",
                'key': f"{watch['id']}:{key}",
                'event_kind': cur['event_kind'],
                'message': msg,
                'excerpt': cur['excerpt'],
            })
            cur['notified_at'] = now
            recent_sends.append(now)
            any_open_sent = True

    if prev_status and prev_status != 'completed' and curr_status == 'completed' and _can_send():
        done_key = f"completed:{int((snap or {}).get('last_activity_at') or now)}"
        if done_key not in sent_events:
            msg = format_alert_message(
                watch, snap,
                event_kind='completed',
                summary=str((snap or {}).get('headline') or 'Run completed'),
                deep_link=deep_link,
            )
            notices.append({'id': f"{watch['id']}:{done_key}", 'key': done_key, 'event_kind': 'completed', 'message': msg})
            sent_events[done_key] = now
            recent_sends.append(now)

    for ev in ((snap or {}).get('events') or []):
        if not isinstance(ev, dict) or not ev.get('message'):
            continue
        dkey = f"ev:{ev.get('dedupe_key') or ev['message'][:40]}"
        if dkey in sent_events or not _can_send():
            continue
        ek = ev.get('kind') if ev.get('kind') in notifications.EVENT_KINDS else 'highlight'
        msg = format_alert_message(watch, snap, event_kind=ek, summary=ev['message'], deep_link=deep_link)
        notices.append({'id': f"{watch['id']}:{dkey}", 'key': dkey, 'event_kind': ek, 'message': msg})
        sent_events[dkey] = now
        recent_sends.append(now)

    if len(sent_events) > 100:
        keep = sorted(sent_events.items(), key=lambda kv: float(kv[1]), reverse=True)[:80]
        sent_events = dict(keep)

    return {
        'active_incidents': active,
        'sent_events': sent_events,
        'recent_notice_times': recent_sends[-24:],
        'last_overall_status': curr_status,
    }, notices


def enqueue_topic_notice(db, timeline_id, meta, spec, *, now=None):
    """Persist a topic notice to the durable async outbox (`work_objects` kind='topic_notice')."""
    now = time.time() if now is None else float(now)
    nid = str(spec.get('id') or uid('tnotice'))
    doc = {
        'id': nid,
        'timeline_id': timeline_id,
        'meta': dict(meta),
        'spec': dict(spec),
        'status': 'pending',
        'attempt': 0,
        'next_retry_at': now,
        'created_at': now,
        'updated_at': now,
    }
    work.put(db, 'topic_notice', doc)
    return doc


def drain_topic_notices(store, *, engine=None, base_url='', runner=None, now=None, limit=16):
    """Atomically claim and deliver pending/retry-due topic notices outside callers' transactions."""
    now = time.time() if now is None else float(now)
    stale_lease_before = now - 120.0
    with store.connection() as db:
        has_due = db.execute(
            """SELECT 1 FROM work_objects WHERE kind='topic_notice' AND (
                (json_extract(document,'$.status') IN ('pending','retry')
                 AND coalesce(json_extract(document,'$.next_retry_at'), 0) <= ?)
                OR (json_extract(document,'$.status')='sending'
                    AND coalesce(json_extract(document,'$.claimed_at'), 0) <= ?)
            ) LIMIT 1""",
            (now, stale_lease_before),
        ).fetchone()
    if not has_due:
        return []
    due = []
    with work.transaction(store) as db:
        for row in work.rows(db, 'topic_notice'):
            st = row.get('status')
            is_ready = st in ('pending', 'retry') and float(row.get('next_retry_at') or 0) <= now
            is_stale_lease = st == 'sending' and float(row.get('claimed_at') or 0) <= stale_lease_before
            if is_ready or is_stale_lease:
                claimed = dict(row, status='sending', claimed_at=now, updated_at=now)
                work.put(db, 'topic_notice', claimed)
                due.append(claimed)
                if len(due) >= limit:
                    break
    results = []
    for item in due:
        spec = dict(item.get('spec') or {}, attempt=int(item.get('attempt') or 0))
        res = notifications.send_topic_notice(
            store, item.get('meta') or {}, spec,
            engine=engine, base_url=base_url, runner=runner,
        )
        results.append(res)
        with work.transaction(store) as db:
            cur = dict(item)
            cur.pop('claimed_at', None)
            cur['attempt'] = int(res.get('attempt') or (int(item.get('attempt') or 0) + 1))
            cur['updated_at'] = time.time()
            cur['last_result'] = res
            if res.get('delivered') or res.get('status') in ('sent', 'skipped'):
                cur['status'] = res.get('status', 'sent')
                cur['next_retry_at'] = None
            elif res.get('retryable_not_sent') and res.get('next_retry_at'):
                cur['status'] = 'retry'
                delay = max(0.0, float(res['next_retry_at']) - float(res.get('at') or time.time()))
                cur['next_retry_at'] = now + delay
                cur['error'] = res.get('error', '')
            else:
                cur['status'] = res.get('status', 'failed')
                cur['next_retry_at'] = None
                cur['error'] = res.get('error', '')
            work.put(db, 'topic_notice', cur)
    return results


def send_topic_test_notice(store, target_id, body=None, *, engine=None, base_url='', runner=None):
    body = body if isinstance(body, dict) else {}
    with store.connection() as db:
        try:
            tl = timelines.get(db, target_id)
        except Exception:
            tl = None
    title = (tl or {}).get('title') or target_id
    owner = (tl or {}).get('owner') or ''
    sub = dict((tl or {}).get('subscription') or {})
    if body.get('route'):
        sub['route'] = str(body['route']).strip()
    meta = {'timeline_id': target_id if tl else '', 'title': title, 'owner': owner, 'subscription': sub}
    msg = str(body.get('message') or f'Loop Anything 测试通知：{title} 通知出口连通正常。').strip()
    res = notifications.send_topic_notice(
        store, meta, {'event_kind': 'test', 'message': msg, 'force': True},
        engine=engine, base_url=base_url, runner=runner,
    )
    return {**res, 'ok': bool(res.get('delivered'))}
