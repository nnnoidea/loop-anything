"""Editable command stdin, with one literal context placeholder and no hidden suffix."""
import json
from pathlib import Path
from loop_anything.paths import platform_skill_directory
from loop_anything.packaging.packages import resolve_skill
from loop_anything.runtime.model import Invalid

ROUTING_INTRO = ("Use the triggered route’s instructions, any skill_addendum, source_records and candidate purposes to choose the next step. "
                 "Do not open installed platform or Loop launcher Skills; required instructions and tools are in this dispatch. "
                 "For a selected node's input contract use read_loop with node_id (and key=loop_key if the tool takes key). "
                 "Plan definitions are available through read_run(view=plans). settings.hooks and hook_firings "
                 "describe dispatch rules at this wake-up. Record the decision in report_task.")
TASK_INTRO = ("Perform the assigned work using the enclosed handbook, role instructions, any skill_addendum, inputs, evidence and "
              "output_contract. Do not open installed platform or Loop launcher Skills; required instructions and tools are in this dispatch. "
              "Use the author's submission wrapper when supplied.")
TOOL_GUIDANCE = """source_records identifies committed output versions. Earlier business evidence is available through read_timeline. Call python3 PLATFORM_CLIENT TOOL --arguments JSON; the client supplies the fields marked bound in tools. For direct completion use the task’s completion event, a stable report_id and envelope.outputs. Finish after the report is accepted.
Run context:
{{context}}"""

DEFAULTS = {'task': TASK_INTRO + ' ' + TOOL_GUIDANCE, 'routing': ROUTING_INTRO + ' ' + TOOL_GUIDANCE}


def render_prompt(implementation, mode, context):
    template = implementation.get('prompt', DEFAULTS[mode])
    if not isinstance(template, str):
        raise Invalid('Agent prompt must be a string')
    return template.replace('{{context}}', json.dumps(context, ensure_ascii=False, indent=2))


def process_prompt(config, context, template=None, indent=None):
    """Carry structured context until the execution machine resolves platform references."""
    config['_prompt_context']=context
    config['_prompt_template']=template
    config['_prompt_indent']=indent
    encoded=json.dumps(context,ensure_ascii=False,indent=indent)
    return encoded if template is None else template.replace('{{context}}',encoded)


def scoped_execution_base(platform_url, run_id, token):
    if not isinstance(platform_url, str) or not platform_url.strip():
        return None
    clean = platform_url.strip().rstrip('/')
    if clean.startswith(('http://', 'https://')):
        return f'{clean}/runs/{run_id}/executions/{token}'
    return clean


def _rewrite_http_callback_url(raw_url, base):
    if not isinstance(raw_url, str) or not raw_url.strip():
        return raw_url
    clean = raw_url.strip()
    if clean.startswith('nas:'):
        _, sep, fragment = clean.partition('#')
        if sep:
            fparts = [p for p in fragment.split('/') if p]
            if len(fparts) == 3 and fparts[0] == 'communication':
                return f'{base}/communication/{fparts[1]}/{fparts[2]}'
        return base
    from urllib.parse import urlsplit
    parsed = urlsplit(clean)
    if parsed.fragment:
        fparts = [p for p in parsed.fragment.split('/') if p]
        if len(fparts) == 3 and fparts[0] == 'communication':
            return f'{base}/communication/{fparts[1]}/{fparts[2]}'
    parts = [p for p in parsed.path.split('/') if p]
    if len(parts) >= 4 and parts[0] == 'runs' and parts[2] == 'executions':
        if len(parts) == 4:
            return f'{base}/runs/{parts[1]}/executions/{parts[3]}'
        if len(parts) == 6 and parts[4:] == ['api', 'tools']:
            return f'{base}/runs/{parts[1]}/executions/{parts[3]}/api/tools'
    if clean.startswith(('http://', 'https://', '/')):
        return base
    return raw_url


