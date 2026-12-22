# Scoped tool entry

Managed wake-up processes automatically carry a scoped work binding (`tool_url` / `platform_client`):

- **Discovering bound schemas**: The wake-up prompt lists every tool exposed by that scoped endpoint and includes ready-to-use argument templates for common calls. Run `python3 PLATFORM_CLIENT list --name TOOL` with the supplied `platform_client` to inspect a tool's full input schema and see which fields you must pass versus which fields the client pre-binds automatically. (Routing dispatches also include the Run `settings.revision`, hooks, recorded hook firings, and terminal/ending rules.)
- **Unbound standalone agents**: A separately launched Agent (not awakened via a managed dispatch) must discover resources normally and pass the returned `work_id` rather than guessing or constructing a scoped endpoint URL.
- **Node session boundaries**: Node sessions handle only Tasks, reporting, waiting, and recovery within the current Run—read your assigned Task and current state, submit updates with matching revisions/scope, and call `finish`. Edit reusable Loop definitions from an independent builder Agent session or directly in source files, never from a runtime node session.
- **Retired preparation tools**: Standalone web-agent chat preparation sessions have been removed. Begin work directly with `start_run` and use the [runtime tools](run.md) for tasks, reports, waits, and recovery—never call the retired `read_preparation`, `change_preparation`, or `start_prepared_run` tools.
