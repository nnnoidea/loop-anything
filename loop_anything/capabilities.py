"""Service-owned capability discovery, shared by every Agent entry point."""
import hashlib
import time
from pathlib import Path

VERSION = '0.6.19'
API_REVISION = 16
CAPABILITIES = {
    'timeline_business_state': ('Loop-defined versioned state and immutable results belong to Timeline. Atomic state/output/task commits, stable work keys, and pinned in-flight executions support transparent Run/Loop changes without schema conversion.', ['read_timeline_data','read_timeline','report_task','edit_tasks'], 'references/work.md'),
    'persistent_work': ('Independent Timelines with two editable semantic fields, topic tags, Loop-defined versioned business state, shared results, and two-level collaborative goals (subgoals, progress/result contributions, composite release candidates, and blocking needs). Run/Loop changes preserve state and execution identities without an Agent handoff workflow. Goal/constraint changes return an inspect-and-report notice without freezing or changing tasks.', ['manage_timeline','list_timelines','compare_timelines','read_timeline','read_timeline_data','append_timeline','goals','control_run','work_session','start_run'], 'references/work.md'),
    'work_waits': ('Persistent Run/Task/monitor/schedule conditions resume the exact server session, with evidence, deduplication and explicit cancellation. No business Loop required.', ['wait_for','manage_wait','work_session'], 'references/work.md'),
    'observations': ('Durable platform facts drive independent Run observation arrangements and cross-Run waits. Configure Loop defaults and opt-in method updates; publish charts and summaries on the Timeline.', ['observations','control_run'], 'references/observations.md'),
    'shared_resources': ('Workspace registry for external experience libraries, shared directories, and URLs. Nodes reference stable IDs; read_task, process contexts, and isolated offline replays supply the location and usage Skill. Agents can list/read registrations (with referencing Loops), refresh published workbench previews with evidence links via resources(action=update_preview), or register/update entries via resources(action=set) or CLI set-resource. Optional no-op-by-default MemoryProvider hooks can inject read-time memory_context and record write-time distillation events without modifying the core state machine.', ['resources','edit_loop','read_task'], 'references/shared-resources.md'),
    'shared_monitoring': ('Reusable scripts, standing and Run-associated monitor instances, and opt-in display on the user dashboard. Timestamped JSON samples distinguish errors/staleness from unmet conditions.', ['manage_monitor','read_monitor'], 'references/work.md'),
    'run_facts': ('Batch per-Run facts, flexible grouping, timings, Loop-version macro efficiency comparisons (version_efficiency), Agent-to-rule route graduation hints (route_graduation_hints), and exact evidence for Agent analysis.', ['list_runs','read_run','read_task','read_timeline','read_timeline_data','collaborate','observations','executors','append_timeline'], 'references/loop-review.md'),
    'offline_replay': ('Capture historical Agent decision points (including remote-executor cases with shared-path snapshots) into reusable per-Loop regression eval cases (stored in platform SQLite, never exported into Loop packages) and replay single decision nodes against Loop drafts or installed versions in an isolated throwaway database with zero external side effects (supporting local_command / agent_command central overrides without invoking remote executors), returning structured baseline-vs-candidate diffs, replay_mode, and deterministic assertion results.', ['check_loop','edit_loop','read_loop','read_run'], 'references/testing.md'),
    'run_library': ('Human-attributed Run library with server-side summary pagination, person counts, creation/activity date filters, root/child browsing and workflow/collaboration filtering. Local CLI profile supplies created_by; child Runs inherit it. control_run(action=submit_request, operation=update_run) edits title/attribution/archive, including ended Runs. operation=delete_run requires ended work and retains native sessions/external artifacts. manage_loop(action=archive) hides a version/draft without breaking history; manage_loop(action=delete) preserves referenced versions. No login or person-based access control.', ['list_runs','start_run','control_run','list_loops','manage_loop'], 'references/run.md'),
    'loop_calls': ('A kind=loop node calls an installed Loop on this service using loop={key,inputs,result,seed?}. Existing parameter expansion maps inputs and the child records/settings/inputs/run_id into a validated report envelope. The child uses its declared entry or the caller-specified seed Task; the parent waits without a process or Agent. Creation and parent linkage are atomic; the same Task always reuses its child across service recovery and retries. A new invocation needs a new Task. Parent/child pause and termination are independent; ancestor recursion is unsupported.', ['edit_loop','list_loops','read_task','read_run','read_timeline_data','control_run'], 'references/loop-calls.md'),
    'team_service': ('One service owns Loop/Run state in independently selected --db storage; NAS --team-dir is one communication root: api/ for platform requests, executors/ for process dispatch, and agents/ for named-agent directory/assistance/replies. The service connects that named team without automatically exposing agents; standalone dispatch and platform configuration reuse the same root link. Server storage defaults to the local platform database unless --db is explicit. Database and mailbox ownership are separately locked, and mailbox identity is bound to the platform. Unified clients operate the service over a durable nas:///mounted/team/path mailbox or HTTP and optionally receive work or run personal jobs. Install Loop Anything once with python3 install.py; client tool and client local reuse existing implementations. Operations-only clients can still use portable Skills without installing the runtime. Clients never open the team database. NAS waiting timeouts retain request IDs; unknown interrupted mutations are not replayed. Optional web UI is independent of scheduling.', ['list_loops','list_runs','read_capabilities'], 'references/team-runtime.md'),
    'headless_execution': ('The unified client can explicitly start a receiver through client local and run Agent/command/external implementations on another machine; receiving is a client capability, not a separate installation role. Select implementation.executor from executors(action=list); the service keeps Timeline ownership. Remote waiting uses durable state without occupying service command workers. Durable execution IDs prevent replay; service restart, session resume and terminal interaction retain the original call/executor. Retransmitting a persisted result never reruns the command. Known cancellation is applied before launch. Declared package scripts and Skills travel with execution requests and are cached on the receiving client; server storage need not be shared. resource_root and declared relative Skill paths locate client resources. Only explicit path fields/platform references are remapped; business text remains verbatim. No automatic reassignment on silence.', ['executors','edit_loop'], 'references/team-runtime.md'),
    'local_scheduling': ('The client local CLI supports standalone interval/one-shot time scheduling, script conditions, commands and Agent CLI execution, without a platform service or Run. Registrations retain history across machines; list/register/runtime restart never start old tasks. Explicit client local start selects IDs; use client local for local scheduling. Persisted action identity survives scheduler death; show exposes the old execution, and confirm-stopped requires its exact ID and verified stop without starting anything. Same scheduler and process/transition machinery serves personal tasks and receivers.', [], 'references/local-scheduling.md'),
    'flow_agent': ('Built-in flow decisions: edit_loop(action=set_loop, flow_agent={kind:agent,command/...}) configures execution only. Explicit node routes {id,event,flow_agent:true,when?,instructions?,skill_path?} wake the controller; no default advancement mode, extra business node or plan. It reads the shared constraints, its role-specific guidance for the triggered route, and the referenced evidence, uses existing task tools with global scope and commit-time conflict checks, and writes a full decision result. read_task exposes flow_decisions, flow_trigger and route_receipts with fired/skipped status; sessions, help waiting/resume and retries reuse normal execution. Without command/dispatch, the decision remains unclaimed until acquire_run(run_id,task_id).', ['edit_loop','acquire_run','read_timeline','read_task','edit_tasks','report_task','finish','check_loop'], 'references/flow-agent.md'),
    'loop_configuration': ('Separate recipient execution configuration from the shared workflow. Every exported package contains config.example.json. Installed versions have a writable loop-configs/<key>.json; loop_config(action=read_config|set_config) discovers and updates it without availability probes, and start_run(config=..., agent_executor=...) applies per-Run snapshot overrides (with agent_executor inherited by child Loop Runs) without mutating shared disk configuration. Inputs, candidate choices/execution settings, optional per-node skill_addendum guidance, and the existing flow Agent are applied to new Run snapshots; exports and existing Runs keep their original values. Agent model preferences apply across directly launched codex, claude, gemini, and custom CLIs (via model_flag), resolving per-node -> Loop default -> CLI flag -> LOOP_ANYTHING_DEFAULT_MODEL -> CLI native default with no hardcoded model.', ['loop_config','read_loop','edit_loop','start_run'], 'references/loop-config.md'),
    'flow_diagram': ('Agent-authored business overview: bundled Answer me with HTML renderer and template in the platform Skill. render_flow.py renders locally and optionally saves docs/flow.md + docs/flow.html through edit_loop(action=put_asset). The editor displays the saved page with a full node-details sidebar: bundled flow nodes match exact unique labels/IDs; custom HTML/SVG uses data-loop-node. No inferred business routes, background Agent, publish or Run start. Node.js 20+ is needed only for generation.', ['read_loop','edit_loop'], 'references/flow-diagram.md'),
    'machine_identity': ('On-demand local Agent registration discovery through communication(action=workspace, registered_agents=true), across known platforms, without starting them or contacting team media. Compare names/tasks before registration and ask about similar profiles; explicit duplicates are allowed and no current-chat named identity is needed. Lazy persistent full-UUID machine identity outside platform databases. communication(action=status).self and wake-up context self expose machine_id, machine_name and workspace_id of the connected platform. instance_id remains the platform routing alias. Moves and renames preserve identity; copied platforms require explicit new identity and retain old Runs as inspect-only history.', ['communication'], 'references/communication.md'),
    'cc_connect': ('One machine-level bridge connection shared by local platforms; discover configured Bots without credentials, map named Agents directly with notification_bot={project,platform}, or use cc_connect Bot references in fixed-destination outlets. No per-Bot wrapper command. No guessed configuration path. Discovery is not proof of live Bot availability.', ['notifications_config','communication'], 'references/cc-connect.md'),
    'conversation_notifications': ('The Skill client only carries originating Feishu/Lark metadata; the platform persists provenance and selects senders, and the sending adapter preserves the original session, reuses saved thread roots and calls cc-connect send directly. No Bot credential access, Feishu API lookup, membership/permission/config preflight or per-send catalog checks. Missing roots and unfamiliar session formats are passed to the bridge; Agents must not build a second probe or copy bridge secrets. Notification setup failures do not block business requests. Private replies use the entry Bot; group execution prefers the named Agent Bot in the original thread, with entry fallback only after a confirmed pre-send rejection. Nested assistance inherits provenance; explicit routes override.', ['communication','collaborate','start_run'], 'references/cc-connect.md'),
    'group_notification_priority': ('Group notices prefer the action machine outlet, then this request direct origin; with neither, record a skipped external notice. Each notice fixes its sender; unknown delivery never switches machines.', ['communication','collaborate'], 'references/communication.md'),
    'communication_context': ('Compact status and full results by default. Base keeps logs on the executor; opt-in reads return bounded pages or logs_pending. Store ordinary answers directly; use NAS file references only when shared access is known; Feishu native attachments are optional for cloud copies, with automatic fallback only for oversized inline messages. Referenced files are never automatically read, uploaded or deleted. Confirmed Base messages move to a cloud history bucket; results remain readable without automatic deletion or new client result mirrors. Successful native-session executions retain session identity instead of duplicate transcripts. Follow-ups and assistance resumes omit embedded request archives.', ['collaborate'], 'references/communication.md'),
    'standalone_collaboration': ('Built-in collaboration Loop: one Run per standalone task, event-backed result collection and same-Run follow-ups. collaborate(action=start) launches a local named coordinator or adopts a real local caller session/PID; collaborate(action=wait) resumes the exact session only after the caller exits. No caller metadata means result tracking/notification only.', ['collaborate','communication'], 'references/communication.md'),
    'confirmed_agent_directory': ('Group-exposed Agents require a user-confirmed main task description and group scope. Ask the user before task_confirmed=true; never infer confirmation. Unconfirmed members cannot accept new group work.', ['communication'], 'references/communication.md'),
    'assistance_session_resume': ('Waiting Agent tasks resume their exact native CLI session with assistance results and fresh credentials; remote work stays on the original instance/Agent and never silently starts a new conversation.', ['collaborate','control_run'], 'references/communication.md'),
    'group_notifications': ('Communication group notification bindings, per-machine outlets and one selected delivery machine, existing cc-connect outlets, durable team-transport forwarding and delivery receipts.', ['communication','notifications_config','collaborate'], 'references/communication.md'),
    'agent_communication': ('The Loop Anything client dispatches tasks to named agents. NAS joins accept the same --team-dir root, including nas:/// URLs, and use agents/ internally. Saved requests retain their exact transport; connecting another NAS root affects future work without displacing Base. Names and explicit IDs resolve against the published member directory. The dispatch wait command polls in script, returns results or timeout without cancelling requests, and needs no caller platform. Base provides readable directory/request/result views. Base transport uses native lark-cli Base v3 commands (verified with 1.0.98), exact server-side filters and native attachments; upgrade old CLI versions instead of granting bitable:app or falling back to legacy APIs. No permission preflight. All dispatch uses one explicit-target protocol; receivers persist and execute without a second source grant. NAS and Feishu Base share request/result semantics. communication(action=config, operation=team, link=...) retains team connections: enabled Base takes priority over NAS regardless of join order. Errors never trigger cross-media resubmission. Existing Runs/requests, retries and follow-ups retain their original connection; internal tables are managed automatically. Receiving platforms retain execution dedup, source-Run scope, event waiting, exact native-session resume, notifications and addressed dispatch. Ordinary sessions are not automatically exposed.', ['communication','collaborate'], 'references/communication.md'),
    'timeline_storage': ('Persistent Timeline, versioned records, execution history and atomic service-owned writes.', ['read_timeline','read_timeline_data','read_run'], 'references/run.md'),
    'task_scheduler': ('Automatic input/dependency readiness, dispatch, parallelism and pause/scope checks.', ['read_run','control_run'], 'references/run.md'),
    'execution_recovery': ('Persisted execution recovery and explicit handling of unknown process state.', ['read_task','control_run','edit_tasks'], 'references/build-reference.md'),
    'implementation_selection': ('Task/Run/Loop candidate selection, parameter validation and execution snapshots.', ['read_loop','read_task','edit_loop'], 'references/contracts.md'),
    'workspace_inspection': ('Built-in structure, task, result, provenance and execution-history views.', ['read_run','read_loop'], 'references/build-reference.md'),
    'agent_resume': ('Task result buttons and exact native CLI session continuation, fresh scoped credentials, immutable historical results; explicit user resume action.', ['control_run','read_task','edit_loop','executors'], 'references/terminal.md'),
    'agent_terminal': ('Live Agent output per execution; successful resumable native sessions keep their identity instead of duplicate transcripts, optional interactive CLI terminal on macOS/Linux, same process and task ownership; finish closes an interactive session.', ['edit_loop','read_task','executors'], 'references/terminal.md'),
    'host_service': ('Persistent local host service, supported keep-awake and macOS background management. GET /api/health provides an optional credential-free HTTP liveness response with service name/version; no external validation or business work. Plain HTTP needs no certificates; an HTTPS proxy requires caller-side curl -k to skip verification.', [], 'references/platform-capabilities.md'),
    'authoring': ('Edit existing drafts; validate and save a usable local version; export separately.', ['list_loops','read_loop','edit_loop','check_loop','manage_loop'], 'references/build.md'),
    'parameter_contracts': ('One parameter contract for tools, UI and runtime; validates types and nested fields without coercion or injecting defaults.', ['read_loop','read_task'], 'references/contracts.md'),
    'conditional_contracts': ('Schema subset with oneOf/anyOf/allOf/not, if/then/else, dependentRequired, const and union types. Unsupported keywords are rejected.', ['read_capabilities','check_loop'], 'references/contracts.md'),
    'plans': ('Expand each, collect outputs, omit steps with when/skip, select candidates and bind parameters.', ['edit_loop','edit_tasks','read_run','check_loop'], 'references/build-reference.md'),
    'event_routes': ('Accepted node events atomically map results into plans; duplicate reports do not recreate tasks.', ['edit_loop','read_task','report_task','check_loop'], 'references/build-reference.md#event-triggered-task-generation'),
    'task_refs': ('Run-unique ref labels resolve task_ref/task_refs and after_refs into concrete record IDs and dependencies, including across routes.', ['edit_loop','edit_tasks','read_run','check_loop'], 'references/contracts.md'),
    'record_versions': ('Task output references pin the producing revision; collected records can carry a revisions array for mixed versions.', ['read_run','read_timeline_data','edit_tasks'], 'references/contracts.md'),
    'task_edits': ('Preview and atomically apply ordered task additions, plan builds and edits with execution identity and scope checks.', ['edit_tasks'], 'references/run.md'),
    'lifecycle': ('Pure lifecycle transition calculation with atomic Timeline state/result writes; unchanged report contracts, external submission/observation, retries and configured Agent recovery.', ['edit_loop','report_task','edit_tasks'], 'references/build-reference.md'),
    'waits': ('Timer and external-event Tasks wait persistently; no business process is needed for waiting.', ['edit_loop','send_event'], 'references/notifications.md'),
    'notifications': ('Named local outlets, questions/replies, delivery receipts and visible waiting configuration.', ['notify','notifications_config','send_event','control_run'], 'references/notifications.md'),
    'scopes': ('Task ancestry permissions without long-lived planning exclusion, same-Task execution claims, acquire/finish identity lifecycle, immutable past results.', ['read_timeline','finish','read_task','acquire_run','control_run'], 'references/run.md'),
    'run_control': ('Find and start Runs, inspect task/result state, pause/resume with control_run, and resolve explicit user requests or defer tasks. Hooks in control_run(action=change_settings) can pause/notify before, after or at a lifecycle transition.', ['list_runs','start_run','read_run','read_timeline_data','control_run','defer_task','finish'], 'references/run.md'),
    'termination': ('Run ends only when explicit completion_rule or termination_signal applies. Task completion alone does not end a Run.', ['control_run','read_run'], 'references/run.md'),
    'scenarios': ('Isolated author tests use real Engine scheduling and report transitions with supplied mock events and assertions; never execute commands, Agent models or notification transports.', ['check_loop'], 'references/testing.md'),
    'packages': ('Share definition, implementations and author Skills in one package; enforce required capabilities before installation.', ['manage_loop','read_capabilities'], 'references/build-reference.md'),
    'author_skills': ('Read bound author handbook and node Skills from read_loop/read_run/read_task; package assets retain relative references.', ['read_loop','read_run','read_task','edit_loop'], 'references/build-reference.md'),
    'runtime_smoke': ('Explicit Agent startup and isolated lifecycle checks; distinct from static validation and simulated workflow tests.', ['check_loop'], 'references/build.md'),
}

