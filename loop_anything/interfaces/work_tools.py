"""Consolidated workspace tools for Timelines, Runs, observations, monitors, sessions and waits."""
import json
from loop_anything.interfaces.agent_tasks import RunTools, object_schema
from loop_anything.interfaces.communication_tools import CHAT_CONTEXT
from loop_anything.runtime.model import Invalid, Conflict, contract, digest
from loop_anything.runtime import timelines, work

T = {'type': 'string', 'minLength': 1}
TEXT = {'type': 'string'}
O = {'type': 'object'}
B = {'type': 'boolean'}
N = {'type': 'integer', 'minimum': 0}
LABEL = {'type': 'string', 'pattern': r'\S'}
SESSION = {'session_id': T, 'session_token': T}

_TIMELINE_MANAGE_SCHEMAS = {
    'create': object_schema({'objective': TEXT, 'constraints': TEXT, 'title': TEXT,
                             'tags': {'type': 'array', 'items': LABEL}}, []),
    'update': object_schema({'timeline_id': T, 'revision': N, 'change': O, 'message': TEXT}, ['timeline_id', 'change']),
    'set_tags': object_schema({'timeline_id': T, 'tags': {'type': 'array', 'items': LABEL}}, ['timeline_id', 'tags']),
    'export': object_schema({'timeline_id': T}, ['timeline_id']),
    'import': object_schema({'document': O, 'request_id': T}, ['document', 'request_id']),
    'subscribe': object_schema({
        'timeline_id': T, 'companion_id': T,
        'route': TEXT, 'preset': {'type': 'string', 'enum': ['core', 'stop_loss']},
        'morning_digest': B, 'subscription': O,
        'owner': TEXT, 'created_by': TEXT, 'chat_context': CHAT_CONTEXT,
        'stall_minutes': {'type': 'number', 'minimum': 1, 'maximum': 1440},
        'min_valid_rate': {'type': 'number', 'minimum': 0.05, 'maximum': 1.0},
    }, []),
    'bind_chat': object_schema({
        'owner': TEXT, 'created_by': TEXT, 'chat_context': CHAT_CONTEXT,
    }, []),
}

_CONTROL_RUN_SCHEMAS = {
    'pause': object_schema({'run_id': T, 'token': TEXT, 'ref': TEXT}, []),
    'resume': object_schema({'run_id': T, 'token': TEXT, 'ref': TEXT}, []),
    'terminate': object_schema({'run_id': T, 'token': TEXT}, ['run_id']),
    'release_gate': object_schema({'run_id': T, 'token': TEXT, 'hook_firing': TEXT, 'ref': TEXT, 'parameters': O}, []),
    'adjust_gate': object_schema({'run_id': T, 'token': TEXT, 'hook_firing': TEXT, 'ref': TEXT, 'parameters': O}, ['parameters']),
    'retry_notification': object_schema({'run_id': T, 'token': TEXT, 'notification_id': T}, ['run_id', 'notification_id']),
    'change_settings': object_schema({'run_id': T, 'token': TEXT, 'revision': {'type': 'integer'}, 'change': O},
                                     ['run_id', 'revision', 'change']),
    'update_method': object_schema({'run_id': T, 'token': T, 'key': T, 'follow': B, 'observations': O,
                                    'inherit': {'type': 'array', 'items': T}}, ['run_id', 'token']),
    'resolve_continuation': object_schema({'run_id': T, 'task_id': T,
                                           'operation': {'enum': ['retry_monitor', 'retry', 'cancel']},
                                           'reason': T, 'confirmed_stopped': B},
                                          ['run_id', 'task_id', 'operation', 'reason']),
    'submit_request': object_schema({
        'request_id': T, 'run_id': T,
        'operation': {'enum': ['command', 'update_run', 'delete_run', 'edit_tasks', 'follow_loop_updates', 'refresh_observation', 'set_task_rounds']},
        'arguments': O, 'message': TEXT,
    }, ['request_id', 'run_id', 'operation', 'arguments']),
    'read_request': object_schema({'request_id': T}, ['request_id']),
    'register_session': object_schema({
        'run_id': T, 'token': TEXT, 'execution_id': TEXT,
        'provider': {'type': 'string', 'enum': ['codex', 'claude', 'custom']},
        'session_id': TEXT, 'cwd': TEXT,
    }, ['run_id', 'execution_id', 'provider', 'session_id']),
}

_OBSERVATION_SCHEMAS = {
    'read': object_schema({'timeline_id': T}, ['timeline_id']),
    'refresh': object_schema({'run_id': T, 'token': T, 'name': T}, ['run_id', 'token', 'name']),
}

