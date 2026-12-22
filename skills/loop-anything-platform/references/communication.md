# Receiving platforms and team communication

Use this guide to configure team connections and receiving agents, or to dispatch assistance requests through an active platform connection. For lightweight standalone commands over a NAS path or Feishu Base link without running a local platform, see [dispatch and results](dispatch.md). Managed Loop nodes should use the scoped tools provided with their assignment.

## Which machine is connected

First verify that the service supports `machine_identity`. On older services exposing only `instance_id`, that field is a platform transport address rather than a distinct machine identity—upgrade the service rather than inventing a replacement.

Call `communication(action="status")` and inspect `self` (awakening contexts for Loop nodes, named helpers, and scoped agents provide the exact same fields):

```json
{"self":{"machine_id":"machine-FULL_UUID","machine_name":"Training server","workspace_id":"WORKSPACE_ID"}}
```

- **Connected host vs. caller host:** `self` identifies the machine and workspace of the *connected platform*, which may differ from the client computer making the tool call. A remote helper's context identifies its actual execution host rather than the requester's machine. Never inspect MAC addresses, read databases directly, or guess IDs from conversation memory.
- **Addressing (`instance_id` vs. `machine_id`):** Missing machine UUIDs are generated and persisted on demand. Multiple platforms sharing the same user environment share `machine_id` while maintaining distinct `workspace_id` and transport addresses. In the team directory, `instance_id` is the transport address for `self.workspace_id`—always address requests with the directory's `instance_id` and `agent_id`, never substituting `machine_id` for `instance_id`.
- **Renaming and cloned databases:** `communication(action="config", operation="identity", name=...)` updates the display name without altering IDs. Restarts, upgrades, and ordinary database moves preserve identity. If a database was copied or moved to a mismatched host, the service reports `identity_conflict` or `identity_error`. Pass `regenerate=true` explicitly on a cloned copy to establish a fresh platform identity; copied Runs and requests remain read-only history, so start new Runs rather than attempting to take over original executions. Platforms lacking the current machine-identity format are rejected.

## First connection: one team link

Start the receiving platform, then register a Feishu Base link or mounted NAS team directory via `communication`:

```json
{"action":"config","operation":"team","link":"FEISHU_BASE_LINK_OR_LOCAL_NAS_TEAM_DIRECTORY"}
```

- **Priority and lifecycle:** Existing connections stay intact. The response returns `team.id`, and `configuration.default_team` reports the active default: an enabled Feishu Base always takes priority over NAS (joining NAS later will not override an enabled Base). Newly created unbound Runs pin this default choice, leaving existing Runs, manual bindings, and explicitly unbound Runs untouched. Base network, permission, or target failures are reported directly and never fail over to NAS. `operation="leave"` disables new task acceptance and default selection for that team while accepted work finishes over its original transport.
- **Feishu Base setup and cadence:** Base reuses your local authenticated `lark-cli` (`user` identity by default; optional `identity:"bot"` or custom `lark_cli` binary path). A URL grants no access on its own—the chosen identity must have read/write access to that Base. Internal tables and fields are managed automatically (do not copy individual table IDs) using modern `lark-cli base +…` commands and `--filter-json` queries (verified on CLI `1.0.98`; run `lark-cli update` if missing). Do not request legacy `bitable:app` scopes, fall back to old Bitable APIs, or add permission preflight checks—let `lark-cli` surface any missing auth or new-API scopes directly. Existing tables, team IDs, requests, and wait/resume links remain intact. Base send/receive intervals are at least 15 seconds, heartbeat-only updates at least 60 seconds, and the offline threshold at least 180 seconds (heartbeats update timestamps in place without adding rows or rewriting the directory; directory versions advance only on content changes). A few seconds without a response is normal, and dispatch pins one target agent/machine before acceptance without awaiting a second grant from an online sender.
- **Unified NAS directory setup:** Pass `create:true` when creating a new NAS team directory (mount paths may vary per machine as long as they reference the same shared directory). Point to the same unified root directory as the server's `--team-dir` (a local mount path or `nas:///...`), where named-agent traffic lives under `agents/` separately from platform `api/` and process `executors/` (flat NAS directory links are unsupported). A server started with `--team-dir` connects its `agents/` team automatically—read its ID via `communication(action="status")` before registering agents. Both `communication` config and standalone `dispatch` accept the root path and resolve `agents/` internally. Joining another NAS root selects it for future NAS work (while Base retains top priority), and in-flight requests stay on their recorded transport.
- **Next step—expose confirmed agents:** Joining a team neither publishes local agents nor starts any model. Confirm the local agent's primary duties with the user, configure its CLI command, `cwd`, and `resume_command`, and add the returned team ID to `agent.groups`. Use `communication(action="status")` to list members and `communication(action="workspace", group_id=...)` to obtain a shareable team link for other machines or standalone `dispatch`.

