"""Read the Run page and only the detail panels requested by its browser."""

from contextlib import nullcontext
import json
import re

from loop_anything.interfaces.agent_tasks import task_list
from loop_anything.interfaces.run_results import display_results
from loop_anything.runtime import business_state, monitoring, node_details, notifications, timelines, topic_view
from loop_anything.runtime.model import Invalid, record_refs
from loop_anything.runtime.timeline_plan import task_dependencies
from loop_anything.runtime.timeline_runtime import PENDING, declared_readings
from loop_anything.runtime.timelines import public_status
from loop_anything.runtime.transitions import CHECK_ERROR_BACKOFF_SECONDS

_extract_error_root_cause = topic_view.extract_error_root_cause
_URL_QUERY_RE = re.compile(r'(https?://[^\s?#\'"]+)\?[^\s\'"]+')
_URL_USERINFO_RE = re.compile(r'(https?://)[^/\s@]+@')
_AUTH_HEADER_RE = re.compile(r'(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+')
_SECRET_KV_RE = re.compile(r'(?i)\b([A-Za-z0-9_.-]*(?:token|api[_-]?key|secret|password|passwd|auth(?:orization)?))(\s*[:=]\s*)(?:"[^"]*"|\'[^\']*\'|[^\s,;\'"&]+)')
_PROTECTED_FAILURE_KINDS = frozenset({'command_start', 'agent_command'})

HELD_FIRING_FIELDS = (
    'id', 'hook', 'tasks', 'action', 'status', 'at', 'expires_at',
    'paused_at', 'seconds', 'ref', 'title', 'why_pivoted', 'recipe_diff',
)


HISTORY_PAGE_SIZE = 50
TABS = {'task-history', 'activity', 'hooks', 'tasks'}
ACTIVITY_KINDS = (
    'created', 'completed', 'pause', 'resume', 'terminate', 'method_updated',
    'settings', 'agent_action_change', 'monitor_retry', 'retry_applied',
    'waiting_user', 'agent_failure_pause', 'gate', 'release_gate', 'budget_exhausted',
)


def pick(doc, *keys):
    return {key: doc[key] for key in keys if key in doc}


def activity_page(db, run_id, offset):
    kinds = ','.join('?' for _ in ACTIVITY_KINDS)
    base = f"""FROM timeline_parts WHERE run_id=? AND section='history'
        AND (json_extract(document,'$.kind') IN ({kinds}) OR
        (json_extract(document,'$.kind')='transition' AND (
            json_extract(document,'$.detail.to') IN ('fault','unresolved') OR
            json_extract(document,'$.detail.event') IN ('external_rejected','failed_requires_agent','failed_retryable','process_error')
        )))"""
    total = db.execute('SELECT count(*) ' + base, (run_id, *ACTIVITY_KINDS)).fetchone()[0]
    rows = db.execute('SELECT document ' + base + ' ORDER BY position DESC LIMIT ? OFFSET ?',
                      (run_id, *ACTIVITY_KINDS, HISTORY_PAGE_SIZE, offset))
    return [json.loads(row[0]) for row in rows], total


def activity_summary(history, run):
    executions = {e['id']: e['task_id'] for e in run['executions']}
    summaries = []
    for entry in history:
        kind = entry['kind']
        detail = entry['detail'] if isinstance(entry.get('detail'), dict) else {}
        task_id = detail.get('tasks') or detail.get('task_id') or detail.get('task') or executions.get(entry.get('execution'))
        if kind == 'waiting_user' and not detail.get('task_id') and isinstance(task_id, str):
            prefix, _, target = task_id.partition(':')
            if prefix == 'task':
                task_id = target
            elif prefix in ('fault', 'state'):
                task_id = target.rpartition(':')[0]
        if kind == 'budget_exhausted':
            task_id = entry.get('message')
        item = pick(entry, 'id', 'at', 'kind')
        if isinstance(task_id, str) and task_id in run['tasks']:
            item['task_id'] = task_id
        if kind == 'agent_action_change':
            item['operation'] = detail.get('operation')
        if kind == 'transition':
            item['event'] = detail.get('event')
        if kind in ('agent_action_change', 'monitor_retry', 'waiting_user'):
            message = (entry.get('message') or '').strip()
            if message and message != 'User requested retry after checking side effects':
                item['note'] = message[:600]
        summaries.append(item)
    return summaries


