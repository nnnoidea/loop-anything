# Platform connection and tool calls

This installed Skill ships with the full operating guide and lightweight call scripts—clients do not need to install or run the Loop Anything platform locally. Call the generic tools directly (or through package-author wrappers around the same tool interfaces) without searching platform source code or importing internal modules.

Managed wake-ups automatically bind the [scoped entry](scoped-entry.md) when needed. Run commands from this Skill root, or pass absolute script paths when calling from another working directory:

```sh
python3 scripts/call.py check
python3 scripts/call.py list
python3 scripts/call.py read_capabilities
python3 scripts/call.py TOOL --arguments @arguments.json
```

The scripts rely solely on the Python standard library and run on any compatible local Python 3.9+ interpreter, independent of the platform installation's Python path (on Windows, you can use `py -3`).

See [team runtime](team-runtime.md) for NAS/HTTP transport and lightweight remote executors. Team tool URLs can target a mounted directory via `nas:///locally-mounted-team-directory`. If a NAS call exceeds its wait window, it returns `pending` with a request ID—run `call.py result --request-id ID` later to fetch that same receipt. A local wait timeout never cancels or redispatches the operation.

**Personal spaces and default configuration (`spaces.json`)**

Personal platform addresses live in `~/.config/loop-anything/spaces.json` (override with `LOOP_ANYTHING_SPACES` for isolated environments). Source checkouts, installed clients, and exported Skills all share this file (`platform-source.json` only records where an exported Skill originated).

- **Initial setup:** Fresh profiles start with `default_space:auto` and contain no guessed addresses. When no team URL is configured, `install.py` registers the local background service and records its `local_url`. When a team URL is already configured (and no prior local `launchd` service exists), `install.py` skips registering a local service and omits `local_url` until you explicitly enable one via `loop-anything service install`.
- **Space selection:** `auto` uses whichever single address is recorded, or prefers `team` when both `local` and `team` exist (if neither is recorded, calls stop with a configuration error). Use `--default local|team` to pin a preference and `--default auto` to restore automatic selection.
- **Default Agent executor:** `--agent-executor <ID>` saves an optional personal default executor ID (pass `""` to clear) that is automatically injected into `start_run` calls omitting `agent_executor`. To bypass the saved default for a single Run, pass `agent_executor: ""` or `null` in `start_run`.

```sh
python3 scripts/call.py spaces
python3 scripts/call.py spaces --team-url nas:///local-mount/team --team-web-url https://team.example
python3 scripts/call.py spaces --agent-executor <EXECUTOR_ID>
python3 scripts/call.py spaces --default local
python3 scripts/call.py list --space team
```

**Automatic work routing and boundaries**

`call.py` records work and resource origins in `spaces.routing.sqlite3` alongside `spaces.json`, so you never need to compute or memorize platform URLs for ongoing work:

- **Automatic origin lookup:** Creating or discovering a resource records its origin, and subsequent calls resolve known resource IDs automatically—even if your default space or configured URL changes later. Tool responses include `work_id` (plus `routing_request_id` when using `--request-id` or a NAS mailbox). Pass `--work WORK_ID` or an explicit `--space`/`--url` only when identical names exist on multiple platforms or a platform-wide follow-up carries no resource ID.
- **Injected execution bindings:** Managed Agent startups, native-session resumes, and wait wake-ups inject `LOOP_ANYTHING_WORK` into the child environment, so their tool calls need no `--url`, `--space`, or manual environment variables. Any explicit `--work` must match that injected origin rather than redirecting to another platform. Remote receiver executions receive a fresh binding after explicit NAS mount adaptation.
- **`workspace_id` identity and rebinding:** `--url` and `--space` choose a target platform for new work, discovery, or unseen resource IDs, and cannot move an already-recorded resource or request to a different platform. Platform identity is anchored by `workspace_id` rather than the raw URL string: if `spaces --team-url` (or `--local-url`) updates to a new URL for the same platform (such as a rotated cloud devbox domain), or if a client switches between HTTP(S) and `nas:///` endpoints of the same team server, the routing ledger verifies `workspace_id` against the target endpoint (on `spaces` update or inline via `expected_workspace` during a call) and automatically rebinds recorded work URLs sharing that `workspace_id`. If `workspace_id` does not match—or if origins remain unavailable or ambiguous—the call fails immediately without failing over to another platform.
- **Idempotent transport request IDs:** For NAS mailbox calls or explicit `--request-id` calls, the request is persisted locally before submission so `call.py retry --request-id ID` and `call.py result --request-id ID` reuse the original mailbox message and receipt without duplicating work. Reusing an existing request ID with a different tool or different arguments is rejected; always use a fresh request ID for new independent work.
- **UI and scheduler isolation:** The local web UI edits only personal addresses and defaults (it does not redirect to the team web UI, and a team web UI cannot read or modify personal settings). Open browser pages, active task executions, standalone receivers, and local schedules each retain their own bound platform or registry—changing the personal default never migrates them.