## Configuration by the platform owner

Before registering or rejoining, call `communication({"action":"workspace","registered_agents":true})` to inspect registrations across known local platforms. It returns `name`, duties, `agent_id`, owning platform and database, CLI program/`cwd`, `teams`, and `enabled` state—without querying remote team networks, reading request history, or starting other platforms. Note that an offline or disabled agent is still registered, and a non-empty `unavailable_workspaces` list means some local platforms could not be read (do not claim zero registrations exist).

Compare existing entries against the user's goal, present similar agents so the user can choose to reuse, edit, or add one (follow an already explicit user choice without re-asking), and observe these ownership rules:

- The current conversational session need not register itself as a named agent, and you should neither enforce similarity cutoffs nor forbid duplicate display names.
- Reusing or editing an agent on the *current* platform uses its existing `agent_id`; creating a genuinely new agent omits `agent_id` so the platform allocates a distinct record (even with the same display name).
- Agents owned by *another* local platform belong to that returned owner—dispatch to their existing team address or connect to that owning platform to edit them. Never paste another platform's `agent_id` into this platform as an update. Internal addressing always pairs `workspace_id` + `agent_id`.

`communication(action="config")` manages local agents, groups, bindings, and notification outlets:

- **Confirm duties with the user before group exposure:** Ask the user for the agent's main duties, turn their answer into a concise description of suitable tasks, required inputs, and delivered outputs, and confirm allowed groups. Set top-level `task_confirmed:true` only after the user confirms duties and group scope—never substitute model/CLI names or invent a description yourself. Updating the description or adding new allowed groups requires fresh user confirmation. Legacy entries lacking confirmation enter pending-confirmation status and stop accepting new group work while finishing already-accepted work.
- `operation:"agent"` — creates or updates an agent (optional `agent_id`), configuring `agent` fields `name`, `description`, `capabilities` (string array), `local`, `enabled`, `groups`, `capacity`, and `implementation` (using the standard `kind:"agent"` command contract).
- `operation:"space"` — records a mounted shared-space path (with optional `name` on first use) without joining a group or publishing agents.
- `operation:"group"` — joins an existing group or creates one (`create:true`) via the `space_id` discovery flow (for a single NAS root, prefer `operation:"team"` with `link`). Mount paths may differ across machines as long as they resolve to the same shared group.
- `operation:"leave"` — takes `group_id` and stops new task acceptance there while keeping in-flight executions, receipts, and history.
- `operation:"probe"` — takes `group_id` and writes, reads, and removes a local test file (verifying local filesystem access only, not two-machine shared NAS visibility).
- `operation:"bind_loop"` — binds a `loop_key` or `run_id` to `group_id`. Loop defaults lock in at Run creation; Run overrides affect subsequent requests only.
- `operation:"context"` — creates or updates a `context_id` and default `group_id` for standalone conversations outside a Loop.
- `operation:"group_notifications"` — binds this machine's `notification_route` and `notification_level` to `group_id` without overwriting other machines (`enabled=false` disables only this machine; see notification priority below).

Ordinary node CLIs and active chat sessions never register automatically. `local` exposure is independent of `groups` and requires no NAS. Startup commands are configured solely by the receiving platform owner (incoming requests cannot supply arbitrary commands), and group directories serve as trusted internal transport rather than multi-tenant authentication.

## Requesting assistance

Use these platform tools to discover helpers and send work under your current connection and execution identity:

1. **Discover members:** `communication(action="status")` lists explicitly exposed local and group members without requiring Task or request tokens (Loop calls pass `run_id` and see only that Run's group scope). Discovery is read-only and does not authorize execution.
2. **Select a target:** `collaborate(action="request")` accepts either `location:"local"` with `agent_id`, or `location:"group"` with explicit `group_id` and `agent_id` (or `capability`). Pick a group explicitly when no default exists—requests never broadcast across groups. Where names or custom IDs repeat across machines, pass both directory `instance_id` and `agent_id` rather than guessing.
3. **Pass context and scope:** Supply `message`, shared `context`, and optional `result_schema` (`object` by default). `context` must be a JSON object whose fields can hold strings, arrays, `null`, or any other valid JSON values (e.g., `{"task":"Find relevant papers"}` is valid; `context.task` need not be a platform Task record). Scope rules:
   - Dispatched Run nodes supply `source={run_id,task_id}` and their active `token` (using scoped operations for Run mutations), while named workers inherit their parent request's scope.
   - An independent client attaching a request to a Run supplies `source` and a valid Run `token`.
   - Standalone requests may omit `source`—the platform creates a built-in collaboration Run without turning the caller into a receiving member. Pass `collaboration_id` to continue an existing collaboration, or reuse the `source`/`token` returned after `collaborate(action="start")` adopts the caller.
   - `context_id` selects a conversation default group, while a one-call `group_id` cannot bypass Run or execution scopes. Ordinary assistance requires no native CLI session ID.
4. **Read status and results:** `collaborate(action="request")` returns a compact `request` summary including `request.id` and `request.collaboration` (standalone `run_id`/`task_id`). `collaborate(action="read", request_id=...)` returns status, the complete structured `result`, and recent notification state by default—excluding logs, raw context, and full history—and never wakes an agent.
5. **Treat `pending` as awaiting acceptance, not rejection:** The default first-acceptance deadline is 300 seconds. A few seconds without a receipt, a briefly empty directory, or consecutive `pending` reads do not justify canceling and recreating a request. Continue other work, suspend with `collaborate(action="wait")`, or end your turn in an unmanaged chat and await notification. Only terminal states such as `unavailable` establish non-acceptance (explicit cancellation with an optional `reason` remains available if the user withdraws the work).
6. **Control or follow up:** `collaborate(action="control")` supports `operation` values `cancel`, `input`, `followup`, `confirm_stopped`, and `retry_notification`. `followup` reuses the exact recorded native session by default (only explicit `resume:false` starts a fresh session), and submitting `cancel` records intent without proving remote execution has exited. Trusted platforms read and control requests by `request_id`, while worker reports require their active execution identity. Helpers may call scoped `read_context` for read-only Loop/Task context (or caller-supplied `context` outside a Loop), which grants no authority to submit the requester's own node result.

## Formal remote nodes

To execute a formal Loop node on a remote team agent, keep `kind:"agent"` and configure `dispatch:{location:"group", agent_id:...}` (or `capability`), then bind the Run's target group. Local nodes keep their normal behavior, while the remote receiver runs its locally configured CLI and responds strictly to explicit node execution requests (never scheduling other source-Run nodes).

- **Transparent source forwarding:** Formal `read_task`, `report_task`, and `finish` calls forward through the receiver's scoped client back to the source platform—preserving source revisions, scopes, contracts, and validation without creating a duplicate business Run on the remote side. Final CLI text never replaces structured output.
- **Package assets and environment:** Scoped `read_asset` downloads Loop package assets into the receiver's per-request asset directory, verifying package checksums and enforcing standard size limits (use accessible shared references for large business artifacts; missing assets fail explicitly). Model login, dependencies, and `cwd` belong to the remote host's setup—a published message alone does not verify a working NAS deployment.

## Standalone collaboration: a built-in Loop

### Entry agents and session registration

Letting the platform manage waiting and automatic resumption means binding one active execution to its native CLI session—not registering a Feishu Bot or conversational entry agent as a permanent team receiver. Choose the pattern that matches your goal:

| Scenario | Entry | What the current agent needs |
|---|---|---|
| Request help from Feishu/terminal, receive notification or read results later | `client dispatch` | No local platform, own `execution_id`, or named-member registration; the receiving platform creates a result-tracking Run |
| Suspend the current entry agent and automatically resume its original session on arrival | `collaborate(action="start", caller=…)` | Actual native session, current agent process PID, and resume configuration; the platform returns `execution_id` and Run/Task/`token` |
| Register the actual CLI session of a node already running under the platform | `control_run(action="register_session")` | Its own `execution_id` and operation identity from the awakening context |
| Allow others to publish future work to a local agent | `communication(action="config", operation="agent")` | Named agent and exposure configuration; user-confirmed duties/scope before group exposure |

- **Entry and identifier boundaries:** An entry without its own `execution_id` must never search other Runs to attach an unrelated execution. `cc-connect` does not call `collaborate(action="start")` automatically; the entry agent or integration supplies live runtime details when process handoff is available (if handoff is unavailable—as in arbitrary external chat windows without adapter support—use ordinary result-tracking assistance and notifications). Native agent session IDs (such as Codex `CODEX_THREAD_ID`, used for CLI context recovery) and Feishu chat identifiers (`chat_id`, `thread_id`, `thread_root`, used to route notifications) are distinct and never interchangeable; recording chat origin does not require `control_run(action="register_session")`.

Check `read_capabilities({"capability":"standalone_collaboration"})` and the live tool schemas. One end-to-end collaboration maps to **one** Run: pass the returned `run_id` (or `request.collaboration.run_id`) as `collaboration_id` on subsequent requests, and `collaborate(action="control", operation="followup")` continues that Run automatically (messages, logs, and progress updates never create separate Runs).

Assistance results enter the Timeline via built-in event-wait Tasks (`collaborate(action="request")` returns immediately; `wait_seconds` sets the acceptance deadline rather than blocking the tool call). For ongoing multi-step coordination:

- **Platform-started coordinator:** `collaborate({"action":"start","message":"Complete collaboration task","agent_id":"EXPOSED_LOCAL_AGENT_ID","group_id":"JOINED_GROUP"})` launches the coordinator and returns its Run/Task (omit `group_id` for purely local collaboration). The coordinator uses standard node reporting, wait, and resume tools.
- **Adopt the current conversational agent:** On the same host, the adapter or active agent calls `collaborate(action="start")` with `caller.implementation` (local startup and exact-resume command config), `caller.native_session` (actual `provider` and `id`, optional `cwd`), and `caller.process_id` (the current agent's own PID—never a temporary tool subprocess PID, another machine's PID, a chat ID, or a guessed latest session). The platform records this active execution and returns `run_id`, `task_id`, `execution_id`, and `token` without launching a second agent.

After adoption, pass `source={run_id,task_id}` and the returned `token` on requests. To suspend while helpers run, call `collaborate(action="wait")`, call `finish` once `wait` succeeds, and exit the agent process; once replies arrive (or the wait expires) and the original process exits, the platform resumes that exact session with fresh credentials. Read active task state via `read_task`: a helper's reply does not complete the coordinator's Task, so when finished the resumed coordinator must still report `event:"completed"` with `outputs.result` (object)—plus `settings.objective` on first entry completion—and call `finish`. Do not build custom polling loops or schedulers; the Engine already handles pause/termination, event deduplication, and session recovery.

## Lightweight waiting and directory discovery

The standalone CLI `dispatch` command `wait(request_id or request_ids, timeout)` blocks inside its client script and returns each request's status and full result (a timeout or interrupt ends only the local wait without canceling work). To exit an agent CLI process and later auto-resume its original session, use `collaborate(action="wait")` below instead.

- **Directory resolution and member status:** `collaborate(action="request")` resolves `agent_name` through the directory, and explicit agent/machine IDs must exist there as well. Retained offline members can still queue incoming work. Enabling a receiver requires a duties description, and team exposure requires user-confirmed duties and scope; disabling new work or leaving a group never strips execution/session ownership from already-accepted tasks.
- **Readable Feishu Base views:** Connecting one Base link automatically configures human-readable fields and views for the agent directory, requests/results, and machine heartbeats—correlating requests and replies by request ID while hiding raw protocol JSON from default views. Edit members through their receiving platform rather than editing Base columns directly, and let platform tools query specific directory/request IDs and resolve attachments automatically without reading whole tables.

## Continuing after assistance

Check `assistance_session_resume` in `read_capabilities` (dependent Loops declare `requires:["assistance_session_resume"]`).

1. **Ensure session identity is recorded:** A managed node can wait once its real native session ID and resume command are known (register manually via `control_run(action="register_session")` for CLIs whose output the host cannot parse automatically—see [saving native IDs](terminal.md#store-the-real-native-id)—or reuse the execution identity returned by `collaborate(action="start")`).
2. **Suspend and exit cleanly:** Call `collaborate(action="wait", run_id=..., token=..., task_id=..., request_ids=..., seconds=...)`. Only after `wait` succeeds, call `finish` and exit the CLI process (a remote node also closes out its active execution request once the source accepts `finish`).
3. **Automatic resumption:** Once replies arrive (or the deadline passes) and the original process exits and releases occupancy, the platform resumes **the exact same CLI session and Task** with `assistance_results` and fresh credentials (expiring the old `token`, without adding extra business nodes; waiting itself is never Task completion). Remote resumption pins the original machine, named agent, `cwd`, and resume configuration.

- **Failure and lifecycle boundaries:** Missing session/resume configuration is rejected upfront. Unknown process status, missing local session files on the original host, or resume errors block or fail explicitly rather than switching sessions (automatic resume currently relies on the macOS/Linux interactive-terminal backend). Paused Runs and canceled Tasks do not auto-resume; terminated Runs record late results without advancing. Disabling an agent or leaving a group affects new work only. If optional help is unavailable, the requester decides how to proceed, whereas a required node lacking an executor cannot be falsely marked complete.

## Controlling communication context size

Check `communication_context` or the live tool schema. `collaborate(action="read")` defaults to a compact response that still includes the **complete** structured business `result` while fetching logs and full history only on demand. The platform persists execution state and delivered messages (moving acknowledged Base items to cloud history) without duplicating a native session's full conversation transcript.

Request diagnostic logs explicitly when troubleshooting:

```json
{"action":"read","request_id":"REQUEST_ID","include_logs":true,"max_chars":4000}
```

- **Cursor-paginated logs:** Under Base transport, terminal logs remain on the execution host until `include_logs:true` requests them. If `logs_pending:true` is returned, keep the cursor and query later (it neither indicates an empty log nor justifies tight agent polling). Mirrored child logs are readable at their source or execution platform, and the web UI fetches logs lazily when expanded. Pages default to `4000` characters (configurable `1`–`16000`) and return `logs`, `log_cursor`, `log_offset`, and `log_more`; paginate forward with `after=log_cursor` and `offset=log_offset` (which slices cleanly even across a single oversized chunk without dropping characters) rather than rereading from zero or continuing to fetch after diagnosis.
- **Details, results, and resume payloads:** `include_details:true` fetches original input `context`, full notification records, and state history (excluding logs unless `include_logs:true` is also set). Structured business `result` objects are never semantically truncated (use shared file references for large artifacts). On resume, `assistance_results` carries concise request summaries and results, and `followup` context retains recent summaries plus `original_context` without recursively nesting archives. Native session history is untouched, and `read_context` retrieves authorized business context on demand.

## Remote execution client

Awakening contexts on remote executors provide `scripts/communication.py` (with its local absolute path, `platform_url`, `request_id`, and scoped `token`) alongside the standard local `platform_client` and scoped `platform_url`.

- **Routing:** Existing `call.py` calls (`read_task`, `report_task`, `finish`) target the scoped `platform_url` and forward over team transport. `communication.py` uses `execution_url` for local receiver operations when provided, falling back to `platform_url`. Check the scoped tool list for permitted operations—Loop authors never need to write custom bridge scripts:

```sh
python3 /actual/client/path/communication.py --context request-context.json progress --arguments '{"message":"Searching"}'
python3 /actual/client/path/communication.py --context request-context.json complete --arguments '{"result":{"papers":[]}}'
```

- **Durable source calls and nested local help:** Formal remote nodes invoke source tools via `source_call`, receiving a durable `call.id` where only `call.state="completed"` confirms source acceptance (for `pending`/`executing`, query `source_result`; on `failed`, inspect errors and potential side effects rather than blindly repeating). A remote node needing local assistance calls `communication(action="status")` and `collaborate(action="request"|"read")` through this client: `local` targets the execution host itself without traversing NAS, while group scope stays restricted to the parent request's group (local child helpers retain that group scope, and their results return to the source record as well).
- **Read-only context and session continuity:** `read_context` forwards through the parent request when needed to supply read-only Loop/Task context (or caller-supplied `context` outside a Loop) without granting authority to complete the original node. `native_session` records actual `provider`/`id` strictly for continuity—assignment is governed by `agent_id`, resumption must match the source, named agent, and parent Task scope, session IDs grant no cross-task authority, reading logs never wakes agents, and missing sessions are never replaced by guessing a latest session.

## Leaving, disconnection, and notifications

- **Disconnection and `confirm_stopped`:** Heartbeats, availability, and execution reports run without a resident LLM. Note that `busy`, `disabled`, `offline`, and `left` are distinct states. In-flight work on a disconnected receiver becomes `unknown`—a timeout alone never justifies re-execution, and canceling an `unknown` call records intent rather than proof of exit. Always verify stoppage before calling `confirm_stopped` (remote requests await receiver confirmation and release related local-terminal occupancy too). When a disconnected source returns, it deduplicates by message ID and commits results (sending and source acceptance are recorded separately).
- **NAS transport and archival:** Shared directories transfer complete or chunked messages up to a **32 MiB** logical limit (use artifact references for larger payloads), persisting unacknowledged messages for retry and storing logs separately by sequence number. NAS separates active inboxes (`messages/<machine-ID>/`, targeting one receiver per dispatch) from `archive/<date>/<receiver>/` (excluded from normal polling). An ACK receipt confirms durable storage—not task completion—and stops periodic resends (duplicate original messages re-trigger the same receipt; senders archive announcements once assigned, canceled, or expired). Archival errors retain pending work/diagnostics and recover after restart without blocking other messages. History and deduplication persist without age-based auto-deletion—always use communication tools rather than custom file-moving or cleanup scripts.
- **Artifact paths vs. Base attachments:** Prefer shared NAS artifact paths only after confirming **both** parties can access them, passing paths and purposes in `context`/`result` (plus a shared-directory identifier and relative path when mounts differ), independent of Base vs. NAS messaging. The platform never reads, uploads, or deletes referenced NAS files (and reading a result record does not mean its referenced file was read); helpers must preserve complete artifacts rather than substituting summaries. When NAS is inaccessible or a cloud copy is requested, use optional native Feishu attachments; see [shared files and optional attachments](artifacts.md).
- **Feishu Base history and local transcripts:** Acknowledged Base messages/receipts move out of active polling into cloud history while keeping original records/results for optional manual cleanup (daily operation requires no delete permission). Standalone `dispatch` reads team results by ID without caching full results locally or sending result-read receipts (use `--output` for an offline copy; legacy caches and result-read receipts are unsupported). Small state updates modify records in place and coalesce unsent progress; inline payloads over `90000` UTF-16 units automatically spill over to attachments, moving superseded versions to history. Locally, the platform retains execution state, deliveries, session locations, outbound queues, and deduplication fingerprints without duplicating full Base archives—and successful runs with a registered native session omit duplicate terminal transcripts (`include_logs` returns `logs_source="native_session"` with original-host resume guidance), while sessionless runs, scripts, and failures retain local diagnostics.
- **Notification formatting:** Titles show the agent and progress state. The first delivered notification includes a request preview (even if already executing or completed); later notices correlate by request ID without repeating the prompt. Completion notices show an existing short text summary or a clean result-returned message—never dump truncated JSON as a summary or force helpers to write summary boilerplate (requesters and resumed agents still receive the full structured result). Machine names and internal Run/notification IDs are hidden by default while preserved in delivery/retry snapshots. Feishu/WeChat chats are notification channels whereas Feishu Base is a communication transport; missing notification setup neither guesses recipients nor blocks results.

### Per-machine group outlets and priority

Check `group_notification_priority` in `read_capabilities`. For group requests without a chat origin or explicit `notification_route`, the platform picks **one** sender per event in priority order: **action machine's group outlet → immediate requester's group outlet → no external notification (platform record only)**. The requester owns `request`, `timeout`, and `unavailable` events; the executor is preferred for `start`, `progress`, `completion`, and execution failure. In nested chains (`A → B → C`), `C` falls back to its immediate requester `B`, never jumping to root `A`.

1. Configure a named local outlet on each participating machine (e.g., a `cc-connect` project and chat session; chat sessions are distinct from native agent CLI sessions, and each machine can use its own destination).
2. Bind this machine's outlet to the group via `communication`:

```json
{"action":"config","operation":"group_notifications","group_id":"group-ACTUAL_ID","notification_route":"feishu-research","notification_level":"key"}
```

3. Inspect bindings at `communication(action="status").groups[].notification_bindings` (indexed by `instance_id`; `enabled=false` disables only this machine's outlet without overwriting others). The shared directory exposes sender, destination, and level while keeping local commands and credentials private; saving sends no message.
4. Source platforms generate and deduplicate managed notifications (standalone `dispatch` notices originate on the receiver) and deliver them over team transport to the chosen machine's local adapter. `collaborate(action="read").notifications[].routing` reports `actor_instance`, `request_origin`, `sender_instance`, `binding_id`, and `reason` (`action_machine`, `request_origin`, or `no_bound_outlet`; unbound events record `skipped` without affecting execution).

- **Fallback, pinning, and levels:** Fallback triggers **only** when a binding is absent or explicitly `enabled=false`—if a bound machine is offline, fails, or has unknown delivery, the notice stays in `awaiting_delivery` or `fault` rather than switching senders. Queued notifications and explicit retries pin their original sender, destination, and command (binding edits affect future notifications only). Filtering uses the selected outlet's level unless overridden by `request.notification_level`, and filtered events do not move to fallback outlets. Explicit `request.notification_route` always wins; groupless requests use the Run default or built-in `workspace` outlet, standard lifecycle/`notify` routing is unchanged, and nested chains track receipts at the root source to prevent duplicates while falling back to the child's immediate requester.
- **Severity levels and retries:** Levels are `attention` (action needed; unavailable optional help does not always escalate to `attention`), `key` (default milestones), and `detailed` (progress summaries). Retry failed receipts explicitly via `collaborate(action="control", operation="retry_notification", notification_id=...)` after verifying unknown deliveries. Validate real multi-machine NAS, models, and chat channels separately during deployment acceptance.

## Chat-origin notifications

Requests carrying a chat origin automatically reply in that original conversation unless an explicit `notification_route` overrides it; requests without a chat origin follow the group/Run routing rules above. For Feishu capture, Bot mapping, saved thread roots, and fallback rules, see [cc-connect](cc-connect.md#follow-the-original-conversation-automatically).

## Directory reads and operation credentials

`communication(action="status")` provides public read-only discovery—independent sessions need no Run or token to browse exposed members, and directory responses omit CLI commands, local mount paths, and operation credentials.

On a trusted platform connection, configuration, requests, reads, cancellation, and follow-up require no `request_token` (reads default to compact status plus full result, with logs and context fetched on demand). Scoped credentials enforce execution boundaries:

- **Run / Task `token`:** Identifies an active executor's operation scope and rotates across standard exit/resume transitions. Clients use scoped operations for Run mutations, standalone collaboration uses its returned execution identity, and explicit invalid tokens always fail. Managed nodes must keep using their awakening entry and scoped identity rather than widening scope through public platform entry points.
- **Worker `token`:** Authorizes progress and result reports strictly for that single accepted request and restricts reads to associated requests.
- **Native CLI session IDs:** Restore CLI conversation history only—task assignment matches named agent, `instance_id`, and group (never session ID alone), and stale-execution write checks still apply.

Use `notifications_config(action="read_cc_connect"|"configure_cc_connect")` for local chat-bridge setup. Bind named agents directly to Bots, and create `cc_connect={project,platform}` named outlets only for fixed destinations; see [local setup and Bot discovery](cc-connect.md#local-setup-and-bot-discovery).
