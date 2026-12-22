# Optional adapter: cc-connect

This bundled adapter implements the [generic notification interface](notifications.md) for `cc-connect`. Terminal-only workflows and other chat bridges do not require `cc-connect`, and Loop Anything itself does not create Bots, manage chat sessions, or start the bridge daemon for users.

## Prerequisites

- [cc-connect](https://github.com/chenhg5/cc-connect) is installed, configured, and connected to your target messaging channel on the platform host, with Python, the bundled adapter script, and the `cc-connect` CLI available locally (and the entry agent using the same platform instance).
- Channel features, Feishu/WeChat login steps, Bot permissions, and rate limits depend on your `cc-connect` version—follow its upstream documentation, and verify live channel delivery end-to-end (configuring the adapter alone is not a real-channel test).
- **Local Unix socket delivery:** Outbound notices run `cc-connect send` over `cc-connect`'s local Unix socket (`run/api.sock`), created automatically by the bridge's main process—no separate socket daemon, HTTP management server, or HTTP token is needed. Working interactive Bot chat does not automatically prove CLI socket access: on socket errors, inspect bridge startup logs and confirm the active data directory (`cc-connect` resolves `run/api.sock` via `--data-dir`, then `CC_DATA_DIR`, then its user default). Save the resolved directory once via `notifications_config(action="configure_cc_connect")` rather than writing custom senders or per-message preflights.

## Local setup and Bot discovery

Read current local bridge settings, `revision`, and discovered Bots with `notifications_config(action="read_cc_connect")`. Bridge setup is shared across platforms running under the same OS user, stays strictly local (never exported in Loops or NAS), and leaves all Bot credentials inside `cc-connect`'s own configuration.

When unset, locate the running bridge's actual `config.toml` and call `notifications_config`:

```json
{"action":"configure_cc_connect","revision":0,"connection":{"config_path":"/actual/path/config.toml","executable":"/actual/path/cc-connect"}}
```

- **Path resolution:** `executable` may be omitted when `cc-connect` is on `PATH`; `config_path` is never guessed. `data_dir` is read from `config.toml` (pass an explicit absolute `data_dir` override for a different runtime directory or a relative configured path); if none is configured, `--data-dir` is omitted so `cc-connect` uses its default. Note that reading a config file on disk does not prove the running bridge process loaded it—ensure edits are active in the running daemon. Pass `connection={}` to clear local setup.
- **Passive Bot discovery:** `notifications_config(action="read_cc_connect").bots` returns `project`, `platform`, `label`, `selectable`, and any ambiguity reasons—never secrets. Do not parse private config files yourself, write custom send scripts, or create a named outlet for every Bot. Multiple same-platform Bots inside one project are flagged as ambiguous and not auto-selected in the UI, while tools still accept explicit user-supplied `{project, platform}` references without using config file readability or discovery list membership as save gates (`cc-connect` handles final selection). Calling `read_cc_connect` refreshes discovery without installing/starting Bots or sending test messages.

Bind a named agent directly to its discovered Bot via `communication` (`notification_bot:null` clears the mapping):

```json
{"action":"config","operation":"agent","agent_id":"papers","agent":{"notification_bot":{"project":"papers","platform":"feishu"}}}
```

Named agents use `notification_bot` (`notification_route` is not a named-agent setting), and changing a Bot mapping never alters the agent's CLI command or execution sessions.

## Follow the original conversation automatically

When invoked from a `cc-connect` chat, `call.py` forwards `CC_PROJECT`, `CC_SESSION_KEY`, and available `chat_context` alongside business tool requests, persisting the entry Bot, raw session key, chat/topic identifiers, and real root message ID. Notification routing requires no native agent-session registration (see [entry/session registration](communication.md#entry-agents-and-session-registration) for CLI process continuation).

- **Bot selection:** Known direct chats reply through the entry Bot. In group or unknown chat types, execution acceptance and result notices prefer the named agent's mapped `notification_bot`, falling back to the entry Bot when unmapped.
- **Inherited origin:** Nested assistance inherits the original entry conversation unless overridden by an explicit `notification_route` or `chat_context`—destinations never drift to whichever chat window an agent happens to use later.
- **Strict `cc-connect send` boundary:** Sending uses the saved binary and data directory directly (without rereading `config.toml` or Bot directories on each send—re-run setup if the bridge directory moves). The adapter never queries membership, permissions, chat type, or topic settings, never calls Feishu APIs directly, and never reads or copies Bot secrets into the Loop service. **Never use `cc-connect` relay send for notifications—it invokes the target agent again.**
- **Thread roots vs. topic IDs:** When `thread_root` is present alongside a recognized thread-form session, the platform constructs a root reply target from that actual root message ID (existing root targets and other formats pass through unchanged; without a root, the raw `session_key` passes straight to `cc-connect` without history lookups or credential hunting). **Never substitute a topic/thread ID for a root message ID**—`cc-connect` (`main` `9bef91f` verified) reconstructs uncached reply targets from root message IDs, whereas a raw thread ID is not a message ID (Loop adds no extra preflight layer, and support across every bridge version or topic format remains governed by `cc-connect`).
- **Receipt-based fallback:** The running bridge handles delivery, group membership, and threads while Loop preserves the original session target without downgrading thread replies to the group timeline. Fallback to the entry Bot triggers **only** on concrete receipt outcomes from the send attempt: missing binary, execution permission error, explicitly absent/unconnected socket, missing project, or Feishu's explicit Bot-not-in-chat rejection (`230002`). Other errors, disconnects, or timeouts are recorded without switching Bots automatically.

Direct HTTP or MCP clients can supply `chat_context` explicitly:

```json
{"chat_context":{"platform":"feishu","entry_project":"ENTRY_BOT_PROJECT","session_key":"feishu:oc_chat:root:om_root"}}
```

Include `chat_id`, `thread_id`, and `thread_root` whenever present in the entry event (`chat_type` is optional and otherwise unknown). Workers cannot overwrite a recorded entry origin, and ordinary `cc-connect` root sessions are parsed and persisted automatically without extra environment variables.

## Named platform outlets

Direct Bot mappings and original-chat replies need no named outlet. Create one only for a fixed destination—such as group notifications without a chat origin (see [group notification priority](communication.md#per-machine-group-outlets-and-priority)). Read current channels and `revision` with `notifications_config(action="read_channels")`, preserve existing entries, and save with `notifications_config(action="set_channels")`:

```json
{"action":"set_channels","revision":0,"channels":{"research-updates":{"label":"Research updates","cc_connect":{"project":"research","platform":"feishu"},"destination":"RAW_FEISHU_SESSION_KEY"}}}
```

Omit `command`, `cwd`, `identity`, and `channel`—the platform resolves the `cc_connect` Bot reference automatically while generic command outlets keep their standard contract.

This adapter is outbound-only and does not take over chat entry; when a user answers a question in chat, an agent reads the Timeline and submits `send_event`.

## Generate a send command for the current chat

Prefer platform bridge setup tools for `cc-connect` and named command outlets for other notification adapters. When you want to snapshot a per-Run send command directly from an agent running inside the target chat, run at the Skill root:

```sh
python3 scripts/notify_cc_connect.py --print-command > notification-command.json
```

`--print-command` sends nothing: it reads `CC_PROJECT`, `CC_SESSION_KEY`, and optional `CC_DATA_DIR` (accepting explicit `--executable` and `--data-dir` overrides) and outputs a JSON `argv` array pinned to that chat and local paths. Missing project, session, or executable exits with an error rather than guessing.

Pass the generated command when starting a new Run:

```sh
python3 scripts/call.py start_run --notification-command @notification-command.json --arguments @startup.json
```

Or update an existing Run in place (acquiring global scope and supplying the latest settings version with `"action":"change_settings"` inside `@changes.json`):

```sh
python3 scripts/call.py control_run --notification-command @notification-command.json --arguments @changes.json
```

Once saved on the Run, the temporary JSON file is no longer needed at runtime, though the local adapter script and `cc-connect` executable paths must remain valid. The command stays bound to the chat where it was generated—switching chats later does not alter it unless you explicitly reconfigure the destination.

## Sending behavior

At delivery time, the background service pipes notification JSON to `scripts/notify_cc_connect.py`, which invokes:

```text
cc-connect send --project SELECTED_PROJECT --session SELECTED_SESSION --data-dir SELECTED_DIRECTORY --stdin
```

Flags pass via `argv` while the formatted message body passes via `stdin`—including the Run title, notification text, available task node/status, question reply instructions (with compact `run_id`/`id` references), and optional `web_url`, `compare_url`, or `request_id` links. The adapter returns `delivered:true` only upon `cc-connect` confirmation; failures and timeouts follow standard notification recording and retry rules.
