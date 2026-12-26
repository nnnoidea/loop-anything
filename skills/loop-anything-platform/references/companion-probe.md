# External Loop Companion Probe Protocol (`topic_probe`) and L0 → L1 → L2 Migration

Use the companion extension to bring existing external scripts, training runs, eval suites, or batch pipelines onto the central team dashboard with zero upfront rewrite—then upgrade smoothly into editable, trajectory-optimizable native Loops without losing history.

## L0 → L1 → L2 Adoption Funnel

| Stage | What changes in your workflow | What you gain on Loop Anything |
| --- | --- | --- |
| **L0 · Read-only Companion** | Nothing (built-in `probes/` or domain-free fallback) or emit a lightweight `topic_status.json` / `probe_command` | Unified Team Overview (`#work/overview`) with sparklines & `project:*` grouping, cross-Timeline comparison with `config_diffs` (`#work/compare`), and unified `fault` / `stall` / `completed` / `highlight` alerts |
| **L1 · One-click Black-box Loop** | Click **Convert to L1 Loop** or call `manage_monitor(action="draft_loop", companion_id=...)` to wrap the existing script in `run_external` (with deterministic retry/resume lifecycle) + optional `review_and_decide` Agent node | Durable state machine, automatic failure retry, **exact same `timeline_id`** preserving all L0 history, native pause/resume, and **replayable Agent decision trajectories** |
| **L2 · Modular Editable Loop** | Incrementally split `run_external` into focused nodes (`data`, `train`, `eval`, `decide`, etc.) | Surgical single-node edits, clean per-node context, Agent-to-rule `routes` graduation (`#rsi`), and paired A/B offline `replay` optimization (`#evals`) |

---

## 4-Tier Domain-Free Probing Priority

The core runtime (`companion_watch.py` / `companion_probe.py`) contains **zero** domain-specific or vendor-IM heuristics. When inspecting a watched directory, it resolves telemetry in strict priority order:

1. **Manifest file in watched directory root**: `topic_status.json` or `.loop-anything-probe.json` (`<= 2 MiB`, non-symlink). Works on every server with zero subprocess execution.
2. **Explicit read-only `probe_command`**: passed via `manage_monitor(action="watch_dir"|"subscribe_dir", probe_command=[...])`, executed with `cwd=<watched_dir>`, printing valid JSON (`<= 2 MiB`) to stdout within 15 seconds. *(Security: remote HTTP callers require `LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1` on the central server.)*
3. **Built-in pluggable `probes/` registry (`probes/registry.json`)**: Auto-matches common team workflows out of the box (disable via `disable_builtin_probes=true` or pin via `probe_plugin="<id>"`):
   - `hf_trainer` (`probes/hf_trainer.py`) — matches `trainer_state.json`, emits step progress & eval metric curve.
   - `pytest_eval` (`probes/pytest_eval.py`) — matches `eval_summary.json` / `report.json` / `junit.xml`, emits `pass_rate`, failure incidents, and highlight events when beating baseline.
   - `batch_log` (`probes/batch_log.py`) — matches `progress.json` / `job_status.json`, emits processed completion percentage, throughput, and failure counts.
4. **Domain-free fallback**: Scans recent `*.log` tails for generic runtime error patterns (`Traceback`, `ERROR`, `FATAL`, `Exception`, `Out of memory`), reads top-level numeric fields from `metrics.json` / `summary.json`, and detects filesystem stalls via `mtime`.

---

## Canonical Telemetry Schema (`schema_version: 1`)

```json
{
  "schema_version": "1",
  "title": "Nightly Eval Suite",
  "owner": "alice",
  "status": "running",
  "headline": "48/50 passed · pass_rate=96.0%",
  "primary_metric": {
    "name": "pass_rate",
    "value": 96.0,
    "higher_is_better": true
  },
  "rounds": [
    {
      "id": "r0",
      "label": "Baseline",
      "parent_id": null,
      "status": "completed",
      "metric": 92.0,
      "config": {"batch_size": 32, "timeout": 120}
    },
    {
      "id": "r1",
      "label": "Candidate",
      "parent_id": "r0",
      "status": "completed",
      "metric": 96.0,
      "config": {"batch_size": 64, "timeout": 120}
    }
  ],
  "edges": [
    {"from": "r0", "to": "r1", "label": "tuned batch size"}
  ],
  "incidents": [
    {
      "key": "latency-p99",
      "kind": "fault",
      "summary": "test_latency exceeded 120ms threshold",
      "resume_hint": "pytest -k test_latency --lf"
    }
  ],
  "events": [
    {
      "key": "beat-baseline-r1",
      "kind": "highlight",
      "summary": "pass_rate improved from 92.0% to 96.0%"
    }
  ],
  "artifacts": [
    {"label": "junit_report", "path": "/shared/eval/r1/junit.xml", "kind": "report"}
  ],
  "entry_command": ["python3", "run_suite.py"],
  "resume_command": ["python3", "run_suite.py", "--resume"]
}
```

### Field Notes
- `status`: normalized across `running`, `completed`, `failed`, `stalled`, `pending` (common aliases like `done`, `ok`, `error`, `active` normalize automatically).
- `primary_metric`: `{name, value, higher_is_better?}`; surfaced in Team Overview pills and cross-Timeline comparison.
- `rounds`: builds the canonical step graph, sparkline series, and `config_summary` used by cross-Timeline `config_diffs`.
- `incidents` / `events`: feed directly into the single unified notification pipeline (`fault`, `stall`, `completed`, `highlight`).
- `entry_command` / `resume_command` (optional): default commands used when generating an L1 Loop draft via `draft_loop`.

---

## Registering a Companion Watch and Upgrading to L1

### 1. Watch an external directory (L0)

```sh
python3 scripts/call.py manage_monitor --arguments '{
  "action": "watch_dir",
  "path": "/shared/team/nightly-eval",
  "tags": ["project:eval-regression"],
  "external_ref": {"url": "https://github.com/org/repo/issues/42", "label": "ISSUE-42"}
}'
```

### 2. Upgrade to an editable L1 Loop draft (preserving Timeline ID)

```sh
python3 scripts/call.py manage_monitor --arguments '{
  "action": "draft_loop",
  "companion_id": "companion-...",
  "max_retries": 2,
  "include_review": true
}'
```

- Creates a validated draft with:
  - `run_external` (`kind="command"` wrapping `entry_command` or auto-detected script in `cwd=<watched_dir>`), wired with a deterministic retry lifecycle (`attempt <= max_retries -> retry`, `attempt > max_retries -> fault`) plus an optional `resume_script` candidate when `resume_command` is detected;
  - `review_and_decide` (`kind="agent"`, optional) triggered on `completed` or `fault` to diagnose outcomes and schedule next rounds.
- Returns the existing `timeline_id` alongside `draft_id` and `revision` so publishing and calling `start_run(..., timeline_id=<same_id>)` preserves 100% of prior L0 snapshots on the same Timeline.
