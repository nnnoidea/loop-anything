# External Agent Push Protocol (`report_external`) & Native Loop Migration Handoff

External Agents running or authoring external Loops already know their exact stages, rounds, hyperparameters, metrics, and failure causes. Instead of server-side directory scraping or brittle probes, external workflows **push** structured telemetry directly onto first-class Loop Anything **Timelines** (`#work/timelines/<id>`), and upgrade to real modular native Loops via an **Agent Migration Handoff**.

## 1. Dual-Transport Entry Points

Every external report uses the **exact same JSON schema** over either transport:

1. **Platform Tool (`report_external`)** — works over both HTTP and air-gapped `nas:///` team mailboxes (`call.py report_external --wait 0 --arguments '{...}'`), auto-filling `owner` from your local profile.
2. **Zero-Dependency HTTP Endpoint (`POST /api/external/report`)** — direct JSON POST (`<= 256 KiB`, optional `Authorization: Bearer $LOOP_EXTERNAL_REPORT_TOKEN`), ideal for 10-line fail-safe callbacks inside training/eval scripts.

## 2. Canonical Push Schema

```json
{
  "external_key": "mm-rl/hardneg-v3",
  "report_id": "r2-complete",
  "title": "Multimodal HardNeg Experiment",
  "owner": "chen",
  "tags": ["project:multimodal-rl", "compare-set"],
  "external_ref": {"url": "https://github.com/org/mm-rl/issues/142", "label": "MM-RL #142"},
  "status": "running",
  "stage": "evaluate",
  "steps": [
    {"id": "prepare", "label": "Prepare", "status": "completed", "summary": "inputs ready"},
    {"id": "run", "label": "Run", "status": "completed"},
    {"id": "evaluate", "label": "Evaluate", "status": "running", "summary": "batch 3/5"},
    "archive"
  ],
  "heartbeat_ttl_seconds": 1800,
  "config": {"lr": 2e-5, "batch_size": 64, "sampling": "curriculum"},
  "primary_metric": {"name": "eval_score", "value": 0.842, "higher_is_better": true},
  "metrics": {"eval_score": 0.842},
  "round": {
    "id": "r2",
    "label": "Step 350",
    "step": 350,
    "status": "completed",
    "metrics": {"eval_score": 0.842},
    "config": {"lr": 2e-5, "sampling": "curriculum"},
    "summary": "Improved +0.027 over R1"
  },
  "summary": "Step 350/500 · eval_score=0.842",
  "error": null,
  "artifacts": [{"label": "checkpoint", "path": "/shared/exp/r2"}],
  "source_hint": {"cwd": "/work/mm-rl", "entrypoint": "python train.py"}
}
```

### Key Guarantees
- **1:1 `external_key` Upsert:** Reuses the exact same `timeline_id` even after Agent context compaction or script restarts; echoes `{timeline_id, external_key, web_url, compare_url, known_metrics, round_count, steps, step_progress}` on every response so metric names and step progress stay consistent.
- **Agent-Declared Step Skeleton (`steps`):** Optional ordered array of up to 30 step names (`["prepare", "run", "evaluate"]`) or objects (`{id, label?, status?, summary?}` with optional `status` in `pending|running|completed|failed|skipped`). Persisted on the Timeline and rendered as a visual Step Progress Rail on `#work/timelines/<id>`, compact progress pills on Overview cards, and directly inside Migration Handoff. Subsequent reports may omit `steps` and send only `stage` + `status`: the declared skeleton is preserved and step states auto-derive cleanly (matching `stage` takes the current run status, prior steps without explicit `status` infer `completed`, later steps stay `pending`; explicit per-step `status` always takes precedence). Partial `steps` object updates merge into the existing skeleton in place.
- **Retry Idempotency (`report_id`):** Identical replays return `duplicate: true` without duplicating chart points or Timeline entries.
- **Dead-Man's Switch Watchdog (`heartbeat_ttl_seconds`):** When `status="running"` goes silent past `heartbeat_ttl_seconds` (default 30 min; set `null` to disable), the platform transitions it to `stalled` and fires a `stall` alert via the unified notification pipeline. Send `{"external_key": "...", "heartbeat": true}` to refresh liveness without Timeline clutter.
- **Immediate Crash Alerts + Async Backoff Outbox:** Pushing `error` / `status="failed"` triggers an immediate `fault` alert (`debounce=0`) delivered asynchronously with `1m -> 5m -> 30m` retries.
- **Hook-First Reliability:** Do not rely on LLM memory to push per-step numbers—wire `report_external` into your training/eval script callback or wrap black-box CLIs with `scripts/wrap_external.py`, and use manual `report_external` calls for semantic milestones and decisions.

## 3. Zero-Code-Edit Wrapper for Black-Box CLIs (`wrap_external.py`)

For overnight jobs (`accelerate`, `pytest`, `sbatch`, etc.) without modifying code or granting server filesystem access:

```sh
python3 scripts/wrap_external.py \
  --url http://127.0.0.1:8877 \
  --key "eval/nightly-suite" \
  --title "Nightly Eval Suite" \
  --tag "project:eval-regression" \
  --steps "prepare,run,evaluate" \
  --metrics-file ./metrics.json \
  -- pytest -q
```

*(Supports `--url nas:///mounted/team-dir` for air-gapped compute clusters. Reporting errors never fail the wrapped process.)*

## 4. Upgrading to a Native Editable Loop (Agent Migration Handoff)

Once an external Timeline has accumulated real rounds, config variations, and pain points, fetch its structured Migration Handoff via `GET /api/topics/<timeline_id>/handoff` (or click **「✦ 复制迁移指令给 Agent」** on the Timeline page):

1. Read full trajectory (`read_timeline`, `read_timeline_data(collection="state")`), `list_loops`, and the local repository (`source_hint`).
2. Propose a clean 2–4 node modular split (deterministic compute/retry nodes + on-demand `flow_agent` judgment) and confirm with the user — never wrap the entire script in a single black-box node.
3. Author via `edit_loop` preserving `observed_metrics` names (so `#work/compare` curves stitch seamlessly) and abstracting `observed_config_keys` into `inputs` / `config.example.json`.
4. Validate (`check_loop(mode="validate")`) and test (`check_loop(mode="test")`).
5. Publish and call `start_run(..., timeline_id="<same_timeline_id>")` — any subsequent stray `report_external` push to that migrated Timeline is rejected with `409 Conflict` so native Runs remain the sole source of truth.
