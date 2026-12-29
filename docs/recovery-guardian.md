# Opt-in Run Recovery & SQLite Recovery Guardian

Loop Anything keeps fault recovery strictly **opt-in per Run** and separates database writability supervision into an independent local sidecar process (`recovery-guardian`).

## Design principles

- **Default off, strictly scoped per Run:** Enabling recovery on a Run applies only to failures detected *after* the policy is enabled. Pre-existing failures are never backfilled, and child Runs or continued Runs do not inherit the policy automatically.
- **No replay of side-effecting commands:** Recovery never re-runs business commands, external jobs, or notification hooks. Local observation scripts whose process died mid-execution are marked `failed` with an unknown-outcome message rather than blindly replayed on restart. Side-effecting task executions (`observe=False`) whose result persistence fails on a local SQLite writer lock timeout transition to `process_error` with automatic retry blocked rather than being re-dispatched.
- **Independent sidecar journal:** When the primary SQLite database experiences writer lock contention or unavailability, `recovery-guardian` records coalesced platform incidents and lost receipts (`observation`, `execution`, and `executor_ack`) in an adjacent `<db>.guardian.sqlite3` journal instead of pausing healthy Runs, holding worker threads on a second lock wait, or multiplying per-Run repair dispatches. Execution receipts store only minimal non-sensitive metadata (execution ID, observe/stop/owner flags, and a token digest—never raw tokens or logs).
- **Safe lost-receipt reconciliation:** On startup (`Engine.recover()` draining the sidecar queue / `WorkRuntime`) and every 5 seconds in `WorkRuntime.tick()`, `reconcile_receipts` replays pending sidecar rows with per-row isolation (invalid or deleted-Run rows are discarded without blocking later rows; transient SQLite busy aborts before deletion so rows retry next tick):
  - Confirmed-stopped read-only external monitors (`observe=True`) are restored from `executing` to `waiting` (`wake_at=now`, logging `observation_deferred`) without latching `observation_error`, while preserving any already-committed terminal or waiting state.
  - Confirmed-stopped side-effecting executions (`observe=False`) strictly never re-run: still-`executing` attempts emit `process_error`, block automatic retry, release any agent owner (unless `recovery_required`), and revoke the execution token; already-committed attempts preserve their committed state and complete agent cleanup idempotently.
  - Unstopped executions (`CommandNotStopped`) retain `worker_active`, block automatic retry, and immediately latch `observation_error` for monitors (or mark `recovery_required=True` for agents).
  - Durable remote executor completions (`reconnect=True`) that hit SQLite writer busy before committing are requeued in `Executors.waiting` rather than dropped, reapplying the saved `executor_calls` receipt losslessly without remote re-execution. When Timeline already committed and only `executors.applied()` hit SQLite writer busy, a separate `executor_ack` receipt marks `executor_calls` applied on reconciliation without touching Timeline again.
- **Bounded, fenced repair agent:** Any optional LLM-backed repair or diagnosis step runs with a strict 30-second deadline from initial failure detection, receives zero database/shell/token/tool access, and can only return an allowlisted JSON action. Pausing, ending, superseding the Run, or editing its policy immediately fences in-flight proposals.

## Opt-in Run recovery policies

Users can configure a Run's recovery policy in the Run Settings panel in the web workbench, at Run creation via `start_run(recovery_policy=...)`, or on an existing Run via `control_run(action="submit_request", operation="set_recovery", arguments=...)`:

```json
{
  "mode": "agent_view_and_tasks",
  "notify": "unverified"
}
```

### Supported `mode` values

