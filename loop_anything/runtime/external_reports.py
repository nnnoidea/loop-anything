"""Agent-native external push reporting, heartbeat watchdog, async notice outbox, and Migration Handoff.

External Agents (or fail-safe script callbacks / `wrap_external.py`) push structured progress directly onto
first-class `work_timelines` + `observation_views` + `work_state` + `work_entries`.
Zero server-side directory polling, zero domain-specific parsers, zero shadow companion tables.
"""
from collections import defaultdict, deque
import copy
import json
import math
import re
import threading
import time

from loop_anything.runtime.model import Conflict, Invalid, digest
from loop_anything.runtime import notifications, timelines, work
from loop_anything.runtime.topic_alerts import (
    STATUS_LABELS,
    enqueue_topic_notice,
    drain_topic_notices,
    step_incidents_and_notices,
)

EXTERNAL_KEY_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$')
MAX_HTTP_REPORT_BYTES = 256 * 1024  # 256 KiB hard cap for /api/external/report
DEFAULT_HEARTBEAT_TTL = 1800.0      # 30 minutes default watchdog TTL when running
MIN_HEARTBEAT_TTL = 30.0
MAX_HEARTBEAT_TTL = 86400.0
MAX_RATE_PER_MINUTE = 60
MAX_METRICS = 30
MAX_SERIES_POINTS = 500
MAX_CONFIG_KEYS = 50
MAX_ARTIFACTS = 50
MAX_STEPS = 30
MAX_RECEIPTS = 64
WATCHDOG_INTERVAL_SECONDS = 15.0

VALID_STEP_STATUSES = ('pending', 'running', 'completed', 'failed', 'skipped')
_VALID_STEP_STATUS_SET = frozenset(VALID_STEP_STATUSES)
_STEP_FROM_RUN_STATUS = {
    'pending': 'pending',
    'running': 'running',
    'waiting_user': 'running',
    'paused': 'running',
    'completed': 'completed',
    'failed': 'failed',
    'stalled': 'failed',
}

_STATUS_ALIASES = {
    'running': 'running', 'active': 'running', 'in_progress': 'running', 'started': 'running',
    'completed': 'completed', 'done': 'completed', 'succeeded': 'completed', 'success': 'completed', 'finished': 'completed',
    'failed': 'failed', 'error': 'failed', 'crashed': 'failed', 'aborted': 'failed',
    'stalled': 'stalled', 'timeout': 'stalled',
    'waiting_user': 'waiting_user', 'waiting': 'waiting_user', 'needs_input': 'waiting_user',
    'paused': 'paused', 'pending': 'pending', 'queued': 'pending',
}

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS = defaultdict(deque)
_LAST_WATCHDOG_AT = 0.0


def _clean_text(value, field, max_len=200):
    if value is None:
        return ''
    if not isinstance(value, str) or '\x00' in value:
        raise Invalid(f'{field} must be text')
    text = value.strip()
    if len(text) > max_len:
        text = text[:max_len]
    return text


def _normalize_status(raw, default='running'):
    if raw is None or raw == '':
        return default
    if not isinstance(raw, str):
        raise Invalid('status must be text')
    norm = _STATUS_ALIASES.get(raw.strip().lower())
    if not norm:
        raise Invalid('Unsupported status: ' + raw)
    return norm


def _check_rate_limit(key, status, now):
    if status in ('failed', 'completed'):
        return  # Always accept terminal transitions
    with _RATE_LOCK:
        cutoff = now - 60.0
        if len(_RATE_BUCKETS) > 1024:
            stale_keys = [k for k, dq in _RATE_BUCKETS.items() if not dq or dq[-1] < cutoff]
            for sk in stale_keys:
                _RATE_BUCKETS.pop(sk, None)
        q = _RATE_BUCKETS[key]
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= MAX_RATE_PER_MINUTE:
            raise Conflict(f'Rate limit exceeded for external_key {key!r} (max {MAX_RATE_PER_MINUTE}/min)')
        q.append(now)


def _flatten_config(raw, *, prefix='', out=None):
    out = {} if out is None else out
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if len(out) >= MAX_CONFIG_KEYS:
            break
        key = f'{prefix}.{k}' if prefix else str(k)
        key = key.strip()[:80]
        if not key:
            continue
        if isinstance(v, (str, int, float, bool)) and not (isinstance(v, float) and not math.isfinite(v)):
            out[key] = v if not isinstance(v, str) else v[:200]
        elif isinstance(v, dict) and not prefix:
            _flatten_config(v, prefix=key, out=out)
    return out


