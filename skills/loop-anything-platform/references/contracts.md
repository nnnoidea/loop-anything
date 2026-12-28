# Parameter contracts and stable task references

Query `read_capabilities` for `conditional_contracts` and `task_refs`. Always treat the running service's live `list` tool schemas as authoritative when resolving documentation or version differences.

## One parameter contract across entry points

A node's `parameter_schema` declares shared parameters across the node, while a candidate's `parameter_schema` declares requirements specific to that implementation. Task creation, `preview_plan`, `edit_tasks`, lifecycle retries, and runtime dispatch all run the exact same validator—a single Task parameter object must satisfy **both** contracts simultaneously:

- Schema `default` values are validated for type correctness but **never** auto-injected into runtime parameters.
- Values are never implicitly type-coerced, and undeclared or orchestration fields are never silently stripped.
- Candidate implementations/adapters translate validated parameters into concrete CLI commands.

`read_capabilities.schema_keywords` lists the supported JSON Schema subset:

- **Types:** `type` (`"object"`, `"array"`, `"string"`, `"number"`, `"integer"`, `"boolean"`, `"null"`, or an array of these types).
- **Structure:** `properties`, `required`, `additionalProperties` (boolean or sub-schema), `items`, and `dependentRequired`.
- **Composition & conditionals:** `oneOf` (matches **exactly one** branch), `anyOf`, `allOf`, `not`, and `if` / `then` / `else` (branch schemas may omit `type`).
- **Constraints:** `enum`, `const`, numeric bounds (including `exclusiveMinimum` and `exclusiveMaximum`), string length and `pattern`, array length and `uniqueItems`, object property counts, and the existing `nonempty` extension.
- **Annotations:** `title`, `description`, `default`, `examples`, and `format` are descriptive only (`default` is never filled in at runtime, and `format` here does not verify file existence or format compliance).
- **Strict keyword check:** Boolean schemas (`true` / `false`) accept or reject all values; any unlisted keyword—including `$ref`, `$defs`, and `patternProperties`—is rejected explicitly.

Example candidate `edit_loop(action="set_implementation").parameter_schema`:

```json
{
  "type":"object",
  "properties":{
    "mode":{"enum":["existing","build"]},
    "source":{"type":"string","minLength":1},
    "preset":{"type":"string"},
    "template":{"type":"string"}
  },
  "required":["mode"],
  "if":{"properties":{"mode":{"const":"existing"}},"required":["mode"]},
  "then":{"required":["source"]},
  "else":{"oneOf":[{"required":["preset"]},{"required":["template"]}]},
  "additionalProperties":false
}
```

This schema rejects `mode: "existing"` without `source`, `mode: "build"` with both or neither of `preset` and `template`, and any undeclared property. Always include `"required"` inside `"if"` conditions—`"properties"` alone matches objects where that key is omitted.

Test parameter objects before creating Tasks by calling `check_loop`:

```json
{"mode":"validate_parameters","draft_id":"DRAFT_ID","node_id":"work","implementation_id":"local","parameters":{"mode":"build","preset":"small"}}
```

You can pass an installed `key` instead of `draft_id`. The call returns `{valid, errors, implementation_id}` without creating Tasks. Schema validation catches structural omissions, while actual parameter values still follow user intent and author Skills.

## Stable task references

Set a step's `ref` (such as `"work:{item.id}"`) to an author-chosen name that is unique across the Run. A `ref` is a stable lookup handle—not a display round or scheduling group. For iterative workflows, include a round or iteration prefix so names stay unique across rounds (for example, `"{values.round}:work:{item.id}"`):

```json
{
  "node":"work", "each":"jobs", "inputs":{},
  "parameters":{"$":"item.params"}, "ref":"work:{item.id}"
}
```

Downstream aggregation steps can then select specific business items directly by `ref`:

```json
{
  "node":"review", "ref":"review:{values.id}",
  "after_refs":{"$":"values.members"},
  "inputs":{"results":{"task_refs":{"$":"values.members"},"port":"result"}}
}
```

Given batch values `{"id": "selected", "members": ["work:A", "work:C"]}`, `after_refs` resolves to the actual Task IDs and `task_refs` collects their corresponding `result` records in `members` order.

Key rules for `ref`, `after_refs`, and `task_ref` / `task_refs`:

- **Pinned output revisions (`task_ref` / `task_refs`):** `task_ref` reads one task's output port; `task_refs` collects the same output port across multiple tasks. Both pin the producer-declared output record revision by default so later overwrites of a shared record cannot alter historical inputs (explicit `path` and `revision` remain supported, with explicit `revision` taking precedence).
- **Multi-version record arrays (`revisions`):** Standard `records` input sources can pass a `revisions` array (one positive integer per record) instead of a single `revision`. This requires `record_versions` capability support, underpins `task_refs` collections spanning mixed versions, and is preserved in Loop definitions and task-relationship views.
- **Dependencies (`after` vs. `after_refs`):** `after` targets step names within the same plan template, whereas `after_refs` targets Run-wide task `ref` names. Both compile into standard Task dependencies rather than creating a separate task-group state machine.
- **Forward references:** Supported across steps within a single plan expansion and across all routes and `each` batches triggered by one accepted `report_task` call, independent of route declaration order.
- **Standalone `edit_tasks` calls:** Independent `build_plan` or `add_task` calls may reference tasks already in the Run or created within that same `edit_tasks` call—never tasks that a future call might create (use routes on a single report when cross-rule forward references are needed).
- **Strict validation & omissions:** Missing references, duplicate `ref` names, unknown ports, or dependency cycles reject the entire submission. Omitted steps (`when: false` or `skip: true`) create no referenceable placeholder—downstream consumers must explicitly reuse valid alternative inputs or also be omitted.
- **Permanent binding across cancellation:** Once resolved, a `ref` stays permanently bound to its Task and output record identities. Cancelling a task does not free its `ref` for reuse; replacement work must use a new `ref`.
- **Receipts and `read_run(view="refs")`:** `edit_tasks(action="build_plan")` and route receipts return `ref` → Task/output mappings under `references`. Query mappings anytime via read-only `read_run(view="refs")` (e.g., `{"run_id": "RUN_ID", "view": "refs", "refs": ["work:A"]}`, or omit `refs` to list all; supplying an execution `token` enforces standard scope checks).

Direct `edit_tasks(action="add_task")` calls also support `ref`, `after_refs`, `task_ref`, and `task_refs`. On active Runs, preview grouped operations first with `edit_tasks(changes=[...], preview=true)`—operations execute sequentially in one atomic commit, allowing later entries in `changes` to reference `ref`s created earlier in the same group.

## Expansion preview

`check_loop(mode="preview_plan")` dry-runs plan expansion against a `draft_id` or installed `key` without creating a Run or launching commands:

```json
{"mode":"preview_plan","draft_id":"DRAFT_ID","name":"work","batch_key":"preview-1","values":{"jobs":[{"id":"A","params":{"mode":"build","preset":"small"}}]}}
```

It accepts optional `steps` overrides, `bindings`, and `round`, validates parameters against node and effective-candidate contracts, checks internal dependencies, and returns expanded `tasks`, `references`, and `omitted` steps. Because `preview_plan` runs outside any live Run, references to pre-existing Run tasks cannot resolve here—use [scenario testing](testing.md) to verify multi-step Run behavior end to end.

## Passive external execution callbacks and `wait_timeout`

Candidates with `kind: "external"` support two modes:

- **Polling mode (`command` + `observe`):** unchanged. `command` submits the external job and reports `submitted` with `external_id`; the scheduler invokes `observe` after `poll_after` intervals until a terminal transition occurs.
- **Passive callback mode (`observe` omitted, with or without `command`):**
  - **With `command`:** the runtime executes `command` with standard request JSON on stdin (`run_id`, `task_id`, `execution_id`, `token`, `inputs`, `parameters`, `platform_url`, `tool_url`, `wait_timeout`). `command` may report `submitted` (with `external_id`), complete immediately, or exit `0` cleanly without a terminal report—entering `waiting` without polling and without invoking any `observe` command.
  - **Without `command`:** the execution transitions directly into `waiting` with an active execution `token` and optional `wait_deadline = now + wait_timeout`, ready for an external caller to hand back results.

### Transport-agnostic `report_task` callback

While an external execution is `waiting`, any external caller over any supported platform transport (HTTP `POST /api/tools`, `nas:///` ToolMailbox, `call.py`, `report.py`, or `RunTools`) can report lifecycle events using `(run_id, execution_id, token)` (and optional `task_id`):

- `progress` — optional `detail` (`phase`, `progress`, `metrics`, `outputs`) updates activity and progress metadata without needing `observe`.
- `completed` — commits validated `envelope.outputs` and fires declared `routes` atomically.
- `failed` — records failure (`detail.message`) and runs the declared lifecycle transition and routes.

Use a stable `report_id` for idempotent retries. On any terminal transition (`completed`, `fault`, `retry`, `agent`, `cancelled`), the passive execution's `token` is revoked immediately: replaying an already-accepted `report_id` returns `duplicate: true`, while any new report with a revoked or invalid token is rejected with `conflict`.

### `wait_timeout` and `timeout` lifecycle routing

`wait_timeout` is an optional positive finite number (in seconds) on `kind: "external"` candidates. When the execution enters `waiting`, `wait_deadline` is recorded (`now + wait_timeout`) and preserved across restarts. If `wait_deadline` expires while the execution is still `waiting`, the scheduler injects a standard engine event:

```json
{"event": "timeout", "report_id": "timeout:<execution_id>", "detail": {"message": "External waiting deadline reached"}}
```

The default `external` lifecycle transitions `waiting + timeout -> fault`. Authors can override `lifecycle` (for example, to `retry` or `agent`) and declare node `routes` on `event: "timeout"` for custom fallback or escalation:

```json
{
  "kind": "external",
  "command": ["python3", "scripts/dispatch_job.py"],
  "wait_timeout": 1800
}
```

Scenario tests (`check_loop(mode="test")`) support passive external candidates and simulated `progress`, `timeout`, and `completed` reports without executing commands.
