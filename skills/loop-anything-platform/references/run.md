# Starting and operating Runs

Start a Run on a new or existing Timeline (see [work tools](work.md)). When a Loop declares a commandless Agent entry, `start_run` can return a temporary entry scope for the caller to complete; all other configured executions launch directly in the engine.

If your execution context includes `tool_url`, read [Scoped tool entry](scoped-entry.md) first—the standard `run_id` / `token` examples in this document cannot be copied verbatim into a scoped entry.

How to use this reference:

- **Direct tools vs. wrappers**: This document covers the underlying platform tools, not a rigid step-by-step runtime script. If a Loop author provides a wrapper script, follow the node Skill (wrappers call these same tools underneath).
- **Where domain rules live**: Business requirements belong in the Loop handbook, and `read_task` returns the author's Skill for your specific node.
- **Awakened agents**: An agent awakened by the platform must operate within its existing `run_id` and `token` rather than starting a new Run.
- **Runtime configuration**: When receiving a Loop package or adapting local paths, agents, and services, use [separate runtime configuration](loop-config.md). Both `start_run` and child Loop calls load the installed version's configuration: inputs passed directly on the call take precedence, and explicit `bindings` replace the configured binding map as a whole. Existing Runs always keep the configuration snapshot captured at creation time.

## Task progression versus execution phases

Task orchestration (`status`) and individual execution attempts (`lifecycle_state`) operate at different layers and are not interchangeable. Choose the read tool that matches the layer you need:

- **`read_run(view="snapshot")`**: Lists every Task (including completed work) with its status, counts, wait reasons, errors, observer errors, and original-execution references. The platform derives this view directly from live Run state without storing a duplicate snapshot.
- **`read_run(view="next")`**: Lists currently actionable Tasks and active waiting reasons.
- **`read_timeline`**: Reads business progress only (objective, constraints, business state, progress entries, and committed result index).
- **`read_task`**: Returns one Task's dependencies, waiting reasons, and current execution attempt (`execution_state` and `last_transition` expose the active execution phase, submitted reports, and applied transitions). To inspect historical parameters, implementations, lifecycles, or transition history for earlier attempts, query `read_run` by execution ID.

Key lifecycle rules:

- **Retry vs. new round**: Retrying a Task keeps the same Task ID; scheduling another iteration round creates new Tasks.
- **Downstream progression**: Once a completion report commits outputs, the platform reevaluates downstream dependencies and the engine evaluates declared routes against the reported event.
- **`finish` scope**: Calling `finish` only releases the agent's operation token—it neither submits outputs nor completes a Task on its own.

## Run lists, attribution, and management

Run attribution (`created_by`) is a team display name used to organize records—not an account, authentication identity, or permission boundary, and it never alters objectives or authorization.

- Always use a display name explicitly provided or confirmed by the user; never infer it from the server's OS username.
- Once saved in the caller's client profile, `start_run`, `report_external`, and `manage_timeline(action="subscribe")` calls attach it automatically. Child Runs inherit their parent Run's attribution.
- Leaving the profile name unset never blocks startup; unattributed or historical Runs simply appear without an initiator name.

```sh
python3 scripts/call.py profile --name alex
python3 scripts/call.py profile
python3 scripts/call.py list_runs --arguments '{"created_by":"alex","query":"research","sort":"last_activity_at","limit":30,"root_only":true}'
```

Profile storage and overrides:

- The client stores the default name in `.config/loop-anything/profile.json` (override the file path with `LOOP_ANYTHING_PROFILE`; Skill updates never overwrite it).
- Passing `--created-by` or `arguments.created_by` on a creation call overrides the saved name for that Run, and `LOOP_ANYTHING_USER_NAME` overrides the saved profile default in the environment.
- If an optional profile file is corrupt, read queries proceed normally while creation calls emit a warning and omit the default—pass `created_by` explicitly or repair the file with `profile --name`.

**Filtering and paging `list_runs`**:

`list_runs` (and HTTP API revision 6 `GET /api/runs`) returns a paginated summary object `{runs, total, groups, loops, next_offset}` rather than a flat array, omitting execution history and result bodies (`groups` reports matching counts per person; `loops` includes archived Loop versions present in the matches). `limit` defaults to `50` (maximum `200`); pass `next_offset` as `offset` with identical filters to fetch the next page.

Supported filters:

- `created_by`: Exact display-name match; pass `""` (empty string) to list unattributed Runs.
- `query`: Searches Run titles, Run IDs, names, Loop names, and objectives.
- `loop_key`: Matches one installed Loop version; `loop_id`: matches all versions of a Loop; `status`: filters by runtime status.
- `sort`: `last_activity_at` or `created_at`, paired with `order`: `desc` or `asc`.
- `created_from` / `created_to` and `active_from` / `active_to`: Filter startup or activity timestamps in Unix seconds (inclusive lower bound, exclusive upper bound). Interpret human dates in the user's timezone.
- `archived`: `exclude` (default), `include`, or `only`.
- `root_only=true`: Lists top-level parent Runs; `parent_run_id`: pages through a parent Run's children.

