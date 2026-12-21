# Local scheduling

Use `loop-anything client local` to register and explicitly start personal timers, condition checks, and team receivers. The command comes with the standard installation (`python3 install.py`). The examples below use the Python path returned by the installer.

Without `--root`, use the local platform registry from personal spaces settings (or the local platform’s default .schedules directory). An explicit `--root` selects standalone scheduling; a cluster can use a personal NAS directory. Use `list` to find, reuse, or update existing registrations. Registration does not start work. `start` the specific ID only when execution is requested. Moving machines or reloading the client must not automatically start historical jobs.

The local platform webpage and `client local` without `--root` use the same personal task registry. This remains local even when the default tool space is team. An explicit `--root` chooses another standalone registry; those jobs are not automatically shared or copied into a platform. Reading the registry never starts work. Personal/local schedules (`--space local` and standalone `client local`) never auto-resume on service or machine restart, whereas non-receiver schedules started inside a hosted team service (`serve --space team`) persist their enabled state and auto-resume across team service restarts.

```sh
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules list
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules register task.json
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules start <RETURNED_ID>
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules show <ID>
"<CLIENT_PYTHON>" -m loop_anything client local --root /nas/users/me/schedules stop <ID>
```

`start` is a persistent process; it accepts multiple IDs and defaults to `--jobs 4`. Normal stopping closes the current action. Registrations survive machine shutdown. Use the user's existing terminal/process supervision for persistence, without configuring login startup by default. `stop` submits a request; verify the outcome with `show`. Killing the scheduler may leave child processes. `offline` does not prove completion, and an unconfirmed old execution blocks another start of the same registration.

`show.execution` identifies the action, host, PID/process group, start time, and captured original session. Only after actually confirming that a leftover action stopped, release its occupancy with `confirm-stopped <REGISTRATION_ID> --execution-id <ACTION_ID> --confirmed-stopped`. This does not start work and is unnecessary for normal registration, inspection, or clean restarts.

## Definitions and examples

Run a command periodically:

```json
{"name":"Organize artifacts","description":"Organize local artifacts every ten minutes","every":600,"command":["python3","/nas/me/organize.py"]}
```

Check an external condition and execute once when it holds:

```json
{"name":"Analyze after training","every":60,"check":["python3","/nas/me/check_training.py"],"command":["codex","exec","-"],"stdin":"Training has ended. Analyze the agreed results directory.","cwd":"/nas/me/project","agent_cli":"codex"}
```

- Choose either positive seconds in `every` or a timezone-aware ISO `at`. Explicitly starting a past `at` executes once immediately; reading old registrations never backfills execution.
- Optional `until` is the exclusive deadline for starting new checks/actions. Use an ISO timestamp with timezone (for example `"until":"2026-11-23T20:00:00+08:00"`). At the cutoff the schedule expires; an action already started can finish. Use the separate `timeout` for a per-invocation runtime limit.
- `check` exits 0 when satisfied, 1 to continue waiting, and another code on check failure. Checks default to a 60-second maximum. Conditional jobs default to one action; set `repeat:true` for intentional periodic use.
- An unconditional `every` repeats by default, measured from the previous completion, without overlap or accumulating missed occurrences. `repeat:false` runs once.
- `command` and `check` are argv arrays; invoke a shell explicitly for shell syntax. Optional fields include `cwd`, `stdin`, positive-seconds `timeout`, and `agent_cli`. An interactive CLI can set `terminal:true` and receive instructions via `{{prompt}}` / `{{prompt_file}}`.
- `register task.json --id ID` changes the definition for the next explicit start. Normal check/action failures stop that job and preserve the error rather than repeating unknown side effects.
- Retain only the latest result and bounded diagnostics. When a recoverable native session is identified, store its ID rather than copying the conversation. Commands write business artifacts to the user-agreed location.

When supporting managed planning, prefer a Run/Task/monitor wake or a deterministic `check`. A schedule that repeatedly launches an Agent merely to look for change requires the user's agreed cadence and stopping condition. Explain why no reliable trigger works and wait for the user's decision before registering or starting it; reuse explicit instructions already given. Ordinary scheduled work that the user actually requested can proceed.

Wake an agent only for actions requiring judgment; scripts perform recurring checks. Use `client tool <TOOL> --url <NAS_OR_HTTP_URL>` or the bundled `scripts/call.py` with its saved connection to submit team-platform operations. Do not access the service database directly.

## Act as a team receiver

```json
{"name":"Local receiver","every":1,"receiver":{"server":"nas:///nas/team/loop-anything","name":"My compute node","capacity":2,"accept_kinds":["agent"]}}
```

`server` also accepts reachable HTTP(S). `capacity` defaults to 1, range 1–8. Optional `accept_kinds` (non-empty subset of `["agent", "command", "external"]`) restricts which implementation kinds this receiver accepts—for example, `"accept_kinds": ["agent"]` on a personal laptop paired with `loop-anything spaces --agent-executor <EXECUTOR_ID>` so only unbound Agent/routing tasks run locally while cluster scripts stay on the server or cluster executors. After registration and explicit start, `show` returns `runtime.executor_id`, also discoverable through platform `executors(action="list")`. Concurrent receivers use different registration IDs. Select the returned executor ID in a node or named agent's `implementation.executor` (or per-Run `start_run(..., agent_executor=...)`). Required CLIs, working directories, and credentials must be available on the receiver.

When `server` is an HTTP(S) URL (including an office identity-proxy HTTPS gateway while the central server keeps default NAS callbacks for cluster containers), the HTTP receiver automatically rewrites `platform_url` and `execution_url` in dispatched task contexts to use its own configured `server` URL, preserving scoped `/communication/<id>/<token>` paths.

The receiver executes processes; the team service advances the Loop state machine. Temporary disconnection records errors and keeps checking. Service restart reconnects original calls; receiver restart does not replay accepted commands with unknown results. A cancellation received before startup reports not-executed; already-started commands follow the original stop process. Task sessions resume on the original executor; preserve native CLI history on NAS when needed.

The NAS address is only a mailbox; server data may be private to that server. Declared package scripts and Skills—together with the server's matching `platform_skill` helper scripts for its active `build`—arrive with requests and are materialized in the receiver's cache (`resource_root` for Loop assets and `platform_skills` for platform helpers). Use those local instruction paths, or join a declared relative Skill `path` to `resource_root` when a later tool reply contains a server path. Receivers report `receiver_revision` during handshake/polling; if older than the server's minimum required revision, the receiver is marked `upgrade_required: true` and paused from receiving new tasks until active local jobs are stopped and `loop-anything upgrade` pulls the matching package from the server. External business data, Agent CLIs, credentials, and explicitly configured working directories still need to be available locally.

Remote queues and receipt waits are advanced by the service scheduler without occupying a service execution thread continuously. The receiver persists completed results before acknowledgement so network retries resend results, not commands. Use `executors(action="read_call")` for status and complete results.

Use the local mount path for NAS. Working directories and platform-generated tool/Skill references are adapted through explicit fields; ordinary parameters, instructions, replies, and command arguments remain unchanged. An argument needing the team directory can use `{{team_root}}/relative/path`. Other business files and CLIs must be available on the executor.
