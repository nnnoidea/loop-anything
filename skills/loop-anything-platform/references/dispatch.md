# Dispatch work to agents

When connected to a Loop Anything platform, use its built-in tools to discover named agents (`communication(action="status")`), request work (`collaborate(action="request")`), and read or follow up on requests (`collaborate(action="read")`, `collaborate(action="control")`). Inside an active Loop, always use the scoped tools supplied with your assignment so requests stay attached to your Task. See [team configuration and managed waits](communication.md).

## Dispatch directly through a team link

With a shared team link, `loop-anything client dispatch` lets you submit work and read results without running a local platform service (its underlying script `scripts/dispatch.py` inside the platform Skill also runs standalone on Python 3.9+). The receiving platform listens for incoming requests; for NAS, pass the team server's `--team-dir` root via this machine's local mount path or `nas:///...` (the client resolves the `agents/` mailbox subdirectory automatically).

- **Transport priority (Feishu Base over NAS):** Save each team link once with `join`. You may join both NAS and Feishu Base; existing connections remain intact, and joining never exposes the caller as a receiver. An enabled, configured Base always takes priority regardless of join order—NAS is used only when no Base exists or Base is explicitly disabled, and Base network, permission, or missing-agent errors are reported directly rather than retried over NAS.
- **Feishu Base authentication (`lark-cli`):** Accepts standard and Wiki-hosted Base links using your local authenticated `lark-cli` (`user` identity by default; `identity:"bot"` selects app identity). A link grants no access on its own—follow `lark-cli` login guidance rather than copying another process's credentials. Communication uses the modern Base API via `lark-cli base +…` with `--filter-json` (verified on CLI `1.0.98`; run `lark-cli update` if unsupported). Never request legacy `bitable:app` scopes or fall back to old Bitable APIs—resolve the exact missing new-API scopes reported by `lark-cli`.

```sh
loop-anything client dispatch join --arguments '{"link":"TEAM_BASE_LINK_OR_NAS_DIRECTORY"}'
loop-anything client dispatch agents --arguments '{"name":"Papers Agent"}'
loop-anything client dispatch submit --arguments '{"agent_name":"Papers Agent","message":"Find papers relevant to this experimental hypothesis; explain evidence and limitations","context":{"hypothesis":"..."}}'
loop-anything client dispatch read --arguments '{"request_id":"RETURNED_REQUEST_ID"}'
```

**Agent selection, retries, and `pending` etiquette**

- Pick helpers by their **main-purpose descriptions**, and always look up even user-specified names in the directory first. `submit` resolves `agent_name` to `agent_id` + `instance_id` (disambiguate duplicate names with the returned IDs; passing explicit IDs still validates them against the directory rather than guessing or publishing blindly). Registered members that are currently offline can still queue incoming work.
- If publication fails or its outcome is uncertain, retry with the **same** `request_id` rather than submitting a duplicate task.
- `pending` means acceptance has not yet been observed (the default first-acceptance deadline is 300 seconds)—do not cancel and resend after a few seconds. Check back later or use a wait command instead of spinning in a model polling loop.

**Results, shared NAS files, and cloud history**

- **Structured results and shared files:** Text and structured answers belong directly in `result`, are stored in Base/NAS, and are returned in full by `read` (without automatically bundling execution logs). Preserve complete deliverables—never replace a full answer with a summary. Prefer shared NAS paths only after confirming **both** parties can read that mount (most machines sharing NAS does not prove this specific recipient can). Put file paths and purposes in `context` or `result` (adding a shared-directory identity and relative path when mount points differ); the platform passes path fields unchanged without reading or uploading the files. Use [native Feishu attachments](artifacts.md) when the recipient cannot access NAS or explicitly needs a cloud copy.
- **Large payloads and `--output`:** Base inline messages over `90000` UTF-16 units automatically spill over to native attachments and read back in full (this protocol fallback does not require inlining shared files or uploading every artifact). NAS uses chunked transport up to `32 MiB`; above 32 MiB, pass an accessible artifact reference. To keep a large response out of immediate agent context, run `read --output /absolute/path/result.json` to save the complete, untruncated response to disk.
- **Cloud history and local storage:** Base retains requests and complete results, moving handled messages out of active polling into cloud history so routine operation neither deletes records one-by-one nor requires delete permission (users may clean up handled history manually while retaining in-flight work). `read` fetches team results directly without caching full answers locally or sending result-read receipts; once a request is terminal, the local client retains only cloud references unless `--output` is passed (legacy result caches and result-read receipts are unsupported). The platform stores workflow state, delivered results, and session locations—not a duplicate transcript of native CLI history (resume the original session on its host to inspect execution transcripts).

