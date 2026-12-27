# Persistent work, session continuation and monitoring

A **Timeline** persists independently of individual Runs. It captures user intent across two semantic fields—`objective` (what is to be accomplished, including success criteria) and `constraints` (method, time, resource, and authorization boundaries)—alongside chronological progress entries, decisions, and evidence references. Keep effective requirements distilled in `objective` and `constraints` rather than archiving raw user chat messages, and never expand authorization beyond what the user granted.

## Begin or resume work

**Choosing when to reuse vs. create a Timeline** (domain-neutral boundary):
- **Reuse the same Timeline (`start_run(timeline_id=...)`)**: When running the next bounded cycle or serial continuation of the same objective, constraints, and comparability baseline (e.g., recurring periodic runs, resuming after interruption, or upgrading to a new Loop version on the same ongoing track). Prefer one bounded Run per cycle rather than one unbounded Run running indefinitely.
- **Create a new Timeline (sharing a `tag`)**: When forking a parallel or competing approach that should stay isolated from existing state and be compared side-by-side via `compare_timelines`.
- **Start a fresh Timeline (closing/archiving the old one)**: When the core objective, constraints, or evaluation baseline changes in a way that makes prior state or metrics incomparable (reference the predecessor Timeline ID in the new `objective` for lineage).

When working with an existing resource, read its Run, Timeline, or Loop by its known ID first; the client resolves its originating platform automatically and returns `work_id`. Pass `--work WORK_ID` when registering a new session or creating linked work so a changed default space never splits one workflow across servers. For brand-new standalone work, your first discovery or creation call uses the default space and returns its `work_id`. Managed platform wake-ups already carry this binding automatically—no server-address copying is needed.

1. **Check prior explorations**: Before starting new work on a recurring topic or benchmark, call `list_timelines` (with `view="search"`, `tag`, `loop_id`, `status`, or `query`) or `compare_timelines` to review historical scores, decisions, and approaches that already succeeded or failed.
2. **Start or attach a Run (`start_run`)**: Call `start_run` with a stable `request_id`, Loop `key`, and `title`. Supply `objective`, `constraints`, and optional `tags` (topic/benchmark labels for future search and comparison; update tags anytime via `manage_timeline(action="set_tags")`), or pass an existing `timeline_id` to continue prior work (including seamlessly migrating an external-push Timeline onto a native Loop). Optional `start_run` fields for team execution and per-Run routing:
   - `external_ref`: Optional external issue/PR URL or `{url, label}` attached to the Timeline.
   - `subscription`: Optional notification outlet subscription (`{route, preset: "core"|"stop_loss", highlight: bool}`).
   - `config`: Single-Run configuration override (`inputs`, `bindings`, `implementations`, `flow_agent`, `agent_models`, `skill_addendum`), applied only to this Run's snapshot via `configuration.apply` without modifying the installed package's shared `loop-configs/<key>.json` (explicit top-level `bindings` take precedence if both are passed).
   - `agent_executor`: Executor ID for agent dispatch (populated automatically from your personal `spaces --agent-executor` setting when omitted; pass `""` or `null` to skip your saved default for one Run). Assigns `executor` *only* to `kind="agent"` candidates and `flow_agent` entries lacking an explicit `executor` (explicit `config` settings take precedence, and `command` / `external` scripts are never redirected to a personal laptop), and propagates automatically to child Loop Runs created by `kind="loop"` nodes. (Package `smoke` checks against a platform database also verify that `kind="loop"` candidate `loop.key` targets are installed.)
   - **Handling manual entries**: The receipt returns the Run and Timeline IDs. If a declared entry requires the starting Agent to supply its output, the receipt also provides `entry_task_id` and a temporary token—report that entry result and call `finish`.
3. **Arrange initial tasks (for seedless Loops)**: The engine dispatches configured entries and arranged tasks automatically. When a Loop starts without initial seed tasks, read the Timeline and handbook, arrange the opening tasks via `control_run(action="submit_request", operation="edit_tasks")` or `acquire_run` (for a temporary editing scope), and call `finish` when done.
4. **Inspect, pause/resume, or continue**: Read existing Runs directly. `pause` and `resume` operate on the same Run, whereas starting a new Run on an existing `timeline_id` continues prior progress and observes still-running tasks under their original identities.

Reading and updating Timelines:

- `read_timeline(run_id=...)` returns compact business state, the saved result index, and the latest 50 progress entries across all contributors. When `entries_complete=false`, page through earlier entries on demand via `read_timeline(timeline_id=...)`—starting a new method never requires reading full execution logs, and current Task arrangements live in `read_run(view="snapshot")`.
- Record distilled progress milestones and decisions rather than raw chat transcripts.
- `manage_timeline(action="update")` requires the current Timeline `revision` and returns an instruction to inspect the entire Timeline—especially ongoing tasks—and report the impact to the user. Always perform that inspection, and let the user decide any task changes: never automatically pause, cancel, invalidate, or rearrange running work simply because the objective changed.
- `manage_timeline(action="subscribe")` configures a Timeline's notification outlet (`route`, `preset`, `highlight`) and optional `heartbeat_ttl_seconds`.
- `manage_timeline(action="external_control")` closes, snoozes, pauses, wakes, or adjusts `heartbeat_ttl_seconds` on an external-push Timeline (`operation="close"|"snooze"|"dormant"|"wake"|"pause"|"set_heartbeat_ttl"`).

## Loop-defined business state

Loops define and interpret their own structured business state:

- Optional `state.types` metadata supplies `summary` field names for UI/compact display. Schemas or update modes described in a Loop handbook act as domain conventions, not platform-enforced permission gates, and updating or switching a Loop never re-validates or migrates already-saved state values.
- **Reading state**: `read_timeline` (by `run_id` or `timeline_id`) includes compact `business_state` summaries (declaring coverage and preserving exact record IDs) alongside active execution references. Use `read_timeline_data(collection="state", timeline_id=..., type?, id?, revision?, offset?, limit?)` and `next_offset` to page through full current or historical records. State submissions are non-destructive: omitting an existing direction, question, or record from a batch never deletes it.
- **Atomic commits (`envelope.state` and `envelope.operations`)**:
  - A `report_task(event="completed")` payload can bundle `envelope.state` updates (`{type, id, value, refs?}`), `envelope.outputs`, and `envelope.operations` (`[{tool, arguments}]` for `build_plan`, `add_task`, and `change_task`). State, outputs, and task arrangements commit together in one database transaction (no external commands run inside this transaction), with a stable `report_id` protecting against lost network replies.
  - Whenever a record's `value` or `refs` change, the platform saves a new revision while retaining prior revisions (unchanged values and `refs` reuse the existing revision). Each entry in `refs` pins either `{type, id, revision}` (business state evidence) or `{record, revision}` (execution output evidence) in the same Timeline.
  - **Cross-Run experiment keys**: `build_plan.work_key` binds a logical business operation across Runs—reusing `work_key` with identical arguments returns the original arrangement, whereas altered contents conflict (use a new `work_key` for a deliberate new experiment). `add_task.after_work=[{key, step}]` wires dependencies directly onto steps of those arrangements, including retained experiments from prior Runs.

## External Workflow Push (`report_external`) & Searching Timelines

External scripts, pipelines, or Agents running outside the platform state machine report structured rounds, metrics, configs, artifacts, and errors directly onto first-class Timelines via `report_external` (or `POST /api/external/report` / `scripts/wrap_external.py`)—see [external-push.md](external-push.md) for full protocol, heartbeat watchdog, `manage_timeline(action="external_control")`, and Agent Migration Handoff details.

- **Searching and grouping Timelines (`list_timelines`)**: Returns `groups` (Loop IDs, display names, and counts derived from each Timeline's latest retained Run without permanently binding or mutating the Timeline) plus a page of `timelines` (`limit` defaults to `20`, maximum `100`; paginate via `next_offset` with identical filters). Filter by `loop_id` (spanning versions) or `unbound=true` (external-push or temporary Timelines with no retained Run), or pass `view="search"` (or `status`) with optional `query`, `tag`, `loop_id`, and `status` to search across native and external Timelines with compact latest metrics.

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
  - **Omitted**: Platform session tokens, Agent configurations, executable implementations/observers, Run Task graphs, and raw Task input parameters. External artifacts, scripts, and logs remain references and are never automatically read or uploaded. (For live Task execution state on an active Run, use `read_run(view="snapshot")` and `read_task`.)
- **Continuing imported work**: Inspect `read_timeline(timeline_id=...)` and `read_timeline_data` (`state` and `results`) before calling `start_run(timeline_id=...)` with a locally installed Loop. Pass saved results as inputs to the new method and rely on capabilities available on the receiving host. Any external experiment reference needed for downstream continuation must be explicitly recorded in committed results/state or progress entries by the Loop (export never scrapes old execution logs to guess it). Conversely, a missing local file path on the receiving host is not proof that the prior experiment failed—retain verified results and obtain only the materials actually needed for the next step.
- **Run deletion**: Deleting an ended Run keeps its Timeline, committed results, and business-state history intact so later Runs or Agents can continue seamlessly.
