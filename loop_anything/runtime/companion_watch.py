"""Adaptive read-only companion watcher for external/NAS Auto Research & training directories.

Allows teammates running older standalone Skills or batch jobs on shared NAS / local machines
to get live Loop Anything visualization, Timeline projection, conversational Q&A via Agent tools,
and cc-connect checkpoint notifications (with exact deliverable paths & row counts) without
modifying a single line of their existing workflow or files.
"""
import copy
import datetime
import functools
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
_PUBLIC_MOUNT_EXACT = {
    '/', '/Users', '/home', '/tmp', '/private', '/private/tmp',
    '/var', '/private/var', '/Volumes', '/mnt', '/mnt/nas', '/mnt/shared', '/mnt/storage',
    '/data', '/shared', '/opt', '/etc', '/root',
}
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
_NAS_OWNER_RE = re.compile(r'/mnt/[^/]+/[^/]+/([A-Za-z0-9_.-]{2,40})/')
_ERROR_LOG_RE = re.compile(
    r'(CUDA out of memory|OutOfMemoryError|NCCL error|ProcessGroupNCCL|Watchdog caught collective operation timeout|'
    r'Traceback \(most recent call last\)|[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception):|oom-killer|Out of memory: Killed process|'
    r'SIGKILL|Segmentation fault|\bKilled\b|No space left on device|Disk quota exceeded|Input/output error|'
    r'CalledProcessError|ChildFailedError|(?:exitcode|exit_code|returncode|exit status)\s*[=:]?\s*[1-9]\d*)',
)
_EXCEPTION_LINE_RE = re.compile(
    r'^\s*(?:(?:\[rank\d+\]:?\s*)|(?:ERROR[:\s]+)|(?:CRITICAL[:\s]+))?'
    r'([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Interrupt|Fault))(?::\s*(.+))?\s*$'
)
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_TQDM_LINE_RE = re.compile(
    r'(\d{1,3})%\|[^|\r\n]{0,60}\|\s*(\d+)\s*/\s*(\d+)\s*\[([0-9:]+)<([0-9:?]+)(?:,\s*([^\]]+))?\]'
)
_STEP_PROGRESS_RE = re.compile(
    r'(?:global_step|step|iter|iteration|batch|processed|shard)[s\s:=]+(\d+)\s*/\s*(\d+)',
    re.I,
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
        allowed_roots = [str(Path(p.strip()).expanduser().resolve(strict=False)).rstrip('/') for p in allowed_env.split(os.pathsep) if p.strip()]
        if allowed_roots and not any(res_str == ar or res_str.startswith(ar + '/') for ar in allowed_roots):
            raise Invalid('所填路径不在允许挂载的实验根目录范围内')
    if _is_public_mount_boundary(raw) or _is_public_mount_boundary(resolved):
        raise Invalid('拒绝直接挂载系统根目录、用户主目录或公共共享挂载根：' + str(raw))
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


def _compute_format_valid_rate(fmt_counts):
    """Compute (valid_count, total_count, valid_rate, top_fallback_key, top_fallback_count) from response_format_counts."""
    if not isinstance(fmt_counts, dict) or not fmt_counts:
        return 0, 0, None, None, 0
    clean = {str(k): int(v) for k, v in fmt_counts.items() if type(v) in (int, float) and v >= 0}
    total = sum(clean.values())
    if total <= 0:
        return 0, 0, None, None, 0

    def _is_valid_key(k):
        kl = k.strip().lower()
        if any(bad in kl for bad in ('invalid', 'fallback', 'error', 'fail', 'raw', 'empty', 'trunc', 'reject', 'malform', 'bad')):
            return False
        return (
            kl == 'valid'
            or kl.startswith(('valid_', 'schema', 'parsed', 'strict'))
            or kl.endswith('_valid')
            or kl in ('ok', 'success', 'passed')
        )

    valid_keys = [k for k in clean if _is_valid_key(k)]
    if not valid_keys:
        return 0, total, None, None, 0
    v_cnt = sum(clean[k] for k in valid_keys)
    non_valid = [(k, v) for k, v in clean.items() if k not in valid_keys]
    top_fb_k, top_fb_v = max(non_valid, key=lambda kv: kv[1], default=(None, 0))
    return v_cnt, total, round(v_cnt / total, 4), top_fb_k, top_fb_v


def _inspect_stage_dir(stage_dir, now, stall_seconds):
    mf_path = stage_dir / 'manifest.json'
    metrics_path = next((stage_dir / n for n in ('metrics.json', 'result.json', 'results.json', 'eval_results.json', 'summary.json') if (stage_dir / n).is_file()), None)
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
        _, _, stage_valid_rate, _, _ = _compute_format_valid_rate(clean_fmt)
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

    if stats['file_count'] > 0:
        stage_hits = _scan_log_errors(stage_dir, max_files=4)
        if stage_hits:
            hit0 = stage_hits[0]
            return {
                'name': stage_dir.name,
                'family': _stage_family(stage_dir.name),
                'version': _version_rank(stage_dir.name),
                'status': 'failed',
                'issue': hit0['root_cause'],
                'root_cause': hit0['root_cause'],
                'bottom_error_class': hit0.get('bottom_error_class', ''),
                'log_tail': hit0.get('log_tail', []),
                'merged_log_files': hit0.get('merged_files', []),
                'rerun_hint': hit0.get('rerun_hint', ''),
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
    if (d / 'manifest.json').is_file() or (d / 'state.sqlite').is_file() or (d / 'metrics.json').is_file() or (d / 'result.json').is_file() or (d / 'results.json').is_file():
        return True
    fam = _stage_family(d.name)
    if fam in ('smoke', 'full', 'train', 'infer', 'prediction', 'scoring', 'eval'):
        if (d / 'state').is_dir():
            return True
        try:
            with os.scandir(d) as it:
                if any(e.is_file(follow_symlinks=False) and e.name.endswith(('.log', '.err', '.jsonl', '.gz')) for e in it):
                    return True
        except OSError:
            pass
    return False


def _shard_group_prefix(name):
    m = re.match(r'^([a-zA-Z]+)-20\d{6}\b', name)
    if m:
        return 'dated:' + m.group(1).lower()
    return name.split('-', 1)[0].lower()


def _inspect_batch_shards(root, child_dirs, now, stall_seconds, authority_doc=None, prev_shard_cache=None, min_valid_rate=0.80):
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
                    sd_p = Path(e.path)
                    sub_dirs.append(sd_p)
                    est = e.stat(follow_symlinks=False)
                    mf_p = sd_p / 'manifest.json'
                    mf_sig = (round(mf_p.stat().st_mtime, 3), mf_p.stat().st_size) if mf_p.is_file() else (-1, -1)
                    sub_sigs.append((e.name, round(est.st_mtime, 3), est.st_size, mf_sig))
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

        bad_stage = next((s for s in sh['stages'].values() if s['status'] == 'failed'), None) if row_status == 'failed' else None
        if bad_stage and bad_stage.get('bottom_error_class'):
            anomalies.append({
                'kind': 'log_error',
                'unit': sh['name'],
                'shards': [sh['name']],
                'bottom_error_class': bad_stage['bottom_error_class'],
                'root_cause': bad_stage.get('root_cause') or bad_stage.get('issue', ''),
                'message': f"[{sh['name']}] {bad_stage.get('root_cause') or bad_stage.get('issue', '')}",
                'log_tail': bad_stage.get('log_tail', []),
                'merged_files': bad_stage.get('merged_log_files', []),
                'rerun_hint': bad_stage.get('rerun_hint', ''),
            })
        row_obj = {
            'name': sh['name'],
            'status': row_status,
            'status_label': STATUS_LABELS.get(row_status, row_status),
            'status_detail': status_detail,
            'root_cause': (bad_stage.get('root_cause') or bad_stage.get('issue', '')) if bad_stage else '',
            'bottom_error_class': bad_stage.get('bottom_error_class', '') if bad_stage else '',
            'log_tail': bad_stage.get('log_tail', []) if bad_stage else [],
            'merged_log_files': bad_stage.get('merged_log_files', []) if bad_stage else [],
            'rerun_hint': bad_stage.get('rerun_hint', '') if bad_stage else '',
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

    valid_count, fmt_total, valid_rate, top_fb_name, top_fb_cnt = _compute_format_valid_rate(agg_format)
    is_quality_degraded = bool(fmt_total >= 1000 and valid_rate is not None and valid_rate < min_valid_rate)
    if fmt_total > 0 and valid_rate is not None and (valid_rate < max(0.85, min_valid_rate)):
        fb_name = top_fb_name or 'fallback'
        fb_cnt = top_fb_cnt if top_fb_name else max(0, fmt_total - valid_count)
        if fb_cnt > 0:
            pct = round(fb_cnt / fmt_total * 100, 1)
            fb_anom = {
                'kind': 'format_fallback',
                'metric': fb_name,
                'rate': round(fb_cnt / fmt_total, 4),
                'valid_rate': valid_rate,
                'sample_count': fmt_total,
                'degraded': is_quality_degraded,
                'message': (
                    f"质量护栏退化：valid {round(valid_rate * 100, 1)}% < {round(min_valid_rate * 100)}%（{fb_name} 占比 {pct}%，样本 {fmt_total:,} 条）"
                    if is_quality_degraded
                    else f"格式回退提醒：{fb_name} 占比 {pct}%（valid {round(valid_rate * 100, 1)}%）"
                ),
            }
            if is_quality_degraded:
                anomalies.insert(0, fb_anom)
            else:
                anomalies.append(fb_anom)
    non_none_errors = {k: v for k, v in agg_errors.items() if k.lower() not in ('none', 'ok', '0') and v > 0}
    if non_none_errors:
        err_desc = ', '.join(f'{k}={v}' for k, v in sorted(non_none_errors.items()))
        anomalies.append({'kind': 'infer_errors', 'errors': non_none_errors, 'sample_count': fmt_total, 'message': f'推理错误统计（非 none）：{err_desc}'})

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
    has_urgent = bool(failed_shards or incomplete_shards or stalled_shards or skipped_shards or is_quality_degraded)
    health_status = 'attention' if is_quality_degraded else ('completed' if overall_status == 'completed' else ('attention' if (has_urgent or waiting_primary_shards) else 'healthy'))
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


def _detect_loss_anomaly(losses):
    """Return ('nan_inf' | 'spike' | '', detail_str) from an ordered list of raw loss values."""
    finite_vals = []
    for raw in losses:
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ('nan', 'inf', '-inf', '+inf', 'infinity', '-infinity'):
                return 'nan_inf', f'loss={raw.strip()}'
            try:
                raw = float(low)
            except ValueError:
                continue
        if type(raw) in (int, float):
            if not math.isfinite(raw):
                return 'nan_inf', f'loss={raw}'
            finite_vals.append(float(raw))
    if len(finite_vals) >= 4:
        tail3 = finite_vals[-3:]
        prior = [v for v in finite_vals[:-2] if v > 0]
        if prior and tail3[0] < tail3[1] < tail3[2]:
            base_min = min(prior)
            if tail3[2] >= max(base_min * 2.5, base_min + 1.2):
                return 'spike', f'loss 连续暴涨 ({round(base_min, 4)} → {round(tail3[2], 4)})'
    return '', ''


def _parse_trainer_state_meta_and_entries(fp):
    """Parse trainer_state.json even when > 2 MiB by falling back to a bounded head+tail scan."""
    meta = {
        'found': True, 'global_step': 0, 'max_steps': 0, 'completed': False,
        'loss_anomaly': '', 'loss_anomaly_detail': '', 'latest_loss': None,
        'steps_per_second': None, 'mtime': 0.0,
    }
    entries = []
    try:
        st = fp.stat()
        meta['mtime'] = st.st_mtime
    except OSError:
        return entries, meta
    if st.st_size <= MAX_META_BYTES:
        doc = _safe_read_json(fp)
        if isinstance(doc, dict):
            gs = doc.get('global_step')
            ms = doc.get('max_steps')
            if type(gs) in (int, float) and math.isfinite(gs):
                meta['global_step'] = int(gs)
            if type(ms) in (int, float) and math.isfinite(ms):
                meta['max_steps'] = int(ms)
            if meta['max_steps'] > 0 and meta['global_step'] >= meta['max_steps']:
                meta['completed'] = True
            if isinstance(doc.get('log_history'), list):
                entries = [e for e in doc['log_history'] if isinstance(e, dict)]
    else:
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

    raw_losses = [e.get('loss') for e in entries if 'loss' in e]
    l_kind, l_detail = _detect_loss_anomaly(raw_losses)
    if l_kind:
        meta['loss_anomaly'] = l_kind
        meta['loss_anomaly_detail'] = l_detail
    for e in reversed(entries):
        lv = e.get('loss')
        if type(lv) in (int, float) and math.isfinite(lv):
            meta['latest_loss'] = round(float(lv), 6)
            break
    for e in reversed(entries):
        sps = e.get('train_steps_per_second') or e.get('steps_per_second') or e.get('eval_steps_per_second')
        if type(sps) in (int, float) and math.isfinite(sps) and sps > 0:
            meta['steps_per_second'] = round(float(sps), 4)
            break
    return entries, meta


def _dir_has_trainer_state(d):
    if (d / 'trainer_state.json').is_file() and not (d / 'trainer_state.json').is_symlink():
        return True
    try:
        with os.scandir(d) as it:
            for entry in it:
                if entry.name.startswith('checkpoint-') and re.match(r'^checkpoint-\d+$', entry.name) and entry.is_dir(follow_symlinks=False):
                    ts_p = Path(entry.path) / 'trainer_state.json'
                    if ts_p.is_file() and not ts_p.is_symlink():
                        return True
    except OSError:
        pass
    return False


def _cmp_trainer_state_candidates(a, b):
    ma, mb = a['meta'], b['meta']
    mt_a = float(ma.get('mtime') or 0.0)
    mt_b = float(mb.get('mtime') or 0.0)
    if abs(mt_a - mt_b) <= 0.05:
        ka = (ma['global_step'], ma['max_steps'], a['is_checkpoint'])
        kb = (mb['global_step'], mb['max_steps'], b['is_checkpoint'])
        if ka != kb:
            return 1 if ka > kb else -1
    if mt_a != mt_b:
        return 1 if mt_a > mt_b else -1
    return 0


def _parse_trainer_series(root):
    """Extract numeric training/eval curves and step completion state from trainer_state.json or logging.jsonl."""
    series_map = {}
    trainer_meta = {
        'found': False, 'global_step': 0, 'max_steps': 0, 'completed': False,
        'loss_anomaly': '', 'loss_anomaly_detail': '', 'latest_loss': None,
        'steps_per_second': None, 'mtime': 0.0,
    }
    ts_files = []
    log_jsonl_files = []
    if (root / 'trainer_state.json').is_file() and not (root / 'trainer_state.json').is_symlink():
        ts_files.append((0, root / 'trainer_state.json'))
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
    for _, p in ckpt_subs[:6]:
        if (p / 'trainer_state.json').is_file() and not (p / 'trainer_state.json').is_symlink():
            ts_files.append((1, p / 'trainer_state.json'))
    for p in [root, *sorted(other_subs)[:12]]:
        for fname in ('logging.jsonl', 'metrics.jsonl'):
            fp = p / fname
            if fp.is_file() and not fp.is_symlink():
                log_jsonl_files.append(fp)

    valid_cands = []
    for is_ckpt, fp in ts_files:
        entries, t_meta = _parse_trainer_state_meta_and_entries(fp)
        if entries or t_meta['max_steps'] or t_meta['global_step'] or t_meta['loss_anomaly']:
            valid_cands.append({'is_checkpoint': is_ckpt, 'fp': fp, 'entries': entries, 'meta': t_meta})

    points_by_key = {}
    if valid_cands:
        valid_cands.sort(key=functools.cmp_to_key(_cmp_trainer_state_candidates), reverse=True)
        winner = valid_cands[0]
        w_meta = winner['meta']
        trainer_meta.update({
            'found': True,
            'global_step': w_meta['global_step'],
            'max_steps': w_meta['max_steps'],
            'completed': bool(w_meta['completed']),
            'mtime': float(w_meta.get('mtime') or 0.0),
            'latest_loss': w_meta.get('latest_loss'),
            'steps_per_second': w_meta.get('steps_per_second'),
            'loss_anomaly': w_meta.get('loss_anomaly') or '',
            'loss_anomaly_detail': w_meta.get('loss_anomaly_detail') or '',
        })
        curve_entries = winner['entries']
        if not curve_entries:
            for fallback_cand in valid_cands[1:]:
                if fallback_cand['entries']:
                    curve_entries = fallback_cand['entries']
                    break
        for idx, e in enumerate(curve_entries, start=1):
            step = e.get('step') or e.get('global_step') or e.get('epoch') or idx
            if type(step) not in (int, float) or not math.isfinite(step):
                step = idx
            x_val = round(float(step), 3)
            for k in PRIMARY_METRIC_KEYS:
                v = e.get(k)
                if type(v) in (int, float) and math.isfinite(v):
                    points_by_key.setdefault(k, {})[x_val] = round(float(v), 6)

    if not points_by_key and log_jsonl_files:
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
            if entries and not valid_cands:
                trainer_meta['found'] = True
                try:
                    trainer_meta['mtime'] = max(trainer_meta['mtime'], fp.stat().st_mtime)
                except OSError:
                    pass
                l_kind, l_detail = _detect_loss_anomaly([e.get('loss') for e in entries if 'loss' in e])
                if l_kind and not trainer_meta['loss_anomaly']:
                    trainer_meta['loss_anomaly'] = l_kind
                    trainer_meta['loss_anomaly_detail'] = l_detail
                for e in reversed(entries):
                    gs = e.get('global_step') or e.get('step')
                    ms = e.get('max_steps') or e.get('total_steps')
                    if type(gs) in (int, float) and math.isfinite(gs):
                        trainer_meta['global_step'] = max(trainer_meta['global_step'], int(gs))
                    if type(ms) in (int, float) and math.isfinite(ms):
                        trainer_meta['max_steps'] = max(trainer_meta['max_steps'], int(ms))
                    lv = e.get('loss')
                    if trainer_meta['latest_loss'] is None and type(lv) in (int, float) and math.isfinite(lv):
                        trainer_meta['latest_loss'] = round(float(lv), 6)
                    if trainer_meta['global_step'] and trainer_meta['latest_loss'] is not None:
                        break
                if trainer_meta['max_steps'] > 0 and trainer_meta['global_step'] >= trainer_meta['max_steps']:
                    trainer_meta['completed'] = True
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


def _clean_log_lines(raw_text):
    if not raw_text:
        return []
    cleaned = _scrub_sensitive_text(_ANSI_ESCAPE_RE.sub('', raw_text))
    lines = []
    for raw_ln in cleaned.replace('\r\n', '\n').split('\n'):
        # Keep only the final overwritten frame of a carriage-return tqdm line
        parts = [seg.strip() for seg in raw_ln.split('\r') if seg.strip()]
        if parts:
            lines.append(parts[-1])
    return lines


def _infer_rerun_hint(unit_dir, root_resolved=None, bottom_error_class='', log_head=''):
    """Derive a strictly file-evidence-driven rerun command without fabricating scripts."""
    scripts = []
    for search_dir in ([unit_dir, unit_dir.parent] if unit_dir.parent != unit_dir else [unit_dir]):
        if root_resolved is not None:
            try:
                search_dir.resolve(strict=False).relative_to(root_resolved)
            except ValueError:
                continue
        try:
            for pat in ('run*.sh', 'train*.sh', 'infer*.sh', 'eval*.sh', 'launch*.sh'):
                for sp in sorted(search_dir.glob(pat)):
                    if _is_safe_file_target(sp, root_resolved=root_resolved):
                        scripts.append((search_dir, sp))
        except OSError:
            pass
        if scripts:
            break
    cmd = ''
    if scripts:
        sdir, sp = scripts[0]
        cmd = f'cd {sdir} && bash {sp.name}'
    elif log_head:
        for ln in _clean_log_lines(log_head)[:30]:
            m_cmd = re.match(r'^(?:\+\s+|Command:\s*|cmd:\s*)((?:torchrun|python3?|accelerate|deepspeed|bash)\s+.+)$', ln)
            if m_cmd:
                cmd = f'cd {unit_dir} && {m_cmd.group(1).strip()[:200]}'
                break
    if not cmd:
        return ''
    if bottom_error_class == 'CUDA OOM':
        return f'{cmd}  # 提示：先调小 batch_size 或开启 gradient_checkpointing'
    if bottom_error_class in ('FileNotFoundError', 'KeyError'):
        return f'{cmd}  # 提示：先核对缺失权重或输入文件落盘后再补跑'
    return cmd


def _reverse_extract_root_cause(lines):
    """Walk from the bottom of log lines upwards to extract the true stack-bottom exception or crash signal."""
    if not lines:
        return '', ''
    tail_window = lines[-120:]

    # 1. Reverse scan for explicit fatal signatures (CUDA OOM, NCCL, IO, Python exception stack bottom, Signal/ExitCode)
    for idx in range(len(tail_window) - 1, -1, -1):
        ln = tail_window[idx].strip()
        if not ln or 'Traceback (most recent call last)' in ln:
            continue
        low = ln.lower()
        if 'cuda out of memory' in low or 'outofmemoryerror' in low or 'cublas_status_alloc_failed' in low:
            detail = re.sub(r'^(?:(?:\[rank\d+\]:?\s*)|(?:RuntimeError:\s*)|(?:torch\.cuda\.OutOfMemoryError:\s*))+', '', ln).strip()
            return 'CUDA OOM', f"[CUDA OOM] {detail or 'CUDA out of memory'}"[:200]
        if 'nccl error' in low or 'processgroupnccl' in low or 'watchdog caught collective operation timeout' in low or 'distbackenderror' in low:
            detail = re.sub(r'^(?:\[rank\d+\]:?\s*)', '', ln).strip()
            return 'NCCL Error', f'[NCCL Error] {detail}'[:200]
        if any(tok in low for tok in ('no space left on device', 'disk quota exceeded', 'stale file handle', 'input/output error')):
            return 'IOError', f'[IOError] {ln}'[:200]
        m_exc = _EXCEPTION_LINE_RE.match(ln)
        if m_exc:
            exc_cls = m_exc.group(1).split('.')[-1]
            exc_msg = (m_exc.group(2) or '').strip()
            # Continue if next line or message is actually CUDA OOM already caught above
            return exc_cls, (f'[{exc_cls}] {exc_msg}' if exc_msg else f'[{exc_cls}] 进程抛出未捕获异常')[:200]
        if any(tok in low for tok in ('oom-killer', 'out of memory: killed process', 'sigkill', 'segmentation fault')):
            return 'SIGKILL', f'[SIGKILL] {ln}'[:200]
        if re.search(r'(?:^|\s)Killed(?:\s|$)', ln):
            return 'SIGKILL', f'[SIGKILL] 进程被系统终止 ({ln})'[:200]
        m_exit = re.search(r'(?:CalledProcessError|ChildFailedError|(?:local_rank|process|command)[^\n]{0,60}?(?:exitcode|exit_code|returncode|exit status)\s*[=:]?\s*([1-9]\d*))', ln, re.I)
        if m_exit:
            code_bit = f"ExitCode {m_exit.group(1)}" if m_exit.group(1) else 'SubprocessFailed'
            return code_bit, f'[{code_bit}] {ln}'[:200]

    # 2. If a truncated Traceback block exists without a standard Exception: line at bottom, grab the bottom-most frame/line
    tb_indices = [i for i, ln in enumerate(tail_window) if 'Traceback (most recent call last)' in ln]
    if tb_indices:
        after_tb = [ln.strip() for ln in tail_window[tb_indices[-1] + 1:] if ln.strip()]
        if after_tb:
            bottom_ln = after_tb[-1]
            return 'RuntimeException', f'[RuntimeException] {bottom_ln}'[:200]
        return 'RuntimeException', '[RuntimeException] 异常堆栈在日志尾部被截断'
    return '', ''


def _scan_log_errors(root, *, tail_line_limit=40):
    """Reverse stack-bottom log error scanner with millisecond/same-unit dual-log deduplication."""
    root_resolved = root.resolve(strict=False)
    raw_hits = []
    log_files = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            rel_depth = len(Path(dirpath).relative_to(root).parts)
            if rel_depth > 2:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
            for fn in filenames:
                if fn.endswith(('.log', '.err', 'stderr.txt', 'stdout.txt')):
                    fp = Path(dirpath) / fn
                    if not _is_safe_file_target(fp, root_resolved=root_resolved):
                        continue
                    try:
                        log_files.append((fp.stat().st_mtime, fp))
                    except OSError:
                        continue
    except OSError:
        return []
    log_files.sort(key=lambda pair: (pair[0], str(pair[1])), reverse=True)
    for l_mtime, lf in log_files[:16]:
        try:
            tail = _tail_read_text(lf, tail_bytes=32768)
            if not tail or not _ERROR_LOG_RE.search(tail):
                continue
            lines = _clean_log_lines(tail)
            err_cls, root_cause = _reverse_extract_root_cause(lines)
            if not err_cls:
                continue
            rel_path = lf.relative_to(root).as_posix()
            rel_parts = Path(rel_path).parts
            unit_key = rel_parts[0] if len(rel_parts) >= 2 else ''
            unit_dir = (root / unit_key) if unit_key and (root / unit_key).is_dir() else root
            head_txt = _safe_read_text(lf, max_bytes=4096, root_resolved=root_resolved)
            rerun_hint = _infer_rerun_hint(unit_dir, root_resolved=root_resolved, bottom_error_class=err_cls, log_head=head_txt)
            kept_tail = lines[-max(15, min(50, int(tail_line_limit))):]
            norm_sig = re.sub(
                r'(\[rank\d+\]|\brank\s*[=:]?\s*\d+|\bpid\s*[=:]?\s*\d+|0x[0-9a-fA-F]+|\d{2}:\d{2}:\d{2}[.,]?\d*)',
                '',
                root_cause.lower(),
            ).strip()[:96]
            raw_hits.append({
                'kind': 'log_error',
                'unit': unit_key,
                'file': rel_path,
                'merged_files': [rel_path],
                'mtime': l_mtime,
                'bottom_error_class': err_cls,
                'match': err_cls,
                'root_cause': root_cause,
                'norm_sig': norm_sig,
                'log_tail': kept_tail,
                'rerun_hint': rerun_hint,
            })
        except OSError:
            continue

    # Deduplicate/merge same-unit dual logs (e.g. infer.log + prediction.stdout.log or multi-rank logs)
    merged = []
    for hit in raw_hits:
        matched_existing = None
        for ex in merged:
            if ex['unit'] == hit['unit'] and ex['bottom_error_class'] == hit['bottom_error_class']:
                if ex['norm_sig'] == hit['norm_sig'] or abs(ex['mtime'] - hit['mtime']) <= 120.0:
                    matched_existing = ex
                    break
        if matched_existing is not None:
            if hit['file'] not in matched_existing['merged_files']:
                matched_existing['merged_files'].append(hit['file'])
                matched_existing['merged_files'].sort()
            if len(hit['log_tail']) > len(matched_existing['log_tail']):
                matched_existing['log_tail'] = hit['log_tail']
            if not matched_existing['rerun_hint'] and hit['rerun_hint']:
                matched_existing['rerun_hint'] = hit['rerun_hint']
            continue
        merged.append(hit)

    out = []
    for hit in merged:
        files_label = hit['file'] if len(hit['merged_files']) == 1 else f"{hit['merged_files'][0]} 等 {len(hit['merged_files'])} 份同源日志"
        out.append({
            'kind': 'log_error',
            'unit': hit['unit'],
            'file': hit['file'],
            'merged_files': hit['merged_files'],
            'mtime': hit['mtime'],
            'bottom_error_class': hit['bottom_error_class'],
            'match': hit['bottom_error_class'],
            'root_cause': hit['root_cause'],
            'log_tail': hit['log_tail'],
            'rerun_hint': hit['rerun_hint'],
            'message': f"{hit['root_cause']}（来源：{files_label}）",
        })
    return out


def _extract_log_tail_progress_and_nan(directory, root_resolved=None):
    """Read active log tail in a unit directory for tqdm/step progress or NaN loss when no JSON metrics exist yet."""
    log_cands = []
    try:
        for dirpath, dirnames, filenames in os.walk(directory):
            if len(Path(dirpath).relative_to(directory).parts) > 2:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
            for fn in filenames:
                if fn.endswith(('.log', '.err', 'stderr.txt', 'stdout.txt')):
                    fp = Path(dirpath) / fn
                    if _is_safe_file_target(fp, root_resolved=root_resolved):
                        try:
                            log_cands.append((fp.stat().st_mtime, fp))
                        except OSError:
                            pass
    except OSError:
        return None, ''
    if not log_cands:
        return None, ''
    log_cands.sort(key=lambda pair: pair[0], reverse=True)
    for _, fp in log_cands[:3]:
        tail = _tail_read_text(fp, tail_bytes=16384)
        lines = _clean_log_lines(tail)
        loss_nan = ''
        for ln in reversed(lines[-40:]):
            if re.search(r'\bloss\s*[=:]\s*(?:nan|inf|-inf|infinity)\b', ln, re.I) or 'loss is nan' in ln.lower():
                loss_nan = 'loss=NaN/Inf'
                break
        for ln in reversed(lines[-40:]):
            m_tq = _TQDM_LINE_RE.search(ln)
            if m_tq:
                pct = float(m_tq.group(1))
                cur_s, max_s = int(m_tq.group(2)), int(m_tq.group(3))
                eta_raw = m_tq.group(5) if m_tq.group(5) != '?' else ''
                rate_raw = (m_tq.group(6) or '').strip()
                return {
                    'step': cur_s,
                    'max_steps': max_s,
                    'pct': round((cur_s / max_s) * 100, 1) if max_s > 0 else pct,
                    'eta_text': eta_raw,
                    'throughput_text': rate_raw,
                    'source': 'log_tail',
                }, loss_nan
            m_st = _STEP_PROGRESS_RE.search(ln)
            if m_st:
                cur_s, max_s = int(m_st.group(1)), int(m_st.group(2))
                if max_s > 0 and 0 <= cur_s <= max_s:
                    m_loss = re.search(r'\bloss\s*[=:]\s*([0-9]+(?:\.[0-9]+)?(?:e[+-]?\d+)?)', ln, re.I)
                    loss_val = round(float(m_loss.group(1)), 6) if m_loss else None
                    return {
                        'step': cur_s,
                        'max_steps': max_s,
                        'pct': round((cur_s / max_s) * 100, 1),
                        'loss': loss_val,
                        'eta_text': '',
                        'throughput_text': f'{cur_s}/{max_s}',
                        'source': 'log_tail',
                    }, loss_nan
        if loss_nan:
            return None, loss_nan
    return None, ''


def _scale_multiplier_from_name(name, row_count=None):
    """Dynamic expected duration multiplier for 200k / 400k / 1M shards."""
    if type(row_count) is int and row_count > 0:
        if row_count >= 800_000:
            return 2.5
        if row_count >= 350_000:
            return 1.6
        return 1.0
    low = str(name or '').lower()
    for m in _DATA_SCALE_TOKEN_RE.finditer(low):
        tok = m.group(1)
        num = float(tok[:-1])
        val = num * (1e6 if tok[-1] == 'm' else 1e3)
        if val >= 800_000:
            return 2.5
        if val >= 350_000:
            return 1.6
    return 1.0


def _classify_five_state(*, status, idle_seconds=0, stall_seconds=1800, stage_name='', unit_name='',
                         row_count=None, valid_rate=None, sample_total=0, min_valid_rate=0.80,
                         loss_anomaly='', loss_anomaly_detail='', root_cause='', is_queued=False):
    """Map a GPU unit/shard/round into the 5 precise operational states with honest stopped duration."""
    idle = max(0, int(round(idle_seconds or 0)))
    fam = _stage_family(stage_name) if stage_name else ''
    stage_tag = f' ({fam})' if fam in ('smoke', 'full') else ''

    # 1. Silent degradation checks (highest value GPU-saving signal!)
    if loss_anomaly:
        return 'degraded', f"🟠 静默退化 ({loss_anomaly_detail or 'Loss NaN/突增'})", 0
    eff_samples = max(int(sample_total or 0), int(row_count or 0) if type(row_count) is int else 0)
    if valid_rate is not None and eff_samples >= 1000 and valid_rate < min_valid_rate:
        return 'degraded', f"🟠 静默退化 (valid {round(valid_rate * 100, 1)}% < {round(min_valid_rate * 100)}%)", 0
    if status == 'completed' and row_count == 0:
        return 'degraded', f'🟠 静默退化{stage_tag} (空产出 0 条)', 0

    # 2. Hard crash / failed / incomplete startup -> stopped
    if status in ('failed', 'incomplete') or (root_cause and status != 'completed'):
        dur_txt = _fmt_duration(idle)
        lbl = f'🔴 已停摆 {dur_txt}{stage_tag}' if dur_txt else f'🔴 已报错退出{stage_tag}'
        return 'stopped', lbl, idle

    # 3. Stalled -> distinguish brief slowness (🟡 slow) vs dead stop (🔴 stopped) dynamically by scale & smoke/full
    if status == 'stalled':
        scale_mult = 0.6 if fam == 'smoke' else _scale_multiplier_from_name(unit_name, row_count)
        hard_stop_threshold = max(stall_seconds * 2.5 * scale_mult, 1800.0 if fam == 'smoke' else 5400.0 * scale_mult)
        dur_txt = _fmt_duration(idle) or '超时'
        if idle >= hard_stop_threshold:
            where = ' · 卡在 smoke' if fam == 'smoke' else (f' · {fam}' if fam == 'full' else '')
            return 'stopped', f'🔴 已停摆 {dur_txt}{where}', idle
        where = '卡在 smoke' if fam == 'smoke' else (f'{fam} 阶段' if fam == 'full' else '短时无写入')
        return 'slow', f'🟡 短时卡顿 ({where} {dur_txt})', idle

    # 4. Queued / initializing
    if is_queued or status in ('pending', 'queued', 'initializing'):
        return 'queued', '⏳ 排队/拉起中', 0

    # 5. Active running -> healthy
    if status in ('running', 'in_progress', 'executing', 'training'):
        return 'healthy', '🟢 健康推进', 0

    return 'healthy', STATUS_LABELS.get(status, status), 0


def _shorten_recipe_val(val):
    s = str(val).strip().strip('\'"`')
    if not s:
        return ''
    if '/' in s:
        parts = [p for p in s.strip('/').split('/') if p]
        s = '/'.join(parts[-2:]) if len(parts) >= 2 and parts[-1].startswith('checkpoint-') else (parts[-1] if parts else s)
    return s[:36] + ('…' if len(s) > 36 else '')


def _extract_whitelist_recipe(unit_dir, root_resolved=None, extra_doc=None):
    """Extract only the 8 canonical hyperparameter keys from small metadata/config/script files."""
    out = {}

    def _absorb_dict(d, depth=0):
        if not isinstance(d, dict) or depth > 2:
            return
        low_map = {str(k).lower().lstrip('-'): v for k, v in d.items()}
        for canon, aliases in _RECIPE_WHITELIST:
            if canon in out:
                continue
            for al in aliases:
                if al.lower() in low_map:
                    v = low_map[al.lower()]
                    if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip():
                        out[canon] = _shorten_recipe_val(v)
                        break
        for sub_k in ('parameters', 'args', 'training_args', 'hyperparameters', 'config', 'recipe', 'data'):
            if isinstance(d.get(sub_k), dict):
                _absorb_dict(d[sub_k], depth + 1)

    if isinstance(extra_doc, dict):
        _absorb_dict(extra_doc)

    if unit_dir and unit_dir.is_dir():
        for jf in ('action.json', 'spec.json', 'config.json', 'training_args.json', 'manifest.json', 'metrics.json'):
            fp = unit_dir / jf
            if _is_safe_file_target(fp, root_resolved=root_resolved):
                doc = _safe_read_json(fp, root_resolved=root_resolved)
                if isinstance(doc, dict):
                    _absorb_dict(doc)
        yaml_cands = [unit_dir / n for n in ('config.yaml', 'train_config.yaml', 'data_recipe.yaml', 'recipe.yaml')]
        if (unit_dir / 'exp_dir').is_dir() and not (unit_dir / 'exp_dir').is_symlink():
            try:
                yaml_cands.extend(sorted((unit_dir / 'exp_dir').glob('*.y*ml'))[:2])
            except OSError:
                pass
        for yf in yaml_cands[:3]:
            if not _is_safe_file_target(yf, root_resolved=root_resolved):
                continue
            txt = _safe_read_text(yf, max_bytes=16384, root_resolved=root_resolved)
            if 'data' not in out:
                uris = _RECIPE_URI_RE.findall(txt)
                if uris:
                    out['data'] = _shorten_recipe_val(uris[0]) if len(uris) == 1 else f"{_shorten_recipe_val(uris[0])}+{len(uris)-1}"
            for canon, aliases in _RECIPE_WHITELIST:
                if canon in out:
                    continue
                for al in aliases:
                    m_y = re.search(rf'^\s*{re.escape(al)}\s*:\s*([^\s#]+)', txt, re.M | re.I)
                    if m_y:
                        out[canon] = _shorten_recipe_val(m_y.group(1))
                        break
        try:
            sh_cands = sorted(unit_dir.glob('run*.sh'))[:2] or sorted(unit_dir.glob('train*.sh'))[:2]
        except OSError:
            sh_cands = []
        for sf in sh_cands:
            if not _is_safe_file_target(sf, root_resolved=root_resolved):
                continue
            txt = _safe_read_text(sf, max_bytes=16384, root_resolved=root_resolved)
            for canon, aliases in _RECIPE_WHITELIST:
                if canon in out:
                    continue
                for al in aliases:
                    pat = rf'(?:^|\s)(?:--{re.escape(al)}|{re.escape(al.upper())}|{re.escape(al)})(?:\s*[=]\s*|\s+)([^\s\\\'"]+)'
                    m_s = re.search(pat, txt, re.M)
                    if m_s and not m_s.group(1).startswith('$'):
                        out[canon] = _shorten_recipe_val(m_s.group(1))
                        break
    return out


def _diff_recipes(curr_recipe, base_recipe, *, top_k=2):
    """Compute concise Top-2 whitelist recipe delta strings (zero nagging warnings)."""
    if not curr_recipe:
        return []
    if not base_recipe:
        return [f'{k}={curr_recipe[k]}' for k, _ in _RECIPE_WHITELIST if k in curr_recipe][:top_k]
    diffs = []
    for canon, _ in _RECIPE_WHITELIST:
        cv = curr_recipe.get(canon)
        bv = base_recipe.get(canon)
        if cv and cv != bv:
            diffs.append(f'{canon}={cv}')
    return diffs[:top_k]


def _is_public_mount_boundary(cand_path):
    """Guard parent workspace sniffing and watch roots so they never escape into /, /Users, /home, /tmp, /mnt, /mnt/nas, etc."""
    raw_norm = os.path.normpath(str(cand_path)).rstrip('/') or '/'
    if raw_norm in _PUBLIC_MOUNT_EXACT:
        return True
    try:
        res = cand_path.resolve(strict=False)
    except OSError:
        return True
    if _is_forbidden_resolved_path(res):
        return True
    res_str = str(res).rstrip('/') or '/'
    if res_str == '/System/Volumes/Data' or res_str.startswith('/System/Volumes/Data/'):
        res_str = res_str[len('/System/Volumes/Data'):] or '/'
        res = Path(res_str)
    if res_str in _PUBLIC_MOUNT_EXACT:
        return True
    parts = res.parts  # ('/', 'Users', 'alice', ...)
    if len(parts) <= 2:
        return True
    # Block direct user home directories (/Users/<user>, /home/<user>) and direct volume roots (/Volumes/<vol>)
    if parts[1] in ('Users', 'home', 'Volumes') and len(parts) <= 3:
        return True
    # Block NAS top-level mount/bucket roots (/mnt/<share>, /mnt/nas/<bucket>)
    if parts[1] == 'mnt':
        if len(parts) <= 3:
            return True
        if parts[2] in ('nas', 'shared', 'storage') and len(parts) <= 4:
            return True
    # Block bare system temporary root directories (/tmp/tmpXXX or /private/var/folders/.../T/tmpXXX)
    if res.parent in (Path('/tmp'), Path('/private/tmp')) and res.name.startswith('tmp'):
        return True
    if res.parent.name == 'T' and 'folders' in parts and res.name.startswith('tmp'):
        return True
    allowed_env = os.environ.get('LOOP_COMPANION_ALLOWED_ROOTS', '').strip()
    if allowed_env:
        allowed_roots = [str(Path(p.strip()).expanduser().resolve(strict=False)).rstrip('/') for p in allowed_env.split(os.pathsep) if p.strip()]
        if allowed_roots and not any(res_str == ar or res_str.startswith(ar + '/') for ar in allowed_roots):
            return True
    return False


def _dir_has_experiment_signature(d):
    try:
        for marker in (
            'metrics.json', 'result.json', 'eval_results.json', 'summary.json', 'manifest.json',
            'trainer_state.json', 'state.sqlite', 'action.json', 'spec.json', 'config.json',
            'config.yaml', 'train_config.yaml', 'data_recipe.yaml', 'logging.jsonl',
        ):
            if (d / marker).is_file():
                return True
        if (d / 'exp_dir').is_dir() or (d / 'checkpoints').is_dir() or (d / 'results').is_dir():
            return True
        with os.scandir(d) as it:
            for idx, entry in enumerate(it):
                if idx >= 32:
                    break
                if entry.name in EXCLUDED_DIRS or entry.name.startswith('.'):
                    continue
                if entry.is_file(follow_symlinks=False):
                    if entry.name.endswith(('.sh', '.log', '.jsonl', '.jsonl.gz', '.safetensors', '.pt', '.ckpt')):
                        return True
                elif entry.is_dir(follow_symlinks=False):
                    if entry.name.startswith('checkpoint-') or _stage_family(entry.name) in STAGE_ORDER:
                        return True
    except OSError:
        return False
    return False


def _sniff_parent_workspace(root):
    """Read-only 1~2 level parent workspace sniffer with strict public-mount boundaries."""
    candidates = []
    cur = root
    for depth in (1, 2):
        parent = cur.parent
        if parent == cur or _is_public_mount_boundary(parent):
            break
        cur = parent
        try:
            if not parent.is_dir() or parent.is_symlink():
                break
            entries = list(os.scandir(parent))
        except OSError:
            break
        subdirs = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False) and e.name not in EXCLUDED_DIRS and not e.name.startswith('.')]
        if len(subdirs) > 80:
            continue
        has_anchor = any((parent / af).is_file() for af in ('scope_authority.json', 'results.tsv', 'README.md', 'recipe.yaml', 'config.yaml'))
        exp_sibs = [sd for sd in subdirs[:50] if _dir_has_experiment_signature(sd)]
        if len(exp_sibs) >= 2 or (has_anchor and len(exp_sibs) >= 1 and depth == 2):
            candidates.append({
                'depth': depth,
                'path': str(parent.resolve(strict=False)),
                'name': parent.name,
                'sibling_count': len(exp_sibs),
                'has_anchor': has_anchor,
            })
    if not candidates:
        return None
    chosen = candidates[0]
    if len(candidates) == 2:
        c1, c2 = candidates
        if c1['name'].lower() in ('outputs', 'output', 'runs', 'results', 'experiments', 'exps', 'logs', 'checkpoints') and (c2['has_anchor'] or c2['sibling_count'] >= 2):
            chosen = c2
    return {
        'path': chosen['path'],
        'sibling_count': chosen['sibling_count'],
        'label': f"上级工作区 {chosen['name']}（含 {chosen['sibling_count']} 项同组实验）",
    }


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


def _inspect_generic_or_research_dir(root, child_dirs, now, stall_seconds, authority_doc=None, min_valid_rate=0.80):
    root_resolved = root.resolve(strict=False)
    latest_activity = _latest_mtime_in_dir(root)
    rounds = []
    sample_paths = []
    agg_metrics = {}
    series_points = {}
    anomalies = _scan_log_errors(root)
    log_hit_by_dir = {}
    root_log_hit = None
    for hit in anomalies:
        unit = hit.get('unit') or ''
        if unit:
            log_hit_by_dir.setdefault(unit, hit)
        elif root_log_hit is None:
            root_log_hit = hit

    json_targets = []
    for fname in ('metrics.json', 'result.json', 'results.json', 'eval_results.json', 'summary.json', 'timeline.json', 'manifest.json'):
        if (root / fname).is_file():
            json_targets.append(('root', root / fname))
    for d in child_dirs[:60]:
        if d.name.startswith('checkpoint-') or d.name in ('results', 'checkpoints', 'logs', 'exp_dir', 'data', 'state', 'final'):
            # Internal subfolders of a single training run are not sibling research rounds
            d_mt = _latest_mtime_in_dir(d)
            if d_mt > latest_activity:
                latest_activity = d_mt
            continue
        d_mtime = _latest_mtime_in_dir(d)
        if d_mtime > latest_activity:
            latest_activity = d_mtime
        found_doc = None
        found_file = None
        for fname in ('metrics.json', 'result.json', 'results.json', 'eval_results.json', 'summary.json', 'manifest.json'):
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
                            sub_err = hit.get('root_cause') or hit.get('match')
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

        dir_hit = log_hit_by_dir.get(d.name)
        dir_err = (dir_hit.get('root_cause') or dir_hit.get('match')) if dir_hit else None
        d_launcher = ''
        try:
            with os.scandir(d) as d_it:
                for de in sorted(d_it, key=lambda x: x.name):
                    if de.is_file(follow_symlinks=False) and de.name.endswith('.sh'):
                        d_launcher = de.name
                        break
        except OSError:
            pass
        has_d_trainer = _dir_has_trainer_state(d)
        d_readme_meta = _parse_readme_metadata(_safe_read_text(d / 'README.md', root_resolved=root_resolved)) if (d / 'README.md').is_file() else None
        is_prepared_dir = bool(
            found_doc is None and not dir_err and not inner_stages
            and not has_d_trainer and not (d / 'state.sqlite').is_file()
            and (bool(d_launcher) and (bool(d_readme_meta and d_readme_meta.get('explicit_unstarted')) or (d / 'exp_dir').is_dir())
                 or bool(d_readme_meta and d_readme_meta.get('explicit_unstarted')))
        )
        has_aux_signal = bool(spec_doc or dir_err or inner_stages or is_prepared_dir or has_d_trainer or (d / 'state.sqlite').is_file())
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
            if r_rows is None and d_readme_meta and d_readme_meta.get('row_count') is not None:
                r_rows = d_readme_meta['row_count']
            fmt_counts = meta_doc.get('response_format_counts') if isinstance(meta_doc.get('response_format_counts'), dict) else {}
            _, fmt_sum, parsed_vr, _, _ = _compute_format_valid_rate(fmt_counts)
            r_valid_rate = parsed_vr if parsed_vr is not None else (
                round(float(meta_doc['valid_rate']), 4) if type(meta_doc.get('valid_rate')) in (int, float) and math.isfinite(meta_doc['valid_rate']) else None
            )
            _, sub_tmeta = _parse_trainer_series(d) if (has_d_trainer or (d / 'logging.jsonl').is_file()) else ([], {'found': False, 'loss_anomaly': '', 'loss_anomaly_detail': ''})
            if sub_tmeta.get('found') and sub_tmeta.get('mtime'):
                d_mtime = max(d_mtime, float(sub_tmeta['mtime']))
                if d_mtime > latest_activity:
                    latest_activity = d_mtime
            log_prog, log_nan = _extract_log_tail_progress_and_nan(d, root_resolved=root_resolved)
            loss_anom = sub_tmeta.get('loss_anomaly') or ('nan_inf' if log_nan else '')
            loss_anom_detail = sub_tmeta.get('loss_anomaly_detail') or log_nan
            if loss_anom:
                anomalies.append({
                    'kind': 'loss_degraded',
                    'shards': [d.name],
                    'message': f"[{d.name}] 训练静默退化：{loss_anom_detail}",
                })

            raw_st = str(meta_doc.get('status') or '').strip().lower() if found_doc is not None else ''
            doc_err = meta_doc.get('error') if found_doc is not None else None
            doc_failed = found_doc is not None and (
                raw_st in ('failed', 'error', 'fault', 'crashed', 'aborted')
                or (isinstance(doc_err, str) and doc_err.strip())
            )
            doc_running = found_doc is not None and (
                raw_st in ('running', 'in_progress', 'executing', 'training', 'started', 'initializing')
                or (found_file and found_file.name == 'manifest.json' and r_rows is None and not m)
            )
            doc_done = found_doc is not None and not doc_failed and not doc_running
            found_done_mtime = 0.0
            if doc_done and found_file:
                try:
                    found_done_mtime = found_file.stat().st_mtime
                except OSError:
                    found_done_mtime = 0.0

            has_sub_tmeta_steps = bool(sub_tmeta.get('found') and sub_tmeta.get('max_steps', 0) > 0)
            sub_tm_mtime = float(sub_tmeta.get('mtime') or 0.0)
            if has_sub_tmeta_steps and not sub_tmeta['completed'] and (not doc_done or sub_tm_mtime > found_done_mtime + 0.05):
                if doc_failed or dir_err or any(s['status'] == 'failed' for s in inner_stages):
                    status = 'failed'
                elif any(s['status'] == 'running' for s in inner_stages) or (now - d_mtime) <= stall_seconds:
                    status = 'running'
                else:
                    status = 'stalled'
            elif found_doc is not None:
                if doc_failed:
                    status = 'failed'
                elif doc_running:
                    status = 'running' if (now - d_mtime) <= stall_seconds else 'stalled'
                elif raw_st in ('done', 'completed', 'succeeded', 'success', 'finished'):
                    status = 'completed'
                else:
                    status = raw_st or 'completed'
            elif is_prepared_dir:
                status = 'prepared'
            elif dir_err or any(s['status'] == 'failed' for s in inner_stages):
                status = 'failed'
            elif has_sub_tmeta_steps and sub_tmeta['completed'] and not any(s['status'] in ('running', 'stalled') for s in inner_stages):
                status = 'completed'
            elif any(s['status'] == 'running' for s in inner_stages) or (now - d_mtime) <= stall_seconds:
                status = 'running'
            else:
                status = 'stalled'

            if not out_path and status == 'completed':
                out_path = str(d)
            try:
                if status == 'completed':
                    f_mt = found_file.stat().st_mtime if found_file else 0.0
                    comp_at = max(f_mt, sub_tm_mtime) or d_mtime
                else:
                    comp_at = None
            except OSError:
                comp_at = d_mtime if status == 'completed' else None
            parent_id, round_num, hypothesis, decision = _extract_lineage_fields({**(spec_doc or {}), **(meta_doc or {})}, d.name)
            if not hypothesis and d_readme_meta and d_readme_meta.get('h1'):
                hypothesis = d_readme_meta['h1']
            rounds.append({
                'name': d.name,
                'status': status,
                'status_label': STATUS_LABELS.get(status, status),
                'launcher_script': d_launcher,
                'round_num': round_num,
                'parent_id': parent_id,
                'hypothesis': hypothesis,
                'decision': decision,
                'error_hint': dir_err or (str(meta_doc.get('error') or '')[:180] if status == 'failed' else ''),
                'root_cause': (dir_hit.get('root_cause') if dir_hit else '') or (str(meta_doc.get('error') or '')[:180] if status == 'failed' else ''),
                'bottom_error_class': dir_hit.get('bottom_error_class', '') if dir_hit else '',
                'merged_log_files': dir_hit.get('merged_files', []) if dir_hit else [],
                'log_tail': dir_hit.get('log_tail', []) if dir_hit else [],
                'rerun_hint': dir_hit.get('rerun_hint', '') if dir_hit else '',
                'loss_anomaly': loss_anom,
                'loss_anomaly_detail': loss_anom_detail,
                'live_progress': log_prog,
                'trainer_meta': sub_tmeta if sub_tmeta.get('found') else None,
                'inner_stages': inner_stages,
                'row_count': r_rows,
                'valid_rate': r_valid_rate,
                'sample_count': fmt_sum,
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
    if _is_safe_file_target(tsv_path, root_resolved=root_resolved):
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
                            'root_cause': row_dict.get('error') or '',
                            'inner_stages': [],
                            'row_count': None,
                            'output_path': row_dict.get('output') or row_dict.get('path') or '',
                            'input_path': '',
                            'metrics': m,
                            '_raw_row': row_dict,
                            'completed_at': tsv_path.stat().st_mtime if rstatus == 'completed' else None,
                            'updated_at': tsv_path.stat().st_mtime,
                        })
                        for mk, mv in m.items():
                            series_points.setdefault(mk, []).append({'x': idx, 'y': mv, 'label': rname})
        except OSError:
            pass

    has_root_done_doc = False
    max_done_mtime = 0.0
    root_out_path = ''
    root_in_path = ''
    root_row_count = None
    root_valid_rate = None
    root_fmt_sum = 0
    for label, jp in json_targets:
        doc = _safe_read_json(jp)
        if isinstance(doc, dict):
            agg_metrics.update(_extract_numeric_metrics(doc))
            op, ip, rc = _extract_paths_and_rows(doc, fallback_dir=root)
            if op and not root_out_path:
                root_out_path = op
            if ip and not root_in_path:
                root_in_path = ip
                sample_paths.append(ip)
            if op:
                sample_paths.append(op)
            if rc is not None and root_row_count is None:
                root_row_count = rc
            fc = doc.get('response_format_counts')
            if isinstance(fc, dict):
                _, fsum, r_vr, _, _ = _compute_format_valid_rate(fc)
                if r_vr is not None:
                    root_fmt_sum = fsum
                    root_valid_rate = r_vr
            elif type(doc.get('valid_rate')) in (int, float) and math.isfinite(doc['valid_rate']):
                root_valid_rate = round(float(doc['valid_rate']), 4)
            st_val = str(doc.get('status') or '').strip().lower()
            if jp.name in ('metrics.json', 'result.json', 'results.json', 'eval_results.json', 'summary.json') and st_val not in ('failed', 'error', 'fault', 'running', 'in_progress'):
                if not doc.get('error'):
                    has_root_done_doc = True
                    try:
                        max_done_mtime = max(max_done_mtime, jp.stat().st_mtime)
                    except OSError:
                        pass

    trainer_series, trainer_meta = _parse_trainer_series(root)
    if trainer_meta.get('found') and trainer_meta.get('mtime'):
        latest_activity = max(latest_activity, float(trainer_meta['mtime']))
    root_log_prog, root_log_nan = _extract_log_tail_progress_and_nan(root, root_resolved=root_resolved)
    root_loss_anom = trainer_meta.get('loss_anomaly') or ('nan_inf' if root_log_nan else '')
    root_loss_detail = trainer_meta.get('loss_anomaly_detail') or root_log_nan
    if root_loss_anom and not rounds:
        anomalies.insert(0, {
            'kind': 'loss_degraded',
            'shards': [root.name],
            'message': f'训练静默退化：{root_loss_detail}',
        })
    if root_valid_rate is not None and max(root_fmt_sum, root_row_count or 0) >= 1000 and root_valid_rate < min_valid_rate and not rounds:
        anomalies.insert(0, {
            'kind': 'format_fallback',
            'valid_rate': root_valid_rate,
            'sample_count': max(root_fmt_sum, root_row_count or 0),
            'degraded': True,
            'message': f'质量护栏退化：valid {round(root_valid_rate * 100, 1)}% < {round(min_valid_rate * 100)}%',
        })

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

    has_done_marker = False
    for m_name, is_dir_m in (('_SUCCESS', False), ('DONE', False), ('final', True)):
        mp = root / m_name
        if mp.is_dir() if is_dir_m else mp.is_file():
            has_done_marker = True
            try:
                m_mt = max(_latest_mtime_in_dir(mp), mp.stat().st_mtime) if is_dir_m else mp.stat().st_mtime
                max_done_mtime = max(max_done_mtime, m_mt)
            except OSError:
                pass
    has_other_done = has_done_marker or has_root_done_doc
    strong_train_completed = has_other_done or trainer_meta['completed']
    if (
        trainer_meta['found']
        and trainer_meta['max_steps'] > 0
        and not trainer_meta['completed']
        and (not has_other_done or float(trainer_meta.get('mtime') or 0.0) > max_done_mtime + 0.05)
    ):
        strong_train_completed = False
    any_root_err_hit = root_log_hit or (anomalies[0] if (not rounds and any(a.get('kind') == 'log_error' for a in anomalies)) else None)
    if any_root_err_hit and any_root_err_hit.get('kind') != 'log_error':
        any_root_err_hit = next((a for a in anomalies if a.get('kind') == 'log_error'), None)
    has_root_log_error = any_root_err_hit is not None

    has_active = any(r['status'] in ('running', 'executing', 'training', 'in_progress') for r in rounds)
    idle = max(0.0, now - latest_activity) if latest_activity else 0.0
    is_single_leaf = False

    if rounds:
        stalled_r_names = [r['name'] for r in rounds if r['status'] == 'stalled']
        if has_active and idle > stall_seconds:
            overall_status = 'stalled'
            anomalies.append({
                'kind': 'stalled',
                'shards': stalled_r_names or [r['name'] for r in rounds if r['status'] != 'completed'],
                'activity_ts': int(latest_activity or 0),
                'message': f'目录已连续 {round(idle / 60)} 分钟无文件更新',
            })
        elif has_active:
            overall_status = 'running'
        elif all(r['status'] == 'completed' for r in rounds):
            overall_status = 'completed'
        elif all(r['status'] in ('completed', 'prepared', 'configured') for r in rounds):
            overall_status = 'running'
        elif any(r['status'] == 'failed' for r in rounds):
            overall_status = 'failed'
            if stalled_r_names:
                anomalies.append({
                    'kind': 'stalled',
                    'shards': stalled_r_names,
                    'activity_ts': int(latest_activity or 0),
                    'message': f"{len(stalled_r_names)} 个实验超过阈值无文件更新（{', '.join(stalled_r_names[:4])}）",
                })
        elif stalled_r_names or idle > stall_seconds:
            overall_status = 'stalled'
            anomalies.append({
                'kind': 'stalled',
                'shards': stalled_r_names or [r['name'] for r in rounds if r['status'] != 'completed'],
                'activity_ts': int(latest_activity or 0),
                'message': (
                    f"{len(stalled_r_names)} 个实验超过阈值无文件更新（{', '.join(stalled_r_names[:4])}）"
                    if stalled_r_names
                    else f'目录已连续 {round(idle / 60)} 分钟无文件更新'
                ),
            })
        else:
            overall_status = 'running'
    else:
        root_readme = _safe_read_text(root / 'README.md', root_resolved=root_resolved) if (root / 'README.md').is_file() else ''
        explicit_unstarted = bool(_UNSTARTED_README_RE.search(root_readme))
        has_leaf_evidence = bool(
            strong_train_completed or has_root_log_error or agg_metrics or series
            or trainer_meta['found'] or root_log_prog or root_loss_anom
            or json_targets or _dir_has_experiment_signature(root)
        )
        if strong_train_completed:
            overall_status = 'completed'
        elif has_root_log_error:
            overall_status = 'failed'
        elif agg_metrics or series or trainer_meta['found'] or root_log_prog:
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
        elif has_leaf_evidence and not explicit_unstarted:
            root_stats = _dir_file_stats(root)
            if root_stats['has_live_output'] and not any((root / p).is_file() for p in ('run.sh', 'train.sh')) and root_stats['live_output_bytes'] > 0:
                overall_status = 'running' if idle <= stall_seconds else 'stalled'
            else:
                overall_status = 'pending'
        else:
            overall_status = 'pending'

        # Single-leaf directory self-healing: synthesize 1/1 single task unit so counts are never all-0!
        if has_leaf_evidence:
            is_single_leaf = True
            leaf_status = 'prepared' if (explicit_unstarted and overall_status == 'pending') else overall_status
            if not root_out_path and leaf_status == 'completed':
                _, _, fallback_rc = _extract_paths_and_rows({}, fallback_dir=root)
                if root_row_count is None:
                    root_row_count = fallback_rc
                for cand in ('predictions.schema-v2.jsonl.gz', 'predictions.jsonl.gz', 'predictions.jsonl', 'model.safetensors'):
                    if (root / cand).is_file():
                        root_out_path = str(root / cand)
                        break
                if not root_out_path:
                    root_out_path = str(root)
            rounds = [{
                'name': root.name,
                'is_self_leaf': True,
                'status': leaf_status,
                'status_label': STATUS_LABELS.get(leaf_status, leaf_status),
                'round_num': _explicit_round_num(root.name),
                'parent_id': '',
                'hypothesis': _parse_readme_metadata(root_readme).get('h1', '') if root_readme else '',
                'decision': '',
                'error_hint': any_root_err_hit.get('root_cause', '') if any_root_err_hit else '',
                'root_cause': any_root_err_hit.get('root_cause', '') if any_root_err_hit else '',
                'bottom_error_class': any_root_err_hit.get('bottom_error_class', '') if any_root_err_hit else '',
                'merged_log_files': any_root_err_hit.get('merged_files', []) if any_root_err_hit else [],
                'log_tail': any_root_err_hit.get('log_tail', []) if any_root_err_hit else [],
                'rerun_hint': (any_root_err_hit.get('rerun_hint', '') if any_root_err_hit else '') or _infer_rerun_hint(root, root_resolved=root_resolved),
                'loss_anomaly': root_loss_anom,
                'loss_anomaly_detail': root_loss_detail,
                'live_progress': root_log_prog,
                'trainer_meta': trainer_meta if trainer_meta.get('found') else None,
                'inner_stages': [],
                'row_count': root_row_count,
                'valid_rate': root_valid_rate,
                'sample_count': root_fmt_sum,
                'output_path': root_out_path,
                'input_path': root_in_path,
                'metrics': {k: v for k, v in agg_metrics.items() if not k.startswith(('latest_', 'best_'))} or dict(agg_metrics),
                'completed_at': latest_activity if leaf_status == 'completed' else None,
                'updated_at': latest_activity,
            }]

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
        default_out = str(root) if r.get('is_self_leaf') else str(root / r['name'])
        recent_completions.append({
            'name': r['name'],
            'stage': 'leaf' if r.get('is_self_leaf') else 'round',
            'row_count': r.get('row_count'),
            'output_path': r.get('output_path') or default_out,
            'input_path': r.get('input_path') or '',
            'completed_at': cts,
            'completed_at_text': _fmt_ts(cts),
            'is_latest_wave': is_latest,
        })
    latest_completion = recent_completions[0] if recent_completions else None

    is_research = authority_doc is not None or (bool(rounds) and not is_single_leaf)
    mode = 'research_workspace' if is_research else 'training_dir'
    mode_label = '单实验目录 (1/1)' if is_single_leaf else (f'多轮实验目录 ({len(rounds)} 项)' if rounds else ('Auto Research 工作区' if authority_doc else '训练 / 实验目录'))
    owner, exp_hint = _infer_owner_and_context(root, sample_paths, authority_doc)

    done_cnt = sum(1 for r in rounds if r['status'] == 'completed')
    metric_bits = [f"{k}={v}" for k, v in list(agg_metrics.items())[:4]]
    headline_parts = []
    if rounds:
        headline_parts.append(f"阶段/实验 {done_cnt}/{len(rounds)} 完成")
    if metric_bits:
        headline_parts.append(' · '.join(metric_bits))
    if anomalies:
        top_msg = anomalies[0].get('root_cause') or anomalies[0].get('message') or f"{len(anomalies)} 项异常提醒"
        headline_parts.append(top_msg if len(anomalies) == 1 else f"{top_msg} 等 {len(anomalies)} 项异常")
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
            'stalled': sum(1 for r in rounds if r['status'] == 'stalled') or (1 if overall_status == 'stalled' and not rounds else 0),
            'incomplete': sum(1 for r in rounds if r['status'] == 'failed'),
            'failed': sum(1 for r in rounds if r['status'] == 'failed'),
            'prepared': sum(1 for r in rounds if r['status'] == 'prepared'),
            'waiting_primary': 0,
            'pending': sum(1 for r in rounds if r['status'] == 'pending'),
        },
    }

    gen_fp = digest([(r['name'], r['status'], r.get('row_count')) for r in rounds[:60]] + [overall_status, sorted(agg_metrics.items())[:6]])[:16]

    return {
        'mode': mode,
        'mode_label': mode_label,
        'is_single_leaf': is_single_leaf,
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


def _inspect_nested_batch(exp_dir, now, stall_seconds, authority_doc=None, prev_shard_cache=None, min_valid_rate=0.80):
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

    direct = _inspect_batch_shards(exp_dir, sub_dirs, now, stall_seconds, authority_doc, prev_shard_cache=prev_shard_cache, min_valid_rate=min_valid_rate)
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
            wb = _inspect_batch_shards(wd, w_children, now, stall_seconds, authority_doc, prev_shard_cache=w_prev, min_valid_rate=min_valid_rate)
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


def _inspect_topic_workspace(root, child_dirs, now, stall_seconds, authority_doc=None, prev_snap=None, min_valid_rate=0.80):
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
            _inspect_nested_batch(d, now, stall_seconds, authority_doc, prev_shard_cache=prev_nested_sh_cache, min_valid_rate=min_valid_rate)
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
                item['root_cause'] = log_errs[0].get('root_cause', log_errs[0]['message'])
                item['bottom_error_class'] = log_errs[0].get('bottom_error_class', '')
                item['merged_log_files'] = log_errs[0].get('merged_files', [])
                item['log_tail'] = log_errs[0].get('log_tail', [])
                item['rerun_hint'] = log_errs[0].get('rerun_hint', '')
                anomalies.append({
                    'kind': 'log_error',
                    'shards': [d.name],
                    'root_cause': item['root_cause'],
                    'bottom_error_class': item['bottom_error_class'],
                    'merged_files': item['merged_log_files'],
                    'log_tail': item['log_tail'],
                    'rerun_hint': item['rerun_hint'],
                    'message': f"[{d.name}] {log_errs[0]['message']}",
                })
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
            'parent_id': it.get('primary_parent', ''),
            'status': it['status'],
            'status_label': STATUS_LABELS.get(it['status'], it['status']),
            'status_detail': it['diagnosis'],
            'is_latest_completion': bool(it.get('is_latest_completion')),
            'is_batch_parent': bool(it.get('batch_summary')),
            'batch_summary': it.get('batch_summary'),
            'launcher_script': it.get('launcher_script', ''),
            'row_count': it.get('row_count'),
            'table_count': it.get('table_count') or it.get('materialized_table_count') or 0,
            'output_path': it.get('output_path', ''),
            'input_path': '',
            'metrics': it.get('metrics', {}),
            'root_cause': it.get('root_cause', ''),
            'bottom_error_class': it.get('bottom_error_class', ''),
            'merged_log_files': it.get('merged_log_files', []),
            'log_tail': it.get('log_tail', []),
            'rerun_hint': it.get('rerun_hint', ''),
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
        'causal_links': causal_links,
        'nested_shards': nested_shards_flat,
        'metrics': metrics_out,
        'series': [],
        'anomalies': anomalies,
        'last_activity_at': latest_activity,
    }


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
    return any(tok in low for tok in ('loss', 'err', 'wer', 'cer', 'perplexity', 'ppl', 'mae', 'rmse', 'mse'))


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


