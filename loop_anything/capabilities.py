"""Service-owned capability discovery, shared by every Agent entry point."""
import hashlib
import time
from pathlib import Path

VERSION = '0.7.0'
API_REVISION = 20
CAPABILITIES = {
    'timeline_business_state': ('Loop-defined versioned state and immutable results belong to Timeline. Atomic state/output/task commits, stable work keys, and pinned in-flight executions support transparent Run/Loop changes without schema conversion.', ['read_timeline_data', 'read_timeline', 'report_task', 'edit_tasks'], 'references/work.md'),
    'persistent_work': ('Independent Timelines with editable objective/constraints, topic tags, optional external_ref tracker URL, Loop-defined versioned business state, and shared results. Run/Loop changes (including migrating an external-push Timeline to a native Loop) preserve state and history on the same Timeline without a separate handoff table.', ['manage_timeline', 'list_timelines', 'compare_timelines', 'read_timeline', 'read_timeline_data', 'append_timeline', 'control_run', 'start_run'], 'references/work.md'),
    'observations': ('Durable platform facts drive independent Run observation views, charts, and cross-Timeline comparison curves; external Agents or scripts can also push views directly via observations(action=put_view).', ['observations', 'control_run'], 'references/observations.md'),
    'shared_resources': ('Workspace registry for external experience libraries, shared directories, and URLs. Nodes reference stable IDs; read_task, process contexts, and isolated offline replays supply the location, usage Skill, and published workbench preview.', ['resources', 'edit_loop', 'read_task'], 'references/shared-resources.md'),
    'run_facts': ('Batch per-Run facts, flexible grouping, timings, Loop-version macro efficiency comparisons (version_efficiency), Agent-to-rule route graduation hints (route_graduation_hints), and exact evidence for Agent analysis.', ['list_runs', 'read_run', 'read_task', 'read_timeline', 'read_timeline_data', 'observations', 'executors', 'append_timeline'], 'references/loop-review.md'),
    'offline_replay': ('Capture historical Agent decision points (including remote-executor cases with shared-path snapshots) into reusable per-Loop regression eval cases (supporting locked/unlock freeze protection, stored in platform SQLite, never exported into Loop packages) and replay single decision nodes against Loop drafts or installed versions (or release aliases) in an isolated throwaway database with zero external side effects (supporting local_command / agent_command central overrides without invoking remote executors), returning structured baseline-vs-candidate diffs, replay_mode, and deterministic assertion results.', ['check_loop', 'edit_loop', 'read_loop', 'read_run'], 'references/testing.md'),
    'run_library': ('Human-attributed Run library with server-side summary pagination, person counts, creation/activity date filters, and root/child browsing. manage_loop(action=archive) hides a version/draft without breaking history; manage_loop(action=delete) preserves referenced and aliased versions.', ['list_runs', 'start_run', 'control_run', 'list_loops', 'manage_loop'], 'references/run.md'),
    'release_aliases': ('Mutable release aliases (alias -> immutable pkg-... key) managed atomically via manage_loop(action=set_alias|delete_alias|list_aliases) with previous_key + swap history for instant rollback and delete protection. start_run and kind=loop child calls resolve aliases at creation time and pin the resolved immutable key + resolved_from_alias so in-flight Runs never drift.', ['manage_loop', 'list_loops', 'start_run', 'edit_loop'], 'references/run.md'),
    'meta_guardrails': ('Safety guardrails for meta-optimization Runs: frozen locked eval_cases (blocking mutations or deletes without explicit unlock=true by an authorized caller) and server-enforced draft_only execution scope (via start_run(draft_only=true) or limits.draft_only=true, inherited by child Runs/continuations and enforced over Run-scoped HTTP /runs/<run_id>/executions/<token>/api/tools and NAS ToolMailbox credentials) that permits draft edits, eval_cases capture, and offline replay while deterministically blocking publish, alias mutations, archive/delete, and locked eval_case edits/unlocks.', ['start_run', 'check_loop', 'manage_loop', 'edit_loop'], 'references/testing.md'),
    'loop_calls': ('A kind=loop node calls an installed Loop (by immutable key or release alias) on this service using loop={key,inputs,result,seed?}. Creation, key pinning, and parent linkage are atomic; the same Task reuses its child across service recovery and retries.', ['edit_loop', 'list_loops', 'read_task', 'read_run', 'read_timeline_data', 'control_run'], 'references/loop-calls.md'),
    'team_service': ('One central service owns Loop/Run state in --db storage; optional NAS --team-dir provides a shared communication mailbox (api/ and executors/). Unified clients operate the service over HTTP or nas:/// mailbox and optionally run headless receivers.', ['list_loops', 'list_runs', 'read_capabilities'], 'references/team-runtime.md'),
    'headless_execution': ('Unified clients can explicitly run a receiver via `client local` to execute Agent/command/external nodes on another machine while the central service keeps Timeline ownership and trajectory snapshots.', ['executors', 'edit_loop'], 'references/team-runtime.md'),
    'flow_agent': ('Built-in flow decisions: edit_loop(action=set_loop, flow_agent={kind:agent,command/...}) configures execution only. Explicit node routes {id,event,flow_agent:true,when?,instructions?,skill_path?} wake the controller on demand. Repeated consistent decisions surface as route_graduation_hints to graduate into deterministic rules.', ['edit_loop', 'acquire_run', 'read_timeline', 'read_task', 'edit_tasks', 'report_task', 'finish', 'check_loop'], 'references/flow-agent.md'),
    'loop_configuration': ('Separate recipient execution configuration from the shared workflow. Installed versions have a writable loop-configs/<key>.json, and start_run(config=..., agent_executor=...) applies per-Run snapshot overrides (inputs, bindings, implementations, per-node skill_addendum, flow_agent, agent_models) without mutating shared disk configuration. Agent model preferences support codex, claude, gemini, and custom CLIs (via model_flag) with LOOP_ANYTHING_DEFAULT_MODEL fallback and zero hardcoded model names.', ['loop_config', 'read_loop', 'edit_loop', 'start_run'], 'references/loop-config.md'),
    'flow_diagram': ('Agent-authored business overview and live state-machine visualization: render_flow.py saves docs/flow.md + docs/flow.html through edit_loop(action=put_asset), and both Loop views and live Runs render interactive node graphs.', ['read_loop', 'edit_loop'], 'references/flow-diagram.md'),
    'timeline_storage': ('Persistent Timeline, versioned records, execution history and atomic service-owned writes.', ['read_timeline', 'read_timeline_data', 'read_run'], 'references/run.md'),
    'task_scheduler': ('Automatic input/dependency readiness, dispatch, parallelism and pause/scope checks.', ['read_run', 'control_run'], 'references/run.md'),
    'execution_recovery': ('Persisted execution recovery and explicit handling of unknown process state.', ['read_task', 'control_run', 'edit_tasks'], 'references/build-reference.md'),
    'implementation_selection': ('Task/Run/Loop candidate selection, parameter validation and execution snapshots.', ['read_loop', 'read_task', 'edit_loop'], 'references/contracts.md'),
    'workspace_inspection': ('Built-in structure, task, result, provenance and execution-history views.', ['read_run', 'read_loop'], 'references/build-reference.md'),
    'agent_resume': ('Exact native CLI session continuation with fresh scoped credentials and immutable historical results.', ['control_run', 'read_task', 'edit_loop', 'executors'], 'references/terminal.md'),
    'agent_terminal': ('Live Agent output per execution with optional interactive CLI terminal on macOS/Linux.', ['edit_loop', 'read_task', 'executors'], 'references/terminal.md'),
    'host_service': ('Persistent local/team host service with GET /api/health liveness check and optional keep-awake protection.', [], 'references/platform-capabilities.md'),
    'authoring': ('Edit existing drafts; validate and save a usable local version; export separately.', ['list_loops', 'read_loop', 'edit_loop', 'check_loop', 'manage_loop'], 'references/build.md'),
    'parameter_contracts': ('One parameter contract for tools, UI and runtime; validates types and nested fields without coercion.', ['read_loop', 'read_task'], 'references/contracts.md'),
    'conditional_contracts': ('Schema subset with oneOf/anyOf/allOf/not, if/then/else, dependentRequired, const and union types.', ['read_capabilities', 'check_loop'], 'references/contracts.md'),
    'plans': ('Expand each, collect outputs, omit steps with when/skip, select candidates and bind parameters.', ['edit_loop', 'edit_tasks', 'read_run', 'check_loop'], 'references/build-reference.md'),
    'event_routes': ('Accepted node events atomically map results into plans; duplicate reports do not recreate tasks.', ['edit_loop', 'read_task', 'report_task', 'check_loop'], 'references/build-reference.md#event-triggered-task-generation'),
    'task_refs': ('Run-unique ref labels resolve task_ref/task_refs and after_refs into concrete record IDs and dependencies.', ['edit_loop', 'edit_tasks', 'read_run', 'check_loop'], 'references/contracts.md'),
    'record_versions': ('Task output references pin the producing revision; collected records can carry a revisions array.', ['read_run', 'read_timeline_data', 'edit_tasks'], 'references/contracts.md'),
    'task_edits': ('Preview and atomically apply ordered task additions, plan builds and edits with scope checks.', ['edit_tasks'], 'references/run.md'),
    'lifecycle': ('Pure lifecycle transition calculation with atomic Timeline state/result writes, retries and configured Agent recovery.', ['edit_loop', 'report_task', 'edit_tasks'], 'references/build-reference.md'),
    'passive_external': ('Transport-agnostic passive external callbacks: kind=external candidates with observe omitted (with or without command) enter waiting without polling, accept report_task progress/completed/failed callbacks over HTTP or NAS using (run_id, execution_id, token) with idempotent report_id and token revocation on terminal states, and support wait_timeout deadlines injecting standard timeout lifecycle events for declarative fallback or retry routes.', ['edit_loop', 'report_task', 'read_task', 'check_loop'], 'references/contracts.md'),
    'waits': ('Timer and external-event Tasks wait persistently inside Loops; no business process is needed for waiting.', ['edit_loop', 'send_event'], 'references/notifications.md'),
    'scopes': ('Restricts edits by Task ownership without blocking concurrent thinking; one active executor per Task.', ['edit_tasks', 'finish'], 'references/run.md'),
    'run_control': ('Find and start Runs, inspect task/result state, pause/resume with control_run, and resolve explicit user requests or defer tasks.', ['list_runs', 'start_run', 'read_run', 'read_timeline_data', 'control_run', 'defer_task', 'finish'], 'references/run.md'),
    'termination': ('Run ends only when explicit completion_rule or termination_signal applies.', ['control_run', 'read_run'], 'references/run.md'),
    'scenarios': ('Isolated author tests use real Engine scheduling and report transitions with supplied mock events and assertions.', ['check_loop'], 'references/testing.md'),
    'packages': ('Share definition, implementations and author Skills in one package; enforce required capabilities before installation.', ['manage_loop', 'read_capabilities'], 'references/build-reference.md'),
    'author_skills': ('Read bound author handbook and node Skills from read_loop/read_run/read_task.', ['read_loop', 'read_run', 'read_task', 'edit_loop'], 'references/build-reference.md'),
    'runtime_smoke': ('Explicit Agent startup and isolated lifecycle checks; distinct from static validation and simulated workflow tests.', ['check_loop'], 'references/build.md'),
    'external_push': ('Agent-native external push reporting (report_external tool over HTTP/NAS + POST /api/external/report) directly onto first-class Timelines with 1:1 external_key upsert, optional Agent-declared step skeletons (steps + stage auto-derivation rendered as a visual Step Progress Rail and Overview pill), heartbeat stall watchdog, unified async alerts, cross-Timeline config_diffs, client-side wrap_external.py (--steps), and structured Migration Handoff for external Agents to decompose into native Loops.', ['report_external', 'manage_timeline'], 'references/external-push.md'),
    'notifications': ('Single unified event-level notification pipeline (fault, stall, waiting_user, completed, highlight) over generic webhook or command transports (with optional contrib adapters for IM providers).', ['notify', 'notifications_config', 'send_event', 'control_run'], 'references/notifications.md'),
    'recovery_guardian': ('Opt-in per-Run fault recovery policies (agent_view, agent_tasks, agent_view_and_tasks) and an independent local recovery-guardian process that probes SQLite writability into a sidecar journal, emits deduplicated operational webhook alerts, and runs bounded read-only repair/diagnostic agents without replaying side-effecting commands.', ['start_run', 'control_run'], 'references/run.md'),
}

