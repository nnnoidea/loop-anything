# Loop Anything

**English** · [简体中文](README.zh-CN.md) · [Local preview](#open-the-platform-locally) · [Install](docs/installation.md)

**Loop Anything turns long, complex Agent workflows into modular, editable Loops that every team can run, inspect, and continuously optimize.** Instead of stuffing an entire multi-stage research or engineering workflow into one mega-prompt or monolithic Skill, decompose it into independent nodes—each with its own Skill, script, or Agent—wired together by a deterministic state machine and triggered strictly on demand.

Every node executes with a clean, isolated context while the central platform persists business state, artifacts, and full execution trajectories. When a long job runs overnight, you can close your chat: the engine tracks progress, advances deterministic transitions automatically, wakes an Agent only when real judgment is required, and lets your team verify every subsequent Skill or routing change through trajectory-driven offline A/B replay.

![Platform workbench overview.](docs/images/workbench-overview.png)

*Screenshots use simulated data.*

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

- **Agents run on demand, never in polling loops:** Long-running commands, remote compute jobs (via polling `command` + `observe` or transport-agnostic passive `report_task` callbacks with optional `wait_timeout` -> `timeout` lifecycle routing), timers, and external events advance deterministically in the background. Agents wake only at declared judgment points with exact resolved inputs and evidence.
- **Live state-machine flow canvas:** Every Run renders a live flow canvas distinguishing solid deterministic `routes` from dashed on-demand `flow_agent` decision edges alongside per-task cards, outputs, and observations.
- **Graduate repeated Agent decisions into deterministic rules:** Start v1 with a routing Agent handling branches you are still figuring out. Once real Runs accumulate, inspect the **Loop Evolution** (`#rsi`) view—which surfaces version-over-version efficiency (`version_efficiency`) and automated `route_graduation_hints`—and promote consistent branches into declarative `routes` rules.
- **Persistent Timelines & cross-Timeline comparison:** A **Timeline** holds the objective, constraints, tags (auto-grouped by `project:*` in the Team Overview), optional external tracker link (`external_ref`), versioned business state, and results across sessions and Loop versions. Compare native Loop Runs and externally reported runs side by side with metric curves and automatic config/parameter diff highlighting (`#work/compare`).

![Two training cards in the Run view.](docs/images/run-workspace.png)

## Trajectory-driven offline A/B Loop optimization

Because every Run records exact node inputs, Timeline state, routing decisions, outputs, and content-addressed local small-file snapshots, you can improve Loops with the same rigor as shipping code:

1. **Review trajectories, version efficiency & graduation hints (`#rsi` & `read_run(view="facts")`):** Compare completion rate, rounds, retries, and wall time across Loop versions (`v1 → v2`) and review repeated Agent choices ready to graduate into deterministic rules.
2. **Capture & lock regression eval cases (`eval_cases`):** Bookmark failed or high-leverage historical Agent decision points directly from any Run into a per-Loop regression suite (`check_loop(mode="eval_cases", operation="capture", locked=true)`). Locked cases prevent accidental edits or deletion without explicit `unlock=true`, and eval cases + file snapshots stay private in the platform database (never bundled into exported `.loop.zip` packages).
3. **Run isolated paired A/B replays (`replay`) with `draft_only` guardrails & release aliases:** Establish a baseline (`evalrun-A`) on the installed version, edit a node Skill or decision route in a draft, and run `check_loop(mode="replay", draft_id=..., baseline_eval_run_id=...)` in a throwaway database and file sandbox (`#evals`). Automated meta-optimization Runs can opt into server-enforced `draft_only: true` (allowing draft edits, new eval captures, and replays while blocking publish, alias swaps, archive/delete, and locked case mutations). Once verified, publish an immutable version and atomically promote or roll back mutable **release aliases** (`manage_loop(action="set_alias")`) while in-flight Runs stay pinned to the version they started on.

## Central team server, headless executors & Agent-native external onboarding

Teams run **one central Loop Anything server** (`serve --space team`, over HTTP and/or a shared NAS `--team-dir`) that owns Loop packages, state machines, Timelines, and team trajectories:

- **Zero-install daily access for most teammates:** Share the portable `loop-anything-platform` Skill (pure Python 3.9+ stdlib `call.py`) and the central web workbench. Refresh on demand with `python3 scripts/call.py sync`.
- **Headless client executors (`client local`):** Teammates who want Agent nodes to run on their own devbox—or scripts to run on compute hosts—start a `client local` receiver (`accept_kinds: ["agent"]` + `spaces --agent-executor <ID>` or `start_run(agent_executor=...)`) while central offline replay evaluates captured team trajectories locally on the server.
- **Agent-native external workflow push & Migration Handoff:** Teams running their own scripts or Agents (training, eval suites, data pipelines, or batch jobs) connect with zero server-side directory polling or domain parsers:
  - **External Push onto first-class Timelines (`report_external` / `POST /api/external/report` / `wrap_external.py`):** External Agents (or fail-safe script callbacks / the zero-edit client CLI wrapper `scripts/wrap_external.py --steps`, supporting both HTTP and `nas:///` ToolMailbox) push structured rounds, optional Agent-declared `steps` skeletons (rendered as a visual Step Progress Rail and compact Overview progress pill), metrics, configs, and errors directly onto a `work_timelines` record keyed by `external_key`—immediately unlocking Team Overview sparklines, server-side heartbeat stall watchdogs, unified fault/stall alerts, and cross-Timeline config-diff comparison ([external-push.md](skills/loop-anything-platform/references/external-push.md)).
  - **Agent Migration Handoff (same Timeline):** Whenever an external workflow stabilizes or crashes repeatedly, click **Copy Migration Prompt for Agent** (`GET /api/topics/<id>/handoff`) to hand the accumulated trajectory context (observed stages, metric keys, config keys, failure modes, and the exact `timeline_id`) to the user's coding Agent, which inspects local source code, decomposes it into a modular 2–4 node Loop with deterministic retry/routing, and continues on the **exact same Timeline ID**.

## Focused architecture: Core vs. Extensions

Loop Anything stays intentionally lean—every module directly serves modular editable Loops, deterministic execution, team visibility, and trajectory optimization:

| Layer | Capabilities |
| --- | --- |
| **Core Platform** | Modular editable Loops, node contracts, `skill_addendum` & multi-CLI configuration · Deterministic state machine (`plans`, `routes`, `lifecycle`, `waits`, `flow_agent`, passive external callbacks + `wait_timeout`) · Persistent Timelines (`tags`, zero-input `project:*` grouping, `external_ref`), live Run state-machine canvas, observations & cross-Timeline config-diff comparison · Published Loop release aliases (atomic promote/rollback + Run version pinning) · Loop Evolution (`version_efficiency`, `route_graduation_hints`), frozen `locked` `eval_cases`, paired offline A/B `replay` & server-enforced `draft_only` guardrails · Central team server, headless client executors (`client local`) & Shared Resources |
| **Optional Extensions** | Agent-native External Push (`report_external`, `POST /api/external/report`, `wrap_external.py`) with Agent-declared `steps` skeleton & Step Progress Rail, heartbeat stall watchdog & Agent Migration Handoff · Single unified event-level notification pipeline (`fault`, `stall`, `waiting_user`, `completed`, `highlight`) over generic HTTP `webhook` or `command` transports (plus optional `contrib/transports/` IM scripts) · Opt-in per-Run fault recovery & independent SQLite `recovery-guardian` sidecar ([recovery-guardian.md](docs/recovery-guardian.md)) |

## Open the platform locally

Run this command from the repository root with Python 3.9 or later. Keep the terminal open while using the preview.

```sh
python3 -m loop_anything --db ./.loop-anything/preview/preview.db serve --demo --port 8877
```

Open the [local workbench](http://127.0.0.1:8877/#work/overview) or browse the [Loop library](http://127.0.0.1:8877/#loop_definitions).

To start tracking your own work, follow the installation guide to run `python3 install.py` and load the platform Skill into your agent. Use a local space for personal work, or connect to a central team space to share Loops, Timelines, and optimization trajectories with colleagues.

[Installation and upgrades](docs/installation.md) · [Workbench guide](docs/user-guide.md) · [Agent integration](docs/agent-integration.md) · [Platform Skill](skills/loop-anything-platform/SKILL.md) · [External push & migration handoff](skills/loop-anything-platform/references/external-push.md) · [Opt-in recovery & guardian](docs/recovery-guardian.md) · [Development](docs/development.md)
