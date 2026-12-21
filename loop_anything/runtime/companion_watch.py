"""Adaptive read-only companion watcher for external/NAS Auto Research & training directories.

Allows teammates running older standalone Skills or batch jobs on shared NAS / local machines
to get live Loop Anything visualization, Timeline projection, conversational Q&A via Agent tools,
and cc-connect checkpoint notifications (with exact deliverable paths & row counts) without
modifying a single line of their existing workflow or files.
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
from loop_anything.runtime.host_runtime import run_command
from loop_anything.runtime.model import Conflict, Invalid, digest
from loop_anything.runtime.store import uid

KIND = 'companion'
MAX_META_BYTES = 2 * 1024 * 1024
MAX_TEXT_META_BYTES = 128 * 1024
LATEST_WAVE_WINDOW_SECONDS = 2 * 3600
EXCLUDED_DIRS = {
    '.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__',
    '.mypy_cache', '.pytest_cache', 'wandb', '.loop-anything', '.codex', '.claude',
}
META_FILENAMES = {
    'manifest.json', 'metrics.json', 'result.json', 'eval_results.json',
    'summary.json', 'state.sqlite', 'skip_keys.txt', '.DS_Store',
}
STAGE_ORDER = ('acquire', 'prepare', 'data', 'smoke', 'train', 'infer', 'prediction', 'full', 'scoring', 'eval')
PRIMARY_METRIC_KEYS = (
    'f1', 'macro_f1', 'micro_f1', 'eval_f1', 'val_f1',
    'auc', 'roc_auc', 'pr_auc', 'accuracy', 'acc', 'eval_accuracy',
    'recall', 'precision', 'score', 'exact_match',
    'eval_loss', 'val_loss', 'loss',
)
STATUS_LABELS = {
    'completed': '已完成',
    'running': '运行中',
    'stalled': '疑似停滞',
    'incomplete': '启动异常',
    'waiting_primary': '待起全量',
    'prepared': '待启动',
    'configured': '已配置',
    'failed': '执行失败',
    'regressed': '指标回退',
    'pending': '待开始',
}
_NAS_OWNER_RE = re.compile(r'/mnt/[^/]+/[^/]+/([A-Za-z0-9_.-]{2,40})/')
_ERROR_LOG_RE = re.compile(
    r'(CUDA out of memory|OutOfMemoryError|Traceback \(most recent call last\)|RuntimeError:|AssertionError:|oom-killer|SIGKILL|\bKilled\b)',
)
_EXPLICIT_ROUND_RE = re.compile(r'(?:^|[-_.])(?:round|iter|iteration|wave)[-_.]?(\d{1,3})(?:$|[-_.])', re.I)
_SENSITIVE_TEXT_RE = re.compile(
    r'('
    r'\b[a-z][a-z0-9_]{2,32}:20\d{6}:\d{10,24}\b'
    r'|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{0,8192}?-----END [A-Z0-9 ]*PRIVATE KEY-----'
    r'|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
    r'|sk-[A-Za-z0-9_-]{16,}'
    r'|hf_[A-Za-z0-9]{16,}'
    r'|gh[pousr]_[A-Za-z0-9]{16,}'
    r'|github_pat_[A-Za-z0-9_]{20,}'
    r'|xox[baprs]-[A-Za-z0-9-]{12,}'
    r'|AKIA[0-9A-Z]{16}'
    r'|LTAI[A-Za-z0-9]{12,}'
    r'|(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{10,}'
    r'|https?://[^/\s:@]+:[^/\s@]+@'
    r'|[\'"]?(?:[A-Za-z0-9_]*(?:ACCESS_KEY|SECRET_KEY|API_KEY|APP_SECRET|AUTH_TOKEN|HF_TOKEN|WANDB_API_KEY|PRIVATE_KEY|PASSWD|PASSWORD|TOKEN|SECRET)|(?<![A-Za-z0-9_])(?:AK|SK))[\'"]?\s*[=:]\s*(?:[\'"][^\'"\r\n]{6,}[\'"]|[^\s,\'"}\]\)>]{6,})'
    r'|--(?:token|api[-_]key|secret[-_]?key|access[-_]?key|password|passwd)(?:=|\s+)(?:[\'"][^\'"\r\n]{6,}[\'"]|[^\s\'"]{6,})'
    r')',
    re.I,
)
_FORBIDDEN_PATH_PARTS = {
    '.ssh', '.aws', '.gnupg', '.kube', '.docker', 'Keychains',
    '.netrc', '.cc-connect', '.git-credentials', '.npmrc', '.pypirc', '.azure',
}
_FORBIDDEN_PREFIXES = (
    '/etc', '/private/etc', '/var/db', '/private/var/db',
    '/var/root', '/private/var/root', '/root', '/proc', '/sys', '/dev',
)


def _is_forbidden_resolved_path(resolved):
    res_str = str(resolved)
    return (
        any(res_str == pref or res_str.startswith(pref + '/') for pref in _FORBIDDEN_PREFIXES)
        or any(part in _FORBIDDEN_PATH_PARTS for part in resolved.parts)
    )


def _is_safe_file_target(path, root_resolved=None):
    p = Path(path)
    try:
        if p.is_symlink():
            target_res = p.resolve(strict=True)
            if _is_forbidden_resolved_path(target_res):
                return False
            bound = root_resolved if root_resolved is not None else p.parent.resolve(strict=False)
            try:
                target_res.relative_to(bound)
            except ValueError:
                return False
        else:
            target_res = p.resolve(strict=False)
            if _is_forbidden_resolved_path(target_res):
                return False
            if root_resolved is not None:
                try:
                    target_res.relative_to(root_resolved)
                except ValueError:
                    return False
        return target_res.is_file()
    except OSError:
        return False


def _validate_watch_path(path_str):
    if not isinstance(path_str, str) or not path_str.strip() or '\0' in path_str:
        raise Invalid('请填写有效的实验目录路径')
    raw = Path(path_str.strip()).expanduser()
    if not raw.is_absolute():
        raise Invalid('请提供绝对路径（例如 /mnt/shared/... 或本机完整目录路径）')
    try:
        resolved = raw.resolve(strict=False)
    except OSError as exc:
        raise Invalid('无效的目录路径：' + str(exc)) from exc
    res_str = str(resolved)
    if _is_forbidden_resolved_path(resolved):
        raise Invalid('拒绝访问系统或凭据敏感目录')
    allowed_env = os.environ.get('LOOP_COMPANION_ALLOWED_ROOTS', '').strip()
    if allowed_env:
        allowed_roots = [str(Path(p.strip()).expanduser().resolve(strict=False)) for p in allowed_env.split(os.pathsep) if p.strip()]
        if allowed_roots and not any(res_str == ar or res_str.startswith(ar.rstrip('/') + '/') for ar in allowed_roots):
            raise Invalid('所填路径不在允许挂载的实验根目录范围内')
    if not raw.exists() or not raw.is_dir():
        raise Invalid('实验目录不存在、尚未挂载或不是文件夹：' + str(raw))
    return raw


def _scrub_sensitive_text(text):
    if not text:
        return ''
    return _SENSITIVE_TEXT_RE.sub('<REDACTED>', text)


def _safe_read_text(path, max_bytes=MAX_TEXT_META_BYTES, root_resolved=None):
    if not _is_safe_file_target(path, root_resolved=root_resolved):
        return ''
    try:
        st = path.stat()
        if st.st_size == 0:
            return ''
        with path.open('rb') as fh:
            raw = fh.read(max_bytes)
        return _scrub_sensitive_text(raw.decode('utf-8', errors='replace'))
    except OSError:
        return ''


def _explicit_round_num(name, doc=None):
    if isinstance(doc, dict):
        rv = doc.get('round')
        if type(rv) is int and 0 <= rv <= 999:
            return rv
        if isinstance(rv, str) and rv.strip():
            m = re.search(r'(\d{1,3})', rv.strip())
            if m:
                return int(m.group(1))
    m = _EXPLICIT_ROUND_RE.search(str(name or ''))
    return int(m.group(1)) if m else None


def _fmt_ts(ts):
    if not ts:
        return ''
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except (OSError, OverflowError, ValueError, TypeError):
        return ''


def _fmt_duration(seconds):
    if not seconds or seconds < 1:
        return ''
    sec = int(round(seconds))
    if sec < 60:
        return f'{sec}s'
    mins = sec // 60
    if mins < 60:
        return f'{mins}m'
    hrs, rem_m = divmod(mins, 60)
    return f'{hrs}h{rem_m:02d}m' if rem_m else f'{hrs}h'


def _safe_read_json(path, root_resolved=None):
    if not _is_safe_file_target(path, root_resolved=root_resolved):
        return None
    try:
        st = path.stat()
        if st.st_size > MAX_META_BYTES or st.st_size == 0:
            return None
        return json.loads(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError, TypeError):
        return None


def _dir_file_stats(directory, max_entries=128):
    """Read-only file stat scan. Prioritises key status markers and tracks live output mtimes separately."""
    latest_file = 0.0
    earliest_file = 0.0
    file_count = 0
    has_live_output = False
    live_output_bytes = 0
    live_output_name = ''
    live_output_mtime = 0.0
    seen_rel = set()
    count = 0

    def _record_file(name, st, rel_key=''):
        nonlocal latest_file, earliest_file, file_count, has_live_output, live_output_bytes, live_output_name, live_output_mtime
        if rel_key:
            if rel_key in seen_rel:
                return
            seen_rel.add(rel_key)
        file_count += 1
        if st.st_mtime > latest_file:
            latest_file = st.st_mtime
        if earliest_file == 0.0 or (st.st_mtime > 0 and st.st_mtime < earliest_file):
            earliest_file = st.st_mtime
        if name not in META_FILENAMES and not name.startswith('.'):
            has_live_output = True
            if st.st_mtime > live_output_mtime:
                live_output_mtime = st.st_mtime
            if st.st_size >= live_output_bytes:
                live_output_bytes = st.st_size
                live_output_name = name

    # Always check canonical status/output files first regardless of NAS scandir ordering
    for pname in (
        'manifest.json', 'metrics.json', 'result.json', 'eval_results.json', 'summary.json',
        'trainer_state.json', 'logging.jsonl', 'state.sqlite',
        'predictions.schema-v2.jsonl.gz', 'predictions.jsonl.gz', 'predictions.jsonl',
    ):
        fp = directory / pname
        try:
            if fp.is_file():
                _record_file(pname, fp.stat(), pname)
        except OSError:
            pass

    try:
        with os.scandir(directory) as it:
            subdirs = []
            for entry in it:
                if count >= max_entries:
                    break
                if entry.name.startswith('.DS_Store') or entry.name in EXCLUDED_DIRS:
                    continue
                count += 1
                try:
                    if entry.is_file(follow_symlinks=False):
                        _record_file(entry.name, entry.stat(follow_symlinks=False), entry.name)
                    elif entry.is_dir(follow_symlinks=False) and len(subdirs) < 32:
                        subdirs.append(entry)
                except OSError:
                    continue
            for sub_dir in subdirs:
                if count >= max_entries:
                    break
                try:
                    with os.scandir(sub_dir.path) as sub_it:
                        for sub in sub_it:
                            if count >= max_entries:
                                break
                            if sub.name.startswith('.DS_Store') or sub.name in EXCLUDED_DIRS:
                                continue
                            count += 1
                            try:
                                if sub.is_file(follow_symlinks=False):
                                    _record_file(sub.name, sub.stat(follow_symlinks=False), f'{sub_dir.name}/{sub.name}')
                            except OSError:
                                pass
                except OSError:
                    continue
    except OSError:
        pass

    fallback_dir_mtime = 0.0
    if file_count == 0:
        try:
            fallback_dir_mtime = directory.stat().st_mtime
        except OSError:
            fallback_dir_mtime = 0.0

    return {
        'latest_mtime': latest_file or fallback_dir_mtime,
        'earliest_mtime': earliest_file,
        'file_count': file_count,
        'has_live_output': has_live_output,
        'live_output_bytes': live_output_bytes,
        'live_output_name': live_output_name,
        'live_output_mtime': live_output_mtime,
    }


def _latest_mtime_in_dir(directory, max_entries=96):
    return _dir_file_stats(directory, max_entries=max_entries)['latest_mtime']


def _infer_owner_and_context(root_path, sample_paths, authority_doc=None):
    owner = ''
    exp_hint = ''
    if isinstance(authority_doc, dict):
        ident = authority_doc.get('identity')
        if isinstance(ident, dict):
            for k in ('owner', 'user', 'username', 'author', 'profile', 'name'):
                if isinstance(ident.get(k), str) and ident[k].strip():
                    owner = ident[k].strip()
                    break
        elif isinstance(ident, str) and ident.strip():
            owner = ident.strip()
    for p in [str(root_path), *sample_paths]:
        if not isinstance(p, str):
            continue
        m = _NAS_OWNER_RE.search(p)
        if m:
            cand = m.group(1)
            if not owner and cand not in ('data', 'shared', 'common', 'public', 'models', 'datasets'):
                owner = cand
            after = p[m.end():].strip('/')
            parts = [seg for seg in after.split('/') if seg]
            if parts and '.' in parts[-1] and not parts[-1].startswith('202'):
                parts = parts[:-1]
            if len(parts) >= 2 and not exp_hint:
                exp_hint = ' / '.join(parts[:3])
    return owner, exp_hint


def _stage_family(name):
    low = name.lower()
    m = re.match(r'^([a-z0-9_]+?)(?:[-_.]v\d+|[-_.]r\d+|[-_.]attempt\d+)$', low)
    base = m.group(1) if m else low
    for known in ('smoke', 'full', 'acquire', 'prepare', 'train', 'prediction', 'infer', 'scoring', 'eval', 'test'):
        if base == known or base.startswith(known + '_') or base.startswith(known + '-'):
            return known
    return base


def _version_rank(name):
    m = re.search(r'(?:^|[-_.])v(\d+)$', name.lower())
    return int(m.group(1)) if m else 1


def _extract_numeric_metrics(doc):
    if not isinstance(doc, dict):
        return {}
    out = {}
    sources = [doc]
    for sub_key in ('metrics', 'scores', 'eval', 'results', 'summary'):
        if isinstance(doc.get(sub_key), dict):
            sources.append(doc[sub_key])
    for src in sources:
        for k, v in src.items():
            if type(v) in (int, float) and math.isfinite(v) and k not in ('schema_version', 'version', 'revision', 'seed', 'epoch', 'step', 'global_step'):
                out.setdefault(k, round(float(v), 6))
    return out


def _extract_paths_and_rows(doc, fallback_dir=None):
    if not isinstance(doc, dict):
        return '', '', None
    output_path = ''
    for k in ('output', 'output_path', 'result_path', 'predictions_path', 'artifact_path', 'checkpoint', 'model_path'):
        val = doc.get(k)
        if isinstance(val, str) and val.strip():
            output_path = val.strip()
            break
    input_path = ''
    for k in ('input', 'input_path', 'dataset', 'dataset_path', 'source_path'):
        val = doc.get(k)
        if isinstance(val, str) and val.strip():
            input_path = val.strip()
            break
    row_count = None
    for k in ('row_count', 'num_samples', 'sample_count', 'total_rows', 'num_examples', 'count'):
        val = doc.get(k)
        if type(val) is int and val >= 0:
            row_count = val
            break
    if not output_path and fallback_dir is not None:
        for cand in ('predictions.schema-v2.jsonl.gz', 'predictions.jsonl.gz', 'predictions.jsonl', 'model.safetensors'):
            cp = fallback_dir / cand
            if cp.is_file():
                output_path = str(cp)
                break
    return output_path, input_path, row_count


def _inspect_stage_dir(stage_dir, now, stall_seconds):
    mf_path = stage_dir / 'manifest.json'
    metrics_path = next((stage_dir / n for n in ('metrics.json', 'result.json', 'eval_results.json', 'summary.json') if (stage_dir / n).is_file()), None)
    sqlite_path = stage_dir / 'state.sqlite'
    stats = _dir_file_stats(stage_dir)
    latest_mtime = stats['latest_mtime']
    earliest_mtime = stats['earliest_mtime']

    manifest = _safe_read_json(mf_path) if mf_path.is_file() else None
    metrics_doc = _safe_read_json(metrics_path) if metrics_path else None
    has_done_marker = (stage_dir / '_SUCCESS').is_file() or (stage_dir / 'DONE').is_file()

    if manifest is not None or metrics_doc is not None:
        doc = manifest if manifest is not None else metrics_doc
        done_file = mf_path if manifest is not None else metrics_path
        try:
            completed_at = done_file.stat().st_mtime
        except OSError:
            completed_at = latest_mtime
        doc_status = str(doc.get('status') or '').strip().lower() if isinstance(doc, dict) else ''
        doc_err = doc.get('error') if isinstance(doc, dict) else None
        if doc_status in ('failed', 'error', 'fault', 'crashed', 'aborted') or (isinstance(doc_err, str) and doc_err.strip()):
            return {
                'name': stage_dir.name,
                'family': _stage_family(stage_dir.name),
                'version': _version_rank(stage_dir.name),
                'status': 'failed',
                'issue': _scrub_sensitive_text(str(doc_err or f'manifest 状态为 {doc_status}'))[:180],
                'idle_seconds': round(max(0.0, now - latest_mtime)) if latest_mtime else 0,
                'started_at': earliest_mtime or latest_mtime,
                'completed_at': None,
                'duration_seconds': None,
                'updated_at': latest_mtime,
                'row_count': None,
                'output_path': '',
                'input_path': '',
                'valid_rate': None,
                'format_counts': {},
                'error_counts': {},
                'metrics': {},
                'has_live_output': stats['has_live_output'],
                'live_output_bytes': stats['live_output_bytes'],
                'sample_paths': [],
            }

        output_path, input_path, row_count = _extract_paths_and_rows(doc, fallback_dir=stage_dir)
        fmt_counts = doc.get('response_format_counts') if isinstance(doc, dict) and isinstance(doc.get('response_format_counts'), dict) else {}
        err_counts = doc.get('infer_error_distribution') if isinstance(doc, dict) and isinstance(doc.get('infer_error_distribution'), dict) else {}
        clean_fmt = {str(k): int(v) for k, v in fmt_counts.items() if type(v) in (int, float)}
        clean_err = {str(k): int(v) for k, v in err_counts.items() if type(v) in (int, float)}
        fmt_sum = sum(clean_fmt.values())
        stage_valid_rate = round(clean_fmt.get('valid', 0) / fmt_sum, 4) if fmt_sum > 0 and 'valid' in clean_fmt else None
        metrics = _extract_numeric_metrics(metrics_doc or manifest or {})

        has_strong_completion = (
            has_done_marker
            or doc_status in ('done', 'completed', 'success', 'succeeded', 'finished')
            or row_count is not None
            or bool(clean_fmt)
            or bool(clean_err)
            or bool(metrics)
        )
        live_mt = stats.get('live_output_mtime') or 0.0
        still_writing_after_manifest = bool(
            not has_done_marker
            and doc_status not in ('done', 'completed', 'success', 'succeeded', 'finished')
            and live_mt > (completed_at + 2.0)
            and (now - live_mt) <= stall_seconds
        )
        startup_placeholder_manifest = bool(
            not has_strong_completion
            and doc_status in ('', 'running', 'started', 'pending', 'in_progress', 'initializing')
        )

        if has_strong_completion and not still_writing_after_manifest and not startup_placeholder_manifest:
            sample_paths = [p for p in (input_path, output_path) if p]
            started_at = earliest_mtime if (earliest_mtime and completed_at and earliest_mtime < completed_at - 1) else None
            duration_seconds = round(completed_at - started_at) if started_at else None
            return {
                'name': stage_dir.name,
                'family': _stage_family(stage_dir.name),
                'version': _version_rank(stage_dir.name),
                'status': 'completed',
                'row_count': row_count,
                'output_path': output_path,
                'input_path': input_path,
                'valid_rate': stage_valid_rate,
                'format_counts': clean_fmt,
                'error_counts': clean_err,
                'metrics': metrics,
                'started_at': started_at,
                'completed_at': completed_at,
                'duration_seconds': duration_seconds,
                'updated_at': completed_at or latest_mtime,
                'has_live_output': stats['has_live_output'],
                'live_output_bytes': stats['live_output_bytes'],
                'sample_paths': sample_paths,
            }

    has_sqlite = sqlite_path.is_file()
    has_live_output = stats['has_live_output']
    has_state_subdir = (stage_dir / 'state').is_dir()

    if has_sqlite or has_live_output or manifest is not None:
        idle = max(0.0, now - latest_mtime) if latest_mtime else 0.0
        is_stalled = bool(latest_mtime and idle > stall_seconds)
        start_ts = earliest_mtime or latest_mtime
        return {
            'name': stage_dir.name,
            'family': _stage_family(stage_dir.name),
            'version': _version_rank(stage_dir.name),
            'status': 'stalled' if is_stalled else 'running',
            'idle_seconds': round(idle),
            'elapsed_seconds': round(max(0.0, now - start_ts)) if start_ts else 0,
            'started_at': start_ts,
            'completed_at': None,
            'duration_seconds': None,
            'updated_at': latest_mtime,
            'row_count': None,
            'output_path': '',
            'input_path': '',
            'valid_rate': None,
            'format_counts': {},
            'error_counts': {},
            'metrics': {},
            'has_sqlite': has_sqlite,
            'has_live_output': has_live_output,
            'live_output_bytes': stats['live_output_bytes'],
            'live_output_name': stats['live_output_name'],
            'sample_paths': [],
        }

    # Partial state folder (e.g. state/skip_keys.txt created, waiting for model load or state.sqlite)
    if has_state_subdir and stats['file_count'] > 0:
        idle = max(0.0, now - latest_mtime) if latest_mtime else 0.0
        init_grace = max(600.0, min(stall_seconds * 0.5, 1200.0)) if stall_seconds >= 1200.0 else max(180.0, stall_seconds * 0.5)
        status = 'incomplete' if (not latest_mtime or idle > init_grace) else 'running'
        start_ts = earliest_mtime or latest_mtime
        return {
            'name': stage_dir.name,
            'family': _stage_family(stage_dir.name),
            'version': _version_rank(stage_dir.name),
            'status': status,
            'issue': '仅创建了 state 子目录文件（如 skip_keys.txt），缺少 state.sqlite 与输出产物，疑似启动中断',
            'idle_seconds': round(idle),
            'elapsed_seconds': round(max(0.0, now - start_ts)) if start_ts else 0,
            'started_at': start_ts,
            'completed_at': None,
            'duration_seconds': None,
            'updated_at': latest_mtime,
            'row_count': None,
            'output_path': '',
            'input_path': '',
            'valid_rate': None,
            'format_counts': {},
            'error_counts': {},
            'metrics': {},
            'has_sqlite': False,
            'has_live_output': False,
            'live_output_bytes': 0,
            'sample_paths': [],
        }

    return {
        'name': stage_dir.name,
        'family': _stage_family(stage_dir.name),
        'version': _version_rank(stage_dir.name),
        'status': 'pending',
        'started_at': None,
        'completed_at': None,
        'duration_seconds': None,
        'updated_at': latest_mtime,
        'row_count': None,
        'output_path': '',
        'input_path': '',
        'valid_rate': None,
        'format_counts': {},
        'error_counts': {},
        'metrics': {},
        'has_live_output': False,
        'live_output_bytes': 0,
        'sample_paths': [],
    }


def _looks_like_stage_subdir(d):
    if (d / 'manifest.json').is_file() or (d / 'state.sqlite').is_file() or (d / 'metrics.json').is_file() or (d / 'result.json').is_file():
        return True
    fam = _stage_family(d.name)
    if fam in ('smoke', 'full', 'train', 'infer', 'prediction', 'scoring', 'eval') and (d / 'state').is_dir():
        return True
    return False


def _shard_group_prefix(name):
    m = re.match(r'^([a-zA-Z]+)-20\d{6}\b', name)
    if m:
        return 'dated:' + m.group(1).lower()
    return name.split('-', 1)[0].lower()


def _inspect_batch_shards(root, child_dirs, now, stall_seconds, authority_doc=None, prev_shard_cache=None):
    shards = []
    next_shard_cache = {}
    all_families = []
    seen_families = set()
    sample_paths = []
    latest_activity = 0.0
    agg_format = {}
    agg_errors = {}
    anomalies = []

    for shard_dir in child_dirs:
        sub_dirs = []
        sub_sigs = []
        try:
            sh_st = shard_dir.stat()
            for e in sorted(os.scandir(shard_dir), key=lambda x: x.name):
                if e.is_dir(follow_symlinks=False) and e.name not in EXCLUDED_DIRS and e.name != 'state':
                    sub_dirs.append(Path(e.path))
                    est = e.stat(follow_symlinks=False)
                    sub_sigs.append((e.name, round(est.st_mtime, 3), est.st_size))
            sh_sig = (round(sh_st.st_mtime, 3), sh_st.st_size, tuple(sub_sigs))
        except OSError:
            continue
        cached_sh = prev_shard_cache.get(shard_dir.name) if isinstance(prev_shard_cache, dict) else None
        if cached_sh and cached_sh.get('sig') == sh_sig:
            by_family = copy.deepcopy(cached_sh['stages'])
            for fam in by_family:
                if fam not in seen_families:
                    seen_families.add(fam)
                    all_families.append(fam)
            up_at = cached_sh['updated_at']
            if up_at > latest_activity:
                latest_activity = up_at
            sample_paths.extend(cached_sh.get('sample_paths') or [])
            shards.append({
                'name': shard_dir.name,
                'stages': by_family,
                'first_started_at': cached_sh['first_started_at'],
                'updated_at': up_at,
                '_sig': sh_sig,
                '_samples': cached_sh.get('sample_paths') or [],
            })
            continue

        stage_attempts = [_inspect_stage_dir(sd, now, stall_seconds) for sd in sub_dirs if _looks_like_stage_subdir(sd)]
        if not stage_attempts and _looks_like_stage_subdir(shard_dir):
            direct = _inspect_stage_dir(shard_dir, now, stall_seconds)
            direct['family'] = 'main'
            stage_attempts = [direct]
        if not stage_attempts:
            continue

        by_family = {}
        earliest_shard_ts = 0.0
        sh_samples = []
        for att in sorted(stage_attempts, key=lambda a: (a['version'], a['name'])):
            fam = att['family']
            if fam not in seen_families:
                seen_families.add(fam)
                all_families.append(fam)
            prev = by_family.get(fam)
            attempts_count = (prev['attempts'] + 1) if prev else 1
            prior_zero = bool(prev and (prev.get('prior_zero') or prev.get('row_count') == 0))
            history = list(prev.get('attempt_history') or []) if prev else []
            history.append({
                'name': att['name'],
                'version': att['version'],
                'status': att['status'],
                'row_count': att.get('row_count'),
                'started_at': att.get('started_at'),
                'completed_at': att.get('completed_at'),
                'updated_at': att.get('updated_at'),
            })
            merged = dict(att, attempts=attempts_count, prior_zero=prior_zero, attempt_history=history)
            by_family[fam] = merged
            for cand_ts in (att.get('started_at'), att.get('completed_at'), att.get('updated_at')):
                if cand_ts and (earliest_shard_ts == 0.0 or cand_ts < earliest_shard_ts):
                    earliest_shard_ts = cand_ts
            if att['updated_at'] > latest_activity:
                latest_activity = att['updated_at']
            sh_samples.extend(att.get('sample_paths') or [])
        sample_paths.extend(sh_samples)

        up_at = max((s['updated_at'] for s in by_family.values()), default=0.0)
        shards.append({
            'name': shard_dir.name,
            'stages': by_family,
            'first_started_at': earliest_shard_ts,
            'updated_at': up_at,
            '_sig': sh_sig,
            '_samples': sh_samples[:4],
        })

    if not shards:
        return None

    all_families.sort(key=lambda f: (STAGE_ORDER.index(f) if f in STAGE_ORDER else 50, f))
    primary_family = 'full' if 'full' in seen_families else all_families[-1]
    for sh in shards:
        p_st = sh['stages'].get(primary_family)
        if p_st and p_st['status'] == 'completed' and all(s['status'] == 'completed' for s in sh['stages'].values()):
            next_shard_cache[sh['name']] = {
                'sig': sh['_sig'],
                'stages': copy.deepcopy(sh['stages']),
                'first_started_at': sh['first_started_at'],
                'updated_at': sh['updated_at'],
                'sample_paths': sh['_samples'],
            }

    # Calibrate expected stage runtime from completed primary siblings (e.g. 200k full-v1 takes ~3.5h while state.sqlite sits untouched until completion)
    completed_durations = sorted(
        sh['stages'][primary_family]['duration_seconds']
        for sh in shards
        if primary_family in sh['stages']
        and sh['stages'][primary_family]['status'] == 'completed'
        and sh['stages'][primary_family].get('duration_seconds')
    )
    ref_duration = completed_durations[len(completed_durations) // 2] if completed_durations else 0
    metadata_only_stall = max(stall_seconds, min(12 * 3600.0, ref_duration * 1.25)) if ref_duration else stall_seconds

    for sh in shards:
        for fam, st in sh['stages'].items():
            if st['status'] in ('running', 'stalled') and not st.get('has_live_output'):
                eff = metadata_only_stall if fam == primary_family else stall_seconds
                idle = st.get('idle_seconds') or 0
                st['status'] = 'stalled' if (st.get('updated_at') and idle > eff) else 'running'

    # Detect dated series gaps (e.g. 1101/1102 started, 1103 only did smoke, 1105..1112 started)
    max_started_idx_by_prefix = {}
    for idx, sh in enumerate(shards):
        pst = sh['stages'].get(primary_family)
        if pst and pst['status'] != 'pending':
            pref = _shard_group_prefix(sh['name'])
            if pref.startswith('dated:'):
                max_started_idx_by_prefix[pref] = idx

    stage_summary = {}
    for fam in all_families:
        counts = {'completed': 0, 'running': 0, 'stalled': 0, 'incomplete': 0, 'pending': 0, 'rows': 0, 'retried': 0}
        for sh in shards:
            st = sh['stages'].get(fam)
            status = st['status'] if st else 'pending'
            counts[status] = counts.get(status, 0) + 1
            if st:
                if st.get('attempts', 1) > 1:
                    counts['retried'] += 1
                if type(st.get('row_count')) is int:
                    counts['rows'] += st['row_count']
                if fam == primary_family and st['status'] == 'completed':
                    for k, v in (st.get('format_counts') or {}).items():
                        agg_format[k] = agg_format.get(k, 0) + v
                    for k, v in (st.get('error_counts') or {}).items():
                        agg_errors[k] = agg_errors.get(k, 0) + v
                if st['status'] == 'completed' and st.get('row_count') == 0:
                    anomalies.append({'kind': 'zero_rows', 'shard': sh['name'], 'stage': st['name'], 'message': f"{sh['name']} / {st['name']} 产出行数为 0"})
        stage_summary[fam] = counts

    # Identify completion wave ("最新完成")
    completed_primary_times = [
        sh['stages'][primary_family]['completed_at']
        for sh in shards
        if primary_family in sh['stages']
        and sh['stages'][primary_family]['status'] == 'completed'
        and sh['stages'][primary_family].get('completed_at')
    ]
    newest_completed_at = max(completed_primary_times) if completed_primary_times else 0.0

    shard_rows = []
    recent_completions = []
    failed_shards = []
    incomplete_shards = []
    stalled_shards = []
    running_shards = []
    waiting_primary_shards = []
    skipped_shards = []

    for idx, sh in enumerate(shards):
        p_st = sh['stages'].get(primary_family)
        smoke_st = sh['stages'].get('smoke')
        pref = _shard_group_prefix(sh['name'])
        is_skipped_dated = bool(
            (not p_st or p_st['status'] == 'pending')
            and smoke_st and smoke_st['status'] == 'completed'
            and pref in max_started_idx_by_prefix
            and idx < max_started_idx_by_prefix[pref]
        )

        if any(s['status'] == 'failed' for s in sh['stages'].values()):
            row_status = 'failed'
            failed_shards.append(sh['name'])
        elif any(s['status'] == 'incomplete' for s in sh['stages'].values()):
            row_status = 'incomplete'
            incomplete_shards.append(sh['name'])
        elif any(s['status'] == 'stalled' for s in sh['stages'].values()):
            row_status = 'stalled'
            stalled_shards.append(sh['name'])
        elif any(s['status'] == 'running' for s in sh['stages'].values()):
            row_status = 'running'
            running_shards.append(sh['name'])
        elif p_st and p_st['status'] == 'completed':
            row_status = 'completed'
        elif any(s['status'] == 'completed' for fam, s in sh['stages'].items() if fam != primary_family):
            row_status = 'waiting_primary'
            waiting_primary_shards.append(sh['name'])
            if is_skipped_dated:
                skipped_shards.append(sh['name'])
        else:
            row_status = 'pending'

        comp_at = p_st.get('completed_at') if (p_st and p_st['status'] == 'completed') else None
        is_latest = bool(comp_at and newest_completed_at and (newest_completed_at - comp_at) <= LATEST_WAVE_WINDOW_SECONDS)
        out_path = p_st.get('output_path', '') if (p_st and p_st['status'] == 'completed') else ''
        in_path = p_st.get('input_path', '') if (p_st and p_st['status'] == 'completed') else ''
        p_rows = p_st.get('row_count') if (p_st and p_st['status'] == 'completed') else None
        smoke_rows = smoke_st.get('row_count') if (smoke_st and smoke_st['status'] == 'completed') else None
        dur_str = _fmt_duration(p_st.get('duration_seconds')) if p_st else ''

        # Human-centric 1-line diagnosis for this task
        if row_status == 'completed':
            bits = [f"{p_st['name']} 已完成"]
            if p_rows is not None:
                bits.append(f"{p_rows:,} 条")
            if dur_str:
                bits.append(f"耗时 {dur_str}")
            if is_latest:
                bits.append('最新完成')
            status_detail = ' · '.join(bits)
        elif row_status == 'failed':
            bad = next(s for s in sh['stages'].values() if s['status'] == 'failed')
            status_detail = f"{bad['name']} 执行失败：{bad.get('issue') or 'manifest 标记错误'}"
        elif row_status == 'incomplete':
            bad = next(s for s in sh['stages'].values() if s['status'] == 'incomplete')
            status_detail = f"{bad['name']} 启动异常：仅生成 state 子目录，缺少 state.sqlite 与输出文件"
        elif row_status == 'stalled':
            st_s = next(s for s in sh['stages'].values() if s['status'] == 'stalled')
            idle_str = _fmt_duration(st_s.get('idle_seconds'))
            ref_note = f"（已超参考耗时 {_fmt_duration(ref_duration)}）" if ref_duration and st_s.get('family') == primary_family else ''
            status_detail = f"{st_s['name']} 距今 {idle_str} 无文件更新{ref_note}"
        elif row_status == 'running':
            rn_s = next(s for s in sh['stages'].values() if s['status'] == 'running')
            run_sec = rn_s.get('elapsed_seconds')
            if run_sec is None and rn_s.get('started_at'):
                run_sec = max(0.0, now - rn_s['started_at'])
            elapsed = _fmt_duration(run_sec)
            idle_bit = _fmt_duration(rn_s.get('idle_seconds'))
            fresh_note = f" · 最近写入 {idle_bit}前" if idle_bit else ' · 正在写入'
            live_mb = f" · 已写 {rn_s['live_output_bytes'] / (1024 * 1024):.1f} MB" if rn_s.get('live_output_bytes') else ''
            ref_note = f"（参考总耗时 {_fmt_duration(ref_duration)}）" if ref_duration else ''
            status_detail = f"{rn_s['name']} 进行中：已运行 {elapsed or '<1m'}{fresh_note}{live_mb}{ref_note}"
        elif row_status == 'waiting_primary':
            done_prev = [s for f, s in sh['stages'].items() if f != primary_family and s['status'] == 'completed']
            prev_s = done_prev[-1] if done_prev else None
            retry_note = f"（{prev_s['name']} 重试修复，v1 曾产出 0 条）" if prev_s and prev_s.get('prior_zero') else ''
            prev_rows = f"（{prev_s['row_count']:,} 条）" if prev_s and type(prev_s.get('row_count')) is int else ''
            skip_note = '，后续编号分片已启动全量，疑似漏跑/跳号' if is_skipped_dated else f'，全量 {primary_family} 尚未启动'
            status_detail = f"仅完成 {prev_s['name'] if prev_s else '前置阶段'}{prev_rows}{retry_note}{skip_note}"
        else:
            status_detail = '尚未开始'

        row_obj = {
            'name': sh['name'],
            'status': row_status,
            'status_label': STATUS_LABELS.get(row_status, row_status),
            'status_detail': status_detail,
            'is_latest_completion': is_latest,
            'is_skipped_hint': is_skipped_dated,
            'row_count': p_rows,
            'smoke_row_count': smoke_rows,
            'output_path': out_path,
            'input_path': in_path,
            'valid_rate': p_st.get('valid_rate') if p_st else None,
            'started_at': p_st.get('started_at') if p_st else None,
            'first_started_at': sh.get('first_started_at') or sh['updated_at'],
            'completed_at': comp_at,
            'duration_seconds': p_st.get('duration_seconds') if p_st else None,
            'updated_at': sh['updated_at'],
            'stages': {
                fam: {
                    'name': sh['stages'][fam]['name'],
                    'status': sh['stages'][fam]['status'],
                    'row_count': sh['stages'][fam].get('row_count'),
                    'output_path': sh['stages'][fam].get('output_path', ''),
                    'input_path': sh['stages'][fam].get('input_path', ''),
                    'attempts': sh['stages'][fam].get('attempts', 1),
                    'prior_zero': sh['stages'][fam].get('prior_zero', False),
                    'attempt_history': sh['stages'][fam].get('attempt_history', []),
                    'idle_seconds': sh['stages'][fam].get('idle_seconds'),
                    'elapsed_seconds': sh['stages'][fam].get('elapsed_seconds'),
                    'started_at': sh['stages'][fam].get('started_at'),
                    'completed_at': sh['stages'][fam].get('completed_at'),
                    'duration_seconds': sh['stages'][fam].get('duration_seconds'),
                    'updated_at': sh['stages'][fam].get('updated_at'),
                } if fam in sh['stages'] else {'name': fam, 'status': 'pending'}
                for fam in all_families
            },
        }
        shard_rows.append(row_obj)
        if row_status == 'completed':
            recent_completions.append({
                'name': sh['name'],
                'stage': p_st['name'],
                'row_count': p_rows,
                'output_path': out_path,
                'input_path': in_path,
                'valid_rate': p_st.get('valid_rate'),
                'completed_at': comp_at,
                'completed_at_text': _fmt_ts(comp_at),
                'duration_seconds': p_st.get('duration_seconds'),
                'is_latest_wave': is_latest,
            })

    recent_completions.sort(key=lambda r: (r.get('completed_at') or 0.0, r['name']), reverse=True)
    latest_completion = recent_completions[0] if recent_completions else None

    # Order anomalies by real operational urgency!
    if failed_shards:
        anomalies.insert(0, {
            'kind': 'stage_failed',
            'shards': failed_shards,
            'message': f"{len(failed_shards)} 个任务执行失败（{', '.join(failed_shards[:4])}）",
        })
    if incomplete_shards:
        anomalies.insert(0 if not failed_shards else 1, {
            'kind': 'incomplete_init',
            'shards': incomplete_shards,
            'message': f"{len(incomplete_shards)} 个任务启动异常，缺少 state.sqlite（{', '.join(incomplete_shards[:4])}）",
        })
    if stalled_shards:
        anomalies.append({
            'kind': 'stalled',
            'shards': stalled_shards,
            'message': f"{len(stalled_shards)} 个进行中任务超过预期耗时无文件更新（{', '.join(stalled_shards[:4])}{'…' if len(stalled_shards) > 4 else ''}）",
        })
    if waiting_primary_shards:
        skip_bit = f"；其中 {', '.join(skipped_shards[:3])} 在后续编号已启动情况下疑被跳过" if skipped_shards else ''
        anomalies.append({
            'kind': 'waiting_primary',
            'shards': waiting_primary_shards,
            'skipped_shards': skipped_shards,
            'message': f"{len(waiting_primary_shards)} 个任务仅完成冒烟、尚未启动全量 {primary_family}（{', '.join(waiting_primary_shards[:4])}{'…' if len(waiting_primary_shards) > 4 else ''}）{skip_bit}",
        })

    fmt_total = sum(agg_format.values())
    valid_count = agg_format.get('valid', 0)
    valid_rate = round(valid_count / fmt_total, 4) if fmt_total > 0 else None
    if fmt_total > 0 and 'valid' in agg_format and valid_rate < 0.85:
        top_issue = max(((k, v) for k, v in agg_format.items() if k != 'valid'), key=lambda kv: kv[1], default=(None, 0))
        if top_issue[0]:
            pct = round(top_issue[1] / fmt_total * 100, 1)
            anomalies.append({
                'kind': 'format_fallback',
                'metric': top_issue[0],
                'rate': round(top_issue[1] / fmt_total, 4),
                'message': f"格式回退提醒：{top_issue[0]} 占比 {pct}%（valid {round(valid_rate * 100, 1)}%）",
            })
    non_none_errors = {k: v for k, v in agg_errors.items() if k.lower() not in ('none', 'ok', '0') and v > 0}
    if non_none_errors:
        err_desc = ', '.join(f'{k}={v}' for k, v in sorted(non_none_errors.items()))
        anomalies.append({'kind': 'infer_errors', 'errors': non_none_errors, 'message': f'推理错误统计（非 none）：{err_desc}'})

    prim = stage_summary[primary_family]
    shard_total = len(shards)
    if prim['completed'] == shard_total and all(stage_summary[f]['completed'] == shard_total for f in all_families):
        overall_status = 'completed'
    elif running_shards:
        overall_status = 'running'
    elif failed_shards:
        overall_status = 'failed'
    elif stalled_shards or incomplete_shards:
        overall_status = 'stalled'
    else:
        overall_status = 'running' if any(stage_summary[f]['completed'] > 0 for f in all_families) else 'pending'

    completion_ratio = round(prim['completed'] / shard_total, 4) if shard_total else 0.0
    owner, exp_hint = _infer_owner_and_context(root, sample_paths, authority_doc)

    # User-centric health summary answering "啥进度了，任务们状态正常吗"
    health_counts = {
        'total': shard_total,
        'completed': prim['completed'],
        'running': len(running_shards),
        'stalled': len(stalled_shards),
        'incomplete': len(incomplete_shards) + len(failed_shards),
        'failed': len(failed_shards),
        'waiting_primary': len(waiting_primary_shards),
        'pending': sum(1 for r in shard_rows if r['status'] == 'pending'),
    }
    has_urgent = bool(failed_shards or incomplete_shards or stalled_shards or skipped_shards)
    health_status = 'completed' if overall_status == 'completed' else ('attention' if (has_urgent or waiting_primary_shards) else 'healthy')
    health_bits = [f"{primary_family} {prim['completed']}/{shard_total} 完成（{prim['rows']:,} 条）"]
    if running_shards:
        health_bits.append(f"{len(running_shards)} 项进行中")
    if failed_shards:
        health_bits.append(f"{len(failed_shards)} 项执行失败")
    if incomplete_shards:
        health_bits.append(f"{len(incomplete_shards)} 项启动异常")
    if stalled_shards:
        health_bits.append(f"{len(stalled_shards)} 项疑似超时/停滞")
    if waiting_primary_shards:
        health_bits.append(f"{len(waiting_primary_shards)} 项仅完冒烟未起全量")

    health = {
        'status': health_status,
        'normal': not has_urgent,
        'summary': ' · '.join(health_bits),
        'counts': health_counts,
        'reference_duration_seconds': ref_duration or None,
    }

    stage_parts = [f"{fam} {stage_summary[fam]['completed']}/{shard_total}" for fam in all_families]
    headline = ' · '.join(stage_parts)
    if prim['rows']:
        headline += f" · 已产出 {prim['rows']:,} 条"
    if running_shards:
        headline += f" · {len(running_shards)} 进行中"
    if incomplete_shards:
        headline += f" · {len(incomplete_shards)} 启动异常"
    if stalled_shards:
        headline += f" · {len(stalled_shards)} 疑似停滞"
    if waiting_primary_shards:
        headline += f" · {len(waiting_primary_shards)} 待起全量"

    metrics = {
        'completion_pct': round(completion_ratio * 100, 1),
        'completed_shards': prim['completed'],
        'total_shards': shard_total,
        'processed_rows': prim['rows'],
    }
    if valid_rate is not None:
        metrics['valid_rate_pct'] = round(valid_rate * 100, 2)

    research_graph = _build_batch_research_graph(shard_rows, all_families, primary_family, ref_duration)
    batch_fp = digest([(r['name'], r['status'], r.get('row_count')) for r in shard_rows])[:16]

    return {
        'mode': 'batch_shards',
        'mode_label': f'多任务批处理 ({shard_total} 项)',
        'structure_fingerprint': batch_fp,
        '_shard_cache': next_shard_cache,
        'overall_status': overall_status,
        'inferred_owner': owner,
        'inferred_title': exp_hint or root.name,
        'headline': headline,
        'health': health,
        'research_graph': research_graph,
        'latest_completion': latest_completion,
        'recent_completions': recent_completions,
        'primary_stage': primary_family,
        'stages': all_families,
        'stage_summary': stage_summary,
        'shards': shard_rows,
        'format_distribution': agg_format,
        'error_distribution': agg_errors,
        'valid_rate': valid_rate,
        'metrics': metrics,
        'series': [],
        'anomalies': anomalies,
        'last_activity_at': latest_activity or _latest_mtime_in_dir(root),
    }


def _short_ts(ts):
    if not ts:
        return ''
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime('%m/%d %H:%M')
    except (OSError, OverflowError, ValueError, TypeError):
        return ''


def _short_shard_tag(name):
    m = re.search(r'20\d{2}(\d{4})', name)
    if m:
        return m.group(1)
    return name[:14]


def _build_single_shard_lane(lane_id, sh, all_families, primary_family):
    nodes = []
    edges = []
    col = 0
    prev_node_id = None
    has_retry = False

    for fam in all_families:
        st = (sh.get('stages') or {}).get(fam) or {'name': fam, 'status': 'pending'}
        hist = st.get('attempt_history') or []
        if len(hist) > 1:
            has_retry = True
            for a_idx, att in enumerate(hist):
                nid = f'{lane_id}-{fam}-a{a_idx + 1}'
                failed_zero = att.get('status') == 'completed' and att.get('row_count') == 0
                n_status = 'failed' if failed_zero else att.get('status', 'completed')
                n_label = '空产出 0 条' if failed_zero else ('重试通过' if a_idx == len(hist) - 1 and n_status == 'completed' else STATUS_LABELS.get(n_status, n_status))
                m_txt = f"{att['row_count']:,} 条" if type(att.get('row_count')) is int else ''
                nodes.append({
                    'id': nid,
                    'col': col,
                    'stage': fam,
                    'title': att.get('name') or f'{fam}-v{a_idx + 1}',
                    'status': n_status,
                    'status_label': n_label,
                    'metric_text': m_txt,
                    'time_text': _short_ts(att.get('completed_at') or att.get('updated_at')),
                    'is_issue': failed_zero or n_status in ('failed', 'incomplete', 'stalled'),
                    'is_latest': False,
                })
                if prev_node_id is not None:
                    ekind = 'retry' if a_idx > 0 else 'normal'
                    elabel = '重试修复' if a_idx > 0 else ''
                    edges.append({'from': prev_node_id, 'to': nid, 'kind': ekind, 'label': elabel})
                prev_node_id = nid
                col += 1
            continue

        nid = f'{lane_id}-{fam}'
        raw_st = st.get('status', 'pending')
        is_unstarted_prim = (fam == primary_family and raw_st == 'pending' and sh.get('status') == 'waiting_primary')
        is_latest = bool(fam == primary_family and sh.get('is_latest_completion'))
        if is_unstarted_prim:
            n_status = 'waiting_primary'
            n_title = fam
            n_label = '疑似跳号' if sh.get('is_skipped_hint') else '断链未起'
            m_txt = '未启动'
            t_txt = ''
            is_issue = True
            ekind, elabel = 'blocked', ('跳号未起' if sh.get('is_skipped_hint') else '断链未起')
        elif raw_st == 'incomplete':
            n_status = 'incomplete'
            n_title = st.get('name') or fam
            n_label = '缺 state.sqlite'
            m_txt = '启动异常'
            t_txt = _short_ts(st.get('updated_at'))
            is_issue = True
            ekind, elabel = 'fault', '启动中断'
        elif raw_st == 'stalled':
            n_status = 'stalled'
            n_title = st.get('name') or fam
            n_label = '超时停滞'
            m_txt = f"静默 {_fmt_duration(st.get('idle_seconds'))}"
            t_txt = _short_ts(st.get('updated_at'))
            is_issue = True
            ekind, elabel = 'blocked', '超时未完'
        elif raw_st == 'running':
            n_status = 'running'
            n_title = st.get('name') or fam
            n_label = '进行中'
            m_txt = f"已跑 {_fmt_duration(st.get('elapsed_seconds')) or '<1m'}"
            t_txt = _short_ts(st.get('started_at') or st.get('updated_at'))
            is_issue = False
            ekind, elabel = 'normal', ''
        elif raw_st == 'completed':
            n_status = 'completed'
            n_title = st.get('name') or fam
            n_label = '最新完成' if is_latest else '已完成'
            m_txt = f"{st['row_count']:,} 条" if type(st.get('row_count')) is int else '完成'
            t_txt = _short_ts(st.get('completed_at') or st.get('updated_at'))
            is_issue = st.get('row_count') == 0
            ekind, elabel = 'normal', ''
        else:
            n_status = 'pending'
            n_title = fam
            n_label = '待开始'
            m_txt = ''
            t_txt = ''
            is_issue = False
            ekind, elabel = 'normal', ''

        nodes.append({
            'id': nid,
            'col': col,
            'stage': fam,
            'title': n_title,
            'status': n_status,
            'status_label': n_label,
            'metric_text': m_txt,
            'time_text': t_txt,
            'is_issue': is_issue,
            'is_latest': is_latest,
        })
        if prev_node_id is not None:
            edges.append({'from': prev_node_id, 'to': nid, 'kind': ekind, 'label': elabel})
        prev_node_id = nid
        col += 1

    has_issue = sh.get('status') in ('incomplete', 'stalled', 'waiting_primary', 'failed')
    return {
        'id': lane_id,
        'label': sh['name'],
        'sublabel': '最新完成任务' if sh.get('is_latest_completion') else (sh.get('status_label') or ''),
        'is_group': False,
        'member_count': 1,
        'task_names': [sh['name']],
        'status': sh['status'],
        'status_label': sh.get('status_label') or STATUS_LABELS.get(sh['status'], sh['status']),
        'has_issue': has_issue,
        'has_retry': has_retry,
        'is_latest': bool(sh.get('is_latest_completion')),
        'is_sota': False,
        'row_count': sh.get('row_count'),
        'output_path': sh.get('output_path', ''),
        'diagnosis': sh.get('status_detail', ''),
        'nodes': nodes,
        'edges': edges,
    }


def _build_group_cohort_lane(lane_id, members, all_families, primary_family):
    first = members[0]
    raw_pref = _shard_group_prefix(first['name']).replace('dated:', '')
    n = len(members)
    short_tags = ' / '.join(_short_shard_tag(m['name']) for m in members[:5]) + ('…' if n > 5 else '')
    nodes = []
    edges = []
    prev_id = None
    for col, fam in enumerate(all_families):
        nid = f'{lane_id}-{fam}'
        sts = [(m.get('stages') or {}).get(fam) or {'status': 'pending'} for m in members]
        st0 = sts[0]
        raw_st = st0.get('status', 'pending')
        sum_rows = sum(s['row_count'] for s in sts if type(s.get('row_count')) is int)
        has_rows = any(type(s.get('row_count')) is int for s in sts)
        times = [s.get('completed_at') or s.get('started_at') or s.get('updated_at') for s in sts if (s.get('completed_at') or s.get('started_at') or s.get('updated_at'))]
        t_txt = _short_ts(max(times)) if times else ''
        if raw_st == 'completed':
            n_label = f'{n}/{n} 完成'
            m_txt = f'{sum_rows:,} 条' if has_rows else f'{n} 项完成'
        elif raw_st == 'running':
            n_label = f'{n} 项进行中'
            elaps = [_fmt_duration(s.get('elapsed_seconds')) for s in sts if s.get('elapsed_seconds')]
            m_txt = f'已跑 ~{elaps[0]}' if elaps else f'{n} 项在途'
        else:
            n_label = f'{n} 项 {STATUS_LABELS.get(raw_st, raw_st)}'
            m_txt = ''
        nodes.append({
            'id': nid,
            'col': col,
            'stage': fam,
            'title': st0.get('name') or fam,
            'status': raw_st,
            'status_label': n_label,
            'metric_text': m_txt,
            'time_text': t_txt,
            'is_issue': False,
            'is_latest': False,
        })
        if prev_id is not None:
            edges.append({'from': prev_id, 'to': nid, 'kind': 'normal', 'label': ''})
        prev_id = nid

    total_p_rows = sum(m['row_count'] for m in members if type(m.get('row_count')) is int)
    st_word = '全部完成' if first['status'] == 'completed' else '同步运行中'
    diag = f"{n} 个同构任务 {st_word}" + (f"，累计产出 {total_p_rows:,} 条" if total_p_rows else '')
    return {
        'id': lane_id,
        'label': f"{raw_pref} 同构组 ({n} 项)",
        'sublabel': short_tags,
        'is_group': True,
        'member_count': n,
        'task_names': [m['name'] for m in members],
        'status': first['status'],
        'status_label': f"{n} 项{STATUS_LABELS.get(first['status'], first['status'])}",
        'has_issue': False,
        'has_retry': False,
        'is_latest': False,
        'is_sota': False,
        'row_count': total_p_rows if first['status'] == 'completed' else None,
        'output_path': first.get('output_path', ''),
        'diagnosis': diag,
        'nodes': nodes,
        'edges': edges,
    }


def _build_batch_research_graph(shard_rows, all_families, primary_family, ref_duration):
    if not shard_rows:
        return None

    # 1. Partition shards into Rounds (explicit round prefix if >=2 distinct rounds, else 6-hour temporal waves)
    explicit_map = {}
    for sh in shard_rows:
        rn = _explicit_round_num(sh['name'])
        if rn is not None:
            explicit_map[sh['name']] = rn

    round_buckets = []
    if len(set(explicit_map.values())) >= 2:
        by_rn = {}
        for sh in shard_rows:
            rn = explicit_map.get(sh['name'], 0)
            by_rn.setdefault(rn, []).append(sh)
        for idx, rn in enumerate(sorted(by_rn), start=1):
            round_buckets.append((idx, f'第 {rn} 轮', by_rn[rn]))
    else:
        ordered = sorted(shard_rows, key=lambda s: (s.get('first_started_at') or s.get('updated_at') or 0.0, s['name']))
        waves = []
        cur_wave = []
        prev_ts = 0.0
        for sh in ordered:
            ts = sh.get('first_started_at') or sh.get('updated_at') or 0.0
            if cur_wave and ts > 0 and prev_ts > 0 and (ts - prev_ts) > 6 * 3600:
                waves.append(cur_wave)
                cur_wave = [sh]
            else:
                cur_wave.append(sh)
            if ts > 0:
                prev_ts = ts
        if cur_wave:
            waves.append(cur_wave)
        name_order = {sh['name']: i for i, sh in enumerate(shard_rows)}
        for idx, w_members in enumerate(waves, start=1):
            w_members.sort(key=lambda s: name_order[s['name']])
            ts0 = min((m.get('first_started_at') or m.get('updated_at') or 0.0 for m in w_members), default=0.0)
            date_tag = datetime.datetime.fromtimestamp(ts0).strftime('%m/%d') if ts0 else ''
            title = f'第 {idx} 轮' + (f' · {date_tag} 批次' if date_tag else '')
            round_buckets.append((idx, title, w_members))

    graph_rounds = []
    reference_lane_id = ''
    fallback_ref_id = ''
    round_issue_notes = []

    for r_idx, r_title, members in round_buckets:
        rid = f'round-{r_idx}'
        expanded_lanes = [
            _build_single_shard_lane(f'{rid}-exp-{i + 1}', sh, all_families, primary_family)
            for i, sh in enumerate(members)
        ]

        # Smart grouping: NEVER group any task with issues, retries, or latest completion!
        grouped_lanes = []
        healthy_pools = {}
        healthy_order = []
        for sh in members:
            has_retry = any(((sh.get('stages') or {}).get(f) or {}).get('attempts', 1) > 1 for f in all_families)
            must_isolate = (
                sh['status'] in ('incomplete', 'stalled', 'waiting_primary', 'failed')
                or sh.get('is_latest_completion')
                or has_retry
            )
            if must_isolate:
                healthy_order.append(('single', sh))
            else:
                key = (_shard_group_prefix(sh['name']), sh['status'], tuple(((sh.get('stages') or {}).get(f) or {}).get('status', 'pending') for f in all_families))
                if key not in healthy_pools:
                    healthy_pools[key] = []
                    healthy_order.append(('pool', key))
                healthy_pools[key].append(sh)

        l_counter = 0
        for kind_tag, payload in healthy_order:
            l_counter += 1
            lid = f'{rid}-lane-{l_counter}'
            if kind_tag == 'single':
                lane = _build_single_shard_lane(lid, payload, all_families, primary_family)
            else:
                pool_members = healthy_pools[payload]
                if len(pool_members) >= 2:
                    lane = _build_group_cohort_lane(lid, pool_members, all_families, primary_family)
                else:
                    lane = _build_single_shard_lane(lid, pool_members[0], all_families, primary_family)
            grouped_lanes.append(lane)
            if lane['status'] == 'completed' and not lane['has_issue']:
                if lane.get('is_latest'):
                    reference_lane_id = lane['id']
                elif not fallback_ref_id:
                    fallback_ref_id = lane['id']

        def _lane_rank(ln):
            if ln['status'] == 'completed' and not ln['has_issue']:
                return (0 if ln.get('is_latest') else 1, ln['label'])
            if ln['status'] == 'incomplete':
                return (2, ln['label'])
            if ln['status'] == 'stalled':
                return (3, ln['label'])
            if ln['status'] == 'waiting_primary':
                return (4 if ln.get('has_retry') else 5, ln['label'])
            if ln['status'] == 'running':
                return (6, ln['label'])
            return (7, ln['label'])

        grouped_lanes.sort(key=_lane_rank)

        done_cnt = sum(1 for m in members if m['status'] == 'completed')
        run_cnt = sum(1 for m in members if m['status'] == 'running')
        inc_cnt = sum(1 for m in members if m['status'] == 'incomplete')
        stall_cnt = sum(1 for m in members if m['status'] == 'stalled')
        wait_cnt = sum(1 for m in members if m['status'] == 'waiting_primary')
        retry_cnt = sum(1 for m in members if any(((m.get('stages') or {}).get(f) or {}).get('attempts', 1) > 1 for f in all_families))
        round_rows = sum(m['row_count'] for m in members if type(m.get('row_count')) is int)

        issue_bits = []
        if inc_cnt:
            issue_bits.append(f'{inc_cnt} 启动异常')
        if stall_cnt:
            issue_bits.append(f'{stall_cnt} 超时停滞')
        if wait_cnt:
            issue_bits.append(f'{wait_cnt} 断链未起')
        if retry_cnt and not (inc_cnt or stall_cnt or wait_cnt):
            issue_bits.append(f'{retry_cnt} 曾重试修复')

        has_issue = bool(inc_cnt or stall_cnt or wait_cnt)
        if has_issue:
            r_status = 'attention'
            badge_text = ('🔴 ' if inc_cnt else '⚠ ') + ' · '.join(issue_bits)
            round_issue_notes.append(f"{r_title}（{'、'.join(issue_bits)}）")
        elif run_cnt:
            r_status = 'running'
            badge_text = f'进行中 {run_cnt}/{len(members)}'
        elif done_cnt == len(members):
            r_status = 'completed'
            badge_text = '✅ 全部完成'
        else:
            r_status = 'healthy'
            badge_text = f'{done_cnt}/{len(members)} 完成'

        sub_parts = [f'{done_cnt}/{len(members)} 完成']
        if round_rows:
            sub_parts.append(f'{round_rows:,} 条')
        if run_cnt:
            sub_parts.append(f'{run_cnt} 进行中')

        graph_rounds.append({
            'id': rid,
            'index': r_idx,
            'title': r_title,
            'subtitle': ' · '.join(sub_parts),
            'status': r_status,
            'badge_text': badge_text,
            'has_issue': has_issue,
            'issue_summary': '；'.join(
                f"{m['name']}：{m['status_detail']}"
                for m in members
                if m['status'] in ('incomplete', 'stalled', 'waiting_primary')
            ),
            'task_names': [m['name'] for m in members],
            'lanes': grouped_lanes,
            'expanded_lanes': expanded_lanes[:40],
        })

    cross_edges = []
    for i in range(len(graph_rounds) - 1):
        r_prev = graph_rounds[i]
        r_next = graph_rounds[i + 1]
        from_lane = next((l['id'] for l in r_prev['lanes'] if l['status'] == 'completed'), r_prev['lanes'][0]['id'])
        to_lane = r_next['lanes'][0]['id']
        prev_done = sum(l['member_count'] for l in r_prev['lanes'] if l['status'] == 'completed')
        next_tot = len(r_next['task_names'])
        cross_edges.append({
            'from_round': r_prev['id'],
            'to_round': r_next['id'],
            'from_lane': from_lane,
            'to_lane': to_lane,
            'kind': 'progression',
            'label': f'跑通 {prev_done} 项 → 推进 {next_tot} 项',
        })

    if round_issue_notes:
        summary = f"识别出 {len(graph_rounds)} 轮实验推进，问题集中在：{'；'.join(round_issue_notes)}。点击图中任意异常节点可与正常基线并排对照。"
    else:
        summary = f"识别出 {len(graph_rounds)} 轮实验推进（共 {len(shard_rows)} 条任务链），当前各阶段衔接正常。"

    return {
        'kind': 'batch_rounds',
        'summary': summary,
        'stages': all_families,
        'primary_stage': primary_family,
        'reference_lane_id': reference_lane_id or fallback_ref_id,
        'reference_duration_seconds': ref_duration or None,
        'rounds': graph_rounds,
        'cross_edges': cross_edges,
    }


def _build_iterative_research_graph(rounds, series, anomalies):
    if not rounds:
        return None

    # Choose primary metric for side-by-side comparison & regression detection
    primary_metric = None
    for pk in PRIMARY_METRIC_KEYS:
        if any(pk in (r.get('metrics') or {}) for r in rounds):
            primary_metric = pk
            break
    if not primary_metric:
        for r in rounds:
            if r.get('metrics'):
                primary_metric = next(iter(r['metrics'].keys()))
                break
    lower_better = bool(primary_metric and ('loss' in primary_metric.lower() or 'err' in primary_metric.lower()))

    # Assign round numbers and resolve parent lineage
    by_name = {r['name']: r for r in rounds}
    buckets = {}
    for idx, r in enumerate(rounds):
        rn = r.get('round_num')
        if rn is None:
            rn = idx
        buckets.setdefault(rn, []).append(r)

    sorted_rns = sorted(buckets.keys())
    best_so_far_val = None
    best_so_far_name = ''
    best_overall_val = None
    best_overall_lane_id = ''

    # Find overall SOTA first
    for r in rounds:
        val = (r.get('metrics') or {}).get(primary_metric) if primary_metric else None
        if type(val) in (int, float) and r.get('status') == 'completed':
            if best_overall_val is None or ((val < best_overall_val) if lower_better else (val > best_overall_val)):
                best_overall_val = val

    graph_rounds = []
    cross_edges = []
    lane_id_by_name = {}
    round_id_by_name = {}
    issue_notes = []

    for r_pos, rn in enumerate(sorted_rns, start=1):
        rid = f'round-{r_pos}'
        members = buckets[rn]
        lanes = []
        round_issues = []

        for l_idx, r in enumerate(members, start=1):
            lid = f'{rid}-lane-{l_idx}'
            lane_id_by_name[r['name']] = lid
            round_id_by_name[r['name']] = rid

            val = (r.get('metrics') or {}).get(primary_metric) if primary_metric else None
            raw_status = r.get('status', 'completed')
            parent_name = r.get('parent_id') if r.get('parent_id') in by_name else (best_so_far_name if r_pos > 1 else '')
            parent_val = ((by_name[parent_name].get('metrics') or {}).get(primary_metric) if (parent_name and primary_metric) else None)

            delta = (val - parent_val) if (type(val) in (int, float) and type(parent_val) in (int, float)) else None
            is_regressed = False
            if delta is not None and raw_status == 'completed':
                is_regressed = (delta > 1e-6) if lower_better else (delta < -1e-6)
            if str(r.get('decision', '')).lower() in ('discard', 'discarded', 'reject', 'rejected'):
                is_regressed = True

            is_sota = bool(type(val) in (int, float) and best_overall_val is not None and abs(val - best_overall_val) <= 1e-9 and raw_status == 'completed')
            if is_sota and not best_overall_lane_id:
                best_overall_lane_id = lid

            if raw_status in ('failed', 'fault', 'error', 'crashed') or r.get('error_hint'):
                eff_status = 'failed'
                diag = f"执行失败：{r.get('error_hint') or '阶段未正常完成'}"
            elif raw_status in ('stalled', 'incomplete'):
                eff_status = raw_status
                diag = r.get('error_hint') or '执行超时停滞'
            elif is_regressed:
                eff_status = 'regressed'
                diag = (
                    f"{primary_metric} 较 {parent_name} 回退（{parent_val} → {val}，Δ {delta:+.4g}）"
                    if delta is not None else '本轮结果被标记为回退/未采纳'
                )
            elif raw_status == 'completed':
                eff_status = 'completed'
                if delta is not None:
                    diag = f"{primary_metric}={val}（较 {parent_name} Δ {delta:+.4g}{' · ★ 刷新最优' if is_sota else ''}）"
                elif primary_metric and val is not None:
                    diag = f"{primary_metric}={val}{' · ★ 当前最优' if is_sota else ''}"
                else:
                    diag = '本轮已完成'
            else:
                eff_status = raw_status
                diag = STATUS_LABELS.get(raw_status, raw_status)

            has_issue = eff_status in ('failed', 'stalled', 'incomplete', 'regressed')
            if has_issue:
                round_issues.append(f"{r['name']}（{STATUS_LABELS.get(eff_status, eff_status)}）")

            # Build inner stage nodes if inner_stages exist, else single rich experiment node
            inner = r.get('inner_stages') or []
            nodes = []
            edges = []
            if len(inner) >= 2:
                prev_nid = None
                for c_idx, ist in enumerate(inner):
                    nid = f'{lid}-s{c_idx}'
                    ist_st = ist.get('status', 'completed')
                    nodes.append({
                        'id': nid,
                        'col': c_idx,
                        'stage': ist['name'],
                        'title': ist['name'],
                        'status': ist_st,
                        'status_label': STATUS_LABELS.get(ist_st, ist_st),
                        'metric_text': f"{primary_metric}={val}" if (c_idx == len(inner) - 1 and val is not None) else (ist.get('detail') or ''),
                        'time_text': _short_ts(ist.get('updated_at')),
                        'is_issue': ist_st in ('failed', 'incomplete', 'stalled'),
                        'is_latest': bool(r.get('is_latest_completion') and c_idx == len(inner) - 1),
                    })
                    if prev_nid:
                        ek = 'fault' if ist_st in ('failed', 'incomplete') else ('blocked' if ist_st == 'stalled' else 'normal')
                        edges.append({'from': prev_nid, 'to': nid, 'kind': ek, 'label': ''})
                    prev_nid = nid
            else:
                m_txt = f"{primary_metric}={val}" if (primary_metric and val is not None) else ''
                if delta is not None:
                    m_txt += f" ({delta:+.4g})"
                s_lbl = '★ 当前最优' if is_sota else STATUS_LABELS.get(eff_status, eff_status)
                nodes.append({
                    'id': f'{lid}-exp',
                    'col': 0,
                    'stage': 'experiment',
                    'title': r['name'],
                    'status': eff_status,
                    'status_label': s_lbl,
                    'metric_text': m_txt or (r.get('error_hint') or ''),
                    'time_text': _short_ts(r.get('completed_at') or r.get('updated_at')),
                    'is_issue': has_issue,
                    'is_latest': bool(r.get('is_latest_completion')),
                })

            lanes.append({
                'id': lid,
                'label': r['name'],
                'sublabel': r.get('hypothesis') or (f'基于 {parent_name}' if parent_name else '基线 / 起始轮'),
                'is_group': False,
                'member_count': 1,
                'task_names': [r['name']],
                'parent_name': parent_name,
                'status': eff_status,
                'status_label': '★ 最优' if is_sota else STATUS_LABELS.get(eff_status, eff_status),
                'has_issue': has_issue,
                'is_latest': bool(r.get('is_latest_completion')),
                'is_sota': is_sota,
                'metric_name': primary_metric,
                'metric_value': val,
                'metric_delta': round(delta, 6) if delta is not None else None,
                'row_count': r.get('row_count'),
                'output_path': r.get('output_path', ''),
                'diagnosis': diag,
                'nodes': nodes,
                'edges': edges,
            })

            if parent_name and parent_name in lane_id_by_name and round_id_by_name.get(parent_name) != rid:
                ek = 'fault' if eff_status == 'failed' else ('blocked' if eff_status in ('regressed', 'stalled', 'incomplete') else 'normal')
                elbl = (
                    '执行异常' if eff_status == 'failed'
                    else (f"Δ {delta:+.4g} 回退" if eff_status == 'regressed' and delta is not None else (f"Δ {delta:+.4g}" if delta is not None else '演进'))
                )
                cross_edges.append({
                    'from_round': round_id_by_name[parent_name],
                    'to_round': rid,
                    'from_lane': lane_id_by_name[parent_name],
                    'to_lane': lid,
                    'kind': ek,
                    'label': elbl,
                })

        # Update running anchor after evaluating all branches in this round
        for r in members:
            val = (r.get('metrics') or {}).get(primary_metric) if primary_metric else None
            if r.get('status') == 'completed' and str(r.get('decision', '')).lower() not in ('discard', 'discarded', 'reject', 'rejected'):
                if type(val) in (int, float):
                    if best_so_far_val is None or ((val < best_so_far_val) if lower_better else (val > best_so_far_val)):
                        best_so_far_val = val
                        best_so_far_name = r['name']
                elif not best_so_far_name:
                    best_so_far_name = r['name']

        has_r_issue = bool(round_issues)
        any_sota = any(l['is_sota'] for l in lanes)
        if has_r_issue:
            r_status = 'attention'
            badge_text = ('🔴 ' if any(l['status'] == 'failed' for l in lanes) else '⚠ ') + ' · '.join(round_issues[:2])
            issue_notes.append(f'第 {rn} 轮：' + '、'.join(round_issues))
        elif any_sota:
            r_status = 'completed'
            badge_text = f"★ 最优 ({primary_metric}={best_overall_val})"
        elif any(l['status'] == 'running' for l in lanes):
            r_status = 'running'
            badge_text = '进行中'
        else:
            r_status = 'completed'
            badge_text = '已完成'

        graph_rounds.append({
            'id': rid,
            'index': r_pos,
            'title': f'第 {rn} 轮',
            'subtitle': f'{len(lanes)} 项实验',
            'status': r_status,
            'badge_text': badge_text,
            'has_issue': has_r_issue,
            'issue_summary': '；'.join(l['diagnosis'] for l in lanes if l['has_issue']),
            'task_names': [l['label'] for l in lanes],
            'lanes': lanes,
            'expanded_lanes': lanes,
        })

    summary = (
        f"共追踪 {len(graph_rounds)} 轮研究演进，定位到问题轮次：{'；'.join(issue_notes)}。"
        if issue_notes else f"共追踪 {len(graph_rounds)} 轮研究演进，各轮衔接正常。"
    )
    return {
        'kind': 'iterative_rounds',
        'summary': summary,
        'primary_metric': primary_metric,
        'lower_is_better': lower_better,
        'reference_lane_id': best_overall_lane_id or (graph_rounds[0]['lanes'][0]['id'] if graph_rounds and graph_rounds[0]['lanes'] else ''),
        'rounds': graph_rounds,
        'cross_edges': cross_edges,
    }


def _tail_read_text(path, tail_bytes=65536):
    try:
        st = path.stat()
        if st.st_size == 0:
            return ''
        with path.open('rb') as fh:
            if st.st_size > tail_bytes:
                fh.seek(st.st_size - tail_bytes)
            raw = fh.read()
        return raw.decode('utf-8', errors='replace')
    except OSError:
        return ''


def _parse_trainer_state_meta_and_entries(fp):
    """Parse trainer_state.json even when > 2 MiB by falling back to a bounded head+tail scan."""
    meta = {'found': True, 'global_step': 0, 'max_steps': 0, 'completed': False}
    entries = []
    try:
        st = fp.stat()
    except OSError:
        return entries, meta
    if st.st_size <= MAX_META_BYTES:
        doc = _safe_read_json(fp)
        if isinstance(doc, dict):
            gs = doc.get('global_step')
            ms = doc.get('max_steps')
            if type(gs) in (int, float):
                meta['global_step'] = int(gs)
            if type(ms) in (int, float):
                meta['max_steps'] = int(ms)
            if meta['max_steps'] > 0 and meta['global_step'] >= meta['max_steps']:
                meta['completed'] = True
            if isinstance(doc.get('log_history'), list):
                entries = [e for e in doc['log_history'] if isinstance(e, dict)]
        return entries, meta

    # Large (> 2 MiB) trainer_state.json: extract global_step/max_steps and recent log_history objects from tail + head
    tail = _tail_read_text(fp, tail_bytes=98304)
    head = _safe_read_text(fp, max_bytes=8192)
    for blob in (tail, head):
        if not meta['global_step']:
            m_gs = re.findall(r'"global_step"\s*:\s*(\d+)', blob)
            if m_gs:
                meta['global_step'] = int(m_gs[-1])
        if not meta['max_steps']:
            m_ms = re.findall(r'"max_steps"\s*:\s*(\d+)', blob)
            if m_ms:
                meta['max_steps'] = int(m_ms[-1])
    if meta['max_steps'] > 0 and meta['global_step'] >= meta['max_steps']:
        meta['completed'] = True
    for m_obj in re.finditer(r'\{[^{}]{8,800}\}', tail):
        try:
            obj = json.loads(m_obj.group(0))
            if isinstance(obj, dict) and ('step' in obj or 'loss' in obj or 'eval_loss' in obj):
                entries.append(obj)
        except ValueError:
            continue
    return entries, meta


def _parse_trainer_series(root):
    """Extract numeric training/eval curves and step completion state from trainer_state.json or logging.jsonl."""
    series_map = {}
    trainer_meta = {'found': False, 'global_step': 0, 'max_steps': 0, 'completed': False}
    ts_files = []
    log_jsonl_files = []
    if (root / 'trainer_state.json').is_file() and not (root / 'trainer_state.json').is_symlink():
        ts_files.append((10**12, root / 'trainer_state.json'))
    try:
        sub_dirs = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink() and p.name not in EXCLUDED_DIRS]
    except OSError:
        sub_dirs = []
    ckpt_subs = []
    other_subs = []
    for p in sub_dirs:
        m_ck = re.match(r'^checkpoint-(\d+)$', p.name)
        if m_ck:
            ckpt_subs.append((int(m_ck.group(1)), p))
        else:
            other_subs.append(p)
    ckpt_subs.sort(key=lambda kv: kv[0], reverse=True)
    for step_num, p in ckpt_subs[:6]:
        if (p / 'trainer_state.json').is_file() and not (p / 'trainer_state.json').is_symlink():
            ts_files.append((step_num, p / 'trainer_state.json'))
    for p in [root, *sorted(other_subs)[:12]]:
        for fname in ('logging.jsonl', 'metrics.jsonl'):
            fp = p / fname
            if fp.is_file() and not fp.is_symlink():
                log_jsonl_files.append(fp)

    # HuggingFace trainer_state.json holds cumulative log_history; read only the highest-step valid state file
    points_by_key = {}
    for _, fp in ts_files:
        entries, t_meta = _parse_trainer_state_meta_and_entries(fp)
        if entries or t_meta['max_steps'] or t_meta['global_step']:
            trainer_meta['found'] = True
            trainer_meta['global_step'] = max(trainer_meta['global_step'], t_meta['global_step'])
            trainer_meta['max_steps'] = max(trainer_meta['max_steps'], t_meta['max_steps'])
            trainer_meta['completed'] = trainer_meta['completed'] or t_meta['completed']
            for idx, e in enumerate(entries, start=1):
                step = e.get('step') or e.get('global_step') or e.get('epoch') or idx
                if type(step) not in (int, float) or not math.isfinite(step):
                    step = idx
                x_val = round(float(step), 3)
                for k in PRIMARY_METRIC_KEYS:
                    v = e.get(k)
                    if type(v) in (int, float) and math.isfinite(v):
                        points_by_key.setdefault(k, {})[x_val] = round(float(v), 6)
            if entries:
                break

    if not points_by_key:
        for fp in log_jsonl_files[:4]:
            tail = _tail_read_text(fp, tail_bytes=131072)
            entries = []
            for line in tail.splitlines()[-300:]:
                line = line.strip()
                if line.startswith('{'):
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            entries.append(obj)
                    except ValueError:
                        continue
            for idx, e in enumerate(entries, start=1):
                step = e.get('step') or e.get('global_step') or e.get('epoch') or idx
                if type(step) not in (int, float) or not math.isfinite(step):
                    step = idx
                x_val = round(float(step), 3)
                for k in PRIMARY_METRIC_KEYS:
                    v = e.get(k)
                    if type(v) in (int, float) and math.isfinite(v):
                        points_by_key.setdefault(k, {})[x_val] = round(float(v), 6)

    for k, x_map in points_by_key.items():
        series_map[k] = [{'x': x, 'y': x_map[x]} for x in sorted(x_map)]
    out = []
    for k, pts in series_map.items():
        if pts:
            stride = max(1, len(pts) // 80)
            sampled = pts[::stride]
            if sampled[-1] != pts[-1]:
                sampled.append(pts[-1])
            out.append({'name': k, 'points': sampled})
    return out, trainer_meta


def _scan_log_errors(root):
    hits = []
    log_files = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            rel_depth = len(Path(dirpath).relative_to(root).parts)
            if rel_depth > 2:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
            for fn in filenames:
                if fn.endswith(('.log', '.err', 'stderr.txt')):
                    fp = Path(dirpath) / fn
                    try:
                        log_files.append((fp.stat().st_mtime, fp))
                    except OSError:
                        continue
    except OSError:
        return []
    log_files.sort(key=lambda pair: (pair[0], str(pair[1])), reverse=True)
    for l_mtime, lf in log_files[:12]:
        try:
            tail = _tail_read_text(lf, tail_bytes=16384)
            m = _ERROR_LOG_RE.search(tail)
            if m:
                hits.append({
                    'kind': 'log_error',
                    'file': str(lf.relative_to(root)),
                    'mtime': l_mtime,
                    'match': m.group(1),
                    'message': f"日志 {lf.relative_to(root)} 出现异常关键字：{m.group(1)}",
                })
        except OSError:
            continue
    return hits


def _extract_lineage_fields(doc, dir_name=''):
    if not isinstance(doc, dict):
        return '', None, '', ''
    parent_id = ''
    for k in ('parent_id', 'parent', 'parent_round', 'based_on', 'anchor_id', 'anchor', 'prev_round'):
        v = doc.get(k)
        if isinstance(v, str) and v.strip():
            parent_id = v.strip()
            break
    if not parent_id and isinstance(doc.get('source'), dict):
        for k in ('parent_action_id', 'parent_id', 'anchor_id'):
            v = doc['source'].get(k)
            if isinstance(v, str) and v.strip():
                parent_id = v.strip()
                break
    round_num = _explicit_round_num(dir_name, doc)
    hypothesis = ''
    for k in ('hypothesis', 'summary', 'description', 'note', 'question'):
        v = doc.get(k)
        if isinstance(v, str) and v.strip():
            hypothesis = _scrub_sensitive_text(v.strip())[:140]
            break
    decision = _scrub_sensitive_text(str(doc.get('decision') or doc.get('verdict') or '').strip())
    return parent_id, round_num, hypothesis, decision


def _inspect_generic_or_research_dir(root, child_dirs, now, stall_seconds, authority_doc=None):
    latest_activity = _latest_mtime_in_dir(root)
    rounds = []
    sample_paths = []
    agg_metrics = {}
    series_points = {}
    anomalies = _scan_log_errors(root)
    log_err_by_dir = {}
    for hit in anomalies:
        parts = Path(hit.get('file', '')).parts
        if len(parts) >= 2:
            log_err_by_dir.setdefault(parts[0], hit.get('match', '日志报错'))

    json_targets = []
    for fname in ('metrics.json', 'result.json', 'eval_results.json', 'summary.json', 'timeline.json', 'manifest.json'):
        if (root / fname).is_file():
            json_targets.append(('root', root / fname))
    for d in child_dirs[:60]:
        d_mtime = _latest_mtime_in_dir(d)
        if d_mtime > latest_activity:
            latest_activity = d_mtime
        found_doc = None
        found_file = None
        for fname in ('metrics.json', 'result.json', 'eval_results.json', 'summary.json', 'manifest.json'):
            if (d / fname).is_file():
                found_doc = _safe_read_json(d / fname)
                if found_doc is not None:
                    found_file = d / fname
                    break
        spec_doc = None
        for sf in ('action.json', 'spec.json', 'config.json'):
            if (d / sf).is_file():
                spec_doc = _safe_read_json(d / sf)
                if spec_doc is not None:
                    break

        # Also inspect inner Auto Research stage folders if present (acquire/prepare/train/prediction/scoring)
        inner_stages = []
        try:
            for sub_e in sorted(os.scandir(d), key=lambda e: e.name):
                if not sub_e.is_dir(follow_symlinks=False) or sub_e.name in EXCLUDED_DIRS:
                    continue
                fam = _stage_family(sub_e.name)
                if fam in ('acquire', 'prepare', 'data', 'smoke', 'train', 'infer', 'prediction', 'full', 'scoring', 'eval'):
                    st_info = _inspect_stage_dir(Path(sub_e.path), now, stall_seconds)
                    sub_err = None
                    for hit in anomalies:
                        hparts = Path(hit.get('file', '')).parts
                        if len(hparts) >= 2 and hparts[0] == d.name and hparts[1] == sub_e.name:
                            sub_err = hit.get('match')
                    ist_status = 'failed' if (sub_err and st_info['status'] != 'completed') else st_info['status']
                    inner_stages.append({
                        'name': sub_e.name,
                        'family': fam,
                        'status': ist_status,
                        'detail': sub_err or (f"{st_info['row_count']:,} 条" if type(st_info.get('row_count')) is int else ''),
                        'updated_at': st_info.get('updated_at'),
                    })
        except OSError:
            pass
        inner_stages.sort(key=lambda s: (STAGE_ORDER.index(s['family']) if s['family'] in STAGE_ORDER else 50, s['name']))

        dir_err = log_err_by_dir.get(d.name)
        has_aux_signal = bool(spec_doc or dir_err or inner_stages or (d / 'trainer_state.json').is_file() or (d / 'state.sqlite').is_file())
        if found_doc is not None or has_aux_signal:
            meta_doc = found_doc if isinstance(found_doc, dict) else (spec_doc if isinstance(spec_doc, dict) else {})
            m = _extract_numeric_metrics(found_doc) if found_doc is not None else {}
            if not m and inner_stages:
                for sub_e_name in ('scoring', 'eval', 'train'):
                    if (d / sub_e_name / 'metrics.json').is_file():
                        m = _extract_numeric_metrics(_safe_read_json(d / sub_e_name / 'metrics.json') or {})
                        if m:
                            break
            out_path, in_path, r_rows = _extract_paths_and_rows(meta_doc, fallback_dir=d)
            if found_doc is not None:
                raw_st = str(meta_doc.get('status') or '').strip().lower()
                doc_err = meta_doc.get('error')
                if raw_st in ('failed', 'error', 'fault', 'crashed', 'aborted') or (isinstance(doc_err, str) and doc_err.strip()):
                    status = 'failed'
                elif raw_st in ('running', 'in_progress', 'executing', 'training', 'started', 'initializing'):
                    status = 'running' if (now - d_mtime) <= stall_seconds else 'stalled'
                elif raw_st in ('done', 'completed', 'succeeded', 'success', 'finished'):
                    status = 'completed'
                elif found_file and found_file.name == 'manifest.json' and r_rows is None and not m:
                    status = 'running' if (now - d_mtime) <= stall_seconds else 'stalled'
                else:
                    status = raw_st or 'completed'
            elif dir_err or any(s['status'] == 'failed' for s in inner_stages):
                status = 'failed'
            elif any(s['status'] == 'running' for s in inner_stages) or (now - d_mtime) <= stall_seconds:
                status = 'running'
            else:
                status = 'stalled'

            if not out_path and status == 'completed':
                out_path = str(d)
            try:
                comp_at = found_file.stat().st_mtime if (found_file and status == 'completed') else None
            except OSError:
                comp_at = d_mtime if status == 'completed' else None
            parent_id, round_num, hypothesis, decision = _extract_lineage_fields({**(spec_doc or {}), **(meta_doc or {})}, d.name)
            rounds.append({
                'name': d.name,
                'status': status,
                'status_label': STATUS_LABELS.get(status, status),
                'round_num': round_num,
                'parent_id': parent_id,
                'hypothesis': hypothesis,
                'decision': decision,
                'error_hint': dir_err or '',
                'inner_stages': inner_stages,
                'row_count': r_rows,
                'output_path': out_path,
                'input_path': in_path,
                'metrics': m,
                'completed_at': comp_at,
                'updated_at': d_mtime,
            })
            for mk, mv in m.items():
                series_points.setdefault(mk, []).append({'x': len(rounds), 'y': mv, 'label': d.name})
            if isinstance(meta_doc, dict):
                for pk in ('input', 'output', 'work_root', 'checkpoint'):
                    if isinstance(meta_doc.get(pk), str):
                        sample_paths.append(meta_doc[pk])

    tsv_path = root / 'results.tsv'
    if _is_safe_file_target(tsv_path, root_resolved=root.resolve(strict=False)):
        try:
            if tsv_path.stat().st_size <= MAX_META_BYTES:
                lines = [ln for ln in _scrub_sensitive_text(tsv_path.read_text(encoding='utf-8', errors='replace')).splitlines() if ln.strip()]
                if len(lines) >= 2:
                    headers = [h.strip() for h in lines[0].split('\t')]
                    for idx, ln in enumerate(lines[1:101], start=1):
                        cols = [c.strip() for c in ln.split('\t')]
                        row_dict = dict(zip(headers, cols))
                        m = {}
                        for k, v in row_dict.items():
                            try:
                                fv = float(v)
                                if math.isfinite(fv):
                                    m[k] = round(fv, 6)
                            except ValueError:
                                pass
                        rname = row_dict.get('id') or row_dict.get('round') or row_dict.get('experiment') or f'row-{idx}'
                        rstatus = str(row_dict.get('status') or 'completed').lower()
                        if rstatus in ('done', 'succeeded', 'success', 'finished', 'keep', 'kept'):
                            rstatus = 'completed'
                        elif rstatus in ('error', 'fault', 'crashed', 'oom'):
                            rstatus = 'failed'
                        rounds.append({
                            'name': rname,
                            'status': rstatus,
                            'status_label': STATUS_LABELS.get(rstatus, rstatus),
                            'round_num': _explicit_round_num(rname, row_dict),
                            'parent_id': row_dict.get('parent_id') or row_dict.get('parent') or row_dict.get('based_on') or '',
                            'hypothesis': (row_dict.get('hypothesis') or row_dict.get('description') or row_dict.get('note') or '')[:140],
                            'decision': row_dict.get('decision') or row_dict.get('verdict') or '',
                            'error_hint': row_dict.get('error') or '',
                            'inner_stages': [],
                            'row_count': None,
                            'output_path': row_dict.get('output') or row_dict.get('path') or '',
                            'input_path': '',
                            'metrics': m,
                            'completed_at': tsv_path.stat().st_mtime if rstatus == 'completed' else None,
                            'updated_at': tsv_path.stat().st_mtime,
                        })
                        for mk, mv in m.items():
                            series_points.setdefault(mk, []).append({'x': idx, 'y': mv, 'label': rname})
        except OSError:
            pass

    has_root_done_doc = False
    for label, jp in json_targets:
        doc = _safe_read_json(jp)
        if isinstance(doc, dict):
            agg_metrics.update(_extract_numeric_metrics(doc))
            st_val = str(doc.get('status') or '').strip().lower()
            if jp.name in ('metrics.json', 'result.json', 'eval_results.json', 'summary.json') and st_val not in ('failed', 'error', 'fault', 'running', 'in_progress'):
                if not doc.get('error'):
                    has_root_done_doc = True

    trainer_series, trainer_meta = _parse_trainer_series(root)
    series = trainer_series if trainer_series else [
        {'name': k, 'points': pts}
        for k, pts in series_points.items()
        if len(pts) >= 1 and (k in PRIMARY_METRIC_KEYS or len(series_points) <= 5)
    ][:6]

    for s in series:
        if s['points']:
            vals = [p['y'] for p in s['points']]
            lower_better = 'loss' in s['name'].lower() or 'err' in s['name'].lower()
            agg_metrics[f"latest_{s['name']}"] = vals[-1]
            agg_metrics[f"best_{s['name']}"] = min(vals) if lower_better else max(vals)

    has_done_marker = (root / '_SUCCESS').is_file() or (root / 'DONE').is_file() or (root / 'final').is_dir()
    strong_train_completed = has_done_marker or has_root_done_doc or trainer_meta['completed']
    has_root_log_error = any(a.get('kind') == 'log_error' and len(Path(a.get('file', '')).parts) == 1 for a in anomalies)

    has_active = any(r['status'] in ('running', 'executing', 'training', 'in_progress') for r in rounds)
    idle = max(0.0, now - latest_activity) if latest_activity else 0.0
    if rounds:
        if has_active and idle > stall_seconds:
            overall_status = 'stalled'
            anomalies.append({'kind': 'stalled', 'activity_ts': int(latest_activity or 0), 'message': f'目录已连续 {round(idle / 60)} 分钟无文件更新'})
        elif has_active:
            overall_status = 'running'
        elif all(r['status'] == 'completed' for r in rounds):
            overall_status = 'completed'
        elif any(r['status'] == 'failed' for r in rounds):
            overall_status = 'failed'
        elif any(r['status'] == 'stalled' for r in rounds) or idle > stall_seconds:
            overall_status = 'stalled'
        else:
            overall_status = 'running'
    elif strong_train_completed:
        overall_status = 'completed'
    elif has_root_log_error and idle > 30.0:
        overall_status = 'failed'
    elif agg_metrics or series or trainer_meta['found']:
        if idle > stall_seconds:
            overall_status = 'stalled'
            step_hint = f"（当前进度 {trainer_meta['global_step']}/{trainer_meta['max_steps']} 步）" if trainer_meta['max_steps'] > 0 else ''
            anomalies.append({
                'kind': 'stalled',
                'activity_ts': int(latest_activity or 0),
                'message': f"训练已连续 {round(idle / 60)} 分钟无文件更新{step_hint}（可能在执行长评测或进程已退出）",
            })
        else:
            overall_status = 'running'
    elif has_root_log_error:
        overall_status = 'failed'
    else:
        overall_status = 'pending'

    completed_rounds = sorted(
        [r for r in rounds if r.get('status') == 'completed'],
        key=lambda r: (r.get('completed_at') or r.get('updated_at') or 0.0, r['name']),
        reverse=True,
    )
    newest_ts = (completed_rounds[0].get('completed_at') or completed_rounds[0].get('updated_at') or 0.0) if completed_rounds else 0.0
    recent_completions = []
    for r in completed_rounds[:20]:
        cts = r.get('completed_at') or r.get('updated_at') or 0.0
        is_latest = bool(cts and newest_ts and (newest_ts - cts) <= LATEST_WAVE_WINDOW_SECONDS)
        r['is_latest_completion'] = is_latest
        recent_completions.append({
            'name': r['name'],
            'stage': 'round',
            'row_count': r.get('row_count'),
            'output_path': r.get('output_path') or str(root / r['name']),
            'input_path': r.get('input_path') or '',
            'completed_at': cts,
            'completed_at_text': _fmt_ts(cts),
            'is_latest_wave': is_latest,
        })
    latest_completion = recent_completions[0] if recent_completions else None

    is_research = authority_doc is not None or bool(rounds)
    mode = 'research_workspace' if is_research else 'training_dir'
    mode_label = f'多轮实验目录 ({len(rounds)} 项)' if rounds else ('Auto Research 工作区' if authority_doc else '训练 / 实验目录')
    owner, exp_hint = _infer_owner_and_context(root, sample_paths, authority_doc)

    done_cnt = sum(1 for r in rounds if r['status'] == 'completed')
    metric_bits = [f"{k}={v}" for k, v in list(agg_metrics.items())[:4]]
    headline_parts = []
    if rounds:
        headline_parts.append(f"阶段/实验 {done_cnt}/{len(rounds)} 完成")
    if metric_bits:
        headline_parts.append(' · '.join(metric_bits))
    if anomalies:
        headline_parts.append(f"{len(anomalies)} 项异常提醒")
    headline = ' · '.join(headline_parts) or '已接入目录，等待新实验产物落盘'

    research_graph = _build_iterative_research_graph(rounds[:60], series, anomalies)
    has_graph_issue = bool(research_graph and any(r.get('has_issue') for r in (research_graph.get('rounds') or [])))
    health = {
        'status': 'attention' if (anomalies or has_graph_issue) else ('completed' if overall_status == 'completed' else 'healthy'),
        'normal': not bool(anomalies or has_graph_issue),
        'summary': headline,
        'counts': {
            'total': len(rounds),
            'completed': done_cnt,
            'running': sum(1 for r in rounds if r['status'] in ('running', 'in_progress', 'executing', 'training')),
            'stalled': sum(1 for r in rounds if r['status'] == 'stalled') or (1 if overall_status == 'stalled' else 0),
            'incomplete': sum(1 for r in rounds if r['status'] == 'failed'),
            'waiting_primary': 0,
            'pending': sum(1 for r in rounds if r['status'] == 'pending'),
        },
    }

    gen_fp = digest([(r['name'], r['status'], r.get('row_count')) for r in rounds[:60]] + [overall_status, sorted(agg_metrics.items())[:6]])[:16]

    return {
        'mode': mode,
        'mode_label': mode_label,
        'structure_fingerprint': gen_fp,
        'overall_status': overall_status,
        'inferred_owner': owner,
        'inferred_title': exp_hint or root.name,
        'headline': headline,
        'health': health,
        'research_graph': research_graph,
        'latest_completion': latest_completion,
        'recent_completions': recent_completions,
        'rounds': rounds[:60],
        'metrics': agg_metrics,
        'series': series,
        'anomalies': anomalies,
        'last_activity_at': latest_activity,
    }


STAGE_ROLE_CATALOG = (
    ('base_train', '基座 / 预微调', '基础微调与上游权重训练'),
    ('batch_infer', '批量推理 / 采样', '分片推理与样本生成'),
    ('data_materialize', '数据物化 / 构建', '入表、清洗与样本筛选'),
    ('post_train', '下游训练 / 对齐蒸馏', '消费上游产物或伪标签训练'),
    ('evaluation', '评测 / 分析', '基准评测与指标验证'),
    ('unclassified', '其他 / 未分类', '辅助或未归类目录'),
)
_WRAPPER_SKIP_NAMES = {
    'smoke', 'full', 'state', 'exp_dir', 'data', 'logs', 'results', 'checkpoints',
    'tools', 'terminal_logs', 'wandb', 'eval', 'repairs',
}
_RECIPE_URI_RE = re.compile(r'^\s*-\s*uri:\s*(\S+)', re.M)
_CATALOG_TABLE_RE = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]{1,32}\.[A-Za-z_][A-Za-z0-9_]{1,48}\.[A-Za-z_][A-Za-z0-9_]{3,96})\b')
_FILE_LIKE_SUFFIXES = (
    '.json', '.jsonl', '.gz', '.parquet', '.yaml', '.yml', '.py', '.sh', '.md', '.txt',
    '.sqlite', '.safetensors', '.bin', '.pt', '.pth', '.ckpt', '.tsv', '.csv', '.log',
    '.png', '.jpg', '.jpeg', '.webp', '.tar', '.zip', '.out', '.err',
)
_DATA_SCALE_TOKEN_RE = re.compile(r'(?<![A-Za-z0-9])(\d+(?:\.\d+)?[mk])(?![A-Za-z0-9])', re.I)
_MODEL_SIZE_TOKEN_RE = re.compile(r'(?<![A-Za-z0-9])(\d+(?:\.\d+)?b)(?![A-Za-z0-9])', re.I)
_MAX_STEPS_RE = re.compile(r'(?:MAX_STEPS|max_steps|--max[_-]steps)(?:\s*[=:]\s*|\s+)(?:[`\'"]?\s*ceil\([^)]+\)\s*=\s*)?[`\'"]?([\d,]{2,9})')
_UNSTARTED_README_RE = re.compile(r'(尚未启动(?:新)?训练|训练尚未启动|未启动训练|仅完成训练配置|只准备配置(?:和脚本)?，尚未启动)')
_CLEARED_CKPT_RE = re.compile(r'(?:已清除旧运行|已完成训练)[^。\n]{0,90}?checkpoint-(\d+)')


def _extract_catalog_tables(text):
    if not text:
        return []
    seen = set()
    out = []
    for cand in _CATALOG_TABLE_RE.findall(text):
        low = cand.lower()
        if low.endswith(_FILE_LIKE_SUFFIXES) or low.startswith(('http.', 'www.', 'os.path.', 'sys.', 'torch.')):
            continue
        if cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def _bounded_find_files(base_dir, match_fn, *, max_depth=4, max_results=24, max_dirs=120):
    """Bounded depth/count walk that prunes heavy artifact directories to protect NAS latency."""
    found = []
    visited_dirs = 0
    if not base_dir.is_dir():
        return found
    try:
        for dirpath, dirnames, filenames in os.walk(base_dir):
            visited_dirs += 1
            rel_parts = Path(dirpath).relative_to(base_dir).parts
            if len(rel_parts) >= max_depth or visited_dirs >= max_dirs:
                dirnames[:] = []
            else:
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in EXCLUDED_DIRS
                    and not d.startswith(('.', 'checkpoint-', 'predictions', 'tensorboard'))
                )
            for fn in sorted(filenames):
                if match_fn(fn):
                    found.append(Path(dirpath) / fn)
                    if len(found) >= max_results:
                        return found
            if visited_dirs >= max_dirs:
                break
    except OSError:
        pass
    return found


def _quick_dir_sig(d, sibling_count=0):
    """Bounded stat + shallow child metadata fingerprint so writes inside pre-existing subdirs invalidate cache."""
    marks = [('__sibs__', sibling_count, 0)]
    for rel in ('', 'README.md', 'manifest.json', 'metrics.json', 'exp_dir', 'results', 'checkpoints', 'logs'):
        p = d if not rel else (d / rel)
        try:
            st = p.stat()
            marks.append((rel, round(st.st_mtime, 3), st.st_size))
        except OSError:
            marks.append((rel, -1, -1))
    for sub_rel in ('', 'results', 'checkpoints', 'logs'):
        sp = d if not sub_rel else (d / sub_rel)
        if sp.is_symlink() or not sp.is_dir():
            continue
        try:
            entries = sorted(os.scandir(sp), key=lambda e: e.name)[:24]
            for e in entries:
                if e.name.startswith('.') or e.name in EXCLUDED_DIRS:
                    continue
                est = e.stat(follow_symlinks=False)
                marks.append((f'{sub_rel}/{e.name}', round(est.st_mtime, 3), est.st_size))
                if sub_rel == 'results' and e.is_dir(follow_symlinks=False):
                    for sub2 in sorted(os.scandir(e.path), key=lambda x: x.name)[:12]:
                        if sub2.name.startswith('.') or sub2.name in EXCLUDED_DIRS:
                            continue
                        st2 = sub2.stat(follow_symlinks=False)
                        marks.append((f'results/{e.name}/{sub2.name}', round(st2.st_mtime, 3), st2.st_size))
        except OSError:
            pass
    return tuple(marks)


def _deep_latest_mtime(directory, max_depth=4, max_files=180):
    latest = 0.0
    file_count = 0
    try:
        for dirpath, dirnames, filenames in os.walk(directory):
            rel_parts = Path(dirpath).relative_to(directory).parts
            if len(rel_parts) >= max_depth:
                dirnames[:] = []
            else:
                kept = []
                for d in dirnames:
                    if d in EXCLUDED_DIRS or d.startswith('.'):
                        continue
                    if d.startswith('checkpoint-'):
                        # Stat the checkpoint dir & its trainer_state.json without enumerating 100+ safetensors shards
                        ck_p = Path(dirpath) / d
                        file_count += 1
                        try:
                            latest = max(latest, ck_p.stat().st_mtime)
                            ts_p = ck_p / 'trainer_state.json'
                            if ts_p.is_file():
                                latest = max(latest, ts_p.stat().st_mtime)
                        except OSError:
                            pass
                        continue
                    kept.append(d)
                dirnames[:] = kept
            for fn in filenames:
                if fn.startswith('.'):
                    continue
                file_count += 1
                try:
                    mt = (Path(dirpath) / fn).stat().st_mtime
                    if mt > latest:
                        latest = mt
                except OSError:
                    pass
                if file_count >= max_files:
                    return latest, file_count
    except OSError:
        pass
    if latest == 0.0 and file_count == 0:
        try:
            latest = directory.stat().st_mtime
        except OSError:
            latest = 0.0
    return latest, file_count


def _merge_wrapped_batches(exp_dir, matched_batches, authority_doc=None, next_wrapper_caches=None):
    """Combine multiple wrapper subdirectories (e.g. 1m/ and 200k/) instead of dropping them."""
    merged_shards = []
    all_stages = []
    seen_st = set()
    stage_summary = {}
    anomalies = []
    recent_completions = []
    sample_paths = []
    last_act = 0.0
    for w_name, wb in matched_batches:
        last_act = max(last_act, wb.get('last_activity_at') or 0.0)
        for st in wb.get('stages') or []:
            if st not in seen_st:
                seen_st.add(st)
                all_stages.append(st)
        for fam, sc in (wb.get('stage_summary') or {}).items():
            dst = stage_summary.setdefault(fam, {'completed': 0, 'running': 0, 'stalled': 0, 'incomplete': 0, 'failed': 0, 'pending': 0, 'rows': 0, 'retried': 0})
            for k, v in sc.items():
                dst[k] = dst.get(k, 0) + (v if type(v) is int else 0)
        for sh in wb.get('shards') or []:
            cp = dict(sh, name=f"{w_name}/{sh['name']}")
            if cp.get('output_path'):
                sample_paths.append(cp['output_path'])
            merged_shards.append(cp)
        for rc in wb.get('recent_completions') or []:
            recent_completions.append(dict(rc, name=f"{w_name}/{rc['name']}"))
        for anom in wb.get('anomalies') or []:
            ac = dict(anom, message=f"[{w_name}] {anom['message']}")
            if isinstance(anom.get('shards'), list):
                ac['shards'] = [f'{w_name}/{s}' for s in anom['shards']]
            if isinstance(anom.get('skipped_shards'), list):
                ac['skipped_shards'] = [f'{w_name}/{s}' for s in anom['skipped_shards']]
            anomalies.append(ac)

    all_stages.sort(key=lambda f: (STAGE_ORDER.index(f) if f in STAGE_ORDER else 50, f))
    prim = 'full' if 'full' in seen_st else (all_stages[-1] if all_stages else matched_batches[0][1]['primary_stage'])
    newest_comp = max((s.get('completed_at') or 0.0 for s in merged_shards if s.get('status') == 'completed'), default=0.0)
    for s in merged_shards:
        comp_at = s.get('completed_at') or 0.0
        s['is_latest_completion'] = bool(s.get('status') == 'completed' and comp_at and newest_comp and (newest_comp - comp_at) <= LATEST_WAVE_WINDOW_SECONDS)
    recent_completions.sort(key=lambda r: (r.get('completed_at') or 0.0, r['name']), reverse=True)
    for rc in recent_completions:
        c_at = rc.get('completed_at') or 0.0
        rc['is_latest_wave'] = bool(c_at and newest_comp and (newest_comp - c_at) <= LATEST_WAVE_WINDOW_SECONDS)

    total = len(merged_shards)
    p_sum = stage_summary.get(prim, {'completed': 0, 'rows': 0})
    failed_cnt = sum(1 for s in merged_shards if s['status'] == 'failed')
    inc_only_cnt = sum(1 for s in merged_shards if s['status'] == 'incomplete')
    counts = {
        'total': total,
        'completed': sum(1 for s in merged_shards if s['status'] == 'completed'),
        'running': sum(1 for s in merged_shards if s['status'] == 'running'),
        'stalled': sum(1 for s in merged_shards if s['status'] == 'stalled'),
        'failed': failed_cnt,
        'incomplete': inc_only_cnt + failed_cnt,
        'waiting_primary': sum(1 for s in merged_shards if s['status'] == 'waiting_primary'),
        'pending': sum(1 for s in merged_shards if s['status'] == 'pending'),
    }
    if counts['completed'] == total and total > 0:
        overall = 'completed'
    elif counts['running']:
        overall = 'running'
    elif failed_cnt:
        overall = 'failed'
    elif counts['stalled'] or inc_only_cnt:
        overall = 'stalled'
    else:
        overall = 'running' if counts['completed'] > 0 else 'pending'

    summary_bits = [f"{prim} {counts['completed']}/{total} 完成（{p_sum.get('rows', 0):,} 条）"]
    if failed_cnt:
        summary_bits.append(f"{failed_cnt} 项执行失败")
    if inc_only_cnt:
        summary_bits.append(f"{inc_only_cnt} 项启动异常")
    if counts['stalled']:
        summary_bits.append(f"{counts['stalled']} 项疑似停滞")
    if counts['waiting_primary']:
        summary_bits.append(f"{counts['waiting_primary']} 项仅完冒烟")
    owner, exp_hint = _infer_owner_and_context(exp_dir, sample_paths, authority_doc)
    rg = _build_batch_research_graph(merged_shards, all_stages, prim, None)
    fp = digest([(s['name'], s['status'], s.get('row_count')) for s in merged_shards])[:16]
    return {
        'mode': 'batch_shards',
        'mode_label': f'多批次任务 ({total} 项)',
        'structure_fingerprint': fp,
        '_shard_cache': next_wrapper_caches or {},
        'overall_status': overall,
        'inferred_owner': owner,
        'inferred_title': exp_hint or exp_dir.name,
        'headline': ' · '.join(summary_bits),
        'health': {
            'status': 'completed' if overall == 'completed' else ('attention' if (counts['incomplete'] or counts['stalled'] or counts['waiting_primary']) else 'healthy'),
            'normal': not (counts['incomplete'] or counts['stalled']),
            'summary': ' · '.join(summary_bits),
            'counts': counts,
        },
        'metrics': {
            'completion_pct': round((counts['completed'] / total) * 100, 1) if total else 0.0,
            'completed_shards': counts['completed'],
            'total_shards': total,
            'processed_rows': p_sum.get('rows', 0),
        },
        'research_graph': rg,
        'primary_stage': prim,
        'stages': all_stages,
        'stage_summary': stage_summary,
        'shards': merged_shards,
        'latest_completion': recent_completions[0] if recent_completions else None,
        'recent_completions': recent_completions[:20],
        'anomalies': anomalies,
        'series': [],
        'last_activity_at': last_act,
        'wrapper_prefix': '',
    }


def _inspect_nested_batch(exp_dir, now, stall_seconds, authority_doc=None, prev_shard_cache=None):
    try:
        sub_dirs = sorted(
            [Path(e.path) for e in os.scandir(exp_dir) if e.is_dir(follow_symlinks=False) and e.name not in EXCLUDED_DIRS],
            key=lambda p: p.name,
        )
    except OSError:
        return None
    if not sub_dirs:
        return None
    # If all immediate subdirectories are stage names (e.g. smoke/ + full/), this is a single-dataset inference dir, not a multi-shard batch.
    if all(_stage_family(sd.name) in STAGE_ORDER for sd in sub_dirs):
        return None

    direct = _inspect_batch_shards(exp_dir, sub_dirs, now, stall_seconds, authority_doc, prev_shard_cache=prev_shard_cache)
    if direct is not None:
        if direct['stages'] != ['main']:
            return dict(direct, wrapper_prefix='')
        if len(direct['shards']) >= 2 and any((sd / 'manifest.json').is_file() and not (sd / 'metrics.json').is_file() for sd in sub_dirs[:20]):
            return dict(direct, wrapper_prefix='')

    # Check 1-level scale/split wrapper folders such as <batch>/1m/<shard>/<stage> or <batch>/{1m,200k}/<shard>/<stage>
    wrapper_cands = [sd for sd in sub_dirs if _stage_family(sd.name) not in STAGE_ORDER and sd.name not in _WRAPPER_SKIP_NAMES]
    if 1 <= len(wrapper_cands) <= 6:
        matched_batches = []
        next_wrapper_caches = {}
        for wd in wrapper_cands:
            try:
                w_children = sorted(
                    [Path(e.path) for e in os.scandir(wd) if e.is_dir(follow_symlinks=False) and e.name not in EXCLUDED_DIRS],
                    key=lambda p: p.name,
                )
            except OSError:
                continue
            w_prev = prev_shard_cache.get(f'__wrap__:{wd.name}') if isinstance(prev_shard_cache, dict) else None
            wb = _inspect_batch_shards(wd, w_children, now, stall_seconds, authority_doc, prev_shard_cache=w_prev)
            if wb is not None and (wb['stages'] != ['main'] or len(wb['shards']) >= 2):
                matched_batches.append((wd.name, wb))
                if wb.get('_shard_cache'):
                    next_wrapper_caches[f'__wrap__:{wd.name}'] = wb['_shard_cache']
        if len(matched_batches) == 1:
            w_name, wb = matched_batches[0]
            return dict(wb, wrapper_prefix=w_name, _shard_cache=next_wrapper_caches)
        if len(matched_batches) >= 2:
            return _merge_wrapped_batches(exp_dir, matched_batches, authority_doc, next_wrapper_caches=next_wrapper_caches)
    return None


def _collect_materialized_tables(obj, out_map, cited_files=None):
    if not isinstance(obj, dict):
        return
    full_blk = obj.get('full')
    if isinstance(full_blk, dict):
        if isinstance(full_blk.get('table'), str):
            tbl = full_blk['table'].strip()
            rows = full_blk.get('rows')
            if tbl and not tbl.endswith('_pilot'):
                out_map[tbl] = rows if type(rows) is int else out_map.get(tbl)
        if cited_files is not None and isinstance(full_blk.get('files'), list):
            for fp in full_blk['files'][:20]:
                if isinstance(fp, str):
                    cited_files.append(fp)
    tbl_direct = obj.get('table')
    if isinstance(tbl_direct, str) and not tbl_direct.endswith('_pilot') and _extract_catalog_tables(tbl_direct):
        rows = obj.get('rows')
        out_map.setdefault(tbl_direct.strip(), rows if type(rows) is int else None)
    for v in obj.values():
        if isinstance(v, dict):
            _collect_materialized_tables(v, out_map, cited_files)


def _parse_readme_metadata(readme_txt):
    if not readme_txt:
        return {
            'h1': '',
            'summary_line': '',
            'row_count': None,
            'max_steps': None,
            'explicit_unstarted': False,
            'cleared_ckpt': '',
        }
    h1 = ''
    summary_line = ''
    for raw_ln in readme_txt.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if not h1 and ln.startswith('#'):
            h1 = ln.lstrip('#').strip()
            continue
        if h1 and not summary_line and not ln.startswith(('#', '|', '```', '-', '*')):
            summary_line = re.sub(r'[`*_]', '', ln)[:140]

    row_count = None
    for raw_ln in readme_txt.splitlines():
        ln = raw_ln.strip()
        if ln.startswith('|') and ('合计' in ln):
            cells = [c.strip() for c in ln.strip('|').split('|')]
            if 2 <= len(cells) <= 4:
                nums = []
                for c in cells[1:]:
                    m_num = re.search(r'([\d,]{4,12})', c)
                    if m_num:
                        try:
                            val = int(m_num.group(1).replace(',', ''))
                            if 100 <= val <= 500_000_000:
                                nums.append(val)
                        except ValueError:
                            pass
                if nums:
                    row_count = nums[-1]

    if row_count is None:
        for pat in (
            r'(?:共|实际数据量为|最终入表|入表|选出|纳入[^。\n]{0,36}?)\s*\*{0,2}([\d,]{4,12})\s*(?:行|条|个不同\s*key|个选样\s*key)',
            r'\*{0,2}([\d,]{5,12})\*{0,2}\s*(?:个选样\s*key|个不同\s*key|个索引行)',
        ):
            m_r = re.search(pat, readme_txt)
            if m_r:
                try:
                    val = int(m_r.group(1).replace(',', ''))
                    if 100 <= val <= 500_000_000:
                        row_count = val
                        break
                except ValueError:
                    pass

    max_steps = None
    m_st = _MAX_STEPS_RE.search(readme_txt)
    if m_st:
        try:
            max_steps = int(m_st.group(1).replace(',', ''))
        except ValueError:
            max_steps = None

    explicit_unstarted = bool(_UNSTARTED_README_RE.search(readme_txt))
    m_ck = _CLEARED_CKPT_RE.search(readme_txt)
    cleared_ckpt = f"checkpoint-{m_ck.group(1)}" if m_ck else ''
    return {
        'h1': h1,
        'summary_line': summary_line,
        'row_count': row_count,
        'max_steps': max_steps,
        'explicit_unstarted': explicit_unstarted,
        'cleared_ckpt': cleared_ckpt,
    }


def _scan_deep_training_artifacts(exp_dir, now, stall_seconds, expected_max_steps=None):
    """Check results/ and checkpoints/ up to depth 6 for live NAS trainer_state.json or checkpoint-* directories."""
    best_ckpt = ''
    best_step = -1
    latest_train_mtime = 0.0
    metrics = {}
    trainer_done = False
    trainer_incomplete = False
    has_summary_result = False
    for root_sub in ('results', 'checkpoints'):
        target = exp_dir / root_sub
        if target.is_symlink() or not target.is_dir():
            continue
        scanned = 0
        try:
            for dirpath, dirnames, filenames in os.walk(target):
                rel_depth = len(Path(dirpath).relative_to(target).parts)
                if rel_depth > 5 or scanned > 120:
                    dirnames[:] = []
                    continue
                kept_dirs = []
                for dn in dirnames:
                    if dn in EXCLUDED_DIRS:
                        continue
                    m_c = re.match(r'^checkpoint-(\d+)$', dn)
                    if m_c:
                        st_num = int(m_c.group(1))
                        if st_num > best_step:
                            best_step = st_num
                            best_ckpt = dn
                        try:
                            ck_p = Path(dirpath) / dn
                            latest_train_mtime = max(latest_train_mtime, ck_p.stat().st_mtime)
                            ts_p = ck_p / 'trainer_state.json'
                            if ts_p.is_file():
                                latest_train_mtime = max(latest_train_mtime, ts_p.stat().st_mtime)
                                entries, t_meta = _parse_trainer_state_meta_and_entries(ts_p)
                                if t_meta['completed']:
                                    trainer_done = True
                                elif t_meta['max_steps'] > 0 and 0 < t_meta['global_step'] < t_meta['max_steps']:
                                    trainer_incomplete = True
                                if not metrics and entries:
                                    metrics = _extract_numeric_metrics(entries[-1])
                        except OSError:
                            pass
                        # Prune heavy safetensors shard enumeration inside checkpoint-* directories!
                        continue
                    if dn in ('final', 'best'):
                        trainer_done = True
                    kept_dirs.append(dn)
                dirnames[:] = kept_dirs
                for fn in filenames:
                    scanned += 1
                    fp = Path(dirpath) / fn
                    try:
                        mt = fp.stat().st_mtime
                        if mt > latest_train_mtime:
                            latest_train_mtime = mt
                    except OSError:
                        pass
                    if fn == 'trainer_state.json':
                        entries, t_meta = _parse_trainer_state_meta_and_entries(fp)
                        if t_meta['completed']:
                            trainer_done = True
                        elif t_meta['max_steps'] > 0 and 0 < t_meta['global_step'] < t_meta['max_steps']:
                            trainer_incomplete = True
                        if not metrics and entries:
                            metrics = _extract_numeric_metrics(entries[-1])
                    elif fn in ('metrics.json', 'eval_results.json', 'results.json'):
                        has_summary_result = True
                        if not metrics:
                            doc = _safe_read_json(fp)
                            if isinstance(doc, dict):
                                metrics = _extract_numeric_metrics(doc)
        except OSError:
            continue
    for direct_fn in ('results.json', 'metrics.json', 'eval_results.json'):
        fp = exp_dir / direct_fn
        if fp.is_file():
            has_summary_result = True
            doc = _safe_read_json(fp)
            if isinstance(doc, dict):
                metrics.update(_extract_numeric_metrics(doc))
            try:
                latest_train_mtime = max(latest_train_mtime, fp.stat().st_mtime)
            except OSError:
                pass
    if (exp_dir / '_SUCCESS').is_file() or (exp_dir / 'DONE').is_file() or (exp_dir / 'final').is_dir():
        trainer_done = True
    if expected_max_steps:
        if best_step >= expected_max_steps:
            trainer_done = True
        elif best_step >= 0 and not trainer_done and not has_summary_result:
            trainer_incomplete = True
    strong_done = bool(trainer_done or has_summary_result)
    is_active = bool(not strong_done and latest_train_mtime and (now - latest_train_mtime) <= stall_seconds)
    has_artifact = bool(best_ckpt or metrics or has_summary_result or trainer_done)
    is_completed = bool(strong_done or (not is_active and best_ckpt and not trainer_incomplete))
    is_stalled = bool(not is_active and not is_completed and (trainer_incomplete or latest_train_mtime > 0))
    return {
        'has_artifact': has_artifact,
        'is_active': is_active,
        'is_completed': is_completed,
        'is_stalled': is_stalled,
        'best_checkpoint': best_ckpt,
        'best_step': best_step if best_step >= 0 else None,
        'latest_mtime': latest_train_mtime,
        'metrics': metrics,
    }


def _topic_item_to_lane(lid, item):
    st = item['status']
    has_issue = bool(item.get('has_issue'))
    is_latest = bool(item.get('is_latest_completion'))
    is_prepared = (st == 'prepared')

    if item.get('batch_summary'):
        bs = item['batch_summary']
        m_txt = f"{bs['completed']}/{bs['total']} 完成"
        if bs.get('rows'):
            m_txt += f" · {bs['rows']:,} 条"
    elif item.get('materialized_table_count'):
        m_txt = f"{item['materialized_table_count']} 张表"
        if item.get('row_count'):
            m_txt += f" · {item['row_count']:,} 条"
    elif type(item.get('row_count')) is int:
        tbl_bit = f"{item['table_count']} 表 · " if item.get('table_count') else ''
        m_txt = f"{tbl_bit}{item['row_count']:,} 条"
    elif item.get('table_count'):
        m_txt = f"{item['table_count']} 张源表"
    elif item.get('proven_checkpoint'):
        m_txt = item['proven_checkpoint']
    else:
        m_txt = STATUS_LABELS.get(st, st)

    if is_prepared:
        tag_lbl = '待上 GPU 启动'
    elif has_issue and st == 'incomplete':
        tag_lbl = '含启动异常'
    elif has_issue and st == 'waiting_primary':
        tag_lbl = '仅完冒烟'
    elif is_latest and st == 'completed':
        tag_lbl = '最新完成'
    elif item.get('proven_checkpoint') and st == 'completed':
        tag_lbl = item['proven_checkpoint']
    else:
        tag_lbl = STATUS_LABELS.get(st, st)

    short_title = item.get('short_label') or item['name']
    sub_hint = item.get('h1') or item.get('role_detail') or ''
    if len(sub_hint) > 42:
        sub_hint = sub_hint[:41] + '…'

    node = {
        'id': f'{lid}-exp',
        'col': 0,
        'stage': item['stage_role'],
        'title': short_title,
        'status': st,
        'status_label': tag_lbl,
        'metric_text': m_txt,
        'time_text': _short_ts(item.get('completed_at') or item.get('updated_at')),
        'is_issue': has_issue,
        'is_latest': is_latest,
        'is_prepared': is_prepared,
    }
    return {
        'id': lid,
        'label': item['name'],
        'sublabel': sub_hint,
        'is_group': False,
        'member_count': 1,
        'task_names': [item['name']],
        'parent_name': item.get('primary_parent', ''),
        'status': st,
        'status_label': tag_lbl,
        'has_issue': has_issue,
        'is_latest': is_latest,
        'is_prepared': is_prepared,
        'is_sota': False,
        'row_count': item.get('row_count'),
        'table_count': item.get('table_count') or item.get('materialized_table_count') or 0,
        'output_path': item.get('output_path', ''),
        'launcher_script': item.get('launcher_script', ''),
        'diagnosis': item.get('diagnosis', ''),
        'evidence_files': item.get('evidence_files', []),
        'inner_shards_digest': item.get('inner_shards_digest', []),
        'nodes': [node],
        'edges': [],
    }


def _topic_cohort_lane(lid, prefix_label, members, stage_role):
    n = len(members)
    st = members[0]['status']
    total_rows = sum(m['row_count'] for m in members if type(m.get('row_count')) is int)
    latest_ts = max((m.get('updated_at') or 0.0 for m in members), default=0.0)
    sample_names = ' / '.join(m['name'][:18] for m in members[:3]) + ('…' if n > 3 else '')
    m_txt = f"{n} 项 · {total_rows:,} 条" if total_rows else f"{n} 项同构实验"
    tag_lbl = f"{n} 项{STATUS_LABELS.get(st, st)}"
    node = {
        'id': f'{lid}-grp',
        'col': 0,
        'stage': stage_role,
        'title': f"{prefix_label} ({n} 项)",
        'status': st,
        'status_label': tag_lbl,
        'metric_text': m_txt,
        'time_text': _short_ts(latest_ts),
        'is_issue': False,
        'is_latest': False,
        'is_prepared': (st == 'prepared'),
    }
    return {
        'id': lid,
        'label': f"{prefix_label} ({n} 项)",
        'sublabel': sample_names,
        'is_group': True,
        'member_count': n,
        'task_names': [m['name'] for m in members],
        'parent_name': '',
        'status': st,
        'status_label': tag_lbl,
        'has_issue': False,
        'is_latest': False,
        'is_prepared': (st == 'prepared'),
        'is_sota': False,
        'row_count': total_rows or None,
        'output_path': members[0].get('output_path', ''),
        'diagnosis': f"同阶段 {n} 个同构实验（状态均为 {STATUS_LABELS.get(st, st)}）" + (f"，累计 {total_rows:,} 条" if total_rows else ''),
        'evidence_files': members[0].get('evidence_files', []),
        'inner_shards_digest': [],
        'nodes': [node],
        'edges': [],
    }


def _generic_group_prefix(name):
    parts = [p for p in re.split(r'[_-]+', name) if p]
    if len(parts) >= 2 and len(parts[0]) <= 12 and len(parts[1]) <= 12:
        return f'{parts[0]}_{parts[1]}_*'
    if parts:
        return f'{parts[0]}_*'
    return name[:12]


def _build_topic_track_view(track_id, track_items, causal_links, max_uncollapsed=7):
    item_names = {it['name'] for it in track_items}
    active_links = [lk for lk in causal_links if lk['from'] in item_names and lk['to'] in item_names]
    connected_names = {lk['from'] for lk in active_links} | {lk['to'] for lk in active_links}
    parents_by_item = {}
    for lk in active_links:
        parents_by_item.setdefault(lk['to'], []).append(lk['from'])

    graph_rounds = []
    lane_id_by_item = {}
    lane_y_order_by_item = {}
    round_id_by_item = {}
    reference_lane_id = ''
    fallback_ref_id = ''
    issue_notes = []
    prepared_notes = []

    present_roles = [(r_id, r_label, r_sub) for r_id, r_label, r_sub in STAGE_ROLE_CATALOG if any(it['stage_role'] == r_id for it in track_items)]
    for dyn_idx, (s_role, s_label, s_sub) in enumerate(present_roles, start=1):
        stage_members = [it for it in track_items if it['stage_role'] == s_role]
        rid = f'stage-{dyn_idx}'
        s_title = f'第 {dyn_idx} 阶段 · {s_label}'

        # Barycenter ordering: align downstream items vertically with their upstream parents to minimize edge crossings
        def _member_sort_key(it):
            up_ys = [lane_y_order_by_item[p] for p in parents_by_item.get(it['name'], []) if p in lane_y_order_by_item]
            bary = (sum(up_ys) / len(up_ys)) if up_ys else 999.0
            return (
                round(bary, 2),
                it.get('sort_order_ts') or it.get('updated_at') or 0.0,
                it['name'],
            )

        stage_members.sort(key=_member_sort_key)

        expanded_lanes = [
            _topic_item_to_lane(f'{rid}-exp-{i + 1}', it)
            for i, it in enumerate(stage_members)
        ]

        lanes = []
        if len(stage_members) <= max_uncollapsed:
            for i, it in enumerate(stage_members, start=1):
                lid = f'{rid}-lane-{i}'
                ln = _topic_item_to_lane(lid, it)
                lanes.append(ln)
                lane_id_by_item[it['name']] = lid
                lane_y_order_by_item[it['name']] = i
                round_id_by_item[it['name']] = rid
        else:
            pools = {}
            order = []
            for it in stage_members:
                must_keep = (
                    it.get('has_issue')
                    or it['status'] in ('prepared', 'running')
                    or it.get('is_latest_completion')
                    or (it['name'] in connected_names and len(connected_names) <= 18)
                )
                if must_keep:
                    order.append(('single', it))
                else:
                    pkey = (_generic_group_prefix(it['name']), it['status'])
                    if pkey not in pools:
                        pools[pkey] = []
                        order.append(('pool', pkey))
                    pools[pkey].append(it)
            l_idx = 0
            for kind_tag, payload in order:
                l_idx += 1
                lid = f'{rid}-lane-{l_idx}'
                if kind_tag == 'single':
                    ln = _topic_item_to_lane(lid, payload)
                    lanes.append(ln)
                    lane_id_by_item[payload['name']] = lid
                    lane_y_order_by_item[payload['name']] = l_idx
                    round_id_by_item[payload['name']] = rid
                else:
                    grp_members = pools[payload]
                    if len(grp_members) >= 2:
                        ln = _topic_cohort_lane(lid, payload[0], grp_members, s_role)
                        lanes.append(ln)
                        for gm in grp_members:
                            lane_id_by_item[gm['name']] = lid
                            lane_y_order_by_item[gm['name']] = l_idx
                            round_id_by_item[gm['name']] = rid
                    else:
                        ln = _topic_item_to_lane(lid, grp_members[0])
                        lanes.append(ln)
                        lane_id_by_item[grp_members[0]['name']] = lid
                        lane_y_order_by_item[grp_members[0]['name']] = l_idx
                        round_id_by_item[grp_members[0]['name']] = rid

        for ln in lanes:
            if ln['status'] == 'completed' and not ln['has_issue']:
                if ln.get('is_latest'):
                    reference_lane_id = ln['id']
                elif not fallback_ref_id:
                    fallback_ref_id = ln['id']

        done_cnt = sum(1 for m in stage_members if m['status'] == 'completed')
        prep_cnt = sum(1 for m in stage_members if m['status'] == 'prepared')
        conf_cnt = sum(1 for m in stage_members if m['status'] == 'configured')
        issue_members = [m for m in stage_members if m.get('has_issue')]
        has_issue = bool(issue_members)

        if has_issue:
            r_status = 'attention'
            inc_any = any(m['status'] in ('incomplete', 'failed') for m in issue_members)
            if len(issue_members) == 1 and issue_members[0].get('batch_summary'):
                bs = issue_members[0]['batch_summary']
                b_bits = []
                if bs.get('incomplete'):
                    b_bits.append(f"{bs['incomplete']} 启动异常")
                if bs.get('waiting_primary') or bs.get('running') or bs.get('stalled'):
                    rem = bs['total'] - bs['completed']
                    b_bits.append(f"{rem} 项未完")
                badge_text = ('🔴 ' if inc_any else '⚠ ') + ' · '.join(b_bits or ['存在未完分片'])
            else:
                badge_text = ('🔴 ' if inc_any else '⚠ ') + f'{len(issue_members)} 项需关注'
            issue_notes.append(f"{s_label}（{', '.join(m['name'] for m in issue_members[:2])}）")
        elif prep_cnt:
            r_status = 'prepared'
            newest_prep = [m for m in stage_members if m['status'] == 'prepared'][-1]
            rows_hint = f" {round(newest_prep['row_count'] / 10000)}万行" if type(newest_prep.get('row_count')) is int and newest_prep['row_count'] >= 100000 else ''
            badge_text = f'🔵 {prep_cnt} 项待启动{rows_hint}'
            prepared_notes.append(f"{newest_prep['name']}（配置已就绪，尚未启动）")
        elif done_cnt == len(stage_members):
            r_status = 'completed'
            mat_sum = sum(m.get('materialized_table_count') or 0 for m in stage_members)
            if s_role == 'data_materialize' and mat_sum:
                badge_text = f'✅ {mat_sum} 表已入库'
            else:
                badge_text = f'✅ {done_cnt}/{len(stage_members)} 完成'
        else:
            r_status = 'healthy'
            bits = []
            if done_cnt:
                bits.append(f'{done_cnt} 完成')
            if conf_cnt:
                bits.append(f'{conf_cnt} 已配置')
            badge_text = ' · '.join(bits) or f'{len(stage_members)} 项'

        graph_rounds.append({
            'id': rid,
            'index': dyn_idx,
            'stage_role': s_role,
            'title': s_title,
            'subtitle': f'{len(stage_members)} 项 · {s_sub}',
            'status': r_status,
            'badge_text': badge_text,
            'has_issue': has_issue,
            'issue_summary': '；'.join(m['diagnosis'] for m in issue_members),
            'task_names': [m['name'] for m in stage_members],
            'lanes': lanes,
            'expanded_lanes': expanded_lanes[:60],
        })

    cross_edges = []
    seen_lane_edges = set()
    for lk in active_links:
        fl = lane_id_by_item.get(lk['from'])
        tl = lane_id_by_item.get(lk['to'])
        fr = round_id_by_item.get(lk['from'])
        tr = round_id_by_item.get(lk['to'])
        if not (fl and tl and fr and tr) or fl == tl:
            continue
        ekey = (fl, tl)
        if ekey in seen_lane_edges:
            continue
        seen_lane_edges.add(ekey)
        cross_edges.append({
            'from_round': fr,
            'to_round': tr,
            'from_lane': fl,
            'to_lane': tl,
            'kind': lk.get('kind', 'normal'),
            'label': lk.get('label', ''),
            'same_stage': (fr == tr),
        })

    sum_parts = [f"基于目录配置文件、脚本与产物引用解析出 {len(graph_rounds)} 个阶段（当前视图 {len(track_items)} 项实验）"]
    if issue_notes:
        sum_parts.append(f"卡点定位在：{'；'.join(issue_notes)}")
    if prepared_notes:
        sum_parts.append(f"下一步待启动：{'；'.join(prepared_notes[:2])}")
    summary = '；'.join(sum_parts) + '。'

    return {
        'track_id': track_id,
        'summary': summary,
        'reference_lane_id': reference_lane_id or fallback_ref_id,
        'rounds': graph_rounds,
        'cross_edges': cross_edges,
    }


def _has_exact_dir_mention(name, text):
    if not name or not text or name not in text:
        return False
    return bool(re.search(rf'(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_.-])', text))


def _inspect_topic_workspace(root, child_dirs, now, stall_seconds, authority_doc=None, prev_snap=None):
    """Sample-agnostic, content-proven multi-stage causal analyzer with incremental NAS caching."""
    root_resolved = root.resolve(strict=False)
    top_readme = _safe_read_text(root / 'README.md', root_resolved=root_resolved) if (root / 'README.md').is_file() else ''
    top_meta = _parse_readme_metadata(top_readme)
    top_md_texts = [top_readme]
    top_unstarted_notes = {}
    try:
        for entry in os.scandir(root):
            if entry.is_file(follow_symlinks=False) and entry.name.endswith('.md') and entry.name != 'README.md':
                txt = _safe_read_text(Path(entry.path), root_resolved=root_resolved)
                top_md_texts.append(txt)
                if _UNSTARTED_README_RE.search(txt):
                    stem = entry.name[:-3].replace('_variants', '')
                    top_unstarted_notes[stem] = entry.name
    except OSError:
        pass
    top_corpus = '\n'.join(t for t in top_md_texts if t)

    cand_dirs = [
        d for d in child_dirs[:200]
        if d.name not in ('terminal_logs', 'checkpoints', 'wandb', 'hdfs:')
    ]
    sibling_names = [d.name for d in cand_dirs]
    prev_dir_cache = (prev_snap or {}).get('_topic_dir_cache') if isinstance(prev_snap, dict) else None
    next_dir_cache = {}

    raw_items = {}
    cited_checkpoints = {}
    produced_table_to_dir = {}
    materialize_dirs = []
    nested_shards_flat = []
    all_recent_completions = []
    sample_paths = [str(root), *re.findall(r'(/mnt/[^\s`\'"]+)', top_readme)[:6]]
    latest_activity = _latest_mtime_in_dir(root)
    anomalies = []

    top_documented_tables = set(_extract_catalog_tables(top_readme))

    for d in cand_dirs:
        q_sig = _quick_dir_sig(d, sibling_count=len(sibling_names))
        cached_entry = prev_dir_cache.get(d.name) if isinstance(prev_dir_cache, dict) else None
        if (
            cached_entry
            and cached_entry.get('sig') == q_sig
            and cached_entry.get('item', {}).get('status') in ('completed', 'configured', 'prepared')
            and not cached_entry.get('is_dynamic_batch')
        ):
            c_item = copy.deepcopy(cached_entry['item'])
            raw_items[d.name] = c_item
            next_dir_cache[d.name] = cached_entry
            if (c_item.get('updated_at') or 0.0) > latest_activity:
                latest_activity = c_item['updated_at']
            for sib, ck in (cached_entry.get('cited_checkpoints') or {}).items():
                cited_checkpoints[sib] = ck
            for tbl in (cached_entry.get('produced_tables') or []):
                produced_table_to_dir[tbl] = d.name
            if c_item['stage_role'] == 'data_materialize' and (cached_entry.get('produced_tables') or c_item.get('materialized_table_count')):
                materialize_dirs.append(d.name)
            nested_shards_flat.extend(copy.deepcopy(cached_entry.get('nested_shards') or []))
            all_recent_completions.extend(copy.deepcopy(cached_entry.get('recent_completions') or []))
            anomalies.extend(copy.deepcopy(cached_entry.get('anomalies') or []))
            continue

        d_latest, d_fcount = _deep_latest_mtime(d, max_depth=5, max_files=200)
        if d_fcount == 0:
            continue
        if d_fcount == 1 and (d / 'SKILL.md').is_file():
            continue
        if d_latest > latest_activity:
            latest_activity = d_latest

        readme_path = d / 'README.md'
        readme_txt = _safe_read_text(readme_path, root_resolved=root_resolved) if readme_path.is_file() else ''
        rm_meta = _parse_readme_metadata(readme_txt)

        recipe_files = []
        if (d / 'exp_dir').is_dir() and not (d / 'exp_dir').is_symlink():
            recipe_files.extend(sorted(p for p in (d / 'exp_dir').glob('*.yaml') if _is_safe_file_target(p, root_resolved=root_resolved))[:3])
            recipe_files.extend(sorted(p for p in (d / 'exp_dir').glob('*.yml') if _is_safe_file_target(p, root_resolved=root_resolved))[:2])
        for top_cfg in ('data_recipe.yaml', 'config.yaml', 'train_config.yaml', 'recipe.yaml'):
            if _is_safe_file_target(d / top_cfg, root_resolved=root_resolved):
                recipe_files.append(d / top_cfg)
        recipe_txt = '\n'.join(_safe_read_text(rf, root_resolved=root_resolved) for rf in recipe_files[:3])
        recipe_uris = _RECIPE_URI_RE.findall(recipe_txt)
        consumed_tables = _extract_catalog_tables(recipe_txt)
        _uri_scheme_re = re.compile(r'^[a-z][a-z0-9_+-]*://', re.I)
        for u in recipe_uris:
            if not _uri_scheme_re.match(u) and not u.startswith(('/', '.')) and '.' in u and not u.lower().endswith(_FILE_LIKE_SUFFIXES):
                if u not in consumed_tables:
                    consumed_tables.append(u)
        data_ref_uris = [u for u in recipe_uris if _uri_scheme_re.match(u) or '/' in u]

        run_scripts = sorted(p for p in d.glob('run*.sh') if _is_safe_file_target(p, root_resolved=root_resolved))
        if not run_scripts:
            run_scripts = sorted(p for p in d.glob('train*.sh') if _is_safe_file_target(p, root_resolved=root_resolved))
        script_txt = '\n'.join(_safe_read_text(sh, max_bytes=32768, root_resolved=root_resolved) for sh in run_scripts[:3])
        combined_text = '\n'.join(x for x in (readme_txt, recipe_txt, script_txt) if x)
        if not rm_meta['max_steps']:
            m_ms = _MAX_STEPS_RE.search(combined_text)
            if m_ms:
                try:
                    rm_meta['max_steps'] = int(m_ms.group(1).replace(',', ''))
                except ValueError:
                    pass

        evidence_files = []
        if readme_txt:
            evidence_files.append('README.md')
        if recipe_files:
            rel_rf = recipe_files[0].relative_to(d).as_posix()
            evidence_files.append(rel_rf)
        if run_scripts:
            evidence_files.append(run_scripts[0].name)

        # Strict boundary cross-reference detection against sibling folders
        upstream_models = []
        upstream_data_dirs = []
        template_parent = ''
        local_cited_ckpts = {}
        for sib in sibling_names:
            if sib == d.name or not _has_exact_dir_mention(sib, combined_text):
                continue
            m_ck = re.search(rf'(?<![A-Za-z0-9_.-]){re.escape(sib)}/(?:[^\s`\'\"\n]{{0,140}}/)?(?:checkpoint-(\d+)|global_step[_-](\d+)|(final)\b)', combined_text)
            if m_ck:
                ck_str = f"checkpoint-{m_ck.group(1)}" if m_ck.group(1) else (f"global_step_{m_ck.group(2)}" if m_ck.group(2) else 'final')
                cited_checkpoints[sib] = ck_str
                local_cited_ckpts[sib] = ck_str
                if sib not in upstream_models:
                    upstream_models.append(sib)
                continue
            if re.search(rf'(?:MODEL_PATH|BASE_MODEL|TEACHER_MODEL|STUDENT_MODEL|--model(?:_name_or_path)?)[=\s]+[\'\"]?(?:\.\./)?{re.escape(sib)}(?:/|$|[\'\"\s])', combined_text):
                if sib not in upstream_models:
                    upstream_models.append(sib)
                continue
            if any(re.search(rf'(?:^|/){re.escape(sib)}(?:/|$)', su) for su in data_ref_uris) or re.search(rf'(?:SOURCE_EXP|DATA_DIR)[=\s]+[^\n]*?(?<![A-Za-z0-9_.-]){re.escape(sib)}(?![A-Za-z0-9_.-])', script_txt):
                if sib not in upstream_data_dirs:
                    upstream_data_dirs.append(sib)
                continue
            if re.search(rf'(?:把|复用|直接复用|reus(?:e|ing))\s*[`\'\"]?(?:\.\./)?{re.escape(sib)}(?![A-Za-z0-9_.-])', readme_txt, re.I):
                if sib not in upstream_data_dirs:
                    upstream_data_dirs.append(sib)
                continue
            if not template_parent and re.search(rf'(?:仿照|基于|复制相邻的|沿用|based on|derived from)\s*[`\'\"]?(?:\.\./)?{re.escape(sib)}(?![A-Za-z0-9_.-])', readme_txt, re.I):
                template_parent = sib

        low_name = d.name.lower()
        summary_files = _bounded_find_files(d / 'logs', lambda fn: fn == 'summary.json', max_depth=4, max_results=40) if (d / 'logs').is_dir() else []
        mat_tables = {}
        mat_cited_files = []
        for sf in summary_files:
            sdoc = _safe_read_json(sf)
            if isinstance(sdoc, dict):
                _collect_materialized_tables(sdoc, mat_tables, mat_cited_files)

        has_mat_kw = bool(re.search(r'(?:^|[_-])(?:materialize|preprocess|dataset_build|data_build|pseudo_selection|threshold_study|filtered|etl)(?:$|[_-]|\d)', low_name))
        is_mat_dir = bool(mat_tables or (has_mat_kw and not run_scripts))

        is_infer_kw = bool(re.search(r'(?:^|[_-])(?:infer|inference|predict|rollout|sample_gen)(?:$|[_-]|\d)', low_name))
        prev_nested_sh_cache = cached_entry.get('shard_cache') if isinstance(cached_entry, dict) else None
        nested_batch = (
            _inspect_nested_batch(d, now, stall_seconds, authority_doc, prev_shard_cache=prev_nested_sh_cache)
            if (not is_mat_dir and (is_infer_kw or not (readme_txt or recipe_files or run_scripts)))
            else None
        )
        direct_mfs = (
            _bounded_find_files(d, lambda fn: fn.endswith('manifest.json'), max_depth=4, max_results=12)
            if (not is_mat_dir and nested_batch is None and not run_scripts and not recipe_files)
            else []
        )
        is_eval_dir = bool(
            not is_mat_dir
            and nested_batch is None
            and not run_scripts
            and not recipe_files
            and (
                re.search(r'(?:^|[_-])(?:eval|evaluation|benchmark|bench|scoring|leaderboard)(?:$|[_-]|\d)', low_name)
                or (d / 'eval_results.json').is_file()
            )
        )
        has_train_signal = bool(
            recipe_files
            or run_scripts
            or (d / 'results').is_dir()
            or (d / 'checkpoints').is_dir()
            or (d / 'trainer_state.json').is_file()
            or re.search(r'(?:^|[_-])(?:sft|pretrain|cpt|gkd|distill|kd|dpo|ppo|grpo|rlhf|rm|train|finetune|ft)(?:$|[_-]|\d)', low_name)
        )

        if is_mat_dir:
            stage_role = 'data_materialize'
        elif nested_batch is not None or is_infer_kw or direct_mfs:
            stage_role = 'batch_infer'
        elif is_eval_dir:
            stage_role = 'evaluation'
        elif has_train_signal:
            is_post_kw = bool(re.search(r'(?:^|[_-])(?:gkd|distill|kd|dpo|ppo|grpo|rlhf|align|pseudo)(?:$|[_-]|\d)', low_name))
            is_base_kw = bool(re.search(r'(?:^|[_-])(?:sft|pretrain|cpt|base)(?:$|[_-]|\d)', low_name))
            if is_base_kw and not is_post_kw and not upstream_models:
                stage_role = 'base_train'
            elif is_post_kw or upstream_models:
                stage_role = 'post_train'
            else:
                stage_role = 'base_train' if is_base_kw else 'post_train'
        else:
            stage_role = 'unclassified'

        item = {
            'name': d.name,
            'short_label': d.name,
            'stage_role': stage_role,
            'h1': rm_meta['h1'],
            'summary_line': rm_meta['summary_line'],
            'row_count': rm_meta['row_count'],
            'max_steps': rm_meta['max_steps'],
            'table_count': len(consumed_tables),
            'consumed_tables': consumed_tables,
            'explicit_unstarted': rm_meta['explicit_unstarted'] or any(d.name.startswith(pref) for pref in top_unstarted_notes),
            'cleared_ckpt': rm_meta['cleared_ckpt'],
            'upstream_models': upstream_models,
            'upstream_data_dirs': upstream_data_dirs,
            'template_parent': template_parent,
            'mat_cited_files': mat_cited_files,
            'launcher_script': run_scripts[0].name if run_scripts else '',
            'evidence_files': evidence_files,
            'updated_at': d_latest,
            'sort_order_ts': d_latest,
            'completed_at': None,
            'output_path': str(d),
            'status': 'configured',
            'has_issue': False,
            'is_latest_completion': False,
            'proven_checkpoint': '',
            'materialized_table_count': 0,
            'batch_summary': None,
            'inner_shards_digest': [],
            'metrics': {},
            'diagnosis': '',
        }
        dir_nested_shards = []
        dir_recent_comps = []
        dir_produced_tables = []

        if stage_role == 'data_materialize':
            if mat_tables or low_name.startswith('materialize'):
                materialize_dirs.append(d.name)
                for tbl in mat_tables:
                    produced_table_to_dir[tbl] = d.name
                    dir_produced_tables.append(tbl)
                eff_mat_count = len(mat_tables) or len(top_documented_tables)
                mat_rows = sum(v for v in mat_tables.values() if type(v) is int)
                item['materialized_table_count'] = eff_mat_count
                item['row_count'] = mat_rows or item['row_count']
                item['status'] = 'completed' if (mat_tables or summary_files) else 'configured'
                item['completed_at'] = d_latest if item['status'] == 'completed' else None
                if summary_files:
                    item['evidence_files'].append(f"logs/*/summary.json ({len(summary_files)} 份)")
                item['diagnosis'] = f"已物化 {eff_mat_count} 张数据表" + (f"（{len(summary_files)} 份 summary.json 日志）" if summary_files else '')
            else:
                has_res = (d / 'results.json').is_file() or (d / '_SUCCESS').is_file()
                item['status'] = 'completed' if has_res else 'configured'
                item['completed_at'] = d_latest if has_res else None
                item['diagnosis'] = rm_meta['h1'] or rm_meta['summary_line'] or '数据构建与筛选配置'

        elif stage_role == 'batch_infer':
            if nested_batch is not None:
                prim = nested_batch['primary_stage']
                ps = nested_batch['stage_summary'][prim]
                hc = nested_batch['health']['counts']
                w_pref = nested_batch.get('wrapper_prefix', '')
                item['row_count'] = ps.get('rows') or None
                item['batch_summary'] = {
                    'wrapper': w_pref,
                    'primary_stage': prim,
                    'total': hc['total'],
                    'completed': hc['completed'],
                    'running': hc['running'],
                    'stalled': hc['stalled'],
                    'incomplete': hc['incomplete'],
                    'waiting_primary': hc['waiting_primary'],
                    'rows': ps.get('rows') or 0,
                }
                item['evidence_files'].append(f"{w_pref + '/' if w_pref else ''}*/manifest.json ({hc['completed']}/{hc['total']})")

                # Always expose ALL shards (up to 32) so the bottom inspector & search see all 14 shards!
                digest_rows = []
                for sh in nested_batch.get('shards') or []:
                    sh_full_name = f"{d.name}/{w_pref}/{sh['name']}" if w_pref else f"{d.name}/{sh['name']}"
                    sh_rec = {
                        'parent_experiment': d.name,
                        'wrapper': w_pref,
                        'name': sh['name'],
                        'qualified_name': sh_full_name,
                        'status': sh['status'],
                        'status_label': sh['status_label'],
                        'status_detail': f"[{d.name}] {sh['status_detail']}",
                        'is_latest_completion': bool(sh.get('is_latest_completion')),
                        'is_skipped_hint': bool(sh.get('is_skipped_hint')),
                        'row_count': sh.get('row_count'),
                        'smoke_row_count': sh.get('smoke_row_count'),
                        'output_path': sh.get('output_path', ''),
                        'input_path': sh.get('input_path', ''),
                        'valid_rate': sh.get('valid_rate'),
                        'started_at': sh.get('started_at'),
                        'completed_at': sh.get('completed_at'),
                        'updated_at': sh.get('updated_at'),
                    }
                    dir_nested_shards.append(sh_rec)
                    digest_rows.append({
                        'name': sh['name'],
                        'qualified_name': sh_full_name,
                        'status': sh['status'],
                        'status_label': sh['status_label'],
                        'detail': sh['status_detail'],
                        'is_latest': bool(sh.get('is_latest_completion')),
                        'output_path': sh.get('output_path', ''),
                        'input_path': sh.get('input_path', ''),
                    })
                digest_rows.sort(key=lambda r: (
                    0 if r['status'] in ('incomplete', 'failed') else (
                        1 if r['status'] in ('stalled', 'waiting_primary') else (
                            2 if r['status'] == 'running' else (3 if r['is_latest'] else 4)
                        )
                    ),
                    r['name'],
                ))
                item['inner_shards_digest'] = digest_rows[:64]
                nested_shards_flat.extend(dir_nested_shards)

                if hc['completed'] == hc['total'] and hc['total'] > 0:
                    item['status'] = 'completed'
                    item['completed_at'] = (nested_batch.get('latest_completion') or {}).get('completed_at') or d_latest
                    item['diagnosis'] = f"全部 {hc['total']}/{hc['total']} 个推理分片已完成" + (f"（累计 {ps['rows']:,} 条）" if ps.get('rows') else '')
                else:
                    if hc.get('failed'):
                        item['status'] = 'failed'
                        item['has_issue'] = True
                    elif hc['incomplete'] > 0:
                        item['status'] = 'incomplete'
                        item['has_issue'] = True
                    elif hc['stalled'] > 0:
                        item['status'] = 'stalled'
                        item['has_issue'] = True
                    elif hc['running'] > 0:
                        item['status'] = 'running'
                        item['has_issue'] = bool(hc['waiting_primary'] > 0)
                    else:
                        item['status'] = 'waiting_primary'
                        item['has_issue'] = True
                    item['diagnosis'] = nested_batch['health']['summary']
                    for anom in nested_batch.get('anomalies') or []:
                        anomalies.append(dict(anom, message=f"[{d.name}] {anom['message']}"))

                if nested_batch.get('latest_completion'):
                    lc = dict(nested_batch['latest_completion'])
                    if lc.get('output_path'):
                        sample_paths.append(lc['output_path'])
                    lc['name'] = f"{d.name}/{w_pref + '/' if w_pref else ''}{lc['name']}" if hc['completed'] < hc['total'] else d.name
                    dir_recent_comps.append(lc)
                    all_recent_completions.extend(dir_recent_comps)
            else:
                mfs = direct_mfs or _bounded_find_files(d, lambda fn: fn.endswith('manifest.json'), max_depth=4, max_results=12)
                has_full_mf = any('smoke' not in mf.parts for mf in mfs)
                sum_rows = 0
                out_p = ''
                for mf in mfs:
                    if 'smoke' in mf.parts and has_full_mf:
                        continue
                    mdoc = _safe_read_json(mf)
                    if isinstance(mdoc, dict):
                        op, ip, rc = _extract_paths_and_rows(mdoc, fallback_dir=mf.parent)
                        if type(rc) is int:
                            sum_rows += rc
                        if op and not out_p:
                            out_p = op
                        if ip:
                            sample_paths.append(ip)
                if mfs and has_full_mf:
                    item['status'] = 'completed'
                    item['completed_at'] = d_latest
                    item['row_count'] = sum_rows or item['row_count']
                    item['output_path'] = out_p or str(d)
                    item['evidence_files'].append(mfs[0].relative_to(d).as_posix())
                    item['diagnosis'] = f"推理已完成（{len(mfs)} 份 manifest" + (f" · {sum_rows:,} 条）" if sum_rows else '）')
                elif mfs:
                    item['status'] = 'waiting_primary'
                    item['has_issue'] = True
                    item['evidence_files'].append(mfs[0].relative_to(d).as_posix())
                    item['diagnosis'] = '仅存在 smoke 冒烟 manifest，未生成全量推理结果'
                else:
                    item['status'] = 'pending'
                    item['diagnosis'] = '尚未生成推理 manifest'

        elif stage_role == 'evaluation':
            eval_doc = None
            for ef in ('eval_results.json', 'metrics.json', 'results.json', 'summary.json'):
                if (d / ef).is_file():
                    eval_doc = _safe_read_json(d / ef)
                    if eval_doc is not None:
                        item['evidence_files'].append(ef)
                        break
            if isinstance(eval_doc, dict):
                item['metrics'] = _extract_numeric_metrics(eval_doc)
                item['status'] = 'completed'
                item['completed_at'] = d_latest
                m_str = ' · '.join(f'{k}={v}' for k, v in list(item['metrics'].items())[:3])
                item['diagnosis'] = f"评测已完成{('（' + m_str + '）') if m_str else ''}"
            else:
                item['status'] = 'configured'
                item['diagnosis'] = rm_meta['h1'] or '评测目录已就绪'

        elif stage_role in ('base_train', 'post_train'):
            train_art = _scan_deep_training_artifacts(d, now, stall_seconds, expected_max_steps=item['max_steps'])
            log_errs = _scan_log_errors(d)
            stats_files = sorted(p for p in (d / 'data').glob('*.stats.json') if p.is_file()) if (d / 'data').is_dir() else []
            if stats_files:
                item['evidence_files'].append(f"data/{stats_files[0].name}")
            if train_art['metrics']:
                item['metrics'] = train_art['metrics']
            if train_art['is_active']:
                item['status'] = 'running'
                item['diagnosis'] = f"训练进行中（活跃文件更新于 {_short_ts(train_art['latest_mtime'])}）"
            elif log_errs and not train_art['is_completed']:
                item['status'] = 'failed'
                item['has_issue'] = True
                item['diagnosis'] = log_errs[0]['message']
                anomalies.append({'kind': 'log_error', 'shards': [d.name], 'message': f"[{d.name}] {log_errs[0]['message']}"})
            elif train_art['is_stalled']:
                item['status'] = 'stalled'
                item['has_issue'] = True
                ck_hint = f"（当前停留于 {train_art['best_checkpoint']}）" if train_art.get('best_checkpoint') else ''
                item['diagnosis'] = f"训练未跑满且超时无更新{ck_hint}"
                anomalies.append({'kind': 'stalled', 'shards': [d.name], 'message': f"[{d.name}] {item['diagnosis']}"})
            elif train_art['is_completed'] or item['cleared_ckpt'] or stats_files:
                item['status'] = 'completed'
                item['completed_at'] = train_art['latest_mtime'] or d_latest
                item['proven_checkpoint'] = train_art['best_checkpoint'] or item['cleared_ckpt']
                ck_bit = f"（产出 {item['proven_checkpoint']}）" if item['proven_checkpoint'] else ''
                item['diagnosis'] = (rm_meta['h1'] or '训练已完成') + ck_bit
            elif item['explicit_unstarted']:
                item['status'] = 'prepared'
                tbl_bit = f"{item['table_count']} 张表" if item['table_count'] else ''
                row_bit = f"{item['row_count']:,} 行" if type(item.get('row_count')) is int else ''
                st_bit = f"预算 {item['max_steps']:,} 步" if item.get('max_steps') else ''
                spec_join = ' · '.join(x for x in (tbl_bit, row_bit, st_bit) if x)
                item['diagnosis'] = f"已完成配置与脚本检查，尚未启动训练{('（' + spec_join + '）') if spec_join else ''}"
            else:
                item['status'] = 'configured'
                tbl_bit = f"{item['table_count']} 张表" if item['table_count'] else ''
                row_bit = f"{item['row_count']:,} 行" if type(item.get('row_count')) is int else ''
                st_bit = f"预算 {item['max_steps']:,} 步" if item.get('max_steps') else ''
                spec_join = ' · '.join(x for x in (tbl_bit, row_bit, st_bit) if x)
                item['diagnosis'] = f"{rm_meta['h1'] or '训练配置已就绪'}{('（' + spec_join + '）') if spec_join else ''}"

        else:
            # Unclassified auxiliary / custom directory — never force into training or distillation
            has_done = (d / 'results.json').is_file() or (d / 'metrics.json').is_file() or (d / '_SUCCESS').is_file()
            item['status'] = 'completed' if has_done else 'configured'
            item['completed_at'] = d_latest if has_done else None
            item['diagnosis'] = rm_meta['h1'] or rm_meta['summary_line'] or '未归类实验/辅助目录'

        raw_items[d.name] = item
        is_dyn_batch = bool(nested_batch is not None and item['status'] != 'completed')
        if item['status'] in ('completed', 'configured', 'prepared'):
            next_dir_cache[d.name] = {
                'sig': q_sig,
                'is_dynamic_batch': is_dyn_batch,
                'shard_cache': (nested_batch or {}).get('_shard_cache') if nested_batch else None,
                'item': copy.deepcopy(item),
                'cited_checkpoints': local_cited_ckpts,
                'produced_tables': dir_produced_tables,
                'nested_shards': copy.deepcopy(dir_nested_shards),
                'recent_completions': copy.deepcopy(dir_recent_comps),
                'anomalies': [],
            }

    if not raw_items:
        return None

    # Only claim top-level README tables for single materialize dir when NOT already consumed as raw input by a base_train dir
    base_consumed_tables = {
        tbl for it in raw_items.values() if it['stage_role'] == 'base_train' for tbl in it['consumed_tables']
    }
    if len(materialize_dirs) == 1:
        m_only = materialize_dirs[0]
        for tbl in top_documented_tables:
            if tbl not in produced_table_to_dir and tbl not in base_consumed_tables:
                produced_table_to_dir[tbl] = m_only

    # Refine base_train vs post_train once produced_table_to_dir is known:
    # Any training dir consuming materialized workspace tables belongs in post_train!
    for it in raw_items.values():
        if it['stage_role'] == 'base_train' and any(t in produced_table_to_dir for t in it['consumed_tables']):
            it['stage_role'] = 'post_train'

    # Pass 2: Apply cross-experiment checkpoint proofs from downstream files & top-level README
    for sib in sibling_names:
        if sib in raw_items and sib not in cited_checkpoints and _has_exact_dir_mention(sib, top_corpus):
            m_top_ck = re.search(rf'(?<![A-Za-z0-9_.-]){re.escape(sib)}/(?:[^\s`\'\"\n]{{0,140}}/)?checkpoint-(\d+)', top_corpus)
            if m_top_ck:
                cited_checkpoints[sib] = f"checkpoint-{m_top_ck.group(1)}"

    for sib_name, ckpt_name in cited_checkpoints.items():
        if sib_name in raw_items:
            it = raw_items[sib_name]
            it['proven_checkpoint'] = ckpt_name
            if it['status'] in ('prepared', 'configured', 'pending'):
                it['status'] = 'completed'
                it['completed_at'] = it['updated_at']
                row_bit = f" · {it['row_count']:,} 条" if type(it.get('row_count')) is int else ''
                it['diagnosis'] = f"{it['h1'] or sib_name} 已完成（下游实验引用其产出权重 {ckpt_name}{row_bit}）"

    # Pass 3: Build strictly content-proven causal edges (zero hardcoded folder names!)
    causal_links = []
    seen_links = set()

    def _add_link(src, dst, kind='normal', label=''):
        if not src or not dst or src == dst or src not in raw_items or dst not in raw_items:
            return
        if (src, dst) in seen_links:
            return
        seen_links.add((src, dst))
        causal_links.append({'from': src, 'to': dst, 'kind': kind, 'label': label})

    # 3a. Parse top-level README markdown sections for co-cited sibling pipelines (skipping broad summary sections citing > 4 dirs)
    for sec in re.split(r'\n(?=##+ )', top_corpus):
        if not sec.strip():
            continue
        sec_sibs = [s for s in sibling_names if s in raw_items and _has_exact_dir_mention(s, sec)]
        if len(sec_sibs) > 4:
            continue
        sec_tables = [t for t in _extract_catalog_tables(sec) if t in produced_table_to_dir]
        sec_mat_dirs = {produced_table_to_dir[t] for t in sec_tables} | {s for s in sec_sibs if raw_items[s]['stage_role'] == 'data_materialize'}
        sec_infer_dirs = [s for s in sec_sibs if raw_items[s]['stage_role'] == 'batch_infer']
        sec_base_dirs = [s for s in sec_sibs if raw_items[s]['stage_role'] == 'base_train']
        for b_dir in sec_base_dirs:
            for i_dir in sec_infer_dirs:
                i_it = raw_items[i_dir]
                ek = 'fault' if i_it['status'] in ('incomplete', 'failed') else ('blocked' if i_it['has_issue'] else 'normal')
                _add_link(b_dir, i_dir, ek, '')
        for i_dir in sec_infer_dirs:
            i_it = raw_items[i_dir]
            ek = 'blocked' if i_it.get('has_issue') else 'normal'
            for m_dir in sec_mat_dirs:
                _add_link(i_dir, m_dir, ek, '')

    # 3b. Direct summary.json input file citations inside data_materialize dirs
    for m_dir in materialize_dirs:
        m_files_blob = '\n'.join(raw_items[m_dir].get('mat_cited_files') or [])
        if m_files_blob:
            for s_name, s_it in raw_items.items():
                if s_it['stage_role'] == 'batch_infer' and _has_exact_dir_mention(s_name, m_files_blob):
                    _add_link(s_name, m_dir, 'blocked' if s_it.get('has_issue') else 'normal', '')

    # 3c. Per-item content citations: data reuse, template derivation, recipe table superset, materialized table join, and checkpoint citations
    for name, it in raw_items.items():
        for u_data in it['upstream_data_dirs']:
            same_role = raw_items.get(u_data, {}).get('stage_role') == it['stage_role']
            _add_link(u_data, name, 'progression' if same_role else 'normal', '')
            if not it.get('primary_parent'):
                it['primary_parent'] = u_data

        matched_mat_dirs = {}
        for tbl in it['consumed_tables']:
            p_dir = produced_table_to_dir.get(tbl)
            if p_dir and p_dir != name:
                matched_mat_dirs[p_dir] = matched_mat_dirs.get(p_dir, 0) + 1
        for p_dir, t_cnt in matched_mat_dirs.items():
            ek = 'progression' if it['status'] == 'prepared' else 'normal'
            _add_link(p_dir, name, ek, f'{t_cnt} 表')
            if not it.get('primary_parent'):
                it['primary_parent'] = p_dir

        if it['template_parent'] and it['template_parent'] in raw_items:
            _add_link(it['template_parent'], name, 'progression', '')
            it['primary_parent'] = it['template_parent']
        elif len(it['consumed_tables']) >= 2 and it['stage_role'] == 'post_train':
            # Content-proven recipe table superset progression within the same upstream model cohort!
            my_set = set(it['consumed_tables'])
            my_mods = tuple(sorted(it['upstream_models']))
            best_sub = None
            best_sub_len = 0
            for cand_name, cand_it in raw_items.items():
                if cand_name == name or cand_it['stage_role'] != it['stage_role']:
                    continue
                if my_mods and tuple(sorted(cand_it['upstream_models'])) != my_mods:
                    continue
                c_set = set(cand_it['consumed_tables'])
                if len(c_set) >= 1 and c_set < my_set and len(c_set) > best_sub_len:
                    best_sub = cand_name
                    best_sub_len = len(c_set)
            if best_sub:
                _add_link(best_sub, name, 'progression', f"{best_sub_len}→{len(my_set)} 表")
                it['primary_parent'] = best_sub

    # Add direct checkpoint links only when not already represented through an intra-stage parent sharing that same model
    for name, it in raw_items.items():
        parent_it = raw_items.get(it.get('primary_parent') or '')
        parent_mods = set(parent_it.get('upstream_models') or []) if parent_it and parent_it['stage_role'] == it['stage_role'] else set()
        for u_mod in it['upstream_models']:
            if u_mod in parent_mods:
                continue
            ck = raw_items.get(u_mod, {}).get('proven_checkpoint', '')
            _add_link(u_mod, name, 'normal', ck)
            if not it.get('primary_parent'):
                it['primary_parent'] = u_mod

    # Pass 4: Dynamic, project-agnostic Track Discovery (active causal frontier + auto-detected scale cohorts + all)
    items_list = list(raw_items.values())
    adj_fwd = {}
    adj_rev = {}
    for lk in causal_links:
        adj_fwd.setdefault(lk['from'], set()).add(lk['to'])
        adj_rev.setdefault(lk['to'], set()).add(lk['from'])

    shared_hubs = set(materialize_dirs)

    def _scale_sort_key(tok):
        m = re.match(r'^(\d+(?:\.\d+)?)([mkb])$', tok.lower())
        if not m:
            return (0.0, tok)
        mult = {'k': 1e3, 'm': 1e6, 'b': 1e9}.get(m.group(2), 1.0)
        return (float(m.group(1)) * mult, tok)

    def _extract_item_scale_toks(it, token_re):
        toks = sorted({m.lower() for m in token_re.findall(it['name'].lower())}, key=_scale_sort_key)
        if not toks and it['consumed_tables']:
            toks = sorted({m.lower() for m in token_re.findall(' '.join(it['consumed_tables']).lower())}, key=_scale_sort_key)
        if not toks and it.get('batch_summary') and it['batch_summary'].get('wrapper'):
            w_tok = it['batch_summary']['wrapper'].lower()
            if token_re.search(w_tok):
                toks = [w_tok]
        return toks

    # Prefer data-scale cohorts (e.g. 1m, 2m, 3m, 200k) when >= 2 exist; otherwise fall back to model-size cohorts (e.g. 7b, 72b)
    chosen_re = _DATA_SCALE_TOKEN_RE
    data_scale_probe = {}
    for it in items_list:
        if it['name'] in shared_hubs:
            continue
        for tk in _extract_item_scale_toks(it, _DATA_SCALE_TOKEN_RE)[:1]:
            data_scale_probe[tk] = data_scale_probe.get(tk, 0) + 1
    if sum(1 for c in data_scale_probe.values() if c >= 3) < 2:
        chosen_re = _MODEL_SIZE_TOKEN_RE

    scale_buckets = {}
    item_primary_scale = {}
    for it in items_list:
        if it['name'] in shared_hubs:
            continue
        toks = _extract_item_scale_toks(it, chosen_re)
        if toks:
            item_primary_scale[it['name']] = toks[0]
            scale_buckets.setdefault(toks[0], []).append(it['name'])

    def _causal_closure(seed_names, allowed_scales=None):
        vis = set(seed_names)
        queue = list(seed_names)
        while queue:
            cur = queue.pop(0)
            # Do not traverse backwards through a shared materialization hub into unrelated scale cohorts!
            if cur in shared_hubs and allowed_scales is not None:
                continue
            for nxt in adj_rev.get(cur, ()):
                nxt_sc = item_primary_scale.get(nxt)
                if allowed_scales is not None and nxt_sc and nxt_sc not in allowed_scales:
                    continue
                if nxt not in vis:
                    vis.add(nxt)
                    queue.append(nxt)
            for fwd_nxt in adj_fwd.get(cur, ()):
                if raw_items.get(fwd_nxt, {}).get('stage_role') == 'evaluation':
                    fwd_sc = item_primary_scale.get(fwd_nxt)
                    if allowed_scales is None or not fwd_sc or fwd_sc in allowed_scales:
                        vis.add(fwd_nxt)
        return vis

    major_scales = [
        (sk, members)
        for sk, members in sorted(
            scale_buckets.items(),
            key=lambda kv: (-max((raw_items[n].get('updated_at') or 0.0) for n in kv[1]), kv[0]),
        )
        if len(members) >= 3
    ]

    tracks_meta = []
    track_views = {}
    if len(items_list) > 12 and len(major_scales) >= 2:
        lead_scale, lead_names = major_scales[0]
        lead_set = _causal_closure(set(lead_names), allowed_scales={lead_scale})
        for h in shared_hubs:
            if any((lk['from'] == h and lk['to'] in lead_set) or (lk['to'] == h and lk['from'] in lead_set) for lk in causal_links):
                lead_set.add(h)
        lead_items = [it for it in items_list if it['name'] in lead_set]
        tv_lead = _build_topic_track_view(f'scale_{lead_scale}', lead_items, causal_links, max_uncollapsed=10)
        track_views[f'scale_{lead_scale}'] = tv_lead
        tracks_meta.append({
            'id': f'scale_{lead_scale}',
            'label': f'{lead_scale.upper()} 当前主线 ({len(lead_items)})',
            'count': len(lead_items),
            'has_issue': any(r['has_issue'] for r in tv_lead['rounds']),
        })
        default_track = f'scale_{lead_scale}'

        other_scales = major_scales[1:]
        other_scale_set_names = {sk for sk, _ in other_scales}
        other_scale_label = ' / '.join(sk.upper() for sk, _ in other_scales[:3])
        other_seed = set()
        for _, mnames in other_scales:
            other_seed.update(mnames)
        if other_seed:
            other_full = _causal_closure(other_seed, allowed_scales=other_scale_set_names)
            for h in shared_hubs:
                if any((lk['from'] == h and lk['to'] in other_full) or (lk['to'] == h and lk['from'] in other_full) for lk in causal_links):
                    other_full.add(h)
            other_items = [it for it in items_list if it['name'] in other_full]
            tv_other = _build_topic_track_view('scale_compare', other_items, causal_links, max_uncollapsed=8)
            track_views['scale_compare'] = tv_other
            tracks_meta.append({
                'id': 'scale_compare',
                'label': f'{other_scale_label} 规模对照 ({len(other_items)})',
                'count': len(other_items),
                'has_issue': any(r['has_issue'] for r in tv_other['rounds']),
            })

        covered = {it['name'] for it in lead_items} | other_seed
        rest_names = [it['name'] for it in items_list if it['name'] not in covered or it['name'] in shared_hubs]
        if len(rest_names) > len(shared_hubs) + 1:
            rest_items = [it for it in items_list if it['name'] in set(rest_names)]
            tv_rest = _build_topic_track_view('other_cohorts', rest_items, causal_links, max_uncollapsed=7)
            track_views['other_cohorts'] = tv_rest
            tracks_meta.append({
                'id': 'other_cohorts',
                'label': f'其他分组与消融 ({len(rest_items)})',
                'count': len(rest_items),
                'has_issue': any(r['has_issue'] for r in tv_rest['rounds']),
            })

        tv_all = _build_topic_track_view('all', items_list, causal_links, max_uncollapsed=7)
        track_views['all'] = tv_all
        tracks_meta.append({
            'id': 'all',
            'label': f'全部实验 ({len(items_list)})',
            'count': len(items_list),
            'has_issue': any(r['has_issue'] for r in tv_all['rounds']),
        })
    else:
        cutoff = latest_activity - 14 * 86400 if latest_activity else 0
        recent_seed = {
            it['name'] for it in items_list
            if (it.get('updated_at') or 0) >= cutoff or it.get('has_issue') or it['status'] in ('prepared', 'running')
        }
        frontier_names = _causal_closure(recent_seed)
        for lk in causal_links:
            if lk['from'] in recent_seed:
                frontier_names.add(lk['to'])
        frontier_items = [it for it in items_list if it['name'] in frontier_names]
        if 2 <= len(frontier_items) < len(items_list):
            tv_act = _build_topic_track_view('active', frontier_items, causal_links, max_uncollapsed=9)
            tv_all = _build_topic_track_view('all', items_list, causal_links, max_uncollapsed=7)
            track_views['active'] = tv_act
            track_views['all'] = tv_all
            tracks_meta = [
                {'id': 'active', 'label': f'当前活跃主线 ({len(frontier_items)})', 'count': len(frontier_items), 'has_issue': any(r['has_issue'] for r in tv_act['rounds'])},
                {'id': 'all', 'label': f'全部实验 ({len(items_list)})', 'count': len(items_list), 'has_issue': any(r['has_issue'] for r in tv_all['rounds'])},
            ]
            default_track = 'active'
        else:
            tv_all = _build_topic_track_view('all', items_list, causal_links, max_uncollapsed=8)
            track_views['all'] = tv_all
            tracks_meta = [{'id': 'all', 'label': f'全部实验 ({len(items_list)})', 'count': len(items_list), 'has_issue': any(r['has_issue'] for r in tv_all['rounds'])}]
            default_track = 'all'

    def_view = track_views[default_track]
    research_graph = {
        'kind': 'topic_pipeline',
        'basis': 'file_content_cross_reference',
        'basis_label': '基于配置文件、脚本与产物引用交叉推导',
        'default_track': default_track,
        'tracks': tracks_meta,
        'track_views': track_views,
        'summary': def_view['summary'],
        'reference_lane_id': def_view['reference_lane_id'],
        'rounds': def_view['rounds'],
        'cross_edges': def_view['cross_edges'],
    }

    completed_items = sorted(
        [it for it in items_list if it['status'] == 'completed'],
        key=lambda x: (x.get('completed_at') or x.get('updated_at') or 0.0, x['name']),
        reverse=True,
    )
    for it in completed_items[:10]:
        all_recent_completions.append({
            'name': it['name'],
            'stage': it['stage_role'],
            'row_count': it.get('row_count'),
            'output_path': it.get('output_path') or str(root / it['name']),
            'input_path': '',
            'completed_at': it.get('completed_at') or it.get('updated_at'),
            'completed_at_text': _fmt_ts(it.get('completed_at') or it.get('updated_at')),
            'is_latest_wave': False,
        })
    all_recent_completions.sort(key=lambda r: (r.get('completed_at') or 0.0, r['name']), reverse=True)
    newest_comp_ts = (all_recent_completions[0].get('completed_at') or 0.0) if all_recent_completions else 0.0
    for rc in all_recent_completions:
        if newest_comp_ts and rc.get('completed_at') and (newest_comp_ts - rc['completed_at']) <= 6 * 3600:
            rc['is_latest_wave'] = True
    latest_completion = next(
        (rc for rc in all_recent_completions if rc.get('is_latest_wave') and str(rc.get('output_path', '')).endswith(('.gz', '.jsonl', '.parquet'))),
        all_recent_completions[0] if all_recent_completions else None,
    )
    latest_names = {rc['name'].split('/')[0] for rc in all_recent_completions if rc.get('is_latest_wave')}
    for it in items_list:
        if it['name'] in latest_names and it['status'] == 'completed':
            it['is_latest_completion'] = True

    prepared_items = sorted(
        [it for it in items_list if it['status'] == 'prepared'],
        key=lambda x: (x.get('updated_at') or 0.0, x['name']),
        reverse=True,
    )
    if prepared_items:
        newest_p = prepared_items[0]
        p_rows = f"（{newest_p['table_count']} 张表 · {newest_p['row_count']:,} 行）" if (newest_p.get('table_count') and type(newest_p.get('row_count')) is int) else ''
        anomalies.append({
            'kind': 'prepared_unstarted',
            'shards': [newest_p['name']],
            'message': f"待启动实验提醒：{newest_p['name']}{p_rows} 已完成配置检查，尚未启动（共 {len(prepared_items)} 个目录待启动）",
        })

    done_cnt = sum(1 for it in items_list if it['status'] == 'completed')
    run_cnt = sum(1 for it in items_list if it['status'] == 'running')
    prep_cnt = len(prepared_items)
    conf_cnt = sum(1 for it in items_list if it['status'] == 'configured')
    issue_cnt = sum(1 for it in items_list if it.get('has_issue'))

    if run_cnt > 0 or any(sh['status'] == 'running' for sh in nested_shards_flat):
        overall_status = 'running'
    elif issue_cnt > 0:
        overall_status = 'running' if (latest_activity and (now - latest_activity) <= 24 * 3600) else 'stalled'
    elif prep_cnt > 0:
        overall_status = 'running'
    else:
        overall_status = 'completed'

    owner, exp_hint = _infer_owner_and_context(root, sample_paths, authority_doc)
    title_hint = f"{exp_hint} ({top_meta['h1']})" if (exp_hint and top_meta['h1'] and top_meta['h1'] not in exp_hint) else (exp_hint or top_meta['h1'] or root.name)

    stage_cnt = len(track_views['all']['rounds'])
    h_bits = [f"{stage_cnt} 阶段共 {len(items_list)} 项子实验（已完成 {done_cnt}"]
    if conf_cnt:
        h_bits[0] += f" · 已配置 {conf_cnt}"
    if prep_cnt:
        h_bits[0] += f" · 待启动 {prep_cnt}"
    h_bits[0] += '）'
    total_mat_tables = sum(raw_items[m].get('materialized_table_count') or 0 for m in materialize_dirs)
    if total_mat_tables:
        h_bits.append(f"已物化 {total_mat_tables} 张数据表")
    if issue_cnt:
        h_bits.append(f"{issue_cnt} 个实验/批次含异常或未完项")
    if prepared_items:
        h_bits.append(f"最新待启动：{prepared_items[0]['name']}")
    headline = ' · '.join(h_bits)

    health = {
        'status': 'attention' if issue_cnt > 0 else 'healthy',
        'normal': issue_cnt == 0,
        'summary': headline,
        'counts': {
            'total': len(items_list),
            'completed': done_cnt,
            'configured': conf_cnt,
            'prepared': prep_cnt,
            'running': run_cnt,
            'stalled': sum(1 for it in items_list if it['status'] == 'stalled'),
            'incomplete': sum(1 for it in items_list if it['status'] in ('incomplete', 'failed')),
            'waiting_primary': sum(1 for it in items_list if it['status'] == 'waiting_primary'),
            'pending': sum(1 for it in items_list if it['status'] == 'pending'),
        },
    }

    ordered_rounds = sorted(
        items_list,
        key=lambda it: (
            0 if it.get('has_issue') else (1 if it['status'] in ('running', 'prepared') else (2 if it.get('is_latest_completion') else 3)),
            -(it.get('updated_at') or 0.0),
            it['name'],
        ),
    )
    rounds_payload = [
        {
            'name': it['name'],
            'stage_role': it['stage_role'],
            'status': it['status'],
            'status_label': STATUS_LABELS.get(it['status'], it['status']),
            'status_detail': it['diagnosis'],
            'is_latest_completion': bool(it.get('is_latest_completion')),
            'is_batch_parent': bool(it.get('batch_summary')),
            'launcher_script': it.get('launcher_script', ''),
            'row_count': it.get('row_count'),
            'table_count': it.get('table_count') or it.get('materialized_table_count') or 0,
            'output_path': it.get('output_path', ''),
            'input_path': '',
            'metrics': it.get('metrics', {}),
            'evidence_files': it.get('evidence_files', []),
            'completed_at': it.get('completed_at'),
            'updated_at': it.get('updated_at'),
        }
        for it in ordered_rounds
    ]

    fp_seed = [
        (it['name'], it['stage_role'], it['status'], it.get('row_count'), it.get('table_count'), it.get('materialized_table_count'))
        for it in sorted(items_list, key=lambda x: x['name'])
    ]
    structure_fp = digest(fp_seed)[:16]

    metrics_out = {
        'total_experiments': len(items_list),
        'completed_experiments': done_cnt,
        'prepared_experiments': prep_cnt,
        'attention_experiments': issue_cnt,
    }
    if total_mat_tables:
        metrics_out['materialized_tables'] = total_mat_tables
    if prepared_items and type(prepared_items[0].get('row_count')) is int:
        metrics_out['latest_recipe_rows'] = prepared_items[0]['row_count']

    return {
        'mode': 'topic_workspace',
        'mode_label': f'多阶段专题工作区 ({len(items_list)} 项实验)',
        'structure_fingerprint': structure_fp,
        '_topic_dir_cache': next_dir_cache,
        'overall_status': overall_status,
        'inferred_owner': owner,
        'inferred_title': title_hint,
        'headline': headline,
        'health': health,
        'research_graph': research_graph,
        'latest_completion': latest_completion,
        'recent_completions': all_recent_completions[:20],
        'rounds': rounds_payload,
        'nested_shards': nested_shards_flat,
        'metrics': metrics_out,
        'series': [],
        'anomalies': anomalies,
        'last_activity_at': latest_activity,
    }


def inspect_directory(path_str, *, stall_minutes=30, now=None, prev_snap=None):
    """Strictly read-only adaptive inspection of a single local or NAS experiment directory."""
    root = _validate_watch_path(path_str)
    now = time.time() if now is None else float(now)
    stall_seconds = max(60.0, float(stall_minutes) * 60.0)
    authority_doc = _safe_read_json(root / 'scope_authority.json') if (root / 'scope_authority.json').is_file() else None

    try:
        child_dirs = sorted(
            [Path(e.path) for e in os.scandir(root) if e.is_dir(follow_symlinks=False) and e.name not in EXCLUDED_DIRS],
            key=lambda p: p.name,
        )
    except OSError as exc:
        raise Invalid('无法读取目录内容：' + str(exc)) from exc

    looks_like_iterative = (
        authority_doc is not None
        or (root / 'results.tsv').is_file()
        or sum(1 for d in child_dirs[:30] if _explicit_round_num(d.name) is not None) >= 2
    )

    if not looks_like_iterative and len(child_dirs) >= 2:
        if isinstance(prev_snap, dict) and prev_snap.get('mode') == 'topic_workspace':
            topic = _inspect_topic_workspace(root, child_dirs, now, stall_seconds, authority_doc, prev_snap=prev_snap)
            if topic is not None:
                return dict(topic, scanned_at=now, root_path=str(root))
        recipe_or_launcher_cnt = sum(
            1 for d in child_dirs[:120]
            if (d / 'exp_dir').is_dir() or any(d.glob('run*.sh')) or any(d.glob('train*.sh')) or (d / 'config.yaml').is_file()
        )
        infer_or_mat_cnt = sum(
            1 for d in child_dirs[:120]
            if re.search(r'(?:^|[_-])(?:infer|inference|predict|rollout|materialize|preprocess|eval|benchmark)', d.name.lower()) or (d / 'logs').is_dir()
        )
        if recipe_or_launcher_cnt >= 2 or (recipe_or_launcher_cnt >= 1 and infer_or_mat_cnt >= 1):
            topic = _inspect_topic_workspace(root, child_dirs, now, stall_seconds, authority_doc, prev_snap=prev_snap)
            if topic is not None:
                return dict(topic, scanned_at=now, root_path=str(root))

    batch = _inspect_batch_shards(
        root, child_dirs, now, stall_seconds, authority_doc,
        prev_shard_cache=(prev_snap or {}).get('_shard_cache') if isinstance(prev_snap, dict) else None,
    )
    if batch is not None and batch['stages'] != ['main'] and not (looks_like_iterative and set(batch['stages']).issubset({'train', 'eval', 'scoring', 'prediction', 'prepare', 'acquire'}) and any((d / 'metrics.json').is_file() or (d / 'action.json').is_file() for d in child_dirs[:20])):
        return dict(batch, scanned_at=now, root_path=str(root))
    if batch is not None and batch['stages'] == ['main'] and len(batch['shards']) >= 2 and not looks_like_iterative:
        # Flat batch shards only when manifest.json carries batch row_count/format distribution rather than research metrics
        has_batch_manifest = any((d / 'manifest.json').is_file() and not (d / 'metrics.json').is_file() for d in child_dirs[:20])
        if has_batch_manifest:
            return dict(batch, scanned_at=now, root_path=str(root))

    # Check 1-level batch wrapper directory (e.g. <batch>/<scale>/<shard>/<stage>)
    if not looks_like_iterative and 1 <= len(child_dirs) <= 3:
        wrapped_batch = _inspect_nested_batch(root, now, stall_seconds, authority_doc)
        if wrapped_batch is not None and wrapped_batch['stages'] != ['main']:
            return dict(wrapped_batch, scanned_at=now, root_path=str(root))

    return dict(_inspect_generic_or_research_dir(root, child_dirs, now, stall_seconds, authority_doc),
                scanned_at=now, root_path=str(root))


def _validate_notify_config(store, notify):
    if notify is None:
        return {
            'route': '', 'cc_connect': None, 'destination': '',
            'on_milestone': True, 'on_complete': True, 'on_anomaly': True, 'on_stall': True,
        }
    if not isinstance(notify, dict):
        raise Invalid('notify 配置须为对象')
    route = str(notify.get('route') or '').strip()
    destination = str(notify.get('destination') or '').strip()
    bot = notify.get('cc_connect')
    if bot is not None:
        from loop_anything.runtime.cc_connect import validate_bot
        validate_bot(bot)
        route = 'cc_connect'
    elif route and route not in ('workspace', 'cc_connect'):
        channels = store.notification_channels()['channels']
        if route not in channels:
            raise Invalid('未知的通知渠道：' + route)
    return {
        'route': route,
        'cc_connect': copy.deepcopy(bot) if bot else None,
        'destination': destination,
        'on_milestone': bool(notify.get('on_milestone', True)),
        'on_complete': bool(notify.get('on_complete', True)),
        'on_anomaly': bool(notify.get('on_anomaly', True)),
        'on_stall': bool(notify.get('on_stall', True)),
    }


def _sync_timeline_projection(db, watch, snap, new_events):
    tl_id = watch['timeline_id']
    now = time.time()
    latest_c = snap.get('latest_completion')
    summary_val = {
        'mode': snap['mode'],
        'overall_status': snap['overall_status'],
        'headline': snap['headline'],
        'owner': watch.get('owner', ''),
        'path': watch['path'],
        **(snap.get('metrics') or {}),
        **({'latest_completed_task': latest_c['name'], 'latest_output_path': latest_c.get('output_path', '')} if latest_c else {}),
    }
    existing = db.execute(
        'SELECT revision, document FROM work_state WHERE timeline_id=? AND type=? AND id=? ORDER BY revision DESC LIMIT 1',
        (tl_id, 'companion_status', 'overview'),
    ).fetchone()
    should_write_state = True
    next_rev = 1
    if existing:
        prev_doc = json.loads(existing['document'])
        next_rev = existing['revision'] + 1
        if digest(prev_doc.get('value')) == digest(summary_val):
            should_write_state = False
    if should_write_state:
        srow = {
            'type': 'companion_status', 'id': 'overview', 'revision': next_rev,
            'value': summary_val, 'refs': [{'companion_id': watch['id'], 'path': watch['path']}],
            'run_id': None, 'task_id': None, 'execution_id': None, 'at': now,
        }
        db.execute(
            'INSERT INTO work_state VALUES (?,?,?,?,?)',
            (tl_id, 'companion_status', 'overview', next_rev, json.dumps(srow, ensure_ascii=False)),
        )

    series_to_plot = list(snap.get('series') or [])
    if not series_to_plot and snap['mode'] == 'batch_shards':
        done_pts = []
        for idx, sh in enumerate(snap.get('shards') or [], start=1):
            pst = (sh.get('stages') or {}).get(snap.get('primary_stage', ''))
            if pst and pst.get('status') == 'completed' and type(pst.get('row_count')) is int:
                done_pts.append({'x': idx, 'y': pst['row_count'], 'label': sh['name']})
        if len(done_pts) >= 2:
            series_to_plot = [{'name': 'shard_rows', 'points': done_pts}]

    if series_to_plot:
        normalized_series = []
        for s in series_to_plot:
            if not isinstance(s, dict):
                continue
            lbl = str(s.get('label') or s.get('name') or 'metric').strip() or 'metric'
            pts = []
            for p in (s.get('points') or []):
                if isinstance(p, dict):
                    px, py = p.get('x'), p.get('y')
                elif isinstance(p, (list, tuple)) and len(p) >= 2:
                    px, py = p[0], p[1]
                else:
                    continue
                if type(px) in (int, float) and type(py) in (int, float) and math.isfinite(px) and math.isfinite(py):
                    pts.append([round(float(px), 3), round(float(py), 6)])
            if pts:
                normalized_series.append({'label': lbl, 'points': pts})
        if normalized_series:
            from loop_anything.runtime import observations as obs_runtime
            view_payload = {
                'summary': snap['headline'],
                'series': normalized_series,
            }
            obs_runtime.validate_view(view_payload)
            obs_doc = {'at': now, 'view': view_payload}
            db.execute(
                'INSERT OR REPLACE INTO observation_views VALUES (?,?,?,?,?)',
                (watch['id'], '伴随指标趋势', tl_id, 1, json.dumps(obs_doc, ensure_ascii=False)),
            )

    for ev in new_events:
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


def _anomaly_event_keys_and_items(anom):
    """Generate stable per-item keys so shard jitter does not cause combinatoric duplicate blasts."""
    akind = anom.get('kind', 'anomaly')
    if akind == 'format_fallback':
        return [f"anom:format_fallback:{anom.get('metric', 'default')}"]
    if akind == 'infer_errors':
        return [f"anom:infer_errors:{','.join(sorted((anom.get('errors') or {}).keys()))}"]
    if akind in ('stalled', 'incomplete_init', 'waiting_primary', 'prepared_unstarted', 'stage_failed'):
        shards = sorted(anom.get('shards') or [])
        if shards:
            return [f"anom:{akind}:{s}" for s in shards]
        if akind == 'stalled' and anom.get('activity_ts') is not None:
            return [f"anom:stalled_dir:{anom['activity_ts']}"]
        return [f"anom:{akind}:{digest(anom.get('message', ''))[:12]}"]
    if akind == 'log_error' and anom.get('file'):
        return [f"anom:log_error:{anom['file']}:{anom.get('match', '')}"]
    return [f"anom:{akind}:{digest(anom.get('message', ''))[:12]}"]


def _anomaly_event_key(anom):
    return _anomaly_event_keys_and_items(anom)[0]


def _format_completion_lines(items):
    lines = []
    for item in items[:5]:
        rows_bit = f"：{item['row_count']:,} 条" if type(item.get('row_count')) is int else ''
        vr_bit = f"（valid {round(item['valid_rate'] * 100, 1)}%）" if item.get('valid_rate') is not None else ''
        lines.append(f"✅ {item['name']}{rows_bit}{vr_bit}")
        if item.get('output_path'):
            lines.append(f"结果路径：{item['output_path']}")
    if len(items) > 5:
        lines.append(f"…另有 {len(items) - 5} 项新完成")
    return '\n'.join(lines)


def _detect_events(watch, prev_snap, snap, *, initial=False, completed_seen=None):
    events = []
    title = watch['title']
    owner_prefix = f"[{watch['owner']}] " if watch.get('owner') else ''
    mono_done = set(completed_seen) if completed_seen is not None else _completed_item_names(prev_snap)

    if initial:
        latest_c = snap.get('latest_completion')
        path_tail = f"\n最新完成：{latest_c['name']} -> {latest_c['output_path']}" if (latest_c and latest_c.get('output_path')) else ''
        events.append({
            'key': f"init:{digest(snap['headline'])[:12]}",
            'kind': 'init',
            'notify': False,
            'message': f"{owner_prefix}已接入外部实验伴随：{snap['headline']}{path_tail}",
        })
        return events

    # 0. Recovery notice when a previously stalled directory resumes active writing
    if (prev_snap or {}).get('overall_status') == 'stalled' and snap.get('overall_status') == 'running':
        act_ts = int(snap.get('last_activity_at') or time.time())
        events.append({
            'key': f'recovered:{act_ts // 60}',
            'kind': 'milestone',
            'notify': True,
            'message': f"{owner_prefix}{title} · 已恢复活跃写入（{snap['headline']}）",
        })

    # 1. Batch shard milestones — strictly monotonic against completed_seen so NAS hiccups never re-notify old shards!
    if snap['mode'] == 'batch_shards':
        prim = snap['primary_stage']
        cur_done = snap['stage_summary'][prim]['completed']
        total = len(snap['shards'])
        newly_done = [
            sh for sh in (snap.get('shards') or [])
            if sh['name'] not in mono_done and ((sh.get('stages') or {}).get(prim) or {}).get('status') == 'completed'
        ]
        if newly_done and cur_done < total:
            detail_block = _format_completion_lines(newly_done)
            key_sig = ','.join(sorted(sh['name'] for sh in newly_done))
            events.append({
                'key': f"shard_done:{prim}:{digest(key_sig)[:12]}",
                'kind': 'milestone',
                'notify': True,
                'message': f"{owner_prefix}{title} · 新完成 {len(newly_done)} 项 {prim} 任务（总进度 {cur_done}/{total} · 累计 {snap['stage_summary'][prim]['rows']:,} 条）\n{detail_block}",
            })
        for fam in snap['stages']:
            if fam == prim:
                continue
            f_done = snap['stage_summary'][fam]['completed']
            p_f_done = ((prev_snap or {}).get('stage_summary') or {}).get(fam, {}).get('completed', 0)
            if f_done == total and p_f_done < total and total > 0:
                events.append({
                    'key': f'stage_all_done:{fam}:{total}',
                    'kind': 'milestone',
                    'notify': True,
                    'message': f"{owner_prefix}{title} · {fam} 阶段已全部完成 ({total}/{total})",
                })
    else:
        cur_rounds = [r for r in (snap.get('rounds') or []) if r.get('status') == 'completed']
        newly_rounds = [r for r in cur_rounds if r['name'] not in mono_done]
        newly_round_names = {r['name'] for r in newly_rounds}
        if newly_rounds:
            detail_block = _format_completion_lines(newly_rounds)
            key_sig = ','.join(sorted(r['name'] for r in newly_rounds))
            events.append({
                'key': f"round_done:{digest(key_sig)[:12]}",
                'kind': 'milestone',
                'notify': True,
                'message': f"{owner_prefix}{title} · 新完成 {len(newly_rounds)} 个实验阶段（累计 {len(cur_rounds)} 项 · {snap['headline']}）\n{detail_block}",
            })
        cur_nested = [s for s in (snap.get('nested_shards') or []) if s.get('status') == 'completed']
        newly_nested = [
            dict(s, name=s.get('qualified_name') or s['name'])
            for s in cur_nested
            if (s.get('qualified_name') or s['name']) not in mono_done
            and s.get('parent_experiment') not in newly_round_names
        ]
        if newly_nested:
            detail_block = _format_completion_lines(newly_nested)
            key_sig = ','.join(sorted(s['name'] for s in newly_nested))
            events.append({
                'key': f"nested_shard_done:{digest(key_sig)[:12]}",
                'kind': 'milestone',
                'notify': True,
                'message': f"{owner_prefix}{title} · 新完成 {len(newly_nested)} 个子分片任务（累计完成分片 {len(cur_nested)}/{len(snap.get('nested_shards') or [])}）\n{detail_block}",
            })
        for mk, mv in (snap.get('metrics') or {}).items():
            if not mk.startswith('best_'):
                continue
            pv = ((prev_snap or {}).get('metrics') or {}).get(mk)
            if pv is not None and mv != pv:
                lower_better = 'loss' in mk.lower() or 'err' in mk.lower()
                improved = (mv < pv) if lower_better else (mv > pv)
                if improved:
                    events.append({
                        'key': f'sota:{mk}:{mv}',
                        'kind': 'milestone',
                        'notify': True,
                        'message': f"{owner_prefix}{title} · 指标刷新最优 {mk.removeprefix('best_')}：{pv} → {mv}",
                    })

    # 2. Full Completion — key tied to exact completed item set so headline text tweaks never re-fire!
    if snap['overall_status'] == 'completed' and (prev_snap or {}).get('overall_status') != 'completed':
        all_done_sig = ','.join(sorted(_completed_item_names(snap))) or snap.get('structure_fingerprint') or 'done'
        newly_done = []
        if snap['mode'] == 'batch_shards':
            newly_done = [sh for sh in (snap.get('shards') or []) if sh['name'] not in mono_done and sh.get('status') == 'completed']
        if not newly_done and snap.get('latest_completion'):
            newly_done = [snap['latest_completion']]
        detail_block = ('\n' + _format_completion_lines(newly_done)) if newly_done else ''
        events.append({
            'key': f"all_completed:{digest(all_done_sig)[:12]}",
            'kind': 'complete',
            'notify': True,
            'message': f"{owner_prefix}{title} · 实验已全部完成！（{snap['headline']}）\n根目录：{watch['path']}{detail_block}",
        })

    # 3. Anomalies & Stalls — deduplicated per shard/item, and prepared_unstarted kept quiet from IM push
    seen_map = watch.get('notified_at') if isinstance(watch.get('notified_at'), dict) else {k: 0 for k in (watch.get('notified_keys') or [])}
    for anom in snap.get('anomalies') or []:
        akind = anom.get('kind', 'anomaly')
        if akind == 'waiting_primary' and not anom.get('skipped_shards'):
            continue
        if akind == 'prepared_unstarted':
            continue
        item_keys = _anomaly_event_keys_and_items(anom)
        unseen_keys = [k for k in item_keys if k not in seen_map]
        if not unseen_keys:
            continue
        ev_kind = 'stall' if akind in ('stalled', 'incomplete_init') else 'anomaly'
        events.append({
            'key': unseen_keys[0],
            'extra_keys': unseen_keys[1:],
            'kind': ev_kind,
            'notify': True,
            'message': f"{owner_prefix}{title} · {anom['message']}",
        })

    return events


def _deliver_companion_notice(store, watch, event, base_url=''):
    notify = watch.get('notify') or {}
    route = notify.get('route') or ''
    if not route:
        return None
    kind = event['kind']
    if kind == 'milestone' and not notify.get('on_milestone', True):
        return None
    if kind == 'complete' and not notify.get('on_complete', True):
        return None
    if kind == 'anomaly' and not notify.get('on_anomaly', True):
        return None
    if kind == 'stall' and not notify.get('on_stall', True):
        return None

    from urllib.parse import quote
    clean_base = work.normalize_http_base(base_url)
    comp_url = f"{clean_base}/#work/companions/{quote(watch['id'], safe='')}" if clean_base else ''
    tl_url = f"{clean_base}/#work/timelines/{quote(watch['timeline_id'], safe='')}" if clean_base else ''
    full_message = f"{event['message']}\n实验看板：{comp_url}\nTimeline：{tl_url}" if comp_url else event['message']

    now = time.time()
    rec = {
        'id': uid('cnotice'),
        'key': event['key'],
        'kind': kind,
        'message': full_message,
        'route': route,
        'at': now,
    }
    if route == 'workspace':
        rec.update(status='sent', channel='workspace')
        return rec

    try:
        if route == 'cc_connect' and notify.get('cc_connect'):
            from loop_anything.runtime.cc_connect import sender as cc_sender
            adapter = cc_sender(notify['cc_connect'], notify.get('destination', ''))
        else:
            cfg = store.notification_channels()['channels'].get(route)
            if cfg is None:
                raise Invalid('通知渠道不存在：' + route)
            adapter = notifications.resolve_outlet(cfg)
        payload = {
            'notification_id': rec['id'],
            'companion_id': watch['id'],
            'timeline_id': watch['timeline_id'],
            'title': watch['title'],
            'owner': watch.get('owner', ''),
            'message': full_message,
            'route': route,
            'identity': adapter.get('identity', ''),
            'destination': adapter.get('destination', ''),
            **({'web_url': tl_url} if tl_url else {}),
        }
        receipt = notifications.deliver_command(adapter, payload, run_command)
        rec.update(status='sent', receipt=receipt)
    except Exception as exc:
        rec.update(status='failed', error=str(exc)[:500])
    return rec


def _public_watch(watch, *, compact=False):
    snap = watch.get('snapshot') or {}
    notify = watch.get('notify') or {}
    has_sub = bool(notify.get('route'))
    sub_label = ''
    if has_sub:
        if notify['route'] == 'cc_connect' and notify.get('cc_connect'):
            sub_label = f"cc-connect · {notify['cc_connect']['project']}"
        elif notify['route'] == 'workspace':
            sub_label = '平台站内通知'
        else:
            sub_label = notify['route']
    out = {
        'id': watch['id'],
        'title': watch['title'],
        'owner': watch.get('owner', ''),
        'path': watch['path'],
        'tags': watch.get('tags', []),
        'timeline_id': watch['timeline_id'],
        'status': watch['status'],
        'overall_status': snap.get('overall_status', 'pending'),
        'mode': snap.get('mode', 'generic'),
        'mode_label': snap.get('mode_label', '外部目录'),
        'headline': snap.get('headline', ''),
        'health': snap.get('health'),
        'latest_completion': snap.get('latest_completion'),
        'recent_completions': (snap.get('recent_completions') or [])[:5] if compact else (snap.get('recent_completions') or []),
        'metrics': snap.get('metrics', {}),
        'valid_rate': snap.get('valid_rate'),
        'anomaly_count': len(snap.get('anomalies') or []),
        'anomalies': (snap.get('anomalies') or [])[:5],
        'interval': watch['interval'],
        'stall_minutes': watch['stall_minutes'],
        'subscribed': has_sub,
        'subscription_label': sub_label,
        'notify': notify,
        'last_synced_at': watch.get('last_synced_at'),
        'last_activity_at': snap.get('last_activity_at'),
        'error': watch.get('error'),
        'notification_count': len(watch.get('notifications') or []),
        'agent_analysis': watch.get('agent_analysis'),
    }
    if not compact:
        pub_snap = {k: v for k, v in snap.items() if not k.startswith('_')}
        out['snapshot'] = pub_snap
        out['notifications'] = list(reversed((watch.get('notifications') or [])[-30:]))
    else:
        if snap.get('stage_summary'):
            out['stage_summary'] = snap['stage_summary']
            out['primary_stage'] = snap.get('primary_stage')
        if snap.get('series'):
            out['series'] = snap['series'][:2]
    if snap.get('research_graph'):
        rg = snap['research_graph']
        out['rounds_overview'] = {
            'kind': rg.get('kind'),
            'summary': rg.get('summary', ''),
            'rounds': [
                {
                    'id': r['id'],
                    'index': r['index'],
                    'title': r['title'],
                    'subtitle': r.get('subtitle', ''),
                    'status': r['status'],
                    'badge_text': r.get('badge_text', ''),
                    'has_issue': bool(r.get('has_issue')),
                    'issue_summary': r.get('issue_summary', ''),
                }
                for r in (rg.get('rounds') or [])[:10]
            ],
        }
    return out


def list_watches(store, *, compact=True, db=None):
    if db is not None:
        items = work.rows(db, KIND)
    else:
        with store.connection() as conn:
            items = work.rows(conn, KIND)
    items.sort(key=lambda w: (w.get('snapshot', {}).get('last_activity_at') or w.get('created_at') or 0), reverse=True)
    return [_public_watch(w, compact=compact) for w in items]


def read_watch(store, companion_id):
    with store.connection() as db:
        w = work.get(db, KIND, companion_id)
    return _public_watch(w, compact=False)


def _extract_watch_tasks(watch_pub, snap):
    tasks = []
    if snap.get('mode') == 'batch_shards':
        for sh in snap.get('shards') or []:
            tasks.append({
                'companion_id': watch_pub['id'],
                'companion_title': watch_pub['title'],
                'owner': watch_pub.get('owner', ''),
                'name': sh['name'],
                'status': sh['status'],
                'status_label': sh.get('status_label') or STATUS_LABELS.get(sh['status'], sh['status']),
                'status_detail': sh.get('status_detail', ''),
                'is_latest_completion': bool(sh.get('is_latest_completion')),
                'row_count': sh.get('row_count'),
                'smoke_row_count': sh.get('smoke_row_count'),
                'output_path': sh.get('output_path', ''),
                'input_path': sh.get('input_path', ''),
                'valid_rate': sh.get('valid_rate'),
                'started_at': sh.get('started_at'),
                'completed_at': sh.get('completed_at'),
                'completed_at_text': _fmt_ts(sh.get('completed_at')),
                'updated_at': sh.get('updated_at'),
                'updated_at_text': _fmt_ts(sh.get('updated_at')),
            })
    else:
        for r in snap.get('rounds') or []:
            st = r.get('status', 'completed')
            detail = (
                r.get('status_detail')
                or ' · '.join(f'{k}={v}' for k, v in (r.get('metrics') or {}).items())
                or r.get('hypothesis')
                or STATUS_LABELS.get(st, st)
            )
            tasks.append({
                'companion_id': watch_pub['id'],
                'companion_title': watch_pub['title'],
                'owner': watch_pub.get('owner', ''),
                'name': r['name'],
                'stage_role': r.get('stage_role', ''),
                'status': st,
                'status_label': r.get('status_label') or STATUS_LABELS.get(st, st),
                'status_detail': detail,
                'is_latest_completion': bool(r.get('is_latest_completion')),
                'row_count': r.get('row_count'),
                'smoke_row_count': None,
                'output_path': r.get('output_path', ''),
                'input_path': r.get('input_path', ''),
                'valid_rate': None,
                'started_at': None,
                'completed_at': r.get('completed_at'),
                'completed_at_text': _fmt_ts(r.get('completed_at')),
                'updated_at': r.get('updated_at'),
                'updated_at_text': _fmt_ts(r.get('updated_at')),
            })
        for nsh in snap.get('nested_shards') or []:
            tasks.append({
                'companion_id': watch_pub['id'],
                'companion_title': watch_pub['title'],
                'owner': watch_pub.get('owner', ''),
                'name': nsh['name'],
                'qualified_name': nsh.get('qualified_name', nsh['name']),
                'parent_experiment': nsh.get('parent_experiment', ''),
                'is_nested_shard': True,
                'status': nsh['status'],
                'status_label': nsh.get('status_label') or STATUS_LABELS.get(nsh['status'], nsh['status']),
                'status_detail': nsh.get('status_detail', ''),
                'is_latest_completion': bool(nsh.get('is_latest_completion')),
                'row_count': nsh.get('row_count'),
                'smoke_row_count': nsh.get('smoke_row_count'),
                'output_path': nsh.get('output_path', ''),
                'input_path': nsh.get('input_path', ''),
                'valid_rate': nsh.get('valid_rate'),
                'started_at': nsh.get('started_at'),
                'completed_at': nsh.get('completed_at'),
                'completed_at_text': _fmt_ts(nsh.get('completed_at')),
                'updated_at': nsh.get('updated_at'),
                'updated_at_text': _fmt_ts(nsh.get('updated_at')),
            })
    return tasks


def query_companions(store, *, companion_id=None, query='', status='', limit=60, refresh=True, include_evidence=False):
    """User-centric query across watched directories for conversational Agent Q&A and UI filtering."""
    now = time.time()
    with store.connection() as db:
        watches = [work.get(db, KIND, companion_id)] if companion_id else work.rows(db, KIND)

    if refresh:
        refreshed = []
        for w in watches:
            if w.get('status') == 'watching' and (now - (w.get('last_synced_at') or 0.0)) > 45.0:
                try:
                    sync_watch(store, w['id'])
                    with store.connection() as db:
                        w = work.get(db, KIND, w['id'])
                except Exception:
                    pass
            refreshed.append(w)
        watches = refreshed

    watches.sort(key=lambda w: (w.get('snapshot', {}).get('last_activity_at') or w.get('created_at') or 0), reverse=True)
    tokens = [tok.lower() for tok in re.split(r'[\s,，;；]+', (query or '').strip()) if tok]

    companion_summaries = []
    all_matched_tasks = []

    for w in watches:
        pub = _public_watch(w, compact=True)
        snap = w.get('snapshot') or {}
        tasks = _extract_watch_tasks(pub, snap)

        if tokens:
            # Match leaf task/shard names first (prioritising nested shards if exact suffix/token matches like "-1m"), avoiding wrapper path pollution!
            name_hits = [t for t in tasks if any(tok in t['name'].lower() for tok in tokens)]
            if name_hits:
                name_hits.sort(key=lambda t: (
                    0 if (t.get('is_nested_shard') and any(re.search(rf'(?:^|[_-]){re.escape(tok)}(?:$|[_-])', t['name'].lower()) for tok in tokens)) else 1,
                    0 if t.get('status') in ('incomplete', 'failed', 'stalled', 'waiting_primary', 'prepared') else 1,
                    t['name'],
                ))
                matched = name_hits
            else:
                meta_hay = ' '.join([pub['title'], pub.get('owner', ''), pub['path']]).lower()
                matched = tasks if all(tok in meta_hay for tok in tokens) else []
        else:
            matched = tasks

        if status:
            if status == 'latest':
                matched = [t for t in matched if t.get('is_latest_completion')]
            elif status == 'attention':
                matched = [t for t in matched if t['status'] in ('incomplete', 'failed', 'stalled', 'waiting_primary')]
            else:
                matched = [t for t in matched if t['status'] == status]

        if tokens and not matched and len(watches) > 1:
            continue

        comp_entry = {
            'id': pub['id'],
            'title': pub['title'],
            'owner': pub['owner'],
            'path': pub['path'],
            'timeline_id': pub['timeline_id'],
            'overall_status': pub['overall_status'],
            'headline': pub['headline'],
            'health': pub['health'],
            'last_synced_at': pub.get('last_synced_at'),
            'rounds_overview': pub.get('rounds_overview'),
            'agent_analysis': pub.get('agent_analysis'),
            'latest_completion': pub['latest_completion'],
            'anomalies': pub['anomalies'],
            'matched_task_count': len(matched),
            'total_task_count': len(tasks),
        }
        if include_evidence:
            try:
                comp_entry['semantic_evidence'] = collect_semantic_evidence(w['path'], prev_snap=snap)
            except Exception as exc:
                comp_entry['semantic_evidence_error'] = str(exc)
        companion_summaries.append(comp_entry)
        all_matched_tasks.extend(matched)

    # Deduplicate parent + nested shard row counts so batch totals never double-count!
    matched_parents = {(t['companion_id'], t['name']) for t in all_matched_tasks if not t.get('is_nested_shard')}
    total_rows = sum(
        t['row_count']
        for t in all_matched_tasks
        if type(t.get('row_count')) is int
        and not (t.get('is_nested_shard') and (t['companion_id'], t.get('parent_experiment', '')) in matched_parents)
    )
    completed_cnt = sum(
        1 for t in all_matched_tasks
        if t['status'] == 'completed'
        and not (t.get('is_nested_shard') and (t['companion_id'], t.get('parent_experiment', '')) in matched_parents)
    )
    running_cnt = sum(1 for t in all_matched_tasks if t['status'] == 'running')
    attention_cnt = sum(1 for t in all_matched_tasks if t['status'] in ('incomplete', 'failed', 'stalled', 'waiting_primary'))

    lines = []
    for t in all_matched_tasks[:limit]:
        rows_txt = f" · {t['row_count']:,} 条" if type(t.get('row_count')) is int else ''
        latest_txt = ' [最新完成]' if t.get('is_latest_completion') else ''
        time_txt = f" · {t['completed_at_text']}" if t.get('completed_at_text') else ''
        lines.append(f"- {t['name']}：{t['status_label']}{latest_txt}{rows_txt}{time_txt}（{t['status_detail']}）")
        if t.get('output_path'):
            lines.append(f"  结果路径：{t['output_path']}")
    if all_matched_tasks:
        lines.append(f"合计：匹配 {len(all_matched_tasks)} 项（已完成 {completed_cnt} 项，去重累计 {total_rows:,} 条；进行中 {running_cnt} 项；需关注 {attention_cnt} 项）")

    return {
        'query': query or '',
        'status_filter': status or '',
        'companions': companion_summaries,
        'tasks': all_matched_tasks[:limit],
        'summary': {
            'total_matched': len(all_matched_tasks),
            'completed_count': completed_cnt,
            'running_count': running_cnt,
            'attention_count': attention_cnt,
            'total_rows': total_rows,
            'digest_markdown': '\n'.join(lines),
        },
    }


def available_outlets(store):
    channels = store.notification_channels()['channels']
    from loop_anything.runtime import cc_connect
    cc = cc_connect.read()
    return {
        'channels': [
            {'id': cid, 'label': cfg.get('label') or cid, 'kind': 'cc_connect' if 'cc_connect' in cfg else 'command'}
            for cid, cfg in sorted(channels.items())
        ],
        'cc_connect': {
            'configured': cc.get('configured', False),
            'bots': cc.get('bots', []),
            'error': cc.get('error'),
        },
    }


def register_watch(store, body, *, base_url=''):
    path_str = body.get('path')
    stall_minutes = body.get('stall_minutes', 30)
    interval = body.get('interval', 45)
    if type(stall_minutes) not in (int, float) or not 1 <= stall_minutes <= 1440:
        raise Invalid('停滞阈值须在 1–1440 分钟之间')
    if type(interval) not in (int, float) or not 5 <= interval <= 3600:
        raise Invalid('轮询间隔须在 5–3600 秒之间')

    snap = inspect_directory(path_str, stall_minutes=stall_minutes)
    if body.get('preview_only') is True:
        return {'preview': snap}

    norm_path = snap['root_path']
    title = (str(body.get('title') or '').strip()) or snap.get('inferred_title') or Path(norm_path).name
    owner = (str(body.get('owner') or '').strip()) if body.get('owner') is not None else (snap.get('inferred_owner') or '')
    if not owner and snap.get('inferred_owner'):
        owner = snap['inferred_owner']
    raw_tags = body.get('tags') if isinstance(body.get('tags'), list) else []
    tags = timelines.normalize_tags(['外部伴随', *([owner] if owner else []), *raw_tags])
    notify = _validate_notify_config(store, body.get('notify'))

    with work.transaction(store) as db:
        for existing in work.rows(db, KIND):
            if existing.get('path') == norm_path:
                raise Conflict(f"该目录已在伴随列表中（{existing['title']}）")
        objective = f"只读伴随外部实验目录：{norm_path}"
        tl = timelines.create(db, objective=objective, constraints='平台只读观察目录状态与指标，不修改原目录文件或进程。', title=title, tags=tags)
        now = time.time()
        init_done = sorted(_completed_item_names(snap))
        notified_at = {}
        for anom in snap.get('anomalies') or []:
            for ak in _anomaly_event_keys_and_items(anom):
                notified_at[ak] = now
        idle_poll = max(float(interval), 300.0) if snap['overall_status'] == 'completed' else float(interval)
        watch = {
            'id': uid('companion'),
            'title': title,
            'owner': owner,
            'path': norm_path,
            'tags': tags,
            'timeline_id': tl['id'],
            'status': 'watching',
            'interval': float(interval),
            'stall_minutes': float(stall_minutes),
            'notify': notify,
            'snapshot': snap,
            'completed_seen': init_done,
            'notified_at': notified_at,
            'notified_keys': list(notified_at.keys()),
            'notifications': [],
            'created_at': now,
            'last_synced_at': now,
            'last_base_url': work.normalize_http_base(base_url),
            'next_at': now + idle_poll,
            'syncing': False,
            'syncing_since': None,
            'error': None,
        }
        init_events = _detect_events(watch, None, snap, initial=True, completed_seen=init_done)
        _sync_timeline_projection(db, watch, snap, init_events)
        work.put(db, KIND, watch)
    return {'companion': _public_watch(watch, compact=False)}


def _filter_allowed_events(watch, events):
    notify = watch.get('notify') or {}
    if not notify.get('route'):
        return []
    allowed = []
    for ev in events:
        k = ev['kind']
        if k == 'milestone' and not notify.get('on_milestone', True):
            continue
        if k == 'complete' and not notify.get('on_complete', True):
            continue
        if k == 'anomaly' and not notify.get('on_anomaly', True):
            continue
        if k == 'stall' and not notify.get('on_stall', True):
            continue
        allowed.append(ev)
    return allowed


def sync_watch(store, companion_id, *, base_url=''):
    with store.connection() as db:
        watch = work.get(db, KIND, companion_id)
    effective_base_url = work.normalize_http_base(base_url) or watch.get('last_base_url', '')
    t0 = time.time()
    try:
        snap = inspect_directory(watch['path'], stall_minutes=watch['stall_minutes'], prev_snap=watch.get('snapshot'), now=t0)
        err = None
    except Exception as exc:
        snap = None
        err = str(exc)
    scan_elapsed = max(0.0, time.time() - t0)

    pending_events = []
    added_notice_keys = []
    with work.transaction(store) as db:
        current = work.get(db, KIND, companion_id)
        now = time.time()
        if effective_base_url:
            current['last_base_url'] = effective_base_url
        prev_snap = current.get('snapshot')
        prev_scanned_at = (prev_snap or {}).get('scanned_at') or 0.0
        # Guard against slow background scan overwriting a newer manual sync snapshot
        if snap is not None and snap.get('scanned_at', 0.0) < prev_scanned_at:
            work.put(db, KIND, current)
            return {'companion': _public_watch(current, compact=False)}
        current['syncing'] = False
        current['syncing_since'] = None
        current['last_synced_at'] = now
        current['last_scan_ms'] = round(scan_elapsed * 1000, 1)
        adaptive_iv = max(current['interval'], min(600.0, scan_elapsed * 6.0)) if scan_elapsed > 2.0 else current['interval']
        if snap is not None and snap.get('overall_status') == 'completed':
            adaptive_iv = max(adaptive_iv, 300.0)
        current['next_at'] = now + adaptive_iv
        current['error'] = err
        if snap is not None:
            mono_done = set(current.get('completed_seen') or _completed_item_names(prev_snap))
            notified_at = dict(current.get('notified_at') or {})
            for legacy_k in (current.get('notified_keys') or []):
                notified_at.setdefault(legacy_k, 0.0)
            # Clear per-item stall keys once those items are no longer stalled so repeat future stalls re-notify
            active_stall_keys = set()
            for anom in (snap.get('anomalies') or []):
                if anom.get('kind') == 'stalled':
                    active_stall_keys.update(_anomaly_event_keys_and_items(anom))
            for existing_k in list(notified_at):
                if existing_k.startswith('anom:stalled:') and existing_k not in active_stall_keys:
                    notified_at.pop(existing_k, None)
            current['notified_at'] = notified_at
            events = _detect_events(current, prev_snap, snap, initial=False, completed_seen=mono_done)
            fresh = [ev for ev in events if ev['key'] not in notified_at]
            for ev in fresh:
                notified_at[ev['key']] = now
                added_notice_keys.append(ev['key'])
                for ek in (ev.get('extra_keys') or []):
                    notified_at[ek] = now
                    added_notice_keys.append(ek)
            if len(notified_at) > 500:
                ordered_pairs = sorted(notified_at.items(), key=lambda kv: kv[1])[-500:]
                notified_at = dict(ordered_pairs)
            mono_done.update(_completed_item_names(snap))
            current['completed_seen'] = sorted(mono_done)[-2000:]
            current['notified_at'] = notified_at
            current['notified_keys'] = [k for k, _ in sorted(notified_at.items(), key=lambda kv: kv[1])]
            current['snapshot'] = snap
            if current.get('status') not in ('paused', 'watching'):
                current['status'] = 'watching'
            _sync_timeline_projection(db, current, snap, fresh)
            pending_events = [ev for ev in fresh if ev.get('notify')]
        work.put(db, KIND, current)
        watch_copy = copy.deepcopy(current)

    allowed_events = _filter_allowed_events(watch_copy, pending_events)
    if allowed_events:
        if len(allowed_events) == 1:
            merged_ev = allowed_events[0]
        else:
            primary_kind = 'complete' if any(e['kind'] == 'complete' for e in allowed_events) else allowed_events[0]['kind']
            merged_ev = {
                'key': allowed_events[0]['key'],
                'kind': primary_kind,
                'notify': True,
                'message': '\n\n'.join(e['message'] for e in allowed_events),
            }
        rec = _deliver_companion_notice(store, watch_copy, merged_ev, base_url=effective_base_url)
        if rec is not None:
            with work.transaction(store) as db:
                current = work.get(db, KIND, companion_id)
                current.setdefault('notifications', []).append(rec)
                current['notifications'] = current['notifications'][-50:]
                if rec.get('status') == 'failed' and added_notice_keys:
                    # Roll back anomaly/stall keys on delivery failure so next sync retries delivery
                    nat = dict(current.get('notified_at') or {})
                    for rk in added_notice_keys:
                        if rk.startswith(('anom:', 'all_completed:')):
                            nat.pop(rk, None)
                    current['notified_at'] = nat
                    current['notified_keys'] = [k for k, _ in sorted(nat.items(), key=lambda kv: kv[1])]
                work.put(db, KIND, current)
                watch_copy = copy.deepcopy(current)

    return {'companion': _public_watch(watch_copy, compact=False)}


def update_subscription(store, companion_id, body):
    notify = _validate_notify_config(store, body.get('notify')) if 'notify' in body else None
    with work.transaction(store) as db:
        current = work.get(db, KIND, companion_id)
        if 'title' in body and isinstance(body['title'], str) and body['title'].strip():
            current['title'] = body['title'].strip()
        if 'owner' in body and isinstance(body['owner'], str):
            current['owner'] = body['owner'].strip()
        if 'stall_minutes' in body:
            sm = body['stall_minutes']
            if type(sm) not in (int, float) or not 1 <= sm <= 1440:
                raise Invalid('停滞阈值须在 1–1440 分钟之间')
            current['stall_minutes'] = float(sm)
        if 'interval' in body:
            iv = body['interval']
            if type(iv) not in (int, float) or not 5 <= iv <= 3600:
                raise Invalid('轮询间隔须在 5–3600 秒之间')
            current['interval'] = float(iv)
        if 'status' in body:
            if body['status'] not in ('watching', 'paused'):
                raise Invalid('status 仅支持 watching 或 paused')
            current['status'] = body['status']
        if notify is not None:
            current['notify'] = notify
        work.put(db, KIND, current)
    return {'companion': _public_watch(current, compact=False)}


def send_test_digest(store, companion_id, *, base_url=''):
    with store.connection() as db:
        watch = work.get(db, KIND, companion_id)
    notify = watch.get('notify') or {}
    if not notify.get('route'):
        raise Invalid('请先绑定一个通知出口（cc-connect、通知渠道或平台站内通知）')
    snap = watch.get('snapshot') or {}
    owner_prefix = f"[{watch['owner']}] " if watch.get('owner') else ''
    msg_lines = [f"{owner_prefix}{watch['title']} · 当前进度战报", f"总览：{(snap.get('health') or {}).get('summary') or snap.get('headline', '无数据')}"]
    latest_c = snap.get('latest_completion')
    if latest_c:
        rows_bit = f"（{latest_c['row_count']:,} 条 · {latest_c.get('completed_at_text', '')}）" if type(latest_c.get('row_count')) is int else ''
        msg_lines.append(f"最新完成：{latest_c['name']}{rows_bit}")
        if latest_c.get('output_path'):
            msg_lines.append(f"结果路径：{latest_c['output_path']}")
    for anom in (snap.get('anomalies') or [])[:2]:
        msg_lines.append(f"⚠ {anom['message']}")
    ev = {
        'key': f'digest:{int(time.time())}',
        'kind': 'milestone',
        'notify': True,
        'message': '\n'.join(msg_lines),
    }
    forced_watch = copy.deepcopy(watch)
    forced_watch['notify'] = dict(notify, on_milestone=True)
    rec = _deliver_companion_notice(store, forced_watch, ev, base_url=base_url)
    with work.transaction(store) as db:
        current = work.get(db, KIND, companion_id)
        if rec is not None:
            current.setdefault('notifications', []).append(rec)
            current['notifications'] = current['notifications'][-50:]
        work.put(db, KIND, current)
    return {'receipt': rec, 'companion': _public_watch(current, compact=False)}


def collect_semantic_evidence(path_str, *, max_items=24, prev_snap=None):
    """Collect a bounded, privacy-scrubbed metadata & file-content digest for read-only Agent causal analysis."""
    snap = prev_snap if (isinstance(prev_snap, dict) and prev_snap.get('root_path')) else inspect_directory(path_str)
    root = Path(snap['root_path'])
    root_resolved = root.resolve(strict=False)
    top_readme = _safe_read_text(root / 'README.md', max_bytes=32768, root_resolved=root_resolved) if (root / 'README.md').is_file() else ''
    top_headings = [ln.strip() for ln in top_readme.splitlines() if ln.strip().startswith('#')][:24]

    excerpts = []
    if snap['mode'] == 'topic_workspace':
        for r in (snap.get('rounds') or [])[:max_items]:
            d = root / r['name']
            rm_txt = _safe_read_text(d / 'README.md', max_bytes=4096, root_resolved=root_resolved) if (d / 'README.md').is_file() else ''
            rm_short = '\n'.join(ln.strip() for ln in rm_txt.splitlines() if ln.strip() and not ln.strip().startswith('| ---'))[:520]
            excerpts.append({
                'name': r['name'],
                'stage_role': r.get('stage_role', ''),
                'status': r['status'],
                'row_count': r.get('row_count'),
                'table_count': r.get('table_count', 0),
                'status_detail': r.get('status_detail', ''),
                'evidence_files': r.get('evidence_files', []),
                'readme_excerpt': rm_short,
            })
    elif snap['mode'] == 'batch_shards':
        for sh in (snap.get('shards') or [])[:max_items]:
            excerpts.append({
                'name': sh['name'],
                'status': sh['status'],
                'row_count': sh.get('row_count'),
                'smoke_row_count': sh.get('smoke_row_count'),
                'status_detail': sh.get('status_detail', ''),
            })
    else:
        for r in (snap.get('rounds') or [])[:max_items]:
            excerpts.append({
                'name': r['name'],
                'status': r['status'],
                'metrics': r.get('metrics', {}),
                'status_detail': r.get('status_detail', ''),
            })

    fp = snap.get('structure_fingerprint') or digest([(e['name'], e['status'], e.get('row_count')) for e in excerpts])[:16]
    return {
        'root_path': str(root),
        'mode': snap['mode'],
        'structure_fingerprint': fp,
        'headline': snap.get('headline', ''),
        'top_readme_headings': top_headings,
        'top_readme_tail': '\n'.join(top_readme.splitlines()[-35:])[:1800] if top_readme else '',
        'items': excerpts,
        'anomalies': (snap.get('anomalies') or [])[:8],
    }


def _synthesize_content_evidence_analysis(snap, evidence):
    """Pure in-process content-evidence digest (zero external CLI subprocesses or data exfiltration)."""
    mode = snap.get('mode')
    lane_notes = {}
    if mode == 'topic_workspace':
        rounds = snap.get('rounds') or []
        rg_rounds = ((snap.get('research_graph') or {}).get('rounds') or [])
        stage_titles = [r['title'].split('·')[-1].strip() for r in rg_rounds]
        issue_items = [r for r in rounds if r['status'] in ('incomplete', 'failed', 'stalled', 'waiting_primary')]
        prep_items = [r for r in rounds if r['status'] == 'prepared']

        for r in (issue_items + prep_items)[:10]:
            lane_notes[r['name']] = r.get('status_detail', '')

        chain_str = ' → '.join(stage_titles) if stage_titles else '多阶段实验'
        prep_desc = (
            f"；最新待启动目录 {prep_items[0]['name']}（"
            + ' · '.join(
                x for x in (
                    f"{prep_items[0]['table_count']} 张表" if prep_items[0].get('table_count') else '',
                    f"{prep_items[0]['row_count']:,} 行" if type(prep_items[0].get('row_count')) is int else '',
                ) if x
            )
            + '）已完成配置检查'
            if prep_items else ''
        )
        semantic_summary = f"基于目录配置与跨文件引用解析出「{chain_str}」主线（共 {len(rounds)} 项子实验）{prep_desc}。"

        if issue_items:
            bad_bits = [f"{r['name']}（{r.get('status_detail', '')}）" for r in issue_items[:3]]
            nested_inc = [s for s in (snap.get('nested_shards') or []) if s['status'] in ('incomplete', 'failed')]
            nested_skip = [s for s in (snap.get('nested_shards') or []) if s.get('status') == 'waiting_primary']
            extra_shard_bit = ''
            if nested_inc or nested_skip:
                s_parts = []
                only_inc = [s for s in nested_inc if s['status'] == 'incomplete']
                only_fail = [s for s in nested_inc if s['status'] == 'failed']
                if only_inc:
                    s_parts.append(f"{', '.join(s['name'] for s in only_inc[:3])} 缺少 state.sqlite 启动中断")
                if only_fail:
                    s_parts.append(f"{', '.join(s['name'] for s in only_fail[:3])} 执行失败")
                if nested_skip:
                    s_parts.append(f"{', '.join(s['name'] for s in nested_skip[:3])} 仅完前置阶段未起全量")
                extra_shard_bit = '；具体分片卡点：' + '，'.join(s_parts)
            bottleneck = '；'.join(bad_bits) + extra_shard_bit + '。'
        else:
            bottleneck = '当前各阶段文件产物与引用均闭合，未发现异常中断项。'

        actions = []
        if prep_items:
            p0 = prep_items[0]
            script_hint = f"/{p0['launcher_script']}" if p0.get('launcher_script') else ''
            actions.append(f"启动待运行实验 {p0['name']}{script_hint}")
        if issue_items:
            actions.append(f"排查并补跑 {issue_items[0]['name']} 中异常或未完的子任务")
        next_act = '；'.join(f"{i}) {act}" for i, act in enumerate(actions, start=1)) + '。' if actions else '持续观察在途实验进度与指标变化。'
    else:
        rg = snap.get('research_graph') or {}
        semantic_summary = rg.get('summary') or snap.get('headline') or '已完成目录结构与阶段内容解析。'
        anoms = snap.get('anomalies') or []
        bottleneck = '；'.join(a['message'] for a in anoms[:3]) if anoms else '未检测到启动异常或停滞分片。'
        next_act = '检查高亮的问题节点并补跑中断分片。' if anoms else '保持只读伴随监控，等待后续分片完成推送。'

    return {
        'source': 'content_evidence',
        'provider': 'platform_analyzer',
        'provider_label': '文件内容与跨文件引用解析',
        'semantic_summary': semantic_summary,
        'bottleneck_diagnosis': bottleneck,
        'next_action': next_act,
        'lane_notes': lane_notes,
    }


def analyze_watch_with_agent(store, companion_id, body=None, *, timeout_seconds=45):
    """Save Agent-submitted causal analysis or synthesize local deterministic file-evidence summary (never calls external CLIs)."""
    body = body if isinstance(body, dict) else {}
    with store.connection() as db:
        watch = work.get(db, KIND, companion_id)

    prev_snap = watch.get('snapshot')
    evidence = collect_semantic_evidence(watch['path'], prev_snap=prev_snap)
    fp = evidence['structure_fingerprint']
    force = bool(body.get('force'))

    if isinstance(body.get('semantic_summary'), str) and body['semantic_summary'].strip():
        analysis = {
            'source': 'agent_tool',
            'provider': str(body.get('provider') or 'agent'),
            'provider_label': '平台连接 Agent 深度梳理',
            'structure_fingerprint': fp,
            'analyzed_at': time.time(),
            'semantic_summary': _scrub_sensitive_text(body['semantic_summary'].strip())[:600],
            'bottleneck_diagnosis': _scrub_sensitive_text(str(body.get('bottleneck_diagnosis') or '').strip())[:800],
            'next_action': _scrub_sensitive_text(str(body.get('next_action') or '').strip())[:600],
            'lane_notes': {
                str(k): _scrub_sensitive_text(str(v))[:240]
                for k, v in (body.get('lane_notes') or {}).items()
                if isinstance(k, str) and isinstance(v, str)
            },
        }
    else:
        existing = watch.get('agent_analysis')
        if isinstance(existing, dict) and existing.get('structure_fingerprint') == fp and not force:
            return {'analysis': existing, 'cached': True, 'companion': _public_watch(watch, compact=False)}

        snap = inspect_directory(watch['path'], stall_minutes=watch['stall_minutes'], prev_snap=prev_snap)
        analysis = _synthesize_content_evidence_analysis(snap, evidence)
        analysis['structure_fingerprint'] = fp
        analysis['analyzed_at'] = time.time()

    with work.transaction(store) as db:
        current = work.get(db, KIND, companion_id)
        current['agent_analysis'] = analysis
        note_text = f"【研究脉络梳理】{analysis['semantic_summary']}\n卡点诊断：{analysis['bottleneck_diagnosis']}\n建议动作：{analysis['next_action']}"
        timelines.append(
            db, current['timeline_id'], f"semantic:{fp}:{analysis['source']}",
            note_text, 'note', [{'companion_id': companion_id, 'kind': 'semantic_analysis'}],
            actor='agent' if analysis['source'] != 'content_evidence' else 'platform',
        )
        work.put(db, KIND, current)
    return {'analysis': analysis, 'cached': False, 'companion': _public_watch(current, compact=False)}


def delete_watch(store, companion_id):
    with work.transaction(store) as db:
        watch = work.get(db, KIND, companion_id)
        db.execute('DELETE FROM work_objects WHERE kind=? AND id=?', (KIND, companion_id))
        db.execute('DELETE FROM observation_views WHERE run_id=?', (companion_id,))
        timelines.append(
            db, watch['timeline_id'], f"unwatch:{companion_id}",
            '已解除对该外部实验目录的伴随观察；原目录文件未做任何改动，已同步的 Timeline 记录保留。',
            'note', [{'companion_id': companion_id}], actor='user',
        )
    return {'deleted': True, 'id': companion_id, 'timeline_id': watch['timeline_id']}


def tick(engine):
    """Periodic non-blocking background poll called by WorkRuntime.tick() using dedicated companion thread pool."""
    if getattr(engine, 'stopping', None) is not None and engine.stopping.is_set():
        return
    now = time.time()
    due_ids = []
    lease_timeout = 300.0
    with engine.store.connection() as db:
        for item in work.rows(db, KIND):
            if item.get('status') == 'paused':
                continue
            is_busy = bool(item.get('syncing') and (now - (item.get('syncing_since') or 0.0)) < lease_timeout)
            if not is_busy and (item.get('next_at') or 0) <= now:
                due_ids.append(item['id'])
    base_url = work.preferred_http_base(getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''))
    pool = getattr(engine, 'companion_pool', engine.pool)
    for cid in due_ids:
        if getattr(engine, 'stopping', None) is not None and engine.stopping.is_set():
            return
        with work.transaction(engine.store) as db:
            cur = work.get(db, KIND, cid)
            is_busy = bool(cur.get('syncing') and (now - (cur.get('syncing_since') or 0.0)) < lease_timeout)
            if cur.get('status') == 'paused' or is_busy:
                continue
            cur['status'] = 'watching'
            cur['syncing'] = True
            cur['syncing_since'] = now
            work.put(db, KIND, cur)
        try:
            engine.futures.add(pool.submit(sync_watch, engine.store, cid, base_url=base_url))
        except RuntimeError:
            with work.transaction(engine.store) as db:
                cur = work.get(db, KIND, cid)
                cur['syncing'] = False
                cur['syncing_since'] = None
                work.put(db, KIND, cur)
            return
