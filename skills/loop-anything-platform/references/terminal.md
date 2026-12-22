# Agent execution sessions and CLI integration

The platform natively streams live background-agent output and optional terminal interaction tied to each `(Run, Task, attempt)`:

- **Output retention & `native_session`**: When an execution registers a recoverable native CLI session, the platform keeps only a bounded live output tail while running; on clean exit, it preserves the native session pointer and committed business results while pruning duplicate terminal scrollback/prompt text. Seeing `output_source="native_session"` means *"resume the original CLI session to inspect its full execution transcript"*—not that nothing ran. Full platform diagnostics remain saved for failed runs, executions without a native session, or custom agents lacking a `resume_command`.
- **Viewer independence**: Disconnecting a browser or CLI viewer never stops the running agent, and historical records are not bulk-deleted.
- **Built-in capability**: Verify support on the connected server via `read_capabilities(capability="agent_terminal")`. Loop authors supply only agent CLI commands and domain Skills—never build a separate log viewer, PTY server, session-ID store, or conversation proxy.

## Ordinary commands: read-only output by default

By default (`terminal` omitted or `false`), agent commands run non-interactively: the platform writes the full Task prompt once to `stdin`, closes `stdin`, and collects `stdout` / `stderr` continuously:

```json
{"kind":"agent","command":["codex","exec","-"]}
```

Output arrival depends on when the CLI flushes its buffers, and not every CLI emits granular progress events. The platform runs `command` verbatim—preserving structured JSON or text output as-is without appending model, permission, tool, or output-format flags.

## Interactive terminals: input to the same process

Set `"terminal": true` on an `agent` implementation candidate to run it inside an interactive PTY. PTY hosts are supported on macOS and Linux (Windows executors support standard read-only live output and reject `terminal: true` startup explicitly).

Configure an interactive candidate through `edit_loop`:

```json
{
  "tool":"edit_loop",
  "arguments":{
    "action":"set_implementation",
    "draft_id":"ACTUAL_DRAFT_ID","revision":1,"node_id":"ACTUAL_NODE_ID",
    "kind":"agent","terminal":true,"command":["codex","{{prompt}}"],
    "cwd":"/user-selected/workdir"
  }
}
```

Prompt placeholders and PTY environment:

- **Required prompt placeholder**: Every interactive command must include at least one prompt placeholder so `stdin` stays open for live user interaction (prompts are never fed as simulated keystrokes):
  - `{{prompt}}`: Passes the full Task prompt as a single `argv` element without invoking a shell. Only include CLI flags that the binary supports.
  - `{{prompt_file}}`: For large contexts or file-aware CLIs, writes the prompt to a private per-execution UTF-8 temp file (`0600`), substitutes its path into `argv`, and sets `LOOP_ANYTHING_PROMPT_FILE` (removed automatically when the process exits). The CLI or wrapper itself must read that file—the placeholder does not magically add file-input support to an unaware binary.
- **PTY & host setup**: The PTY runs under `TERM=xterm-256color`, supporting ANSI screen rendering, keyboard input, window resizing, and standard cursor/device queries even when no viewer is attached. Users manage CLI login, model choice, trusted directories, permissions, and local tools on the host, and the CLI must be able to invoke platform tools (`scripts/call.py`) to participate in a Loop.

## Task and exit contract

- **Same live process**: Interacting with a terminal attaches directly to the running agent process—never spawning a second agent or transferring Task ownership. Type extra instructions or answer CLI prompts directly; `Ctrl+C` is forwarded unchanged for the CLI to handle.
- **Formal reporting required**: Terminal text never counts as a business output—the agent must still use `read_task`, `report_task`, and `finish` to submit results.
- **Process cleanup on `finish`**: Once an interactive (`terminal: true`) agent calls `finish` successfully, the platform stops that session's process group and saves final output. Ordinary non-interactive commands retain natural-exit behavior.
- **Read-only after completion & safe restarts**: Once a terminal execution finishes or loses its operation token, it becomes inspection-only—do not send instructions to an agent without an active token (continue via task orchestration, where retrying creates a fresh attempt). Configured timeouts, platform shutdowns, and unknown-process recovery still apply: a platform restart preserves captured output and marks in-flight sessions `interrupted`, without auto-reconnecting vendor sessions or treating unknown external side effects as success.

## Access and acceptance

- **Data handling**: Terminal logs may include working directories and domain data. Sending interactive input verifies both terminal session ownership and live execution state. Runtime platform tokens are masked in persisted terminal output, though general business data is not redacted. Retained terminal output lives in local SQLite storage (read by cursor) and is never bundled into Loop packages, while native CLI session files stay managed by the host CLI.
- **`smoke` vs. `test` checks**: `check_loop(mode="smoke")` launches the configured interactive command and closes its probe after observing a startup marker. Because interactive TUIs often echo the input prompt, `smoke` intentionally leaves live model responses unverified (prompt echo is not model success, nor does `smoke` prove full login, multi-turn interaction, or business tool access). `check_loop(mode="test")` remains simulated acceptance.

## Task results and native-session recovery

Read committed results and execution history through `read_task`, `read_timeline_data`, and `read_run` (reading never starts a CLI or modifies results). Use the platform's built-in execution inspection, live process attachment, and native-session resumption by configuring accurate session-ID detection and `resume_command` templates rather than building a custom recovery service.