_MONITOR_MANAGE_SCHEMAS = {
    'register': object_schema({'script_id': T, 'revision': N, 'script': O}, ['script_id', 'script']),
    'start': object_schema({'request_id': T, 'script_id': T, 'script': O, 'parameters': O, 'run_id': T,
                            'interval': {'type': 'number', 'exclusiveMinimum': 0}, 'show_on_dashboard': B},
                           ['request_id', 'interval']),
    'stop': object_schema({'monitor_id': T}, ['monitor_id']),
    'restart': object_schema({'monitor_id': T, 'confirmed_stopped': B}, ['monitor_id']),
    'set_visibility': object_schema({'monitor_id': T, 'show_on_dashboard': B}, ['monitor_id', 'show_on_dashboard']),
    'watch_dir': object_schema({
        'path': T, 'title': TEXT, 'owner': TEXT, 'created_by': TEXT,
        'chat_context': CHAT_CONTEXT,
        'stall_minutes': {'type': 'number', 'minimum': 1, 'maximum': 1440},
        'min_valid_rate': {'type': 'number', 'minimum': 0.05, 'maximum': 1.0},
        'debounce_seconds': {'type': 'number', 'minimum': 0, 'maximum': 3600},
        'interval': {'type': 'number', 'minimum': 5, 'maximum': 3600},
        'subscription': O, 'preview_only': B,
        'probe_command': {'type': ['array', 'null'], 'items': T},
        'tags': {'type': 'array', 'items': LABEL},
    }, ['path']),
    'subscribe_dir': object_schema({
        'companion_id': T, 'timeline_id': T, 'ref': T,
        'title': TEXT, 'owner': TEXT, 'created_by': TEXT,
        'chat_context': CHAT_CONTEXT,
        'route': TEXT, 'preset': {'type': 'string', 'enum': ['core', 'stop_loss']},
        'morning_digest': B, 'subscription': O,
        'probe_command': {'type': ['array', 'null'], 'items': T},
        'stall_minutes': {'type': 'number', 'minimum': 1, 'maximum': 1440},
        'min_valid_rate': {'type': 'number', 'minimum': 0.05, 'maximum': 1.0},
        'debounce_seconds': {'type': 'number', 'minimum': 0, 'maximum': 3600},
        'interval': {'type': 'number', 'minimum': 5, 'maximum': 3600},
    }, []),
    'reroot_dir': object_schema({
        'companion_id': T, 'timeline_id': T, 'new_path': TEXT, 'path': TEXT,
    }, []),
    'incident_action': object_schema({
        'companion_id': T, 'timeline_id': T, 'ref': T,
        'operation': {'type': 'string', 'enum': ['inspect_logs', 'snooze', 'dormant', 'wake', 'set_threshold', 'pause']},
        'op': {'type': 'string', 'enum': ['inspect_logs', 'snooze', 'dormant', 'wake', 'set_threshold', 'pause']},
        'incident_id': TEXT,
        'snooze_hours': {'type': 'number', 'minimum': 0.05, 'maximum': 720},
        'hours': {'type': 'number', 'minimum': 0.05, 'maximum': 720},
        'stall_minutes': {'type': 'number', 'minimum': 1, 'maximum': 1440},
        'min_valid_rate': {'type': 'number', 'minimum': 0.05, 'maximum': 1.0},
    }, []),
    'sync_dir': object_schema({'companion_id': T}, ['companion_id']),
    'analyze_dir': object_schema({
        'companion_id': T, 'force': B,
        'semantic_summary': TEXT, 'bottleneck_diagnosis': TEXT,
        'next_action': TEXT, 'lane_notes': O,
    }, ['companion_id']),
    'unwatch_dir': object_schema({'companion_id': T}, ['companion_id']),
    'draft_loop': object_schema({
        'companion_id': T, 'timeline_id': T,
        'loop_name': TEXT,
        'command': {'type': 'array', 'items': T},
        'agent_command': {'type': 'array', 'items': T},
        'node_skill': TEXT,
    }, []),
}

_WORK_SESSION_SCHEMAS = {
    'register': object_schema({'native_session': O, 'implementation': O, 'process_id': {'type': 'integer', 'minimum': 2}},
                              ['native_session', 'implementation', 'process_id']),
    'read': object_schema(SESSION, list(SESSION)),
    'resume': object_schema(dict(SESSION, confirmed_stopped={'const': True}), [*SESSION, 'confirmed_stopped']),
}

_WAIT_MANAGE_SCHEMAS = {
    'read': object_schema({'wait_id': T}, ['wait_id']),
    'cancel': object_schema(dict(SESSION, wait_id=T), [*SESSION, 'wait_id']),
    'acknowledge': object_schema(dict(SESSION, wait_id=T), [*SESSION, 'wait_id']),
}

_GOAL_MEMBER_SCHEMA = object_schema({'name': T, 'route': TEXT}, ['name'])
_GOAL_RECORD_REF_SCHEMA = object_schema({'timeline_id': T, 'id': T, 'revision': {'type': 'integer', 'minimum': 1}},
                                        ['timeline_id', 'id', 'revision'])
