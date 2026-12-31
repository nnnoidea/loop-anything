from loop_anything.runtime.implementations import selected, options, default_id, check_selection
"""Scoped Agent identities, atomic Timeline edits and deterministic inspection."""
import argparse
import copy
import json
import time
from types import SimpleNamespace
from loop_anything.runtime.model import Conflict, Invalid, digest, contract
from loop_anything.runtime.store import Store, uid
from loop_anything.runtime.lifecycle import (TERMINAL, callback_token_retired, is_passive_external,
                                           monitor_token_matches, revoke_execution_token)
from loop_anything.runtime.task_scope import owner_for, require_scope, scope_available, scope_for, contains, attach_tasks, process_active

PENDING = {'planned', 'ready', 'blocked', 'held'}
ENDED = {'completed', 'cancelled', 'stale', 'skipped'}


def object_schema(properties, required=None):
    return {'type': 'object', 'properties': properties, 'required': list(properties) if required is None else required,
            'additionalProperties': False}

def agent_calls(run):
    ctx = Store.edit_context_for(run)
    base = ctx['persisted_agent_calls'] if ctx is not None else 0
    return base + sum(
        h['kind'] == 'agent_acquired' and h['detail']['kind'] == 'background'
        for h in run['history']
    )


def node_for(run, node_id):
    return run['loop_definition']['nodes'][node_id]


def require_owner(run, token):
    owner = owner_for(run, token)
    if not owner:
        raise Conflict('This Agent does not hold an operation right')
    if owner.get('execution_id') and not owner.get('resume_session'):
        task=run['tasks'].get(owner.get('task_id'),{})
        attempt=next((e for e in run['executions'] if e['id']==owner['execution_id']),{})
        if task.get('execution_id')!=owner['execution_id'] or attempt.get('token')!=token:
            raise Conflict('This execution identity was superseded')
    return owner


def guard_write(run, token=None, task_id=None):
    """Protect the affected subtree; global settings require a global scope."""
    if run.get("superseded_by"):raise Conflict("This Run no longer owns work planning")
    if token:
        owner = require_owner(run, token)
        require_scope(run, owner, task_id)


def acquire_in_run(run, kind, token=None, execution_id=None, task_id=None):
    if execution_id:
        task_id = execution(run, execution_id)['task_id']
    if run['status'] in ('completed', 'terminated'):
        raise Conflict('Run ended')
    if task_id is not None and task_id not in run['tasks']:
        raise Invalid('Unknown scope task')
    scope = scope_for(run, run['tasks'][task_id]) if task_id and (kind == 'background' or
        run['tasks'][task_id]['origin'].get('flow_agent') or run['tasks'][task_id]['origin'].get('entry')) else task_id
    if not scope_available(run, task_id, token):
        raise Conflict('Another Agent is executing this Task')
    owner = dict(token=token or uid('operator'), kind=kind, execution_id=execution_id,
                 task_id=task_id, scope_task=scope, acquired_at=time.time())
    run.setdefault('agent_sessions', []).append(owner)
    if scope is None and kind == 'background':
        run.pop('attention_error', None)
    Store.log(run, 'agent_acquired', 'Agent operation right acquired', execution_id,
              {'kind': kind, 'scope_task': scope, 'task_id': task_id})
    return owner


def acquire(store, run_id, task_id=None, _db=None):
    with store.edit(run_id, _db=_db) as run:
        owner = copy.deepcopy(acquire_in_run(run, 'interactive', task_id=task_id))
    return owner


def recover_owner(store, run_id, token, confirmed_stopped=False, _db=None):
    """Explicit local recovery only; never expire a possibly live Agent automatically."""
    with store.edit(run_id, _db=_db) as run:
        owner = require_owner(run, token)
        if confirmed_stopped is not True:
            raise Conflict('Verify the previous Agent stopped before releasing recovered ownership')
        release_in_run(run, token)
        if owner.get('execution_id'):
            attempt = execution(run, owner['execution_id'])
            if not owner.get('resume_session') or attempt.get('worker_active') == owner['resume_session']:
                attempt.pop('worker_active', None)
        if owner.get('recovery_required') and not owner.get('resume_session'):
            from loop_anything.runtime.timeline_runtime import agent_exited
            agent_exited(run, RunTools(store, run_id, token).runtime, 'Previous Agent confirmed stopped after interruption', owner.get('scope_task'))


def user_request(store, run_id, text, task_id=None, operator_token=None):
    if not isinstance(text, str) or not text.strip():
        raise Invalid('User request text is required')
    with store.edit(run_id) as run:
        guard_write(run, operator_token)
        if run['status'] in ('completed', 'terminated'):
            raise Conflict('Run ended')
        if task_id:
            run.get('task_dispositions', {}).pop(task_id, None)
        request = {'id': uid('request'), 'text': text, 'status': 'pending'}
        run.setdefault('user_requests', []).append(request)
        Store.log(run, 'user_request', text, detail={'request': request['id']})
    return request


def release_in_run(run, token):
    owner = owner_for(run, token)
    if owner is None:raise Conflict('This Agent does not hold an operation right')
    Store.log(run, 'agent_released', 'Run operation right released', owner.get('execution_id'))
    run['agent_sessions'].remove(owner)


def gated(run, tasks):
    for hook in run['settings']['hooks']:
        if not hook.get('enabled', True) or hook['action'] != 'pause' or hook['phase'] != 'before':
            continue
        target = hook['target']
        node = tasks['spec']['node']
        if target.get('node', node) != node or target.get('tasks', tasks['id']) != tasks['id']:
            continue
        firings = [f for f in run['hook_firings'] if f['hook'] == hook['id']]
        current = next((f for f in firings if f['tasks'] == tasks['id']), None)
        if current and current['status'] == 'released':
            continue
        if not current and hook['frequency'] == 'once' and firings:
            continue
        return True
    return False


def run_snapshot(store, run, owner):
    """Execution overview derived from the Run; task details stay in read_task."""
    from collections import Counter
    from loop_anything.packaging.packages import resolve_skill
    from loop_anything.runtime import timelines
    from loop_anything.runtime.timelines import public_status
    executions={e['id']:e for e in run['executions']}
    tasks=[]
    for task in run['tasks'].values():
        attempt=executions.get(task.get('execution_id'),{})
        node=timelines.node_for_task(run,task)
        tasks.append({'task_id':task['id'],'node':task['spec']['node'],
                      'label':node.get('label',task['spec']['node']),'status':task['status'],
                      'kind':'decision' if (task['spec']['node']=='$flow_agent' or task.get('origin',{}).get('flow_agent')) else 'business',
                      'execution_id':task.get('execution_id'),'lifecycle_state':attempt.get('lifecycle_state'),
                      'wait_reasons':copy.deepcopy(task.get('wait_reasons',[])),
                      'error':attempt.get('error') or task.get('budget_error'),
                      'observation_error':attempt.get('observation_error'),
                      'continuation_source':copy.deepcopy(task.get('continuation_source'))})
    handbook = run['loop_definition'].get('handbook', {})
    try:
        handbook = resolve_skill(store.filename, run['loop_key'], handbook)
    except (Invalid, OSError) as exc:
        handbook = dict(handbook, error=str(exc))
    return {'run_id':run['id'],'timeline_id':run['timeline_id'],'revision':run['revision'],
            'status':public_status(run),'continued_from':run.get('continued_from'),
            'tasks':tasks,'counts':dict(Counter(t['status'] for t in tasks)),
            'settings':copy.deepcopy(run['settings']),
            'handbook':handbook,
            'implementations':{n:{'default':default_id(entry),'options':list(options(entry))} for n,entry in run['implementations'].items()},
            'work':[{'key':k,'run_id':v['run_id'],'steps':v['result']['steps']} for k,v in run.get('arrangements',{}).items()],
            'read_only':owner is None,'scope_task':owner.get('scope_task') if owner else None}


