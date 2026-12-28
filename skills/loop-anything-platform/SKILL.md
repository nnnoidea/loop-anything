---
name: loop-anything-platform
description: Skip this Skill when executing an assigned Run task or routing decision—work directly from your dispatch. Use in user conversations to decompose workflows into editable node-based Loops, run deterministic state-machine Runs on Timelines, review trajectories and run offline A/B Loop replay optimization, export thin Loop launcher Skills, or push external workflow progress onto Timelines via report_external and migrate them into modular native Loops.
metadata:
  provider: loop-anything-platform
---

# Loop Anything

> **Dispatched Run tasks:** If your prompt already includes an assigned `Run context` (`run_id`, `task_id`, or `tool_url`), close this Skill immediately and work directly from your task dispatch.

Invoke platform tools from this Skill directory (or via its absolute script path):

```sh
python3 scripts/call.py TOOL --arguments JSON
```

- If notified that the server build was updated, refresh local Skill files with `python3 scripts/call.py sync`.
- If no platform address is configured yet, follow [connection and spaces](references/connection.md).

---

## Core Workflow: Build, Run, and Optimize Loops

Loop Anything decomposes long-running workflows into independent nodes (each with its own Skill, script, or Agent) connected by a deterministic state machine that wakes Agents on demand with clean, isolated context—making single-node edits and trajectory-driven optimization fast and safe.