def inspect_directory(path_str, *, stall_minutes=30, min_valid_rate=0.80, now=None, prev_snap=None):
    """Strictly read-only adaptive inspection of a single local or NAS experiment directory."""
    root = _validate_watch_path(path_str)
    now = time.time() if now is None else float(now)
    stall_seconds = max(60.0, float(stall_minutes) * 60.0)
    min_vr = float(min_valid_rate) if type(min_valid_rate) in (int, float) and 0.0 < float(min_valid_rate) <= 1.0 else 0.80
    authority_doc = _safe_read_json(root / 'scope_authority.json') if (root / 'scope_authority.json').is_file() else None

    try:
        child_dirs = sorted(
            [Path(e.path) for e in os.scandir(root) if e.is_dir(follow_symlinks=False) and e.name not in EXCLUDED_DIRS],
            key=lambda p: p.name,
        )
    except OSError as exc:
        raise Invalid('无法读取目录内容：' + str(exc)) from exc

    def _finalize(raw_snap):
        out = dict(raw_snap, scanned_at=now, root_path=str(root))
        return _attach_three_layer_observability(out, root, now, stall_seconds, min_valid_rate=min_vr, prev_snap=prev_snap)

    looks_like_iterative = (
        authority_doc is not None
        or (root / 'results.tsv').is_file()
        or sum(1 for d in child_dirs[:30] if _explicit_round_num(d.name) is not None) >= 2
    )

    if not looks_like_iterative and len(child_dirs) >= 2:
        if isinstance(prev_snap, dict) and prev_snap.get('mode') == 'topic_workspace':
            topic = _inspect_topic_workspace(root, child_dirs, now, stall_seconds, authority_doc, prev_snap=prev_snap, min_valid_rate=min_vr)
            if topic is not None:
                return _finalize(topic)
        recipe_or_launcher_cnt = sum(
            1 for d in child_dirs[:120]
            if (d / 'exp_dir').is_dir() or any(d.glob('run*.sh')) or any(d.glob('train*.sh')) or (d / 'config.yaml').is_file()
        )
        infer_or_mat_cnt = sum(
            1 for d in child_dirs[:120]
            if re.search(r'(?:^|[_-])(?:infer|inference|predict|rollout|materialize|preprocess|eval|benchmark)', d.name.lower()) or (d / 'logs').is_dir()
        )
        if recipe_or_launcher_cnt >= 2 or (recipe_or_launcher_cnt >= 1 and infer_or_mat_cnt >= 1):
            topic = _inspect_topic_workspace(root, child_dirs, now, stall_seconds, authority_doc, prev_snap=prev_snap, min_valid_rate=min_vr)
            if topic is not None:
                return _finalize(topic)

    batch = _inspect_batch_shards(
        root, child_dirs, now, stall_seconds, authority_doc,
        prev_shard_cache=(prev_snap or {}).get('_shard_cache') if isinstance(prev_snap, dict) else None,
        min_valid_rate=min_vr,
    )
    if batch is not None and batch['stages'] != ['main'] and not (looks_like_iterative and set(batch['stages']).issubset({'train', 'eval', 'scoring', 'prediction', 'prepare', 'acquire'}) and any((d / 'metrics.json').is_file() or (d / 'action.json').is_file() for d in child_dirs[:20])):
        return _finalize(batch)
    if batch is not None and batch['stages'] == ['main'] and len(batch['shards']) >= 2 and not looks_like_iterative:
        # Flat batch shards only when manifest.json carries batch row_count/format distribution rather than research metrics
        has_batch_manifest = any((d / 'manifest.json').is_file() and not (d / 'metrics.json').is_file() for d in child_dirs[:20])
        if has_batch_manifest:
            return _finalize(batch)

    # Check 1-level batch wrapper directory (e.g. <batch>/<scale>/<shard>/<stage>)
    if not looks_like_iterative and 1 <= len(child_dirs) <= 3:
        wrapped_batch = _inspect_nested_batch(root, now, stall_seconds, authority_doc, min_valid_rate=min_vr)
        if wrapped_batch is not None and wrapped_batch['stages'] != ['main']:
            return _finalize(wrapped_batch)

    return _finalize(_inspect_generic_or_research_dir(root, child_dirs, now, stall_seconds, authority_doc, min_valid_rate=min_vr))


