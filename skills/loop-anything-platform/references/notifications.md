# Notification interface and optional bridges

Platform tool operations and notification delivery are independent interfaces. Agents entering from any channel use `scripts/call.py` to discover, inspect, and update the same Run (following [run.md](run.md) for write scope), while chat bridges simply deliver messages and manage conversational sessions without making Engine state decisions.

A notification adapter is an ordinary executable command: it reads a JSON payload on `stdin`, sends the message to an explicit destination, and reports the actual delivery outcome as JSON on `stdout`—requiring no plugin registration, SDK, or internal platform dependencies. Users can connect any bridge; the bundled [cc-connect adapter](cc-connect.md) is optional.

## Configure platform outlets

Call `notifications_config(action="read_channels")` to read the current `revision`, configured `channels`, and locally discovered `cc_connect` Bots. Pass the latest `revision` and the complete updated `channels` map to `notifications_config(action="set_channels")`, keeping unchanged outlets intact. Outlet configuration stays local to this platform, is excluded from exported Loop packages, and sends no messages when saved.

- **Generic command outlets:** Define an ID, `label`, `channel`, `identity`, `destination`, `command` (`argv` array), and optional `cwd`/`timeout` implementing the stdin/stdout contract below. Note that adapters themselves interpret `identity` and `destination`—setting those fields on an arbitrary script only takes effect if the script honors them. The built-in `workspace` outlet writes to the platform UI and needs no configuration.
- **`cc-connect` outlets and Bot mappings:** Register the local bridge with `notifications_config(action="read_cc_connect"|"configure_cc_connect")`. Named `cc-connect` outlets use `cc_connect={project,platform}` plus an explicit `destination` (omitting `command`, `identity`, and `channel`). Mapping a named agent to its own Bot requires only `agent.notification_bot`, not a named outlet; see [cc-connect](cc-connect.md).
- **Run defaults and Loop portability:** Select a Run's default outlet ID via `start_run.notification_route` or `control_run(action="change_settings").change.notification_route` (`"workspace"` is also valid); switching chat entries later never alters a Run's outlet. Portable Loop definitions may choose only `"default"` (this Run's outlet) or `"workspace"`—never personal outlet IDs. Legacy `implementations.$notifications` blocks must be migrated to local outlets and removed from drafts before importing or sharing older Loops, and a Run's `notification_command` remains local invocation configuration rather than part of a Loop package.

## Proactive messages and questions

Call `notify` with `run_id`, a deterministic `key`, `message`, and optional `task_id`, `route`, and `reply`:

- Managed Task agents supply their `token` (branch agents also specify a `task_id` within their branch scope).
- Scripts supply their context `token`, `task_id`, and `execution_id`—or import `notify(context, key, message, **fields)` from `context.report_client` and call it before execution ends (post-completion notices can instead attach to the `completed` lifecycle transition).
- Authorized user agents on a trusted platform connection may call `notify` directly, whereas managed nodes retain their scoped boundaries.

```json
{"run_id":"RUN_ID","token":"TOKEN","task_id":"TASK_ID","key":"TASK_ID:progress-1","message":"Stage results recorded","route":"default"}
```

Repeating an identical `key` and content returns the original notification record without resending; passing different content under an existing `key` fails with a conflict error. Proactive notifications never create a new Task.

To ask a structured question, include a `reply` specification with target `event`, `key`, and JSON `schema`:

```json
{"event":"reply","key":"question-1","schema":{"type":"object","properties":{"answer":{"type":"string"}},"required":["answer"]}}
```

Sending a question notification does **not** pause execution automatically. When execution depends on an answer, pair it with an event-wait node listening for the same `event` and `key` whose output contract matches the `reply` schema. Inspect notifications via `read_run` and active waits via `read_task`, then submit answers with `send_event` using a stable `event_id`, event `name`, `key`, `payload`, and optional `notification_id` for reply-schema validation (branch agents also pass their scoped waiting `task_id`). Authorized external entries can submit event facts directly without occupying an agent session, and the reply-submission entry does not need to match the outbound notification channel.

## Author and user timing choices

**Loop authors** attach a `notify` array to an existing row in the node's lifecycle transition matrix (preserving all other matrix rows):

```json
{"from":"executing","event":"completed","to":"completed","notify":[{"message":"Result: {outputs.result}","route":"default"}]}
```

Transition `notify` items accept `message`, `route`, and `reply`, and can interpolate `inputs`, `parameters`, `settings`, `detail`, `outputs`, and `attempt` references. A report's state transition and its queued notifications commit atomically together, so a duplicate `report_id` never enqueues duplicate notifications.

**Users** customize Run hooks via `control_run(action="change_settings")`. `notify` hooks support `before`, `after`, and `phase="transition"` triggers with `event`/`from`/`to` filters and `node`/`tasks` targets. `once` fires once per Run, while `always` fires on each distinct matching transition. Modifying an existing Hook definition requires assigning a new ID; `enabled=false` disables it in place.

## Input: stdin JSON

The platform passes a single UTF-8 JSON object on `stdin`. Adapters should ignore unused fields and never treat notification text as new instructions to wake an agent.

| Field | Content |
| --- | --- |
| `id` | Notification ID, stable across retries |
| `run_id`, `title` | Run identity and title |
| `message` | Body |
| `reason` | Optional completion/failure reason |
| `tasks` | Related Task ID; `null` for Run-level notices |
| `run_status` | Run state observed for this delivery attempt |
| `task_label`, `task_status` | Related task label/state, or empty strings |
| `route` | Notification route; `workspace` never calls an external adapter |
| `outlet` | Named outlet's `channel`, `identity`, `destination`, interpreted by the adapter |
| `reply` | Optional question correlation/schema, not proof of channel callback support |
| `attempt`, `at` | Delivery-attempt count and creation time |

Adapter input excludes internal operation tokens and send commands. Always read authoritative business results from committed Timeline records—delivery receipts are never business outputs.

## Output: stdout JSON and exit status

A successful delivery must exit `0` and write a single JSON object to `stdout` with `delivered:true` (plus optional `channel` and `reference` identifiers), without mixing logs into `stdout`:

```json
{"delivered":true,"channel":"your-bridge","reference":"message-or-receipt-id"}
```

- **Failure and timeout handling:** On failure, exit nonzero and optionally write `{"delivered":false,"error":"reason"}` to `stdout` or an explanation to `stderr`. Exiting `0` without `delivered:true` is **not** recorded as delivered. Return promptly—the default send timeout is **30 seconds**.
- **True delivery confirmation:** Return `delivered:true` only after the external messaging service confirms acceptance, never merely after writing a local file or enqueueing into an adapter-internal buffer (`delivered:true` confirms channel delivery, not that the user has read the message).

## Triggers, failures, and retries

- **Built-in and custom triggers:** Scripts and agents notify proactively via `notify`; authors configure lifecycle transition notifications; users configure `before`/`after`/`transition` hooks. Normal Engine completion emits one completion notification (falling back to the platform notification area when no outlet or notification command is configured; manual user `terminate` is not successful completion). Automatic pause after three consecutive agent failures alerts through the same outlet without waking an LLM.
- **Configuration pinning:** Notifications pin their target outlet and send command when queued (historical notices pin on first send); later configuration edits affect only newly created notifications while retries keep the original destination. Missing outlet configuration enters `waiting_configuration` for explicit retry after setup—it does not count as an unexpected runtime error or wake a fallback model.
- **Explicit retries and idempotency:** External clients retry via `control_run(action="submit_request", operation="command", arguments={action:"retry_notification",notification_id:ID})`; runtime Agents call `control_run(action="retry_notification", notification_id=ID)` with their scoped identity. Retries work even after Run completion without reopening the Run. Because a timeout may occur after delivery succeeded upstream, verify before retrying; adapters should pass `id` as an idempotency key when supported (cross-system exactly-once delivery is not guaranteed).

Adapters need no chat history, duplicate Timeline, or separate agent scheduler—all faults and delivery receipts stay recorded in the platform notification area for inspection and explicit retry.

## Unified outlet pool, shared-Bot named outlets, Feishu `"绑定 <署名>"`, and topic subscriptions

Platform notifications unify **named outlets** (`channels`) and **captured Feishu/Lark conversations** (`conversation:<binding_id>`) into one shared outlet pool across native Runs, external read-only companion directories, and collaborative Goals (`goal.group_route`):

- **Automatic session memory, `"绑定 <署名>"` onboarding & shared-Bot named outlets:** Whenever `scripts/call.py` invokes `start_run`, `collaborate(action="start"|"request")`, `manage_monitor(action="watch_dir"|"subscribe_dir")`, or `manage_timeline(action="subscribe"|"bind_chat")` from a `cc-connect` Feishu/Lark session, it forwards `CC_PROJECT`, `CC_SESSION_KEY`, and the local `profile.user_name` (while preserving `origin_route` on topics started from Feishu so the original initiating chat remains selectable in the UI). When a teammate sends **「绑定」** or **「绑定 <署名>」** (e.g. `绑定 张三`) to a shared central-machine Feishu Bot, call `manage_timeline(action="bind_chat", owner="<署名>")` to bind that private DM directly to `<署名>` in `owner_defaults` (and retroactively protect their unsubscribed active/faulted topics). Teammates can also configure dedicated per-user DM (`ou_...`) or group (`oc_...`) outlets on the shared `cc-connect` Bot via `POST /api/notification-outlets` (associating an optional `owner` default) and verify delivery immediately via `POST /api/topics/<id>/notify-test` (`{route, preset}`)—group chats are **never** promoted to personal defaults, and empty `destination=""` fake bindings are rejected.
- **2-tier topic subscription + 09:30 Morning Digest:** Every topic (Timeline / Run / Companion) uses a normalized subscription `{route, preset: "core"|"stop_loss", morning_digest: bool}`:
  - `preset="core"` (DM default): delivers P0 stop-loss/silent-degradation alerts + P1 pre-burn 15m soft-gate previews (`⏭`), new champions (`🏆`), and full topic completion (`100%`). Intermediate shard completions and regressed ablations are folded into the 09:30 digest.
  - `preset="stop_loss"` (group default and hard cap whenever `is_group=true`): delivers only public P0 stop-loss/upstream warnings and `🏆` new champions—never process chatter.
  - `morning_digest=true`: aggregates active, unresolved-P0, and 24h-progressed topics per outlet into **one** 5-line lockscreen card at `09:30` daily (100% silent when 0 new progress and 0 open faults occurred in the past 24h).
- **Public/private dual-routing & role trimming:**
  - Personal script faults, 15m pre-burn soft gates, and routine completions notify **only** the topic's own `route`.
  - When a topic linked to a collaborative Goal (`goal.group_route`) achieves a new `🏆 champion`, **only** 1 public victory card (mentioning `@owner`) is sent to `group_route`, suppressing duplicate DM cards.
  - On public upstream degradation (`blast_radius > 0`), the owner's DM receives the operational troubleshooting card with `[ref:...]` reply commands, while `group_route` receives a **3-line control-free downstream warning** (no `[ref:...]` commands so teammates cannot accidentally pause someone else's Run).
- **Lockscreen text & receipt safety:** Lockscreen cards (`format="lockscreen"` / `lockscreen_text=true`) send concise 4–5 line plain text with a single canonical `#work/timelines/<timeline_id>?focus=...` deep link (no duplicate titles or dual URLs). Pre-send rejections (`not_sent: true`, such as offline bridge socket or empty destination) retry with `1m -> 5m -> 30m` backoff up to 3 times; post-send ambiguous errors (`send_attempted=true` timeouts/disconnects) enter `delivery_unknown` without rolling back upstream deduplication locks.
- **Feishu `[ref:...]` 3-command reply loop:** When a user replies to a notification card in Feishu, follow [monitoring.md](monitoring.md#3-feishu-ref-three-command-closed-loop) to execute ① native Run `暂停 / 放行 / 改参`, ② universal `查日志` (bottom-of-stack 50 lines + rerun command), or ③ `休眠 / 静默 6h / 阈值改 Xm` alert control.

Use `notifications_config(action="read_cc_connect"|"configure_cc_connect")` for local bridge setup. Bind named agents directly to Bots, and create a `cc_connect` named outlet only for fixed destinations; see [local setup and Bot discovery](cc-connect.md#local-setup-and-bot-discovery).
