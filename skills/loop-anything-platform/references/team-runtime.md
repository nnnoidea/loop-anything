# Team platform operation

Install Loop Anything with `python3 install.py`. A single unified installer sets up the CLI, task tools, team receiver, Skill exporter, and optional local platform without prompting for a server vs. client role (server and client remain internal runtime responsibilities within the same application).

- **Smart local-service default:** When a team URL is already configured (via `--team-url` or an existing `team_url` in personal `spaces.json`, with no prior local macOS `launchd` service), `install.py` skips registering the macOS local background service and omits a default `local_url` so team members do not run a redundant local instance. Run `loop-anything service install` anytime you want a private local platform. When no team URL is configured, the local background service is enabled by default.
- **Space ownership vs. execution host:** Automatic space selection uses recorded addresses and prefers `team` when both `local` and `team` exist, unless overridden by user preference. A space owns Runs and records while execution hosts are configured independently—allowing a central team Run to execute individual tasks on a team member's machine.

## Team onboarding modes (update central server only)

Routine platform updates only need to be deployed on the central team server (`serve --space team`). Team members connect in one of three ways depending on their workflow:

1. **Everyday interaction and viewing (most members, no platform install needed):** Reuse the exported `loop-anything-platform` Skill directory (whose `scripts/call.py` uses only the Python 3.9+ standard library), configure your connection and profile with `python3 scripts/call.py spaces --team-url <HTTPS_OR_NAS_URL>` (prefer HTTPS on the office network and `nas:///...` inside cluster containers) and `python3 scripts/call.py profile --name "<Name>"`, and browse Runs in the central team web UI. When the central server build updates, `call.py` prints a non-blocking `stderr` notice; run `python3 scripts/call.py sync` to verify `workspace_id` and atomically update the local Skill directory without touching `~/.config/loop-anything/`.
2. **Remote node or personal-machine Agent execution:** Install Loop Anything once and explicitly start a `client local` `receiver`. On personal laptops or devboxes, set `"accept_kinds": ["agent"]` and run `loop-anything spaces --agent-executor <EXECUTOR_ID>` so unbound Agent nodes run locally while cluster data and training scripts stay on the server or cluster executors. Each dispatched task automatically delivers matching platform helper scripts for the server's active `build` into the receiver's cache; clients only need `loop-anything upgrade` (pulling a matching wheel from `/api/package` or NAS `_package`) when `receiver_revision` falls below the server minimum and the executor is flagged `upgrade_required`.
3. **Loop authoring and private offline replay:** Enable the local platform service on demand (`loop-anything service install` or `serve`) for private Loop drafts and isolated regression replay.

## Use the installed tools

```sh
python3 install.py --team-url https://team.example
loop-anything spaces --team-url nas:///local-mount/team/loop-anything
loop-anything spaces --agent-executor <EXECUTOR_ID>
loop-anything skills --install-dir <AGENT_SKILL_DIRECTORY> --url nas:///local-mount/team/loop-anything
loop-anything tool list_loops --space team
loop-anything client local list
```

- The platform Skill links to [dispatch](dispatch.md) and [local scheduling](local-scheduling.md) whenever a Loop design requires them.
- `client tool` exposes the full transport options of `call.py`, while `client local` manages jobs through the local scheduler (receivers and personal jobs always require an explicit start).
- Work origins stay bound by `workspace_id` (and rebind automatically if the same `workspace_id` rotates URLs or mixes HTTP and NAS endpoints). Exporting or syncing Skills never modifies personal addresses or default space settings.

## Host the team platform after installation

Configure team hosting with the runtime `serve` commands below—these are runtime arguments, not separate installers. On macOS, if a local background service is already running on the same database or port, stop it first with `loop-anything service stop`.

## Connect to the team service

```sh
"<PLATFORM_PYTHON>" -m loop_anything --db /srv/loop-anything/workspace.sqlite3 serve --space team --team-dir /nas/team/loop-anything --port 8767
# Provide NAS tools without HTTP or a web interface.
"<PLATFORM_PYTHON>" -m loop_anything --db /srv/loop-anything/workspace.sqlite3 serve --space team --team-dir /nas/team/loop-anything --no-web
```

