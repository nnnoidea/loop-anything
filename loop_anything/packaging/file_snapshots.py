"""Content-addressed local small-file snapshots and deterministic replay sandbox remapping."""
import copy
import difflib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import tempfile
import time

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_FILES_PER_ROOT = 2000
MAX_TOTAL_FILES = 4000
MAX_DIFF_BYTES = 256 * 1024
MAX_DIFF_CHARS = 4000
MAX_PASSTHROUGH_FILES = 5000
MAX_PASSTHROUGH_COPY_FILE_BYTES = 64 * 1024 * 1024
MAX_PASSTHROUGH_COPY_TOTAL_BYTES = 128 * 1024 * 1024

RUNTIME_ENV_DIRS = {'.venv', 'venv', 'node_modules', '.tox', '.nox'}
CODE_EXTENSIONS = {
    '.py', '.sh', '.bash', '.zsh', '.js', '.mjs', '.cjs', '.ts', '.mts', '.cts',
    '.rb', '.pl', '.php', '.lua', '.r', '.jl',
}

EXCLUDED_PARTS = {
    '.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__',
    '.mypy_cache', '.pytest_cache', '.ruff_cache', '.tox', '.nox',
    '.loop-anything', '.state-loop', '.codex', '.claude',
    '.ssh', '.gnupg', '.aws',
}
EXCLUDED_SUFFIXES = ('.sqlite3-wal', '.sqlite3-shm', '.pyc', '.pyo')
SENSITIVE_FILES = {'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa', '.netrc', '.npmrc', '.pypirc'}

# Match POSIX or Windows absolute paths embedded in strings or standalone.
_WIN_ABS_RE = re.compile(r'^[A-Za-z]:[\\/]')
_PATH_TOKEN_RE = re.compile(
    r'(?:^|(?<=[\s"\'`(=,;:\[\{])|(?<=file://))'
    r'((?:/[^\s"\'`,;:\]\}\)\>\\]+)|(?:[A-Za-z]:[\\/][^\s"\'`,;:\]\}\)\>]+))'
)


def _safe_is_symlink(path):
    try:
        return path.is_symlink()
    except OSError:
        return False


