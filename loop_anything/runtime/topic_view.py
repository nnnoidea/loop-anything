"""Core Canonical Topic View and unified native/companion topic reader.

Owns the canonical schema shared across native Loop Runs and external companion watches,
bringing native Run observability back into the platform core.
"""
import copy
import datetime
import json
import math
import os
from pathlib import Path
import re
import time

from loop_anything.runtime import notifications, timelines, work
from loop_anything.runtime.model import Conflict, Invalid, digest
from loop_anything.runtime.topic_alerts import (
    FIVE_STATE_LABELS,
    KIND,
    PRIMARY_METRIC_KEYS,
    STATUS_LABELS,
    _format_delta_vs_ref,
    _format_origin_outlet_label,
    _is_lower_better,
    _normalize_subscription_config,
    _push_native_run_open_p0_snapshot_if_needed,
    available_outlets,
)

CANONICAL_TOPIC_FIELDS = (
    'topic_kind', 'topic_id', 'timeline_id', 'companion_id', 'active_run_id',
    'source_badge', 'read_only', 'timeline', 'companion', 'active_run',
    'runs', 'goals', 'outlets', 'subscription', 'canonical_view',
)

# Lazy companion adapter bridges
def _clean_log_lines(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_clean_log_lines')(*a, **kw)

def _diff_recipes(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_diff_recipes')(*a, **kw)

def _extract_whitelist_recipe(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_extract_whitelist_recipe')(*a, **kw)

def _public_watch(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_public_watch')(*a, **kw)

def _reverse_extract_root_cause(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_reverse_extract_root_cause')(*a, **kw)

def _shorten_recipe_val(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_shorten_recipe_val')(*a, **kw)

def update_subscription(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, 'update_subscription')(*a, **kw)


def _primary_topic_tag(tags, owner=''):
    skip = {'外部伴随', 'companion', 'external', (owner or '').strip().lower()}
    for t in (tags or []):
        if isinstance(t, str) and t.strip() and t.strip().lower() not in skip:
            return t.strip()
    return ''


def _extract_native_eval_aux_records(db, timeline_id, primary_metric, source_kind, state_def=None):
    """Collect ordered per-point metadata (task_id, label, artifact ref, recipe, hypothesis, at) matching timeline_compare.extract_metrics."""
    from loop_anything.runtime import timeline_compare
    records = []
    if source_kind == 'state':
        types_def = (state_def or {}).get('types', {}) if isinstance(state_def, dict) else {}
        rows = db.execute(
            """SELECT s.document FROM work_state s
               WHERE s.timeline_id=?
                 AND NOT EXISTS (SELECT 1 FROM work_state n WHERE n.timeline_id=s.timeline_id
                                 AND n.type=s.type AND n.id=s.id AND n.revision>s.revision)
               ORDER BY json_extract(s.document,'$.at') ASC, s.rowid ASC""",
            (timeline_id,),
        ).fetchall()
        for row in rows:
            doc = json.loads(row[0])
            spec = types_def.get(doc.get('type', ''), {})
            vals = timeline_compare._record_metrics(doc.get('value'), spec.get('summary') if isinstance(spec, dict) else None)
            if primary_metric not in vals:
                continue
            v_obj = doc.get('value') if isinstance(doc.get('value'), dict) else {}
            records.append({
                'task_id': str(doc.get('task_id') or '').strip(),
                'label': timeline_compare._first_string(v_obj, ('action_id', 'label', 'name', 'stage')) or str(doc.get('id') or ''),
                'output_path': timeline_compare._first_string(v_obj, (*timeline_compare._ARTIFACT_KEYS, 'output_path', 'output', 'checkpoint', 'model_path')),
                'hypothesis': timeline_compare._first_string(v_obj, ('hypothesis', 'rationale', 'note', 'summary')),
                'recipe': _extract_whitelist_recipe(None, extra_doc=v_obj),
                'at': doc.get('at'),
            })
    elif source_kind == 'result':
        rows = db.execute(
            """SELECT document FROM work_results
               WHERE timeline_id=?
                 AND (json_type(document,'$.value.metrics')='object'
                      OR json_type(document,'$.value.scores')='object'
                      OR json_type(document,'$.value.eval')='object'
                      OR json_type(document,'$.value.measurements')='object')
               ORDER BY json_extract(document,'$.at') ASC, rowid ASC""",
            (timeline_id,),
        ).fetchall()
        for row in rows:
            doc = json.loads(row[0])
            vals = timeline_compare._record_metrics(doc.get('value'))
            if primary_metric not in vals:
                continue
            v_obj = doc.get('value') if isinstance(doc.get('value'), dict) else {}
            records.append({
                'task_id': str(doc.get('tasks') or '').strip(),
                'label': timeline_compare._first_string(v_obj, ('action_id', 'label', 'name', 'stage')),
                'output_path': timeline_compare._first_string(v_obj, (*timeline_compare._ARTIFACT_KEYS, 'output_path', 'output', 'checkpoint', 'model_path')),
                'hypothesis': timeline_compare._first_string(v_obj, ('hypothesis', 'rationale', 'note', 'summary')),
                'recipe': _extract_whitelist_recipe(None, extra_doc=v_obj),
                'at': doc.get('at'),
            })
    return records


def _build_native_run_canonical_view(db, store, tl_read, active_run_doc):
    """Build the same North Star + L1 Vitals + L2 Up Next/Wave + L3 Spine contract for native Loop Runs."""
    tl_doc = tl_read['timeline']
    now = time.time()
    from loop_anything.runtime import timeline_compare
    state_def = (active_run_doc.get('loop_definition') or {}).get('state') if active_run_doc else tl_doc.get('state_definition')
    metrics_map = timeline_compare.extract_metrics(db, tl_doc['id'], state_def)
    primary_metric = next((pk for pk in PRIMARY_METRIC_KEYS if pk in metrics_map), next(iter(metrics_map), None))

    if not active_run_doc and not primary_metric:
        return {
            'title': tl_doc.get('title') or tl_doc['id'],
            'owner': tl_doc.get('owner') or '',
            'tags': tl_doc.get('tags', []),
            'overall_status': 'pending',
            'suggested_parent_workspace': None,
            'north_star': {
                'mode': 'research',
                'summary_text': (tl_read.get('progress') or {}).get('text') or tl_doc.get('objective') or '独立课题记录',
                'champion': None,
                'latest_completion': None,
                'latest_is_regressed': False,
                'batch_output': None,
                'guardrail': {'ok': True, 'status': 'ok', 'label': '护栏: ✓ 正常'},
                'primary_copy_path': '',
                'primary_copy_label': '',
            },
            'vitals': [],
            'up_next': None,
            'recent_wave': {'total_count': 0, 'items': []},
            'spine': {'kind': 'research_spine', 'primary_metric': None, 'mainline': [], 'falsified_hypotheses': [], 'engineering_faults': [], 'series': []},
        }

    lower_better = _is_lower_better(primary_metric)
    exec_by_id = {e['id']: e for e in ((active_run_doc or {}).get('executions') or [])}
    nodes_def = ((active_run_doc or {}).get('loop_definition') or {}).get('nodes') or {}
    tasks_map = (active_run_doc or {}).get('tasks') or {}
    node_usage_counts = {}
    for t in tasks_map.values():
        nid = (t.get('spec') or {}).get('node', '')
        node_usage_counts[nid] = node_usage_counts.get(nid, 0) + 1

    task_meta_by_id = {}
    completed_tasks_chrono = []
    for tid, task in tasks_map.items():
        spec = task.get('spec') or {}
        node_id = spec.get('node', '')
        node_lbl = (nodes_def.get(node_id) or {}).get('label') or ''
        ref_or_round = str(spec.get('ref') or spec.get('round') or '').strip()
        if node_usage_counts.get(node_id, 0) > 1:
            display_name = ref_or_round or tid
        else:
            display_name = ref_or_round or node_lbl or tid
        att = exec_by_id.get(task.get('execution_id')) or {}
        params = spec.get('parameters') if isinstance(spec.get('parameters'), dict) else {}
        rcp = _extract_whitelist_recipe(None, extra_doc=params)
        if not rcp:
            for pk, pv in params.items():
                if pk not in ('hypothesis', 'rationale', 'note', 'description') and isinstance(pv, (str, int, float)) and not isinstance(pv, bool):
                    rcp[pk] = _shorten_recipe_val(pv)
                    if len(rcp) >= 2:
                        break
        hyp = str(params.get('hypothesis') or params.get('rationale') or params.get('note') or '').strip()
        out_path = ''
        if isinstance(att.get('outputs'), dict):
            for port_val in att['outputs'].values():
                if isinstance(port_val, dict):
                    cand_p = timeline_compare._first_string(port_val, (*timeline_compare._ARTIFACT_KEYS, 'output_path', 'output', 'checkpoint', 'model_path'))
                    if cand_p:
                        out_path = cand_p
                        break
        t_up = att.get('completed_at') or att.get('started_at') or task.get('created_at') or 0.0
        meta_entry = {
            'task_id': tid,
            'display_name': display_name,
            'node_label': node_lbl or display_name,
            'recipe': rcp,
            'hypothesis': hyp,
            'output_path': out_path,
            'updated_at': t_up,
            'status': task.get('status', 'planned'),
        }
        task_meta_by_id[tid] = meta_entry
        if task.get('status') == 'completed':
            completed_tasks_chrono.append(meta_entry)
    completed_tasks_chrono.sort(key=lambda x: (x['updated_at'], x['task_id']))

    eval_points = []
    if primary_metric and primary_metric in metrics_map:
        ms = metrics_map[primary_metric]
        raw_pts = ms.get('points') or []
        aux_list = _extract_native_eval_aux_records(db, tl_doc['id'], primary_metric, ms.get('source'), state_def=state_def)
        if len(aux_list) > len(raw_pts):
            aux_list = aux_list[-len(raw_pts):]
        raw_labels = [str(pt[2]).strip() if len(pt) >= 3 and pt[2] else '' for pt in raw_pts]
        dup_record_label = len(raw_pts) > 1 and len(set(raw_labels)) == 1 and bool(raw_labels[0])
        seen_pt_names = set()
        prev_anchor_rcp = None

        for idx, pt in enumerate(raw_pts):
            x_val, y_val = pt[0], float(pt[1])
            aux = aux_list[idx] if idx < len(aux_list) else {}
            linked_tid = aux.get('task_id') or (
                completed_tasks_chrono[idx]['task_id']
                if len(completed_tasks_chrono) == len(raw_pts)
                else ''
            )
            t_meta = task_meta_by_id.get(linked_tid) or {}
            cand_name = (
                (raw_labels[idx] if not dup_record_label else '')
                or aux.get('label')
                or t_meta.get('display_name')
                or linked_tid
            )
            if not cand_name:
                if isinstance(x_val, (int, float)) and float(x_val).is_integer() and int(x_val) >= 0:
                    cand_name = f'round_{int(x_val)}'
                else:
                    cand_name = f'round_{idx + 1}'
            if cand_name in seen_pt_names:
                cand_name = f'{cand_name}_r{idx + 1}'
            seen_pt_names.add(cand_name)

            cur_rcp = dict(t_meta.get('recipe') or {})
            for rk, rv in (aux.get('recipe') or {}).items():
                cur_rcp.setdefault(rk, rv)
            if idx == 0:
                rcp_diff = [f'{k}={v}' for k, v in list(cur_rcp.items())[:2]] if len(raw_pts) == 1 else []
            elif prev_anchor_rcp:
                rcp_diff = _diff_recipes(cur_rcp, prev_anchor_rcp, top_k=2)
                if not rcp_diff and cur_rcp != prev_anchor_rcp:
                    rcp_diff = [f'{k}={v}' for k, v in cur_rcp.items() if prev_anchor_rcp.get(k) != v][:2]
            else:
                rcp_diff = [f'{k}={v}' for k, v in list(cur_rcp.items())[:2]]

            eval_points.append({
                'index': idx,
                'x': x_val,
                'value': y_val,
                'name': cand_name,
                'task_id': linked_tid,
                'recipe': cur_rcp,
                'recipe_diff': rcp_diff,
                'hypothesis': aux.get('hypothesis') or t_meta.get('hypothesis') or '',
                'output_path': aux.get('output_path') or t_meta.get('output_path') or '',
                'completed_at': aux.get('at') or t_meta.get('updated_at') or 0.0,
            })
            if cur_rcp and prev_anchor_rcp is None:
                prev_anchor_rcp = cur_rcp

    champion_obj = None
    latest_completion = None
    latest_is_regressed = False
    eval_mainline = []
    falsified_hypotheses = []
    eval_by_tid = {}

    if eval_points:
        baseline_pt = eval_points[0]
        base_val = baseline_pt['value']
        base_name = baseline_pt['name']
        champ_idx = 0
        for idx, pt in enumerate(eval_points[1:], start=1):
            best_so_far = eval_points[champ_idx]['value']
            if (pt['value'] < best_so_far - 1e-9) if lower_better else (pt['value'] > best_so_far + 1e-9):
                champ_idx = idx
        champ_pt = eval_points[champ_idx]
        champ_val = champ_pt['value']

        # Recompute recipe_diff along actual promoted anchors
        anchor_rcp = baseline_pt['recipe']
        running_best_val = None
        running_best_name = ''
        for idx, pt in enumerate(eval_points):
            val = pt['value']
            is_champ = (idx == champ_idx)
            if idx > 0 and anchor_rcp and pt['recipe']:
                diff_vs_anchor = _diff_recipes(pt['recipe'], anchor_rcp, top_k=2)
                if not diff_vs_anchor and pt['recipe'] != anchor_rcp:
                    diff_vs_anchor = [f'{k}={v}' for k, v in pt['recipe'].items() if anchor_rcp.get(k) != v][:2]
                if diff_vs_anchor:
                    pt['recipe_diff'] = diff_vs_anchor

            if idx == 0:
                running_best_val = val
                running_best_name = pt['name']
                m_txt = f'{primary_metric}={val}'
                role = 'champion' if (is_champ and len(eval_points) == 1) else ('champion' if is_champ else 'baseline')
                pt.update(is_champion=is_champ, is_regressed=False, metric_text=m_txt, delta_text='')
                eval_mainline.append({
                    'name': pt['name'],
                    'role': role,
                    'label': ('🏆 ' if role == 'champion' else '⚓ ') + pt['name'],
                    'metric_text': m_txt,
                    'delta_vs_baseline': '基线锚点',
                    'recipe_diff': pt['recipe_diff'],
                    'output_path': pt['output_path'],
                    'status': 'completed',
                })
                if pt['recipe']:
                    anchor_rcp = pt['recipe']
            else:
                d_prev = _format_delta_vs_ref(val, running_best_val, running_best_name, lower_better)
                d_base = _format_delta_vs_ref(val, base_val, base_name, lower_better)
                m_txt = f'{primary_metric}={val}' + (f' ({d_prev})' if d_prev else '')
                improved = (val < running_best_val - 1e-6) if lower_better else (val > running_best_val + 1e-6)
                if improved or is_champ:
                    running_best_val = min(running_best_val, val) if lower_better else max(running_best_val, val)
                    running_best_name = pt['name']
                    if pt['recipe']:
                        anchor_rcp = pt['recipe']
                    pt.update(is_champion=is_champ, is_regressed=False, metric_text=m_txt, delta_text=d_prev)
                    eval_mainline.append({
                        'name': pt['name'],
                        'role': 'champion' if is_champ else 'promoted',
                        'label': ('🏆 ' if is_champ else '') + pt['name'],
                        'metric_text': m_txt,
                        'delta_vs_baseline': d_base,
                        'recipe_diff': pt['recipe_diff'],
                        'output_path': pt['output_path'],
                        'status': 'completed',
                    })
                else:
                    pt.update(is_champion=False, is_regressed=True, metric_text=m_txt, delta_text=d_prev)
                    falsified_hypotheses.append({
                        'name': pt['name'],
                        'hypothesis': pt['hypothesis'] or (' / '.join(pt['recipe_diff']) if pt['recipe_diff'] else '× 掉点归档（指标未超历史最优锚点）'),
                        'metric_text': m_txt,
                        'delta_text': d_prev or '× 掉点归档',
                        'recipe_diff': pt['recipe_diff'],
                    })
            if pt.get('task_id'):
                eval_by_tid[pt['task_id']] = pt

        delta_vs_base = (
            '基线锚点'
            if champ_idx == 0 and len(eval_points) > 1
            else (_format_delta_vs_ref(champ_val, base_val, base_name, lower_better) if champ_idx > 0 else '')
        )
        champion_obj = {
            'name': champ_pt['name'],
            'metric': primary_metric,
            'metric_name': primary_metric,
            'value': champ_val,
            'metric_value': champ_val,
            'delta_vs_baseline': delta_vs_base,
            'baseline_name': base_name,
            'baseline_value': base_val,
            'guardrail_ok': True,
            'guardrail_text': '✓ 达标',
            'output_path': champ_pt['output_path'],
            'recipe_diff': champ_pt['recipe_diff'],
        }
        latest_pt = eval_points[-1]
        latest_is_regressed = bool(
            len(eval_points) >= 2
            and champ_idx != (len(eval_points) - 1)
            and ((latest_pt['value'] > champ_val + 1e-6) if lower_better else (latest_pt['value'] < champ_val - 1e-6))
        )
        latest_completion = {
            'name': latest_pt['name'],
            'metric': primary_metric,
            'metric_name': primary_metric,
            'value': latest_pt['value'],
            'metric_value': latest_pt['value'],
            'output_path': latest_pt['output_path'],
            'completed_at': latest_pt['completed_at'],
            'latest_is_regressed': latest_is_regressed,
        }

    vitals = []
    wave_items = []
    mainline = list(eval_mainline)
    engineering_faults = []
    represented_eval_indices = set()

    for tid, task in tasks_map.items():
        tst = task.get('status', 'planned')
        t_meta = task_meta_by_id[tid]
        node_lbl = t_meta['display_name']
        att = exec_by_id.get(task.get('execution_id')) or {}
        err_txt = str(att.get('error') or att.get('observation_error') or task.get('budget_error') or '').strip()
        if err_txt:
            _, parsed_rc = _reverse_extract_root_cause(_clean_log_lines(err_txt))
            err_txt = parsed_rc or err_txt.splitlines()[-1][:180]
        attempts_cnt = int(task.get('attempts') or att.get('attempt') or 1)
        if tst in ('fault', 'stale'):
            f_state, f_lbl = 'stopped', f"🔴 节点异常 ({t_meta['node_label']})"
        elif tst == 'retrying':
            f_state, f_lbl = 'slow', f'🔄 第 {attempts_cnt} 次自动重试中'
        elif tst in ('executing', 'waiting', 'decision'):
            f_state, f_lbl = 'healthy', '🟢 健康推进'
        elif tst in ('held', 'approval', 'waiting_user'):
            f_state, f_lbl = 'queued', '⏳ 等待放行/确认'
        else:
            f_state, f_lbl = ('healthy' if tst == 'completed' else 'queued'), STATUS_LABELS.get(tst, tst)

        act_prog = att.get('activity_progress') if isinstance(att.get('activity_progress'), dict) else {}
        p_pct = act_prog.get('progress') if type(act_prog.get('progress')) in (int, float) else None
        p_txt = str(act_prog.get('phase') or '')
        if tst in ('executing', 'waiting', 'decision', 'fault', 'stale', 'retrying', 'held', 'approval', 'waiting_user'):
            vitals.append({
                'id': tid,
                'name': node_lbl,
                'five_state': f_state,
                'state_label': f_lbl,
                'stopped_seconds': round(max(0.0, now - (att.get('completed_at') or att.get('started_at') or now))) if tst in ('fault', 'stale') else 0,
                'progress_pct': round(float(p_pct) * (100.0 if float(p_pct) <= 1.0 else 1.0), 1) if p_pct is not None else None,
                'progress_text': p_txt,
                'eta_text': '',
                'root_cause': err_txt,
                'blast_radius': {'blocked_downstream_count': 0, 'downstream_names': [], 'blocked_downstream': []},
                'auto_retry': {'attempt': attempts_cnt, 'max_attempts': 3, 'label': f'第 {attempts_cnt} 次尝试'} if attempts_cnt > 1 else None,
                'log_tail': _clean_log_lines(str(att.get('error') or ''))[-30:] if att.get('error') else [],
                'rerun_hint': '',
            })

        params = (task.get('spec') or {}).get('parameters') or {}
        rcp_diff = [f'{k}={_shorten_recipe_val(v)}' for k, v in list(params.items())[:2] if k not in ('hypothesis', 'rationale', 'note') and isinstance(v, (str, int, float)) and not isinstance(v, bool)]
        _native_task_labels = {
            'held': '待放行确认',
            'executing': '运行中',
            'waiting': '等待信号',
            'waiting_user': '待人工确认',
            'decision': '决策中',
            'planned': '待执行',
            'paused': '已暂停',
            'completed': '已完成',
            'fault': '执行异常',
            'stale': '状态超时',
            'cancelled': '已取消',
        }
        ev_pt = eval_by_tid.get(tid)
        if ev_pt is not None:
            represented_eval_indices.add(ev_pt['index'])
            is_c = bool(ev_pt.get('is_champion'))
            is_r = bool(ev_pt.get('is_regressed'))
            wave_items.append({
                'name': ev_pt['name'],
                'task_id': tid,
                'status': 'regressed' if is_r else tst,
                'five_state': 'healthy',
                'state_label': '× 掉点归档' if is_r else ('🏆 当前擂主' if is_c else '✅ 已完成'),
                'primary_metric': primary_metric,
                'metric_value': ev_pt['value'],
                'metric_delta_text': ev_pt.get('delta_text', ''),
                'metric_text': ev_pt.get('metric_text') or f"{primary_metric}={ev_pt['value']}",
                'row_count': None,
                'recipe_diff': ev_pt.get('recipe_diff') or rcp_diff,
                'output_path': ev_pt.get('output_path', ''),
                'is_champion': is_c,
                'is_regressed': is_r,
                'is_latest_completion': bool(latest_completion and ev_pt['name'] == latest_completion['name']),
                'updated_at': ev_pt.get('completed_at') or t_meta['updated_at'],
            })
        else:
            wave_items.append({
                'name': node_lbl,
                'task_id': tid,
                'status': tst,
                'five_state': f_state,
                'state_label': '✅ 已完成' if tst == 'completed' else f_lbl,
                'metric_text': p_txt or _native_task_labels.get(tst, tst),
                'row_count': None,
                'recipe_diff': rcp_diff,
                'output_path': t_meta['output_path'],
                'is_champion': False,
                'is_regressed': False,
                'updated_at': t_meta['updated_at'],
            })

        if tst == 'completed' and not eval_points:
            role = 'baseline' if not mainline and len(completed_tasks_chrono) > 1 else 'promoted'
            mainline.append({'name': node_lbl, 'role': role, 'label': node_lbl, 'metric_text': p_txt or '已完成', 'recipe_diff': rcp_diff, 'output_path': t_meta['output_path'], 'status': 'completed'})
        elif tst in ('fault', 'stale'):
            engineering_faults.append({'name': node_lbl, 'root_cause': err_txt or '节点执行异常', 'stopped_text': '', 'rerun_hint': ''})
        elif tst in ('executing', 'waiting', 'decision', 'held', 'approval', 'waiting_user', 'retrying'):
            mainline.append({'name': node_lbl, 'role': 'in_flight', 'label': node_lbl, 'metric_text': p_txt or f_lbl, 'recipe_diff': rcp_diff, 'output_path': '', 'status': tst})

    # Include multi-round evaluation points recorded via work_state / observations that lack per-round task rows
    for pt in eval_points:
        if pt['index'] in represented_eval_indices:
            continue
        is_c = bool(pt.get('is_champion'))
        is_r = bool(pt.get('is_regressed'))
        wave_items.append({
            'name': pt['name'],
            'task_id': pt.get('task_id') or '',
            'status': 'regressed' if is_r else 'completed',
            'five_state': 'healthy',
            'state_label': '× 掉点归档' if is_r else ('🏆 当前擂主' if is_c else '✅ 已完成'),
            'primary_metric': primary_metric,
            'metric_value': pt['value'],
            'metric_delta_text': pt.get('delta_text', ''),
            'metric_text': pt.get('metric_text') or f"{primary_metric}={pt['value']}",
            'row_count': None,
            'recipe_diff': pt.get('recipe_diff', []),
            'output_path': pt.get('output_path', ''),
            'is_champion': is_c,
            'is_regressed': is_r,
            'is_latest_completion': bool(latest_completion and pt['name'] == latest_completion['name']),
            'updated_at': pt.get('completed_at') or float(pt['index'] + 1),
        })

    if champion_obj and engineering_faults:
        champion_obj['guardrail_ok'] = False
        champion_obj['guardrail_text'] = '⚠ 存在异常节点'

    wave_items.sort(key=lambda x: (
        0 if x['five_state'] in ('stopped', 'degraded', 'slow') else (1 if x['status'] in ('executing', 'waiting', 'decision', 'held', 'running') else 2),
        -(x.get('updated_at') or 0.0),
    ))

    # Native Run 15m soft gate / held before-hook -> up_next
    up_next = None
    soft_gate = timelines.active_soft_gate(active_run_doc, now=now) if active_run_doc else None
    if soft_gate:
        is_gate_paused = bool(soft_gate.get('paused'))
        up_next = {
            'kind': 'native_gate',
            'title': soft_gate.get('title') or '即将启动下一轮节点',
            'rationale': soft_gate.get('why_pivoted') or ('已暂停拦截自动放行，确认无误后可点击立即放行继续运行' if is_gate_paused else '处于烧卡前 15m 软闸门审阅窗口，无操作将自动放行'),
            'why_pivoted': soft_gate.get('why_pivoted') or '',
            'recipe_diff': soft_gate.get('recipe_diff') or [],
            'launcher_path': '',
            'idle_seconds': 0,
            'gate': {
                'run_id': active_run_doc['id'],
                'hook_firing': soft_gate.get('hook_firing'),
                'ref': soft_gate.get('ref', ''),
                'remaining_seconds': soft_gate.get('remaining_seconds'),
                'paused': is_gate_paused,
                'can_release': True,
                'can_pause': not is_gate_paused,
            },
        }
    elif active_run_doc:
        held_firing = next((f for f in (active_run_doc.get('hook_firings') or []) if f.get('status') == 'held'), None)
        if held_firing:
            rem = max(0, round(float(held_firing['expires_at']) - now)) if held_firing.get('expires_at') else None
            up_next = {
                'kind': 'native_gate',
                'title': f"待放行节点：{held_firing.get('tasks', '')}",
                'rationale': '运行处于前置闸门等待状态',
                'why_pivoted': '',
                'recipe_diff': [],
                'launcher_path': '',
                'idle_seconds': 0,
                'gate': {
                    'run_id': active_run_doc['id'],
                    'hook_firing': held_firing['id'],
                    'remaining_seconds': rem,
                    'can_release': True,
                    'can_pause': True,
                },
            }

    run_pub_st = timelines.public_status(active_run_doc) if active_run_doc else 'completed'
    _run_st_zh = {'running': '运行中', 'paused': '已暂停', 'completed': '已完成', 'terminated': '已终止', 'continued': '已接续'}
    run_st_text = ('已暂停拦截' if (up_next or {}).get('gate', {}).get('paused') else '烧卡前软闸门待确认') if (up_next or {}).get('gate') else _run_st_zh.get(run_pub_st, run_pub_st)
    reg_note = f" · 注：最新轮 {latest_completion['name']} 掉点已归档" if (latest_is_regressed and latest_completion) else ''
    ns_sum = (
        f"🏆 当前最优: {champion_obj['name']} ({primary_metric} {champion_obj['value']}{', ' + champion_obj['delta_vs_baseline'] if champion_obj['delta_vs_baseline'] else ''}){reg_note}"
        if champion_obj
        else ((tl_read.get('progress') or {}).get('text') or f"托管 Loop Run · {run_st_text}")
    )
    obs_series = []
    for v in ((tl_read.get('observations') or {}).get('views') or []):
        for s in ((v.get('view') or {}).get('series') or []):
            obs_series.append({'name': s.get('label') or v.get('name', 'metric'), 'points': s.get('points') or []})
    if not obs_series and metrics_map:
        for mk, mv in metrics_map.items():
            pts = mv.get('points') or []
            if len(pts) >= 2:
                obs_series.append({'name': mk, 'points': [[p[0], p[1]] for p in pts]})

    return {
        'title': tl_doc.get('title') or (active_run_doc.get('title') if active_run_doc else '') or tl_doc['id'],
        'owner': (active_run_doc.get('created_by') if active_run_doc else '') or tl_doc.get('owner') or '',
        'tags': tl_doc.get('tags', []),
        'overall_status': 'failed' if any(v['five_state'] == 'stopped' for v in vitals) else run_pub_st,
        'suggested_parent_workspace': None,
        'north_star': {
            'mode': 'research',
            'summary_text': ns_sum,
            'champion': champion_obj,
            'latest_completion': latest_completion,
            'latest_is_regressed': latest_is_regressed,
            'batch_output': None,
            'guardrail': {'ok': not bool(engineering_faults), 'status': 'degraded' if engineering_faults else 'ok', 'label': '护栏: ✓ 达标' if not engineering_faults else '🔴 存在异常节点'},
            'primary_copy_path': (champion_obj or {}).get('output_path', ''),
            'primary_copy_label': '复制 🏆 最佳达标产物' if (champion_obj or {}).get('output_path') else '',
        },
        'vitals': vitals,
        'up_next': up_next,
        'recent_wave': {'total_count': len(wave_items), 'items': wave_items},
        'spine': {
            'kind': 'research_spine',
            'primary_metric': primary_metric,
            'mainline': mainline,
            'falsified_hypotheses': falsified_hypotheses,
            'engineering_faults': engineering_faults,
            'series': obs_series,
        },
    }


def read_unified_topic(store, ident, *, engine=None):
    """Bidirectional canonical topic resolver accepting timeline-*, companion-*, or run-* IDs."""
    ident = str(ident or '').strip()
    if not ident:
        raise Invalid('请提供课题 ID')

    watch_raw = None
    timeline_id = ''
    tl_probe = None
    with store.connection() as db:
        db.execute('BEGIN')
        if ident.startswith('companion-'):
            watch_raw = work.get(db, KIND, ident)
            timeline_id = watch_raw['timeline_id']
        elif ident.startswith('run-'):
            r_row = db.execute("SELECT json_extract(document,'$.timeline_id') FROM runs WHERE id=?", (ident,)).fetchone()
            if r_row is None:
                raise Invalid('Unknown Run: ' + ident)
            timeline_id = r_row[0]
            try:
                tl_probe = timelines.get(db, timeline_id)
            except Invalid:
                tl_probe = None
        else:
            # Try timeline first, then companion fallback
            try:
                tl_probe = timelines.get(db, ident)
                timeline_id = tl_probe['id']
            except Invalid:
                watch_raw = work.get(db, KIND, ident)
                timeline_id = watch_raw['timeline_id']
        if watch_raw is None:
            probe_cid = tl_probe.get('companion_id') if isinstance(tl_probe, dict) else None
            if isinstance(probe_cid, str) and probe_cid:
                try:
                    cand = work.get(db, KIND, probe_cid)
                    if cand.get('timeline_id') == timeline_id:
                        watch_raw = cand
                except Invalid:
                    pass
            if watch_raw is None:
                w_row = db.execute(
                    "SELECT document FROM work_objects WHERE kind=? AND json_extract(document,'$.timeline_id')=? LIMIT 1",
                    (KIND, timeline_id),
                ).fetchone()
                if w_row is not None:
                    watch_raw = json.loads(w_row[0])

    tl_read = timelines.read(store, timeline_id, after=0, limit=100, newest_first=True)
    tl_doc = dict(tl_read['timeline'])
    # Embed entries, progress, observations, business_state, results on timeline as well as top-level for 1-fetch rendering
    for extra_k in ('progress', 'recent_entries', 'observations', 'entries', 'business_state', 'results', 'cursor', 'has_more', 'dependencies'):
        tl_doc[extra_k] = tl_read.get(extra_k)

    outlets = available_outlets(store)
    comp_pub = _public_watch(watch_raw, compact=False) if watch_raw is not None else None

    active_run_doc = None
    active_run_view = None
    target_run_id = tl_doc.get('active_run_id') or (tl_read['runs'][0]['id'] if tl_read.get('runs') else None)
    if target_run_id:
        try:
            with store.connection() as db:
                active_run_doc = store._load(db, target_run_id, include_history=False, include_arrangements=False)
            if engine is not None and getattr(engine, 'timeline_runtime', None) is not None:
                from loop_anything.interfaces.run_workspace import read_workspace
                active_run_view = read_workspace(store, engine.timeline_runtime, target_run_id, {})
            else:
                active_run_view = {
                    'id': active_run_doc['id'],
                    'title': active_run_doc.get('title', ''),
                    'status': timelines.public_status(active_run_doc),
                    'timeline_id': timeline_id,
                    'created_by': active_run_doc.get('created_by', ''),
                    'settings': active_run_doc.get('settings', {}),
                }
        except Exception:
            active_run_doc = None

    if comp_pub is not None:
        topic_kind = 'companion'
        source_badge = '外部目录 · 只读'
        read_only = True
        owner = comp_pub.get('owner') or tl_doc.get('owner') or ''
        sub = comp_pub['subscription']
        snap = comp_pub.get('snapshot') or {}
        vitals = snap.get('vitals') or []
        canonical_view = {
            'title': comp_pub['title'],
            'owner': owner,
            'path': comp_pub['path'],
            'tags': comp_pub.get('tags', []),
            'overall_status': comp_pub['overall_status'],
            'suggested_parent_workspace': snap.get('suggested_parent_workspace'),
            'north_star': snap.get('north_star'),
            'vitals': vitals,
            'l1_vitals': {'collapsed': len(vitals) == 0, 'units': vitals, 'active_incidents': comp_pub.get('active_incidents', [])},
            'active_incidents': comp_pub.get('active_incidents', []),
            'up_next': snap.get('up_next'),
            'recent_wave': snap.get('recent_wave') or {'total_count': 0, 'items': []},
            'recent_tasks': ((snap.get('recent_wave') or {}).get('items') or [])[:5],
            'all_tasks': (snap.get('recent_wave') or {}).get('items') or [],
            'total_task_count': (snap.get('recent_wave') or {}).get('total_count') or 0,
            'spine': snap.get('spine'),
        }
    else:
        topic_kind = 'native_run' if active_run_doc is not None else 'timeline'
        source_badge = '托管 Loop Run' if active_run_doc is not None else '独立课题'
        read_only = False
        owner = (active_run_doc.get('created_by') if active_run_doc else '') or tl_doc.get('owner') or ''
        raw_tl_sub = tl_doc.get('subscription')
        if not raw_tl_sub and active_run_doc:
            n_rt = (active_run_doc.get('settings') or {}).get('notification_route', '')
            if active_run_doc.get('notification_conversation_id'):
                n_rt = f"conversation:{active_run_doc['notification_conversation_id']}"
            elif n_rt in ('default', 'user'):
                n_rt = ''
            raw_tl_sub = {'route': n_rt, 'preset': 'core', 'morning_digest': True}
        sub = _normalize_subscription_config(store, {'subscription': raw_tl_sub} if raw_tl_sub else {}, owner=owner)
        with store.connection() as db:
            canonical_view = _build_native_run_canonical_view(db, store, tl_read, active_run_doc)
        v_list = canonical_view['vitals']
        canonical_view['l1_vitals'] = {'collapsed': len(v_list) == 0, 'units': v_list, 'active_incidents': []}
        canonical_view['recent_tasks'] = canonical_view['recent_wave']['items'][:5]
        canonical_view['all_tasks'] = canonical_view['recent_wave']['items']
        canonical_view['total_task_count'] = canonical_view['recent_wave']['total_count']

    # Discover same-owner + same-primary-tag series peers for cross-round evolution pill
    tags = tl_doc.get('tags') or (comp_pub.get('tags') if comp_pub else []) or []
    p_tag = _primary_topic_tag(tags, owner=owner)
    series_peers = []
    topic_group = None
    if p_tag:
        with store.connection() as db:
            peer_rows = db.execute(
                "SELECT id, document FROM work_timelines WHERE EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(document,'$.tags'),'[]')) WHERE value=?) ORDER BY json_extract(document,'$.created_at') ASC",
                (p_tag,),
            ).fetchall()
            peer_docs = [(prow['id'], json.loads(prow['document'])) for prow in peer_rows]
            comp_by_tl = {}
            if watch_raw is not None and watch_raw.get('timeline_id'):
                comp_snap = watch_raw.get('snapshot') or {}
                comp_champ = comp_snap.get('champion') if isinstance(comp_snap.get('champion'), dict) else {}
                comp_by_tl[watch_raw['timeline_id']] = {
                    'id': watch_raw['id'],
                    'owner': watch_raw.get('owner'),
                    'title': watch_raw.get('title'),
                    'overall_status': comp_snap.get('overall_status'),
                    'champ_metric': comp_champ.get('metric'),
                    'champ_value': comp_champ.get('value'),
                }
            other_tl_ids = [ptid for ptid, _ in peer_docs if ptid not in comp_by_tl and not (ptid == timeline_id and watch_raw is None)]
            if other_tl_ids:
                known_cids = [
                    pdoc['companion_id'] for ptid, pdoc in peer_docs
                    if ptid in other_tl_ids and isinstance(pdoc.get('companion_id'), str) and pdoc['companion_id']
                ]
                select_cols = (
                    "SELECT id, json_extract(document,'$.timeline_id') AS tl_id, "
                    "json_extract(document,'$.owner') AS owner, json_extract(document,'$.title') AS title, "
                    "json_extract(document,'$.snapshot.overall_status') AS overall_status, "
                    "json_extract(document,'$.snapshot.champion.metric') AS champ_metric, "
                    "json_extract(document,'$.snapshot.champion.value') AS champ_value "
                    "FROM work_objects WHERE kind=?"
                )
                matched_tl_ids = set()
                if known_cids:
                    ph = ','.join('?' for _ in known_cids)
                    for wrow in db.execute(f'{select_cols} AND id IN ({ph})', (KIND, *known_cids)):
                        tl_key = wrow['tl_id']
                        if tl_key:
                            comp_by_tl[tl_key] = dict(wrow)
                            matched_tl_ids.add(tl_key)
                remaining_tl_ids = [ptid for ptid in other_tl_ids if ptid not in matched_tl_ids]
                if remaining_tl_ids:
                    ph = ','.join('?' for _ in remaining_tl_ids)
                    for wrow in db.execute(f"{select_cols} AND json_extract(document,'$.timeline_id') IN ({ph})", (KIND, *remaining_tl_ids)):
                        tl_key = wrow['tl_id']
                        if tl_key and tl_key not in comp_by_tl:
                            comp_by_tl[tl_key] = dict(wrow)
            for ptid, pdoc in peer_docs:
                pw = comp_by_tl.get(ptid)
                p_owner = (pw.get('owner') if pw else None) or pdoc.get('owner') or ''
                if owner and p_owner and p_owner != owner:
                    continue
                series_peers.append({
                    'timeline_id': ptid,
                    'companion_id': pw['id'] if pw else pdoc.get('companion_id'),
                    'title': (pw.get('title') if pw else None) or pdoc.get('title') or ptid,
                    'status': pw.get('overall_status') if pw else ('running' if pdoc.get('active_run_id') else 'completed'),
                    'primary_metric': pw.get('champ_metric') if pw else None,
                    'primary_value': pw.get('champ_value') if pw else None,
                    'is_current': ptid == timeline_id,
                    'tag': p_tag,
                    'owner': p_owner,
                })
        if len(series_peers) >= 2:
            cur_idx = next((i + 1 for i, sp in enumerate(series_peers) if sp['is_current']), len(series_peers))
            topic_group = {
                'group_key': f"{owner or '_'}::{p_tag}",
                'owner': owner,
                'tag': p_tag,
                'index': cur_idx,
                'total': len(series_peers),
            }

    raw_origin = (
        str((watch_raw or {}).get('origin_route') or '').strip()
        or str(tl_doc.get('origin_route') or '').strip()
    )
    if not raw_origin and active_run_doc and active_run_doc.get('notification_conversation_id'):
        raw_origin = f"conversation:{active_run_doc['notification_conversation_id']}"
    if not raw_origin and tl_read.get('runs'):
        with store.connection() as db:
            conv_row = db.execute(
                """SELECT json_extract(document,'$.notification_conversation_id')
                   FROM runs WHERE json_extract(document,'$.timeline_id')=?
                     AND json_extract(document,'$.notification_conversation_id') IS NOT NULL
                   ORDER BY json_extract(document,'$.created_at') ASC, rowid ASC LIMIT 1""",
                (timeline_id,),
            ).fetchone()
            if conv_row and conv_row[0]:
                raw_origin = f'conversation:{conv_row[0]}'
    canon_conv, _ = notifications._canonical_conversation_route(raw_origin)
    origin_route = canon_conv or raw_origin
    origin_outlet_label = _format_origin_outlet_label(store, origin_route) if origin_route else ''
    if comp_pub is not None:
        comp_pub['origin_route'] = origin_route
        comp_pub['origin_outlet_label'] = origin_outlet_label

    return {
        'topic_kind': topic_kind,
        'topic_id': timeline_id,
        'timeline_id': timeline_id,
        'companion_id': comp_pub['id'] if comp_pub else tl_doc.get('companion_id'),
        'active_run_id': target_run_id,
        'source_badge': source_badge,
        'read_only': read_only,
        'origin_route': origin_route,
        'origin_outlet_label': origin_outlet_label,
        'timeline': tl_doc,
        'companion': comp_pub,
        'active_run': active_run_view,
        'runs': tl_read.get('runs', []),
        'goals': tl_read.get('goals', []),
        'outlets': outlets,
        'subscription': sub,
        'series_peers': series_peers,
        'sibling_topics': series_peers,
        'topic_group': topic_group,
        'canonical_view': canonical_view,
    }


def subscribe_unified_topic(store, ident, body, *, engine=None, base_url=''):
    """Unified subscription updater for companion-*, timeline-*, or run-* IDs."""
    body = body if isinstance(body, dict) else {}
    ident = str(ident or '').strip()
    watch_raw = None
    timeline_id = ''
    with store.connection() as db:
        if ident.startswith('companion-'):
            watch_raw = work.get(db, KIND, ident)
            timeline_id = watch_raw['timeline_id']
        elif ident.startswith('run-'):
            r_row = db.execute("SELECT json_extract(document,'$.timeline_id') FROM runs WHERE id=?", (ident,)).fetchone()
            if r_row is None:
                raise Invalid('Unknown Run: ' + ident)
            timeline_id = r_row[0]
        else:
            try:
                timeline_id = timelines.get(db, ident)['id']
            except Invalid:
                watch_raw = work.get(db, KIND, ident)
                timeline_id = watch_raw['timeline_id']
        if watch_raw is None:
            watch_raw = next((w for w in work.rows(db, KIND) if w.get('timeline_id') == timeline_id), None)

    if watch_raw is not None:
        res = update_subscription(store, watch_raw['id'], body, engine=engine, base_url=base_url)
        topic = read_unified_topic(store, timeline_id, engine=engine)
        return {
            'subscription': res['subscription'],
            'companion': res['companion'],
            'topic': topic,
            'snapshot_notice': res.get('snapshot_notice'),
        }

    # Native Run / Timeline subscription
    with work.transaction(store) as db:
        tl = timelines.get(db, timeline_id)
        active_run_id = tl.get('active_run_id')
        run_owner = ''
        if active_run_id:
            try:
                r_doc = store._load(db, active_run_id, include_history=False, include_arrangements=False)
                run_owner = r_doc.get('created_by', '')
            except Exception:
                r_doc = None
        else:
            r_doc = None
        owner = str(body.get('owner') or body.get('created_by') or tl.get('owner') or run_owner or '').strip()
        chat_ctx = body.get('chat_context') if isinstance(body.get('chat_context'), dict) else None
        if not tl.get('origin_route') and r_doc is not None and r_doc.get('notification_conversation_id'):
            tl['origin_route'] = f"conversation:{r_doc['notification_conversation_id']}"
            timelines.save(db, tl)
        sub = _normalize_subscription_config(store, body, owner=owner, chat_context=chat_ctx, existing_sub=tl.get('subscription'), _db=db)
        timelines.set_subscription(db, timeline_id, sub, owner=owner)
        if active_run_id and r_doc is not None:
            with store.edit(active_run_id, _db=db) as editable_run:
                route_val = sub.get('route') or 'workspace'
                if route_val.startswith('conversation:'):
                    editable_run['notification_conversation_id'] = route_val.split(':', 1)[1]
                    editable_run['settings']['notification_route'] = 'user'
                else:
                    editable_run.pop('notification_conversation_id', None)
                    editable_run['settings']['notification_route'] = route_val

    snap_notice = _push_native_run_open_p0_snapshot_if_needed(store, timeline_id, sub, engine=engine, base_url=base_url)
    topic = read_unified_topic(store, timeline_id, engine=engine)
    return {
        'subscription': sub,
        'companion': None,
        'topic': topic,
        'snapshot_notice': snap_notice,
    }

