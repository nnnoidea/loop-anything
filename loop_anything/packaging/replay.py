"""Offline single-decision-node replay and regression evaluation suites for Loop optimization."""
from contextlib import contextmanager
import copy
import gc
import json
import math
import os
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from loop_anything.interfaces.agent_tasks import acquire_in_run
from loop_anything.packaging import file_snapshots
from loop_anything.packaging.packages import decode_assets, effective_implementations, load_installed, resolve_key
from loop_anything.runtime import agent_models
from loop_anything.runtime.agent_prompt import DEFAULTS, mask_prompt, process_prompt, task_context
from loop_anything.runtime.checks import evaluate, validate_expression
from loop_anything.runtime.host_runtime import run_command
from loop_anything.runtime.implementations import options, selected as selected_impl
from loop_anything.runtime.model import Conflict, Invalid, digest
from loop_anything.runtime.store import Store, uid
from loop_anything.runtime.timeline_plan import add_task
from loop_anything.runtime import timelines


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS loop_eval_cases(
            id TEXT PRIMARY KEY,
            loop_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            document TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS loop_eval_cases_loop
            ON loop_eval_cases(loop_id, updated_at DESC, id);
        CREATE TABLE IF NOT EXISTS loop_eval_runs(
            id TEXT PRIMARY KEY,
            loop_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            document TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS loop_eval_runs_loop
            ON loop_eval_runs(loop_id, created_at DESC, id);
    ''')


def _validate_assertions(assertions):
    if assertions is None:
        return []
    if not isinstance(assertions, list) or len(assertions) > 30:
        raise Invalid('assertions must be an array of at most 30 checks')
    cleaned = []
    for item in assertions:
        if not isinstance(item, dict) or set(item) != {'message', 'test'} or not isinstance(item.get('message'), str) or not item['message'].strip():
            raise Invalid('Each assertion needs nonempty message and test expression')
        validate_expression(item['test'])
        cleaned.append({'message': item['message'].strip(), 'test': copy.deepcopy(item['test'])})
    return cleaned


def _compact_task(task):
    spec = task.get('spec', {})
    out = {'id': task.get('id'), 'node': spec.get('node')}
    for k in ('ref', 'round', 'implementation', 'parameters', 'inputs', 'after'):
        if spec.get(k):
            out[k] = copy.deepcopy(spec[k])
    return out


def _validate_extra_paths(extra_paths):
    if extra_paths is None:
        return []
    if not isinstance(extra_paths, list) or len(extra_paths) > 20 or any(not isinstance(p, str) or not p.strip() or '\0' in p for p in extra_paths):
        raise Invalid('extra_paths must be an array of at most 20 nonempty paths')
    return [p.strip() for p in extra_paths]


def _validate_command_override(local_command=None, agent_command=None):
    if local_command is not None and agent_command is not None and local_command != agent_command:
        raise Invalid('Supply at most one of local_command or agent_command')
    raw = local_command if local_command is not None else agent_command
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw or any(not isinstance(arg, str) or not arg.strip() or '\0' in arg for arg in raw):
        raise Invalid('local_command / agent_command must be a non-empty array of strings')
    return list(raw)


def _is_command_runnable_locally(argv, cwd=None):
    if not isinstance(argv, list) or not argv or not isinstance(argv[0], str) or not argv[0].strip():
        return False
    exe = argv[0].strip()
    p = Path(exe)
    def _exists_exec(path_obj):
        if path_obj.is_file():
            return True if os.name == 'nt' else os.access(path_obj, os.X_OK)
        if os.name == 'nt':
            return shutil.which(str(path_obj)) is not None
        return False
    try:
        if p.is_absolute():
            return _exists_exec(p)
        if '/' in exe or '\\' in exe:
            if cwd and _exists_exec(Path(cwd) / p):
                return True
            return _exists_exec(p)
    except OSError:
        return False
    return shutil.which(exe) is not None


@contextmanager
def _temp_dir(prefix):
    kwargs = {'prefix': prefix}
    if os.name == 'nt':
        kwargs['ignore_cleanup_errors'] = True
    tmp = tempfile.TemporaryDirectory(**kwargs)
    try:
        yield tmp.name
    finally:
        if os.name == 'nt':
            gc.collect()
        tmp.cleanup()


def _case_summary(doc, last_eval=None):
    baseline = doc.get('baseline') or {}
    file_snap = (doc.get('snapshot') or {}).get('files')
    snap_summary = (file_snap or {}).get('summary') if isinstance(file_snap, dict) else None
    return {
        'id': doc['id'],
        'loop_id': doc['loop_id'],
        'loop_name': doc.get('loop_name') or doc['loop_id'],
        'node_id': doc['node_id'],
        'node_label': doc.get('node_label') or doc['node_id'],
        'name': doc['name'],
        'notes': doc.get('notes', ''),
        'tags': doc.get('tags', []),
        'locked': bool(doc.get('locked', False)),
        'source': doc.get('source', {}),
        'assertion_count': len(doc.get('assertions') or []),
        'baseline_summary': {
            'status': baseline.get('status'),
            'loop_version': baseline.get('loop_version'),
            'output_keys': sorted((baseline.get('outputs') or {}).keys()),
            'state_update_count': len(baseline.get('state_updates') or []),
            'planned_task_count': len(baseline.get('planned_tasks') or []),
            **({'file_change_count': len(baseline.get('file_changes') or [])} if 'file_changes' in baseline else {}),
        },
        **({'file_snapshot': {
            'source': file_snap.get('source'),
            'root_count': (snap_summary or {}).get('root_count', len(file_snap.get('roots') or [])),
            'file_count': (snap_summary or {}).get('file_count', 0),
        }} if isinstance(file_snap, dict) else {}),
        'created_at': doc['created_at'],
        'updated_at': doc['updated_at'],
        **({'last_eval': last_eval} if last_eval else {}),
    }


def _extract_case_document(store, run_id, task_id, *, execution_id=None, name=None, notes='', tags=None, assertions=None, extra_paths=None, locked=False):
    if type(locked) is not bool:
        raise Invalid('locked must be a boolean')
    run = store.get(run_id)
    task = run['tasks'].get(task_id)
    if not task:
        raise Invalid('Unknown task_id in Run')
    executions = [e for e in run.get('executions', []) if e.get('task_id') == task_id]
    if execution_id:
        execution = next((e for e in executions if e.get('id') == execution_id), None)
        if not execution:
            raise Invalid('Unknown execution_id for Task')
    else:
        completed = [e for e in executions if e.get('status') == 'completed']
        execution = completed[-1] if completed else (executions[-1] if executions else None)
    if execution is None:
        raise Invalid('Task has no execution attempt to capture')

    impl = execution.get('implementation') or (selected_impl(run, task)[1] or {})
    if impl.get('kind') != 'agent':
        raise Invalid('Offline replay currently supports Agent decision tasks only')

    bp = run['loop_definition']
    contract_doc = timelines.attempt_contract(run, execution)
    node_id = execution['node']
    node_spec = contract_doc['node'] if contract_doc is not None else bp.get('nodes', {}).get(node_id, {})
    source_loop_key = contract_doc['loop_key'] if contract_doc is not None else (execution.get('loop_key') or run.get('loop_key', ''))
    source_loop_version = (contract_doc.get('loop_version') if contract_doc is not None else None) or ''
    loop_id = bp['id']
    loop_name = bp.get('name') or loop_id
    if source_loop_key == run.get('loop_key'):
        source_loop_version = source_loop_version or bp.get('version', '')
    elif source_loop_key:
        with store.connection() as vdb:
            vrow = vdb.execute(
                "SELECT json_extract(document,'$.id'), json_extract(document,'$.name'), json_extract(document,'$.version') "
                "FROM loop_definitions WHERE key=?",
                (source_loop_key,),
            ).fetchone()
            if vrow:
                loop_id = vrow[0] or loop_id
                loop_name = vrow[1] or loop_id
                source_loop_version = source_loop_version or vrow[2] or bp.get('version', '')
            else:
                source_loop_version = source_loop_version or bp.get('version', '')
    node_label = node_spec.get('label') or node_id
    timeline_id = run.get('timeline_id', '')
    exec_id = execution['id']
    cutoff = execution.get('started_at') or task.get('created_at') or time.time()

    with store.connection() as db:
        db.execute('BEGIN')
        tl = timelines.get(db, timeline_id) if timeline_id else {'title': run.get('title', ''), 'objective': '', 'constraints': '', 'tags': []}
        tl_objective = tl.get('objective', '')
        tl_constraints = tl.get('constraints', '')
        entries = []
        state_rows = []
        result_rows = []
        obs_views = []
        baseline_states = []
        if timeline_id:
            # Rewind any objective/constraints edits committed after this decision's cutoff
            post_changes = db.execute(
                "SELECT document FROM work_entries WHERE timeline_id=? AND json_extract(document,'$.kind')='change' "
                "AND json_extract(document,'$.at')>? ORDER BY sequence DESC",
                (timeline_id, cutoff),
            ).fetchall()
            for cr in post_changes:
                cdoc = json.loads(cr['document'])
                for ref in reversed(cdoc.get('refs') or []):
                    before = ref.get('before') if isinstance(ref, dict) else None
                    if isinstance(before, dict):
                        if 'objective' in before and isinstance(before['objective'], str):
                            tl_objective = before['objective']
                        if 'constraints' in before and isinstance(before['constraints'], str):
                            tl_constraints = before['constraints']

            raw_entries = db.execute(
                "SELECT key, sequence, document FROM work_entries WHERE timeline_id=? AND json_extract(document,'$.at')<=? ORDER BY sequence DESC LIMIT 80",
                (timeline_id, cutoff),
            ).fetchall()
            for r in reversed(raw_entries):
                edoc = json.loads(r['document'])
                edoc.setdefault('key', r['key'])
                entries.append(edoc)

            raw_states = db.execute(
                "SELECT type, id, revision, document FROM work_state WHERE timeline_id=? ORDER BY type, id, revision ASC",
                (timeline_id,),
            ).fetchall()
            latest_before = {}
            for r in raw_states:
                doc = json.loads(r['document'])
                same_task = doc.get('run_id') == run_id and doc.get('task_id') == task_id
                same_exec = same_task and (not doc.get('execution_id') or doc.get('execution_id') == exec_id)
                if same_exec:
                    baseline_states.append({
                        'type': doc.get('type'), 'id': doc.get('id'), 'revision': doc.get('revision'),
                        'value': doc.get('value'), 'refs': doc.get('refs', []),
                    })
                    continue
                if same_task and (doc.get('at') or 0) > cutoff:
                    continue
                if (doc.get('at') or 0) <= cutoff:
                    latest_before[(r['type'], r['id'])] = doc
            state_rows = list(latest_before.values())

            raw_results = db.execute(
                "SELECT id, revision, document FROM work_results WHERE timeline_id=? ORDER BY rowid ASC",
                (timeline_id,),
            ).fetchall()
            for r in raw_results:
                doc = json.loads(r['document'])
                same_task = doc.get('source_run_id') == run_id and doc.get('tasks') == task_id
                same_exec = same_task and (not doc.get('producer') or doc.get('producer') == exec_id)
                if same_exec:
                    continue
                if (doc.get('at') or 0) <= cutoff:
                    result_rows.append(doc)

            raw_obs = db.execute(
                "SELECT name, document FROM observation_views WHERE timeline_id=?",
                (timeline_id,),
            ).fetchall()
            latest_obs = {}
            for r in raw_obs:
                doc = json.loads(r['document'])
                if (doc.get('at') or 0) <= cutoff:
                    prev = latest_obs.get(r['name'])
                    if prev is None or (doc.get('at') or 0) >= (prev.get('at') or 0):
                        latest_obs[r['name']] = doc
            obs_views = [{'name': name, 'document': doc} for name, doc in latest_obs.items()]

    # Reconstruct each planned task's spec as of this decision's completion:
    # start from its creation-time 'planned' spec, fold in revisions made by the SAME execution
    # before finish, and ignore any later human or external-execution modifications.
    decision_specs = {}
    cancelled_by_exec = set()
    for h in run.get('history') or []:
        kind = h.get('kind')
        det = h.get('detail') or {}
        tid = det.get('tasks')
        if not tid:
            continue
        if kind == 'planned' and isinstance(det.get('after'), dict) and tid not in decision_specs:
            decision_specs[tid] = det['after']
        elif kind == 'agent_action_change' and (det.get('actor') or {}).get('execution_id') == exec_id:
            if det.get('operation') == 'cancel':
                cancelled_by_exec.add(tid)
            elif isinstance(det.get('after'), dict):
                cancelled_by_exec.discard(tid)
                decision_specs[tid] = det['after']

    planned_tasks = [
        _compact_task({'id': t['id'], 'spec': decision_specs.get(t['id'], t.get('spec', {}))})
        for t in sorted(run['tasks'].values(), key=lambda x: (x.get('created_at') or 0, x['id']))
        if t['id'] != task_id and t['id'] not in cancelled_by_exec and (
            (t.get('origin') or {}).get('agent') == exec_id
            or (t.get('origin') or {}).get('execution') == exec_id
        )
    ]
    clean_tags = timelines.normalize_tags(tags if tags is not None else (tl.get('tags') or []))
    clean_assertions = _validate_assertions(assertions)
    clean_extra_paths = _validate_extra_paths(extra_paths)
    before_files = file_snapshots.read_execution_snapshot(store, run_id, exec_id, 'before')
    after_files = file_snapshots.read_execution_snapshot(store, run_id, exec_id, 'after')
    has_captured_files = bool(
        (before_files and (before_files.get('roots') or before_files.get('files')))
        or (after_files and (after_files.get('roots') or after_files.get('files')))
    )
    baseline_file_changes = (
        file_snapshots.diff_manifests(store.filename, before_files, after_files)
        if (before_files and after_files and has_captured_files)
        else None
    )
    if clean_extra_paths:
        extra_snap = file_snapshots.capture_live_snapshot(store.filename, extra_paths=clean_extra_paths, source='capture_time')
        before_files = file_snapshots.merge_snapshots(before_files, extra_snap) if before_files else extra_snap
    has_before_files = bool(before_files and (before_files.get('roots') or before_files.get('files')))
    title_default = f"{run.get('title') or loop_name} · {node_label}"
    if task['spec'].get('round'):
        title_default += f" ({task['spec']['round']})"
    case_name = (name or '').strip() or title_default
    now = time.time()
    return {
        'id': uid('eval'),
        'loop_id': loop_id,
        'loop_name': loop_name,
        'node_id': node_id,
        'node_label': node_label,
        'name': case_name,
        'notes': (notes or '').strip(),
        'tags': clean_tags,
        'locked': locked,
        'assertions': clean_assertions,
        **({'extra_paths': clean_extra_paths} if clean_extra_paths else {}),
        'source': {
            'run_id': run_id,
            'run_title': run.get('title', ''),
            'timeline_id': timeline_id,
            'task_id': task_id,
            'execution_id': exec_id,
            'attempt': execution.get('attempt', 1),
            'loop_key': source_loop_key,
            'captured_at': now,
            **({'implementation_id': execution['implementation_id']} if execution.get('implementation_id') is not None else {}),
            **({'contract_id': execution['contract_id']} if execution.get('contract_id') else {}),
            **({'executor': impl['executor']} if impl.get('executor') else {}),
        },
        'snapshot': {
            'cutoff': cutoff,
            'timeline': {
                'title': tl.get('title') or run.get('title', ''),
                'objective': tl_objective,
                'constraints': tl_constraints,
                'tags': tl.get('tags', []),
            },
            'entries': entries,
            'work_state': state_rows,
            'work_results': result_rows,
            'observations': obs_views,
            'task': {
                'id': task_id,
                'spec': copy.deepcopy(execution.get('task_spec') or task['spec']),
                'origin': copy.deepcopy(task.get('origin') or {}),
                'resolved_inputs': copy.deepcopy(execution.get('inputs') or {}),
                'parameters': copy.deepcopy(execution.get('parameters') or (execution.get('task_spec') or task['spec']).get('parameters') or {}),
                'record_refs': copy.deepcopy(execution.get('record_refs') or {}),
            },
            'run_inputs': copy.deepcopy(run.get('inputs') or {}),
            'bindings': copy.deepcopy((run.get('settings') or {}).get('bindings') or {}),
            **({'files': before_files} if has_before_files else {}),
        },
        'baseline': {
            'loop_key': source_loop_key,
            'loop_version': source_loop_version,
            **({'implementation_id': execution['implementation_id']} if execution.get('implementation_id') is not None else {}),
            **({'contract_id': execution['contract_id']} if execution.get('contract_id') else {}),
            'status': execution.get('status') or task.get('status'),
            'lifecycle_state': execution.get('lifecycle_state'),
            'outputs': copy.deepcopy(execution.get('outputs') or {}),
            'state_updates': baseline_states,
            'planned_tasks': planned_tasks,
            **({'file_changes': baseline_file_changes} if baseline_file_changes is not None else {}),
        },
        'created_at': now,
        'updated_at': now,
    }


def capture_case(store, run_id, task_id, *, execution_id=None, name=None, notes='', tags=None, assertions=None, extra_paths=None, locked=False):
    doc = _extract_case_document(store, run_id, task_id, execution_id=execution_id,
                                 name=name, notes=notes, tags=tags, assertions=assertions, extra_paths=extra_paths, locked=locked)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(
            'INSERT INTO loop_eval_cases VALUES (?,?,?,?,?,?)',
            (doc['id'], doc['loop_id'], doc['node_id'], doc['created_at'], doc['updated_at'], json.dumps(doc, ensure_ascii=False)),
        )
        db.commit()
    return {'case': _case_summary(doc), 'case_id': doc['id']}


def list_cases(store, *, loop_id=None, node_id=None, tag=None, limit=50, offset=0):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise Invalid('limit must be between 1 and 200')
    if type(offset) is not int or offset < 0:
        raise Invalid('offset must be a non-negative integer')
    filters, args = [], []
    if loop_id:
        filters.append('loop_id=?')
        args.append(loop_id)
    if node_id:
        filters.append('node_id=?')
        args.append(node_id)
    if tag:
        filters.append("EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(document,'$.tags'),'[]')) WHERE value=?)")
        args.append(tag.strip())
    where = ' WHERE ' + ' AND '.join(filters) if filters else ''
    with store.connection() as db:
        db.execute('BEGIN')
        total = db.execute('SELECT count(*) FROM loop_eval_cases' + where, args).fetchone()[0]
        rows = db.execute(
            """SELECT id, loop_id, node_id, created_at, updated_at,
                      json_extract(document,'$.loop_name') AS loop_name,
                      json_extract(document,'$.node_label') AS node_label,
                      json_extract(document,'$.name') AS name,
                      json_extract(document,'$.notes') AS notes,
                      json_extract(document,'$.tags') AS tags,
                      json_extract(document,'$.locked') AS locked,
                      json_extract(document,'$.source') AS source,
                      coalesce(json_array_length(document,'$.assertions'), 0) AS assertion_count,
                      json_extract(document,'$.baseline.status') AS base_status,
                      json_extract(document,'$.baseline.loop_version') AS base_loop_version,
                      (SELECT json_group_array(key) FROM json_each(coalesce(json_extract(document,'$.baseline.outputs'),'{}'))) AS base_output_keys,
                      coalesce(json_array_length(document,'$.baseline.state_updates'), 0) AS base_state_count,
                      coalesce(json_array_length(document,'$.baseline.planned_tasks'), 0) AS base_planned_count,
                      json_type(document,'$.baseline.file_changes') AS base_fc_type,
                      coalesce(json_array_length(document,'$.baseline.file_changes'), 0) AS base_fc_count,
                      json_type(document,'$.snapshot.files') AS snap_files_type,
                      json_extract(document,'$.snapshot.files.source') AS snap_files_source,
                      json_extract(document,'$.snapshot.files.summary.root_count') AS snap_root_count,
                      coalesce(json_array_length(document,'$.snapshot.files.roots'), 0) AS snap_roots_len,
                      coalesce(json_extract(document,'$.snapshot.files.summary.file_count'), 0) AS snap_file_count
               FROM loop_eval_cases""" + where + ' ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?',
            [*args, limit, offset],
        ).fetchall()
        latest_by_case = {}
        run_rows = db.execute(
            """SELECT id, created_at,
                      json_extract(document,'$.target') AS target,
                      (SELECT json_group_array(json_object(
                          'case_id', json_extract(value,'$.case_id'),
                          'passed', json_extract(value,'$.passed'),
                          'changed', json_extract(value,'$.diff.changed')
                      )) FROM json_each(coalesce(json_extract(document,'$.results'),'[]'))) AS compact_results
               FROM loop_eval_runs""" + (' WHERE loop_id=?' if loop_id else '') + ' ORDER BY created_at DESC LIMIT 30',
            ([loop_id] if loop_id else []),
        ).fetchall()
        for rr in run_rows:
            target_obj = json.loads(rr['target']) if rr['target'] is not None else None
            for item in json.loads(rr['compact_results'] or '[]'):
                cid = item.get('case_id')
                if cid and cid not in latest_by_case:
                    latest_by_case[cid] = {
                        'eval_run_id': rr['id'],
                        'at': rr['created_at'],
                        'target': target_obj,
                        'passed': bool(item['passed']) if item.get('passed') is not None else None,
                        'changed': bool(item['changed']) if item.get('changed') is not None else None,
                    }
        tags_rows = db.execute(
            "SELECT t.value AS tag, count(DISTINCT c.id) AS count FROM loop_eval_cases c, json_each(coalesce(json_extract(c.document,'$.tags'),'[]')) t"
            + (' WHERE c.loop_id=?' if loop_id else '')
            + " GROUP BY t.value ORDER BY count DESC, t.value",
            ([loop_id] if loop_id else []),
        ).fetchall()
    cases = []
    for r in rows:
        base_summary = {
            'status': r['base_status'],
            'loop_version': r['base_loop_version'],
            'output_keys': sorted(json.loads(r['base_output_keys'] or '[]')),
            'state_update_count': int(r['base_state_count'] or 0),
            'planned_task_count': int(r['base_planned_count'] or 0),
        }
        if r['base_fc_type'] is not None:
            base_summary['file_change_count'] = int(r['base_fc_count'] or 0)
        entry = {
            'id': r['id'],
            'loop_id': r['loop_id'],
            'loop_name': r['loop_name'] or r['loop_id'],
            'node_id': r['node_id'],
            'node_label': r['node_label'] or r['node_id'],
            'name': r['name'],
            'notes': r['notes'] if r['notes'] is not None else '',
            'tags': json.loads(r['tags']) if r['tags'] is not None else [],
            'locked': bool(r['locked']),
            'source': json.loads(r['source']) if r['source'] is not None else {},
            'assertion_count': int(r['assertion_count'] or 0),
            'baseline_summary': base_summary,
            'created_at': r['created_at'],
            'updated_at': r['updated_at'],
        }
        if r['snap_files_type'] == 'object':
            entry['file_snapshot'] = {
                'source': r['snap_files_source'],
                'root_count': int(r['snap_root_count']) if r['snap_root_count'] is not None else int(r['snap_roots_len'] or 0),
                'file_count': int(r['snap_file_count'] or 0),
            }
        last_eval = latest_by_case.get(r['id'])
        if last_eval:
            entry['last_eval'] = last_eval
        cases.append(entry)
    return {
        'cases': cases,
        'total': total,
        'offset': offset,
        'limit': limit,
        'has_more': offset + len(cases) < total,
        'tags': [dict(r) for r in tags_rows],
    }


def read_case(store, case_id):
    with store.connection() as db:
        row = db.execute('SELECT document FROM loop_eval_cases WHERE id=?', (case_id,)).fetchone()
    if row is None:
        raise Invalid('Unknown eval case_id')
    doc = json.loads(row['document'])
    doc['locked'] = bool(doc.get('locked', False))
    return {'case': doc}


def update_case(store, case_id, *, name=None, notes=None, tags=None, assertions=None, extra_paths=None, locked=None, unlock=False):
    if locked is not None and type(locked) is not bool:
        raise Invalid('locked must be a boolean')
    if type(unlock) is not bool:
        raise Invalid('unlock must be a boolean')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT document FROM loop_eval_cases WHERE id=?', (case_id,)).fetchone()
        if row is None:
            raise Invalid('Unknown eval case_id')
        doc = json.loads(row['document'])
        is_locked = bool(doc.get('locked', False))
        mutating = any(v is not None for v in (name, notes, tags, assertions, extra_paths)) or (locked is False)
        if is_locked and mutating and not unlock:
            raise Conflict('Eval case is locked; explicit unlock is required')
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise Invalid('Case name must be non-empty')
            doc['name'] = name.strip()
        if notes is not None:
            doc['notes'] = str(notes).strip()
        if tags is not None:
            doc['tags'] = timelines.normalize_tags(tags)
        if assertions is not None:
            doc['assertions'] = _validate_assertions(assertions)
        if extra_paths is not None:
            clean_extra_paths = _validate_extra_paths(extra_paths)
            if clean_extra_paths:
                extra_snap = file_snapshots.capture_live_snapshot(store.filename, extra_paths=clean_extra_paths, source='capture_time')
                existing_files = (doc.get('snapshot') or {}).get('files')
                merged = file_snapshots.merge_snapshots(existing_files, extra_snap) if existing_files else extra_snap
                doc.setdefault('snapshot', {})['files'] = merged
            doc['extra_paths'] = clean_extra_paths
        if locked is not None:
            doc['locked'] = locked
        elif unlock:
            doc['locked'] = False
        else:
            doc['locked'] = is_locked
        doc['updated_at'] = time.time()
        db.execute(
            'UPDATE loop_eval_cases SET updated_at=?, document=? WHERE id=?',
            (doc['updated_at'], json.dumps(doc, ensure_ascii=False), case_id),
        )
        db.commit()
    return {'case': _case_summary(doc)}


def delete_case(store, case_id, *, unlock=False):
    if type(unlock) is not bool:
        raise Invalid('unlock must be a boolean')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT document FROM loop_eval_cases WHERE id=?', (case_id,)).fetchone()
        if row is None:
            raise Invalid('Unknown eval case_id')
        doc = json.loads(row['document'])
        if doc.get('locked') and not unlock:
            raise Conflict('Eval case is locked; explicit unlock is required')
        db.execute('DELETE FROM loop_eval_cases WHERE id=?', (case_id,))
        db.commit()
    return {'deleted': True, 'case_id': case_id}


def list_eval_runs(store, *, loop_id=None, limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise Invalid('limit must be between 1 and 100')
    where = ' WHERE loop_id=?' if loop_id else ''
    args = [loop_id] if loop_id else []
    with store.connection() as db:
        rows = db.execute(
            """SELECT id, loop_id, created_at,
                      json_extract(document,'$.target') AS target,
                      json_extract(document,'$.notes') AS notes,
                      json_extract(document,'$.summary') AS summary,
                      json_extract(document,'$.baseline_run') AS baseline_run
               FROM loop_eval_runs""" + where + ' ORDER BY created_at DESC, id DESC LIMIT ?',
            [*args, limit],
        ).fetchall()
    items = []
    for r in rows:
        baseline_run = json.loads(r['baseline_run']) if r['baseline_run'] is not None else None
        items.append({
            'id': r['id'],
            'loop_id': r['loop_id'],
            'target': json.loads(r['target']) if r['target'] is not None else None,
            'notes': r['notes'] if r['notes'] is not None else '',
            'summary': json.loads(r['summary']) if r['summary'] is not None else None,
            'created_at': r['created_at'],
            **({'baseline_run': baseline_run} if baseline_run else {}),
        })
    return {'eval_runs': items, 'total': len(items)}


def read_eval_run(store, eval_run_id):
    with store.connection() as db:
        row = db.execute('SELECT document FROM loop_eval_runs WHERE id=?', (eval_run_id,)).fetchone()
    if row is None:
        raise Invalid('Unknown eval_run_id')
    return {'eval_run': json.loads(row['document'])}


_REPLAY_ALLOWLIST = {
    'read_capabilities', 'read_loop', 'list_loops',
    'read_run', 'read_task', 'read_timeline', 'read_timeline_data', 'list_timelines', 'compare_timelines',
    'edit_tasks', 'report_task', 'finish', 'defer_task', 'notify', 'send_event', 'append_timeline',
}


def _replay_tool_allowed(tool_name, args):
    if tool_name in _REPLAY_ALLOWLIST:
        return True
    action = (args or {}).get('action')
    if tool_name == 'observations' and action in (None, 'read', 'put_view'):
        return True
    if tool_name == 'resources' and action in (None, 'read'):
        return True
    if tool_name == 'control_run' and action in ('change_settings', 'register_session'):
        return True
    return False


def _prune_config_for_draft(config, document):
    if not isinstance(config, dict):
        return None
    pruned = copy.deepcopy(config)
    nodes = (document.get('loop_definition') or {}).get('nodes') or {}
    impls = document.get('implementations') or {}
    if isinstance(pruned.get('bindings'), dict):
        pruned['bindings'] = {
            nid: iid for nid, iid in pruned['bindings'].items()
            if nid in nodes and (iid is None or iid in options(impls.get(nid)))
        }
    if isinstance(pruned.get('implementations'), dict):
        clean_impls = {}
        for nid, entry in pruned['implementations'].items():
            if nid not in nodes or not isinstance(entry, dict):
                continue
            valid = {iid: cfg for iid, cfg in entry.items() if iid in options(impls.get(nid))}
            if valid:
                clean_impls[nid] = valid
        pruned['implementations'] = clean_impls
    if not (document.get('loop_definition') or {}).get('flow_agent'):
        pruned.pop('flow_agent', None)
    return pruned


def _load_target(store, draft_id=None, key=None, tmp_pkg_dir=None):
    if bool(draft_id) == bool(key):
        raise Invalid('Supply exactly one of draft_id or key')
    from loop_anything.packaging.configuration import apply, read as read_config
    if draft_id:
        draft = next((d for d in store.drafts() if d['id'] == draft_id), None)
        if draft is None:
            raise Invalid('Unknown draft_id')
        document = {
            'loop_definition': copy.deepcopy(draft['loop_definition']),
            'implementations': copy.deepcopy(draft['implementations']),
            'checks': copy.deepcopy(draft.get('checks', {})),
        }
        pkg_root = Path(tmp_pkg_dir)
        pkg_root.mkdir(parents=True, exist_ok=True)
        for rel, (content, executable) in decode_assets(draft.get('assets', [])).items():
            dest = pkg_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            if executable:
                dest.chmod(0o755)
        target_meta = {
            'kind': 'draft', 'draft_id': draft['id'], 'revision': draft['revision'],
            'loop_id': document['loop_definition']['id'], 'version': document['loop_definition'].get('version', ''),
            'name': document['loop_definition'].get('name') or document['loop_definition']['id'],
        }
        # Apply saved recipient config if an installed package version of this loop exists
        installed = [
            item for item in store.catalog()
            if item['loop_definition']['id'] == document['loop_definition']['id'] and item.get('package_key')
        ]
        config = None
        if installed:
            saved = read_config(store, installed[-1]['key'])
            if saved.get('config') is not None:
                config = _prune_config_for_draft(saved['config'], document)
    else:
        resolved = resolve_key(store, key)
        resolved_key = resolved['key']
        document, pkg_root = load_installed(store.filename, resolved_key)
        document = copy.deepcopy(document)
        saved = read_config(store, resolved_key)
        if saved.get('error'):
            raise Invalid(saved['error'])
        config = saved.get('config')
        target_meta = {
            'kind': 'installed', 'key': resolved_key,
            **({'resolved_from_alias': resolved['alias']} if resolved.get('alias') else {}),
            'loop_id': document['loop_definition']['id'], 'version': document['loop_definition'].get('version', ''),
            'name': document['loop_definition'].get('name') or document['loop_definition']['id'],
        }
    exec_doc = apply(document, config) if config else document
    agent_models.annotate(exec_doc, (config or {}).get('agent_models', {}), agent_models.DEFAULT_MODEL)
    impls = effective_implementations(exec_doc, pkg_root)
    if exec_doc['loop_definition'].get('flow_agent'):
        from loop_anything.runtime.flow_agent import NODE as FLOW_NODE, effective as effective_flow
        impls[FLOW_NODE] = {'options': {'default': effective_flow(exec_doc['loop_definition']['flow_agent'], pkg_root)}, 'default': 'default'}
    return exec_doc, impls, pkg_root, target_meta


def _compute_diff(baseline, candidate):
    b_out = baseline.get('outputs') or {}
    c_out = candidate.get('outputs') or {}
    out_diff = {}
    for k in sorted(set(b_out) | set(c_out)):
        if b_out.get(k) != c_out.get(k):
            out_diff[k] = {'before': b_out.get(k), 'after': c_out.get(k)}

    def _group_state(rows):
        grouped = {}
        for s in (rows or []):
            grouped.setdefault((s.get('type'), s.get('id')), []).append(s.get('value'))
        return grouped

    b_state = _group_state(baseline.get('state_updates'))
    c_state = _group_state(candidate.get('state_updates'))

    def _plan_sig(tasks):
        items = list(tasks or [])
        sibling_ids = {t.get('id') for t in items if isinstance(t.get('id'), str) and t.get('id')}

        def _refs_sibling(src):
            if not isinstance(src, dict):
                return False
            for r in ([src.get('record')] if 'record' in src else []) + (src.get('records') if isinstance(src.get('records'), list) else []):
                if isinstance(r, str) and any(r == sid or r.startswith(sid + '.') for sid in sibling_ids):
                    return True
            return False

        def _own_sort_key(t):
            static_inputs = {p: s for p, s in (t.get('inputs') or {}).items() if not _refs_sibling(s)} if isinstance(t.get('inputs'), dict) else {}
            return json.dumps({
                'ref': t.get('ref') or '',
                'node': t.get('node') or '',
                'round': t.get('round') or '',
                'implementation': t.get('implementation') or '',
                'parameters': t.get('parameters') or {},
                'inputs': static_inputs,
                'sibling_after_count': sum(1 for a in (t.get('after') or []) if a in sibling_ids),
            }, ensure_ascii=False, sort_keys=True)

        # Assign order-independent sibling aliases so swapping independent parallel tasks
        # does not produce false diffs while preserving exact dependency topology.
        ordered_items = sorted(items, key=_own_sort_key)
        id_to_alias = {}
        for idx, t in enumerate(ordered_items):
            tid = t.get('id')
            if isinstance(tid, str) and tid:
                id_to_alias[tid] = f"@planned:{t['ref']}" if t.get('ref') else f"@planned#{idx}({t.get('node') or ''})"
        ordered_ids = sorted(id_to_alias, key=len, reverse=True)

        def _rewrite_record_id(rec_id):
            if not isinstance(rec_id, str):
                return rec_id
            for tid in ordered_ids:
                if rec_id == tid:
                    return id_to_alias[tid]
                if rec_id.startswith(tid + '.'):
                    return id_to_alias[tid] + rec_id[len(tid):]
            return rec_id

        def _normalize_inputs(inputs):
            if not isinstance(inputs, dict):
                return inputs
            norm = {}
            for port, src in inputs.items():
                if isinstance(src, dict):
                    copy_src = copy.deepcopy(src)
                    if 'record' in copy_src:
                        copy_src['record'] = _rewrite_record_id(copy_src['record'])
                    if isinstance(copy_src.get('records'), list):
                        copy_src['records'] = [_rewrite_record_id(r) for r in copy_src['records']]
                    norm[port] = copy_src
                else:
                    norm[port] = src
            return norm

        normalized = []
        for t in items:
            entry = {}
            for k in ('node', 'ref', 'round', 'implementation', 'parameters'):
                if t.get(k):
                    entry[k] = t.get(k)
            if t.get('inputs'):
                entry['inputs'] = _normalize_inputs(t['inputs'])
            if t.get('after'):
                entry['after'] = sorted(id_to_alias.get(a, a) for a in t['after'])
            normalized.append(entry)
        normalized.sort(key=lambda e: json.dumps(e, ensure_ascii=False, sort_keys=True))
        return normalized

    def _file_sig(changes):
        return {
            c.get('path'): {'kind': c.get('kind'), 'after_sha256': c.get('after_sha256')}
            for c in (changes or [])
            if isinstance(c, dict) and c.get('path')
        }

    b_plan, c_plan = _plan_sig(baseline.get('planned_tasks')), _plan_sig(candidate.get('planned_tasks'))
    outputs_changed = bool(out_diff)
    state_changed = b_state != c_state
    planned_changed = b_plan != c_plan
    files_changed = isinstance(baseline, dict) and ('file_changes' in baseline) and (_file_sig(baseline.get('file_changes')) != _file_sig(candidate.get('file_changes')))
    return {
        'changed': outputs_changed or state_changed or planned_changed or files_changed,
        'outputs_changed': outputs_changed,
        'outputs_diff': out_diff,
        'state_changed': state_changed,
        'planned_tasks_changed': planned_changed,
        'files_changed': files_changed,
    }


def _evaluate_assertions(assertions_list, eval_subject):
    checks = []
    for chk in (assertions_list or []):
        try:
            ok = evaluate(chk['test'], eval_subject) is True
            detail = None
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            ok, detail = False, str(exc)
        checks.append({'message': chk['message'], 'passed': ok, **({'detail': detail} if detail else {})})
    return checks


def _run_single_replay(case_doc, target_doc, target_impls, pkg_root, *, node_override=None, implementation_id=None,
                       timeout=180, dry_run=False, shared_resource_rows=(), store_filename=None,
                       extra_paths=None, compare_baseline=None, compare_meta=None,
                       paired_input_snapshot=None, target_kind=None, command_override=None):
    started = time.monotonic()
    node_id = node_override or case_doc['node_id']
    bp = copy.deepcopy(target_doc['loop_definition'])
    from loop_anything.runtime.flow_agent import NODE as FLOW_NODE
    if node_id == FLOW_NODE:
        if not bp.get('flow_agent'):
            return _error_result(case_doc, node_id, 'Target Loop does not configure flow_agent', started, compare_baseline=compare_baseline, compare_meta=compare_meta)
    elif node_id not in bp.get('nodes', {}):
        return _error_result(case_doc, node_id, f'Node {node_id!r} not found in target Loop', started, compare_baseline=compare_baseline, compare_meta=compare_meta)

    impl_entry = target_impls.get(node_id)
    candidates = options(impl_entry)
    chosen_id = implementation_id or (impl_entry.get('default') if isinstance(impl_entry, dict) else None) or next(iter(candidates), None)
    if not chosen_id or chosen_id not in candidates:
        return _error_result(case_doc, node_id, f'No matching implementation for node {node_id!r}', started, compare_baseline=compare_baseline, compare_meta=compare_meta)
    config = copy.deepcopy(candidates[chosen_id])
    if config.get('kind') != 'agent':
        return _error_result(case_doc, node_id, f'Implementation {chosen_id!r} is kind={config.get("kind")!r}, not agent', started, compare_baseline=compare_baseline, compare_meta=compare_meta)

    original_executor = config.get('executor')
    was_remote = bool(original_executor)
    replay_mode = 'central_override' if (command_override is not None or was_remote) else 'local'
    remote_meta = {
        **({'original_executor': original_executor} if original_executor else {}),
    }
    # Offline replay never dispatches to remote executors.
    config.pop('executor', None)
    if command_override is not None:
        config['command'] = list(command_override)
        config.pop('resume_command', None)
        config.pop('agent_cli', None)
        config.pop('model_flag', None)
        config.pop('agent_model', None)
        config['terminal'] = False

    snap = case_doc['snapshot']
    try:
        with _temp_dir('loop-replay-') as tmpdir:
            tmp = Path(tmpdir)
            iso_store = Store(tmp / 'replay.sqlite3')
            pkg_digest = digest(bp)
            loop_key = 'replay-' + pkg_digest[:12]

            # Mirror package assets under <tmp>/packages/<pkg_digest> so packages.load_installed(),
            # packages.smoke(), packages.resolve_skill(), and Store.create() work natively for
            # handbook.path, node.skills[].path, and route.skill_path ($flow_agent).
            from loop_anything.capabilities import required_capabilities
            from loop_anything.packaging.packages import FORMAT, MANIFEST, file_hash, manifest_bytes
            iso_pkg_root = tmp / 'packages' / pkg_digest
            iso_pkg_root.mkdir(parents=True, exist_ok=True)
            files_manifest = {}
            if pkg_root and Path(pkg_root).is_dir():
                src_root = Path(pkg_root)
                for env_name in sorted(file_snapshots.RUNTIME_ENV_DIRS):
                    live_env = src_root / env_name
                    sb_env = iso_pkg_root / env_name
                    if live_env.is_dir() and not sb_env.exists() and not sb_env.is_symlink():
                        try:
                            sb_env.symlink_to(live_env.resolve())
                        except OSError:
                            pass
                for dirpath, dirnames, filenames in os.walk(src_root, followlinks=False):
                    cur = Path(dirpath)
                    dirnames[:] = [
                        d for d in sorted(dirnames)
                        if not (cur / d).is_symlink() and not file_snapshots._is_excluded_name(d)
                    ]
                    for fname in sorted(filenames):
                        src = cur / fname
                        if src.is_symlink() or file_snapshots._is_excluded_name(fname) or not src.is_file():
                            continue
                        rel = src.relative_to(src_root).as_posix()
                        if rel == MANIFEST:
                            continue
                        dest = iso_pkg_root / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dest)
                        data = dest.read_bytes()
                        files_manifest[rel] = {
                            'size': len(data),
                            'sha256': file_hash(data),
                            'executable': bool(os.access(dest, os.X_OK)),
                        }

            # Prepare isolated file sandbox (restoring historical snapshot or live fallback) and path remappers
            target_node = bp.get('nodes', {}).get(node_id, {})
            pkg_root_resolved = Path(pkg_root).resolve() if pkg_root else None
            raw_cwd = config.get('cwd')
            cwd_in_pkg = False
            if raw_cwd and pkg_root_resolved:
                try:
                    rel_cwd = Path(raw_cwd).resolve().relative_to(pkg_root_resolved)
                    config['cwd'] = str(iso_pkg_root / rel_cwd)
                    cwd_in_pkg = True
                except (ValueError, OSError):
                    cwd_in_pkg = False
            live_cwd = None if cwd_in_pkg else raw_cwd
            node_res_ids = set(target_node.get('resources') or [])
            target_res_docs = []
            for sr_id, _sr_rev, _sr_at, sr_doc_raw in shared_resource_rows:
                if sr_id in node_res_ids:
                    sr_doc = json.loads(sr_doc_raw)
                    sr_doc['id'] = sr_id
                    target_res_docs.append(sr_doc)

            raw_captured = snap.get('files') if isinstance(snap.get('files'), dict) else None
            captured_files = (
                raw_captured
                if (raw_captured and (raw_captured.get('roots') or raw_captured.get('files')))
                else None
            )
            paired_input_files = (
                paired_input_snapshot
                if (not captured_files and isinstance(paired_input_snapshot, dict) and (paired_input_snapshot.get('roots') or paired_input_snapshot.get('files')))
                else (
                    compare_baseline.get('input_files_snapshot')
                    if (not captured_files and isinstance(compare_baseline, dict) and isinstance(compare_baseline.get('input_files_snapshot'), dict))
                    else None
                )
            )
            seed_files = captured_files or paired_input_files
            used_live_supplement = False
            if seed_files:
                effective_files = copy.deepcopy(seed_files)
                if paired_input_files and not captured_files:
                    effective_files['source'] = 'paired_baseline'
                # Ensure any extra_paths or newly-added target cwd/resources are also isolated inside sandbox
                covered_roots = [Path(r.get('resolved_path') or r['path']) for r in effective_files.get('roots') or [] if r.get('path')]
                covered_files = {Path(f.get('resolved_path') or f['path']) for f in effective_files.get('files') or [] if f.get('path')}
                def _is_covered(raw_p):
                    try:
                        rp = Path(raw_p).resolve()
                    except OSError:
                        return True
                    if rp in covered_files:
                        return True
                    return any(rp == cr or file_snapshots._is_inside(rp, cr) for cr in covered_roots)
                uncovered_cwd = live_cwd if (live_cwd and not _is_covered(live_cwd)) else None
                uncovered_res = [
                    r for r in target_res_docs
                    if (r.get('location_kind') == 'path' and r.get('location') and not _is_covered(r['location']))
                    or (r.get('skill_kind') == 'path' and r.get('skill') and not _is_covered(r['skill']))
                ]
                if extra_paths or uncovered_cwd or uncovered_res:
                    supp = file_snapshots.capture_live_snapshot(
                        store_filename, cwd=uncovered_cwd, shared_resources=uncovered_res,
                        extra_paths=extra_paths or (), source='live_supplement',
                    )
                    effective_files = file_snapshots.merge_snapshots(effective_files, supp)
                    used_live_supplement = bool(supp.get('roots') or supp.get('files'))
            else:
                effective_files = file_snapshots.capture_live_snapshot(
                    store_filename, cwd=live_cwd, shared_resources=target_res_docs,
                    context_values=[
                        snap.get('entries'), snap.get('work_state'), snap.get('work_results'),
                        (snap.get('task') or {}).get('resolved_inputs'), snap.get('run_inputs'),
                    ],
                    extra_paths=extra_paths or (), source='live_fallback',
                )
            has_effective_files = bool(effective_files and (effective_files.get('roots') or effective_files.get('files')))
            reusable_input_snapshot = (
                copy.deepcopy(effective_files)
                if (has_effective_files and (not captured_files or used_live_supplement))
                else None
            )
            iso_pkg_resolved = str(iso_pkg_root.resolve())
            pkg_fwd_rules = []
            if target_kind == 'installed' and pkg_root_resolved and pkg_root_resolved.is_dir():
                pkg_fwd_rules.append((str(pkg_root_resolved), iso_pkg_resolved, 'dir'))
                if str(pkg_root) != str(pkg_root_resolved):
                    pkg_fwd_rules.append((str(pkg_root), iso_pkg_resolved, 'dir'))
            pkg_rev_rules = [(iso_pkg_resolved, '@package', 'dir')]
            if str(iso_pkg_root) != iso_pkg_resolved:
                pkg_rev_rules.append((str(iso_pkg_root), '@package', 'dir'))
            sandbox_info = file_snapshots.materialize_sandbox(
                store_filename, effective_files, tmp / 'fs',
                extra_forward_rules=pkg_fwd_rules, extra_reverse_rules=pkg_rev_rules,
            )
            if config.get('command'):
                pre_argv = agent_models.launch_command(config['command'], config.get('agent_model'), config=config)
                file_snapshots.overlay_candidate_code(
                    store_filename, sandbox_info,
                    argv=pre_argv, raw_cwd=live_cwd,
                    baseline_file_changes=(case_doc.get('baseline') or {}).get('file_changes'),
                )
            fwd = sandbox_info['forward']
            rev = sandbox_info['reverse']
            if fwd is not None and not cwd_in_pkg and config.get('cwd'):
                config['cwd'] = fwd(config['cwd'])

            # Strip builtin $flow_agent from loop_definitions implementations; Store.create
            # materializes it from loop_definition['flow_agent'] with package_root.
            stored_impls = {k: v for k, v in target_impls.items() if k != FLOW_NODE}
            needed = sorted(set(bp.get('requires', [])) | set(required_capabilities(bp, stored_impls)))
            pkg_doc = {
                'format': FORMAT,
                'loop_definition': bp,
                'implementations': stored_impls,
                'files': files_manifest,
            }
            if needed:
                pkg_doc['requires'] = needed
            (iso_pkg_root / MANIFEST).write_bytes(manifest_bytes(pkg_doc))
            pkg_before_state = file_snapshots.capture_directory_state(iso_pkg_root)
            with iso_store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('INSERT INTO loop_definitions VALUES (?,?,?,?)',
                           (loop_key, pkg_digest, json.dumps(bp, ensure_ascii=False), json.dumps(stored_impls, ensure_ascii=False)))
                db.execute('INSERT INTO loop_packages(key, digest, root, document) VALUES (?,?,?,?)',
                           (loop_key, pkg_digest, str(iso_pkg_root), json.dumps(pkg_doc, ensure_ascii=False)))
                for sr_id, sr_rev, sr_at, sr_doc_raw in shared_resource_rows:
                    if fwd is not None:
                        sr_doc = json.loads(sr_doc_raw)
                        for fld in ('location', 'skill'):
                            if sr_doc.get(fld + '_kind') == 'path' and isinstance(sr_doc.get(fld), str):
                                sr_doc[fld] = fwd(sr_doc[fld])
                        sr_doc_raw = json.dumps(sr_doc, ensure_ascii=False)
                    db.execute('INSERT OR REPLACE INTO shared_resources VALUES (?,?,?,?)', (sr_id, sr_rev, sr_at, sr_doc_raw))
                db.commit()

            # Seed frozen Timeline, entries, state, results, and observations (remapped into sandbox when active)
            with iso_store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                tl_info = file_snapshots.remap_value(snap.get('timeline') or {}, fwd)
                tl = timelines.create(
                    db,
                    objective=tl_info.get('objective', ''),
                    constraints=tl_info.get('constraints', ''),
                    title=tl_info.get('title') or case_doc['name'],
                    tags=tl_info.get('tags') or [],
                )
                tl_id = tl['id']
                used_keys = set()
                for idx, entry in enumerate(snap.get('entries') or [], start=1):
                    edoc = file_snapshots.remap_value(entry, fwd)
                    edoc['sequence'] = idx
                    ekey = edoc.get('key') or f'replay-entry-{idx}'
                    if ekey in used_keys:
                        ekey = f'{ekey}-{idx}'
                    used_keys.add(ekey)
                    edoc['key'] = ekey
                    db.execute(
                        'INSERT OR REPLACE INTO work_entries(timeline_id, key, sequence, document) VALUES (?,?,?,?)',
                        (tl_id, ekey, idx, json.dumps(edoc, ensure_ascii=False)),
                    )
                for sdoc in (snap.get('work_state') or []):
                    rsdoc = file_snapshots.remap_value(sdoc, fwd)
                    db.execute('INSERT OR REPLACE INTO work_state VALUES (?,?,?,?,?)',
                               (tl_id, rsdoc['type'], rsdoc['id'], rsdoc.get('revision', 1), json.dumps(rsdoc, ensure_ascii=False)))
                for rdoc in (snap.get('work_results') or []):
                    rrdoc = file_snapshots.remap_value(rdoc, fwd)
                    db.execute('INSERT OR REPLACE INTO work_results VALUES (?,?,?,?)',
                               (tl_id, rrdoc['id'], rrdoc.get('revision', 1), json.dumps(rrdoc, ensure_ascii=False)))
                for obs in (snap.get('observations') or []):
                    robs = file_snapshots.remap_value(obs['document'], fwd)
                    db.execute('INSERT OR REPLACE INTO observation_views VALUES (?,?,?,?,?)',
                               ('replay-source', obs['name'], tl_id, 1, json.dumps(robs, ensure_ascii=False)))
                db.commit()

            # Filter historical bindings to nodes/candidates still valid in target Loop
            valid_bindings = {
                nid: iid for nid, iid in (snap.get('bindings') or {}).items()
                if nid in bp.get('nodes', {}) and (iid is None or iid in options(stored_impls.get(nid)))
            }
            if node_id != FLOW_NODE:
                valid_bindings[node_id] = chosen_id

            # Create synthetic isolated Run & target execution (zero hooks, workspace notifications only)
            run = iso_store.create(
                loop_key,
                tl_info.get('title') or case_doc['name'],
                inputs=file_snapshots.remap_value(snap.get('run_inputs') or {}, fwd),
                bindings=valid_bindings,
                authorization=tl_info.get('constraints', ''),
                timeline_id=tl_id,
                notification_route='workspace',
            )
            run_id = run['id']
            task_snap = file_snapshots.remap_value(snap['task'], fwd)
            task_spec = copy.deepcopy(task_snap['spec'])
            task_spec['node'] = node_id
            for dep_key in ('after', 'after_refs', 'after_work'):
                task_spec.pop(dep_key, None)
            task_spec['id'] = task_snap['id']
            task_spec['implementation'] = chosen_id
            resolved_inputs = copy.deepcopy(task_snap.get('resolved_inputs') or {})
            if target_node and not target_node.get('builtin'):
                bound_inputs = {}
                for port in target_node.get('inputs', {}):
                    if port in resolved_inputs:
                        bound_inputs[port] = {'literal': resolved_inputs[port]}
                    elif port in (task_spec.get('inputs') or {}):
                        bound_inputs[port] = task_spec['inputs'][port]
                task_spec['inputs'] = bound_inputs
                outs = dict(task_spec.get('outputs') or {})
                for port in target_node.get('outputs', {}):
                    outs.setdefault(port, {'id': f"{task_spec['id']}.{port}"})
                task_spec['outputs'] = {k: v for k, v in outs.items() if k in target_node.get('outputs', {})}

            origin = copy.deepcopy(task_snap.get('origin') or {'replay': True})
            if node_id == FLOW_NODE or origin.get('flow_agent'):
                origin['routing_package'] = loop_key
                fa = origin.get('flow_agent') or {}
                src_node = bp.get('nodes', {}).get(fa.get('source_node', ''), {})
                matched_route = next((r for r in (src_node.get('routes') or []) if r.get('id') == fa.get('route_id')), None)
                if matched_route and matched_route.get('skill_path'):
                    origin['routing_skill'] = matched_route['skill_path']
                elif matched_route and 'routing_skill' in origin and not matched_route.get('skill_path'):
                    origin.pop('routing_skill', None)

            from types import SimpleNamespace
            from loop_anything.runtime.timeline_runtime import TimelineRuntime
            iso_runtime = TimelineRuntime(SimpleNamespace(store=iso_store))
            with iso_store.edit(run_id) as current:
                current['settings']['hooks'] = []
                current['settings']['notification_route'] = 'workspace'
                current['tasks'] = {}
                current['executions'] = []
                task_obj = add_task(current, task_spec, origin)
                task_obj['status'] = 'executing'
                sources = {p: {'literal': v} for p, v in resolved_inputs.items()}
                execution = iso_runtime.new_execution(current, task_obj, config, resolved_inputs, sources)
                execution['parameters'] = copy.deepcopy(task_snap.get('parameters') or execution.get('parameters') or {})
                execution['record_refs'] = copy.deepcopy(task_snap.get('record_refs') or {})
                execution['started_at'] = time.time()
                exec_id = execution['id']
                token = execution['token']
                acquire_in_run(current, 'background', token, exec_id)
                current['status'] = 'running'

            from loop_anything.interfaces.platform_tools import PlatformTools
            iso_tools = PlatformTools(iso_store)
            workspace_id = iso_store.workspace_id()

            class _ReplayHandler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def _send(self, payload, status=200):
                    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    if self.path == '/api/health':
                        self._send({'ok': True, 'replay': True})
                    elif self.path == '/api/platform':
                        self._send({'workspace_id': workspace_id, 'replay': True})
                    elif self.path == '/api/tools':
                        self._send({'ok': True, 'tools': iso_tools.definitions(), 'instructions': iso_tools.instructions})
                    else:
                        self._send({'ok': False, 'error': {'code': 'not_found', 'message': 'Not found'}}, 404)

                def do_POST(self):
                    if self.path != '/api/tools':
                        self._send({'ok': False, 'error': {'code': 'not_found', 'message': 'Not found'}}, 404)
                        return
                    try:
                        length = int(self.headers.get('Content-Length', '0'))
                        req = json.loads(self.rfile.read(length).decode('utf-8'))
                    except Exception:
                        self._send({'ok': False, 'error': {'code': 'invalid_request', 'message': 'Invalid JSON body'}}, 400)
                        return
                    if not isinstance(req, dict):
                        self._send({'ok': False, 'error': {'code': 'invalid_request', 'message': 'Request body must be a JSON object'}}, 400)
                        return
                    tool_name = req.get('tool')
                    tool_args = req.get('arguments') if isinstance(req.get('arguments'), dict) else {}
                    if not _replay_tool_allowed(tool_name, tool_args):
                        self._send({'ok': False, 'error': {'code': 'invalid_request', 'message': f'{tool_name} is disabled in isolated offline replay'}}, 400)
                        return
                    res = iso_tools.respond(tool_name, tool_args)
                    res['workspace_id'] = workspace_id
                    self._send(res, 200 if res.get('ok') else 400)

            snapshot_run = iso_store.get(run_id)
            exec_snap = snapshot_run['executions'][0]
            from loop_anything.runtime.task_scope import owner_for
            scope_task = (owner_for(snapshot_run, token) or {}).get('scope_task')

            if dry_run:
                ctx = task_context(iso_store, snapshot_run, exec_snap, 'http://127.0.0.1:0', scope_task)
                template = DEFAULTS['routing' if ctx.get('flow_trigger') else 'task']
                rendered = mask_prompt(process_prompt(config, ctx, config.get('prompt', template)), token)
                return {
                    'case_id': case_doc['id'],
                    'case_name': case_doc['name'],
                    'node_id': node_id,
                    'implementation_id': chosen_id,
                    'replay_mode': replay_mode,
                    **remote_meta,
                    'dry_run': True,
                    'passed': True,
                    'prompt': rendered,
                    'context_summary': {
                        'state_count': len(snap.get('work_state') or []),
                        'result_count': len(snap.get('work_results') or []),
                        'entry_count': len(snap.get('entries') or []),
                        'input_keys': sorted((task_snap.get('resolved_inputs') or {}).keys()),
                    },
                    'baseline': case_doc['baseline'],
                    'sandbox': sandbox_info['summary'],
                    'elapsed_seconds': round(time.monotonic() - started, 3),
                }

            if not config.get('command'):
                if original_executor:
                    msg = f'Node {node_id!r} ({chosen_id}) uses remote executor {original_executor!r} and has no local command; supply local_command or agent_command to replay centrally, or use dry_run=true'
                else:
                    msg = f'Node {node_id!r} ({chosen_id}) has no automatic Agent command configured; use dry_run=true to inspect prompt'
                return _error_result(case_doc, node_id, msg, started, compare_baseline=compare_baseline, compare_meta=compare_meta, replay_mode=replay_mode, remote_meta=remote_meta)

            if config.get('cwd'):
                try:
                    cwd_exists = Path(config['cwd']).is_dir()
                except OSError:
                    cwd_exists = False
                if not cwd_exists and (was_remote or command_override is not None):
                    fallback_cwd = tmp / 'central_cwd'
                    fallback_cwd.mkdir(parents=True, exist_ok=True)
                    config['cwd'] = str(fallback_cwd)
                    sandbox_info['summary'].setdefault('warnings', []).append(
                        f'Remote cwd {raw_cwd!r} is not accessible on this host; ran central replay in an isolated directory'
                    )

            argv = agent_models.launch_command(config['command'], config.get('agent_model'), config=config)
            if fwd is not None:
                argv = [fwd(arg) if isinstance(arg, str) else arg for arg in argv]
            if (was_remote or command_override is not None) and not _is_command_runnable_locally(argv, cwd=config.get('cwd')):
                return _error_result(
                    case_doc, node_id,
                    f'Command {argv[0]!r} is not runnable on this host; supply local_command or agent_command to replay centrally, or use dry_run=true',
                    started, compare_baseline=compare_baseline, compare_meta=compare_meta,
                    replay_mode=replay_mode, remote_meta=remote_meta,
                )

            httpd = ThreadingHTTPServer(('127.0.0.1', 0), _ReplayHandler)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
            thread.start()
            isolated_url = f'http://127.0.0.1:{httpd.server_port}'
            cmd_error = None
            returncode = None
            stderr_tail = ''
            try:
                ctx = task_context(iso_store, snapshot_run, exec_snap, isolated_url, scope_task)
                template = DEFAULTS['routing' if ctx.get('flow_trigger') else 'task']
                request_text = process_prompt(config, ctx, config.get('prompt', template))
                needs_session = bool(config.get('terminal')) or any(
                    any(ph in str(arg) for ph in ('{{prompt}}', '{{prompt_file}}', '{{session_id}}'))
                    for arg in argv
                )
                session = None
                if needs_session:
                    from loop_anything.runtime.process_session import ProcessSession
                    session = ProcessSession(exec_id, config, secrets=(token,))
                    def _replay_session_state():
                        cur = iso_store.get(run_id)
                        return 'finished' if owner_for(cur, token) is None else None
                    session.check = _replay_session_state
                proc = run_command(
                    argv, request_text, min(timeout, config.get('timeout', timeout)),
                    config.get('cwd'), session=session, context=ctx,
                    env_overrides={'LOOP_ANYTHING_SPACES': str(tmp / 'spaces.json')},
                    routing_ledger=tmp / 'spaces.routing.sqlite3',
                )
                returncode = proc.returncode
                if proc.returncode:
                    raw_err = proc.stdout if config.get('terminal') else proc.stderr
                    stderr_tail = (raw_err or '').replace(token, '[REDACTED]')[-1500:]
                    cmd_error = f'Agent exited with code {proc.returncode}'
            except Exception as exc:
                cmd_error = str(exc).replace(token, '[REDACTED]')
            finally:
                httpd.shutdown()
                thread.join(timeout=5)
                httpd.server_close()

            after_run = iso_store.get(run_id)
            after_exec = after_run['executions'][0]
            after_task = after_run['tasks'][task_obj['id']]
            with iso_store.connection() as db:
                new_states = []
                for r in db.execute('SELECT document FROM work_state WHERE timeline_id=? ORDER BY rowid ASC', (tl_id,)).fetchall():
                    sd = json.loads(r['document'])
                    if sd.get('run_id') == run_id and sd.get('task_id') == task_obj['id']:
                        new_states.append({
                            'type': sd.get('type'), 'id': sd.get('id'), 'revision': sd.get('revision'),
                            'value': sd.get('value'), 'refs': sd.get('refs', []),
                        })

            new_planned = [
                _compact_task(t) for t in sorted(after_run['tasks'].values(), key=lambda x: (x.get('created_at') or 0, x['id']))
                if t['id'] != task_obj['id'] and t.get('status') != 'cancelled'
            ]
            recorded_notices = [
                {'message': n.get('message'), 'route': n.get('route'), 'reply': bool(n.get('reply'))}
                for n in after_run.get('notifications', [])
            ]
            sandbox_changes = file_snapshots.diff_sandbox_vs_snapshot(store_filename, sandbox_info)
            pkg_changes = file_snapshots.diff_directory_vs_state(
                iso_pkg_root, pkg_before_state, logical_prefix='@package', reverse=rev,
            )
            file_changes = sorted([*sandbox_changes, *pkg_changes], key=lambda c: c['path'])
            norm_outputs = file_snapshots.remap_value(after_exec.get('outputs') or {}, rev)
            norm_states = file_snapshots.remap_value(new_states, rev)
            norm_planned = file_snapshots.remap_value(new_planned, rev)
            norm_notices = file_snapshots.remap_value(recorded_notices, rev)
            norm_stderr = rev(stderr_tail) if (rev and stderr_tail) else stderr_tail
            finished_cleanly = owner_for(after_run, token) is None
            task_completed = (after_exec.get('status') == 'completed' or after_task.get('status') == 'completed')
            if cmd_error is None and not finished_cleanly:
                cmd_error = 'Agent exited without calling finish'
            contract_valid = (cmd_error is None) and task_completed and finished_cleanly
            candidate = {
                'status': after_exec.get('status') or after_task.get('status'),
                'lifecycle_state': after_exec.get('lifecycle_state'),
                'outputs': norm_outputs,
                'state_updates': norm_states,
                'planned_tasks': norm_planned,
                'file_changes': file_changes,
                'notifications': norm_notices,
                'finished': finished_cleanly,
                'contract_valid': contract_valid,
                'returncode': returncode,
                **({'error': cmd_error} if cmd_error else {}),
                **({'stderr_tail': norm_stderr} if norm_stderr else {}),
            }
            historical_baseline = case_doc['baseline']
            if compare_meta:
                if compare_baseline and compare_baseline.get('candidate') is not None:
                    active_baseline = compare_baseline['candidate']
                    comparison_mode = 'eval_run'
                else:
                    active_baseline = historical_baseline
                    comparison_mode = 'eval_run_missing'
            else:
                active_baseline = historical_baseline
                comparison_mode = 'historical'
            diff = _compute_diff(active_baseline, candidate)
            historical_diff = diff if active_baseline is historical_baseline else _compute_diff(historical_baseline, candidate)
            eval_subject = {
                'baseline': historical_baseline,
                'historical_baseline': historical_baseline,
                'candidate': candidate,
                'diff': historical_diff,
                'ab_baseline': active_baseline,
                'ab_diff': diff,
                'contract_valid': contract_valid,
            }
            current_assertions = copy.deepcopy(case_doc.get('assertions') or [])
            checks = _evaluate_assertions(current_assertions, eval_subject)
            passed = contract_valid and all(c['passed'] for c in checks)
            extra_ab = {}
            if reusable_input_snapshot is not None:
                extra_ab['_reusable_input_snapshot'] = reusable_input_snapshot
            if compare_meta:
                extra_ab['historical_baseline'] = historical_baseline
                if compare_baseline is None:
                    extra_ab['baseline_passed'] = None
                    extra_ab['regression'] = 'new_case'
                else:
                    recorded_base_ok = bool(compare_baseline.get('passed'))
                    effective_base_ok = recorded_base_ok
                    assertions_changed = False
                    if compare_baseline.get('candidate') is not None:
                        prev_spec = compare_baseline.get('assertions_spec')
                        spec_differs = (prev_spec is not None and prev_spec != current_assertions)
                        if prev_spec is None or spec_differs:
                            base_cand = compare_baseline['candidate']
                            base_valid = bool(base_cand.get('contract_valid', not base_cand.get('error') and base_cand.get('finished')))
                            base_subj = {
                                'baseline': historical_baseline,
                                'historical_baseline': historical_baseline,
                                'candidate': base_cand,
                                'diff': _compute_diff(historical_baseline, base_cand),
                                'contract_valid': base_valid,
                            }
                            base_checks = _evaluate_assertions(current_assertions, base_subj)
                            effective_base_ok = base_valid and all(c['passed'] for c in base_checks)
                            assertions_changed = spec_differs or (effective_base_ok != recorded_base_ok)
                    extra_ab['baseline_passed'] = effective_base_ok
                    if assertions_changed:
                        extra_ab['baseline_recorded_passed'] = recorded_base_ok
                        extra_ab['assertions_changed'] = True
                    base_in_dig = ((compare_baseline.get('sandbox') or {}).get('input_digest') or '') if isinstance(compare_baseline, dict) else ''
                    curr_in_dig = (sandbox_info.get('summary') or {}).get('input_digest') or ''
                    if base_in_dig and curr_in_dig and base_in_dig != curr_in_dig:
                        extra_ab['inputs_changed'] = True
                    extra_ab['regression'] = ('still_pass' if passed else 'regressed') if effective_base_ok else ('fixed' if passed else 'still_fail')
            return {
                'case_id': case_doc['id'],
                'case_name': case_doc['name'],
                'node_id': node_id,
                'implementation_id': chosen_id,
                'replay_mode': replay_mode,
                **remote_meta,
                'dry_run': False,
                'passed': passed,
                'error': cmd_error,
                'comparison_mode': comparison_mode,
                'baseline': active_baseline,
                'candidate': candidate,
                'diff': diff,
                'assertions': checks,
                'assertions_spec': current_assertions,
                'sandbox': sandbox_info['summary'],
                'elapsed_seconds': round(time.monotonic() - started, 3),
                **extra_ab,
            }
    except Invalid as exc:
        return _error_result(case_doc, node_id, str(exc), started, compare_baseline=compare_baseline, compare_meta=compare_meta, replay_mode=replay_mode, remote_meta=remote_meta)


def _error_result(case_doc, node_id, message, started, *, compare_baseline=None, compare_meta=None, replay_mode='local', remote_meta=None):
    historical = case_doc.get('baseline', {})
    current_assertions = copy.deepcopy(case_doc.get('assertions') or [])
    extra = {}
    baseline = historical
    comparison_mode = 'historical'
    if compare_meta:
        extra['historical_baseline'] = historical
        if compare_baseline is None:
            extra['baseline_passed'] = None
            extra['regression'] = 'new_case'
            comparison_mode = 'eval_run_missing'
        else:
            recorded_base_ok = bool(compare_baseline.get('passed'))
            base_ok = recorded_base_ok
            assertions_changed = False
            if compare_baseline.get('candidate') is not None:
                baseline = compare_baseline['candidate']
                comparison_mode = 'eval_run'
                prev_spec = compare_baseline.get('assertions_spec')
                spec_differs = (prev_spec is not None and prev_spec != current_assertions)
                if prev_spec is None or spec_differs:
                    base_cand = compare_baseline['candidate']
                    base_valid = bool(base_cand.get('contract_valid', not base_cand.get('error') and base_cand.get('finished')))
                    base_subj = {
                        'baseline': historical,
                        'historical_baseline': historical,
                        'candidate': base_cand,
                        'diff': _compute_diff(historical, base_cand),
                        'contract_valid': base_valid,
                    }
                    base_checks = _evaluate_assertions(current_assertions, base_subj)
                    base_ok = base_valid and all(c['passed'] for c in base_checks)
                    assertions_changed = spec_differs or (base_ok != recorded_base_ok)
            else:
                comparison_mode = 'eval_run_missing'
            extra['baseline_passed'] = base_ok
            if assertions_changed:
                extra['baseline_recorded_passed'] = recorded_base_ok
                extra['assertions_changed'] = True
            extra['regression'] = 'regressed' if base_ok else 'still_fail'
    return {
        'case_id': case_doc['id'],
        'case_name': case_doc['name'],
        'node_id': node_id,
        'replay_mode': replay_mode,
        **(remote_meta or {}),
        'passed': False,
        'error': message,
        'comparison_mode': comparison_mode,
        'baseline': baseline,
        'candidate': None,
        'diff': {'changed': False, 'outputs_changed': False, 'outputs_diff': {}, 'state_changed': False, 'planned_tasks_changed': False, 'files_changed': False},
        'assertions': [],
        'assertions_spec': current_assertions,
        'elapsed_seconds': round(time.monotonic() - started, 3),
        **extra,
    }


def replay(store, *, draft_id=None, key=None, case_id=None, case_ids=None, loop_id=None, node_id=None,
           tag=None, source_run_id=None, task_id=None, execution_id=None, implementation_id=None,
           baseline_eval_run_id=None, extra_paths=None, local_command=None, agent_command=None,
           timeout=180, dry_run=False, save_run=True, notes=''):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise Invalid('timeout must be positive and finite')
    clean_extra_paths = _validate_extra_paths(extra_paths)
    command_override = _validate_command_override(local_command, agent_command)

    baseline_run_meta = None
    baseline_by_case = {}
    paired_input_by_case = {}
    if baseline_eval_run_id:
        base_doc = read_eval_run(store, baseline_eval_run_id)['eval_run']
        baseline_run_meta = {
            'eval_run_id': base_doc['id'],
            'loop_id': base_doc.get('loop_id'),
            'target': base_doc.get('target'),
            'notes': base_doc.get('notes', ''),
            'created_at': base_doc.get('created_at'),
        }
        baseline_by_case = {r['case_id']: r for r in (base_doc.get('results') or []) if r.get('case_id')}
        for cid in baseline_by_case:
            snap_doc = file_snapshots.read_eval_input_snapshot(store, baseline_eval_run_id, cid)
            if isinstance(snap_doc, dict):
                paired_input_by_case[cid] = snap_doc

    with _temp_dir('loop-replay-pkg-') as pkg_dir:
        target_doc, target_impls, pkg_root, target_meta = _load_target(store, draft_id=draft_id, key=key, tmp_pkg_dir=pkg_dir)
        target_loop_id = target_meta['loop_id']

        cases = []
        if source_run_id:
            if not task_id:
                raise Invalid('source_run_id requires task_id')
            cases = [_extract_case_document(store, source_run_id, task_id, execution_id=execution_id, extra_paths=clean_extra_paths)]
        elif case_id:
            cases = [read_case(store, case_id)['case']]
        elif case_ids:
            cases = [read_case(store, cid)['case'] for cid in case_ids]
        else:
            query_loop = loop_id or target_loop_id
            filters, params = ['loop_id=?'], [query_loop]
            if node_id:
                filters.append('node_id=?')
                params.append(node_id)
            if tag:
                filters.append("EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(document,'$.tags'),'[]')) WHERE value=?)")
                params.append(tag.strip())
            with store.connection() as db:
                rows = db.execute(
                    'SELECT document FROM loop_eval_cases WHERE ' + ' AND '.join(filters) + ' ORDER BY updated_at DESC, id DESC',
                    params,
                ).fetchall()
            cases = [json.loads(r['document']) for r in rows]

        if not cases:
            raise Invalid('No matching eval cases found; capture a historical Task first or supply source_run_id + task_id')

        with store.connection() as db:
            shared_resource_rows = [
                (r['id'], r['revision'], r['updated_at'], r['document'])
                for r in db.execute('SELECT id, revision, updated_at, document FROM shared_resources').fetchall()
            ]

        results = [
            _run_single_replay(
                case_doc, target_doc, target_impls, pkg_root,
                node_override=node_id if (source_run_id or case_id) else None,
                implementation_id=implementation_id,
                timeout=timeout,
                dry_run=dry_run,
                shared_resource_rows=shared_resource_rows,
                store_filename=store.filename,
                extra_paths=clean_extra_paths,
                compare_baseline=baseline_by_case.get(case_doc['id']) if baseline_run_meta else None,
                compare_meta=baseline_run_meta,
                paired_input_snapshot=paired_input_by_case.get(case_doc['id']) if baseline_run_meta else None,
                target_kind=target_meta.get('kind'),
                command_override=command_override,
            )
            for case_doc in cases
        ]

    reusable_snaps = {}
    for r in results:
        snap_doc = r.pop('_reusable_input_snapshot', None)
        if snap_doc is not None and r.get('case_id'):
            reusable_snaps[r['case_id']] = snap_doc

    passed_count = sum(1 for r in results if r.get('passed'))
    changed_count = sum(1 for r in results if (r.get('diff') or {}).get('changed'))
    summary = {
        'total': len(results),
        'passed': passed_count,
        'failed': len(results) - passed_count,
        'changed': changed_count,
        'dry_run': bool(dry_run),
    }
    if baseline_run_meta and not dry_run:
        assertions_changed_count = sum(1 for r in results if r.get('assertions_changed'))
        inputs_changed_count = sum(1 for r in results if r.get('inputs_changed'))
        summary.update({
            'baseline_eval_run_id': baseline_run_meta['eval_run_id'],
            'fixed': sum(1 for r in results if r.get('regression') == 'fixed'),
            'regressed': sum(1 for r in results if r.get('regression') == 'regressed'),
            'still_pass': sum(1 for r in results if r.get('regression') == 'still_pass'),
            'still_fail': sum(1 for r in results if r.get('regression') == 'still_fail'),
            'unmatched': sum(1 for r in results if r.get('regression') == 'new_case'),
            **({'assertions_changed': assertions_changed_count} if assertions_changed_count else {}),
            **({'inputs_changed': inputs_changed_count} if inputs_changed_count else {}),
        })
    eval_run_id = None
    if save_run and not dry_run and not source_run_id:
        eval_run_id = uid('evalrun')
        record = {
            'id': eval_run_id,
            'loop_id': target_loop_id,
            'target': target_meta,
            'notes': (notes or '').strip(),
            'summary': summary,
            'results': results,
            'created_at': time.time(),
            **({'baseline_run': baseline_run_meta} if baseline_run_meta else {}),
        }
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                'INSERT INTO loop_eval_runs VALUES (?,?,?,?)',
                (eval_run_id, target_loop_id, record['created_at'], json.dumps(record, ensure_ascii=False)),
            )
            db.commit()
        for cid, snap_doc in reusable_snaps.items():
            file_snapshots.save_eval_input_snapshot(store, eval_run_id, cid, snap_doc)

    return {
        'passed': summary['failed'] == 0,
        'eval_run_id': eval_run_id,
        'target': target_meta,
        **({'baseline_run': baseline_run_meta} if baseline_run_meta else {}),
        'summary': summary,
        'results': results,
        'isolated': True,
        'limitations': [
            'Only the selected local Agent decision node runs in an isolated throwaway platform store with snapshotted local workspace/resource files remapped into a temporary sandbox; downstream tasks, child Loops, and platform notifications are intercepted and never executed, while network calls or hardcoded paths outside snapshotted directories remain governed by your local runtime environment.',
        ],
    }
