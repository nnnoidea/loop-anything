"""User-Agent tools over existing Loop drafts, packages and Run operations."""
import base64
import copy
import re
from loop_anything.interfaces.agent_tasks import RunTools, object_schema
from loop_anything.runtime.timeline_model import validate_v2
from loop_anything.runtime.model import Invalid, Conflict, contract, check_schema
from loop_anything.runtime.node_details import DETAILS
from loop_anything.runtime.routing import ROUND_TEMPLATE
from loop_anything.runtime import shared_resources
from loop_anything.runtime.store import uid
from loop_anything.runtime.implementations import options, default_id

WORKFLOW = ('Use drafts to author a Loop. edit_loop(action=create|copy) and read_loop provide authoring context. '
            'read_capabilities describes supported mechanisms and schema keywords. '
            'Managed executions use the identity supplied at dispatch. External callers use control_run(action=submit_request) '
            'for Run controls or acquire_run for scoped edits. Keep task keys and report IDs stable on retries.')
TEXT = {'type': 'string'}
OBJ = {'type': 'object'}
BOOL = {'type': 'boolean'}
INT = {'type': 'integer'}
STRINGS = {'type': 'array', 'items': TEXT}
READOUT = {'type': 'array', 'items': object_schema({'path': TEXT, 'label': TEXT, 'unit': TEXT}, ['path', 'label']),
           'description': 'Ordered facts to show for this execution. Use inputs.<port>[.<field>] for task-card context, progress.phase, progress.progress, progress.metrics.<key> or outputs.<port>[.<field>]. Label in user terms; unit optional.'}
PORTS = {'type': 'array', 'items': object_schema({'name': TEXT, 'type': TEXT, 'schema': OBJ}, ['name'])}
REPORT = object_schema({'event': TEXT, 'report_id': TEXT, 'envelope': OBJ, 'detail': OBJ,
                        'external_id': TEXT, 'poll_after': {'type': 'number'}}, ['event'])
SCENARIO = object_schema({
    'name': TEXT, 'inputs': OBJ, 'bindings': OBJ,
    'steps': {'type': 'array', 'maxItems': 200, 'items': {'oneOf': [
        object_schema({'task_id': TEXT, 'ref': TEXT, 'node': TEXT, 'attempt': {'type': 'integer', 'minimum': 1},
                       'report': REPORT, 'accepted': BOOL, 'duplicate': BOOL, 'expect_error': TEXT}, ['report']),
        object_schema({'send_event': object_schema({'event_id': TEXT, 'name': TEXT, 'key': TEXT, 'payload': OBJ, 'task_id': TEXT}, ['event_id', 'name', 'payload'])}),
        object_schema({'ticks': {'type': 'integer', 'minimum': 1, 'maximum': 20}})]}},
    'assertions': {'type': 'array', 'minItems': 1, 'items': object_schema({'message': TEXT, 'test': OBJ})}
}, ['name', 'steps', 'assertions'])
SCENARIOS = {'type': 'array', 'maxItems': 20, 'items': SCENARIO}
ROUTES = {'type': 'array', 'items': {'oneOf': [
    object_schema({'id': TEXT, 'event': TEXT, 'plan': TEXT, 'values': OBJ,
                   'each': TEXT, 'when': OBJ, 'steps': OBJ, 'round': ROUND_TEMPLATE}, ['id', 'event', 'plan', 'values']),
    object_schema({'id': TEXT, 'event': TEXT, 'flow_agent': {'const': True}, 'when': OBJ, 'instructions': TEXT, 'skill_path': TEXT}, ['id', 'event', 'flow_agent'])]}}

_DRAFT = {'draft_id': TEXT, 'revision': INT}

_EDIT_LOOP_SCHEMAS = {
    'create': object_schema({'name': TEXT, 'id': TEXT}, ['name']),
    'copy': object_schema({'key': TEXT, 'name': TEXT, 'new_version': BOOL}, ['key']),
    'set_loop': object_schema(dict(_DRAFT, flow_agent={'type': ['object', 'null']}, name=TEXT, version=TEXT, description=TEXT,
                                   handbook=TEXT, handbook_path={**TEXT, 'description': 'Package-relative common Skill entry. Empty clears the binding.'},
                                   defaults=OBJ, limits=OBJ, state=OBJ, observations=OBJ, guide=OBJ, checks=OBJ,
                                   requires={**STRINGS, 'description': 'Required platform capability IDs.'}, scenarios=SCENARIOS,
                                   fallback_node={**TEXT, 'description': 'Declared recovery node for unresolved Run issues.'},
                                   global_agent_node=TEXT, remove_records=STRINGS), ['draft_id', 'revision']),
    'put_node': object_schema(dict(_DRAFT, node_id=TEXT, instructions=TEXT, readout=READOUT, details=DETAILS,
                                   resources=shared_resources.REFERENCES,
                                   description={'type': 'string', 'description': 'Optional brief purpose for users: what this node does and delivers, without API fields or duplicated contracts. Empty clears the visible introduction.'},
                                   label=TEXT, inputs=PORTS, outputs=PORTS,
                                   skills={'type': 'array', 'items': object_schema({'name': TEXT, 'content': TEXT, 'path': TEXT}, ['name'])},
                                   plan_nodes={**STRINGS, 'description': 'Nodes a script may arrange explicitly.'},
                                   routes={**ROUTES, 'description': 'All matching event routes run. Plan routes expand values with $ references. A decision route dispatches flow_agent with its own instructions or a bound skill_path. An empty list clears routes.'},
                                   parameter_schema=OBJ, agent_settings_schema=OBJ, assertions={'type': 'array', 'items': OBJ}),
                              ['draft_id', 'revision', 'node_id']),
    'remove_node': object_schema(dict(_DRAFT, node_id=TEXT), ['draft_id', 'revision', 'node_id']),
    'set_implementation': object_schema(dict(
        _DRAFT, node_id=TEXT,
        kind={'type': 'string', 'enum': ['agent', 'command', 'external', 'event', 'approval', 'timer', 'loop']},
        command={**STRINGS, 'description': 'Command argv. Interactive agents receive {{prompt}} or {{prompt_file}}. Other agents receive stdin.'},
        observe={**STRINGS, 'description': 'External job observation argv.'},
        cwd=TEXT, timeout={'type': 'number'}, wait_timeout={'type': 'number', 'description': 'Optional waiting deadline in seconds for kind=external executions (triggers lifecycle timeout event if exceeded while waiting).'}, event=TEXT,
        wait={**OBJ, 'description': 'Timers accept seconds or timezone-aware until. Events accept key and optional timeout.'},
        loop={**OBJ, 'description': 'Child Loop key, optional inputs and seed, and result envelope mapping. Retries reuse the child Run.'},
        prompt={**TEXT, 'description': 'Replaces the default Agent prompt. {{context}} expands the dispatch JSON.'},
        terminal=BOOL, agent_cli={'type': 'string', 'enum': ['codex', 'claude', 'gemini', 'custom']},
        model_flag={**TEXT, 'description': 'Optional CLI model flag (e.g. --model or -m) for custom or managed Agent CLIs.'},
        resume_command={**STRINGS, 'description': 'Resume argv with {{session_id}} and {{prompt}} or {{prompt_file}}.'},
        executor={**TEXT, 'description': 'Registered headless receiver ID for an agent, command or external job.'},
        lifecycle={**OBJ, 'description': 'Replaces the initial state and from/event/to transitions, with optional conditions, notifications or retries.'},
        parameter_schema={**OBJ, 'description': 'Additional validation of Task parameters for this candidate.'},
        label=TEXT, description=TEXT,
        clear={**STRINGS, 'description': 'Remove named optional fields; clearing lifecycle restores the kind template.'},
        unbind=BOOL, implementation_id={**TEXT, 'description': 'Named candidate; omit for the compact default candidate.'},
        default={**BOOL, 'description': 'Select this candidate or clear the Loop default.'},
    ), ['draft_id', 'revision', 'node_id']),
    'put_asset': object_schema(dict(_DRAFT, path=TEXT, content=TEXT, executable=BOOL, remove=BOOL), ['draft_id', 'revision', 'path']),
    'put_step': object_schema(dict(
        _DRAFT, plan=TEXT, step=TEXT, node_id=TEXT,
        inputs={**OBJ, 'description': 'Map ports to source objects: literal, record(s), run, settings, task_ref(s) with port, or from/port with optional collect.'},
        parameters={'type': 'object', 'description': 'Task parameter template with $ references to values/item/index.'},
        after=STRINGS, ref={'type': ['string', 'object'], 'description': 'Run-unique authored Task label.'},
        after_refs={'type': ['array', 'object'], 'items': TEXT, 'description': 'Authored Task labels to await before this step.'},
        each={'type': 'string', 'description': 'Array path relative to build_plan values, e.g. experiments.'},
        plan_parameters={**OBJ, 'description': 'Schema for build_plan values.'},
        implementation=TEXT, when={**OBJ, 'description': 'Condition over values. False omits the step; {} clears the condition.'},
    ), ['draft_id', 'revision', 'plan', 'step', 'node_id']),
    'remove_step': object_schema(dict(_DRAFT, plan=TEXT, step=TEXT), ['draft_id', 'revision', 'plan', 'step']),
    'connect_steps': object_schema(dict(_DRAFT, plan=TEXT, from_step=TEXT, output=TEXT, to_step=TEXT, input=TEXT, collect=BOOL),
                                   ['draft_id', 'revision', 'plan', 'from_step', 'output', 'to_step', 'input']),
}