_GOAL_CHANGE_SCHEMA = object_schema({
    'title': T, 'objective': TEXT, 'constraints': TEXT, 'group_route': TEXT,
    'timeline_ids': {'type': 'array', 'items': T},
    'members': {'type': 'array', 'items': _GOAL_MEMBER_SCHEMA},
}, [])
_GOAL_SAVE_CREATE_SCHEMA = object_schema({
    'key': T, 'title': T, 'objective': TEXT, 'constraints': TEXT,
    'parent_goal_id': {'type': ['string', 'null']}, 'group_route': TEXT,
    'timeline_ids': {'type': 'array', 'items': T},
    'members': {'type': 'array', 'items': _GOAL_MEMBER_SCHEMA},
}, ['key', 'title'])
_GOAL_SAVE_UPDATE_SCHEMA = object_schema({
    'goal_id': T, 'revision': {'type': 'integer', 'minimum': 1}, 'change': _GOAL_CHANGE_SCHEMA,
}, ['goal_id', 'revision', 'change'])
_GOAL_NEED_OP_SCHEMAS = {
    'open': object_schema({
        'goal_id': T, 'key': T, 'requester': T, 'text': T,
        'target': {'type': ['object', 'null']},
        'consumer_timeline_id': {'type': ['string', 'null']},
        'result_id': {'type': ['string', 'null']},
    }, ['goal_id', 'key', 'requester', 'text']),
    'close': object_schema({
        'need_id': T, 'resolution': TEXT,
        'result_id': {'type': ['string', 'null']},
        'status': {'type': 'string', 'enum': ['resolved', 'withdrawn']},
    }, ['need_id']),
    'retry_notice': object_schema({'notice_id': T, 'goal_id': T}, ['notice_id']),
}
_GOALS_SCHEMAS = {
    'list': object_schema({'include_needs': B}, []),
    'read': object_schema({'goal_id': T}, ['goal_id']),
    'save_create': _GOAL_SAVE_CREATE_SCHEMA,
    'save_update': _GOAL_SAVE_UPDATE_SCHEMA,
    'publish': object_schema({
        'goal_id': T, 'key': T, 'title': T, 'author': T, 'summary': T,
        'kind': {'type': 'string', 'enum': ['result', 'progress', 'decision']},
        'timeline_id': {'type': ['string', 'null']},
        'record': {'type': ['object', 'null']},
        'artifact': {'type': ['string', 'object', 'null']},
        'source_result_ids': {'type': 'array', 'items': T},
    }, ['goal_id', 'key', 'title', 'author', 'summary']),
    'need_open': _GOAL_NEED_OP_SCHEMAS['open'],
    'need_close': _GOAL_NEED_OP_SCHEMAS['close'],
    'need_retry': _GOAL_NEED_OP_SCHEMAS['retry_notice'],
}


def _merge_props(action_prop, schemas):
    props = {'action': action_prop}
    for schema in schemas.values():
        props.update(schema['properties'])
    return props


