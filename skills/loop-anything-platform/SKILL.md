---
name: loop-anything-platform
description: Skip this Skill when executing an assigned Run task or routing decision—work directly from your dispatch. Use in user conversations to build, edit, or validate a Loop on Loop Anything, export thin Loop launcher Skills, start or continue Runs and Timelines, coordinate shared team goals and composite release candidates, dispatch requests to named Agents, or configure local scheduled and conditional tasks.
metadata:
  provider: loop-anything-platform
---

# Loop Anything

> **Dispatched Run tasks:** If your prompt already contains an assigned `Run context` (`run_id`, `task_id`, or `tool_url`), close this Skill and work directly from your dispatch.

Call platform tools from this Skill directory (or via absolute path) with `python3 scripts/call.py TOOL --arguments JSON` (run `python3 scripts/call.py sync` when notified that the server build updated). See [connection and spaces](references/connection.md) when no platform address is configured yet.

## Operate Runs, Timelines, Collaboration, and Schedules

- **Start, continue, search, or compare Runs and Timelines:** Discover installed Loops (`list_loops`), search prior related explorations and compare metrics/decisions across Timelines (`list_timelines` with `view="search"`, `compare_timelines`, `manage_timeline` with `action="set_tags"`), inspect existing progress (`list_timelines`, `list_runs`), start or resume work (`start_run`, supporting per-Run `config` snapshot overrides, `agent_executor` routing for unbound Agent nodes, and `goal_id` linkage), or manage one-off conditional plans and monitors (`wait_for`, `manage_monitor`, `read_monitor`). Read [Timeline, startup, goals, monitors, and waits](references/work.md) and [Run operations](references/run.md).
- **Collaborative goals, blockers, and composite candidates:** Coordinate two-level team initiatives (`root goal -> items`), publish progress or deliverables from automated Runs, manual Timelines, or external companion directories, assemble lineage-tracked composite release candidates (`source_result_ids`), and open or close cross-item needs with the single `goals` tool (`action="list"|"read"|"save"|"publish"|"need"`). Read [collaborative goals](references/work.md#collaborative-goals-and-composite-candidates).
- **Observations, Loop reviews, and offline regression evals:** Attach live metric/summary observers or hot-update a running method with [observations](references/observations.md); review execution trajectories across Runs with [Loop review](references/loop-review.md); capture historical Agent decision points into reusable regression eval suites and replay Loop drafts offline with `check_loop(mode="eval_cases"|"replay")` ([testing](references/testing.md#offline-decision-replay-and-regression-eval-suites)).
- **Named-agent dispatch and local timers:** Send requests or follow-ups to local/remote named Agents via [dispatch](references/dispatch.md) and [named-agent setup](references/communication.md); manage personal timers, conditional polls, and lightweight receivers via [local scheduling](references/local-scheduling.md).

## Build, Verify, and Expose a Loop

Use this flow when designing or updating a reusable Loop definition. During a Run, the platform delivers the handbook, role instructions, inputs, evidence, output contract, and tool signatures with each task—author the Loop so that dispatch is self-sufficient.

1. Establish the user’s goal, decision evidence, and conditions for continuing, waiting, or finishing. Reuse existing Loops, Skills, and scripts where appropriate. Consult the [build guide](references/build.md) and [platform capabilities](references/platform-capabilities.md).
2. Keep shared goals, constraints, and business completion criteria in the Loop handbook. Bind step methods to their business nodes, evidence-based progression criteria to [decision routes](references/flow-agent.md), fixed transitions to declarative routes, and Run closure procedures solely to the role responsible for closure. See [instruction ownership and bindings](references/build.md#three-instruction-layers-and-on-demand-reading).
3. Define portable inputs, versioned records, and output ports ([contracts](references/contracts.md), [authoring fields and assets](references/build-reference.md)). Validate and test a representative path ([testing](references/testing.md)), maintain the [workflow diagram](references/flow-diagram.md) when structure changes, and separate machine-specific settings in [Loop configuration](references/loop-config.md).
4. When the user wants everyday business prompts to trigger an installed Loop directly without naming Loop Anything, export its thin launcher Skill with `loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-directory> --replace` (or `--sync-loops`). Consult [child Loops](references/loop-calls.md), [shared resources](references/shared-resources.md), or [notifications](references/notifications.md) as needed.