`last_activity_at` updates on task dispatch, state transitions, committed results, meaningful progress updates, and explicit user actions—not on passive reads, heartbeats, observer check polls, or unchanged progress reports. Avoid calling `read_run` in bulk just to build summaries; filter with `list_runs` first, pick the target Run, and read its Tasks or records on demand.

**Updating, archiving, and deleting Runs and Loops**:

Discover library management capabilities via `read_capabilities(capability="run_library")`. Organizing library metadata (renaming, attributing, archiving) never restarts, recreates, or edits a Run's business workflow:

- **Update Run metadata**: Call `control_run(action="submit_request", request_id, run_id, operation="update_run", arguments={metadata_revision, title?, created_by?, archived?})` to rename, re-attribute, or archive/unarchive a Run (including ended Runs). Read `metadata_revision` from the `list_runs` entry (it is separate from the execution revision). Metadata updates never rewrite objectives, Tasks, or results (use Timeline tools for business changes), and archiving only hides a Run from default lists without stopping active work.
- **Delete an ended Run**: Call `control_run(action="submit_request", request_id, run_id, operation="delete_run", arguments={metadata_revision})` to remove an ended Run and its execution logs while preserving its Timeline (objective, constraints, business state, and committed results stay intact). Before deletion:
  - Active executions, unresolved user assistance, and unapplied remote receipts must be settled first (a caller's chat session may remain open after finishing its work).
  - A child Run cannot be deleted while its parent Run still needs its result; handle retained children explicitly before deleting a parent.
  - Deletion never cascades to other Runs, stops external compute jobs, deletes native CLI sessions, or removes external/NAS artifacts.
- **Archive, delete, or alias Loops**: Use draft tools to edit Loop definitions.
  - `manage_loop(action="archive", archived, key|draft_id, revision?)` archives or restores an installed version or draft (discoverable via `list_loops(include_archived=true)`).
  - `manage_loop(action="delete", key|draft_id, revision?)` deletes an entire draft (requires its current `revision`) or an unreferenced installed version. Versions still referenced by existing Runs, other Loops, or active release aliases cannot be deleted—repoint or delete aliases first, or archive the version to hide it from selection lists while historical Runs continue displaying their actual version.
  - **Published Loop Release Aliases**: Manage mutable release pointers (`alias -> immutable pkg-... key`) with `manage_loop(action="set_alias", alias, key, note?)`, `manage_loop(action="delete_alias", alias)`, and `manage_loop(action="list_aliases", loop_id?)`. Alias names match `[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}` (never starting with `pkg-`), cannot target archived or nonexistent keys, and record `previous_key` plus a compact swap history for instant rollback. Active aliases appear in `list_loops` and `/api/catalog`.
  - Deleting a Loop never removes source packages, recipient runtime configurations, or external artifacts. If an installed package directory contains runtime-generated files or user modifications, the platform preserves the entire directory as non-disposable data and returns `package_files_retained=true` with `retained_package_path` in the receipt.

## Continuing an existing Run from any entry

A Run lives on the platform instance and its Timeline—not inside a specific chat window. Agents connecting from different entries share the same platform state, so switching entries neither creates a new Run nor requires old chat transcripts.

1. **Locate the Run**: Read a known `run_id` directly, or search via `list_runs` by initiator, keyword, Loop, status, or date range (sorted by recent activity by default; paginate with `next_offset`—see [Run management](#run-lists-attribution-and-management)). If multiple Runs match ambiguously, ask the user which one to use rather than assuming the latest.
2. **Inspect state (read-only)**: Even without a token, `read_timeline` returns business objectives, constraints, state, progress entries, and the committed result index, while `read_run(view="snapshot")` returns execution status, Run settings, and the Loop handbook. Drill into specifics with `read_run(view="next")`, `read_task`, `read_timeline_data(collection="results", run_id=..., id=...)`, `read_run(view="plans")`, or `read_run(view="full")` (complete facts and history). Reading never acquires operation locks or interrupts other running agents.
3. **Run controls or plan edits**: For discrete runtime commands (such as pause/resume), call `control_run(action="submit_request")`—it returns the outcome directly, and `control_run(action="read_request")` retrieves the saved receipt later. For authorized task planning, call `acquire_run` to obtain a temporary Run-scoped token, perform your edits, and call `finish`.
4. **Update business goals when requested**: Use `manage_timeline(action="update")` to change an existing objective or constraints, inspect affected tasks, and report the implications to the user. Record domain decisions and supporting evidence in a task report or Timeline entry.

```sh
python3 scripts/call.py list_runs --arguments '{"query":"research","status":"running"}'
python3 scripts/call.py read_timeline --arguments '{"run_id":"RUN_ID"}'
python3 scripts/call.py control_run --arguments '{"action":"submit_request","request_id":"PAUSE_ID","run_id":"RUN_ID","operation":"command","arguments":{"action":"pause"}}'
```

Scope and token boundaries when continuing a Run:

- Platform-awakened node agents keep their prompt-assigned identity and cannot widen their write scope by connecting through another entry.
- Changing the Timeline objective keeps existing results intact and does not automatically invalidate or cancel older Tasks.
- When `read_timeline` returns `read_only: true`, you have no write rights (`scope_task: null` in a read-only view does *not* indicate global write scope). With a valid token (`read_only: false`), `scope_task` reflects that token's actual write boundary, while terminal Runs and already-dispatched Tasks remain protected. Passing an invalid or expired token fails explicitly rather than silently falling back to read-only mode.

## Execution identity and atomic writes

- **Lock-free reads**: Read calls return current state immediately without recording read dependencies or mutating the Run. Read whatever Task, Timeline, or historical records you need before submitting writes.
- **Transactional reports**: `report_task` authenticates via the caller's execution identity and deduplicates via a stable `report_id`. Inside a short database transaction, the platform validates execution ownership, branch scope, required output ports, and task dependencies—it enforces structural contracts, not whether a domain conclusion is still business-valid.
- **Atomic task batches & concurrency locks**: `edit_tasks` previews or commits ordered task changes atomically (if any operation fails, nothing is written). Settings edits via `control_run(action="change_settings")` check `settings.revision` to prevent overwriting concurrent settings updates (`settings.revision` is not a precondition for ordinary task edits or reports). When a network error leaves a write's outcome uncertain, retry with the exact same `report_id` and stable task/work keys.

## When awakened by a platform command

When the platform dispatches an Agent node, it launches the user-configured CLI command and pipes the Task prompt to `stdin`:

- Operate strictly within the supplied `run_id`, `task_id`, and `token` under the user's authorization—do not call `start_run` to create a new Run.
- Users configure their own agent models and CLI tools. Unless a timeout is explicitly set on the candidate configuration, the platform does not kill the agent process after a default time limit.
- Invoke platform tools through `scripts/call.py` (run from the Skill root directory or via its absolute path) using your prompt credentials. The runtime automatically binds your process to the originating platform instance—do not pass or reconstruct a server address, and never import internal platform Python modules or access its database directly:

```sh
python3 scripts/call.py read_task --arguments '{"run_id":"RUN_ID","token":"TOKEN","task_id":"TASK_ID"}'
```

Replace `read_task` with any tool name and pass its JSON payload via `--arguments`. `read_task` returns the node's author Skills and input/output contracts; submit outputs with `report_task(event="completed")`, then release your identity with `finish`.

### Completing one invocation

1. **Read context and contracts**: Review the supplied objective, constraints, Skill instructions, input values/sources (`source_records` identifies exact committed output revisions), and output ports. Fetch extra evidence as needed via `read_timeline_data`, `read_timeline`, or `read_run(view="snapshot")`. Check your write boundary: `scope_task: null` grants global Run scope, while a `scope_task` ID covers that Task and its descendants.
2. **Perform the node's work**: Follow the author's Skill instructions. If declared event routes influence your output, inspect them via `read_task` (when your report is accepted, the platform instantiates matching route Tasks automatically and lists them in `receipt.routes`). Use `edit_tasks` (`action="add_task"` or `action="build_plan"`) if you need to schedule dynamic work explicitly.
3. **Report completion**: Call `report_task(event="completed")` with a stable `report_id` and all declared `envelope.outputs` in one submission (pass `"outputs": {}` when the task declares no output ports). When routes fire, your outputs and the generated downstream Tasks validate and commit together. Confirm both `ok: true` and `accepted: true` in the JSON receipt; fix any rejected submission without duplicating downstream Tasks.
4. **Check remaining in-scope issues**: Call `read_run(view="next")` to verify no unresolved issues remain in your scope. Once your Task is completed, issues are handled, or you have explicitly paused on user input via `defer_task`, leave scheduled downstream work to the Engine—you do not need to drain the queue, and ready child Tasks can already dispatch before their parent agent calls `finish`.
5. **Release your identity and exit**: Call `finish`, verify `ok: true` and `finished: true`, and exit. (`finish` only releases your operation token; it neither submits outputs nor marks the overall Run objective complete—see [Engine advances terminal states](#engine-advances-terminal-states).)

For a task declaring one string output port named `result`, the completion payload looks like:

```json
{"run_id":"RUN_ID","token":"TOKEN","task_id":"TASK_ID","event":"completed","report_id":"STABLE_DELIVERY_ID","envelope":{"outputs":{"result":"Actual work result"}}}
```

Always report the exact output ports declared by the task (or `{}` when none are declared), then release your token:

```sh
python3 scripts/call.py finish --arguments '{"run_id":"RUN_ID","token":"TOKEN"}'
```

Execution notes and safeguards:

- Always check `"ok": true` in the JSON response (`scripts/call.py` exits with code `2` on failure). Conversational text claiming completion never substitutes for an accepted tool receipt. Current tools do not require `seal`.
- If a timeout leaves a call's outcome uncertain, read current state (`read_task` / `read_run`) before deciding what to do next—never blindly resubmit with altered keys that would duplicate Tasks.
- Dispatched file bindings inline the entry Skill text; resolve relative or conditional file references against `resolved_path`. (`read_loop` and `read_run(view="snapshot")` provide the Loop-level Skill; `read_task` provides node-level Skills.) Use your agent's native tools for ordinary local file reads and script execution.

## Starting from the user's Agent

Inspect the chosen Loop and (when continuing prior work) the target Timeline, then call `start_run` with a stable `request_id`, Loop `key` (or `alias`), and `title`:

- **Release aliases & version pinning**: `start_run.key` accepts an immutable `pkg-...` key, `alias:<name>`, or a matching release alias name (or pass `alias="<name>"`). The platform resolves the alias at Run creation time, pins the concrete immutable `key` on the Run, and records `resolved_from_alias` so in-flight Runs never drift when an alias is later promoted or rolled back. `kind="loop"` child calls resolve aliases at child-Run launch time with the same pinning semantics.
- **Draft-only execution scope (`draft_only`)**: Pass `start_run(draft_only=true)` (or set `limits.draft_only=true` in the Loop definition) when launching meta-optimization or evaluation Runs whose dispatched Agents should iterate on drafts and offline replays without publishing releases, mutating aliases, archiving/deleting Loops, or mutating/unlocking locked `eval_cases`. `draft_only=true` is enforced server-side via a Run-scoped tool route (`/runs/<run_id>/executions/<token>/api/tools`) and inherited automatically by child Runs and continuations.
- **Continuing a Timeline**: Passing an existing `timeline_id` continues saved work without re-initializing existing Timeline goals. When starting a new Run after an interruption, the Run retains the Timeline and observes prior in-flight external jobs rather than resubmitting them.
- **Entry execution**: The engine schedules configured entry nodes automatically and follows declared routes. If `start_run` returns an entry Task and temporary token for a manual (commandless) Agent entry, complete that Task, report its output, and `finish` its scope. If the Loop defines no initial seed tasks, read the Timeline and Loop handbook, then arrange the opening tasks via `edit_tasks`.

## Branch ownership and operation scope

- **Global vs. branch scope**: With a valid operation token, `scope_task="<task_id>"` scopes mutations to that Task's subtree, while `scope_task=null` grants global Run scope. Ordinary node agents own only their branch; declared entry Tasks, fallback agents, explicitly triggered routing-decision nodes, and an explicitly configured `global_agent_node` receive global scope.
- **Ownership (`parent_id`) vs. data flow (`inputs` / `after`)**: `parent_id` defines Task ownership independently of input wiring and `after` ordering dependencies. Tasks instantiated from the same Node template may live in separate branches, and reading a sibling branch's committed output never grants write permission over that sibling.
- **Assigning parentage**: `edit_tasks` (`add_task` / `build_plan`) attaches newly created Tasks under `scope_task` by default (global agents default to their awakening Task). You may specify any in-scope `parent_id` explicitly, and global agents may pass `parent_id=""` to create a top-level Task. Parentage is immutable once created. A shared fan-in aggregation Task belongs to the upper-level creator scope—not to every branch whose outputs it reads.
- **Permitted edits**: Branch agents can update `inputs`, `parameters`, `implementation`, and `after` dependencies on *undispatched* Tasks inside their subtree. Already-dispatched Tasks are always protected. Changing global Run settings, pausing/ending a Run, or handling Run-level user requests requires global scope.
- **Concurrent reasoning & parallel dispatch**: Parent, child, global, and sibling branch identities can run and reason concurrently; commits validate execution identity, scope, and Task state atomically, while execution of any individual Task stays strictly exclusive. Once your awakening Task and in-scope issues are resolved, call `finish` (releasing only your own token) so the Engine can dispatch downstream agent Tasks in parallel rather than waiting for one session to run everything serially.

Platform scope checks govern platform tool calls, not OS filesystem sandboxing. External files and services follow user configuration—Loops that edit local files concurrently should isolate working directories per branch or add explicit `after` dependencies.

## Common runtime operations

- **Inspect active work and results**: `read_run(view="snapshot")` shows current execution status, settings, and the Loop handbook; `read_run(view="next")` lists actionable Tasks and open issues. `read_timeline.records` lists record IDs, types, and latest revisions, while `read_timeline_data(collection="results", run_id=..., id=...)` fetches full result payloads. Leave healthy running or waiting scripts alone—they do not need agent takeover.
- **Submit Agent node results**: Call `report_task(event="completed")` with the declared outputs (inspect `read_task` if you need port specs); results take effect immediately. Never submit results on behalf of script, event-wait, or approval nodes.
- **Instantiate plan templates (`build_plan`)**: List templates via `read_run(view="plans")`, then call `edit_tasks(action="build_plan")` with template `name`, a stable `key`, parameter `values`, and an optional `round` label (a task-creation route can propagate the triggering Task's label via `round: {"$": "task.round"}`).
  - Unconditional steps and steps whose `when` condition evaluates true are scheduled; pass `steps.<step>.skip=true` to omit a step explicitly.
  - Omitting a step creates no Task, placeholder, or synthetic output (`receipt.omitted` and scheduling logs explain why), so downstream consumers of an omitted producer must be wired to an explicit reusable input source.
  - Reusing a `build_plan` `key` requires identical parameters and scheduling—it never silently withdraws already-created Tasks. Explicitly cancel unneeded existing Tasks so historical facts remain intact.
- **Relabel workspace rounds (`set_task_rounds`)**: For existing Tasks created without a `round`, call `control_run(action="submit_request")` with `operation="set_task_rounds"` and `arguments={"rounds": {"TASK_ID": "Round label"}}` to set workspace UI display labels (pass `{"rounds": {}}` to clear them).
- **Schedule a single node (`add_task`)**: Call `edit_tasks(action="add_task")` for a declared non-entry node with a stable `key`, `node_id`, `inputs`, and optional `parameters`, `implementation`, `after`, and `round`. Wire downstream tasks using the returned Task ID and pre-allocated output record IDs rather than handwriting raw Task structures.
- **Modify, cancel, or retry Tasks (`change_task`)**: Call `edit_tasks(action="change_task", operation="update"|"cancel"|"retry")` to edit `inputs`, `parameters`, `implementation`, or `after` (predecessor Task IDs) on undispatched Tasks, cancel unneeded waits/tasks, or retry failed Tasks. Always verify external side effects before retrying, and never treat healthy running scripts as repair targets.
- **Preview and commit batched task edits**: `edit_tasks` executes either a single operation (`action="add_task"|"build_plan"|"change_task"`) or an ordered atomic batch via `changes=[{"tool": "add_task"|"build_plan"|"change_task", "arguments": {...}}]`:
  - Pass `preview: true` with `changes` to check scope and inspect before/after Task states, actual generated Task IDs, and omission reasons without writing or dispatching anything. To attach a successor Task after a newly expanded `build_plan` in the same batch, read the generated IDs from `preview.changes[].after`, add them to `add_task.after`, preview again, and then commit with `preview: false` (never reimplement the platform's ID-generation algorithm yourself).
  - Committing with `preview: false` rolls back the entire group on any error and returns `{run_id, revision, applied}` (read the Timeline or Run snapshot afterward if you need expanded details).
  - `edit_tasks` transactions do *not* include `report_task`, `control_run(action="change_settings")`, or `finish`, and separate CLI helper calls run as separate transactions.
  - **Cycle rejection**: Any added or edited dependency cycle rejects the entire write without creating partial Tasks or results. Iterative Loops advance by scheduling new batches/rounds—a single runtime dependency graph cannot wait cyclically on itself. Inspect current Tasks and input sources to fix the cycle.
- **Run-level controls (`control_run`)**:
  - `pause` / `resume`: Preserves the same Run, committed results, pending Tasks, and routing rules. `pause` halts new business Task dispatch without freezing already-started external jobs; `resume` continues normal scheduling without rebuilding work.
  - `change_settings`: Updates authorized Run settings using the latest `settings.revision`.
  - Additional operations: `terminate`, `release_gate`, and `retry_notification`.
- **Defer when authorization is insufficient**: If an action exceeds your current user authorization, call `defer_task` detailing the exact user input required—never fabricate completion or expand authorization on your own.
- **Verify and release**: Re-read `read_run(view="next")` after mutations. Once your Task and in-scope issues are resolved or explicitly waiting, call `finish`; your token expires immediately and the Engine dispatches scheduled successors.

## Selecting node implementations

`read_loop.implementations` lists each node's implementation candidates and defaults. Both single-candidate and multi-candidate nodes use `{options: {ID: configuration}, default: ID-or-null}`. Switch implementations through runtime bindings rather than duplicating a Loop package:

- **At Run startup (`start_run.bindings`)**: Map node IDs to candidate IDs, e.g., `{"train": "cluster"}`. Omitted nodes inherit Loop defaults; mapping a node to `null` leaves its selection unset.
- **Run-wide override (`control_run(action="change_settings").change.bindings`)**: Replaces the Run's entire binding map using the current `settings.revision`—include any existing overrides you intend to keep.
- **Batch or Task override**: Set `edit_tasks(action="build_plan").steps.<step>.implementation` for a template batch, or `edit_tasks(action="change_task").implementation` on an undispatched Task (or together with `operation="retry"` on a failed Task after checking side effects). Passing `""` (empty string) clears the override and restores inheritance from the Run.
- **Precedence**: **Task override > Run binding > Loop default**. `read_task` shows available candidates, the effective selection, and the resolved execution context.

Already-dispatched executions keep the implementation snapshot selected when they launched. A node lacking candidates or a default does not block `start_run`—the engine reports `missing_implementation` only when a Task for that node actually needs to dispatch. Select a valid implementation or wait explicitly for user configuration; never fabricate outputs.

## Recovery and new user requirements

- Unresolved runtime issues can be handed to a configured fallback Agent according to the recovery policy in the Loop handbook.
- When the user changes requirements, update the Timeline first, inspect affected Tasks, and ask the user before altering work beyond their explicit request.
- When an operation fails with a state conflict or error, re-read current state and revise your plan—never create a parallel batch or a duplicate Run to bypass a conflict.

## Engine advances terminal states

The business objective lives on the Timeline. Task queries never decide Run completion or spawn synthetic completion-decision Tasks; instead, configure completion through `control_run(action="change_settings")` and let the Engine advance the Run's terminal state:

- **Mechanical completion (`completion_rule`)**: Uses deterministic expressions (`eq`, `le`, `ge`, `add`, `len`, `and`, `or`, where `and`/`or` short-circuit in order). Each `path` is a dotted string or an array of path segments (use segment arrays when a record ID contains dots, e.g., `["records", "metric.round-2", "score"]`). Available roots:
  - `settings`: Run settings
  - `inputs`: Run inputs
  - `records`: Latest committed formal value per record ID
  - `completed`: Completed Task count per node ID
  - `active_tasks`: Count of unfinished business Tasks
  - Referencing a not-yet-written record defers rule evaluation only if evaluation actually reaches that operand; type mismatches surface as real runtime issues.
- **Agent-decided completion (`termination_signal`)**: Set `termination_signal` to the completion rationale. The Engine transitions the Run to `completed` and records both the rationale and the Timeline revision. (By contrast, `control_run(action="terminate")` aborts a Run as `terminated`.)

Example `completion_rule` requiring at least two completed `review` Tasks and zero other in-flight business Tasks:

```json
{"completion_rule":{"op":"and","args":[{"op":"ge","args":[{"path":["completed","review"]},2]},{"op":"eq","args":[{"path":"active_tasks"},0]}]}}
```

Terminal transition safeguards:

- Include `"active_tasks" == 0` (or equivalent in-flight conditions) whenever needed so an early metric match does not cut off required ongoing work—entering a terminal state cancels unfinished Tasks and rejects subsequent reports without rolling back external side effects.
- Having zero active Tasks does *not* automatically mark a Run complete, and calling `finish` releases only the current agent token. After writing `termination_signal`, call `finish` so the Engine can apply the terminal transition; never invent dummy terminal nodes or extra completion-decision Tasks.
- You can designate a standard agent node for global decisions via `edit_loop(action="set_loop").global_agent_node` or `control_run(action="change_settings").change.global_agent_node` (reusing that node's agent implementation; empty defaults to `fallback`). Setting `global_agent_node` only configures eligibility—it never schedules Tasks or launches agents automatically, and unresolved runtime failures still route to `fallback`.

## Notification destinations

Call `notifications_config(action="read_channels")` to list configured outlets, and choose a Run's default outlet via `start_run.notification_route` or `control_run(action="change_settings").change.notification_route` (`"workspace"` targets the built-in platform notification area, shared by ordinary task notices). Personal delivery routes live in platform or Run settings, never inside a Loop definition.

See [notifications.md](notifications.md) for sending notices, questions, replies, and adapter setup:

- `notify` uses the caller's current identity (branch agents automatically link their `task_id`). Retry uncertain sends with the same key and content, and never schedule a dummy business Task merely to send a message.
- Asking a question does not pause other Tasks. When an answer is required before proceeding, schedule an explicit wait node, `finish` your current Task, and allow the agent process to exit rather than holding it open.
- **Inspecting and driving waits**: `read_task.execution_state.wait` displays start times, event correlation keys, and deadlines. Deliver external replies or events via `send_event` with a stable `event_id` and a payload matching the waiting node's declared outputs (duplicate `event_id` calls are safely deduplicated). Use `edit_tasks(action="change_task", operation="cancel")` to cancel a pending time or event wait without retracting already-committed upstream outputs.

## Agent exits and failure notifications

- **Unexpected exits vs. explicit waits**: The engine records abnormal Agent exits; always inspect the failed Task and the Loop handbook's recovery policy before retrying. Explicit pauses and user-input waits are *not* failures. If an older command process cannot be confirmed stopped, its execution identity stays locked—preventing a second executor from starting on that same Task or native CLI session while unrelated Tasks continue normally. Resuming an interactive CLI agent likewise requires confirming that the prior process exited. One agent's exit never releases another agent's operation token.
- **Notification delivery outcomes**:
  - Non-zero exit codes, timeouts, or unconfirmed deliveries record a notification failure.
  - Referencing an explicitly named outlet that is not yet configured records `waiting_configuration` until configured and retried, without counting as an unexpected failure or triggering fallback.
  - New Runs without an external outlet default to `"workspace"` (which can also be selected explicitly), and a default outlet configured without an external send command likewise posts to `"workspace"`.
  - Pre-execution notifications run concurrently with Task startup, whereas a pre-execution pause gate holds its Task until released.
- **Branch failure counters**: Failure counts are tracked separately per branch. When escalating to global fallback, the engine inherits the longest unresolved branch failure chain—not the sum of parallel branch failures. Resuming a Run clears these failure counts.

## Unified event and result reporting

`report_task` takes `task_id`, `event`, and a stable `report_id` (check `read_task` first if you need the latest `lifecycle_state` or last transition):

- **Caller authentication**:
  - Scripts and observers authenticate with `execution_id` from their `stdin` JSON context.
  - Platform-awakened node agents pass `run_id` and their prompt `token`.
  - Agents called through a scoped `tool_url` have their identity filled automatically.
  - Interactive clients making manual updates acquire a temporary Run operation scope first.
- **Payloads by event**:
  - `event="completed"`: Bundles all declared `envelope.outputs`, plus optional `envelope.state` updates and `envelope.operations` task arrangements in one atomic commit. Global-scope reports may fill missing semantic settings, whereas updating an established objective or constraint uses `manage_timeline(action="update")`. Reporting `completed` does *not* release an agent's operation token—`finish` is still required.
  - `event="progress"` (and similar non-terminal events): Carries `detail` without publishing formal outputs or triggering downstream Tasks.

```json
{"task_id":"TASK_ID","report_id":"STABLE_DELIVERY_ID","event":"completed","envelope":{"outputs":{"result":"Actual result"}}}
```

Receipt checks and idempotency:

- Always verify `ok=true` and `accepted=true`. If an event is syntactically valid but uncovered by the current state's transition rules, the platform returns `accepted=false` and preserves the existing state, event, and issue reason—inspect current Task state and rules before retrying.
- On an uncertain network response, retry with the *same* `report_id` and content (identical retries do not duplicate outputs, whereas changing content under an existing `report_id` fails). Expired execution or operation identities cannot write again.

**Reporting from Python scripts, CLIs, and asynchronous observers**:

Command and observer scripts read their JSON execution context from `stdin`, where `context["report_client"]` provides the absolute path to `scripts/report.py`. Scripts can either import `report_client` in Python or call it from the shell—allowing authors to wrap existing scripts without modifying remote services:

```python
import importlib.util, json, sys
context = json.load(sys.stdin)
spec = importlib.util.spec_from_file_location("loop_report", context["report_client"])
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
# Submit after completing and verifying the business work; process exit alone is not business success.
client.report(context, "completed", report_id="final", envelope={"outputs": {"result": "Actual result"}})
```

CLI equivalent: `python3 REPORT_CLIENT completed --context context.json --data @report.json`.

- **Asynchronous submission and observer polling**:
  - A submitter script reports `event="submitted"` with `external_id` and optional `poll_after` (seconds).
  - The observer script reads `context["external_id"]` and reports `progress` (`detail`) or `completed` (`envelope`), reporting `failed` *only* on confirmed external business failure.
  - **Query failure (`check_error`) vs. job failure (`failed`)**: If an observer poll fails to query the remote service or raises an exception, it is recorded as `check_error` rather than `failed`. Authors may explicitly route `check_error` to `agent` when fallback is enabled; otherwise the issue stays open for attention. Calling `edit_tasks(action="change_task", operation="retry")` after a `check_error` resumes polling the *original* `external_id` in its pre-handoff monitoring state (without simultaneously altering inputs or implementation). Use a full Task retry—after checking side effects—only when the external job genuinely failed and needs resubmission.
- **Stdout JSON reports vs. direct tool calls**:
  - Agent nodes must always call `report_task`.
  - Command scripts may either call `report_client` or print one explicit JSON report object to `stdout`:
    - Completion: `{"event":"completed","envelope":{"outputs":{"result":"Actual result"}}}`
    - Submission: `{"event":"submitted","external_id":"JOB_ID","poll_after":10}`
    - Observer poll: `{"event":"progress", ...}` or `{"event":"completed", ...}`
  - If a `stdout` JSON report omits `report_id`, the platform defaults it to the current invocation ID. Bare output dicts and `status: "waiting"` responses are rejected. Once a script calls `report_client` directly, tool receipts are authoritative and `stdout` may contain ordinary log output.

### Transitions and duplicate reports

The node's transition matrix decides whether `(current_state, event)` is valid, while `report_id` identifies a single logical event within an execution attempt:

- State validation, output persistence, receipts, and completion hooks commit in a single transaction. Concurrent or retried reports with identical `(report_id, content)` succeed idempotently once; reusing a `report_id` with different content fails; a genuinely new event requires a new `report_id`.
- Matrix edges can fire more than once per Task: `progress` can self-loop, and if an execution leaves state `A` and later re-enters `A`, `A`'s outgoing edges apply again. Once `A` is exited, incoming events evaluate strictly against the new current state's edges, and `completed` Tasks reject all further reports.
- The transition matrix controls state transitions only—it does not run arbitrary state-entry commands or custom notification rules. Platform hooks deduplicate per `(hook, Task)`, so repeatedly re-entering or observing a state will not emit repeated notifications.

### Task revisions and execution attempts

- **Revision tracking**: Every new Task starts at `task_revision = 1` (returned by `read_task` and `edit_tasks(action="change_task")`). Edits to `inputs`, `parameters`, `implementation`, or `after` increment `task_revision`, whereas same-configuration retries, observer `check_error` recovery, and no-op edits leave it unchanged.
- **Per-attempt snapshots**: Each execution snapshots its `task_revision`, `task_spec`, resolved input/parameter/implementation values, Run `settings.revision`, and consumed input record versions. Thus attempt 2 (a plain retry) may still run `task_revision = 1`, while attempt 3 (after a parameter edit) runs `task_revision = 2`. Audit history stores before/after revisions, configurations, reasons, and identifiable actors (never secret tokens).
- **Downstream stability**: Downstream consumer Tasks retain their existing Task IDs and output record IDs—they are not rebuilt automatically when an upstream Task changes. Similarly, changing Run default bindings or publishing new input-record versions does not rewrite a Task's declaration or increment its `task_revision`. Legacy records predating revision tracking appear as `unrecorded` and begin tracking forward from their next edit or execution without synthetic backfilling.

### Recovery scheduled by the state machine

When a reported event transitions to `state="retry"`, the platform records the retry transition and puts the Task into `retrying`, waiting for the current process to exit and release its identity before re-dispatching (`read_task.execution_state.retry` reports `pending` / `applied` / `blocked` / `superseded` plus resolved retry parameters). Agents must still call `finish` after reporting. Likewise, an explicit state transition to `agent` allows `finish` to hand the issue off to the configured fallback agent, whereas all other unresolved issues follow normal branch-scope rules.

Recovery guardrails:

- **Retry in place**: Never call `edit_tasks(action="add_task")` as a substitute for retry—automatic and manual retries share Task revisions, parameter contracts, and scope. Replay uncertain retry reports with the exact same `report_id` and content (already-applied transitions will not re-mutate parameters or resubmit twice).
- **Post-restart safety**: If a platform restart leaves an old process's outcome unknown, verify on the host that the process stopped and inspect external side effects before calling `edit_tasks(action="change_task", operation="retry")`—the platform never gambles on automatic resubmission.
- **Stale observer checks (`stale: true`)**: A receipt with `stale: true` (returned cleanly by bundled `scripts/report.py`) means that observer cycle already ended or a retry/recovery replaced its credentials. The payload is kept strictly as historical evidence and does not advance Task state—exit that stale check loop immediately (genuinely invalid credentials still fail normally).
- **Command startup vs. domain failure**: `failure_kind="command_start"` means binary or `cwd` launch failed; `failure_kind="agent_command"` means an abnormal agent CLI exit. Neither proves that external training or business work failed. Read the raw error and resolved `cwd`, verify the command and agent login/trust configuration, and never modify local CLI trust settings or resubmit external jobs on your own.

## Discovering capabilities and Task references

- **Capabilities**: `read_capabilities` lists the connected service's active capabilities, tools, and documentation pointers without acquiring operation rights. Always treat the current entry's advertised list as authoritative—scoped entries permit only their listed tools (never swap server URLs to bypass scope), and background processes can read version/capability identifiers from `context.platform`.
- **Symbolic Task references**: `read_run(view="refs")` resolves stable symbolic Task `ref` names to Task IDs and output record IDs. In `edit_tasks(action="add_task")`, `ref`, `after_refs`, and `task_ref` / `task_refs` input sources resolve to concrete dependencies at write time (`build_plan` and route receipts also return resolved references; see [contracts.md](contracts.md)).
- **Execution terminals**: The platform natively provides live agent output streaming and optional interactive PTY terminals (see [execution terminals](terminal.md))—do not build separate log pages or sidecar interaction services.
