"""Unified event-level alert engine for L0 companion watches and native Loop topics.

Only recognizes 5 universal events: `fault`, `stall`, `waiting_user`, `completed`, `highlight`.
Zero domain-specific metric heuristics and zero circular imports into companion_watch.
"""
import time

from loop_anything.runtime import notifications, timelines, work

DEFAULT_DEBOUNCE_SECONDS = 90.0
STALL_COOLDOWN_SECONDS = 6 * 3600.0
MAX_NOTICES_PER_HOUR = 6

STATUS_LABELS = {
    'running': '运行中',
    'completed': '已完成',
    'failed': '异常停摆',
    'stalled': '超时停滞',
    'pending': '待启动',
}


def available_outlets(store, _db=None):
    return notifications.available_outlets(store, _db=_db)


def normalize_subscription(store, raw=None, *, owner='', _db=None):
    return notifications.normalize_topic_subscription(store, raw, owner=owner, _db=_db)


def extract_alert_candidates(snap):
    """Extract normalized event-level alert candidates from a probe/fallback snapshot."""
    candidates = {}
    if not isinstance(snap, dict):
        return candidates
    for inc in (snap.get('incidents') or []):
        if not isinstance(inc, dict) or not inc.get('summary'):
            continue
        key = str(inc.get('key') or 'incident').strip()
        kind = 'stall' if str(inc.get('kind') or '').lower() == 'stall' else 'fault'
        candidates[f'inc:{key}'] = {
            'id': f'inc:{key}',
            'event_kind': kind,
            'summary': str(inc['summary']).strip(),
            'excerpt': str(inc.get('excerpt') or snap.get('log_excerpt') or '').strip()[:800],
        }
    return candidates


def format_alert_message(watch, snap, *, event_kind, summary, excerpt='', deep_link=''):
    title = str(watch.get('title') or snap.get('inferred_title') or watch.get('id') or 'Loop Topic').strip()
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
    res_cmd = snap.get('resume_command') if isinstance(snap, dict) else None
    if event_kind in ('fault', 'stall') and isinstance(res_cmd, list) and res_cmd:
        lines.append('续跑命令: ' + ' '.join(res_cmd))
    if deep_link:
        lines.append('直达详情: ' + deep_link)
    return '\n'.join(lines)


def step_incidents_and_notices(watch, snap, *, now=None, deep_link=''):
    """Advance per-watch incident state with debounce, single-open-incident dedupe, and rate limiting.

    Returns `(updated_watch_fields, notices_to_send)` without mutating the database directly.
    """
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
    # 1. Close resolved incidents
    for key in list(active.keys()):
        if key not in candidates:
            active.pop(key, None)

    # 2. Track and trigger open incidents (at most one active notice per topic at a time)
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
        if (now - float(cur['first_seen_at'])) < debounce:
            continue
        last_sent = cur.get('notified_at')
        if last_sent is not None:
            if (now - float(last_sent)) < STALL_COOLDOWN_SECONDS:
                continue
        elif any_open_sent:
            # One active open incident alert per topic until resolved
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
                'resume_hint': ' '.join(snap['resume_command']) if isinstance((snap or {}).get('resume_command'), list) else '',
            })
            cur['notified_at'] = now
            recent_sends.append(now)
            any_open_sent = True

    # 3. Completed transition notice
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

    # 4. Probe-emitted domain-neutral highlight events (deduplicated)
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

    # Cap sent_events history
    if len(sent_events) > 100:
        keep = sorted(sent_events.items(), key=lambda kv: float(kv[1]), reverse=True)[:80]
        sent_events = dict(keep)

    return {
        'active_incidents': active,
        'sent_events': sent_events,
        'recent_notice_times': recent_sends[-24:],
        'last_overall_status': curr_status,
    }, notices


def deliver_notices(store, watch, notices, *, engine=None, base_url='', runner=None):
    """Send pending alert notices through the single unified notifications pipeline."""
    if not notices:
        return []
    meta = {
        'timeline_id': watch.get('timeline_id', ''),
        'companion_id': watch.get('id', ''),
        'title': watch.get('title', ''),
        'owner': watch.get('owner', ''),
        'subscription': watch.get('subscription') or {},
    }
    return [
        notifications.send_topic_notice(store, meta, spec, engine=engine, base_url=base_url, runner=runner)
        for spec in notices
    ]


def send_topic_test_notice(store, target_id, body=None, *, engine=None, base_url='', runner=None):
    body = body if isinstance(body, dict) else {}
    with store.connection() as db:
        tl = None
        comp = None
        for row in work.rows(db, 'companion'):
            if row.get('id') == target_id or row.get('timeline_id') == target_id:
                comp = row
                break
        tl_id = (comp or {}).get('timeline_id') or target_id
        try:
            tl = timelines.get(db, tl_id)
        except Exception:
            tl = None
    title = (comp or {}).get('title') or (tl or {}).get('title') or target_id
    owner = (comp or {}).get('owner') or (tl or {}).get('owner') or ''
    sub = dict((comp or {}).get('subscription') or (tl or {}).get('subscription') or {})
    if body.get('route'):
        sub['route'] = str(body['route']).strip()
    meta = {'timeline_id': tl_id if tl else '', 'companion_id': (comp or {}).get('id', ''), 'title': title, 'owner': owner, 'subscription': sub}
    msg = str(body.get('message') or f'Loop Anything 测试通知：{title} 通知出口连通正常。').strip()
    return notifications.send_topic_notice(
        store, meta, {'event_kind': 'test', 'message': msg, 'force': True},
        engine=engine, base_url=base_url, runner=runner,
    )
