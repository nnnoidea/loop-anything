# Recipient runtime configuration

When sharing or moving a Loop across machines—or adapting local paths, agent CLIs, and external service endpoints—first call `loop_config(action="read_config", key=...)` to inspect the current recipient configuration and valid node/candidate IDs in `targets`. Never fork or rewrite the Loop definition just to adapt it to a host machine.

## Templates and personal configuration

- **`config.example.json` in packages:** Every exported package includes `config.example.json` (preserving your authored file if attached via `edit_loop(action="put_asset")`, or generating an empty override template otherwise; read a draft's template via `loop_config(action="read_config", draft_id=...)`).
- **Installed config location:** Installing a Loop initializes `loop-configs/<installed-key>.json` inside the platform data directory (`loop_config(action="read_config")` returns its exact file path, JSON content, and `revision`). Reinstalling preserves existing overrides, and older installations without the file fall back to the package template or empty overrides—setting recipient config is optional before creating a Run.
- **Saving and validation (`set_config`):** `loop_config(action="set_config", key=..., revision=..., config=...)` replaces the entire configuration object. It validates JSON syntax, candidate references, and execution field shapes only—it does **not** probe local directories, binaries, CLI login state, network reachability, or permissions, nor does it start work. Reread before retrying on a revision conflict. Users may edit the returned `loop-configs/<installed-key>.json` file directly, but must never modify the immutable content-addressed package snapshot.
- **Run snapshots & precedence:** Newly created Runs read and snapshot recipient configuration at startup (explicit API or agent startup parameters still take top precedence), while existing Runs, active executions, and retries keep their original snapshot.
- **Per-version isolation & remote hosts:** Configuration belongs to a specific installed version `key`, so installing a newer version starts with separate configuration rather than silently reusing obsolete node mappings. Even if platform service storage lives on shared team NAS, `cwd` always refers to the filesystem on the actual execution machine (`executor`).
- **Sharing & credentials:** Exports and Loop copies carry only the author's `config.example.json` template—never a recipient's personal overrides. Document expected machine settings in the template, keep credentials in the execution environment or platform integrations (never in templates), and avoid hardcoded private paths (the platform never guesses or rewrites paths automatically).

## Configuration example

Substitute actual node and candidate IDs from `read_loop` and `loop_config(action="read_config").targets`:

```json
{
  "inputs": {
    "dataset_dir": "/shared/team/datasets",
    "training_endpoint": "https://training.example"
  },
  "bindings": {"research": "local_codex"},
  "implementations": {
    "research": {
      "local_codex": {
        "kind": "agent",
        "command": ["codex", "exec", "-"],
        "cwd": "/shared/team/project"
      }
    },
    "train": {
      "training_service": {"cwd": "/shared/team/project", "executor": "worker-training"}
    }
  }
}
```

- **`inputs`:** Supplies startup parameters (consumed through mappings like `seed.inputs.*.run`) for dataset directories, service URLs, model names, and other environment settings. Authors must explicitly declare and pass these inputs so scripts and agents read them—adding an undeclared key to `config.inputs` does not rewrite commands, scripts, or downstream parameters. Merge precedence is **Loop defaults → `config.inputs` → explicit Run startup `inputs`**, replacing same-name top-level values whole without deep recursive merging.
- **`implementations` (`node_id → candidate_id → execution overrides`):**
  - Supported fields: `command` (`argv` stays an array, with no implicit shell or `$VAR` expansion), `observe`, `cwd` (relative paths resolve from the installed package directory), `timeout`, `executor`, `dispatch`, `agent_cli`, `model_flag`, `resume_command`, and `terminal`.
  - Use `clear: ["dispatch"]` to remove inherited fields—for example, before replacing named/group `dispatch` with a local CLI `command` (`dispatch` and `executor` are mutually exclusive).
- **Local candidates and `bindings`:**
  - Adding a new local candidate under an existing node requires `kind` (`"agent"`, `"command"`, or `"external"`), plus explicit selection in `bindings` (new candidates are never selected automatically, and existing package candidates cannot change `kind` here—pick or add another candidate ID instead).
  - Omitting `bindings` at Run startup inherits `config.bindings`. Passing explicit startup `bindings` replaces the entire map: `{}` uses Loop defaults, and setting a node to `null` leaves it unbound.
- **Configuration boundaries:** Recipients can also customize execution fields for a Loop's declared `flow_agent` here. Edit nodes, contracts, Skills, routes, and lifecycles in the Loop definition itself; configure notification outlets, Bots, and team connections through their dedicated platform tools rather than duplicating them in `loop_config`.

### Agent models and per-node `skill_addendum`

Open **模型设置** on an installed Loop in the web UI to set a Loop-wide default model or per-node model choices. For platform-launched managed Agent CLI commands (`codex`, `claude`, `gemini`, or custom CLIs declaring `model_flag`, including commands assigned to a remote `executor`), model precedence resolves in order:

1. Explicit per-node model setting (`agent_models.nodes.<node_id>`)
2. Explicitly saved Loop default (`agent_models.default`; leave blank to defer to candidate commands)
3. Model flag declared in the candidate's CLI `command`
4. Optional environment fallback: `LOOP_ANYTHING_DEFAULT_MODEL` (when unset/blank, the CLI uses its own native default model)

*(Manually acquired tasks run in the caller's active Agent session; named-agent `dispatch` uses the recipient's launch profile.)*

Model preferences live in recipient configuration under `"agent_models": {"default": "claude-sonnet", "nodes": {"review": "gpt-5"}}`:
- Call `loop_config(action="read_models", key=...)` and `loop_config(action="set_models", key=..., revision=..., models=...)` to read or update `agent_models` without disturbing other config sections.
- Remove a node entry from `models.nodes` so it inherits again; configure a built-in flow Agent under the special node key `"$flow_agent"`.
- Newly started Runs and explicit method upgrades snapshot these preferences, and the Run view displays the requested model for each configured Agent execution.
- Teams sharing one installed Loop skeleton can also append lightweight node-specific guidance under top-level `"skill_addendum": {"<node_id_or_$flow_agent>": "..."}` in `loop-configs/<key>.json` or per-Run `start_run(config=...)` overrides (set `""` or `null` to clear an inherited entry) without forking the Loop definition.

To apply a full configuration update from the CLI, save `{"action": "set_config", "key": "pkg-...", "revision": "READ_REVISION", "config": {...}}` to a local file and run:

```sh
python3 scripts/call.py loop_config --arguments @config-request.json
```
