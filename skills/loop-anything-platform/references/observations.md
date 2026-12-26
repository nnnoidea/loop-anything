# Observe work without changing its business graph

Observations compute or accept derived charts, metric tables, or status summaries over a Timeline without adding nodes or side effects to the Loop's business Task graph:

- **Direct push (Agent-native, zero pull script required):** External Agents or node scripts can push a rendered view directly onto any Run via `observations(action="put_view", run_id=..., name=..., view={"summary": "...", "series": [{"label": "...", "points": [[1, 0.72], [2, 0.84]]}]})` (also supports base64 `image_png`). Pushed views appear immediately on the Timeline page, Overview sparklines, and Cross-Timeline Compare (`#work/compare`).
- **Automated pull observers:** Declare default named observations on a Loop via `edit_loop(action="set_loop", observations=...)`, or attach/override one dynamically on a running Run via `control_run(action="update_method")` even if the Loop author never declared any.
- Read rendered views via `observations(action="read", timeline_id=...)` (the Timeline web page renders this same saved view and its configuration).
- Reading a Timeline or importing a `.timeline.json` archive never auto-starts observation commands.

## Example: score comparison

With an authorized Run editing scope, call `control_run(action="update_method")` passing `run_id`, your operation `token`, and an `observations` patch (using a script path accessible on the executing machine). To publish the observation as a reusable Loop default instead, add the same named definition to the Loop draft, bundle the script as a package asset, and publish the Loop.

~~~json
{
  "Score comparison": {
    "description": "Compare evaluation metrics within the same dataset",
    "on": {"kind": "state", "type": "experiment_result"},
    "steps": [{"kind": "command", "command": ["python3", "scripts/score_view.py"]}],
    "daily": "18:00",
    "timezone": "Asia/Shanghai",
    "notify_on": ["schedule"]
  }
}
~~~

Write the extraction script for the user's specific question (either inside the Loop package or local to the current Run). A single local platform step (no `executor`) can both query records and return the final view. When rendering or heavy analysis needs to run on another machine, chain two steps inside the same observation:

~~~json
{
  "steps": [
    {"kind": "command", "command": ["python3", "scripts/select_measurements.py"]},
    {"kind": "command", "executor": "team-worker", "command": ["python3", "scripts/draw.py"]}
  ]
}
~~~

How steps exchange data and package assets:

- **Local platform step (no `executor`)**: Receives the Timeline intent, trigger reference, and a bound `platform_client` script path in its `stdin` JSON, then queries the platform for the records it needs. For example, to page through `trial` state records:

~~~python
import json, subprocess, sys

context = json.load(sys.stdin)
args = {"collection": "state", "timeline_id": context["timeline_id"], "type": "trial", "limit": 50}
points = []
while True:
    response = subprocess.check_output([sys.executable, context["platform_client"],
                                        "read_timeline_data", "--arguments", json.dumps(args)])
    page = json.loads(response)
    points.extend([r["id"], r["value"]["latency"]] for r in page["records"])
    if page["next_offset"] is None:
        break
    args["offset"] = page["next_offset"]
print(json.dumps({"points": points}))
~~~

- **Reading formal results**: Call `read_timeline_data(collection="results", ...)` to page through committed result revisions, or pass `id` (and optional `revision`) for a specific result ID. Because `result` and `state` triggers include `subject` and `revision` (plus `type`), fetch that exact `revision` whenever you want to process each event individually.
- **Remote executor assets**: A remote step automatically receives package files referenced directly in its `command` arguments. Declare extra helper modules or data directories in the remote step's `asset_manifest` (as package-relative paths), or fetch an optional package file on demand from the receiver via `read_loop(key, asset_path)` through `platform_client`.
- **Chaining & checkpoint resumption**: Each step prints a single JSON object to `stdout` (an Agent step can embed the input JSON into its prompt via `{{context}}`). The next step receives the prior step's JSON output under `previous`, alongside metadata identifying the originating Run, Timeline, Loop, platform, and trigger reason (`initial` / `manual` / `event` / `schedule`, plus the package path when applicable)—the full platform snapshot stays on the platform. Placing a remote step *first* sends it only execution metadata so it can read data local to its own host. Trigger `condition` expressions always evaluate on the platform, and across remote receipts or restarts the workflow resumes from its last saved step output.

