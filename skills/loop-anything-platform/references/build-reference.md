# Authoring tools and integration contracts

Start with capability mapping in [build.md](build.md). This reference details authoring fields and runtime integration contracts—consult only the section relevant to your current step, and treat the running service's live `list` tool schemas as authoritative.

Jump to [editing](#basic-editing), [Skill files](#author-skill-files-and-references), [conditional steps](#optional-steps-arrange-only-when-conditions-hold), [runtime wrappers](#simple-entry-points-for-runtime-agents), [result display](#generic-result-display), [existing designs](#modify-an-existing-design), [parallel scopes](#parallel-branches-and-global-decisions), [lifecycles/retries](#execution-lifecycle-and-attached-monitoring), [wait nodes](#platform-wait-nodes), and [runtime verification](#runtime-verification).

## Basic editing

- **Start or reuse a Loop:** Use `list_loops` to find existing Loops and drafts, and `read_loop` to inspect definitions. `edit_loop(action="create")` initializes a new draft with a handbook and optional entry. `edit_loop(action="copy")` copies an installed version into a draft—pass `new_version: true` for ordinary revisions so the draft keeps the same `loop_id` and publishes as the next version automatically without disturbing active Runs (omit `new_version` only when forking a separate Loop).
- **Business handbook:** `edit_loop(action="set_loop")` sets the Loop's business handbook, purpose, default startup inputs, and explicit runtime limits. Keep domain guidance in the Loop handbook rather than in platform Skills.
- **Nodes:** `edit_loop(action="put_node")` defines a node's responsibilities, input/output ports, summary metadata, and optional author Skills:
  - **Skills:** `skills: [{"name": "Method", "content": "Author-provided method"}]` (or `path` bindings) delivers guidance at dispatch and exposes it via `read_task`.
  - **Ports and assertions:** Declare ports with `name` + `type` (or `schema` for nested payloads); output record types are generated automatically. Use mechanical assertions (such as `eq` checks over output values) to enforce completion constraints—assertions validate reported outputs rather than auto-populating results. Changing entry-node ports updates initial record locations automatically.
  - **Node description (`description`):** Write a concise overview in `nodes.<id>.description` via `edit_loop(action="put_node", description=...)` explaining what work the node owns, what it delivers, and how it helps the workflow. Both Loop and Run readers display this summary above implementation details, so keep CLI commands, field names, and detailed procedures inside instructions and Skills. Descriptions remain optional for older packages, and an empty string clears the introduction.
  - **Card summary metrics (`readout`):** Decide which reported facts tell a reader at a glance what an execution attempt achieved, and declare `edit_loop(action="put_node").readout` (or `nodes.<id>.readout`) as an ordered list—for example: `[{"path":"progress.progress","label":"已核对"},{"path":"progress.metrics.errors","label":"发现差异","unit":"项"},{"path":"outputs.review.conclusion","label":"核对结论"}]`. Progress reports supply `detail.phase`, `detail.progress`, or `detail.metrics`; `completed` reports supply `envelope.outputs`. Choose a few high-signal scalar values or explicit conclusions with short human-readable labels and optional `unit`s (unavailable values stay omitted). Keep file paths in artifact outputs, routing logic in the Loop definition, and cross-node or cross-round summaries in the existing Run observation view.
- **Reusable plans (`put_step` / `connect_steps`):** `edit_loop(action="put_step")` adds a node step to a named plan. `implementation` can pin a specific candidate, though selection is normally left to Run/Task bindings. `plan_parameters` declares the plan's runtime input schema, and `each` points to a list path for batch fan-out. `edit_loop(action="connect_steps")` wires an upstream step output to a downstream input (`collect: true` gathers outputs across an `each` batch).
- **Initial and literal step inputs:** Configure explicit sources on `edit_loop(action="put_step").inputs`, such as `{"record": "initial.result"}` (always check `read_loop` for actual entry-output record IDs rather than guessing). Use `literal` for constant values and `{"literal": {"$": "values.parameter"}}` for substitutions (inside `each`, `item` refers to the current list element).
- **Implementation candidates:** `edit_loop(action="set_implementation")` takes `node_id`, `implementation_id`, and configuration for `agent`, `command`, `external`, `event`, `timer`, `approval`, or `loop` (see [loop-calls.md](loop-calls.md)). You can register multiple candidate IDs per node:
  - `default: true` marks the Loop default, `default: false` clears that candidate's default status, and omitting `default` preserves current selection (existing candidates can toggle selection by passing only `implementation_id` and `default`).
  - Supply real command `argv` arrays (`external` candidates also require `observe`). Pass `unbind: true` to delete a candidate—never bind a fake simulation script as a placeholder. Attach packaged scripts and docs with `edit_loop(action="put_asset")`.
- **Optional fallback agent:** Confirm whether the user wants agent-driven failure recovery. If so, create a non-entry node with `inputs: []`, recovery instructions, and an author Skill, bind an `agent` candidate to it, and set `edit_loop(action="set_loop").fallback_node` to that node's ID (an empty string `""` disables fallback). The fallback agent inspects failures via Run tools and reports via standard node reporting—the platform never implicitly reuses another node's agent.
- **Notifications:** Attach `notify` arrays to lifecycle transitions or call `notify` from scripts/agents using default routing; recipients bind concrete delivery channels in platform/Run settings. See [notifications](notifications.md).
- **Completion:** Declare a mechanical `completion_rule` whenever Run completion is decidable from state/counts. When a role judges whether to close the Run, bind the evidence checks and completion settings update to that role—do not add custom terminal flags to nodes.
- **Agent commands:** Set `kind: "agent"` with a user CLI command array such as `["codex", "exec", "-"]`, configuring `cwd` and `timeout` explicitly as needed (an omitted agent timeout is unlimited; `command` scripts default to 60 seconds). The platform pipes the prompt to `stdin` and executes `argv` unchanged—preserving user model, tool, and permission flags without custom launchers or tool registrations.
- **Recipient configuration:** Exported packages include `config.example.json` (customize it with `edit_loop(action="put_asset")` to document local overrides). Recipients adapt paths, agents, and endpoints via `loop_config(action="read_config"|"set_config")`, which new Runs snapshot at creation; see [configuration](loop-config.md).
- **Verify and deliver:** `check_loop(mode="validate")` validates structure and separately lists nodes missing implementations. Keep saving fixes to the same draft. Publish when the user wants a locally runnable version: `manage_loop(action="publish", auto_version=true)` manages version numbers (reusing identical content snapshots) and returns the current `draft_id` and `revision`. `manage_loop(action="export")` bundles all assets (`--output FILE.loop.zip` on the CLI saves the archive).

**First Task startup (`entry` and `seed`):**
- For a fixed first Task, declare an `entry` node and its `seed`.
- For a top-level Run without a `seed`, the starting Agent reads the handbook and Timeline, then calls `control_run(action="submit_request", operation="edit_tasks")` to schedule the initial business tasks (an unattended Agent entry requires a configured executor).
- For a called child Loop without its own entry/seed, declare the initial Task in the parent candidate's `loop.seed` at build time (see [Loop calls](loop-calls.md) for input/output mappings).

**Timeline progress reporting:**
Each Loop is responsible for reporting meaningful task progress to the Timeline—explaining what has been established, what remains unfinished, and the key business parameters, results, or record references needed so a related Loop's Agent (or human reader) can understand progress without private session context. You do not need to dump every raw input or internal trace, and the platform will not guess which inputs matter or patch sparse reports; treat missing progress context as a Skill/reporting authoring issue rather than adding a rigid global business schema or platform gate.

**Concurrency and draft revisions:**
Pass `draft_id` and the latest returned `revision` on every edit. If a revision conflict occurs, reread and reconcile rather than overwriting. Tools return validation status on every edit: incomplete drafts (`validation.valid: false`) can be saved freely, while structural errors must be resolved before publishing.

## Author Skill files and references

Keep an author's relative `SKILL.md`, `references/`, and `scripts/` directory layout intact, attaching files via `edit_loop(action="put_asset")` or directory-asset packaging:

- **Loop Skill (handbook):** `edit_loop(action="set_loop").handbook_path` binds a package entry such as `"skills/research/SKILL.md"` (an inline handbook introduction can coexist; passing `""` clears the file binding). Note that `handbook_path` is a tool parameter stored in `loop.json` as `"handbook": {"path": "skills/research/SKILL.md"}` (optionally alongside `"instructions"`), **not** a top-level `handbook_path` key in `loop.json`.
- **Node Skill:** `edit_loop(action="put_node").skills` accepts `[{"name": "Review method", "path": "skills/review/SKILL.md"}]` (stored at `loop_definition.nodes.<id>.skills[].path`); inline `content` entries remain supported.
- **Asset validation:** `check_loop(mode="validate")` verifies that bound Skill entry files exist in package assets before publication—always verify bindings resolve to registered package assets (valid JSON syntax or host file existence alone is not enough). Because Markdown links are not automatically scanned or rewritten, make sure to attach all referenced docs and scripts as assets.
- **Runtime `resolved_path`:** Reading an installed Loop via `read_loop` returns `resolved_path` for Loop and node Skills; at runtime, `read_run(view="snapshot")` returns the handbook path and `read_task` returns node Skill paths. Agents read those files directly and resolve sibling `references/` or `scripts/` relative to the Skill file's directory. Never write `resolved_path` back into a Loop definition—`path` is the portable package binding, whereas `resolved_path` is a read-only local path.

## Event-triggered task generation

Define a reusable plan first, then bind `routes` on the source node with `edit_loop(action="put_node")` (omitting `routes` preserves existing routes, passing an array replaces them, and `[]` clears them). For example, to map `research` output requests into a batch of `experiment` tasks followed by `review` aggregation (`research` declares `requests` as an array output port):

```json
{
  "action":"put_node",
  "draft_id":"ACTUAL_DRAFT_ID", "revision":12, "node_id":"research",
  "routes":[{
    "id":"run_experiments", "event":"completed", "plan":"round",
    "values":{"experiments":{"$":"outputs.requests"}}
  }]
}
```

With the corresponding `round` plan:

```json
{
  "parameters":{"type":"object","properties":{"experiments":{"type":"array","items":{"type":"object"}}},"required":["experiments"]},
  "steps":{
    "experiment":{"node":"experiment","each":"experiments","inputs":{},"parameters":{"$":"item"}},
    "review":{"node":"review","after":["experiment"],"inputs":{"results":{"from":"experiment","port":"result","collect":true}}}
  }
}
```

At runtime, `research` simply calls `report_task(event="completed", envelope.outputs={requests: [...]})`. The plan template binds Task parameters, generates Task IDs, wires dependencies, and sets up output collection automatically—never handcraft IDs, dependency arrays, or aggregation lists in a post-report script. Entry initialization nodes can use routes too, committing Run `settings` and business `outputs` in one report.

| Route field | Meaning |
| --- | --- |
| `id`, `event`, `plan`, `values` | Required: unique rule ID within the node, lifecycle-report event, target plan name, and mapped plan parameter object |
| `each` | Optional report-context array path (e.g., `outputs.groups`); generates one plan batch per item (zero batches for an empty array) |
| `when` | Optional deterministic boolean evaluated per item before parameter mapping; `false` omits the item, while missing fields or non-booleans raise an error |
| `steps` | Optional `build_plan`-style per-step `inputs`, `parameters`, `implementation`, or `skip` overrides |
| `round` | Optional display label supporting string interpolation such as `"{item.name}"` |

**Context, expressions, and evaluation order:**
- **Substitutions:** `{"$": "outputs.requests"}` preserves exact JSON types, while strings can interpolate placeholders like `"{parameters.name}"`.
- **Available report context:** `inputs`, `outputs` (committed business outputs on `completed`), `parameters`, `settings` (including settings updated in this report), `detail`, `attempt`, `task_revision`, `task.id`, `task.node`, `task.outputs` (output record destinations), and `transition.from` / `event` / `to`. `each` binds `item` and `index` (otherwise `null` and `0`). Operation tokens and internal Run structures are not exposed.
- **Condition & step-override ordering:**
  - `route.when` (e.g., `{"path": "outputs.decision.again"}`, or `each: "outputs.groups"` paired with `when: {"path": "item.enabled"}`) evaluates **before** `values` mapping, so omitted items do not need downstream fields populated.
  - Plan `step.when` reads mapped batch `values` and evaluates **before** `step.each`.
  - Route `steps` overrides expand once in the report context and pass resulting business data through verbatim without re-interpreting embedded `{...}` or `$` strings inside user payloads (whereas direct `build_plan` step overrides evaluate against `values` / `item` / `index`). Overrides can pick declared candidates, override parameters, or skip steps, provided downstream consumers of skipped steps have valid alternative inputs or are also skipped.

**Lifecycle triggers, transactions, and receipts:**
- **Supported events:** Any event accepted by the candidate's current execution lifecycle can trigger routes across agents, commands, external jobs, timers, and event nodes. For custom events, declare the lifecycle transition first and report payload fields via `report_task.detail`. Routes do not subscribe directly to raw system events—receive external events via an `event` wait Task whose `completed` report triggers the route.
- **Atomic validation & commit:** Every report transaction validates all matching routes, expanded batches, and `envelope.tasks`—checking parameter schemas, candidate bindings, task budgets, output destinations, and dependency DAGs—before committing state, outputs, and generated Tasks together. Generated Tasks become descendants of the reporting Task. Routes are declarative Loop definitions (independent of script `plan_nodes` permissions). Cyclic route definitions across rounds are allowed; concrete Task dependency cycles are rejected.
- **Failure & deduplication:** Validation failures leave zero partial generated Tasks. Direct tool callers can fix and re-report; scripts/timers follow standard error reporting; external event deliveries record rejection; and a broken route on a platform-generated error raises an explicit fault rather than looping recursively. Retrying the exact same `(execution, report_id, content)` returns the original receipt (`conflicting` payloads error out, and stale observer reports never trigger routes).
- **Route receipts:** Each evaluated route returns its `id`, `status`, generated `batches`, and omitted item indices. Routes producing at least one batch report `status: "fired"` (with a `route_fired` history entry); routes producing no batches report `status: "skipped"` (with `route_skipped`, creating zero Agent tasks for skipped decision routes). Partially matched `each` batches record their omitted item indices.

## Optional steps: arrange only when conditions hold

- **Parameter binding and call-time merging:** `edit_loop(action="put_step").parameters` can map a full Task parameter object via `{"$": "values.options"}` (or `{"$": "item"}` during `each` expansion, where `each` names a `values`-relative list path like `"experiments"` and `$` paths read `values`, `item`, or `index`). At call time, `steps.<step>.parameters` can override specific keys: both expressions must resolve to JSON objects, and top-level keys merge with call-time overrides winning and nested objects replaced whole—no field-copying helper needed.
- **Step conditions (`step.when`):** `edit_loop(action="put_step").when` evaluates a deterministic boolean expression over batch `values` only (for example, `{"path": "values.action.stages.prediction.enabled"}`):
  - Evaluates **once** per `build_plan` batch for the whole step **before** `each` (never against runtime outputs or per-item elements).
  - `true` creates the Tasks; `false` creates neither Tasks nor output placeholders.
  - Missing fields, invalid expressions, or non-booleans raise an error rather than defaulting to `false`.
  - Passing `steps.<step>.skip: true` takes precedence for that invocation.
  - Omitting `when` on `put_step` preserves the existing condition; `when: {}` clears it via tool edit (or delete the `when` key when editing `loop.json` directly).
- **Downstream handling of omitted steps:** Consumers reading `inputs` from an omitted step are rejected unless supplied with a valid reused input or also omitted; order-only `after` dependencies follow standard omission behavior without placeholders. Previews and receipts explain every omission. Note that a business output field named `status` never alters Task execution state.

## Simple entry points for runtime agents

Prefer declarative `routes` for result-triggered task batches. Introduce packaged wrapper scripts only for genuinely repeated business adaptations or multi-step compositions—attach scripts and instructions via `edit_loop(action="put_asset")` and bind `skills[].path` without registering custom tools. Document CLI usage, parameters, receipts, and error recovery in the Skill while keeping business rules author-owned.

**Wake-up context and endpoints:**
Wrappers call the standard HTTP endpoints or bundled `call.py`, reading addresses, `run_id`, `task_id`, and `token` from their wake-up context (never hardcode local machine paths or maintain a shadow copy of the Timeline):
- Background nodes authenticate against `platform_url` using `run_id` + `token`.
- Scoped sessions receive an identity-bound `tool_url`—follow [scoped entry](scoped-entry.md) and omit `run_id`/`token` from tool arguments.
- Resolve conditional references and sibling scripts relative to the bound Skill file's directory.

**Transactions and crash recovery:**
Always check receipts and return actual submission outcomes. Use `edit_tasks` preview and atomic commit for grouped task edits. Keep transaction boundaries straight: `report_task` and standalone `edit_tasks` calls are **separate transactions**. If `report_task(event="completed")` commits and a subsequent `edit_tasks(action="build_plan")` fails, do **not** rerun execution or completion from scratch—use stable arrangement keys (`batch_key` / `ref`), retain committed receipts, reread Tasks/plans, and resume only uncommitted steps (a few known successors can ride inside `report_task`'s completion `envelope.tasks`, while batched successors belong in atomic `routes`). Execution identity, scope, required output validation, and `finish` scope release remain strictly enforced.

**Custom agent prompt templates:**
`agent` candidates accept an optional `prompt` template alongside `command` (editable independently via `edit_loop(action="set_implementation")`):

```text
Read the author instructions in this context's skills and use their packaged scripts to perform the work.
{{context}}
```

- Only `{{context}}` expands to JSON; all surrounding text passes through unchanged with zero hidden instructions appended.
- Omitting `prompt` uses the platform's default dispatch prompt (which delivers bound entry texts, upstream evidence, and tool signatures); passing `prompt: ""` sends an empty prompt (`clear: ["prompt"]` restores the platform default).
- Background `{{context}}` includes `run_id`, `execution_id`, `task_id`, `token`, `scope_task`, `platform_url`, `platform_client`, `loop_key`, `handbook`, `node_id`, `instructions`, and `skills` (see [scoped entry](scoped-entry.md) for additional scoped fields).

**Role context at dispatch:**
- An executing business node receives the Timeline objective and constraints, shared handbook rules, its own node instructions/Skills, resolved inputs, and output contract (call `read_task` for missing or updated task details; construction guidance and capabilities live in `read_capabilities`).
- A routing Agent decision additionally receives `flow_trigger` and the policy bound to its route (including the Run closure procedure if that route owns ending the Run).

## Generic result display

The web UI automatically renders structured outputs as formatted text, fields, and tables—do not build custom result viewers. Use JSON Schema `title` and `description` to label fields (raw property names are not interpreted semantically). Supply runtime `round` labels only when grouping iterative work into rounds makes sense.

- **Task-card summaries (`readout`):** Highlights selected scalar inputs, progress metrics, and outputs directly on the task card alongside status and progress—for example, `{"path": "inputs.action.hypothesis", "label": "待验证假设"}`. Only declared scalar fields are sent; missing values are omitted.
- **Selected-node detail panels (`details`):** Optionally declare `edit_loop(action="put_node").details` (or `nodes.<id>.details`) as an ordered list of panels:
  - Each panel has `title`, `fields`, and optional `when`, `note`, and `observation`.
  - Each field declares `label` and `sources` (e.g., `[{"path": "outputs.review.score"}]`), plus optional `unit`, `labels` (named-value map), or `format` (`"text"`, `"folded"`, `"duration"` in seconds, or `"percent"` as a fraction).
  - Scalar fields take the first available source; text fields combine distinct strings and support `*` list traversal (such as `outputs.review.findings.*.summary`).
- **Panel conditions and timing:** Panel/field `when` expressions and computed details use deterministic paths rooted at `outputs`, `inputs`, `parameters`, `status`, or `timing`:
  - `timing.elapsed_seconds` measures attempt start to finish.
  - Adding `observation: {"key": "phase", "value": "processing"}` on a panel exposes `timing.observed_seconds`, measured from the first accepted report matching `detail.phase == "processing"` to completion (or to the latest matching report while still running).
  - The first matching panel with at least one populated field is displayed, omitting missing fields. For retained tasks from an older Loop version that lacked display metadata, publishing a later version of the same Loop with `details` on that `node_id` enriches display while keeping the task's original execution contract.
- **File and image artifacts:** Declare file outputs with `schema: {"type": "string", "format": "file"}` and return a real path inside the attempt's `cwd` (or inside the installed package directory when `cwd` is unset; paths outside that root or missing files error out). The platform renders image previews and file downloads, never treats plain strings without `"format": "file"` as files, and does not retain history when external files are overwritten in place—use distinct filenames per execution to preserve historical artifacts.

## Modify an existing design

1. **Continue the active draft:** Match `loop_id` across versions and drafts with `list_loops` and continue the existing draft (`revision` and `updated_at` identify active work—a new conversation is never a reason to fork a duplicate Loop).
2. **Read before editing:** Query the specific object you need (unfiltered `read_loop` returns the full definition for initial orientation) and submit edits against the latest returned `revision`.
3. **Check edit diffs:** Inspect receipts via changed field paths and `before` / `after` values (additions omit `before`, deletions omit `after`, and asset receipts report `size`, `executable`, and `content_changed` rather than full file bodies). Note that `validation.valid: false` means "not yet publishable," not a failed save.
4. **Resolve validation issues:** Fix paths reported in `validation.issues` and re-run validation (`errors` holds summary text, while `issues` pinpoints the first encountered structural error rather than every error at once). Publish only when needed; existing Runs never auto-migrate.

Use targeted `read_loop` queries with either `draft_id` or an installed `key`:

| Object | Extra arguments |
| --- | --- |
| Node, implementations, output types | `node_id` |
| One candidate including lifecycle | `node_id`, `implementation_id` |
| Plan | `plan` |
| Step | `plan`, `step` |
| Script/Skill asset body | `asset_path` |

Targeted reads return `value`, `references`, and draft identity/`revision` (or installed `key`). `references` lists declarative usages—plan steps using a node, consumed step outputs, bound Skills, and command arguments matching package asset paths—without parsing script source or indirect Markdown links. Text assets return UTF-8; binary assets return `encoding: "base64"`. Installed versions are read-only; always edit through drafts.

**Candidate updates and `set_implementation` rules:**

To update only an existing candidate's command:

```json
{"action":"set_implementation","draft_id":"DRAFT_ID","revision":12,"node_id":"train","implementation_id":"local","command":["python3","scripts/train_v2.py"]}
```

- **Catalog shape:** Stored `implementations` map each node to `{"options": {"CANDIDATE_ID": {"kind": "agent", ...}}, "default": "CANDIDATE_ID"}`. Even a single candidate nests under `options` (a bare `{"kind": ...}` node entry is rejected). `default` is optional; unbound nodes wait for an explicit Run or Task binding.
- **Partial field updates:** `edit_loop(action="set_implementation")` modifies **only** supplied fields (even when `kind` is repeated), preserving omitted `prompt`, `cwd`, `timeout`, `lifecycle`, and `default` status (`default: true` must be passed explicitly to change default selection). Use `clear: ["timeout", "prompt"]` to delete optional fields (never set and clear the same field in one call). Passing `prompt: ""` sends an empty prompt, whereas `clear: ["prompt"]` restores the platform default prompt.
- **Candidate `parameter_schema`:** Optionally constrains Task parameters alongside the node contract (inspect via targeted `read_loop`; omit to preserve; `clear: ["parameter_schema"]` to remove; validation never injects defaults).
- **Effective candidate validation:** Adding, batching, editing, and retrying Tasks validate against the effective candidate (`Task selection → Run binding → Loop default`). Changing Run bindings mid-Run leaves incompatible unstarted Tasks waiting for parameter fixes rather than launching invalid commands, while already-dispatched attempts keep their snapshotted contract. Tasks can also be arranged unbound and validated once selected. Because `fallback_node` dispatches with empty `{}` parameters, its candidate schema cannot require custom fields (read failure context via Timeline tools).
- **Changing `kind`:** Requires supplying a new `lifecycle` (or `clear: ["lifecycle"]` to adopt the new kind's default template) plus explicitly clearing incompatible fields from the previous kind (e.g., `clear: ["prompt"]` when switching from `agent` to `command`), since authoring tools never silently delete author fields.

**Collection replacement, assets, record cleanup, and deletion order:**

- **Collections replace whole:** Omitting a collection preserves it, while supplying it **replaces the entire collection**—node `ports` / `skills`, step `inputs` / `after`, and candidate `lifecycle` all follow this rule (read first; passing one item overwrites rather than appends, though `edit_loop(action="connect_steps")` updates a single step connection in place).
- **Asset CRUD:** Read via `asset_path`, write via `edit_loop(action="put_asset").content` (omitting `executable` preserves file permissions), and delete via `edit_loop(action="put_asset", path="PACKAGE_PATH", remove=true)` (omit `content` and `executable`). Asset deletion does not cascade into nodes or Skills; drafts may temporarily hold broken asset paths, but check both declarative `references` and script usages and fix dangling paths before publishing.
- **Generated record cleanup:** Deleting nodes or output ports automatically removes auto-generated `node.port` record types that lost their final output reference in that edit (shared types, published versions, and active Runs remain untouched). Check `check_loop(mode="validate").unused_records` for other orphaned types and remove them explicitly via `edit_loop(action="set_loop").remove_records` (referenced types cannot be removed).
- **Unwired inputs & safe deletion order:** Unspecified step inputs remain missing rather than empty-filled—inspect step sources and edit receipts to repair deleted upstream ports. `remove_step` requires rewiring or removing downstream consumers first (and removing routes targeting the plan before deleting its final step); `remove_node` requires removing referencing plan steps first.
- **Loops with unbound nodes:** Loops can be built, exported, installed, and instantiated into Runs even with missing candidate implementations—concrete candidate selection is only required when dispatching a Task on that node. Authors supply scripts and host environments (paths and external dependencies are never auto-repaired). See [run.md](run.md) for active Timeline edits vs. Loop definition edits.

## Parallel branches and global decisions

Runtime agents normally arrange work within their own Task branch (`parent_id` tracks ownership, while `inputs` and `after` express data and ordering dependencies). A single node definition can serve multiple parallel Tasks, with shared aggregation scheduled by their common ancestor and subsequent steps reusing existing nodes and plans.

When a dedicated business decision node needs whole-Run scheduling scope, set `global_agent_node` on the Loop and bind an `agent` candidate (entry initialization and `fallback_node` also have global scope). Parallel worker branches should emit separate outputs into an explicit aggregation step rather than coordinating by overwriting one shared global record.

## Execution lifecycle and attached monitoring

Timeline persistence and lifecycle evaluation are cleanly separated: the Timeline stores facts, state, and history; the generic state machine evaluates lifecycle rules; and the platform commits state transitions, outputs, and route-generated Tasks atomically. Authors work exclusively through `edit_loop(action="set_implementation")`, `routes`, and `report_task`—no separate state store or internal transition calls needed. For external jobs, external job IDs, observation timestamps, and observer errors remain distinct fields (being in a `waiting` state alone does not prove monitoring is healthy).

**Lifecycle matrix structure (`{initial, transitions}`):**
- Candidate kinds determine synchronous vs. asynchronous execution. `edit_loop(action="set_implementation")` stores an explicit `lifecycle: {initial, transitions}` matrix (omitting `lifecycle` uses the current kind's default template, and dispatch snapshots the active rules).
- Transition rows take `{from, event, to}` plus an optional deterministic `when` condition reading `inputs`, `parameters`, `settings`, `detail`, `outputs`, `attempt` (1-based total execution count for that Task), and `task_revision`. State and event IDs allow letters, digits, `_`, and `-`.
- Multiple rows sharing `(from, event)` require mutually exclusive `when` conditions so **exactly one** row matches at runtime (row order is **not** priority; zero or multiple matches surface an explicit issue).
- `initial` starts each execution attempt (before execution begins, a Task may wait on unresolved inputs, scope, or pause hooks). `completed`, `fault`, `retry`, and `agent` are terminal attempt exits with no outgoing transitions:
  - `completed` requires a `completed` report supplying every declared output and passing schema/assertion checks.
  - `retry` launches a new attempt of the same Task.
  - `agent` hands off to `fallback_node` (or leaves a visible issue if unconfigured).

**Commands, external observers, and error events:**
- **`command` candidates** typically run `executing → completed | fault`.
- **`external` candidates** pair a submission `command` with an attached `observe` monitor sharing `(external_id, Task, attempt)`, reporting `submitted`, `progress`, `completed`, or `failed` via `report_task`.
- **`check_error` (observer failure):** Emitted when the `observe` monitor process itself fails. For active `external` monitors staying in `waiting`, transient failures automatically retry with bounded backoff (`15s → 30s → 60s → 120s → 300s`); on the 6th consecutive failure, the platform latches `observation_error`, pauses polling, and exposes an issue so observation can resume after repair without resubmitting the external job (explicit `check_error → agent` handoffs, uncovered rules, passive externals, `loop` calls, and unconfirmed-stop `CommandNotStopped` errors latch/hand off immediately). `check_error` means observer failure only—it cannot transition to `completed`, `fault`, or `retry`, nor resubmit external work, and resumed observation keeps `external_id` and returns to its pre-handoff state.
- **`process_error` (platform process failure):** Covers missing report delivery, non-zero exit codes, or timeouts (once `completed` is committed, a later process exit never retracts committed success). Matrix edits cannot bypass scope, revision, output-contract, or live-process safety checks.
- **Uncovered events & waiting:** Uncovered `(from, event)` reports preserve current state/event and enter explicit issue handling rather than guessing transitions. Normal queue/run waiting is not treated as failure. Without `fallback_node`, issues stay visible; with `fallback_node`, standard scope rules and the three-agent-failure pause/notification limit apply. See [reporting](run.md#unified-event-and-result-reporting) for script integration (execution history supports diagnosis and tuning suggestions, not automatic Loop rewriting).

### Declare recovery in the matrix

Transitioning `to: "retry"` reuses the same Task (preserving Task ID and downstream references):
- An optional `parameters` object on the transition row overrides listed top-level fields while retaining unlisted fields (nested objects replace whole, and `$` references apply).
- The platform validates complete merged parameters against node and effective-candidate schemas when matching the transition, and rechecks active contracts and budgets at retry launch before atomically recording updated parameters, `task_revision` (incremented only if parameter values actually changed), and the retry attempt.
- Branch on `attempt` (e.g., `{"op": "le", "args": [{"path": "attempt"}, 2]}` vs. `ge` 3). When adding conditional `failed` rows, replace the original unconditional `failed → fault` row so rows do not overlap.

For example, on a `command` candidate: retry attempt 1 unchanged, retry attempt 2 with `batch: 8`, and hand off attempt 3+ to fallback `agent` (`batch` is illustrative—use fields permitted by your schema; this policy is opt-in, not default). First read `draft_id`, `node_id`, `implementation_id`, and the current `revision`, confirm `kind == "command"`, and save `recovery.json` (omitted `command` and other candidate fields stay preserved):

```json
{
  "action": "set_implementation",
  "draft_id": "ACTUAL_DRAFT_ID",
  "revision": 12,
  "node_id": "train",
  "implementation_id": "local",
  "lifecycle": {
    "initial": "executing",
    "transitions": [
      {"from": "executing", "event": "progress", "to": "executing"},
      {"from": "executing", "event": "completed", "to": "completed"},
      {"from": "executing", "event": "process_error", "to": "fault"},
      {"from": "executing", "event": "failed", "to": "retry", "when": {"op": "eq", "args": [{"path": "attempt"}, 1]}},
      {"from": "executing", "event": "failed", "to": "retry", "when": {"op": "eq", "args": [{"path": "attempt"}, 2]}, "parameters": {"batch": 8}},
      {"from": "executing", "event": "failed", "to": "agent", "when": {"op": "ge", "args": [{"path": "attempt"}, 3]}}
    ]
  }
}
```

Apply and validate from the Skill root (or via absolute `call.py` path):

```sh
python3 scripts/call.py edit_loop --arguments @recovery.json
python3 scripts/call.py check_loop --arguments '{"mode":"validate","draft_id":"ACTUAL_DRAFT_ID"}'
```

Verify `ok: true` and `valid: true`, reread the saved lifecycle, and use the newly returned `revision` for subsequent edits (saving updates the draft only without publishing or altering active Runs).

Keep these lifecycle recovery rules in mind:

- **`attempt` and failure event distinctions:** `attempt` counts all executions of that Task (not consecutive failures). In the example above, only actively reported `failed` events hit the retry branches—missing reports or crashes still emit `process_error → fault`.
- **Whole-matrix replacement & `external` candidates:** Supplying `lifecycle` replaces the entire matrix, so preserve all unrelated stages and rows. Do **not** paste a `command` candidate's single-stage `executing` matrix onto an `external` candidate—edit its `submitting` / `waiting` failure transitions while keeping `submitted` and `check_error` rows intact, and align observer scripts with declared `(from, event)` rows. Base retry/wait limits on user constraints or confirmed external failure states rather than raw queue duration.
- **Process-exit safety & restarts:** Automatic retries (including `process_error → retry`) wait for confirmed process termination and writable scope; paused Runs hold retries, and operator takeover or cancellation invalidates a pending auto-retry. Across a service restart, pending retries whose old process is confirmed ended continue automatically, while unknown process outcomes retain a holding reason until verified and retried through operator tools.
- **Observer shutdown & stale receipts:** Attached monitoring stops on `completed`, `fault`, `retry`, or `agent`. Late in-flight observer reports may return `stale: true, accepted: false`—evidence is logged without mutating Tasks, outputs, or failure counts, so never spawn duplicate Tasks or resubmit external jobs because of a stale receipt.
- **Fallback readiness:** Bind `fallback_node` and its `agent` candidate explicitly (an agent without a `command` waits for manual takeover and cannot auto-wake). Runtime checks inspect actual `cwd`, missing binaries/scripts, and unverified CLI login/trust; verify non-interactive CLI startup on the target machine, as the platform never modifies `cwd` or CLI trust settings automatically.

## Platform wait nodes

Declare `timer` and `event` wait nodes with `edit_loop(action="put_node")` + `edit_loop(action="set_implementation")`—no polling script or resident agent required:

- **`timer`:** `wait` specifies **either** `seconds` (relative duration starting when the Task begins waiting; persisted deadlines are not reset across service restarts) **or** a timezone-aware ISO `until` timestamp (e.g., `"2026-10-01T09:00:00+08:00"`). Timers normally have no outputs; specify `wait.outputs` if output ports are declared.
- **`event`:** `event` names the incoming event type, and `wait.key` correlates deliveries (defaulting to Task `parameters.event_key`), with an optional `wait.timeout` in seconds. A matching event payload supplies all declared outputs and is validated and committed atomically. Events arriving before the Task enters waiting are matched properly, and each event delivery is consumed by a single waiting execution.
- **Substitutions & agreement:** `wait` fields support both `"{parameters.name}"` interpolation and `{"$": "parameters.name"}` substitution; keep event name, correlation key, and output schema consistent between sender and wait node.
- **Expiry, cancel, and pause:** Deadline expiry reports `timeout` (faulting in the default matrix, or configurable to `retry` / `agent`). Cancelling a wait triggers no external operation (downstream consumers require explicit alternative input arrangements). Pausing halts lifecycle progression while resume honors the original deadline.

Generic `event` wait candidate example:

```json
{"action":"set_implementation","draft_id":"DRAFT_ID","revision":1,"node_id":"wait_reply","kind":"event","event":"reply","wait":{"key":"{parameters.question_id}","timeout":86400}}
```

Use your draft's current `revision`, declare node output ports first, and optionally add `notify` to the `completed` lifecycle row for completion alerts.

## Runtime verification

`check_loop(mode="validate")` performs static structural checks without executing candidates. To verify installed agent startup and external lifecycles, run `check_loop(mode="smoke", key=..., node_id?, implementation_id?, timeout?, cases?)` (or CLI `smoke-runtime <key> --node <node> --implementation <id> --timeout 30 --cases cases.json`):

- Launches selected `agent` candidates with their real `argv` and `cwd` (potentially invoking live models; default 30 seconds per check).
- Simulates external lifecycle reports, duplicate reports, and post-retry `check_error` inside a temporary Timeline without launching real external business jobs or modifying live Runs.
- Omitting `node_id` / `implementation_id` checks every candidate, including `fallback_node`; corrupt packages refuse to execute.
- **Conditional lifecycle `cases`:** Supply `node`, `implementation`, `state`, `event`, and required `attempt`, `parameters`, `inputs`, `settings`, `detail`, and `expected` outcome. Only supplied conditional cases are tested (real business output contracts and external services still require acceptance testing). In results, `unknown` is **not** success, `ready` means no known failure, and `verified` means every check passed.

## Further construction tools

See [contracts](contracts.md) for conditional parameter schemas, stable Task/output `ref`s, `check_loop(mode="validate_parameters")`, and `check_loop(mode="preview_plan")`, and [testing](testing.md) for `check_loop(mode="test")` scenario testing and offline decision replay. `read_capabilities` lists all active mechanisms on the service.

Package exports automatically derive capability requirements from `routes`, extended schemas, `ref`s, `scenarios`, and explicit `requires` entries. All packages use `package/2` (`package/1` is unsupported); install, import, copy, and re-export preserve capability requirements, and unknown package formats reject cleanly rather than downgrading. Always re-read live `list` schemas after upgrading and restarting a platform service—editing local repository source alone does not update an already-running service process.