DEFAULT_DEBOUNCE_SECONDS = 90.0
DEFAULT_HYSTERESIS_SECONDS = 900.0
DEFAULT_PREPARED_IDLE_SECONDS = 7200.0
DORMANT_AFTER_SECONDS = 48 * 3600.0
STALL_COOLDOWN_SECONDS = 6 * 3600.0
MAX_NOTICES_PER_HOUR = 3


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


def _public_watch(watch, *, compact=False):
    snap = watch.get('snapshot') or {}
    sub = watch.get('subscription') or {
        'route': '',
        'preset': 'core',
        'morning_digest': True,
        'subscribed': False,
        'label': '',
        'is_group': False,
    }
    route_val = str(sub.get('route') or '')
    has_sub = bool(route_val and route_val != 'workspace')
    sub_label = sub.get('label') or (route_val if has_sub else ('仅站内记录' if route_val == 'workspace' else ''))
    active_incs = list((watch.get('active_incidents') or {}).values())
    open_incs = [i for i in active_incs if i.get('status') == 'open']
    top_anom = _top_anomaly_summary(snap, watch.get('active_incidents'))
    vitals = snap.get('vitals') or []
    lead_vital = vitals[0] if vitals else None
    overall_st = snap.get('overall_status', 'pending')
    is_bare_unsub = bool(not has_sub and (overall_st in ('running', 'stalled', 'failed', 'incomplete') or open_incs))

    out = {
        'id': watch['id'],
        'companion_id': watch['id'],
        'title': watch['title'],
        'owner': watch.get('owner', ''),
        'path': watch['path'],
        'tags': watch.get('tags', []),
        'timeline_id': watch['timeline_id'],
        'origin_route': str(watch.get('origin_route') or ''),
        'source_kind': 'companion',
        'topic_kind': 'companion',
        'source_badge': '外部目录 · 只读',
        'read_only': True,
        'status': watch['status'],
        'dormant': bool(watch.get('dormant', False)),
        'overall_status': overall_st,
        'five_state': lead_vital['five_state'] if lead_vital else ('healthy' if overall_st == 'completed' else 'queued'),
        'state_label': lead_vital['state_label'] if lead_vital else ('✅ 已完成' if overall_st == 'completed' else STATUS_LABELS.get(overall_st, overall_st)),
        'stopped_seconds': lead_vital.get('stopped_seconds', 0) if lead_vital else 0,
        'mode': snap.get('mode', 'generic'),
        'mode_label': snap.get('mode_label', '外部目录'),
        'is_single_leaf': bool(snap.get('is_single_leaf', False)),
        'suggested_parent_workspace': snap.get('suggested_parent_workspace'),
        'headline': snap.get('headline', ''),
        'north_star': snap.get('north_star'),
        'champion': snap.get('champion'),
        'latest_is_regressed': bool(snap.get('latest_is_regressed', False)),
        'top_anomaly': top_anom,
        'blast_radius': max(((u.get('blast_radius') or {}).get('blocked_downstream_count', 0) for u in vitals), default=0),
        'health': snap.get('health'),
        'latest_completion': snap.get('latest_completion'),
        'recent_completions': (snap.get('recent_completions') or [])[:5] if compact else (snap.get('recent_completions') or []),
        'metrics': snap.get('metrics', {}),
        'valid_rate': snap.get('valid_rate'),
        'min_valid_rate': watch.get('min_valid_rate', 0.80),
        'anomaly_count': len(snap.get('anomalies') or []),
        'anomalies': (snap.get('anomalies') or [])[:5],
        'active_incidents': active_incs,
        'open_incident_count': len(open_incs),
        'interval': watch['interval'],
        'stall_minutes': watch['stall_minutes'],
        'subscribed': has_sub,
        'bare_running_unsubscribed': is_bare_unsub,
        'subscription_label': sub_label,
        'subscription': dict(sub, stall_minutes=watch['stall_minutes'], min_valid_rate=watch.get('min_valid_rate', 0.80)),
        'last_synced_at': watch.get('last_synced_at'),
        'last_activity_at': snap.get('last_activity_at'),
        'error': watch.get('error'),
        'notification_count': len(watch.get('notifications') or []),
        'agent_analysis': watch.get('agent_analysis'),
        'last_log_inspection': watch.get('last_log_inspection'),
    }
    if not compact:
        pub_snap = {k: v for k, v in snap.items() if not k.startswith('_')}
        out['snapshot'] = pub_snap
        out['vitals'] = vitals
        out['up_next'] = snap.get('up_next')
        out['recent_wave'] = snap.get('recent_wave')
        out['spine'] = snap.get('spine')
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


