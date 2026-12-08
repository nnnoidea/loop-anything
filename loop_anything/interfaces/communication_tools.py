"""Consolidated collaboration and communication tools for local named Agents and team groups."""
from loop_anything.interfaces.agent_tasks import object_schema
from loop_anything.runtime.communication import service, clean, request_summary
from loop_anything.runtime.model import Invalid, contract

T, O, B = {'type': 'string'}, {'type': 'object'}, {'type': 'boolean'}

CHAT_CONTEXT = object_schema({
    'platform': {'type': 'string', 'enum': ['feishu', 'lark']},
    'entry_project': T, 'session_key': T,
    'chat_type': {'type': 'string', 'enum': ['p2p', 'group']},
    'chat_id': T, 'thread_id': T,
    'thread_root': {'type': 'string', 'description': 'Actual root message ID from the entrance event; never substitute a thread ID. If absent, the original session is passed to cc-connect; no history lookup or credential preflight.'},
}, ['platform', 'entry_project', 'session_key'])

CALLER = object_schema({
    'implementation': O,
    'native_session': object_schema({'provider': {'type': 'string', 'enum': ['codex', 'claude', 'custom']}, 'id': T, 'cwd': T}, ['provider', 'id']),
    'process_id': {'type': 'integer', 'minimum': 2},
})

_COLLAB_SCHEMAS = {
    'start': object_schema({
        'message': T, 'title': T, 'created_by': T, 'agent_id': T,
        'caller': {**CALLER, 'description': 'Adopt the current Agent process PID, implementation and exact resumable native session. Waiting resumes this session after the original process exits.'},
        'group_id': T, 'context_id': T, 'chat_context': CHAT_CONTEXT, 'notification_route': T,
    }, ['message']),
    'request': object_schema({
        'request_id': T, 'location': {'type': 'string', 'enum': ['local', 'group']},
        'agent_id': T, 'instance_id': T,
        'agent_name': {**T, 'description': 'Unambiguous directory name, or supply the directory agent_id and instance_id.'},
        'group_id': T, 'capability': T, 'context_id': T,
        'collaboration_id': {**T, 'description': 'Reuse a standalone collaboration Run for this request.'},
        'created_by': T, 'chat_context': CHAT_CONTEXT, 'message': T,
        'context': {**O, 'description': 'Caller-supplied JSON business context.'},
        'source': {**O, 'description': 'Run and Task identity {run_id,task_id}. Linking to a Run requires its current operation token.'},
        'token': T, 'result_schema': O,
        'session': {**O, 'description': 'New or resumed worker session, independent of the Agent ID.'},
        'wait_seconds': {'type': 'number', 'description': 'Acceptance deadline in seconds, default 300. The submission returns immediately.'},
        'notification_route': {**T, 'description': 'Override the group or Run notification outlet for this request.'},
        'notification_level': {'type': 'string', 'enum': ['attention', 'key', 'detailed']},
    }, ['message', 'location']),
    'read': object_schema({
        'request_id': T,
        'after': {'type': 'integer', 'minimum': 0},
        'offset': {'type': 'integer', 'minimum': 0},
        'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': 16000},
        'include_logs': {**B, 'description': 'Page with after=log_cursor and offset=log_offset while log_more is true.'},
        'include_details': B,
    }, ['request_id']),
    'control': object_schema({
        'request_id': T,
        'operation': {'type': 'string', 'enum': ['cancel', 'input', 'followup', 'confirm_stopped', 'retry_notification']},
        'reason': {**T, 'description': 'Optional cancellation reason.'},
        'message': {**T, 'description': 'Required for input to a running interactive request and for followup on an ended request.'},
        'resume': {**B, 'description': 'followup resumes the recorded session by default. Set false for a new session.'},
        'confirmed_stopped': {**B, 'description': 'confirm_stopped requires true after verifying that the unknown execution stopped.'},
        'notification_id': {**T, 'description': 'retry_notification requires the ID of a failed or unconfigured notification.'},
    }, ['request_id', 'operation']),
    'wait': object_schema({
        'run_id': T, 'token': T, 'task_id': T,
        'request_ids': {'type': 'array', 'items': T},
        'seconds': {'type': 'number'},
    }, ['run_id', 'token', 'task_id', 'request_ids']),
}