def definitions():
    control_props = _merge_props(
        {'type': 'string', 'enum': list(_CONTROL_RUN_SCHEMAS),
         'description': 'pause/resume/terminate/release_gate/retry_notification control Run lifecycle; change_settings patches settings; update_method hot-applies Loop versions/observations; resolve_continuation handles tasks after continuation; submit_request/read_request apply/read synchronous external Run requests; register_session binds this execution’s native CLI session.'},
        _CONTROL_RUN_SCHEMAS,
    )
    control_props['operation'] = {
        'type': 'string',
        'enum': ['retry_monitor', 'retry', 'cancel', 'command', 'update_run', 'delete_run', 'edit_tasks', 'follow_loop_updates', 'refresh_observation', 'set_task_rounds'],
        'description': 'Sub-operation for resolve_continuation (retry_monitor|retry|cancel) or submit_request (command|update_run|delete_run|edit_tasks|follow_loop_updates|refresh_observation|set_task_rounds).',
    }
    control_props['token'] = TEXT

    entries = [
        ('list_timelines',
         'List or search Timelines by recent progress, tags, Loop, query or Run status. Default view=list returns paginated Timelines (limit 1..100) with Loop group counts and tag counts. view=search (or passing status) returns compact historical context (limit 1..30: objective, constraints, metric highs/lows and recent decisions) for prior-work recall.',
         {'view': {'enum': ['list', 'search']}, 'loop_id': T, 'unbound': B, 'tag': T, 'query': TEXT,
          'status': {'enum': ['running', 'paused', 'completed', 'terminated', 'continued']},
          'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'offset': N},
         [], True),
        ('compare_timelines',
         'Compare multiple Timelines side by side by explicit timeline_ids/run_ids or by tag/loop_id. Returns auto-extracted numeric metric trajectories (from observations and business state), best/latest scores, decisions, state highlights and artifact references.',
         {'timeline_ids': {'type': 'array', 'items': T}, 'run_ids': {'type': 'array', 'items': T},
          'tag': T, 'loop_id': T, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 12}},
         [], True),
        ('read_timeline',
         'Read shared business progress, objective, constraints, business state overview, saved results and entries. Supply timeline_id (with optional after/newest_first/limit paging) OR run_id (with optional token for run-scoped read_only/scope_task metadata). Execution state belongs to read_run(view=snapshot).',
         {'timeline_id': T, 'run_id': T, 'token': TEXT, 'after': N, 'newest_first': B,
          'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}},
         [], True),
        ('read_timeline_data',
         'Read Loop-defined business state or committed result records. Supply timeline_id OR run_id (optional token). collection=state pages/reads business state records (by type/id/revision); collection=results (default with run_id) reads a single exact result by id (+ optional revision) or pages formal results in commit order.',
         {'collection': {'enum': ['state', 'results']}, 'timeline_id': T, 'run_id': T, 'token': TEXT,
          'type': {**T, 'description': 'Business state or result record type.'},
          'id': {**T, 'description': 'State record ID or committed output record ID.'},
          'revision': {'type': 'integer', 'minimum': 1, 'description': 'Specific record revision; omit for latest/current.'},
          'offset': N, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}},
         [], True),
        ('manage_timeline',
         'Create, update objective/constraints, replace tags, export/import a Timeline, subscribe a topic to Feishu/notification presets (action=subscribe), or bind the current Feishu chat session as owner default outlet and backfill open P0 alerts (action=bind_chat). action=update returns a check notice: inspect the Timeline and running tasks and report to the user without pausing or rescheduling.',
         _merge_props({'type': 'string', 'enum': list(_TIMELINE_MANAGE_SCHEMAS),
                       'description': 'create, update, set_tags, export, import, subscribe, or bind_chat.'},
                      _TIMELINE_MANAGE_SCHEMAS),
         ['action'], False),
        ('append_timeline',
         'Append a note, progress or decision. Stable key deduplicates. References identify evidence. For a Loop review supply review={loop_id,run_count} and the standalone ReadableDocs HTML as review_html. The HTML is served separately from the Timeline text.',
         {'timeline_id': T, 'key': T, 'text': TEXT, 'kind': {'enum': ['note', 'progress', 'decision']},
          'refs': {'type': 'array', 'items': O},
          'review': object_schema({'loop_id': T, 'run_count': N}, ['loop_id']), 'review_html': T},
         ['timeline_id', 'key', 'text'], False),
        ('read_run',
         'Read Run execution state, actionable work, references, execution attempts or multi-Run facts. view=snapshot (default) returns task statuses, counts, settings and handbook; full returns complete Run + history; plans returns batch templates; next returns actionable tasks/issues and waiting reasons; refs resolves authored Task refs; attempt reads one execution_id; facts queries aggregated/filtered facts across run_ids.',
         {'view': {'enum': ['snapshot', 'full', 'plans', 'next', 'refs', 'attempt', 'facts']},
          'run_id': T, 'token': TEXT, 'refs': {'type': 'array', 'items': TEXT},
          'execution_id': T, 'run_ids': {'type': 'array', 'items': T},
          'source': {'enum': ['runs', 'tasks', 'attempts', 'history', 'diagnostics', 'notifications', 'observations']},
          'filters': O, 'group_by': {'type': 'array', 'items': T}, 'order_by': T, 'descending': B,
          'offset': N, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}},
         [], True),
        ('control_run',
         'Control a Run: pause/resume/terminate/release_gate/retry_notification, change_settings, update_method (hot-apply Loop version/observations), resolve_continuation, submit_request/read_request (synchronous external Run controls), or register_session (bind native CLI session).',
         control_props, ['action'], False),
        ('observations',
         'Read saved observation views and arrangements for a Timeline (action=read), or trigger an immediate view refresh on a Run without sending notifications (action=refresh).',
         _merge_props({'type': 'string', 'enum': ['read', 'refresh']}, _OBSERVATION_SCHEMAS),
         ['action'], False),
        ('manage_monitor',
         'Register reusable monitor scripts, start/stop/restart monitor instances, change web dashboard visibility (show_on_dashboard), watch/subscribe/reroot/sync/analyze/unwatch external read-only NAS/local experiment directories (preferring standardized topic_status.json or probe_command), handle Feishu incident actions, or generate an editable L1 Loop draft from a watched directory (action=watch_dir|subscribe_dir|reroot_dir|incident_action|sync_dir|analyze_dir|unwatch_dir|draft_loop).',
         _merge_props({'type': 'string', 'enum': list(_MONITOR_MANAGE_SCHEMAS),
                       'description': 'register, start, stop, restart, set_visibility, watch_dir, subscribe_dir, reroot_dir, incident_action, sync_dir, analyze_dir, unwatch_dir, or draft_loop.'},
                      _MONITOR_MANAGE_SCHEMAS),
         ['action'], False),
        ('read_monitor',
         'Read one monitor’s latest status or historical samples (view=latest|history with monitor_id), list monitor instances (view=list, optional run_id), list registered monitor scripts (view=scripts), or query external watched experiment directories, health, newly completed tasks, data volumes, deliverable paths, and sanitized file-content evidence (view=companions, optional companion_id, query, status, refresh, include_evidence).',
         {'view': {'enum': ['latest', 'history', 'list', 'scripts', 'companions']}, 'monitor_id': T, 'run_id': T,
          'companion_id': T, 'query': TEXT,
          'status': {'enum': ['completed', 'latest', 'running', 'attention', 'failed', 'stalled', 'incomplete', 'waiting_primary', 'prepared', 'configured', 'pending']},
          'refresh': B, 'include_evidence': B,
          'metric': T, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 240}},
         [], True),
        ('work_session',
         'Register the current server Agent session and PID (action=register), inspect session and ready waits (action=read), or explicitly retry a failed/unknown wake after confirming the previous process stopped (action=resume).',
         _merge_props({'type': 'string', 'enum': list(_WORK_SESSION_SCHEMAS)}, _WORK_SESSION_SCHEMAS),
         ['action'], False),
        ('wait_for',
         'Persist a wait for named Run/Task/monitor/schedule sources and a deterministic condition. source={kind:run|task|monitor|schedule,id,task_id?,max_age?}; condition reads sources by alias using path/op/args. For a managed plan, use message to describe the trigger and next action. Keeps this exact session. Finish active Run turns and exit the Agent process so it can be resumed. Does not create a Loop.',
         dict(SESSION, timeline_id=T, key=T, sources=O, condition=O, message=TEXT),
         [*SESSION, 'timeline_id', 'key', 'sources', 'condition'], False),
        ('manage_wait',
         'Inspect wait state/evidence/error (action=read), cancel a wait without cancelling observed Runs or monitors (action=cancel), or acknowledge a handled ready wait (action=acknowledge).',
         _merge_props({'type': 'string', 'enum': list(_WAIT_MANAGE_SCHEMAS)}, _WAIT_MANAGE_SCHEMAS),
         ['action'], False),
        ('goals',
         'Collaborative goals, subgoals, progress/result contributions, composite release candidates and blocking needs. action=list lists goals (with derived subgoal counts; optional include_needs=true); action=read reads one goal tree with subgoals, linked Timelines/outputs, results, needs and notices; action=save creates (key, title, optional objective/constraints/parent_goal_id/group_route/timeline_ids/members) or updates (goal_id, revision, change); action=publish records a result or progress update (optional record/artifact/source_result_ids); action=need manages blocking requests (op=open|close|retry_notice).',
         {**_merge_props({'type': 'string', 'enum': ['list', 'read', 'save', 'publish', 'need'],
                          'description': 'list, read, save (create or update), publish (result/progress/composite), or need (op=open|close|retry_notice).'},
                         _GOALS_SCHEMAS),
          'op': {'type': 'string', 'enum': ['open', 'close', 'retry_notice'],
                 'description': 'Operation for action=need (default open).'}},
         ['action'], False),
    ]
    return [dict(name=n, description=d, inputSchema=object_schema(p, r), annotations={'readOnlyHint': ro})
            for n, d, p, r, ro in entries]