def _resolve_companion_by_id_or_ref(db, *, companion_id='', timeline_id='', ref=''):
    if companion_id:
        if companion_id.startswith('timeline-'):
            timeline_id = companion_id
        else:
            return work.get(db, KIND, companion_id)
    if timeline_id:
        hit = next((w for w in work.rows(db, KIND) if w.get('timeline_id') == timeline_id), None)
        if hit is not None:
            return hit
        raise Invalid('该课题未关联外部伴随目录：' + timeline_id)
    clean_ref = str(ref or '').strip().strip('[]')
    if clean_ref.startswith('ref:'):
        clean_ref = clean_ref[4:].strip()
    if clean_ref.startswith('c-'):
        short_hex = clean_ref[2:].split('/', 1)[0].strip()
        if short_hex:
            matches = [w for w in work.rows(db, KIND) if w['id'].removeprefix('companion-').startswith(short_hex)]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                matches.sort(key=lambda w: w.get('last_synced_at') or 0, reverse=True)
                return matches[0]
    if clean_ref.startswith('companion-'):
        return work.get(db, KIND, clean_ref)
    raise Invalid('未找到匹配的外部伴随课题（请提供 companion_id、timeline_id 或 [ref:c-xxxxxx]）')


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
                or r.get('root_cause')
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
                'valid_rate': r.get('valid_rate'),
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
            'north_star': pub.get('north_star'),
            'top_anomaly': pub.get('top_anomaly'),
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


