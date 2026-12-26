# Loop Anything

**English** · [简体中文](README.zh-CN.md) · [Local preview](#open-the-platform-locally) · [Install](docs/installation.md)

**Loop Anything turns long, complex Agent workflows into modular, editable Loops that every team can run, inspect, and continuously optimize.** Instead of stuffing an entire multi-stage research or engineering workflow into one mega-prompt or monolithic Skill, decompose it into independent nodes—each with its own Skill, script, or Agent—wired together by a deterministic state machine and triggered strictly on demand.

Every node executes with a clean, isolated context while the central platform persists business state, artifacts, and full execution trajectories. When a training job runs overnight, you can close your chat: the engine tracks progress, advances deterministic transitions automatically, wakes an Agent only when real judgment is required, and lets your team verify every subsequent Skill or routing change through trajectory-driven offline A/B replay.

![The platform workbench shows interview analysis and a model experiment in progress, last week’s evaluation summary completed, and team requests alongside items needing attention.](docs/images/workbench-overview.png)

*The workbench, Run, and needs board screenshots use simulated data.*

## Decompose long Loops for surgical editability & clean context

A monolithic workflow Skill mixes three different concerns: global constraints, step-by-step execution methods, and next-step routing policy. As the workflow grows, every Agent turn drags irrelevant instructions into its context window and changing one step risks breaking everything else.

Loop Anything splits instructions across three explicit layers:

- **Loop handbook:** Shared objectives, cross-node constraints, and completion criteria.
- **Node Skills & scripts:** Each business node owns its own inputs, output contract, and method, receiving only the context relevant to its step at dispatch—keeping every Agent turn clean and focused.
- **Decision routes:** Situational progression criteria live on the exact decision points that need judgment, separate from deterministic transitions.

These diagrams were saved when **Auto Research** and its **Debate** variant were built. Follow the research decision near the top: on the left it schedules an experiment directly; on the right it inserts an independent review node with three explicit outcomes (*accept*, *revise*, *hold*) while reusing the exact data, training, prediction, and evaluation nodes untouched. Selecting any node in the workbench reveals its responsibility, contracts, inputs, and outputs. [See the node detail view](docs/images/loop-editor.png)

| Auto Research | Auto Research · Debate |
| --- | --- |
| [![Original Auto Research diagram. The research decision schedules an experiment directly. Evaluation provides evidence for a follow-up decision.](docs/images/auto-research-flow.png)](docs/images/auto-research-flow.png) | [![Original Debate diagram. A proposed experiment goes to review. Accept schedules it, revise sends feedback to the proposer, and hold records the reason for deferral.](docs/images/auto-research-debate-flow.png)](docs/images/auto-research-debate-flow.png) |

Loops stay portable across teams and tools: bring your own Agent CLI (`codex`, `claude`, `gemini`, or any custom CLI via `model_flag`), control default models via `LOOP_ANYTHING_DEFAULT_MODEL` or recipient config without hardcoding, and tailor a shared Loop skeleton to a specific project via lightweight per-node `skill_addendum` overrides—without forking the workflow definition.

## Deterministic state machine & Agent-to-rule graduation

The platform engine owns scheduling, dependency readiness, retries, durable waits, and restart recovery:

- **Agents run on demand, never in polling loops:** Long-running commands, remote compute jobs, timers, and external events advance deterministically in the background. Agents wake only at declared judgment points with exact resolved inputs and evidence.
- **Graduate repeated Agent decisions into deterministic rules:** Start v1 with a routing Agent handling branches you are still figuring out. Once real Runs accumulate, inspect the recorded decision trajectories and promote consistent, repeated branches into declarative `routes` rules—cutting latency, token cost, and variance while reserving Agents for decisions that genuinely require judgment.
- **Persistent Timelines & resumable Runs:** A **Timeline** holds the objective, constraints, versioned business state, and results across sessions and Loop versions; a **Run** tracks one concrete execution with live task cards and full provenance. A teammate or another Agent can pick up right where the last session left off—even when switching to a newer Loop version.

![Two training cards in the Run view. The baseline is complete and the candidate is on epoch 3 of 8. Each card shows its own research question.](docs/images/run-workspace.png)

Task cards surface fields declared by the workflow author. Here, two cards share the same training node while their `question` and live progress distinguish the baseline from a harder-negative-sample trial.

## Trajectory-driven offline A/B Loop optimization

Because every Run records exact node inputs, Timeline state, routing decisions, outputs, and content-addressed local small-file snapshots, you can improve Loops with the same rigor as shipping code:

1. **Review real trajectories & version efficiency (`loop-review` & Run facts):** Inspect execution attempts, tool receipts, retries, wall time, and Loop-version efficiency summaries across Runs—including automated hints surfacing repeated Agent decisions ready to graduate into deterministic rules.
2. **Capture regression eval cases (`eval_cases`):** Bookmark failed or high-leverage historical Agent decision points directly from any Run into a per-Loop regression suite (`check_loop(mode="eval_cases", operation="capture")`). Eval cases and file snapshots stay private in the platform database and are never bundled into exported `.loop.zip` packages.
3. **Run isolated paired A/B replays (`replay`):** Establish a baseline (`evalrun-A`) on the installed version, edit a node Skill or decision route in a draft, and run `check_loop(mode="replay", draft_id=..., baseline_eval_run_id=...)` in a throwaway database and file sandbox. Downstream jobs and external notifications are intercepted—giving you reproducible field-level diffs, file-change reports, and deterministic assertion results before publishing to the team.

## Central team server, lightweight clients & L0 → L1 → L2 adoption

Teams run **one central Loop Anything server** (`serve --space team`, exposed over HTTP and/or a shared NAS `--team-dir`) that owns Loop packages, state machines, Timelines, and team trajectories:

- **Zero-install daily access for most teammates:** Share the portable `loop-anything-platform` Skill (pure Python 3.9+ stdlib `call.py`) and the central web workbench. When the server updates, teammates refresh on demand with `python3 scripts/call.py sync`.
- **Lightweight client executors (`receiver`):** Teammates who want Agent nodes to run on their own devbox—or scripts to run on cluster hosts—start a `client local` executor (using `spaces --agent-executor` or `start_run(agent_executor=...)` to route unbound Agent nodes locally while cluster scripts stay on compute machines). Central offline replay can still evaluate captured team trajectories locally on the server.
- **L0 → L1 → L2 onboarding funnel for existing external Loops:** Teams with existing training scripts or ad-hoc experiment folders can onboard incrementally with zero rewrite up front:
  - **L0 — Read-only Companion:** Attach an existing local or NAS experiment directory using the standard telemetry probe protocol ([companion-probe.md](skills/loop-anything-platform/references/companion-probe.md)) or automatic read-only scanning to get unified Timeline tracking, cross-experiment comparison, and anomaly alerts without touching running jobs.
  - **L1 — Black-box Loop Draft:** Generate a valid editable Loop draft directly from a watched directory—wrapping the external job as one execution node plus a downstream Agent review/decision node—so the workflow enters the state machine and immediately starts capturing replayable trajectories.
  - **L2 — Decomposed & Continuously Optimized Loop:** Split high-leverage stages into independent nodes with isolated Skills, graduate stable decisions into deterministic rules, and iterate continuously via offline A/B replay.

## Layered architecture: Core vs. Extensions

Loop Anything separates its essential Loop runtime from optional team-collaboration and monitoring extensions:

| Layer | Capabilities |
| --- | --- |
| **Core Platform** | Editable modular Loops, node contracts & multi-CLI configuration · Deterministic state machine (`plans`, `routes`, `lifecycle`, `waits`, `flow_agent`) · Persistent Timelines, Runs & live observations · Trajectory review, version metrics & offline A/B replay (`eval_cases`, `replay`) · Central team server & client executors |
| **Optional Extensions** | External Read-Only Companion & L0→L1→L2 upgrade funnel · Shared team collaborative goals, composite candidates & needs board · Cross-machine named-agent communication & chat-bridge alerts (e.g., `cc-connect` / Feishu) · Standalone local scheduling & conditional session waits |

### Extension spotlight: Collaborative goals & needs board

When a team divides a larger initiative across multiple Timelines (automated Loops, manual notes, or L0 external companion directories), track the shared objective, deliverables, and cross-team blockers under a two-level **collaborative goal**—even on projects without a code repository.

![The needs board for one goal. An open request asks for examples of false matches. Two requests track specific model outputs, one reported and one pending.](docs/images/goal-needs.png)

Post open requests or upstream artifact dependencies on the goal’s **needs board**, assemble lineage-tracked composite release candidates from sub-item results, and optionally route alerts to team chat channels.

## Open the platform locally

Run this command from the repository root with Python 3.9 or later. Keep the terminal open while using the preview.

```sh
python3 -m loop_anything --db ./.loop-anything/preview/preview.db serve --demo --port 8877
```

Open the [local workbench](http://127.0.0.1:8877/#work/overview). A fresh preview starts with an empty workbench. The [Loop library](http://127.0.0.1:8877/#loop_definitions) includes simulated workflows you can explore.

To start tracking your own work, follow the installation guide to run `python3 install.py` and load the platform Skill into your agent. Use a local space for personal work, or connect to a central team space to share Loops, trajectories, and goals with colleagues.

[Installation and upgrades](docs/installation.md) · [Workbench guide](docs/user-guide.md) · [Agent integration](docs/agent-integration.md) · [Platform Skill](skills/loop-anything-platform/SKILL.md) · [Companion probe protocol](skills/loop-anything-platform/references/companion-probe.md) · [Development](docs/development.md)