| Mode | Scope | Explicit non-goals |
| --- | --- | --- |
| `off` (default) | No automated recovery or diagnostic agent calls. | Existing Run alerts and lifecycle rules continue unchanged. |
| `agent_view` | When an observation view write fails *after* all steps completed cleanly, an optional agent may propose republishing the validated saved checkpoint (<= 1 MiB, no pending notifications, no newer job/view, matching Run/generation/policy). Writing and post-write verification occur in separate transactions. | Never re-runs observation commands, never sends extra business alerts, and never changes Run status. |
| `agent_tasks` | When a Task newly transitions into `fault`, a read-only agent receives only fixed boolean facts (whether a budget error or external receipt exists) and chooses one predefined operator check hint. | Never re-submits tasks, never executes model commands, never sees raw logs or Run tokens. Does not run during Loop `retrying`, and cannot be enabled on Runs that already declare a Loop `fallback_node` or `global_agent_node`. |
| `agent_view_and_tasks` | Enables both `agent_view` and `agent_tasks` for this Run. | Same strict boundaries as above. |

### Supported `notify` values

- `existing` (default): Keep existing Run/topic notification subscriptions without adding recovery notices.
- `immediate`: Enqueue a Run notification on fault detection and again on settlement.
- `unverified`: Enqueue a Run notification only if recovery is not verified or escalates to manual inspection (requires `mode != "off"`).

Recovery notices enter the Run's standard notification queue so their delivery receipts can be inspected independently.

## Running `recovery-guardian`

Start `recovery-guardian` as a separate supervised process (for example under `systemd` or `launchd`) alongside your Loop Anything server, pointing `--db` at the existing local SQLite database file:

```sh
loop-anything --db /var/lib/loop-anything/runs.sqlite3 recovery-guardian
```

Pass `--once` to execute a single writability probe, alarm delivery pass, claim expiration check, and repair/diagnosis pass and then exit (note: `--once` processes eligible opted-in work rather than acting as a dry-run preview):

```sh
loop-anything --db /var/lib/loop-anything/runs.sqlite3 recovery-guardian --once
```

### How writability probing & operational alerts work

1. Every 5 seconds, `recovery-guardian` opens the existing database in read-write mode (`?mode=rw`, never creating a new DB), executes `BEGIN IMMEDIATE`, and immediately calls `ROLLBACK` without mutating any business rows.
2. Each probe prints a compact JSON status line such as `{"at": 1700000000.0, "database": "writable"}` and updates the `heartbeat` table in `<db>.guardian.sqlite3`. Note that `writable` confirms a write transaction could be acquired—it does not assert business-level recovery.
3. Open platform incidents (`sqlite_writer_busy` or `sqlite_unavailable`) are coalesced per `kind`. An operational alert is queued immediately when live scheduling or persistence hits a SQLite writer lock timeout, or after 3 consecutive failed probes.
4. Set `LOOP_RECOVERY_OPERATIONS_WEBHOOK` on the guardian process to POST a minimal JSON payload (`incident_id`, `kind`, `first_seen`, `scope`, `action`) to an HTTPS (or loopback HTTP for local testing) endpoint with redirects disabled. Business logs and Run contents are never transmitted. If delivery confirmation is uncertain (timeout or non-2xx), the alert is recorded as `unknown` and is never auto-replayed. When unset, incidents remain in the local sidecar journal.

### Configuring the optional read-only repair agent

Set these environment variables on the **guardian process** (not required on the main platform server):

- `LOOP_REPAIR_AGENT_URL`: Full HTTPS (or loopback HTTP for local testing) Chat Completions-compatible endpoint URL. Redirects are disabled.
- `LOOP_REPAIR_AGENT_MODEL`: Model identifier to request.
- `LOOP_REPAIR_AGENT_KEY` (optional): Bearer token sent in the `Authorization` header.

The web workbench Run Settings panel shows whether the independent guardian heartbeat is active and whether repair-agent environment variables are configured (configuration presence does not prove remote endpoint reachability).

## Rollback & operational safety

- To disable recovery safely, set affected Run policies back to `off` and stop the `recovery-guardian` process. Core scheduling and existing notifications operate independently of the guardian.
- Keep both the primary database files (`-wal`, `-shm`) and `<db>.guardian.sqlite3` intact for post-incident inspection; never delete SQLite WAL/SHM files manually while the service is running.
- Monitor the guardian process and its sidecar heartbeat with your host supervisor; if the local host or disk itself becomes unavailable, the adjacent sidecar journal is unavailable as well.
