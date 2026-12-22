# Shared resources and external experience libraries

Use `resources` (defaults to `action="read"`) to discover external experience libraries, shared directories, and reference URLs registered on the connected platform:

- Each registration stores a stable `resource_id`, `name`, `description`, `location` (directory path or HTTP(S) URL), and a `skill` entry explaining how agents query or write back to that resource.
- Calling `resources(resource_id=...)` returns both the registration record (including its published workbench `preview`) and `used_by` (every active Loop and draft node referencing that `resource_id`).
- The platform stores registration metadata and previews only—it never fetches registered URLs or reads/mutates files inside a registered directory.

## Register or update a resource

Register or update an entry either through the `resources` tool:

```json
{"action":"set","resource_id":"research-playbook","revision":0,"name":"实验经验库","description":"跨实验沉淀的有效方法、适用边界与已证伪方向","location":"/shared/team/research-playbook","skill":"/shared/team/research-playbook/SKILL.md"}
```

or from the database host CLI:

```sh
loop-anything --db /absolute/path/to/platform.sqlite3 set-resource resource.json
```

- Pass `revision: 0` when creating a new resource, and pass the current `revision` when updating (optimistic concurrency lock).
- Register filesystem paths as seen by the machines that will access them; NAS team executors automatically remap paths located under their configured NAS mount root.

## Refresh the workbench preview after writing new lessons

Whenever an Agent distills new lessons into an external experience library (for example, at the end of an experiment Timeline or right after `compare_timelines`), update the workbench preview without modifying `location` or `skill`:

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

Each preview item also supports optional `details` (expandable text), `timeline_id` (links straight to the source Timeline in the workbench), and `link` / `link_label` (an external HTTP(S) URL or a workbench hash route such as `#work/compare?...` or `#run/...`).

## Recommended linkage loop with an existing experience library

1. **Mount onto decision and summary nodes**: Look up the `resource_id` and call `edit_loop(action="put_node", resources=["research-playbook"])`. The Loop package stores only the `resource_id`; at runtime (and during isolated offline replays via `check_loop(mode="replay")`), the platform resolves the registration into `read_task.resources` and the execution prompt context.
2. **Consult before deciding**: Instruct planning and decision nodes to read the mounted resource's Skill under the active constraints and cite any applied lesson IDs in their decision rationale.
3. **Write back at natural consolidation points**: Once an experiment confirms or falsifies a hypothesis—or right after a cross-Timeline `compare_timelines` review—write the distilled lesson (constraints, conclusion, and the platform's `web_url` / `compare_url` as provenance) into the external library via its Skill, then call `resources(action="update_preview")` so teammates immediately see the refreshed summary in the workbench.
4. **Offline replay safety**: Isolated offline replays (`check_loop(mode="replay")`) inherit registered `shared_resources` metadata read-only so decision nodes can resolve mounted libraries cleanly, while blocking `resources(action="set" | "update_preview")` writes.