EXTENSION_CAPABILITIES = frozenset({
    'work_waits',
    'shared_monitoring',
    'local_scheduling',
    'machine_identity',
    'cc_connect',
    'conversation_notifications',
    'group_notification_priority',
    'communication_context',
    'standalone_collaboration',
    'confirmed_agent_directory',
    'assistance_session_resume',
    'group_notifications',
    'agent_communication',
    'notifications',
})

CAPABILITY_TIERS = {
    name: ('extension' if name in EXTENSION_CAPABILITIES else 'core')
    for name in CAPABILITIES
}


def capability_tier(name):
    return CAPABILITY_TIERS[name]


def _source_build():
    from loop_anything.paths import platform_skill_directory
    root = Path(__file__).parent
    h = hashlib.sha256()
    for file in sorted(p for p in root.rglob('*') if p.is_file() and p.suffix in ('.py','.js','.css','.html')):
        h.update(str(file.relative_to(root)).encode());h.update(file.read_bytes())
    for file in sorted((platform_skill_directory() / 'scripts').glob('*.py')):
        h.update(file.name.encode());h.update(file.read_bytes())
    return h.hexdigest()[:16]


LOADED_BUILD = _source_build()
_SOURCE_BUILD_CACHE = (0.0, None, '')
_SOURCE_BUILD_TTL = 5.0


