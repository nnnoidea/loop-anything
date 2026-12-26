"""Domain-agnostic cross-Timeline comparison, metric aggregation, and search."""
import json
import math

from loop_anything.runtime import business_state, timelines
from loop_anything.runtime.model import Invalid

_STRUCTURAL_KEYS = frozenset({
    'id', 'revision', 'version', 'priority', 'step', 'round', 'index',
    'count', 'at', 'timestamp', 'created_at', 'updated_at', 'sequence',
})
_METRIC_CONTAINERS = ('metrics', 'scores', 'eval', 'measurements')
_ARTIFACT_KEYS = ('result_ref', 'artifact', 'model_ref', 'checkpoint_ref', 'output_ref', 'report_ref', 'url')


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _flatten_numbers(mapping, prefix='', depth=0):
    out = {}
    if not isinstance(mapping, dict) or depth > 2:
        return out
    for key, value in mapping.items():
        if not isinstance(key, str) or not key:
            continue
        name = f'{prefix}.{key}' if prefix else key
        if _is_number(value):
            out[name] = value
        elif isinstance(value, dict) and depth < 2:
            out.update(_flatten_numbers(value, name, depth + 1))
    return out


def _first_string(mapping, keys):
    if not isinstance(mapping, dict):
        return ''
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _record_metrics(value, summary_fields=None):
    if not isinstance(value, dict):
        return {}
    found = {}
    for container in _METRIC_CONTAINERS:
        if isinstance(value.get(container), dict):
            found.update(_flatten_numbers(value[container]))
    if found:
        return found
    if summary_fields:
        for field in summary_fields:
            if field in _STRUCTURAL_KEYS:
                continue
            val = value.get(field)
            if _is_number(val):
                found[field] = val
    return found


def _summarize_series(source, points):
    if not points:
        return None
    last = points[-1]
    best_hi = max(points, key=lambda p: p['y'])
    best_lo = min(points, key=lambda p: p['y'])

    def pick_point(point):
        item = {'value': point['y'], 'x': point['x']}
        for key in ('label', 'ref', 'run_id', 'task_id'):
            if point.get(key):
                item[key] = point[key]
        return item

    compact_points = [
        [p['x'], p['y'], p['label']] if p.get('label') else [p['x'], p['y']]
        for p in points[-120:]
    ]
    return {
        'source': source,
        'count': len(points),
        'latest': last['y'],
        'latest_x': last['x'],
        'latest_label': last.get('label') or '',
        'max': pick_point(best_hi),
        'min': pick_point(best_lo),
        'points': compact_points,
    }


