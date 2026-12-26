"""Loop review reports (read-only storage & display) and Agent-native Review / Route-Graduation Handoff."""
import json
from urllib.parse import urlencode

from loop_anything.runtime import run_facts, work
from loop_anything.runtime.model import Invalid

REVIEW_COLUMNS = """e.timeline_id,e.key,json_extract(e.document,'$.review.run_count') AS count,
    json_extract(e.document,'$.at') AS at,
    EXISTS(SELECT 1 FROM work_review_html h WHERE h.timeline_id=e.timeline_id AND h.key=e.key) AS has_html"""
REVIEW_ENTRY = """json_type(e.document,'$.review.loop_id')='text'
    AND json_extract(e.document,'$.source_timeline_id')=e.timeline_id"""


def latest_reports(db, loop_id=None):
    where = " AND json_extract(e.document,'$.review.loop_id')=?" if loop_id else ""
    return db.execute(f"""WITH ranked AS (
        SELECT {REVIEW_COLUMNS},json_extract(e.document,'$.review.loop_id') AS loop_id,
               row_number() OVER(PARTITION BY json_extract(e.document,'$.review.loop_id')
                                 ORDER BY json_extract(e.document,'$.at') DESC,e.rowid DESC) AS rank
        FROM work_entries e WHERE {REVIEW_ENTRY}{where})
        SELECT * FROM ranked WHERE rank=1""", (loop_id,) if loop_id else ())


def report_url(timeline_id, key):
    return '/api/assignments/review/report?' + urlencode(dict(timeline_id=timeline_id, key=key))


def report_metadata(report):
    return dict(reported_at=report['at'], count=report['count'],
                report_url=report_url(report['timeline_id'], report['key']) if report['has_html'] else None)


def save_report_html(db, entry, html):
    if not entry.get('review') or not entry['text'].strip():
        raise Invalid('HTML 报告需要回顾记录与供 Agent 接续的正文')
    content = html.encode('utf-8')
    if len(content) > 1024 * 1024:
        raise Invalid('回顾 HTML 须在 1 MiB 以内')
    identity = (entry['source_timeline_id'], entry['key'])
    db.execute("""INSERT INTO work_review_html(timeline_id,key,html) VALUES (?,?,?)
        ON CONFLICT(timeline_id,key) DO UPDATE SET html=excluded.html""", (*identity, content))
    return report_url(*identity)


def read_report_html(store, timeline_id, key):
    with store.connection() as db:
        row = db.execute('SELECT html FROM work_review_html WHERE timeline_id=? AND key=?', (timeline_id, key)).fetchone()
    if row is None:
        raise Invalid('没有找到这份 HTML 报告')
    return row[0]


def overview(store, kind='review'):
    """List published Loop review reports persisted on Timelines (read-only)."""
    if kind != 'review':
        raise Invalid('未知页面')
    with store.connection() as db:
        db.execute('BEGIN')
        items = []
        for report in latest_reports(db):
            lid = report['loop_id']
            loop = db.execute(
                "SELECT json_extract(document,'$.name') FROM loop_definitions WHERE json_extract(document,'$.id')=? LIMIT 1",
                (lid,),
            ).fetchone()
            items.append(dict(
                id=None,
                title=(loop[0] if loop else None) or lid,
                timeline_id=report['timeline_id'],
                state='completed',
                at=report['at'],
                scope={'loop_id': lid},
                **report_metadata(report),
            ))
        items.sort(key=lambda item: float(item.get('at') or 0.0), reverse=True)
        return {'items': items}