def receiver_context(value, team_root=None, mounted_root=None, resource_root=None, *, server_url=None, platform_skill_root=None):
    import copy
    from loop_anything.runtime.tool_client import module
    value=copy.deepcopy(value)
    root=Path(platform_skill_root) if platform_skill_root else platform_skill_directory()
    helpers={'platform_client':root/'scripts/call.py','report_client':root/'scripts/report.py'}
    for scope in (value, value.get('context')):
        if not isinstance(scope, dict):
            continue
        for key,path in helpers.items():
            if key in scope:scope[key]=str(path)
        if 'platform_guide' in scope and isinstance(scope['platform_guide'], str):
            old = Path(scope['platform_guide'])
            candidate = root / 'references' / old.name
            if candidate.is_file():
                scope['platform_guide'] = str(candidate)
            else:
                fallback = platform_skill_directory() / 'references' / old.name
                if fallback.is_file():
                    scope['platform_guide'] = str(fallback)
    if isinstance(server_url, str) and server_url.strip():
        base = server_url.strip().rstrip('/')
        nested_ctx = value.get('context') if isinstance(value.get('context'), dict) else None
        nested_task = nested_ctx.get('task') if nested_ctx and isinstance(nested_ctx.get('task'), dict) else None
        for scope in (value, nested_ctx, nested_task):
            if not isinstance(scope, dict):
                continue
            for key in ('platform_url', 'execution_url', 'tool_url'):
                if key in scope:
                    if isinstance(scope[key], str) and scope[key].strip():
                        scope[key] = _rewrite_http_callback_url(scope[key], base)
                    elif scope[key] is None and key == 'execution_url':
                        scope[key] = base
    if team_root and mounted_root:
        mount=lambda path:module('platform_transport').mount_path(path,[team_root],mounted_root)
        if 'resource_root' in value:value['resource_root']=mount(value['resource_root'])
        for key in ('platform_url','execution_url','tool_url'):
            if isinstance(value.get(key),str) and value[key].startswith('nas://'):
                url,sep,scope=value[key][6:].partition('#');value[key]='nas://'+mount(url)+sep+scope
        for skill in [value.get('handbook'),*(value.get('skills') or [])]:
            if isinstance(skill,dict) and 'resolved_path' in skill:skill['resolved_path']=mount(skill['resolved_path'])
        scopes = [value]
        if value.get('kind') == 'node_execution':
            scopes.append(value['context'].get('task') or {})
        for scope in scopes:
            for resource in scope.get('resources') or []:
                for field in ('location', 'skill'):
                    if resource.get(field + '_kind') == 'path':
                        resource[field] = mount(resource[field])
    if resource_root:
        from loop_anything.packaging.packages import member_path
        # Only declared instruction references move; arbitrary business text/paths stay intact.
        for context in (value, value.get('context')):
            if not isinstance(context,dict):continue
            context['resource_root']=str(resource_root)
            task=context.get('task')
            skills=[context.get('handbook'),*(context.get('skills') or [])]
            if isinstance(task,dict):skills.extend(task.get('skills') or [])
            for skill in skills:
                if isinstance(skill,dict) and skill.get('path'):
                    skill['resolved_path']=str(Path(resource_root)/member_path(skill['path']))
    return value


def mask_prompt(text, *tokens):
    for token in tokens:
        if token:
            text = text.replace(token, '[REDACTED]')
    return text


def _node_skill_addendum(definition, node_id, logical_id=None):
    addenda = definition.get('skill_addendum') if isinstance(definition, dict) else None
    if isinstance(addenda, dict):
        for candidate in (node_id, logical_id):
            if candidate and isinstance(addenda.get(candidate), str) and addenda[candidate].strip():
                return addenda[candidate].strip()
    node = (definition.get('nodes') or {}).get(node_id) if isinstance(definition, dict) else None
    if isinstance(node, dict) and isinstance(node.get('skill_addendum'), str) and node['skill_addendum'].strip():
        return node['skill_addendum'].strip()
    return None