Each machine accesses the shared team directory through its own local mount path (NAS clients do not need network connectivity to the server's HTTP port). Register the mount with `loop-anything spaces --team-url nas:///local-mount/team/loop-anything`, then pass `--space team` for new calls. Existing work stays pinned to its original platform automatically; pass its returned `work_id` if resource names overlap across spaces.

**Unified NAS directory layout**

Point every communication entry at the same `TEAM_DIR` root; the platform manages the internal subdirectories:

```text
TEAM_DIR/
  api/        platform tool requests and receipts
  executors/  client process dispatch, progress, results, and session controls
  agents/     named-agent directory, assistance requests, and replies
```

- **Automatic `agents/` setup:** Starting `serve` with `--team-dir` initializes and connects the `agents/` team directory automatically. Pass that same `NAS_ROOT` (or `nas:///...` URL) to `communication(action="config", operation="team", link=NAS_ROOT)` for named-agent setup and to `dispatch.py join` for standalone dispatch—callers never need to append `agents/`.
- **Agent publication and transport priority:** Query `communication(action="status")` for the team ID and expose only user-confirmed named agents (connecting a directory never publishes agents automatically). Feishu Base keeps priority when enabled; joining a unified NAS root selects it for future NAS dispatch when no Base is preferred. Existing Runs, bindings, request IDs, and disabled memberships retain their state, and in-flight requests finish over their recorded transport without moving messages mid-execution.

**Server storage (`--db`) vs. NAS mailbox (`--team-dir`)**

`--db` configures server database storage independently of `--team-dir`, which acts strictly as a communication mailbox:

- The SQLite database, installed Loop packages, configuration, and final results can stay on private server storage where clients have no filesystem access.
- New mailboxes started without `--db` use the normal local default database path; existing databases must be selected explicitly with `--db` (nothing is moved or deleted automatically).
- NAS discovery reports the server's `database` path with `database_location:server` separately from the client's own mailbox path—never open the server database directly from a client.

**HTTP, hybrid transport, and HTTPS proxy gateways**

- `--space team --host 0.0.0.0` listens on a trusted internal network and can run alongside `--team-dir` for hybrid HTTP + NAS access. Both transports share the exact same tools, revision checks, execution identities, and native-session recovery (the service does not include a public-network authentication gateway).
- `--public-url http://reachable-host:8767` sets the HTTP callback URL rendered into server-generated task contexts (team mode defaults to NAS callbacks).
- **Hybrid HTTPS gateway boundary:** When exposing the central server to office machines through an identity-authenticating HTTPS proxy gateway whose domain is unreachable from cluster compute containers, **do not** set `--public-url` to that gateway domain. Keep default NAS callbacks on the server so cluster NAS executors can report back; HTTP receivers automatically rewrite `platform_url` and `execution_url` in dispatched task contexts to use their own configured `server` URL (preserving scoped `/communication/<id>/<token>` suffixes).
- **Health endpoint:** `http://SERVER:PORT/api/health` serves a lightweight plain-HTTP JSON probe without certificate checks (unavailable under `--no-web`, and starts no work). When testing through an HTTPS proxy, pass `curl -k`; see [health URL](connection.md#fixed-http-health-url).

**NAS timeouts, retries, and `outcome_unknown`**

NAS calls wait up to 30 seconds by default. A `pending` response means the request is still queued—do not submit a new request:

```sh
python3 scripts/call.py edit_loop --arguments '{"action":"create","name":"Research"}' --request-id api-my-operation --wait 0
python3 scripts/call.py result --request-id api-my-operation
```

- Retrying an existing `--request-id` requires identical arguments and executes at most once on the server; business `report_id` and version checks still apply.
- If the service crashes after executing an operation but before saving its receipt, the call reports `outcome_unknown`—inspect the target resource's live state before deciding how to proceed rather than retrying under a fresh request ID.
- Mailbox files live under `api/requests`, `api/history`, `api/replies`, and `api/rejected` (invalid input). Always inspect outcomes via platform tools rather than scanning raw JSON files on disk.

## Execute nodes on clients

Register and explicitly start a receiver on the client machine following the [local scheduling reference](local-scheduling.md), then inspect executor names, IDs, and online status via `executors(action="list")` (the protocol calls a receiving client an *executor*; it is not a separate installation role). Target an executor in `edit_loop`:

```json
{"action":"set_implementation","draft_id":"RETURNED_DRAFT_ID","revision":1,"node_id":"analyze","kind":"agent","executor":"RETURNED_EXECUTOR_ID","command":["codex","exec","-"],"cwd":"/nas/project"}
```

- **Supported kinds and filtering:** `executor` supports `agent`, `command`, and `external` nodes (both submission and observation run on the executor; omitting `executor` runs on the server host). A receiver registration may declare `accept_kinds` (a subset of `["agent", "command", "external"]`) so a personal laptop accepts only `["agent"]` tasks while the server rejects unsupported dispatches. Named-agent registrations also accept `executor` for central registration with remote execution, whereas `dispatch` keeps named-agent team-communication semantics and cannot be combined with `executor` on the same implementation.
- **Per-Run overrides and `agent_executor`:** To run a shared Loop centrally while routing only Agent work to a member's own machine—without editing the installed package's shared `loop-configs/<key>.json`—pass `config` (a single-Run snapshot override via `configuration.apply` for `inputs`, `bindings`, `implementations`, `flow_agent`, `agent_models`, and `skill_addendum`) and/or `agent_executor` on `start_run` (or save a personal default with `spaces --agent-executor <EXECUTOR_ID>`, bypassed per Run with `""` or `null`). `agent_executor` applies only to `kind="agent"` candidates (including `flow_agent`) that declare neither `executor` nor `dispatch` (explicit `config` settings take precedence), never redirects `command` or `external` cluster scripts, and propagates automatically to child Runs spawned by `kind="loop"` nodes. Running package `smoke` checks against a platform database also verifies that any `kind="loop"` candidate `loop.key` targets are installed on that platform.

**Execution ownership, session control, and asset delivery**

- **Responsibilities and live session tools:** The central service owns the business Run, Task state machine, directory, and notifications; executors run processes, persist acceptance receipts, and return results. Task context already supplies inputs, author Skills, and tools—do not rebuild custom polling, receiving, result-writeback, or log services. In context, `execution_executor` identifies the execution host while `self` identifies the connected team service. Use `executors(action="read_call", id=...)` to inspect a call's state, result, and associations; `executors(action="read_session")` to stream cursor-paginated terminal output (`prepare:true` returns the native session and resume command); and—on user request—`executors(action="control_session", operation="input"|"resume")` to send input or resume that exact process/session without a browser.
- **Non-blocking dispatch and durable receipts:** After dispatching a call, the service releases its worker thread and tracks progress and results asynchronously so offline executor queues never exhaust the server's worker pool. Receivers persist completed results locally before acknowledging completion, so network retries resend the saved result instead of re-executing the command. Pass large outputs as shared artifact file references.
- **Bundled assets, platform helpers, and `upgrade_required`:** Declared Loop package assets—plus the server's matching `platform_skill` helper files (`SKILL.md`, `scripts/*.py`, `references/*.md` keyed by the active server `build`)—travel with each execution request over NAS/HTTP and materialize in the receiver's local cache (`resource_root` for Loop assets, `platform_skills` for platform helpers). No shared server package filesystem is required, and routine server updates do not require reinstalling receiver clients. Package working directories and instruction paths resolve under `resource_root` (for later tool replies containing server-side Skill paths, join the declared relative `path` onto `resource_root`), while external datasets, CLIs, credentials, and explicit `cwd` paths belong to the receiver host. Receivers report `receiver_revision` during registration and polling; if older than the server's minimum revision, polling and `executors(action="list")` report `upgrade_required: true`, pausing new dispatches until upgraded via `loop-anything upgrade`.
- **Mount adaptation and payload bounds:** Cross-mount path adaptation applies only to explicit working-directory, platform-address, and resolved Skill-reference fields; business names, inputs, instructions, replies, and arbitrary `argv` strings remain untouched, and prompt templates render on the executor from structured context without heuristic prose substitution. Use `{{team_root}}/relative/path` explicitly in arguments needing the local mailbox root. Resource snapshots follow the 32 MiB request limit and declared assets follow the 20 MiB limit. Completed execution inbox messages and transport chunks are removed automatically while local caches stay with the receiver.
- **Wait/resume and crash recovery:** Waiting for assistance still uses `collaborate(action="wait")` + `finish`, resuming the exact native session on its original executor via its recorded ID and command (never `--last`). A service restart reconnects to original in-flight calls rather than launching duplicates, and a receiver exit or disconnect never triggers automatic redispatch. Accepted calls whose results were lost become `unknown`—always inspect the old process before calling `executors(action="confirm_stopped", id=..., confirmed_stopped=true)` to release occupancy (if a late terminal receipt arrived, read its actual result first). Confirming stoppage does not retry the task, and a receiver registration cannot run two instances concurrently.

## Persistence boundaries

- **Database locking and NAS mailbox scope:** Only the server opens its SQLite database; clients communicate exclusively over NAS or HTTP API. Before opening the database, the service locks both the database and its NAS mailbox—preventing two databases from consuming the same mailbox concurrently while the mailbox's recorded platform identity blocks attaching unrelated server data. NAS holds only routing metadata, requests, receipts, progress, and transport chunks (never a copy of the platform database). A database stored inside a NAS directory uses SQLite `DELETE` journaling, whereas a separate local database keeps its recorded mode (`WAL` by default).
- **Real NAS semantics and host migration:** The NAS filesystem must implement working file locking, atomic rename/replacement, and durable writes—local temp-directory tests do not establish real NAS behavior, so always validate two-machine mutual exclusion and result visibility on the target cluster. Moving the team service to a new host requires stopping the old service, preserving or restoring the server data directory (database plus installed packages, configuration, and results), and reattaching its existing NAS mailbox (mailbox files alone cannot reconstruct Run history). Existing databases and NAS history are never moved, merged, or deleted automatically.
- **Personal vs. hosted team schedules:** Personal registrations (`--space local` and standalone `client local`) separate saved definitions/latest results from running processes: processes stop when the machine stops and never auto-start when inspecting history, starting another job, restarting the local service, or switching machines. By contrast, non-receiver scheduled tasks explicitly started on a hosted team server (`--space team`) persist their enabled state and auto-resume across team service restarts until explicitly stopped or naturally completed.
- **Leftover personal executions:** Personal actions persist their execution identity before launch and release occupancy on clean exit. If an executor is killed, run `local show` to inspect leftovers, verify the process has genuinely exited, run `confirm-stopped` on that exact action, and explicitly `start` again if desired—stale heartbeats or a missing parent scheduler never authorize launching another execution automatically.
