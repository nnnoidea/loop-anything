"""Standardized `topic_probe` v1 protocol, built-in pluggable probe runner, generic fallback, and L0->L1 Loop draft generator."""
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import uid
from loop_anything.runtime import work

PROBE_SCHEMA_VERSION = 1
PROBE_FILENAMES = ('topic_status.json', '.loop-anything-probe.json')
MAX_PROBE_BYTES = 2 * 1024 * 1024
PROBE_TIMEOUT_SECONDS = 15.0

_VALID_STATUSES = frozenset({'running', 'completed', 'failed', 'stalled', 'pending'})
_ERROR_LINE_RE = re.compile(r'(Traceback \(most recent call last\)|^\w*Error:|^\w*Exception:|\bFATAL\b|\bKilled\b|exit code [1-9])', re.I)


def _probes_root():
    return Path(__file__).resolve().parents[2] / 'probes'


def list_builtin_probes():
    """Load built-in probe plugin descriptors from `probes/registry.json` (zero domain words in core)."""
    root = _probes_root()
    reg_file = root / 'registry.json'
    if not reg_file.is_file():
        return []
    try:
        entries = json.loads(reg_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    out = []
    for item in (entries if isinstance(entries, list) else []):
        if not isinstance(item, dict) or not item.get('id') or not item.get('script'):
            continue
        script_path = (root / str(item['script'])).resolve()
        if script_path.parent != root.resolve() or not script_path.is_file():
            continue
        out.append({
            'id': str(item['id']),
            'label': str(item.get('label') or item['id']),
            'script': str(script_path),
            'markers': [str(m) for m in (item.get('markers') or []) if isinstance(m, str) and m.strip()],
        })
    return out


def match_builtin_probe(root, explicit_plugin=None):
    """Deterministically select a built-in probe plugin by explicit ID or directory marker files."""
    root_path = Path(root)
    plugins = list_builtin_probes()
    if explicit_plugin:
        for p in plugins:
            if p['id'] == explicit_plugin:
                return p
        raise Invalid('Unknown built-in probe plugin: ' + str(explicit_plugin))
    if not root_path.is_dir():
        return None
    for p in plugins:
        for marker in p['markers']:
            if any(ch in marker for ch in ('*', '?', '[')):
                if any(root_path.glob(marker)):
                    return p
            elif (root_path / marker).is_file():
                return p
    return None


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
        'done': 'completed', 'success': 'completed', 'succeeded': 'completed', 'finished': 'completed', 'ok': 'completed',
        'error': 'failed', 'crashed': 'failed', 'aborted': 'failed',
        'idle': 'stalled', 'queued': 'pending', 'in_progress': 'running', 'active': 'running',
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
            higher = not any(tok in low for tok in ('error', 'latency', 'duration', 'cost', 'time'))
        return {'name': name, 'value': val, 'higher_is_better': higher}
    val = _safe_float(raw_metric)
    if val is not None:
        return {'name': 'metric', 'value': val, 'higher_is_better': True}
    return None


def normalize_probe_payload(payload, root, *, probe_source='manifest', probe_plugin=None, probe_label=None, now=None, probe_file=None):
    """Convert canonical `topic_probe` v1 JSON into the uniform topic snapshot schema."""
    if not isinstance(payload, dict):
        raise Invalid('topic_probe payload must be a JSON object')
    now = time.time() if now is None else float(now)
    root_path = Path(root)

    title = str(payload.get('title') or '').strip() or root_path.name
    owner = str(payload.get('owner') or '').strip()
    primary_metric = _normalize_metric(payload.get('primary_metric'))
    metric_name = primary_metric['name'] if primary_metric else None
    higher_is_better = primary_metric['higher_is_better'] if primary_metric else True

    rounds = []
    series_values = []
    latest_mtime = _safe_float(payload.get('updated_at')) or 0.0
    if probe_file is not None:
        try:
            latest_mtime = max(latest_mtime, float(Path(probe_file).stat().st_mtime))
        except OSError:
            pass

    for idx, item in enumerate(payload.get('rounds') or []):
        if not isinstance(item, dict):
            continue
        rid = str(item.get('id') or f'r{idx + 1}').strip()
        label = str(item.get('label') or rid).strip()
        r_status = _normalize_status(item.get('status'), default='completed')
        m_val = _safe_float(item.get('metric'))
        if m_val is None and isinstance(item.get('metrics'), dict) and metric_name:
            m_val = _safe_float(item['metrics'].get(metric_name))
        upd = _safe_float(item.get('updated_at')) or latest_mtime or now
        latest_mtime = max(latest_mtime, upd)
        if m_val is not None:
            series_values.append(m_val)
        rounds.append({
            'id': rid,
            'label': label,
            'parent_id': str(item.get('parent_id') or '').strip() or None,
            'status': r_status,
            'metric': m_val,
            'summary': str(item.get('summary') or '').strip()[:240],
            'updated_at': upd,
        })

    if latest_mtime <= 0.0:
        latest_mtime = now

    # Normalize incidents (fault / stall)
    incidents = []
    for idx, inc in enumerate(payload.get('incidents') or []):
        if not isinstance(inc, dict):
            continue
        summary = str(inc.get('summary') or inc.get('message') or '').strip()
        if not summary:
            continue
        raw_kind = str(inc.get('kind') or 'fault').strip().lower()
        kind = 'stall' if raw_kind in ('stall', 'stalled', 'timeout') else 'fault'
        incidents.append({
            'key': str(inc.get('key') or f'probe-inc-{idx + 1}').strip(),
            'kind': kind,
            'summary': summary[:300],
            'excerpt': str(inc.get('excerpt') or '').strip()[:800],
        })

    # Normalize generic domain-emitted events (e.g. highlight milestones)
    events = []
    for idx, ev in enumerate(payload.get('events') or []):
        if not isinstance(ev, dict):
            continue
        msg = str(ev.get('message') or ev.get('summary') or '').strip()
        if not msg:
            continue
        ek = str(ev.get('kind') or 'highlight').strip().lower()
        if ek not in ('fault', 'stall', 'waiting_user', 'completed', 'highlight'):
            ek = 'highlight'
        events.append({
            'kind': ek,
            'dedupe_key': str(ev.get('dedupe_key') or f'ev-{ek}-{idx + 1}').strip(),
            'message': msg[:300],
        })

    # Normalize deliverables
    deliverables = []
    for d in (payload.get('deliverables') or []):
        if isinstance(d, dict) and d.get('path'):
            deliverables.append({'label': str(d.get('label') or Path(str(d['path'])).name), 'path': str(d['path'])})
        elif isinstance(d, str) and d.strip():
            deliverables.append({'label': Path(d.strip()).name, 'path': d.strip()})

    overall_status = _normalize_status(payload.get('status'), default='failed' if incidents else 'running')
    headline = str(payload.get('headline') or '').strip()
    if not headline:
        bits = [overall_status]
        if primary_metric:
            bits.append(f"{primary_metric['name']}={primary_metric['value']}")
        if rounds:
            bits.append(f'{len(rounds)} rounds')
        headline = ' · '.join(bits)

    sparkline = None
    if len(series_values) >= 2:
        sparkline = {
            'label': metric_name or 'metric',
            'values': series_values[-20:],
            'latest': series_values[-1],
            'higher_is_better': higher_is_better,
        }

    entry_cmd = payload.get('entry_command') if isinstance(payload.get('entry_command'), list) else None
    resume_cmd = payload.get('resume_command') if isinstance(payload.get('resume_command'), list) else None

    return {
        'schema_version': int(payload.get('schema_version') or PROBE_SCHEMA_VERSION),
        'root_path': str(root_path),
        'probe_source': probe_source,
        'probe_plugin': probe_plugin,
        'probe_label': probe_label or ({
            'manifest': 'topic_status.json',
            'command': '自定义探针',
            'builtin': probe_plugin or '内置探针',
            'fallback': '通用目录观测',
        }.get(probe_source, '外部目录')),
        'inferred_title': title,
        'inferred_owner': owner,
        'overall_status': overall_status,
        'headline': headline,
        'primary_metric': primary_metric,
        'rounds': rounds,
        'sparkline': sparkline,
        'incidents': incidents,
        'events': events,
        'deliverables': deliverables,
        'latest_mtime': latest_mtime,
        'last_activity_at': latest_mtime,
        'stopped_seconds': max(0, int(now - latest_mtime)) if overall_status in ('running', 'stalled') else 0,
        'log_excerpt': str(payload.get('log_excerpt') or '').strip()[:1200],
        **({'entry_command': [str(x) for x in entry_cmd if isinstance(x, str) and x.strip()]} if entry_cmd else {}),
        **({'resume_command': [str(x) for x in resume_cmd if isinstance(x, str) and x.strip()]} if resume_cmd else {}),
    }


def _run_probe_subprocess(argv, root_path):
    try:
        proc = subprocess.run(
            argv,
            cwd=str(root_path),
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise Invalid(f'probe_command timed out after {int(PROBE_TIMEOUT_SECONDS)}s') from exc
    except OSError as exc:
        raise Invalid(f'probe_command could not start: {exc}') from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or '').strip()[:300]
        raise Invalid(f'probe_command exited with code {proc.returncode}: {err}')
    raw = (proc.stdout or '').encode('utf-8')
    if len(raw) > MAX_PROBE_BYTES:
        raise Invalid('probe_command output exceeded 2 MiB limit')
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise Invalid('probe_command must output valid JSON on stdout') from exc
    if not isinstance(payload, dict):
        raise Invalid('probe_command stdout JSON must be an object')
    return payload


def _generic_directory_fallback(root_path, *, stall_minutes=30.0, now=None):
    """Domain-free L0 fallback: mtime liveness/stall, generic log tail error scan, and generic metrics.json."""
    now = time.time() if now is None else float(now)
    latest_mtime = 0.0
    newest_log = None
    newest_log_mtime = 0.0
    try:
        latest_mtime = float(root_path.stat().st_mtime)
    except OSError:
        latest_mtime = now

    try:
        entries = list(root_path.iterdir())[:200]
    except OSError:
        entries = []

    for child in entries:
        try:
            if child.is_symlink():
                continue
            st = child.stat()
            if st.st_mtime > latest_mtime:
                latest_mtime = st.st_mtime
            if child.is_file() and child.suffix.lower() in ('.log', '.txt', '.err', '.out') and st.st_size > 0:
                if st.st_mtime >= newest_log_mtime:
                    newest_log_mtime = st.st_mtime
                    newest_log = child
        except OSError:
            continue

    incidents = []
    log_excerpt = ''
    if newest_log is not None:
        try:
            size = newest_log.stat().st_size
            with newest_log.open('rb') as fh:
                if size > 16384:
                    fh.seek(size - 16384)
                tail_text = fh.read().decode('utf-8', errors='replace')
            lines = [ln.rstrip() for ln in tail_text.splitlines() if ln.strip()]
            log_excerpt = '\n'.join(lines[-12:])[:1000]
            err_lines = [ln for ln in lines[-40:] if _ERROR_LINE_RE.search(ln)]
            if err_lines:
                incidents.append({
                    'key': f'log-error:{newest_log.name}',
                    'kind': 'fault',
                    'summary': f'{newest_log.name}: {err_lines[-1][:200]}',
                    'excerpt': '\n'.join(lines[-10:])[:800],
                })
        except OSError:
            pass

    primary_metric = None
    metrics_file = root_path / 'metrics.json'
    if metrics_file.is_file() and not metrics_file.is_symlink():
        try:
            if metrics_file.stat().st_size <= MAX_PROBE_BYTES:
                m_doc = json.loads(metrics_file.read_text(encoding='utf-8'))
                if isinstance(m_doc, dict):
                    for k, v in m_doc.items():
                        fv = _safe_float(v)
                        if fv is not None:
                            primary_metric = _normalize_metric({'name': str(k), 'value': fv})
                            break
        except (OSError, ValueError):
            pass

    idle_sec = max(0.0, now - latest_mtime)
    stalled = idle_sec >= float(stall_minutes) * 60.0 and not incidents
    status = 'failed' if incidents else ('stalled' if stalled else 'running')
    if stalled:
        incidents.append({
            'key': 'dir-stall',
            'kind': 'stall',
            'summary': f'No file updates for {int(idle_sec // 60)} min (threshold {int(stall_minutes)} min)',
        })

    headline = (
        incidents[0]['summary'] if incidents
        else (f"{primary_metric['name']}={primary_metric['value']}" if primary_metric else f'Active ({int(idle_sec)}s since last write)')
    )
    return normalize_probe_payload(
        {
            'schema_version': PROBE_SCHEMA_VERSION,
            'title': root_path.name,
            'status': status,
            'headline': headline,
            'primary_metric': primary_metric,
            'incidents': incidents,
            'log_excerpt': log_excerpt,
            'updated_at': latest_mtime,
        },
        root_path,
        probe_source='fallback',
        probe_label='通用目录观测',
        now=now,
    )


def probe_directory(root, *, probe_command=None, probe_plugin=None, disable_builtin_probes=False, stall_minutes=30.0, now=None):
    """Inspect an external directory in strict priority order:
    1. Manifest (`topic_status.json` / `.loop-anything-probe.json`)
    2. Explicit `probe_command` (argv)
    3. Built-in pluggable `probes/*` matched deterministically via `probes/registry.json`
    4. Generic domain-free fallback (mtime liveness + generic log tail + `metrics.json`)
    """
    root_path = Path(root)
    now = time.time() if now is None else float(now)

    # 1. Explicit manifest in directory
    for fname in PROBE_FILENAMES:
        candidate = root_path / fname
        try:
            if not candidate.is_file() or candidate.is_symlink() or candidate.stat().st_size > MAX_PROBE_BYTES:
                continue
            payload = json.loads(candidate.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            return normalize_probe_payload(payload, root_path, probe_source='manifest', now=now, probe_file=candidate)

    # 2. Explicit probe_command
    if probe_command is not None:
        argv = validate_probe_command(probe_command)
        payload = _run_probe_subprocess(argv, root_path)
        return normalize_probe_payload(payload, root_path, probe_source='command', now=now)

    # 3. Built-in pluggable probe (unless explicitly disabled)
    if not disable_builtin_probes:
        plugin = match_builtin_probe(root_path, explicit_plugin=probe_plugin)
        if plugin is not None:
            payload = _run_probe_subprocess([sys.executable, plugin['script'], str(root_path)], root_path)
            return normalize_probe_payload(
                payload,
                root_path,
                probe_source='builtin',
                probe_plugin=plugin['id'],
                probe_label=plugin['label'],
                now=now,
            )

    # 4. Domain-free generic fallback
    return _generic_directory_fallback(root_path, stall_minutes=stall_minutes, now=now)


def _slug_loop_id(title):
    cleaned = re.sub(r'[^a-zA-Z0-9_-]+', '-', str(title or '').strip()).strip('-').lower()
    return f'l1-{(cleaned[:40] or "external-loop")}-{uid("lp")[-6:]}'


def _infer_external_command(watch_path, snapshot, explicit_command=None):
    if explicit_command is not None:
        return validate_probe_command(explicit_command)
    snap = snapshot if isinstance(snapshot, dict) else {}
    if isinstance(snap.get('entry_command'), list) and snap['entry_command']:
        return list(snap['entry_command'])
    root = Path(watch_path)
    if root.is_dir():
        for name in ('run.sh', 'run.py', 'main.py', 'pipeline.sh', 'pipeline.py'):
            if (root / name).is_file():
                return ['bash', name] if name.endswith('.sh') else ['python3', name]
    return ['python3', '-c', 'print("Replace run_external command with your script entry")']


def build_l1_loop_draft(
    store,
    target_id,
    *,
    loop_name=None,
    command=None,
    resume_command=None,
    max_retries=None,
    include_review=None,
    agent_command=None,
    node_skill=None,
):
    """L0 -> L1 upgrade: wrap a watched directory into an editable Loop draft with built-in retry/resume
    that preserves the exact same Timeline ID when published and started.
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
    retries = 2 if max_retries is None else int(max_retries)
    use_review = True if include_review is None else bool(include_review)
    res_cmd = (
        validate_probe_command(resume_command)
        if resume_command is not None
        else (list(snap['resume_command']) if isinstance(snap.get('resume_command'), list) and snap['resume_command'] else None)
    )

    pm = snap.get('primary_metric') if isinstance(snap.get('primary_metric'), dict) else None
    metric_hint = f"Observed primary metric so far: {pm['name']} = {pm['value']}.\n" if pm else ''
    resume_hint = f"Detected resume command: {' '.join(res_cmd)}.\n" if res_cmd else ''
    handbook_text = (
        f"L1 managed Loop upgraded from L0 watched directory `{watch_path}`.\n"
        f"Reuses Timeline `{watch.get('timeline_id')}` so prior L0 history stays intact.\n"
        f"Built-in deterministic retry policy: up to {retries} automatic retries on transient failure.\n"
        f"{metric_hint}{resume_hint}"
        "Next step (L2): split `run_external` into modular nodes with isolated Skills and offline A/B replay."
    )

    tools = PlatformTools(store)
    created = tools.call('edit_loop', {'action': 'create', 'name': base_title, 'id': loop_id})
    draft_id = created['draft_id']
    rev = created['revision']

    res = tools.call('edit_loop', {
        'action': 'set_loop', 'draft_id': draft_id, 'revision': rev,
        'description': f"L1 editable Loop upgraded from {watch['id']} ({watch_path})",
        'handbook': handbook_text,
    })
    rev = res['revision']

    run_routes = []
    if use_review:
        run_routes = [
            {'id': 'on_external_completed', 'event': 'completed', 'plan': 'review_round',
             'values': {'status': 'completed', 'run_result': {'$': 'outputs.run_result'}}},
            {'id': 'on_external_failed', 'event': 'failed', 'plan': 'review_round',
             'values': {'status': 'failed'}},
        ]

    res = tools.call('edit_loop', {
        'action': 'put_node', 'draft_id': draft_id, 'revision': rev,
        'node_id': 'run_external', 'label': '执行外部脚本（自动重试）',
        'description': 'Wraps the existing external workflow in place with deterministic retry/resume.',
        'instructions': f'Run the existing workflow in `{watch_path}` and report structured outputs.',
        'inputs': [], 'outputs': [{'name': 'run_result', 'type': 'object'}],
        'parameter_schema': {'type': 'object'},
        'routes': run_routes,
    })
    rev = res['revision']

    nodes_list = ['run_external']
    if use_review:
        nodes_list.append('review_and_decide')
        decision_skill = str(node_skill or '').strip() or (
            'Inspect the latest `run_external` outcome and artifacts, diagnose failures or regressions, '
            'decide whether to schedule another round with adjusted parameters or stop, and report structured `decision`.'
        )
        res = tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': draft_id, 'revision': rev,
            'node_id': 'review_and_decide', 'label': '复盘与下轮决策',
            'description': 'Review execution outcome and schedule the next round when needed.',
            'instructions': decision_skill,
            'inputs': [], 'outputs': [{'name': 'decision', 'type': 'object'}],
            'parameter_schema': {'type': 'object'},
            'plan_nodes': ['run_external'],
        })
        rev = res['revision']
        res = tools.call('edit_loop', {
            'action': 'put_step', 'draft_id': draft_id, 'revision': rev,
            'plan': 'review_round', 'step': 'review', 'node_id': 'review_and_decide',
            'inputs': {}, 'parameters': {'$': 'values'},
        })
        rev = res['revision']

    # Build deterministic retry lifecycle for run_external
    transitions = [
        {'from': 'executing', 'event': 'progress', 'to': 'executing'},
        {'from': 'executing', 'event': 'completed', 'to': 'completed'},
    ]
    if retries > 0:
        for ev in ('failed', 'process_error', 'timeout'):
            transitions.append({
                'from': 'executing', 'event': ev, 'to': 'retry',
                'when': {'op': 'le', 'args': [{'path': 'attempt'}, retries]},
            })
            transitions.append({
                'from': 'executing', 'event': ev, 'to': 'fault',
                'when': {'op': 'ge', 'args': [{'path': 'attempt'}, retries + 1]},
            })
    else:
        for ev in ('failed', 'process_error', 'timeout'):
            transitions.append({'from': 'executing', 'event': ev, 'to': 'fault'})

    res = tools.call('edit_loop', {
        'action': 'set_implementation', 'draft_id': draft_id, 'revision': rev,
        'node_id': 'run_external', 'implementation_id': 'local_script',
        'kind': 'command', 'command': ext_cmd, 'cwd': watch_path,
        'lifecycle': {'initial': 'executing', 'transitions': transitions},
        'default': True,
    })
    rev = res['revision']

    if res_cmd:
        res = tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft_id, 'revision': rev,
            'node_id': 'run_external', 'implementation_id': 'resume_script',
            'kind': 'command', 'command': res_cmd, 'cwd': watch_path,
            'lifecycle': {'initial': 'executing', 'transitions': transitions},
            'default': False,
        })
        rev = res['revision']

    if use_review:
        agent_impl_args = {
            'action': 'set_implementation', 'draft_id': draft_id, 'revision': rev,
            'node_id': 'review_and_decide', 'implementation_id': 'decision_agent',
            'kind': 'agent', 'cwd': watch_path, 'default': True,
        }
        if agent_command is not None:
            agent_impl_args['command'] = validate_probe_command(agent_command)
        res = tools.call('edit_loop', agent_impl_args)
        rev = res['revision']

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
        bp, draft_doc['implementations'], draft_id=draft_id, revision=rev,
        assets=draft_doc.get('assets', []), checks=draft_doc.get('checks', {}),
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
        'nodes': nodes_list,
        'entry_command': ext_cmd,
        'resume_command': res_cmd,
        'max_retries': retries,
        'include_review': use_review,
        'migration_stage': 'L1',
        'validation': validation,
        'start_run_hint': {
            'timeline_id': watch.get('timeline_id'),
            'note': 'Pass this timeline_id to start_run() after publishing so L0 history continues seamlessly on the same Timeline.',
        },
    }