def extract_metrics(db, timeline_id, definition=None):
    """Extract numeric metric trajectories from observations and business records."""
    metrics = {}

    # 1. Explicit Run or Companion observation series (highest priority when present).
    obs_rows = db.execute("""
        SELECT v.run_id, v.name, json_extract(v.document,'$.view.series') AS series
        FROM observation_views v
        LEFT JOIN observations o ON o.run_id=v.run_id AND o.name=v.name
        WHERE v.timeline_id=?
          AND (o.run_id IS NOT NULL OR v.run_id LIKE 'companion-%')
          AND EXISTS (SELECT 1 FROM json_each(v.document,'$.view.series') l
                      WHERE json_array_length(l.value,'$.points')>0)
        ORDER BY json_extract(v.document,'$.at') ASC, v.name
    """, (timeline_id,)).fetchall()
    obs_series = {}
    label_views = {}
    for row in obs_rows:
        for line in json.loads(row['series'] or '[]'):
            label = line.get('label')
            raw_points = line.get('points') or []
            raw_labels = line.get('point_labels') if isinstance(line.get('point_labels'), list) else []
            pts = []
            for idx, pt in enumerate(raw_points):
                if isinstance(pt, list) and len(pt) >= 2 and _is_number(pt[0]) and _is_number(pt[1]):
                    pt_item = {'x': pt[0], 'y': pt[1], 'run_id': row['run_id']}
                    pt_lbl = raw_labels[idx] if idx < len(raw_labels) else None
                    if isinstance(pt_lbl, str) and pt_lbl.strip():
                        pt_item['label'] = pt_lbl.strip()
                    pts.append(pt_item)
            if isinstance(label, str) and label and pts:
                pair = (row['name'], label)
                label_views.setdefault(label, set()).add(row['name'])
                existing = obs_series.get(pair)
                if not existing:
                    obs_series[pair] = list(pts)
                else:
                    max_overlap = min(len(existing), len(pts))
                    overlap = 0
                    for k in range(max_overlap, 0, -1):
                        if [(p['x'], p['y']) for p in existing[-k:]] == [(p['x'], p['y']) for p in pts[:k]]:
                            overlap = k
                            break
                    if overlap:
                        # Full-Timeline superset or partially overlapping sliding window:
                        # preserve earlier Run's provenance on overlapped points and append only new tail points.
                        obs_series[pair] = existing + pts[overlap:]
                    else:
                        # Merge separate per-Run series chronologically; if x restarts, preserve stride & original step label.
                        last_x = existing[-1]['x']
                        if pts[0]['x'] <= last_x:
                            if pts[0]['x'] > 0:
                                shift = last_x
                            else:
                                stride = (pts[1]['x'] - pts[0]['x']) if len(pts) > 1 and pts[1]['x'] > pts[0]['x'] else (
                                    (existing[-1]['x'] - existing[-2]['x']) if len(existing) > 1 and existing[-1]['x'] > existing[-2]['x'] else 1
                                )
                                shift = last_x + stride - pts[0]['x']
                            for pt in pts:
                                orig_x = pt['x']
                                label_text = f'step {orig_x}'
                                existing.append(dict(pt, x=orig_x + shift, label=pt.get('label') or label_text))
                        else:
                            existing.extend(pts)
    for (view_name, label), pts in obs_series.items():
        key = f'{view_name} · {label}' if len(label_views.get(label, ())) > 1 else label
        summary = _summarize_series('observation', pts)
        if summary:
            metrics[key] = summary

    # 2. Numeric metrics declared inside work_state and work_results records.
    types_def = (definition or {}).get('types', {}) if isinstance(definition, dict) else {}
    state_series = {}
    state_rows = db.execute("""
        SELECT s.document FROM work_state s
        WHERE s.timeline_id=?
          AND NOT EXISTS (SELECT 1 FROM work_state n WHERE n.timeline_id=s.timeline_id
                          AND n.type=s.type AND n.id=s.id AND n.revision>s.revision)
        ORDER BY json_extract(s.document,'$.at') ASC, s.rowid ASC
    """, (timeline_id,)).fetchall()
    for row in state_rows:
        record = json.loads(row[0])
        spec = types_def.get(record.get('type', ''), {})
        values = _record_metrics(record.get('value'), spec.get('summary') if isinstance(spec, dict) else None)
        if not values:
            continue
        val_obj = record.get('value') if isinstance(record.get('value'), dict) else {}
        step_label = _first_string(val_obj, ('action_id', 'label', 'name', 'stage')) or str(record.get('id', ''))
        ref = _first_string(val_obj, _ARTIFACT_KEYS)
        for key, num in values.items():
            if key in metrics:
                continue
            bucket = state_series.setdefault(key, [])
            bucket.append({
                'x': len(bucket) + 1, 'y': num, 'label': step_label,
                'ref': ref, 'run_id': record.get('run_id'), 'task_id': record.get('task_id'),
            })

    for key, pts in state_series.items():
        summary = _summarize_series('state', pts)
        if summary:
            metrics[key] = summary

    result_series = {}
    result_rows = db.execute("""
        SELECT document FROM work_results
        WHERE timeline_id=?
          AND (json_type(document,'$.value.metrics')='object'
               OR json_type(document,'$.value.scores')='object'
               OR json_type(document,'$.value.eval')='object'
               OR json_type(document,'$.value.measurements')='object')
        ORDER BY json_extract(document,'$.at') ASC, rowid ASC
    """, (timeline_id,)).fetchall()
    for row in result_rows:
        record = json.loads(row[0])
        values = _record_metrics(record.get('value'))
        if not values:
            continue
        val_obj = record.get('value') if isinstance(record.get('value'), dict) else {}
        step_label = _first_string(val_obj, ('action_id', 'label', 'name', 'stage')) or str(record.get('id', ''))
        ref = _first_string(val_obj, _ARTIFACT_KEYS)
        for key, num in values.items():
            if key in metrics:
                continue
            bucket = result_series.setdefault(key, [])
            bucket.append({
                'x': len(bucket) + 1, 'y': num, 'label': step_label,
                'ref': ref, 'run_id': record.get('source_run_id'), 'task_id': record.get('tasks'),
            })

    for key, pts in result_series.items():
        summary = _summarize_series('result', pts)
        if summary:
            metrics[key] = summary

    # 3. L0 companion probe metrics (rounds + primary_metric) so external and native Timelines compare seamlessly.
    comp_row = db.execute(
        "SELECT document FROM work_objects WHERE kind='companion' AND json_extract(document,'$.timeline_id')=? LIMIT 1",
        (timeline_id,),
    ).fetchone()
    if comp_row:
        comp_doc = json.loads(comp_row[0])
        snap = comp_doc.get('snapshot') or {}
        pm = snap.get('primary_metric') if isinstance(snap.get('primary_metric'), dict) else None
        pm_name = str((pm or {}).get('name') or 'metric').strip() or 'metric'
        if pm_name not in metrics:
            pts = []
            for idx, r in enumerate(snap.get('rounds') or []):
                if isinstance(r, dict) and _is_number(r.get('metric')):
                    pts.append({'x': idx + 1, 'y': float(r['metric']), 'label': str(r.get('label') or r.get('id') or f'r{idx + 1}')})
            if not pts and pm and _is_number(pm.get('value')):
                pts.append({'x': 1, 'y': float(pm['value']), 'label': 'latest'})
            summary = _summarize_series('companion_probe', pts)
            if summary:
                metrics[pm_name] = summary
    return metrics


