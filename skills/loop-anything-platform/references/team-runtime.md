# Team platform operation

Install Loop Anything with `python3 install.py`. There is one installation path (no server/client role selection prompt), providing the CLI, task tools, team receiver, Skill export, and optional local platform. When a team URL is already configured (`--team-url` or an existing `team_url` in personal `spaces.json` with no prior local launchd service), `install.py` skips registering the macOS local background service and omits a default `local_url` so team members do not maintain a redundant local platform; run `loop-anything service install` anytime a private local platform is wanted. Without a configured team URL, the local background service is still enabled by default.

The default selects recorded addresses, preferring team when both exist unless the user chooses otherwise. A space owns work and records; execution machines are configured separately. A team task can run on a member’s machine. Server/client remain internal responsibilities in the same application.

## Team onboarding modes (update central server only)

Routine platform updates only need to happen on the central team server (`serve --space team`). Team members connect in one of three ways:

1. **Everyday interaction and viewing (most members, no platform install needed):** Reuse the exported `loop-anything-platform` Skill directory (pure Python 3.9+ standard-library `scripts/call.py`), run `python3 scripts/call.py spaces --team-url <HTTPS_OR_NAS_URL>` (prefer HTTPS on the office network, `nas:///...` inside cluster containers) and `python3 scripts/call.py profile --name "<Name>"`, and browse the central team web UI. When the central server build updates, `call.py` prints a non-blocking `stderr` notice; run `python3 scripts/call.py sync` to verify `workspace_id` and atomically update the local Skill directory without touching `~/.config/loop-anything/`.
2. **Remote node or personal-machine Agent execution:** Install once and explicitly start a `client local` `receiver` (personal laptops/devboxes can set `"accept_kinds": ["agent"]` and `loop-anything spaces --agent-executor <EXECUTOR_ID>` so unbound Agent nodes run locally while cluster data/training scripts stay on the server or cluster). The server automatically delivers matching platform helper scripts for its current `build` into the receiver's cache with each dispatched task; clients only need `loop-anything upgrade` (pulling a matching wheel from `/api/package` or NAS `_package`) when `receiver_revision` falls below the server minimum and the executor is marked `upgrade_required`.
3. **Loop authoring and private offline replay:** Enable the local platform service on demand (`loop-anything service install` or `serve`) for private drafts and isolated regression replay.

## Use the installed tools

```sh
python3 install.py --team-url https://team.example
loop-anything spaces --team-url nas:///local-mount/team/loop-anything
loop-anything spaces --agent-executor <EXECUTOR_ID>
loop-anything skills --install-dir <AGENT_SKILL_DIRECTORY> --url nas:///local-mount/team/loop-anything
loop-anything tool list_loops --space team
loop-anything client local list
```

The platform Skill links to [dispatch](dispatch.md) and [local scheduling](local-scheduling.md) when a Loop design needs them. `client tool` exposes the full transport options of `call.py`; `client local` uses the existing local scheduler. Work origins are bound by `workspace_id` (and automatically rebound if the same `workspace_id` changes URL or mixes HTTP/NAS endpoints); exporting or syncing Skills never changes personal addresses or defaults. Receiving and personal jobs require an explicit start.

## Host the team platform after installation

Use the runtime commands below to configure team hosting. On macOS, if a local background platform is running on the same database or port, stop it first (`loop-anything service stop`). These are runtime settings, not alternative installers.

## Connect to the team service

```sh
"<PLATFORM_PYTHON>" -m loop_anything --db /srv/loop-anything/workspace.sqlite3 serve --space team --team-dir /nas/team/loop-anything --port 8767
# Provide NAS tools without HTTP or a web interface.
"<PLATFORM_PYTHON>" -m loop_anything --db /srv/loop-anything/workspace.sqlite3 serve --space team --team-dir /nas/team/loop-anything --no-web
```

Machines use the same team directory through their own mount paths. Run `loop-anything spaces --team-url nas:///local-mount/team/loop-anything`, then select `--space team` for a new call. Existing work keeps its original platform automatically; use its returned work_id if resource names are ambiguous. NAS clients need not connect to the service's network port.

Use this same NAS root for every communication entry. The platform manages the internal layout:

```text
TEAM_DIR/
  api/        platform tool requests and receipts
  executors/  client process dispatch, progress, results, and session controls
  agents/     named-agent directory, assistance requests, and replies
```

