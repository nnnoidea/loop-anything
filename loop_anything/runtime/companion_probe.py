"""Standardized external-Loop telemetry probe protocol and L0->L1 Loop migration bridge.

External Loops can publish a lightweight canonical JSON manifest (`topic_status.json` or
`.loop-anything-probe.json`) or supply a read-only `probe_command` that prints the same
schema to stdout. This avoids central hardcoded directory heuristics and provides a
one-step L0 (read-only watch) -> L1 (editable Loop draft) adoption funnel.
"""
import copy
import json
import os
from pathlib import Path
import re
import time

from loop_anything.runtime.host_runtime import run_command
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import uid
from loop_anything.runtime import work

PROBE_SCHEMA_VERSION = '1'
PROBE_FILENAMES = ('topic_status.json', '.loop-anything-probe.json')
MAX_PROBE_BYTES = 2 * 1024 * 1024
DEFAULT_PROBE_TIMEOUT = 15.0

_VALID_STATUSES = {
    'completed', 'running', 'stalled', 'degraded', 'incomplete',
    'waiting_primary', 'prepared', 'configured', 'failed', 'regressed', 'pending',
}
_STATUS_TO_FIVE_STATE = {
    'running': 'healthy',
    'completed': 'healthy',
    'degraded': 'degraded',
    'regressed': 'degraded',
    'stalled': 'slow',
    'failed': 'stopped',
    'incomplete': 'stopped',
    'pending': 'queued',
    'prepared': 'queued',
    'waiting_primary': 'queued',
    'configured': 'queued',
}


def validate_probe_command(probe_command):
    """Validate an optional read-only probe command argv array."""
    if probe_command is None:
        return None
    if not isinstance(probe_command, list) or not probe_command or len(probe_command) > 32:
        raise Invalid('probe_command must be a nonempty string array (at most 32 args)')
    cleaned = []
    for item in probe_command:
        if not isinstance(item, str) or not item.strip() or '\0' in item:
            raise Invalid('probe_command items must be nonempty strings without NUL bytes')
        cleaned.append(item)
    return cleaned


