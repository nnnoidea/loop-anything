# External Loop Companion Probe Protocol (`topic_probe`) and L0 → L1 → L2 Migration

Use the companion extension to bring existing external Loops or training directories onto the central team dashboard with zero invasive rewrites—then upgrade smoothly into editable, trajectory-optimizable native Loops.

## L0 → L1 → L2 Adoption Funnel

| Stage | What changes in your workflow | What you gain on Loop Anything |
| --- | --- | --- |
| **L0 · Read-only Companion** | Nothing (heuristic fallback) or drop a lightweight `topic_status.json` / 50-line read-only `probe_command` | Unified team dashboard (`topic_view`), round/metric graph, anti-storm P0 alerts (`topic_alerts`), Feishu log inspection (`查日志`) |
| **L1 · Black-box Managed Loop** | Call `manage_monitor(action="draft_loop", companion_id=...)` to wrap the existing script in `run_external` + attach an upstream/downstream `review_and_decide` Agent node | Durable state machine, Timeline persistence, native pause/resume/parameter edits, and **replayable Agent decision trajectories** |
| **L2 · Modular Editable Loop** | Incrementally split `run_external` into `data`, `train`, `predict`, `eval`, and `decision` nodes | Surgical single-node edits, clean per-node context, Agent-to-rule `routes` graduation, and paired A/B offline `replay` optimization |

---

## Standardized `topic_probe` Telemetry Contract (Schema v1)

When `companion_watch.inspect_directory` scans a watched directory, it checks standardized probe sources **first** before falling back to heuristic directory scanning:

1. **Registered read-only `probe_command`** (passed via `manage_monitor(action="watch_dir"|"subscribe_dir", probe_command=[...])`): executed with `cwd=<watched_dir>`, must print valid JSON (`<= 2 MiB`) to stdout within 15 seconds. *(Security: remote HTTP callers require `LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1` on the central server; manifest files work without executing server commands.)*
2. **Manifest file in watched directory root**: `topic_status.json` or `.loop-anything-probe.json` (`<= 2 MiB`, non-symlink).

Let your own coding Agent read your external experiment directory and this schema to emit `topic_status.json` (or a small read-only `probe.py`) in minutes—never hardcode team-specific directory layouts inside platform source code.

### Canonical JSON Schema

```json
{
  "schema_version": "1",
  "title": "Multimodal Safety Model",
  "owner": "alice",
  "status": "running",
  "headline": "2/3 rounds completed · best macro_f1=0.865",
  "primary_metric": {
    "name": "macro_f1",
    "value": 0.865,
    "higher_is_better": true
  },
  "rounds": [
    {
      "id": "r0",
      "label": "Baseline",
      "parent_id": null,
      "status": "completed",
      "metric": 0.781,
      "output_path": "/shared/exp/r0/ckpt",
      "recipe": {"lr": "2e-5", "sampling": "uniform"}
    },
    {
      "id": "r1",
      "label": "HardNeg",
      "parent_id": "r0",
      "status": "completed",
      "metric": 0.865,
      "output_path": "/shared/exp/r1/ckpt",
      "recipe": {"lr": "1e-5", "sampling": "hard_negative"}
    }
  ],
  "edges": [
    {"from": "r0", "to": "r1", "label": "hard negatives"}
  ],
  "incidents": [
    {
      "key": "oom-r2",
      "kind": "error",
      "summary": "CUDA OOM on batch size 64",
      "rerun_hint": "bash run.sh --bsz 32"
    }
  ],
  "artifacts": [
    {"label": "best_ckpt", "path": "/shared/exp/r1/ckpt", "kind": "champion"}
  ],
  "entry_command": ["python3", "run_external_loop.py"]
}
```

### Field Notes
- `status`: one of `running`, `completed`, `failed`, `stalled`, `degraded`, `regressed`, `incomplete`, `waiting_primary`, `prepared`, `configured`, `pending` (common aliases such as `done`, `success`, `error`, `active` are normalized automatically).
- `primary_metric`: `{name, value, higher_is_better?}`; if `higher_is_better` is omitted, metric names containing `loss`, `error`, `wer`, `cer`, `perplexity`, or `latency` default to lower-is-better.
- `rounds`: each entry builds a node in the canonical research graph; setting `parent_id` automatically adds a causal edge.
- `incidents`: surfaced directly into core `topic_alerts` P0 deduplication and lockscreen cards (`incident:probe:<key>`).
- `entry_command` (optional): argv array used as the default command when upgrading from L0 to L1 via `draft_loop`.

---

## Registering a Probe and Upgrading to an L1 Loop Draft

### 1. Watch an external directory with a probe command (L0)

```sh
python3 scripts/call.py manage_monitor --arguments '{
  "action": "watch_dir",
  "path": "/shared/team/my_external_exp",
  "probe_command": ["python3", "probe.py"]
}'
```

*(If the directory already writes `topic_status.json` or `.loop-anything-probe.json`, omit `probe_command`—`watch_dir` detects the manifest automatically.)*

### 2. Generate a valid editable L1 Loop draft (L0 → L1)

```sh
python3 scripts/call.py manage_monitor --arguments '{
  "action": "draft_loop",
  "companion_id": "companion-...",
  "loop_name": "My External Study (L1)"
}'
```

- Creates a validated two-node draft in the platform store:
  - `run_external` (`kind="command"` wrapping your `entry_command` or detected script in `cwd=<watched_dir>`), wired with declarative `completed` and `failed` routes;
  - `review_and_decide` (`kind="agent"` decision/review node capturing structured decisions into Timeline).
- Optional overrides: `command` (argv override for `run_external`), `agent_command` (argv for `review_and_decide`), and `node_skill` (custom review instructions).
- Inspect or customize with `read_loop` / `edit_loop`, publish via `manage_loop(action="publish")`, and begin capturing trajectories for offline A/B `replay`.