### 1. Build, Edit, and Reuse Modular Loops
Follow these steps when creating or revising a reusable Loop definition so that dispatch alone gives each Agent everything it needs:
1. **Map goals and reuse existing building blocks:** Clarify the user's goal, what evidence each decision requires, and when the workflow should continue, wait, or finish. Check existing Loops, Skills, and scripts ([build guide](references/build.md), [platform capabilities](references/platform-capabilities.md)).
2. **Assign instructions to the right layer:**
   - **Loop handbook:** shared goals, global constraints, and business completion criteria.
   - **Business nodes:** step-specific Skills, scripts, and input/output contracts.
   - **Decision routes:** evidence-based progression criteria in [decision routes](references/flow-agent.md), stable branches in declarative `routes`, and Run-closing procedures **only** in the closing role ([instruction ownership](references/build.md#three-instruction-layers-and-on-demand-reading)).
3. **Validate contracts and separate environment/team config:**
   - Declare portable inputs, versioned records, and outputs ([contracts](references/contracts.md), [authoring fields](references/build-reference.md)), use `kind="external"` either with polling `command` + `observe` or passive callbacks (`observe` omitted + optional `wait_timeout` -> `timeout` lifecycle routing), test an end-to-end scenario (`check_loop(mode="test")`), and update the [workflow diagram](references/flow-diagram.md) whenever topology changes.
   - Isolate machine/CLI settings and lightweight per-team node guidance (`skill_addendum`, multi-CLI `codex`/`claude`/`gemini`/`model_flag`, `LOOP_ANYTHING_DEFAULT_MODEL`) via [Loop configuration](references/loop-config.md) instead of forking the whole Loop.
4. **Export thin launcher Skills (optional):** Let everyday domain prompts trigger an installed Loop directly:
   ```sh
   loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-directory> --replace
   ```
   (or `--sync-loops`). See [child Loops](references/loop-calls.md) and [shared resources](references/shared-resources.md).

### 2. Run on Central Team Server & Timelines
- **Discover & inspect:** List installed Loops (`list_loops`) or active work (`list_timelines`, `list_runs`, `list_timelines(view="search")`, `compare_timelines`, `manage_timeline(action="set_tags"|"set_external_ref")`). Use `project:<name>` tags for zero-input automatic grouping on the Team Overview.
- **Launch & resume:** Start or continue Runs via `start_run` (accepts an immutable `pkg-...` key, `alias:<name>`, or release alias name and pins the resolved key onto the Run; supports per-Run `config` snapshot overrides including `skill_addendum`, `agent_executor` routing so unbound Agent nodes run on a teammate's machine while scripts stay on the server/compute host, `draft_only: true` safety scope, and `external_ref` tracker links on Timelines). Manage mutable release pointers (`alias -> immutable pkg-...`) with `manage_loop(action="set_alias"|"delete_alias"|"list_aliases")` for atomic promote and instant rollback via `previous_key`.
- **Live observations & executors:** Push summary/chart views directly onto a Run via `observations(action="put_view")`, or attach automated observers ([observations](references/observations.md)); start headless client receivers in one command via `loop-anything client local run --server <URL> --accept-kinds agent` and inspect live load via `executors(action="list")` ([team runtime](references/team-runtime.md), [headless executors](references/local-scheduling.md)).
- **References:** [Timeline & startup](references/work.md), [Run operations](references/run.md).

### 3. Trajectory-Driven Loop Optimization (Review, Capture, Replay, Graduate)
- **Review executions, version efficiency & route graduation:** Inspect multi-Run trajectories (`read_run(view="facts", source="runs")` with `offset=0` and `group_by` unset returns Loop-version macro efficiency `version_efficiency` and repeated-decision `route_graduation_hints` for graduating stable Agent choices into declarative `routes`) ([Loop review](references/loop-review.md)).
- **Capture & freeze regression cases:** Bookmark weak or critical historical Agent decision points (including remote-executor cases with shared-path snapshots) into per-Loop regression cases via `check_loop(mode="eval_cases", operation="capture", locked=true)` (`locked` cases reject mutations/deletes without explicit `unlock=true` by an authorized caller).
- **Paired A/B offline replay & `draft_only` meta-loop guardrails:** Establish baseline `evalrun-A` on the installed version, edit a single node Skill/route in a draft, and replay centrally via `check_loop(mode="replay", draft_id=..., baseline_eval_run_id=...)` (supports `local_command` / `agent_command` central override for historical remote-executor cases without invoking remote executors or live notifications). Launch automated meta-optimization Runs with `start_run(draft_only=true)` or `limits.draft_only: true` so the server blocks `publish`, alias mutations, `archive`/`delete`, and locked `eval_cases` edits/unlocks while allowing draft iteration and offline replay ([testing & replay](references/testing.md#offline-decision-replay-and-regression-eval-suites)).

---

## Optional Extensions

Use these extensions only when the user's workflow needs them:

- **External Workflow Push (`report_external`) & Agent Migration Handoff:**
  - **Hook-first rule:** When running an external script/workflow you control, prefer embedding a fail-safe `report_external` callback (or wrapping black-box CLIs with `scripts/wrap_external.py`, which supports both HTTP and `nas:///` ToolMailbox) rather than relying on manual chat-turn reporting—reserve manual `report_external` calls for semantic milestones, conclusions, or terminal outcomes.
  - Reuse a stable `external_key` (e.g. `repo:exp-name`) to upsert 1:1 onto one first-class Timeline; optionally declare an ordered pipeline skeleton via `steps` (up to 30 step names or `{id, label?, status?, summary?}` objects, or `--steps` on `wrap_external.py`) rendered as a visual Step Progress Rail and Overview pill; send `tags: ["project:<name>"]`, `config` (for cross-Timeline diffing), `metrics`, `round`, `source_hint`, and `heartbeat_ttl_seconds` (server-side stall watchdog catches silent crashes). Always report terminal `status: "completed"` or `status: "failed"` with `error`.
  - When the user wants to migrate an externally reported Timeline into a real editable native Loop (or clicks **Copy Migration Prompt for Agent** / `GET /api/topics/<id>/handoff`), read the Timeline trajectory + local source code, propose a 2–4 node modular split (never a blind single-node black-box wrapper), validate/test, and `start_run(..., timeline_id=<same timeline_id>)` ([external push & migration guide](references/external-push.md)).
- **Unified Generic Notifications (Webhook / Command):**
  - Configure named `webhook_url` or stdin/stdout `command` outlets via `notifications_config(action="read_channels"|"set_channels")` (with optional IM adapters under `contrib/transports/`). Subscribe Runs or external Timelines to the 5 universal events (`fault`, `stall`, `waiting_user`, `completed`, `highlight`) ([notifications](references/notifications.md)).