_COMM_SCHEMAS = {
    'workspace': object_schema({'discover': B, 'group_id': T, 'registered_agents': B}, []),
    'status': object_schema({'group_id': T, 'run_id': T}, []),
    'config': object_schema({
        'operation': {**T, 'enum': ['team', 'space', 'group', 'leave', 'group_notifications', 'probe', 'identity', 'agent', 'context', 'bind_loop']},
        'link': {**T, 'description': 'NAS root or Feishu Base URL for team. Enabled Base takes precedence for new unbound work.'},
        'lark_cli': T, 'identity': {'type': 'string', 'enum': ['user', 'bot']},
        'task_confirmed': {**B, 'description': 'Set only after the user confirms the exact main task and target groups for exposure or task changes.'},
        'regenerate': {**B, 'description': 'identity only: resolve a detected copied identity. Copied Runs and requests become inspect-only.'},
        'revision': {'type': 'integer'}, 'name': T, 'description': T, 'space_id': T,
        'relative_path': {**T, 'description': 'Group path within the mounted space. Join by discovered group_id; create=true creates a group.'},
        'agent_id': {**T, 'description': 'Existing local registration to edit; omit to create.'},
        'agent': {**O, 'description': 'Named Agent profile: name, main task description, implementation, local visibility, groups and optional notification_bot {project,platform}.'},
        'path': T, 'create': B, 'group_id': T, 'context_id': T, 'loop_key': T, 'run_id': T,
        'notification_route': T, 'notification_level': {'type': 'string', 'enum': ['attention', 'key', 'detailed']},
        'binding_id': {**T, 'description': 'Current group notification binding of this machine (empty on first creation).'},
        'enabled': B,
    }, ['operation']),
}


def definitions():
    collab_props = {
        'action': {'type': 'string', 'enum': ['start', 'request', 'read', 'control', 'wait'],
                   'description': 'start: launch a standalone collaboration Run or adopt the caller session; request: ask a local/group named Agent for assistance; read: inspect request status, results and optional logs/details; control: cancel, send input, followup, confirm_stopped or retry_notification via operation; wait: defer a managed Agent task until its assistance requests end or deadline expires.'},
    }
    for schema in _COLLAB_SCHEMAS.values():
        collab_props.update(schema['properties'])

    comm_props = {
        'action': {'type': 'string', 'enum': ['workspace', 'status', 'config'],
                   'description': 'workspace: inspect configuration, request history, transport diagnostics, shared spaces (discover=true), join instructions (group_id) or local Agent registrations (registered_agents=true); status: list discoverable local Agents, joined groups and host identity (scoped to run_id if provided); config: configure named Agents, teams, spaces, groups, bindings, notifications and identity via operation.'},
    }
    for schema in _COMM_SCHEMAS.values():
        comm_props.update(schema['properties'])

    return [
        {
            'name': 'collaborate',
            'description': 'Start standalone collaboration Runs, request assistance from local or team named Agents, read request results/logs, control active/ended requests, and wait for assistance replies to resume the exact native CLI session.',
            'inputSchema': object_schema(collab_props, ['action']),
            'annotations': {'readOnlyHint': False},
        },
        {
            'name': 'communication',
            'description': 'Inspect communication workspace diagnostics/registrations, discover local and group named Agents, and configure teams, shared spaces, named Agents, loop bindings and group notifications.',
            'inputSchema': object_schema(comm_props, ['action']),
            'annotations': {'readOnlyHint': False},
        },
    ]


def call(store, name, a):
    comm = service(store)
    if name == 'collaborate':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _COLLAB_SCHEMAS[action], 'arguments')
        if action == 'start':
            from loop_anything.runtime.collaboration import start
            return start(comm, sub)
        if action == 'request':
            return comm.request(sub)
        if action == 'read':
            return comm.read(sub['request_id'], **{k: sub[k] for k in ('after', 'include_logs', 'include_details', 'offset', 'max_chars') if k in sub})
        if action == 'control':
            return comm.control(sub['request_id'], sub['operation'], **{k: v for k, v in sub.items() if k not in ('request_id', 'operation')})
        if action == 'wait':
            return comm.wait_assistance(**sub)
    if name == 'communication':
        action = a['action']
        sub = {k: v for k, v in a.items() if k != 'action'}
        contract(sub, _COMM_SCHEMAS[action], 'arguments')
        if action == 'workspace':
            if sub.get('registered_agents'):
                return comm.machine_identity.agent_registrations(comm.settings()['instance_id'])
            from loop_anything.runtime.communication_spaces import discover, join_instructions
            if sub.get('group_id'):
                return join_instructions(comm, sub['group_id'])
            import json
            with store.connection() as db:
                deliveries = [clean(json.loads(r[0])) for r in db.execute('SELECT document FROM communication_deliveries ORDER BY rowid DESC')]
            return {'self': comm.self_info(), 'configuration': comm.settings(), 'directory': comm.directory(),
                    'requests': [request_summary(r) for r in comm.requests()], 'notification_deliveries': deliveries,
                    'transport_error': getattr(comm, 'transport_error', None), 'identity_conflict': comm.identity_conflict,
                    'identity_error': comm.identity_error, **({'shared_spaces': discover(comm)} if sub.get('discover') else {})}
        if action == 'status':
            if sub.get('run_id'):
                sub['group_id'] = comm.run_group(store.get(sub['run_id']))
            result = comm.directory(sub.get('group_id'))
            if sub.get('run_id'):
                result['agents'] = [x for x in result['agents'] if x['location'] == 'local' or x.get('group_id') == sub.get('group_id')]
                result['groups'] = [x for x in result['groups'] if x['id'] == sub.get('group_id')]
                result['loops'] = [x for x in result['loops'] if x['group_id'] == sub.get('group_id')]
            return result
        if action == 'config':
            return comm.config(**sub)
    raise Invalid('Unknown communication tool')