Starting with `--team-dir` creates/connects the `agents/` team too. Named-agent configuration uses `communication(action="config", operation="team", link=NAS_ROOT)`; standalone dispatch uses `dispatch.py join` with that same root or `nas:///...` URL. Callers need not remember an `agents/` link. Read `communication(action="status")` for the team ID and expose only user-confirmed named agents; connecting does not publish them automatically. Base retains its configured priority. Explicitly joining a unified NAS root selects it for future NAS dispatch when no Base is preferred. Existing Runs, bindings, request IDs, and disabled memberships retain their state. NAS communication uses the unified root layout; existing requests retain their recorded transport without moving messages during execution.

`--db` selects server storage independently of `--team-dir`, which is only the communication mailbox. The database, installed packages, configuration, and final results can remain on server storage; clients need no access to that directory. New mailboxes without `--db` use the normal local default database. Existing databases must be selected explicitly with --db. Nothing is automatically moved or deleted. NAS discovery returns the actual server `database` with `database_location:server`, and the client's own mailbox path separately; do not open that database from a client.

HTTP uses a reachable service URL; `--space team --host 0.0.0.0` exposes listening on a trusted internal network and can run alongside `--team-dir` for hybrid HTTP + NAS access. `--public-url http://reachable-host:8767` chooses server-rendered HTTP callback URLs in task context; team mode defaults to NAS callbacks. **Hybrid HTTPS gateway boundary:** when exposing the central server to office machines through an identity-authenticating HTTPS proxy gateway whose domain is unreachable from cluster compute containers, do **not** set `--public-url` to that gateway domain—keep the default NAS callback on the server so cluster NAS executors can report back, while HTTP receivers automatically rewrite `platform_url` and `execution_url` in dispatched task contexts using their own configured `server` URL (preserving scoped `/communication/<id>/<token>` suffixes). Both entries use the same tools, revision checks, execution identities, and original-session recovery. The service does not provide a public-network authentication gateway.