def _normalize_metrics(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise Invalid('metrics must be an object mapping metric names to finite numbers')
    out = {}
    for k, v in raw.items():
        if len(out) >= MAX_METRICS:
            break
        if not isinstance(k, str) or not k.strip():
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise Invalid(f'Metric {k!r} must be a finite number')
        out[k.strip()[:80]] = float(v)
    return out


def _normalize_primary_metric(raw, fallback_metrics=None):
    if raw is None:
        if fallback_metrics:
            first_k, first_v = next(iter(fallback_metrics.items()))
            return {'name': first_k, 'value': first_v}
        return None
    if not isinstance(raw, dict):
        raise Invalid('primary_metric must be an object {name, value, higher_is_better?}')
    name = _clean_text(raw.get('name'), 'primary_metric.name', 80)
    val = raw.get('value')
    if not name or isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise Invalid('primary_metric requires non-empty name and finite numeric value')
    out = {'name': name, 'value': float(val)}
    if 'higher_is_better' in raw and isinstance(raw['higher_is_better'], bool):
        out['higher_is_better'] = raw['higher_is_better']
    return out


def _normalize_error(raw):
    if raw is None or raw == '':
        return None
    if isinstance(raw, str):
        summary = raw.strip()[:600]
        return {'key': 'error', 'summary': summary, 'excerpt': ''} if summary else None
    if not isinstance(raw, dict):
        raise Invalid('error must be a string or object {key?, summary, excerpt?}')
    summary = _clean_text(raw.get('summary') or raw.get('message'), 'error.summary', 600)
    if not summary:
        return None
    key = re.sub(r'[^a-zA-Z0-9._:-]+', '-', str(raw.get('key') or 'error')).strip('-')[:60] or 'error'
    excerpt = _clean_text(raw.get('excerpt'), 'error.excerpt', 4000)
    return {'key': key, 'summary': summary, 'excerpt': excerpt}


def _normalize_artifacts(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise Invalid('artifacts must be an array')
    out = []
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        label = _clean_text(item.get('label') or item.get('name'), 'artifact.label', 80)
        path = _clean_text(item.get('path') or item.get('url'), 'artifact.path', 500)
        if label and path:
            entry = {'label': label, 'path': path}
            if item.get('kind'):
                entry['kind'] = _clean_text(item.get('kind'), 'artifact.kind', 40)
            out.append(entry)
    return out


def _normalize_source_hint(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Invalid('source_hint must be an object')
    out = {}
    for k in ('cwd', 'entrypoint', 'repo', 'command', 'notes'):
        if raw.get(k) is not None:
            v = raw[k]
            if isinstance(v, list):
                v = ' '.join(str(x) for x in v[:20])
            text = _clean_text(str(v), f'source_hint.{k}', 400)
            if text:
                out[k] = text
    return out or None


def _normalize_step_status(raw):
    if raw is None or raw == '':
        return None
    if not isinstance(raw, str):
        raise Invalid('step status must be text')
    norm = raw.strip().lower()
    if norm not in _VALID_STEP_STATUS_SET:
        raise Invalid(f'Unsupported step status: {raw} (expected one of: {", ".join(VALID_STEP_STATUSES)})')
    return norm


def _normalize_steps_input(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise Invalid(f'steps must be an array of up to {MAX_STEPS} step strings or objects')
    if len(raw) > MAX_STEPS:
        raise Invalid(f'steps must contain at most {MAX_STEPS} items')
    out = []
    seen = set()
    for item in raw:
        if isinstance(item, str):
            sid = _clean_text(item, 'steps[].id', 80)
            if not sid:
                raise Invalid('Each step string must be non-empty text')
            if sid in seen:
                raise Invalid(f'Duplicate step id: {sid!r}')
            seen.add(sid)
            out.append({
                'id': sid,
                'label': sid,
                'label_provided': False,
                'status': None,
                'status_provided': False,
                'summary': '',
                'summary_provided': False,
            })
        elif isinstance(item, dict):
            sid = _clean_text(item.get('id'), 'steps[].id', 80)
            if not sid:
                raise Invalid('Each step object requires a non-empty id')
            if sid in seen:
                raise Invalid(f'Duplicate step id: {sid!r}')
            seen.add(sid)
            label_provided = 'label' in item and item['label'] is not None
            label = _clean_text(item.get('label'), 'steps[].label', 120) if label_provided else ''
            status_provided = 'status' in item
            status = _normalize_step_status(item.get('status')) if status_provided else None
            summary_provided = 'summary' in item
            summary = _clean_text(item.get('summary'), 'steps[].summary', 400) if (summary_provided and item['summary'] is not None) else ''
            out.append({
                'id': sid,
                'label': label or sid,
                'label_provided': bool(label_provided and label),
                'status': status,
                'status_provided': status_provided,
                'summary': summary,
                'summary_provided': summary_provided,
            })
        else:
            raise Invalid('Each step item must be a non-empty string or object {id, label?, status?, summary?}')
    return out


def _stored_step_record(raw):
    if not isinstance(raw, dict):
        return None
    sid = str(raw.get('id') or '').strip()[:80]
    if not sid:
        return None
    label = str(raw.get('label') or '').strip()[:120] or sid
    if 'explicit_status' in raw:
        exp = raw.get('explicit_status')
        exp = exp if exp in _VALID_STEP_STATUS_SET else None
    else:
        st = raw.get('status')
        exp = st if st in _VALID_STEP_STATUS_SET else None
    summary = str(raw.get('summary') or '').strip()[:400]
    return {'id': sid, 'label': label, 'explicit_status': exp, 'summary': summary}


def _merge_step_skeleton(existing_steps, incoming_steps):
    prev_list = [r for r in (_stored_step_record(s) for s in (existing_steps or [])) if r]
    if incoming_steps is None:
        return prev_list
    if len(incoming_steps) == 0:
        return []
    prev_by_id = {r['id']: r for r in prev_list}
    inc_by_id = {it['id']: it for it in incoming_steps}

    def _apply(prev, item):
        sid = item['id']
        label = item['label'] if item['label_provided'] else (prev['label'] if prev else sid)
        explicit = item['status'] if item['status_provided'] else (prev['explicit_status'] if prev else None)
        summary = item['summary'] if item['summary_provided'] else (prev['summary'] if prev else '')
        return {'id': sid, 'label': label, 'explicit_status': explicit, 'summary': summary}

    is_partial_update = (
        bool(prev_list)
        and len(incoming_steps) < len(prev_list)
        and all(it['id'] in prev_by_id for it in incoming_steps)
        and any(it['status_provided'] or it['summary_provided'] or it['label_provided'] for it in incoming_steps)
    )
    if is_partial_update:
        return [_apply(prev, inc_by_id[prev['id']]) if prev['id'] in inc_by_id else prev for prev in prev_list]
    return [_apply(prev_by_id.get(item['id']), item) for item in incoming_steps]


def _match_step_index(steps, stage):
    target = str(stage or '').strip()
    if not target or not steps:
        return None
    for i, s in enumerate(steps):
        if s['id'] == target:
            return i
    lower = target.lower()
    for i, s in enumerate(steps):
        if s['id'].lower() == lower:
            return i
    for i, s in enumerate(steps):
        if s['label'] == target:
            return i
    for i, s in enumerate(steps):
        if s['label'].lower() == lower:
            return i
    return None


def resolve_steps(ext):
    """Return normalized ordered steps with explicit status precedence and stage-based auto-derivation."""
    if not isinstance(ext, dict):
        return []
    raw_steps = ext.get('steps')
    if not isinstance(raw_steps, list) or not raw_steps:
        return []
    records = [r for r in (_stored_step_record(s) for s in raw_steps[:MAX_STEPS]) if r]
    if not records:
        return []
    stage = str(ext.get('stage') or '').strip()
    run_status = str(ext.get('status') or 'running').strip().lower()
    match_idx = _match_step_index(records, stage)
    mapped_status = _STEP_FROM_RUN_STATUS.get(run_status, 'running')

    resolved = []
    for idx, rec in enumerate(records):
        if rec['explicit_status'] is not None:
            status = rec['explicit_status']
        elif match_idx is not None:
            if idx < match_idx:
                status = 'completed'
            elif idx == match_idx:
                status = mapped_status
            else:
                status = 'pending'
        elif run_status == 'completed' and not stage:
            status = 'completed'
        else:
            status = 'pending'
        resolved.append({
            'id': rec['id'],
            'label': rec['label'],
            'status': status,
            'summary': rec['summary'],
        })
    return resolved


def summarize_steps(steps):
    """Build a compact progress summary for Overview cards, Timeline detail, and Migration Handoff."""
    if not isinstance(steps, list) or not steps:
        return None
    counts = {s: 0 for s in VALID_STEP_STATUSES}
    first_running = None
    first_failed = None
    for step in steps:
        if not isinstance(step, dict):
            continue
        st = step.get('status') if step.get('status') in _VALID_STEP_STATUS_SET else 'pending'
        counts[st] += 1
        if st == 'running' and first_running is None:
            first_running = step
        elif st == 'failed' and first_failed is None:
            first_failed = step
    total = sum(counts.values())
    if total == 0:
        return None
    active = first_running or first_failed
    return {
        'completed_count': counts['completed'],
        'total_count': total,
        'running_count': counts['running'],
        'failed_count': counts['failed'],
        'skipped_count': counts['skipped'],
        'pending_count': counts['pending'],
        'active_step': active['id'] if active else None,
        'active_step_label': (active.get('label') or active['id']) if active else '',
        'active_step_status': active['status'] if active else None,
    }


def _sync_persisted_steps(ext, incoming_steps=None):
    if incoming_steps is not None:
        merged = _merge_step_skeleton(ext.get('steps'), incoming_steps)
        if merged:
            ext['steps'] = merged
        else:
            ext.pop('steps', None)
    resolved = resolve_steps(ext)
    if resolved and isinstance(ext.get('steps'), list):
        records = [r for r in (_stored_step_record(s) for s in ext['steps'][:MAX_STEPS]) if r]
        ext['steps'] = [
            {
                'id': rec['id'],
                'label': rec['label'],
                'status': eff['status'],
                'explicit_status': rec['explicit_status'],
                'summary': rec['summary'],
            }
            for rec, eff in zip(records, resolved)
        ]
    return resolved, summarize_steps(resolved)


def _cap_points(points, labels):
    if len(points) <= MAX_SERIES_POINTS:
        return points, labels
    # Preserve first, min, max, and recent tail
    vals = [p[1] for p in points]
    keep = {0, vals.index(min(vals)), vals.index(max(vals))}
    tail_start = max(0, len(points) - (MAX_SERIES_POINTS - len(keep)))
    keep.update(range(tail_start, len(points)))
    idxs = sorted(keep)
    return [points[i] for i in idxs], [labels[i] if i < len(labels) else '' for i in idxs]


def _upsert_external_metrics_view(db, timeline_id, new_metrics, *, step=None, point_label='', seq=1, now=None, summary=''):
    if not new_metrics:
        return [], None
    now = time.time() if now is None else float(now)
    run_key = f'external:{timeline_id}'
    row = db.execute(
        'SELECT document FROM observation_views WHERE run_id=? AND name=?',
        (run_key, 'external_metrics'),
    ).fetchone()
    existing_series = {}
    if row:
        try:
            doc = json.loads(row[0])
            for line in ((doc.get('view') or {}).get('series') or []):
                lbl = line.get('label')
                if isinstance(lbl, str) and lbl:
                    pts = list(line.get('points') or [])
                    plbls = list(line.get('point_labels') or [''] * len(pts))
                    while len(plbls) < len(pts):
                        plbls.append('')
                    existing_series[lbl] = (pts, plbls)
        except Exception:
            existing_series = {}

    for metric_name, val in new_metrics.items():
        if metric_name not in existing_series and len(existing_series) >= MAX_METRICS:
            continue
        pts, plbls = existing_series.setdefault(metric_name, ([], []))
        valid_step = isinstance(step, (int, float)) and not isinstance(step, bool) and math.isfinite(float(step))
        x_val = float(step) if valid_step else (float(pts[-1][0] + 1) if pts else 1.0)
        replaced = False
        if point_label:
            for idx in range(len(plbls) - 1, -1, -1):
                if plbls[idx] == point_label:
                    pts[idx] = [x_val, val]
                    replaced = True
                    break
        if not replaced:
            pts.append([x_val, val])
            plbls.append(point_label or f'#{len(pts)}')
        pts, plbls = _cap_points(pts, plbls)
        existing_series[metric_name] = (pts, plbls)

    series_out = [
        {'label': name, 'points': pts, 'point_labels': plbls}
        for name, (pts, plbls) in existing_series.items()
        if pts
    ]
    view_doc = {
        'at': now,
        'view': {
            'summary': summary or ', '.join(f'{k}={v:g}' for k, v in list(new_metrics.items())[:4]),
            'series': series_out,
        },
    }
    db.execute(
        'INSERT OR REPLACE INTO observation_views(run_id, timeline_id, name, job_id, document) VALUES (?,?,?,?,?)',
        (run_key, timeline_id, 'external_metrics', int(seq), json.dumps(view_doc, ensure_ascii=False, allow_nan=False)),
    )
    sparkline = None
    if series_out:
        s0 = series_out[0]
        vals = [p[1] for p in s0['points'] if isinstance(p, list) and len(p) >= 2]
        if vals:
            sparkline = {'label': s0['label'], 'values': vals[-20:], 'latest': vals[-1]}
    return list(existing_series.keys()), sparkline


def _upsert_external_round_state(db, timeline_id, round_doc, *, now):
    rid = _clean_text(round_doc.get('id'), 'round.id', 80)
    if not rid:
        raise Invalid('round.id must be a non-empty string')
    row = db.execute(
        "SELECT max(revision) FROM work_state WHERE timeline_id=? AND type='external_round' AND id=?",
        (timeline_id, rid),
    ).fetchone()
    rev = int(row[0] or 0) + 1
    payload = {
        'type': 'external_round',
        'id': rid,
        'revision': rev,
        'at': now,
        'run_id': None,
        'value': {
            'id': rid,
            'label': _clean_text(round_doc.get('label'), 'round.label', 120) or rid,
            'parent_id': _clean_text(round_doc.get('parent_id'), 'round.parent_id', 80) or None,
            'step': round_doc.get('step') if isinstance(round_doc.get('step'), (int, float)) and not isinstance(round_doc.get('step'), bool) else None,
            'status': _normalize_status(round_doc.get('status'), default='completed'),
            'stage': _clean_text(round_doc.get('stage'), 'round.stage', 80) or None,
            'metrics': _normalize_metrics(round_doc.get('metrics')),
            'config': _flatten_config(round_doc.get('config')),
            'summary': _clean_text(round_doc.get('summary'), 'round.summary', 1000),
            'artifacts': _normalize_artifacts(round_doc.get('artifacts')),
        },
    }
    db.execute(
        'INSERT INTO work_state(timeline_id, type, id, revision, document) VALUES (?,?,?,?,?)',
        (timeline_id, 'external_round', rid, rev, json.dumps(payload, ensure_ascii=False)),
    )
    return payload['value']


def list_external_rounds(db, timeline_id, *, limit=50):
    rows = db.execute(
        """SELECT s.document FROM work_state s
           WHERE s.timeline_id=? AND s.type='external_round'
             AND NOT EXISTS (SELECT 1 FROM work_state n WHERE n.timeline_id=s.timeline_id
                             AND n.type=s.type AND n.id=s.id AND n.revision>s.revision)
           ORDER BY json_extract(s.document,'$.at') ASC, s.rowid ASC LIMIT ?""",
        (timeline_id, limit),
    ).fetchall()
    out = []
    for r in rows:
        doc = json.loads(r[0])
        val = doc.get('value') if isinstance(doc.get('value'), dict) else {}
        val.setdefault('at', doc.get('at'))
        out.append(val)
    return out


def report(store, body, *, engine=None, base_url='', runner=None, now=None):
    """Ingest a structured progress/metric/error push from an external Agent or script callback."""
    if not isinstance(body, dict):
        raise Invalid('report_external body must be a JSON object')
    now = time.time() if now is None else float(now)

    expected_ws = body.get('expected_workspace')
    if expected_ws is not None:
        actual_ws = getattr(engine, 'workspace_id', None) or store.workspace_id()
        if str(expected_ws).strip() != actual_ws:
            raise Conflict(f'Workspace mismatch: expected {expected_ws}, got {actual_ws}')

    ext_key = _clean_text(body.get('external_key'), 'external_key', 128)
    tl_id_arg = _clean_text(body.get('timeline_id'), 'timeline_id', 128)
    if not ext_key and not tl_id_arg:
        raise Invalid('Provide external_key or timeline_id')
    if ext_key and not EXTERNAL_KEY_RE.fullmatch(ext_key):
        raise Invalid('external_key must start with alphanumeric and contain only A-Za-z0-9._:/@- (max 128 chars)')

    report_id = _clean_text(body.get('report_id'), 'report_id', 128)
    heartbeat_only = bool(body.get('heartbeat', False))
    status_in = _normalize_status(body.get('status'), default='running') if body.get('status') is not None else None
    stage = _clean_text(body.get('stage'), 'stage', 80)
    summary = _clean_text(body.get('summary'), 'summary', 2000)
    error_obj = _normalize_error(body.get('error'))
    if error_obj and status_in is None:
        status_in = 'failed'

    round_raw = body.get('round')
    if round_raw is not None and not isinstance(round_raw, dict):
        raise Invalid('round must be an object {id, label?, step?, status?, metrics?, config?, summary?}')

    metrics_in = _normalize_metrics(body.get('metrics'))
    if isinstance(round_raw, dict) and round_raw.get('metrics'):
        metrics_in = {**metrics_in, **_normalize_metrics(round_raw.get('metrics'))}
    primary_metric_in = _normalize_primary_metric(body.get('primary_metric'), metrics_in if metrics_in else None) if ('primary_metric' in body or metrics_in) else None

    config_in = _flatten_config(body.get('config'))
    if isinstance(round_raw, dict) and round_raw.get('config'):
        config_in = {**config_in, **_flatten_config(round_raw.get('config'))}

    artifacts_in = _normalize_artifacts(body.get('artifacts'))
    source_hint_in = _normalize_source_hint(body.get('source_hint'))
    steps_in = _normalize_steps_input(body.get('steps')) if 'steps' in body else None

    events_in = []
    if body.get('events') is not None:
        if not isinstance(body['events'], list):
            raise Invalid('events must be an array')
        for ev in body['events'][:10]:
            if isinstance(ev, dict) and ev.get('message'):
                events_in.append({
                    'kind': str(ev.get('kind') or 'highlight').strip().lower(),
                    'dedupe_key': _clean_text(ev.get('dedupe_key') or ev.get('key'), 'event.dedupe_key', 80),
                    'message': _clean_text(ev.get('message'), 'event.message', 600),
                })

    ttl_provided = 'heartbeat_ttl_seconds' in body
    ttl_val = None
    if ttl_provided and body['heartbeat_ttl_seconds'] is not None:
        raw_ttl = body['heartbeat_ttl_seconds']
        if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, (int, float)) or not (MIN_HEARTBEAT_TTL <= float(raw_ttl) <= MAX_HEARTBEAT_TTL):
            raise Invalid(f'heartbeat_ttl_seconds must be between {int(MIN_HEARTBEAT_TTL)} and {int(MAX_HEARTBEAT_TTL)} or null')
        ttl_val = float(raw_ttl)

    rate_key = ext_key or tl_id_arg
    _check_rate_limit(rate_key, status_in or 'running', now)
    req_digest = digest({k: v for k, v in body.items() if k != 'report_id'}) if report_id else None

    queued_notices = []
    with work.transaction(store) as db:
        tl = None
        if tl_id_arg:
            tl = timelines.get(db, tl_id_arg)
            if ext_key and tl.get('external_key') and tl['external_key'] != ext_key:
                raise Conflict(f'timeline_id {tl_id_arg} is already bound to external_key {tl["external_key"]!r}')
        if tl is None and ext_key:
            row = db.execute(
                "SELECT document FROM work_timelines WHERE json_extract(document,'$.external_key')=?",
                (ext_key,),
            ).fetchone()
            if row:
                tl = json.loads(row[0])

        is_new = tl is None
        if is_new:
            title = _clean_text(body.get('title'), 'title', 200) or ext_key
            objective = _clean_text(body.get('objective'), 'objective', 1000) or summary or f'外部工作流上报：{title}'
            constraints = _clean_text(body.get('constraints'), 'constraints', 1000)
            owner = _clean_text(body.get('owner') or body.get('created_by'), 'owner', 80)
            tags = timelines.normalize_tags(body.get('tags'))
            sub_raw = body.get('subscription') if isinstance(body.get('subscription'), dict) else None
            tl = timelines.create(
                db, objective=objective, constraints=constraints, title=title, tags=tags,
                owner=owner, subscription=sub_raw, external_ref=body.get('external_ref'),
                external_key=ext_key or None,
            )
        else:
            if tl.get('active_run_id'):
                raise Conflict(f"Timeline {tl['id']} already migrated to native Run {tl['active_run_id']}")
            if ext_key and not tl.get('external_key'):
                tl['external_key'] = ext_key
            if body.get('title'):
                tl['title'] = _clean_text(body['title'], 'title', 200) or tl['title']
            if body.get('owner') or body.get('created_by'):
                tl['owner'] = _clean_text(body.get('owner') or body.get('created_by'), 'owner', 80)
            if body.get('tags') is not None:
                merged_tags = list(dict.fromkeys([*(tl.get('tags') or []), *timelines.normalize_tags(body['tags'])]))[:20]
                tl['tags'] = merged_tags
            if 'external_ref' in body:
                ext_ref = timelines.normalize_external_ref(body['external_ref'])
                if ext_ref is None:
                    tl.pop('external_ref', None)
                else:
                    tl['external_ref'] = ext_ref
            if isinstance(body.get('subscription'), dict):
                sub_norm = notifications.normalize_topic_subscription(store, body['subscription'], owner=tl.get('owner', ''), _db=db)
                tl['subscription'] = {'route': sub_norm['route'], 'preset': sub_norm['preset'], 'highlight': sub_norm['highlight']}

        ext = dict(tl.get('external') or {})
        receipts = dict(ext.get('report_receipts') or {})
        if report_id and report_id in receipts:
            if receipts[report_id] != req_digest:
                raise Conflict(f'report_id {report_id!r} already used with different payload')
            tl_id = tl['id']
            base_web = work.preferred_http_base(getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''), base_url)
            dup_steps = resolve_steps(ext)
            return {
                'ok': True, 'duplicate': True, 'timeline_id': tl_id,
                'external_key': tl.get('external_key') or '',
                'status': ext.get('status', 'running'),
                'round_count': int(ext.get('round_count') or 0),
                'known_metrics': list(ext.get('observed_metrics') or []),
                'steps': dup_steps,
                'step_progress': summarize_steps(dup_steps),
                'web_url': f'{base_web}/#work/timelines/{tl_id}' if base_web else f'#work/timelines/{tl_id}',
                'compare_url': f'{base_web}/#work/compare?timelines={tl_id}' if base_web else f'#work/compare?timelines={tl_id}',
                'notices_queued': 0,
            }

        prev_status = str(ext.get('status') or '')
        curr_status = status_in or (prev_status if (heartbeat_only and prev_status and prev_status != 'stalled') else 'running')
        if heartbeat_only and prev_status == 'stalled':
            curr_status = 'running'

        seq = int(ext.get('seq') or 0) + 1
        ext['seq'] = seq
        ext['status'] = curr_status
        ext['last_report_at'] = now
        if stage:
            ext['stage'] = stage
            stages = list(ext.get('observed_stages') or [])
            if stage not in stages:
                stages.append(stage)
            ext['observed_stages'] = stages[-30:]

        if ttl_provided:
            ext['heartbeat_ttl_seconds'] = ttl_val
        elif 'heartbeat_ttl_seconds' not in ext:
            ext['heartbeat_ttl_seconds'] = DEFAULT_HEARTBEAT_TTL

        eff_ttl = ext.get('heartbeat_ttl_seconds')
        if curr_status == 'running' and isinstance(eff_ttl, (int, float)) and eff_ttl > 0:
            ext['stall_deadline_at'] = now + float(eff_ttl)
        else:
            ext['stall_deadline_at'] = None

        if config_in:
            merged_cfg = dict(ext.get('config') or {})
            merged_cfg.update(config_in)
            ext['config'] = dict(list(merged_cfg.items())[:MAX_CONFIG_KEYS])
            cfg_keys = list(ext.get('observed_config_keys') or [])
            for ck in config_in:
                if ck not in cfg_keys:
                    cfg_keys.append(ck)
            ext['observed_config_keys'] = cfg_keys[:MAX_CONFIG_KEYS]

        if source_hint_in:
            ext['source_hint'] = {**(ext.get('source_hint') or {}), **source_hint_in}

        if artifacts_in:
            arts = list(ext.get('artifacts') or [])
            by_lbl = {a['label']: i for i, a in enumerate(arts) if isinstance(a, dict) and a.get('label')}
            for a in artifacts_in:
                if a['label'] in by_lbl:
                    arts[by_lbl[a['label']]] = a
                else:
                    by_lbl[a['label']] = len(arts)
                    arts.append(a)
            ext['artifacts'] = arts[-MAX_ARTIFACTS:]

        if not heartbeat_only:
            saved_round = None
            if round_raw is not None:
                saved_round = _upsert_external_round_state(db, tl['id'], round_raw, now=now)
                ext['round_count'] = db.execute(
                    "SELECT count(DISTINCT id) FROM work_state WHERE timeline_id=? AND type='external_round'",
                    (tl['id'],),
                ).fetchone()[0]
                if saved_round.get('stage'):
                    if not stage:
                        ext['stage'] = saved_round['stage']
                    if saved_round['stage'] not in (ext.get('observed_stages') or []):
                        ext.setdefault('observed_stages', []).append(saved_round['stage'])
                        ext['observed_stages'] = ext['observed_stages'][-30:]

            if metrics_in:
                pt_label = (saved_round or {}).get('label') or (saved_round or {}).get('id') or stage or ''
                step_num = (saved_round or {}).get('step') if saved_round else body.get('step')
                known_m, spark = _upsert_external_metrics_view(
                    db, tl['id'], metrics_in, step=step_num, point_label=pt_label, seq=seq, now=now, summary=summary,
                )
                ext['observed_metrics'] = known_m[:MAX_METRICS]
                if spark:
                    ext['sparkline'] = spark
            if primary_metric_in:
                ext['primary_metric'] = primary_metric_in

            if summary:
                ext['headline'] = summary[:300]
            elif error_obj:
                ext['headline'] = error_obj['summary'][:300]
            elif primary_metric_in:
                ext['headline'] = f"{primary_metric_in['name']}={primary_metric_in['value']:g}"

            if error_obj:
                ext['failure_count'] = int(ext.get('failure_count') or 0) + 1
                modes = list(ext.get('observed_failure_modes') or [])
                if error_obj['summary'] not in modes:
                    modes.append(error_obj['summary'])
                ext['observed_failure_modes'] = modes[-10:]
                ext['last_error'] = error_obj

            # Append concise Timeline progress entry on meaningful events
            entry_text = ''
            entry_kind = 'progress'
            if is_new:
                entry_text = summary or f"已接入外部上报（{tl.get('external_key') or tl['id']}）"
            elif error_obj:
                entry_text = f"外部异常：{error_obj['summary']}"
                entry_kind = 'note'
            elif saved_round:
                m_str = ' · '.join(f'{k}={v:g}' for k, v in list((saved_round.get('metrics') or {}).items())[:4])
                entry_text = f"{saved_round['label']} ({saved_round['status']})" + (f' · {m_str}' if m_str else '') + (f" — {saved_round['summary']}" if saved_round.get('summary') else '')
            elif summary or (prev_status and prev_status != curr_status):
                entry_text = summary or f"状态变更：{STATUS_LABELS.get(prev_status, prev_status)} → {STATUS_LABELS.get(curr_status, curr_status)}"
            if entry_text:
                timelines.append(db, tl['id'], f'ext:{seq}', entry_text[:1000], entry_kind, actor=tl.get('owner') or 'external_agent')

        resolved_steps, step_progress = _sync_persisted_steps(ext, steps_in)

        # Evaluate event-level alerts with debounce=0 for explicit push faults
        incidents_in = []
        if error_obj:
            incidents_in.append({'key': error_obj['key'], 'kind': 'fault', 'summary': error_obj['summary'], 'excerpt': error_obj['excerpt']})
        elif curr_status == 'waiting_user':
            incidents_in.append({'key': 'waiting-user', 'kind': 'waiting_user', 'summary': summary or '等待人工确认', 'excerpt': ''})

        watch_view = {
            'id': tl['id'],
            'timeline_id': tl['id'],
            'title': tl.get('title') or tl['id'],
            'owner': tl.get('owner') or '',
            'subscription': tl.get('subscription') or {},
            'debounce_seconds': 0.0,  # Explicit push faults fire immediately!
            'dormant': bool(ext.get('dormant')),
            'status': 'paused' if ext.get('alerts_paused') else curr_status,
            'active_incidents': ext.get('active_incidents') or {},
            'sent_events': ext.get('sent_events') or {},
            'recent_notice_times': ext.get('recent_notice_times') or [],
            'last_overall_status': prev_status,
        }
        snap_view = {
            'overall_status': curr_status,
            'headline': ext.get('headline', ''),
            'incidents': incidents_in,
            'events': events_in,
            'last_activity_at': now,
        }
        deep_link = work.topic_deep_link(store, tl['id'], focus='diagnosis' if incidents_in else '', engine=engine, request_base=base_url, shareable_only=True)
        updated_alert_fields, notices_to_send = step_incidents_and_notices(watch_view, snap_view, now=now, deep_link=deep_link)
        ext.update({
            'active_incidents': updated_alert_fields['active_incidents'],
            'sent_events': updated_alert_fields['sent_events'],
            'recent_notice_times': updated_alert_fields['recent_notice_times'],
            'last_overall_status': updated_alert_fields['last_overall_status'],
        })

        if report_id:
            receipts[report_id] = req_digest
            if len(receipts) > MAX_RECEIPTS:
                for old_k in list(receipts.keys())[:-MAX_RECEIPTS]:
                    receipts.pop(old_k, None)
            ext['report_receipts'] = receipts

        tl['external'] = ext
        timelines.save(db, tl)

        if notices_to_send:
            meta = {
                'timeline_id': tl['id'],
                'title': tl.get('title') or tl['id'],
                'owner': tl.get('owner') or '',
                'subscription': tl.get('subscription') or {},
            }
            for spec in notices_to_send:
                queued_notices.append(enqueue_topic_notice(db, tl['id'], meta, spec, now=now))

    # Deliver outside DB transaction (async via engine.submit when running server; sync if runner provided)
    if queued_notices:
        if engine is not None and hasattr(engine, 'submit') and runner is None:
            engine.spawn(drain_topic_notices, store, engine=engine, base_url=base_url)
        else:
            drain_topic_notices(store, engine=engine, base_url=base_url, runner=runner, now=now)

    base_web = work.preferred_http_base(getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''), base_url)
    tl_id = tl['id']
    return {
        'ok': True,
        'duplicate': False,
        'timeline_id': tl_id,
        'external_key': tl.get('external_key') or '',
        'status': curr_status,
        'round_count': int(ext.get('round_count') or 0),
        'known_metrics': list(ext.get('observed_metrics') or []),
        'steps': resolved_steps,
        'step_progress': step_progress,
        'web_url': f'{base_web}/#work/timelines/{tl_id}' if base_web else f'#work/timelines/{tl_id}',
        'compare_url': f'{base_web}/#work/compare?timelines={tl_id}' if base_web else f'#work/compare?timelines={tl_id}',
        'notices_queued': len(queued_notices),
    }


def tick_watchdog(store, *, engine=None, base_url='', runner=None, now=None, force=False):
    """Lightweight throttled dead-man's switch for silent external crashes + durable notice outbox drain."""
    global _LAST_WATCHDOG_AT
    now = time.time() if now is None else float(now)
    if not force and (now - _LAST_WATCHDOG_AT) < WATCHDOG_INTERVAL_SECONDS:
        return {'checked': 0, 'stalled': 0, 'drained': 0}
    _LAST_WATCHDOG_AT = now

    stalled_count = 0
    queued = 0
    stall_where = """
        WHERE json_extract(document,'$.active_run_id') IS NULL
          AND json_extract(document,'$.external.status')='running'
          AND coalesce(json_extract(document,'$.external.dormant'),0)=0
          AND json_type(document,'$.external.stall_deadline_at') IN ('integer','real')
          AND json_extract(document,'$.external.stall_deadline_at') <= ?"""
    with store.connection() as db:
        has_stalled = db.execute('SELECT 1 FROM work_timelines' + stall_where + ' LIMIT 1', (now,)).fetchone()
    rows = []
    if has_stalled:
        with work.transaction(store) as db:
            rows = db.execute('SELECT id, document FROM work_timelines' + stall_where, (now,)).fetchall()
            for _tid, raw in rows:
                tl = json.loads(raw)
                ext = dict(tl.get('external') or {})
                ttl = float(ext.get('heartbeat_ttl_seconds') or DEFAULT_HEARTBEAT_TTL)
                silent_min = max(1, int(round((now - float(ext.get('last_report_at') or now)) / 60.0)))
                summary = f'已超过 {silent_min} 分钟未收到外部上报（心跳阈值 {int(round(ttl / 60.0))}m），进程可能已异常中断或卡死。'
                ext['status'] = 'stalled'
                ext['headline'] = summary
                ext['stall_deadline_at'] = None
                _sync_persisted_steps(ext)
                modes = list(ext.get('observed_failure_modes') or [])
                if 'heartbeat_timeout' not in modes:
                    modes.append(f'心跳超时停滞 (>{int(round(ttl / 60.0))}m)')
                ext['observed_failure_modes'] = modes[-10:]

                watch_view = {
                    'id': tl['id'], 'timeline_id': tl['id'],
                    'title': tl.get('title') or tl['id'], 'owner': tl.get('owner') or '',
                    'subscription': tl.get('subscription') or {},
                    'debounce_seconds': 0.0,
                    'dormant': False, 'status': 'paused' if ext.get('alerts_paused') else 'stalled',
                    'active_incidents': ext.get('active_incidents') or {},
                    'sent_events': ext.get('sent_events') or {},
                    'recent_notice_times': ext.get('recent_notice_times') or [],
                    'last_overall_status': 'running',
                }
                snap_view = {
                    'overall_status': 'stalled', 'headline': summary, 'last_activity_at': now,
                    'incidents': [{'key': 'heartbeat-timeout', 'kind': 'stall', 'summary': summary, 'excerpt': ''}],
                }
                deep_link = work.topic_deep_link(store, tl['id'], focus='diagnosis', engine=engine, request_base=base_url, shareable_only=True)
                updated, notices = step_incidents_and_notices(watch_view, snap_view, now=now, deep_link=deep_link)
                ext.update({
                    'active_incidents': updated['active_incidents'],
                    'sent_events': updated['sent_events'],
                    'recent_notice_times': updated['recent_notice_times'],
                    'last_overall_status': updated['last_overall_status'],
                })
                tl['external'] = ext
                timelines.save(db, tl)
                timelines.append(db, tl['id'], f'ext:stall:{int(now * 1000)}', summary, 'note', actor='platform')
                stalled_count += 1
                if notices:
                    meta = {'timeline_id': tl['id'], 'title': tl.get('title') or tl['id'], 'owner': tl.get('owner') or '', 'subscription': tl.get('subscription') or {}}
                    for spec in notices:
                        enqueue_topic_notice(db, tl['id'], meta, spec, now=now)
                        queued += 1

    drained = drain_topic_notices(store, engine=engine, base_url=base_url, runner=runner, now=now)
    return {'checked': len(rows), 'stalled': stalled_count, 'queued': queued, 'drained': len(drained)}


def external_control(store, timeline_id, body, *, now=None):
    """Operator control on an external-reported Timeline: close zombie runs, snooze/dormant/wake alerts, or update TTL."""
    body = body if isinstance(body, dict) else {}
    op = str(body.get('operation') or body.get('op') or '').strip().lower()
    if op not in ('close', 'snooze', 'dormant', 'wake', 'pause', 'set_heartbeat_ttl'):
        raise Invalid('operation must be one of: close, snooze, dormant, wake, pause, set_heartbeat_ttl')
    now = time.time() if now is None else float(now)

    with work.transaction(store) as db:
        tl = timelines.get(db, timeline_id)
        ext = dict(tl.get('external') or {})
        if not ext:
            raise Invalid('This Timeline has no external push state')

        if op == 'close':
            ext['status'] = 'completed'
            ext['stall_deadline_at'] = None
            ext['active_incidents'] = {}
            reason = _clean_text(body.get('reason'), 'reason', 200) or '已手动标记结束'
            ext['headline'] = reason
            _sync_persisted_steps(ext)
            timelines.append(db, tl['id'], f'ext:close:{int(now * 1000)}', reason, 'progress', actor='user')
        elif op == 'snooze':
            hours = float(body.get('hours') or body.get('snooze_hours') or 6.0)
            until = now + max(0.05, min(720.0, hours)) * 3600.0
            active = dict(ext.get('active_incidents') or {})
            for inc in active.values():
                if isinstance(inc, dict):
                    inc['snoozed_until'] = until
            ext['active_incidents'] = active
        elif op == 'dormant':
            ext['dormant'] = True
            ext['stall_deadline_at'] = None
        elif op == 'wake':
            ext['dormant'] = False
            ext['alerts_paused'] = False
            if ext.get('status') == 'running' and ext.get('heartbeat_ttl_seconds'):
                ext['stall_deadline_at'] = now + float(ext['heartbeat_ttl_seconds'])
        elif op == 'pause':
            ext['alerts_paused'] = True
        elif op == 'set_heartbeat_ttl':
            raw_ttl = body.get('heartbeat_ttl_seconds')
            if raw_ttl is None:
                ext['heartbeat_ttl_seconds'] = None
                ext['stall_deadline_at'] = None
            else:
                ttl = float(raw_ttl)
                if not (MIN_HEARTBEAT_TTL <= ttl <= MAX_HEARTBEAT_TTL):
                    raise Invalid(f'heartbeat_ttl_seconds must be between {int(MIN_HEARTBEAT_TTL)} and {int(MAX_HEARTBEAT_TTL)}')
                ext['heartbeat_ttl_seconds'] = ttl
                if ext.get('status') == 'running':
                    ext['stall_deadline_at'] = now + ttl

        tl['external'] = ext
        timelines.save(db, tl)

    return {'ok': True, 'timeline_id': timeline_id, 'operation': op, 'status': ext.get('status')}


def build_migration_handoff(store, timeline_id, *, engine=None, base_url=''):
    """Generate a rich, self-bootstrapping Migration Handoff context & prompt for the user's external Agent."""
    with store.connection() as db:
        db.execute('BEGIN')
        tl = timelines.get(db, timeline_id)
        rounds = list_external_rounds(db, timeline_id, limit=30)
        installed_loops = []
        for row in db.execute(
            """SELECT d.key, d.document FROM loop_definitions d
               LEFT JOIN loop_library l ON l.key=d.key
               WHERE l.archived_at IS NULL
               ORDER BY d.rowid DESC LIMIT 20"""
        ):
            doc = json.loads(row[1])
            installed_loops.append({'key': row[0], 'id': doc.get('id'), 'name': doc.get('name') or doc.get('id'), 'version': doc.get('version')})

    ext = tl.get('external') if isinstance(tl.get('external'), dict) else {}
    platform_url = work.preferred_http_base(getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''), base_url) or 'http://127.0.0.1:8877'
    ws_id = getattr(engine, 'workspace_id', None) or store.workspace_id()
    resolved_steps = resolve_steps(ext)
    step_progress = summarize_steps(resolved_steps)

    context = {
        'platform_url': platform_url,
        'workspace_id': ws_id,
        'timeline_id': tl['id'],
        'external_key': tl.get('external_key') or '',
        'title': tl.get('title') or tl['id'],
        'owner': tl.get('owner') or '',
        'tags': list(tl.get('tags') or []),
        'external_ref': tl.get('external_ref'),
        'status': ext.get('status') or 'running',
        'round_count': len(rounds) or int(ext.get('round_count') or 0),
        'steps': resolved_steps,
        'step_progress': step_progress,
        'observed_stages': list(ext.get('observed_stages') or []),
        'observed_metrics': list(ext.get('observed_metrics') or []),
        'primary_metric': ext.get('primary_metric'),
        'observed_config_keys': list(ext.get('observed_config_keys') or list((ext.get('config') or {}).keys())),
        'latest_config': dict(ext.get('config') or {}),
        'observed_failure_modes': list(ext.get('observed_failure_modes') or []),
        'observed_artifacts': list(ext.get('artifacts') or []),
        'source_hint': ext.get('source_hint'),
        'installed_loops': installed_loops[:10],
    }

    steps_line = ' -> '.join(
        f"{s['id']}({s['status']})" if s['label'] == s['id'] else f"{s['id']}/{s['label']}({s['status']})"
        for s in resolved_steps
    )
    stages_line = ', '.join(context['observed_stages']) or '（请结合本地源码划分 2-4 个独立阶段节点）'
    metrics_line = ', '.join(context['observed_metrics']) or (context['primary_metric']['name'] if context['primary_metric'] else '（保持当前核心评测指标名）')
    cfg_line = ', '.join(context['observed_config_keys']) or '（将路径、关键参数提取为 Loop inputs）'
    fail_line = '；'.join(context['observed_failure_modes'][:3]) or '无历史报错记录'
    hint = context['source_hint'] or {}
    hint_line = ' · '.join(f'{k}={v}' for k, v in hint.items() if v) or '当前本地工作区代码'
    declared_steps_bullet = f"- **Agent 声明步骤骨架**（优先作为模块化节点拆分参考）：`{steps_line}`\n" if steps_line else ''

    prompt = (
        f"请帮我把外部工作流「{context['title']}」正式迁移拆解为一个可编辑、可确定性推进的 Loop Anything 原生 Loop。\n\n"
        f"### 平台与轨迹上下文\n"
        f"- 平台地址：`{platform_url}`（若本机尚未加载 `loop-anything-platform` Skill，可先从 `{platform_url}/api/skills` 下载或按安装说明连接）\n"
        f"- **必须复用的 Timeline ID**：`{context['timeline_id']}`（迁移后保留全部已有历史曲线与结论，绝不新建割裂 Timeline）\n"
        f"- 外部标识：`{context['external_key'] or '无'}` · 已记录轮次：{context['round_count']} 轮 · 当前状态：{context['status']}\n"
        f"- 源码/入口线索：{hint_line}\n"
        f"{declared_steps_bullet}"
        f"- 已观测阶段：{stages_line}\n"
        f"- **需保持一致的指标名**（确保横向对比曲线连续拼接）：`{metrics_line}`\n"
        f"- 已观测配置参数（建议抽象为 `inputs` / `config.example.json`）：`{cfg_line}`\n"
        f"- 历史故障与痛点（建议转为确定性 `lifecycle` 重试或 `flow_agent` 排障路由）：{fail_line}\n\n"
        f"### 执行要求（严格按以下 5 步）\n"
        f"1. **读取完整轨迹与源码**：调用 `read_timeline(timeline_id=\"{context['timeline_id']}\")`、`read_timeline_data(collection=\"state\", timeline_id=\"{context['timeline_id']}\")` 以及 `list_loops`，并结合本地源码确认可复用 Loop 或真实边界。\n"
        f"2. **先给出 2-4 节点拆解方案并向我确认**：区分确定性脚本节点（带失败重试 `lifecycle`）与按需唤醒的决策节点（`flow_agent`），**禁止**把整个脚本原样套进单个黑盒 `run_external` 壳子。\n"
        f"3. **编写模块化 Loop**：调用 `edit_loop` 定义节点输入输出契约、独立节点 Skill、声明式 `routes` 与 `config.example.json`（不硬编码个人路径或模型）。\n"
        f"4. **校验与模拟测试**：运行 `check_loop(mode=\"validate\")` 和 `check_loop(mode=\"test\")`（覆盖正常推进 + 历史故障重试路径）。\n"
        f"5. **发布并在原 Timeline 接续启动**：`manage_loop(action=\"publish\")` 后调用 `start_run(key=..., timeline_id=\"{context['timeline_id']}\")`，并帮我移除原外部脚本里的 `report_external` 回调以免重复上报。\n"
    )
    return {'ok': True, 'context': context, 'prompt': prompt}