def task_list(run, runtime, owner=None):
    """Read-only derivation used by CLI, tools and Engine's default transition."""
    if run['status'] in ('completed', 'terminated'):
        return {'run_id': run['id'], 'revision': run['revision'], 'constraints': run['settings'].get('constraints', ''),
                'items': [], 'waiting': [], 'has_tasks': False, 'state': run['status'],
                'owners': [{k: v for k, v in o.items() if k != 'token'} for o in run.get('agent_sessions', [])]}
    # Readiness updates pending Task fields and may append a diagnostic to history.
    view = dict(run, tasks=run['tasks'].copy(), history=[])
    for ident, task in run['tasks'].items():
        if task['status'] not in PENDING:
            continue
        pending = view['tasks'][ident] = task.copy()
        _, _, missing = runtime.resolve_inputs(view, pending)
        pending['wait_reasons'] = missing
        pending['status'] = 'blocked' if missing else 'held' if gated(view, pending) else 'ready'
    runtime.diagnose(view)
    items, waiting = [], []
    dispositions = run.get('task_dispositions', {})
    def add(item):
        if owner and not contains(run, owner.get('scope_task'), item.get('task_id')):
            return
        active = run['tasks'].get(item.get('task_id'), {})
        current = next((e for e in run['executions'] if e['id'] == active.get('execution_id')), {})
        if item['kind'] == 'task' and current.get('token') and owner_for(run, current['token']) and (not owner or current['token'] != owner.get('token')):
            waiting.append(dict(item, kind='waiting', reason='Another Agent is executing this task'))
            return
        disposition = dispositions.get(item['id'])
        if disposition:
            waiting.append(dict(item, **disposition))
        else:
            items.append(item)
    for tasks in view['tasks'].values():
        implementation = selected(run, tasks)[1] or {}
        if tasks['status'] == 'fault':
            e = next((x for x in run['executions'] if x['id'] == tasks.get('execution_id')), {})
            add({'id': 'fault:' + tasks['id'] + ':' + str(tasks.get('attempts', 0)), 'kind': 'unexpected',
                 'task_id': tasks['id'], 'reason': e.get('error') or tasks.get('budget_error') or 'Task failed'})
        elif tasks['status'] not in PENDING | ENDED | {'executing', 'decision', 'waiting', 'approval', 'waiting_user', 'retrying'}:
            add({'id': 'state:' + tasks['id'] + ':' + tasks['status'], 'kind': 'unexpected', 'task_id': tasks['id'], 'reason': 'Unknown Task state'})
        elif implementation.get('kind') == 'agent' and (tasks['status'] in ('decision', 'executing') or (tasks['status'] == 'ready' and run['status'] == 'running')):
            from loop_anything.runtime import timelines
            add({'id': 'task:' + tasks['id'], 'kind': 'task', 'task_id': tasks['id'],
                 'node': tasks['spec']['node'], 'reason': timelines.node_for_task(run, tasks).get('instructions') or tasks['spec']['node']})
        elif tasks['status'] not in ENDED:
            waiting.append({'id': 'task:' + tasks['id'], 'kind': 'waiting', 'task_id': tasks['id'], 'status': tasks['status'],
                            'reason': copy.deepcopy(tasks.get('wait_reasons')) or 'Script, event, approval or pause gate'})
    for diagnostic in view['diagnostics']:
        if diagnostic['kind'] == 'upstream_fault':
            continue
        item = {'id': 'issue:' + digest(diagnostic)[:20], 'kind': 'unexpected', 'reason': diagnostic}
        if diagnostic.get('tasks'):
            item['task_id'] = diagnostic['tasks']
        add(item)
    for event in run['events']:
        known = any(b.get('kind') == 'event' and b.get('event') == event['name'] for entry in run['implementations'].values() for b in options(entry).values())
        known = known or any((selected(run, t)[1] or {}).get('kind') == 'event' and (selected(run, t)[1] or {}).get('event') == event['name'] for t in run['tasks'].values() if t['status'] not in ENDED)
        known = known or any(n.get('reply',{}).get('event')==event['name'] and n['reply'].get('key')==event.get('key') for n in run['notifications'])
        if event.get('consumed_by') == 'rejected' or (not known and not event.get('consumed_by')):
            add({'id': 'event:' + event['id'], 'kind': 'unexpected', 'reason': 'Unrecognized/rejected event', 'event': event})
    if run.get('attention_error'):
        add({'id': 'agent-exit:' + digest(run['attention_error'])[:20], 'kind': 'unexpected', 'reason': run['attention_error']})
    for request in run.get('user_requests', []):
        if request['status'] == 'pending':
            add({'id': request['id'], 'kind': 'request', 'reason': request['text']})
    from loop_anything.runtime.notifications import waiting_configuration
    for notification in run.get('notifications', []):
        if waiting_configuration(notification):
            waiting.append({'id': 'notification:' + notification['id'], 'kind': 'waiting',
                            'notification_id': notification['id'], 'status': 'waiting_configuration',
                            'reason': notification.get('error')})
            continue
        if notification['status'] == 'fault':
            add({'id': 'notification:' + notification['id'] + ':' + str(notification['attempt']),
                 'kind': 'unexpected', 'notification_id': notification['id'], 'reason': notification.get('error', 'Notification delivery failed')})
    return {'run_id': run['id'], 'revision': run['revision'], 'constraints': run['settings'].get('constraints', ''),
            'items': items, 'waiting': [i for i in waiting if not owner or contains(run, owner.get('scope_task'), i.get('task_id'))], 'has_tasks': bool(items),
            'state': 'unexpected' if any(i['kind'] == 'unexpected' for i in items) else 'normal',
            'owners': [{k: v for k, v in o.items() if k != 'token'} for o in run.get('agent_sessions', [])]}


def execution(run, execution_id):
    return next(e for e in run['executions'] if e['id'] == execution_id)