The fixed health URL is `http://SERVER:PORT/api/health`. It uses plain HTTP without certificate checks and returns a small JSON response. For a test through an HTTPS proxy, the caller can use `curl -k`; see [health URL](connection.md#fixed-http-health-url). This optional check starts no work and is unavailable with `--no-web`.

NAS calls wait up to 30 seconds by default. `pending` means the operation remains queued; do not resubmit:

```sh
python3 scripts/call.py edit_loop --arguments '{"action":"create","name":"Research"}' --request-id api-my-operation --wait 0
python3 scripts/call.py result --request-id api-my-operation
```

Retrying an ID requires identical arguments; the service executes it once. A crash after operation submission but before saving its receipt yields `outcome_unknown`: query the target state before deciding what to do, rather than retrying under a new ID. Business report_id and version checks still apply. Records live in api/requests, api/history, api/replies, and invalid input in api/rejected. Read results through tools, not by scanning all JSON files.

## Execute nodes on clients

Register and explicitly start the client's receiver using the [local scheduling reference](local-scheduling.md), then read names, IDs, and online status through `executors(action="list")`. The protocol calls a receiving client an executor; this is not another installation role. Configure through `edit_loop`:

```json
{"action":"set_implementation","draft_id":"RETURNED_DRAFT_ID","revision":1,"node_id":"analyze","kind":"agent","executor":"RETURNED_EXECUTOR_ID","command":["codex","exec","-"],"cwd":"/nas/project"}
```

`executor` supports agent, command, and external (both submission and observation run there). A receiver registration may optionally declare `accept_kinds` (subset of `["agent", "command", "external"]`) so a personal laptop only accepts `["agent"]` jobs; the server rejects dispatches of unsupported kinds. Omission executes on the service machine. Named-agent implementations also support executor for central registration with remote execution. `dispatch` retains named-agent communication semantics and cannot coexist with executor in one implementation.

To run a shared Loop centrally while routing only Agent decisions/work to a member's own machine without modifying the installed package's shared `loop-configs/<key>.json`, pass `config` (single-Run snapshot override via `configuration.apply` for `inputs`, `bindings`, `implementations`, `flow_agent`, and `agent_models`) and/or `agent_executor` on `start_run` (or configure a personal default with `spaces --agent-executor <EXECUTOR_ID>`, bypassed per Run with `""` or `null`). `agent_executor` applies only to `kind="agent"` candidates (including `flow_agent`) that have neither explicit `executor` nor `dispatch` (explicit settings in `config` take precedence), never redirecting `command` or `external` cluster scripts, and automatically propagates to child Runs created by `kind="loop"` nodes. Package `smoke` checks against a platform database also verify that `kind="loop"` candidate `loop.key` targets are installed on that platform.

The service owns the single business Run and Task execution. Executors run commands, persist acceptance receipts, and return results; the service owns the directory and notifications. Existing context carries inputs, author Skills, and tools. Do not rebuild receiving, polling, result-writeback, or log services. `execution_executor` is the chosen execution host; `self` still identifies the connected team service. `executors(action="read_call", id=...)` returns one call's state, result, and associations. Terminal interaction reaches the original process. `executors(action="read_session")` reads cursor-paginated output; `prepare:true` returns the native session and resume configuration. On user request, `executors(action="control_session", operation="input"|"resume")` operates that process/exact session without a browser.

After dispatch, the service releases its execution thread and schedules progress/results; offline queues do not exhaust the local worker pool. Completed results are persisted on the receiver before acknowledgement so network retries resend the saved result instead of rerunning the command. Large outputs should be passed as shared artifact file references.

Declared Loop assets—plus the server's matching `platform_skill` helper scripts (`SKILL.md`, `scripts/*.py`, `references/*.md` keyed by the active server `build`)—travel with the execution request over the existing NAS/HTTP transport and are materialized in the receiver's cache (`resource_root` for Loop assets and `platform_skills` for platform helpers). This includes scripts and Skills; a shared server package directory is not required, and routine central updates do not require reinstalling receiver clients. Receivers report `receiver_revision` during registration and polling; if a receiver is older than the server's minimum revision, polling returns `upgrade_required: true` (`executors(action="list")` also reports `upgrade_required: true`) and pauses new task dispatch until upgraded via `loop-anything upgrade`. Package working directories and instruction references point to the asset cache, exposed as `resource_root`. For a later tool reply containing server-side Skill paths, use its declared relative `path` under the supplied `resource_root`. External data, CLIs, credentials, and explicitly configured working directories still belong to the recipient environment.

Different mounts are adapted only in explicit working-directory, platform-address, and resolved Skill-reference fields. Business names, inputs, instructions, replies, and arbitrary argv text remain unchanged. Use `{{team_root}}/relative/path` explicitly in arguments needing the mailbox root. The service transfers structured context and renders the original prompt template on the executor, without guessed substitutions across prose. Resource snapshots share the existing 32 MiB request bound; declared assets use the existing 20 MiB limit. Completed execution inbox messages and their transport parts are removed; caches remain with the receiver.

Assistance still uses `collaborate(action="wait")` + `finish`, resuming the exact native session on its original executor with its ID/command, never `--last`. Service restart reconnects the original call rather than starting another process. Receiver exit/disconnection does not redispatch. Accepted calls with unknown results become unknown; inspect the old process before `executors(action="confirm_stopped", id=..., confirmed_stopped=true)` releases unknown occupancy. Late terminal receipts can use the same confirmation path; read their actual results first. Confirmation does not retry the task. A receiver registration cannot run twice concurrently.

## Persistence boundaries

Only the server opens its database; clients use NAS/API. The service locks both the database and its NAS mailbox before opening the platform database. A second database cannot consume the same mailbox concurrently; the mailbox's platform identity also prevents attaching unrelated server data. NAS carries routing metadata, requests, receipts, progress, and transport chunks, not a copy of the platform data. A database inside the NAS mailbox uses SQLite DELETE journaling; a separate local database retains its recorded mode (WAL by default).

NAS must implement file locking, atomic replacement, and durable writes correctly for the mailbox. Local temporary-directory tests do not establish real NAS semantics. Validate two-machine exclusion and result visibility on the actual cluster. Changing service machines requires preserving/restoring the platform data (database plus packages/configuration/results), then attaching its existing mailbox; mailbox messages alone cannot reconstruct Run history. Stop the old service before relocating its data. Existing databases and NAS history are not automatically moved, merged, or deleted.

Personal registrations (`--space local` and standalone `client local`) differ from running instances: definitions/latest results remain in the selected directory, while processes stop with the machine and never auto-start when inspecting history, starting another job, restarting the local service, or changing machines. By contrast, non-receiver scheduled tasks explicitly started on a hosted team server (`--space team`) persist their enabled state and automatically resume across team service restarts until explicitly stopped or naturally completed.

Personal actions persist execution identity before launch and release occupancy on normal exit. After killing an executor, use local show to inspect leftovers. Only confirm-stopped on the exact action after verifying it stopped, then explicitly start again if wanted. Old heartbeats or a missing parent scheduler do not authorize another execution.