def _safe_is_dir(path):
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path):
    try:
        return path.is_file()
    except OSError:
        return False


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS execution_file_snapshots(
            run_id TEXT NOT NULL,
            execution_id TEXT NOT NULL,
            phase TEXT NOT NULL,
            captured_at REAL NOT NULL,
            document TEXT NOT NULL,
            PRIMARY KEY(run_id, execution_id, phase)
        );
        CREATE INDEX IF NOT EXISTS execution_file_snapshots_run
            ON execution_file_snapshots(run_id, execution_id);
    ''')


def _blob_dir(store_filename):
    if not store_filename or store_filename == ':memory:':
        return None
    return Path(store_filename).resolve().parent / 'file_blobs'


def _platform_protected_dirs(store_filename):
    if not store_filename or store_filename == ':memory:':
        return set(), None
    db_path = Path(store_filename).resolve()
    parent = db_path.parent
    return {parent / 'packages', parent / 'file_blobs'}, db_path


def _is_excluded_name(name):
    low = name.casefold()
    if low in EXCLUDED_PARTS or low in SENSITIVE_FILES:
        return True
    if low == '.env' or low.startswith('.env.'):
        return True
    if low.endswith(EXCLUDED_SUFFIXES):
        return True
    return False


def _path_has_excluded_part(path, *, relative_to=None):
    target = path
    if relative_to is not None:
        try:
            target = path.relative_to(relative_to)
        except ValueError:
            target = path
    for part in target.parts:
        if part in ('/', '\\', ''):
            continue
        if _is_excluded_name(part):
            return True
    return False


def _is_inside(path, ancestor):
    try:
        path.relative_to(ancestor)
        return True
    except ValueError:
        return False


def _unsafe_dir_reason(path, store_filename):
    try:
        resolved = path.resolve()
        is_dir = resolved.is_dir()
    except OSError:
        return 'unreadable'
    if not is_dir:
        return 'missing'
    home = None
    try:
        home = Path.home().resolve()
    except Exception:
        home = None
    forbidden = {Path('/').resolve()}
    if home is not None:
        forbidden.add(home)
    for sys_dir in ('/tmp', '/private/tmp', '/var', '/private/var', '/etc', '/private/etc',
                    '/usr', '/bin', '/sbin', '/System', '/Library', '/Applications', '/Users', '/home'):
        p = Path(sys_dir)
        forbidden.add(p)
        try:
            forbidden.add(p.resolve())
        except OSError:
            pass
    if resolved in forbidden:
        return 'unsafe_root'
    protected, db_path = _platform_protected_dirs(store_filename)
    for pdir in protected:
        if resolved == pdir or _is_inside(resolved, pdir):
            return 'platform_internal'
    if db_path is not None and resolved == db_path.parent:
        return 'platform_data_dir'
    return None


def _file_sha256(data):
    return hashlib.sha256(data).hexdigest()


def _store_blob(blob_root, data):
    digest = _file_sha256(data)
    if blob_root is None:
        return digest
    bucket = blob_root / digest[:2]
    dest = bucket / digest
    if dest.is_file():
        return digest
    bucket.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.blob-', dir=str(bucket))
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return digest


def _read_blob(blob_root, digest):
    if blob_root is None or not digest:
        return None
    path = blob_root / digest[:2] / digest
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if _file_sha256(data) != digest:
        return None
    return data


def _extract_candidate_file_paths(values):
    found = []
    seen = set()

    def _walk(obj):
        if isinstance(obj, str):
            if (
                1 < len(obj) <= 4096
                and (obj.startswith('/') or bool(_WIN_ABS_RE.match(obj)))
                and '\n' not in obj
                and '\0' not in obj
            ):
                cleaned = obj.strip()
                if cleaned not in seen:
                    seen.add(cleaned)
                    found.append(cleaned)
            if ('/' in obj or '\\' in obj) and len(obj) <= 16384:
                for match in _PATH_TOKEN_RE.finditer(obj):
                    cand = match.group(1).rstrip('.,;:')
                    if len(cand) > 1 and cand not in seen:
                        seen.add(cand)
                        found.append(cand)
        elif isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                _walk(v)

    _walk(values)
    return found


def _collapse_roots(dir_specs):
    """Deduplicate and collapse nested directory roots so overlapping roots share one tree."""
    resolved_list = []
    for spec in dir_specs:
        raw_path = spec['path']
        try:
            res = Path(raw_path).resolve()
        except OSError:
            continue
        resolved_list.append((len(res.parts), res, spec))
    resolved_list.sort(key=lambda x: (x[0], str(x[1])))
    kept = []
    for _, res, spec in resolved_list:
        enclosing = next((k for k in kept if _is_inside(res, k['resolved'])), None)
        if enclosing is not None:
            if spec['role'] not in enclosing['roles']:
                enclosing['roles'].append(spec['role'])
            rel_sub = res.relative_to(enclosing['resolved']).as_posix()
            if rel_sub in ('', '.'):
                if spec['path'] not in enclosing['aliases']:
                    enclosing['aliases'].append(spec['path'])
            else:
                sub_entry = {'path': spec['path'], 'resolved_path': str(res), 'subpath': rel_sub}
                subs = enclosing.setdefault('sub_aliases', [])
                if sub_entry not in subs:
                    subs.append(sub_entry)
            continue
        kept.append({
            'path': spec['path'],
            'resolved': res,
            'role': spec['role'],
            'roles': [spec['role']],
            'aliases': [spec['path']],
            **({'resource_id': spec['resource_id']} if spec.get('resource_id') else {}),
        })
    return kept


def _capture_targets(store_filename, dir_specs, file_specs, *, source='execution_before'):
    blob_root = _blob_dir(store_filename)
    protected, db_path = _platform_protected_dirs(store_filename)
    skipped_roots = []
    valid_dir_specs = []
    for spec in dir_specs:
        raw = str(spec['path'])
        p = Path(raw)
        try:
            is_sym = p.is_symlink()
        except OSError:
            skipped_roots.append({'path': raw, 'role': spec['role'], 'reason': 'unreadable'})
            continue
        if is_sym and spec.get('role') != 'cwd':
            skipped_roots.append({'path': raw, 'role': spec['role'], 'reason': 'symlink'})
            continue
        reason = _unsafe_dir_reason(p, store_filename)
        if reason:
            skipped_roots.append({'path': raw, 'role': spec['role'], 'reason': reason})
            continue
        valid_dir_specs.append(spec)

    collapsed_dirs = _collapse_roots(valid_dir_specs)
    roots = []
    total_files = 0
    total_bytes = 0

    for idx, rspec in enumerate(collapsed_dirs):
        root_path = rspec['resolved']
        files_map = {}
        skipped = []
        passthrough = []
        truncated = False
        root_count = 0

        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
            cur = Path(dirpath)
            # Prune excluded and symlink directories in place
            kept_dirs = []
            for dname in sorted(dirnames):
                child = cur / dname
                if _safe_is_symlink(child) or _is_excluded_name(dname):
                    continue
                if any(child == pdir or _is_inside(child, pdir) for pdir in protected):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fpath = cur / fname
                try:
                    rel = fpath.relative_to(root_path).as_posix()
                except ValueError:
                    continue
                try:
                    if fpath.is_symlink():
                        skipped.append({'path': rel, 'reason': 'symlink'})
                        continue
                except OSError:
                    skipped.append({'path': rel, 'reason': 'unreadable'})
                    continue
                if _is_excluded_name(fname):
                    skipped.append({'path': rel, 'reason': 'excluded'})
                    continue
                if db_path is not None:
                    try:
                        if fpath.resolve() == db_path:
                            skipped.append({'path': rel, 'reason': 'platform_db'})
                            continue
                    except OSError:
                        pass
                try:
                    st = fpath.stat()
                except OSError:
                    skipped.append({'path': rel, 'reason': 'unreadable'})
                    continue
                if not os.path.isfile(fpath):
                    continue
                if root_count >= MAX_FILES_PER_ROOT or total_files >= MAX_TOTAL_FILES:
                    truncated = True
                    skipped.append({'path': rel, 'reason': 'snapshot_file_limit_exceeded', 'size': st.st_size})
                    if len(passthrough) < MAX_PASSTHROUGH_FILES:
                        passthrough.append(rel)
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    skipped.append({'path': rel, 'reason': 'too_large', 'size': st.st_size})
                    if len(passthrough) < MAX_PASSTHROUGH_FILES:
                        passthrough.append(rel)
                    continue
                if total_bytes + st.st_size > MAX_TOTAL_BYTES:
                    skipped.append({'path': rel, 'reason': 'snapshot_budget_exceeded', 'size': st.st_size})
                    if len(passthrough) < MAX_PASSTHROUGH_FILES:
                        passthrough.append(rel)
                    truncated = True
                    continue
                try:
                    data = fpath.read_bytes()
                except OSError:
                    skipped.append({'path': rel, 'reason': 'unreadable'})
                    continue
                sha = _store_blob(blob_root, data)
                files_map[rel] = {
                    'sha256': sha,
                    'size': len(data),
                    'executable': bool(st.st_mode & 0o111),
                }
                root_count += 1
                total_files += 1
                total_bytes += len(data)
            if truncated and len(passthrough) >= MAX_PASSTHROUGH_FILES:
                break

        roots.append({
            'id': f'r{idx}',
            'role': rspec['role'],
            'roles': rspec['roles'],
            'path': rspec['path'],
            'resolved_path': str(root_path),
            'aliases': rspec['aliases'],
            **({'sub_aliases': rspec['sub_aliases']} if rspec.get('sub_aliases') else {}),
            'kind': 'dir',
            'files': files_map,
            'skipped': skipped[:50],
            'skipped_count': len(skipped),
            **({'passthrough': passthrough} if passthrough else {}),
            'truncated': truncated,
            **({'resource_id': rspec['resource_id']} if rspec.get('resource_id') else {}),
        })

    # Capture standalone referenced files not already covered by a directory root
    standalone = []
    seen_resolved = set()
    for fspec in file_specs:
        if total_files >= MAX_TOTAL_FILES:
            break
        raw = str(fspec['path'])
        p = Path(raw)
        try:
            if p.is_symlink():
                continue
            res = p.resolve()
            if res in seen_resolved or not res.is_file():
                continue
        except OSError:
            continue
        if any(_is_inside(res, Path(r['resolved_path'])) for r in roots):
            continue
        if any(_is_inside(res, pdir) for pdir in protected):
            continue
        if db_path is not None and res == db_path:
            continue
        if _path_has_excluded_part(res):
            continue
        try:
            st = res.stat()
        except OSError:
            continue
        if st.st_size > MAX_FILE_BYTES or total_bytes + st.st_size > MAX_TOTAL_BYTES:
            continue
        try:
            data = res.read_bytes()
        except OSError:
            continue
        sha = _store_blob(blob_root, data)
        seen_resolved.add(res)
        standalone.append({
            'id': f'f{len(standalone)}',
            'role': fspec['role'],
            'path': raw,
            'resolved_path': str(res),
            'name': res.name,
            'sha256': sha,
            'size': len(data),
            'executable': bool(st.st_mode & 0o111),
            **({'resource_id': fspec['resource_id']} if fspec.get('resource_id') else {}),
        })
        total_files += 1
        total_bytes += len(data)

    return {
        'version': 1,
        'source': source,
        'captured_at': time.time(),
        'roots': roots,
        'files': standalone,
        'skipped_roots': skipped_roots,
        'summary': {
            'root_count': len(roots),
            'file_count': total_files,
            'total_bytes': total_bytes,
            'standalone_file_count': len(standalone),
        },
    }


def discover_targets_for_execution(store, run, execution, *, config=None, extra_paths=(), extra_values=()):
    """Discover local cwd, mounted shared_resources, and context-referenced files."""
    dir_specs = []
    file_specs = []
    impl = config or execution.get('implementation') or {}
    cwd = impl.get('cwd')
    if isinstance(cwd, str) and cwd.strip():
        dir_specs.append({'path': cwd.strip(), 'role': 'cwd'})

    from loop_anything.runtime import timelines
    entry = timelines.attempt_contract(run, execution)
    node = entry['node'] if entry is not None else ((run.get('loop_definition') or {}).get('nodes') or {}).get(execution.get('node', ''), {})
    if node and node.get('resources'):
        try:
            from loop_anything.runtime.shared_resources import resolve as resolve_resources
            resolved_resources = resolve_resources(store, node)
        except Exception:
            resolved_resources = []
        for res in resolved_resources:
            if res.get('status') != 'registered':
                continue
            if res.get('location_kind') == 'path' and res.get('location'):
                loc = Path(res['location'])
                if _safe_is_dir(loc):
                    dir_specs.append({'path': res['location'], 'role': 'shared_resource', 'resource_id': res['id']})
                elif _safe_is_file(loc):
                    file_specs.append({'path': res['location'], 'role': 'shared_resource', 'resource_id': res['id']})
            if res.get('skill_kind') == 'path' and res.get('skill'):
                sk = Path(res['skill'])
                if _safe_is_file(sk):
                    file_specs.append({'path': res['skill'], 'role': 'shared_resource_skill', 'resource_id': res['id']})

    for raw in (extra_paths or ()):
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = Path(raw.strip())
        if _safe_is_dir(p):
            dir_specs.append({'path': raw.strip(), 'role': 'extra'})
        elif _safe_is_file(p):
            file_specs.append({'path': raw.strip(), 'role': 'extra'})

    scan_values = [
        execution.get('inputs'),
        execution.get('outputs'),
        execution.get('parameters'),
        run.get('inputs'),
        run.get('business_state'),
        run.get('records'),
        (run.get('timeline') or {}).get('entries'),
        extra_values,
    ]
    for cand in _extract_candidate_file_paths(scan_values):
        p = Path(cand)
        try:
            if p.is_file() and not p.is_symlink():
                file_specs.append({'path': cand, 'role': 'referenced_file'})
        except OSError:
            continue

    return dir_specs, file_specs


def capture_execution_snapshot(store, run, execution, phase, *, config=None, prior_snapshot=None, extra_paths=()):
    """Capture and persist a before/after small-file snapshot for one Agent execution."""
    if phase not in ('before', 'after'):
        raise ValueError('phase must be before or after')
    dir_specs, file_specs = discover_targets_for_execution(store, run, execution, config=config, extra_paths=extra_paths)
    if prior_snapshot:
        # Seed exact roots & standalone files from 'before' first so canonical paths stay aligned for diffing.
        prior_dirs = []
        seen_dirs = set()
        for r in prior_snapshot.get('roots') or []:
            if r.get('path') and r['path'] not in seen_dirs:
                prior_dirs.append({
                    'path': r['path'], 'role': r.get('role', 'cwd'),
                    **({'resource_id': r['resource_id']} if r.get('resource_id') else {}),
                })
                seen_dirs.add(r['path'])
        for d in dir_specs:
            if d['path'] not in seen_dirs:
                prior_dirs.append(d)
                seen_dirs.add(d['path'])
        dir_specs = prior_dirs

        prior_files = []
        seen_files = set()
        for f in prior_snapshot.get('files') or []:
            if f.get('path') and f['path'] not in seen_files:
                prior_files.append({
                    'path': f['path'], 'role': f.get('role', 'referenced_file'),
                    **({'resource_id': f['resource_id']} if f.get('resource_id') else {}),
                })
                seen_files.add(f['path'])
        for f in file_specs:
            if f['path'] not in seen_files:
                prior_files.append(f)
                seen_files.add(f['path'])
        file_specs = prior_files
    doc = _capture_targets(store.filename, dir_specs, file_specs, source=f'execution_{phase}')
    impl = config or execution.get('implementation') or {}
    if isinstance(impl, dict) and impl.get('executor'):
        doc['executor'] = impl['executor']
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(
            'INSERT OR REPLACE INTO execution_file_snapshots VALUES (?,?,?,?,?)',
            (run['id'], execution['id'], phase, doc['captured_at'], json.dumps(doc, ensure_ascii=False)),
        )
        db.commit()
    return doc


def read_execution_snapshot(store, run_id, execution_id, phase='before'):
    with store.connection() as db:
        row = db.execute(
            'SELECT document FROM execution_file_snapshots WHERE run_id=? AND execution_id=? AND phase=?',
            (run_id, execution_id, phase),
        ).fetchone()
    return json.loads(row['document']) if row else None


def capture_live_snapshot(store_filename, *, cwd=None, shared_resources=(), context_values=(), extra_paths=(), source='live_fallback'):
    """Capture a live snapshot from current disk state (for legacy cases or explicit extra_paths)."""
    dir_specs = []
    file_specs = []
    if isinstance(cwd, str) and cwd.strip():
        dir_specs.append({'path': cwd.strip(), 'role': 'cwd'})
    for res in (shared_resources or ()):
        if not isinstance(res, dict):
            continue
        if res.get('location_kind') == 'path' and res.get('location'):
            loc = Path(res['location'])
            if _safe_is_dir(loc):
                dir_specs.append({'path': res['location'], 'role': 'shared_resource', 'resource_id': res.get('id')})
            elif _safe_is_file(loc):
                file_specs.append({'path': res['location'], 'role': 'shared_resource', 'resource_id': res.get('id')})
        if res.get('skill_kind') == 'path' and res.get('skill'):
            sk = Path(res['skill'])
            if _safe_is_file(sk):
                file_specs.append({'path': res['skill'], 'role': 'shared_resource_skill', 'resource_id': res.get('id')})
    for raw in (extra_paths or ()):
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = Path(raw.strip())
        if _safe_is_dir(p):
            dir_specs.append({'path': raw.strip(), 'role': 'extra'})
        elif _safe_is_file(p):
            file_specs.append({'path': raw.strip(), 'role': 'extra'})
    for cand in _extract_candidate_file_paths(context_values):
        p = Path(cand)
        try:
            if p.is_file() and not p.is_symlink():
                file_specs.append({'path': cand, 'role': 'referenced_file'})
        except OSError:
            continue
    return _capture_targets(store_filename, dir_specs, file_specs, source=source)


def save_eval_input_snapshot(store, eval_run_id, case_id, snapshot_doc):
    if not eval_run_id or not case_id or not isinstance(snapshot_doc, dict):
        return
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(
            'INSERT OR REPLACE INTO execution_file_snapshots VALUES (?,?,?,?,?)',
            (eval_run_id, case_id, 'eval_input', float(snapshot_doc.get('captured_at') or time.time()), json.dumps(snapshot_doc, ensure_ascii=False)),
        )
        db.commit()


def read_eval_input_snapshot(store, eval_run_id, case_id):
    if not eval_run_id or not case_id:
        return None
    return read_execution_snapshot(store, eval_run_id, case_id, phase='eval_input')


def merge_snapshots(primary, supplement):
    """Merge extra roots/files from supplement into primary without overriding primary entries."""
    if not primary:
        return copy.deepcopy(supplement)
    if not supplement:
        return copy.deepcopy(primary)
    merged = copy.deepcopy(primary)
    existing_roots = list(merged.get('roots') or [])
    existing_root_resolved = {r.get('resolved_path') or r.get('path') for r in existing_roots}
    next_r = len(existing_roots)
    for r in supplement.get('roots') or []:
        rp = r.get('resolved_path') or r.get('path')
        if rp in existing_root_resolved:
            continue
        if any(_is_inside(Path(rp), Path(er)) for er in existing_root_resolved if er):
            continue
        rc = copy.deepcopy(r)
        # Preserve historical files from any primary root enclosed inside this supplement parent directory
        kept_existing = []
        absorbed = False
        for er_doc in list(merged.get('roots') or []):
            er_p = er_doc.get('resolved_path') or er_doc.get('path')
            if er_p and _is_inside(Path(er_p), Path(rp)):
                rel_prefix = Path(er_p).relative_to(Path(rp)).as_posix()
                for er_rel, er_meta in (er_doc.get('files') or {}).items():
                    rc.setdefault('files', {})[f'{rel_prefix}/{er_rel}'] = copy.deepcopy(er_meta)
                sub_entry = {'path': er_doc['path'], 'resolved_path': er_p, 'subpath': rel_prefix}
                if sub_entry not in rc.setdefault('sub_aliases', []):
                    rc['sub_aliases'].append(sub_entry)
                for role_item in (er_doc.get('roles') or [er_doc.get('role')]):
                    if role_item and role_item not in rc.setdefault('roles', []):
                        rc['roles'].append(role_item)
                absorbed = True
            else:
                kept_existing.append(er_doc)
        if absorbed:
            merged['roots'] = kept_existing
        rc['id'] = f'r{next_r}'
        next_r += 1
        merged.setdefault('roots', []).append(rc)
        existing_root_resolved.add(rp)
    existing_file_resolved = {f.get('resolved_path') or f.get('path') for f in merged.get('files') or []}
    next_f = len(merged.get('files') or [])
    for f in supplement.get('files') or []:
        fp = f.get('resolved_path') or f.get('path')
        if fp in existing_file_resolved:
            continue
        if any(_is_inside(Path(fp), Path(er)) for er in existing_root_resolved if er):
            continue
        fc = copy.deepcopy(f)
        fc['id'] = f'f{next_f}'
        next_f += 1
        merged.setdefault('files', []).append(fc)
        existing_file_resolved.add(fp)
    total_files = sum(len(r.get('files') or {}) for r in merged.get('roots') or []) + len(merged.get('files') or [])
    total_bytes = (
        sum(meta.get('size', 0) for r in merged.get('roots') or [] for meta in (r.get('files') or {}).values())
        + sum(f.get('size', 0) for f in merged.get('files') or [])
    )
    merged['summary'] = {
        'root_count': len(merged.get('roots') or []),
        'file_count': total_files,
        'total_bytes': total_bytes,
        'standalone_file_count': len(merged.get('files') or []),
    }
    return merged


def _strip_trailing_sep(path_str):
    if len(path_str) <= 1:
        return path_str
    if len(path_str) == 3 and path_str[1] == ':' and path_str[2] in ('/', '\\'):
        return path_str
    return path_str.rstrip('/\\')


def _build_replacer(rules, *, skip_runtime_env=False):
    """Build a single-pass boundary-aware string replacer from (src, dst, kind) rules."""
    if not rules:
        return None
    # Deduplicate by src keeping longest/first match
    dedup = {}
    for src, dst, kind in sorted(rules, key=lambda x: (-len(x[0]), x[0])):
        s = _strip_trailing_sep(src)
        if s and s not in dedup:
            dedup[s] = (_strip_trailing_sep(dst), kind)
    if not dedup:
        return None
    ordered = sorted(dedup.keys(), key=len, reverse=True)
    parts = []
    for src in ordered:
        _, kind = dedup[src]
        right = r'(?=/|\\|$|[\s"\'`\),;:\]\}])' if kind == 'dir' else r'(?=$|[\s"\'`\),;:\]\}])'
        parts.append(f'(?:{re.escape(src)}){right}')
    pattern = re.compile(r'(?:^|(?<=[\s"\'`(=,;:\[\{])|(?<=file://))(?:' + '|'.join(parts) + ')')

    def _sub(match):
        key = match.group(0)
        dst, kind = dedup[key]
        if skip_runtime_env and kind == 'dir':
            tail = match.string[match.end():]
            if tail.startswith(('/', '\\')):
                path_end = len(tail)
                terminators = ' \t\r\n"\'`),;:]}>' if tail.startswith('\\') else ' \t\r\n"\'`),;:]}>\\'
                for i, ch in enumerate(tail[1:], start=1):
                    if ch in terminators:
                        path_end = i
                        break
                segs = [seg.casefold() for seg in re.split(r'[/\\]', tail[1:path_end]) if seg]
                if any(seg in RUNTIME_ENV_DIRS for seg in segs):
                    return key
        return dst

    def replace_str(text):
        if not text:
            return text
        return pattern.sub(_sub, text)

    return replace_str


def remap_value(value, replacer):
    if replacer is None:
        return copy.deepcopy(value)
    if isinstance(value, str):
        return replacer(value)
    if isinstance(value, list):
        return [remap_value(v, replacer) for v in value]
    if isinstance(value, dict):
        return {k: remap_value(v, replacer) for k, v in value.items()}
    return copy.deepcopy(value)


def _alias_relative_subpath(alias, orig_path, resolved_orig):
    """Return nested relative POSIX subpath if alias points to a subdirectory inside root, else ''."""
    if not alias or alias in (orig_path, resolved_orig):
        return ''
    for base in (resolved_orig, orig_path):
        if not base:
            continue
        try:
            rel = PurePosixPath(alias.rstrip('/')).relative_to(PurePosixPath(base.rstrip('/'))).as_posix()
            if rel and rel != '.':
                return rel
        except ValueError:
            pass
    try:
        alias_res = Path(alias).resolve()
        root_res = Path(resolved_orig or orig_path).resolve()
        rel = alias_res.relative_to(root_res).as_posix()
        return '' if rel == '.' else rel
    except (OSError, ValueError):
        return ''


def materialize_sandbox(store_filename, snapshot_doc, sandbox_base, *, extra_forward_rules=(), extra_reverse_rules=()):
    """Restore a file snapshot into sandbox_base and return forward/reverse path replacers."""
    blob_root = _blob_dir(store_filename)
    base = Path(sandbox_base)
    base.mkdir(parents=True, exist_ok=True)
    forward_rules = list(extra_forward_rules or ())
    reverse_rules = list(extra_reverse_rules or ())
    warnings = []
    root_mounts = []
    file_mounts = []

    if not snapshot_doc:
        return {
            'active': bool(forward_rules),
            'forward': _build_replacer(forward_rules, skip_runtime_env=True) if forward_rules else None,
            'reverse': _build_replacer(reverse_rules) if reverse_rules else None,
            'root_mounts': [],
            'file_mounts': [],
            'warnings': [],
            'summary': {'source': 'none', 'root_count': 0, 'file_count': 0, 'standalone_file_count': 0},
        }

    for r in snapshot_doc.get('roots') or []:
        rid = r['id']
        dest_root = base / 'roots' / rid
        dest_root.mkdir(parents=True, exist_ok=True)
        dest_resolved = str(dest_root.resolve())
        dest_raw = str(dest_root)
        restored = 0
        restored_files = dict(r.get('files') or {})
        for rel, meta in restored_files.items():
            data = _read_blob(blob_root, meta.get('sha256'))
            if data is None:
                warnings.append(f"Missing blob for {r['path']}/{rel}")
                continue
            target = dest_root / PurePosixPath(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if meta.get('executable'):
                try:
                    target.chmod(0o755)
                except OSError:
                    pass
            restored += 1

        orig_path = r['path']
        resolved_orig = r.get('resolved_path') or orig_path
        orig_dir = Path(resolved_orig)
        passthrough_linked = 0
        passthrough_copied = {}
        copied_bytes_root = 0
        if orig_dir.is_dir():
            try:
                orig_dir_res = orig_dir.resolve()
            except OSError:
                orig_dir_res = orig_dir
            # Link runtime environment directories (.venv, venv, node_modules) for relative interpreter lookups
            for env_name in sorted(RUNTIME_ENV_DIRS):
                live_env = orig_dir_res / env_name
                sb_env = dest_root / env_name
                if live_env.is_dir() and not sb_env.exists() and not sb_env.is_symlink():
                    try:
                        sb_env.symlink_to(live_env)
                    except OSError:
                        pass
            # Materialize oversized (> MAX_FILE_BYTES) input files: copy <= 64 MiB files into throwaway sandbox
            # for true write isolation (protecting host datasets from in-place writes), symlink only > 64 MiB weights.
            passthrough_rels = list(dict.fromkeys([
                *(r.get('passthrough') or []),
                *(
                    s['path'] for s in (r.get('skipped') or [])
                    if isinstance(s, dict)
                    and s.get('reason') in ('too_large', 'snapshot_budget_exceeded', 'snapshot_file_limit_exceeded')
                    and s.get('path')
                ),
            ]))
            for rel in passthrough_rels:
                if rel in restored_files or _path_has_excluded_part(PurePosixPath(rel)):
                    continue
                target = dest_root / PurePosixPath(rel)
                if target.exists() or target.is_symlink():
                    continue
                live_src = orig_dir_res / PurePosixPath(rel)
                try:
                    if not _is_inside(live_src.resolve(), orig_dir_res) or not live_src.is_file():
                        continue
                    lst = live_src.stat()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if (
                        lst.st_size <= MAX_PASSTHROUGH_COPY_FILE_BYTES
                        and (copied_bytes_root + lst.st_size) <= MAX_PASSTHROUGH_COPY_TOTAL_BYTES
                    ):
                        shutil.copy2(live_src, target)
                        copied_bytes_root += lst.st_size
                        tst = target.stat()
                        passthrough_copied[rel] = {'size': tst.st_size, 'mtime_ns': tst.st_mtime_ns}
                    else:
                        target.symlink_to(live_src)
                    passthrough_linked += 1
                except OSError:
                    continue

        for root_alias in dict.fromkeys([orig_path, resolved_orig]):
            if root_alias:
                forward_rules.append((root_alias, dest_resolved, 'dir'))
        for alias in (r.get('aliases') or []):
            if not alias or alias in (orig_path, resolved_orig):
                continue
            rel_sub = _alias_relative_subpath(alias, orig_path, resolved_orig)
            if rel_sub:
                sub_dest = dest_root / PurePosixPath(rel_sub)
                sub_dest.mkdir(parents=True, exist_ok=True)
                sub_dest_res = str(sub_dest.resolve())
                forward_rules.append((alias, sub_dest_res, 'dir'))
                try:
                    alias_res = str(Path(alias).resolve())
                    if alias_res != alias:
                        forward_rules.append((alias_res, sub_dest_res, 'dir'))
                except OSError:
                    pass
            else:
                forward_rules.append((alias, dest_resolved, 'dir'))
        for sub in (r.get('sub_aliases') or []):
            rel_sub = sub.get('subpath')
            if not rel_sub:
                continue
            sub_dest = dest_root / PurePosixPath(rel_sub)
            sub_dest.mkdir(parents=True, exist_ok=True)
            sub_dest_res = str(sub_dest.resolve())
            for salias in dict.fromkeys([sub.get('path'), sub.get('resolved_path')]):
                if salias:
                    forward_rules.append((salias, sub_dest_res, 'dir'))

        # Live processes see resolved_orig from os.getcwd() (matters on macOS /var -> /private/var).
        roles = r.get('roles') or [r.get('role', 'cwd')]
        rev_target = resolved_orig if ('cwd' in roles) else orig_path
        reverse_rules.append((dest_resolved, rev_target, 'dir'))
        if dest_raw != dest_resolved:
            reverse_rules.append((dest_raw, rev_target, 'dir'))
        root_mounts.append({
            'id': rid, 'role': r.get('role', 'cwd'), 'roles': roles,
            'orig_path': orig_path, 'resolved_orig': resolved_orig,
            'sandbox_path': dest_resolved, 'restored_files': restored,
            'passthrough_files': passthrough_linked,
            'passthrough_copied': passthrough_copied,
            'before_files': copy.deepcopy(restored_files),
        })

    for f in snapshot_doc.get('files') or []:
        fid = f['id']
        dest_dir = base / 'files' / fid
        dest_dir.mkdir(parents=True, exist_ok=True)
        fname = f.get('name') or Path(f['path']).name or 'file'
        dest_file = dest_dir / fname
        data = _read_blob(blob_root, f.get('sha256'))
        if data is None:
            warnings.append(f"Missing blob for {f['path']}")
            continue
        dest_file.write_bytes(data)
        if f.get('executable'):
            try:
                dest_file.chmod(0o755)
            except OSError:
                pass
        dest_resolved = str(dest_file.resolve())
        dest_raw = str(dest_file)
        orig_path = f['path']
        for alias in dict.fromkeys([orig_path, f.get('resolved_path') or orig_path]):
            if alias:
                forward_rules.append((alias, dest_resolved, 'file'))
        reverse_rules.append((dest_resolved, orig_path, 'file'))
        if dest_raw != dest_resolved:
            reverse_rules.append((dest_raw, orig_path, 'file'))
        file_mounts.append({
            'id': fid, 'role': f.get('role', 'referenced_file'), 'orig_path': orig_path,
            'sandbox_path': dest_resolved, 'before_sha256': f.get('sha256'), 'before_size': f.get('size', len(data)),
        })

    active = bool(root_mounts or file_mounts or forward_rules)
    return {
        'active': active,
        'forward': _build_replacer(forward_rules, skip_runtime_env=True) if forward_rules else None,
        'reverse': _build_replacer(reverse_rules) if reverse_rules else None,
        'root_mounts': root_mounts,
        'file_mounts': file_mounts,
        'warnings': warnings,
        'summary': {
            'source': snapshot_doc.get('source', 'captured'),
            'captured_at': snapshot_doc.get('captured_at'),
            'input_digest': compute_snapshot_input_digest(snapshot_doc),
            'root_count': len(root_mounts),
            'file_count': sum(m['restored_files'] for m in root_mounts) + len(file_mounts),
            'passthrough_file_count': sum(m.get('passthrough_files', 0) for m in root_mounts),
            'standalone_file_count': len(file_mounts),
            'roots': [{'role': m['role'], 'path': m['orig_path'], 'files': m['restored_files']} for m in root_mounts],
            **({'warnings': warnings} if warnings else {}),
        },
    }


def compute_snapshot_input_digest(snapshot_doc):
    """Return a stable short digest over business data files in snapshot_doc (excluding code overlays)."""
    if not isinstance(snapshot_doc, dict):
        return ''
    entries = []
    for r in sorted(snapshot_doc.get('roots') or [], key=lambda x: x.get('resolved_path') or x.get('path') or ''):
        rbase = (r.get('resolved_path') or r.get('path') or '').rstrip('/')
        for rel, meta in sorted((r.get('files') or {}).items()):
            if PurePosixPath(rel).suffix.lower() in CODE_EXTENSIONS:
                continue
            entries.append((f'{rbase}/{rel}', meta.get('sha256') or ''))
        for s in sorted((r.get('skipped') or []), key=lambda x: x.get('path') or '' if isinstance(x, dict) else ''):
            if isinstance(s, dict) and s.get('reason') in ('too_large', 'snapshot_budget_exceeded') and s.get('path'):
                rel = s['path']
                live_p = Path(rbase) / PurePosixPath(rel) if rbase else None
                try:
                    lst = live_p.stat() if (live_p and live_p.is_file()) else None
                except OSError:
                    lst = None
                sig = f"live:{lst.st_size}:{lst.st_mtime_ns}" if lst else f"snap:{s.get('size', 0)}"
                entries.append((f'{rbase}/{rel}', sig))
    for f in sorted(snapshot_doc.get('files') or [], key=lambda x: x.get('resolved_path') or x.get('path') or ''):
        fp = f.get('resolved_path') or f.get('path') or ''
        if Path(fp).suffix.lower() in CODE_EXTENSIONS:
            continue
        entries.append((fp, f.get('sha256') or ''))
    raw = json.dumps(entries, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:16]


def _extract_argv_tokens(argv):
    tokens = []
    seq = list(argv or ())
    i = 0
    while i < len(seq):
        arg = seq[i]
        if not isinstance(arg, str) or not arg:
            i += 1
            continue
        base_name = Path(arg).name.lower()
        if base_name in ('sh', 'bash', 'zsh') and i + 2 < len(seq) and isinstance(seq[i + 1], str) and seq[i + 1] in ('-c', '-lc', '-ic'):
            cmd_str = seq[i + 2]
            if isinstance(cmd_str, str):
                try:
                    tokens.extend(shlex.split(cmd_str))
                except ValueError:
                    tokens.extend(cmd_str.split())
            i += 3
            continue
        tokens.append(arg)
        i += 1
    return tokens


def overlay_candidate_code(store_filename, sandbox_info, *, argv=(), raw_cwd=None, baseline_file_changes=None):
    """Overlay current candidate scripts onto a materialized historical input sandbox without spoiling repo workspaces."""
    if not sandbox_info or not sandbox_info.get('active'):
        return 0
    blob_root = _blob_dir(store_filename)
    base_dir = None
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        try:
            p = Path(raw_cwd.strip())
            if p.is_dir():
                base_dir = p.resolve()
        except OSError:
            base_dir = None

    explicit_scripts = set()
    for arg in _extract_argv_tokens(argv):
        if '\n' in arg or '\x00' in arg:
            continue
        candidates = []
        if '=' in arg and arg.startswith('-'):
            _, rhs = arg.split('=', 1)
            if rhs:
                candidates.append(rhs)
        elif not arg.startswith('-'):
            candidates.append(arg)
            if '=' in arg and not Path(arg).is_absolute():
                _, rhs = arg.split('=', 1)
                if rhs:
                    candidates.append(rhs)
        for cand in candidates:
            p = Path(cand)
            if not p.is_absolute():
                if base_dir is None:
                    continue
                p = base_dir / p
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                res = p.resolve()
                rel_root = base_dir if (base_dir and _is_inside(res, base_dir)) else res.parent
                if not _path_has_excluded_part(res, relative_to=rel_root):
                    explicit_scripts.add(res)
            except OSError:
                continue

    mutated_paths = set()
    for c in (baseline_file_changes or []):
        if isinstance(c, dict) and isinstance(c.get('path'), str) and c['path']:
            mutated_paths.add(c['path'])
            try:
                mutated_paths.add(str(Path(c['path']).resolve()))
            except OSError:
                pass

    overlaid = 0
    for mount in sandbox_info.get('root_mounts') or []:
        orig_dir = Path(mount.get('resolved_orig') or mount['orig_path'])
        if not orig_dir.is_dir():
            continue
        try:
            orig_dir_res = orig_dir.resolve()
        except OSError:
            continue
        sb_root = Path(mount['sandbox_path'])
        is_cwd_mount = 'cwd' in (mount.get('roles') or [mount.get('role')])
        targets = {}

        for script_res in explicit_scripts:
            if _is_inside(script_res, orig_dir_res):
                rel = script_res.relative_to(orig_dir_res).as_posix()
                targets[rel] = (script_res, True)

        # Only overlay sibling helper modules across cwd when command explicitly runs a local script inside cwd
        # (never when command is an AI CLI like codex/claude inspecting a target code repository!).
        has_local_runner_script = bool(targets) and is_cwd_mount
        live_code_rels = set()
        if has_local_runner_script:
            for dirpath, dirnames, filenames in os.walk(orig_dir_res, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = [d for d in sorted(dirnames) if not (cur / d).is_symlink() and not _is_excluded_name(d)]
                for fname in sorted(filenames):
                    fpath = cur / fname
                    if fpath.is_symlink() or _is_excluded_name(fname):
                        continue
                    if fpath.suffix.lower() not in CODE_EXTENSIONS:
                        continue
                    try:
                        rel = fpath.relative_to(orig_dir_res).as_posix()
                    except ValueError:
                        continue
                    live_code_rels.add(rel)
                    targets.setdefault(rel, (fpath, False))

            # Remove stale renamed/deleted helper code files from historical snapshot so imports reflect candidate tree
            orig_prefix = mount['orig_path'].rstrip('/')
            res_prefix = str(orig_dir_res).rstrip('/')
            for old_rel in list(mount['before_files'].keys()):
                if PurePosixPath(old_rel).suffix.lower() not in CODE_EXTENSIONS:
                    continue
                if old_rel in live_code_rels or old_rel in targets:
                    continue
                la = f'{orig_prefix}/{old_rel}' if orig_prefix else old_rel
                lb = f'{res_prefix}/{old_rel}' if res_prefix else old_rel
                if la in mutated_paths or lb in mutated_paths:
                    continue
                stale_sb = sb_root / PurePosixPath(old_rel)
                if stale_sb.is_file() or stale_sb.is_symlink():
                    try:
                        stale_sb.unlink()
                    except OSError:
                        pass
                mount['before_files'].pop(old_rel, None)

        orig_prefix = mount['orig_path'].rstrip('/')
        res_prefix = str(orig_dir_res).rstrip('/')
        for rel, (fpath, is_explicit) in targets.items():
            logical_a = f'{orig_prefix}/{rel}' if orig_prefix else rel
            logical_b = f'{res_prefix}/{rel}' if res_prefix else rel
            if not is_explicit and (logical_a in mutated_paths or logical_b in mutated_paths):
                continue
            try:
                st = fpath.stat()
                if not os.path.isfile(fpath) or st.st_size > MAX_FILE_BYTES:
                    continue
                data = fpath.read_bytes()
            except OSError:
                continue
            sha = _store_blob(blob_root, data)
            is_exec = bool(st.st_mode & 0o111)
            dest = sb_root / PurePosixPath(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink():
                dest.unlink()
            dest.write_bytes(data)
            if is_exec:
                try:
                    dest.chmod(0o755)
                except OSError:
                    pass
            mount['before_files'][rel] = {'sha256': sha, 'size': len(data), 'executable': is_exec}
            overlaid += 1

    for fmount in sandbox_info.get('file_mounts') or []:
        try:
            orig_res = Path(fmount['orig_path']).resolve()
        except OSError:
            continue
        if orig_res not in explicit_scripts:
            continue
        try:
            st = orig_res.stat()
            if not os.path.isfile(orig_res) or st.st_size > MAX_FILE_BYTES:
                continue
            data = orig_res.read_bytes()
        except OSError:
            continue
        sha = _store_blob(blob_root, data)
        sb_file = Path(fmount['sandbox_path'])
        sb_file.write_bytes(data)
        if st.st_mode & 0o111:
            try:
                sb_file.chmod(0o755)
            except OSError:
                pass
        fmount['before_sha256'] = sha
        fmount['before_size'] = len(data)
        overlaid += 1

    if overlaid:
        sandbox_info['summary']['code_overlay_count'] = overlaid
    return overlaid


def capture_directory_state(directory):
    """Capture an in-memory map of files in an isolated directory (e.g. iso_pkg_root) before execution."""
    root = Path(directory)
    state = {}
    if not root.is_dir():
        return state
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = [d for d in sorted(dirnames) if not (cur / d).is_symlink() and not _is_excluded_name(d)]
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.is_symlink() or _is_excluded_name(fname):
                continue
            try:
                rel = fpath.relative_to(root).as_posix()
                st = fpath.stat()
                if not os.path.isfile(fpath):
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    state[rel] = {'too_large': True, 'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
                    continue
                data = fpath.read_bytes()
            except OSError:
                continue
            state[rel] = {'sha256': _file_sha256(data), 'size': len(data), 'data': data}
    return state


def diff_directory_vs_state(directory, before_state, *, logical_prefix='@package', reverse=None):
    """Diff an isolated directory after execution against capture_directory_state()."""
    root = Path(directory)
    before_files = before_state or {}
    after_files = {}
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = [d for d in sorted(dirnames) if not (cur / d).is_symlink() and not _is_excluded_name(d)]
            for fname in sorted(filenames):
                fpath = cur / fname
                if fpath.is_symlink() or _is_excluded_name(fname):
                    continue
                try:
                    rel = fpath.relative_to(root).as_posix()
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    after_files[rel] = {'too_large': True, 'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
                    continue
                try:
                    data = fpath.read_bytes()
                except OSError:
                    continue
                norm_data = data
                if reverse is not None and len(data) <= MAX_DIFF_BYTES:
                    try:
                        text = data.decode('utf-8')
                        if '\x00' not in text:
                            unmapped = reverse(text)
                            if unmapped != text:
                                norm_data = unmapped.encode('utf-8')
                    except UnicodeDecodeError:
                        pass
                after_files[rel] = {'sha256': _file_sha256(norm_data), 'size': len(norm_data), 'data': norm_data}

    prefix = logical_prefix.rstrip('/')
    changes = []
    for rel in sorted(set(before_files) | set(after_files)):
        logical_path = f'{prefix}/{rel}' if prefix else rel
        b = before_files.get(rel)
        a = after_files.get(rel)
        if b is None and a is not None:
            entry = {'path': logical_path, 'kind': 'added', 'after_size': a['size']}
            if a.get('sha256'):
                entry['after_sha256'] = a['sha256']
                preview = _text_diff(None, a.get('data'), rel)
                if preview:
                    entry['diff'] = preview
            else:
                entry['note'] = 'exceeds_snapshot_limit'
            changes.append(entry)
        elif b is not None and a is None:
            changes.append({
                'path': logical_path, 'kind': 'deleted',
                'before_sha256': b.get('sha256'), 'before_size': b.get('size'),
            })
        elif b is not None and a is not None:
            if b.get('too_large') or a.get('too_large'):
                is_mod = (b.get('too_large') != a.get('too_large')) or (b.get('size') != a.get('size')) or (b.get('mtime_ns') != a.get('mtime_ns'))
            else:
                is_mod = a.get('sha256') != b.get('sha256')
            if is_mod:
                entry = {
                    'path': logical_path, 'kind': 'modified',
                    'before_sha256': b.get('sha256'), 'before_size': b.get('size'),
                    'after_size': a['size'],
                }
                if a.get('sha256'):
                    entry['after_sha256'] = a['sha256']
                    diff_txt = _text_diff(b.get('data'), a.get('data'), rel)
                    if diff_txt:
                        entry['diff'] = diff_txt
                else:
                    entry['note'] = 'exceeds_snapshot_limit'
                changes.append(entry)
    return changes


def _text_diff(before_bytes, after_bytes, path_label):
    if before_bytes is not None and len(before_bytes) > MAX_DIFF_BYTES:
        return None
    if after_bytes is not None and len(after_bytes) > MAX_DIFF_BYTES:
        return None
    try:
        before_text = before_bytes.decode('utf-8') if before_bytes is not None else ''
        after_text = after_bytes.decode('utf-8') if after_bytes is not None else ''
    except UnicodeDecodeError:
        return None
    if '\x00' in before_text or '\x00' in after_text:
        return None
    if before_bytes is None:
        preview = after_text[:MAX_DIFF_CHARS]
        if len(after_text) > MAX_DIFF_CHARS:
            preview += '\n…(truncated)'
        return preview
    lines = list(difflib.unified_diff(
        before_text.splitlines(keepends=True),
        after_text.splitlines(keepends=True),
        fromfile='a/' + path_label,
        tofile='b/' + path_label,
        n=2,
    ))
    joined = ''.join(lines)
    if len(joined) > MAX_DIFF_CHARS:
        joined = joined[:MAX_DIFF_CHARS] + '\n…(truncated)'
    return joined


def diff_sandbox_vs_snapshot(store_filename, sandbox_info):
    """Scan the materialized sandbox after replay and return compact logical file changes."""
    if not sandbox_info or not sandbox_info.get('active'):
        return []
    blob_root = _blob_dir(store_filename)
    reverse = sandbox_info.get('reverse')
    changes = []

    for mount in sandbox_info.get('root_mounts') or []:
        orig_root = mount['orig_path'].rstrip('/')
        sb_root = Path(mount['sandbox_path'])
        before_files = mount.get('before_files') or {}
        passthrough_copied = mount.get('passthrough_copied') or {}
        after_files = {}
        if sb_root.is_dir():
            for dirpath, dirnames, filenames in os.walk(sb_root, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = [d for d in sorted(dirnames) if not (cur / d).is_symlink() and not _is_excluded_name(d)]
                for fname in sorted(filenames):
                    fpath = cur / fname
                    if fpath.is_symlink() or _is_excluded_name(fname):
                        continue
                    try:
                        rel = fpath.relative_to(sb_root).as_posix()
                        st = fpath.stat()
                    except OSError:
                        continue
                    if st.st_size > MAX_FILE_BYTES:
                        after_files[rel] = {'too_large': True, 'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
                        continue
                    try:
                        data = fpath.read_bytes()
                    except OSError:
                        continue
                    norm_data = data
                    if reverse is not None and len(data) <= MAX_DIFF_BYTES:
                        try:
                            text = data.decode('utf-8')
                            if '\x00' not in text:
                                unmapped = reverse(text)
                                if unmapped != text:
                                    norm_data = unmapped.encode('utf-8')
                        except UnicodeDecodeError:
                            pass
                    after_files[rel] = {'sha256': _file_sha256(norm_data), 'size': len(norm_data), 'data': norm_data}

        all_rels = sorted(set(before_files) | set(passthrough_copied) | set(after_files))
        for rel in all_rels:
            logical_path = f'{orig_root}/{rel}' if orig_root else rel
            b = before_files.get(rel)
            pc = passthrough_copied.get(rel) if b is None else None
            a = after_files.get(rel)
            if pc is not None:
                if a is None:
                    changes.append({
                        'path': logical_path, 'kind': 'deleted',
                        'before_size': pc.get('size'),
                    })
                elif a.get('too_large'):
                    if a.get('size') != pc.get('size') or a.get('mtime_ns') != pc.get('mtime_ns'):
                        changes.append({
                            'path': logical_path, 'kind': 'modified',
                            'before_size': pc.get('size'), 'after_size': a.get('size'),
                            'note': 'exceeds_snapshot_limit',
                        })
                else:
                    entry = {
                        'path': logical_path, 'kind': 'modified',
                        'before_size': pc.get('size'),
                        'after_size': a['size'], 'after_sha256': a['sha256'],
                    }
                    preview = _text_diff(None, a.get('data'), rel)
                    if preview:
                        entry['diff'] = preview
                    changes.append(entry)
                continue
            if b is None and a is not None:
                entry = {'path': logical_path, 'kind': 'added', 'after_size': a['size']}
                if a.get('sha256'):
                    entry['after_sha256'] = a['sha256']
                    preview = _text_diff(None, a.get('data'), rel)
                    if preview:
                        entry['diff'] = preview
                else:
                    entry['note'] = 'exceeds_snapshot_limit'
                changes.append(entry)
            elif b is not None and a is None:
                changes.append({
                    'path': logical_path, 'kind': 'deleted',
                    'before_sha256': b.get('sha256'), 'before_size': b.get('size'),
                })
            elif b is not None and a is not None:
                if a.get('too_large') or a.get('sha256') != b.get('sha256'):
                    entry = {
                        'path': logical_path, 'kind': 'modified',
                        'before_sha256': b.get('sha256'), 'before_size': b.get('size'),
                        'after_size': a.get('size'),
                    }
                    if a.get('sha256'):
                        entry['after_sha256'] = a['sha256']
                        b_bytes = _read_blob(blob_root, b.get('sha256'))
                        diff_txt = _text_diff(b_bytes, a.get('data'), rel)
                        if diff_txt:
                            entry['diff'] = diff_txt
                    else:
                        entry['note'] = 'exceeds_snapshot_limit'
                    changes.append(entry)

    for mount in sandbox_info.get('file_mounts') or []:
        sb_file = Path(mount['sandbox_path'])
        orig_path = mount['orig_path']
        b_sha = mount.get('before_sha256')
        b_size = mount.get('before_size')
        if not sb_file.is_file():
            changes.append({'path': orig_path, 'kind': 'deleted', 'before_sha256': b_sha, 'before_size': b_size})
            continue
        try:
            st = sb_file.stat()
            if st.st_size > MAX_FILE_BYTES:
                changes.append({'path': orig_path, 'kind': 'modified', 'before_sha256': b_sha, 'before_size': b_size, 'after_size': st.st_size, 'note': 'exceeds_snapshot_limit'})
                continue
            data = sb_file.read_bytes()
        except OSError:
            continue
        norm_data = data
        if reverse is not None and len(data) <= MAX_DIFF_BYTES:
            try:
                text = data.decode('utf-8')
                if '\x00' not in text:
                    unmapped = reverse(text)
                    if unmapped != text:
                        norm_data = unmapped.encode('utf-8')
            except UnicodeDecodeError:
                pass
        a_sha = _file_sha256(norm_data)
        if a_sha != b_sha:
            entry = {
                'path': orig_path, 'kind': 'modified',
                'before_sha256': b_sha, 'before_size': b_size,
                'after_sha256': a_sha, 'after_size': len(norm_data),
            }
            b_bytes = _read_blob(blob_root, b_sha)
            diff_txt = _text_diff(b_bytes, norm_data, Path(orig_path).name)
            if diff_txt:
                entry['diff'] = diff_txt
            changes.append(entry)

    changes.sort(key=lambda c: c['path'])
    return changes


def diff_manifests(store_filename, before_doc, after_doc):
    """Compare two captured snapshot manifests (e.g. execution before vs after)."""
    if not before_doc or not after_doc:
        return None
    blob_root = _blob_dir(store_filename)

    def _flatten(doc):
        out = {}
        for r in doc.get('roots') or []:
            prefix = r['path'].rstrip('/')
            for rel, meta in (r.get('files') or {}).items():
                out[f'{prefix}/{rel}' if prefix else rel] = meta
        for f in doc.get('files') or []:
            out.setdefault(f['path'], {'sha256': f.get('sha256'), 'size': f.get('size')})
        return out

    b_map = _flatten(before_doc)
    a_map = _flatten(after_doc)
    changes = []
    for path in sorted(set(b_map) | set(a_map)):
        b = b_map.get(path)
        a = a_map.get(path)
        if b is None and a is not None:
            entry = {'path': path, 'kind': 'added', 'after_sha256': a.get('sha256'), 'after_size': a.get('size')}
            a_bytes = _read_blob(blob_root, a.get('sha256'))
            preview = _text_diff(None, a_bytes, Path(path).name) if a_bytes is not None else None
            if preview:
                entry['diff'] = preview
            changes.append(entry)
        elif b is not None and a is None:
            changes.append({'path': path, 'kind': 'deleted', 'before_sha256': b.get('sha256'), 'before_size': b.get('size')})
        elif b.get('sha256') != a.get('sha256'):
            entry = {
                'path': path, 'kind': 'modified',
                'before_sha256': b.get('sha256'), 'before_size': b.get('size'),
                'after_sha256': a.get('sha256'), 'after_size': a.get('size'),
            }
            b_bytes = _read_blob(blob_root, b.get('sha256'))
            a_bytes = _read_blob(blob_root, a.get('sha256'))
            diff_txt = _text_diff(b_bytes, a_bytes, Path(path).name) if (b_bytes is not None and a_bytes is not None) else None
            if diff_txt:
                entry['diff'] = diff_txt
            changes.append(entry)
    return changes