def _resolve_run_id_from_ref(store, run_id='', ref=''):
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    clean_ref = str(ref or '').strip().strip('[]')
    if clean_ref.startswith('ref:'):
        clean_ref = clean_ref[4:].strip()
    if clean_ref.startswith('r-'):
        short_hex = clean_ref[2:].split('/', 1)[0].strip()
        if short_hex:
            with store.connection() as db:
                rows = db.execute("SELECT id FROM runs WHERE id LIKE ? ORDER BY rowid DESC", (f'run-{short_hex}%',)).fetchall()
                if not rows:
                    rows = db.execute("SELECT id FROM runs WHERE id LIKE ? ORDER BY rowid DESC", (f'%{short_hex}%',)).fetchall()
            if rows:
                return rows[0][0]
    raise Invalid('Supply run_id (or a valid [ref:r-xxxxxx] reference)')


def call(store, name, a):
    if name == 'list_timelines':
        view = a.get('view') or ('search' if 'status' in a else 'list')
        if view == 'search':
            if 'unbound' in a or 'offset' in a:
                raise Invalid('unbound and offset are only supported with view=list')
            from loop_anything.runtime import timeline_compare
            return timeline_compare.search_timelines(store, **{k: a[k] for k in ('query', 'tag', 'loop_id', 'status', 'limit') if k in a})
        if 'status' in a:
            raise Invalid('status filter requires view=search')
        return timelines.list_timelines(store, **{k: a[k] for k in ('loop_id', 'unbound', 'tag', 'query', 'limit', 'offset') if k in a})
    if name == 'compare_timelines':
        from loop_anything.runtime import timeline_compare
        return timeline_compare.compare_timelines(store, **a)
    if name == 'read_timeline':
        if bool(a.get('timeline_id')) == bool(a.get('run_id')):
            raise Invalid('Supply exactly one of timeline_id or run_id')
        if a.get('run_id'):
            if any(k in a for k in ('after', 'newest_first', 'limit')):
                raise Invalid('after, newest_first and limit require timeline_id')
            return RunTools(store, a['run_id'], a.get('token')).call('read_timeline', {})
        if 'token' in a:
            raise Invalid('token is only used with run_id')
        return timelines.read(store, a['timeline_id'], a.get('after', 0), a.get('limit', 100), a.get('newest_first', False))
    if name == 'read_timeline_data':
        if bool(a.get('timeline_id')) == bool(a.get('run_id')):
            raise Invalid('Supply exactly one of timeline_id or run_id')
        if a.get('run_id'):
            return RunTools(store, a['run_id'], a.get('token')).call(
                'read_timeline_data',
                {k: a[k] for k in ('collection', 'type', 'id', 'revision', 'offset', 'limit') if k in a},
            )
        if 'token' in a:
            raise Invalid('token is only used with run_id')
        coll = a.get('collection')
        if coll not in ('state', 'results'):
            raise Invalid('Supply collection=state or results')
        from loop_anything.runtime.business_state import read, read_result
        if coll == 'results' and 'id' in a and not any(k in a for k in ('type', 'offset', 'limit')):
            if 'revision' in a and a['revision'] < 1:
                raise Invalid('revision must be a positive integer')
            return read_result(store, a['timeline_id'], a['id'], a.get('revision'))
        return read(store, timeline_id=a['timeline_id'], collection=coll,
                    **{k: a[k] for k in ('type', 'id', 'revision', 'offset', 'limit') if k in a})
    if name == 'manage_timeline':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _TIMELINE_MANAGE_SCHEMAS[action], 'arguments')
        if action == 'bind_chat':
            from loop_anything.runtime import companion_watch
            return companion_watch.bind_owner_chat(store, sub)
        if action == 'subscribe':
            target_id = sub.get('timeline_id') or sub.get('companion_id')
            if not target_id:
                raise Invalid('subscribe requires timeline_id or companion_id')
            from loop_anything.runtime import companion_watch
            return companion_watch.subscribe_unified_topic(store, target_id, sub)
        if action in ('export', 'import'):
            from loop_anything.runtime import timeline_transfer
            return getattr(timeline_transfer, action + '_timeline')(store, **sub)
        with work.transaction(store) as db:
            if action == 'create':
                return {'timeline': timelines.create(db, **sub)}
            if action == 'set_tags':
                return timelines.set_tags(db, sub['timeline_id'], sub['tags'])
            return timelines.update(db, sub['timeline_id'], sub.get('revision'), sub['change'], sub.get('message', ''))
    if name == 'append_timeline':
        with work.transaction(store) as db:
            entry = timelines.append(db, a['timeline_id'], a['key'], a['text'], a.get('kind', 'note'),
                                     a.get('refs'), actor='agent', review=a.get('review'))
            result = {'entry': entry}
            if 'review_html' in a:
                from loop_anything.runtime.web_assignments import save_report_html
                result['report_url'] = save_report_html(db, entry, a['review_html'])
            return result
    if name == 'read_run':
        view = a.get('view', 'snapshot')
        if view == 'facts':
            extra = set(a) - {'view', 'run_id', 'run_ids', 'source', 'filters', 'group_by', 'order_by', 'descending', 'offset', 'limit'}
            if extra:
                raise Invalid('Unexpected fields for view=facts: ' + ', '.join(sorted(extra)))
            if 'run_ids' in a and 'run_id' in a:
                raise Invalid('Supply either run_ids or run_id, not both')
            if 'source' not in a or ('run_ids' not in a and 'run_id' not in a):
                raise Invalid('view=facts requires run_ids (or run_id) and source')
            run_ids = a['run_ids'] if 'run_ids' in a else [a['run_id']]
            from loop_anything.runtime.run_facts import query
            return query(store, run_ids=run_ids, source=a['source'],
                         **{k: a[k] for k in ('filters', 'group_by', 'order_by', 'descending', 'offset', 'limit') if k in a})
        if view == 'attempt':
            extra = set(a) - {'view', 'run_id', 'execution_id'}
            if extra:
                raise Invalid('Unexpected fields for view=attempt: ' + ', '.join(sorted(extra)))
            if 'run_id' not in a or 'execution_id' not in a:
                raise Invalid('view=attempt requires run_id and execution_id')
            from loop_anything.runtime.run_facts import read_attempt
            return read_attempt(store, a['run_id'], a['execution_id'])
        extra = set(a) - {'view', 'run_id', 'token', 'refs'}
        if extra:
            raise Invalid(f'Unexpected fields for view={view}: ' + ', '.join(sorted(extra)))
        if 'run_id' not in a:
            raise Invalid(f'view={view} requires run_id')
        return RunTools(store, a['run_id'], a.get('token')).call(
            'read_run', {'view': view, **({'refs': a['refs']} if 'refs' in a else {})})
    if name == 'control_run':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _CONTROL_RUN_SCHEMAS[action], 'arguments')
        if action in ('submit_request', 'read_request'):
            from loop_anything.interfaces.run_controls import call as control_call
            return control_call(store, 'submit_run_request' if action == 'submit_request' else 'read_run_request', sub)
        if action == 'update_method':
            from loop_anything.runtime import run_methods
            with work.transaction(store) as db, store.edit(sub['run_id'], _db=db) as run:
                return run_methods.configure(store, db, run, sub)
        if action == 'resolve_continuation':
            from loop_anything.interfaces.agent_tasks import change_task_in_run
            from loop_anything.runtime.task_scope import process_active
            with work.transaction(store) as db, store.edit(sub['run_id'], _db=db) as run:
                if run['status'] in ('completed', 'terminated'):
                    raise Conflict('Run ended')
                task = run['tasks'].get(sub['task_id'], {})
                ref = task.get('continuation_source')
                if not ref:
                    raise Invalid('Task is not awaiting an original execution')
                with store.edit(ref['run_id'], _db=db) as source:
                    old = source['tasks'][ref['task_id']]
                    attempt = next((e for e in source['executions'] if e['id'] == old.get('execution_id')), {})
                    if sub['operation'] == 'retry_monitor':
                        if not attempt.get('observation_error'):
                            raise Invalid('Original observer has no retryable check error')
                        change_task_in_run(source, {'task_id': old['id'], 'operation': 'retry', 'reason': sub['reason']})
                    elif sub['operation'] == 'cancel':
                        task['status'] = 'cancelled'
                        task.pop('continuation_source')
                    else:
                        if not sub.get('confirmed_stopped') or process_active(attempt):
                            raise Conflict('Confirm original job stopped before retrying')
                        if old['status'] not in ('fault', 'stale', 'cancelled', 'waiting_user'):
                            raise Conflict('Original execution is not in a retryable state')
                        task.pop('continuation_source')
                        task['status'] = 'fault'
                        change_task_in_run(run, {'task_id': task['id'], 'operation': 'retry', 'reason': sub['reason']})
                store.log(run, 'agent_action_change', sub['reason'],
                          detail={'task_id': task['id'], 'operation': sub['operation'], 'source': ref})
                return {'task': task}
        if action in ('release_gate', 'adjust_gate') or (action in ('pause', 'resume') and (sub.get('ref') or not sub.get('token'))):
            run_id = _resolve_run_id_from_ref(store, sub.get('run_id', ''), sub.get('ref', ''))
            token = sub.get('token') or None
            if action in ('pause', 'resume') and not token and not sub.get('ref'):
                raise Invalid('Use control_run(action=submit_request); runtime writes require the supplied execution identity')
            with store.edit(run_id) as run:
                RunTools(store, run_id, token).runtime.command_in_run(
                    run,
                    action,
                    hook_firing=sub.get('hook_firing') or sub.get('ref') or None,
                    operator_token=token,
                    parameters=sub.get('parameters'),
                )
                return {'run_id': run_id, 'status': run['status'], 'applied': True}
        if not sub.get('token'):
            raise Invalid('Use control_run(action=submit_request); runtime writes require the supplied execution identity')
        run_id = _resolve_run_id_from_ref(store, sub.pop('run_id', ''), sub.pop('ref', ''))
        token = sub.pop('token')
        return RunTools(store, run_id, token).call('control_run', {'action': action, **sub})
    if name == 'observations':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _OBSERVATION_SCHEMAS[action], 'arguments')
        if action == 'read':
            from loop_anything.runtime.observations import overview
            with store.connection() as db:
                db.execute('BEGIN')
                timelines.get(db, sub['timeline_id'])
                return overview(db, sub['timeline_id'])
        from loop_anything.runtime import observations as obs_runtime
        from loop_anything.interfaces.agent_tasks import guard_write
        with work.transaction(store) as db, store.edit(sub['run_id'], _db=db) as run:
            guard_write(run, sub['token'])
            return obs_runtime.refresh(db, run, sub['name'])
    if name == 'manage_monitor':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _MONITOR_MANAGE_SCHEMAS[action], 'arguments')
        if action in ('watch_dir', 'subscribe_dir', 'reroot_dir', 'incident_action', 'sync_dir', 'analyze_dir', 'unwatch_dir', 'draft_loop'):
            from loop_anything.runtime import companion_watch
            if action == 'draft_loop':
                target_id = sub.get('companion_id') or sub.get('timeline_id')
                if not target_id:
                    raise Invalid('draft_loop requires companion_id or timeline_id')
                return companion_watch.build_l1_loop_draft(
                    store,
                    target_id,
                    loop_name=sub.get('loop_name'),
                    command=sub.get('command'),
                    agent_command=sub.get('agent_command'),
                    node_skill=sub.get('node_skill'),
                )
            if action == 'watch_dir':
                return companion_watch.register_watch(store, sub)
            if action == 'subscribe_dir':
                target_id = sub.get('companion_id') or sub.get('timeline_id')
                if not target_id and sub.get('ref'):
                    with store.connection() as db:
                        target_id = companion_watch._resolve_companion_by_id_or_ref(db, ref=sub['ref'])['id']
                if not target_id:
                    raise Invalid('subscribe_dir requires companion_id, timeline_id, or ref')
                return companion_watch.subscribe_unified_topic(store, target_id, sub)
            if action == 'reroot_dir':
                target_id = sub.get('companion_id') or sub.get('timeline_id')
                if not target_id:
                    raise Invalid('reroot_dir requires companion_id or timeline_id')
                return companion_watch.reroot_watch(store, target_id, new_path=sub.get('new_path') or sub.get('path') or '')
            if action == 'incident_action':
                if not (sub.get('operation') or sub.get('op')):
                    raise Invalid('incident_action requires operation (or op)')
                return companion_watch.companion_incident_action(store, sub)
            if action == 'sync_dir':
                return companion_watch.sync_watch(store, sub['companion_id'])
            if action == 'analyze_dir':
                cid = sub.pop('companion_id')
                return companion_watch.analyze_watch_with_agent(store, cid, sub)
            return companion_watch.delete_watch(store, sub['companion_id'])
        if action == 'register':
            return {'script': work.register_monitor(store, sub)}
        if action == 'start':
            return {'monitor': work.start_monitor(store, sub)}
        with work.transaction(store) as db:
            value = work.get(db, 'monitor', sub['monitor_id'])
            if action == 'set_visibility':
                value['show_on_dashboard'] = sub['show_on_dashboard']
            elif action == 'stop':
                value['status'] = 'stopped'
            else:
                value.update(status='running', call_id=None, next_at=0, error=None)
            work.put(db, 'monitor', value)
            return {'monitor': value}
    if name == 'read_monitor':
        view = a.get('view') or ('companions' if any(k in a for k in ('companion_id', 'query', 'status', 'refresh', 'include_evidence')) else ('latest' if 'monitor_id' in a else 'list'))
        if view == 'companions':
            extra = set(a) - {'view', 'companion_id', 'query', 'status', 'limit', 'refresh', 'include_evidence'}
            if extra:
                raise Invalid('Unexpected fields for view=companions: ' + ', '.join(sorted(extra)))
            from loop_anything.runtime import companion_watch
            return companion_watch.query_companions(
                store,
                companion_id=a.get('companion_id'),
                query=a.get('query', ''),
                status=a.get('status', ''),
                limit=a.get('limit', 60),
                refresh=a.get('refresh', True),
                include_evidence=bool(a.get('include_evidence', False)),
            )
        companion_only = {'companion_id', 'query', 'status', 'refresh', 'include_evidence'} & set(a)
        if companion_only:
            raise Invalid('Use view=companions with ' + ', '.join(sorted(companion_only)))
        if view == 'history':
            if 'run_id' in a:
                raise Invalid('run_id is only used with view=list')
            if 'monitor_id' not in a:
                raise Invalid('view=history requires monitor_id')
            from loop_anything.runtime import monitoring
            return monitoring.history(store, a['monitor_id'], limit=a.get('limit', 120), metric=a.get('metric'))
        with work.transaction(store) as db:
            if view == 'scripts':
                extra = set(a) - {'view'}
                if extra:
                    raise Invalid('Unexpected fields for view=scripts: ' + ', '.join(sorted(extra)))
                return {'scripts': work.rows(db, 'monitor_script')}
            if view == 'list':
                extra = set(a) - {'view', 'run_id'}
                if extra:
                    raise Invalid('Unexpected fields for view=list: ' + ', '.join(sorted(extra)))
                return {'monitors': [v for v in work.rows(db, 'monitor') if not a.get('run_id') or v.get('run_id') == a['run_id']]}
            if 'run_id' in a:
                raise Invalid('run_id is only used with view=list')
            if 'monitor_id' not in a:
                raise Invalid('view=latest requires monitor_id')
            if 'limit' in a or 'metric' in a:
                raise Invalid('Use view=history with limit or metric')
            return {'monitor': work.get(db, 'monitor', a['monitor_id'])}
    if name == 'work_session':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _WORK_SESSION_SCHEMAS[action], 'arguments')
        if action == 'register':
            return work.register_session(store, sub)
        with work.transaction(store) as db:
            session = work.session_auth(db, sub['session_id'], sub['session_token'])
            if action == 'read':
                return {'session': work.public_session(session),
                        'waits': [v for v in work.rows(db, 'wait') if v['session_id'] == session['id']]}
            work.retry_session(session, sub['confirmed_stopped'])
            work.put(db, 'session', session)
            return {'session': work.public_session(session)}
    if name == 'wait_for':
        result = work.register_wait(store, a)
        return {'wait': work.poll_wait(store, result['id']),
                'next': 'Finish current Run turns and exit; platform will resume the recorded session.'}
    if name == 'manage_wait':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _WAIT_MANAGE_SCHEMAS[action], 'arguments')
        with work.transaction(store) as db:
            if action == 'read':
                return {'wait': work.get(db, 'wait', sub['wait_id'])}
            session = work.session_auth(db, sub['session_id'], sub['session_token'])
            value = work.get(db, 'wait', sub['wait_id'])
            if value['session_id'] != session['id']:
                raise Conflict('Wait belongs to another session')
            if action == 'acknowledge' and value['state'] not in ('ready', 'handled'):
                raise Conflict('Wait is not ready')
            value.pop('retained_sources', None)
            value['state'] = 'cancelled' if action == 'cancel' else 'handled'
            work.put(db, 'wait', value)
            return {'wait': value}
    if name == 'goals':
        from loop_anything.runtime import work_goals
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        if action == 'list':
            contract(sub, _GOALS_SCHEMAS['list'], 'arguments')
            return work_goals.goal_list(store, include_needs=sub.get('include_needs', False))
        if action == 'read':
            contract(sub, _GOALS_SCHEMAS['read'], 'arguments')
            return work_goals.read_goal(store, sub['goal_id'])
        if action == 'save':
            if 'goal_id' in sub:
                contract(sub, _GOAL_SAVE_UPDATE_SCHEMA, 'arguments')
                return work_goals.save_goal(store, sub, False)
            contract(sub, _GOAL_SAVE_CREATE_SCHEMA, 'arguments')
            cleaned = {k: v for k, v in sub.items() if not (k == 'parent_goal_id' and not v)}
            return work_goals.save_goal(store, cleaned, True)
        if action == 'publish':
            contract(sub, _GOALS_SCHEMAS['publish'], 'arguments')
            cleaned = {k: v for k, v in sub.items()
                       if not (k in ('timeline_id', 'record', 'artifact') and (v is None or v == ''))}
            if 'record' in cleaned:
                contract(cleaned['record'], _GOAL_RECORD_REF_SCHEMA, 'record')
            return work_goals.publish(store, cleaned)
        if action == 'need':
            op = sub.pop('op', 'open')
            if op not in _GOAL_NEED_OP_SCHEMAS:
                raise Invalid('Unknown goals need op')
            contract(sub, _GOAL_NEED_OP_SCHEMAS[op], 'arguments')
            if op == 'open':
                cleaned = {k: v for k, v in sub.items()
                           if not (k in ('target', 'consumer_timeline_id', 'result_id') and (v is None or v == ''))}
                if 'target' in cleaned:
                    contract(cleaned['target'], _GOAL_RECORD_REF_SCHEMA, 'target')
                return work_goals.open_need(store, cleaned)
            if op == 'close':
                cleaned = {k: v for k, v in sub.items() if not (k == 'result_id' and (v is None or v == ''))}
                return work_goals.close_need(store, cleaned)
            return work_goals.retry_notice(store, sub['notice_id'], sub.get('goal_id'))
        raise Invalid('Unknown goals action')
    raise Invalid('Unknown work tool')
