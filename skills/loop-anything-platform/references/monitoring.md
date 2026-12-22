# Unified topic monitoring, Feishu binding, and 3-command closed loop

Loop Anything treats both **managed native Loop Runs** and **external read-only watched experiment directories** (`companions`) as unified research topics backed by a Timeline (`#work/timelines/<timeline_id>`), sharing one outlet pool, one 2-preset subscription model, and one daily `09:30` cross-topic morning digest.

## 1. Bind Feishu private DM outlets ("绑定")

When a user messages **「绑定」** (or asks to connect notifications) in a Feishu/Lark chat bridged by `cc-connect`, invoke:

```sh
python3 scripts/call.py manage_timeline --arguments '{"action":"bind_chat"}'
```

- `scripts/call.py` automatically attaches `chat_context` (`CC_PROJECT` + `CC_SESSION_KEY`) and `owner` (from `profile.json` or `--created-by`).
- Private (`p2p`) chats are remembered in `owner_defaults` (`conversation:<binding_id>`) with `preset="core"`, so future `start_run` or `manage_monitor(action="watch_dir")` calls by that owner automatically inherit Feishu alerts even when launched from the Web UI or CLI.
- Group chats (`oc_` / `root:` / `thread:`) stay locked to their originating thread with `preset="stop_loss"` and are **never** set as an owner's personal default. Never submit an empty `destination=""`.

## 2. Watch or subscribe a topic

- **Watch an external experiment directory (read-only):**
  ```sh
  python3 scripts/call.py manage_monitor --arguments '{"action":"watch_dir","path":"/path/to/experiment_workspace","title":"Stage2 Distillation"}'
  ```
- **Update subscription presets or thresholds:**
  - Use `manage_timeline(action="subscribe", timeline_id=..., subscription={"route":..., "preset":"core"|"stop_loss", "morning_digest":true})` or `manage_monitor(action="subscribe_dir", companion_id=..., ...)`.
  - Use `read_monitor(view="companions", companion_id=..., include_evidence=true)` to inspect vitals, bottom-of-stack root causes, champion vs. regressed latest outputs, and blast radius.

## 3. Feishu `[ref:...]` three-command closed loop

Outbound alert cards carry a compact reference tag such as `[ref:r-ea318d/gate-r7]` (native Run soft gate), `[ref:r-ea318d]` (native Run fault), or `[ref:c-d39d4e]` (read-only companion directory). When a user replies directly in the Feishu thread, resolve the referenced Run or Companion and execute the matching closed-loop action:

### ① Native Run execution & 15m pre-burn soft gate: `暂停` / `放行` / `改 <param>=<val>`
> **Scope boundary:** Applies **only** to managed native Runs (`[ref:r-...]`). External watched directories (`[ref:c-...]`) are strictly read-only—the platform holds no OS process handle over external host or GPU jobs. Never claim that replying `暂停` pauses or terminates an external companion's host GPU process; state clearly that watched directories are read-only and offer log inspection or a host-side stop check instead.

- **Intercept / Pause a native Run (`暂停`):**
  ```sh
  python3 scripts/call.py send_event --arguments '{"run_id":"RUN_ID","event_id":"pause-1","name":"pause","key":"r-ea318d/gate-r7","payload":{}}'
  ```
  (or `control_run` with `action="submit_request", operation="command", arguments={"action":"pause"}`).
- **Release a 15m pre-burn soft gate immediately (`放行`):**
  ```sh
  python3 scripts/call.py send_event --arguments '{"run_id":"RUN_ID","event_id":"rel-1","name":"release_gate","key":"r-ea318d/gate-r7","payload":{}}'
  ```
  If no manual pause arrives within 15 minutes (`900s`), the soft gate auto-releases so overnight Runs never stall.
- **Tweak gated task parameters before launch (`改 lr=1e-5`):**
  ```sh
  python3 scripts/call.py send_event --arguments '{"run_id":"RUN_ID","event_id":"adj-1","name":"adjust_gate","key":"r-ea318d/gate-r7","payload":{"parameters":{"lr":1e-5},"release":true}}'
  ```

### ② Universal log diagnosis & rerun hint: `查日志`
*(Works for both native Runs and read-only companion directories.)*

1. Read the bottom-of-stack 50 log lines and derived rerun hint:
   - For a companion (`[ref:c-...]`): call `manage_monitor(action="incident_action", op="inspect_logs", ref="c-...")` (or `read_monitor(view="companions", companion_id=..., include_evidence=true)` and write back concise findings via `manage_monitor(action="analyze_dir", ...)`).
   - For a native Run (`[ref:r-...]`): call `read_run(view="attempt", run_id=..., execution_id=...)` and `append_timeline` with the diagnosis note.
2. Reply in the Feishu thread with **3 concise lines** (true bottom-of-stack root cause + affected shard/node + copy-ready rerun command), without dumping raw multi-page tracebacks or killing external processes.

### ③ Alert silencing & threshold tuning: `休眠` / `静默 6h` / `阈值改 Xm`

- **Snooze or mark an incident dormant (`休眠` / `静默 6h`):**
  Call `manage_monitor(action="incident_action", ref="c-...", op="dormant")` or `op="snooze", hours=6` so the open incident stops re-alerting (if an external directory resumes writing new files later, it wakes automatically).
- **Adjust stall threshold (`阈值改 120m`):**
  Call `manage_monitor(action="incident_action", ref="c-...", op="set_threshold", stall_minutes=120)` (or `manage_monitor(action="subscribe_dir", companion_id=..., stall_minutes=120)`).