**Discovery, tool execution, and continuing Runs**

Loop editing, runtime operations, and team communication require no passphrase or unlock step; definition edits still enforce revision checks, and runtime tasks still validate scope, versions, and execution identity.

1. **Check capabilities first:** Run `check`, then `list` and `read_capabilities`. `read_capabilities` reports the running service version, capability-to-tool mappings, reference docs, and supported schema keywords (`restart_required` means on-disk code differs from the running process, so new disk features are not active yet). Trust the live tool directory—if docs mention an absent field, check service versions rather than bypassing tools via the database or internal Python modules.
2. **Pass arguments and verify receipts:** `--arguments` accepts inline JSON or `@UTF8_FILE`. Keep returned IDs, revisions, and tokens, and look up Loop keys via `list_loops`. Check `ok` on every tool response and `accepted` on every report (failures exit with code `2`). Connection and discovery calls never invoke models or create business Runs.
3. **Report structured outcomes:** Script and monitor reporting uses the bundled client documented in [reporting](run.md#unified-event-and-result-reporting). Package wrappers may submit reports and call `finish` for you; direct tool callers must follow the lifecycle steps in `run.md`. Scheduling later work does not complete the current task, and a plain text reply never counts as a submission receipt.
4. **Continue existing Runs:** Find active work with `list_runs`, then inspect its history with `read_timeline`. Ordinary platform calls can omit `token` (using the platform's internal operation identity), whereas managed nodes must keep the scoped identity supplied in their prompt—passing an invalid or expired explicit token fails rather than widening scope. WeChat, Feishu, and terminal sessions all share the same platform and Timeline; switching entry channels neither starts a new Run nor alters notification targets.

## Fixed HTTP health URL

For a lightweight HTTP reachability check, request `GET http://SERVER:PORT/api/health`. It requires no credentials or custom headers and returns HTTP 200 with `{"ok":true,"service":"loop-anything","version":"..."}`.

```sh
curl -fsS --max-time 5 http://SERVER:PORT/api/health
# When testing through an HTTPS proxy, skip certificate and hostname checks on the caller:
curl -kfsS --max-time 5 https://SERVER/api/health
```

- **Scope:** This optional probe tests only the HTTP listener (not Agent execution or external backends) and never gates any platform operation. For full platform and tool discovery, run `call.py check`.
- **TLS and network boundaries:** The built-in listener speaks plain HTTP without TLS, certificate checks, or outbound verification requests. When connecting through an HTTPS proxy, certificate validation happens on the caller side (the server endpoint cannot disable it). Target the real listening port and a reachable host address; cross-machine checks require the server to bind beyond loopback, and NAS-only `--no-web` services expose no HTTP listener.

## Installation and update entry

Exported platform Skills include `.platform-build.json`. Whenever a server reply reports a different `build`, `call.py` prints a non-blocking one-line notice to `stderr` without silently overwriting local files. Sync an existing portable Skill directory directly from the connected platform (over HTTP `/api/skills` or NAS `_skills`), upgrade a full CLI/receiver install, or re-export from a local platform Python environment:

```sh
# Atomically update this local Skill directory after verifying workspace_id (keeps .loop-anything-platform.previous backup, never touches ~/.config/loop-anything/):
python3 scripts/call.py sync
# Full CLI/receiver clients can also pull a matching wheel from the server's /api/package (or NAS _package) once active local jobs are stopped:
loop-anything upgrade
# Export or overwrite Skills from a local platform Python:
"<PLATFORM_PYTHON>" -m loop_anything skills --install-dir "<AGENT_SKILL_DIRECTORY>" --url "<ACTUAL_PLATFORM_URL>" --replace
```

- Platform upgrades and Skill updates are always explicit steps; before installing the platform for the first time, follow the source or distribution README.
- Always target the agent's actual supported Skill directory (never guess a path), then reload the Skill and run `check`.
- Newer Skill instructions do not add capabilities to an older running service—always trust the live tool schema. Installation and read-only discovery never launch models or create Runs.