def _timeline_runs(db, timeline_id):
    rows = db.execute("""
        SELECT r.id, r.document,
               json_extract(l.document,'$.id') AS loop_id,
               coalesce(nullif(json_extract(l.document,'$.name'),''), json_extract(l.document,'$.id')) AS loop_name,
               json_extract(l.document,'$.state') AS state_def
        FROM runs r
        LEFT JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
        WHERE json_extract(r.document,'$.timeline_id')=?
        ORDER BY coalesce(json_extract(r.document,'$.last_activity_at'), json_extract(r.document,'$.created_at')) DESC, r.id
    """, (timeline_id,)).fetchall()
    return rows


def _extract_artifacts(db, timeline_id):
    artifacts = []
    seen = set()
    state_rows = db.execute("""
        SELECT s.document FROM work_state s
        WHERE s.timeline_id=?
          AND NOT EXISTS (SELECT 1 FROM work_state n WHERE n.timeline_id=s.timeline_id
                          AND n.type=s.type AND n.id=s.id AND n.revision>s.revision)
        ORDER BY json_extract(s.document,'$.at') DESC, s.rowid DESC LIMIT 40
    """, (timeline_id,)).fetchall()
    for row in state_rows:
        record = json.loads(row[0])
        val = record.get('value')
        ref = _first_string(val, _ARTIFACT_KEYS)
        if ref and ref not in seen:
            seen.add(ref)
            label = _first_string(val, ('action_id', 'summary', 'stage', 'name')) or f"{record.get('type','')} · {record.get('id','')}"
            artifacts.append({
                'label': label[:120], 'ref': ref,
                'run_id': record.get('run_id'), 'task_id': record.get('task_id'),
                'at': record.get('at'),
            })
            if len(artifacts) >= 5:
                break
    return artifacts


