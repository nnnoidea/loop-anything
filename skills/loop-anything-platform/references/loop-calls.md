# Call another Loop from a node

Reuse an installed Loop on the same platform service as a node's implementation. Look up the target version's installed `key` with `list_loops`, then bind it via `edit_loop(action="set_implementation")`:

```json
{
  "action":"set_implementation",
  "draft_id":"CURRENT_DRAFT_ID",
  "revision":1,
  "node_id":"analyze",
  "kind":"loop",
  "loop":{
    "key":"TARGET_LOOP_KEY",
    "inputs":{"dataset":{"$":"inputs.dataset"}},
    "result":{"outputs":{"analysis":{"$":"records.analysis"}}}
  }
}
```

When switching an existing candidate from another `kind` to `"loop"`, pass `clear: ["lifecycle", ...]` to remove the previous lifecycle and incompatible fields (such as `command` or `observe`), adopting the built-in Loop-call lifecycle template. No wrapper startup or polling script is needed.

- **`loop.key`:** Identifies an installed Loop version on the current service (nodes inside the child Loop can still dispatch to remote executors or named agents as usual).
- **`inputs`:** Uses standard `$` / template expansion over the parent Task's `inputs`, `parameters`, and `settings` (omitting `inputs` forwards the parent Task's `inputs` object unchanged). Expansion runs **once** when the parent attempt first links to its child Run—subsequent parent `settings` edits while waiting do not re-expand child inputs.
- **`result`:** Builds the parent Task's completion-report envelope from the child Run's `records` (latest committed values), `settings`, `inputs`, and `run_id`. Usually you only map `outputs` (map `settings` explicitly only when the child call initializes parent Run settings); other report fields retain their standard contracts. Omitting `result` defaults to `{"outputs": {}}`, so every output port declared on the parent node must have a mapping.

**Starting the child Run (`entry` vs. `loop.seed`):**
- If the child Loop declares an `entry`, the platform starts it automatically.
- If the child Loop has no `entry`, declare its first business Task in the parent candidate's `loop.seed` using the standard Loop `seed` Task schema. For example, to start a child Loop's `review` node on a mapped `dataset` input:

```json
{
  "key": "TARGET_LOOP_KEY",
  "inputs": {"dataset": {"$": "inputs.dataset"}},
  "seed": {
    "id": "first-review",
    "node": "review",
    "inputs": {"dataset": {"run": "dataset"}},
    "outputs": {"analysis": {"id": "analysis"}}
  },
  "result": {"outputs": {"analysis": {"$": "records.analysis"}}}
}
```

- `loop.seed` runs inside the child Run using the child's own node implementation, and its `{"run": "..."}` input sources read the child's mapped startup `inputs`.
- If the child starts via an Agent `entry`, configure an executor so unattended calls run automatically (for manual Agent takeover, call `acquire_run` with the child `run_id` and entry `task_id`).
- If both child `entry` and `loop.seed` are absent, the parent Task reports a startup error (`process_error`). Child Run creation, initial task scheduling, and caller linkage commit together atomically, and the child returns once its own completion condition is met.

**Durable waiting and lifecycle transitions:**
The service scheduler waits durably for the child Run without holding a worker thread, polling script, or resident agent. When the child completes, the scheduler expands `result`, validates the parent node's output contract, and triggers parent lifecycle transitions, `routes`, and downstream dependencies:
- A **paused** child leaves the parent Task waiting.
- Child **termination** reports `failed` to the parent lifecycle.
- Child **startup or result-mapping errors** report `process_error`.

## Associations, recovery, and control

- **1:1 child linkage and retries:** Each parent Task binds atomically to a single child Run. Service restarts, scheduler ticks, and parent Task retries reconnect to that same child Run rather than repeating completed child work. Because retrying reuses the linked child Run, a retry cannot change `loop.key` or mapped `inputs` (create a new parent Task for a fresh invocation). If the child succeeded and only the parent's `result` mapping failed, you can select an already-configured candidate with a corrected `result` mapping and retry the parent Task without rerunning the child (note that draft edits do not alter candidates inside an already-running parent Run).
- **Independent controls & recursion guard:** Parent and child Run controls are independent: pausing the parent does **not** pause the child, and cancelling the parent Task or ending the parent Run stops waiting without stopping the child—call `control_run` directly on `child_run_id` to pause or stop the child explicitly. Recursive calls into an ancestor's identical Loop version (`key`) are rejected; model iterative work with Tasks, plans, and routes inside one Run.
- **Observability and inheritance:** On the parent Task, `read_task.execution_state` exposes `child_run_id`, latest observed `child_status`, and `child_revision` (when consuming results), while `task.child_call` retains the permanent link. On the child Run, `read_run` exposes `parent_call` (with clickable links in the web UI). Authorization text and notification origin inherit from the parent, while the child Loop supplies its own business handbook, implementations, communication team, and completion condition.
- **Scenario testing vs. live integration:** `check_loop(mode="test")` runs isolated scenario simulations—scenario steps inject simulated `submitted`, `completed`, or `failed` reports for the `loop` node without creating or running child Loops. Verify real parent-child linkage, result mappings, and child completion conditions in live integration checks, and never maintain a separate child-Run tracking table, custom `start_run` wrapper, or polling loop.
