# Review a Loop from actual executions

Start a review on the user's request or an agreed trigger, scoped to the selected Loop, versions, time window, and review question:

1. **Collect in-scope Runs**:
   - For a full review, paginate through all matching Runs via `list_runs` (include archived Runs whenever they fall in scope) and report every problem found—including older recurring issues that still apply. For a follow-up question, reuse the evidence already recorded on the optimization Timeline.
   - For recurring reviews, pass `known_revisions` to `list_runs` on the same filter selection so you can reuse measurements from unchanged Runs. Manual, managed, and scheduled reviews all evaluate the same evidence.

2. **Trace execution attempts and transitions**:
   - Call `read_run` with `{"view": "facts", "run_ids": ["RUN_ID"], "source": "attempts"}` to list execution IDs, and query `{"view": "facts", "run_ids": ["RUN_ID"], "source": "history"}` on the same Run IDs for state transitions, waits, and retries (follow pagination and note any missing Runs). When comparing frequencies or timings via grouped facts, verify the underlying rows and report any missing evidence.
   - Inspect individual attempts with `read_run(view="attempt", run_id=..., execution_id=...)`. Compare the node's assigned instructions and input evidence against its produced output, accepted report, and the downstream Task that actually ran—checking diagnostics, notifications, and observations wherever involved.
   - Review *successful* Runs as well: a correct final output can still hide redundant file reads, retry loops, or unnecessary tool calls.

3. **Inspect Agent session logs and delegated calls**:
   - Read Agent execution transcripts via `executors(action="read_session", run_id=..., execution_id=...)`, following `cursor` while `more` is `true`.
   - When the full transcript lives in native CLI session storage, pass `prepare: true` to retrieve the exact native session identity without launching the CLI, and inspect *only* that session's saved logs on the execution host (or an execution trace explicitly supplied for that attempt).
   - For delegated cross-agent work, take the attempt's `communication_id` and call `collaborate(action="read")`—its details and logs point to the receiving session. If any portion of the activity is unavailable, state explicitly which parts you could verify.

4. **Attribute root causes and propose improvements**:
   - Examine the exact files read, tool arguments passed, receipts returned, and retries triggered around each decision or failure.
   - Cite the `run_id`, `execution_id`, and specific action supporting every finding, compare repeated cases where available, and explain whether the evidence points to:
     - the Loop's Skill instructions or bindings,
     - platform dispatch or tools, or
     - the host execution environment.
   - Suggest concrete improvements grounded in those findings, leaving final Loop changes to the user's decision.

5. **Deliver or publish the review**:
   - Answer ordinary conversational follow-ups directly.
   - For a published review (web assignments supply the target `timeline_id`, scope, and report `key`), record your findings and evidence references on the optimization Timeline via `append_timeline`: pass `timeline_id`, `kind="progress"`, a stable `key`, findings in `text`, evidence in `refs`, and `review={"loop_id": "…", "run_count": N}` with the actual number of Runs reviewed. Author the editable source and standalone HTML report using the installed `ReadableDocs` Skill, verify the exported page, and submit its contents in `review_html` via `--arguments @file.json` (if HTML export is blocked, still commit the findings and call out the missing HTML deliverable).

6. **Capture regression cases and verify edits with paired A/B replays**:
   - Whenever a review uncovers a weak or failed Agent decision, capture that historical `(run_id, task_id)` into the Loop's regression suite via `check_loop(mode="eval_cases", operation="capture")` with structured `assertions` and `notes` (the platform automatically snapshots any pre-execution local small files).
   - Before editing the draft Skill, establish a baseline evaluation run (`evalrun-A`) against the installed version via `check_loop(mode="replay", key=INSTALLED_KEY, notes="baseline")`.
   - Verify each modified draft against that baseline via `check_loop(mode="replay", draft_id=DRAFT_ID, baseline_eval_run_id=EVALRUN_A, notes="summary of draft change")` so net diffs, file edits, fixes, and regressions appear cleanly under the Loop detail page's `复盘与评测` tab—without re-running external jobs or mutating live host workspace files.