_CHECK_LOOP_SCHEMAS = {
    'validate': object_schema({'draft_id': TEXT}, ['draft_id']),
    'preview_plan': object_schema({'draft_id': TEXT, 'key': TEXT, 'name': TEXT, 'batch_key': TEXT, 'values': OBJ,
                                   'steps': OBJ, 'bindings': OBJ, 'round': TEXT}, ['name', 'batch_key', 'values']),
    'validate_parameters': object_schema({'draft_id': TEXT, 'key': TEXT, 'node_id': TEXT,
                                          'implementation_id': TEXT, 'parameters': OBJ}, ['node_id', 'parameters']),
    'test': object_schema({'draft_id': TEXT, 'key': TEXT, 'scenarios': SCENARIOS}, []),
    'smoke': object_schema({'key': TEXT, 'node_id': TEXT, 'implementation_id': TEXT,
                            'timeout': {'type': 'number'}, 'cases': {'type': 'array', 'items': OBJ}}, ['key']),
    'eval_cases': object_schema({
        'operation': {'type': 'string', 'enum': ['capture', 'list', 'read', 'update', 'delete', 'list_runs', 'read_run']},
        'run_id': TEXT, 'task_id': TEXT, 'execution_id': TEXT,
        'case_id': TEXT, 'eval_run_id': TEXT,
        'loop_id': TEXT, 'node_id': TEXT, 'tag': TEXT, 'limit': INT, 'offset': INT,
        'name': TEXT, 'notes': TEXT, 'tags': STRINGS, 'extra_paths': STRINGS,
        'locked': BOOL, 'unlock': BOOL,
        'assertions': {'type': 'array', 'items': object_schema({'message': TEXT, 'test': OBJ}, ['message', 'test'])},
    }, ['operation']),
    'replay': object_schema({
        'draft_id': TEXT, 'key': TEXT,
        'case_id': TEXT, 'case_ids': STRINGS, 'loop_id': TEXT, 'node_id': TEXT, 'tag': TEXT,
        'source_run_id': TEXT, 'task_id': TEXT, 'execution_id': TEXT,
        'implementation_id': TEXT, 'baseline_eval_run_id': TEXT, 'extra_paths': STRINGS,
        'local_command': {**STRINGS, 'description': 'Optional local Agent command argv on the central server to override a remote executor or node command during offline replay.'},
        'agent_command': {**STRINGS, 'description': 'Alias for local_command: optional local Agent command argv on the central server for offline replay.'},
        'timeout': {'type': 'number'}, 'dry_run': BOOL, 'save_run': BOOL, 'notes': TEXT,
    }, []),
}

_MANAGE_LOOP_SCHEMAS = {
    'publish': object_schema(dict(_DRAFT, auto_version=BOOL), ['draft_id', 'revision']),
    'export': object_schema({'draft_id': TEXT}, ['draft_id']),
    'archive': object_schema({'key': TEXT, 'draft_id': TEXT, 'revision': INT, 'archived': BOOL}, ['archived']),
    'delete': object_schema({'key': TEXT, 'draft_id': TEXT, 'revision': INT}, []),
    'set_alias': object_schema({'alias': TEXT, 'key': TEXT, 'note': TEXT}, ['alias', 'key']),
    'delete_alias': object_schema({'alias': TEXT}, ['alias']),
    'list_aliases': object_schema({'loop_id': TEXT}, []),
}

_LOOP_CONFIG_SCHEMAS = {
    'read_models': object_schema({'key': TEXT}, ['key']),
    'set_models': object_schema({'key': TEXT, 'revision': TEXT, 'models': OBJ}, ['key', 'models']),
    'read_config': object_schema({'key': TEXT, 'draft_id': TEXT}, []),
    'set_config': object_schema({'key': TEXT, 'revision': TEXT, 'config': OBJ}, ['key', 'config']),
}

_RESOURCES_SCHEMAS = {
    'read': object_schema({'resource_id': shared_resources.RESOURCE_ID}, []),
    'update_preview': object_schema({
        'resource_id': shared_resources.RESOURCE_ID,
        'revision': INT,
        'preview': shared_resources.PREVIEW,
    }, ['resource_id', 'revision', 'preview']),
    'set': shared_resources.REGISTRATION,
}

_NOTIFICATIONS_CONFIG_SCHEMAS = {
    'read_channels': object_schema({}, []),
    'set_channels': object_schema({'revision': INT, 'channels': OBJ}, ['channels']),
}

_SKIP_RUN_TOOLS = {'read_capabilities', 'read_run', 'read_timeline', 'read_timeline_data', 'control_run'}


def _merged(key, key_schema, schemas, overrides=None):
    props = {key: key_schema}
    for schema in schemas.values():
        props.update(schema['properties'])
    if overrides:
        props.update(overrides)
    return props