def _build_entry(db, timeline_id, *, compact=False):
    value = timelines.get(db, timeline_id)
    value.setdefault('tags', [])
    run_rows = _timeline_runs(db, timeline_id)
    active_row = next((r for r in run_rows if r['id'] == value.get('active_run_id')), run_rows[0] if run_rows else None)
    active_doc = json.loads(active_row['document']) if active_row else None
    definition = (json.loads(active_row['state_def']) if active_row and active_row['state_def'] else None) or value.get('state_definition')
    loop_id = (active_row['loop_id'] if active_row else None) or value.get('loop_id')
    loop_name = (
        (active_row['loop_name'] if active_row else None)
        or value.get('loop_name')
        or loop_id
        or ('外部伴随' if (not run_rows and value.get('companion_id')) else '临时工作')
    )

    progress = timelines.latest_progress(db, timeline_id, definition)
    progress_view = {'text': str(progress.get('text') or '')[:300], 'at': progress.get('at'), 'kind': progress.get('kind')} if progress else None
    if progress_view is None and not run_rows and value.get('companion_id'):
        ns_text = str(value.get('north_star_summary') or '').strip()
        if ns_text:
            progress_view = {'text': ns_text[:300], 'at': value.get('updated_at') or value.get('created_at'), 'kind': 'progress'}

    decisions = [
        {'at': e.get('at'), 'kind': e.get('kind'), 'text': str(e.get('text') or '')[:300]}
        for e in (json.loads(r[0]) for r in db.execute(
            "SELECT document FROM work_entries WHERE timeline_id=? AND json_extract(document,'$.kind')='decision' "
            "AND coalesce(json_extract(document,'$.actor'),'')!='platform' ORDER BY sequence DESC LIMIT ?",
            (timeline_id, 3 if compact else 5),
        ))
    ]
    if len(decisions) < 2:
        existing_texts = {d['text'] for d in decisions}
        for r in db.execute(
            "SELECT document FROM work_entries WHERE timeline_id=? AND json_extract(document,'$.kind') IN ('progress','note') "
            "AND coalesce(json_extract(document,'$.actor'),'')!='platform' ORDER BY sequence DESC LIMIT 3",
            (timeline_id,),
        ):
            e = json.loads(r[0])
            txt = str(e.get('text') or '')[:300]
            if txt and txt not in existing_texts:
                decisions.append({'at': e.get('at'), 'kind': e.get('kind'), 'text': txt})
                existing_texts.add(txt)
                if len(decisions) >= (3 if compact else 5):
                    break

    metrics = extract_metrics(db, timeline_id, definition)
    active_run = None
    if active_doc:
        active_run = {
            'id': active_doc['id'],
            'title': active_doc.get('title', ''),
            'status': timelines.public_status(active_doc),
            'created_by': active_doc.get('created_by', ''),
            'created_at': active_doc.get('created_at'),
            'last_activity_at': active_doc.get('last_activity_at') or active_doc.get('created_at'),
        }

    entry = {
        'timeline_id': value['id'],
        'title': value.get('title') or value.get('objective') or value['id'],
        'objective': value.get('objective', ''),
        'constraints': value.get('constraints', ''),
        'tags': list(value.get('tags', [])),
        'created_at': value.get('created_at'),
        'loop_id': loop_id,
        'loop_name': loop_name,
        'run_count': len(run_rows),
        'active_run': active_run,
        'latest_progress': progress_view,
        'decisions': decisions,
    }
    if compact:
        entry['metrics'] = {
            k: {
                'latest': v['latest'], 'max': v['max']['value'], 'min': v['min']['value'],
                'count': v['count'],
            }
            for k, v in metrics.items()
        }
        return entry

    overview = business_state.timeline_overview(db, timeline_id, definition, limit=24)
    highlights = []
    per_type = {}
    for rec in overview['records']:
        t = rec['type']
        if per_type.get(t, 0) >= 3:
            continue
        text = timelines.state_preview(rec['summary'])
        if not text:
            continue
        per_type[t] = per_type.get(t, 0) + 1
        highlights.append({
            'type': t, 'id': rec['id'], 'at': rec.get('at'), 'text': text[:260],
            'run_id': rec.get('run_id'), 'task_id': rec.get('task_id'),
        })
        if len(highlights) >= 10:
            break

    entry['metrics'] = metrics
    entry['highlights'] = highlights
    entry['external_ref'] = value.get('external_ref')
    cfg = {}
    if active_doc:
        l_row = db.execute("SELECT json_extract(document,'$.version') FROM loop_definitions WHERE key=?", (active_doc.get('loop_key'),)).fetchone()
        if l_row and l_row[0]:
            cfg['loop_version'] = f"v{l_row[0]}"
        for ik, iv in (active_doc.get('inputs') or {}).items():
            if isinstance(iv, (str, int, float, bool)):
                cfg[f'input.{ik}'] = str(iv)
        overlay = active_doc.get('run_overlay') or {}
        if overlay.get('agent_executor'):
            cfg['agent_executor'] = str(overlay['agent_executor'])
    comp_row = db.execute(
        "SELECT document FROM work_objects WHERE kind='companion' AND (id=? OR json_extract(document,'$.timeline_id')=?) LIMIT 1",
        (value.get('companion_id') or '', timeline_id),
    ).fetchone()
    comp_doc = json.loads(comp_row[0]) if comp_row else None
    if comp_doc and not active_doc:
        snap = comp_doc.get('snapshot') or {}
        cfg['source'] = 'L0 外部伴随'
        if snap.get('probe_label'):
            cfg['probe'] = str(snap['probe_label'])
    entry['config_summary'] = cfg
    artifacts = _extract_artifacts(db, timeline_id)
    if not artifacts and comp_doc:
        for d in ((comp_doc.get('snapshot') or {}).get('deliverables') or [])[:5]:
            if isinstance(d, dict) and d.get('path'):
                artifacts.append({
                    'label': str(d.get('label') or '产物')[:120],
                    'ref': str(d['path']),
                    'run_id': None,
                    'task_id': None,
                    'at': comp_doc.get('updated_at') or comp_doc.get('created_at'),
                })
    entry['artifacts'] = artifacts
    return entry


