# Built-in flow agent: start with a Skill, stabilize over time

Configure a Loop's built-in decision Agent with `edit_loop(action="set_loop", flow_agent={...})`, using the standard Agent `command` or `dispatch` settings. Recipients can override its execution configuration locally in their Loop configuration file.

## Explicit event decision points

At build time, pick the lifecycle event that requires situational judgment. In the routing Agent's handbook section or bound Skill reference, identify the route and specify the decision question, the evidence to evaluate, and the actions the Agent may take.

Declare the decision point on the source business node via `edit_loop(action="put_node", routes=...)`:

```json
{"routes":[{"id":"review_next","event":"completed","flow_agent":true,"instructions":"Choose the next investigator using the signed result and current authorization."}]}
```

**How decision routes interact with deterministic routes:**
- **Zero extra graph boilerplate:** No dedicated flow-agent business node, dummy ports, or intermediary plan is required.
- **Optional `when` filtering:** Reuses standard event-route boolean expressions over `inputs`, `outputs`, `parameters`, `settings`, `detail`, `attempt`, `task`, and `transition` (for example, triggering only when an aggregation node completes a round).
- **Mutually exclusive alternatives:** Deterministic progression continues to use `routes.plan` / `values`, dependencies, and lifecycle transitions. Each route specifies either `flow_agent: true` or `plan` / `values`, and a node can mix mechanisms across events or conditions. Because **every matching route fires** (the platform never infers priority), omitting `when` on a decision route causes it to fire on **every** accepted event of that type—even if a deterministic plan route also matched. When pairing a fixed plan with a semantic fallback, give the plan route its known condition and the `flow_agent` route its mutually exclusive complement.
- **Explicit opt-in & deduplication:** Unmatched events follow the node's normal lifecycle with no implicit flow-agent fallback. Avoid triggering `flow_agent` on every `progress` report unless runtime judgment is genuinely required on each update. Duplicate submissions of the same report are deduplicated and never spawn duplicate decisions.
- **Receipts and history:** Route receipts report `fired` or `skipped`. A `skipped` decision route creates zero decision Tasks, and Run history / task details clearly distinguish a skipped condition from an executed decision.

## Complete a decision

When a `flow_agent` route fires, the platform creates an internal decision Task backed by standard execution, session, retry, and interactive assistance (`collaborate`) mechanisms—kept out of the author's business-node graph:

- **Scope and concurrency:** Decisions can inspect state and schedule work across the entire Run, while "thinking" never holds an exclusive lock on the Timeline. Submissions enforce execution identity, scope, and output checks, and separate route triggers remain separate decision records rather than auto-merging.
- **Evidence at dispatch:** Read the dispatched handbook, the triggered route's inline `flow_trigger.instructions` or bound `skill_path` policy, `flow_trigger` metadata, `source_records` (each carrying its committed record ID and revision), existing Tasks, and route receipts. Call `read_timeline_data` when additional historical evidence is needed or to refresh mutable task state before editing.
- **Scheduling and reporting:** Choose the next step based on business purpose and current evidence—expand a reusable template with `edit_tasks(action="build_plan")` or add a single task with `edit_tasks(action="add_task")`. Submit the decision and rationale via `report_task` (embed the `edit_tasks` operation in the completion envelope to commit task arrangements atomically alongside the decision; if the route owns Run closure, apply the policy's completion settings update), then call `finish` once accepted.
- **Waits and lifecycle recovery:** For interactive user questions, pause on the captured session via `collaborate(action="wait")` (manually registering the session ID when the CLI cannot expose it automatically to the host). Model long external waits (such as training jobs or webhook replies) as `external`, `event`, or `timer` Tasks—never long-poll inside an Agent or maintain a sidecar workflow-state store. Decision failures, pauses, retries, and process exits use ordinary platform execution mechanics.

## Inspect, illustrate, and stabilize

`read_task(source_task)` returns `flow_decisions`—follow its Task, execution, and output references to inspect full decision rationales and session transcripts. In the web UI, decisions attach directly to their triggering business node while chronological Run history preserves every decision execution. You can review accumulated decision records over time to turn stabilized judgment patterns into deterministic `plan` routes (the platform does not auto-compile rules from history or provide a dedicated evidence-mining tool).

When illustrating workflows (see [diagram guidance](flow-diagram.md)):
- Represent **who executes**, **who decides progression**, and **runtime status** as three separate visual dimensions (execution shapes/icons, progression edge styles/labels, and status badges), expanding concrete events and conditions where helpful.
- On static Loop diagrams, never invent fixed destination arrows for open runtime decisions or depict static templates as actively running.

Existing Loops that use author-defined flow-agent business nodes, standard plans/routes, or `global_agent_node` continue to run without automatic migration; prefer built-in `flow_agent` routes for new designs. Active Runs always keep their snapshotted definition while published edits apply to subsequent Runs.
