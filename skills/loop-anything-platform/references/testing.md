# Construction previews and workflow acceptance

Discover the running service's active tools with `read_capabilities` and `list`. Loop verification spans five complementary levels:

| Question | Entry | Actual behavior |
| --- | --- | --- |
| Are definitions and contracts structurally valid? | `check_loop(mode="validate"\|"validate_parameters")` | Static validation; no commands executed |
| Which tasks will a template create? | `check_loop(mode="preview_plan")`; `edit_tasks` preview for an existing Run | Expands real parameters, candidates, references, dependencies, and omission reasons |
| Does the path progress as the author expects? | `check_loop(mode="test")` | Isolated database, real Engine, authored simulated reports and assertions |
| Are external environments and agent startup usable? | `check_loop(mode="smoke")` and real business integration checks | `smoke` starts actual agent commands and may invoke a model; follow task authorization |
| Did a Skill or node edit improve real historical decisions without regressing earlier cases? | `check_loop(mode="eval_cases")` + `check_loop(mode="replay")` | Freezes real point-in-time historical snapshots (plus automatic content-addressed local small-file snapshots of `cwd`, `shared_resources`, and context-referenced files) into per-Loop regression cases and replays a single Agent decision node in an isolated throwaway store and file sandbox with paired A/B comparison (`baseline_eval_run_id`) |

Note what workflow scenario acceptance (`mode="test"`) does **not** cover: it intercepts external training jobs, downloads, live models, and notification outlets, so passing `test` does not prove model compliance with a Skill, remote credentials, host software dependencies, or external file availability.

## Save and run scenarios

Save scenarios inside the Loop draft/package via `edit_loop(action="set_loop").scenarios` (omitting `scenarios` on later `set_loop` edits preserves the saved list; supplying an array replaces it). Run the suite with `check_loop(mode="test")` against either `draft_id` or an installed `key` (omitting `scenarios` runs the saved suite; supplying `scenarios` overrides it for that single call):

```json
{"mode":"test","draft_id":"DRAFT_ID"}
```

Always check **both** tool `ok` and result `passed`: `ok: true` means the tool call completed, whereas `passed: false` means an assertion or scenario step failed. Each scenario result includes `error` / `failed_step`, evaluated `assertions`, final `state`, `receipts`, and `intercepted_calls`. The live database, drafts, and active Runs remain completely untouched.

## Scenario structure

Each scenario specifies `name`, `steps`, `assertions`, and optional startup `inputs`, candidate `bindings`, and entry reports (a Loop without an `entry` node can begin with a simulated `$flow_agent` report that arranges initial tasks).

Steps execute sequentially with one real Engine scheduler tick before each step:

- **Task reports:** Target a Task using **exactly one** of `task_id`, `ref`, or `node` (`node` must uniquely match a single Task; use `ref` when multiple Tasks share a node), optionally specifying `attempt`, plus a `report` object (`event`, `report_id`, `envelope`, `detail`, `external_id`, `poll_after`; omitted `report_id` values are generated deterministically from the step).
- **Idempotency check (`duplicate: true`):** Resubmits the exact same `(execution, report_id)` and verifies that the Engine returns a deduplication receipt.
- **Rejection and uncovered-event checks (`accepted` / `expect_error`):** `accepted` defaults to `true`; set `accepted: false` to verify an uncovered transition, or set `expect_error` to an expected error substring to verify contract rejection and atomic rollback.
- **External event delivery:** `{"send_event": {"event_id": "reply-1", "name": "reply", "key": "question-1", "payload": {"answer": "yes"}}}` exercises the real external-event entry point.
- **Scheduler ticks:** `{"ticks": 2}` advances scheduling twice. Scenario tests use real wall-clock timestamps rather than a virtual clock—a simulated report can stand in for a long wait, so it verifies transition logic rather than actual elapsed wait duration.

After an `agent` Task reports `completed`, the runner automatically calls `finish` to release execution scope (custom non-completion events retain scope). Command execution, external observation, and notification deliveries are intercepted and recorded as simulated receipts.

**Execution limits:** up to **20** scenarios per run, **200** steps per scenario, **1–20** ticks per `ticks` step, and **1,000** Tasks per test. Validate large fan-out templates with a small sample batch first.

## Complete example: aggregate A and C while B runs independently

Assume the following Loop declarations (field contracts are detailed in [contracts](contracts.md)):

- `initialize` outputs `jobs` and `groups`, and its `completed` routes expand both `work` and `review` plan templates in the same report (allowing `review` to forward-reference the newly created `work` Tasks).
- `work` fans out over `jobs` with `ref: "work:{item.id}"`, `parameters: {"$": "item.params"}`, and a numeric `result` output.
- `review` fans out over `groups` with `ref: "review:{values.id}"`, collects `result` from `values.members` via `task_refs`, waits on those same members via `after_refs`, and outputs boolean `done`.

