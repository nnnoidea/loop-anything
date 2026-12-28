# Platform capabilities and author responsibilities

Generated from platform capability definitions. The running service read_capabilities is authoritative; pass capability to read relevant mechanisms and composition examples on demand.

## How capabilities shape a Loop

During design discussion, proactively select features relevant to the user goal that affect work organization. Explain a possible structure and its benefit; users need not know platform features beforehand. Use this table as needed, not as a checklist. Continue when an existing design fits; do not recite every feature or add checks/confirmation steps.

| Clue in the user goal | Available capability | Design suggestion | Details on demand |
| --- | --- | --- | --- |
| An existing Skill needs situational next-step decisions | Natural-language flow decisions alongside deterministic rules | Separate long work/waits, encode known transitions, and let a flow agent handle uncertain decisions. Gradually graduate repeated consistent choices into deterministic routes via route_graduation_hints. | [Flow agent](flow-agent.md) |
| A reusable Loop already handles part of the work | Nodes can call existing Loops | Configure target, inputs, and result mapping; the platform creates a child Run, waits, and returns results without custom startup/polling scripts. | [Loop calls](loop-calls.md) |
| Long training, queues, or external results | Agents appear only when judgment is needed | Separate planning, automatic execution/waiting, and analysis. Use polling `command` + `observe` or passive callbacks (`observe` omitted + `report_task` + optional `wait_timeout` -> `timeout` route), then advance to the next decision. | [Lifecycle/observation](#lifecycle), [passive external](#passive_external), [durable waits](#waits) |
| Experiment counts, branches, or next rounds depend on results | Results can generate later Tasks | Define reusable templates. Agents submit round parameters; the platform expands work and aggregates results. Explicit conditions determine another round or completion. | [Event routes](#event_routes), [plans](#plans), [termination](#termination) |
| Work spans days, sessions, or entry points | Business state persists independently of chat | Divide long work into stages and persist goals/progress/results in Timeline; later agents read current facts to continue. | [Storage](#timeline_storage), [recovery](#execution_recovery) |
| Different tools, compute, or machine environments | Mix execution methods in one Loop | Divide by responsibility/resource: run cluster scripts on compute hosts and route Agent nodes to personal devboxes via headless client receivers (`agent_executor`). | [Candidates](#implementation_selection), [executors](#headless_execution) |
| A team shares a central server or NAS | One central server and lightweight clients | The server keeps state machines, Timelines, and trajectories; most teammates use the stdlib Skill + central web UI, and start headless receivers only where compute/Agents run. | [Team service](#team_service), [execution](#headless_execution) |
| Multiple specialties, stage-specific methods, or a long handbook | Separate Loop and node Skills/instructions | Share objectives and constraints. Give each node its own method and the routing Agent its next-step policy. Customize per team with `skill_addendum` instead of forking. | [Author Skills](#author_skills), [Loop config](loop-config.md) |
| Multiple Loops consult the same reference or knowledge base | Shared resources | Register the resource once (location + Skill + preview), then declare its ID on the nodes that can benefit from it. | [Shared resources](shared-resources.md) |
| Existing external Agents or scripts | External Agent push, step skeleton & Migration Handoff | Push status, optional Agent-declared `steps` (visual Step Progress Rail), rounds, config, and metrics onto first-class Timelines via `report_external` (HTTP or NAS) or `scripts/wrap_external.py --steps`, then decompose into a real modular native Loop on the same Timeline via Migration Handoff. | [External push](external-push.md) |
| Need to verify Skill/route edits safely or run automated meta-optimization | Offline A/B replay, frozen eval cases & `draft_only` guardrails | Capture and lock (`locked: true`) regression `eval_cases`, run isolated baseline-vs-candidate A/B `replay`, and restrict meta-optimization Runs with `draft_only: true` so Agents iterate on drafts without publishing, mutating aliases, or altering locked benchmarks. | [Testing & replay](testing.md), [Meta guardrails](#meta_guardrails), [Loop review](loop-review.md) |
| Teams want stable release pointers with safe promotion and rollback | Published Loop release aliases | Point mutable aliases (`alias -> immutable pkg-...`) via `manage_loop(action="set_alias")` with instant rollback via `previous_key`; `start_run` and `kind="loop"` child calls pin the resolved key at creation so in-flight Runs never drift. | [Release aliases](#release_aliases), [Run guide](run.md) |
| Research/debugging reveals new information or direction | Revise future work during a Run | Preserve existing facts/results and adjust future Tasks, parameters, or dependencies. The first plan need not enumerate every path. | [Task edits](#task_edits), [Run control](#run_control) |

Respect actual integration prerequisites: external systems need submit/query scripts or event callbacks; dynamic work needs templates/routes/completion conditions; client receivers must be explicitly started and bound; exact resumption needs native session IDs and commands. Timeline business state does not restore arbitrary chat context. The platform waits between short queries, without resident agent/script polling loops.

For "keep running experiments," suggest "propose parameters -> expand experiments -> platform waits for training -> agent analyzes -> choose the next round from results." For a one-off summary of existing results, handle that task without inventing loops or waits.

Organize instructions by responsibility and read on demand to reduce irrelevant context and conflicting instructions. Loading every node Skill at once loses this benefit. Keep shared rules at Loop level and reference them from nodes. Clear short instructions need no split; do not require a new Skill per node, add nodes solely to shorten files, or promise zero context drift.

## Mechanism details

Read the relevant mechanism when implementing a design. activation=automatic means platform-managed; declared/configured requires author declarations or user configuration; operator requires an explicit operation.

## timeline_business_state

- Activation: configured
- Platform handles: Owns stable Timeline business records, immutable results, atomic decisions and work bindings across Runs.
- Author provides: Define business state in the Loop; optionally declare type summaries for display. Read current state and commit state plus task operations in report_task. Reuse work_key for one experiment and after_work for its dependent steps.
- Configuration: `Loop.state`, `report_task.envelope.state/operations`, `edit_tasks(action=build_plan).work_key`, `edit_tasks(action=add_task).after_work`
- Limits: The current Run plans work; retained original executions may finish their state/result report. Business meaning and validation belong to the Loop. Read business state through read_timeline/read_timeline_data as needed. Summaries do not replace full evidence.
- Tools: read_timeline_data, read_timeline, report_task, edit_tasks
- Reference: [references/work.md](work.md)

## persistent_work

- Activation: operator
- Platform handles: Persists independent Timelines with editable objective/constraints, topic tags (auto-grouped by project:* in workbench), optional external_ref tracker links, Loop-defined business state, and shared results. Run/Loop changes (including L0->L1 upgrades) preserve state and history on the same Timeline without a handoff workflow.
- Author provides: Define Loop-owned state and optional Loop.state display metadata. Use read_timeline/read_timeline_data; completed report envelopes can atomically commit state and task operations. Use tags and optional external_ref to connect Timelines with existing team trackers. Use stable work_key for experiments. Keep startup request IDs and follow edit notices.
- Configuration: `manage_timeline(action=create/update/set_tags/set_external_ref)`, `start_run.timeline_id/continue_run_id`, `list_timelines`, `compare_timelines`
- Limits: No automatic task freeze or rearrangement. Routine multi-Run sharing is outside the current scope.
- Tools: manage_timeline, list_timelines, compare_timelines, read_timeline, read_timeline_data, append_timeline, control_run, start_run
- Reference: [references/work.md](work.md)

## observations

- Activation: operator
- Platform handles: Hot-add observations without modifying scoring nodes, or accept direct Agent-pushed summary/chart views via observations(action=put_view). Read saved charts, live sparklines, and cross-Timeline comparison curves.
- Author provides: Push views directly from an external Agent or node script via observations(action=put_view, run_id=..., name=..., view={...}), or register automated pull observations via control_run(action=update_method) / edit_loop(action=set_loop).
- Configuration: `observations(action=read/put_view/refresh)`, `control_run(action=update_method)`
- Limits: Run-local overrides follow existing work on its original platform.
- Tools: observations, control_run
- Reference: [references/observations.md](observations.md)

## shared_resources

- Activation: declared
- Platform handles: Resolves shared resource IDs from the workspace directory and makes their location and usage Skill available to referencing tasks (including isolated offline replays), while displaying referencing Loops and clickable evidence previews in the workbench.
- Author provides: Register external experience libraries or shared docs with resources(action=set) or CLI set-resource. Attach IDs to decision/summary nodes via edit_loop(action=put_node).resources. After writing new lessons into an external library, call resources(action=update_preview) with timeline_id or compare links so the workbench preview stays current.
- Configuration: `resources(action=read/update_preview/set)`, `edit_loop(action=put_node).resources`, `read_task.resources`
- Limits: A registration is metadata; the platform does not host or mutate external files. The execution machine needs access to registered paths or URLs. Offline replays receive resource metadata read-only and block resources mutations.
- Tools: resources, edit_loop, read_task
- Reference: [references/shared-resources.md](shared-resources.md)

## run_facts

- Activation: operator
- Platform handles: Projects compact facts for selected Runs, computes counts and timings, aggregates Loop-version macro efficiency (version_efficiency), and detects repeated consistent Agent routing decisions ready to graduate into deterministic rules (route_graduation_hints).
- Author provides: Follow the selected Runs from dispatch to outcome. Inspect recorded Agent actions for behavior claims, including successful attempts. Review version_efficiency and route_graduation_hints in the Loop Evolution view or via read_run(view=facts, source=runs); save conclusions using ordinary Timeline entries.
- Configuration: `list_runs`, `read_run(view=facts/attempt)`, `append_timeline`
- Limits: Run selection uses creation or activity dates. Attempt versions follow the executed method. Missing times stay unknown; external turnaround includes queueing.
- Tools: list_runs, read_run, read_task, read_timeline, read_timeline_data, observations, executors, append_timeline
- Reference: [references/loop-review.md](loop-review.md)

## offline_replay

- Activation: operator
- Platform handles: Freezes point-in-time historical decision snapshots (Timeline state, results, entries, observations, resolved inputs, and historical baseline outputs/planned tasks) into reusable eval cases (supporting locked freeze protection) and replays a single Agent decision node against a Loop draft, installed version, or release alias in an isolated throwaway store without touching live Runs, submitting external jobs, or delivering external notifications.
- Author provides: Capture failed or notable historical Agent decisions with check_loop(mode=eval_cases, operation=capture, locked=...) into a reusable regression suite, iterate on the draft Skill/prompt/node, and run check_loop(mode=replay) across individual cases or the entire suite (or dry_run=true for zero-token prompt inspection) to compare baseline vs candidate decisions.
- Configuration: `check_loop(mode=eval_cases)`, `check_loop(mode=replay)`
- Limits: Replays run only the selected local Agent decision node (supporting local_command/agent_command central overrides for remote-executor cases); downstream planned tasks are recorded as structured planned_tasks rather than executed. Eval cases remain in the platform database and are not bundled into exported Loop ZIPs.
- Tools: check_loop, edit_loop, read_loop, read_run
- Reference: [references/testing.md](testing.md)

## run_library

- Activation: operator
- Platform handles: Server-side paginated summaries by person, Loop, status, and dates; meaningful progress updates activity, and child Runs inherit attribution. Archival preserves history; deletion protects references, active release aliases, and live executions.
- Author provides: Set the caller's name once and pass created_by on creation. Query with filters/next_offset; use control_run(action=submit_request, operation=update_run/delete_run) to change title, attribution, archival or delete ended Runs.
- Configuration: `call.py profile --name`, `start_run.created_by`, `list_runs`, `control_run(action=submit_request)`, `manage_loop(action=archive/delete)`
- Limits: Attribution is not an account or permission boundary. Reads/unchanged polling do not refresh activity. Deletion leaves native sessions and external artifacts. Archive referenced Loop versions instead of deleting them.
- Tools: list_runs, start_run, control_run, list_loops, manage_loop
- Reference: [references/run.md](run.md)

## release_aliases

- Activation: operator
- Platform handles: Persists mutable release aliases (alias -> immutable pkg-... key) in SQLite with atomic updates, previous_key + bounded swap history for instant rollback, and delete protection on aliased versions. start_run and kind=loop child calls resolve aliases at creation time and pin the resolved immutable key + resolved_from_alias on the Run.
- Author provides: Publish immutable Loop versions as usual, then bind/promote/roll back named aliases via manage_loop(action=set_alias/delete_alias/list_aliases). Callers launch Runs or child Loops by alias:<name> or alias name without risking mid-Run drift.
- Configuration: `manage_loop(action=set_alias/delete_alias/list_aliases)`, `start_run.key/alias`, `implementations.*.loop.key`, `list_loops.aliases`
- Limits: Alias names match [a-zA-Z0-9][a-zA-Z0-9._-]{0,63}, never start with pkg-, cannot target archived or nonexistent keys, and never mutate already-running Runs when repointed.
- Tools: manage_loop, list_loops, start_run, edit_loop
- Reference: [references/run.md](run.md)

## meta_guardrails

- Activation: configured/operator
- Platform handles: Protects frozen eval_cases (locked=true) against mutation or deletion unless explicit unlock=true is supplied by an authorized caller, and enforces opt-in draft_only execution scope server-side over Run-scoped HTTP routes (/runs/<run_id>/executions/<token>/api/tools) and NAS ToolMailbox caller credentials (inherited automatically by child Runs and continuations).
- Author provides: Mark canonical benchmark cases locked=true on capture/update, and launch meta-optimization Runs with start_run(draft_only=true) or limits.draft_only=true so dispatched Agents iterate freely on drafts and offline replays while humans review and promote releases.
- Configuration: `check_loop(mode=eval_cases, locked/unlock)`, `start_run.draft_only`, `Loop.limits.draft_only`
- Limits: Under draft_only=true, manage_loop(publish/set_alias/delete_alias/archive/delete), locked eval_case edits/deletes, unlock=true, and spawning non-draft_only child Runs are rejected with Conflict. Capturing new eval_cases and editing drafts remain allowed.
- Tools: start_run, check_loop, manage_loop, edit_loop
- Reference: [references/testing.md](testing.md)

## loop_calls

- Activation: declared
- Platform handles: Creates and links child Runs (resolving release aliases at launch time and pinning the resolved immutable key), starts their own entry or the caller-specified seed Task, durably waits in the parent node, and validates returned results. Recovery/retry reuses the same child Run.
- Author provides: Choose an installed Loop (immutable key or release alias) on this service and declare loop.key, input and result mappings. For a target without an entry, supply its first Task in loop.seed.
- Configuration: `edit_loop(action=set_implementation).loop`, `read_task.execution_state.child_run_id`, `read_run.parent_call`
- Limits: One Task maps to one child Run; new execution requires a new call Task. Parent/child pause or terminate separately; the child uses its own completion conditions. Ancestor-recursive calls (including via aliases) are unsupported.
- Tools: edit_loop, list_loops, read_task, read_run, read_timeline_data, control_run
- Reference: [references/loop-calls.md](loop-calls.md)

## team_service

- Activation: configured
- Platform handles: One central server persists team Loops, Runs, and state machines. --db selects its storage independently of the optional NAS --team-dir mailbox (api/ and executors/). Clients operate it over HTTP or nas:/// mailbox and optionally run headless receivers; the server web UI is optional.
- Author provides: Install once with python3 install.py. Configure team operation after installation: select server storage with --db and optional NAS root with --team-dir. Most teammates can connect directly via the portable stdlib Skill (call.py) and central web UI without installing the platform locally.
- Configuration: `serve --team-dir`, `serve --no-web`, `client tool`, `call.py --url`, `call.py result`
- Limits: Only one service opens the database; a separate mailbox lock prevents different databases from consuming one directory. Platform data must be preserved when moving machines; NAS messages alone are not a backup. Validate real NAS locking behavior in deployment.
- Tools: list_loops, list_runs, read_capabilities
- Reference: [references/team-runtime.md](team-runtime.md)

## headless_execution

- Activation: configured
- Platform handles: Unified clients can run a headless receiver via `client local` to execute assigned Agent/command/external processes on another machine while caching declared package assets locally. The central service retains state machine ownership, Timeline state, and trajectory snapshots.
- Author provides: Use `client local` to register and explicitly start a receiver (`accept_kinds` optionally restricts to `["agent"]` on personal devboxes). Discover IDs with `executors(action=list)` and bind via `implementation.executor` or per-Run `start_run(agent_executor=...)`.
- Configuration: `client local --root register/start`, `executors(action=list/read_call/confirm_stopped)`, `implementation.executor`, `start_run.agent_executor`
- Limits: Disconnection does not reassign/restart work. A restarted service reconnects to the original call; a restarted receiver does not replay accepted commands with unknown outcomes. Native session history must remain accessible on the original executor.
- Tools: executors, edit_loop
- Reference: [references/team-runtime.md](team-runtime.md)

## flow_agent

- Activation: declared
- Platform handles: Built-in flow decisions awaken on explicit event routes, reusing execution, sessions, wait/resume, and Timeline writes without extra authored flow nodes. Repeated consistent decisions surface automatically in route_graduation_hints.
- Author provides: At build time, declare the event and question for each decision. For remaining cases, use a condition complementary to the fixed plan routes. Put the next-step question and evidence criteria in the decision route's instructions or its bound skill_path. Configure its executor separately.
- Configuration: `Loop.flow_agent`, `nodes.*.routes.flow_agent`, `read_task.flow_decisions`, `edit_tasks/report_task/finish`
- Limits: Configuring an executor alone does not trigger it. Without a matching route no agent is called. Decisions can arrange work across the Run. All matching routes fire. Read fired/skipped receipts and reuse tasks that the rules already created.
- Tools: edit_loop, acquire_run, read_timeline, read_task, edit_tasks, report_task, finish, check_loop
- Reference: [references/flow-agent.md](flow-agent.md)

## loop_configuration

- Activation: configured
- Platform handles: Ships config.example.json; recipient overrides persist separately, are snapshotted for new Runs, and survive retry/restart; start_run.config and start_run.agent_executor layer per-Run snapshot overrides (routing unbound Agent nodes/flow_agent and propagating agent_executor to child Loop Runs) without mutating shared disk configuration. Supports codex, claude, gemini, and custom CLIs (model_flag) with LOOP_ANYTHING_DEFAULT_MODEL fallback.
- Author provides: Expose paths/services as startup inputs with documented templates. Recipients use loop_config(action=read_config/set_config/read_models/set_models) and explicit bindings after adding local candidates, or start_run(config=..., agent_executor=...) for per-Run isolation.
- Configuration: `config.example.json`, `loop_config(action=read_config/set_config/read_models/set_models)`, `start_run.config/agent_executor`
- Limits: Does not change nodes/routes/lifecycles/Skills, probe availability, or rewrite hardcoded paths. Existing Runs ignore later configuration changes.
- Tools: loop_config, read_loop, edit_loop, start_run
- Reference: [references/loop-config.md](loop-config.md)

## flow_diagram

- Activation: author-maintained
- Platform handles: Ships ready-made drawing components/templates in the Skill and renders both Loop topology diagrams and live Run state-machine flow canvases showing deterministic routes vs on-demand flow_agent edges.
- Author provides: After initial construction or changes to nodes, branches, loops, or task generation, draw every defined node, including optional/fallback branches. Do not replace actual nodes with summary boxes; compare against the node list and preview before saving.
- Configuration: `scripts/render_flow.py`, `assets/flow.md`, `docs/flow.md`, `docs/flow.html`, `edit_loop(action=put_asset)`
- Limits: Offline static rendering requires Node.js 20+; viewing diagrams and live Run state-machine canvases in the browser does not.
- Tools: read_loop, edit_loop
- Reference: [references/flow-diagram.md](flow-diagram.md)

## timeline_storage

- Activation: automatic
- Platform handles: Persists Runs, Tasks, attempts, versioned results, events, and history; formal writes share a database transaction.
- Author provides: Define business-result schemas and report facts through official tools.
- Configuration: `nodes.*.outputs`, `records`, `report_task.envelope`
- Limits: External side effects are outside local transactions; the platform cannot provide exactly-once submission for an external service.
- Tools: read_timeline, read_timeline_data, read_run
- Reference: [references/run.md](run.md)

## task_scheduler

- Activation: automatic
- Platform handles: Checks inputs/after dependencies, pause points, implementation selection, and scope, then dispatches ready Tasks.
- Author provides: Declare Tasks, sources, and dependencies; configure routes when successors should be generated automatically.
- Configuration: `plans.*.steps.*.inputs`, `plans.*.steps.*.after`, `nodes.*.routes`
- Limits: Dependency edges advance existing Tasks only; missing business work is not inferred by default.
- Tools: read_run, control_run
- Reference: [references/run.md](run.md)

## execution_recovery

- Activation: automatic
- Platform handles: Recovers persisted execution state after restart, preserves retry/observation identities, and exposes processes/identities whose stopping cannot be confirmed.
- Author provides: Make submission/observation recoverable, investigate unknown external effects, and confirm old processes stopped when needed.
- Configuration: `implementations.*.observe`, `implementations.*.lifecycle`, `control_run`
- Limits: Unknown process status is not safe completion. External idempotency and identity resolution belong to adapters.
- Tools: read_task, control_run, edit_tasks
- Reference: [references/build-reference.md](build-reference.md)

## implementation_selection

- Activation: declared
- Platform handles: Selects Task override, then Run binding, then Loop default; validates node/candidate parameters and preserves execution snapshots.
- Author provides: Provide real candidates, parameter contracts, and entries; determine automatic-stage parameters when scheduling.
- Configuration: `implementations`, `settings.bindings`, `Task.implementation`, `Task.parameters`
- Limits: The platform does not inject default parameters, generate business commands, or repair execution environments.
- Tools: read_loop, read_task, edit_loop
- Reference: [references/contracts.md](contracts.md)

## workspace_inspection

- Activation: automatic
- Platform handles: Provides Loop structure, dependencies, live state-machine Run canvases, task results, input provenance, execution history, cross-Timeline config diff comparison, and file-result display.
- Author provides: Provide meaningful node names, schema title/description, explicit file outputs, and business results.
- Configuration: `nodes.*.label`, `records.*.title`, `records.*.description`, `records.*.format`
- Limits: The platform supports runtime operations; displaying a file does not prove artifact validity.
- Tools: read_run, read_loop
- Reference: [references/build-reference.md](build-reference.md)

## agent_resume

- Activation: configured/operator
- Platform handles: Shows results per attempt, records actual CLI session IDs, and resumes the selected original session on request with fresh operation identity and preserved historical results.
- Author provides: Provide CLI/resume commands; let the CLI output or agent register its real ID. The user selects the target and new request.
- Configuration: `implementations.*.agent_cli`, `implementations.*.resume_command`, `control_run(action=register_session)`, `command argv {{session_id}}`
- Limits: Do not guess with --last or scan unrelated CLI history. Native IDs are exclusive across Runs until process exit; users manage manually started external CLIs. Missing old IDs need explicit registration; missing local history can prevent recovery. Resume only running/paused Runs. CLI storage/model access remain the CLI's responsibility.
- Tools: control_run, read_task, edit_loop, executors
- Reference: [references/terminal.md](terminal.md)

## agent_terminal

- Activation: automatic/configured
- Platform handles: Streams output; with native sessions it keeps a bounded live tail, then session location after success. Failures/sessionless runs retain diagnostics. Optional terminals attach to the same CLI process, forwarding keyboard/size and closing after finish.
- Author provides: Provide CLI, cwd, login, and permissions. Interactive commands receive context through {{prompt}} or {{prompt_file}}.
- Configuration: `implementations.*.terminal`, `implementations.*.command`, `read_capabilities(agent_terminal)`
- Limits: Ordinary command output is read-only; interactive terminals currently support macOS/Linux. After process restart, history/recovery follow existing operation rules without guaranteeing CLI session recovery. Terminal identity/execution checks and report_task/finish still apply.
- Tools: edit_loop, read_task, executors
- Reference: [references/terminal.md](terminal.md)

## host_service

- Activation: configured
- Platform handles: Keeps the platform service running on its installed host, with supported keep-awake controls and macOS background hosting.
- Author provides: Choose/install the host, database, port, and credentials; configure the host to suit runtime needs. For an optional HTTP connectivity test use GET /api/health; plain HTTP needs no certificate checks, and testing an HTTPS proxy with curl -k skips caller-side verification.
- Configuration: `service CLI`, `platform keep-awake setting`, `GET /api/health`
- Limits: Remote compute, credentials, training environments, and cross-machine deployment belong to installation/business integration.
- Tools: Provided by the runtime; no separate call required
- Reference: [references/platform-capabilities.md](platform-capabilities.md)

## authoring

- Activation: operator
- Platform handles: Saves drafts/revisions, validates definitions, and produces locally usable versions; Runs pin their startup version.
- Author provides: Design business nodes/methods, keep editing the existing draft, and export when sharing.
- Configuration: `Loop.id/version`, `draft revision`
- Limits: Draft save, usable-version save, and share packaging serve different purposes. Historical Runs do not migrate automatically.
- Tools: list_loops, read_loop, edit_loop, check_loop, manage_loop
- Reference: [references/build.md](build.md)

## parameter_contracts

- Activation: automatic
- Platform handles: Validates nested inputs/outputs and parameters at formal Task writes and implementation selection.
- Author provides: Declare actual contracts and use validation tools to locate missing fields.
- Configuration: `nodes.*.parameter_schema`, `implementations.*.parameter_schema`, `records`
- Limits: It does not interpret domain meaning or inject schema.default into parameters.
- Tools: read_loop, read_task
- Reference: [references/contracts.md](contracts.md)

## conditional_contracts

- Activation: declared
- Platform handles: Checks conditional requirements, exclusive alternatives, and union types; unsupported schema keywords fail explicitly.
- Author provides: Declare deterministic parameter requirements in schemas.
- Configuration: `parameter_schema.if/then/else`, `parameter_schema.oneOf`, `parameter_schema.dependentRequired`
- Limits: Only the published JSON Schema subset is supported; implementations still project business CLI arguments.
- Tools: read_capabilities, check_loop
- Reference: [references/contracts.md](contracts.md)

## plans

- Activation: declared
- Platform handles: Allocates Task/output identities, expands each, aggregates collect, resolves inputs/after, and omits steps by when/skip.
- Author provides: Define reusable work structure, batch parameters, input mapping, and optional steps.
- Configuration: `plans.*.parameters`, `plans.*.steps`, `steps.*.each/when`, `inputs.*.from/collect`
- Limits: Omission produces no placeholder output; consumers need explicit reusable sources. Plan when applies to a step before that step's each expansion.
- Tools: edit_loop, edit_tasks, read_run, check_loop
- Reference: [references/build-reference.md](build-reference.md)

## event_routes

- Activation: declared
- Platform handles: Maps accepted node events to plan parameters/expansion, committing with results. Duplicate reports return the same receipt.
- Author provides: Declare event, plan, values, and needed each/when/steps; nodes submit business results.
- Configuration: `nodes.*.routes`, `report_task.report_id`
- Limits: Only accepted lifecycle reports trigger routes. Do not generate the same successors again in helpers.
- Tools: edit_loop, read_task, report_task, check_loop
- Reference: [references/build-reference.md#event-triggered-task-generation](build-reference.md#event-triggered-task-generation)

## task_refs

- Activation: declared
- Platform handles: Resolves business refs to actual Task/record identities, including forward references across batches in one report.
- Author provides: Provide Run-unique names and explicit aggregation members; include rounds in repeated names.
- Configuration: `steps.*.ref`, `steps.*.after_refs`, `inputs.*.task_ref/task_refs`
- Limits: Missing/duplicate references reject submission. No task-group scheduler infers members automatically.
- Tools: edit_loop, edit_tasks, read_run, check_loop
- Reference: [references/contracts.md](contracts.md)

## record_versions

- Activation: automatic
- Platform handles: Pins Task-output references to producer versions and preserves actual input provenance; aggregation can consume different record revisions.
- Author provides: Declare task_ref/task_refs sources and explicitly specify version overrides.
- Configuration: `inputs.*.revision/revisions`, `read_run(view=refs)`
- Limits: Unversioned ordinary record sources use latest-value semantics. Pinning a revision does not verify remote file contents.
- Tools: read_run, read_timeline_data, edit_tasks
- Reference: [references/contracts.md](contracts.md)

## task_edits

- Activation: operator
- Platform handles: Atomically validates/applies ordered edits within execution scope, rolling back the group on failure.
- Author provides: Choose the needed edits; preview if helpful.
- Configuration: `edit_tasks.changes`, `edit_tasks.action`, `edit_tasks.preview`
- Limits: Separate calls are not cross-call transactions. Use routes to commit results and successors together.
- Tools: edit_tasks
- Reference: [references/run.md](run.md)

## lifecycle

- Activation: declared
- Platform handles: A generic state machine computes transitions independently; Timeline stores state/results/history and applies same-Task retry, observation failures, and configured fallback in the existing transaction.
- Author provides: Adapters report bounded facts; lifecycle declares transitions/retry conditions/business repair methods. No business-specific transition functions or state stores are needed.
- Configuration: `implementations.*.lifecycle`, `implementations.*.command/observe`, `Loop.fallback_node`
- Limits: waiting retains external identity, observation timing, and query errors. Healthy queuing/long duration is not automatically failure. Retry, deduplication, and atomicity remain unchanged.
- Tools: edit_loop, report_task, edit_tasks
- Reference: [references/build-reference.md](build-reference.md)

## passive_external

- Activation: declared
- Platform handles: Enters waiting without polling when kind=external omits observe (with or without command), accepts transport-agnostic report_task progress/completed/failed callbacks with (run_id, execution_id, token) and idempotent report_id, revokes callback tokens on terminal transitions, preserves wait_deadline across restarts, and injects standard timeout lifecycle events when wait_timeout expires.
- Author provides: Declare kind=external without observe (optionally omitting command for pure external handoff) and set optional wait_timeout plus custom lifecycle/routes on timeout if fallback or retry is desired. External callers report back via HTTP /api/tools, NAS ToolMailbox, call.py, or report.py.
- Configuration: `implementations.*.kind=external`, `implementations.*.wait_timeout`, `implementations.*.lifecycle`, `report_task(execution_id, token)`
- Limits: Classic command+observe polling remains unchanged. Passive callbacks do not schedule observe probes; after terminal state, retired callback tokens only authenticate idempotent replays of already-committed report_id values.
- Tools: edit_loop, report_task, read_task, check_loop
- Reference: [references/contracts.md](contracts.md)

## waits

- Activation: declared
- Platform handles: Native timer/event/approval Tasks persist waits inside Loops; external events match by name/correlation key.
- Author provides: Declare wait times, event keys, or approvals, and routes for subsequent work.
- Configuration: `implementations.*.options.*.kind`, `implementations.*.options.*.wait`, `implementations.*.options.*.event`
- Limits: Notifications alone do not pause work; waiting needs an explicit Task.
- Tools: edit_loop, send_event
- Reference: [references/notifications.md](notifications.md)

## scopes

- Activation: automatic
- Platform handles: Restricts changes by Task ownership without excluding concurrent thinking; one valid executor remains per Task.
- Author provides: Align ownership with responsibility and finish after completion/explicit waiting. Use an explicit global node for global decisions.
- Configuration: `Task.parent_id`, `Loop.global_agent_node`, `execution identity/finish`
- Limits: Dependency differs from ownership; ready descendants can run before the parent agent finishes.
- Tools: edit_tasks, finish
- Reference: [references/run.md](run.md)

## run_control

- Activation: operator
- Platform handles: Supports pause/resume, Task edits, user requests, and registered waits. Hooks can pause/notify before, after, or at transitions.
- Author provides: Choose intervention points/actions from user intent.
- Configuration: `settings.hooks`, `control_run`, `defer_task`, `finish(action=resolve_request)`
- Limits: The user's agent interprets natural-language authorization; the platform applies explicit operations and scope checks.
- Tools: list_runs, start_run, read_run, read_timeline_data, control_run, defer_task, finish
- Reference: [references/run.md](run.md)

## termination

- Activation: declared
- Platform handles: Closes the Run and stops remaining work through completion_rule or termination_signal.
- Author provides: Declare a mechanical completion rule when possible. When a role decides closure, put its checks and settings action in that role's instructions.
- Configuration: `settings.completion_rule`, `settings.termination_signal`
- Limits: Business output satisfied/status, an empty Task list, or finish does not end a Run by itself.
- Tools: control_run, read_run
- Reference: [references/run.md](run.md)

## scenarios

- Activation: operator
- Platform handles: Uses the real Engine in an isolated database with authored simulated reports to check expansion, dependencies, deduplication, and completion.
- Author provides: Supply representative inputs, simulated facts, and observable expectations.
- Configuration: `Loop.scenarios`, `check_loop(mode=test/preview_plan)`
- Limits: Commands/models/notification delivery are intercepted; this does not replace real environment/model acceptance.
- Tools: check_loop
- Reference: [references/testing.md](testing.md)

## packages

- Activation: operator
- Platform handles: Packages definitions/candidates/author assets, checks capability requirements, installs versions, and preserves platform history.
- Author provides: Include actual files/dependencies/requirements and target-environment configuration.
- Configuration: `Loop.requires`, `package assets`, `manage_loop(action=export)`
- Limits: The platform does not supply missing business dependencies; installation does not launch a business Run.
- Tools: manage_loop, read_capabilities
- Reference: [references/build-reference.md](build-reference.md)

## author_skills

- Activation: declared
- Platform handles: Returns author methods and installed paths by Loop/node binding, preserving relative package structure.
- Author provides: Keep common goals and constraints in the Loop entry, task methods with their business nodes, and next-step policy with the routing Agent.
- Configuration: `Loop.handbook`, `nodes.*.skills`, `edit_loop(action=put_asset)`
- Limits: Attaching a script asset does not register an implementation; the platform does not invent business methods.
- Tools: read_loop, read_run, read_task, edit_loop
- Reference: [references/build-reference.md](build-reference.md)

## runtime_smoke

- Activation: operator
- Platform handles: Performs explicitly requested real minimal agent startup and simulated lifecycle-report paths.
- Author provides: Select authorized candidates/cases and separately validate real external business work.
- Configuration: `check_loop(mode=smoke)`
- Limits: May invoke models. Passing static/simulated checks does not establish target-environment readiness.
- Tools: check_loop
- Reference: [references/build.md](build.md)

## external_push

- Activation: operator
- Platform handles: External Agents and fail-safe script callbacks (or client-side wrap_external.py) push structured status, optional Agent-declared step skeletons (steps), rounds, config, metrics, artifacts, and errors directly onto first-class Timelines via report_external (HTTP & NAS) or POST /api/external/report—with 1:1 external_key upsert, stage auto-derivation + visual Step Progress Rail + Overview step pills, server-side heartbeat stall watchdog, unified async alerts, cross-Timeline config_diffs, and structured Migration Handoff.
- Author provides: Call report_external from external Agents or script hooks (using a stable external_key, optional steps up to 30 items, and project:* tags), and use GET /api/topics/<timeline_id>/handoff when ready to decompose the external workflow into a real modular native Loop on the exact same Timeline.
- Configuration: `report_external`, `report_external.steps`, `POST /api/external/report`, `scripts/wrap_external.py --steps`, `manage_timeline(action=external_control)`
- Limits: Zero server-side directory polling or heuristic stage guessing; steps are 100% Agent-declared (max 30); payloads capped at 256 KiB; stray pushes rejected with 409 Conflict once a native Run owns the Timeline.
- Tools: report_external, manage_timeline
- Reference: [references/external-push.md](external-push.md)

## notifications

- Activation: configured
- Platform handles: Single unified event-level notification pipeline (fault, stall, waiting_user, completed, highlight) over generic HTTP webhook or stdin/stdout command outlets, with durable outbox receipts and backoff retries.
- Author provides: Configure generic webhook_url or command outlets via notifications_config (or use optional contrib/transports/ adapters for IM providers). Select a Run or topic route and optional highlight/stop_loss preset.
- Configuration: `notifications_config`, `settings.notification_route`, `lifecycle.transitions.*.notify`, `notify.reply`
- Limits: A platform notification record is not external delivery. Core runtime contains zero vendor-specific IM code.
- Tools: notify, notifications_config, send_event, control_run
- Reference: [references/notifications.md](notifications.md)

## recovery_guardian

- Activation: operator
- Platform handles: Applies strictly opt-in per-Run recovery policies (republishing validated observation-view checkpoints and producing read-only fault diagnosis hints) alongside an independent recovery-guardian process that probes SQLite writability into an adjacent sidecar journal and posts minimal operational webhook alerts.
- Author provides: Opt in per Run via start_run(recovery_policy=...) or control_run(action=submit_request, operation=set_recovery), and optionally supervise `loop-anything --db <path> recovery-guardian` with LOOP_RECOVERY_OPERATIONS_WEBHOOK and LOOP_REPAIR_AGENT_* environment variables.
- Configuration: `start_run.recovery_policy`, `control_run(action=submit_request, operation=set_recovery)`, `recovery-guardian`
- Limits: Default off; child and continued Runs do not inherit policies. Never replays side-effecting commands, never grants repair agents database/shell/token access, and rejects Runs already managed by Loop fallback_node or global_agent_node.
- Tools: start_run, control_run
- Reference: [references/run.md](run.md)

## Common compositions

### flow_agent_decision

An existing Skill needs situational decisions about what happens next. Get it running, then gradually graduate repeated consistent decisions into deterministic routes.

```json
{
  "use_when": "An existing Skill needs situational decisions about what happens next. Get it running, then gradually graduate repeated consistent decisions into deterministic routes.",
  "capabilities": [
    "flow_agent",
    "event_routes",
    "scopes"
  ],
  "prerequisites": "The Loop handbook states the shared goal, constraints and expected outcome. Each decision route carries its own inline instructions or binds the applicable policy file. edit_loop(action=set_loop) accepts the loop fields below. Complete flow_agent with the actual user CLI or executor. With kind only, acquire_run(run_id,task_id) claims a pending decision; it will not run automatically. No extra node, port, or intermediary plan is required.",
  "loop": {
    "flow_agent": {
      "kind": "agent"
    }
  },
  "source_routes": [
    {
      "id": "decide",
      "event": "completed",
      "flow_agent": true
    }
  ],
  "execution": "The platform saves source Task/execution/report, event, conditions, and exact result-version references. The flow agent reads shared constraints, its routing instructions for flow_trigger.route_id, the cited evidence, and source route_receipts, schedules successors, submits the full decision output, and calls finish. read_task(source_task) returns flow_decisions; read_task(decision_task)/read_timeline_data retrieve full results.",
  "scope": "Built-in decisions have global scheduling scope in the current Run. Thinking does not lock Timeline; writes use the current execution scope. One event can explicitly match both rule and agent routes; do not reschedule work already created by rules. No declared route means no flow-agent call.",
  "verification": [
    "check_loop",
    "read_task",
    "read_timeline_data"
  ]
}
```

### result_to_batch_and_review

A source produces several resolved parameter sets; execute each and aggregate this batch's results.

```json
{
  "use_when": "A source produces several resolved parameter sets; execute each and aggregate this batch's results.",
  "capabilities": [
    "event_routes",
    "plans",
    "task_refs",
    "task_scheduler",
    "scopes"
  ],
  "prerequisites": "The source outputs jobs, each with id and params. work outputs result; review accepts a results array. Authors supply real implementations and business parameter contracts.",
  "source_routes": [
    {
      "id": "dispatch",
      "event": "completed",
      "plan": "work_and_review",
      "values": {
        "jobs": {
          "$": "outputs.jobs"
        }
      }
    }
  ],
  "plan": {
    "parameters": {
      "type": "object",
      "properties": {
        "jobs": {
          "type": "array"
        }
      },
      "required": [
        "jobs"
      ]
    },
    "steps": {
      "work": {
        "node": "work",
        "each": "jobs",
        "inputs": {},
        "parameters": {
          "$": "item.params"
        },
        "ref": "work:{item.id}"
      },
      "review": {
        "node": "review",
        "inputs": {
          "results": {
            "from": "work",
            "port": "result",
            "collect": true
          }
        },
        "after": [
          "work"
        ],
        "ref": "review:batch"
      }
    }
  },
  "execution": "After the source reports completed with jobs, the platform creates work/review Tasks and schedules them when dependencies are ready. The source agent then calls finish. Include rounds in refs when repeating.",
  "verification": [
    "check_loop"
  ]
}
```

### external_job

An external job needs either periodic status queries (command + observe) or a transport-agnostic passive callback (observe omitted, optional wait_timeout), then result consumption.

```json
{
  "use_when": "An external job needs either periodic status queries (command + observe) or a transport-agnostic passive callback (observe omitted, optional wait_timeout), then result consumption.",
  "capabilities": [
    "implementation_selection",
    "lifecycle",
    "passive_external",
    "execution_recovery",
    "event_routes"
  ],
  "configuration": [
    "Polling mode: kind=external uses command for submission and observe for periodic queries; submitted saves external_id.",
    "Passive callback mode: omit observe (and optionally command), set optional wait_timeout, and have external callers invoke report_task(run_id, execution_id, token, report_id, event=progress|completed|failed) over HTTP or NAS.",
    "When wait_timeout expires while waiting, the scheduler injects event=timeout (default waiting->fault, overridable via lifecycle and node routes).",
    "Completion or timeout routes can generate successors; inputs/after make consumers await results."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration or per-Run overlays."
  },
  "author_provides": "External APIs or callback caller, execution identity, status translation, artifact checks, and submission idempotency.",
  "verification": [
    "check_loop"
  ]
}
```

### question_then_continue

Ask a question via a configured notification outlet, wait for its correlated reply, then generate later work.

```json
{
  "use_when": "Ask a question via a configured notification outlet, wait for its correlated reply, then generate later work.",
  "capabilities": [
    "notifications",
    "waits",
    "event_routes"
  ],
  "configuration": [
    "notify.reply declares event/key/schema.",
    "Create an event Task for the same event/key; received payload maps to node outputs.",
    "Its completed route expands successors using the reply parameters."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json."
  },
  "author_provides": "Question text, generic webhook/command notification outlet, and business handling of the answer.",
  "verification": [
    "check_loop"
  ]
}
```

### external_push_to_native_loop

An external Agent or script already runs an experiment loop and wants team dashboard visibility, cross-Timeline comparison, and stall/fault alerts first—then Agent-authored decomposition into a real modular native Loop on the same Timeline.

```json
{
  "use_when": "An external Agent or script already runs an experiment loop and wants team dashboard visibility, cross-Timeline comparison, and stall/fault alerts first—then Agent-authored decomposition into a real modular native Loop on the same Timeline.",
  "capabilities": [
    "external_push",
    "persistent_work",
    "lifecycle",
    "offline_replay"
  ],
  "configuration": [
    "Push progress from the external Agent, script callback, or scripts/wrap_external.py via report_external (or POST /api/external/report) with a stable external_key, project:* tags, config, metrics, and heartbeat_ttl_seconds.",
    "Inspect rounds, curves, config_diffs, and failures on the unified Timeline page (#work/timelines/<id>) and Cross-Timeline Compare (#work/compare).",
    "When ready to graduate, fetch the Migration Handoff (GET /api/topics/<id>/handoff), let the external Agent inspect local code + full Timeline history, decompose into 2-4 modular nodes via edit_loop, verify with check_loop(mode=\"test\"), and launch with start_run(..., timeline_id=<same_id>)."
  ],
  "author_provides": "External Agent or fail-safe callback pushing report_external, then local code inspection during migration.",
  "verification": [
    "read_timeline",
    "compare_timelines",
    "check_loop"
  ]
}
```