class PlatformTools:
    instructions = WORKFLOW

    def __init__(self, store, engine=None):
        self.store = store
        self.engine = engine
        self.run_definitions = [d for d in RunTools(store, '', '').definitions() if d['name'] not in _SKIP_RUN_TOOLS]

    def _run_call(self, run_id, token, name, arguments):
        if bool(token) or name == 'send_event' or next(d for d in self.run_definitions if d['name'] == name)['annotations']['readOnlyHint']:
            return RunTools(self.store, run_id, token or None).call(name, arguments)
        raise Invalid('Use control_run(action=submit_request); runtime writes require the supplied execution identity')

    def definitions(self):
        edit_loop_props = _merged(
            'action',
            {'type': 'string', 'enum': list(_EDIT_LOOP_SCHEMAS),
             'description': 'create: new editable draft; copy: copy installed Loop to draft; set_loop: update metadata/handbook/state/observations/scenarios/records; put_node/remove_node: edit nodes; set_implementation: configure node candidate; put_asset: write/remove package file (including docs/flow.md and docs/flow.html); put_step/remove_step/connect_steps: edit plan templates.'},
            _EDIT_LOOP_SCHEMAS,
            {'inputs': {'type': ['array', 'object'], 'description': 'For put_node: array of port declarations. For put_step: map of port names to source objects.'}},
        )
        check_loop_props = _merged(
            'mode',
            {'type': 'string', 'enum': list(_CHECK_LOOP_SCHEMAS),
             'description': 'validate: static validation of a draft; preview_plan: expand a plan template without creating a Run; validate_parameters: validate prospective Task parameters against node + candidate contracts; test: run simulated scenarios in a throwaway database; smoke: explicitly test real Agent startup and simulated external transitions for an installed Loop; eval_cases: capture/list/read/update/delete offline regression eval cases (supports locked/unlock protection and eval run history) from historical decision Tasks; replay: run isolated offline single-node replay against a draft or installed Loop (one historical task or saved regression suite) with baseline vs candidate diff.'},
            _CHECK_LOOP_SCHEMAS,
            {'caller_run_id': TEXT, 'caller_token': TEXT},
        )
        manage_loop_props = _merged(
            'action',
            {'type': 'string', 'enum': list(_MANAGE_LOOP_SCHEMAS),
             'description': 'publish: install validated draft (auto_version=true picks next version); export: export draft as Loop ZIP base64; archive: archive/restore installed version or draft; delete: delete draft or unused installed version; set_alias: atomically point a mutable release alias to an immutable installed Loop key (recording previous_key & swap history); delete_alias: remove a release alias; list_aliases: list active release aliases.'},
            _MANAGE_LOOP_SCHEMAS,
            {'caller_run_id': TEXT, 'caller_token': TEXT},
        )
        loop_config_props = _merged(
            'action',
            {'type': 'string', 'enum': list(_LOOP_CONFIG_SCHEMAS),
             'description': 'read_models/set_models: read or update Loop default and per-node model overrides; read_config/set_config: read recipient config.json (by key) or config.example.json template (by draft_id), or replace recipient config.json.'},
            _LOOP_CONFIG_SCHEMAS,
        )
        notif_props = _merged(
            'action',
            {'type': 'string', 'enum': list(_NOTIFICATIONS_CONFIG_SCHEMAS),
             'description': 'read_channels: read named notification outlets (generic webhook or command transport); set_channels: replace local notification outlets.'},
            _NOTIFICATIONS_CONFIG_SCHEMAS,
        )

        defs = [
            ('read_capabilities', 'Read platform capabilities, supported contract keywords and service version. An optional capability ID selects its guide, examples and tool names.', {'capability': TEXT}, [], True),
            ('notifications_config', 'Read and configure named notification outlets (generic webhook or external command transport).', notif_props, ['action'], False),
            ('resources', 'List/read shared resources (default action=read), refresh an existing resource preview after writing to an external experience library (action=update_preview), or register/update a resource entry (action=set). Does not read files or fetch URLs.',
             _merged('action', {'type': 'string', 'enum': list(_RESOURCES_SCHEMAS), 'description': 'read (default): list all resources or read one with its preview and referencing Loops; update_preview: refresh only preview (summary/facts/sections/links) with optimistic revision lock; set: register or update full metadata (revision=0 to create).'}, _RESOURCES_SCHEMAS),
             [], False),
            ('list_loops', 'List installed Loops and drafts; archived items are hidden unless include_archived=true.', {'include_archived': BOOL}, [], True),
            ('read_loop', 'Read a Loop draft or installed definition, in full or by selector. Optional node_id (+ implementation_id), plan (+ step), or asset_path selects one part and its explicit references. Without selectors returns the complete Loop. Targeted reads include draft revision; asset text is decoded UTF-8.', {'draft_id': TEXT, 'key': TEXT, 'node_id': TEXT, 'implementation_id': TEXT, 'plan': TEXT, 'step': TEXT, 'asset_path': TEXT}, [], True),
            ('edit_loop', 'Create, copy, or author a Loop draft: metadata/handbook/state/observations (set_loop), nodes (put_node, remove_node), implementations (set_implementation), package files (put_asset), and plan steps (put_step, remove_step, connect_steps).', edit_loop_props, ['action'], False),
            ('check_loop', 'Validate a draft, preview a plan expansion, validate prospective Task parameters, run simulated author scenarios (test), run explicit real-Agent startup probes (smoke), manage saved offline regression eval cases (eval_cases), or run isolated offline decision-node replay against a draft or installed Loop (replay).', check_loop_props, ['mode'], False),
            ('manage_loop', 'Publish a validated draft, export a draft as a Loop ZIP, archive/restore a Loop or draft, delete an unused Loop version or draft, or manage mutable release aliases (set_alias/delete_alias/list_aliases).', manage_loop_props, ['action'], False),
            ('loop_config', 'Read or update recipient Loop execution configuration (inputs, bindings, implementation overrides, skill_addendum) and Agent model preferences.', loop_config_props, ['action'], False),
            ('acquire_run', 'Acquire a temporary operation scope for a Run or one Task. Call finish after your changes.', {'run_id': TEXT, 'task_id': TEXT}, ['run_id'], False),
            ('start_run', 'Start the Loop and return its Run and Timeline IDs. Supply key (an immutable pkg-... key, alias:<name>, or release alias name) or explicit alias; the resolved immutable key is pinned on the Run. Supply timeline_id to reuse a Timeline (including migrating an external-push Timeline to a native Loop without losing history); continue_run_id explicitly recovers an interrupted Run without resubmitting in-flight work; config applies a single-Run execution overlay without modifying loop-configs/<key>.json; agent_executor routes unbound Agent nodes (and flow_agent) to a registered receiver and inherits to child Loop Runs; draft_only restricts dispatched Run Agents to draft/eval work (blocking publish, alias mutations, archive/delete, and locked eval_case edits/unlocks); external_ref attaches an optional external tracker URL (Jira/GitHub Issue); subscription configures topic notification outlet and highlight alerts. recovery_policy is opt-in for this Run only. Keep request_id stable on retries.', {'request_id': TEXT, 'timeline_id': TEXT, 'continue_run_id': TEXT, 'objective': TEXT, 'constraints': TEXT, 'tags': STRINGS, 'external_ref': {'oneOf': [{'type': 'null'}, TEXT, OBJ]}, 'key': TEXT, 'alias': TEXT, 'title': TEXT, 'created_by': TEXT, 'inputs': OBJ, 'bindings': OBJ, 'config': OBJ, 'agent_executor': {'type': ['string', 'null']}, 'draft_only': BOOL, 'caller_run_id': TEXT, 'caller_token': TEXT, 'notification_command': STRINGS, 'notification_route': TEXT, 'pre_burn_gate': {'type': ['boolean', 'object', 'null']}, 'subscription': OBJ,
             'recovery_policy': object_schema({'mode': {'type': 'string', 'enum': ['off', 'agent_view', 'agent_tasks', 'agent_view_and_tasks']},
                                              'notify': {'type': 'string', 'enum': ['existing', 'immediate', 'unverified']}}, ['mode'])}, ['request_id', 'title'], False),
            ('list_runs', 'Paginated compact Run summaries and per-person counts, without execution/record bodies. created_by is an exact display name, query searches titles/IDs/people/Loop names/objectives. root_only groups child Runs under their parent; parent_run_id retrieves children; timeline_id filters Runs belonging to one Timeline; latest_per_timeline folds multiple Runs of the same Timeline into one latest entry with timeline_run_count. view=revisions returns Run IDs and change stamps.', {'view': {'enum': ['summary', 'revisions']}, 'known_revisions': {'type': 'array', 'items': object_schema({'id': TEXT, 'revision': INT, 'observation_stamp': {'type': ['string', 'null']}})}, 'run_ids': {'type': 'array', 'items': TEXT}, 'query': TEXT, 'status': TEXT, 'created_by': TEXT, 'loop_key': TEXT, 'loop_id': TEXT, 'timeline_id': TEXT, 'created_from': {'type': 'number'}, 'created_to': {'type': 'number'}, 'active_from': {'type': 'number'}, 'active_to': {'type': 'number'}, 'sort': {'enum': ['created_at', 'last_activity_at']}, 'order': {'enum': ['asc', 'desc']}, 'archived': {'enum': ['exclude', 'include', 'only']}, 'root_only': BOOL, 'latest_per_timeline': BOOL, 'parent_run_id': TEXT, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}, 'offset': {'type': 'integer', 'minimum': 0}}, [], True),
        ]
        result = [{'name': n, 'description': d, 'inputSchema': object_schema(p, required), 'annotations': {'readOnlyHint': ro}}
                  for n, d, p, required, ro in defs]
        from loop_anything.interfaces.executor_tools import definitions as executor_definitions
        result.extend(executor_definitions())
        from loop_anything.interfaces.work_tools import definitions as work_definitions
        result.extend(work_definitions())
        for original in self.run_definitions:
            d = copy.deepcopy(original)
            d['inputSchema']['properties'].update(run_id=TEXT, token=TEXT)
            if d['name'] == 'edit_tasks':
                d['inputSchema']['required'].append('token')
                d['inputSchema']['properties']['token'] = {
                    **TEXT, 'description': 'Direct edit_tasks requires a current Run operation token. The managed client supplies it. '
                    'Independent callers can use acquire_run for a token or control_run(action=submit_request, operation=edit_tasks).'}
            d['inputSchema']['required'] += ['run_id']
            result.append(d)
        return result

    def respond(self, name, arguments, *, base_url='', caller_run_id=None, caller_token=None):
        try:
            result = self.call(name, arguments, base_url=base_url, caller_run_id=caller_run_id, caller_token=caller_token)
            return {'ok': True, **(result if isinstance(result, dict) else {'result': result})}
        except (ValueError, KeyError, TypeError, StopIteration) as exc:
            return {'ok': False, 'error': {'code': 'conflict' if isinstance(exc, Conflict) else 'invalid_request', 'message': str(exc), **({'path': exc.path} if isinstance(exc, Invalid) and exc.path else {})}}

    def _resolve_caller_scope(self, caller_run_id, caller_token):
        if caller_run_id is None and caller_token is None:
            return None
        if not isinstance(caller_run_id, str) or not caller_run_id.strip() or not isinstance(caller_token, str) or not caller_token.strip():
            raise Invalid('caller_run_id and caller_token must both be nonempty strings')
        run = self.store.get(
            caller_run_id.strip(), include_history=False, include_arrangements=False,
            include_business_state=False, include_records=False,
        )
        from loop_anything.interfaces.agent_tasks import require_owner
        owner = require_owner(run, caller_token.strip())
        return {'run': run, 'owner': owner, 'draft_only': bool(run.get('draft_only'))}

    def _enforce_draft_only(self, scope, name, a):
        if not scope or not scope.get('draft_only'):
            return
        run_id = scope['run']['id']
        if name == 'manage_loop':
            action = a.get('action')
            if action in ('publish', 'set_alias', 'delete_alias', 'archive', 'delete'):
                raise Conflict(f'Run {run_id} is in draft_only mode; manage_loop(action={action!r}) is not permitted')
        elif name == 'check_loop' and a.get('mode') == 'eval_cases':
            op = a.get('operation')
            if op in ('update', 'delete'):
                if a.get('unlock') is True:
                    raise Conflict(f'Run {run_id} is in draft_only mode; unlocking eval_cases is not permitted')
                case_id = a.get('case_id')
                if isinstance(case_id, str) and case_id:
                    from loop_anything.packaging import replay as replay_mod
                    try:
                        case_doc = replay_mod.read_case(self.store, case_id)['case']
                    except Invalid:
                        case_doc = None
                    if case_doc and case_doc.get('locked'):
                        raise Conflict(f'Run {run_id} is in draft_only mode; locked eval_case {case_id} cannot be modified or deleted')
        elif name == 'start_run':
            if a.get('draft_only') is False:
                raise Conflict(f'Run {run_id} is in draft_only mode; spawned Runs must remain draft_only')
            a['draft_only'] = True

    def _draft(self, id, revision=None):
        draft = next((d for d in self.store.drafts() if d['id'] == id), None)
        if draft is None:
            raise Invalid('Unknown draft_id')
        if revision is not None and draft['revision'] != revision:
            raise Conflict('Draft changed; call read_loop and reconsider the edit')
        return draft

    def _installed(self, key):
        from loop_anything.packaging.packages import resolve_key
        resolved = resolve_key(self.store, key)
        loop = next(iter(self.store.catalog(key=resolved['key'])), None)
        if loop is None:
            raise Invalid('Unknown installed Loop key')
        return loop

    def _next_version(self, bp):
        versions = {item['loop_definition']['version'] for item in self.store.catalog()
                    if item['loop_definition']['id'] == bp['id']}
        if bp['version'].isdigit():
            return str(max([int(bp['version'])] + [int(v) for v in versions if v.isdigit()]) + 1)
        candidate = bp['version'] + '-next'
        while candidate in versions:
            candidate += '-next'
        return candidate

    def _validation(self, draft):
        report = validate_v2(draft['loop_definition'], draft['implementations'])
        if report['valid']:
            from loop_anything.packaging.packages import validate_document, decode_assets, validate_skill_files
            try:
                validate_document({'loop_definition': draft['loop_definition'], 'implementations': draft['implementations'], 'checks': draft.get('checks', {})})
                validate_skill_files(draft['loop_definition'], decode_assets(draft.get('assets', [])))
            except (Invalid, ValueError) as exc:
                report['valid'] = False
                report['errors'].append(str(exc))
                report.setdefault('issues', []).append({'path': getattr(exc, 'path', None) or ['assets'], 'message': str(exc)})
        return report

    def _summary(self, draft, authoring=False):
        result = {'draft_id': draft['id'], 'revision': draft['revision'], 'validation': self._validation(draft)}
        if authoring:
            from loop_anything.authoring_guidance import authoring_context
            result['authoring_context'] = authoring_context()
        return result

    @staticmethod
    def _changes(before, after):
        changes = []
        def compare(a, b, path):
            for key in dict.fromkeys([*a, *b]):
                place = path + [key]
                if key not in a:
                    changes.append({'path': place, 'after': b[key]})
                elif key not in b:
                    changes.append({'path': place, 'before': a[key]})
                elif isinstance(a[key], dict) and isinstance(b[key], dict):
                    compare(a[key], b[key], place)
                elif a[key] != b[key]:
                    changes.append({'path': place, 'before': a[key], 'after': b[key]})
        compare({k: before.get(k, {}) for k in ('loop_definition', 'implementations', 'checks')},
                {k: after.get(k, {}) for k in ('loop_definition', 'implementations', 'checks')}, [])
        old, new = ({x['path']: x for x in d.get('assets', [])} for d in (before, after))
        for path in dict.fromkeys([*old, *new]):
            if old.get(path) == new.get(path):
                continue
            change = {'path': ['assets', path], 'content_changed': old.get(path, {}).get('base64') != new.get(path, {}).get('base64')}
            for name, values in [('before', old), ('after', new)]:
                if path in values:
                    item = values[path]
                    change[name] = {'bytes': len(base64.b64decode(item['base64'])), 'executable': item.get('executable', False)}
            changes.append(change)
        return changes

    @staticmethod
    def _references(loop, selection):
        bp, refs = loop['loop_definition'], []
        node, plan, step, asset, impl = (selection.get(k) for k in ('node_id', 'plan', 'step', 'asset_path', 'implementation_id'))
        def add(path, value):
            refs.append({'path': path, 'value': copy.deepcopy(value)})
        if plan:
            for ident, item in bp['nodes'].items():
                for index, route in enumerate(item.get('routes', [])):
                    if route.get('plan') == plan:
                        add(['loop_definition', 'nodes', ident, 'routes', index], route)
        if node:
            if any(r.get('flow_agent') for r in bp['nodes'].get(node, {}).get('routes', [])):
                add(['loop_definition', 'flow_agent'], bp.get('flow_agent'))
            for key in ('entry', 'fallback_node', 'global_agent_node'):
                if not impl and bp.get(key) == node:
                    add(['loop_definition', key], node)
            for ident, item in bp['nodes'].items():
                if not impl and node in item.get('plan_nodes', []):
                    add(['loop_definition', 'nodes', ident, 'plan_nodes'], item['plan_nodes'])
            if impl and default_id(loop['implementations'].get(node)) == impl:
                add(['implementations', node, 'default'], impl)
            if bp.get('seed', {}).get('node') == node and (not impl or bp['seed'].get('implementation') == impl):
                add(['loop_definition', 'seed'], bp['seed'])
        for name, template in bp.get('plans', {}).items():
            for key, item in template.get('steps', {}).items():
                if node and item.get('node') == node and (not impl or item.get('implementation') == impl):
                    add(['loop_definition', 'plans', name, 'steps', key], item)
                if step and name == plan and key != step:
                    if step in item.get('after', []):
                        add(['loop_definition', 'plans', name, 'steps', key, 'after'], item['after'])
                    for port, source in item.get('inputs', {}).items():
                        if isinstance(source, dict) and source.get('from') == step:
                            add(['loop_definition', 'plans', name, 'steps', key, 'inputs', port], source)
        if asset:
            entries = [(['loop_definition', 'handbook'], bp.get('handbook', {}))]
            entries += [(['loop_definition', 'nodes', node_id, 'skills', index], skill)
                        for node_id, item in bp['nodes'].items() for index, skill in enumerate(item.get('skills', []))]
            for node_id, item in bp['nodes'].items():
                for index, route in enumerate(item.get('routes', [])):
                    if route.get('skill_path') == asset:
                        add(['loop_definition', 'nodes', node_id, 'routes', index, 'skill_path'], asset)
            for location, entry in entries:
                if entry.get('path') == asset:
                    add(location + ['path'], asset)
            for node_id, entry in loop['implementations'].items():
                for ident, config in options(entry).items():
                    for field in ('command', 'observe'):
                        if any(arg.removeprefix('./') == asset for arg in config.get(field, [])):
                            add(['implementations', node_id, ident, field], config[field])
        return refs

    def _read_selection(self, loop, selection):
        node, plan, asset = (selection.get(k) for k in ('node_id', 'plan', 'asset_path'))
        if sum(k in selection for k in ('node_id', 'plan', 'asset_path')) != 1 or 'implementation_id' in selection and not node or 'step' in selection and not plan:
            raise Invalid('Choose node_id (+ implementation_id), plan (+ step), or asset_path')
        bp = loop['loop_definition']
        response = {'loop_id': bp['id'], 'version': bp['version'],
                    **({'draft_id': loop['id'], 'revision': loop['revision']} if 'revision' in loop else {'key': loop['key']})}
        if node:
            if node not in bp['nodes']:
                raise Invalid('Unknown node_id')
            if 'implementation_id' in selection:
                candidates = options(loop['implementations'].get(node))
                if selection['implementation_id'] not in candidates:
                    raise Invalid('Unknown implementation_id')
                value = candidates[selection['implementation_id']]
            else:
                item = bp['nodes'].get(node)
                value = {'node': item, 'implementations': loop['implementations'].get(node),
                         'records': {s['record_type']: bp['records'].get(s['record_type']) for s in (item or {}).get('outputs', {}).values() if isinstance(s, dict) and 'record_type' in s}}
        elif plan:
            if plan not in bp.get('plans', {}):
                raise Invalid('Unknown plan')
            value = bp['plans'][plan]
            if 'step' in selection:
                if selection['step'] not in value.get('steps', {}):
                    raise Invalid('Unknown step')
                value = value['steps'][selection['step']]
        else:
            from loop_anything.packaging.packages import member_path, decode_assets, load_installed, installed_asset
            asset = member_path(asset)
            if 'revision' in loop:
                files = decode_assets([f for f in loop.get('assets', []) if f['path'] == asset])
                if asset not in files:
                    raise Invalid('Unknown package file: ' + asset)
                content, executable = files[asset]
            else:
                document, directory = load_installed(self.store.filename, loop['key'])
                content, executable = installed_asset(document, directory, asset)
            try:
                text, encoding = content.decode('utf-8'), 'utf-8'
            except UnicodeDecodeError:
                text, encoding = base64.b64encode(content).decode('ascii'), 'base64'
            value = {'path': asset, 'content': text, 'encoding': encoding, 'executable': executable, 'bytes': len(content)}
        response.update(value=value, references=self._references(loop, selection))
        return response

    def call(self, name, arguments, *, base_url='', caller_run_id=None, caller_token=None):
        definitions = {d['name']: d for d in self.definitions()}
        if name not in definitions:
            raise Invalid('Unknown platform tool')
        if not isinstance(arguments, dict):
            raise Invalid('arguments must be an object')
        a = copy.deepcopy(arguments)
        arg_caller_run_id = a.pop('caller_run_id', None)
        arg_caller_token = a.pop('caller_token', None)
        if caller_run_id is not None and arg_caller_run_id is not None and arg_caller_run_id != caller_run_id:
            raise Conflict('Scoped caller identity mismatch')
        if caller_token is not None and arg_caller_token is not None and arg_caller_token != caller_token:
            raise Conflict('Scoped caller identity mismatch')
        eff_caller_run_id = caller_run_id if caller_run_id is not None else arg_caller_run_id
        eff_caller_token = caller_token if caller_token is not None else arg_caller_token
        caller_scope = self._resolve_caller_scope(eff_caller_run_id, eff_caller_token)
        contract(a, definitions[name]['inputSchema'], 'arguments')
        self._enforce_draft_only(caller_scope, name, a)
        if name == 'resources':
            action = a.pop('action', 'read')
            contract(a, _RESOURCES_SCHEMAS[action], 'arguments')
            if action == 'update_preview':
                return {'resource': shared_resources.update_preview(self.store, a['resource_id'], a['revision'], a['preview'])}
            if action == 'set':
                return {'resource': shared_resources.set_resource(self.store, a)}
            if 'resource_id' in a:
                rid = a['resource_id']
                return {'resource': shared_resources.read_resource(self.store, rid),
                        'used_by': shared_resources.referencing_loops(self.store, rid)}
            return {'resources': shared_resources.list_resources(self.store),
                    'usage': shared_resources.usage_counts(self.store)}
        from loop_anything.interfaces.work_tools import definitions as work_definitions, call as work_call
        if name in {d['name'] for d in work_definitions()}:
            return work_call(self.store, name, a, engine=self.engine, base_url=base_url)
        from loop_anything.interfaces.executor_tools import definitions as executor_definitions, call as executor_call
        if name in {d['name'] for d in executor_definitions()}:
            return executor_call(self.store, name, a)
        if name in {d['name'] for d in self.run_definitions}:
            return self._run_call(a.pop('run_id'), a.pop('token', None), name, a)
        if name == 'read_capabilities':
            from loop_anything.capabilities import discover
            return discover(a.get('capability'))
        if name == 'notifications_config':
            action = a.pop('action')
            contract(a, _NOTIFICATIONS_CONFIG_SCHEMAS[action], 'arguments')
            if action == 'read_channels':
                from loop_anything.runtime import notifications as notif_runtime
                base_ch = dict(self.store.notification_channels())
                pool = notif_runtime.available_outlets(self.store)
                base_ch.update(outlets=pool['outlets'], owner_defaults=pool['owner_defaults'], channel_configs=base_ch['channels'])
                return base_ch
            return self.store.notification_channels(a['channels'], a.get('revision'))
        if name == 'loop_config':
            action = a.pop('action')
            contract(a, _LOOP_CONFIG_SCHEMAS[action], 'arguments')
            if action in ('read_models', 'set_models'):
                from loop_anything.packaging.configuration import read_models, write_models
                if action == 'set_models':
                    return write_models(self.store, a['key'], a['models'], a.get('revision'))
                return read_models(self.store, a['key'])
            from loop_anything.packaging.configuration import read, write
            if action == 'set_config':
                return write(self.store, a['key'], a['config'], a.get('revision'))
            if bool(a.get('key')) == bool(a.get('draft_id')):
                raise Invalid('Supply exactly one key or draft_id')
            if a.get('key'):
                return read(self.store, a['key'])
            from loop_anything.packaging.configuration import template, decode, TEMPLATE
            draft = self._draft(a['draft_id'])
            asset = next((x for x in draft.get('assets', []) if x['path'] == TEMPLATE), None)
            return {'path': TEMPLATE, 'exists': asset is not None, 'revision': draft['revision'],
                    'config': decode(base64.b64decode(asset['base64'])) if asset else template(draft),
                    'scope': 'package_template', 'write_tool': 'edit_loop'}
        if name == 'check_loop':
            mode = a.pop('mode')
            contract(a, _CHECK_LOOP_SCHEMAS[mode], 'arguments')
            if mode == 'validate':
                return self._validation(self._draft(a['draft_id']))
            if mode == 'eval_cases':
                from loop_anything.packaging import replay as replay_mod
                op = a.pop('operation')
                if op == 'capture':
                    if 'run_id' not in a or 'task_id' not in a:
                        raise Invalid('capture requires run_id and task_id')
                    return replay_mod.capture_case(
                        self.store, a['run_id'], a['task_id'],
                        **{k: a[k] for k in ('execution_id', 'name', 'notes', 'tags', 'assertions', 'extra_paths', 'locked') if k in a},
                    )
                if op == 'list':
                    return replay_mod.list_cases(self.store, **{k: a[k] for k in ('loop_id', 'node_id', 'tag', 'limit', 'offset') if k in a})
                if op == 'read':
                    if 'case_id' not in a:
                        raise Invalid('read requires case_id')
                    return replay_mod.read_case(self.store, a['case_id'])
                if op == 'update':
                    if 'case_id' not in a:
                        raise Invalid('update requires case_id')
                    return replay_mod.update_case(
                        self.store, a['case_id'],
                        **{k: a[k] for k in ('name', 'notes', 'tags', 'assertions', 'extra_paths', 'locked', 'unlock') if k in a},
                    )
                if op == 'delete':
                    if 'case_id' not in a:
                        raise Invalid('delete requires case_id')
                    return replay_mod.delete_case(self.store, a['case_id'], **{k: a[k] for k in ('unlock',) if k in a})
                if op == 'list_runs':
                    return replay_mod.list_eval_runs(self.store, **{k: a[k] for k in ('loop_id', 'limit') if k in a})
                if op == 'read_run':
                    if 'eval_run_id' not in a:
                        raise Invalid('read_run requires eval_run_id')
                    return replay_mod.read_eval_run(self.store, a['eval_run_id'])
            if mode == 'replay':
                from loop_anything.packaging import replay as replay_mod
                return replay_mod.replay(self.store, **a)
            if mode == 'smoke':
                from loop_anything.packaging.runtime_smoke import runtime_smoke
                from loop_anything.packaging.configuration import installed
                from loop_anything.packaging.packages import resolve_key
                resolved_key = resolve_key(self.store, a.pop('key'))['key']
                document, root, configuration = installed(self.store.filename, resolved_key)
                return runtime_smoke(document, root, configuration=configuration['config'], database=self.store.filename, **a)
            if bool(a.get('draft_id')) == bool(a.get('key')):
                raise Invalid('Supply exactly one draft_id or key')
            document = self._draft(a['draft_id']) if a.get('draft_id') else self._installed(a['key'])
            if mode == 'test':
                from loop_anything.packaging.scenarios import run_scenarios
                return run_scenarios(document, a.get('scenarios'))
            if mode == 'validate_parameters':
                from loop_anything.runtime.implementations import check_parameters
                node = document['loop_definition']['nodes'].get(a['node_id'])
                if node is None:
                    raise Invalid('Unknown node_id')
                entry = document['implementations'].get(a['node_id'])
                ident = a.get('implementation_id', default_id(entry))
                candidate = options(entry).get(ident)
                if candidate is None:
                    raise Invalid('Select a declared implementation')
                try:
                    contract(a['parameters'], node.get('parameter_schema', {'type': 'object'}), 'Node parameters')
                    check_parameters(candidate, a['parameters'], 'Implementation parameters')
                except Invalid as exc:
                    return {'valid': False, 'errors': [str(exc)], 'implementation_id': ident}
                return {'valid': True, 'errors': [], 'implementation_id': ident}
            from loop_anything.packaging.scenarios import preview_plan
            return preview_plan(document, a['name'], a['batch_key'], a['values'], a.get('steps'), a.get('bindings'), a.get('round'))
        if name == 'manage_loop':
            action = a.pop('action')
            contract(a, _MANAGE_LOOP_SCHEMAS[action], 'arguments')
            if action == 'set_alias':
                from loop_anything.packaging.packages import set_alias
                return set_alias(self.store, a['alias'], a['key'], a.get('note', ''))
            if action == 'delete_alias':
                from loop_anything.packaging.packages import delete_alias
                return delete_alias(self.store, a['alias'])
            if action == 'list_aliases':
                from loop_anything.packaging.packages import list_aliases
                return {'aliases': list_aliases(self.store, loop_id=a.get('loop_id'))}
            if action in ('archive', 'delete'):
                if action == 'delete' and a.get('key'):
                    from loop_anything.packaging.packages import list_aliases
                    active = list_aliases(self.store, key=a['key'])
                    if active:
                        names = ', '.join(item['alias'] for item in active)
                        raise Conflict(f'Installed Loop version is referenced by active release alias(es): {names}; delete or repoint the alias first')
                from loop_anything.runtime.run_library import manage_loop
                return manage_loop(self.store, delete=action == 'delete', **a)
            draft = self._draft(a['draft_id'], a.get('revision'))
            bp, implementations = draft['loop_definition'], draft['implementations']
            from loop_anything.runtime.run_methods import published
            from loop_anything.packaging.packages import make_archive, decode_assets, install, read_archive
            if action == 'publish' and a.get('auto_version'):
                raw = make_archive({'loop_definition': bp, 'implementations': implementations, 'checks': draft.get('checks', {})}, decode_assets(draft.get('assets', [])))
                key = read_archive(raw)[2]
                if any(item['key'] == key for item in self.store.catalog()):
                    return dict(published(self.store, install(self.store, raw)), draft_id=draft['id'], revision=draft['revision'])
            if action == 'publish' and a.get('auto_version') and any(item['loop_definition']['id'] == bp['id'] and item['loop_definition']['version'] == bp['version'] for item in self.store.catalog()):
                bp['version'] = self._next_version(bp)
            raw = make_archive({'loop_definition': bp, 'implementations': implementations, 'checks': draft.get('checks', {})}, decode_assets(draft.get('assets', [])))
            if action == 'publish':
                if a.get('auto_version'):
                    draft = self.store.save_draft(bp, implementations, draft['id'], draft['revision'], draft.get('assets'), draft.get('checks'))
                return dict(published(self.store, install(self.store, raw)), draft_id=draft['id'], revision=draft['revision'])
            return {'filename': bp['id'] + '.loop.zip', 'base64': base64.b64encode(raw).decode()}
        if name == 'list_loops':
            from loop_anything.packaging.packages import list_aliases
            all_aliases = list_aliases(self.store)
            by_key = {}
            for item in all_aliases:
                by_key.setdefault(item['key'], []).append(item['alias'])
            return {'loops': [{'key': d['key'], 'loop_id': d['loop_definition']['id'], 'version': d['loop_definition']['version'], 'name': d['loop_definition'].get('name', d['loop_definition']['id']), 'archived_at': d.get('archived_at'), 'aliases': by_key.get(d['key'], [])} for d in self.store.catalog(a.get('include_archived', False))],
                    'drafts': [{'draft_id': d['id'], 'revision': d['revision'], 'loop_id': d['loop_definition']['id'], 'version': d['loop_definition']['version'], 'updated_at': d['updated_at'], 'name': d['loop_definition'].get('name'), 'archived_at': d.get('archived_at')} for d in self.store.drafts(a.get('include_archived', False))],
                    'aliases': all_aliases}
        if name == 'read_loop':
            if bool(a.get('draft_id')) == bool(a.get('key')):
                raise Invalid('Supply exactly one draft_id or key')
            loop = self._draft(a['draft_id']) if a.get('draft_id') else self._installed(a['key'])
            if a.get('key') and 'asset_path' not in a:
                from loop_anything.packaging.packages import resolve_skill
                bp = loop['loop_definition']
                bp['handbook'] = resolve_skill(self.store.filename, loop['key'], bp.get('handbook', {}))
                for node in bp['nodes'].values():
                    if 'skills' in node:
                        node['skills'] = [resolve_skill(self.store.filename, loop['key'], skill) for skill in node['skills']]
            from loop_anything.authoring_guidance import authoring_context
            if any(k in a for k in ('node_id', 'implementation_id', 'plan', 'step', 'asset_path')):
                return dict(self._read_selection(loop, a), platform_guide={'tool': 'read_capabilities', 'reference': 'references/platform-capabilities.md'})
            return {'loop': loop, 'authoring_context': authoring_context(),
                    'run_configuration': {'template_asset': 'config.example.json', 'tool': 'loop_config', 'read_action': 'read_config', 'write_action': 'set_config',
                                          'note': 'Recipient execution configuration is separate; inspect before adapting paths, Agents or services.'}}
        if name == 'acquire_run':
            from loop_anything.interfaces.agent_tasks import acquire
            return acquire(self.store, a['run_id'], a.get('task_id'))
        if name == 'start_run':
            from loop_anything.runtime.work import start_run
            return start_run(self.store, a)
        if name == 'list_runs':
            from loop_anything.runtime.run_library import list_runs
            return list_runs(self.store, **a)
        if name == 'edit_loop':
            action = a.pop('action')
            contract(a, _EDIT_LOOP_SCHEMAS[action], 'arguments')
            if action == 'create':
                bp = {'schema_version': 2, 'id': a.get('id') or uid('loop'), 'name': a['name'], 'version': '1',
                      'handbook': {'instructions': ''}, 'defaults': {}, 'records': {}, 'nodes': {}, 'plans': {}}
                return self._summary(self.store.save_draft(bp, {}), authoring=True)
            if action == 'copy':
                source = self._installed(a['key'])
                assets, checks = [], {}
                if source.get('package_key'):
                    from loop_anything.packaging.packages import load_installed, installed_assets
                    doc, root = load_installed(self.store.filename, source['key'])
                    source = dict(doc, loop_definition=source['loop_definition'])
                    assets = [{'path': n, 'base64': base64.b64encode(data).decode(), 'executable': executable}
                              for n, (data, executable) in installed_assets(doc, root).items()]
                    checks = doc.get('checks', {})
                from loop_anything.packaging.packages import effective_definition
                bp = effective_definition(source)
                if a.get('new_version'):
                    bp['version'] = self._next_version(bp)
                else:
                    bp['id'] = uid('loop')
                    bp['name'] = a.get('name', bp.get('name', bp['id']) + ' · 副本')
                    bp['version'] = '1'
                return self._summary(self.store.save_draft(bp, source['implementations'], assets=assets, checks=checks), authoring=True)
            draft = self._draft(a['draft_id'], a.get('revision'))
            before = copy.deepcopy(draft)
            bp, implementations = draft['loop_definition'], draft['implementations']
            if action == 'set_loop':
                if 'remove_records' in a:
                    from loop_anything.runtime.timeline_model import unused_records
                    removable = set(unused_records(bp))
                    if set(a['remove_records']) - removable:
                        raise Invalid('Only existing unreferenced record types can be removed')
                    for record in set(a['remove_records']):
                        del bp['records'][record]
                for field in ('name', 'version', 'description', 'defaults', 'limits', 'guide', 'fallback_node', 'global_agent_node', 'flow_agent', 'requires', 'scenarios', 'state', 'observations'):
                    if field in a:
                        bp[field] = a[field]
                if 'fallback_node' in a:
                    bp['fallback_node'] = a['fallback_node'] or None
                if 'checks' in a:
                    draft['checks'] = a['checks']
                if 'handbook' in a:
                    bp.setdefault('handbook', {})['instructions'] = a['handbook']
                if 'handbook_path' in a:
                    handbook = bp.setdefault('handbook', {})
                    if a['handbook_path']:
                        handbook['path'] = a['handbook_path']
                    else:
                        handbook.pop('path', None)
            elif action == 'put_node':
                ident = a['node_id']
                if not re.fullmatch(r'[a-zA-Z0-9_-]+', ident):
                    raise Invalid('Node ID accepts letters, numbers, underscore and hyphen')
                node = bp['nodes'].setdefault(ident, {'instructions': '', 'inputs': {}, 'outputs': {}})
                for field in ('instructions', 'description', 'readout', 'details', 'resources', 'label', 'skills', 'plan_nodes', 'routes', 'parameter_schema', 'agent_settings_schema', 'assertions'):
                    if field in a:
                        node[field] = a[field]
                for direction in ('inputs', 'outputs'):
                    if direction not in a:
                        continue
                    ports = {}
                    for port in a[direction]:
                        if not port['name'] or port['name'] in ports:
                            raise Invalid('Ports need unique nonempty names')
                        schema = port.get('schema') or ({'type': port['type']} if 'type' in port else None)
                        if schema is None:
                            raise Invalid('Each port requires type or schema')
                        check_schema(schema)
                        if direction == 'inputs':
                            ports[port['name']] = schema
                        else:
                            type_id = ident + '.' + port['name']
                            bp['records'][type_id] = schema
                            ports[port['name']] = {'record_type': type_id}
                    node[direction] = ports
                if ident == bp.get('entry'):
                    bp['seed']['inputs'] = {p: bp['seed']['inputs'].get(p, {'run': p}) for p in node['inputs']}
                    bp['seed']['outputs'] = {p: bp['seed']['outputs'].get(p, {'id': 'initial.' + p}) for p in node['outputs']}
            elif action == 'remove_node':
                ident = a['node_id']
                if ident == bp.get('entry'):
                    raise Invalid('Cannot remove the initialization node')
                if ident in (bp.get('fallback_node'), bp.get('global_agent_node')):
                    raise Invalid('Disable or change the fallback/global Agent selection before removing this node')
                if any(s['node'] == ident for plan in bp['plans'].values() for s in plan['steps'].values()):
                    raise Invalid('Remove batch steps using this node first')
                del bp['nodes'][ident]
                implementations.pop(ident, None)
                for node in bp['nodes'].values():
                    node['plan_nodes'] = [n for n in node.get('plan_nodes', []) if n != ident]
            elif action == 'set_implementation':
                node, ident = a['node_id'], a.get('implementation_id', 'default')
                if node not in bp['nodes']:
                    raise Invalid('Unknown node_id')
                from loop_anything.runtime.implementations import catalog_copy, validate_candidates
                fields = {'kind', 'command', 'observe', 'cwd', 'timeout', 'wait_timeout', 'event', 'wait', 'loop', 'prompt', 'terminal', 'agent_cli', 'model_flag', 'resume_command', 'executor', 'lifecycle', 'parameter_schema', 'label', 'description'}
                clear = set(a.get('clear', []))
                if clear - (fields - {'kind'}):
                    raise Invalid('clear names optional implementation fields')
                candidates = catalog_copy(implementations.get(node))
                created = ident not in candidates['options']
                config = copy.deepcopy(candidates['options'].get(ident, {}))
                if a.get('unbind'):
                    candidates['options'].pop(ident, None)
                    if candidates['default'] == ident:
                        candidates['default'] = None
                else:
                    if config.get('kind') and 'kind' in a and a['kind'] != config['kind'] and 'lifecycle' not in a:
                        config.pop('lifecycle', None)
                    for key in clear:
                        config.pop(key, None)
                    config.update({key: a[key] for key in fields if key in a})
                    try:
                        validate_candidates({'options': {ident: config}, 'default': ident})
                    except Invalid as exc:
                        raise Invalid(str(exc), path=['implementations', node] + (exc.path or [])) from None
                    candidates['options'][ident] = config
                    if a.get('default') is True or (created and 'implementation_id' not in a and 'default' not in a):
                        candidates['default'] = ident
                    elif a.get('default') is False and candidates['default'] == ident:
                        candidates['default'] = None
                implementations[node] = candidates
            elif action == 'put_asset':
                from loop_anything.packaging.packages import member_path
                path = member_path(a['path'])
                old = next((x for x in draft.get('assets', []) if x['path'] == path), None)
                if a.get('remove'):
                    if old is None:
                        raise Invalid('Unknown package file: ' + path)
                    draft['assets'] = [x for x in draft.get('assets', []) if x['path'] != path]
                else:
                    if 'content' not in a:
                        raise Invalid('Supply content to write, or remove=true to delete')
                    draft['assets'] = [x for x in draft.get('assets', []) if x['path'] != path] + [
                        {'path': path, 'base64': base64.b64encode(a['content'].encode('utf-8')).decode(),
                         'executable': a.get('executable', (old or {}).get('executable', False))}]
            elif action == 'put_step':
                if a['node_id'] not in bp['nodes'] or a['node_id'] == bp.get('entry'):
                    raise Invalid('A batch step must reference a declared non-entry node')
                plan = bp['plans'].setdefault(a['plan'], {'parameters': {'type': 'object'}, 'steps': {}})
                if 'plan_parameters' in a:
                    check_schema(a['plan_parameters'])
                    plan['parameters'] = a['plan_parameters']
                step = plan['steps'].setdefault(a['step'], {'inputs': {}})
                step['node'] = a['node_id']
                for field in ('inputs', 'parameters', 'after', 'each', 'implementation', 'ref', 'after_refs'):
                    if field in a:
                        step[field] = a[field]
                if 'when' in a:
                    if a['when']:
                        step['when'] = copy.deepcopy(a['when'])
                    else:
                        step.pop('when', None)
                if a.get('each') == '':
                    step.pop('each', None)
            elif action == 'remove_step':
                plan = bp['plans'][a['plan']]
                if len(plan['steps']) == 1:
                    for node_id, node in bp['nodes'].items():
                        if any(r.get('plan') == a['plan'] for r in node.get('routes', [])):
                            raise Invalid('Remove the route referencing this plan first: ' + node_id)
                for key, step in plan['steps'].items():
                    if key != a['step'] and (a['step'] in step.get('after', []) or any(s.get('from') == a['step'] for s in step['inputs'].values())):
                        raise Invalid('Reconnect dependent step first: ' + key)
                del plan['steps'][a['step']]
                if not plan['steps']:
                    del bp['plans'][a['plan']]
            elif action == 'connect_steps':
                plan = bp['plans'][a['plan']]
                source, target = plan['steps'][a['from_step']], plan['steps'][a['to_step']]
                if a['output'] not in bp['nodes'][source['node']]['outputs'] or a['input'] not in bp['nodes'][target['node']]['inputs']:
                    raise Invalid('Connection must name declared output and input ports')
                target['inputs'][a['input']] = {'from': a['from_step'], 'port': a['output']}
                if a.get('collect'):
                    target['inputs'][a['input']]['collect'] = True
            saved = self.store.save_draft(bp, implementations, draft['id'], draft['revision'], draft.get('assets'), draft.get('checks'))
            return dict(self._summary(saved), changes=self._changes(before, saved))
        raise Invalid('Unknown platform tool')