Save this scenario in `scenarios`:

```json
{
  "name":"Selective aggregation and deduplication",
  "steps":[
    {
      "node":"initialize", "duplicate":true,
      "report":{
        "event":"completed", "report_id":"initial",
        "envelope":{
          "settings":{
            "objective":"Aggregate A and C",
            "completion_rule":{"op":"and","args":[
              {"op":"eq","args":[{"path":"active_tasks"},0]},
              {"op":"eq","args":[{"path":["completed","review"]},1]}
            ]}
          },
          "outputs":{
            "jobs":[
              {"id":"A","params":{"value":0}},
              {"id":"B","params":{"value":1}},
              {"id":"C","params":{"value":2}}
            ],
            "groups":[{"id":"selected","members":["work:A","work:C"]}]
          }
        }
      }
    },
    {"ref":"work:A","report":{"event":"completed","envelope":{"outputs":{"result":0}}}},
    {"ref":"work:B","report":{"event":"completed","envelope":{"outputs":{"result":1}}}},
    {"ref":"work:C","report":{"event":"completed","envelope":{"outputs":{"result":2}}}},
    {"ref":"review:selected","report":{"event":"completed","envelope":{"outputs":{"done":true}}}}
  ],
  "assertions":[
    {"message":"Run completed","test":{"op":"eq","args":[{"path":"status"},"completed"]}},
    {"message":"No duplicate tasks","test":{"op":"eq","args":[{"path":"task_count"},5]}},
    {"message":"Only A and C aggregated","test":{"op":"eq","args":[{"path":["by_ref","review:selected","resolved_inputs","results"]},[0,2]]}}
  ]
}
```

Note that `jobs[].params` must satisfy the effective candidate's `parameter_schema`—`{"value": ...}` here is illustrative for this candidate, not a universal parameter convention.

## Assertion context

Write deterministic `path` / `op` / `args` expressions using `eq`, `le`, `ge`, `add`, `len`, `and`, and `or` (use array `path` segments like `["by_ref", "review:selected", ...]` to avoid splitting reference names containing dots):

- `status`, `task_count`, `route_count`
- `tasks`: final Task array including `spec`, `status`, `attempt`, `resolved_inputs`, and `outputs_value`
- `by_ref`, `by_id`: the same Task records indexed by stable `ref` or Task ID
- `counts`: per-node `total`, `completed`, and counts for states actually observed (unobserved states are omitted)
- `records`: latest committed business values keyed by record ID

State every expected outcome explicitly in `assertions`—the platform never infers expected behavior from prose descriptions, and an absence of thrown exceptions does **not** prove the Run completed (parameter rejections, missing refs, unhandled transitions, or waiting tasks simply remain in the final state unless asserted). Scenarios execute the declared entry and matching routes automatically; supply simulated reports for whichever business or flow-decision tasks are scheduled.

## Offline decision replay and regression eval suites

Use offline replay when iterating on a Loop's decision-node Skills, prompts, or local structure without paying to re-run external training jobs or risking live Runs. **The Agent drives the optimization loop** (curating cases, writing structured assertions, editing drafts, running replays, and analyzing diffs); the Loop detail page's `复盘与评测` tab (`Loop → Loop 库 → <Loop> → 复盘与评测`) serves as the read-only review board for diagnostic reports, eval history, field-level diffs, and saved cases.

Recommended Agent closed-loop workflow:

1. **Capture or review historical decision points** (`eval_cases` stay in the platform SQLite database and are never bundled into exported `.loop.zip` packages; users can also bookmark weak tasks in the Run page with「存为回归用例」and hand you `case_id`s):

```json
{"mode":"eval_cases","operation":"capture","run_id":"RUN_ID","task_id":"TASK_ID","name":"Round 3 convergence choice","notes":"Should switch method instead of repeating","tags":["regression"],"assertions":[{"message":"Must choose new method","test":{"op":"eq","args":[{"path":"candidate.outputs.decision.action"},"switch"]}}]}
```

Other `eval_cases` operations: `list` (`loop_id?`, `node_id?`, `tag?`), `read` (`case_id`), `update` (`case_id`, `name?`, `notes?`, `tags?`, `assertions?`, `extra_paths?`, `locked?`, `unlock?`), `delete` (`case_id`, `unlock?`), `list_runs` (`loop_id?`), and `read_run` (`eval_run_id`).

### Frozen (`locked`) eval cases and `draft_only` safety guardrails

