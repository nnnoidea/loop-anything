"""Author-declared event routes reuse plan expansion inside the report transaction."""
import copy
import re

from loop_anything.runtime.checks import evaluate, validate_expression
from loop_anything.runtime.model import Invalid, path, digest, contract
from loop_anything.runtime.timeline_model import expand
from loop_anything.runtime.timeline_plan import add_task, build_plan, validate_task_dependencies
from loop_anything.runtime.task_scope import attach_tasks, owner_for


CONTEXT_FIELDS = {'inputs', 'outputs', 'parameters', 'settings', 'detail', 'attempt', 'task_revision',
                  'task', 'transition', 'item', 'index'}
ROUND_TEMPLATE = {'oneOf': [
    {'type': 'string', 'pattern': r'\S'},
    {'type': 'object', 'properties': {'$': {'type': 'string', 'pattern': r'\S'}},
     'required': ['$'], 'additionalProperties': False},
]}


def validate_routes(bp):
    for node_id, node in bp['nodes'].items():
        routes = node.get('routes', [])
        location = ['nodes', node_id, 'routes']
        if not isinstance(routes, list):
            raise Invalid('routes must be an array', path=location)
        ids = set()
        for index, route in enumerate(routes):
            here = location + [index]
            flow = isinstance(route, dict) and route.get('flow_agent') is True
            required = {'id', 'event', 'flow_agent'} if flow else {'id', 'event', 'plan', 'values'}
            allowed = required | ({'when', 'instructions', 'skill_path'} if flow else {'each', 'when', 'steps', 'round'})
            if not isinstance(route, dict) or not required <= set(route) or set(route) - allowed:
                raise Invalid('Route needs id/event and either flow_agent=true (+when/instructions/skill_path) or plan/values (+each/when/steps/round)', path=here)
            for field in ('id', 'event'):
                if not isinstance(route[field], str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', route[field]):
                    raise Invalid('Route ' + field + ' must be a nonempty identifier', path=here + [field])
            if route['id'] in ids:
                raise Invalid('Route IDs must be unique within the node', path=here + ['id'])
            ids.add(route['id'])
            if 'instructions' in route and not isinstance(route['instructions'], str):
                raise Invalid('Routing instructions must be text', path=here + ['instructions'])
            if flow and not bp.get('flow_agent'):
                raise Invalid('Configure the Loop flow_agent for this route', path=here)
            if not flow and (not isinstance(route['plan'], str) or route['plan'] not in bp.get('plans', {})):
                raise Invalid('Route must name an existing plan', path=here + ['plan'])
            for field in ('values', 'steps'):
                if field in route and not isinstance(route[field], dict):
                    raise Invalid('Route ' + field + ' must be an object template', path=here + [field])
            if 'each' in route and (not isinstance(route['each'], str) or not route['each'].strip()):
                raise Invalid('Route each must be nonempty text', path=here + ['each'])
            if 'round' in route:
                try:
                    contract(route['round'], ROUND_TEMPLATE, 'Route round')
                except Invalid as exc:
                    raise Invalid(str(exc), path=here + ['round']) from None
            if 'when' in route:
                if not isinstance(route['when'], dict) or not route['when']:
                    raise Invalid('Route when must be a deterministic expression', path=here + ['when'])
                try:
                    validate_expression(route['when'])
                except Invalid as exc:
                    raise Invalid(str(exc), path=here + ['when']) from None


def original_method(store, run, entry):
    source_id = entry['source_run_id']
    if source_id == run['id']:
        return run
    try:
        return store.get(source_id)
    except Invalid:
        return run


def reported_tasks(store, run, execution, envelope):
    """A late report may declare a child using its original port contract (cross-Run continuation)."""
    from loop_anything.runtime import timelines
    from loop_anything.runtime.implementations import check_selection, selected
    specs = envelope.get('tasks', [])
    entry = timelines.attempt_contract(run, execution)
    if not specs or not entry:
        return specs, {}
    source = original_method(store, run, entry)
    if source is run:
        return specs, {}
    specs = copy.deepcopy(specs)
    bound = {}
    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get('id'), str) or not spec['id']:
            continue
        if spec.get('node') in source['loop_definition']['nodes']:
            check_selection(source, spec)
            impl_id, impl = selected(source, {'spec': spec})
            bound[spec['id']] = timelines.freeze_contract(
                run, source, spec['node'], implementation_id=impl_id, implementation=impl,
            )
    return specs, bound


