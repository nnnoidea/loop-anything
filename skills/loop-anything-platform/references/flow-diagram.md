# User-facing workflow overview

Maintain the Loop's workflow diagram whenever a Loop first becomes complete or when you add or modify nodes, branches, cycles, or task-generation rules. Derive every business relationship directly from the actual Loop definition, node Skills, and scripts—never draw speculative routes.

- Routine parameter edits do not require redrawing.
- Viewing or running a Loop never launches a drawing agent automatically.
- Diagrams are construction documentation, not a mandatory validation gate for saving or starting Runs.

## Every real node must be visible

Include **every** node declared in `read_loop.loop_definition.nodes`. Initialization, planning, execution stages, review, optional branches, and fallback/recovery nodes must each have a visible shape and identifiable name, even when off the main happy path:

- **Group without hiding:** Visual grouping (`group`) is welcome, but never replace real nodes with a single aggregate box (such as `"Experiment pipeline"`), and prose descriptions or bullet lists outside the diagram do not substitute for node shapes.
- **Cross-check before saving:** Compare all node IDs and names in `loop_definition.nodes` against your diagram, including newly added nodes and existing branches:
  - Visually distinguish start/condition/end markers from real Loop nodes.
  - Label evidenced branch conditions and iterative cycles clearly so optional scheduling never looks mandatory.
  - Do not draw duplicate node shapes just because one node runs multiple parallel Tasks or retries at runtime.
- **Scale cleanly:** For large workflows, use grouping, layout direction (`TB` / `LR`), canvas sizing, or scrolling rather than dropping nodes to fit narrow screens. Focused detail diagrams may supplement the full overview, never replace it.

## Express three dimensions separately

Represent **who executes**, **who decides progression**, and **runtime status** independently, include a concise legend, and never rely on color alone:

1. **Who executes (node shape, fill, icon, and text label):**
   - For example, use purple rounded boxes for agents, blue rectangles for scripts or external jobs, and two-tone `"Agent + script"` boxes **only** for genuine collaboration inside a single node.
   - Reflect the selected implementation and real node responsibilities: having multiple alternative candidates, an agent calling helper scripts, or a failure rule handing off to a separate fallback agent node does **not** make a node mixed execution. Note unselected candidates explicitly, and keep execution location (local vs. remote executor) separate from execution type.
   - When node fill denotes execution type, keep runtime status in a separate badge. Reuse `flow` shape syntax; to customize colors, add CSS inside a Markdown `html` fence targeting `.am-node[data-key="NODE_NAME"] > .am-node-shape` `fill` / `stroke` while keeping exact node names so click-to-inspect bindings still resolve.
2. **Who decides progression (edge border style and label):**
   - Use solid/dashed lines and labels to distinguish deterministic lifecycle/route rules from `flow_agent` judgment (including mixed branches).
   - The built-in `flow_agent` adds no business node: mark decision triggers at the source node's exit, and if the destination is chosen dynamically, label that the flow agent decides rather than drawing an undeclared fixed route. (Live Task diagrams show actual scheduled arrangements, with decisions and sessions accessed from the source node; legacy author-defined decision nodes remain visible as declared.)
3. **Runtime status (separate status badge):**
   - Always label static Loop definition diagrams as `"Not running"`—never invent live execution statuses.

## Tools and template

This Skill bundles the offline `Answer me with HTML` renderer (MIT), so no extra Skill, frontend build project, or external drawing service is needed. Rendering HTML requires Node.js 20+; viewing saved HTML requires nothing extra. Run from this Skill directory (or pass absolute script paths):

```sh
# Copy the template and edit it for the actual workflow.
cp assets/flow.md /tmp/my-loop-flow.md
python3 scripts/render_flow.py /tmp/my-loop-flow.md --output /tmp/my-loop-flow.html

# Read the current draft revision, then render/save to that draft.
python3 scripts/render_flow.py /tmp/my-loop-flow.md --draft-id DRAFT_ID --revision REVISION
# Add --url http://127.0.0.1:8769 for a nondefault platform.
```