def build_review_handoff(store, *, loop_id=None, mode='review', source_node=None, event=None, engine=None, base_url=''):
    """Build a self-bootstrapping Agent handoff prompt for Loop trajectory review or route graduation.

    Instead of spawning a hardcoded server-side CLI in an empty workspace, hand rich trajectory
    facts directly to the user's own Coding Agent (Claude Code / Codex / Gemini / OpenCode / Cursor).
    """
    mode = 'graduate' if str(mode or '').strip().lower() == 'graduate' else 'review'
    opt = run_facts.loop_optimization_summary(store, loop_id=loop_id or None)
    versions = opt.get('versions') or []
    candidates = (opt.get('route_graduation') or {}).get('candidates') or []

    selected_cand = None
    warning = ''
    if mode == 'graduate':
        for cand in candidates:
            if (not loop_id or cand.get('loop_id') == loop_id) and (not source_node or cand.get('source_node') == source_node) and (not event or cand.get('event') == event):
                selected_cand = cand
                break
        if selected_cand is None and not source_node and not event and candidates:
            selected_cand = candidates[0]
        if selected_cand is not None:
            if not loop_id:
                loop_id = selected_cand.get('loop_id')
        else:
            warning = '未找到匹配的规则固化候选，已自动降级为常规轨迹复盘指令。'
            mode = 'review'

    if not loop_id and versions:
        loop_id = versions[-1].get('loop_id')

    loop_name = loop_id or '全部已安装 Loop'
    installed_key = ''
    recent_runs = []
    report_timeline_id = ''
    with store.connection() as db:
        db.execute('BEGIN')
        if loop_id:
            lrow = db.execute(
                """SELECT d.key, d.document FROM loop_definitions d
                   LEFT JOIN loop_library l ON l.key=d.key
                   WHERE json_extract(d.document,'$.id')=? AND l.archived_at IS NULL
                   ORDER BY d.rowid DESC LIMIT 1""",
                (loop_id,),
            ).fetchone()
            if lrow:
                installed_key = lrow[0]
                ldoc = json.loads(lrow[1])
                loop_name = ldoc.get('name') or loop_id
            for rrow in db.execute(
                """SELECT r.id, json_extract(r.document,'$.title') AS title, json_extract(r.document,'$.status') AS status,
                          json_extract(l.document,'$.version') AS version
                   FROM runs r JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
                   WHERE json_extract(l.document,'$.id')=?
                   ORDER BY coalesce(json_extract(r.document,'$.last_activity_at'), json_extract(r.document,'$.created_at')) DESC
                   LIMIT 10""",
                (loop_id,),
            ):
                recent_runs.append(dict(rrow))
            rep = latest_reports(db, loop_id).fetchone()
            if rep:
                report_timeline_id = rep['timeline_id']

    platform_url = work.preferred_http_base(getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''), base_url) or 'http://127.0.0.1:8877'
    scoped_versions = [v for v in versions if not loop_id or v.get('loop_id') == loop_id]
    scoped_cands = [c for c in candidates if not loop_id or c.get('loop_id') == loop_id]

    context = {
        'platform_url': platform_url,
        'mode': mode,
        'loop_id': loop_id or '',
        'loop_name': loop_name,
        'installed_key': installed_key,
        'report_timeline_id': report_timeline_id,
        'version_count': len(scoped_versions),
        'recent_run_ids': [r['id'] for r in recent_runs],
        'graduation_candidates': len(scoped_cands),
        'selected_candidate': selected_cand,
        **({'warning': warning} if warning else {}),
    }

    ver_lines = [
        f"  - v{v['version']}: {v['run_count']} Runs · 完成率 {round((v.get('completion_rate') or 0) * 100)}% · 中位轮数 {'—' if v.get('median_rounds') is None else v['median_rounds']} · 重试 {v.get('total_retries', 0)} / 失败 {v.get('failure_count', 0)}"
        for v in scoped_versions[-5:]
    ] or ['  - （尚未聚合到多版本对比数据）']
    run_ids_str = ', '.join(r['id'] for r in recent_runs[:8]) or '（请先调用 list_runs 查询）'
    read_loop_call = f'read_loop(key="{installed_key}")' if installed_key else 'list_loops() 获取最新 key 后调用 read_loop(key=...)'

    if mode == 'graduate' and selected_cand:
        suggested_json = json.dumps(selected_cand.get('suggested_route') or {}, ensure_ascii=False, indent=2)
        prompt = (
            f"请帮我把 Loop「{loop_name}」（`loop_id={loop_id}`）中已经高度稳定的 Agent 决策分支固化为确定性声明式 `routes` 规则，并通过离线 A/B 回放验证无回归。\n\n"
            f"### 平台与固化候选上下文\n"
            f"- 平台地址：`{platform_url}`（使用 `loop-anything-platform` Skill 的 `scripts/call.py` 调用平台工具）\n"
            f"- 已安装版本 Key：`{installed_key or '请先调用 list_loops 获取'}`\n"
            f"- 候选分支：`{selected_cand.get('source_node')}` 节点在 `{selected_cand.get('event')}` 事件后，"
            f"跨 {selected_cand.get('run_count')} 次 Run 有 **{selected_cand.get('consistent_count')}/{selected_cand.get('decision_count')} ({round((selected_cand.get('consistency_ratio') or 0) * 100)}%)** 一致选择了 `{selected_cand.get('next_action')}`。\n"
            f"- 建议替换为以下声明式 Route（可直接用于 `edit_loop(action=\"put_node\")`，请核对边界条件后再应用）：\n"
            f"```json\n{suggested_json}\n```\n\n"
            f"### 执行步骤\n"
            f"1. 调用 `{read_loop_call}` 与 `read_run(view=\"facts\", run_ids={json.dumps([r['id'] for r in recent_runs[:6]])}, source=\"attempts\")` 核查该分支是否有例外情况需要加 `when` 条件或保留兜底。\n"
            f"2. 使用 `edit_loop` 基于当前版本创建草稿，将稳定分支固化为声明式 `routes`（减少不必要的 `flow_agent` 唤醒），并补充必要的边界条件。\n"
            f"3. 运行 `check_loop(mode=\"validate\")`、`check_loop(mode=\"test\")`；若该 Loop 已有回归用例，先跑基线再跑 `check_loop(mode=\"replay\", draft_id=..., baseline_eval_run_id=...)` 验证离线 A/B 差异。\n"
            f"4. 向我汇报改动摘要与测试/回放结果，待我确认后执行 `manage_loop(action=\"publish\")`。\n"
        )
    else:
        cand_note = (
            f"- 已发现 {len(scoped_cands)} 条可固化为确定性规则的高频 `flow_agent` 决策（例如 `{scoped_cands[0].get('source_node')} · {scoped_cands[0].get('event')} → {scoped_cands[0].get('next_action')}`）\n"
            if scoped_cands else ''
        )
        tl_note = f"- 已有复盘记录 Timeline：`{report_timeline_id}`（可将新结论追加到同一 Timeline）\n" if report_timeline_id else ''
        prompt = (
            f"请帮我对 Loop「{loop_name}」（`loop_id={loop_id or '请先从 list_loops 选择'}`）做一次基于真实执行轨迹的深度复盘与离线 A/B 优化。\n\n"
            f"### 平台与轨迹上下文\n"
            f"- 平台地址：`{platform_url}`（使用 `loop-anything-platform` Skill 的 `scripts/call.py` 调用平台工具）\n"
            f"- 已安装版本 Key：`{installed_key or '请先调用 list_loops 获取'}`\n"
            f"- 近期 Run IDs：`{run_ids_str}`\n"
            f"{tl_note}"
            f"- 当前版本宏效率统计：\n" + '\n'.join(ver_lines) + "\n"
            f"{cand_note}\n"
            f"### 执行步骤（按 `references/loop-review.md`）\n"
            f"1. **拉取真实轨迹**：调用 `read_run(view=\"facts\", run_ids=..., source=\"attempts\")` 与 `source=\"history\"`，定位失败重试、耗时瓶颈、冗余读取与波动决策（同时抽查成功 Run）。\n"
            f"2. **定位根因并沉淀回归用例**：对关键失败或弱决策节点调用 `read_run(view=\"attempt\")` 核对输入输出，用 `check_loop(mode=\"eval_cases\", operation=\"capture\")` 冻结高价值现场作为离线回归用例。\n"
            f"3. **修改单节点 Skill / 规则并离线 A/B 验证**：用 `edit_loop` 在草稿中做精准修改（如收紧节点 Skill、补充确定性重试或把稳定分支固化为 `routes`），通过 `check_loop(mode=\"replay\", draft_id=..., baseline_eval_run_id=...)` 对比字段级与文件级 Diff。\n"
            f"4. **沉淀复盘结论**：向我汇报定位到的根因、A/B 净收益与改动建议；如需在工作台 `#rsi` 留档，调用 `append_timeline(..., review={{\"loop_id\": \"{loop_id or '<loop_id>'}\", \"run_count\": N}})`（可选附带 `review_html`）。\n"
        )

    return {'ok': True, 'mode': mode, 'context': context, 'prompt': prompt}