def _safe_float(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        if f != f or f in (float('inf'), float('-inf')):
            return None
        return f
    return None


def _normalize_status(value, default='running'):
    s = str(value or '').strip().lower()
    if s in _VALID_STATUSES:
        return s
    aliases = {
        'done': 'completed',
        'success': 'completed',
        'succeeded': 'completed',
        'finished': 'completed',
        'ok': 'completed',
        'error': 'failed',
        'crashed': 'failed',
        'aborted': 'failed',
        'idle': 'stalled',
        'queued': 'pending',
        'in_progress': 'running',
        'active': 'running',
    }
    return aliases.get(s, default)


def _normalize_metric(raw_metric):
    if isinstance(raw_metric, dict):
        name = str(raw_metric.get('name') or 'metric').strip() or 'metric'
        val = _safe_float(raw_metric.get('value'))
        if val is None:
            return None
        higher = raw_metric.get('higher_is_better')
        if not isinstance(higher, bool):
            low = name.lower()
            higher = not any(tok in low for tok in ('loss', 'error', 'wer', 'cer', 'perplexity', 'latency'))
        return {'name': name, 'value': val, 'higher_is_better': higher}
    val = _safe_float(raw_metric)
    if val is not None:
        return {'name': 'metric', 'value': val, 'higher_is_better': True}
    return None


def normalize_probe_payload(payload, root, *, probe_source='manifest', now=None, probe_file=None):
    """Convert canonical `topic_probe` JSON into the raw snapshot schema consumed by observability."""
    if not isinstance(payload, dict):
        raise Invalid('topic_probe payload must be a JSON object')
    now = time.time() if now is None else float(now)
    root_path = Path(root)

    title = str(payload.get('title') or '').strip() or root_path.name
    owner = str(payload.get('owner') or '').strip()
    primary_metric = _normalize_metric(payload.get('primary_metric'))
    metric_name = primary_metric['name'] if primary_metric else None
    higher_is_better = primary_metric['higher_is_better'] if primary_metric else True

    raw_rounds = payload.get('rounds')
    rounds_list = raw_rounds if isinstance(raw_rounds, list) else []
    raw_edges = payload.get('edges')
    edges_list = raw_edges if isinstance(raw_edges, list) else []
    raw_incidents = payload.get('incidents')
    incidents_list = raw_incidents if isinstance(raw_incidents, list) else []
    raw_artifacts = payload.get('artifacts')
    artifacts_list = raw_artifacts if isinstance(raw_artifacts, list) else []

    items = []
    graph_nodes = []
    graph_edges = []
    seen_edge_pairs = set()
    best_item = None
    best_val = None

    for idx, r in enumerate(rounds_list):
        if not isinstance(r, dict):
            continue
        rid = str(r.get('id') or f'r{idx}').strip() or f'r{idx}'
        label = str(r.get('label') or rid).strip() or rid
        parent_id = str(r.get('parent_id') or '').strip() or None
        r_status = _normalize_status(r.get('status'), default='completed')
        r_metric_obj = _normalize_metric(r.get('metric'))
        if r_metric_obj is not None and metric_name and r_metric_obj['name'] == 'metric':
            r_metric_obj['name'] = metric_name
            r_metric_obj['higher_is_better'] = higher_is_better
        r_val = r_metric_obj['value'] if r_metric_obj else None
        r_mname = r_metric_obj['name'] if r_metric_obj else (metric_name or 'metric')
        if r_val is not None:
            if metric_name is None:
                metric_name = r_mname
                higher_is_better = r_metric_obj['higher_is_better']
            is_better = best_val is None or (r_val > best_val if higher_is_better else r_val < best_val)
            if is_better:
                best_val = r_val
                best_item = (rid, label, r_val, r_mname, str(r.get('output_path') or '').strip())

        output_path = str(r.get('output_path') or '').strip()
        recipe = r.get('recipe') if isinstance(r.get('recipe'), dict) else {}
        metrics_map = {r_mname: r_val} if r_val is not None else {}
        if isinstance(r.get('metrics'), dict):
            for mk, mv in r['metrics'].items():
                fv = _safe_float(mv)
                if fv is not None:
                    metrics_map[str(mk)] = fv

        item = {
            'name': rid,
            'label': label,
            'kind': 'probe_round',
            'status': r_status,
            'five_state': _STATUS_TO_FIVE_STATE.get(r_status, 'healthy'),
            'parent_id': parent_id,
            'metrics': metrics_map,
            'primary_metric_name': r_mname if r_val is not None else None,
            'primary_metric_value': r_val,
            'metric_text': f'{r_mname} {r_val:.4g}' if r_val is not None else '',
            'output_path': output_path,
            'recipe': copy.deepcopy(recipe),
            'updated_at': _safe_float(r.get('updated_at')) or now,
            'note': str(r.get('note') or '').strip(),
        }
        items.append(item)
        graph_nodes.append({
            'id': rid,
            'label': label,
            'status': r_status,
            'five_state': item['five_state'],
            'metric': r_val,
            'metric_name': r_mname if r_val is not None else None,
            'metric_text': item['metric_text'],
            'output_path': output_path,
            'parent_id': parent_id,
        })
        if parent_id:
            pair = (parent_id, rid)
            if pair not in seen_edge_pairs:
                seen_edge_pairs.add(pair)
                graph_edges.append({'from': parent_id, 'to': rid, 'label': str(r.get('edge_label') or '').strip()})

    for e in edges_list:
        if not isinstance(e, dict):
            continue
        src = str(e.get('from') or e.get('source') or '').strip()
        dst = str(e.get('to') or e.get('target') or '').strip()
        if src and dst and (src, dst) not in seen_edge_pairs:
            seen_edge_pairs.add((src, dst))
            graph_edges.append({'from': src, 'to': dst, 'label': str(e.get('label') or '').strip()})

    # Determine overall status
    if payload.get('status'):
        overall_status = _normalize_status(payload.get('status'), default='running')
    elif any(it['status'] == 'failed' for it in items):
        overall_status = 'failed'
    elif any(it['status'] == 'stalled' for it in items):
        overall_status = 'stalled'
    elif any(it['status'] == 'degraded' for it in items):
        overall_status = 'degraded'
    elif any(it['status'] == 'running' for it in items):
        overall_status = 'running'
    elif items and all(it['status'] == 'completed' for it in items):
        overall_status = 'completed'
    else:
        overall_status = 'running'

    # Champion & primary metric summary
    best_metric = None
    champion = None
    if primary_metric is not None and (best_val is None or (primary_metric['value'] > best_val if higher_is_better else primary_metric['value'] < best_val)):
        best_metric = {'name': primary_metric['name'], 'value': primary_metric['value'], 'higher_is_better': higher_is_better}
    elif best_item is not None:
        best_metric = {'name': best_item[3], 'value': best_item[2], 'higher_is_better': higher_is_better}
    if best_item is not None:
        champion = {
            'name': best_item[0],
            'label': best_item[1],
            'metric_name': best_item[3],
            'metric_value': best_item[2],
            'output_path': best_item[4],
        }
        for it in items:
            if it['name'] == best_item[0]:
                it['is_champion'] = True

    deliverables = []
    for a in artifacts_list:
        if not isinstance(a, dict):
            continue
        apath = str(a.get('path') or '').strip()
        if not apath:
            continue
        deliverables.append({
            'label': str(a.get('label') or Path(apath).name).strip(),
            'path': apath,
            'kind': str(a.get('kind') or 'artifact').strip(),
        })
    if not deliverables and champion and champion.get('output_path'):
        deliverables.append({'label': champion['label'], 'path': champion['output_path'], 'kind': 'champion'})

    probe_incidents = []
    for idx, inc in enumerate(incidents_list):
        if not isinstance(inc, dict):
            continue
        summary = str(inc.get('summary') or inc.get('issue') or '').strip()
        if not summary:
            continue
        ikind = str(inc.get('kind') or 'error').strip().lower()
        probe_incidents.append({
            'key': str(inc.get('key') or f'probe:{idx}:{ikind}').strip(),
            'kind': ikind,
            'summary': summary[:240],
            'rerun_hint': str(inc.get('rerun_hint') or '').strip(),
            'path': str(inc.get('path') or str(root_path)).strip(),
        })

    headline = str(payload.get('headline') or '').strip()
    if not headline:
        done_cnt = sum(1 for it in items if it['status'] == 'completed')
        parts = [f'{done_cnt}/{len(items)} 轮已完成'] if items else [overall_status]
        if best_metric:
            parts.append(f"最优 {best_metric['name']}={best_metric['value']:.4g}")
        headline = ' · '.join(parts)

    entry_command = None
    raw_entry = payload.get('entry_command')
    if isinstance(raw_entry, list) and raw_entry and all(isinstance(x, str) and x.strip() for x in raw_entry):
        entry_command = list(raw_entry)

    return {
        'mode': 'probe',
        'probe_schema_version': str(payload.get('schema_version') or PROBE_SCHEMA_VERSION),
        'probe_source': probe_source,
        'probe_file': str(probe_file) if probe_file else None,
        'overall_status': overall_status,
        'headline': headline,
        'inferred_title': title,
        'inferred_owner': owner,
        'items': items,
        'rounds': items,
        'shards': [],
        'stages': ['probe'],
        'best_metric': best_metric,
        'champion': champion,
        'deliverables': deliverables,
        'probe_incidents': probe_incidents,
        'research_graph': {
            'kind': 'probe',
            'nodes': graph_nodes,
            'edges': graph_edges,
        },
        'entry_command': entry_command,
        'upgrade_hint': {
            'current_stage': 'L0',
            'next_stage': 'L1',
            'action': 'manage_monitor(action="draft_loop")',
            'message': '当前为外部只读伴随（L0）；可通过 draft_loop 一键生成 L1 托管 Loop 草稿，解锁可控编辑、状态机续跑与离线轨迹回放调优。',
        },
        'latest_mtime': max([it['updated_at'] for it in items], default=now),
        'last_activity_at': max([it['updated_at'] for it in items], default=now),
    }


def probe_directory(root, *, probe_command=None, now=None, stall_seconds=1800.0, timeout=DEFAULT_PROBE_TIMEOUT):
    """Attempt standardized topic_probe telemetry before falling back to heuristic directory scans.

    Returns normalized raw snapshot dict when a probe command or manifest is present, or None
    when the directory does not provide a standard probe interface.
    """
    root_path = Path(root)
    now = time.time() if now is None else float(now)

    if probe_command is not None:
        cmd = validate_probe_command(probe_command)
        res = run_command(cmd, '', timeout=float(timeout), cwd=str(root_path))
        if res.returncode != 0:
            err_tail = (res.stderr or res.stdout or '').strip()[-400:]
            raise Invalid(f'probe_command exited with code {res.returncode}: {err_tail}')
        raw_out = (res.stdout or '').strip()
        if not raw_out:
            raise Invalid('probe_command produced empty stdout; expected canonical topic_probe JSON')
        if len(raw_out.encode('utf-8', errors='replace')) > MAX_PROBE_BYTES:
            raise Invalid('probe_command output exceeds 2 MiB limit')
        try:
            payload = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            raise Invalid(f'probe_command stdout is not valid JSON: {exc}') from exc
        return normalize_probe_payload(payload, root_path, probe_source='command', now=now)

    for fname in PROBE_FILENAMES:
        candidate = root_path / fname
        try:
            if not candidate.is_file() or candidate.is_symlink():
                continue
            if candidate.stat().st_size > MAX_PROBE_BYTES:
                continue
            payload = json.loads(candidate.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            return normalize_probe_payload(payload, root_path, probe_source='manifest', now=now, probe_file=candidate)
    return None


def _slug_loop_id(title):
    cleaned = re.sub(r'[^a-zA-Z0-9_-]+', '-', str(title or '').strip()).strip('-').lower()
    if not cleaned:
        cleaned = 'external-loop'
    return f'l1-{cleaned[:40]}-{uid("lp")[-6:]}'


def _infer_external_command(watch_path, snapshot, explicit_command=None):
    if explicit_command is not None:
        return validate_probe_command(explicit_command)
    snap = snapshot if isinstance(snapshot, dict) else {}
    if isinstance(snap.get('entry_command'), list) and snap['entry_command']:
        return list(snap['entry_command'])
    root = Path(watch_path)
    if root.is_dir():
        for name in ('run.sh', 'train.sh', 'run_experiment.sh', 'run.py', 'train.py', 'main.py'):
            if (root / name).is_file():
                return ['bash', name] if name.endswith('.sh') else ['python3', name]
    return ['python3', '-c', 'print("Replace run_external command with your external Loop entry script")']


def build_l1_loop_draft(
    store,
    target_id,
    *,
    loop_name=None,
    command=None,
    agent_command=None,
    node_skill=None,
):
    """L0 -> L1 adoption helper: wrap a watched external directory into an editable Loop draft.

    Creates a structurally valid two-node Loop draft in `store`:
      1. `run_external` (command node wrapping the existing external script/directory in place)
      2. `review_and_decide` (Agent decision/review node wired via declarative `routes` on
         `completed` and `failed`, capturing trajectories into Timeline for offline A/B replay)
    """
    from loop_anything.interfaces.platform_tools import PlatformTools

    watch = None
    with store.connection() as db:
        for row in work.rows(db, 'companion'):
            if row.get('id') == target_id or row.get('timeline_id') == target_id:
                watch = copy.deepcopy(row)
                break
    if watch is None:
        raise Invalid('Unknown companion_id or timeline_id for draft_loop')

    snap = watch.get('snapshot') if isinstance(watch.get('snapshot'), dict) else {}
    watch_path = str(watch.get('path') or '')
    base_title = str(loop_name or '').strip() or f"{watch.get('title') or Path(watch_path).name} (L1 Loop)"
    loop_id = _slug_loop_id(watch.get('title') or Path(watch_path).name)
    ext_cmd = _infer_external_command(watch_path, snap, explicit_command=command)

    metric_hint = ''
    bm = snap.get('best_metric') if isinstance(snap.get('best_metric'), dict) else None
    if bm and bm.get('name') is not None and bm.get('value') is not None:
        metric_hint = f"Observed primary metric so far: {bm['name']} = {bm['value']}.\n"
    deliverables = snap.get('deliverables') if isinstance(snap.get('deliverables'), list) else []
    deliverable_hint = ''
    if deliverables:
        paths = ', '.join(str(d.get('path') or '') for d in deliverables[:5] if isinstance(d, dict) and d.get('path'))
        if paths:
            deliverable_hint = f"Known artifact paths: {paths}.\n"

    handbook_text = (
        f"L1 managed Loop migrated from external companion directory `{watch_path}`.\n"
        "Stage L1 wraps the existing external workflow in `run_external` without rewriting it, "
        "and attaches an Agent review/decision node (`review_and_decide`) so every round is recorded "
        "on a Timeline and can be evaluated with offline A/B replay.\n"
        f"{metric_hint}{deliverable_hint}"
        "Next step (L2): split `run_external` into data, training, and evaluation nodes once ready."
    )
    decision_skill = str(node_skill or '').strip() or (
        "Inspect the latest `run_external` outcome, compare metrics and artifacts against prior "
        "Timeline state, decide whether to launch another iteration with adjusted parameters or "
        "stop, and report structured `decision` (`action`: continue|stop|fix, `rationale`, `next_params`)."
    )

    tools = PlatformTools(store)
    created = tools.call('edit_loop', {'action': 'create', 'name': base_title, 'id': loop_id})
    draft_id = created['draft_id']
    rev = created['revision']

    res = tools.call('edit_loop', {
        'action': 'set_loop',
        'draft_id': draft_id,
        'revision': rev,
        'description': f"L1 editable Loop migrated from companion watch {watch['id']} ({watch_path})",
        'handbook': handbook_text,
    })
    rev = res['revision']

    res = tools.call('edit_loop', {
        'action': 'put_node',
        'draft_id': draft_id,
        'revision': rev,
        'node_id': 'run_external',
        'label': '执行外部实验脚本',
        'description': 'Black-box wrapper around the existing external Loop/script directory (L1 adoption).',
        'instructions': f'Run the existing external workflow in `{watch_path}` and report execution outputs/metrics.',
        'inputs': [],
        'outputs': [{'name': 'run_result', 'type': 'object'}],
        'parameter_schema': {'type': 'object'},
        'routes': [
            {
                'id': 'on_external_completed',
                'event': 'completed',
                'plan': 'review_round',
                'values': {'status': 'completed', 'run_result': {'$': 'outputs.run_result'}},
            },
            {
                'id': 'on_external_failed',
                'event': 'failed',
                'plan': 'review_round',
                'values': {'status': 'failed'},
            },
        ],
    })
    rev = res['revision']

    res = tools.call('edit_loop', {
        'action': 'put_node',
        'draft_id': draft_id,
        'revision': rev,
        'node_id': 'review_and_decide',
        'label': '评估与下轮决策',
        'description': 'Inspect external run results, diagnose failures or regressions, and decide the next step.',
        'instructions': decision_skill,
        'inputs': [],
        'outputs': [{'name': 'decision', 'type': 'object'}],
        'parameter_schema': {'type': 'object'},
        'plan_nodes': ['run_external'],
    })
    rev = res['revision']

    res = tools.call('edit_loop', {
        'action': 'put_step',
        'draft_id': draft_id,
        'revision': rev,
        'plan': 'review_round',
        'step': 'review',
        'node_id': 'review_and_decide',
        'inputs': {},
        'parameters': {'$': 'values'},
    })
    rev = res['revision']

    res = tools.call('edit_loop', {
        'action': 'set_implementation',
        'draft_id': draft_id,
        'revision': rev,
        'node_id': 'run_external',
        'implementation_id': 'local_script',
        'kind': 'command',
        'command': ext_cmd,
        'cwd': watch_path,
        'default': True,
    })
    rev = res['revision']

    agent_impl_args = {
        'action': 'set_implementation',
        'draft_id': draft_id,
        'revision': rev,
        'node_id': 'review_and_decide',
        'implementation_id': 'decision_agent',
        'kind': 'agent',
        'cwd': watch_path,
        'default': True,
    }
    if agent_command is not None:
        agent_impl_args['command'] = validate_probe_command(agent_command)
    res = tools.call('edit_loop', agent_impl_args)
    rev = res['revision']

    # Wire entry + seed on the draft so start_run() launches round 1 automatically
    draft_doc = next(d for d in store.drafts() if d['id'] == draft_id)
    bp = copy.deepcopy(draft_doc['loop_definition'])
    bp['entry'] = 'run_external'
    bp['seed'] = {
        'id': 'initial_run',
        'node': 'run_external',
        'inputs': {},
        'outputs': {'run_result': {'id': 'initial.run_result'}},
        'parameters': {},
    }
    saved_draft = store.save_draft(
        bp,
        draft_doc['implementations'],
        draft_id=draft_id,
        revision=rev,
        assets=draft_doc.get('assets', []),
        checks=draft_doc.get('checks', {}),
    )
    rev = saved_draft['revision']

    validation = tools.call('check_loop', {'mode': 'validate', 'draft_id': draft_id})
    return {
        'draft_id': draft_id,
        'revision': rev,
        'loop_id': loop_id,
        'loop_name': base_title,
        'source_watch_id': watch['id'],
        'source_path': watch_path,
        'timeline_id': watch.get('timeline_id'),
        'nodes': ['run_external', 'review_and_decide'],
        'entry_command': ext_cmd,
        'migration_stage': 'L1',
        'validation': validation,
        'next_steps': [
            'Bind or adjust `run_external` command to your exact script entry if needed.',
            'Bind your preferred Agent CLI command on `review_and_decide` (or leave manual/executor-routed).',
            'Publish via `manage_loop(action="publish")` and start capturing replayable trajectories.',
        ],
    }