### Store the real native ID

Platform `execution_id` values and native CLI `session_id` values are stored separately. Direct `codex` and `claude` commands are recognized automatically; custom wrappers should declare `agent_cli: "codex" | "claude" | "custom"` explicitly. Native session IDs come from four sources:

- **Codex output**: Parsed from `thread.started.thread_id` in `codex exec --json` output (the platform does not add `--json` automatically) or an explicit `session id:` output line.
- **Claude Code output or startup flag**: Parsed from `session_id` in JSON / `stream-json` output, or pre-assigned on interactive startup via `["claude", "--session-id", "{{session_id}}", "{{prompt}}"]` (each execution receives a fresh UUID).
- **Runtime registration (`register_session`)**: A running managed agent can call `control_run(action="register_session", execution_id=..., provider=..., session_id=..., cwd=...)` with its real CLI ID (for example, reading `CODEX_THREAD_ID` inside a Codex tool process). A user-provided agent may likewise register its ID after its first report establishes an execution and before calling `finish`, using its own token and scope. External entry agents without an `execution_id` follow [entry/session guidance](communication.md#entry-agents-and-session-registration) rather than attaching to another Run's execution. Never guess an unavailable ID, register against a different execution, or overwrite an unrelated existing association.
- **Saved startup logs or manual entry**: Older executions can recover an ID from their own saved startup output; otherwise the user supplies it explicitly. The platform never scans unrelated local CLI history or passes `--last`.

### Resume commands

Implementation candidates can declare `resume_command` as an explicit `argv` array:

```json
{
  "agent_cli": "codex",
  "resume_command": ["codex", "resume", "{{session_id}}", "{{prompt}}"]
}
```

- For Claude Code, use `["claude", "--resume", "{{session_id}}", "{{prompt}}"]`; other CLIs can supply their own explicit commands. Always include `{{session_id}}` plus a fresh `{{prompt}}` or `{{prompt_file}}` to pass current Task context and user instructions, and explicitly keep any required model, permission, and profile flags on `resume_command` rather than expecting the platform to guess or append them. Match flags to the CLI version installed on the host (see [Codex JSON events](https://learn.chatgpt.com/docs/non-interactive-mode) and [Claude session/resume options](https://code.claude.com/docs/en/cli-reference)).
- **Recovery scope and token rules**:
  - Available only for `running` or `paused` Runs, retaining the selected Task branch's scope and issuing a fresh platform token (expired tokens cannot be reused).
  - Blocked if the Task already has an active execution, the native CLI session is active elsewhere, or an older process remains in an unknown state. Repeated resume requests for an execution that is already resuming attach to that existing process.
  - Historical Tasks and committed outputs keep their original meaning: asking a resumed session to explain results does not re-run work (modifications require explicit task tools), and calling `finish` in a recovered conversation closes that recovery session and releases scope without marking the source Task completed again.
  - Keep native CLI session files on the host (`session_id` does not replace them or move them inside a Loop package). If local native CLI history is missing, recovery fails explicitly rather than starting a blank new session.

### Recovery boundaries and corrections

- **Native session exclusivity**: Within one platform instance, a native CLI session stays strictly exclusive until its OS process truly exits—including the window right after `finish` and across cross-Task or cross-Run recoveries. When process state is unknown, inspect records and verify on the host that both the old CLI and its child processes stopped before confirming stoppage on the platform and resuming. Confirming that a *recovered* conversation's process stopped does not alter the source business Task's failure count.
- **Conflict handling & manual corrections**: Automatic native-ID detection from `stdout` is auxiliary—conflicting IDs emit diagnostics and preserve the existing association without aborting business execution. Users may explicitly correct an erroneous manual association: the platform verifies the prior observed association, rejects replacing active or unconfirmed sessions, and retains full history of prior sessions and association changes.
- **Explicit resume syntax & process groups**: For direct Codex/Claude commands, the platform enforces explicit resume syntax with a dedicated session ID, rejecting implicit `--last` / `--continue` / `--fork` options (custom wrapper authors must guarantee equivalent single-session semantics). When an interactive CLI exits, only children remaining in its process group are cleaned up; detached or externally launched CLIs are never adopted.

## Terminal clients and lightweight executors

Without opening the web UI, you can inspect and control terminal sessions directly through `executors`:

- **Read output & prepare resume**: Call `executors(action="read_session", run_id=..., execution_id=..., session_id?, after?)` for cursor-paginated output; pass `prepare: true` to retrieve the saved native session metadata and exact resolved `resume_command`.
- **Send user input**: Call `executors(action="control_session", operation="input", data=..., session_id=...)` when requested by the user.
- **Resume a native session**: Call `executors(action="control_session", operation="resume", continuation={provider, native_session_id, command, cwd, message}, ...)` using the identity and command returned by `prepare: true`. Execution always stays on the original `implementation.executor` over HTTP or NAS.
- **Confirm stoppage**: Verify on the host that an unknown process has exited before calling `executors(action="confirm_stopped")` or `executors(action="control_session", operation="confirm_stopped")`—neither call automatically re-executes work.