## Wait for results with lightweight wait

```sh
loop-anything client dispatch wait --arguments '{"request_id":"RETURNED_REQUEST_ID","timeout":300}'
loop-anything client dispatch wait --arguments '{"request_ids":["request-A","request-B"],"timeout":300}'
```

- **Blocking CLI polling:** The CLI script—not the LLM—polls and returns once with complete results keyed by `request_id` when all requests reach a terminal state (`finished`, including failures) or the local wait timer expires (`timed_out`), without re-fetching already-completed requests. Give your terminal tool enough execution time or use a background shell session, and pass `--output` to write complete results directly to disk.
- **Cadence and non-destructive timeouts:** Base polls no faster than every 15 seconds; NAS defaults to 1 second (increase `poll_interval` when appropriate). `timeout` defaults to 300 seconds and differs from `submit`'s acceptance deadline `wait_seconds`. Hitting `timed_out` or interrupting the command ends only the local wait without canceling, resubmitting, or restarting work—later `read`/`wait` calls remain available.
- **Managed Loop nodes:** Never replace a Loop node's state-machine wait with `client dispatch wait`—managed nodes must call `collaborate(action="wait")` + `finish` and exit their CLI process for original-session recovery.

**Multi-team selection, `control`, and `chat_context`**

- Pass `group_id` in `agents` or `submit` to target a specific team when multiple teams exist on the same medium (specify one explicitly when no default is active). `leave --arguments '{"group_id":"TEAM_ID"}'` disables that team for new submissions (omitting `group_id` disables the current default; rejoining re-enables it). Existing requests always read, wait, retry, cancel, and follow up over their **original** connection regardless of default changes, and a single `wait` call can span requests across different media.
- Use `control` to interact with an existing request:
  - Follow-up: `{"request_id":"...","action":"followup","message":"..."}` — reuses the recorded original session by default (missing sessions are reported; pass `resume:false` only when the user explicitly requests a new session).
  - Interactive input: `{"request_id":"...","action":"input","message":"..."}`.
  - Cancel: `{"request_id":"...","action":"cancel"}` (submitting cancellation records intent rather than proving the remote process has exited).
- Feishu `cc-connect` entries automatically carry `CC_PROJECT` and `CC_SESSION_KEY`. Pass available `chat_context` (including a real `thread_root`) straight through so the receiver replies in the original conversation via configured Bot mappings without history or permission preflights. Notification delivery depends on configured `cc-connect`/notification outlets, whereas task records and results succeed independently of notifications.

## Existing Loops and local agents

When your execution context supplies a scoped `tool_url` (the same endpoint passed to `call.py --url`), preserve it so the platform attaches the request to your active Task while keeping Run ownership on the source platform:

```sh
loop-anything client dispatch submit --tool-url 'EXISTING_SCOPED_TOOL_URL' --arguments '{"location":"group","agent_id":"papers","message":"..."}'
```

- When native `collaborate(action="request"|"read")` tools are already provided in your environment, call them directly without a CLI wrapper—and never bypass a scoped endpoint to submit unlinked standalone requests.
- Background nodes supplied with `platform_url`, `run_id`, and `token` should pass `--platform-url`, `source:{run_id,task_id}`, and `token` to preserve Task association.
- To target a named agent on the local platform without publishing to remote teams, pass `--platform-url` with `location:"local"`.
- Loop nodes pausing for assistance use `collaborate(action="wait")` + `finish` to restore their real original session; for automatic session recovery in an ordinary chat, adopt the session with `collaborate(action="start")` first.
- Feishu Base maintains human-readable views for the Agent directory, requests/results, and machine heartbeats (hiding raw protocol JSON by default and deriving online status from heartbeats). Receivers publish directory and acceptance settings—edit purpose descriptions on the owning platform, and always use `agents`, `read`, and `wait` rather than scanning or manually parsing the entire Base.

`client dispatch` stores team connections and per-request origin mappings in `~/.config/loop-anything-dispatch` (override with `--config-dir` or `LOOP_ANYTHING_DISPATCH_HOME`).