**How rendering and asset saving behave:**
- `render_flow.py` reuses `call.py` connection settings and `edit_loop(action="put_asset")` to write `docs/flow.md` followed by `docs/flow.html`, returning the updated draft `revision` (it never publishes, starts a Run, or modifies execution rules).
- Because the two `put_asset` writes are **not** atomic, a revision conflict reports which file stopped while leaving earlier writes intact—on conflict, reread and check the draft before continuing rather than overwriting newer edits.
- Local `--output` rendering makes zero platform or network connections, disables upstream update checks, and isolates theme settings from global user config.

**How the web overview renders and binds nodes:**
- The Loop overview displays `docs/flow.html` inside an isolated `iframe` (auto-sized to content height with no access to platform DOM/APIs or external networks), while `docs/flow.md` stays saved as editable source. Both assets travel automatically in standard `.loop.zip` import/export and can be read via `read_loop(asset_path=...)` or updated/deleted via `edit_loop(action="put_asset")` (custom HTML can be saved directly, though the bundled components and renderer are preferred). If `docs/flow.html` is absent or unreadable, a lightweight notice above the clickable declared node cards distinguishes an undrawn diagram from a corrupted file.
- Clicking a node opens its configuration, execution states, and lifecycle matrix in the platform sidebar without any author messaging script:
  - Bundled `flow` shapes bind automatically by exact unique node name or ID. For duplicate display names or custom HTML/SVG shapes, add `data-loop-node="REAL_NODE_ID"` to the shape element. Never bind auxiliary condition/end markers or rely on fuzzy matching, and preserve bindings when restyling shapes or colors.
  - Sidebar transition rules group by `(source, target)` and support target filtering while keeping individual events, `when` conditions, and actions visible (common effects appear once).
  - The sidebar labels **executor**, **transition decision-maker**, and **destination handler** separately: a lifecycle state machine transitioning `failed → agent` is still a **state-machine** transition decision (not an agent deciding the transition), `flow_agent` routes carry their own decision label, unknown dynamic targets are never guessed, and wait/terminal states are not forced into script/agent categories. Explain the business meaning and thresholds of custom events in node Skills or candidate descriptions, since event names alone do not document thresholds.

## Syntax and available components

Write Markdown for titles, explanations, and sections (each `##` heading creates a visual panel; `template: doc` suits sequential reading while `sheet` suits multi-panel layouts), using `flow` code fences:

````markdown
```flow TB
(Clarify goal) -> Plan work: exploration needed
Clarify goal -> Execute work: plan already known
Plan work -> Execute work: submit round parameters
Execute work -> Analyze results: round results ready
Analyze results -> Plan work: another round needed
Analyze results -> (Done): goal achieved
```
````

- **Edges:** `A -> B: relationship` (solid), `A --> B: condition` (dashed), `A -> B & C` (fan-out).
- **Shapes & grouping:** `(Start)`, `{Condition}`, `[(Data)]`, and `group Group name: A, B`.
- **Direction & naming:** `TB` (top-to-bottom) or `LR` (left-to-right). Write node names directly—do **not** use Mermaid `id[Name]` syntax.
- **Supplemental components:** `sequence`, `timeline`, `tree`, and Markdown tables can supplement the overview when helpful. Query component docs on demand rather than using every widget at once:

```sh
node scripts/vendor/answer-me-with-html/am.mjs list
node scripts/vendor/answer-me-with-html/am.mjs help flow
node scripts/vendor/answer-me-with-html/am.mjs help sequence
```

Keep the main flow diagram focused on all real nodes plus concise notes for completion, error recovery, and optional branches—leave granular ports, candidate lists, and full lifecycle matrices in the interactive sidebar rather than turning them into extra workflow nodes. Preview the rendered HTML page to verify node coverage, text legibility, branch accuracy, and narrow-screen layout.
