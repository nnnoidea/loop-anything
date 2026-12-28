"""Candidate implementations and explicit selection; no execution or routing."""
import copy
import math
import re
from loop_anything.runtime.model import Invalid, contract, check_schema


def options(entry):
    if entry is None:return {}
    if not isinstance(entry,dict) or set(entry)-{'options','default'} or not isinstance(entry.get('options'),dict):
        raise Invalid('Node implementations require options and optional default; bare implementations are unsupported')
    return entry['options']


def default_id(entry):
    if entry is None:return None
    options(entry)
    return entry.get('default')


def validate_implementation(implementation):
    if not isinstance(implementation, dict) or implementation.get('kind') not in ('agent', 'command', 'external', 'event', 'approval', 'timer', 'loop'):
        raise Invalid('Invalid execution implementation', path=['kind'])
    if implementation['kind']=='loop':
        call=implementation.get('loop')
        if not isinstance(call,dict) or set(call)-{'key','inputs','result','seed'} or not isinstance(call.get('key'),str) or not call['key'].strip():
            raise Invalid('Loop calls need loop.key and optional inputs, result or seed',path=['loop'])
        if 'seed' in call and not isinstance(call['seed'],dict):
            raise Invalid('loop.seed must be a child Task specification',path=['loop','seed'])
        if any(k in call and not isinstance(call[k],dict) for k in ('inputs','result')):
            raise Invalid('Loop inputs/result mappings must be objects',path=['loop'])
        if set(implementation)&{'command','observe','cwd','timeout','wait_timeout','executor','event','wait'}:
            raise Invalid('Loop calls use the service scheduler; clear command/observe/cwd/timeout/wait_timeout/executor/event/wait')
    elif 'loop' in implementation:raise Invalid('loop configuration belongs to kind=loop',path=['loop'])
    if 'executor' in implementation:
        if implementation['kind'] not in ('agent','command','external'):
            raise Invalid('executor belongs to a command/Agent/external implementation')
        if not isinstance(implementation['executor'],str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',implementation['executor']):
            raise Invalid('executor must be an ID returned by executors(action=list)')
    if 'dispatch' in implementation:
        raise Invalid('Peer-to-peer group dispatch has been removed; use executor or kind=loop instead')
    if 'wait' in implementation or implementation['kind']=='timer':
        wait=implementation.get('wait',{})
        if implementation['kind'] not in ('event','timer') or not isinstance(wait,dict) or set(wait)-{'seconds','until','timeout','key','outputs'}:
            raise Invalid('wait belongs to timer/event and accepts seconds, until, timeout, key, outputs')
        if implementation['kind']=='timer' and sum(k in wait for k in ('seconds','until'))!=1:
            raise Invalid('Timer needs exactly one of wait.seconds or wait.until')
        if implementation['kind']=='timer' and set(wait)&{'key','timeout'}:
            raise Invalid('Timer waits use seconds/until and optional outputs; key/timeout belong to event waits')
        if implementation['kind']=='event' and set(wait)&{'seconds','until','outputs'}:
            raise Invalid('Event waits use key/timeout; the received payload supplies outputs')
    if 'prompt' in implementation and (implementation['kind'] != 'agent' or not isinstance(implementation['prompt'], str)):
        raise Invalid('prompt is a string for Agent implementations only', path=['prompt'])
    if any(k in implementation for k in ('agent_cli','resume_command')):
        from loop_anything.runtime.native_sessions import PROVIDERS, validate_resume
        from loop_anything.runtime.agent_models import CLI_ADAPTERS
        if implementation['kind']!='agent':raise Invalid('CLI session configuration belongs to Agent implementations')
        allowed_clis = set(PROVIDERS) | set(CLI_ADAPTERS)
        if 'agent_cli' in implementation and implementation['agent_cli'] not in allowed_clis:
            raise Invalid('agent_cli must be one of: ' + ', '.join(sorted(allowed_clis)))
        if 'resume_command' in implementation:validate_resume(implementation['resume_command'])
    if 'model_flag' in implementation:
        from loop_anything.runtime.agent_models import validate_model_flag
        if implementation['kind'] != 'agent':
            raise Invalid('model_flag belongs to Agent implementations only', path=['model_flag'])
        validate_model_flag(implementation['model_flag'])
    if 'terminal' in implementation and (implementation['kind'] != 'agent' or type(implementation['terminal']) is not bool):
        raise Invalid('terminal is a boolean for Agent implementations only', path=['terminal'])
    if implementation.get('terminal') and not any('{{prompt}}' in a or '{{prompt_file}}' in a for a in implementation.get('command', []) if isinstance(a, str)):
        raise Invalid('Interactive Agent command needs {{prompt}} or {{prompt_file}} to receive task context', path=['command'])
    for cmd in ('command', 'observe'):
        if cmd in implementation and (not isinstance(implementation[cmd], list) or not implementation[cmd] or not all(isinstance(x, str) and x and '\x00' not in x for x in implementation[cmd])):
            raise Invalid(cmd + ' must be nonempty argv', path=[cmd])
    if 'observe' in implementation and implementation['kind'] != 'external':
        raise Invalid('observe belongs to external implementations only', path=['observe'])
    if implementation['kind'] == 'command' and not implementation.get('command'):
        raise Invalid('Command implementation needs command', path=['command'])
    if implementation['kind'] == 'external' and implementation.get('observe') and not implementation.get('command'):
        raise Invalid('External implementation with observe needs command', path=['command'])
    if 'parameter_schema' in implementation:
        try:
            check_schema(implementation['parameter_schema'])
            if implementation['parameter_schema']['type'] != 'object':
                raise Invalid('Implementation parameters must be an object')
        except (Invalid, TypeError, AttributeError) as exc:
            raise Invalid(str(exc), path=['parameter_schema']) from None
    if 'lifecycle' in implementation:
        from loop_anything.runtime.lifecycle import validate
        try:
            validate(implementation['lifecycle'])
        except Invalid as exc:
            raise Invalid(str(exc), path=['lifecycle'] + (exc.path or [])) from None
    timeout = implementation.get('timeout')
    if 'timeout' in implementation and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
        raise Invalid('Timeout must be positive', path=['timeout'])
    if 'wait_timeout' in implementation:
        if implementation['kind'] != 'external':
            raise Invalid('wait_timeout belongs to external implementations only', path=['wait_timeout'])
        wait_timeout = implementation['wait_timeout']
        if type(wait_timeout) not in (int, float) or not math.isfinite(wait_timeout) or wait_timeout <= 0:
            raise Invalid('wait_timeout must be a positive finite number', path=['wait_timeout'])
    if 'cwd' in implementation and (not isinstance(implementation['cwd'], str) or not implementation['cwd'] or '\x00' in implementation['cwd']):
        raise Invalid('cwd must be a nonempty path', path=['cwd'])
    if implementation['kind'] == 'event' and not implementation.get('event'):
        raise Invalid('Event implementation needs event name', path=['event'])


def validate_candidates(entry):
    if entry is None:raise Invalid('Node implementations require an options object')
    candidates=options(entry)
    if entry.get('default') is not None and entry['default'] not in candidates:
        raise Invalid('Default must name an existing implementation')
    for ident, implementation in options(entry).items():
        if not isinstance(ident, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', ident):
            raise Invalid('Implementation IDs use letters, digits, underscores and hyphens')
        try:
            validate_implementation(implementation)
        except Invalid as exc:
            raise Invalid(str(exc), path=['options', ident] + (exc.path or [])) from None


def validate_bindings(bp, catalog, bindings):
    if not isinstance(bindings, dict) or set(bindings) - set(bp['nodes']):
        raise Invalid('Bindings must map declared node IDs to implementation IDs or null')
    for node, ident in bindings.items():
        if ident is not None and (not isinstance(ident, str) or ident not in options(catalog.get(node))):
            raise Invalid('Unknown implementation for ' + node + ': ' + str(ident))


def choose(catalog, node, bindings=None, explicit=None):
    entry = catalog.get(node)
    ident = explicit if explicit is not None else (bindings[node] if bindings and node in bindings else default_id(entry))
    return ident, options(entry).get(ident)


def selected(run, task):
    """Dispatched attempts keep their snapshot, including after a default changes."""
    if task.get('execution_id'):
        execution = next((e for e in run['executions'] if e['id'] == task['execution_id']), None)
        if execution:
            return execution.get('implementation_id'), execution['implementation']
    if task.get('contract_id'):
        from loop_anything.runtime.timelines import contract_for
        entry = contract_for(run, task['contract_id'])
        return entry.get('implementation_id'), entry.get('implementation')
    spec = task['spec']
    return choose(run['implementations'], spec['node'], run['settings'].get('bindings'), spec.get('implementation'))


def check_parameters(implementation, parameters, label='Implementation parameters'):
    if implementation and 'parameter_schema' in implementation:
        contract(parameters, implementation['parameter_schema'], label)


def check_selection(run, spec, *, contract_id=None):
    ident = spec.get('implementation')
    if contract_id:
        from loop_anything.runtime.timelines import contract_for
        entry = contract_for(run, contract_id)
        frozen_id = entry.get('implementation_id')
        if ident is not None and (ident != frozen_id or entry.get('implementation') is None):
            raise Invalid('Unknown implementation for ' + spec['node'] + ': ' + str(ident))
        check_parameters(entry.get('implementation'), spec.get('parameters', {}), 'Task ' + spec['id'] + ' / ' + str(frozen_id) + ' parameters')
        return
    if ident is not None:
        validate_bindings(run['loop_definition'], run['implementations'], {spec['node']: ident})
    ident, implementation = choose(run['implementations'], spec['node'], run['settings'].get('bindings'), ident)
    check_parameters(implementation, spec.get('parameters', {}), 'Task ' + spec['id'] + ' / ' + str(ident) + ' parameters')


def catalog_copy(entry):
    return {'options': copy.deepcopy(options(entry)), 'default': default_id(entry)}
