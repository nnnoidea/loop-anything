# Persistent work, session continuation and monitoring

A **Timeline** persists independently of individual Runs. It captures user intent across two semantic fields—`objective` (what is to be accomplished, including success criteria) and `constraints` (method, time, resource, and authorization boundaries)—alongside chronological progress entries, decisions, and evidence references. Keep effective requirements distilled in `objective` and `constraints` rather than archiving raw user chat messages, and never expand authorization beyond what the user granted.

## Begin or resume work

When working with an existing resource, read its Run, Timeline, or Loop by its known ID first; the client resolves its originating platform automatically and returns `work_id`. Pass `--work WORK_ID` when registering a new session or creating linked work so a changed default space never splits one workflow across servers. For brand-new standalone work, your first discovery or creation call uses the default space and returns its `work_id`. Managed platform wake-ups already carry this binding automatically—no server-address copying is needed.

1. **Check prior explorations**: Before starting new work on a recurring topic or benchmark, call `list_timelines` (with `view="search"`, `tag`, `loop_id`, `status`, or `query`) or `compare_timelines` to review historical scores, decisions, and approaches that already succeeded or failed.
2. **Start or attach a Run (`start_run`)**: Call `start_run` with a stable `request_id`, Loop `key`, and `title`. Supply `objective`, `constraints`, and optional `tags` (topic/benchmark labels for future search and comparison; update tags anytime via `manage_timeline(action="set_tags")`), or pass an existing `timeline_id` to continue prior work. A registered session can also include `session_id` and `session_token` to link the conversation. Optional `start_run` fields for team collaboration and per-Run routing:
   - `goal_id`: Links the new or resumed Run's `timeline_id` to an existing collaborative goal or sub-item in the same transaction.
   - `config`: Single-Run configuration override (`inputs`, `bindings`, `implementations`, `flow_agent`, `agent_models`, `skill_addendum`), applied only to this Run's snapshot via `configuration.apply` without modifying the installed package's shared `loop-configs/<key>.json` (explicit top-level `bindings` take precedence if both are passed).
   - `agent_executor`: Executor ID for agent dispatch (populated automatically from your personal `spaces --agent-executor` setting when omitted; pass `""` or `null` to skip your saved default for one Run). Assigns `executor` *only* to `kind="agent"` candidates and `flow_agent` entries lacking an explicit `executor` or `dispatch` (explicit `config` settings take precedence, and `command` / `external` scripts are never redirected to a personal laptop), and propagates automatically to child Loop Runs created by `kind="loop"` nodes. (Package `smoke` checks against a platform database also verify that `kind="loop"` candidate `loop.key` targets are installed.)
   - **Handling manual entries**: The receipt returns the Run and Timeline IDs. If a declared entry requires the starting Agent to supply its output, the receipt also provides `entry_task_id` and a temporary token—report that entry result and call `finish`.
3. **Arrange initial tasks (for seedless Loops)**: The engine dispatches configured entries and arranged tasks automatically. When a Loop starts without initial seed tasks, read the Timeline and handbook, arrange the opening tasks via `control_run(action="submit_request", operation="edit_tasks")` or `acquire_run` (for a temporary editing scope), and call `finish` when done.
4. **Inspect, pause/resume, or continue**: Read existing Runs directly. `pause` and `resume` operate on the same Run, whereas starting a new Run on an existing `timeline_id` continues prior progress and observes still-running tasks under their original identities. Explicit waits notify whichever session requested them.
5. **Register conditional wake-ups**: To exit while waiting on an asynchronous condition, register your live CLI session via `work_session(action="register")` (supplying `native_session`, your current Agent PID, and a resumable implementation), then register the wait via `wait_for` using those session credentials.

Reading and updating Timelines:

- `read_timeline(run_id=...)` returns compact business state, the saved result index, and the latest 50 progress entries across all contributors. When `entries_complete=false`, page through earlier entries on demand via `read_timeline(timeline_id=...)`—starting a new method never requires reading full execution logs, and current Task arrangements live in `read_run(view="snapshot")`.
- Record distilled progress milestones and decisions rather than raw chat transcripts.
- `manage_timeline(action="update")` requires the current Timeline `revision` and returns an instruction to inspect the entire Timeline—especially ongoing tasks—and report the impact to the user. Always perform that inspection, and let the user decide any task changes: never automatically pause, cancel, invalidate, or rearrange running work simply because the objective changed.

## Collaborative goals and composite candidates