EXTENSION_CAPABILITIES = frozenset({
    'external_push',
    'notifications',
    'recovery_guardian',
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
    for file in sorted(p for p in root.rglob('*') if p.is_file() and p.suffix in ('.py', '.js', '.css', '.html')):
        h.update(str(file.relative_to(root)).encode())
        h.update(file.read_bytes())
    for file in sorted((platform_skill_directory() / 'scripts').glob('*.py')):
        h.update(file.name.encode())
        h.update(file.read_bytes())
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
    if bp.get('observations'):
        required.add('observations')
    if any(n.get('resources') for n in bp.get('nodes', {}).values()):
        required.add('shared_resources')
    if bp.get('state'):
        required.add('timeline_business_state')
    if any(r.get('flow_agent') for n in bp.get('nodes', {}).values() for r in n.get('routes', [])):
        required.add('flow_agent')
    implementations = dict(implementations or {})
    from loop_anything.runtime.implementations import options, validate_candidates
    for entry in implementations.values():
        validate_candidates(entry)
    if any(c.get('kind') == 'loop' for entry in (implementations or {}).values() for c in options(entry).values()):
        required.add('loop_calls')
    if any(c.get('kind') == 'external' and (not c.get('observe') or 'wait_timeout' in c)
           for entry in (implementations or {}).values() for c in options(entry).values()):
        required.add('passive_external')
    if (bp.get('limits') or {}).get('draft_only') is True:
        required.add('meta_guardrails')
    if any(c.get('executor') for entry in (implementations or {}).values() for c in options(entry).values()):
        required.add('headless_execution')
    if any(n.get('routes') for n in bp.get('nodes', {}).values()):
        required.add('event_routes')
    if bp.get('scenarios'):
        required.add('scenarios')
    steps = [s for p in bp.get('plans', {}).values() for s in p.get('steps', {}).values()]
    if any('ref' in s or 'after_refs' in s or any(isinstance(v, dict) and {'task_ref', 'task_refs'} & v.keys() for v in s.get('inputs', {}).values()) for s in steps):
        required.add('task_refs')
    sources = [v for s in steps + [bp.get('seed', {})] for v in s.get('inputs', {}).values()]
    if any(isinstance(v, dict) and 'revisions' in v for v in sources):
        required.add('record_versions')
    if any(c.get('agent_cli') or c.get('resume_command') or any('{{session_id}}' in a for a in c.get('command', [])) for entry in (implementations or {}).values() for c in options(entry).values()):
        required.add('agent_resume')
    if any(c.get('terminal') for entry in (implementations or {}).values() for c in options(entry).values()):
        required.add('agent_terminal')
    schemas = list(bp.get('records', {}).values())
    for node in bp.get('nodes', {}).values():
        schemas += list(node.get('inputs', {}).values()) + [node[k] for k in ('parameter_schema', 'agent_settings_schema') if k in node]
    schemas += [p['parameters'] for p in bp.get('plans', {}).values() if 'parameters' in p]
    schemas += [c['parameter_schema'] for entry in (implementations or {}).values() for c in options(entry).values() if 'parameter_schema' in c]
    old = {'type', 'title', 'description', 'default', 'format', 'nonempty', 'enum', 'minimum', 'maximum', 'minItems', 'maxItems', 'uniqueItems', 'properties', 'required', 'additionalProperties', 'items'}

    def extended(schema):
        if not isinstance(schema, dict):
            return True
        return 'type' not in schema or schema.get('type') == 'null' or bool(set(schema) - old) or isinstance(schema.get('type'), list) or isinstance(schema.get('additionalProperties'), dict) or any(extended(s) for s in schema.get('properties', {}).values()) or ('items' in schema and extended(schema['items']))

    if any(extended(s) for s in schemas):
        required.add('conditional_contracts')
    return sorted(required)


def require_supported(required):
    from loop_anything.runtime.model import Invalid
    if not isinstance(required, list) or any(not isinstance(s, str) for s in required):
        raise Invalid('requires must be an array of capability IDs')
    missing = set(required) - CAPABILITIES.keys()
    if missing:
        raise Invalid('This service lacks required capabilities: ' + ', '.join(sorted(missing)) + '. Upgrade the running service and read its tool catalog.')