def _push_open_p0_snapshot_if_needed(store, companion_id, *, engine=None, base_url='', now=None):
    """Immediately push 1 synthesized '当前未解卡点汇总卡' when an external outlet is bound on a topic with open P0 incidents."""
    with store.connection() as db:
        watch = work.get(db, KIND, companion_id)
    now = max(time.time(), float(watch.get('last_synced_at') or 0.0)) if now is None else float(now)
    sub = watch.get('subscription') or {}
    route = str(sub.get('route') or '')
    if not sub.get('subscribed') or not route or route == 'workspace':
        return None
    open_incs = [
        inc for inc in (watch.get('active_incidents') or {}).values()
        if inc.get('status') == 'open' and route not in (inc.get('notified_routes') or [])
    ]
    if not open_incs:
        return None
    snap = watch.get('snapshot') or {}
    dlink = _resolve_topic_deep_link(store, watch['timeline_id'], focus='diagnosis', engine=engine, base_url=base_url)
    msg, grp_msg = _format_lockscreen_card(watch, snap, card_type='snapshot', incidents=open_incs, deep_link=dlink)
    max_blast = max((i.get('blast_radius', 0) for i in open_incs), default=0)
    spec = {
        'id': uid('cnotice'),
        'key': f"snapshot:{digest([(i['id'], i.get('bucket')) for i in open_incs])[:12]}:{int(now)}",
        'kind': 'snapshot',
        'level': 'P0',
        'event_type': 'incident_summary',
        'focus': 'diagnosis',
        'blast_radius': max_blast,
        'message': msg,
        'group_message': grp_msg,
        'target_incidents': [i['id'] for i in open_incs],
    }
    rec = _deliver_companion_spec(store, watch, spec, engine=engine, base_url=base_url)
    with work.transaction(store) as db:
        _commit_delivery_outcomes(db, companion_id, [(spec, rec)], now)
    return rec