The final step returns the rendered view payload:

~~~json
{"summary":"The candidate improved on dataset A. Dataset B is still pending.","series":[{"label":"A · candidate","points":[[1,72.1],[2,75.4]]}]}
~~~

- Each chart point is `[numeric_x, numeric_y]`, grouped however your domain requires (the platform imposes no built-in research metric).
- Alternatively (or additionally), return `image_png` containing base64-encoded PNG bytes alongside `summary` text.
- Include `"notify": false` in the returned JSON to suppress a notification that would otherwise fire for this update.

## Triggers and delivery

- **Event filters (`on`)**: Matches fields on a committed platform fact. Omit `on` to watch formal result commits by default, or pass `"on": null` for manual/schedule-only operation. Supported `on.kind` values:
  - `result` (`node`, `type`, `subject` = result ID, `revision`)
  - `state` (`type`, `subject` = business ID, `revision`)
  - `task` (`node`, `subject` = Task ID, `status`, `previous`)
  - `run` (`status`, `previous`), `current_run`, `run_deleted`
  - `monitor` (`subject` = monitor ID; may reference a monitor outside this Timeline on the same platform)
  - `signal` (`subject` = Hook name, emitted by a Loop Hook with `action="signal"`, `name`, `target`, `phase`, and `frequency`; note that directed events meant to wake a waiting business Task use `send_event`).
- **Schedules, conditions, and coalescing**: Configure `every` (seconds) or `daily` (`"HH:MM"`) + `timezone` for periodic refreshes (event, schedule, and manual triggers all run the same `steps`). Optionally gate execution with `condition` (using the deterministic expression syntax against the observation input). Set `each=true` to process every matching event individually; by default, queued event refreshes may coalesce.
- **Notifications (`notify_on` and `route`)**: Set `notify_on` to `"event"` and/or `"schedule"` (initial generation and manual refreshes never send notifications). `route` optionally selects a configured notification outlet (webhook or command adapter), defaulting to the Run's outlet. Alerts send `summary` and, when configured, the Timeline web link (set `web_url` to a team-accessible platform URL if the server lacks a public web address).
- **Manual refresh**: Trigger an immediate run via `observations(action="refresh", run_id=..., token=..., name=...)` or the Timeline UI refresh button. A failed generation leaves the last good view intact.

## Update scope

- **Run-local overrides (`update_method`)**: `control_run(action="update_method", run_id=..., token=..., observations={name: patch})` modifies *only* that Run while preserving its `run_id` (to perform an authorized Run-local edit manually, obtain a token via `acquire_run`, call `control_run(action="update_method")`, and call `finish`):
  - A field patch overrides just that field on the Loop default; setting an interval (`every`) replaces a `daily` schedule and vice versa.
  - Passing `null` for an observation name stops and disables it; `inherit=[name]` restores the Loop default. If a newly published Loop removes a default observation, a Run that defined its own custom `steps` keeps its arrangement.
- **Publishing and applying Loop versions**: Publish reusable defaults via `edit_loop(action="set_loop")` and `manage_loop(action="publish")`. Pass `key` to `update_method` to apply an installed version of the same Loop to a Run (`follow=true` opts into future explicit publications; `follow=false` pins that version). To test draft business changes on a single Run without updating `follow=true` Runs, export the draft package, import it onto the platform as an installed key, and apply that `key` only to the target Run.
- **In-flight stability across method updates**:
  - Existing business Tasks keep their original output contracts and routes; newly scheduled business Tasks use the updated effective method, and a Run's disabled fallback or `global_agent_node` stays disabled across method updates.
  - Publishing a metadata-only change preserves an observation's event cursor, queued work, and next scheduled time; changing `steps` or bundled assets lets the updated view render immediately.
  - Observation runs already triggered before an update finish with their original `steps` and notification `route` (even if a remote executor replies late), though only the active generation updates the saved view. Explicitly disabling or removing an observation cancels its remaining pending generation work.
