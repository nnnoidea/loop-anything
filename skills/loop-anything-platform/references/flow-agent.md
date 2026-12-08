# Built-in flow agent: start with a Skill, stabilize over time

Configure the decision Agent in the Loop definition with `edit_loop(action="set_loop", flow_agent={...})`. The implementation uses the normal Agent command or dispatch configuration. The recipient can override its execution settings in the Loop configuration file.

## Explicit event decision points

At build time, choose the triggering event. In the routing Agent’s section or reference, identify the route and write the question, evidence to consider and choices the Agent may make. For a semantic fallback alongside a fixed plan, give the plan the known condition and the decision route its complement. Without a `when`, the decision route matches every accepted event of the declared type, even when a plan also matches.

Declare a decision point on the business node with `edit_loop(action="put_node", routes=...)`:

```json
{"routes":[{"id":"review_next","event":"completed","flow_agent":true,"instructions":"Choose the next investigator using the signed result and current authorization."}]}
```

Optional `when` reuses event-route expressions and `inputs/outputs/parameters/settings/detail/attempt/task/transition` context. For example, trigger when an aggregation node finishes with the round's results. **No flow-agent business node, extra ports, or intermediary plan is needed.** No matching declaration means no decision invocation. Uncovered events follow the existing lifecycle; this is not an implicit fallback.

Deterministic progression continues through `routes.plan/values`, dependencies, and lifecycle rules. A route uses either `flow_agent:true` or `plan/values`; a node can use different mechanisms for different events/conditions. Every explicitly matching route executes. Use mutually exclusive conditions for alternatives; the platform does not infer priority. Do not invoke an agent on every progress report unless the user needs judgment on every report. Duplicate reports do not duplicate decisions.

A route receipt reports `fired` or `skipped`. A skipped decision route creates no decision Task. The Run history and task details distinguish it from a requested decision.

## Complete a decision

A matching route creates an internal decision Task using existing execution, session, retry, and assistance wait/resume mechanisms. It is absent from the author's business-node definition. Decisions can arrange work across the current Run, but thinking never exclusively occupies the Timeline; submissions check execution identity, scope and required outputs. Separate triggers remain separate records rather than being automatically merged.

Use the dispatched handbook, the triggered route’s inline `flow_trigger.instructions` or bound `skill_path` policy, `flow_trigger`, `source_records`, existing tasks and route receipts. Each source result carries the committed record ID and revision. Use `read_timeline_data` for additional evidence and refresh mutable arrangements when needed.

Choose the next work by its business purpose and the evidence in this decision. Reuse a declared plan with `edit_tasks(action="build_plan")`, or use `edit_tasks(action="add_task")` for a single task. Report the decision and rationale through `report_task` and call `finish` after acceptance. To commit a task edit together with the decision, include the existing operation in the completion envelope. If this route owns Run closure, its policy specifies the completion action.

Assistance waits use the captured session with `collaborate(action="wait")`. Manually register its ID when the CLI cannot expose it to the host. Training and other external waits remain external/event/timer work. Decision failure, pause, retry, and process exit use ordinary execution mechanisms, without long agent polling or another workflow-state store.

## Inspect, illustrate, and stabilize

`read_task(source_task)` returns `flow_decisions`; follow Task, execution, and output references to complete results and sessions. The web interface attaches decisions to the source business node; chronological history retains every decision execution. These records support later stabilization, but the platform does not automatically learn or compile rules and has no specialized evidence tool.

Show **who executes, who decides progression, and runtime status** separately: execution shapes/icons, progression borders/text, and status badges. Expand actual events and conditions as needed. Follow [diagram guidance](flow-diagram.md) for static definitions; do not invent fixed destinations for undecided work or depict templates as running.

Existing author-defined ordinary flow-agent nodes, plans/routes, and `global_agent_node` continue without automatic migration. Use the built-in mechanism for new designs. Existing Runs retain their definition; changes apply to subsequent Runs.