def cancellation_reasons(db, run):
    pending = {task['id'] for task in run['tasks'].values() if task['status'] == 'cancelled'}
    if not pending:
        return {}
    executions = {e['id']: e['task_id'] for e in run['executions']}
    rows = db.execute("""SELECT coalesce(json_extract(document, '$.detail.tasks'),
                                         json_extract(document, '$.detail.task_id')),
                                json_extract(document, '$.execution'),
                                json_extract(document, '$.detail.operation'),
                                json_extract(document, '$.message')
                         FROM timeline_parts WHERE run_id=? AND section='history'
                         AND json_extract(document, '$.kind') IN ('agent_action_change', 'monitor_retry')
                         ORDER BY position DESC""", (run['id'],))
    reasons = {}
    for task_id, execution_id, operation, message in rows:
        task_id = task_id or executions.get(execution_id)
        if not isinstance(task_id, str) or task_id not in pending:
            continue
        # A later task change or monitor retry supersedes any earlier cancellation.
        pending.remove(task_id)
        note = message.strip() if operation == 'cancel' and isinstance(message, str) else ''
        if note and note not in ('取消任务', '取消等待'):
            reasons[task_id] = note if len(note) <= 600 else note[:599] + '…'
        if not pending:
            break
    return reasons


def _redact_secrets(text):
    value = str(text or '')
    if not value:
        return ''
    value = _URL_USERINFO_RE.sub(r'\1***@', value)
    value = _URL_QUERY_RE.sub(r'\1', value)
    value = _AUTH_HEADER_RE.sub(r'\1[redacted]', value)
    value = _SECRET_KV_RE.sub(r'\1\2[redacted]', value)
    return value


def _sanitize_check_error(error):
    line = _extract_error_root_cause(error, limit=None)
    if not line:
        return ''
    line = ' '.join(_redact_secrets(line).split())
    return line if len(line) <= 160 else line[:159] + '…'


