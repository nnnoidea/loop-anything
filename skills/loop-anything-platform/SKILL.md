---
name: loop-anything-platform
description: Skip this Skill when executing an assigned Run task or routing decision—work directly from your dispatch. Use in user conversations to design, edit, or validate a Loop on Loop Anything, export thin Loop launcher Skills, start or resume Runs and Timelines, coordinate shared team goals and composite release candidates, dispatch work to named Agents, or manage local scheduled and conditional tasks.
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

## Operate Runs, Timelines, Collaboration, and Schedules

- **Runs and Timelines:**
  - *Discover & inspect:* List installed Loops (`list_loops`) or check active work (`list_timelines`, `list_runs`).
  - *Search & compare history:* Search related prior explorations and compare metrics or decisions across Timelines (`list_timelines` with `view="search"`, `compare_timelines`, `manage_timeline` with `action="set_tags"`).
  - *Launch, resume & monitor:* Start or continue execution via `start_run` (supports per-Run `config` snapshot overrides, `agent_executor` routing for unbound Agent nodes, `pre_burn_gate` 15m pre-GPU soft gates, and `goal_id` linkage), watch external read-only experiment folders (`manage_monitor` with `action="watch_dir"|"subscribe_dir"|"incident_action"`, `read_monitor` with `view="companions"`), bind Feishu private outlets via `manage_timeline(action="bind_chat"|"subscribe")`, or set up conditional waits (`wait_for`).
  - *Feishu binding (`绑定` / `绑定 <署名>`) & `[ref:...]` 3-command reply loop:* When a user sends **「绑定」** or **「绑定 <署名>」** (e.g. `绑定 张三` on a shared central-machine Bot) in Feishu, call `manage_timeline(action="bind_chat")`—passing `owner="<署名>"` explicitly whenever the user specifies their name so it overrides the machine's default `profile.user_name` and binds that private DM directly to `<署名>` (`conversation:<binding_id>`). When a user replies to a lockscreen alert card (`[ref:...]`), handle the 3-command closed loop (**① Native Run ONLY:** `暂停 / 放行 / 改参`; **② Universal:** `查日志` bottom-of-stack 50 lines + rerun command written back to diagnosis; **③ Alert control:** `休眠 / 静默 6h / 阈值改 Xm`—never claim to pause host processes for external read-only companion directories).
  - *References:* [Timeline, startup, goals, monitors, and waits](references/work.md), [Run operations](references/run.md), [topic monitoring & Feishu 3-command loop](references/monitoring.md), and [notifications](references/notifications.md).
- **Shared team goals & composite candidates:**
  - Coordinate two-level team initiatives (`root goal -> items`), publish progress or deliverables (from automated Runs, manual Timelines, or external companion folders), assemble lineage-tracked composite release candidates (`source_result_ids`), and open or resolve cross-item blockers using the unified `goals` tool (`action="list"|"read"|"save"|"publish"|"need"`).
  - *Reference:* [collaborative goals](references/work.md#collaborative-goals-and-composite-candidates).
- **Live observations, Loop reviews, and offline regression evals:**
  - Attach live metric/summary observers or hot-swap a running method ([observations](references/observations.md)).
  - Inspect execution trajectories across Runs ([Loop review](references/loop-review.md)).
  - Capture historical Agent decision points into reusable regression suites and replay Loop drafts offline via `check_loop(mode="eval_cases"|"replay")` ([testing](references/testing.md#offline-decision-replay-and-regression-eval-suites)).
- **Named-agent dispatch and local scheduling:**
  - Send tasks or follow-ups to local or remote named Agents ([dispatch](references/dispatch.md), [named-agent setup](references/communication.md)).
  - Manage personal timers, conditional script polls, and lightweight execution receivers ([local scheduling](references/local-scheduling.md)).

## Build, Verify, and Expose a Loop

Follow these four steps when creating or revising a reusable Loop definition. During a Run, the platform dispatches each task with the Loop handbook, role instructions, resolved inputs, evidence, output contract, and tool signatures—author your Loop so that dispatch alone gives each Agent everything it needs to start working:

1. **Map goals and reuse existing building blocks:** Clarify the user's goal, what evidence each decision requires, and when the workflow should continue, wait, or finish. Check existing Loops, Skills, and scripts for reusable logic, consulting the [build guide](references/build.md) and [platform capabilities](references/platform-capabilities.md).
2. **Assign instructions to the right layer:**
   - Put shared goals, global constraints, and business completion criteria in the **Loop handbook**.
   - Bind step-specific methods to their **business nodes**.
   - Put evidence-based progression criteria in **[decision routes](references/flow-agent.md)**, fixed transitions in **declarative routes**, and Run-closing procedures **only in the role responsible for closure**.
   - See [instruction ownership and bindings](references/build.md#three-instruction-layers-and-on-demand-reading).
3. **Define contracts, test a real path, and separate environment config:**
   - Declare portable inputs, versioned records, and output ports ([contracts](references/contracts.md), [authoring fields and assets](references/build-reference.md)).
   - Validate and test a representative end-to-end path ([testing](references/testing.md)), update the [workflow diagram](references/flow-diagram.md) whenever nodes or branches change, and keep machine-specific settings isolated via [Loop configuration](references/loop-config.md).
4. **Export thin launcher Skills (optional):** When the user wants everyday domain prompts to trigger an installed Loop directly without mentioning Loop Anything, export a thin launcher Skill via:
   ```sh
   loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-directory> --replace
   ```
   (or pass `--sync-loops`). See [child Loops](references/loop-calls.md), [shared resources](references/shared-resources.md), or [notifications](references/notifications.md) for specialized capabilities.
