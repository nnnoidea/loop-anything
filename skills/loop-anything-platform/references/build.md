# Build a Loop

Build a Loop by composing platform mechanisms around the user's workflow and reusing existing implementations. As the authoring agent, you discover platform capabilities, choose the right representations, and wire them together; the user decides business intent, resources, and authorization. Refer to [authoring fields/contracts](build-reference.md) and the [platform Skill](../SKILL.md) as needed.

## Start from an existing Skill or incomplete rules

Encode known workflow branches as deterministic rules. Whenever the user leaves the next step open or the choice depends on runtime judgment, declare a [decision route](flow-agent.md) for that case and specify the decision question and evidence criteria in the routing Agent's instructions. If that decision route acts as a catch-all for remaining cases, make its condition mutually exclusive with the fixed branches—the Run evaluates every route exactly as authored.

## Three instruction layers and on-demand reading

Organize business guidance as a main Loop Skill with role-focused node references, separated by decision scope:

| Layer | Purpose |
| --- | --- |
| Platform Skill | Guides the author in choosing platform mechanisms and configuring each role's dispatch. Bind business methods to nodes and routing policies to decision routes. |
| Loop Skill entry (handbook) | States the shared purpose, cross-role constraints, target deliverable, criteria for a satisfactory outcome, and what roles hand off to one another. |
| Role-specific instructions within the Loop Skill | Each business node owns its inputs, method, and expected output. The routing Agent owns how to choose a successor, request more evidence, wait, or conclude at each declared decision point (identified by its source event or route ID). |

When importing an existing Skill, preserve its business reasoning and decision methods, and move stage-specific procedures into reference files:

- **Keep the handbook focused on business meaning:** Explain the domain goal, shared rules, and handoffs—do not turn the handbook into a catalog of schema fields, file inventories, or platform architecture.
- **Avoid duplication:** Have each reference file state its real path and when to read it. Keep implementation lists, contracts, and step-by-step procedures in their owning documents rather than repeating them across files.
- **Bind existing Skill files directly:** Use [author Skill file bindings](build-reference.md#author-skill-files-and-references) for the handbook and node files. Existing node `SKILL.md` files do not need to be renamed, copied, separately registered, or independently installed. Always resolve platform references from the installed Skill or dispatch context rather than hardcoding paths from the author's machine. A node can supply its method via inline instructions, a bound Skill, or both.

Deliver core role instructions at dispatch and link conditional material for on-demand reading:

- **Dispatch vs. on-demand references:** Bind shared guidance as the handbook and list each node's required methods in its `skills` array so the platform delivers their text automatically at dispatch. When reference material is only needed conditionally during execution, link to it from the bound Skill instead—for example, a research node that can conclude from existing evidence only needs to read the experiment specification when it decides to propose an experiment.
- **Assign rules to the role that acts on them:**
  - Put cross-role rules (such as data restrictions) in the handbook.
  - Put node-specific methods (such as scoring logic) in that business node's Skill.
  - Put situational progression choices (such as whether scores justify another trial) in the decision route's inline `instructions` or bound `skill_path` Markdown, while encoding fixed post-scoring transitions directly in the route declaration.
  - Put Run closure checks and actions with whichever role owns ending the Run (for example, a researcher submits evidence for review, and the reviewer verifies it and closes the Run—unless a mechanical `completion_rule` closes the Run automatically).
- **Prompts and runtime context:** Keep the default Agent prompt whenever node instructions and bound Skills already explain the work; override `prompt` only for a candidate that requires a custom startup wrapper or input format. At dispatch, the Agent receives its objective, constraints, role instructions, inputs, sources, and output contract. Earlier Timeline entries and business state remain readable on demand—mention those reads in the node's method when the work depends on prior history.
- **Reusable methods vs. live state:** Store reusable methods and policies in Skills; read current goals, constraints, state, and results from Run settings, Tasks, and records. Explicit event routes can invoke the routing Agent on selected events.
- **Pragmatic file structure:** Split instructions only where it clarifies decision scope. Do not force artificial file splitting, extra nodes, or a rigid directory template onto material that is already concise and clear. Judge the structure by whether an agent can find the right references and complete representative tasks—needing to read a reference file beyond the main `SKILL.md` is normal, not a defect.

## Separate platform and author responsibilities

Read the returned `authoring_context` whenever you create or copy a Loop or read a full definition:

- **What the platform already handles:** Persisting Timeline state, scheduling dependencies, enforcing execution ownership and scope, snapshotting executions, recovering across restarts, executing declared batches/routes/retries/waits/notifications/completion, and rendering workflow structure, tasks, results, provenance, and history in the UI.
- **What the author supplies:** Business methods, input/output contracts, concrete implementations, and external system adapters.

Check capability activation, configuration, and limits via `read_capabilities(capability=...)` or the [capability guide](platform-capabilities.md). Always prefer declarative platform mechanisms first. For example, to implement *"parameters → parallel work → aggregate judgment"*, combine `source.routes` parameter mapping, `plan.each` / `collect` / `after`, and stable `ref`s—the Engine schedules the batch, tasks submit results, and the platform renders them, while you supply only the worker commands and reasoning methods (see `read_capabilities.patterns` for adaptable templates).

If a platform capability is genuinely missing, document the absent semantics and build the smallest possible adapter rather than reimplementing a scheduler, ownership model, state store, or UI viewer inside your business package.

## Map business needs to mechanisms first

Before editing, check live `read_capabilities` and `list` tool schemas, inspect existing drafts and installed versions with `list_loops`, and continue on the existing Loop rather than creating duplicates. When adapting an external system, inventory its business methods, stable entry points, and dependencies so you can separate reusable business logic and thin adapters from orchestration responsibilities the platform already covers.

From the user conversation and source materials, establish:
1. Entry intent and startup inputs
2. Judgment points vs. automated steps
3. Post-decision execution and data handoffs
4. Evidence and criteria for continuing, waiting, or ending the Run

Summarize this mapping concisely for the user. Act directly on clear answers and ask only about gaps that change business meaning or authorization—never ask the user to design node schemas or tool arguments by hand.

Verify one complete, representative end-to-end path before building out every remaining branch or candidate, checking how downstream tasks consume upstream outputs and how the Run continues, waits, or finishes. Testing a small slice surfaces interface mismatches early without reducing the final delivery scope.

## Assign responsibilities to existing capabilities

| Need | Platform mechanism | Author supplies |
| --- | --- | --- |
| Goals, constraints, guidance, authorization | Timeline settings | Agreed business meaning |
| Situational progression decisions | Built-in flow agent + explicit event routes | Natural-language rules, decision points, executor; no default progression or extra flow node; [flow agents](flow-agent.md) |
| Known automatic work | `command` / `external` candidates | Real commands, parameters, inputs/outputs; `observe` for async work |
| Conditional, exclusive, composed parameters | `parameter_schema`, `check_loop(mode="validate_parameters")` | Actual candidate contracts; [contracts](contracts.md) |
| Select tasks/results by business item | `ref`, `after_refs`, `task_ref` / `task_refs`, `read_run(view="refs")` | Unique refs, members, output ports |
| Expansion and workflow acceptance | `check_loop(mode="preview_plan"\|"test")`, `edit_loop(action="set_loop").scenarios` | Sample inputs, simulated reports, observable expectations; [testing](testing.md) |
| Reusable work group | `plan`, input sources, `after` | Responsibilities, real data handoffs, ordering |
| Batch a list then collect results | `plan` `each`, input `collect` | List path, item parameters, required outputs; reuse generated Task/record IDs |
| Include a step or omit it | `plan` `when`, `edit_tasks(action="build_plan").steps.skip` | Explicit choice and valid downstream inputs after omission |
| Preview/commit several task edits | `edit_tasks` | Ordered `add_task` / `build_plan` / `change_task` operations within the caller's execution scope |
| Generate another round from results/events | Node `routes` → `plan` | Event, condition, parameter sources; upstream reports, platform creates Tasks |
| Append unplanned work | `edit_tasks` (`action="add_task"\|"build_plan"`) | Explicit node, parameters, inputs, dependencies |
| External progress and recovery | External reports, lifecycle, optional fallback | Finite events, mechanical conditions, permitted retries/handoffs |
| Pause, notify, wait | Hooks, `notify`, `timer` / `event` | Trigger locations, questions, events |
| End the Run | `settings.completion_rule` / `termination_signal` | Mechanical condition or an agent's actual completion judgment |

Keep these design boundaries clear as you model nodes and plans:

- **One node per trackable business responsibility:** Nodes represent distinct business responsibilities, deliverables, or units of work worth tracking separately. Do not import another system's scheduler, state store, ownership layer, or viewer into business nodes. If a stable external API genuinely requires source-system context objects, isolate them at the adapter boundary and document why.
- **Compose primitives instead of rebuilding a controller:** Conditions, batching, collection, event routes, and lifecycle recovery solve distinct parts of orchestration—combine them rather than writing a custom controller loop in Python/shell. If composition genuinely falls short, record the desired behavior, current limits, and missing interface instead of hiding workarounds inside business scripts. Let actual domain structure dictate node and candidate counts; fewer nodes is not inherently better.
- **Use parameters/conditions for modes, candidates for distinct backends:** Represent ordinary mode variations through Task parameters or conditional step omission (`when` / `skip`) so multiple entry intents can share a single agent or plan skeleton. Register separate candidates only when execution mechanisms, backends, or parameter schemas genuinely differ.
- **Keep dependency ordering distinct from task generation:**
  - `after` holds back already-created tasks until prerequisites finish (prearranging a follow-up analysis step with `after` cleanly expresses *"analyze once this batch finishes"* without keeping a coordinator agent alive).
  - `routes` automatically generates new tasks from lifecycle events and plan templates—once routes are declared, upstream tasks simply report their results and the platform creates the batch (do **not** also call `build_plan` manually).
  - `plan_nodes` grants explicit runtime scheduling permission to scripts that genuinely need to call `edit_tasks`.

## Declare events and parameter sources

When designing a node's reports, choose which progress metrics and summary results users should see on task cards, and declare them with the optional `edit_loop(action="put_node").readout` field (see [the node reference](build-reference.md)).

Wire automatic follow-up batches with `edit_loop(action="put_node").routes` (`event → plan → parameter origin`):

- **Fan-out and aggregation example:** A `research` node's `completed` route can map `outputs.requests` into an `experiments` plan where `each` expands individual experiments and `collect` gathers their results. At runtime, `research` simply reports `{requests: [PARAMETER_SET_1, PARAMETER_SET_2]}` and the platform creates all Tasks, dependencies, and output record IDs automatically. Downstream, an aggregation node can attach a `when` condition to its own route to decide whether another round should fire under the same rules.
- **Capabilities and triggers:** Route mappings can bind candidates, Task parameters, and inputs while preserving plan `when` conditions, step omissions, batching, and collection. Timers and matching external-event wait nodes also report `completed` and trigger routes. Authors explicitly specify source output schemas, conditions, and target plans—the platform never guesses business decisions. See [event-driven generation](build-reference.md#event-triggered-task-generation).
- **Atomic commit and idempotency:** Result submission, task state transition, and task generation across all matching routes commit together in a single transaction—any invalid parameter or task rejects the whole batch. Retrying a submission with the same `report_id` returns the original receipt (with generated tasks listed in `receipt.routes`), so no separate post-report pipeline-creation helper is needed.

## Set execution contracts when arranging work

Select concrete implementations and validated parameters whenever creating automated Tasks; reserve Agent implementations for steps that still require business judgment at execution time. Always inspect the chosen candidate's `parameter_schema`—Task parameters must satisfy both the node contract and the candidate contract, and schema defaults are never auto-injected.

| Information | Execution source |
| --- | --- |
| Candidate | Task `implementation`; `steps.<step>.implementation` for a batch |
| Implementation parameters | Task `parameters`; a template may use `parameters: {"$": "values.options"}` or call-time `steps.<step>.parameters` |
| Upstream data/artifacts | Explicit `inputs` sources referencing upstream outputs/records |
| Run purpose and constraints | Timeline `settings` |

Keep execution truth unambiguous:

- **Single source of truth:** A domain plan document may retain intent notes or parameter copies for context, but stay explicit about which Task fields actually drive execution, who writes the Task, and how edits stay consistent. Do not build a parallel implementation selector, parameter validator, or runtime state store per Loop. Remember that the platform validates Task parameters against JSON Schemas but does not convert them into CLI `argv`—your command adapter translates business CLI flags while keeping orchestration metadata and artifact paths separate.
- **Clean stage omission:** When skipping a stage, trace downstream data dependencies carefully:
  - If neither execution nor a deliverable is needed, omit the Task completely (reporting `completed` with a custom `skipped: true` flag is **not** equivalent to omitting work).
  - If downstream consumers still need a concrete manifest or reference record, keep a real delivery task to produce it.
  - Declare **every** upstream artifact a step reads in its `inputs`, not just its immediate predecessor edge.

## Reuse implementations with understandable adapters

Prefer stable existing entry points, using the platform's bundled `call.py` and reporting clients:

- **Thin, documented helpers:** Add a package helper script only for genuinely repeated business operations that map node contracts to existing external interfaces and submit real results. Document any added software dependencies, identity resolution, or external registries—binding a command in a Loop definition does not prove its target runtime environment is configured.
- **Encapsulate legacy internals:** Reuse parameter mapping, validation, submission, and recovery logic across entry intents sharing a plan. Keep external tool complexity inside that tool; before writing an adapter that constructs internal context objects for a legacy system, confirm that interface is actually stable rather than importing an entire old control plane and patching it piecemeal.
- **Complete parameters for script stages:** Point node references directly to actual candidates, shared contracts, and business entry points using the [instruction layers](#three-instruction-layers-and-on-demand-reading). Automated script stages must receive complete parameters when scheduled—never rely on another agent filling in script arguments mid-run.
- **Portable paths and entry protocols:** Use package-relative paths inside the Loop package and recipient host configuration (`loop_config`) for target-machine paths. Helpers should read platform addresses and credentials from their wake-up context, and explicitly state which entry protocol they support: standard background nodes use `platform_url` with `run_id` + `token`, whereas scoped sessions receive an identity-bound `tool_url`. See [integration contracts](build-reference.md#simple-entry-points-for-runtime-agents) for wrappers, prompts, and recovery.
- **Previewing grouped task edits:** Use `edit_tasks(preview=true)` to dry-run grouped task edits, inspect generated IDs, parameters, dependencies, and omissions (later preview steps can reference preview-returned IDs), and commit with `preview=false`. Note transaction boundaries: `edit_tasks` covers task edits only, whereas `routes` commit task completion and generated follow-ups atomically; separate tool calls always run as separate transactions.

## Verify that intent becomes action

Run `check_loop(mode="validate_parameters")` and `check_loop(mode="preview_plan")` during construction, then save representative workflow paths as scenarios and run `check_loop(mode="test")` (which drives the real Engine while intercepting external commands and model calls). Because simulated scenario reports do not exercise external environments, use `check_loop(mode="smoke")` or authorized live integration runs to verify real commands and services.

Verify observable behavior across the branches your Loop actually uses:

| Intent/event | Expected observation |
| --- | --- |
| Execute known work | Initialization directly arranges needed tasks; automatic stages need no new decision |
| Explore and iterate | Decisions create this round's work; successors reference exact predecessor Tasks/results |
| Omit stages or reuse artifacts | Omitted tasks are absent and remaining inputs resolve |
| Parameters/candidate already decided | Task choices, parameters, and actual command agree; orchestration fields do not leak into business `argv` |
| Queue, failure, or observation failure | Declared state transitions occur; check failure is not business failure; retry does not duplicate successful work |
| Continue after partial submission failure | Read committed results and resume remaining arrangements using stable keys |
| Goal satisfied | `completion_rule` or `termination_signal` is written to platform settings; Engine reaches terminal state |

Watch out for common verification pitfalls:

- **Business output fields never close or pause a Run by themselves:** Returning custom output keys named `satisfied`, `terminated`, or `completion_rule` does **not** end a Run—verify which role actually writes `completion_rule` or `termination_signal` to platform Timeline `settings`, and ensure helper wrappers don't strip `settings` from the report envelope. Likewise, calling `finish` only releases execution scope, having zero active tasks left does not imply Run completion, and custom pause/notification output fields have no effect unless wired to platform hooks, `notify` rules, or downstream consumers.
- **Distinguish verification layers:** Validate structural definitions and asset bindings with `check_loop(mode="validate")`, test task construction, parameter handoff, and recovery in isolation, run [runtime checks](build-reference.md#runtime-verification) as needed, and finish with authorized live business acceptance. Report clearly what passed and what remains unverified—static validation, dry-run plan previews, minimal agent startup checks, and real external runs are distinct levels of evidence. Prove one representative candidate end to end before replicating across similar candidates.
- **Attribute faults accurately:** Pinpoint failures to business logic, Loop adaptation, host environment, or platform contracts. Record concrete use cases and minimal interface gaps when a platform capability is missing, while keeping domain-specific mappings, timeouts, repair thresholds, and domain objects inside your business package rather than promoting one workflow's conventions into universal rules.

## Explain the workflow to users

Whenever a Loop first becomes complete—or whenever you add or change nodes, branches, cycles, or task-generation rules—update the workflow overview diagram using the [bundled diagram components and tools](flow-diagram.md):

- Show **every** declared node (including optional and recovery paths) rather than collapsing real nodes into aggregate summary boxes.
- Label evidenced relationships clearly and save both the Markdown source and rendered HTML page into the Loop draft.
- Viewing a Loop never launches a drawing agent, ordinary parameter edits do not require a redraw, and diagrams do not act as a mandatory save/run gate.

## Save, use, and share

- **Authoring vs. web UI scope:** The web interface is built for inspection and runtime operations—not for editing Loop definitions, changing package defaults, or standalone chat. An authoring agent edits definitions, contracts, Skills, scripts, and rules via authoring tools (or edits package source and repackages), while runtime node sessions only execute their assigned Run tasks.
- **Draft revisions, publishing, and exporting:** Keep saving iterative changes to the same draft using the latest returned `revision`. Call `manage_loop(action="publish")` when the user wants an updated local version to run, and call `manage_loop(action="export")` only when packaging the Loop for sharing (not after every edit). Active Runs always retain their original version snapshot.
- **Handoff summary and built-in terminals:** Report the verified business path, implementation and environment dependencies, verification boundary, and any remaining user inputs needed. See [authoring details](build-reference.md#modify-an-existing-design) for incremental edits, revision conflicts, and asset management, and [run.md](run.md) for runtime operations. Live background-agent output streaming and optional CLI terminals are built in (see [terminal configuration/limits](terminal.md))—do not build custom log pages or chat services.
