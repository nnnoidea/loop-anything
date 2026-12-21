# Platform capabilities and author responsibilities

Generated from platform capability definitions. The running service read_capabilities is authoritative; pass capability to read relevant mechanisms and composition examples on demand.

## How capabilities shape a Loop

During design discussion, proactively select features relevant to the user goal that affect work organization. Explain a possible structure and its benefit; users need not know platform features beforehand. Use this table as needed, not as a checklist. Continue when an existing design fits; do not recite every feature or add checks/confirmation steps.

| Clue in the user goal | Available capability | Design suggestion | Details on demand |
| --- | --- | --- | --- |
| An existing Skill needs situational next-step decisions | Natural-language flow decisions alongside deterministic rules | Separate long work/waits, encode known transitions, and let a flow agent handle uncertain decisions. Gradually encode stable behavior from runtime records. | [Flow agent](flow-agent.md) |
| A reusable Loop already handles part of the work | Nodes can call existing Loops | Configure target, inputs, and result mapping; the platform creates a child Run, waits, and returns results without custom startup/polling scripts. | [Loop calls](loop-calls.md) |
| Long training, queues, or external results | Agents appear only when judgment is needed | Separate planning, automatic execution/waiting, and analysis. The platform runs short periodic query scripts or receives completion events, then advances to the next decision. | [Lifecycle/observation](#lifecycle), [durable waits](#waits) |
| Experiment counts, branches, or next rounds depend on results | Results can generate later Tasks | Define reusable templates. Agents submit round parameters; the platform expands work and aggregates results. Explicit conditions determine another round or completion. | [Event routes](#event_routes), [plans](#plans), [termination](#termination) |
| Work spans days, sessions, or entry points | Business state persists independently of chat | Divide long work into stages and persist goals/progress/results in Timeline; later agents read current facts to continue. | [Storage](#timeline_storage), [recovery](#execution_recovery) |
| Different tools, compute, or machine environments | Mix execution methods in one Loop | Divide by responsibility/resource: prepare data on the platform host, train externally, use receiving clients for other environments, and dispatch specialists through the named directory when needed. | [Candidates](#implementation_selection), [executors](#headless_execution), [communication](#agent_communication) |
| A team shares NAS and machines change often | Use one server and unified clients | The server keeps state machines/runtime facts; clients edit/run through NAS/HTTP tools and can explicitly start local receiving or personal jobs. | [Team service](#team_service), [execution](#headless_execution) |
| Local timers or conditions should awaken an agent | Independent local scheduling | Register a timer/condition without building a Loop. Keep definitions; start only on explicit request. A different machine can inspect them without restarting them. | [Local scheduling](#local_scheduling) |
| Multiple specialties, stage-specific methods, or a long handbook | Separate Loop and node Skills/instructions | Share objectives and constraints. Give each node its own method and the routing Agent its next-step policy. Read the relevant references on demand. | [Author Skills](#author_skills) |
| Multiple Loops consult the same reference or knowledge base | Shared resources with their own usage Skills | Register the resource once, then declare its ID on the nodes that can benefit from it. Let the node decide when to query. | [Shared resources](shared-resources.md) |
| Analysis occasionally needs papers or specialist advice | Temporary named helpers | Keep required steps in the main workflow. Request optional help during execution, suspend if needed, and resume the original session with results. | [Assistance](#agent_communication), [session resume](#assistance_session_resume) |
| Research/debugging reveals new information or direction | Revise future work during a Run | Preserve existing facts/results and adjust future Tasks, parameters, or dependencies. The first plan need not enumerate every path. | [Task edits](#task_edits), [Run control](#run_control) |

Respect actual integration prerequisites: external systems need submit/query scripts or event callbacks; dynamic work needs templates/routes/completion conditions; client receivers must be explicitly started and bound; named dispatch needs directory members (local help needs no team); exact resumption needs native session IDs and commands. Timeline business state does not restore arbitrary chat context. The platform waits between short queries, without resident agent/script polling loops. Combining event and polling fallback requires an explicit design; it is not the default.

For “keep running experiments,” suggest “propose parameters → expand experiments → platform waits for training → agent analyzes → choose the next round from results.” For a one-off summary of existing results, handle that task without inventing loops, helpers, or waits.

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
- Platform handles: Persists independent goals, constraints, topic tags, Loop-defined business state, shared results, execution references, and collaborative goals/subgoals with derived status, composite candidates and blocking needs; Run/Loop changes preserve work without an Agent handoff workflow.
- Author provides: Define Loop-owned state and optional Loop.state display metadata. Use read_timeline/read_timeline_data; completed report envelopes can atomically commit state and task operations. Use goals for shared milestones/subgoals, progress/result publishing, composite candidates and blocking needs, and start_run.goal_id to link new work in one transaction. Use stable work_key for experiments. Keep startup request IDs and follow edit notices.
- Configuration: `manage_timeline(action=create/update/set_tags)`, `start_run.timeline_id/continue_run_id/goal_id`, `goals(action=list/read/save/publish/need)`, `list_timelines`, `compare_timelines`
- Limits: No automatic task freeze or rearrangement. Routine multi-Run sharing is outside the current scope.
- Tools: manage_timeline, list_timelines, compare_timelines, read_timeline, read_timeline_data, append_timeline, goals, control_run, work_session, start_run
- Reference: [references/work.md](work.md)

## work_waits

- Activation: operator
- Platform handles: Checks Run, Task, monitor and scheduled task conditions and resumes the exact native server session with evidence.
- Author provides: For managed planning, register the current branch trigger with wait_for, explain the next action in message, finish scopes and exit. Use a script check for external signals. When no reliable trigger exists, agree any repeated Agent inspections with the user before scheduling. Acknowledge handled events.
- Configuration: `wait_for`, `manage_wait(action=cancel/acknowledge)`, `work_session`
- Limits: Active or unknown processes are never resumed concurrently. Failed or unavailable sessions need explicit recovery.
- Tools: wait_for, manage_wait, work_session
- Reference: [references/work.md](work.md)

## observations

- Activation: operator
- Platform handles: Hot-add observations without modifying scoring nodes. Read saved charts and effective arrangements on the Timeline.
- Author provides: Use control_run(action=update_method) with an authorized Run operation scope. Use edit_loop(action=set_loop) observations for defaults. The platform step calls read_timeline_data for the records the user wants. A remote step receives the preceding step output in previous.
- Configuration: `observations(action=read/refresh)`, `control_run(action=update_method)`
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

## shared_monitoring

- Activation: operator
- Platform handles: Executes optional registered or inline monitor definitions as independent parameterized instances and retains timestamped results.
- Author provides: Supply a JSON-check script and explicit start/interval; Loop-owned scripts remain supported.
- Configuration: `manage_monitor(action=register/start/stop/restart/set_visibility)`, `read_monitor`
- Limits: Registration never starts execution. Stale or failed readings are unknown. Stopping monitoring does not stop the experiment.
- Tools: manage_monitor, read_monitor
- Reference: [references/work.md](work.md)

## run_facts

- Activation: operator
- Platform handles: Projects compact facts for selected Runs and computes counts and timings in the requested groups. The same filters retrieve the underlying rows.
- Author provides: Follow the selected Runs from dispatch to outcome. Inspect recorded Agent actions for behavior claims, including successful attempts. Trigger it manually, by an agreed plan or on the requested schedule; save conclusions using ordinary Timeline entries.
- Configuration: `list_runs`, `read_run(view=facts/attempt)`, `append_timeline`
- Limits: Run selection uses creation or activity dates. Attempt versions follow the executed method. Missing times stay unknown; external turnaround includes queueing.
- Tools: list_runs, read_run, read_task, read_timeline, read_timeline_data, collaborate, observations, executors, append_timeline
- Reference: [references/loop-review.md](loop-review.md)

## offline_replay

- Activation: operator
- Platform handles: Freezes point-in-time historical decision snapshots (Timeline state, results, entries, observations, resolved inputs, and historical baseline outputs/planned tasks) and replays a single Agent decision node against a Loop draft or installed version in an isolated throwaway store without touching live Runs, submitting external jobs, or delivering external notifications.
- Author provides: Capture failed or notable historical Agent decisions with check_loop(mode=eval_cases, operation=capture) into a reusable regression suite, iterate on the draft Skill/prompt/node, and run check_loop(mode=replay) across individual cases or the entire suite (or dry_run=true for zero-token prompt inspection) to compare baseline vs candidate decisions.
- Configuration: `check_loop(mode=eval_cases)`, `check_loop(mode=replay)`
- Limits: Replays run only the selected local Agent decision node; downstream planned tasks are recorded as structured planned_tasks rather than executed. Eval cases remain in the platform database and are not bundled into exported Loop ZIPs.
- Tools: check_loop, edit_loop, read_loop, read_run
- Reference: [references/testing.md](testing.md)

## run_library

- Activation: operator
- Platform handles: Server-side paginated summaries by person, Loop, status, and dates; meaningful progress updates activity, and child Runs inherit attribution. Archival preserves history; deletion protects references and live executions.
- Author provides: Set the caller's name once and pass created_by on creation. Query with filters/next_offset; use control_run(action=submit_request, operation=update_run/delete_run) to change title, attribution, archival or delete ended Runs.
- Configuration: `call.py profile --name`, `start_run.created_by`, `list_runs`, `control_run(action=submit_request)`, `manage_loop(action=archive/delete)`
- Limits: Attribution is not an account or permission boundary. Reads/unchanged polling do not refresh activity. Deletion leaves native sessions and external artifacts. Archive referenced Loop versions instead of deleting them.
- Tools: list_runs, start_run, control_run, list_loops, manage_loop
- Reference: [references/run.md](run.md)

## loop_calls

- Activation: declared
- Platform handles: Creates and links child Runs, starts their own entry or the caller-specified seed Task, durably waits in the parent node, and validates returned results. Recovery/retry reuses the same child Run.
- Author provides: Choose an installed Loop on this service and declare loop.key, input and result mappings. For a target without an entry, supply its first Task in loop.seed.
- Configuration: `edit_loop(action=set_implementation).loop`, `read_task.execution_state.child_run_id`, `read_run.parent_call`
- Limits: One Task maps to one child Run; new execution requires a new call Task. Parent/child pause or terminate separately; the child uses its own completion conditions. Ancestor-recursive calls are unsupported.
- Tools: edit_loop, list_loops, read_task, read_run, read_timeline_data, control_run
- Reference: [references/loop-calls.md](loop-calls.md)

## team_service

- Activation: configured
- Platform handles: One server persists team Loops, Runs, and state machines. --db selects its storage independently of the NAS --team-dir mailbox. Clients operate it over NAS/HTTP and optionally execute work locally; the server web UI is optional.
- Author provides: Install once with python3 install.py, without choosing a role or deployment mode. Configure team operation after installation: select server storage with --db and one NAS root with --team-dir; api/, executors/, and agents/ separate tool calls, process work, and named-agent communication. The service connects agents/ automatically without publishing agents. Platform tools and client dispatch accept the same root link using each machine’s mount path.
- Configuration: `serve --team-dir`, `serve --no-web`, `client tool`, `call.py --url`, `call.py result`
- Limits: Only one service opens the database, using DELETE journaling; a separate mailbox lock prevents different databases from consuming one directory. The server database is selected independently of the NAS mailbox. Platform data must be preserved when moving machines; NAS messages alone are not a backup. NAS must support locking/durable writes. Timeout does not cancel requests; a processing crash returns outcome_unknown without automatic replay. Validate real NAS behavior in deployment.
- Tools: list_loops, list_runs, read_capabilities
- Reference: [references/team-runtime.md](team-runtime.md)

## headless_execution

- Activation: configured
- Platform handles: The unified client can receive assigned processes and declared package resources, persist deduplication/results, and forward interactive terminals. Scripts and Skills are cached locally; the server package directory need not be shared. The service retains business state machines; exact sessions resume on their original executor.
- Author provides: Use client local to register and explicitly start a receiver. Discover IDs with executors(action=list) and select implementation.executor on a node or named agent. Install required CLIs/environment on the receiving client.
- Configuration: `client local --root register/start`, `executors(action=list/read_call/confirm_stopped)`, `implementation.executor`
- Limits: Disconnection does not reassign/restart work. A restarted service reconnects to the original call; a restarted receiver does not replay accepted commands with unknown outcomes. Native session history must remain accessible on the original executor. NAS and Base use the same addressed dispatch protocol.
- Tools: executors, edit_loop
- Reference: [references/team-runtime.md](team-runtime.md)

## local_scheduling

- Activation: operator
- Platform handles: Shares a small scheduling, pure-transition, and process-management core for timers, script conditions, and local CLIs without a service, Run, or web UI.
- Author provides: Use client local, optionally using NAS for persistent definitions; explicitly select IDs with client local start.
- Configuration: `client local --root register/list/show/start/stop`
- Limits: Definitions persist; processes stop with their machine. Loading/moving machines does not restart them. Intervals run after completion; conditions fire once by default. Optional until is the exclusive deadline for new checks and actions, separate from a command timeout. Failure stops with a saved error; receiver communication errors retry at the configured interval.
- Tools: Provided by the runtime; no separate call required
- Reference: [references/local-scheduling.md](local-scheduling.md)

## flow_agent

- Activation: declared
- Platform handles: Built-in flow decisions awaken on explicit event routes, reusing execution, sessions, wait/resume, and Timeline writes without extra authored flow nodes.
- Author provides: At build time, declare the event and question for each decision. For remaining cases, use a condition complementary to the fixed plan routes. Put the next-step question and evidence criteria in the decision route’s instructions or its bound skill_path. Configure its executor separately.
- Configuration: `Loop.flow_agent`, `nodes.*.routes.flow_agent`, `read_task.flow_decisions`, `edit_tasks/report_task/finish`
- Limits: Configuring an executor alone does not trigger it. Without a matching route no agent is called. Decisions can arrange work across the Run. All matching routes fire. Read fired/skipped receipts and reuse tasks that the rules already created.
- Tools: edit_loop, acquire_run, read_timeline, read_task, edit_tasks, report_task, finish, check_loop
- Reference: [references/flow-agent.md](flow-agent.md)

## loop_configuration

- Activation: configured
- Platform handles: Ships config.example.json; recipient overrides persist separately, are snapshotted for new Runs, and survive retry/restart; start_run.config and start_run.agent_executor layer per-Run snapshot overrides (routing unbound Agent nodes/flow_agent and propagating agent_executor to child Loop Runs) without mutating shared disk configuration. Sharing excludes personal overrides.
- Author provides: Expose paths/services as startup inputs with documented templates. Recipients use loop_config(action=read_config/set_config) and explicit bindings after adding local candidates, or start_run(config=..., agent_executor=...) for per-Run isolation.
- Configuration: `config.example.json`, `loop_config(action=read_config/set_config/read_models/set_models)`, `start_run.config/agent_executor`
- Limits: Does not change nodes/routes/lifecycles/Skills, probe availability, or rewrite hardcoded paths. Existing Runs ignore later configuration changes.
- Tools: loop_config, read_loop, edit_loop, start_run
- Reference: [references/loop-config.md](loop-config.md)

## flow_diagram

- Activation: author-maintained
- Platform handles: Ships ready-made drawing components/templates in the Skill. Saved package assets appear in the overall workflow view; actual IDs/unique names link diagram nodes to detail panels. Custom shapes can use data-loop-node.
- Author provides: After initial construction or changes to nodes, branches, loops, or task generation, draw every defined node, including optional/fallback branches. Do not replace actual nodes with summary boxes; compare against the node list and preview before saving.
- Configuration: `scripts/render_flow.py`, `assets/flow.md`, `docs/flow.md`, `docs/flow.html`, `edit_loop(action=put_asset)`
- Limits: Rendering requires Node.js 20+, viewing does not. Diagrams do not change execution rules, awaken agents on page open/every round, or become save/run preflight gates.
- Tools: read_loop, edit_loop
- Reference: [references/flow-diagram.md](flow-diagram.md)

## machine_identity

- Activation: automatic
- Platform handles: Generates and persists a full machine UUID on demand, separate from platform identity. communication(action=status).self and awakening contexts expose both directly.
- Author provides: Read self and address directory members using instance_id plus agent_id; do not infer identity from MAC, hostname, or session.
- Configuration: `communication(action=status).self`, `context.self`, `communication(action=config,operation=identity)`
- Limits: Identity belongs to the connected platform user environment. instance_id is the transport address of the platform. Moving/renaming preserves identity; copies need an explicitly new platform identity without historical takeover. Do not copy identity storage with a business database to another machine.
- Tools: communication
- Reference: [references/communication.md](communication.md)

## cc_connect

- Activation: configured/operator
- Platform handles: Shares local cc-connect configuration, discovers existing Bots without returning credentials, and lets named agents select a Bot directly.
- Author provides: Discover with notifications_config(action=read_cc_connect). If missing, call notifications_config(action=configure_cc_connect) with actual config/executable paths. Map notification_bot from returned project/platform; create a cc_connect outlet only for a fixed destination.
- Configuration: `notifications_config(action=read_cc_connect/configure_cc_connect)`, `agent.notification_bot`, `channels.*.cc_connect`
- Limits: Do not guess config directories, write per-Bot commands, or install/start Bots. Listing proves neither online status nor group membership. Ambiguity does not auto-select. Explicit references can be saved without availability preflight. Paths/secrets stay local.
- Tools: notifications_config, communication
- Reference: [references/cc-connect.md](cc-connect.md)

## conversation_notifications

- Activation: automatic/configured
- Platform handles: Feishu-origin calls reply to the original conversation by default. Private chats use the entry Bot; group chats prefer the named agent's Bot while preserving the topic.
- Author provides: Skill call.py carries chat_context only. The platform persists/reuses origin; the adapter retains the original entry, uses a known root with cc-connect, or passes an unresolved session unchanged. No Feishu permission/credential lookups. agent.notification_bot maps discovered local Bots; named Agents use notification_bot. Nested assistance inherits origin without rebuilding notification commands.
- Configuration: `collaborate(action=request).chat_context`, `start_run.chat_context`, `communication(action=config,operation=agent)`, `persisted conversation binding`
- Limits: Notification integration failure does not block business work. Fall back to the entry Bot only after definitive non-delivery (not started, not connected, or explicit rejection), not ambiguous failure. Preserve raw session_key; map an explicit topic to a root target in the same chat/topic, never to the main timeline. cc-connect owns actual delivery. Explicit outlets win; without origin use per-machine group outlets.
- Tools: communication, collaborate, start_run
- Reference: [references/cc-connect.md](cc-connect.md)

## group_notification_priority

- Activation: automatic/configured
- Platform handles: Without chat origin, each group notification prefers the action machine, then the immediate requester; with neither outlet, record only in the platform.
- Author provides: Bind outlets per machine and omit request.notification_route to use priority. Nested assistance falls back to its immediate requester.
- Configuration: `communication(action=config,operation=group_notifications)`, `communication(action=status).groups[].notification_bindings`, `collaborate(action=read).notifications[].routing`
- Limits: Fallback requires an absent/explicitly disabled outlet, not offline/failure/unknown delivery. Explicit outlets win; retries pin the original binding.
- Tools: communication, collaborate
- Reference: [references/communication.md](communication.md)

## communication_context

- Activation: automatic/operator
- Platform handles: Queries default to compact status/full result. Base logs remain on the executor and paginate on demand (logs_pending means waiting). Resumption/follow-up preserve business context, results, and original session without embedding full communication archives.
- Author provides: Read status/structured results first. Pass NAS paths only with confirmed shared access, even with Base communication. Use references/artifacts.md for optional cloud attachments when needed. Page through logs only for diagnostics.
- Configuration: `collaborate(action=read).include_logs`, `collaborate(action=read).include_details`, `collaborate(action=read).max_chars`, `collaborate(action=read).after/offset`
- Limits: Logs default to 4000 characters per page, maximum 16000. Successful native-session execution keeps no duplicate full terminal transcript. Scripts, failures, and sessionless execution retain diagnostics. Structured business results are not automatically shortened.
- Tools: collaborate
- Reference: [references/communication.md](communication.md)

## standalone_collaboration

- Activation: configured/operator
- Platform handles: A built-in Loop handles standalone collaboration. Event waits record results; current sessions or named coordinators suspend/resume the same Task/session.
- Author provides: collaborate(action=request) returns a collaboration Run; follow-ups continue it. Automatic resumption uses collaborate(action=start) with the actual local session, agent PID, and resume configuration; after collaborate(action=wait), finish and exit the original process.
- Configuration: `collaborate(action=start/request/wait)`
- Limits: Unknown external sessions receive result tracking/notification only. Never guess sessions or resume alongside a still-live original process.
- Tools: collaborate, communication
- Reference: [references/communication.md](communication.md)

## confirmed_agent_directory

- Activation: configured
- Platform handles: Group directories share user-confirmed duties, capabilities, and availability. Unconfirmed descriptions do not accept group work.
- Author provides: Ask about duties and confirm description/group exposure before communication(action=config, task_confirmed=true). Reconfirm changed descriptions or added groups.
- Configuration: `communication(action=config/status)`
- Limits: An agent-written description is not user confirmation.
- Tools: communication
- Reference: [references/communication.md](communication.md)

## assistance_session_resume

- Activation: configured/operator
- Platform handles: Checks the native session/exact resume command before waiting; replies/deadlines resume that session and Task with results and fresh credentials.
- Author provides: Configure the managed CLI and its resume command. Manually register a session ID when the host cannot capture it. finish only after collaborate(action=wait) succeeds; remote nodes also complete their execution request.
- Configuration: `collaborate(action=wait)`, `control_run(action=register_session)`, `implementations.*.resume_command`
- Limits: Original machine/agent/session stay fixed. Missing data or resume failure blocks explicitly, never starts a new conversation. Current resumption uses macOS/Linux terminals; retain CLI session files.
- Tools: collaborate, control_run
- Reference: [references/communication.md](communication.md)

## group_notifications

- Activation: configured/operator
- Platform handles: Machines bind their own group outlets. The source durably creates notifications; the selected machine uses existing adapters such as cc-connect and returns receipts.
- Author provides: Configure named local outlets, then group_notifications to bind each machine's group entry.
- Configuration: `communication(action=config,operation=group_notifications)`, `notifications_config`
- Limits: Commands/credentials do not enter team transport. Created notifications pin their outlet; old-policy requests finish under it. Verify unknown delivery before explicit retry.
- Tools: communication, notifications_config, collaborate
- Reference: [references/communication.md](communication.md)

## agent_communication

- Activation: configured/operator
- Platform handles: Platform tools and client dispatch share the publication protocol. A running platform receives requests. Replies persist in full. Pass NAS artifacts only with shared access; native Feishu attachments are optional and automatically handle oversized inline messages. Base coalesces state, updates heartbeats in place, and archives acknowledged messages in the cloud. Requests/results remain for optional manual cleanup; clients do not auto-copy full bodies. One NAS/Base team link supplies directory/result views. NAS shares the platform --team-dir root; named-agent traffic lives under agents/, while api/ and executors/ keep their own protocols. Each request retains its original team association. Enabled Base wins; NAS is used only without Base, never to reroute failures. Existing Runs/requests retain transport. Names and IDs resolve through the directory; script wait timeouts do not cancel requests.
- Author provides: Set the receiving default with communication(action=config, operation=team, link=...), then expose agents after user-confirmed duties. Use collaborate(action=request) on the connected platform, or client dispatch with a team link. Loop nodes retain scoped entries for registration/dispatch; collaborate(action=wait) then finish when needed.
- Configuration: `communication(action=config)`, `implementations.*.dispatch`, `collaborate(action=request/wait)`
- Limits: Dispatch fixes one machine/agent; receivers persist then execute without another source grant. The source owns the business Run. Recovery pins the original session; disconnection never auto-reruns work. Validate actual NAS/Base environments.
- Tools: communication, collaborate
- Reference: [references/communication.md](communication.md)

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
- Platform handles: Provides Loop structure, dependencies, execution state, results, input provenance, history, parameter editing tools, previews, and file-result display.
- Author provides: Provide meaningful node names, schema title/description, explicit file outputs, and business results.
- Configuration: `nodes.*.label`, `records.*.title`, `records.*.description`, `records.*.format`
- Limits: The platform supports runtime operations; there is no separate sanitized team-only dashboard. Displaying a file does not prove artifact validity.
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
- Limits: Ordinary command output is read-only; interactive terminals currently support macOS/Linux. After process restart, history/recovery follow existing operation rules without guaranteeing CLI session recovery. Terminal identity/execution checks and report_task/finish still apply. Do not duplicate logging/interaction services.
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
- Limits: Existing Loops need no migration. waiting retains external identity, observation timing, and query errors. Healthy queuing/long duration is not automatically failure. Retry, deduplication, and atomicity remain unchanged.
- Tools: edit_loop, report_task, edit_tasks
- Reference: [references/build-reference.md](build-reference.md)

## waits

- Activation: declared
- Platform handles: Native timer/event/approval Tasks persist waits; external events match by name/correlation key.
- Author provides: Declare wait times, event keys, or approvals, and routes for subsequent work.
- Configuration: `implementations.*.options.*.kind`, `implementations.*.options.*.wait`, `implementations.*.options.*.event`
- Limits: Notifications alone do not pause work; waiting needs an explicit Task. Adapters connect chat replies/business event sources.
- Tools: edit_loop, send_event
- Reference: [references/notifications.md](notifications.md)

## notifications

- Activation: configured
- Platform handles: Queues, deduplicates, and records delivery receipts per outlet. Missing configuration waits; delivery failures remain visible.
- Author provides: Configure actual send commands/destinations and declare content/question correlation keys.
- Configuration: `notifications_config`, `settings.notification_route`, `lifecycle.transitions.*.notify`, `notify.reply`
- Limits: A platform notification record is not external delivery. The platform does not install chat Bots automatically.
- Tools: notify, notifications_config, send_event, control_run
- Reference: [references/notifications.md](notifications.md)

## scopes

- Activation: automatic
- Platform handles: Restricts changes by Task ownership without excluding concurrent thinking; one valid executor remains per Task.
- Author provides: Align ownership with responsibility and finish after completion/explicit waiting. Use an explicit global node for global decisions.
- Configuration: `Task.parent_id`, `Loop.global_agent_node`, `execution identity/finish`
- Limits: Dependency differs from ownership; ready descendants can run before the parent agent finishes.
- Tools: read_timeline, finish, read_task, acquire_run, control_run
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
- Author provides: Declare a mechanical completion rule when possible. When a role decides closure, put its checks and settings action in that role’s instructions.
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

## Common compositions

### flow_agent_decision

An existing Skill needs situational decisions about what happens next. Get it running, then gradually encode stable rules; the building agent configures explicit points from user goals.

```json
{
  "use_when": "An existing Skill needs situational decisions about what happens next. Get it running, then gradually encode stable rules; the building agent configures explicit points from user goals.",
  "capabilities": [
    "flow_agent",
    "event_routes",
    "scopes"
  ],
  "prerequisites": "The Loop handbook states the shared goal, constraints and expected outcome. Each decision route carries its own inline instructions or binds the applicable policy file. edit_loop(action=set_loop) accepts the loop fields below. Complete flow_agent with the actual user CLI or dispatch. With kind only, acquire_run(run_id,task_id) claims a pending decision; it will not run automatically. No extra node, port, or intermediary plan is required.",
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

### shared_space_onboarding

Independently installed machines need to discover a shared team and expose named agents.

```json
{
  "use_when": "Independently installed machines need to discover a shared team and expose named agents.",
  "capabilities": [
    "agent_communication"
  ],
  "configuration": [
    "The receiver calls communication(action=config, operation=team, link=BASE_LINK_OR_NAS_DIRECTORY), returning the joined team ID and current default. Base is preferred; NAS is the fallback. A new NAS team needs create=true; Base tables are managed automatically.",
    "operation=agent configures local CLI, cwd, resume_command, and team scope after the user confirms duties. Joining a team does not expose agents automatically.",
    "client dispatch can join the same team link and submit work without running a local service.",
    "Bind Loops to the team and retain scoped call entries. The web shows members, work, and results. Shared-space discovery and single-root team links use explicit identities."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "A team link and access; local receiving CLI commands and user-confirmed duties.",
  "verification": [
    "communication"
  ]
}
```

### chat_origin_delivery

A Feishu private chat/group topic requests local or remote help and needs results returned to that conversation.

```json
{
  "use_when": "A Feishu private chat/group topic requests local or remote help and needs results returned to that conversation.",
  "capabilities": [
    "cc_connect",
    "conversation_notifications",
    "agent_communication",
    "notifications"
  ],
  "configuration": [
    "Skill call.py sends collaborate(action=request)/start_run with chat_context alongside the business request. The platform stores origin/available thread_root; the adapter reuses roots directly with cc-connect, without channel preflight.",
    "Discover Bots through notifications_config(action=read_cc_connect) and select project/platform in the named agent notification_bot. Group confirmations/results prefer that Bot; private chats retain the entry Bot.",
    "Preserve raw session_key/topic information. Use thread_root when present; otherwise pass the session unchanged to cc-connect. Agents need not query Feishu, supply secrets, or configure preflights. The bridge owns actual topic delivery/permissions. Unknown outcomes after sending are not automatically resent; notification failure does not block work."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "A named-agent Bot reference (notification_bot) and existing cc-connect access. Loops do not need Bot credentials.",
  "verification": [
    "collaborate",
    "communication"
  ]
}
```

### group_cc_connect_delivery

Without chat origin, A requests B; notifications prefer the action machine, falling back to A only if no outlet exists.

```json
{
  "use_when": "Without chat origin, A requests B; notifications prefer the action machine, falling back to A only if no outlet exists.",
  "capabilities": [
    "conversation_notifications",
    "group_notifications",
    "group_notification_priority",
    "agent_communication",
    "notifications"
  ],
  "configuration": [
    "Configure the bridge on A/B with notifications_config(action=read_cc_connect/configure_cc_connect). Fixed outlets use cc_connect={project,platform} and explicit destination, without command assembly.",
    "Each machine calls communication(action=config, operation=group_notifications) without overwriting other machines.",
    "communication(action=status) exposes per-machine notification_bindings. Omit request.notification_route: execution/result events prefer B, then A if B has no outlet, otherwise platform records only."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "The group and each machine's actual chat destination. Business agents need not implement queues, select senders, or invoke cc-connect themselves.",
  "verification": [
    "communication",
    "collaborate"
  ]
}
```

### named_agent_assistance

A current node or ordinary conversation needs temporary help locally or in an explicitly selected team.

```json
{
  "use_when": "A current node or ordinary conversation needs temporary help locally or in an explicitly selected team.",
  "capabilities": [
    "agent_communication",
    "agent_terminal",
    "assistance_session_resume"
  ],
  "configuration": [
    "communication(action=status) discovers exposed local agents/allowed groups. Disambiguate with agent_id and instance_id as needed.",
    "collaborate(action=request) returns a durable ID readable by trusted platforms. Local requests need no NAS. A built-in Run tracks standalone collaboration; further requests use collaboration_id and follow-ups continue that Run.",
    "Managed nodes register native sessions/resume configuration, then collaborate(action=wait) and finish. Reply/deadline resumes the same CLI session and Task on the original machine with new credentials/results. Inability to resume blocks explicitly, without a new session.",
    "Helpers use scoped read_context for associated context and complete for results, without write authority over the original node."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "The question, shared context, result requirements, and business choice if unavailable. Machine owners configure named CLIs/exposure.",
  "verification": [
    "communication",
    "collaborate"
  ]
}
```

### group_agent_node

A formal agent node needs to execute on another machine.

```json
{
  "use_when": "A formal agent node needs to execute on another machine.",
  "capabilities": [
    "agent_communication",
    "implementation_selection",
    "lifecycle"
  ],
  "configuration": [
    "Keep kind=agent, set dispatch.location=group plus agent_id or capability, and bind the Run group.",
    "Dispatch fixes one machine/agent; the receiver persists then starts without a second source grant. The source retains the business Run. Other local nodes are not published.",
    "Use read_task/report_task/finish through scoped platform_client/URL with the original contracts and scope."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "Node business contracts/member selection; the executor supplies CLI, environment, and accessible artifacts.",
  "verification": [
    "communication",
    "collaborate"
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

An external submission needs repeated status queries, then result consumption.

```json
{
  "use_when": "An external submission needs repeated status queries, then result consumption.",
  "capabilities": [
    "implementation_selection",
    "lifecycle",
    "execution_recovery",
    "event_routes"
  ],
  "configuration": [
    "An external candidate uses command for submission and observe for queries; submitted saves external_id.",
    "Observers report progress/completed or declared failure events; lifecycle defines retry/agent handling.",
    "Completion routes can generate successors; inputs/after make consumers await results."
  ],
  "loop_configuration": {
    "tool": "read_capabilities",
    "arguments": {
      "capability": "loop_configuration"
    },
    "reference": "references/loop-config.md",
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "External APIs, execution identity, status translation, artifact checks, and submission idempotency.",
  "verification": [
    "check_loop"
  ]
}
```

### question_then_continue

Ask a question, wait for its correlated reply, then generate later work.

```json
{
  "use_when": "Ask a question, wait for its correlated reply, then generate later work.",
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
    "guidance": "When sharing or moving a Loop, expose paths/services as startup inputs and provide config.example.json. Recipients adapt agents/environments with separate runtime configuration, without copying the workflow or building configuration loaders."
  },
  "author_provides": "Question text, notification outlet, reply bridge, and business handling of the answer.",
  "verification": [
    "check_loop"
  ]
}
```