def prepare_routes(store, run, execution, report, context):
    """Validate all generated tasks on a copy before any result/state is committed.

    This also protects timer/event callers which catch errors within Store.edit.
    """
    from loop_anything.runtime import timelines
    from loop_anything.runtime.implementations import selected
    if run.get('superseded_by'):return [], [], None
    node = timelines.node_for_attempt(run, execution)
    routes = [r for r in node.get('routes', []) if r['event'] == report['event']]
    if not routes:
        return [], [], None
    shadow = copy.deepcopy(run)
    entry = timelines.attempt_contract(run, execution)
    source = original_method(store, run, entry) if entry else run
    actor = owner_for(run, execution['token']) if execution['implementation']['kind'] == 'agent' else None
    rep_specs, rep_contracts = reported_tasks(store, shadow, execution, report.get('envelope', {}))
    for spec in attach_tasks(shadow, rep_specs, execution['task_id'], actor):
        add_task(shadow, spec, {'execution': execution['id']}, contract_id=rep_contracts.get(spec['id']))
    task = run['tasks'][execution['task_id']]
    task_spec = task['spec']
    context = dict(context, task={'id': execution['task_id'], 'node': execution['node'],
                                 'outputs': task_spec['outputs'], 'round': task_spec.get('round')})
    from loop_anything.runtime.task_refs import resolve_task_references, describe_references
    prepared, firings = [], []
    for route in routes:
        try:
            items = path(context, route['each']) if 'each' in route else [None]
            if not isinstance(items, list):raise Invalid('each must resolve to an array')
            firing = {'route_id': route['id'], 'plan': route.get('plan'), 'batches': [], 'omitted_items': []}
            if route.get('flow_agent'):
                firing['flow_agent'] = True
            for index, item in enumerate(items):
                current = dict(context, item=item, index=index)
                if 'when' in route:
                    included = evaluate(route['when'], current)
                    if type(included) is not bool:raise Invalid('when must return a boolean')
                    if not included:
                        firing['omitted_items'].append(index)
                        continue
                if route.get('flow_agent'):
                    from loop_anything.runtime.flow_agent import prepare
                    spec, origin = prepare(run, execution, report, route, current)
                    flow_cid = None
                    if source is not run:
                        if '$flow_agent' in source['loop_definition']['nodes']:
                            fa_impl = source['implementations']['$flow_agent']['options']['default']
                            flow_cid = timelines.freeze_contract(
                                shadow, source, '$flow_agent', implementation_id='default', implementation=fa_impl,
                            )
                        elif task.get('flow_agent_contract_id'):
                            flow_cid = task['flow_agent_contract_id']
                    elif '$flow_agent' not in run['loop_definition']['nodes']:
                        flow_cid = task.get('flow_agent_contract_id')
                        if not flow_cid or flow_cid not in (shadow.get('historical_contracts') or {}):
                            raise Invalid('Flow Agent is not configured for this route')
                    prepared.append((spec, origin, flow_cid))
                    firing['batches'].append({'task_ids': [spec['id']]})
                    continue
                values, steps = expand(route['values'], current), expand(route.get('steps', {}), current)
                if not isinstance(values, dict) or not isinstance(steps, dict):
                    raise Invalid('values and steps must resolve to objects')
                summary = {}
                # The report identity is already authenticated and deduplicated by the writer.
                key = ['route', execution['id'], report['report_id'], route['id'], index]
                specs = build_plan(source['loop_definition'], route['plan'], digest(key), values, steps,
                                   expand(route['round'], current) if 'round' in route else None, summary, defer_references=True, resolved_overrides=True)
                spec_contracts = {}
                if source is not run:
                    from loop_anything.runtime.implementations import check_selection
                    for spec in specs:
                        check_selection(source, spec)
                        impl_id, impl = selected(source, {'spec': spec})
                        spec_contracts[spec['id']] = timelines.freeze_contract(
                            shadow, source, spec['node'], implementation_id=impl_id, implementation=impl,
                        )
                origin = {'execution': execution['id'], 'route_id': route['id'], 'report_id': report['report_id'],
                          'plan': route['plan'], 'batch_id': summary['batch_id'], 'item_index': index}
                for spec in attach_tasks(shadow, specs, execution['task_id'], actor):
                    prepared.append((spec, origin, spec_contracts.get(spec['id'])))
                firing['batches'].append(dict(summary, task_ids=[s['id'] for s in specs]))
            firing['status'] = 'fired' if firing['batches'] else 'skipped'
            firings.append(firing)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise Invalid('Route ' + route['id'] + ': ' + str(exc), path=['nodes', execution['node'], 'routes', route['id']]) from None
    resolved = resolve_task_references([spec for spec, _, _ in prepared], [t['spec'] for t in shadow['tasks'].values()])
    prepared = [(spec, original[1], original[2]) for spec, original in zip(resolved, prepared)]
    for spec, origin, cid in prepared:
        try:add_task(shadow, spec, origin, contract_id=cid)
        except Invalid as exc:raise Invalid('Route ' + origin['route_id'] + ': ' + str(exc)) from None
    for firing in firings:
        for batch in firing['batches']:
            batch['references'] = describe_references([s for s in resolved if s['id'] in batch['task_ids']])
    validate_task_dependencies(shadow)
    changed_contracts = shadow.get('historical_contracts') if shadow.get('historical_contracts') != run.get('historical_contracts') else None
    return prepared, firings, changed_contracts