def author_context(store, key, definition, node_id=None, resources=None, *, node_override=None, skill_addendum=None):
    from loop_anything.runtime.machine_identity import workspace_info
    from loop_anything.runtime.shared_resources import resolve as resolve_resources
    from loop_anything.capabilities import service_info
    from loop_anything.authoring_guidance import authoring_context
    package, handbook = resources or (key, definition.get('handbook', {}))
    context = dict(loop_key=key, handbook=resolve_skill(store.filename, package, handbook) if package else handbook)
    if node_id is None:
        root = platform_skill_directory()
        context.update(self=workspace_info(store), capability_tool='read_capabilities',
                       platform_client=str(root / 'scripts/call.py'), platform_guide=str(root / 'references/run.md'),
                       platform=service_info(), platform_responsibilities=authoring_context())
    else:
        node = node_override if node_override is not None else definition['nodes'][node_id]
        context.update(node_id=node_id, instructions=node.get('instructions', ''),
                       skills=[resolve_skill(store.filename, package, s) if package else s for s in node.get('skills', [])],
                       resources=resolve_resources(store, node))
        addendum = skill_addendum if skill_addendum is not None else _node_skill_addendum(definition, node_id)
        if addendum:
            context['skill_addendum'] = addendum
    return context


def task_material(store, run, execution):
    """Business material for the same task, whether launched locally or by a named agent."""
    from loop_anything.runtime import timelines
    from loop_anything.runtime.lifecycle import definition
    from loop_anything.runtime.flow_agent import route_receipts
    from loop_anything.runtime.timeline_runtime import record_version
    task = run['tasks'][execution['task_id']]
    origin = task.get('origin', {})
    node = timelines.node_for_attempt(run, execution)
    schemas = timelines.schemas_for_attempt(run, execution)
    contract = timelines.attempt_contract(run, execution)
    addendum = (timelines.skill_addendum_for_attempt(run, execution)
                if contract is not None
                else _node_skill_addendum(run['loop_definition'], execution['node']))
    context = author_context(store, run['loop_key'], run['loop_definition'], execution['node'],
                             timelines.resources_for_attempt(run, execution),
                             node_override=node, skill_addendum=addendum or '')
    if not context.get('skill_addendum'):
        context.pop('skill_addendum', None)
    if origin.get('routing_skill'):
        context['skills'].append(resolve_skill(store.filename, origin['routing_package'],
                                              {'name': origin['flow_agent']['route_id'], 'path': origin['routing_skill']}))
    for skill in (context['handbook'], *context['skills']):
        if 'resolved_path' in skill:
            skill['text'] = Path(skill['resolved_path']).read_text(encoding='utf-8')

    timeline = {k: run['timeline'][k] for k in ('objective', 'constraints')}
    lifecycle = definition(execution['implementation'])
    state = execution.get('lifecycle_state', lifecycle['initial'])
    context.update(report_transitions=[r for r in lifecycle['transitions'] if r['from'] == state],
                   timeline=timeline, inputs=execution['inputs'],
                   sources=execution['sources'], parameters=execution['parameters'],
                   output_contract={port: schemas[spec['record_type']]
                                    for port, spec in node['outputs'].items()})
    trigger = origin.get('flow_agent')
    if trigger:
        context.pop('inputs')  # The decision task's only input is flow_trigger.
        candidates = {name: n.get('description') or n.get('label') or n.get('instructions') or name
                      for name, n in run['loop_definition']['nodes'].items()
                      if not n.get('builtin')}
        context.update(flow_trigger=trigger, available_nodes=candidates, available_plans=list(run['loop_definition'].get('plans', {})),
                       settings={k: run['settings'][k] for k in ('revision', 'hooks', 'completion_rule', 'termination_signal')},
                       hook_firings=run['hook_firings'], route_receipts=route_receipts(run, trigger['task_id']),
                       arrangements=[{'id': t['id'], 'node': t['spec']['node'], 'status': t['status']}
                                     for t in run['tasks'].values()])
        records = {}
        for port, ref in trigger['records'].items():
            record = record_version(run, ref['record'], ref['revision'])
            if record is not None:
                records[port] = dict(ref, value=record['value'])
    else:
        producer = next((e for e in run['executions'] if e['id'] == origin.get('execution')), {})
        records = producer.get('record_refs', {})
    context['source_records'] = records
    return context


TASK_TOOLS = {'report_task', 'finish'}
ROUTING_TOOLS = {'edit_tasks'}
REQUEST_TOOLS = {'complete', 'native_session', 'read_context', 'progress', 'source_result'}