def change_task_in_run(run, arguments, actor=None, *, store=None):
    tasks = run['tasks'].get(arguments['task_id'])
    if not tasks:
        raise Invalid('Unknown business Task')
    before = copy.deepcopy(tasks['spec'])
    before_revision = tasks.get('revision')
    actor = {k: v for k, v in (actor or {'kind': 'user'}).items() if k in ('kind', 'execution_id', 'task_id', 'scope_task')}
    op = arguments['operation']
    if not arguments['reason'].strip():
        raise Invalid('A reason is required')
    current = execution(run, tasks['execution_id']) if tasks.get('execution_id') else None
    if current and current.get('worker_active'):
        raise Conflict('Wait for the executing process to stop before changing its task')
    if op == 'retry' and any(process_active(e) for e in run['executions'] if e['task_id'] == tasks['id']):
        raise Conflict('Wait for all previous Task processes to stop before retrying')
    monitor_retryable = bool(
        current and (
            current.get('observation_error')
            or (current.get('check_error_count') and current.get('status') == 'waiting' and current.get('external_id'))
        )
    )
    if op == 'retry' and monitor_retryable:
        if any(k in arguments for k in ('inputs', 'parameters', 'implementation', 'after')):
            raise Conflict('Retry monitoring only after the checker exits, without changing the external job')
        current.pop('observation_error', None)
        current.pop('check_error_count', None)
        current.pop('last_check_error', None)
        current.pop('error', None)
        if current.get('lifecycle_state') in TERMINAL:
            last_check = next(
                (h for h in reversed(run['history'])
                 if h.get('execution') == current['id']
                 and h['kind'] == 'transition'
                 and h.get('detail', {}).get('event') == 'check_error'),
                None,
            )
            if last_check is None:
                ctx = Store.edit_context_for(run)
                if ctx is not None:
                    last_check = ctx['history_lookup']('last_check_error', current['id'])
                elif store is not None and run.get('id'):
                    with store.connection() as db:
                        db.execute('BEGIN')
                        last_check = store.last_transition(
                            db, run['id'], current['id'], event='check_error', terminal_only=True,
                        )
            if last_check is None:
                raise StopIteration
            current['lifecycle_state'] = last_check['detail']['from']
        revoke_execution_token(current)
        current.update(status='waiting', wake_at=time.time(), token=uid('attempt'))
        tasks['status'] = 'waiting'
        Store.log(run, 'monitor_retry', arguments['reason'], current['id'], {'external_id': current['external_id'], 'task_revision': before_revision, 'actor': actor})
        return
    active_script = tasks['status'] in ('executing', 'waiting', 'decision') and not (op=='cancel' and current and current['implementation']['kind'] in ('timer','event','loop'))
    if active_script or (tasks['status'] == 'approval' and op != 'cancel') or tasks['status'] == 'completed':
        raise Conflict('Cannot change dispatched side effects or completed tasks')
    if op == 'update':
        if tasks['status'] not in PENDING or tasks.get('execution_id'):
            raise Conflict('Only unstarted Tasks can be updated')
        from loop_anything.runtime import timelines
        from loop_anything.runtime.timeline_model import check_task
        spec = dict(tasks['spec'])
        for field in ('inputs', 'parameters', 'implementation', 'after'):
            if field in arguments:
                spec[field] = (None if field == 'implementation' and arguments[field] == '' else copy.deepcopy(arguments[field]))
        check_task(run['loop_definition'], spec, node=timelines.node_for_task(run, tasks))
        check_selection(run, spec, contract_id=tasks.get('contract_id'))
        tasks.update(spec=spec, status='planned')
    elif op == 'retry':
        if tasks['status'] not in ('fault', 'stale', 'waiting_user', 'cancelled', 'retrying') or tasks.get('budget_error'):
            raise Conflict('Only failed/stale tasks can retry; budgets remain enforced')
        from loop_anything.runtime import timelines
        from loop_anything.runtime.timeline_model import check_task
        spec = copy.deepcopy(tasks['spec'])
        for field in ('inputs', 'parameters', 'implementation', 'after'):
            if field in arguments:
                spec[field] = (None if field == 'implementation' and arguments[field] == '' else copy.deepcopy(arguments[field]))
        check_task(run['loop_definition'], spec, node=timelines.node_for_task(run, tasks))
        check_selection(run, spec, contract_id=tasks.get('contract_id'))
        if current:
            revoke_execution_token(current)
        tasks.update(spec=spec, status='planned', execution_id=None, settings_revision=run['settings']['revision'])
    else:
        tasks['status'] = 'cancelled'
        if tasks.get('execution_id'):
            current.update(status='cancelled')
            revoke_execution_token(current)
    if current and current.get('retry', {}).get('status') == 'pending' and actor.get('kind') != 'engine':
        current['retry']['status'] = 'superseded'
    if any(before.get(k, default) != tasks['spec'].get(k, default) for k, default in
           [('inputs', {}), ('parameters', {}), ('implementation', None), ('after', [])]):
        tasks['revision'] = (before_revision or 0) + 1
    run.get('task_dispositions', {}).pop('task:' + tasks['id'], None)
    Store.log(run, 'agent_action_change', arguments['reason'], detail={'tasks': tasks['id'], 'operation': op, 'before_revision': before_revision, 'after_revision': tasks.get('revision'), 'actor': actor, 'before': before, 'after': copy.deepcopy(tasks['spec'])})