- **Locking benchmark cases**: Pass `"locked": true` on `capture` (or later on `update`) to freeze a regression case's `assertions`, `name`, `notes`, `tags`, and `extra_paths`. Once `locked=true`, any `update` mutating those fields (or unsetting `locked`) and any `delete` fail with `Conflict` unless an authorized non-`draft_only` caller explicitly passes `"unlock": true`. Capturing new cases is always permitted.
- **Server-enforced `draft_only` execution scope**: Start a meta-optimization Run with `start_run(draft_only=true)` or declare `limits.draft_only: true` on the Loop (inherited automatically by child Runs and continuations). Dispatched Run Agents receive a Run-scoped tool endpoint (`/runs/<run_id>/executions/<token>/api/tools`) and bound caller credentials so both HTTP and NAS tool calls enforce the guardrail server-side:
  - **Allowed**: read tools, `edit_loop` draft edits, `check_loop(mode="validate"|"test"|"replay")`, and `check_loop(mode="eval_cases", operation="capture"|"list"|"read"|"list_runs"|"read_run")` (plus updating/deleting unlocked cases without `unlock=true`).
  - **Rejected with `Conflict`**: `manage_loop(action="publish"|"set_alias"|"delete_alias"|"archive"|"delete")`, and `check_loop(mode="eval_cases", operation="update"|"delete")` targeting a `locked` case or passing `unlock=true`.

2. **Run a current-version A/B baseline** (`evalrun-A`) against the saved cases before editing (reuse `evalrun-A` across draft iterations so you isolate your edit's net effect from model or environment drift):

```json
{"mode":"replay","key":"INSTALLED_KEY","tag":"regression","notes":"Baseline before Skill edit"}
```

3. **Edit the draft** (`edit_loop(action="copy", new_version=true)` + `put_node` / `put_asset`), and optionally verify the assembled prompt and sandboxed file summary at zero token cost with `dry_run: true`.

4. **Run isolated offline replay against baseline A and record why this revision was tested** (supply `baseline_eval_run_id` and a concise `notes` summary describing the draft change):

```json
{"mode":"replay","draft_id":"DRAFT_ID","tag":"regression","baseline_eval_run_id":"EVALRUN_A","notes":"Tighten hard-constraint checks and require rollback checkpoint on regression"}
```

**Replay targeting, file sandboxing, and isolation guarantees:**
- **Flexible target selectors:** Instead of `tag`, you can replay a single `case_id`, an explicit `case_ids` array, a `node_id`, or an ad-hoc `source_run_id` + `task_id`, and optionally pass `extra_paths` for any extra script-hardcoded local directories or files.
- **Automatic file snapshotting & write isolation:**
  - During normal local Agent runs, the platform automatically captures deduplicated `< 2 MiB` small-file snapshots across non-package `cwd`, local `shared_resources`, and context-referenced files (skipping `.git`, `.venv`, `.env`, and symlinks, while keeping `.venv` / `node_modules` runtime interpreters accessible without rewriting interpreter `argv`).
  - At replay time, the runner restores those snapshots (or pins Run A's live input snapshot across paired A/B runs for older cases) into a throwaway directory, copies `2 MiB–64 MiB` oversized inputs for write isolation, and symlinks only `> 64 MiB` weight files.
  - Candidate local scripts from your draft are overlaid **only** when the node command explicitly executes a local script (preserving historical repository source when an AI CLI inspects a target workspace).
  - Path prefixes are deterministically remapped before execution and unmapped when computing diffs, reporting all sandbox `file_changes` (including default `@package` directory writes) without mutating host files.
- **Stable assertion reference frames:** Assertions always evaluate in a deterministic frame (`baseline` / `historical_baseline` = historical case reference; `ab_baseline` / `ab_diff` = paired A/B reference), while each returned item's top-level `baseline` and `diff` reflect the active comparison baseline.
- **Side-effect boundaries:** Downstream tasks and platform notifications are intercepted and never executed; outbound network calls or hardcoded paths outside snapshotted directories remain governed by your local runtime environment.

5. **Read A/B diffs, critique qualitatively, and iterate:** Each replayed item returns `baseline` (Run A's candidate in A/B mode, or historical reference otherwise) vs. `candidate` (Run B), `historical_baseline`, structured `diff` (including `files_changed`), `regression` (`fixed` / `regressed` / `still_pass` / `still_fail` / `new_case`), `candidate.file_changes`, and `assertions` evaluated over `{baseline, historical_baseline, candidate, diff, contract_valid}`. Summarize which cases improved, which regressed, and why before asking the user to publish (`manage_loop(action="publish")`) or iterating on another draft revision.