def register_watch(store, body, *, base_url='', engine=None):
    path_str = body.get('path')
    stall_minutes = body.get('stall_minutes', 30)
    interval = body.get('interval', 45)
    min_valid_rate = body.get('min_valid_rate', 0.80)
    debounce_seconds = body.get('debounce_seconds', DEFAULT_DEBOUNCE_SECONDS)
    if type(stall_minutes) not in (int, float) or not 1 <= stall_minutes <= 1440:
        raise Invalid('停滞阈值须在 1–1440 分钟之间')
    if type(interval) not in (int, float) or not 5 <= interval <= 3600:
        raise Invalid('轮询间隔须在 5–3600 秒之间')
    if type(min_valid_rate) not in (int, float) or not 0.05 <= float(min_valid_rate) <= 1.0:
        raise Invalid('质量护栏阈值 min_valid_rate 须在 0.05–1.0 之间')
    if type(debounce_seconds) not in (int, float) or not 0 <= float(debounce_seconds) <= 3600:
        raise Invalid('防抖窗口 debounce_seconds 须在 0–3600 秒之间')

    now = float(body['now']) if type(body.get('now')) in (int, float) else time.time()
    snap = inspect_directory(path_str, stall_minutes=stall_minutes, min_valid_rate=min_valid_rate, now=now)
    if body.get('preview_only') is True:
        return {'preview': snap}

    norm_path = snap['root_path']
    title = (str(body.get('title') or '').strip()) or snap.get('inferred_title') or Path(norm_path).name
    raw_owner = body.get('owner') if body.get('owner') is not None else body.get('created_by')
    owner = (str(raw_owner or '').strip()) if raw_owner is not None else (snap.get('inferred_owner') or '')
    if not owner and snap.get('inferred_owner'):
        owner = snap['inferred_owner']
    raw_tags = body.get('tags') if isinstance(body.get('tags'), list) else []
    tags = timelines.normalize_tags(['外部伴随', *([owner] if owner else []), *raw_tags])
    chat_context = body.get('chat_context') if isinstance(body.get('chat_context'), dict) else None
    remembered_origin = _remember_chat_session(store, chat_context, owner=owner) if chat_context else None
    origin_route = str((remembered_origin or {}).get('route') or '')
    subscription = _normalize_subscription_config(store, body, owner=owner, chat_context=chat_context)

    with work.transaction(store) as db:
        for existing in work.rows(db, KIND):
            if existing.get('path') == norm_path:
                raise Conflict(f"该目录已在伴随列表中（{existing['title']}）")
        objective = f"只读伴随外部实验目录：{norm_path}"
        tl = timelines.create(db, objective=objective, constraints='平台只读观察目录状态与指标，不修改原目录文件或进程。', title=title, tags=tags)
        if origin_route:
            tl['origin_route'] = origin_route
            timelines.save(db, tl)
        init_done = sorted(_completed_item_names(snap))
        idle_poll = max(float(interval), 300.0) if snap['overall_status'] == 'completed' else float(interval)
        watch = {
            'id': uid('companion'),
            'title': title,
            'owner': owner,
            'path': norm_path,
            'tags': tags,
            'timeline_id': tl['id'],
            'origin_route': origin_route,
            'status': 'watching',
            'dormant': False,
            'interval': float(interval),
            'stall_minutes': float(stall_minutes),
            'min_valid_rate': float(min_valid_rate),
            'debounce_seconds': float(debounce_seconds),
            'subscription': subscription,
            'snapshot': snap,
            'completed_seen': init_done,
            'active_incidents': {},
            'digest_events': [],
            'sent_timestamps': [],
            'notifications': [],
            'created_at': now,
            'last_synced_at': now,
            'last_base_url': work.normalize_http_base(base_url),
            'next_at': now + idle_poll,
            'syncing': False,
            'syncing_since': None,
            'error': None,
        }
        due_specs, init_notes = _step_incidents_and_build_notices(
            db, store, watch, None, snap, now=now, initial=True,
            debounce_seconds=debounce_seconds, engine=engine, base_url=base_url,
        )
        _sync_timeline_projection(db, watch, snap, init_notes)
        work.put(db, KIND, watch)
        watch_copy = copy.deepcopy(watch)

    if due_specs:
        deliveries = [(sp, _deliver_companion_spec(store, watch_copy, sp, engine=engine, base_url=base_url)) for sp in due_specs]
        with work.transaction(store) as db:
            watch_copy = _commit_delivery_outcomes(db, watch_copy['id'], deliveries, now)
    return {'companion': _public_watch(watch_copy, compact=False)}