def apply_task_edit(run, tool, arguments, origin, owner=None, *, store=None):
    from loop_anything.runtime.timeline_plan import add_task, build_plan
    if run['status'] in ('completed', 'terminated'):
        raise Conflict('Run ended')
    if tool == 'change_task':
        guard_write(run, owner['token'] if owner else None, arguments['task_id'])
        change_task_in_run(run, arguments, owner, store=store)
        return {'updated': True, 'task_id': arguments['task_id'], 'task_revision': run['tasks'][arguments['task_id']].get('revision')}
    work_key=arguments.get('work_key') if tool=='build_plan' else None
    if work_key is not None:
        if not isinstance(work_key,str) or not work_key:raise Invalid('work_key must be nonempty')
        work_fingerprint=digest({k:v for k,v in arguments.items() if k not in ('key','work_key','parent_id','round')})
        previous_work=run.get('arrangements',{}).get(work_key)
        if previous_work:
            if previous_work['fingerprint']!=work_fingerprint:raise Conflict('Work key already belongs to a different experiment')
            return copy.deepcopy(previous_work['result'])
    summary = {}
    if tool == 'build_plan':
        specs = build_plan(run['loop_definition'], arguments['name'], ('work:'+work_key) if work_key else 'operator:' + run['id'] + ':' + ((owner['scope_task'] + ':') if owner and owner.get('scope_task') else '') + arguments['key'],
                           arguments['values'], arguments.get('steps'), arguments.get('round'), summary,
                           known_tasks=[t['spec'] for t in run['tasks'].values()])
    elif tool == 'add_task':
        node = run['loop_definition']['nodes'].get(arguments['node_id'])
        if not node:
            raise Invalid('Choose a declared node')
        if not arguments['key'].strip():
            raise Invalid('Task key must be nonempty')
        ident = 'task-' + digest([run['id'], owner.get('scope_task') if owner else None, arguments['key']])[:16]
        spec = {k: copy.deepcopy(arguments[k]) for k in ('inputs', 'parameters', 'after', 'implementation', 'round', 'ref', 'after_refs') if k in arguments}
        if arguments.get('after_work'):
            after=list(spec.get('after',[]))
            for ref in arguments['after_work']:
                arranged=run.get('arrangements',{}).get(ref['key'])
                ids=(arranged or {}).get('result',{}).get('steps',{}).get(ref['step'])
                if not ids:raise Invalid('Work dependency is missing or its step was omitted')
                if any(i not in run['tasks'] for i in ids):raise Conflict('Work dependency is not attached to this Run')
                after.extend(ids)
            spec['after']=list(dict.fromkeys(after))
        if not spec.get('implementation'):
            spec.pop('implementation', None)
        spec.update(id=ident, node=arguments['node_id'], outputs={p: {'id': ident + '.' + p} for p in node['outputs']})
        from loop_anything.runtime.task_refs import resolve_task_references
        specs = resolve_task_references([spec], [t['spec'] for t in run['tasks'].values()])
    else:
        raise Invalid('Unknown task edit')
    parent = arguments.get('parent_id', (owner.get('scope_task') or owner.get('task_id')) if owner else None)
    parent = parent or None
    if not specs and parent is not None and parent not in run['tasks']:
        raise Invalid('Task parent must name another task')
    if tool == 'build_plan':
        fingerprint = digest([arguments['values'], arguments.get('steps') or {}, arguments.get('round'), parent])
        batches = run.setdefault('plan_batches', {})
        previous = batches.get(summary['batch_id'])
        existing = {k for k in run['tasks'] if k.startswith(summary['batch_id'] + '.')}
        if previous and previous != fingerprint or existing - {spec['id'] for spec in specs}:
            raise Conflict('Batch key already used with another arrangement; inspect existing Tasks or use a new key')
    specs = attach_tasks(run, specs, parent, owner)
    for spec in specs:
        guard_write(run, owner['token'] if owner else None, spec['parent_id'])
        add_task(run, spec, origin)
    if tool == 'build_plan':
        guard_write(run, owner['token'] if owner else None, parent)
        if previous is None:
            batches[summary['batch_id']] = fingerprint
            Store.log(run, 'plan_built', '按模板安排：' + arguments['name'] + ' · 未安排 ' + str(len(summary['omitted'])) + ' 个步骤', detail=dict(summary, name=arguments['name'], tasks=[s['id'] for s in specs]))
        result={'tasks': specs, 'omitted': summary['omitted'], 'references': summary['references'], 'steps':summary['steps']}
        if work_key:
            run.setdefault('arrangements',{})[work_key]={'fingerprint':work_fingerprint,'run_id':run['id'],'result':copy.deepcopy(result)}
        return result
    return {'tasks': specs}


def _task_edit_schemas():
    text, obj = {'type': 'string'}, {'type': 'object'}
    inputs = {'type': 'object',
              'description': 'Map every declared node input port to one source object. '
                             'literal supplies a JSON value, run reads a path in the initial Run inputs, '
                             'settings reads a path in current Run settings. record or records reads committed '
                             'record IDs, optionally selecting a nested path and a revision (or a parallel '
                             'revisions array for records).',
              'examples': [{'objective': {'settings': 'objective'}, 'constraints': {'settings': 'constraints'},
                            'context': {'literal': {'question': 'Compare the two observations'}}},
                           {'evidence': {'record': 'task-123.result', 'revision': 1}}]}
    create_inputs = {**inputs, 'description': inputs['description'] +
                     ' task_ref or task_refs with port selects outputs by authored Task reference.'}
    return {
        'add_task': object_schema({
            'key': text, 'node_id': text, 'inputs': create_inputs, 'parameters': obj,
            'after': {'type': 'array', 'items': text}, 'after_refs': {'type': 'array', 'items': text},
            'after_work': {'type': 'array', 'items': object_schema({'key': text, 'step': text}, ['key', 'step'])},
            'ref': text, 'implementation': text, 'round': text, 'parent_id': text,
        }, ['key', 'node_id', 'inputs']),
        'build_plan': object_schema({
            'name': text, 'key': text, 'work_key': text, 'values': obj,
            'steps': {'type': 'object', 'description': 'Map template step IDs to overrides. parameters merge at the top level; implementation selects a registered candidate; empty string inherits the Run default.',
                      'additionalProperties': object_schema({'skip': {'type': 'boolean'}, 'inputs': {**create_inputs, 'description': create_inputs['description'] + ' A plan step may also use from and port, with optional collect.'}, 'parameters': obj, 'implementation': text}, [])},
            'round': text, 'parent_id': text,
        }, ['name', 'key', 'values']),
        'change_task': object_schema({
            'task_id': text, 'operation': {'type': 'string', 'enum': ['update', 'cancel', 'retry']},
            'inputs': inputs, 'parameters': obj, 'implementation': text,
            'after': {'type': 'array', 'items': text}, 'reason': text,
        }, ['task_id', 'operation', 'reason']),
    }


TASK_EDIT_SCHEMAS = _task_edit_schemas()


def apply_task_changes(store, run, changes, token=None):
    if not isinstance(changes, list) or not changes:
        raise Invalid('Supply task changes')
    omitted = []
    owner = require_owner(run, token) if token else None
    for change in changes:
        tool = change.get('tool')
        if tool not in TASK_EDIT_SCHEMAS:
            raise Invalid('Unknown task edit')
        contract(change.get('arguments'), TASK_EDIT_SCHEMAS[tool], 'arguments')
        origin = {'agent': owner.get('execution_id') or 'interactive'} if owner else {'user': True}
        result = apply_task_edit(run, tool, change['arguments'], origin, owner, store=store)
        omitted.extend(dict(item, plan=change['arguments']['name']) for item in result.get('omitted', []))
    return omitted



def edit_tasks(store, run_id, changes, token=None, preview=False):
    if preview:
        from loop_anything.runtime.timeline_plan import validate_task_dependencies
        run = store.get(run_id, include_history=False, include_business_state=False)
        before = copy.deepcopy(run['tasks'])
        omitted = apply_task_changes(store,run,changes,token)
        validate_task_dependencies(run)
        return {'omitted': omitted, 'changes': [{'task_id': k, 'before': before.get(k), 'after': v}
                            for k, v in run['tasks'].items() if v != before.get(k)]}
    with store.edit(run_id) as run:
        apply_task_changes(store,run,changes,token)
    return store.get(run_id, include_history=False, include_business_state=False, include_records=False)