def _compact_error_tail(error, summary):
    text = str(error or '').strip()
    if not text:
        return ''
    lines = [_redact_secrets(ln.rstrip()) for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ''
    if len(lines) <= 1 and len(lines[0]) <= len(summary or ''):
        return ''
    tail = '\n'.join(lines[-8:])
    return tail if len(tail) <= 800 else '…' + tail[-799:]


def _flow_agent_decision_summary(node, outputs):
    if not isinstance(node, dict) or node.get('builtin') != 'flow_agent':
        return None
    decision = (outputs or {}).get('decision')
    if decision is None:
        return None
    result = {}
    if isinstance(decision, dict):
        conclusion = decision.get('conclusion') or decision.get('summary')
        next_step = decision.get('next_step')
        rationale = decision.get('rationale') or decision.get('reason')
        for key, raw in (('conclusion', conclusion), ('next_step', next_step), ('rationale', rationale)):
            if isinstance(raw, str) and raw.strip():
                clean = raw.strip()
                result[key] = clean if len(clean) <= 300 else clean[:299] + '…'
    elif isinstance(decision, str) and decision.strip():
        clean = decision.strip()
        result['conclusion'] = clean if len(clean) <= 300 else clean[:299] + '…'
    return result or None


def held_hook_firings(run):
    items = []
    for firing in (run.get('hook_firings') or []):
        if not isinstance(firing, dict) or firing.get('status') != 'held':
            continue
        proj = pick(firing, *HELD_FIRING_FIELDS)
        if isinstance(proj.get('recipe_diff'), list):
            proj['recipe_diff'] = [_redact_secrets(str(x)) for x in proj['recipe_diff']]
        items.append(proj)
    return items


def failure_summary(attempt):
    if attempt.get('observation_error'):
        return '采集异常，外部任务状态待确认。'
    if attempt.get('failure_kind') == 'command_start':
        return '执行命令未能启动。'
    if attempt.get('failure_kind') == 'agent_command':
        return 'Agent 命令执行异常。'
    error = attempt.get('error')
    if not error:
        return ''
    line = _redact_secrets(_extract_error_root_cause(error, limit=None))
    return line if len(line) <= 200 else line[:199] + '…'


def task_summary(task):
    result = pick(task, 'id', 'status', 'created_at', 'execution_id', 'contract_id')
    result['spec'] = pick(task['spec'], 'node', 'round', 'ref')
    origin = task.get('origin') or {}
    result['origin'] = pick(origin, 'entry', 'execution', 'agent', 'fallback')
    if isinstance(origin.get('flow_agent'), dict):
        result['origin']['flow_agent'] = pick(origin['flow_agent'], 'task_id')
    if origin.get('issues'):
        result['origin']['issues'] = [pick(issue, 'task_id') for issue in origin['issues'] if isinstance(issue, dict)]
    result['wait_reasons'] = [pick(reason, 'reason', 'action', 'input', 'record')
                              for reason in (task.get('wait_reasons') or [])]
    if task.get('budget_error'):
        result['failure_summary'] = '任务运行预算不足。'
    return result


def workspace_rounds(run):
    """Read explicit business rounds and user-set task round labels."""
    annotations = run.get('task_rounds', {})
    return {
        ident: label for ident, task in run['tasks'].items()
        if (label := task['spec'].get('round') or annotations.get(ident))
    }


def attempt_summary(attempt, node, records, allow_approval=False, include_content=False):
    result = pick(attempt, 'id', 'node', 'task_id', 'attempt', 'status', 'created_at', 'started_at',
                  'completed_at', 'worker_active', 'activity_progress', 'activity_progress_at',
                  'child_run_id', 'child_status', 'contract_id')
    implementation = attempt['implementation']
    result['implementation'] = pick(implementation, 'kind', 'terminal', 'event', 'agent_model')
    readings, content = display_results(node, records, attempt.get('outputs'))
    result['output_readout'] = readings
    inputs = list(declared_readings(node, 'inputs', attempt.get('inputs', {})))
    if inputs:
        result['input_readout'] = inputs
    if content:
        result['has_result_content'] = True
        result_files = [item for item in content if isinstance(item, dict) and item.get('file')]
        if result_files:
            result['result_files'] = result_files
        if include_content:
            result['result_content'] = content
    decision_summary = _flow_agent_decision_summary(node, attempt.get('outputs'))
    if decision_summary:
        result['decision_summary'] = decision_summary
    if isinstance(attempt.get('wait'), dict):
        result['wait'] = pick(attempt['wait'], 'key', 'until', 'deadline')
    if attempt.get('observation_error'):
        result['observation_error'] = True
    elif attempt.get('check_error_count'):
        result['check_error_count'] = attempt['check_error_count']
        result['check_error_limit'] = len(CHECK_ERROR_BACKOFF_SECONDS)
        if attempt.get('wake_at') is not None:
            result['wake_at'] = attempt['wake_at']
        check_summary = _sanitize_check_error(attempt.get('last_check_error'))
        if check_summary:
            result['check_error_summary'] = check_summary
    summary = failure_summary(attempt)
    if summary:
        result['failure_summary'] = summary
    if (attempt.get('status') == 'fault' and attempt.get('error')
            and not attempt.get('observation_error')
            and attempt.get('failure_kind') not in _PROTECTED_FAILURE_KINDS):
        tail = _compact_error_tail(attempt.get('error'), summary)
        if tail:
            result['has_error_tail'] = True
            if include_content:
                result['error_tail'] = tail
    if allow_approval and attempt['status'] == 'approval' and implementation['kind'] == 'approval':
        result.update(pick(attempt, 'token'))
    return result


def output_schemas(loop, node):
    return {output['record_type']: loop['records'][output['record_type']]
            for output in node.get('outputs', {}).values()}


def attention_summary(items):
    result = {'items': [], 'waiting': []}
    for item in items['items']:
        summary = pick(item, 'id', 'task_id', 'kind', 'notification_id')
        reason = item.get('reason')
        if isinstance(reason, dict):
            summary['reason'] = pick(reason, 'kind')
        elif item['kind'] == 'request' and isinstance(reason, str):
            summary['reason'] = reason
        result['items'].append(summary)
    result['waiting'] = [pick(item, 'id', 'status', 'notification_id') for item in items['waiting']
                         if item.get('notification_id')]
    return result


def user_waits(run, attention):
    dispositions = run.get('task_dispositions', {})
    result = {}
    for item in attention['waiting']:
        task_id = item.get('task_id')
        if item.get('status') != 'waiting_user' or task_id not in run['tasks']:
            continue
        disposition = dispositions.get(item['id'])
        if disposition is None and run['tasks'][task_id]['status'] == 'waiting_user':
            disposition = dispositions.get(task_id)
        reason = (disposition or {}).get('reason')
        if isinstance(reason, str) and reason.strip():
            result.setdefault(task_id, {'reason': reason.strip()[:600]})
    return result


def notification_view(view, run):
    settings = run['settings']
    view['settings']['bindings'] = settings.get('bindings', {})
    view['settings']['hooks'] = [pick(hook, 'enabled', 'action', 'phase', 'target', 'event', 'to', 'message', 'route')
                                 for hook in settings.get('hooks', []) if hook.get('action') == 'notify']
    implementations = {}
    for node, definition in run['implementations'].items():
        if not definition:
            continue
        entry = pick(definition, 'default')
        entry['options'] = {}
        for key, config in definition.get('options', {}).items():
            summary = pick(config, 'kind')
            if config.get('lifecycle'):
                summary['lifecycle'] = {'transitions': [
                    dict(pick(rule, 'from', 'to', 'event', 'when'), notify=[
                        pick(notice, 'message', 'route', 'reply') for notice in rule['notify']
                    ]) for rule in config['lifecycle']['transitions'] if rule.get('notify')
                ]}
            entry['options'][key] = summary
        implementations[node] = entry
    view['implementations'] = implementations
    for notice in run['notifications']:
        item = pick(notice, 'id', 'tasks', 'message', 'route', 'status', 'at', 'reply')
        if notice.get('sender'):
            item['sender'] = pick(notice['sender'], 'label')
        view['notifications'].append(item)
    view['events'] = [pick(event, 'name', 'key') for event in run['events']]
    view['hook_firings'] = held_hook_firings(run)


def read_workspace(store, runtime, run_id, query, *, _db=None, _outlets_pool=None):
    tab = query.get('tab', 'task-history')
    if tab not in TABS:
        raise Invalid('Unknown Run view')
    task_id = query.get('task', '') if tab == 'task-history' else ''
    try:
        offset = int(query.get('offset', '0')) if tab == 'activity' else 0
    except ValueError as exc:
        raise Invalid('Invalid history offset') from exc
    if offset < 0:
        raise Invalid('Invalid history offset')
    with (store.connection() if _db is None else nullcontext(_db)) as db:
        if _db is None:
            db.execute('BEGIN')
        run = store._load(
            db, run_id,
            include_history=False,
            include_arrangements=False,
            include_business_state=False,
            include_records=False,
        )
        if run.get('timeline_id'):
            if (run.get('settings') or {}).get('completion_rule') is not None:
                run['records'] = business_state.results(db, run['timeline_id'])
            else:
                needed_record_ids = set()
                if run['status'] not in ('completed', 'terminated'):
                    for t in run['tasks'].values():
                        if t['status'] not in PENDING:
                            continue
                        for src in (t.get('spec') or {}).get('inputs', {}).values():
                            if isinstance(src, dict) and ('record' in src or 'records' in src):
                                try:
                                    for rid, _rev in record_refs(src):
                                        if rid:
                                            needed_record_ids.add(rid)
                                except Invalid:
                                    pass
                if needed_record_ids or any(not t.get('execution_id') for t in run['tasks'].values()):
                    run['records'] = business_state.results_meta(
                        db, run['timeline_id'], full_ids=needed_record_ids or None,
                    )
        from loop_anything.runtime import recovery, recovery_guardian
        repair_policy = recovery.policy(db, run_id)
        repair_event = db.execute('''SELECT name,state,detail,detected FROM view_repairs WHERE run_id=?
            UNION ALL SELECT task_id,state,detail,detected FROM task_reviews WHERE run_id=? ORDER BY detected DESC LIMIT 1''',
            (run_id, run_id)).fetchone()
        history, total = activity_page(db, run_id, offset) if tab == 'activity' else ([], 0)

        # Single indexed scan over timeline_parts_kind for cancellation_reasons, changed, fired_routes & hot_updates
        wanted_kinds = (
            "('agent_action_change','monitor_retry','route_fired','method_updated')"
            if tab == 'task-history' else "('method_updated')"
        )
        hist_rows = db.execute(
            f"SELECT json_extract(document,'$.kind') AS kind, document FROM timeline_parts "
            f"WHERE run_id=? AND section='history' AND json_extract(document,'$.kind') IN {wanted_kinds} "
            f"ORDER BY position ASC",
            (run_id,),
        ).fetchall()
        cancel_events = []
        changed_set = set()
        changed = []
        fired_set = set()
        fired_routes = []
        hrows = []
        for hrow in hist_rows:
            kind = hrow['kind']
            hdoc = json.loads(hrow['document'])
            if kind == 'method_updated':
                hrows.append(hdoc)
            elif tab == 'task-history':
                det = hdoc.get('detail') if isinstance(hdoc.get('detail'), dict) else {}
                if kind in ('agent_action_change', 'monitor_retry'):
                    cancel_events.append((hdoc, det))
                if kind == 'agent_action_change':
                    tref = det.get('tasks')
                    before = det.get('before')
                    if isinstance(tref, str) and before is not None and before is not False and tref not in changed_set:
                        changed_set.add(tref)
                        changed.append(tref)
                elif kind == 'route_fired':
                    rid_val = det.get('route_id')
                    if isinstance(rid_val, str) and rid_val not in fired_set:
                        fired_set.add(rid_val)
                        fired_routes.append(rid_val)

        reasons = {}
        if tab == 'task-history':
            pending_cancel = {t['id'] for t in run['tasks'].values() if t['status'] == 'cancelled'}
            if pending_cancel and cancel_events:
                executions = {e['id']: e['task_id'] for e in run['executions']}
                for hdoc, det in reversed(cancel_events):
                    ctid = det.get('tasks') or det.get('task_id') or executions.get(hdoc.get('execution'))
                    if not isinstance(ctid, str) or ctid not in pending_cancel:
                        continue
                    pending_cancel.remove(ctid)
                    msg = hdoc.get('message')
                    note = msg.strip() if det.get('operation') == 'cancel' and isinstance(msg, str) else ''
                    if note and note not in ('取消任务', '取消等待'):
                        reasons[ctid] = note if len(note) <= 600 else note[:599] + '…'
                    if not pending_cancel:
                        break

        configs = node_details.specifications(db, run) if tab == 'task-history' else {}
        task = run['tasks'].get(task_id)
        attempt = next((e for e in run['executions'] if e['id'] == task.get('execution_id')), None) if task else None
        config = configs.get((attempt or {}).get('contract_id') or task.get('contract_id') or task['spec']['node']) if task else None
        details = node_details.project(db, run_id, attempt, config) if (attempt and config) else None
        charts = monitoring.run_charts(db, {'id': run['id'], 'title': run.get('title', ''), 'timeline_id': run.get('timeline_id')})
        hot_updates = []
        if hrows:
            ver_by_key = {run.get('loop_key', ''): (run.get('loop_definition') or {}).get('version', '')}
            for entry in (run.get('historical_contracts') or {}).values():
                if isinstance(entry, dict) and entry.get('loop_key') and entry.get('loop_version'):
                    ver_by_key.setdefault(entry['loop_key'], entry['loop_version'])
            missing_keys = {
                k for h in hrows if isinstance(h.get('detail'), dict)
                for k in (h['detail'].get('previous'), h['detail'].get('key'))
                if isinstance(k, str) and k and k not in ver_by_key
            }
            if missing_keys:
                for krow in db.execute(
                    'SELECT key, version FROM loop_definition_meta WHERE key IN (SELECT value FROM json_each(?))',
                    (json.dumps(sorted(missing_keys)),),
                ):
                    if krow[1]:
                        ver_by_key[krow[0]] = krow[1]
            for h in hrows:
                detail = h.get('detail') if isinstance(h.get('detail'), dict) else {}
                from_key = str(detail.get('previous') or '')
                to_key = str(detail.get('key') or '')
                hot_updates.append({
                    'at': h.get('at'),
                    'from_key': from_key,
                    'to_key': to_key,
                    'from_version': str(ver_by_key.get(from_key) or ''),
                    'to_version': str(ver_by_key.get(to_key) or ''),
                })
        tl_raw = run.get('timeline') or {}
        raw_sub = tl_raw.get('subscription')
        if not isinstance(raw_sub, dict):
            n_rt = (run.get('settings') or {}).get('notification_route') or ''
            raw_sub = {'route': n_rt if n_rt not in ('user', 'default') else '', 'preset': 'core', 'highlight': False}
        tl_owner = str(tl_raw.get('owner') or run.get('created_by') or '').strip()
        tl_sub = notifications.normalize_topic_subscription(store, raw_sub, owner=tl_owner, _db=db, _pool=_outlets_pool)

    view = pick(run, 'id', 'title', 'revision', 'status', 'timeline_id', 'loop_key', 'created_by',
                'created_at', 'attention_error', 'archived_at', 'last_activity_at', 'superseded_by',
                'follow_loop_updates')
    if isinstance(run.get('completion'), dict):
        view['completion'] = pick(run['completion'], 'reason', 'at', 'settings_revision')
    view['charts'] = charts
    if hot_updates:
        view['hot_updates'] = hot_updates
    view['timeline'] = dict(
        pick(tl_raw, 'active_run_id', 'title', 'objective', 'tags', 'owner', 'external_ref'),
        subscription=pick(tl_sub, 'route', 'preset', 'highlight', 'subscribed', 'label'),
    )
    view['recovery'] = dict(repair_policy, guardian=recovery_guardian.status(store.filename),
                            latest=dict(repair_event) if repair_event else None,
                            loop_owned=bool(run['settings'].get('fallback_node') or run['settings'].get('global_agent_node')))
    settings = run['settings']
    view['settings'] = dict(pick(settings, 'revision', 'objective', 'constraints', 'notification_route'),
                            completion_rule=True if settings.get('completion_rule') is not None else None,
                            termination_signal=bool(settings.get('termination_signal')),
                            has_notification_command=bool(settings.get('notification_command')))
    attention = task_list(run, runtime)
    dependencies = task_dependencies(run)
    view.update(status=public_status(run), task_dependencies=dependencies,
                workspace_view={'tab': tab, 'task': '', 'offset': offset},
                changed_tasks=changed, fired_routes=fired_routes, history=activity_summary(history, run) if history else [], history_total=total,
                agent_tasks=attention_summary(attention), has_diagnostics=bool(run['diagnostics']),
                controls_available=bool(run['notifications'] or any(f['status']=='held' for f in run['hook_firings'])),
                agent_sessions=[pick(o, 'recovery_required', 'resume_execution') for o in run['agent_sessions']],
                simulation=any(b.get('simulation') for entry in run['implementations'].values()
                               for b in (entry or {}).get('options', {}).values()))
    view['task_dispositions'] = user_waits(run, attention)
    loop = run['loop_definition']
    nodes = loop['nodes']
    selected_execution = run['tasks'].get(task_id, {}).get('execution_id')
    waiting = next((e for e in run['executions'] if e['id'] == selected_execution and
                    e['implementation']['kind'] in ('approval', 'event') and e['status'] in ('approval', 'waiting')), None)
    view['loop_definition'] = dict(
        pick(loop, 'id', 'name', 'version'),
        nodes={key: pick(node, 'label', 'description', 'readout', 'outputs', 'routes', 'plan_nodes', 'builtin') for key, node in nodes.items()},
        plans={
            pname: {'steps': {sname: {'node': step.get('node')} for sname, step in (pdef.get('steps') or {}).items() if isinstance(step, dict)}}
            for pname, pdef in (loop.get('plans') or {}).items() if isinstance(pdef, dict)
        },
        flow_agent=bool(loop.get('flow_agent')),
        records=output_schemas(loop, nodes[waiting['node']]) if (waiting and not waiting.get('contract_id')) else {},
    )
    if run.get('historical_contracts'):
        hc_view = {}
        for cid, entry in run['historical_contracts'].items():
            c_node = entry['node']
            meta = dict(pick(c_node, 'label', 'description', 'readout', 'outputs'),
                        node_id=entry['node_id'], loop_key=entry['loop_key'])
            if entry.get('loop_version'):
                meta['loop_version'] = entry['loop_version']
            if waiting and waiting.get('contract_id') == cid:
                meta['records'] = {o['record_type']: entry['schemas'][o['record_type']]
                                   for o in c_node.get('outputs', {}).values()
                                   if o['record_type'] in entry.get('schemas', {})}
            hc_view[cid] = meta
        view['historical_contracts'] = hc_view
    view['implementations'] = {
        nid: {
            'default': (entry or {}).get('default'),
            'options': {
                oid: pick(cfg, 'kind', 'executor')
                for oid, cfg in ((entry or {}).get('options') or {}).items()
                if isinstance(cfg, dict)
            },
        }
        for nid, entry in (run.get('implementations') or {}).items()
        if isinstance(entry, dict)
    }
    view['tasks'] = {ident: task_summary(task) for ident, task in run['tasks'].items()}
    task_rounds = workspace_rounds(run)
    exec_by_id = {e['id']: e for e in run['executions']}
    for ident, task in run['tasks'].items():
        display_round = task_rounds.get(ident)
        if display_round and not task['spec'].get('round'):
            view['tasks'][ident]['spec']['round'] = display_round
        if task.get('execution_id'):
            att = exec_by_id.get(task['execution_id'])
            if configs.get((att or {}).get('contract_id') or task.get('contract_id') or task['spec']['node']):
                view['tasks'][ident]['has_node_details'] = True
    if details:
        view['tasks'][task_id]['node_details'] = details
    for ident, reason in reasons.items():
        view['tasks'][ident]['cancellation_reason'] = reason
    view['executions'] = [attempt_summary(e, timelines.node_for_attempt(run, e), timelines.schemas_for_attempt(run, e),
                                          allow_approval=e['id'] == selected_execution, include_content=e['task_id'] == task_id)
                          for e in run['executions']]
    if config or waiting or any(e.get('result_content') or e.get('error_tail') for e in view['executions']):
        view['workspace_view']['task'] = task_id
    view.update(notifications=[], events=[], hook_firings=held_hook_firings(run))
    if tab == 'hooks':
        notification_view(view, run)
    return view
