"""One portable package format; unbound nodes are not damaged packages.

Pack/install never execute handlers. Smoke is a read-only, conservative preflight,
not an environment repairer. Only an explicit Run creates tasks for the Engine.
"""
import base64
import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
from contextlib import closing, nullcontext

from loop_anything.runtime.timeline_model import validate_v2
from loop_anything.runtime.model import Invalid, Conflict
from loop_anything.runtime.implementations import options, default_id

FORMAT = 'loop-anything-package/2'
MANIFEST = 'loop.json'
MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 256
PRIVATE_PARTS = {'.git', '.loop-anything', '.state-loop', '.codex', '.ssh', '__pycache__', '.venv'}
ALIAS_PATTERN = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$')
MAX_ALIAS_HISTORY = 20


def initialize_aliases(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS loop_aliases (
            alias TEXT PRIMARY KEY,
            key TEXT NOT NULL,
            loop_id TEXT NOT NULL,
            version TEXT NOT NULL,
            previous_key TEXT,
            updated_at REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            history TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS loop_aliases_key ON loop_aliases(key);
        CREATE INDEX IF NOT EXISTS loop_aliases_loop ON loop_aliases(loop_id);
        CREATE TRIGGER IF NOT EXISTS loop_aliases_protect_delete
        BEFORE DELETE ON loop_definitions
        WHEN EXISTS (SELECT 1 FROM loop_aliases WHERE key = OLD.key)
        BEGIN
            SELECT RAISE(ABORT, 'Loop version is referenced by an active release alias; unalias it first');
        END;
    ''')


def validate_alias(alias):
    if not isinstance(alias, str) or not ALIAS_PATTERN.fullmatch(alias) or alias.startswith('pkg-'):
        raise Invalid('Release alias must match [a-zA-Z0-9][a-zA-Z0-9._-]{0,63} and must not start with pkg-')
    return alias


def _alias_record(row):
    try:
        history = json.loads((row['history'] if 'history' in row.keys() else '[]') or '[]')
    except (TypeError, ValueError):
        history = []
    return {
        'alias': row['alias'],
        'key': row['key'],
        'loop_id': row['loop_id'],
        'version': row['version'],
        'previous_key': row['previous_key'],
        'updated_at': row['updated_at'],
        'note': row['note'] or '',
        'history': history,
    }


def set_alias(store, alias, key, note=''):
    alias = validate_alias(alias)
    if not isinstance(key, str) or not key.strip():
        raise Invalid('key must be nonempty text')
    key = key.strip()
    if key.startswith('alias:'):
        raise Invalid('Alias target must be an immutable Loop package key, not another alias')
    if note is None:
        note = ''
    if not isinstance(note, str):
        raise Invalid('note must be text')
    note = note.strip()
    now = time.time()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM loop_definitions WHERE key=?', (alias,)).fetchone():
            raise Conflict('Release alias collides with an existing Loop key: ' + alias)
        target = db.execute(
            'SELECT d.key, d.document, l.archived_at FROM loop_definitions d LEFT JOIN loop_library l ON l.key=d.key WHERE d.key=?',
            (key,),
        ).fetchone()
        if target is None:
            raise Invalid('Unknown installed Loop key: ' + key)
        if target['archived_at'] is not None:
            raise Conflict('Cannot point release alias to an archived Loop version: ' + key)
        bp = json.loads(target['document'])
        loop_id = bp['id']
        version = str(bp.get('version', ''))
        prev = db.execute('SELECT * FROM loop_aliases WHERE alias=?', (alias,)).fetchone()
        if prev is not None:
            try:
                history = json.loads(prev['history'] or '[]')
            except (TypeError, ValueError):
                history = []
            if prev['key'] != key:
                previous_key = prev['key']
                history.append({
                    'from_key': prev['key'],
                    'to_key': key,
                    'from_loop_id': prev['loop_id'],
                    'from_version': prev['version'],
                    'to_loop_id': loop_id,
                    'to_version': version,
                    'at': now,
                    'note': note,
                })
            else:
                previous_key = prev['previous_key']
        else:
            previous_key = None
            history = [{
                'from_key': None,
                'to_key': key,
                'to_loop_id': loop_id,
                'to_version': version,
                'at': now,
                'note': note,
            }]
        history = history[-MAX_ALIAS_HISTORY:]
        db.execute(
            '''INSERT INTO loop_aliases(alias, key, loop_id, version, previous_key, updated_at, note, history)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(alias) DO UPDATE SET
                 key=excluded.key, loop_id=excluded.loop_id, version=excluded.version,
                 previous_key=excluded.previous_key, updated_at=excluded.updated_at,
                 note=excluded.note, history=excluded.history''',
            (alias, key, loop_id, version, previous_key, now, note, json.dumps(history, ensure_ascii=False)),
        )
        db.commit()
    return {
        'alias': alias,
        'key': key,
        'loop_id': loop_id,
        'version': version,
        'previous_key': previous_key,
        'updated_at': now,
        'note': note,
        'history': history,
    }


def delete_alias(store, alias):
    alias = validate_alias(alias)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        prev = db.execute('SELECT key, loop_id, version FROM loop_aliases WHERE alias=?', (alias,)).fetchone()
        if prev is None:
            raise Invalid('Unknown release alias: ' + alias)
        db.execute('DELETE FROM loop_aliases WHERE alias=?', (alias,))
        db.commit()
    return {
        'deleted': True,
        'alias': alias,
        'previous_key': prev['key'],
        'loop_id': prev['loop_id'],
        'version': prev['version'],
    }


def list_aliases(store, *, loop_id=None, key=None, _db=None):
    ctx = nullcontext(_db) if _db is not None else store.connection()
    with ctx as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='loop_aliases'").fetchone():
            return []
        filters, args = [], []
        if loop_id is not None:
            filters.append('loop_id=?')
            args.append(loop_id)
        if key is not None:
            filters.append('key=?')
            args.append(key)
        where = ' WHERE ' + ' AND '.join(filters) if filters else ''
        rows = db.execute('SELECT * FROM loop_aliases' + where + ' ORDER BY alias ASC', args).fetchall()
        return [_alias_record(r) for r in rows]


def resolve_key(db, key_or_alias):
    """Resolve either an immutable Loop key or a release alias (`alias:<name>` or `<name>`)."""
    if not isinstance(key_or_alias, str) or not key_or_alias.strip():
        raise Invalid('Loop key or alias must be nonempty text')
    raw = key_or_alias.strip()
    ctx = db.connection() if hasattr(db, 'connection') else nullcontext(db)
    with ctx as conn:
        has_aliases = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='loop_aliases'").fetchone())
        if raw.startswith('alias:'):
            alias_name = validate_alias(raw[6:])
            if not has_aliases:
                raise Invalid('Unknown release alias: ' + alias_name)
            row = conn.execute('SELECT alias, key, loop_id, version FROM loop_aliases WHERE alias=?', (alias_name,)).fetchone()
            if row is None:
                raise Invalid('Unknown release alias: ' + alias_name)
            if not conn.execute('SELECT 1 FROM loop_definitions WHERE key=?', (row[1],)).fetchone():
                raise Invalid('Release alias target is missing: ' + row[1])
            return {'key': row[1], 'alias': row[0], 'loop_id': row[2], 'version': row[3]}
        if conn.execute('SELECT 1 FROM loop_definitions WHERE key=?', (raw,)).fetchone():
            return {'key': raw, 'alias': None}
        if has_aliases and not raw.startswith('pkg-') and ALIAS_PATTERN.fullmatch(raw):
            row = conn.execute('SELECT alias, key, loop_id, version FROM loop_aliases WHERE alias=?', (raw,)).fetchone()
            if row is not None:
                if not conn.execute('SELECT 1 FROM loop_definitions WHERE key=?', (row[1],)).fetchone():
                    raise Invalid('Release alias target is missing: ' + row[1])
                return {'key': row[1], 'alias': row[0], 'loop_id': row[2], 'version': row[3]}
        raise Invalid('Unknown loop_definition')


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def manifest_bytes(document):
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()


def file_hash(content):
    return hashlib.sha256(content).hexdigest()


def member_path(name):
    if not isinstance(name, str) or not name or '\\' in name or ':' in name or '\x00' in name:
        raise Invalid('Invalid package path: ' + str(name))
    path = PurePosixPath(name)
    if path.is_absolute() or any(p in ('', '.', '..') for p in name.split('/')):
        raise Invalid('Package path must be relative without dot segments: ' + name)
    if any(p.casefold() in PRIVATE_PARTS or p.casefold() == '.env' or p.casefold().startswith('.env.') for p in path.parts):
        raise Invalid('Private/runtime files cannot be packaged: ' + name)
    return name


def validate_skill_files(bp, files=None):
    skills = [bp.get('handbook', {})]
    for node in bp['nodes'].values():
        skills.extend(node.get('skills', []))
        skills.extend({'path': r['skill_path']} for r in node.get('routes', []) if 'skill_path' in r)
    for skill in skills:
        if 'path' in skill:
            path = member_path(skill['path'])
            if files is not None and path not in files:
                raise Invalid('Skill entry is missing from package assets: ' + path)


def resolve_skill(database, key, skill):
    """Return a local entry path without rewriting the portable Skill binding."""
    result = copy.deepcopy(skill)
    if 'path' in result:
        document, root = load_installed(database, key)
        relative = member_path(result['path'])
        path = (root / relative).resolve()
        if relative not in document['files'] or root.resolve() not in path.parents or not path.is_file():
            raise Invalid('Installed Skill entry is unavailable: ' + relative)
        result['resolved_path'] = str(path)
    return result


def validate_document(document):
    if not isinstance(document, dict) or set(document) - {'format', 'loop_definition', 'implementations', 'checks', 'files', 'requires'}:
        raise Invalid('Package document accepts loop_definition, optional implementations/checks and package metadata only')
    bp, implementations = document.get('loop_definition'), document.get('implementations', {})
    report = validate_v2(copy.deepcopy(bp) if isinstance(bp, dict) else bp, implementations)
    if not report['valid']:
        raise Invalid('; '.join(report['errors']))
    from loop_anything.capabilities import required_capabilities, require_supported
    require_supported(document.get('requires', []))
    needed = required_capabilities(bp, implementations)
    require_supported(needed)
    if 'format' in document and set(needed) - set(document.get('requires', [])):
        raise Invalid('Package manifest omits required capabilities: ' + ', '.join(sorted(set(needed) - set(document.get('requires', [])))))
    validate_skill_files(bp)
    checks = document.get('checks', {})
    if not isinstance(checks, dict) or set(checks) - {'paths', 'env', 'programs'}:
        raise Invalid('checks supports paths, env and programs only')
    for name, items in checks.items():
        if not isinstance(items, list) or not all(isinstance(x, str) and x and '\x00' not in x for x in items):
            raise Invalid('checks.' + name + ' must be a nonempty-string array')
        if name == 'env' and any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', x) for x in items):
            raise Invalid('Invalid required environment variable name')
    if not isinstance(document.get('files', {}), dict):
        raise Invalid('files must be a manifest object')
    return report


def effective_definition(document):
    """Keep package capability requirements when editing or running its definition."""
    document = export_document(document)
    result = copy.deepcopy(document['loop_definition'])
    required = sorted(set(result.get('requires', [])) | set(document.get('requires', [])))
    if required:result['requires'] = required
    return result


def make_archive(document, assets=None):
    """assets maps explicit relative names to (bytes, executable). No filesystem scan."""
    from loop_anything.capabilities import required_capabilities
    if not isinstance(document, dict):
        raise Invalid('Package document must be an object')
    from loop_anything.capabilities import require_supported
    require_supported(document.get('requires', []))
    document = export_document(document)
    needed = sorted(set(document.get('requires', [])) | set(required_capabilities(document['loop_definition'], document.get('implementations', {}))))
    document['format'] = FORMAT
    if needed:document['requires'] = needed
    validate_document(document)
    assets = dict(assets or {})
    from loop_anything.packaging.configuration import TEMPLATE, template
    if TEMPLATE not in assets:
        assets[TEMPLATE] = ((json.dumps(template(document), ensure_ascii=False, indent=2) + '\n').encode(), False)
    if set(document.get('files', {})) - set(assets):
        raise Invalid('Existing manifest declares assets that were not supplied; explicitly include them instead of silently dropping files')
    if len(assets) >= MAX_FILES:
        raise Invalid('Too many package files')
    manifest = copy.deepcopy(document)
    manifest.update(format=document['format'], implementations=copy.deepcopy(document.get('implementations', {})), files={})
    total, seen = 0, set()
    for name, (data, executable) in assets.items():
        member_path(name)
        if name.casefold() == MANIFEST or name.casefold() in seen:
            raise Invalid('Reserved or duplicate package path: ' + name)
        seen.add(name.casefold())
        if not isinstance(data, bytes) or type(executable) is not bool:
            raise Invalid('Invalid asset data')
        total += len(data)
        if total > MAX_BYTES:
            raise Invalid('Package exceeds 20 MiB uncompressed limit')
        manifest['files'][name] = {'sha256': file_hash(data), 'executable': executable}
    for name in seen:
        if any(str(parent) in seen for parent in PurePosixPath(name).parents if str(parent) != '.'):
            raise Invalid('File/directory path collision: ' + name)
    encoded = manifest_bytes(manifest)
    if total + len(encoded) > MAX_BYTES:
        raise Invalid('Package exceeds 20 MiB uncompressed limit')
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data, executable in [(MANIFEST, encoded, False)] + [(n, assets[n][0], assets[n][1]) for n in sorted(assets)]:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
            archive.writestr(info, data)
    return out.getvalue()


def read_archive(data):
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise Invalid('Loop package must be a ZIP of at most 20 MiB')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_BYTES:
                raise Invalid('Package exceeds file count or expanded size limit')
            seen, contents = set(), {}
            for info in infos:
                name = member_path(info.filename)
                kind = stat.S_IFMT(info.external_attr >> 16)
                if kind not in (0, stat.S_IFREG) or info.is_dir() or info.flag_bits & 1:
                    raise Invalid('Only regular unencrypted files are allowed: ' + name)
                folded = name.casefold()
                if folded in seen:
                    raise Invalid('Duplicate package path: ' + name)
                seen.add(folded)
                contents[name] = archive.read(info)
            for name in seen:
                if any(str(parent) in seen for parent in PurePosixPath(name).parents if str(parent) != '.'):
                    raise Invalid('File/directory path collision: ' + name)
        if MANIFEST not in contents:
            raise Invalid('Package is missing loop.json')
        document = json.loads(contents.pop(MANIFEST))
        validate_document(document)
        if set(contents) != set(document.get('files', {})):
            raise Invalid('Manifest must declare the exact package file list')
        assets = {}
        for name, metadata in document['files'].items():
            if not isinstance(metadata, dict) or set(metadata) != {'sha256', 'executable'} or type(metadata['executable']) is not bool:
                raise Invalid('Invalid file metadata: ' + name)
            if metadata['sha256'] != file_hash(contents[name]):
                raise Invalid('File checksum mismatch: ' + name)
            assets[name] = (contents[name], metadata['executable'])
        validate_skill_files(document['loop_definition'], assets)
        fingerprint = file_hash(json_bytes(document))
        return document, assets, 'pkg-' + fingerprint, fingerprint
    except (zipfile.BadZipFile, UnicodeError, json.JSONDecodeError, RuntimeError, NotImplementedError) as exc:
        raise Invalid('Invalid Loop archive: ' + str(exc)) from exc


def collect_assets(root, includes):
    """Only explicit --include files/directories; reject symlinks, never follow them."""
    root = Path(root).resolve()
    assets = {}
    for include in includes:
        member_path(include)
        source = root / include
        for part in [source] + list(source.parents):
            if part == root:
                break
            if part.is_symlink():
                raise Invalid('Cannot package symlink: ' + include)
        paths = sorted(source.rglob('*')) if source.is_dir() else [source]
        for file in paths:
            relative = file.relative_to(root).as_posix()
            member_path(relative)
            if file.is_symlink():
                raise Invalid('Cannot package symlink: ' + relative)
            if file.is_dir():
                continue
            if not file.is_file():
                raise Invalid('Missing/nonregular package file: ' + relative)
            if file.stat().st_size > MAX_BYTES:
                raise Invalid('Asset exceeds package size limit')
            assets[relative] = (file.read_bytes(), bool(file.stat().st_mode & 0o111))
            if len(assets) >= MAX_FILES or sum(len(a[0]) for a in assets.values()) > MAX_BYTES:
                raise Invalid('Package exceeds file count or expanded size limit')
    return assets


def effective_implementations(document, root):
    """Resolve ONLY the package-defined cwd base. Never rewrite command arguments."""
    implementations = copy.deepcopy(document.get('implementations', {}))
    if root is None:
        return implementations
    for implementation in (v for entry in implementations.values() for v in options(entry).values()):
        if 'command' in implementation or 'observe' in implementation:
            directory = Path(implementation.get('cwd', '.'))
            implementation['cwd'] = str(directory if directory.is_absolute() else Path(root) / directory)
    return implementations


def _child_loop_installed(database, child_key):
    if not child_key or not isinstance(child_key, str):
        return False
    db_path = Path(database).resolve()
    if not db_path.is_file():
        return False
    uri = db_path.as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('loop_packages','loop_definitions','loop_aliases')")}
            target_key = child_key.strip()
            if target_key.startswith('alias:'):
                alias_name = target_key[6:]
                if 'loop_aliases' not in tables or not alias_name:
                    return False
                row = db.execute('SELECT key FROM loop_aliases WHERE alias=? LIMIT 1', (alias_name,)).fetchone()
                if not row:
                    return False
                target_key = row[0]
            else:
                for table in ('loop_packages', 'loop_definitions'):
                    if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE key=? LIMIT 1', (target_key,)).fetchone():
                        return True
                if 'loop_aliases' in tables and not target_key.startswith('pkg-'):
                    row = db.execute('SELECT key FROM loop_aliases WHERE alias=? LIMIT 1', (target_key,)).fetchone()
                    if not row:
                        return False
                    target_key = row[0]
                else:
                    return False
            for table in ('loop_packages', 'loop_definitions'):
                if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE key=? LIMIT 1', (target_key,)).fetchone():
                    return True
    except sqlite3.Error:
        return False
    return False


def smoke(document, root, configuration=None, *, database=None):
    """No subprocess, imports, network, writes, dependency installation or repairs."""
    report = validate_document(document)
    from loop_anything.packaging.configuration import apply
    execution_document = apply(document, configuration) if configuration is not None else document
    if configuration is not None:
        report = validate_v2(copy.deepcopy(execution_document['loop_definition']), execution_document.get('implementations', {}))
    root = Path(root)
    checks = []
    def add(kind, target, passed, detail, node=None, implementation=None):
        checks.append({'kind': kind, 'target': target, 'status': 'pass' if passed else 'fail', 'detail': detail, 'node': node, 'implementation': implementation})
    def same_file(file, expected):
        try:
            return file.is_file() and file.stat().st_size <= MAX_BYTES and file_hash(file.read_bytes()) == expected
        except OSError:
            return False
    def executable_exists(command, directory):
        if '/' in command or '\\' in command:
            target = Path(command) if Path(command).is_absolute() else directory / command
            return bool(shutil.which(str(target))) if os.name == 'nt' else target.is_file() and os.access(target, os.X_OK)
        # Relative PATH entries are evaluated in the handler's declared cwd.
        search_path = os.pathsep.join(p if Path(p).is_absolute() else str(directory / p)
                                      for p in os.get_exec_path())
        return bool(shutil.which(command, path=search_path))
    manifest_file = root / MANIFEST
    try:
        manifest_ok = manifest_file.is_file() and manifest_bytes(json.loads(manifest_file.read_bytes())) == manifest_bytes(document)
    except (OSError, ValueError):
        manifest_ok = False
    add('manifest', MANIFEST, manifest_ok, 'Installed manifest must match the registered definition.')
    for name in report['unbound_nodes']:
        add('implementation', name, False, 'Node has no implementation implementation; package remains valid and shareable.', name)
    for name, metadata in document.get('files', {}).items():
        file = root / name
        valid = same_file(file, metadata['sha256'])
        add('asset', name, valid, 'Installed asset matches manifest.' if valid else 'Asset missing or changed.')
    candidates = [(node, ident, config) for node, entry in effective_implementations(execution_document, root).items() for ident, config in options(entry).items()]
    if execution_document['loop_definition'].get('flow_agent'):
        from loop_anything.runtime.flow_agent import NODE, effective
        candidates.append((NODE,'default',effective(execution_document['loop_definition']['flow_agent'],root)))
    for name, ident, implementation in candidates:
        directory = Path(implementation.get('cwd', str(root)))
        if 'command' in implementation or 'observe' in implementation:
            add('cwd', str(directory), directory.is_dir(), 'Declared working directory; never created by smoke.', name, ident)
        for field in ('command', 'observe'):
            argv = implementation.get(field)
            if not argv:
                continue
            command = argv[0]
            found = executable_exists(command, directory)
            add('executable', command, found, 'Executable lookup only; command is not invoked.', name, ident)
            # Explicit script entrypoints only. Arbitrary CLI flag semantics are not guessed.
            if len(argv) > 1 and not argv[1].startswith('-') and Path(argv[1]).suffix in ('.py', '.sh', '.js', '.mjs'):
                script = Path(argv[1]) if Path(argv[1]).is_absolute() else directory / argv[1]
                add('script', str(script), script.is_file() and os.access(script, os.R_OK), 'Script existence/readability only.', name, ident)
        if implementation.get('terminal'):
            add('terminal_host', name, os.name == 'posix', 'Interactive PTY requires macOS/Linux; ordinary command output works without a PTY.', name, ident)
        if implementation.get('kind') == 'loop':
            child_key = (implementation.get('loop') or {}).get('key', '')
            if database is not None:
                found = _child_loop_installed(database, child_key)
                add('child_loop', child_key, found,
                    'Referenced child Loop is installed.' if found else 'Referenced child Loop key is not installed on this platform.',
                    name, ident)
            else:
                checks.append({'kind': 'child_loop', 'target': child_key, 'status': 'unknown', 'node': name, 'implementation': ident,
                               'detail': 'Child Loop presence requires checking against the target platform database.'})
        if implementation.get('kind') == 'agent' and implementation.get('command') and not implementation.get('dispatch'):
            host_note = (' Executes on the platform service machine unless an executor or start_run(agent_executor=...) is configured.'
                         if not implementation.get('executor') else '')
            checks.append({'kind': 'agent_access', 'target': str(directory), 'status': 'unknown', 'node': name, 'implementation': ident,
                           'detail': 'Agent trust, login and model access are controlled by the user. Check this exact cwd with the configured Agent; the platform never changes trust settings or cwd.' + host_note})
        if (implementation.get('kind') in ('agent', 'command', 'external')
                and (implementation.get('kind') != 'agent' or implementation.get('command'))
                and not implementation.get('executor') and not implementation.get('dispatch')):
            checks.append({'kind': 'execution_host', 'target': 'service_machine', 'status': 'unknown', 'node': name, 'implementation': ident,
                           'detail': 'No executor or dispatch configured; executes directly on the platform service machine unless overridden by loop_config or start_run.'})
        if implementation.get('kind') in ('event', 'approval') or implementation.get('kind') == 'agent' and not implementation.get('command'):
            checks.append({'kind': 'manual_or_event', 'target': name, 'status': 'unknown',
                           'detail': 'Explicit implementation waits for external input; no automatic executor is configured.'})
    for path in document.get('checks', {}).get('paths', []):
        target = Path(path) if Path(path).is_absolute() else root / path
        add('path', path, target.exists(), 'Author-declared path; not rewritten.')
    for name in document.get('checks', {}).get('programs', []):
        add('program', name, executable_exists(name, root), 'Author-declared executable; not invoked.')
    for name in document.get('checks', {}).get('env', []):
        add('env', name, bool(os.environ.get(name)), 'Presence only; value is never included in the report.')
    checks.append({'kind': 'runtime', 'status': 'unknown', 'target': 'external behavior',
                   'detail': 'Imports, arbitrary command arguments, model access, external services and business results are not tested.'})
    return {'package_valid': True, 'startable': not any(c['status'] == 'fail' and c['kind'] in ('manifest', 'asset') for c in checks), 'ready': not any(c['status'] == 'fail' for c in checks),
            'unbound_nodes': report['unbound_nodes'], 'checks': checks,
            'notice': 'Read-only preflight, not a guarantee of successful execution. No configuration or files were repaired.'}


def load_installed(database, key):
    """Read-only even when smoke is the first CLI command in an empty directory."""
    uri = Path(database).resolve().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute('SELECT document, root, digest FROM loop_packages WHERE key=?', (key,)).fetchone()
    except sqlite3.Error as exc:
        raise Invalid('No installed package database: ' + str(exc)) from exc
    if row is None:
        raise Invalid('Unknown installed package')
    root=Path(database).resolve().parent/'packages'/row[2]
    return json.loads(row[0]), root


def install(store, data):
    document, assets, key, fingerprint = read_archive(data)
    parent = Path(store.filename).resolve().parent / 'packages'
    parent.mkdir(parents=True, exist_ok=True)
    root = parent / fingerprint
    # A single transaction serializes installation across platform processes.
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT document, root FROM loop_packages WHERE key=?', (key,)).fetchone()
        if existing and (json.loads(existing[0]) != document or existing[1] != str(root) and not getattr(store,'hosting_team',False)):
            raise Conflict('Package identity already installed with different content/location')
        encoded = manifest_bytes(document)
        if root.is_symlink():
            raise Conflict('Existing package directory is not a valid installation')
        if root.exists():
            for check in smoke(document, root)['checks']:
                if check['kind'] in ('manifest', 'asset') and check['status'] == 'fail':
                    raise Conflict('Installed package file changed; do not overwrite: ' + check['target'])
        else:
            with tempfile.TemporaryDirectory(prefix='.install-', dir=str(parent)) as temporary:
                staging = Path(temporary) / 'package'
                staging.mkdir()
                (staging / MANIFEST).write_bytes(encoded)
                for name, (content, executable) in assets.items():
                    target = staging / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    target.chmod(0o755 if executable else 0o644)
                staging.rename(root)
        # Keep the author's document untouched; cwd resolution is installation metadata.
        bound = effective_implementations(document, root)
        db.execute('INSERT OR IGNORE INTO loop_packages(key,digest,root,document) VALUES (?,?,?,?)',
                   (key,fingerprint,str(root),json.dumps(document)))
        if getattr(store,'hosting_team',False):db.execute('UPDATE loop_packages SET root=? WHERE key=?',(str(root),key))
        db.execute('INSERT OR IGNORE INTO loop_definitions VALUES (?,?,?,?)',
                   (key, fingerprint, json.dumps(effective_definition(document)), json.dumps(bound)))
        db.commit()
    from loop_anything.packaging.configuration import initialize_file
    config_path = initialize_file(store.filename, key, document, root)
    return {'key': key, 'loop_definition_id': document['loop_definition']['id'], 'version': document['loop_definition']['version'],
            'root': str(root), 'config_path': config_path, 'unbound_nodes': validate_document(document)['unbound_nodes'],
            'installed': True, 'started': False}


def decode_assets(items):
    if not isinstance(items, list) or len(items) >= MAX_FILES:
        raise Invalid('Invalid asset list')
    assets = {}
    for item in items:
        name = member_path(item['path'])
        if name in assets:
            raise Invalid('Duplicate asset: ' + name)
        try:
            data = base64.b64decode(item['base64'], validate=True)
        except (ValueError, TypeError) as exc:
            raise Invalid('Invalid asset encoding') from exc
        assets[name] = (data, item.get('executable', False))
        if name == MANIFEST or sum(len(v[0]) for v in assets.values()) > MAX_BYTES:
            raise Invalid('Reserved asset path or package size limit exceeded')
    return assets


def installed_asset(document, root, name):
    """Read and verify one declared file, without walking the rest of the package."""
    relative = member_path(name)
    spec = document['files'].get(relative)
    if spec is None:
        raise Invalid('Unknown package file: '+relative)
    base = Path(root).resolve()
    path = (base / relative).resolve()
    if base not in path.parents or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise Invalid('Installed package file is unavailable: '+relative)
    content = path.read_bytes()
    if file_hash(content) != spec['sha256']:
        raise Invalid('Installed package file changed: '+relative)
    return content, spec['executable']


def installed_assets(document, root):
    return {name: installed_asset(document, root, name) for name in document['files']}


def export_document(document):
    return copy.deepcopy(document)


def import_draft(store, data):
    """Load a validated package as an editable draft."""
    document, assets, _, _ = read_archive(data)
    return store.save_draft(effective_definition(document), document.get('implementations', {}),
        assets=[{'path': name, 'base64': base64.b64encode(value[0]).decode(), 'executable': value[1]}
                for name, value in assets.items()], checks=document.get('checks', {}))