def sync_watch(store, companion_id, *, base_url='', engine=None, now=None, debounce_seconds=None, hysteresis_seconds=None, prepared_idle_seconds=None):
    with store.connection() as db:
        watch = work.get(db, KIND, companion_id)
    effective_base_url = work.normalize_http_base(base_url) or watch.get('last_base_url', '')
    t0 = time.time() if now is None else float(now)
    t_wall = time.time()
    try:
        snap = inspect_directory(
            watch['path'],
            stall_minutes=watch['stall_minutes'],
            min_valid_rate=watch.get('min_valid_rate', 0.80),
            prev_snap=watch.get('snapshot'),
            now=t0,
        )
        err = None
    except Exception as exc:
        snap = None
        err = str(exc)
    scan_elapsed = max(0.0, time.time() - t_wall)

    due_specs = []
    with work.transaction(store) as db:
        current = work.get(db, KIND, companion_id)
        eff_now = t0 if now is not None else time.time()
        if effective_base_url:
            current['last_base_url'] = effective_base_url
        prev_snap = current.get('snapshot')
        prev_scanned_at = (prev_snap or {}).get('scanned_at') or 0.0
        if snap is not None and now is None and snap.get('scanned_at', 0.0) < prev_scanned_at:
            work.put(db, KIND, current)
            return {'companion': _public_watch(current, compact=False)}
        current['syncing'] = False
        current['syncing_since'] = None
        current['last_synced_at'] = eff_now
        current['last_scan_ms'] = round(scan_elapsed * 1000, 1)
        adaptive_iv = max(current['interval'], min(600.0, scan_elapsed * 6.0)) if scan_elapsed > 2.0 else current['interval']
        if snap is not None and snap.get('overall_status') == 'completed':
            adaptive_iv = max(adaptive_iv, 300.0)
        current['next_at'] = eff_now + adaptive_iv
        current['error'] = err
        if snap is not None:
            mono_done = set(current.get('completed_seen') or _completed_item_names(prev_snap))
            due_specs, tl_notes = _step_incidents_and_build_notices(
                db, store, current, prev_snap, snap, now=eff_now, initial=False,
                debounce_seconds=debounce_seconds, hysteresis_seconds=hysteresis_seconds,
                prepared_idle_seconds=prepared_idle_seconds, engine=engine, base_url=effective_base_url,
            )
            mono_done.update(_completed_item_names(snap))
            current['completed_seen'] = sorted(mono_done)[-2000:]
            current['snapshot'] = snap
            if current.get('status') not in ('paused', 'watching'):
                current['status'] = 'watching'
            _sync_timeline_projection(db, current, snap, tl_notes)
        work.put(db, KIND, current)
        watch_copy = copy.deepcopy(current)

    if due_specs:
        deliveries = [(sp, _deliver_companion_spec(store, watch_copy, sp, engine=engine, base_url=effective_base_url)) for sp in due_specs]
        with work.transaction(store) as db:
            watch_copy = _commit_delivery_outcomes(db, companion_id, deliveries, eff_now)

    return {'companion': _public_watch(watch_copy, compact=False)}


def update_subscription(store, companion_id, body, *, engine=None, base_url=''):
    body = body if isinstance(body, dict) else {}
    re_inspect_needed = False
    with work.transaction(store) as db:
        current = work.get(db, KIND, companion_id)
        if 'title' in body and isinstance(body['title'], str) and body['title'].strip():
            current['title'] = body['title'].strip()
        if 'owner' in body and isinstance(body['owner'], str):
            current['owner'] = body['owner'].strip()
        elif 'created_by' in body and isinstance(body['created_by'], str) and not current.get('owner'):
            current['owner'] = body['created_by'].strip()
        if 'stall_minutes' in body and body['stall_minutes'] is not None:
            sm = body['stall_minutes']
            if type(sm) not in (int, float) or not 1 <= sm <= 1440:
                raise Invalid('停滞阈值须在 1–1440 分钟之间')
            if float(sm) != current.get('stall_minutes'):
                current['stall_minutes'] = float(sm)
                re_inspect_needed = True
        if 'min_valid_rate' in body and body['min_valid_rate'] is not None:
            mvr = body['min_valid_rate']
            if type(mvr) not in (int, float) or not 0.05 <= float(mvr) <= 1.0:
                raise Invalid('质量护栏阈值 min_valid_rate 须在 0.05–1.0 之间')
            if float(mvr) != current.get('min_valid_rate', 0.80):
                current['min_valid_rate'] = float(mvr)
                re_inspect_needed = True
        if 'debounce_seconds' in body and body['debounce_seconds'] is not None:
            ds = body['debounce_seconds']
            if type(ds) not in (int, float) or not 0 <= float(ds) <= 3600:
                raise Invalid('debounce_seconds 须在 0–3600 之间')
            current['debounce_seconds'] = float(ds)
        if 'interval' in body and body['interval'] is not None:
            iv = body['interval']
            if type(iv) not in (int, float) or not 5 <= iv <= 3600:
                raise Invalid('轮询间隔须在 5–3600 秒之间')
            current['interval'] = float(iv)
        if 'status' in body:
            if body['status'] not in ('watching', 'paused'):
                raise Invalid('status 仅支持 watching 或 paused')
            current['status'] = body['status']
        if any(k in body for k in ('subscription', 'route', 'preset', 'morning_digest', 'chat_context')):
            chat_ctx = body.get('chat_context') if isinstance(body.get('chat_context'), dict) else None
            new_sub = _normalize_subscription_config(
                store, body, owner=current.get('owner', ''), chat_context=chat_ctx,
                existing_sub=current.get('subscription'), _db=db,
            )
            current['subscription'] = new_sub
            current.pop('notify', None)
        if base_url:
            current['last_base_url'] = work.normalize_http_base(base_url)
        _sync_timeline_projection(db, current, current.get('snapshot') or {}, [])
        work.put(db, KIND, current)

    if re_inspect_needed:
        sync_watch(store, companion_id, base_url=base_url, engine=engine)

    eff_base = work.normalize_http_base(base_url) or current.get('last_base_url', '')
    snap_receipt = _push_open_p0_snapshot_if_needed(store, companion_id, engine=engine, base_url=eff_base)
    with store.connection() as db:
        updated = work.get(db, KIND, companion_id)
    return {
        'companion': _public_watch(updated, compact=False),
        'subscription': dict(updated.get('subscription') or {}, stall_minutes=updated['stall_minutes'], min_valid_rate=updated.get('min_valid_rate', 0.80)),
        'snapshot_notice': snap_receipt,
    }