def _cached_source_build():
    global _SOURCE_BUILD_CACHE
    now = time.monotonic()
    expires_at, cached_fn, cached_val = _SOURCE_BUILD_CACHE
    if cached_val and cached_fn is _source_build and now < expires_at:
        return cached_val
    current = _source_build()
    _SOURCE_BUILD_CACHE = (now + _SOURCE_BUILD_TTL, _source_build, current)
    return current


def service_info():
    current = _cached_source_build()
    return {'version': VERSION, 'api_revision': API_REVISION, 'build': LOADED_BUILD,
            'source_build': current, 'restart_required': current != LOADED_BUILD,
            'capabilities': list(CAPABILITIES),
            'capability_tiers': dict(CAPABILITY_TIERS)}


def discover(capability=None):
    from loop_anything.runtime.model import Invalid, SCHEMA_KEYWORDS
    if capability is not None and capability not in CAPABILITIES:
        raise Invalid('Unknown capability: ' + capability)
    from loop_anything.authoring_guidance import authoring_context, mechanism_details, patterns_for
    names = [capability] if capability else CAPABILITIES
    return dict(service_info(), guide={name: {'tier': CAPABILITY_TIERS[name], 'description': CAPABILITIES[name][0], 'tools': CAPABILITIES[name][1],
                                             'reference': CAPABILITIES[name][2], **mechanism_details(name)} for name in names},
                authoring_context=authoring_context(), patterns=patterns_for(capability),
                schema_keywords=sorted(SCHEMA_KEYWORDS), schema_dialect='Loop JSON Schema subset v2; format is an annotation, not an existence or format validator')


