# Local scheduling

Use `loop-anything client local` to register and explicitly start personal timers, condition checks, and team execution receivers. The command is included with the standard installation (`python3 install.py`); the examples below use the Python path returned by the installer.

- **Personal vs. standalone registries:** Omitting `--root` uses your local platform registry from personal `spaces.json` settings (or the local platform's default `.schedules` directory), which is shared with the local platform web UI and stays local even when your default tool space is `team`. Passing `--root` selects an isolated standalone registry (such as a personal directory on cluster NAS) whose jobs are never copied or shared into a platform automatically.
- **Explicit start only:** Reading the registry (`list`, `show`), registering a job (`register`), reloading the client, restarting the local service, or switching machines **never** starts work automatically. Run `list` first to find, reuse, or update existing definitions, and call `start <ID>` only when execution is requested. Note that personal/local schedules (`--space local` and standalone `client local`) stop with the machine and never auto-resume on restart, whereas non-receiver schedules started inside a hosted team service (`serve --space team`) persist their enabled state and auto-resume across team service restarts.

```sh
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules list
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules register task.json
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules start <RETURNED_ID>
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules show <ID>
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules stop <ID>
```

**Process supervision, stopping, and leftover executions**

- `start` runs as a persistent foreground supervisor (accepting multiple IDs and defaulting to `--jobs 4`). Registrations survive machine shutdown; use your normal terminal multiplexer or process supervisor for persistence without configuring OS login auto-start by default.
- `stop` submits a graceful stop request that closes the active action—verify the outcome with `show`.
- Force-killing the scheduler can orphan child processes: an `offline` status does not prove completion, and an unconfirmed prior execution blocks starting that registration again. Inspect `show.execution` (action ID, host, PID/process group, start time, and captured original session), verify the leftover process has genuinely exited, and then release occupancy with `confirm-stopped <REGISTRATION_ID> --execution-id <ACTION_ID> --confirmed-stopped` (this starts no work and is unnecessary for normal registration, inspection, or clean restarts).

## Definitions and examples

Run a command periodically:

```json
{"name":"Organize artifacts","description":"Organize local artifacts every ten minutes","every":600,"command":["python3","/nas/me/organize.py"]}
```

Check an external condition and execute once when it holds:

```json
{"name":"Analyze after training","every":60,"check":["python3","/nas/me/check_training.py"],"command":["codex","exec","-"],"stdin":"Training has ended. Analyze the agreed results directory.","cwd":"/nas/me/project","agent_cli":"codex"}
```

- **Timing (`every`, `at`, `until`, `timeout`):** Specify either positive seconds in `every` or a timezone-aware ISO timestamp in `at` (explicitly starting a past `at` executes once immediately; merely reading old registrations never backfills missed runs). Optional `until` sets an exclusive timezone-aware ISO deadline for starting new checks/actions (e.g., `"until":"2026-11-23T20:00:00+08:00"`), allowing any already-running action to finish, whereas `timeout` (positive seconds) caps per-invocation runtime.
- **Condition checks vs. unconditional intervals:** `check` exits `0` when satisfied, `1` to keep waiting, and any other nonzero code on check failure (60-second default check limit). Conditional jobs execute `command` once by default (`repeat:true` enables periodic re-triggering). Unconditional `every` jobs repeat by default—measured from the previous completion without overlapping runs or accumulating missed ticks (`repeat:false` runs once).
- **Command contract and storage:** `command` and `check` take `argv` arrays (invoke a shell explicitly for shell syntax), with optional `cwd`, `stdin`, `timeout`, and `agent_cli` (interactive CLIs can set `terminal:true` and consume `{{prompt}}` or `{{prompt_file}}`). `register task.json --id ID` updates a definition for its next explicit `start`. Unhandled check or action failures stop that job and preserve the error rather than repeating unknown side effects. The registry keeps only the latest result, bounded diagnostics, and any identified native session ID (rather than copying transcripts); commands write business artifacts to user-agreed paths.
- **Prefer deterministic triggers over Agent polling:** For managed planning, prefer Run/Task/monitor wake-ups or a deterministic script `check`—let scripts perform recurring checks and wake an Agent only when judgment is needed. Never register or start a schedule that repeatedly launches an Agent merely to check for changes without the user's agreed cadence and stopping condition: explain why no deterministic trigger works and wait for their decision first (reusing explicit scheduling instructions already given). Submit team-platform operations via `client tool <TOOL> --url <NAS_OR_HTTP_URL>` or `scripts/call.py` with its saved connection—never open the service database directly.

## Act as a team receiver

```json
{"name":"Local receiver","every":1,"receiver":{"server":"nas:///nas/team/loop-anything","name":"My compute node","capacity":2,"accept_kinds":["agent"]}}
```

- **Registration and `accept_kinds`:** `server` accepts either a `nas:///...` mailbox URL (using this machine's local NAS mount path) or a reachable HTTP(S) URL. `capacity` defaults to `1` (range `1`–`8`). Optional `accept_kinds` (non-empty subset of `["agent", "command", "external"]`) restricts which node kinds this receiver accepts—for instance, `"accept_kinds": ["agent"]` on a personal laptop paired with `loop-anything spaces --agent-executor <EXECUTOR_ID>` routes unbound Agent/flow tasks locally while cluster scripts stay on the server or cluster executors. After registration and explicit `start`, `show` reports `runtime.executor_id` (also listed in `executors(action="list")`). Concurrent receivers require distinct registration IDs. Target the executor ID in a node or named agent's `implementation.executor`, or per Run via `start_run(..., agent_executor=...)`. Required CLIs, working directories, business files, and credentials must exist on the receiver.
- **HTTP(S) gateway URL rewriting:** When `server` is an HTTP(S) URL (including an office identity-proxy HTTPS gateway while the central server keeps default NAS callbacks for cluster containers), the HTTP receiver automatically rewrites `platform_url` and `execution_url` in dispatched task contexts to use its own configured `server` URL, preserving scoped `/communication/<id>/<token>` paths.
- **Execution lifecycle and recovery:** The receiver runs local processes while the team service advances the Loop state machine (scheduling remote queues and receipt waits asynchronously without holding a server worker thread). Completed results are persisted locally before acknowledgement so network retries resend saved results rather than re-running commands; inspect status and complete results with `executors(action="read_call")`. Temporary disconnects record errors and keep polling. A service restart reconnects original calls, whereas a receiver restart never replays accepted commands with unknown outcomes. Pre-startup cancellations report not-executed; already-started commands follow standard stop handling. Task sessions resume on their original executor (keep native CLI history on NAS when cross-container persistence is needed).
- **Cached assets, helpers, and `upgrade_required`:** Because a NAS URL is strictly a mailbox (server data may be private), declared package scripts and Skills—plus the server's matching `platform_skill` helper scripts for its active `build`—arrive with each request and materialize in the receiver's local cache (`resource_root` for Loop assets, `platform_skills` for platform helpers). Use those local instruction paths, or join a declared relative Skill `path` onto `resource_root` when a later tool reply contains a server path. Receivers report `receiver_revision` during handshake/polling; if older than the server's minimum required revision, the receiver is marked `upgrade_required: true` and paused from receiving new tasks until active local jobs stop and `loop-anything upgrade` pulls the matching package from the server.
- **Mount adaptation:** Only explicit working-directory and platform-generated tool/Skill reference fields are adapted across differing local NAS mount paths; ordinary parameters, instructions, replies, and `argv` arguments stay unchanged. Use `{{team_root}}/relative/path` in arguments needing the local team mailbox root.