def _all_tags(db):
    return [dict(r) for r in db.execute("""
        SELECT t.value AS tag, count(DISTINCT w.id) AS count
        FROM work_timelines w, json_each(coalesce(json_extract(w.document,'$.tags'),'[]')) t
        WHERE typeof(t.value)='text' AND t.value!=''
        GROUP BY t.value ORDER BY count DESC, t.value
    """)]


_ACTIVE_RUN_JOIN = """
    LEFT JOIN runs r ON r.id = coalesce(
        NULLIF(json_extract(w.document,'$.active_run_id'), ''),
        (SELECT r_last.id FROM runs r_last
         WHERE json_extract(r_last.document,'$.timeline_id')=w.id
         ORDER BY coalesce(json_extract(r_last.document,'$.last_activity_at'), json_extract(r_last.document,'$.created_at')) DESC, r_last.id DESC
         LIMIT 1)
    )
    LEFT JOIN loop_definitions l ON l.key=json_extract(r.document,'$.loop_key')
"""


def _select_timeline_ids(db, tag=None, loop_id=None, limit=8):
    filters, args = [], []
    if tag is not None:
        filters.append("EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(w.document,'$.tags'),'[]')) WHERE value=?)")
        args.append(tag)
    if loop_id is not None:
        filters.append("coalesce(json_extract(l.document,'$.id'), json_extract(w.document,'$.loop_id'))=?")
        args.append(loop_id)
    where = ' WHERE ' + ' AND '.join(filters) if filters else ''
    rows = db.execute(f"""
        SELECT w.id FROM work_timelines w
        {_ACTIVE_RUN_JOIN}
        {where}
        ORDER BY coalesce(json_extract(r.document,'$.last_activity_at'), json_extract(w.document,'$.created_at')) DESC, w.id DESC
        LIMIT ?
    """, [*args, limit]).fetchall()
    return [r[0] for r in rows]


def compare_timelines(store, timeline_ids=None, run_ids=None, tag=None, loop_id=None, limit=8):
    if type(limit) is not int or not 1 <= limit <= 12:
        raise Invalid('limit must be between 1 and 12')
    if timeline_ids is not None and not isinstance(timeline_ids, list):
        raise Invalid('timeline_ids must be an array')
    if run_ids is not None and not isinstance(run_ids, list):
        raise Invalid('run_ids must be an array')
    if tag is not None and (not isinstance(tag, str) or not tag.strip()):
        raise Invalid('tag must be non-empty text')
    if loop_id is not None and (not isinstance(loop_id, str) or not loop_id.strip()):
        raise Invalid('loop_id must be non-empty text')
    explicit = timeline_ids is not None or run_ids is not None
    if explicit and (tag is not None or loop_id is not None):
        raise Invalid('Do not combine explicit timeline_ids/run_ids with tag or loop_id filters')
    tag_val = tag.strip() if tag is not None else None
    loop_val = loop_id.strip() if loop_id is not None else None

    with store.connection() as db:
        db.execute('BEGIN')
        resolved = []
        seen = set()
        if explicit:
            for tid in (timeline_ids or []):
                if not isinstance(tid, str) or not tid:
                    raise Invalid('Each timeline_id must be non-empty text')
                if tid not in seen:
                    seen.add(tid)
                    resolved.append(tid)
            for rid in (run_ids or []):
                if not isinstance(rid, str) or not rid:
                    raise Invalid('Each run_id must be non-empty text')
                row = db.execute("SELECT json_extract(document,'$.timeline_id') FROM runs WHERE id=?", (rid,)).fetchone()
                if row is None:
                    raise Invalid('Unknown Run: ' + rid)
                tid = row[0]
                if tid and tid not in seen:
                    seen.add(tid)
                    resolved.append(tid)
            if len(resolved) > 12:
                raise Invalid('At most 12 Timelines can be compared at once')
        else:
            resolved = _select_timeline_ids(db, tag=tag_val, loop_id=loop_val, limit=limit)

        entries = [_build_entry(db, tid, compact=False) for tid in resolved]
        coverage = {}
        for item in entries:
            for key in item['metrics']:
                coverage[key] = coverage.get(key, 0) + 1
        metric_keys = sorted(coverage, key=lambda k: (-(coverage[k] > 1), -coverage[k], k))
        all_cfg_keys = sorted({k for item in entries for k in (item.get('config_summary') or {})})
        config_diffs = []
        if len(entries) > 1:
            for k in all_cfg_keys:
                vals = [item.get('config_summary', {}).get(k, '—') for item in entries]
                if len(set(vals)) > 1:
                    config_diffs.append({'key': k, 'values': vals})
        return {
            'scope': {'tag': None if explicit else tag_val, 'loop_id': None if explicit else loop_val, 'timeline_ids': resolved},
            'metric_keys': metric_keys,
            'config_diffs': config_diffs,
            'timelines': entries,
            'tags': _all_tags(db),
        }


