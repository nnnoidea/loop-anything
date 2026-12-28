"""Apply an installed Loop version to future work in the same Run."""
import copy
import re

from loop_anything.runtime import observations, timelines
from loop_anything.runtime.implementations import options, selected
from loop_anything.runtime.model import Conflict, Invalid, contract

TERMINAL_TASK_STATUSES = ('completed', 'cancelled', 'skipped', 'stale')
_TEMPLATE_REF = re.compile(r'\{([\w.]+)\}')


def _is_static_value(value):
    if isinstance(value, dict):
        if set(value) == {'$'}:
            return False
        return all(_is_static_value(v) for v in value.values())
    if isinstance(value, list):
        return all(_is_static_value(v) for v in value)
    if isinstance(value, str):
        return not _TEMPLATE_REF.search(value)
    return True


def _collect_value_keys(obj, out):
    if isinstance(obj, dict):
        if set(obj) == {'$'} and isinstance(obj['$'], str):
            parts = obj['$'].split('.')
            if len(parts) >= 2 and parts[0] == 'values':
                out.add(parts[1])
            return
        if set(obj) == {'path'}:
            ref = obj['path']
            parts = ref.split('.') if isinstance(ref, str) else ref
            if isinstance(parts, list) and len(parts) >= 2 and parts[0] == 'values' and isinstance(parts[1], str):
                out.add(parts[1])
            return
        for val in obj.values():
            _collect_value_keys(val, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_value_keys(item, out)
    elif isinstance(obj, str):
        for match in _TEMPLATE_REF.finditer(obj):
            parts = match[1].split('.')
            if len(parts) >= 2 and parts[0] == 'values':
                out.add(parts[1])


def _collect_when_value_keys(expr, out):
    if not isinstance(expr, dict):
        return
    if set(expr) == {'path'}:
        _collect_value_keys(expr, out)
        return
    op = expr.get('op')
    args = expr.get('args', [])
    if op in ('and', 'or'):
        if args:
            _collect_when_value_keys(args[0], out)
        return
    for arg in args:
        _collect_when_value_keys(arg, out)


def _plan_value_keys(plan, route_steps):
    keys = set()
    if route_steps is not None and (not isinstance(route_steps, dict) or set(route_steps) == {'$'}):
        return keys
    literal_steps = route_steps or {}
    for step_key, step in plan.get('steps', {}).items():
        ov = literal_steps.get(step_key)
        if ov is not None and (not isinstance(ov, dict) or set(ov) == {'$'}):
            continue
        ov_dict = ov or {}
        if ov_dict.get('skip') is True or ('skip' in ov_dict and ov_dict['skip'] is not False):
            continue
        if 'when' in step:
            _collect_when_value_keys(step['when'], keys)
            continue
        if isinstance(step.get('each'), str) and step['each']:
            keys.add(step['each'].split('.')[0])
        raw_ov_inputs = ov_dict.get('inputs')
        if raw_ov_inputs is None or (isinstance(raw_ov_inputs, dict) and set(raw_ov_inputs) != {'$'}):
            ov_inputs = raw_ov_inputs or {}
            for port, raw in step.get('inputs', {}).items():
                if port not in ov_inputs:
                    _collect_value_keys(raw, keys)
        raw_ov_params = ov_dict.get('parameters')
        if raw_ov_params is None or (isinstance(raw_ov_params, dict) and set(raw_ov_params) != {'$'}):
            ov_params = raw_ov_params or {}
            pt = step.get('parameters', {})
            if isinstance(pt, dict) and set(pt) != {'$'}:
                pt = {k: v for k, v in pt.items() if k not in ov_params}
            _collect_value_keys(pt, keys)
        for field in ('ref', 'after_refs'):
            if field in step:
                _collect_value_keys(step[field], keys)
    return keys


def _validate_active_routes(old, new_bp, new_impls, next_bindings):
    """Reject hot-updates atomically when an active task's route cannot legally expand in the new Loop."""
    from loop_anything.runtime.implementations import check_selection
    from loop_anything.runtime.timeline_model import check_task
    from loop_anything.runtime.timeline_plan import build_plan
    new_plans = new_bp.get('plans', {})
    new_nodes = new_bp.get('nodes', {})
    target_run = {'loop_definition': new_bp, 'implementations': new_impls, 'settings': {'bindings': next_bindings}}
    for task in old['tasks'].values():
        if task['status'] in TERMINAL_TASK_STATUSES:
            continue
        existing = timelines.task_contract(old, task)
        # Cross-Run continuation proxies expand routes against their original source Run, not this Run's new Loop.
        if existing is not None and existing.get('source_run_id') != old['id']:
            continue
        node = timelines.node_for_task(old, task)
        node_id = task['spec']['node']
        for route in node.get('routes', []):
            route_id = route.get('id', '?')
            if route.get('flow_agent'):
                if '$flow_agent' not in new_nodes:
                    has_frozen = bool(task.get('flow_agent_contract_id') and task['flow_agent_contract_id'] in (old.get('historical_contracts') or {}))
                    has_old = '$flow_agent' in old['loop_definition']['nodes'] and bool(options(old['implementations'].get('$flow_agent')).get('default'))
                    if not (has_frozen or has_old):
                        raise Conflict(
                            f"Cannot update Loop: active task {task['id']!r} (node {node_id!r}) route {route_id!r} "
                            f"requires flow_agent which is unavailable"
                        )
                continue
            plan_name = route.get('plan')
            new_plan = new_plans.get(plan_name)
            if new_plan is None:
                raise Conflict(
                    f"Cannot update Loop: active task {task['id']!r} (node {node_id!r}) route {route_id!r} "
                    f"references plan {plan_name!r} which does not exist in target Loop version"
                )
            plan_steps = new_plan.get('steps', {})
            for step_key, step in plan_steps.items():
                step_impl = step.get('implementation')
                if step_impl is not None and step_impl not in options(new_impls.get(step['node'])):
                    raise Conflict(
                        f"Cannot update Loop: active task {task['id']!r} route {route_id!r} plan {plan_name!r} "
                        f"step {step_key!r} references missing implementation {step_impl!r}"
                    )
            route_steps = route.get('steps')
            if isinstance(route_steps, dict) and set(route_steps) != {'$'}:
                unknown_steps = sorted(set(route_steps) - set(plan_steps))
                if unknown_steps:
                    raise Conflict(
                        f"Cannot update Loop: active task {task['id']!r} route {route_id!r} overrides missing "
                        f"step(s) {', '.join(unknown_steps)} in plan {plan_name!r}"
                    )
                for step_key, override in route_steps.items():
                    if not isinstance(override, dict) or set(override) == {'$'}:
                        continue
                    bad_fields = sorted(set(override) - {'skip', 'inputs', 'parameters', 'implementation'})
                    if bad_fields:
                        raise Conflict(
                            f"Cannot update Loop: active task {task['id']!r} route {route_id!r} has invalid step "
                            f"override field(s) {', '.join(bad_fields)} for plan {plan_name!r}"
                        )
                    step_node_id = plan_steps[step_key]['node']
                    step_node = new_nodes[step_node_id]
                    ov_impl = override.get('implementation')
                    if isinstance(ov_impl, str) and not _TEMPLATE_REF.search(ov_impl):
                        if ov_impl not in options(new_impls.get(step_node_id)):
                            raise Conflict(
                                f"Cannot update Loop: active task {task['id']!r} route {route_id!r} selects unknown "
                                f"implementation {ov_impl!r} for step {step_key!r} in plan {plan_name!r}"
                            )
                    ov_inputs = override.get('inputs')
                    if isinstance(ov_inputs, dict) and set(ov_inputs) != {'$'}:
                        unknown_ports = sorted(set(ov_inputs) - set(step_node.get('inputs', {})))
                        if unknown_ports:
                            raise Conflict(
                                f"Cannot update Loop: active task {task['id']!r} route {route_id!r} supplies unknown "
                                f"input port(s) {', '.join(unknown_ports)} for step {step_key!r} in plan {plan_name!r}"
                            )
                    ov_params = override.get('parameters')
                    if (isinstance(ov_params, dict) and _is_static_value(ov_params)
                            and 'parameter_schema' in step_node):
                        step_pt = plan_steps[step_key].get('parameters', {})
                        if isinstance(step_pt, dict) and _is_static_value(step_pt):
                            merged_params = dict(step_pt, **ov_params)
                            try:
                                contract(merged_params, step_node['parameter_schema'], f'route {route_id} step {step_key} parameters')
                            except Invalid as exc:
                                raise Conflict(
                                    f"Cannot update Loop: active task {task['id']!r} route {route_id!r} cannot expand "
                                    f"plan {plan_name!r}: {exc}"
                                ) from None
                        else:
                            ps = step_node['parameter_schema']
                            for pk, pv in ov_params.items():
                                prop_schema = ps.get('properties', {}).get(pk, ps.get('additionalProperties', True))
                                try:
                                    contract(pv, prop_schema, f'route {route_id} step {step_key} parameters.{pk}')
                                except Invalid as exc:
                                    raise Conflict(
                                        f"Cannot update Loop: active task {task['id']!r} route {route_id!r} cannot expand "
                                        f"plan {plan_name!r}: {exc}"
                                    ) from None
            route_values = route.get('values')
            param_schema = new_plan.get('parameters', {'type': 'object'})
            if isinstance(route_values, dict) and set(route_values) != {'$'}:
                missing_req = [k for k in param_schema.get('required', []) if k not in route_values]
                if missing_req:
                    raise Conflict(
                        f"Cannot update Loop: active task {task['id']!r} route {route_id!r} is missing required "
                        f"parameter(s) {', '.join(missing_req)} for plan {plan_name!r}"
                    )
                if param_schema.get('additionalProperties') is False:
                    extra = sorted(set(route_values) - set(param_schema.get('properties', {})))
                    if extra:
                        raise Conflict(
                            f"Cannot update Loop: active task {task['id']!r} route {route_id!r} supplies undeclared "
                            f"parameter(s) {', '.join(extra)} for plan {plan_name!r}"
                        )
                for key_name, raw_val in route_values.items():
                    if _is_static_value(raw_val):
                        prop_schema = param_schema.get('properties', {}).get(key_name, param_schema.get('additionalProperties', True))
                        try:
                            contract(raw_val, prop_schema, f'route {route_id} values.{key_name}')
                        except Invalid as exc:
                            raise Conflict(
                                f"Cannot update Loop: active task {task['id']!r} route {route_id!r} cannot expand "
                                f"plan {plan_name!r}: {exc}"
                            ) from None
            route_steps_val = route.get('steps', {})
            if isinstance(route_values, dict) and _is_static_value(route_values) and _is_static_value(route_steps_val):
                static_round = route['round'] if ('round' in route and _is_static_value(route['round'])) else None
                try:
                    specs = build_plan(
                        new_bp, plan_name, 'validate-route',
                        route_values, route_steps_val, static_round,
                        defer_references=True, resolved_overrides=True,
                    )
                    for spec in specs:
                        check_spec = copy.deepcopy(spec)
                        for port, src in list(check_spec.get('inputs', {}).items()):
                            if isinstance(src, dict) and ('task_ref' in src or 'task_refs' in src):
                                check_spec['inputs'][port] = {'record': '__deferred__'}
                        check_task(new_bp, check_spec)
                        check_selection(target_run, check_spec)
                except (Invalid, KeyError, IndexError, TypeError, ValueError) as exc:
                    raise Conflict(
                        f"Cannot update Loop: active task {task['id']!r} route {route_id!r} cannot expand "
                        f"plan {plan_name!r}: {exc}"
                    ) from None
            elif isinstance(route_values, dict) and set(route_values) != {'$'}:
                missing_val_refs = sorted(_plan_value_keys(new_plan, route_steps) - set(route_values))
                if missing_val_refs:
                    raise Conflict(
                        f"Cannot update Loop: active task {task['id']!r} route {route_id!r} cannot expand "
                        f"plan {plan_name!r}: missing values key(s) {', '.join(missing_val_refs)}"
                    )


def apply(store,run,key):
    if key==run['loop_key']:return
    from loop_anything.packaging.packages import load_installed
    from loop_anything.packaging.configuration import effective, path_for, read_file, reconcile_run_overlay
    from loop_anything.runtime.agent_models import DEFAULT_MODEL
    from loop_anything.runtime.flow_agent import materialize
    document,root=load_installed(store.filename,key)
    if document['loop_definition']['id']!=run['loop_definition']['id']:
        raise Invalid('Choose a version of this Loop')
    settings=read_file(document,root,path_for(store.filename,key))
    if settings.get('error'):raise Invalid(settings['error'])
    overlay_config = (run.get('configuration') or {}).get('run_overlay')
    if overlay_config is None:
        overlay_config = (run.get('run_overlay') or {}).get('config')
    overlay_executor = (run.get('run_overlay') or {}).get('agent_executor')
    pruned_overlay = reconcile_run_overlay(document, settings['config'], overlay_config)
    configured=effective(document,root,settings['config'],agent_model_default=DEFAULT_MODEL,
                         run_config=pruned_overlay,agent_executor=overlay_executor)
    candidate={'loop_definition':configured['loop_definition'],'implementations':configured['implementations']}
    materialize(candidate,root)
    next_bindings=dict(configured.get('bindings',{}))
    for node,choice in run['settings'].get('bindings',{}).items():
        if choice in options(candidate['implementations'].get(node)):next_bindings[node]=choice
    _validate_active_routes(run,candidate['loop_definition'],candidate['implementations'],next_bindings)

    old=copy.deepcopy(run)
    run['loop_key']=key
    run['configuration']={k:settings[k] for k in ('path','revision','config')}
    run['configuration'].update(package_root=str(root),agent_model_default=DEFAULT_MODEL)
    if pruned_overlay is not None:
        run['configuration']['run_overlay']=pruned_overlay
    if overlay_executor:
        run['run_overlay']={'agent_executor':overlay_executor}
    else:
        run.pop('run_overlay',None)
    run.update({k:candidate[k] for k in ('loop_definition','implementations')})

    # Freeze every pre-update attempt under its own node/implementation contract without touching already-frozen attempts.
    for attempt in run['executions']:
        if attempt.get('contract_id'):
            continue
        cid = timelines.freeze_contract(
            run, old, attempt['node'],
            implementation_id=attempt.get('implementation_id'),
            implementation=attempt.get('implementation'),
        )
        attempt['contract_id'] = cid
        attempt.setdefault('loop_key', old['loop_key'])

    # Freeze every pre-update task (including completed/cancelled/skipped/stale and zero-attempt tasks).
    for task in run['tasks'].values():
        if not task.get('contract_id'):
            old_task = old['tasks'][task['id']]
            task['contract_id'] = timelines.freeze_task_contract(run, old, old_task)
        if task['status'] not in ('completed', 'skipped') and '$flow_agent' not in run['loop_definition']['nodes']:
            node = timelines.node_for_task(run, task)
            if any(r.get('flow_agent') for r in node.get('routes', [])) and not task.get('flow_agent_contract_id'):
                if '$flow_agent' in old['loop_definition']['nodes'] and options(old['implementations'].get('$flow_agent')).get('default'):
                    fa_impl = old['implementations']['$flow_agent']['options']['default']
                    task['flow_agent_contract_id'] = timelines.freeze_contract(
                        run, old, '$flow_agent', implementation_id='default', implementation=fa_impl,
                    )

    entry_node = run['loop_definition'].get('entry')
    entry = (next((t for t in run['tasks'].values() if t['origin'].get('entry') and not t.get('contract_id') and t['spec']['node'] == entry_node), None)
             or next((t for t in run['tasks'].values() if t['origin'].get('entry') and t['spec']['node'] == entry_node), None))
    if entry and run['loop_definition'].get('seed'):
        run['loop_definition']['seed']['id'] = entry['id']

    run['settings']['bindings']=next_bindings
    for field in ('fallback_node','global_agent_node'):
        selected_node = run['settings'].get(field)
        if selected_node and selected_node not in run['loop_definition']['nodes']:
            run['settings'][field]=run['loop_definition'].get(field)
    live_nodes = run['loop_definition']['nodes']
    run['settings']['hooks'] = [
        h for h in run['settings'].get('hooks', [])
        if not h.get('target', {}).get('node') or h['target']['node'] in live_nodes
    ]
    pbg = run['settings'].get('pre_burn_gate')
    if isinstance(pbg, dict) and isinstance(pbg.get('nodes'), list) and pbg['nodes']:
        kept_nodes = [n for n in pbg['nodes'] if n in live_nodes]
        if kept_nodes:
            pbg['nodes'] = kept_nodes
        else:
            pbg.pop('nodes', None)
            pbg['enabled'] = False
    # A customization of an inherited view ends when the author removes that view.
    # A complete Run-local arrangement still has its own steps.
    for name in old['loop_definition'].get('observations', {}):
        if name not in configured['loop_definition'].get('observations', {}):
            patch = run.get('observation_overrides', {}).get(name)
            if patch and 'steps' not in patch:
                run['observation_overrides'].pop(name)
    run['settings']['revision']+=1
    store.log(run,'method_updated','Applied Loop version to future work',detail={'previous':old['loop_key'],'key':key})


def configure(store,db,run,args):
    from loop_anything.interfaces.agent_tasks import guard_write
    guard_write(run,args.get('token'))
    if run['status'] in ('completed','terminated'):raise Conflict('Run ended')
    if 'key' in args:apply(store,run,args['key'])
    if 'follow' in args:run['follow_loop_updates']=args['follow']
    overrides=run.setdefault('observation_overrides',{})
    for name in args.get('inherit',[]):overrides.pop(name,None)
    for name,patch in args.get('observations',{}).items():
        if not name.strip():raise Invalid('Observation needs a name')
        if patch is not None and not isinstance(patch,dict):raise Invalid('Supply an observation patch or null to disable')
        overrides[name]=None if patch is None else observations.overlay(overrides.get(name) or {}, patch)
    observations.sync(db,run)
    return {'run_id':run['id'],'key':run['loop_key'],'follow':run.get('follow_loop_updates',False),
            'observations':observations.overview(db,run['timeline_id'])['arrangements']}


def published(store,receipt):
    """Installing/importing a package alone never changes a Run."""
    key=receipt['key']
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        fresh=db.execute('INSERT OR IGNORE INTO published_methods VALUES(?)',(key,)).rowcount
        if fresh:
            rows=db.execute("""SELECT r.id FROM runs r JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
                    WHERE json_extract(l.document,'$.id')=? AND json_extract(r.document,'$.follow_loop_updates')=1
                    AND json_extract(r.document,'$.superseded_by') IS NULL
                    AND json_extract(r.document,'$.status') IN ('running','paused')""",(receipt['loop_definition_id'],)).fetchall()
            for index, row in enumerate(rows):
                sp = f'follow_update_{index}'
                db.execute(f'SAVEPOINT {sp}')
                try:
                    with store.edit(row[0],_db=db) as run:
                        apply(store,run,key)
                        observations.sync(db,run)
                    db.execute(f'RELEASE SAVEPOINT {sp}')
                except (Invalid, Conflict) as exc:
                    db.execute(f'ROLLBACK TO SAVEPOINT {sp}')
                    db.execute(f'RELEASE SAVEPOINT {sp}')
                    with store.edit(row[0],_db=db) as run:
                        store.log(run,'method_update_skipped','Skipped automatic Loop update: '+str(exc),
                                  detail={'key':key,'error':str(exc)})
        db.commit()
    return receipt