def quick_connect_snippets(store, *, engine=None, base_url=''):
    """Return copy-ready snippets for the 3-tab Web UI Quick-Connect modal."""
    platform_url = work.preferred_http_base(getattr(engine, 'platform_url', ''), getattr(engine, 'web_url', ''), base_url) or 'http://127.0.0.1:8877'
    endpoint = platform_url.rstrip('/') + '/api/external/report'

    agent_prompt = (
        f"你在运行当前外部实验/工作流时，请把关键进展同步到 Loop Anything 团队看板（地址：`{platform_url}`）：\n"
        f"1. 优先把上报逻辑写进你的跑实验/评测脚本回调里（避免靠对话记忆遗漏），每轮完成、出新指标或报错时调用平台工具 `report_external`（或 POST `{endpoint}`）。\n"
        f"2. 固定使用同一个 `external_key`（如 `repo:exp-name`）确保幂等复用同一条 Timeline，首次上报可附带 `steps` 声明有序步骤骨架（如 `[\"prepare\", \"run\", \"evaluate\"]`），并带上 `tags: [\"project:<你的专题>\"]`、`config`（超参/配置字典，用于横向对比自动 Diff）与 `metrics`（数值指标，保持键名稳定）。\n"
        f"3. 关键语义转折、人工结论或最终完成时，调用 `report_external` 写入 `summary` 或 `status: \"completed\" / \"failed\"`。"
    )

    python_snippet = (
        "import json, os, urllib.request\n\n"
        f"LOOP_REPORT_URL = os.environ.get('LOOP_ANYTHING_REPORT_URL', '{endpoint}')\n"
        "LOOP_REPORT_TOKEN = os.environ.get('LOOP_EXTERNAL_REPORT_TOKEN', '')\n\n"
        "def report_to_loop(external_key, *, status='running', stage=None, steps=None, round_id=None, step=None,\n"
        "                   metrics=None, config=None, summary='', error=None, tags=None, title=None):\n"
        "    if os.environ.get('RANK', '0') != '0':  # 分布式任务仅主进程上报，绝不阻塞主流程\n"
        "        return\n"
        "    payload = {'external_key': external_key, 'status': status, 'summary': summary}\n"
        "    if title: payload['title'] = title\n"
        "    if stage: payload['stage'] = stage\n"
        "    if steps is not None: payload['steps'] = steps\n"
        "    if tags: payload['tags'] = tags\n"
        "    if config: payload['config'] = config\n"
        "    if metrics: payload['metrics'] = metrics\n"
        "    if error: payload['error'] = str(error)\n"
        "    if round_id:\n"
        "        payload['round'] = {'id': str(round_id), 'step': step, 'metrics': metrics or {}, 'config': config or {}}\n"
        "    headers = {'Content-Type': 'application/json'}\n"
        "    if LOOP_REPORT_TOKEN: headers['Authorization'] = f'Bearer {LOOP_REPORT_TOKEN}'\n"
        "    try:\n"
        "        req = urllib.request.Request(LOOP_REPORT_URL, data=json.dumps(payload).encode(), headers=headers, method='POST')\n"
        "        with urllib.request.urlopen(req, timeout=3) as _: pass\n"
        "    except Exception:\n"
        "        pass  # 失败静默降级，绝不影响主任务\n"
    )

    cli_wrapper = (
        f"python3 <loop-anything-platform>/scripts/wrap_external.py \\\n"
        f"  --url {platform_url} \\\n"
        f"  --key \"my-team/job-v1\" \\\n"
        f"  --title \"我的外部脚本工作流\" \\\n"
        f"  --tag \"project:my-project\" \\\n"
        f"  --steps \"prepare,run,evaluate\" \\\n"
        f"  --metrics-file ./metrics.json \\\n"
        f"  -- python3 worker.py --step-limit 100\n"
        f"# 内网无 HTTP 的集群容器可把 --url 换成 --url nas:///挂载路径/team（经 ToolMailbox 异步投递）"
    )

    return {
        'platform_url': platform_url,
        'endpoint': endpoint,
        'agent_prompt': agent_prompt,
        'python_snippet': python_snippet,
        'cli_wrapper': cli_wrapper,
    }