def tool_context(definitions, context, detailed=TASK_TOOLS):
    """List the entire endpoint. Expand common calls and bind identities independently of display."""
    if context.get('flow_trigger'):
        detailed = detailed | ROUTING_TOOLS
    tools = {}
    for tool in definitions:
        name = tool['name']
        schema = tool['inputSchema']
        arguments = dict(schema['properties'])
        required = schema.get('required', [])
        bound = [k for k in ('run_id', 'timeline_id') if k in required and k in context]
        if name in ('read_timeline', 'read_run', 'control_run') and 'run_id' in arguments and 'run_id' in context and 'run_id' not in bound:
            bound.append('run_id')
        if name == 'read_timeline_data':
            if 'run_id' in arguments and 'run_id' in context:
                bound.append('run_id')
            elif 'timeline_id' in arguments and 'timeline_id' in context and 'request_id' not in context:
                bound.append('timeline_id')
        if name == 'observations':
            for k in ('timeline_id', 'run_id', 'token'):
                if k in arguments and k in context and k not in bound:
                    bound.append(k)
        if (('run_id' in required or name in ('read_timeline', 'read_run', 'control_run'))
                and 'token' in arguments and 'token' in context and 'token' not in bound):
            bound.append('token')
        if name in ('read_task', 'report_task') and 'task_id' in context:
            bound.append('task_id')
        if name == 'control_run' and 'execution_id' in arguments and 'execution_id' in context:
            bound.append('execution_id')
        if context.get('draft_only'):
            for k in ('caller_run_id', 'caller_token'):
                if k in arguments and k in context and k not in bound:
                    bound.append(k)
        if name not in detailed:
            summary = tool['description'].partition('. ')[0].rstrip('.') + '.'
            tools[name] = {'description': summary}
            if bound:
                tools[name]['bound'] = bound
            continue
        if name == 'report_task' and 'output_contract' in context:
            ports = {port: {'description': 'Value follows output_contract.' + port}
                     for port in context['output_contract']}
            outputs = {'type': 'object', 'properties': ports, 'required': list(ports), 'additionalProperties': False}
            envelope = arguments['envelope']
            arguments['envelope'] = {**envelope, 'properties': {**envelope['properties'], 'outputs': outputs}}
        tools[name] = dict(description=tool['description'], bound=bound,
                           additionalProperties=schema.get('additionalProperties', True),
                           required=[k for k in required if k not in bound], arguments=arguments)
    return {'tools': tools,
            'tool_help': 'If you need a tool’s parameters, use python3 PLATFORM_CLIENT list --name TOOL. The client supplies bound fields.'}


def task_context(store, run, execution, platform_url, scope_task):
    from loop_anything.runtime.native_sessions import provider_for
    from loop_anything.runtime.machine_identity import workspace_info
    from loop_anything.interfaces.platform_tools import PlatformTools
    task = run['tasks'][execution['task_id']]
    context = task_material(store, run, execution)
    root = platform_skill_directory()
    context.update(task_id=task['id'], timeline_id=run['timeline_id'], self=workspace_info(store),
                   platform_client=str(root / 'scripts/call.py'))
    if execution['implementation'].get('prompt'):
        context.update(platform_guide=str(root / 'references/run.md'), capability_tool='read_capabilities')
    draft_only = bool(run.get('draft_only'))
    effective_platform_url = platform_url
    tool_url = None
    if draft_only and isinstance(platform_url, str) and platform_url.strip():
        scoped_base = scoped_execution_base(platform_url, run['id'], execution['token'])
        if scoped_base and scoped_base.startswith(('http://', 'https://')):
            effective_platform_url = scoped_base
            tool_url = scoped_base + '/api/tools'
        else:
            tool_url = platform_url.strip().rstrip('/') + '/api/tools'
    context.update(run_id=run['id'], created_by=run.get('created_by', ''), execution_id=execution['id'],
                   token=execution['token'], scope_task=scope_task, platform_url=effective_platform_url,
                   execution_executor=execution['implementation'].get('executor'),
                   execution_session={'provider': provider_for(execution['implementation']),
                                      'native_session': execution.get('native_session'),
                                      'registration_tool': 'control_run'})
    if draft_only:
        context['draft_only'] = True
        context['caller_run_id'] = run['id']
        context['caller_token'] = execution['token']
        if tool_url:
            context['tool_url'] = tool_url
    context.update(tool_context(PlatformTools(store).definitions(), context))
    return context
