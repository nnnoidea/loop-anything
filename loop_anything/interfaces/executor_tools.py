"""Executor discovery, call inspection and execution session controls."""
from loop_anything.interfaces.agent_tasks import object_schema
from loop_anything.runtime.executors import service
from loop_anything.runtime.model import Invalid, contract

_TEXT = {'type': 'string'}
_OBJ = {'type': 'object'}
_BOOL = {'type': 'boolean'}
_INT = {'type': 'integer'}

_ACTION_SCHEMAS = {
    'list': object_schema({}, []),
    'read_call': object_schema({'id': _TEXT}, ['id']),
    'confirm_stopped': object_schema({'id': _TEXT, 'confirmed_stopped': _BOOL}, ['id', 'confirmed_stopped']),
    'read_session': object_schema({'run_id': _TEXT, 'execution_id': _TEXT, 'session_id': _TEXT,
                                   'after': _INT, 'prepare': _BOOL}, ['run_id', 'execution_id']),
    'control_session': object_schema({
        'run_id': _TEXT, 'execution_id': _TEXT, 'session_id': _TEXT,
        'operation': {'type': 'string', 'enum': ['input', 'resume', 'confirm_stopped']},
        'data': _TEXT, 'cols': _INT, 'rows': _INT, 'continuation': _OBJ, 'confirmed_stopped': _BOOL,
    }, ['run_id', 'execution_id', 'operation']),
}


def definitions():
    props = {
        'action': {'type': 'string', 'enum': ['list', 'read_call', 'confirm_stopped', 'read_session', 'control_session'],
                   'description': 'list: registered headless receivers; read_call: remote process outcome/result/native session by id; confirm_stopped: release an unresolved remote execution claim after verifying stop; read_session: read terminal output (after cursor) or prepare=true for saved native identity/resume config; control_session: forward input, resume a prepared continuation, or confirm_stopped.'},
        'id': _TEXT,
        'confirmed_stopped': _BOOL,
        'run_id': _TEXT,
        'execution_id': _TEXT,
        'session_id': _TEXT,
        'after': _INT,
        'prepare': _BOOL,
        'operation': {'type': 'string', 'enum': ['input', 'resume', 'confirm_stopped'],
                      'description': 'Sub-operation for action=control_session.'},
        'data': _TEXT,
        'cols': _INT,
        'rows': _INT,
        'continuation': _OBJ,
    }
    return [{
        'name': 'executors',
        'description': 'Discover registered headless receivers, inspect remote process calls, confirm stopped unknown remote processes, and read or control execution terminal/native CLI sessions.',
        'inputSchema': object_schema(props, ['action']),
        'annotations': {'readOnlyHint': False},
    }]


def call(store, name, args):
    if name != 'executors':
        raise Invalid('Unknown executor tool')
    action = args['action']
    sub = {k: v for k, v in args.items() if k != 'action'}
    contract(sub, _ACTION_SCHEMAS[action], 'arguments')
    backend = service(store)
    if action == 'list':
        return {'executors': backend.list()}
    if action == 'read_call':
        job = backend.get(sub['id'])
        if job.get('result_file'):
            job = dict(job, result=backend.result(job))
        worker = next((w for w in backend.list() if w['id'] == job['executor']), {})
        return {'call': {k: job[k] for k in ('id', 'executor', 'state', 'execution_state', 'delivery_error', 'metadata', 'created_at', 'seen_at', 'result', 'error', 'session') if k in job}, 'executor_online': worker.get('online', False)}
    if action == 'confirm_stopped':
        if sub['confirmed_stopped'] is not True:
            raise Invalid('Verify the old process stopped before confirming')
        return backend.confirm_stopped(sub['id'])
    engine = backend.engine
    if not engine:
        raise Invalid('Connect to the running service for execution sessions')
    run_id, execution_id = sub['run_id'], sub['execution_id']
    engine.execution(store.get(run_id), execution_id)
    from loop_anything.runtime.native_sessions import preparation, resume, confirm_stopped
    if action == 'read_session':
        if sub.get('prepare'):
            return preparation(engine, run_id, execution_id)
        return engine.terminals.read(run_id, execution_id, sub.get('session_id'), sub.get('after', 0))
    op = sub['operation']
    if op == 'resume':
        return resume(engine, run_id, execution_id, sub.get('continuation', {}))
    if op == 'confirm_stopped':
        if sub.get('confirmed_stopped') is not True:
            raise Invalid('Verify the old process stopped before confirming')
        return confirm_stopped(engine, run_id, execution_id, sub.get('session_id'))
    return engine.terminals.control(run_id, execution_id, sub.get('session_id'), sub.get('data'), sub.get('cols'), sub.get('rows'))