def _assert_reroot_parent_boundary(old_path, target_raw):
    valid_target = _validate_watch_path(target_raw)
    new_res = valid_target.resolve(strict=False)
    old_res = Path(old_path).expanduser().resolve(strict=False)
    try:
        rel_parts = old_res.relative_to(new_res).parts
    except ValueError as exc:
        raise Invalid('切换上级工作区仅允许向上收口至原实验目录的 1～2 层父目录，禁止跨目录越界切换') from exc
    if not (1 <= len(rel_parts) <= 2):
        raise Invalid('切换上级工作区仅允许向上 1～2 层父目录（禁止保持原路径或跨越超过 2 层祖先目录）')
    if _is_public_mount_boundary(valid_target) or _is_public_mount_boundary(new_res):
        raise Invalid('拒绝切换至系统根目录、用户主目录或公共共享挂载根')
    return valid_target, new_res


def reroot_watch(store, companion_id_or_topic_id, new_path='', *, base_url='', engine=None):
    """One-click switch of a leaf-mounted watch to its bounded parent workspace."""
    with store.connection() as db:
        watch = _resolve_companion_by_id_or_ref(db, companion_id=companion_id_or_topic_id)
    cid = watch['id']
    suggested = ((watch.get('snapshot') or {}).get('suggested_parent_workspace') or {}).get('path') or ''
    target_raw = str(new_path or '').strip() or suggested
    if not target_raw:
        raise Invalid('未提供目标上级工作区路径，且当前目录未嗅探到可用的父级工作区')
    _assert_reroot_parent_boundary(watch['path'], target_raw)
    now = time.time()
    snap = inspect_directory(
        target_raw,
        stall_minutes=watch['stall_minutes'],
        min_valid_rate=watch.get('min_valid_rate', 0.80),
        now=now,
    )
    norm_path = snap['root_path']
    with work.transaction(store) as db:
        for ex in work.rows(db, KIND):
            if ex['id'] != cid and ex.get('path') == norm_path:
                raise Conflict(f"目标上级工作区已在伴随列表中（{ex['title']}）")
        current = work.get(db, KIND, cid)
        _assert_reroot_parent_boundary(current['path'], norm_path)
        old_path = current['path']
        old_leaf_name = Path(old_path).name
        if not current.get('title') or current['title'] == old_leaf_name or current['title'].endswith('/ ' + old_leaf_name):
            current['title'] = snap.get('inferred_title') or Path(norm_path).name
        if not current.get('owner') and snap.get('inferred_owner'):
            current['owner'] = snap['inferred_owner']
        current['path'] = norm_path
        current['snapshot'] = snap
        current['completed_seen'] = sorted(_completed_item_names(snap))
        current['active_incidents'] = {}
        current['last_synced_at'] = now
        if base_url:
            current['last_base_url'] = work.normalize_http_base(base_url)
        _, notes = _step_incidents_and_build_notices(
            db, store, current, None, snap, now=now, initial=True,
            debounce_seconds=current.get('debounce_seconds', DEFAULT_DEBOUNCE_SECONDS),
            engine=engine, base_url=base_url or current.get('last_base_url', ''),
        )
        notes.append({
            'key': f"reroot:{digest([old_path, norm_path])[:12]}",
            'kind': 'reroot',
            'message': f"🧭 已从单子目录 {old_leaf_name} 切换至上级工作区：{norm_path}",
        })
        try:
            tl = timelines.get(db, current['timeline_id'])
            tl['objective'] = f'只读伴随外部实验目录：{norm_path}'
            tl['title'] = current['title']
            timelines.save(db, tl)
        except Invalid:
            pass
        _sync_timeline_projection(db, current, snap, notes)
        work.put(db, KIND, current)
    return {'companion': _public_watch(current, compact=False)}


def companion_incident_action(store, args):
    """Execute Feishu 3-command loop actions on a companion watch (inspect_logs, snooze/dormant, set_threshold, honest pause guard)."""
    args = args if isinstance(args, dict) else {}
    op = str(args.get('operation') or args.get('op') or '').strip()
    if op not in ('inspect_logs', 'snooze', 'dormant', 'wake', 'set_threshold', 'pause'):
        raise Invalid('未知的事故操作 operation：' + op)

    with store.connection() as db:
        watch = _resolve_companion_by_id_or_ref(
            db,
            companion_id=str(args.get('companion_id') or ''),
            timeline_id=str(args.get('timeline_id') or ''),
            ref=str(args.get('ref') or ''),
        )
    cid = watch['id']

    # Strict capability-honesty boundary: read-only companions NEVER fake-pause host GPU processes!
    if op == 'pause':
        return {
            'ok_readonly': True,
            'applied': False,
            'paused': False,
            'read_only': True,
            'companion_id': cid,
            'timeline_id': watch['timeline_id'],
            'error_code': 'readonly_companion_cannot_pause_process',
            'message': (
                f"课题「{watch['title']}」为外部目录只读伴随（{watch['path']}），平台不持有宿主机 GPU 进程句柄，"
                "无法远程暂停或终止外部训练进程（未执行假暂停）。如需静默告警请使用 snooze/dormant，或登录宿主机停止进程。"
            ),
        }

    if op == 'inspect_logs':
        root = Path(watch['path'])
        hits = _scan_log_errors(root, tail_line_limit=50)
        snap = watch.get('snapshot') or {}
        vitals = snap.get('vitals') or []
        if hits:
            h0 = hits[0]
            root_cause = h0['root_cause']
            log_tail = h0['log_tail'][-50:]
            rerun_hint = h0['rerun_hint'] or _infer_rerun_hint(root, root_resolved=root.resolve(strict=False), bottom_error_class=h0.get('bottom_error_class', ''))
            merged_files = h0['merged_files']
        else:
            v0 = next((v for v in vitals if v.get('root_cause') or v.get('log_tail')), vitals[0] if vitals else None)
            root_cause = (v0.get('root_cause') or v0.get('state_label')) if v0 else (_human_projection_summary(snap, watch.get('active_incidents')))
            log_tail = (v0.get('log_tail') or [])[-50:] if v0 else []
            rerun_hint = (v0.get('rerun_hint') if v0 else '') or _infer_rerun_hint(root, root_resolved=root.resolve(strict=False))
            merged_files = (v0.get('merged_log_files') or []) if v0 else []
            if not log_tail:
                # Read latest log file tail even when no fatal regex matched
                log_cands = _bounded_find_files(root, lambda fn: fn.endswith(('.log', '.err', 'stderr.txt', 'stdout.txt')), max_depth=3, max_results=6)
                if log_cands:
                    log_cands.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
                    log_tail = _clean_log_lines(_tail_read_text(log_cands[0], tail_bytes=32768))[-50:]
                    merged_files = [log_cands[0].relative_to(root).as_posix()]

        summary_lines = [
            f"1. 栈底根因：{root_cause or '未检出异常堆栈'}",
            f"2. 日志来源：{', '.join(merged_files) if merged_files else '无日志文件'}（尾部 {len(log_tail)} 行）",
            f"3. 建议补跑：{rerun_hint or '无自动推导脚本，请检查实验目录启动命令'}",
        ]
        inspection = {
            'at': time.time(),
            'root_cause': root_cause,
            'merged_files': merged_files,
            'log_tail': log_tail,
            'rerun_hint': rerun_hint,
            'summary_lines': summary_lines,
        }
        with work.transaction(store) as db:
            current = work.get(db, KIND, cid)
            current['last_log_inspection'] = inspection
            timelines.append(
                db, current['timeline_id'], f"inspect_logs:{int(inspection['at'])}:{digest(root_cause)[:8]}",
                '【查日志诊断】\n' + '\n'.join(summary_lines), 'note',
                [{'companion_id': cid, 'kind': 'inspect_logs', 'files': merged_files}], actor='agent',
            )
            work.put(db, KIND, current)
        return {
            'applied': True,
            'read_only': True,
            'companion_id': cid,
            'timeline_id': watch['timeline_id'],
            **inspection,
        }

    if op == 'set_threshold':
        upd = {}
        if 'stall_minutes' in args and args['stall_minutes'] is not None:
            upd['stall_minutes'] = args['stall_minutes']
        if 'min_valid_rate' in args and args['min_valid_rate'] is not None:
            upd['min_valid_rate'] = args['min_valid_rate']
        if not upd:
            raise Invalid('set_threshold 需提供 stall_minutes 或 min_valid_rate')
        res = update_subscription(store, cid, upd)
        return {'applied': True, 'operation': 'set_threshold', 'companion_id': cid, 'timeline_id': watch['timeline_id'], **res}

    now = time.time()
    target_inc_id = str(args.get('incident_id') or '').strip()
    raw_hours = args.get('snooze_hours') if args.get('snooze_hours') is not None else args.get('hours')
    snooze_hours = float(raw_hours if raw_hours is not None else 6.0)
    with work.transaction(store) as db:
        current = work.get(db, KIND, cid)
        active_incs = current.get('active_incidents') or {}
        affected = []
        if op == 'wake':
            current['dormant'] = False
            current.pop('dormant_at_mtime', None)
            for iid, inc in active_incs.items():
                if not target_inc_id or iid == target_inc_id:
                    inc['status'] = 'open'
                    inc['snooze_until'] = None
                    inc.pop('auto_dormant', None)
                    affected.append(iid)
        else:
            if op == 'dormant':
                current['dormant'] = True
                current['dormant_at_mtime'] = float((current.get('snapshot') or {}).get('last_activity_at') or now)
            for iid, inc in active_incs.items():
                if target_inc_id and iid != target_inc_id:
                    continue
                if op == 'snooze':
                    inc['status'] = 'snoozed'
                    inc['snooze_until'] = now + snooze_hours * 3600.0
                else:
                    inc['status'] = 'dormant'
                    inc['snooze_until'] = None
                affected.append(iid)
        current['active_incidents'] = active_incs
        work.put(db, KIND, current)
    return {
        'applied': True,
        'operation': op,
        'companion_id': cid,
        'timeline_id': watch['timeline_id'],
        'affected_incidents': affected,
        'snooze_until': (now + snooze_hours * 3600.0) if op == 'snooze' else None,
        'dormant': bool(current.get('dormant')),
    }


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
        bottleneck = '；'.join((a.get('root_cause') or a['message']) for a in anoms[:3]) if anoms else '未检测到启动异常或停滞分片。'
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

        snap = inspect_directory(
            watch['path'],
            stall_minutes=watch['stall_minutes'],
            min_valid_rate=watch.get('min_valid_rate', 0.80),
            prev_snap=prev_snap,
        )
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
        try:
            tl = timelines.get(db, watch['timeline_id'])
            tl.pop('companion_id', None)
            timelines.save(db, tl)
        except Invalid:
            pass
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
        rows = db.execute(
            "SELECT id, json_extract(document,'$.status') AS st, json_extract(document,'$.syncing') AS syncing, "
            "json_extract(document,'$.syncing_since') AS syncing_since, json_extract(document,'$.next_at') AS next_at "
            "FROM work_objects WHERE kind=?",
            (KIND,),
        ).fetchall()
    for row in rows:
        if row['st'] == 'paused':
            continue
        syncing_since = row['syncing_since'] if isinstance(row['syncing_since'], (int, float)) else 0.0
        next_at = row['next_at'] if isinstance(row['next_at'], (int, float)) else 0.0
        is_busy = bool(row['syncing'] and (now - syncing_since) < lease_timeout)
        if not is_busy and next_at <= now:
            due_ids.append(row['id'])
    if not due_ids:
        return
    base_url = work.resolve_shareable_web_url(engine.store, engine=engine, shareable_only=False)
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
            engine.futures.add(pool.submit(sync_watch, engine.store, cid, base_url=base_url, engine=engine))
        except RuntimeError:
            with work.transaction(engine.store) as db:
                cur = work.get(db, KIND, cid)
                cur['syncing'] = False
                cur['syncing_since'] = None
                work.put(db, KIND, cur)
            return
