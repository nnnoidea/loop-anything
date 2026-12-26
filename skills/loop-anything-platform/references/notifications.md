# Unified Notification Pipeline (Webhook & Command Outlets)

Platform tool operations and notification delivery are independent interfaces. Agents use `scripts/call.py` to discover, inspect, and update Runs, while notification outlets deliver event-level alerts (`fault`, `stall`, `waiting_user`, `completed`, `highlight`) through a single durable pipeline without embedding any vendor-specific IM code in the core runtime.

## Configure named outlets (`notifications_config`)

Call `notifications_config(action="read_channels")` to read the current `revision` and configured `channels`. Pass the latest `revision` and updated `channels` map to `notifications_config(action="set_channels")` (or manage outlets from **Settings → Notifications** in the web UI). Outlet configuration stays local to this platform and is excluded from exported `.loop.zip` packages.

Every named outlet declares **exactly one** transport:

1. **Built-in HTTP Webhook (`webhook_url`)**: Sends a UTF-8 JSON `POST` payload directly to any HTTP(S) endpoint (with optional `headers` and `timeout`).
2. **Generic stdin/stdout Command (`command`)**: Executes an argv command, passes the UTF-8 JSON payload on `stdin`, and reads `{"delivered": true}` on `stdout`.

Optional IM adapters (such as Slack or Feishu webhooks) live outside the core runtime in `contrib/transports/` (`contrib/transports/slack.py`, `contrib/transports/feishu.py`) and follow the exact same stdin/stdout contract.

- **Built-in `workspace` outlet**: Always available with zero setup; records notices directly in the platform UI.
- **Run defaults and portability**: Select a Run's default outlet via `start_run.notification_route` or `control_run(action="change_settings")`. Portable Loop definitions only reference `"default"` or `"workspace"`—never personal outlet IDs.
- **Topic subscriptions**: Native and external-push Timelines subscribe to any named outlet with `{route, preset: "core"|"stop_loss", highlight: bool}`:
  - `preset="core"`: delivers `fault`, `stall`, `waiting_user`, and `completed` (plus `highlight` when enabled).
  - `preset="stop_loss"` (default for `is_group=true` outlets): suppresses routine completions and delivers only `fault`, `stall`, and opted-in `highlight` alerts.

## Proactive messages and structured questions

Call `notify` with `run_id`, a deterministic `key`, `message`, and optional `task_id`, `route`, `event_kind`, and `reply`:

```json
{"run_id":"RUN_ID","token":"TOKEN","task_id":"TASK_ID","key":"TASK_ID:progress-1","message":"Stage results recorded","route":"default"}
```

Repeating an identical `key` and content returns the original notification record without resending; passing different content under an existing `key` fails with a conflict error.

To ask a structured question, include a `reply` specification (`{event, key, schema}`) and pair it with an event-wait node listening for the same `event` and `key`. Submit answers with `send_event` using a stable `event_id`, `name`, `key`, and `payload`.

## Author and user timing choices

- **Loop authors** attach a `notify` array to any row in a node's lifecycle transition matrix:
  ```json
  {"from":"executing","event":"completed","to":"completed","notify":[{"message":"Result: {outputs.result}","route":"default"}]}
  ```
- **Users** customize Run hooks via `control_run(action="change_settings")` (`before`, `after`, and `transition` triggers with `once` or `always` frequency).

## Command / Webhook JSON payload

```json
{
  "id": "notice-id",
  "event_kind": "fault",
  "timeline_id": "timeline-...",
  "run_id": "run-...",
  "title": "Multimodal Training",
  "owner": "alice",
  "message": "Step failed after 2 retries",
  "route": "team-alerts",
  "outlet": {"channel": "webhook", "destination": "#ml-ops", "label": "Team Alerts"},
  "web_url": "http://127.0.0.1:8877/#work/timelines/timeline-...?focus=diagnosis"
}
```

## Command adapter stdout contract & retries

- Exit `0` and print a single JSON object `{"delivered": true, "reference": "..."}` to `stdout` once the downstream channel accepts the message.
- On pre-send rejection (e.g. unreachable endpoint or missing config), print `{"delivered": false, "not_sent": true, "error": "..."}`—the pipeline retries with `1m -> 5m -> 30m` backoff up to 3 times.
- On ambiguous post-send errors, delivery is recorded as `delivery_unknown` (never blindly duplicated); operators can inspect and explicitly retry via `control_run(action="retry_notification")`.