class RunTools:
    """Read current Run state; mutate only with an acquired operation scope."""
    def __init__(self, store, run_id, token=None):
        from loop_anything.runtime.timeline_runtime import TimelineRuntime
        self.store, self.run_id, self.token = store, run_id, token
        self.runtime = TimelineRuntime(SimpleNamespace(store=store, execution=execution))

    def definitions(self):
        text, obj, boolean, integer = {'type': 'string'}, {'type': 'object'}, {'type': 'boolean'}, {'type': 'integer'}
        task_edit = object_schema({'tool': {'type': 'string', 'enum': ['add_task', 'build_plan', 'change_task']},
                                   'arguments': {**obj, 'description': 'Use the arguments of the selected tool. The enclosing call supplies its Run scope.'}})
        envelope = {'type': 'object', 'properties': {
            'outputs': {'type': 'object', 'description': 'Map each declared output port name to its value.'},
            'tasks': {'type': 'array'}, 'settings': obj, 'state': {'type': 'array'}, 'operations': {'type': 'array', 'items': task_edit}}}
        edit_props = {
            'changes': {'type': 'array', 'minItems': 1, 'items': task_edit,
                        'description': 'Ordered batch of add_task/build_plan/change_task edits applied atomically. Mutually exclusive with action.'},
            'action': {'type': 'string', 'enum': ['add_task', 'build_plan', 'change_task'],
                       'description': 'Single task edit operation with its fields supplied directly at top level. Mutually exclusive with changes.'},
            'preview': {**boolean, 'description': 'When true, validate and return before/after task diffs and omitted steps without persisting.'},
        }
        for schema in TASK_EDIT_SCHEMAS.values():
            edit_props.update(schema['properties'])
        edit_props['inputs'] = TASK_EDIT_SCHEMAS['add_task']['properties']['inputs']
        control_props = {
            'action': {'type': 'string', 'enum': ['pause', 'resume', 'terminate', 'release_gate', 'retry_notification', 'change_settings', 'register_session'],
                       'description': 'pause/resume/terminate/release_gate/retry_notification control Run lifecycle; change_settings patches authorized Run settings (revision, change); register_session manually binds this execution’s native CLI session (execution_id, provider, session_id, cwd?).'},
            'hook_firing': text, 'notification_id': text,
            'revision': {**integer, 'description': 'Current settings.revision from dispatch or read_run(view=snapshot).'},
            'change': {**obj, 'description': 'Patch Run settings: bindings, hooks, completion_rule, termination_signal, or notification_command.'},
            'execution_id': text,
            'provider': {'type': 'string', 'enum': ['codex', 'claude', 'gemini', 'custom']},
            'session_id': text, 'cwd': text,
        }
        defs = [
            ('read_capabilities', 'Read actual service version/build, capability-to-tool map and supported contract keywords. Optional capability selects one guide; read-only and requires no operation scope.', {'capability': text}, [], True),
            ('read_run', 'Read current Run execution state. view=snapshot (default) returns task statuses, counts, settings and handbook; full returns the complete Run with history; plans returns batch templates; next returns actionable work and waiting reasons; refs resolves authored Task refs.', {'view': {'enum': ['snapshot', 'full', 'plans', 'next', 'refs']}, 'refs': {'type': 'array', 'items': text}}, [], True),
            ('read_timeline', 'Read shared business progress, intent, results and entries; execution state belongs to read_run(view=snapshot). Reading does not acquire rights. Reads do not change runtime state.', {}, [], True),
            ('read_timeline_data', 'Read a committed output record by id (and optional revision), or page business state / formal results on this Run’s Timeline.', {'collection': {'enum': ['state', 'results']}, 'type': {'type': 'string', 'minLength': 1}, 'id': {'type': 'string', 'minLength': 1}, 'revision': {'type': 'integer', 'minimum': 1}, 'offset': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}}, [], True),
            ('read_task', 'Returns one Task’s input sources and values (the dispatched snapshot once executing), output contract, node Skill and declared event routes. Accepted reports can arrange plan Tasks automatically and return them in receipt.routes.', {'task_id': text}, ['task_id'], True),
            ('edit_tasks', 'Preview or atomically apply task edits. Supply changes=[{tool,arguments},...] for an atomic batch, or action=add_task|build_plan|change_task with its fields directly (for change_task pass operation=update|cancel|retry and reason). preview=true returns diffs without persisting. Requires a valid scoped execution identity.', edit_props, [], False),
            ('notify', 'Queue one notification or question. Stable key deduplicates. Uses the Run default outlet unless route is supplied. Scripts need current execution_id/token and task_id; Agents need scope; runtime callers use their supplied execution identity; other thinking Agents do not block it. reply needs event/key/schema, and does not pause the Run.', {'key': text, 'message': text, 'route': text, 'event_kind': {'type': 'string', 'enum': ['fault', 'stall', 'waiting_user', 'completed', 'highlight', 'test']}, 'reply': obj, 'task_id': text, 'execution_id': text}, ['key', 'message'], False),
            ('send_event', 'Submit an external event or reply, independently of the notification channel. Stable event_id deduplicates; name/key identify the wait. Optional notification_id validates the question schema. Agents must own the target wait Task or global scope; user input without token is allowed.', {'event_id': text, 'name': text, 'payload': obj, 'key': text, 'notification_id': text, 'task_id': text}, ['event_id', 'name', 'payload'], False),
            ('report_task', 'Report an explicit lifecycle event. Scripts, monitors, and passive external callbacks use their execution_id and token (task_id may be omitted when execution_id is supplied); Agents use their current execution identity. Use a stable report_id for retries. For completed, put every declared port under envelope.outputs, for example {"outputs":{"result":"..."}}. Inspect accepted=true; stale=true is a recorded late monitor report, not a new failure. Uncovered transitions are recorded as issues. finish separately releases Agent scope.', {'task_id': text, 'execution_id': text, 'report_id': text, 'event': text, 'envelope': envelope, 'detail': obj, 'external_id': text, 'poll_after': {'type': 'number'}}, ['report_id', 'event'], False),
            ('control_run', 'Control Run lifecycle (pause, resume, terminate, release_gate, retry_notification), patch authorized Run settings (change_settings), or register your execution’s native CLI session (register_session).', control_props, ['action'], False),
            ('defer_task', 'Record why an item must wait for user authorization/input. This is not successful execution and must not hide tasks you can do.', {'task_id': text, 'reason': text}, ['task_id', 'reason'], False),
            ('finish', 'Finish after your wake-up task is completed/deferred and in-scope issues are handled, releasing this token and scope. Pass action=resolve_request with resolve_request_id to mark a user request fulfilled without releasing scope, or pass resolve_request_id with default action=finish to resolve and finish together.', {'action': {'type': 'string', 'enum': ['finish', 'resolve_request']}, 'resolve_request_id': text}, [], False)]
        return [{'name': n, 'description': d, 'inputSchema': object_schema(p, required),
                 'annotations': {'readOnlyHint': readonly}} for n, d, p, required, readonly in defs]

    def respond(self, name, arguments):
        try:
            result = self.call(name, arguments)
            return {'ok': True, **(result if isinstance(result, dict) else {'result': result})}
        except (ValueError, KeyError, TypeError, StopIteration) as exc:
            return {'ok': False, 'error': {'code': 'conflict' if isinstance(exc, Conflict) else 'invalid_request', 'message': str(exc)}}

    def call(self, name, arguments):
        definitions = {d['name']: d for d in self.definitions()}
        if name not in definitions:
            raise Invalid('Unknown Run tool')
        contract(arguments, definitions[name]['inputSchema'], 'arguments')
        if name == 'read_capabilities':
            from loop_anything.capabilities import discover
            return discover(arguments.get('capability'))
        if name == 'edit_tasks':
            has_changes, has_action = 'changes' in arguments, 'action' in arguments
            if has_changes == has_action:
                raise Invalid('Supply either changes or action (add_task, build_plan, change_task), not both')
            if has_changes:
                extra = set(arguments) - {'changes', 'preview'}
                if extra:
                    raise Invalid('Unexpected fields alongside changes: ' + ', '.join(sorted(extra)))
                if not self.token:
                    raise Conflict('Use the execution identity supplied by the platform to edit or preview tasks')
                result = edit_tasks(self.store, self.run_id, arguments['changes'], self.token, arguments.get('preview', False))
                if arguments.get('preview', False):
                    return dict(result, run_id=self.run_id, revision=self.store.execution_status(self.run_id)['revision'], preview=True)
                # The internal UI writer returns a full Run, which includes operation credentials.
                return {'run_id': self.run_id, 'revision': result['revision'], 'applied': True}
            action = arguments['action']
            sub = copy.deepcopy({k: v for k, v in arguments.items() if k not in ('action', 'preview')})
            contract(sub, TASK_EDIT_SCHEMAS[action], 'arguments')
            if arguments.get('preview', False):
                if not self.token:
                    raise Conflict('Use the execution identity supplied by the platform to edit or preview tasks')
                result = edit_tasks(self.store, self.run_id, [{'tool': action, 'arguments': sub}], self.token, True)
                return dict(result, run_id=self.run_id, revision=self.store.execution_status(self.run_id)['revision'], preview=True)
            with self.store.edit(self.run_id) as run:
                owner = require_owner(run, self.token)
                if run['status'] in ('terminated', 'completed'):
                    raise Conflict('Run ended')
                return apply_task_edit(run, action, sub, {'agent': owner.get('execution_id') or 'interactive'}, owner)
        if definitions[name]['annotations']['readOnlyHint']:
            if name == 'read_run':
                view = arguments.get('view', 'snapshot')
                if view == 'full':
                    run = self.store.get(self.run_id)
                elif view == 'snapshot':
                    run = self.store.get(
                        self.run_id, include_history=False,
                        include_business_state=False, include_records=False,
                    )
                elif view == 'next':
                    run = self.store.get(
                        self.run_id, include_history=False,
                        include_arrangements=False, include_business_state=False,
                    )
                else:
                    run = self.store.get(
                        self.run_id, include_history=False, include_arrangements=False,
                        include_business_state=False, include_records=False,
                    )
            elif name == 'read_task':
                run = self.store.get(
                    self.run_id, include_history=False,
                    include_arrangements=False, include_business_state=False,
                )
            elif name == 'read_timeline':
                run = self.store.get(
                    self.run_id, include_history=False, include_arrangements=False,
                )
            elif name == 'read_timeline_data':
                run = self.store.get(
                    self.run_id, include_history=False, include_arrangements=False,
                    include_business_state=False, include_records=False,
                )
            else:
                run = self.store.get(self.run_id)
            owner = require_owner(run, self.token) if self.token else None
            return self._read(run, name, arguments, owner)
        arguments = copy.deepcopy(arguments)
        with self.store.edit(self.run_id) as run:
            result = self._mutate_in_run(run, name, arguments)
        if name in ('report_task', 'send_event'):
            self.runtime.wake(self.run_id)
        return result

    def _mutate_in_run(self, run, name, arguments):
        owner = require_owner(run, self.token) if owner_for(run, self.token) else None
        if name in ('notify', 'send_event'):
            from loop_anything.runtime.notifications import enqueue, receive_event
            task_id = arguments.get('task_id')
            if task_id is not None and task_id not in run['tasks']:
                raise Invalid('Unknown Task')
            if name == 'notify':
                if run['status'] in ('completed', 'terminated'):
                    raise Conflict('Run ended')
                e = next((e for e in run['executions'] if e['id'] == arguments.get('execution_id') and e['task_id'] == task_id), None)
                if e and e['implementation']['kind'] in ('command', 'external') and self.token and self.token == e.get('token'):
                    self.runtime.check_owner(run, e, self.token)
                    if arguments.get('route', 'default') not in ('default', 'workspace', run['settings'].get('notification_route')):
                        raise Invalid('Script notifications use the Run outlet')
                else:
                    if self.token is not None and not self.token:
                        raise Conflict('Use the execution identity supplied by the platform to send notifications')
                    guard_write(run, self.token, task_id)
                notice = {k: arguments[k] for k in ('message', 'route', 'event_kind', 'reply') if k in arguments}
                row = enqueue(self.store, run, 'notice:' + arguments['key'], notice, task_id, e['id'] if e else None)
                return {'notification_id': row['id'], 'status': row['status']}
            if self.token:
                require_scope(run, require_owner(run, self.token), task_id)
                if task_id:
                    task = run['tasks'][task_id]; config = selected(run, task)[1] or {}
                    if config.get('kind') != 'event' or config.get('event') != arguments['name']:
                        raise Invalid('Event does not address the owned wait')
                    values, sources, missing = self.runtime.resolve_inputs(run, task)
                    from loop_anything.runtime.lifecycle import wait_values
                    expected = wait_values(config, {'inputs': values, 'parameters': task['spec'].get('parameters', {}), 'settings': run['settings']})['key']
                    if expected != arguments.get('key'):
                        raise Invalid('Event key does not address the owned wait')
            if arguments.get('notification_id'):
                notice = next((n for n in run['notifications'] if n['id'] == arguments['notification_id']), None)
                reply = (notice or {}).get('reply')
                if not reply or (reply['event'], reply['key']) != (arguments['name'], arguments.get('key')):
                    raise Invalid('Reply does not match this question')
                contract(arguments['payload'], reply['schema'], 'reply')
            event = receive_event(run, arguments['event_id'], arguments['name'], arguments['payload'], arguments.get('key'), task_id)
            return {'event_id': event['id'], 'recorded': True}
        tasks = None
        report = None
        if name == 'report_task':
            task_id = arguments.get('task_id')
            exec_id = arguments.get('execution_id')
            if task_id is None:
                if not exec_id:
                    raise Invalid('report_task requires task_id or execution_id')
                matched_exec = next((e for e in run['executions'] if e['id'] == exec_id), None)
                if not matched_exec:
                    raise Invalid('Unknown execution')
                task_id = matched_exec['task_id']
            tasks = run['tasks'].get(task_id)
            if not tasks:
                raise Invalid('Unknown business Task')
            current = execution(run, tasks['execution_id']) if tasks.get('execution_id') else None
            reported_execution = next((e for e in run['executions'] if e['id'] == exec_id and e['task_id'] == tasks['id']), None)
            report = {k: v for k, v in arguments.items() if k not in ('task_id', 'execution_id')}
            if reported_execution and monitor_token_matches(reported_execution, self.token):
                return self.runtime.report_in_run(run, reported_execution, report, 'monitor', stale=reported_execution.get('token') != self.token)
            if reported_execution and callback_token_retired(reported_execution, self.token):
                if report['report_id'] in reported_execution.get('reports', {}):
                    return self.runtime.report_in_run(run, reported_execution, report, 'callback')
                raise Conflict('Execution token has been revoked')
            if current and current.get('token') == self.token and self.token:
                if arguments.get('execution_id', current['id']) != current['id']:
                    raise Conflict('Execution changed')
                if current['implementation']['kind'] in ('command', 'external'):
                    if arguments.get('execution_id') != current['id']:
                        raise Invalid('Script reports require execution_id')
                    if report['report_id'] not in current.get('reports', {}):
                        self.runtime.check_owner(run, current, self.token)
                    source = ('callback' if is_passive_external(current['implementation'])
                              else 'monitor' if current.get('external_id') else 'script')
                    return self.runtime.report_in_run(run, current, report, source)
                if owner and report['report_id'] in current.get('reports', {}):
                    require_scope(run, owner, tasks['id'])
                    return self.runtime.report_in_run(run, current, report, 'agent')
        owner = require_owner(run, self.token)
        if name == 'control_run' and arguments['action'] == 'register_session':
            sub = {k: v for k, v in arguments.items() if k != 'action'}
            contract(sub, object_schema({'execution_id': {'type': 'string'}, 'provider': {'type': 'string', 'enum': ['codex', 'claude', 'gemini', 'custom']},
                                         'session_id': {'type': 'string'}, 'cwd': {'type': 'string'}}, ['execution_id', 'provider', 'session_id']), 'arguments')
            target = execution(run, sub['execution_id'])
            if target['implementation']['kind'] != 'agent' or target.get('token') != self.token or (owner.get('execution_id') is not None and owner['execution_id'] != target['id']):
                raise Conflict('Register only your own active Agent execution')
            require_scope(run, owner, target['task_id'])
            from loop_anything.runtime.native_sessions import bind
            return {'native_session': bind(run, target, sub['provider'], sub['session_id'], 'agent_report', sub.get('cwd'))}
        if run['status'] in ('terminated', 'completed') and not (name == 'finish' and arguments.get('action', 'finish') == 'finish' and 'resolve_request_id' not in arguments):
            raise Conflict('Run ended')
        if name == 'report_task':
            require_scope(run, owner, tasks['id'])
            if not scope_available(run, tasks['id'], self.token):
                raise Conflict('Another Agent is executing this Task')
            current = execution(run, tasks['execution_id']) if tasks.get('execution_id') else None
            if current and current.get('token') != self.token and owner_for(run, current.get('token')):
                raise Conflict('Another Agent owns this execution')
            implementation = selected(run, tasks)[1] or {}
            if implementation.get('kind') != 'agent':
                raise Invalid('Agent cannot fabricate script/event/approval results')
            if tasks['status'] in ENDED or tasks['status'] == 'fault':
                raise Conflict('Task must be pending or owned; inspect/retry failures first')
            self.runtime.apply_hooks(run, tasks, 'before')
            if tasks.get('execution_id'):
                e = execution(run, tasks['execution_id'])
                if owner['kind'] == 'interactive' and not owner.get('execution_id'):
                    e['token'] = self.token
                self.runtime.check_owner(run, e, self.token)
            else:
                values, sources, missing = self.runtime.resolve_inputs(run, tasks)
                if missing or gated(run, tasks):
                    raise Conflict('Task inputs or gate are not ready')
                if run['status'] != 'running':
                    raise Conflict('Run is paused; edit its plan without starting another Task')
                self.runtime.check_budget(run, tasks)
                e = self.runtime.new_execution(run, tasks, implementation, values, sources)
                e['token'] = self.token
                e.update(status='decision')
                tasks['status'] = 'decision'
            if e.get('started_at') is None:
                e['started_at'] = time.time()
            receipt = self.runtime.report_in_run(run, e, report, 'agent')
            return dict(receipt, next='read_run(view=next)')
        if name == 'control_run':
            action = arguments['action']
            sub = {k: v for k, v in arguments.items() if k != 'action'}
            if action == 'change_settings':
                contract(sub, object_schema({'revision': {'type': 'integer'}, 'change': {'type': 'object'}}, ['revision', 'change']), 'arguments')
                self.runtime.change_settings_in_run(run, sub['revision'], sub['change'], self.token)
            else:
                sub_schema = (
                    object_schema({'hook_firing': {'type': 'string', 'minLength': 1}}, ['hook_firing']) if action == 'release_gate'
                    else object_schema({'notification_id': {'type': 'string', 'minLength': 1}}, ['notification_id']) if action == 'retry_notification'
                    else object_schema({}, [])
                )
                contract(sub, sub_schema, 'arguments')
                self.runtime.command_in_run(run, action, hook_firing=sub.get('hook_firing'),
                                            notification_id=sub.get('notification_id'), operator_token=self.token)
        elif name == 'defer_task':
            tasks = task_list(run, self.runtime, owner)
            item = next((t for t in tasks['items'] if t['id'] == arguments['task_id']), None)
            if item is None or not arguments['reason'].strip():
                raise Invalid('Choose a current task and explain the required user input')
            run.setdefault('task_dispositions', {})[arguments['task_id']] = {'status': 'waiting_user', 'reason': arguments['reason']}
            if arguments['task_id'].startswith('task:'):
                tasks = run['tasks'][arguments['task_id'].split(':', 1)[1]]
                tasks['status'] = 'waiting_user'
                if tasks.get('execution_id'):
                    execution(run, tasks['execution_id'])['status'] = 'waiting_user'
            Store.log(run, 'waiting_user', arguments['reason'], detail={'task': arguments['task_id'], 'task_id': item.get('task_id')})
        elif name == 'finish':
            action = arguments.get('action', 'finish')
            req_id = arguments.get('resolve_request_id')
            if action == 'resolve_request' and not req_id:
                raise Invalid('resolve_request_id is required for action=resolve_request')
            if req_id:
                require_scope(run, owner)
                request = next((r for r in run.get('user_requests', []) if r['id'] == req_id), None)
                if not request:
                    raise Invalid('Unknown user request')
                request['status'] = 'completed'
            if action == 'resolve_request':
                return {'updated': True, 'next': 'read_run(view=next)'}
            if owner.get('resume_session'):
                release_in_run(run, self.token)
                return {'finished': True, 'continuation': True}
            tasks = task_list(run, self.runtime, owner)
            primary = run['tasks'].get(owner.get('task_id'), {})
            attempt = execution(run, primary['execution_id']) if primary.get('execution_id') else {}
            handed_off = attempt.get('lifecycle_state') == 'agent'
            unresolved = [i for i in tasks['items']
                          if i.get('task_id') == owner.get('task_id') and owner.get('task_id') is not None
                          and not handed_off]
            if unresolved and not run['settings'].get('termination_signal', '').strip():
                raise Conflict('Run still has actionable tasks: ' + ', '.join(t['id'] for t in unresolved))
            release_in_run(run, self.token)
            return {'finished': True}
        return {'updated': True, 'next': 'read_run(view=next)'}

    def _read(self, run, name, arguments, owner):
        from loop_anything.packaging.packages import resolve_skill
        if name == 'read_run':
            view = arguments.get('view', 'snapshot')
            if 'refs' in arguments and view != 'refs':
                raise Invalid('refs is only used with view=refs')
            if view == 'next':
                return task_list(run, self.runtime, owner)
            if view == 'refs':
                from loop_anything.runtime.task_refs import describe_references
                return {'references': describe_references([t['spec'] for t in run['tasks'].values()], arguments.get('refs'))}
            if view == 'plans':
                return {'plans': run['loop_definition'].get('plans', {})}
            if view == 'snapshot':
                return run_snapshot(self.store, run, owner)
            result = copy.deepcopy(run)
            from loop_anything.runtime.timelines import public_status
            result['status'] = public_status(run)
            for item in result.get('agent_sessions', []) + result.get('executions', []) + result.get('notifications', []):
                item.pop('token', None)
            return {'run': result}
        if name == 'read_timeline':
            from loop_anything.runtime.business_state import overview
            with self.store.connection() as db:
                db.execute('BEGIN')
                rows = db.execute('SELECT document FROM work_entries WHERE timeline_id=? ORDER BY sequence DESC LIMIT 51', (run['timeline_id'],)).fetchall()
            entries = [json.loads(row[0]) for row in reversed(rows[:50])]
            return {'entries': entries, 'entries_complete': len(rows) <= 50,
                    'business_state': overview(run['business_state'], run['loop_definition'].get('state') or run.get('timeline', {}).get('state_definition')),
                    'timeline_id': run['timeline_id'], 'timeline': run['timeline'],
                    'records': [{'id': rid, 'type': versions[-1]['type'], 'revision': versions[-1]['revision']} for rid, versions in run['records'].items() if versions],
                    'run_id': run['id'], 'read_only': owner is None, 'scope_task': owner.get('scope_task') if owner else None}
        if name == 'read_timeline_data':
            coll = arguments.get('collection', 'results')
            if coll == 'results' and 'id' in arguments and not any(k in arguments for k in ('type', 'offset', 'limit')):
                from loop_anything.runtime.business_state import read_result
                return read_result(self.store, run['timeline_id'], arguments['id'], arguments.get('revision'))
            from loop_anything.runtime.business_state import read
            return read(self.store, timeline_id=run['timeline_id'], collection=coll,
                        **{k: arguments[k] for k in ('type', 'id', 'revision', 'offset', 'limit') if k in arguments})
        if name == 'read_task':
            from loop_anything.runtime import timelines
            from loop_anything.runtime.flow_agent import decisions, route_receipts
            from loop_anything.runtime.lifecycle import definition
            from loop_anything.runtime.shared_resources import resolve as resolve_resources
            tasks = run['tasks'].get(arguments['task_id'])
            if not tasks:
                raise Invalid('Unknown business Task')
            attempt = execution(run, tasks['execution_id']) if tasks.get('execution_id') else {}
            contract_doc = timelines.attempt_contract(run, attempt) if attempt else timelines.task_contract(run, tasks)
            node = contract_doc['node'] if contract_doc is not None else node_for(run, tasks['spec']['node'])
            schemas = contract_doc['schemas'] if contract_doc is not None else run['loop_definition']['records']
            resource_key = contract_doc['loop_key'] if contract_doc is not None else run['loop_key']
            if attempt:
                values, sources, missing = copy.deepcopy(attempt['inputs']), copy.deepcopy(attempt['sources']), []
            else:
                values, sources, missing = self.runtime.resolve_inputs(run, tasks)
            impl_id, config = selected(run, tasks)
            lifecycle = definition(config) if config else None
            if contract_doc is not None:
                impl_options = ({contract_doc.get('implementation_id') or 'default': copy.deepcopy(contract_doc['implementation'])}
                                if contract_doc.get('implementation') else {})
            else:
                impl_options = options(run['implementations'].get(tasks['spec']['node']))
            execution_state = {k: attempt[k] for k in ('id', 'task_revision', 'task_spec', 'lifecycle_state', 'external_id', 'child_run_id', 'child_status', 'child_revision', 'wake_at', 'wait_deadline', 'activity_progress', 'activity_progress_at', 'last_progress_at', 'observation_error', 'check_error_count', 'last_check_error', 'retry', 'wait', 'native_session', 'worker_active') if k in attempt}
            last_transition = next((h for h in reversed(run['history']) if h['kind'] == 'transition' and h['execution'] == attempt.get('id')), None)
            if last_transition is None and attempt.get('id'):
                with self.store.connection() as db:
                    db.execute('BEGIN')
                    last_transition = self.store.last_transition(db, run['id'], attempt['id'])
            return {'flow_decisions': decisions(run, tasks['id']), 'flow_trigger': tasks.get('origin', {}).get('flow_agent'),
                    'route_receipts': route_receipts(run, tasks['id'], store=self.store),
                    'lifecycle': lifecycle, 'execution_state': execution_state, 'last_transition': last_transition, 'task': tasks, 'task_revision': tasks.get('revision'), 'inputs': values, 'sources': sources, 'missing': missing,
                    'parameter_schema': node.get('parameter_schema'),
                    'implementation_id': impl_id, 'implementation': config,
                    'implementation_options': impl_options,
                    'node_id': tasks['spec']['node'],
                    'instructions': node.get('instructions', ''), 'routes': node.get('routes', []),
                    'skills': [resolve_skill(self.store.filename, resource_key, skill) for skill in node.get('skills', [])],
                    'resources': resolve_resources(self.store, node),
                    'settings_schema': node.get('agent_settings_schema'),
                    'assertions': node.get('assertions', []),
                    'outputs': {p: schemas[s['record_type']] for p, s in node['outputs'].items()},
                    'constraints': run['settings'].get('constraints', '')}


def main():
    parser = argparse.ArgumentParser(description='Inspect Run tasks or use a platform-supplied execution identity')
    parser.add_argument('--db', required=True)
    parser.add_argument('run_id')
    parser.add_argument('--token')
    parser.add_argument('--release-stopped', action='store_true', help='Recovery only: confirm the previous Agent process has stopped')
    parser.add_argument('--tool', default='read_run')
    parser.add_argument('--arguments', default='{}')
    args = parser.parse_args()
    store = Store(args.db)
    if args.release_stopped:
        recover_owner(store, args.run_id, args.token, confirmed_stopped=True)
        result = {'released': True}
    else:
        tools = RunTools(store, args.run_id, args.token)
        if args.tool == 'list':
            if args.token is not None:
                require_owner(
                    store.get(
                        args.run_id, include_history=False, include_arrangements=False,
                        include_business_state=False, include_records=False,
                    ),
                    args.token,
                )
            result = tools.definitions()
        else:
            from loop_anything.interfaces.platform_tools import PlatformTools
            arguments = dict(json.loads(args.arguments), run_id=args.run_id)
            if args.token is not None:arguments['token'] = args.token
            result = PlatformTools(store).respond(args.tool, arguments)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