def search_timelines(store, query='', tag=None, loop_id=None, status=None, limit=10):
    if not isinstance(query, str):
        raise Invalid('query must be text')
    if type(limit) is not int or not 1 <= limit <= 30:
        raise Invalid('limit must be between 1 and 30')
    if tag is not None and (not isinstance(tag, str) or not tag.strip()):
        raise Invalid('tag must be non-empty text')
    if loop_id is not None and (not isinstance(loop_id, str) or not loop_id.strip()):
        raise Invalid('loop_id must be non-empty text')
    if status is not None and status not in ('running', 'paused', 'completed', 'terminated', 'continued'):
        raise Invalid('Unknown Run status filter')

    needle = query.strip().lower()
    tag_val = tag.strip() if tag is not None else None
    loop_val = loop_id.strip() if loop_id is not None else None

    filters, args = [], []
    if tag_val is not None:
        filters.append("EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(w.document,'$.tags'),'[]')) WHERE value=?)")
        args.append(tag_val)
    if loop_val is not None:
        filters.append("coalesce(json_extract(l.document,'$.id'), json_extract(w.document,'$.loop_id'))=?")
        args.append(loop_val)
    if status is not None:
        if status == 'continued':
            filters.append("EXISTS (SELECT 1 FROM runs rs WHERE json_extract(rs.document,'$.timeline_id')=w.id AND (json_extract(rs.document,'$.superseded_by') IS NOT NULL OR json_extract(rs.document,'$.status')='continued'))")
        else:
            status_sql = "CASE WHEN json_extract(r.document,'$.superseded_by') IS NOT NULL THEN 'continued' ELSE json_extract(r.document,'$.status') END"
            filters.append(f'{status_sql}=?')
            args.append(status)
    if needle:
        filters.append("""(
            instr(lower(coalesce(json_extract(w.document,'$.title'),'')), ?) > 0
            OR instr(lower(coalesce(json_extract(w.document,'$.objective'),'')), ?) > 0
            OR instr(lower(coalesce(json_extract(w.document,'$.constraints'),'')), ?) > 0
            OR instr(lower(coalesce(json_extract(l.document,'$.name'), json_extract(w.document,'$.loop_name'), '')), ?) > 0
            OR EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(w.document,'$.tags'),'[]')) WHERE instr(lower(value), ?) > 0)
            OR EXISTS (SELECT 1 FROM work_entries e WHERE e.timeline_id=w.id AND instr(lower(coalesce(json_extract(e.document,'$.text'),'')), ?) > 0)
            OR EXISTS (SELECT 1 FROM work_state s WHERE s.timeline_id=w.id
                AND s.revision=(SELECT max(s2.revision) FROM work_state s2 WHERE s2.timeline_id=s.timeline_id AND s2.type=s.type AND s2.id=s.id)
                AND (
                    instr(lower(s.type), ?) > 0
                    OR instr(lower(s.id), ?) > 0
                    OR instr(lower(coalesce(json_extract(s.document,'$.value'),'')), ?) > 0
                ))
        )""")
        args.extend([needle] * 9)
    where = ' WHERE ' + ' AND '.join(filters) if filters else ''

    with store.connection() as db:
        db.execute('BEGIN')
        base = f"""
            FROM work_timelines w
            {_ACTIVE_RUN_JOIN}
        """
        rows = db.execute(
            'SELECT w.id, count(*) OVER() AS total_count' + base + where +
            " ORDER BY coalesce(json_extract(r.document,'$.last_activity_at'), json_extract(w.document,'$.created_at')) DESC, w.id DESC LIMIT ?",
            [*args, limit],
        ).fetchall()
        total = rows[0][1] if rows else 0
        items = [_build_entry(db, r[0], compact=True) for r in rows]
        return {'timelines': items, 'total': total, 'tags': _all_tags(db)}