Multi-person or multi-Run initiatives (such as monthly release integrations or shared research milestones) use a lightweight two-level hierarchy (`root goal -> sub-items`) managed through the `goals` tool (`action` in `"list" | "read" | "save" | "publish" | "need"`):

- **`goals(action="list", include_needs?)`**: Lists goals (and optionally open/recent `needs`). Each root goal (`parent_goal_id == null`) includes `child_count` and rolled-up sub-item `counts` (`{blocked, running, ready, merged, todo, total}`).
- **`goals(action="read", goal_id=...)`**: Returns `{goal, ancestors, tree_goals, goals, timelines, results, needs, notices}`:
  - `goals` lists direct sub-items with attached `timelines` (each carrying `activity` and `outputs` for direct result selection) and an automatically computed `derived_status`:
    - `"blocked"`: An unclosed/unreported `need` or stopped producer exists.
    - `"merged"`: Referenced by the root goal's latest composite candidate.
    - `"ready"`: A `kind="result"` deliverable has been published.
    - `"running"`: An attached Timeline has an active running Run.
    - `"todo"`: Otherwise.
  - `results`, `needs`, and `notices` span the entire `root_id` tree.
- **`goals(action="save", ...)`**: Creates a root goal or sub-item when `goal_id` is omitted (`key`, `title`, plus optional `objective`, `constraints`, `parent_goal_id`, `group_route`, `timeline_ids`, `members`), or updates an existing goal when `goal_id`, `revision`, and `change` are supplied. Keep the hierarchy to two levels (`root goal -> sub-items`): configure notification `group_route` on the root goal, and put simple assignee attribution (`members: [{"name": "..."}]`) plus `timeline_ids` on sub-items (or pass `goal_id` directly to `start_run`).
- **`goals(action="publish", goal_id=..., key=..., title=..., author=..., summary=..., kind?="result"|"progress"|"decision", timeline_id?, record?, artifact?, source_result_ids?)`**: Unifies progress updates, decisions, and deliverables across automated child Loops, manual Timelines (`record={timeline_id, id, revision}`), and external companion artifacts (`artifact`). On a root goal, publishing `kind="result"` with `source_result_ids=[...]` (referencing selected sub-item result IDs) creates a lineage-tracked composite release candidate and computes version-over-version inclusion/removal diffs.
- **`goals(action="need", op?="open"|"close"|"retry_notice", ...)`**:
  - `op="open"`: Opens a dependency or blocker; requires `goal_id`, `key`, `requester`, `text`, plus optional `target` (waiting on an upstream item's deliverable), `consumer_timeline_id`, and `result_id`.
  - `op="close"`: Closes an open blocker so it no longer marks the item `"blocked"`; requires `need_id`, plus optional `resolution`, `result_id`, and `status` (`"resolved"` [default] or `"withdrawn"`).
  - `op="retry_notice"`: Retries a failed group notification by `notice_id`.

## Loop-defined business state

Loops define and interpret their own structured business state:

- Optional `state.types` metadata supplies `summary` field names for UI/compact display. Schemas or update modes described in a Loop handbook act as domain conventions, not platform-enforced permission gates, and updating or switching a Loop never re-validates or migrates already-saved state values.
- **Reading state**: `read_timeline` (by `run_id` or `timeline_id`) includes compact `business_state` summaries (declaring coverage and preserving exact record IDs) alongside active execution references. Use `read_timeline_data(collection="state", timeline_id=..., type?, id?, revision?, offset?, limit?)` and `next_offset` to page through full current or historical records. State submissions are non-destructive: omitting an existing direction, question, or record from a batch never deletes it.
- **Atomic commits (`envelope.state` and `envelope.operations`)**:
  - A `report_task(event="completed")` payload can bundle `envelope.state` updates (`{type, id, value, refs?}`), `envelope.outputs`, and `envelope.operations` (`[{tool, arguments}]` for `build_plan`, `add_task`, and `change_task`). State, outputs, and task arrangements commit together in one database transaction (no external commands run inside this transaction), with a stable `report_id` protecting against lost network replies.
  - Whenever a record's `value` or `refs` change, the platform saves a new revision while retaining prior revisions (unchanged values and `refs` reuse the existing revision). Each entry in `refs` pins either `{type, id, revision}` (business state evidence) or `{record, revision}` (execution output evidence) in the same Timeline.
  - **Cross-Run experiment keys**: `build_plan.work_key` binds a logical business operation across Runs—reusing `work_key` with identical arguments returns the original arrangement, whereas altered contents conflict (use a new `work_key` for a deliberate new experiment). `add_task.after_work=[{key, step}]` wires dependencies directly onto steps of those arrangements, including retained experiments from prior Runs.

## Managed planning

When a user asks for a custom one-off workflow that coordinates existing Loops, track the overall objective and progress on a standard Timeline. At each asynchronous boundary, anchor your pause on a concrete observable signal so the Agent process can exit cleanly:

- **Prefer platform facts or background readiness checks**: Watch a Run or Task result when one exists, or use an existing monitor / readiness script for external conditions (the script may poll while the Agent process exits, reserving semantic judgment for the wake-up turn).
- **Register only the immediate branch**: Do not pre-register speculative future hops. For instance, wait for evaluation to finish first, read the score on wake-up, and *only if* it improved register a wait for 8 available GPUs. Write `wait_for.message` in the user's language stating both the trigger and next action (e.g., `"Wait for evaluation to finish and compare with baseline; if improved, wait for 8 GPUs"`), keep the receipt, `finish` any held execution scope, and exit. Upon waking, re-read the Timeline, act on the evidence, and acknowledge the wait.
- **Handle missing signals explicitly**: When no reliable automated trigger exists, propose a concrete signal first (such as a user reply or a marker file). If periodic Agent polling is the only viable fallback, explain the gap and ask the user to choose between manual continuation or scheduled polling with an explicit cadence and stop condition—record the pending question on the Timeline and wait for confirmation rather than running an in-process `sleep`/read loop. (Explicit user instructions like *"check every 30 minutes until 8 PM tonight"* already supply this confirmation.)
- **Run agreed schedules via the host scheduler**: Record the agreed schedule on the Timeline with `append_timeline(kind="decision")`, then configure the interval and wall-clock cutoff (`until`, interpreted in the user's timezone; per-run command timeout governs a single invocation) using the built-in scheduler (see [Local schedules](local-scheduling.md)):
  - Register and explicitly start the schedule once in the host registry (`loop-anything client local --root <schedule_directory> …` for web plans) with a stable schedule ID for retries.
  - Because `start` runs in the foreground, launch it as a separate background host process with its own output redirection so the Agent can exit immediately.
  - Before exiting, call `wait_for` with `sources={"job": {"kind": "schedule", "id": "SCHEDULE_ID"}}` and `condition={"op": "eq", "args": [{"path": "job.terminal"}, true]}` for a one-off job (or a matching result/stop condition for recurring schedules). The platform watches the registry while the Agent is away; on wake-up, inspect `job.status`, `job.last_result`, and `job.error`, acknowledge the wait, and continue.

## Wait without a business Loop

`wait_for` takes your registered session credentials, `timeline_id`, a stable `key` (reuse keys only for identical registrations), `sources`, `condition`, and an optional continuation `message`.

Supported `sources`:

- `{"kind": "run", "id": run_id}` — exposes `status`, `revision`, `records`
- `{"kind": "task", "id": run_id, "task_id": task_id}` — exposes `status`, `revision`, `outputs`
- `{"kind": "monitor", "id": monitor_id, "max_age"?: seconds}` — exposes `status`, `at`, `data`, `call_id`
- `{"kind": "schedule", "id": schedule_id}` — exposes `status`, `terminal`, `last_result`, `error`

Condition evaluation and wake lifecycle:

- **Deterministic evaluation**: Conditions use the standard `path` / `op` / `args` syntax—for example, `sources={"experiment": {"kind": "run", "id": "..."}}` with `condition={"op": "eq", "args": [{"path": "experiment.status"}, "completed"]}`. Only explicitly typed conditions are evaluated (never inferred from prose), and missing or stale readings evaluate to *unknown* rather than `false`. Registration checks current state immediately, including work that already finished.
- **Exit and native resumption**: After registering `wait_for`, `finish` any active execution scopes and exit the Agent process. Ready wake events stay queued while the original process is still running; once exited, the platform resumes that exact native CLI session on the server (macOS/Linux; it cannot inject into an arbitrary live chat UI) with the trigger evidence and fresh work context. On wake-up, read the current Timeline and Run before acting, then call `manage_wait(action="acknowledge")`. Use `manage_wait(action="cancel")` to remove a wait without cancelling the underlying Run or monitor (register a fresh `key` if you need to wait again later).
- **Unavailable sessions**: Missing, failed, or unknown-state sessions surface explicitly. `work_session(action="resume")` requires confirming that the prior process exited, and the platform never silently substitutes a blank session when a native session is unavailable (though another Agent can continue the work from its Timeline).
- **Web UI planning controls**:
  - **发送指令** (Planning page): Records the new instruction on the Timeline and resumes the original Agent after its process exits—even for plans that are waiting, completed, or stopped. The resumed Agent checks registered waits and cancels any superseded by the new instruction.
  - **停止计划** (Local page): Cancels the plan's pending and ready waits once the Agent exits, while existing Runs and external jobs continue under their own lifecycles.

## Monitor scripts and instances

Loops may keep their existing `command` / `observe` / `event` implementations internally—registering standalone platform monitors is optional, so never force migration.

- **Register a reusable definition (`manage_monitor(action="register")`)**: Saves a script definition (`command` argv plus optional `cwd`, `timeout`, `description`, `parameter_schema`) without starting an instance. Use `revision=0` to create and pass the current `revision` on edits.
- **Start a polling instance (`manage_monitor(action="start")`)**: Takes either a registered `script_id` or an inline script, `parameters`, a positive `interval` (seconds), and a stable `request_id`. Pass `run_id` to tie the instance to one Run/experiment, or omit `run_id` to create a standing monitor. Each instance snapshots its script at startup and owns its own samples. Set `show_on_dashboard=true` when the user should see it on the web dashboard (defaults to Agent-only visibility; toggle anytime via `manage_monitor(action="set_visibility")` without affecting sampling or active waits).
- **Check script protocol**: Each poll passes JSON `{"monitor_id", "run_id", "parameters"}` on `stdin` and expects one JSON object on `stdout` with arbitrary domain metrics (such as `available_gpu`, `progress`, or `smu`; the platform imposes no fixed units). Returning `"done": true` ends that monitor instance cleanly. Thin wrappers can adapt existing scripts, while Loop-owned `observe` scripts keep their Task lifecycle envelope unchanged.
- **Querying monitors and watched experiment directories (`read_monitor`)**:
  - `view="latest"` or `view="history"`: Timestamped samples and check errors.
  - `view="list"`: Active monitor instances.
  - `view="scripts"`: Registered reusable script definitions.
  - `view="companions"`: Queries read-only watched external experiment directories (with optional `companion_id`, `query`, `status` in `"latest" | "completed" | "running" | "attention" | "failed" | "stalled" | "incomplete" | "waiting_primary" | "prepared" | "configured" | "pending"`, `refresh=true`, and `include_evidence=true` for sanitized file-content and recipe digests) to answer health/progress questions, fetch newly completed deliverable paths, or summarize deduplicated data volumes across matched tasks.
  - Use `manage_monitor(action="watch_dir" | "sync_dir" | "analyze_dir" | "unwatch_dir")` (polling `interval` 5–3600 seconds) to attach, refresh, or save read-only semantic causal analyses on external NAS or local experiment directories without mutating files or auto-invoking external model CLIs.
- **Freshness, stopping, and service restarts**:
  - Waiting on a monitor sample enforces freshness (default `max_age` = two intervals plus check timeout); check errors never silently reuse an older successful sample.
  - `manage_monitor(action="stop")` halts future polls for that instance alone without stopping the observed experiment or other monitor instances (an in-flight poll may finish). `manage_monitor(action="restart")` rejects active or unconfirmed check processes.
  - Standing monitors persist their enabled state across service restarts, while checks interrupted mid-flight retain unknown process state until confirmed stopped rather than replaying blindly. Non-receiver schedules started on a team server (`--space team`) likewise persist their enabled state and auto-resume across team service restarts, whereas personal/local schedules (`--space local` and standalone `client local`) retain explicit-start behavior.

## Monitoring overview

The read-only monitoring endpoints (`POST /api/monitoring/dashboard` and `GET /api/monitoring`) return paged compact Run states, saved result curves, monitor samples, external execution readings, pending waits, and registered script definitions (reading the overview never starts a script):

- **Web UI vs. Agent tools**: The web dashboard passes `dashboard_only=true` to render Run states, result curves, explicitly visible monitor instances, and the script definitions used by those instances (per-Task execution readings live on each Run's detail page). Agents inspect monitors and waits via `read_monitor` (`view="list" | "scripts" | "latest" | "history"`) and `manage_wait(action="read")`.
- **Metric formatting and dynamic groups**:
  - Script definitions may optionally declare `metrics=[{key, label, unit}]` (dot-notation `key` paths address nested fields; units are never inferred) and an optional `display` mode: `"stat"` (current values), `"table"` (exact comparisons), `"bars"` (relative magnitudes), `"trend"` (time series), or omitted (automatic layout). Labels like `"Queue A · Free"` and `"Queue B · Free"` share a measure column automatically.
  - When the set of measured keys changes dynamically, omit fixed `metrics` on the definition and return `metric_groups: [{"label": ..., "metrics": [{"key", "label", "unit"}]}]` alongside sample values (grouped by `label` in table and stat views). Keep metric keys stable across samples to preserve trend lines; browser viewers can override the display layout locally.
  - `read_monitor(view="history")` returns up to 240 recent checks; pass `metric` to fetch `{timestamp, value}` points for a single series (missing or failed checks appear as gaps). Native Loop external observers keep their standard Task contract and link directly to their Run rather than duplicating its execution interface.
- **Searching and grouping Timelines (`list_timelines`)**: Returns `groups` (Loop IDs, display names, and counts derived from each Timeline's latest retained Run without permanently binding or mutating the Timeline) plus a page of `timelines` (`limit` defaults to `20`, maximum `100`; paginate via `next_offset` with identical filters). Filter by `loop_id` (spanning versions) or `unbound=true` (temporary Timelines with no retained Run), or pass `view="search"` (or `status`) with optional `query`, `tag`, `loop_id`, and `status` to search across Timelines with compact latest metrics.

### Continuation and precise observations

- `pause` / `resume` preserves the exact same Run and progress (`pause` halts new business Task dispatch without freezing already-running external jobs). Starting a *new* Run to continue a Timeline uses the normal scheduler and report routing, receiving outcomes from pre-existing executions via continuation receipts.
- **Continuing with the same vs. a different Loop**:
  - **Same Loop**: Preserves saved work, runtime settings, inputs, and recorded hook firings (explicit `start_run` overrides still apply; `state.types` display metadata never influences continuation routing).
  - **Different Loop**: Does not re-initialize the Timeline. Pre-existing Tasks keep their complete original execution contracts, resources, and declared routes—new Loop rules are never grafted onto old Task inputs. The current Agent reads all prior Timeline contributions, arranges new work using the active Loop's nodes, and may explicitly replace pending planning Tasks via standard task edits while keeping in-flight experiments and established dependencies intact. Eligible Tasks advance along their retained dependencies and event routes while in-flight observation continues—without automatic Task cancellation, implicit state-schema conversion, or permanent Loop lock-in over business state.

## Download and import progress

Export a `.timeline.json` archive (up to `20 MiB`) from the Timeline web page, via `manage_timeline(action="export", timeline_id=...)` (returns `filename` and `document`), or from the CLI: `manage_timeline --arguments '{"action":"export","timeline_id":"..."}' --output progress.timeline.json`.

To import onto another platform instance, select the receiving space and call `manage_timeline` with `{"action": "import", "document": <file contents>, "request_id": <stable ID>}` (or upload with preview in the Timeline library UI), then use the newly returned `timeline_id` and origin `work_id`:

- Reuse `request_id` on retries; pass a new `request_id` only when intentionally creating a separate duplicate copy. Importing always creates independent new work—it never merges into an existing Timeline or auto-starts a Run or Task.
- **Included vs. omitted data**:
  - **Included**: `objective`, `constraints`, all progress entries, full business-state revision history, and immutable committed results (readable immediately via `read_timeline` and `read_timeline_data` for `collection="state"` or `collection="results"` without needing the original Run or Loop).
  - **Omitted**: Platform session tokens, Agent configurations, executable implementations/observers, Run Task graphs, raw Task input parameters, standalone monitors, and temporary `wait_for` registrations. External artifacts, scripts, and logs remain references and are never automatically read or uploaded. (For live Task execution state on an active Run, use `read_run(view="snapshot")` and `read_task`.)
- **Continuing imported work**: Inspect `read_timeline(timeline_id=...)` and `read_timeline_data` (`state` and `results`) before calling `start_run(timeline_id=...)` with a locally installed Loop. Pass saved results as inputs to the new method and rely on capabilities available on the receiving host. Any external experiment reference needed for downstream continuation must be explicitly recorded in committed results/state or progress entries by the Loop (export never scrapes old execution logs to guess it). Conversely, a missing local file path on the receiving host is not proof that the prior experiment failed—retain verified results and obtain only the materials actually needed for the next step.
- **Run deletion and pending waits**: Deleting an ended Run keeps its Timeline and committed results intact. Pending `wait_for` conditions watching a `run` source continue tracking the Timeline's active Run—or, while no active Run exists, evaluate against the last observed terminal status and committed result revisions required by the condition (check `"completed"` explicitly when successful completion is required). A `task` source stays tied to that specific Task and its exact outputs, while live sources such as available GPUs evaluate at poll time.
