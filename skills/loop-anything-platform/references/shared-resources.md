# Shared resources and external experience libraries

Use `resources` (default `action="read"`) to discover external experience libraries, shared directories, and URLs on the connected platform. Each registration stores a stable `resource_id`, `name`, `description`, a `location` (directory or HTTP(S) URL), and a `skill` entry explaining how to query or write back to that resource. `resources(resource_id=...)` returns both the registration (with its published `preview`) and `used_by` (every active Loop / draft node referencing this ID). The platform stores only this metadata; it never opens URLs or reads/mutates files inside a registered directory.

## Register or update a resource

You can register or update an entry either through the platform tool:

```json
{"action":"set","resource_id":"research-playbook","revision":0,"name":"实验经验库","description":"跨实验沉淀的有效方法、适用边界与已证伪方向","location":"/shared/team/research-playbook","skill":"/shared/team/research-playbook/SKILL.md"}
```

or from the database host CLI (`loop-anything --db /absolute/path/to/platform.sqlite3 set-resource resource.json`). Use `revision: 0` to create, and pass the current `revision` on updates (optimistic concurrency lock). Register paths as seen by the machines that will use them; NAS team executors automatically remap paths inside their configured NAS mount root.

## Refresh the workbench preview after writing new lessons

When an Agent writes newly distilled lessons into an external experience library (for example, at the end of an experiment Timeline or right after `compare_timelines`), refresh the workbench preview without touching `location` or `skill`:

```json
{
  "action": "update_preview",
  "resource_id": "research-playbook",
  "revision": 1,
  "preview": {
    "summary": "最近沉淀的跨实验规律摘要",
    "facts": [{"label": "已沉淀规律", "value": "12 条"}],
    "sections": [{
      "title": "近期核心结论",
      "items": [{
        "title": "低预算下教师分歧样本精标收益最高",
        "text": "5k 标注预算内优先标注教师/学生分歧样本，优于纯伪标签自训练。",
        "timeline_id": "timeline-xxx",
        "link": "#work/compare?tag=%E5%9F%BA%E7%BA%BF%E5%AF%B9%E6%AF%94",
        "link_label": "查看横向对比 →"
      }]
    }]
  }
}
```

Each preview item supports optional `details` (expandable text), `timeline_id` (links straight to the source Timeline in the workbench), and `link` / `link_label` (an HTTP(S) URL to the external doc or a workbench hash such as `#work/compare?...` or `#run/...`).

## Recommended linkage loop with an existing experience library

1. **Mount onto decision and summary nodes**: discover the `resource_id` and call `edit_loop(action="put_node", resources=["research-playbook"])`. The Loop package carries only the ID; at runtime (and during isolated offline replays via `check_loop(mode="replay")`), the platform resolves the registration into `read_task.resources` and the execution prompt context.
2. **Read before deciding**: instruct planning/decision nodes to consult the mounted resource's Skill under the current constraints and cite any applied lesson ID in their decision rationale.
3. **Write back at natural consolidation points**: after an experiment concludes/falsifies a hypothesis, or after a cross-Timeline `compare_timelines` review, write the distilled lesson (including constraints, conclusion, and the platform's `web_url` / `compare_url` as evidence provenance) into your external library using its Skill, then call `resources(action="update_preview")` so teammates see the latest summary immediately in the workbench.
4. **Offline replay safety**: isolated offline replays (`check_loop(mode="replay")`) inherit the registered `shared_resources` metadata read-only so decision nodes can resolve mounted libraries cleanly, while blocking `resources(action="set" | "update_preview")` writes.
