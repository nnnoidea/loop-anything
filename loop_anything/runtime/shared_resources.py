"""A workspace catalog of resource references, published previews, and memory hooks."""
import copy
import json
import logging
import re
import threading
import time
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from loop_anything.runtime.model import Conflict, Invalid, contract

_LOG = logging.getLogger(__name__)
_MEMORY_PROVIDER_NAME = re.compile(r'^[a-z0-9][a-z0-9_.:-]{0,79}$')
_MEMORY_LOCK = threading.RLock()
_MEMORY_PROVIDERS = {}


RESOURCE_ID = {'type': 'string', 'maxLength': 80, 'pattern': '^[a-z0-9][a-z0-9_-]*$(?!\\n)'}
REFERENCES = {'type': 'array', 'items': RESOURCE_ID, 'uniqueItems': True, 'maxItems': 32}
_INTERNAL_HASH_PREFIXES = ('#work/', '#run/', '#edit/', '#loop/', '#resources', '#loop_definitions')


def text(max_length, min_length=1):
    return {'type': 'string', 'minLength': min_length, 'maxLength': max_length}


def object_fields(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


PREVIEW = object_fields({
    'summary': text(1600, 0),
    'facts': {'type': 'array', 'maxItems': 8,
              'items': object_fields({'label': text(60), 'value': text(100)}, ('label', 'value'))},
    'sections': {'type': 'array', 'maxItems': 6, 'items': object_fields({
        'title': text(100),
        'items': {'type': 'array', 'maxItems': 20, 'items': object_fields({
            'title': text(240), 'text': text(900), 'details': text(1200),
            'link': text(2000), 'link_label': text(60), 'timeline_id': text(80),
        }, ('title', 'text'))},
    }, ('title', 'items'))},
})

REGISTRATION = object_fields({
    'resource_id': RESOURCE_ID,
    'revision': {'type': 'integer', 'minimum': 0},
    'name': text(160),
    'location': text(2000),
    'skill': text(2000),
    'description': text(1400, 0),
    'preview': PREVIEW,
}, ('resource_id', 'revision', 'name', 'location', 'skill'))


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS shared_resources (
        id TEXT PRIMARY KEY, revision INTEGER NOT NULL, updated_at REAL NOT NULL, document TEXT NOT NULL
    )''')


def _valid_http_url(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None
                and '\\' not in value and not any(char.isspace() for char in value)):
            _ = parsed.port
            return True
    except ValueError:
        pass
    return False


def locator_kind(value, label):
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise Invalid(label + ' contains space padding or control characters')
    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute():
        return 'path'
    if _valid_http_url(value):
        return 'url'
    raise Invalid(label + ' must be an absolute path or an HTTP(S) URL without embedded credentials')


def _validate_preview_links(preview):
    if not isinstance(preview, dict):
        return
    for section in preview.get('sections') or []:
        for item in section.get('items') or []:
            link = item.get('link')
            if link is None:
                continue
            if link != link.strip() or any(ord(c) < 32 for c in link):
                raise Invalid('Preview item link contains invalid whitespace or control characters')
            if link.startswith(_INTERNAL_HASH_PREFIXES) and not any(c.isspace() for c in link):
                continue
            if _valid_http_url(link):
                continue
            raise Invalid('Preview item link must be an HTTP(S) URL or a workbench route hash (#work/..., #run/..., #edit/...)')


def _entry(row, include_preview):
    doc = json.loads(row['document'])
    if not include_preview:
        doc.pop('preview', None)
    return dict(doc, id=row['id'], revision=row['revision'], updated_at=row['updated_at'])


def list_resources(store):
    with store.connection() as db:
        return [_entry(row, False) for row in db.execute('SELECT * FROM shared_resources ORDER BY id')]


def read_resource(store, resource_id):
    with store.connection() as db:
        row = db.execute('SELECT * FROM shared_resources WHERE id=?', (resource_id,)).fetchone()
    if row is None:
        raise Invalid('Shared resource is not registered: ' + resource_id)
    return _entry(row, True)


def set_resource(store, arguments):
    contract(arguments, REGISTRATION, 'Resource registration')
    resource_id, revision = arguments['resource_id'], arguments['revision']
    name, location, skill = arguments['name'], arguments['location'], arguments['skill']
    description, preview = arguments.get('description', ''), arguments.get('preview')
    if not name.strip():
        raise Invalid('Resource name is required')
    location_kind = locator_kind(location, 'Resource location')
    skill_kind = locator_kind(skill, 'Skill entry')
    if preview is not None:
        _validate_preview_links(preview)
    doc = dict(name=name, description=description, location=location, location_kind=location_kind,
               skill=skill, skill_kind=skill_kind)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT * FROM shared_resources WHERE id=?', (resource_id,)).fetchone()
        if revision != (current['revision'] if current else 0):
            raise Conflict('Shared resource changed; reload the entry before saving')
        if preview is not None:
            doc['preview'] = preview
        elif current:
            doc['preview'] = json.loads(current['document']).get('preview', {})
        now = time.time()
        db.execute('''INSERT INTO shared_resources VALUES (?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, updated_at=excluded.updated_at, document=excluded.document''',
                   (resource_id, revision + 1, now, json.dumps(doc, ensure_ascii=False)))
        db.commit()
    return dict(doc, id=resource_id, revision=revision + 1, updated_at=now)


def update_preview(store, resource_id, revision, preview):
    contract(resource_id, RESOURCE_ID, 'resource_id')
    if type(revision) is not int or revision < 1:
        raise Invalid('revision must be a positive integer matching the current resource revision')
    contract(preview, PREVIEW, 'preview')
    _validate_preview_links(preview)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT * FROM shared_resources WHERE id=?', (resource_id,)).fetchone()
        if current is None:
            raise Invalid('Shared resource is not registered: ' + resource_id)
        if revision != current['revision']:
            raise Conflict('Shared resource changed; reload the entry before updating preview')
        doc = json.loads(current['document'])
        doc['preview'] = preview
        now = time.time()
        db.execute('UPDATE shared_resources SET revision=?, updated_at=?, document=? WHERE id=?',
                   (revision + 1, now, json.dumps(doc, ensure_ascii=False), resource_id))
        db.commit()
    return dict(doc, id=resource_id, revision=revision + 1, updated_at=now)


def referencing_loops(store, resource_id):
    refs = []
    with store.connection() as db:
        cat_rows = db.execute(
            "SELECT d.key, d.document FROM loop_definitions d "
            "LEFT JOIN loop_library l ON l.key=d.key WHERE l.archived_at IS NULL ORDER BY d.key"
        ).fetchall()
        draft_rows = db.execute(
            "SELECT d.id, d.revision, json_extract(d.document,'$.loop_definition') AS bp "
            "FROM loop_drafts d LEFT JOIN loop_library l ON l.key=d.id "
            "WHERE l.archived_at IS NULL ORDER BY d.updated_at DESC, d.id"
        ).fetchall()
    for row in cat_rows:
        bp = json.loads(row['document']) if row['document'] else {}
        nodes = [
            {'id': nid, 'label': n.get('label') or nid}
            for nid, n in (bp.get('nodes') or {}).items()
            if resource_id in (n.get('resources') or [])
        ]
        if nodes:
            refs.append({
                'kind': 'installed', 'id': row['key'],
                'loop_id': bp.get('id', ''), 'name': bp.get('name') or bp.get('id', ''),
                'version': bp.get('version', ''), 'nodes': nodes,
            })
    for row in draft_rows:
        bp = json.loads(row['bp']) if row['bp'] else {}
        nodes = [
            {'id': nid, 'label': n.get('label') or nid}
            for nid, n in (bp.get('nodes') or {}).items()
            if resource_id in (n.get('resources') or [])
        ]
        if nodes:
            refs.append({
                'kind': 'draft', 'id': row['id'], 'revision': row['revision'],
                'loop_id': bp.get('id', ''), 'name': bp.get('name') or bp.get('id', ''),
                'version': bp.get('version', ''), 'nodes': nodes,
            })
    return refs


def usage_counts(store):
    counts = {}
    seen_per_resource = {}
    with store.connection() as db:
        cat_rows = db.execute(
            "SELECT d.key, d.document FROM loop_definitions d "
            "LEFT JOIN loop_library l ON l.key=d.key WHERE l.archived_at IS NULL"
        ).fetchall()
        draft_rows = db.execute(
            "SELECT d.id, json_extract(d.document,'$.loop_definition') AS bp "
            "FROM loop_drafts d LEFT JOIN loop_library l ON l.key=d.id WHERE l.archived_at IS NULL"
        ).fetchall()
    for ident, raw in [(r['key'], r['document']) for r in cat_rows] + [(r['id'], r['bp']) for r in draft_rows]:
        bp = json.loads(raw) if raw else {}
        loop_id = bp.get('id') or ident
        for node in (bp.get('nodes') or {}).values():
            for rid in (node.get('resources') or []):
                seen_per_resource.setdefault(rid, set()).add(loop_id)
    for rid, loop_ids in seen_per_resource.items():
        counts[rid] = len(loop_ids)
    return counts


def resolve(store, node):
    ids = node.get('resources', [])
    if not ids:
        return []
    with store.connection() as db:
        rows = db.execute('SELECT * FROM shared_resources WHERE id IN (%s)' % ','.join('?' for _ in ids), ids)
        resources = {row['id']: dict(_entry(row, False), status='registered') for row in rows}
    return [resources.get(resource_id, {'id': resource_id, 'status': 'missing',
                                         'message': 'Shared resource is not registered on the source platform'})
            for resource_id in ids]


class MemoryProvider:
    """Lightweight pluggable read/write hook for external experiment memory backends."""

    def __init__(self, name, *, on_read=None, on_write=None, description='', priority=100):
        if not isinstance(name, str) or not _MEMORY_PROVIDER_NAME.fullmatch(name):
            raise Invalid('Memory provider name must start with a lowercase letter/digit and contain only [a-z0-9_.:-]')
        if on_read is not None and not callable(on_read):
            raise Invalid('Memory provider on_read must be callable')
        if on_write is not None and not callable(on_write):
            raise Invalid('Memory provider on_write must be callable')
        if on_read is None and on_write is None:
            raise Invalid('Memory provider must supply at least one of on_read or on_write')
        if not isinstance(description, str):
            raise Invalid('Memory provider description must be text')
        if type(priority) is not int:
            raise Invalid('Memory provider priority must be an integer')
        self.name = name
        self.on_read = on_read
        self.on_write = on_write
        self.description = description
        self.priority = priority

    def metadata(self):
        return {
            'name': self.name,
            'description': self.description,
            'priority': self.priority,
            'has_read': self.on_read is not None,
            'has_write': self.on_write is not None,
        }


def register_memory_provider(name, *, on_read=None, on_write=None, description='', priority=100, replace=False):
    """Register a pluggable memory/knowledge hook. No-op by default when none are registered."""
    if isinstance(name, MemoryProvider):
        if on_read is not None or on_write is not None:
            raise Invalid('Pass either a MemoryProvider instance or name with on_read/on_write callbacks')
        provider = name
    else:
        provider = MemoryProvider(name, on_read=on_read, on_write=on_write, description=description, priority=priority)
    with _MEMORY_LOCK:
        if provider.name in _MEMORY_PROVIDERS and not replace:
            raise Conflict('Memory provider is already registered: ' + provider.name)
        _MEMORY_PROVIDERS[provider.name] = provider
    return provider.metadata()


def unregister_memory_provider(name):
    with _MEMORY_LOCK:
        return _MEMORY_PROVIDERS.pop(name, None) is not None


def clear_memory_providers():
    with _MEMORY_LOCK:
        _MEMORY_PROVIDERS.clear()


def get_memory_provider(name):
    with _MEMORY_LOCK:
        return _MEMORY_PROVIDERS.get(name)


def list_memory_providers():
    with _MEMORY_LOCK:
        ordered = sorted(_MEMORY_PROVIDERS.values(), key=lambda p: (p.priority, p.name))
        return [p.metadata() for p in ordered]


def _selected_providers(names, capability):
    with _MEMORY_LOCK:
        if not _MEMORY_PROVIDERS:
            return []
        allow = set(names) if names is not None else None
        items = [
            p for p in _MEMORY_PROVIDERS.values()
            if (allow is None or p.name in allow) and getattr(p, capability) is not None
        ]
    items.sort(key=lambda p: (p.priority, p.name))
    return items


def _normalize_memory_items(provider_name, raw):
    if raw is None or raw == '' or raw == [] or raw == {}:
        return []
    if isinstance(raw, str):
        return [{'provider': provider_name, 'text': raw}]
    if isinstance(raw, dict):
        item = copy.deepcopy(raw)
        item.setdefault('provider', provider_name)
        return [item]
    if isinstance(raw, (list, tuple)):
        normalized = []
        for entry in raw:
            if entry is None or entry == '' or entry == {}:
                continue
            if isinstance(entry, str):
                normalized.append({'provider': provider_name, 'text': entry})
            elif isinstance(entry, dict):
                item = copy.deepcopy(entry)
                item.setdefault('provider', provider_name)
                normalized.append(item)
            else:
                normalized.append({'provider': provider_name, 'value': copy.deepcopy(entry)})
        return normalized
    return [{'provider': provider_name, 'value': copy.deepcopy(raw)}]


def query_memory_context(
    *,
    store=None,
    loop_key='',
    node_id='',
    run_id='',
    timeline_id='',
    task_id='',
    execution_id='',
    objective='',
    constraints='',
    inputs=None,
    resources=None,
    providers=None,
    extra=None,
    strict=False,
):
    """Query registered read-time memory providers for task_context assembly (no-op by default)."""
    selected = _selected_providers(providers, 'on_read')
    if not selected:
        return []
    query = {
        'store': store,
        'loop_key': loop_key,
        'node_id': node_id,
        'run_id': run_id,
        'timeline_id': timeline_id,
        'task_id': task_id,
        'execution_id': execution_id,
        'objective': objective,
        'constraints': constraints,
        'inputs': copy.deepcopy(inputs) if inputs is not None else {},
        'resources': copy.deepcopy(resources) if resources is not None else [],
    }
    if isinstance(extra, dict):
        query.update(copy.deepcopy(extra))
    items = []
    for provider in selected:
        try:
            raw = provider.on_read(dict(query))
        except Exception as exc:
            if strict:
                raise
            _LOG.warning('Memory provider %s on_read failed: %s', provider.name, exc)
            continue
        items.extend(_normalize_memory_items(provider.name, raw))
    return items


def record_memory_event(
    event_type,
    payload=None,
    *,
    store=None,
    loop_key='',
    node_id='',
    run_id='',
    timeline_id='',
    task_id='',
    execution_id='',
    providers=None,
    strict=False,
):
    """Dispatch a write-time distillation/memory event to registered providers (no-op by default)."""
    if not isinstance(event_type, str) or not event_type.strip():
        raise Invalid('Memory event_type must be a nonempty string')
    selected = _selected_providers(providers, 'on_write')
    if not selected:
        return []
    event = {
        'event_type': event_type.strip(),
        'at': time.time(),
        'store': store,
        'loop_key': loop_key,
        'node_id': node_id,
        'run_id': run_id,
        'timeline_id': timeline_id,
        'task_id': task_id,
        'execution_id': execution_id,
        'payload': copy.deepcopy(payload) if payload is not None else {},
    }
    receipts = []
    for provider in selected:
        try:
            result = provider.on_write(dict(event))
            receipts.append({'provider': provider.name, 'ok': True, 'result': result})
        except Exception as exc:
            if strict:
                raise
            _LOG.warning('Memory provider %s on_write failed: %s', provider.name, exc)
            receipts.append({'provider': provider.name, 'ok': False, 'error': str(exc)})
    return receipts
