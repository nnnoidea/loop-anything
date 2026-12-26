"""Core three-layer topic observability, P0 incident state machine, and anti-storm alerting.

Shared by both native Loop Runs and external companion directory watches so alerting,
Feishu lockscreen cards, and owner chat bindings live in the platform core rather than
inside external directory heuristics.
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
from loop_anything.runtime.store import uid

KIND = 'companion'
PRIMARY_METRIC_KEYS = (
    'f1', 'macro_f1', 'micro_f1', 'eval_f1', 'val_f1',
    'auc', 'roc_auc', 'pr_auc', 'accuracy', 'acc', 'eval_accuracy',
    'recall', 'precision', 'score', 'exact_match',
    'eval_loss', 'val_loss', 'loss',
)
_RECIPE_WHITELIST = (
    ('lr', ('learning_rate', 'lr', 'base_lr', 'peak_lr')),
    ('data', ('train_file', 'dataset', 'data_path', 'dataset_name', 'data', 'train_data')),
    ('sampling', ('sampling', 'sample_strategy', 'sampler', 'selection_strategy', 'selection')),
    ('model', ('model_name_or_path', 'base_model', 'model_path', 'checkpoint', 'ckpt', 'model')),
    ('batch_size', ('per_device_train_batch_size', 'global_batch_size', 'train_batch_size', 'batch_size', 'bsz')),
    ('steps', ('max_steps', 'num_train_epochs', 'epochs')),
    ('temp', ('temperature', 'kd_temperature', 'temp')),
    ('beta', ('kl_coef', 'beta', 'alpha', 'gamma', 'weight_decay')),
)
STATUS_LABELS = {
    'completed': '已完成',
    'running': '运行中',
    'stalled': '疑似停滞',
    'degraded': '静默退化',
    'incomplete': '启动异常',
    'waiting_primary': '待起全量',
    'prepared': '待启动',
    'configured': '已配置',
    'failed': '执行失败',
    'regressed': '指标回退',
    'pending': '待开始',
}
FIVE_STATE_LABELS = {
    'queued': '⏳ 排队/拉起中',
    'healthy': '🟢 健康推进',
    'degraded': '🟠 静默退化',
    'slow': '🟡 短时卡顿',
    'stopped': '🔴 已停摆',
}
DEFAULT_DEBOUNCE_SECONDS = 90.0
DEFAULT_HYSTERESIS_SECONDS = 900.0
DEFAULT_PREPARED_IDLE_SECONDS = 7200.0
DORMANT_AFTER_SECONDS = 48 * 3600.0
STALL_COOLDOWN_SECONDS = 6 * 3600.0
MAX_NOTICES_PER_HOUR = 3

# Lazy cross-module bridges (avoiding circular top-level imports)
def _classify_five_state(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_classify_five_state')(*a, **kw)

def _clean_log_lines(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_clean_log_lines')(*a, **kw)

def _diff_recipes(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_diff_recipes')(*a, **kw)

def _dir_file_stats(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_dir_file_stats')(*a, **kw)

def _dir_has_trainer_state(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_dir_has_trainer_state')(*a, **kw)

def _extract_log_tail_progress_and_nan(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_extract_log_tail_progress_and_nan')(*a, **kw)

def _extract_whitelist_recipe(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_extract_whitelist_recipe')(*a, **kw)

def _fmt_duration(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_fmt_duration')(*a, **kw)

def _fmt_ts(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_fmt_ts')(*a, **kw)

def _infer_rerun_hint(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_infer_rerun_hint')(*a, **kw)

def _parse_trainer_series(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_parse_trainer_series')(*a, **kw)

def _public_watch(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_public_watch')(*a, **kw)

def _quick_dir_sig(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_quick_dir_sig')(*a, **kw)

def _reverse_extract_root_cause(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_reverse_extract_root_cause')(*a, **kw)

def _scan_log_errors(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_scan_log_errors')(*a, **kw)

def _scrub_sensitive_text(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_scrub_sensitive_text')(*a, **kw)

def _short_ts(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_short_ts')(*a, **kw)

def _sniff_parent_workspace(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, '_sniff_parent_workspace')(*a, **kw)

def update_subscription(*a, **kw):
    from loop_anything.runtime import companion_watch as _cw
    return getattr(_cw, 'update_subscription')(*a, **kw)

def read_unified_topic(*a, **kw):
    from loop_anything.runtime import topic_view as _tv
    return getattr(_tv, 'read_unified_topic')(*a, **kw)

def subscribe_unified_topic(*a, **kw):
    from loop_anything.runtime import topic_view as _tv
    return getattr(_tv, 'subscribe_unified_topic')(*a, **kw)


def _pick_primary_research_metric(rounds):
    eval_keys = [k for k in PRIMARY_METRIC_KEYS if k != 'loss']
    for pk in eval_keys:
        if any(type((r.get('metrics') or {}).get(pk)) in (int, float) for r in rounds):
            return pk
    if any(type((r.get('metrics') or {}).get('loss')) in (int, float) for r in rounds):
        return 'loss'
    skip = {'total_experiments', 'completed_experiments', 'prepared_experiments', 'attention_experiments', 'materialized_tables', 'latest_recipe_rows'}
    for r in rounds:
        for k, v in (r.get('metrics') or {}).items():
            if k not in skip and not k.startswith(('latest_', 'best_')) and type(v) in (int, float):
                return k
    return None


def _is_lower_better(metric_name):
    if not metric_name:
        return False
    low = metric_name.lower()
    return any(tok in low for tok in ('loss', 'err', 'wer', 'cer', 'perplexity', 'ppl', 'mae', 'rmse', 'mse', 'latency'))


def _format_delta_vs_ref(val, ref_val, ref_name, lower_better):
    if type(val) not in (int, float) or type(ref_val) not in (int, float):
        return ''
    diff = (ref_val - val) if lower_better else (val - ref_val)
    if abs(ref_val) > 1e-9:
        pct = (diff / abs(ref_val)) * 100.0
        return f'{pct:+.1f}% vs {ref_name}' if ref_name else f'{pct:+.1f}%'
    return f'{diff:+.4g} vs {ref_name}' if ref_name else f'{diff:+.4g}'


def _build_trainer_progress_obj(tmeta, now, started_at=None, live_prog=None, cur_bytes=0, prev_bytes=0, prev_at=0.0):
    if isinstance(tmeta, dict) and tmeta.get('max_steps', 0) > 0:
        gs = int(tmeta.get('global_step') or 0)
        ms = int(tmeta['max_steps'])
        pct = round(min(100.0, (gs / ms) * 100.0), 1)
        sps = tmeta.get('steps_per_second')
        rem = max(0, ms - gs)
        eta_sec = None
        tp_txt = f'{gs}/{ms} 步'
        if type(sps) in (int, float) and sps > 0:
            eta_sec = round(rem / sps)
            tp_txt += f' · {round(sps * 60, 1)} step/m'
        elif started_at and gs > 0 and now > started_at + 5:
            rate = gs / (now - started_at)
            if rate > 0:
                eta_sec = round(rem / rate)
                tp_txt += f' · {round(rate * 60, 1)} step/m'
        if tmeta.get('latest_loss') is not None:
            tp_txt += f" · loss={tmeta['latest_loss']}"
        return {
            'step': gs,
            'max_steps': ms,
            'pct': pct,
            'loss': tmeta.get('latest_loss'),
            'eta_seconds': eta_sec,
            'eta_text': _fmt_duration(eta_sec) if eta_sec else '',
            'throughput_text': tp_txt,
            'source': 'trainer_state',
        }
    if isinstance(live_prog, dict):
        return live_prog
    if cur_bytes > 0:
        mb = cur_bytes / (1024.0 * 1024.0)
        tp_txt = f'已写 {mb:.1f} MB'
        if prev_bytes and cur_bytes > prev_bytes and prev_at and now > prev_at + 1:
            d_mb_min = ((cur_bytes - prev_bytes) / (1024.0 * 1024.0)) / ((now - prev_at) / 60.0)
            if d_mb_min >= 0.05:
                tp_txt += f' · {d_mb_min:.1f} MB/min'
        return {
            'step': None,
            'max_steps': None,
            'pct': None,
            'loss': None,
            'eta_seconds': None,
            'eta_text': '',
            'throughput_text': tp_txt,
            'source': 'file_growth',
        }
    return None


def _attach_three_layer_observability(snap, root, now, stall_seconds, *, min_valid_rate=0.80, prev_snap=None):
    """Attach canonical North Star, L1 Vitals, L2 Up Next + Recent Wave, L3 Spine, and Parent Sniffing."""
    root_resolved = root.resolve(strict=False)
    mode = snap.get('mode', 'training_dir')
    snap['min_valid_rate'] = round(float(min_valid_rate), 4)

    # 1. Bounded Parent Workspace Sniffing (only for single-leaf or <=1 round directories)
    rounds = snap.get('rounds') or []
    if mode in ('training_dir', 'research_workspace') and (snap.get('is_single_leaf') or len(rounds) <= 1) and not (root / 'scope_authority.json').is_file() and not (root / 'results.tsv').is_file():
        snap['suggested_parent_workspace'] = _sniff_parent_workspace(root)
    else:
        snap['suggested_parent_workspace'] = None

    # 2. Batch Shards Mode -> Batch North Star + Vitals + Wave + Throughput Funnel Spine
    if mode == 'batch_shards':
        shards = snap.get('shards') or []
        prim = snap.get('primary_stage') or 'full'
        stages = snap.get('stages') or [prim]
        stage_sum = snap.get('stage_summary') or {}
        prim_sum = stage_sum.get(prim) or {'completed': 0, 'rows': 0}
        done_cnt = int(prim_sum.get('completed') or 0)
        total_cnt = len(shards)
        proc_rows = int(prim_sum.get('rows') or 0)
        avg_rows = (proc_rows / done_cnt) if done_cnt > 0 and proc_rows > 0 else 0
        est_total_rows = round(avg_rows * total_cnt) if (done_cnt < total_cnt and avg_rows > 0) else (proc_rows or None)

        fmt_dist = snap.get('format_distribution') or {}
        fmt_total = sum(int(v) for v in fmt_dist.values() if type(v) in (int, float))
        valid_rate = snap.get('valid_rate')
        is_degraded = bool(
            (valid_rate is not None and max(fmt_total, proc_rows) >= 1000 and valid_rate < min_valid_rate)
            or any(a.get('kind') == 'zero_rows' for a in (snap.get('anomalies') or []))
        )
        fb_rate = round(1.0 - valid_rate, 4) if valid_rate is not None else None
        healthy_paths = [
            s['output_path'] for s in shards
            if s.get('status') == 'completed'
            and s.get('output_path')
            and s.get('row_count') != 0
            and (s.get('valid_rate') is None or s['valid_rate'] >= min_valid_rate)
        ]
        if is_degraded and valid_rate is not None and valid_rate < min_valid_rate:
            gr_label = f"🟠 质量护栏: valid {round(valid_rate * 100, 1)}% (fallback {round((1.0 - valid_rate) * 100, 1)}%)"
        elif valid_rate is not None:
            gr_label = f"护栏: ✓ valid {round(valid_rate * 100, 1)}%"
        elif is_degraded:
            gr_label = '🟠 质量护栏: 存在 0 条空产出分片'
        else:
            gr_label = '护栏: ✓ 达标'

        batch_out = {
            'processed_rows': proc_rows,
            'total_rows': est_total_rows,
            'done_shards': done_cnt,
            'completed_shards': done_cnt,
            'total_shards': total_cnt,
            'valid_rate': valid_rate,
            'fallback_rate': fb_rate,
            'min_valid_rate': min_valid_rate,
            'degraded': is_degraded,
            'guardrail_ok': not is_degraded,
            'copy_paths': healthy_paths[:50],
        }
        ns_summary = f"📦 有效产出: {proc_rows:,} 条 ({done_cnt}/{total_cnt} 分片) · {gr_label}"
        snap['north_star'] = {
            'mode': 'batch',
            'summary_text': ns_summary,
            'champion': None,
            'latest_completion': snap.get('latest_completion'),
            'latest_is_regressed': False,
            'batch_output': batch_out,
            'batch_progress': batch_out,
            'guardrail': {'ok': not is_degraded, 'status': 'degraded' if is_degraded else 'ok', 'label': gr_label},
            'primary_copy_path': '\n'.join(healthy_paths[:20]) if healthy_paths else str(root),
            'primary_copy_label': '复制可用分片路径',
        }
        snap['champion'] = None
        snap['latest_is_regressed'] = False

        # Vitals & Wave items for batch shards
        log_hits = _scan_log_errors(root)
        hit_by_shard = {h['unit']: h for h in log_hits if h.get('unit')}
        vitals = []
        if valid_rate is not None and max(fmt_total, proc_rows) >= 1000 and valid_rate < min_valid_rate:
            vitals.append({
                'id': 'quality-guardrail',
                'name': f'{prim} 数据质量护栏',
                'five_state': 'degraded',
                'state_label': f"🟠 静默退化 (valid {round(valid_rate * 100, 1)}%)",
                'stopped_seconds': 0,
                'progress_pct': round((done_cnt / total_cnt) * 100, 1) if total_cnt else 0.0,
                'progress_text': f"{done_cnt}/{total_cnt} 分片 · {proc_rows:,} 条",
                'eta_text': '',
                'root_cause': f"格式回退占比 {round((1.0 - valid_rate) * 100, 1)}%，跌破 {round(min_valid_rate * 100)}% 质量红线",
                'bottom_error_class': 'QualityDegraded',
                'merged_log_files': [],
                'log_tail': [],
                'rerun_hint': '',
                'blast_radius': {'blocked_downstream_count': 0, 'downstream_names': [], 'blocked_downstream': []},
                'auto_retry': None,
            })

        wave_items = []
        for sh in shards:
            sh_stages = sh.get('stages') or {}
            active_fam = prim
            for cand_f in reversed(stages):
                st_c = sh_stages.get(cand_f)
                if st_c and st_c.get('status') != 'pending':
                    active_fam = cand_f
                    break
            st_obj = sh_stages.get(active_fam) or {}
            idle_s = st_obj.get('idle_seconds') or (round(max(0.0, now - (sh.get('updated_at') or now))) if sh.get('updated_at') else 0)
            sh_hit = hit_by_shard.get(sh['name'])
            rc_str = (sh_hit.get('root_cause') if sh_hit else '') or (sh.get('status_detail') if sh['status'] in ('failed', 'incomplete') else '')
            is_q = bool(sh['status'] == 'running' and (st_obj.get('elapsed_seconds') or 0) < 180 and not st_obj.get('row_count'))
            f_state, f_label, stop_sec = _classify_five_state(
                status=sh['status'],
                idle_seconds=idle_s,
                stall_seconds=stall_seconds,
                stage_name=st_obj.get('name') or active_fam,
                unit_name=sh['name'],
                row_count=sh.get('row_count'),
                valid_rate=sh.get('valid_rate'),
                sample_total=sh.get('row_count') or 0,
                min_valid_rate=min_valid_rate,
                root_cause=rc_str if sh['status'] in ('failed', 'incomplete') else '',
                is_queued=is_q,
            )
            att_cnt = max((s.get('attempts', 1) for s in sh_stages.values() if isinstance(s, dict)), default=1)
            auto_retry = {'attempt': att_cnt, 'max_attempts': att_cnt, 'label': f'第 {att_cnt} 次尝试'} if att_cnt > 1 else None
            m_txt = f"{sh['row_count']:,} 条" if type(sh.get('row_count')) is int else (sh.get('status_label') or '')
            if sh.get('valid_rate') is not None:
                m_txt += f" (valid {round(sh['valid_rate'] * 100, 1)}%)"
            wave_items.append({
                'name': sh['name'],
                'status': sh['status'],
                'five_state': 'healthy' if (sh['status'] == 'completed' and f_state != 'degraded') else f_state,
                'state_label': '✅ 已完成' if (sh['status'] == 'completed' and f_state != 'degraded') else f_label,
                'stopped_seconds': stop_sec,
                'attempts': att_cnt,
                'metric_text': m_txt,
                'row_count': sh.get('row_count'),
                'valid_rate': sh.get('valid_rate'),
                'recipe_diff': [],
                'output_path': sh.get('output_path', ''),
                'root_cause': rc_str,
                'log_tail': sh_hit.get('log_tail', []) if sh_hit else [],
                'rerun_hint': sh_hit.get('rerun_hint', '') if sh_hit else '',
                'updated_at': sh.get('completed_at') or sh.get('updated_at') or 0.0,
                'is_champion': False,
                'is_latest_completion': bool(sh.get('is_latest_completion')),
                'is_regressed': False,
                'is_engineering_fault': sh['status'] in ('failed', 'incomplete', 'stalled') or f_state in ('stopped', 'degraded'),
            })
            if sh['status'] in ('running', 'stalled', 'failed', 'incomplete') or f_state == 'degraded':
                if len(vitals) < 12:
                    sh_dir = root / sh['name'] / (st_obj.get('name') or active_fam)
                    lp, _ = _extract_log_tail_progress_and_nan(sh_dir, root_resolved=root_resolved) if sh_dir.is_dir() else (None, '')
                    el_txt = _fmt_duration(st_obj.get('elapsed_seconds'))
                    p_txt = (lp.get('throughput_text') if lp else '') or (f'已运行 {el_txt}' if el_txt else '')
                    vitals.append({
                        'id': f"shard:{sh['name']}",
                        'unit_name': sh['name'],
                        'name': f"{sh['name']} ({st_obj.get('name') or active_fam})",
                        'five_state': f_state,
                        'state_label': f_label,
                        'stopped_seconds': stop_sec,
                        'progress': lp,
                        'progress_pct': lp.get('pct') if lp else None,
                        'progress_text': p_txt,
                        'eta_text': lp.get('eta_text', '') if lp else '',
                        'root_cause': rc_str,
                        'bottom_error_class': sh_hit.get('bottom_error_class', '') if sh_hit else '',
                        'merged_log_files': sh_hit.get('merged_files', []) if sh_hit else [],
                        'log_tail': sh_hit.get('log_tail', []) if sh_hit else [],
                        'rerun_hint': sh_hit.get('rerun_hint', '') if sh_hit else '',
                        'blast_radius': {'blocked_downstream_count': 0, 'downstream_names': [], 'blocked_downstream': []},
                        'auto_retry': auto_retry,
                    })

        wave_items.sort(key=lambda x: (
            0 if x['five_state'] in ('stopped', 'degraded', 'slow') else (1 if x['status'] == 'running' else 2),
            -(x.get('updated_at') or 0.0),
            x['name'],
        ))
        waiting_p = [sh for sh in shards if sh['status'] == 'waiting_primary']
        up_next = None
        if waiting_p and not any(sh['status'] == 'running' for sh in shards):
            w0 = waiting_p[0]
            w_idle = round(max(0.0, now - (w0.get('updated_at') or now))) if w0.get('updated_at') else 0
            up_next = {
                'kind': 'prepared_idle',
                'title': f"{len(waiting_p)} 个分片已完成冒烟，待启动全量 {prim}",
                'rationale': f"包含 {', '.join(s['name'] for s in waiting_p[:3])}",
                'why_pivoted': '',
                'recipe_diff': [],
                'launcher_path': str(root),
                'script_path': str(root),
                'launcher_script': '',
                'table_count': 0,
                'row_count': None,
                'idle_seconds': w_idle,
                'idle_text': _fmt_duration(w_idle),
                'gate': None,
            }

        funnel_stages = []
        for fam in stages:
            sc = stage_sum.get(fam) or {}
            fc_done = int(sc.get('completed') or 0)
            funnel_stages.append({
                'stage': fam,
                'label': fam,
                'completed': fc_done,
                'running': int(sc.get('running') or 0),
                'stalled': int(sc.get('stalled') or 0),
                'failed': int(sc.get('incomplete') or 0) + int(sc.get('failed') or 0),
                'total': total_cnt,
                'rows': int(sc.get('rows') or 0),
                'pct': round((fc_done / total_cnt) * 100, 1) if total_cnt else 0.0,
            })

        snap['vitals'] = vitals
        snap['up_next'] = up_next
        snap['recent_wave'] = {'total_count': len(wave_items), 'items': wave_items}
        snap['recent_tasks'] = wave_items[:5]
        snap['spine'] = {
            'kind': 'throughput_funnel',
            'stages': funnel_stages,
            'series': snap.get('series') or [],
        }
        return snap

    # 3. Research / Iterative / Topic / Single-Leaf Mode
    prev_recipe_cache = (prev_snap or {}).get('_recipe_cache') if isinstance(prev_snap, dict) else {}
    next_recipe_cache = {}
    recipes_by_name = {}
    for r in rounds:
        u_dir = root if r.get('is_self_leaf') else (root / r['name'])
        sig = _quick_dir_sig(u_dir) if u_dir.is_dir() else ('__row__', r['name'])
        cached_rcp = prev_recipe_cache.get(r['name']) if isinstance(prev_recipe_cache, dict) else None
        if cached_rcp and cached_rcp.get('sig') == sig:
            rcp = dict(cached_rcp.get('recipe') or {})
        else:
            rcp = _extract_whitelist_recipe(u_dir if u_dir.is_dir() else None, root_resolved=root_resolved, extra_doc=r.get('_raw_row'))
        next_recipe_cache[r['name']] = {'sig': sig, 'recipe': rcp}
        recipes_by_name[r['name']] = rcp
    snap['_recipe_cache'] = next_recipe_cache

    primary_metric = _pick_primary_research_metric(rounds)
    bm_meta = snap.get('best_metric') if isinstance(snap.get('best_metric'), dict) else {}
    if isinstance(bm_meta.get('higher_is_better'), bool):
        lower_better = not bm_meta['higher_is_better']
    else:
        lower_better = _is_lower_better(primary_metric)

    # Chronological / round order for lineage & champion progression
    def _chrono_key(idx_r):
        idx, r = idx_r
        rn = r.get('round_num')
        return (0 if rn is not None else 1, rn if rn is not None else idx, r.get('completed_at') or r.get('updated_at') or 0.0, idx)

    chrono_rounds = [r for _, r in sorted(enumerate(rounds), key=_chrono_key)]
    by_name = {r['name']: r for r in rounds}

    # Build downstream dependency map for blast_radius
    downstream_map = {}
    for r in rounds:
        pid = r.get('parent_id')
        if pid and pid in by_name and pid != r['name']:
            downstream_map.setdefault(pid, []).append(r['name'])
    for lk in (snap.get('causal_links') or []):
        src, dst = lk.get('from'), lk.get('to')
        if src and dst and src != dst:
            lst = downstream_map.setdefault(src, [])
            if dst not in lst:
                lst.append(dst)

    def _blocked_downstream(u_name):
        direct = downstream_map.get(u_name) or []
        blocked = [
            dn for dn in direct
            if by_name.get(dn, {}).get('status') in ('prepared', 'waiting_primary', 'configured', 'pending')
        ]
        # Also if in topic_workspace and upstream batch_infer/materialize has issue while any post_train is prepared
        if not blocked and mode == 'topic_workspace':
            u_role = by_name.get(u_name, {}).get('stage_role')
            if u_role in ('base_train', 'batch_infer', 'data_materialize'):
                for cand_r in rounds:
                    if cand_r['name'] != u_name and cand_r.get('status') == 'prepared' and cand_r.get('stage_role') == 'post_train':
                        if cand_r['name'] not in blocked:
                            blocked.append(cand_r['name'])
        return blocked

    # Evaluate guardrail & metrics per round
    baseline_round = None
    for r in chrono_rounds:
        if r.get('status') == 'completed' and primary_metric and type((r.get('metrics') or {}).get(primary_metric)) in (int, float):
            if r.get('round_num') == 0 or any(k in r['name'].lower() for k in ('baseline', 'base', 'init', 'random')):
                baseline_round = r
                break
    if baseline_round is None and primary_metric:
        for r in chrono_rounds:
            if r.get('status') == 'completed' and type((r.get('metrics') or {}).get(primary_metric)) in (int, float):
                baseline_round = r
                break

    champion_round = None
    champion_val = None
    guardrail_ok_by_name = {}
    degraded_by_name = {}
    for r in chrono_rounds:
        r_deg = bool(
            r.get('loss_anomaly')
            or r.get('row_count') == 0
            or (r.get('valid_rate') is not None and max(int(r.get('sample_count') or 0), int(r.get('row_count') or 0)) >= 1000 and r['valid_rate'] < min_valid_rate)
        )
        degraded_by_name[r['name']] = r_deg
        r_disc = str(r.get('decision') or '').strip().lower() in ('discard', 'discarded', 'reject', 'rejected')
        g_ok = (r.get('status') == 'completed' and not r_deg and not r_disc)
        guardrail_ok_by_name[r['name']] = g_ok
        if g_ok and primary_metric:
            val = (r.get('metrics') or {}).get(primary_metric)
            if type(val) in (int, float):
                if champion_val is None or ((val < champion_val) if lower_better else (val > champion_val)):
                    champion_val = val
                    champion_round = r

    # Compute recipe_diff against parent (or baseline / prior round)
    baseline_recipe = recipes_by_name.get(baseline_round['name']) if baseline_round else (recipes_by_name.get(chrono_rounds[0]['name']) if chrono_rounds else {})
    prev_anchor_recipe = baseline_recipe
    for idx, r in enumerate(chrono_rounds):
        cur_rcp = recipes_by_name.get(r['name']) or {}
        if baseline_round and r['name'] == baseline_round['name'] and not r.get('parent_id'):
            r['recipe_diff'] = []
        elif idx == 0 and not r.get('parent_id'):
            r['recipe_diff'] = [f'{k}={cur_rcp[k]}' for k, _ in _RECIPE_WHITELIST if k in cur_rcp][:2] if len(chrono_rounds) == 1 else []
        else:
            ref_rcp = recipes_by_name.get(r.get('parent_id') or '') or prev_anchor_recipe
            r['recipe_diff'] = _diff_recipes(cur_rcp, ref_rcp, top_k=2)
        if guardrail_ok_by_name.get(r['name']) and cur_rcp:
            prev_anchor_recipe = cur_rcp

    completed_chrono = [r for r in chrono_rounds if r.get('status') == 'completed']
    latest_done_round = max(completed_chrono, key=lambda r: (r.get('completed_at') or r.get('updated_at') or 0.0)) if completed_chrono else None
    latest_is_regressed = False
    if champion_round and latest_done_round and latest_done_round['name'] != champion_round['name'] and primary_metric:
        l_val = (latest_done_round.get('metrics') or {}).get(primary_metric)
        l_disc = str(latest_done_round.get('decision') or '').strip().lower() in ('discard', 'discarded', 'reject', 'rejected')
        if l_disc:
            latest_is_regressed = True
        elif type(l_val) in (int, float) and champion_val is not None:
            latest_is_regressed = (l_val > champion_val + 1e-6) if lower_better else (l_val < champion_val - 1e-6)

    any_topic_degraded = any(degraded_by_name.values()) or any(
        a.get('kind') in ('loss_degraded', 'zero_rows') or (a.get('kind') == 'format_fallback' and a.get('degraded'))
        for a in (snap.get('anomalies') or [])
    )
    gr_obj = {
        'ok': not any_topic_degraded,
        'status': 'degraded' if any_topic_degraded else 'ok',
        'label': '🟠 护栏: 存在退化告警' if any_topic_degraded else '护栏: ✓ 达标',
    }

    champion_obj = None
    if champion_round and primary_metric and champion_val is not None:
        base_val = (baseline_round.get('metrics') or {}).get(primary_metric) if baseline_round else None
        base_name = baseline_round['name'] if baseline_round else ''
        delta_txt = '基线锚点' if (baseline_round and champion_round['name'] == base_name) else _format_delta_vs_ref(champion_val, base_val, base_name, lower_better)
        c_out = champion_round.get('output_path') or (str(root) if champion_round.get('is_self_leaf') else str(root / champion_round['name']))
        champion_obj = {
            'name': champion_round['name'],
            'metric': primary_metric,
            'metric_name': primary_metric,
            'value': champion_val,
            'metric_value': champion_val,
            'delta_vs_baseline': delta_txt,
            'baseline_name': base_name,
            'baseline_value': base_val,
            'guardrail_ok': True,
            'guardrail_text': '✓ 达标',
            'output_path': c_out,
            'completed_at': champion_round.get('completed_at') or champion_round.get('updated_at'),
            'recipe_diff': champion_round.get('recipe_diff', []),
        }

    latest_ns_obj = None
    if latest_done_round:
        l_val = (latest_done_round.get('metrics') or {}).get(primary_metric) if primary_metric else None
        l_out = latest_done_round.get('output_path') or (str(root) if latest_done_round.get('is_self_leaf') else str(root / latest_done_round['name']))
        latest_ns_obj = {
            'name': latest_done_round['name'],
            'metric': primary_metric,
            'metric_name': primary_metric,
            'value': l_val,
            'metric_value': l_val,
            'row_count': latest_done_round.get('row_count'),
            'output_path': l_out,
            'completed_at': latest_done_round.get('completed_at') or latest_done_round.get('updated_at'),
            'latest_is_regressed': latest_is_regressed,
        }

    if champion_obj:
        delta_bit = f", {champion_obj['delta_vs_baseline']}" if champion_obj['delta_vs_baseline'] else ''
        reg_bit = f" · 注：最新轮 {latest_ns_obj['name']} 掉点已归档" if (latest_is_regressed and latest_ns_obj) else ''
        ns_summary = f"🏆 当前最优: {champion_obj['name']} ({primary_metric} {champion_val}{delta_bit}) · {gr_obj['label']}{reg_bit}"
        copy_path = champion_obj['output_path']
        copy_lbl = '复制 🏆 最佳达标产物'
    else:
        ns_summary = snap.get('headline') or '实验观测中'
        copy_path = (latest_ns_obj.get('output_path') if latest_ns_obj else '') or str(root)
        copy_lbl = '复制产物路径'

    snap['north_star'] = {
        'mode': 'research',
        'summary_text': ns_summary,
        'champion': champion_obj,
        'latest_completion': latest_ns_obj,
        'latest_is_regressed': latest_is_regressed,
        'batch_output': None,
        'batch_progress': None,
        'guardrail': gr_obj,
        'primary_copy_path': copy_path,
        'primary_copy_label': copy_lbl,
    }
    snap['champion'] = champion_obj
    snap['latest_is_regressed'] = latest_is_regressed

    # Build Vitals (L1), Wave (L2), Up Next (L2), and Spine (L3)
    vitals = []
    wave_items = []
    mainline = []
    falsified_hypotheses = []
    engineering_faults = []
    running_best_val = None

    for r in chrono_rounds:
        st = r.get('status', 'pending')
        u_dir = root if r.get('is_self_leaf') else (root / r['name'])
        idle_s = round(max(0.0, now - (r.get('updated_at') or now))) if r.get('updated_at') else 0
        rc_str = r.get('root_cause') or r.get('error_hint') or ''
        # For nested batch parent in topic_workspace, surface nested batch fault summary
        bs = r.get('batch_summary')
        if not rc_str and bs and (bs.get('incomplete') or bs.get('stalled')):
            rc_str = r.get('status_detail') or ''
        f_state, f_label, stop_sec = _classify_five_state(
            status=st,
            idle_seconds=idle_s,
            stall_seconds=stall_seconds,
            stage_name=r.get('stage_role') or '',
            unit_name=r['name'],
            row_count=r.get('row_count'),
            valid_rate=r.get('valid_rate'),
            sample_total=r.get('sample_count') or r.get('row_count') or 0,
            min_valid_rate=min_valid_rate,
            loss_anomaly=r.get('loss_anomaly') or '',
            loss_anomaly_detail=r.get('loss_anomaly_detail') or '',
            root_cause=rc_str if st in ('failed', 'incomplete') else '',
            is_queued=bool(st == 'pending' and snap.get('is_single_leaf') and idle_s < 300),
        )
        r['five_state'] = 'healthy' if (st == 'completed' and f_state != 'degraded') else f_state
        r['state_label'] = '✅ 已完成' if (st == 'completed' and f_state != 'degraded') else (
            '⏳ 待上卡启动' if st == 'prepared' else f_label
        )
        r['stopped_seconds'] = stop_sec

        val = (r.get('metrics') or {}).get(primary_metric) if primary_metric else None
        parent_r = by_name.get(r.get('parent_id') or '') or baseline_round
        p_val = (parent_r.get('metrics') or {}).get(primary_metric) if (parent_r and primary_metric and parent_r['name'] != r['name']) else None
        d_txt = _format_delta_vs_ref(val, p_val, parent_r['name'] if parent_r else '', lower_better) if p_val is not None else ''
        if primary_metric and type(val) in (int, float):
            m_txt = f'{primary_metric}={val}' + (f' ({d_txt})' if d_txt else '')
        elif type(r.get('row_count')) is int:
            m_txt = f"{r['row_count']:,} 条"
        else:
            m_txt = r.get('status_detail') or STATUS_LABELS.get(st, st)

        is_champ = bool(champion_obj and r['name'] == champion_obj['name'])
        is_eng_fault = st in ('failed', 'incomplete', 'stalled', 'waiting_primary') or f_state in ('stopped', 'degraded')
        is_disc = str(r.get('decision') or '').strip().lower() in ('discard', 'discarded', 'reject', 'rejected')
        is_reg = False
        if st == 'completed' and not is_eng_fault:
            if is_disc:
                is_reg = True
            elif primary_metric and type(val) in (int, float):
                if running_best_val is None:
                    running_best_val = val
                    role = 'champion' if is_champ else 'baseline'
                    mainline.append({
                        'name': r['name'],
                        'role': role,
                        'label': ('🏆 ' if is_champ else '⚓ ') + r['name'],
                        'metric_text': m_txt,
                        'delta_vs_baseline': champion_obj['delta_vs_baseline'] if is_champ else '基线锚点',
                        'recipe_diff': r.get('recipe_diff', []),
                        'output_path': r.get('output_path', ''),
                        'status': 'completed',
                    })
                else:
                    improved = (val < running_best_val - 1e-6) if lower_better else (val > running_best_val + 1e-6)
                    if improved or is_champ:
                        running_best_val = min(running_best_val, val) if lower_better else max(running_best_val, val)
                        mainline.append({
                            'name': r['name'],
                            'role': 'champion' if is_champ else 'promoted',
                            'label': ('🏆 ' if is_champ else '') + r['name'],
                            'metric_text': m_txt,
                            'delta_vs_baseline': _format_delta_vs_ref(val, (baseline_round.get('metrics') or {}).get(primary_metric) if baseline_round else None, baseline_round['name'] if baseline_round else '', lower_better),
                            'recipe_diff': r.get('recipe_diff', []),
                            'output_path': r.get('output_path', ''),
                            'status': 'completed',
                        })
                    else:
                        is_reg = True
                        falsified_hypotheses.append({
                            'name': r['name'],
                            'hypothesis': r.get('hypothesis') or (' / '.join(r.get('recipe_diff') or []) or '对照消融未超前序锚点'),
                            'metric_text': m_txt,
                            'delta_text': d_txt,
                            'recipe_diff': r.get('recipe_diff', []),
                        })
            else:
                # Pipeline stage without comparative scalar metric -> part of mainline progression
                mainline.append({
                    'name': r['name'],
                    'role': 'promoted',
                    'label': r['name'],
                    'metric_text': m_txt,
                    'delta_vs_baseline': '',
                    'recipe_diff': r.get('recipe_diff', []),
                    'output_path': r.get('output_path', ''),
                    'status': 'completed',
                })
        elif is_eng_fault:
            engineering_faults.append({
                'name': r['name'],
                'root_cause': rc_str or f_label,
                'stopped_text': _fmt_duration(stop_sec),
                'stopped_seconds': stop_sec,
                'rerun_hint': r.get('rerun_hint') or (_infer_rerun_hint(u_dir, root_resolved=root_resolved) if u_dir.is_dir() else ''),
            })
        elif st in ('running', 'in_progress', 'executing', 'training', 'prepared'):
            mainline.append({
                'name': r['name'],
                'role': 'in_flight',
                'label': r['name'],
                'metric_text': m_txt,
                'delta_vs_baseline': '',
                'recipe_diff': r.get('recipe_diff', []),
                'output_path': r.get('output_path', ''),
                'status': st,
            })

        if is_disc and st == 'completed' and not is_eng_fault and not any(fh['name'] == r['name'] for fh in falsified_hypotheses):
            falsified_hypotheses.append({
                'name': r['name'],
                'hypothesis': r.get('hypothesis') or '已标记放弃该假设分支',
                'metric_text': m_txt,
                'delta_text': d_txt,
                'recipe_diff': r.get('recipe_diff', []),
            })

        wave_items.append({
            'name': r['name'],
            'status': 'regressed' if is_reg else st,
            'five_state': r['five_state'],
            'state_label': '× 假设已证伪' if is_reg else ('🏆 当前擂主' if is_champ else r['state_label']),
            'stopped_seconds': stop_sec,
            'attempts': 1,
            'primary_metric': primary_metric,
            'metric_value': val,
            'metric_delta_text': d_txt,
            'metric_text': m_txt,
            'row_count': r.get('row_count'),
            'valid_rate': r.get('valid_rate'),
            'recipe_diff': r.get('recipe_diff', []),
            'output_path': r.get('output_path') or (str(u_dir) if st == 'completed' else ''),
            'root_cause': rc_str,
            'log_tail': r.get('log_tail', []),
            'rerun_hint': r.get('rerun_hint', ''),
            'updated_at': r.get('completed_at') or r.get('updated_at') or 0.0,
            'is_champion': is_champ,
            'is_latest_completion': bool(r.get('is_latest_completion')),
            'is_regressed': is_reg,
            'is_engineering_fault': is_eng_fault,
        })

        # Populate L1 Vitals ONLY for active or unresolved abnormal GPU units
        if st in ('running', 'in_progress', 'executing', 'training', 'failed', 'incomplete', 'stalled', 'waiting_primary') or f_state in ('degraded', 'stopped', 'slow', 'queued'):
            if st in ('configured', 'prepared', 'completed') and f_state not in ('degraded', 'stopped'):
                continue
            tmeta = r.get('trainer_meta')
            if tmeta is None and u_dir.is_dir() and (_dir_has_trainer_state(u_dir) or (u_dir / 'logging.jsonl').is_file()):
                _, tmeta = _parse_trainer_series(u_dir)
            lp = r.get('live_progress')
            if lp is None and u_dir.is_dir() and st in ('running', 'stalled'):
                lp, _ = _extract_log_tail_progress_and_nan(u_dir, root_resolved=root_resolved)
            d_stats = _dir_file_stats(u_dir) if u_dir.is_dir() else {'live_output_bytes': 0, 'earliest_mtime': None}
            prog_obj = _build_trainer_progress_obj(
                tmeta, now, started_at=d_stats.get('earliest_mtime'), live_prog=lp,
                cur_bytes=d_stats.get('live_output_bytes') or 0,
            )
            if prog_obj is None and bs:
                pct_bs = round((bs['completed'] / bs['total']) * 100.0, 1) if bs.get('total') else 0.0
                prog_obj = {
                    'step': bs['completed'],
                    'max_steps': bs['total'],
                    'pct': pct_bs,
                    'loss': None,
                    'eta_seconds': None,
                    'eta_text': '',
                    'throughput_text': f"{bs['completed']}/{bs['total']} 分片 · {bs.get('rows', 0):,} 条",
                    'source': 'shards',
                }
            blocked_ds = _blocked_downstream(r['name'])
            rerun_cmd = r.get('rerun_hint') or (_infer_rerun_hint(u_dir, root_resolved=root_resolved, bottom_error_class=r.get('bottom_error_class', '')) if u_dir.is_dir() else '')
            vitals.append({
                'id': f"unit:{r['name']}",
                'name': r['name'],
                'five_state': f_state,
                'state_label': f_label,
                'stopped_seconds': stop_sec,
                'stopped_text': _fmt_duration(stop_sec),
                'progress': prog_obj,
                'progress_pct': prog_obj.get('pct') if prog_obj else None,
                'progress_text': prog_obj.get('throughput_text', '') if prog_obj else '',
                'eta_text': prog_obj.get('eta_text', '') if prog_obj else '',
                'root_cause': rc_str,
                'bottom_error_class': r.get('bottom_error_class', ''),
                'merged_log_files': r.get('merged_log_files', []),
                'log_tail': r.get('log_tail', []),
                'rerun_hint': rerun_cmd,
                'blast_radius': {
                    'blocked_downstream_count': len(blocked_ds),
                    'downstream_names': blocked_ds,
                    'blocked_downstream': blocked_ds,
                },
                'auto_retry': None,
            })

    wave_items.sort(key=lambda x: (
        0 if x['five_state'] in ('stopped', 'degraded', 'slow') else (1 if x['status'] in ('running', 'prepared') else 2),
        -(x.get('updated_at') or 0.0),
        x['name'],
    ))

    # Up Next (L2)
    prep_rounds = sorted(
        [r for r in rounds if r.get('status') == 'prepared'],
        key=lambda r: (r.get('updated_at') or 0.0, r['name']),
        reverse=True,
    )
    up_next = None
    if prep_rounds:
        p0 = prep_rounds[0]
        p_dir = root if p0.get('is_self_leaf') else (root / p0['name'])
        l_scr = p0.get('launcher_script') or ''
        l_path = str(p_dir / l_scr) if l_scr else str(p_dir)
        p_idle = round(max(0.0, now - (p0.get('updated_at') or now))) if p0.get('updated_at') else 0
        spec_bits = []
        if p0.get('table_count'):
            spec_bits.append(f"{p0['table_count']} 张表")
        if type(p0.get('row_count')) is int:
            spec_bits.append(f"{p0['row_count']:,} 行")
        if l_scr:
            spec_bits.append(l_scr)
        rationale = ' · '.join(spec_bits) or (p0.get('hypothesis') or '配置与启动脚本已就绪，尚未上卡启动')
        up_next = {
            'kind': 'prepared_idle',
            'title': p0['name'],
            'rationale': rationale,
            'why_pivoted': rationale,
            'recipe_diff': p0.get('recipe_diff', []),
            'launcher_path': l_path,
            'script_path': l_path,
            'launcher_script': l_scr,
            'table_count': p0.get('table_count') or 0,
            'row_count': p0.get('row_count'),
            'idle_seconds': p_idle,
            'idle_text': _fmt_duration(p_idle),
            'gate': None,
        }

    snap['vitals'] = vitals
    snap['up_next'] = up_next
    snap['recent_wave'] = {'total_count': len(wave_items), 'items': wave_items}
    snap['recent_tasks'] = wave_items[:5]
    snap['spine'] = {
        'kind': 'research_spine',
        'primary_metric': primary_metric,
        'mainline': mainline,
        'falsified_hypotheses': falsified_hypotheses,
        'engineering_faults': engineering_faults,
        'series': snap.get('series') or [],
    }
    return snap


def _short_companion_ref(companion_id):
    raw = str(companion_id or '').removeprefix('companion-')
    return f'c-{raw[:6]}'


def available_outlets(store):
    return notifications.available_outlets(store)


def _remember_chat_session(store, chat_context, owner='', _db=None):
    if not isinstance(chat_context, dict) or not chat_context:
        return None
    from loop_anything.runtime import communication_conversations
    return communication_conversations.remember_owner_session(store, chat_context, owner=owner, _db=_db)


def _normalize_subscription_config(store, body=None, *, owner='', chat_context=None, existing_sub=None, _db=None):
    """Normalize subscription inputs into the canonical {route, preset, morning_digest, subscribed, label, is_group} contract."""
    body = body if isinstance(body, dict) else {}
    raw_sub = body.get('subscription') if isinstance(body.get('subscription'), dict) else None

    # Guard against empty destination fake-binding!
    for candidate in (body, raw_sub):
        if isinstance(candidate, dict):
            if 'cc_connect' in candidate and candidate.get('cc_connect') is not None:
                dest = str(candidate.get('destination') or '').strip()
                if not dest:
                    raise Invalid('请指定有效的飞书会话 destination，或在飞书对机器人发送「绑定」自动记住私聊出口（严禁提交空 destination）')
            if 'destination' in candidate and candidate.get('route') == 'cc_connect' and not str(candidate.get('destination') or '').strip():
                raise Invalid('严禁提交空 destination 假订阅')

    explicit = None
    if raw_sub is not None:
        explicit = dict(raw_sub)
    elif any(k in body for k in ('route', 'preset', 'morning_digest')):
        explicit = {k: body[k] for k in ('route', 'preset', 'morning_digest') if k in body}
        if existing_sub and 'route' not in explicit:
            explicit['route'] = existing_sub.get('route', '')
        if existing_sub and 'preset' not in explicit:
            explicit['preset'] = existing_sub.get('preset', 'core')
        if existing_sub and 'morning_digest' not in explicit:
            explicit['morning_digest'] = existing_sub.get('morning_digest', True)
    elif existing_sub is not None and not chat_context:
        explicit = dict(existing_sub)

    sub = notifications.normalize_topic_subscription(store, explicit, owner=owner, chat_context=chat_context, _db=_db)

    # Ensure canonical boolean & label fields are always populated
    route_val = str(sub.get('route') or '').strip()
    is_sub = bool(route_val and route_val != 'workspace')
    sub['subscribed'] = is_sub
    if not sub.get('label'):
        p_lbl = '仅止损与里程碑' if sub.get('preset') == 'stop_loss' else '核心看护'
        sub['label'] = f"{p_lbl} · {route_val}" if is_sub else '未开启飞书告警'
    return sub


def _resolve_topic_deep_link(store, timeline_id, *, focus='', engine=None, base_url=''):
    from urllib.parse import quote
    url = work.topic_deep_link(store, timeline_id, focus=focus, engine=engine, request_base=base_url, shareable_only=True)
    if url:
        return url
    return f"#work/timelines/{quote(str(timeline_id or ''), safe='')}" + (f'?focus={quote(focus, safe="")}' if focus else '')


def _human_projection_summary(snap, active_incidents=None):
    """Clean 1-line human-readable status summary for Timeline projection (eliminates flattened dict KV noise)."""
    ns = (snap or {}).get('north_star') or {}
    ns_txt = str(ns.get('summary_text') or '').strip()
    open_incs = [inc for inc in (active_incidents or {}).values() if inc.get('status') == 'open']
    if open_incs:
        top = open_incs[0]
        inc_txt = top.get('root_cause') or top.get('summary') or ''
        if ns_txt and inc_txt and inc_txt not in ns_txt:
            return f'{ns_txt} · {inc_txt}'[:280]
        return (inc_txt or ns_txt or snap.get('headline') or '发现待处理异常')[:280]
    return (ns_txt or (snap or {}).get('headline') or '外部实验目录观察中')[:280]


def _top_anomaly_summary(snap, active_incidents=None):
    open_incs = [inc for inc in (active_incidents or {}).values() if inc.get('status') == 'open']
    if open_incs:
        top = sorted(open_incs, key=lambda x: (0 if x.get('kind') in ('crash', 'valid_rate', 'loss_degraded') else 1, -(x.get('blast_radius') or 0)))[0]
        return {
            'id': top['id'],
            'kind': top['kind'],
            'severity': 'P0',
            'root_cause': top.get('root_cause') or top.get('summary', ''),
            'message': top.get('summary') or top.get('root_cause', ''),
            'stopped_seconds': top.get('stopped_seconds', 0),
            'valid_rate': top.get('valid_rate'),
            'blast_radius': top.get('blast_radius', 0),
        }
    anoms = [a for a in ((snap or {}).get('anomalies') or []) if a.get('kind') != 'prepared_unstarted']
    if anoms:
        a0 = anoms[0]
        return {
            'kind': a0.get('kind', 'anomaly'),
            'severity': 'P0' if a0.get('kind') in ('log_error', 'stage_failed', 'incomplete_init', 'loss_degraded') or a0.get('degraded') else 'P1',
            'root_cause': a0.get('root_cause') or a0.get('message', ''),
            'message': a0.get('message', ''),
            'stopped_seconds': 0,
            'valid_rate': a0.get('valid_rate'),
            'blast_radius': 0,
        }
    return None


def _sync_timeline_projection(db, watch, snap, timeline_notes=None):
    tl_id = watch['timeline_id']
    now = time.time()
    human_summary = _human_projection_summary(snap, watch.get('active_incidents'))
    top_anom = _top_anomaly_summary(snap, watch.get('active_incidents'))

    # 1. Link companion_id, owner, subscription, and human summary onto Timeline document
    try:
        timelines.link_companion(db, tl_id, watch['id'], owner=watch.get('owner', ''), subscription=watch.get('subscription'))
        tl_doc = timelines.get(db, tl_id)
        changed_tl = False
        for k, v in (
            ('companion_id', watch['id']),
            ('owner', watch.get('owner', '')),
            ('subscription', watch.get('subscription')),
            ('top_anomaly', (top_anom.get('root_cause') or top_anom.get('message')) if top_anom else None),
            ('north_star_summary', human_summary),
        ):
            if tl_doc.get(k) != v:
                tl_doc[k] = v
                changed_tl = True
        if watch.get('title') and tl_doc.get('title') != watch['title']:
            tl_doc['title'] = watch['title']
            changed_tl = True
        if changed_tl:
            timelines.save(db, tl_doc)
    except Invalid:
        pass

    # 2. Write clean human-readable string (never flattened machine dict!) into work_state
    existing = db.execute(
        'SELECT revision, document FROM work_state WHERE timeline_id=? AND type=? AND id=? ORDER BY revision DESC LIMIT 1',
        (tl_id, 'companion_status', 'overview'),
    ).fetchone()
    should_write_state = True
    next_rev = 1
    if existing:
        prev_doc = json.loads(existing['document'])
        next_rev = existing['revision'] + 1
        if prev_doc.get('value') == human_summary:
            should_write_state = False
    if should_write_state:
        srow = {
            'type': 'companion_status', 'id': 'overview', 'revision': next_rev,
            'value': human_summary, 'refs': [{'companion_id': watch['id'], 'path': watch['path']}],
            'run_id': None, 'task_id': None, 'execution_id': None, 'at': now,
        }
        db.execute(
            'INSERT INTO work_state VALUES (?,?,?,?,?)',
            (tl_id, 'companion_status', 'overview', next_rev, json.dumps(srow, ensure_ascii=False)),
        )

    # 3. Sync numeric observation_views for trend charts & cross-Timeline compare
    series_to_plot = list(snap.get('series') or [])
    if not series_to_plot and snap['mode'] == 'batch_shards':
        done_pts = []
        for idx, sh in enumerate(snap.get('shards') or [], start=1):
            pst = (sh.get('stages') or {}).get(snap.get('primary_stage', ''))
            if pst and pst.get('status') == 'completed' and type(pst.get('row_count')) is int:
                done_pts.append({'x': idx, 'y': pst['row_count'], 'label': sh['name']})
        if len(done_pts) >= 2:
            series_to_plot = [{'name': 'shard_rows', 'points': done_pts}]
    if not series_to_plot and snap.get('metrics'):
        single_lbl = snap['rounds'][0]['name'] if len(snap.get('rounds') or []) == 1 and snap['rounds'][0].get('name') else ''
        for mk, mv in (snap.get('metrics') or {}).items():
            if mk in PRIMARY_METRIC_KEYS and type(mv) in (int, float) and math.isfinite(mv):
                pt_obj = {'x': 1, 'y': mv, **({'label': single_lbl} if single_lbl else {})}
                series_to_plot.append({'name': mk, 'points': [pt_obj]})

    if series_to_plot:
        normalized_series = []
        for s in series_to_plot:
            if not isinstance(s, dict):
                continue
            lbl = str(s.get('label') or s.get('name') or 'metric').strip() or 'metric'
            pts = []
            pt_labels = []
            has_any_label = False
            for p in (s.get('points') or []):
                plbl = ''
                if isinstance(p, dict):
                    px, py = p.get('x'), p.get('y')
                    if isinstance(p.get('label'), str) and p['label'].strip():
                        plbl = p['label'].strip()
                elif isinstance(p, (list, tuple)) and len(p) >= 2:
                    px, py = p[0], p[1]
                    if len(p) >= 3 and isinstance(p[2], str) and p[2].strip():
                        plbl = p[2].strip()
                else:
                    continue
                if type(px) in (int, float) and type(py) in (int, float) and math.isfinite(px) and math.isfinite(py):
                    pts.append([round(float(px), 3), round(float(py), 6)])
                    pt_labels.append(plbl)
                    if plbl:
                        has_any_label = True
            if pts:
                line_doc = {'label': lbl, 'points': pts}
                if has_any_label:
                    line_doc['point_labels'] = pt_labels
                normalized_series.append(line_doc)
        if normalized_series:
            from loop_anything.runtime import observations as obs_runtime
            view_payload = {
                'summary': human_summary,
                'series': normalized_series,
            }
            obs_runtime.validate_view(view_payload)
            obs_doc = {'at': now, 'view': view_payload}
            db.execute(
                'INSERT OR REPLACE INTO observation_views VALUES (?,?,?,?,?)',
                (watch['id'], '伴随指标趋势', tl_id, 1, json.dumps(obs_doc, ensure_ascii=False)),
            )

    for ev in (timeline_notes or []):
        timelines.append(
            db, tl_id, ev['key'], ev['message'], 'progress',
            [{'companion_id': watch['id'], 'kind': ev['kind']}], actor='platform',
        )


def _completed_item_names(snap):
    if not isinstance(snap, dict):
        return set()
    if snap.get('mode') == 'batch_shards':
        prim = snap.get('primary_stage', '')
        out = set()
        for sh in snap.get('shards') or []:
            if sh.get('status') == 'completed' or ((sh.get('stages') or {}).get(prim) or {}).get('status') == 'completed':
                out.add(sh['name'])
        return out
    out = {r['name'] for r in (snap.get('rounds') or []) if r.get('status') == 'completed'}
    for nsh in snap.get('nested_shards') or []:
        if nsh.get('status') == 'completed':
            out.add(nsh.get('qualified_name') or nsh['name'])
    return out


def _extract_raw_p0_candidates(snap, min_valid_rate=0.80):
    """Extract clustered P0 incident candidates from the current snapshot."""
    cands = {}
    vitals = snap.get('vitals') or []
    blast_by_unit = {
        u['name']: (u.get('blast_radius') or {}).get('downstream_names') or []
        for u in vitals if isinstance(u, dict) and u.get('name')
    }
    max_blast_names = []
    for ds_list in blast_by_unit.values():
        for dn in ds_list:
            if dn not in max_blast_names:
                max_blast_names.append(dn)

    # 1. Quality Guardrail Degradation (<min_valid_rate / <60% / <30% buckets)
    ns = snap.get('north_star') or {}
    bo = ns.get('batch_output') or {}
    vr = snap.get('valid_rate') if snap.get('valid_rate') is not None else bo.get('valid_rate')
    sample_cnt = max(
        int(bo.get('processed_rows') or 0),
        sum(int(v) for v in (snap.get('format_distribution') or {}).values() if type(v) in (int, float)),
    )
    for anom in (snap.get('anomalies') or []):
        if anom.get('kind') == 'format_fallback' and anom.get('degraded'):
            if vr is None:
                vr = anom.get('valid_rate')
            sample_cnt = max(sample_cnt, int(anom.get('sample_count') or 0))
    if vr is not None and sample_cnt >= 1000 and vr < min_valid_rate:
        bucket = 3 if vr < 0.30 else (2 if vr < 0.60 else 1)
        fb_pct = round((1.0 - vr) * 100.0, 1)
        vr_pct = round(vr * 100.0, 1)
        cands['incident:degraded:valid_rate'] = {
            'id': 'incident:degraded:valid_rate',
            'kind': 'valid_rate',
            'severity': 'P0',
            'unit': snap.get('primary_stage') or 'output',
            'bottom_error_class': 'QualityDegraded',
            'root_cause': f'valid {vr_pct}% ({fb_pct}% 格式回退)，跌穿 {round(min_valid_rate * 100)}% 质量红线',
            'summary': f'数据质量退化 valid {vr_pct}%（回退 {fb_pct}%，样本 {sample_cnt:,} 条）',
            'stopped_seconds': 0,
            'valid_rate': vr,
            'bucket': bucket,
            'affected_shards': [],
            'total_shards': int(bo.get('total_shards') or 0),
            'blast_radius': len(max_blast_names),
            'blocked_downstream': max_blast_names,
        }

    # 2. Loss NaN/Inf/Spike & Zero-Row Silent Degradation
    for anom in (snap.get('anomalies') or []):
        ak = anom.get('kind')
        if ak == 'loss_degraded':
            sh_list = anom.get('shards') or ['main']
            inc_id = f"incident:degraded:loss:{sh_list[0]}"
            ds = blast_by_unit.get(sh_list[0]) or max_blast_names
            cands[inc_id] = {
                'id': inc_id,
                'kind': 'loss_degraded',
                'severity': 'P0',
                'unit': sh_list[0],
                'bottom_error_class': 'LossDegraded',
                'root_cause': anom.get('message', '训练 Loss NaN/暴涨'),
                'summary': anom.get('message', '训练 Loss NaN/暴涨'),
                'stopped_seconds': 0,
                'valid_rate': None,
                'bucket': 1,
                'affected_shards': sh_list,
                'total_shards': len(snap.get('rounds') or []) or 1,
                'blast_radius': len(ds),
                'blocked_downstream': ds,
            }
        elif ak == 'zero_rows':
            inc_id = 'incident:degraded:zero_rows'
            prev_z = cands.get(inc_id)
            sh_name = anom.get('shard') or 'main'
            aff = sorted(set((prev_z.get('affected_shards') if prev_z else []) + [sh_name]))
            cands[inc_id] = {
                'id': inc_id,
                'kind': 'zero_rows',
                'severity': 'P0',
                'unit': sh_name,
                'bottom_error_class': 'ZeroRowsOutput',
                'root_cause': f"{len(aff)} 个已完成单元产出行数为 0 ({', '.join(aff[:3])})",
                'summary': f"{len(aff)} 个已完成单元产出行数为 0",
                'stopped_seconds': 0,
                'valid_rate': None,
                'bucket': 1,
                'affected_shards': aff,
                'total_shards': len(snap.get('shards') or []) or 1,
                'blast_radius': len(max_blast_names),
                'blocked_downstream': max_blast_names,
            }

    # 3. Crash / Stack-Bottom Exception / Startup Incomplete (clustered by bottom_error_class)
    log_error_units = {
        a.get('unit') or ((a.get('shards') or [''])[0])
        for a in (snap.get('anomalies') or [])
        if a.get('kind') == 'log_error'
    } - {''}
    for anom in (snap.get('anomalies') or []):
        ak = anom.get('kind')
        if ak == 'log_error':
            err_cls = anom.get('bottom_error_class') or anom.get('match') or 'RuntimeError'
            inc_id = f'incident:crash:{err_cls}'
            unit_name = anom.get('unit') or ((anom.get('shards') or [''])[0]) or Path(snap.get('root_path', 'task')).name
            stop_sec = next((u.get('stopped_seconds', 0) for u in vitals if (u.get('unit_name') or u.get('name')) == unit_name), 0)
            ds = blast_by_unit.get(unit_name) or max_blast_names
            rc = anom.get('root_cause') or anom.get('message', '')
            if inc_id in cands:
                ex = cands[inc_id]
                if unit_name and unit_name not in ex['affected_shards']:
                    ex['affected_shards'].append(unit_name)
                ex['stopped_seconds'] = max(ex['stopped_seconds'], stop_sec)
            else:
                cands[inc_id] = {
                    'id': inc_id,
                    'kind': 'crash',
                    'severity': 'P0',
                    'unit': unit_name,
                    'bottom_error_class': err_cls,
                    'root_cause': rc,
                    'summary': f"{unit_name}: {rc}" if unit_name else rc,
                    'stopped_seconds': stop_sec,
                    'valid_rate': None,
                    'bucket': 1,
                    'affected_shards': [unit_name] if unit_name else [],
                    'total_shards': len(snap.get('rounds') or snap.get('shards') or []) or 1,
                    'blast_radius': len(ds),
                    'blocked_downstream': ds,
                }
        elif ak in ('stage_failed', 'incomplete_init'):
            err_cls = 'IncompleteInit' if ak == 'incomplete_init' else 'StageFailed'
            inc_id = f'incident:crash:{err_cls}'
            raw_aff = list(anom.get('shards') or [])
            aff = [s for s in raw_aff if s not in log_error_units] if ak == 'stage_failed' else raw_aff
            if ak == 'stage_failed' and raw_aff and not aff:
                continue
            stop_sec = max((u.get('stopped_seconds', 0) for u in vitals if any(s in u.get('name', '') for s in aff[:4])), default=0)
            cands[inc_id] = {
                'id': inc_id,
                'kind': 'crash',
                'severity': 'P0',
                'unit': aff[0] if aff else 'batch',
                'bottom_error_class': err_cls,
                'root_cause': anom.get('message', ''),
                'summary': anom.get('message', ''),
                'stopped_seconds': stop_sec,
                'valid_rate': None,
                'bucket': 1,
                'affected_shards': aff,
                'total_shards': len(snap.get('shards') or snap.get('rounds') or []) or max(1, len(aff)),
                'blast_radius': len(max_blast_names),
                'blocked_downstream': max_blast_names,
            }

    # 4. Stalled Shards / Training Stall (with 6h batch cooldown & >=50% avalanche bucket=2 ice-breaker!)
    stalled_anoms = [a for a in (snap.get('anomalies') or []) if a.get('kind') == 'stalled']
    if stalled_anoms:
        stage_key = snap.get('primary_stage') or 'main'
        inc_id = f'incident:stalled:{stage_key}'
        aff = []
        for sa in stalled_anoms:
            for sh_n in (sa.get('shards') or []):
                if sh_n not in aff:
                    aff.append(sh_n)
        total_sh = len(snap.get('shards') or snap.get('rounds') or []) or 1
        stalled_cnt = len(aff) or 1
        ratio = stalled_cnt / max(1, total_sh)
        bucket = 2 if (total_sh >= 2 and ratio >= 0.50) else 1
        max_stop_sec = max(
            [u.get('stopped_seconds', 0) for u in vitals if u.get('five_state') in ('stopped', 'slow')] or [0]
        )
        if not max_stop_sec and snap.get('last_activity_at') and snap.get('scanned_at'):
            max_stop_sec = max(0, round(snap['scanned_at'] - snap['last_activity_at']))
        dur_txt = _fmt_duration(max_stop_sec)
        msg0 = stalled_anoms[0].get('message', '任务停滞无写入')
        cands[inc_id] = {
            'id': inc_id,
            'kind': 'stalled',
            'severity': 'P0',
            'unit': aff[0] if aff else Path(snap.get('root_path', 'task')).name,
            'bottom_error_class': 'Stalled',
            'root_cause': f"{stalled_cnt}/{total_sh} 分片停滞 {dur_txt}" if snap.get('mode') == 'batch_shards' else (f"已停摆 {dur_txt} · {msg0}" if dur_txt else msg0),
            'summary': msg0,
            'stopped_seconds': max_stop_sec,
            'valid_rate': None,
            'bucket': bucket,
            'affected_shards': aff,
            'total_shards': total_sh,
            'blast_radius': len(max_blast_names),
            'blocked_downstream': max_blast_names,
        }

    # 5. Standardized topic_probe explicit incidents
    for inc in (snap.get('probe_incidents') or []):
        if not isinstance(inc, dict) or not inc.get('summary'):
            continue
        ikind = str(inc.get('kind') or 'error').strip().lower()
        mapped_kind = 'crash' if ikind in ('error', 'crash', 'failed') else ('loss_degraded' if ikind in ('degraded', 'regressed', 'loss_degraded') else 'stalled')
        inc_id = f"incident:probe:{inc.get('key') or ikind}"
        cands[inc_id] = {
            'id': inc_id,
            'kind': mapped_kind,
            'severity': 'P0',
            'unit': Path(str(inc.get('path') or snap.get('root_path', 'task'))).name,
            'bottom_error_class': 'ProbeError' if mapped_kind == 'crash' else ('Degraded' if mapped_kind == 'loss_degraded' else 'Stalled'),
            'root_cause': inc['summary'],
            'summary': inc['summary'],
            'rerun_hint': inc.get('rerun_hint') or '',
            'stopped_seconds': 0,
            'valid_rate': None,
            'bucket': 1,
            'affected_shards': [],
            'total_shards': len(snap.get('rounds') or []) or 1,
            'blast_radius': len(max_blast_names),
            'blocked_downstream': max_blast_names,
        }

    return cands


def _format_lockscreen_card(watch, snap, *, card_type, incidents=None, deep_link='', extra=None):
    """Render capability-honest 4~5 line plain-text lockscreen notice. Read-only companions NEVER print '回暂停'."""
    title = watch.get('title') or '实验课题'
    owner = watch.get('owner') or ''
    owner_tag = f' (@{owner})' if owner else ''
    ref = _short_companion_ref(watch['id'])
    ns = (snap or {}).get('north_star') or {}
    bo = ns.get('batch_output') or {}
    extra = extra or {}

    if card_type in ('p0', 'snapshot'):
        incs = list(incidents or [])
        vr_inc = next((i for i in incs if i['kind'] == 'valid_rate'), None)
        cr_inc = next((i for i in incs if i['kind'] in ('crash', 'loss_degraded', 'zero_rows')), None)
        st_inc = next((i for i in incs if i['kind'] == 'stalled'), None)
        max_blast = max((i.get('blast_radius', 0) for i in incs), default=0)
        ds_names = []
        for i in incs:
            for dn in (i.get('blocked_downstream') or []):
                if dn not in ds_names:
                    ds_names.append(dn)

        if card_type == 'snapshot' and len(incs) >= 2:
            head_tag = f'🚨 [未解卡点 {len(incs)}项]'
            tail_bit = ' · 补绑飞书现状汇总'
        elif vr_inc:
            vr_pct = round((vr_inc.get('valid_rate') or 0) * 100, 1)
            fb_pct = round(100.0 - vr_pct, 1)
            head_tag = f'🟠 [质量退化 {vr_pct}%]'
            tail_bit = f' · {fb_pct}% 格式回退'
        elif cr_inc:
            stop_txt = _fmt_duration(cr_inc.get('stopped_seconds'))
            badge_num = f' {stop_txt}' if stop_txt else ''
            head_tag = f'🔴 [报错停摆{badge_num}]' if cr_inc['kind'] == 'crash' else '🟠 [静默退化]'
            tail_bit = f" · {cr_inc.get('bottom_error_class') or '执行异常'}"
        else:
            st0 = st_inc or incs[0]
            stop_txt = _fmt_duration(st0.get('stopped_seconds'))
            if snap.get('mode') == 'batch_shards' and st0.get('total_shards', 0) > 1:
                head_tag = f"🔴 [停滞 {len(st0.get('affected_shards') or [1])}/{st0['total_shards']}分片]"
            else:
                head_tag = f"🔴 [已停摆 {stop_txt or '超时'}]"
            tail_bit = ' · 超时无新写入'

        line1 = f'{head_tag} {title}{owner_tag}{tail_bit}'
        posture_bits = [i.get('root_cause') or i.get('summary', '') for i in incs[:2] if (i.get('root_cause') or i.get('summary'))]
        if bo.get('total_shards'):
            posture_bits.append(f"进度 {bo.get('done_shards', 0)}/{bo['total_shards']} ({bo.get('processed_rows', 0):,}条)")
        line2 = '根因与态势：' + '；'.join(posture_bits)[:160]

        lines = [line1, line2]
        latest_c = ns.get('latest_completion') or {}
        if max_blast > 0 or vr_inc or ns.get('latest_is_regressed'):
            risk_bits = []
            if max_blast > 0:
                risk_bits.append(f"阻塞下游 {max_blast} 项 ({', '.join(ds_names[:2])})")
            if vr_inc:
                risk_bits.append('下游消费存在脏数据污染风险')
            if ns.get('latest_is_regressed') and latest_c.get('name'):
                risk_bits.append(f"勿拉取掉点最新轮 {latest_c['name']}")
            lines.append('爆炸半径：' + '；'.join(risk_bits))
        lines.append(f'直达诊断：{deep_link}')
        lines.append(f'💬 原地回复：回「查日志」取栈底与补跑命令｜回「休眠」静默本事故 [ref:{ref}]')

        group_lines = [line1, line2]
        if len(lines) == 5:
            group_lines.append(lines[2])
        group_lines.append(f'直达诊断：{deep_link}')
        return '\n'.join(lines), '\n'.join(group_lines)

    if card_type == 'recovery':
        rec_names = extra.get('recovered_summaries') or ['指标与文件写入已恢复正常']
        lines = [
            f'🟢 [故障已恢复] {title}{owner_tag} · 解除止损告警',
            f"恢复态势：{'；'.join(rec_names[:2])[:140]}",
            f"当前进度：{ns.get('summary_text') or snap.get('headline') or '健康推进中'}",
            f'直达看板：{deep_link}',
        ]
        return '\n'.join(lines), '\n'.join(lines)

    if card_type == 'champion':
        champ = ns.get('champion') or {}
        delta_short = (champ.get('delta_vs_baseline') or '').split(' ')[0] or '刷新最优'
        rcp_txt = ', '.join(champ.get('recipe_diff') or [])
        latest_c = ns.get('latest_completion') or {}
        reg_warn = f"（注：最新轮 {latest_c['name']} 掉点勿用）" if (ns.get('latest_is_regressed') and latest_c.get('name')) else ''
        lines = [
            f"🏆 [新擂主 {delta_short}] {title}{owner_tag} · {champ.get('name')} 刷新 {champ.get('metric')}={champ.get('value')}",
            f"关键增益：{champ.get('delta_vs_baseline') or '护栏达标'}" + (f' · 配方 Δ: {rcp_txt}' if rcp_txt else ' · 护栏 ✓'),
            f"🏆 最优产物：{champ.get('output_path') or watch['path']}{reg_warn}",
            f'直达对比：{deep_link}',
        ]
        return '\n'.join(lines), '\n'.join(lines)

    if card_type == 'complete':
        out_path = ns.get('primary_copy_path') or ((snap.get('latest_completion') or {}).get('output_path')) or watch['path']
        first_out = str(out_path).splitlines()[0]
        lines = [
            f'✅ [全部收官 100%] {title}{owner_tag} · 实验任务已完结',
            f"收官结论：{ns.get('summary_text') or snap.get('headline') or '全部完成'}",
            f'交付路径：{first_out}',
            f'直达课题：{deep_link}',
        ]
        return '\n'.join(lines), '\n'.join(lines)

    if card_type == 'prepared_idle':
        un = (snap or {}).get('up_next') or {}
        idle_txt = un.get('idle_text') or '>2h'
        lines = [
            f'⏳ [待上卡 {idle_txt}] {title}{owner_tag} · {un.get("title", "待启动任务")} 就绪静置',
            f"准备就绪：{un.get('rationale') or '配置与脚本检查完毕，尚未启动训练'}",
            f"启动脚本：{un.get('launcher_path') or watch['path']}",
            f'直达审阅：{deep_link}',
            f'💬 原地回复：回「休眠」静默本提醒 [ref:{ref}]',
        ]
        return '\n'.join(lines), '\n'.join(lines[:-1])

    if card_type == 'cluster_jitter':
        topics = extra.get('topics') or []
        names = '、'.join(t['title'] for t in topics[:3]) + (f' 等 {len(topics)} 课题' if len(topics) > 3 else '')
        lines = [
            f'🌩️ [集群/存储抖动 {len(topics)}课题] 10m 内多课题同报停滞或 IO 异常',
            f'受影响课题：{names}',
            '初步研判：共享存储或调度队列可能出现瞬时抖动，已自动折叠防刷屏',
            f'直达巡检台：{deep_link}',
        ]
        return '\n'.join(lines), '\n'.join(lines)

    lines = [
        f'📊 [巡检快照] {title}{owner_tag}',
        f"当前态势：{ns.get('summary_text') or snap.get('headline') or '无异常'}",
        f"实验路径：{ns.get('primary_copy_path', watch['path']).splitlines()[0]}",
        f'直达课题：{deep_link}',
    ]
    return '\n'.join(lines), '\n'.join(lines)


def _check_and_update_cluster_jitter(db, route, watch, has_stall_or_io, now):
    """Fold >=3 topics reporting stall/IO on the same route within 10m into 1 cluster jitter card."""
    if not has_stall_or_io or not route or route == 'workspace':
        return 'normal', []
    jid = 'jitter-' + digest(route)[:16]
    try:
        win = work.get(db, 'outlet_jitter_window', jid)
    except Invalid:
        win = {'id': jid, 'route': route, 'topics': {}, 'last_folded_at': 0.0}
    topics = {
        cid: info for cid, info in (win.get('topics') or {}).items()
        if isinstance(info, dict) and (now - float(info.get('at') or 0.0)) <= 600.0
    }
    topics[watch['id']] = {'id': watch['id'], 'title': watch['title'], 'owner': watch.get('owner', ''), 'at': now}
    win['topics'] = topics
    mode = 'normal'
    if len(topics) >= 3:
        if (now - float(win.get('last_folded_at') or 0.0)) >= 600.0:
            win['last_folded_at'] = now
            mode = 'emit_folded'
        else:
            mode = 'absorb_folded'
    work.put(db, 'outlet_jitter_window', win)
    return mode, list(topics.values())


def _deliver_companion_spec(store, watch, spec, *, engine=None, base_url=''):
    sub = watch.get('subscription') or _normalize_subscription_config(store, {}, owner=watch.get('owner', ''))
    route = sub.get('route') or ''
    if not route or route == 'workspace':
        return {
            'id': spec.get('id') or uid('cnotice'),
            'key': spec.get('key', ''),
            'kind': spec.get('kind', 'p0'),
            'status': 'sent' if route == 'workspace' else 'skipped',
            'delivered': route == 'workspace',
            'retryable_not_sent': False,
            'notified_routes': [],
            'message': spec['message'],
            'route': route,
            'at': time.time(),
        }

    topic_meta = {
        'topic_kind': 'companion',
        'source_kind': 'companion',
        'timeline_id': watch['timeline_id'],
        'companion_id': watch['id'],
        'run_id': None,
        'title': watch['title'],
        'owner': watch.get('owner', ''),
        'tags': watch.get('tags', []),
        'subscription': sub,
    }
    receipt = notifications.deliver_topic_notice(store, topic_meta, spec, engine=engine, base_url=base_url)
    rec_status = 'sent' if receipt.get('delivered') or receipt.get('status') in ('sent', 'delivered') else receipt.get('status', 'failed')
    locked_routes = list(receipt.get('notified_routes') or [])
    for d_item in (receipt.get('deliveries') or []):
        if isinstance(d_item, dict) and d_item.get('route') and d_item.get('status') in ('sent', 'delivered', 'delivery_unknown'):
            if d_item['route'] not in locked_routes:
                locked_routes.append(d_item['route'])
    if not locked_routes and (receipt.get('delivered') or rec_status in ('sent', 'delivered', 'delivery_unknown')):
        locked_routes = [route]
    return {
        'id': receipt.get('id') or spec.get('id') or uid('cnotice'),
        'key': spec.get('key', ''),
        'kind': spec.get('kind', 'p0'),
        'message': spec['message'],
        'route': route,
        'status': rec_status,
        'delivered': bool(receipt.get('delivered') or receipt.get('status') in ('sent', 'delivered')),
        'retryable_not_sent': bool(receipt.get('retryable_not_sent', False)),
        'notified_routes': locked_routes,
        'error': receipt.get('error'),
        'at': time.time(),
    }


def _step_incidents_and_build_notices(
    db, store, watch, prev_snap, snap, *, now, initial=False,
    debounce_seconds=None, hysteresis_seconds=None, prepared_idle_seconds=None,
    engine=None, base_url='',
):
    """Advance the 4-layer active_incidents state machine, digest folding, and P0/P1 lockscreen queue."""
    sub = watch.get('subscription') or _normalize_subscription_config(store, {}, owner=watch.get('owner', ''))
    watch['subscription'] = sub
    route = sub.get('route') or ''
    is_subscribed = bool(sub.get('subscribed'))
    min_vr = float(watch.get('min_valid_rate', 0.80))
    deb_sec = float(watch.get('debounce_seconds', DEFAULT_DEBOUNCE_SECONDS) if debounce_seconds is None else debounce_seconds)
    hys_sec = float(DEFAULT_HYSTERESIS_SECONDS if hysteresis_seconds is None else hysteresis_seconds)
    prep_sec = float(DEFAULT_PREPARED_IDLE_SECONDS if prepared_idle_seconds is None else prepared_idle_seconds)

    active_incidents = copy.deepcopy(watch.get('active_incidents') or {})
    digest_events = [e for e in (watch.get('digest_events') or []) if (now - float(e.get('at') or 0)) <= 48 * 3600]
    timeline_notes = []
    notice_specs = []

    # 0. 48h dead directory auto-dormant & auto-wake on new file writes
    last_act = float(snap.get('last_activity_at') or 0.0)
    if watch.get('dormant'):
        if last_act > float(watch.get('dormant_at_mtime') or 0.0) + 1.0:
            watch['dormant'] = False
            watch.pop('dormant_at_mtime', None)
            for inc in active_incidents.values():
                if inc.get('status') == 'dormant' and inc.get('auto_dormant'):
                    inc['status'] = 'open'
                    inc.pop('auto_dormant', None)
    elif last_act > 0 and (now - last_act) >= DORMANT_AFTER_SECONDS and snap.get('overall_status') in ('stalled', 'failed', 'incomplete'):
        watch['dormant'] = True
        watch['dormant_at_mtime'] = last_act
        for inc in active_incidents.values():
            if inc.get('status') == 'open':
                inc['status'] = 'dormant'
                inc['auto_dormant'] = True

    # 1. Reconcile raw P0 candidates into active_incidents (never swallow keys when unsubscribed!)
    cands = _extract_raw_p0_candidates(snap, min_valid_rate=min_vr)
    cur_done_set = _completed_item_names(snap)
    prev_done_set = set(watch.get('completed_seen') or _completed_item_names(prev_snap))
    cur_vr = snap.get('valid_rate')
    if cur_vr is None:
        cur_vr = ((snap.get('north_star') or {}).get('batch_output') or {}).get('valid_rate')
    cur_progress_marker = (
        len(cur_done_set),
        int((snap.get('metrics') or {}).get('processed_rows') or 0),
        max(((u.get('progress') or {}).get('step') or 0 for u in (snap.get('vitals') or [])), default=0),
    )

    recovered_for_routes = {}
    for inc_id, inc in list(active_incidents.items()):
        if inc.get('status') == 'snoozed' and inc.get('snooze_until') and now >= float(inc['snooze_until']):
            inc['status'] = 'open'
            inc['snooze_until'] = None

        if inc_id in cands:
            cand = cands[inc_id]
            inc.update(
                summary=cand['summary'],
                root_cause=cand['root_cause'],
                bottom_error_class=cand['bottom_error_class'],
                stopped_seconds=cand['stopped_seconds'],
                valid_rate=cand['valid_rate'],
                bucket=cand['bucket'],
                affected_shards=cand['affected_shards'],
                total_shards=cand['total_shards'],
                blast_radius=cand['blast_radius'],
                blocked_downstream=cand['blocked_downstream'],
                updated_at=now,
                recovery_since=None,
            )
            if watch.get('dormant') and inc.get('status') == 'open':
                inc['status'] = 'dormant'
                inc['auto_dormant'] = True
        else:
            # Candidate disappeared -> apply paired hysteresis recovery check
            if inc.get('kind') == 'valid_rate':
                hyst_target = min(0.98, max(0.85, min_vr + 0.05))
                if cur_vr is not None and cur_vr < hyst_target:
                    # Inside [min_valid_rate, 85%) deadband: keep open, reset recovery timer!
                    inc['valid_rate'] = cur_vr
                    inc['recovery_since'] = None
                    continue
                if inc.get('recovery_since') is None:
                    inc['recovery_since'] = now
                if (now - float(inc['recovery_since'])) < hys_sec:
                    continue
            else:
                # Stalled / Crash recovery requires real progress or healthy running/completed state
                init_marker = tuple(inc.get('progress_marker') or (0, 0, 0))
                has_real_progress = (
                    cur_progress_marker > init_marker
                    or snap.get('overall_status') in ('completed', 'running')
                )
                if not has_real_progress:
                    continue

            for n_rt in (inc.get('notified_routes') or []):
                recovered_for_routes.setdefault(n_rt, []).append(inc.get('root_cause') or inc.get('summary') or inc_id)
            active_incidents.pop(inc_id, None)

    for inc_id, cand in cands.items():
        if inc_id not in active_incidents:
            active_incidents[inc_id] = {
                **cand,
                'status': 'dormant' if watch.get('dormant') else 'open',
                **({'auto_dormant': True} if watch.get('dormant') else {}),
                'first_seen_at': now,
                'updated_at': now,
                'pending_notify_after': now + deb_sec,
                'last_notified_at': None,
                'last_notified_bucket': 0,
                'notified_routes': [],
                'snooze_until': None,
                'recovery_since': None,
                'progress_marker': list(cur_progress_marker),
            }

    watch['active_incidents'] = active_incidents

    if initial:
        champ = snap.get('champion')
        if champ and champ.get('name'):
            watch['last_champion_name'] = champ['name']
        if snap.get('overall_status') == 'completed':
            watch['last_completed_sig'] = ','.join(sorted(cur_done_set)) or snap.get('structure_fingerprint') or 'done'
        timeline_notes.append({
            'key': f"init:{digest(_human_projection_summary(snap, active_incidents))[:12]}",
            'kind': 'init',
            'message': f"已接入课题观察：{_human_projection_summary(snap, active_incidents)}",
        })

    # 2. Record mid-batch single shard completions & regressed ablations ONLY into 24h digest_events (0 instant push!)
    newly_done_names = sorted(cur_done_set - prev_done_set) if not initial else []
    if newly_done_names:
        if snap['mode'] == 'batch_shards':
            total_sh = len(snap.get('shards') or [])
            cur_done_cnt = len(cur_done_set)
            if cur_done_cnt < total_sh:
                digest_events.append({
                    'at': now,
                    'kind': 'shard_done',
                    'count': len(newly_done_names),
                    'names': newly_done_names[:6],
                    'summary': f"新完成 {len(newly_done_names)} 个分片 ({cur_done_cnt}/{total_sh})",
                })
                timeline_notes.append({
                    'key': f"shard_done:{digest(','.join(newly_done_names))[:12]}",
                    'kind': 'progress',
                    'message': f"分片推进：新完成 {', '.join(newly_done_names[:3])}（总进度 {cur_done_cnt}/{total_sh}）",
                })
        else:
            wave_by_name = {it['name']: it for it in ((snap.get('recent_wave') or {}).get('items') or [])}
            for rname in newly_done_names:
                w_it = wave_by_name.get(rname) or {}
                if w_it.get('is_regressed'):
                    digest_events.append({
                        'at': now,
                        'kind': 'regressed_ablation',
                        'count': 1,
                        'names': [rname],
                        'summary': f"{rname} 跑完掉点已归档证伪 ({w_it.get('metric_text', '')})",
                    })
                    timeline_notes.append({
                        'key': f"ablation_falsified:{digest(rname)[:12]}",
                        'kind': 'progress',
                        'message': f"× 假设已证伪：{rname}（{w_it.get('metric_text') or '未超当前最优'}）",
                    })

    watch['digest_events'] = digest_events[-200:]

    # 3. Paired Recovery Notice (ONLY to routes that previously received the P0 alert!)
    if recovered_for_routes and is_subscribed and route in recovered_for_routes:
        rec_list = recovered_for_routes[route]
        dlink = _resolve_topic_deep_link(store, watch['timeline_id'], focus='diagnosis', engine=engine, base_url=base_url)
        msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='recovery', deep_link=dlink, extra={'recovered_summaries': rec_list})
        notice_specs.append({
            'id': uid('cnotice'),
            'key': f"recovery:{int(now // 60)}:{digest(','.join(rec_list))[:8]}",
            'kind': 'recovery',
            'level': 'P0',
            'event_type': 'recovered',
            'focus': 'diagnosis',
            'message': msg,
            'group_message': grp_msg,
            'target_incidents': [],
        })
        timeline_notes.append({
            'key': f"recovered:{int(now // 60)}:{digest(','.join(rec_list))[:8]}",
            'kind': 'progress',
            'message': f"🟢 故障已恢复：{'；'.join(rec_list[:2])}",
        })

    # 4. Due P0 Incidents -> 90s micro-batch debounce + single merged stop-loss card
    open_incs = [inc for inc in active_incidents.values() if inc.get('status') == 'open']
    due_incs = []
    if is_subscribed and open_incs:
        for inc in open_incs:
            never_sent_route = route not in (inc.get('notified_routes') or [])
            debounced_ready = now >= float(inc.get('pending_notify_after') or 0.0)
            escalated = int(inc.get('bucket') or 1) > int(inc.get('last_notified_bucket') or 0)
            cooldown_due = (
                not never_sent_route
                and inc.get('last_notified_at')
                and (now - float(inc['last_notified_at'])) >= STALL_COOLDOWN_SECONDS
                and snap.get('overall_status') == 'running'
            )
            if (never_sent_route and debounced_ready) or (not never_sent_route and (escalated or cooldown_due)):
                due_incs.append(inc)

    if due_incs:
        # Merge all currently open P0 incidents on this topic into 1 single stop-loss card!
        merged_incs = sorted(
            open_incs,
            key=lambda x: (0 if x['kind'] in ('valid_rate', 'crash', 'loss_degraded') else 1, -(x.get('blast_radius') or 0), x['id']),
        )
        has_stall_or_io = any(
            i['kind'] == 'stalled' or i.get('bottom_error_class') == 'IOError'
            for i in merged_incs
        ) and not any(i['kind'] in ('valid_rate', 'loss_degraded') for i in merged_incs)
        j_mode, j_topics = _check_and_update_cluster_jitter(db, route, watch, has_stall_or_io, now)
        max_blast = max((i.get('blast_radius', 0) for i in merged_incs), default=0)
        is_pub_deg = bool(max_blast > 0)
        if j_mode == 'absorb_folded':
            for inc in merged_incs:
                if route not in inc['notified_routes']:
                    inc['notified_routes'].append(route)
                inc['last_notified_at'] = now
                inc['last_notified_bucket'] = max(int(inc.get('last_notified_bucket') or 0), int(inc.get('bucket') or 1))
        elif j_mode == 'emit_folded':
            base_clean = _resolve_topic_deep_link(store, watch['timeline_id'], engine=engine, base_url=base_url).split('#')[0]
            ov_link = f'{base_clean}#work/overview?filter=attention' if base_clean else '#work/overview?filter=attention'
            msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='cluster_jitter', deep_link=ov_link, extra={'topics': j_topics})
            notice_specs.append({
                'id': uid('cnotice'),
                'key': f"jitter:{int(now // 600)}:{digest(route)[:8]}",
                'kind': 'p0',
                'level': 'P0',
                'event_type': 'cluster_jitter',
                'focus': 'diagnosis',
                'blast_radius': 0,
                'message': msg,
                'group_message': grp_msg,
                'target_incidents': [i['id'] for i in merged_incs],
            })
        else:
            dlink = _resolve_topic_deep_link(store, watch['timeline_id'], focus='diagnosis', engine=engine, base_url=base_url)
            msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='p0', incidents=merged_incs, deep_link=dlink)
            notice_specs.append({
                'id': uid('cnotice'),
                'key': f"p0:{digest([(i['id'], i.get('bucket')) for i in merged_incs])[:12]}:{int(now // 60)}",
                'kind': 'public_degradation' if is_pub_deg else 'p0',
                'level': 'P0',
                'event_type': 'public_degradation' if is_pub_deg else 'p0_stop_loss',
                'focus': 'diagnosis',
                'blast_radius': max_blast,
                'message': msg,
                'group_message': grp_msg,
                'target_incidents': [i['id'] for i in merged_incs],
            })

    # 5. P1 Precision Triggers (New Champion, 100% Topic Complete, Prepared Idle >2h)
    if not initial:
        champ = snap.get('champion')
        prev_champ_name = watch.get('last_champion_name') or ''
        if champ and champ.get('name') and champ['name'] != prev_champ_name:
            watch['last_champion_name'] = champ['name']
            # Fire New Champion when beating a prior champion or beating baseline in multi-round workspace
            if prev_champ_name or (champ.get('baseline_name') and champ['baseline_name'] != champ['name']):
                timeline_notes.append({
                    'key': f"champion:{champ['name']}:{champ.get('value')}",
                    'kind': 'progress',
                    'message': f"🏆 新擂主：{champ['name']} 刷新 {champ.get('metric')}={champ.get('value')} ({champ.get('delta_vs_baseline')})",
                })
                if is_subscribed:
                    dlink = _resolve_topic_deep_link(store, watch['timeline_id'], focus='champion', engine=engine, base_url=base_url)
                    msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='champion', deep_link=dlink)
                    notice_specs.append({
                        'id': uid('cnotice'),
                        'key': f"champion:{champ['name']}:{champ.get('value')}",
                        'kind': 'champion',
                        'level': 'P1',
                        'event_type': 'champion',
                        'focus': 'champion',
                        'blast_radius': 0,
                        'message': msg,
                        'group_message': grp_msg,
                        'target_incidents': [],
                    })

        # Full 100% Topic Completion (not degraded, not already notified for this completed set)
        all_done_sig = ','.join(sorted(cur_done_set)) or snap.get('structure_fingerprint') or 'done'
        if snap.get('overall_status') == 'completed' and (prev_snap or {}).get('overall_status') != 'completed' and watch.get('last_completed_sig') != all_done_sig:
            watch['last_completed_sig'] = all_done_sig
            timeline_notes.append({
                'key': f"complete:{digest(all_done_sig)[:12]}",
                'kind': 'complete',
                'message': f"✅ 课题已全部完成：{_human_projection_summary(snap, active_incidents)}",
            })
            # Skip redundant complete push if a champion card is already queued in this exact tick or if group stop_loss
            already_has_champ = any(s['kind'] == 'champion' for s in notice_specs)
            if is_subscribed and not already_has_champ and not sub.get('is_group'):
                dlink = _resolve_topic_deep_link(store, watch['timeline_id'], engine=engine, base_url=base_url)
                msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='complete', deep_link=dlink)
                notice_specs.append({
                    'id': uid('cnotice'),
                    'key': f"complete:{digest(all_done_sig)[:12]}",
                    'kind': 'complete',
                    'level': 'P1',
                    'event_type': 'completed',
                    'focus': '',
                    'blast_radius': 0,
                    'message': msg,
                    'group_message': grp_msg,
                    'target_incidents': [],
                })

    # Prepared / waiting_primary idle > 2h single reminder (core preset, non-group only)
    un = snap.get('up_next')
    if un and un.get('kind') == 'prepared_idle' and int(un.get('idle_seconds') or 0) >= prep_sec:
        prep_key = str(un.get('title') or '')
        seen_prep = list(watch.get('notified_prepared_items') or [])
        if prep_key and prep_key not in seen_prep and is_subscribed and sub.get('preset') == 'core' and not sub.get('is_group'):
            seen_prep.append(prep_key)
            watch['notified_prepared_items'] = seen_prep[-50:]
            dlink = _resolve_topic_deep_link(store, watch['timeline_id'], focus='next-move', engine=engine, base_url=base_url)
            msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='prepared_idle', deep_link=dlink)
            notice_specs.append({
                'id': uid('cnotice'),
                'key': f"prepared_idle:{digest(prep_key)[:12]}",
                'kind': 'prepared_idle',
                'level': 'P1',
                'event_type': 'prepared_idle',
                'focus': 'next-move',
                'blast_radius': 0,
                'message': msg,
                'group_message': grp_msg,
                'target_incidents': [],
            })

    # 6. Per-topic <= 3 msgs/hour rate limit
    sent_ts = [float(t) for t in (watch.get('sent_timestamps') or []) if (now - float(t)) < 3600.0]
    watch['sent_timestamps'] = sent_ts
    budget = max(0, MAX_NOTICES_PER_HOUR - len(sent_ts))
    allowed_specs = notice_specs[:budget] if budget > 0 else []
    return allowed_specs, timeline_notes


def _commit_delivery_outcomes(db, companion_id, deliveries, now):
    current = work.get(db, KIND, companion_id)
    active_incs = current.get('active_incidents') or {}
    sent_ts = [float(t) for t in (current.get('sent_timestamps') or []) if (now - float(t)) < 3600.0]
    for spec, rec in deliveries:
        if rec is None:
            continue
        current.setdefault('notifications', []).append(rec)
        current['notifications'] = current['notifications'][-50:]
        # Advance incident notified lock unless adapter explicitly confirmed retryable_not_sent=True or skipped!
        if not rec.get('retryable_not_sent') and rec.get('status') != 'skipped':
            if rec.get('delivered') or rec.get('status') in ('sent', 'delivered', 'delivery_unknown'):
                sent_ts.append(now)
            routes = rec.get('notified_routes') or ([rec['route']] if rec.get('route') else [])
            for inc_id in (spec.get('target_incidents') or []):
                inc = active_incs.get(inc_id)
                if inc:
                    for r_id in routes:
                        if r_id and r_id != 'workspace' and r_id not in inc['notified_routes']:
                            inc['notified_routes'].append(r_id)
                    inc['last_notified_at'] = now
                    inc['last_notified_bucket'] = max(int(inc.get('last_notified_bucket') or 0), int(inc.get('bucket') or 1))
    current['sent_timestamps'] = sent_ts[-20:]
    current['active_incidents'] = active_incs
    work.put(db, KIND, current)
    return current


def _format_origin_outlet_label(store, origin_route, *, _db=None):
    clean = str(origin_route or '').strip()
    if not clean or clean == 'workspace':
        return ''
    info = notifications.outlet_info(store, clean, _db=_db)
    raw_lbl = str(info.get('label') or '').strip()
    if raw_lbl and raw_lbl != clean:
        return raw_lbl
    return '💬 飞书原发起会话'


def send_topic_test_notice(store, ident, body=None, *, engine=None, base_url=''):
    """Send a 4-line connectivity test card for any topic (timeline-*, companion-*, or run-*) to an explicit or saved outlet."""
    body = body if isinstance(body, dict) else {}
    topic = read_unified_topic(store, ident, engine=engine)
    timeline_id = topic['timeline_id']
    companion_id = topic.get('companion_id')
    saved_sub = topic.get('subscription') or {}
    sub_in_body = body.get('subscription') if isinstance(body.get('subscription'), dict) else {}

    if 'route' in body and body['route'] is not None:
        raw_route = str(body['route']).strip()
    elif 'route' in sub_in_body and sub_in_body['route'] is not None:
        raw_route = str(sub_in_body['route']).strip()
    else:
        raw_route = str(saved_sub.get('route') or '').strip()

    if not raw_route or raw_route in ('workspace', '__mute__'):
        raise Invalid('请先选择或配置一个飞书通知出口')

    info = notifications.outlet_info(store, raw_route)
    if info.get('empty_destination'):
        raise Invalid('所选通知出口未配置有效的飞书接收目标')
    if not info.get('exists'):
        raise Invalid('通知出口不存在或尚未捕获：' + raw_route)

    target_route = info['route']
    raw_lbl = str(info.get('label') or target_route).strip()
    if not raw_lbl.startswith(('👤', '💬', '📢')):
        if info.get('kind') == 'conversation' and info.get('is_group'):
            outlet_label = f'💬 {raw_lbl}'
        elif info.get('is_group'):
            outlet_label = f'📢 {raw_lbl}'
        else:
            outlet_label = f'👤 {raw_lbl}'
    else:
        outlet_label = raw_lbl
    raw_preset = body.get('preset') if body.get('preset') in ('core', 'stop_loss') else (sub_in_body.get('preset') if sub_in_body.get('preset') in ('core', 'stop_loss') else saved_sub.get('preset'))
    preset = 'stop_loss' if info.get('is_group') else (raw_preset if raw_preset in ('core', 'stop_loss') else 'core')

    eff_base = work.normalize_http_base(base_url)
    if not eff_base and companion_id:
        with store.connection() as db:
            try:
                eff_base = work.get(db, KIND, companion_id).get('last_base_url', '')
            except Invalid:
                eff_base = ''
    dlink = _resolve_topic_deep_link(store, timeline_id, engine=engine, base_url=eff_base)

    cv = topic.get('canonical_view') or {}
    title = str(cv.get('title') or (topic.get('timeline') or {}).get('title') or timeline_id).strip()
    owner = str(cv.get('owner') or '').strip()
    owner_tag = f' (@{owner})' if owner else ''
    status_summary = (
        str((cv.get('north_star') or {}).get('summary_text') or '').strip()
        or str(((topic.get('timeline') or {}).get('progress') or {}).get('text') or '').strip()
        or ('外部目录只读观察中' if topic.get('topic_kind') == 'companion' else '课题运行观察中')
    ).splitlines()[0][:180]

    lines = [
        f'🔔 [通知连通测试] {title}{owner_tag}',
        f'当前状态：{status_summary}',
        f'接收出口：{outlet_label}',
        f'直达课题：{dlink}',
    ]
    msg = '\n'.join(lines)
    topic_meta = {
        'topic_kind': topic['topic_kind'],
        'source_kind': topic['topic_kind'],
        'timeline_id': timeline_id,
        'companion_id': companion_id,
        'run_id': topic.get('active_run_id'),
        'title': title,
        'owner': owner,
        'tags': (topic.get('timeline') or {}).get('tags', []),
        'subscription': {'route': target_route, 'preset': preset, 'morning_digest': True},
    }
    spec = {
        'id': uid('tnotice'),
        'key': f'test:{int(time.time() * 1000)}:{uid("k")[-4:]}',
        'kind': 'test',
        'level': 'P1',
        'event_type': 'test_digest',
        'focus': '',
        'force': True,
        'message': msg,
        'group_message': msg,
    }
    raw_rec = notifications.deliver_topic_notice(store, topic_meta, spec, engine=engine, base_url=eff_base)
    delivered = bool(raw_rec.get('delivered') or raw_rec.get('status') in ('sent', 'delivered'))
    rec = {
        'id': raw_rec.get('id') or spec['id'],
        'key': spec['key'],
        'kind': 'test',
        'route': target_route,
        'outlet_label': outlet_label,
        'message': msg,
        'status': 'sent' if delivered else str(raw_rec.get('status') or 'failed'),
        'delivered': delivered,
        'retryable_not_sent': bool(raw_rec.get('retryable_not_sent', False)),
        'notified_routes': list(raw_rec.get('notified_routes') or ([target_route] if delivered else [])),
        'deliveries': raw_rec.get('deliveries', []),
        'error': raw_rec.get('error'),
        'at': raw_rec.get('at') or time.time(),
    }

    pub_comp = None
    if companion_id:
        with work.transaction(store) as db:
            try:
                current = work.get(db, KIND, companion_id)
                current.setdefault('notifications', []).append(rec)
                current['notifications'] = current['notifications'][-50:]
                work.put(db, KIND, current)
                pub_comp = _public_watch(current, compact=False)
            except Invalid:
                pub_comp = None

    if delivered:
        res = {
            'ok': True,
            'delivered': True,
            'route': target_route,
            'outlet_label': outlet_label,
            'receipt': rec,
        }
    else:
        err_msg = str(raw_rec.get('error') or '通知发送未确认送达，请检查本机 cc-connect 服务状态与飞书机器人会话权限')
        res = {
            'ok': False,
            'delivered': False,
            'route': target_route,
            'outlet_label': outlet_label,
            'error': err_msg,
            'receipt': rec,
        }
    if pub_comp is not None:
        res['companion'] = pub_comp
    return res


def send_test_digest(store, companion_id, body=None, *, base_url='', engine=None):
    return send_topic_test_notice(store, companion_id, body=body, engine=engine, base_url=base_url)


def _push_native_run_open_p0_snapshot_if_needed(store, timeline_id, sub, *, engine=None, base_url=''):
    """Push 1 synthesized open-fault status card when an external outlet is bound on a faulted native Loop Run."""
    route = str((sub or {}).get('route') or '').strip()
    if not (sub or {}).get('subscribed') or not route or route == 'workspace':
        return None
    with store.connection() as db:
        tl = timelines.get(db, timeline_id)
        active_run_id = tl.get('active_run_id')
        if not active_run_id:
            return None
        try:
            run_doc = store._load(db, active_run_id, include_history=False, include_arrangements=False)
        except Exception:
            return None
    pub_status = timelines.public_status(run_doc)
    if pub_status in ('completed', 'terminated', 'continued'):
        return None

    exec_by_id = {e['id']: e for e in (run_doc.get('executions') or [])}
    nodes_def = (run_doc.get('loop_definition') or {}).get('nodes') or {}
    fault_items = []
    for tid, task in (run_doc.get('tasks') or {}).items():
        if task.get('status') in ('fault', 'stale'):
            node_id = (task.get('spec') or {}).get('node', '')
            node_lbl = (nodes_def.get(node_id) or {}).get('label') or tid
            att = exec_by_id.get(task.get('execution_id')) or {}
            err_raw = str(att.get('error') or att.get('observation_error') or task.get('budget_error') or '').strip()
            if err_raw:
                _, parsed_rc = _reverse_extract_root_cause(_clean_log_lines(err_raw))
                err_txt = parsed_rc or err_raw.splitlines()[-1][:160]
            else:
                err_txt = '状态超时停滞' if task.get('status') == 'stale' else '节点执行异常'
            fault_items.append({
                'task_id': tid,
                'label': node_lbl,
                'status': task.get('status'),
                'root_cause': err_txt,
                'revision': task.get('revision', 1),
            })

    attention_err = str(run_doc.get('attention_error') or '').strip()
    agent_paused_fault = pub_status == 'paused' and int(run_doc.get('agent_failures') or 0) >= 3
    if not fault_items and not attention_err and not agent_paused_fault:
        return None

    fault_sig = digest([
        active_run_id,
        [(f['task_id'], f['status'], f['revision']) for f in fault_items],
        attention_err,
        agent_paused_fault,
    ])[:16]
    locks = tl.get('fault_snapshot_locks') if isinstance(tl.get('fault_snapshot_locks'), dict) else {}
    if route in (locks.get(fault_sig) or []):
        return None

    short_ref = 'r-' + str(active_run_id).removeprefix('run-')[:6]
    title = tl.get('title') or run_doc.get('title') or timeline_id
    owner_val = str(run_doc.get('created_by') or tl.get('owner') or '').strip()
    owner_tag = f' (@{owner_val})' if owner_val else ''
    dlink = _resolve_topic_deep_link(store, timeline_id, focus='diagnosis', engine=engine, base_url=base_url)
    if fault_items:
        lead = fault_items[0]
        extra_cnt = f' 等 {len(fault_items)} 个节点' if len(fault_items) > 1 else ''
        summary_line = f"节点 {lead['label']}{extra_cnt} 异常：{lead['root_cause']}"
    elif attention_err:
        summary_line = f'运行卡点：{attention_err[:160]}'
    else:
        summary_line = '路由/流程 Agent 连续失败，运行已自动暂停等待介入'

    lines = [
        f'🔴 [绑定现状汇总] {title}{owner_tag} · 存在未解故障待介入',
        f'卡点根因：{summary_line}',
        f'运行状态：托管 Loop Run ({pub_status})',
        f'直达诊断：{dlink}',
        f'💬 原地回复：回「暂停」拦截调度 ｜ 回「查日志」提取根因 [ref:{short_ref}]',
    ]
    topic_meta = {
        'topic_kind': 'native_run',
        'source_kind': 'native_run',
        'timeline_id': timeline_id,
        'companion_id': None,
        'run_id': active_run_id,
        'title': title,
        'owner': owner_val,
        'tags': tl.get('tags', []),
        'subscription': sub,
    }
    spec = {
        'id': uid('cnotice'),
        'key': f'run-snapshot:{fault_sig}:{int(time.time())}',
        'kind': 'snapshot',
        'level': 'P0',
        'event_type': 'incident_summary',
        'focus': 'diagnosis',
        'message': '\n'.join(lines),
        'group_message': '\n'.join(lines[:-1]),
    }
    receipt = notifications.deliver_topic_notice(store, topic_meta, spec, engine=engine, base_url=base_url)
    if not receipt.get('retryable_not_sent') and receipt.get('status') != 'skipped':
        locked_routes = list(receipt.get('notified_routes') or [route])
        with work.transaction(store) as db:
            cur_tl = timelines.get(db, timeline_id)
            cur_locks = dict(cur_tl.get('fault_snapshot_locks') or {})
            seen_routes = list(cur_locks.get(fault_sig) or [])
            for r_id in locked_routes:
                if r_id and r_id != 'workspace' and r_id not in seen_routes:
                    seen_routes.append(r_id)
            cur_locks[fault_sig] = seen_routes
            cur_tl['fault_snapshot_locks'] = cur_locks
            timelines.save(db, cur_tl)
    return receipt


def bind_owner_chat(store, body, *, engine=None, base_url=''):
    """Bind a user's Feishu chat session and immediately protect & backfill open P0 alerts on their unsubscribed topics."""
    body = body if isinstance(body, dict) else {}
    chat_ctx = body.get('chat_context')
    if not isinstance(chat_ctx, dict) or not chat_ctx:
        raise Invalid('绑定飞书出口需要合法的 chat_context（请在飞书会话中对机器人发送「绑定」或「绑定 你的署名」）')
    raw_owner = str(body.get('owner') or body.get('created_by') or '').strip()
    m_bind = re.match(r'^绑定(?:[\s:：]+(.+))?$', raw_owner)
    if m_bind:
        raw_owner = (m_bind.group(1) or '').strip()
    owner = raw_owner.lstrip('@').strip()
    binding = _remember_chat_session(store, chat_ctx, owner=owner)
    if not binding:
        raise Invalid('无法识别飞书会话上下文（需包含 feishu/lark 平台标识、entry_project 与 session_key）')

    is_p2p = binding.get('chat_type') != 'group'
    if owner and is_p2p and binding.get('binding_id'):
        with work.transaction(store) as db:
            b_row = db.execute("SELECT document FROM work_objects WHERE kind='owner_chat_binding' AND id=?", (binding['binding_id'],)).fetchone()
            if b_row:
                b_doc = json.loads(b_row[0])
                b_doc['owner'] = owner
                b_doc['owners'] = [owner]
                b_doc['updated_at'] = time.time()
                work.put(db, 'owner_chat_binding', b_doc)
                binding = b_doc

    bound_topics = []
    pushed_notices = []
    native_candidates = []
    with store.connection() as db:
        all_watches = work.rows(db, KIND)
        comp_tl_ids = {w.get('timeline_id') for w in all_watches if w.get('timeline_id')}
        if is_p2p:
            tl_rows = [json.loads(r[0]) for r in db.execute('SELECT document FROM work_timelines ORDER BY rowid')]
            for tl in tl_rows:
                if tl['id'] in comp_tl_ids or tl.get('companion_id'):
                    continue
                run_id = tl.get('active_run_id')
                if not run_id:
                    continue
                try:
                    run_doc = store._load(db, run_id, include_history=False, include_arrangements=False)
                except Exception:
                    continue
                if timelines.public_status(run_doc) not in ('running', 'paused'):
                    continue
                tl_owners_low = {
                    x.lower() for x in (str(tl.get('owner') or '').strip(), str(run_doc.get('created_by') or '').strip()) if x
                }
                if owner:
                    if owner.lower() not in tl_owners_low:
                        continue
                elif tl_owners_low:
                    continue
                raw_sub = tl.get('subscription')
                if not isinstance(raw_sub, dict):
                    conv_id = run_doc.get('notification_conversation_id')
                    r_route = (run_doc.get('settings') or {}).get('notification_route', '')
                    if conv_id and r_route in ('', 'user', 'default'):
                        raw_sub = {'route': f'conversation:{conv_id}'}
                    elif r_route and r_route not in ('user', 'default'):
                        raw_sub = {'route': r_route}
                    else:
                        raw_sub = {}
                if notifications.outlet_info(store, raw_sub.get('route', ''), _db=db).get('subscribed'):
                    continue
                if (run_doc.get('settings') or {}).get('notification_command') and (run_doc.get('settings') or {}).get('notification_route', 'user') in ('', 'user', 'default'):
                    continue
                native_candidates.append((tl['id'], run_id, tl.get('title') or run_doc.get('title') or tl['id']))

    for w in all_watches:
        w_owner = str(w.get('owner') or '').strip()
        if owner:
            if not w_owner or w_owner.lower() != owner.lower():
                continue
        elif w_owner:
            continue
        cur_sub = w.get('subscription') or {}
        if cur_sub.get('subscribed'):
            continue
        # Only auto-bind unsubscribed topics on p2p DM (never auto-bind personal topics to a group chat!)
        if not is_p2p:
            continue
        res = update_subscription(
            store, w['id'],
            {'route': binding['route'], 'preset': 'core', 'morning_digest': True, **({'owner': owner} if owner else {})},
            engine=engine, base_url=base_url,
        )
        bound_topics.append({'timeline_id': w['timeline_id'], 'companion_id': w['id'], 'title': w['title']})
        if res.get('snapshot_notice'):
            pushed_notices.append(res['snapshot_notice'])

    for tl_id, run_id, title in native_candidates:
        res = subscribe_unified_topic(
            store, tl_id,
            {'route': binding['route'], 'preset': 'core', 'morning_digest': True, **({'owner': owner} if owner else {})},
            engine=engine, base_url=base_url,
        )
        bound_topics.append({'timeline_id': tl_id, 'companion_id': None, 'run_id': run_id, 'title': title})
        if res.get('snapshot_notice'):
            pushed_notices.append(res['snapshot_notice'])

    return {
        'bound': True,
        'binding': binding,
        'owner': owner,
        'route': binding['route'],
        'bound_topics': bound_topics,
        'pushed_notices': pushed_notices,
    }

