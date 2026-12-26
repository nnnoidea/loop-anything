# Headless client receivers (`loop-anything client local`)

Use `loop-anything client local` to run headless team execution receivers on a personal devbox (e.g. for Agent nodes) or on a compute host (for command/external scripts), while the central team server keeps Loop packages, state machines, Timelines, and trajectories.

- **Explicit start only:** Reading the registry (`list`, `show`) or registering a receiver (`register`) **never** starts polling automatically. Receivers run in the foreground only when explicitly started (`run` or `start`), and never auto-resume across OS reboots.
- **Standalone vs. default registry:** Omit `--root` to use your local registry directory from `spaces.json` (or `<default_db>.receivers`), or pass `--root <DIR>` for an isolated standalone registry on a compute node or NAS.

## Quick start (one command)

Register (or update by `--id`) and start a headless receiver in a single command—printing both `registered_id` and the server-facing `executor_id`:

```sh
# Personal devbox: accept only Agent nodes (scripts stay on central/cluster hosts)
loop-anything client local run \
  --id my-devbox \
  --server https://team.example \
  --name "My Devbox (Agent Only)" \
  --accept-kinds agent \
  --capacity 2

# Compute host over NAS mailbox: accept command and external jobs
loop-anything client local run \
  --root /nas/users/me/receivers \
  --id cluster-01 \
  --server nas:///nas/team/loop-anything \
  --name "Compute Node 01" \
  --accept-kinds command,external \
  --capacity 4
```

Then route unbound Agent nodes to your devbox either once in personal preferences (`loop-anything spaces --agent-executor <EXECUTOR_ID>`) or per Run (`start_run(..., agent_executor="<EXECUTOR_ID>")`), or bind a specific node via `implementation.executor`. Inspect online receivers and live active load (`active / capacity`) via `executors(action="list")` or **Settings → Executors**.

## Managing registrations separately

If you prefer to register first and supervise `start` separately (for example, inside `tmux`/`screen` or a process supervisor):

```sh
# Register via inline flags (no temp JSON file needed)
loop-anything client local register --id my-devbox --server https://team.example --name "My Devbox" --accept-kinds agent --capacity 2

# Or register from a JSON file
loop-anything client local register receiver.json --id my-devbox

# Inspect, start, and gracefully stop
loop-anything client local list
loop-anything client local show my-devbox
loop-anything client local start my-devbox --jobs 4
loop-anything client local stop my-devbox
```

Equivalent `receiver.json` schema:

```json
{
  "name": "My Devbox",
  "every": 2,
  "receiver": {
    "server": "https://team.example",
    "name": "My Devbox",
    "capacity": 2,
    "accept_kinds": ["agent"]
  }
}
```

- `server`: Reachable `http://`, `https://`, or `nas:///...` mailbox URL.
- `capacity`: `1`–`8` concurrent jobs (default `2` on CLI flags, `1` in JSON).
- `accept_kinds`: Optional non-empty subset of `["agent", "command", "external"]`.
- `every`: Poll interval in positive seconds (default `2`).

## Lifecycle, recovery, and assets

- **HTTP(S) gateway URL rewriting:** When `server` is an HTTP(S) URL, the receiver automatically rewrites `platform_url` and `execution_url` in dispatched task contexts to use its configured `server` URL.
- **Durable receipts & restart safety:** Completed results are persisted locally before acknowledgement so transient network retries resend saved receipts rather than re-running commands. A service restart reconnects in-flight calls; a receiver restart never blindly replays an accepted command whose outcome is unknown (inspect via `executors(action="read_call")` and confirm stop via `executors(action="confirm_stopped")` when needed).
- **Cached assets & `upgrade_required`:** Declared package scripts, Skills, and matching `platform_skill` helpers arrive with each request and materialize in the receiver's local cache (`resource_root` / `platform_skills`). If the receiver is older than the server's `min_receiver_revision`, it pauses new intake (`upgrade_required: true`) until you run `loop-anything upgrade`.
- **NAS mount adaptation:** Explicit working-directory and platform-generated tool/Skill paths are remapped across differing NAS mount roots; use `{{team_root}}/relative/path` in arguments that reference the team mailbox root.
