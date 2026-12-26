---
name: loop-anything-platform
description: Skip this Skill when executing an assigned Run task or routing decision—work directly from your dispatch. Use in user conversations to decompose workflows into editable node-based Loops, run deterministic state-machine Runs on Timelines, review trajectories and run offline A/B Loop replay optimization, export thin Loop launcher Skills, or use optional extensions (external companion probes & L0->L1 Loop migration, collaborative goals, named-agent dispatch, and local schedules).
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
   - Declare portable inputs, versioned records, and outputs ([contracts](references/contracts.md), [authoring fields](references/build-reference.md)), test an end-to-end scenario (`check_loop(mode="test")`), and update the [workflow diagram](references/flow-diagram.md) whenever topology changes.
   - Isolate machine/CLI settings and lightweight per-team node guidance (`skill_addendum`, multi-CLI `codex`/`claude`/`gemini`/`model_flag`, `LOOP_ANYTHING_DEFAULT_MODEL`) via [Loop configuration](references/loop-config.md) instead of forking the whole Loop.
4. **Export thin launcher Skills (optional):** Let everyday domain prompts trigger an installed Loop directly:
   ```sh
   loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-directory> --replace
   ```
   (or `--sync-loops`). See [child Loops](references/loop-calls.md) and [shared resources](references/shared-resources.md) (including optional `MemoryProvider` extension hooks).

### 2. Run on Central Team Server & Timelines
- **Discover & inspect:** List installed Loops (`list_loops`) or active work (`list_timelines`, `list_runs`, `list_timelines(view="search")`, `compare_timelines`, `manage_timeline(action="set_tags")`).
- **Launch & resume:** Start or continue Runs via `start_run` (supports per-Run `config` snapshot overrides including `skill_addendum`, `agent_executor` routing so unbound Agent nodes run on a teammate's machine while data/training scripts stay on the server/cluster, `pre_burn_gate` 15m pre-GPU soft gates, and `goal_id` linkage).
- **Live observations:** Attach metric/summary observers or hot-swap a running method ([observations](references/observations.md)).
- **References:** [Timeline & startup](references/work.md), [Run operations](references/run.md), [team runtime](references/team-runtime.md).

### 3. Trajectory-Driven Loop Optimization (Review, Capture, Replay, Graduate)
- **Review executions & version efficiency:** Inspect multi-Run trajectories (`read_run(view="facts", source="runs")` with `offset=0` and `group_by` unset returns Loop-version macro efficiency `version_efficiency` and repeated-decision `route_graduation_hints` for graduating stable Agent choices into declarative `routes`) ([Loop review](references/loop-review.md)).
- **Capture regression cases:** Freeze weak or critical historical Agent decision points (including remote-executor cases with shared-path snapshots) into per-Loop regression cases via `check_loop(mode="eval_cases", operation="capture")`.
- **Paired A/B offline replay:** Establish baseline `evalrun-A` on the installed version, edit a single node Skill/route in a draft, and replay centrally via `check_loop(mode="replay", draft_id=..., baseline_eval_run_id=...)` (supports `local_command` / `agent_command` central override for historical remote-executor cases without ever invoking remote executors or live notifications) ([testing & replay](references/testing.md#offline-decision-replay-and-regression-eval-suites)).

---

## Optional Extensions

Use these extensions only when the user's workflow needs them:

- **External Loop Companion & L0 → L1 → L2 Migration:**
  - Watch external read-only local/NAS experiment directories via `manage_monitor(action="watch_dir"|"subscribe_dir"|"incident_action"|"sync_dir"|"analyze_dir"|"unwatch_dir")` and `read_monitor(view="companions")`. Prefer the standardized `topic_status.json` / `probe_command` protocol over custom heuristics, and upgrade watched directories into editable L1 Loop drafts via `manage_monitor(action="draft_loop")` ([companion probe & L0->L1 guide](references/companion-probe.md)).
- **Feishu Private Outlet Binding & `[ref:...]` 3-Command Reply Loop:**
  - When a user sends **「绑定」** or **「绑定 <署名>」** (e.g. `绑定 张三` on a shared central-machine Bot) in Feishu, call `manage_timeline(action="bind_chat")`—passing `owner="<署名>"` explicitly whenever specified so it overrides the machine's default `profile.user_name` and binds that private DM directly to `<署名>` (`conversation:<binding_id>`).
  - When a user replies to a lockscreen alert card (`[ref:...]`), handle the 3-command closed loop (**① Native Run ONLY:** `暂停 / 放行 / 改参`; **② Universal:** `查日志` bottom-of-stack 50 lines + rerun command written back to diagnosis; **③ Alert control:** `休眠 / 静默 6h / 阈值改 Xm`—never claim to pause host processes for external read-only companion directories) ([monitoring](references/monitoring.md), [notifications](references/notifications.md)).
- **Shared Team Goals & Composite Release Candidates:**
  - Coordinate two-level team initiatives (`root goal -> items`), publish deliverables, assemble lineage-tracked composite release candidates (`source_result_ids`), and track blockers via `goals(action="list"|"read"|"save"|"publish"|"need")` ([collaborative goals](references/work.md#collaborative-goals-and-composite-candidates)).
- **Named-Agent Dispatch, Conditional Waits & Local Scheduling:**
  - Send tasks or follow-ups to named Agents ([dispatch](references/dispatch.md), [named-agent setup](references/communication.md)), persist conditional waits (`wait_for`), or manage local timers and lightweight receivers ([local scheduling](references/local-scheduling.md)).