def required_capabilities(bp, implementations=None):
    required = set(bp.get('requires', []))
    if bp.get('observations'):required.add('observations')
    if any(n.get('resources') for n in bp.get('nodes', {}).values()):required.add('shared_resources')
    if bp.get('state'):required.add('timeline_business_state')
    if any(r.get('flow_agent') for n in bp.get('nodes', {}).values() for r in n.get('routes', [])):
        required.add('flow_agent')
    implementations = dict(implementations or {})
    from loop_anything.runtime.implementations import options, validate_candidates
    for entry in implementations.values():validate_candidates(entry)
    if any(c.get('kind')=='loop' for entry in (implementations or {}).values() for c in options(entry).values()):required.add('loop_calls')
    if any(c.get('executor') for entry in (implementations or {}).values() for c in options(entry).values()):required.add('headless_execution')
    if any(c.get('dispatch') for entry in (implementations or {}).values() for c in options(entry).values()):required.add('agent_communication')
    if any(n.get('routes') for n in bp.get('nodes', {}).values()):required.add('event_routes')
    if bp.get('scenarios'):required.add('scenarios')
    steps = [s for p in bp.get('plans', {}).values() for s in p.get('steps', {}).values()]
    if any('ref' in s or 'after_refs' in s or any(isinstance(v,dict) and {'task_ref','task_refs'} & v.keys() for v in s.get('inputs',{}).values()) for s in steps):
        required.add('task_refs')
    sources = [v for s in steps + [bp.get('seed', {})] for v in s.get('inputs',{}).values()]
    if any(isinstance(v,dict) and 'revisions' in v for v in sources):required.add('record_versions')
    if any(c.get('agent_cli') or c.get('resume_command') or any('{{session_id}}' in a for a in c.get('command',[])) for entry in (implementations or {}).values() for c in options(entry).values()):required.add('agent_resume')
    if any(c.get('terminal') for entry in (implementations or {}).values() for c in options(entry).values()):required.add('agent_terminal')
    schemas = list(bp.get('records', {}).values())
    for node in bp.get('nodes', {}).values():
        schemas += list(node.get('inputs', {}).values()) + [node[k] for k in ('parameter_schema','agent_settings_schema') if k in node]
    schemas += [p['parameters'] for p in bp.get('plans',{}).values() if 'parameters' in p]
    schemas += [c['parameter_schema'] for entry in (implementations or {}).values() for c in options(entry).values() if 'parameter_schema' in c]
    old = {'type','title','description','default','format','nonempty','enum','minimum','maximum','minItems','maxItems','uniqueItems','properties','required','additionalProperties','items'}
    def extended(schema):
        if not isinstance(schema,dict):return True
        return 'type' not in schema or schema.get('type') == 'null' or bool(set(schema)-old) or isinstance(schema.get('type'),list) or isinstance(schema.get('additionalProperties'),dict) or any(extended(s) for s in schema.get('properties',{}).values()) or ('items' in schema and extended(schema['items']))
    if any(extended(s) for s in schemas):required.add('conditional_contracts')
    return sorted(required)


def require_supported(required):
    from loop_anything.runtime.model import Invalid
    if not isinstance(required,list) or any(not isinstance(s,str) for s in required):raise Invalid('requires must be an array of capability IDs')
    missing = set(required)-CAPABILITIES.keys()
    if missing:raise Invalid('This service lacks required capabilities: ' + ', '.join(sorted(missing)) + '. Upgrade the running service and read its tool catalog.')
