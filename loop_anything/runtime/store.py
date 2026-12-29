"""SQLite transtasks serialize run mutations across scheduler and UI."""
import json
import copy
import sqlite3
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from loop_anything.runtime.model import Conflict, Invalid, validate


_UNSET = object()


def uid(prefix):
    return prefix + '-' + uuid.uuid4().hex[:12]


class Store:
    def __init__(self, filename, journal_mode=None):
        self.filename = str(filename)
        self._journal_mode = None
        self._keep_awake_cache = _UNSET
        Path(filename).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            existing=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='platform_settings'").fetchone()
            saved=db.execute("SELECT value FROM platform_settings WHERE key='journal_mode'").fetchone() if existing else None
            mode=journal_mode or (json.loads(saved[0]) if saved else 'WAL')
            if mode not in ('WAL','DELETE'):raise Invalid('Unsupported journal mode')
            db.execute('PRAGMA journal_mode='+mode)
            self._journal_mode = mode
            if mode == 'WAL':
                db.execute('PRAGMA synchronous=NORMAL')
            db.executescript('''
            CREATE TABLE IF NOT EXISTS loop_definitions (key TEXT PRIMARY KEY, digest TEXT, document TEXT, implementations TEXT);
            CREATE TABLE IF NOT EXISTS loop_definition_meta (
              key TEXT PRIMARY KEY, loop_id TEXT, loop_name TEXT, version TEXT);
            CREATE INDEX IF NOT EXISTS loop_definition_meta_loop_id ON loop_definition_meta(loop_id);
            CREATE TRIGGER IF NOT EXISTS loop_definition_meta_ai AFTER INSERT ON loop_definitions BEGIN
              INSERT OR REPLACE INTO loop_definition_meta(key, loop_id, loop_name, version)
              VALUES (new.key, json_extract(new.document,'$.id'), json_extract(new.document,'$.name'), json_extract(new.document,'$.version'));
            END;
            CREATE TRIGGER IF NOT EXISTS loop_definition_meta_au AFTER UPDATE OF document ON loop_definitions BEGIN
              INSERT OR REPLACE INTO loop_definition_meta(key, loop_id, loop_name, version)
              VALUES (new.key, json_extract(new.document,'$.id'), json_extract(new.document,'$.name'), json_extract(new.document,'$.version'));
            END;
            CREATE TRIGGER IF NOT EXISTS loop_definition_meta_ad AFTER DELETE ON loop_definitions BEGIN
              DELETE FROM loop_definition_meta WHERE key=old.key;
            END;
            CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, document TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS platform_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS timeline_parts (
              run_id TEXT NOT NULL, section TEXT NOT NULL, item TEXT NOT NULL,
              position INTEGER NOT NULL, document TEXT NOT NULL,
              PRIMARY KEY(run_id, section, item));
            CREATE INDEX IF NOT EXISTS timeline_parts_pos
              ON timeline_parts(run_id, section, position);
            CREATE INDEX IF NOT EXISTS timeline_parts_kind
              ON timeline_parts(run_id, section, json_extract(document,'$.kind'), position);
            CREATE INDEX IF NOT EXISTS timeline_parts_fail_trans
              ON timeline_parts(run_id, json_extract(document,'$.execution'), json_extract(document,'$.at'))
              WHERE section='history' AND json_extract(document,'$.kind')='transition'
                AND (json_extract(document,'$.detail.to') IN ('fault','retry','agent')
                     OR json_extract(document,'$.detail.accepted')=0);
            CREATE INDEX IF NOT EXISTS timeline_parts_pending_notif
              ON timeline_parts(run_id)
              WHERE section='notifications' AND json_extract(document,'$.status')='pending';
            CREATE INDEX IF NOT EXISTS runs_active_sched
              ON runs(id)
              WHERE json_extract(document,'$.status')='running'
                 OR (json_extract(document,'$.status')='paused'
                     AND coalesce(json_extract(document,'$.settings.termination_signal'),'')!='');
            CREATE INDEX IF NOT EXISTS runs_visible_activity
              ON runs(coalesce(json_extract(document,'$.last_activity_at'), json_extract(document,'$.created_at')) DESC, id)
              WHERE json_extract(document,'$.archived_at') IS NULL;
            CREATE TABLE IF NOT EXISTS loop_drafts (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, updated_at REAL NOT NULL, document TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS loop_packages (key TEXT PRIMARY KEY, digest TEXT NOT NULL, root TEXT NOT NULL, document TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS run_requests (id TEXT PRIMARY KEY, run_id TEXT NOT NULL, fingerprint TEXT NOT NULL, receipt TEXT);
            ''')
            from loop_anything.runtime import timelines
            timelines.initialize(db)
            from loop_anything.runtime import business_state
            business_state.initialize(db)
            from loop_anything.runtime.work import initialize as initialize_work
            initialize_work(db)
            from loop_anything.runtime import events, observations, shared_resources
            shared_resources.initialize(db)
            events.initialize(db)
            observations.initialize(db)
            from loop_anything.runtime import recovery
            recovery.initialize(db)
            from loop_anything.runtime.run_library import initialize
            initialize(db)
            from loop_anything.packaging.replay import initialize as initialize_replay
            initialize_replay(db)
            from loop_anything.packaging.file_snapshots import initialize as initialize_file_snapshots
            initialize_file_snapshots(db)
            from loop_anything.packaging.packages import initialize_aliases
            initialize_aliases(db)
            db.execute('BEGIN IMMEDIATE')
            db.execute("""INSERT OR IGNORE INTO loop_definition_meta(key, loop_id, loop_name, version)
                SELECT key, json_extract(document,'$.id'), json_extract(document,'$.name'), json_extract(document,'$.version')
                FROM loop_definitions""")
            db.execute('DELETE FROM loop_definition_meta WHERE key NOT IN (SELECT key FROM loop_definitions)')
            db.execute(
                "INSERT OR IGNORE INTO work_objects(kind, id, document) VALUES ('platform_meta', 'workspace_identity', ?)",
                (json.dumps({'id': 'workspace_identity', 'workspace_id': 'workspace-' + uuid.uuid4().hex}, ensure_ascii=False),),
            )
            row = db.execute("SELECT document FROM work_objects WHERE kind='platform_meta' AND id='workspace_identity'").fetchone()
            doc = json.loads(row[0]) if row else None
            if not isinstance(doc, dict) or not isinstance(doc.get('workspace_id'), str) or not doc['workspace_id']:
                doc = {'id': 'workspace_identity', 'workspace_id': 'workspace-' + uuid.uuid4().hex}
                db.execute(
                    'INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
                    ('platform_meta', 'workspace_identity', json.dumps(doc, ensure_ascii=False)),
                )
            self._workspace_id = doc['workspace_id']
            db.execute("INSERT OR REPLACE INTO platform_settings VALUES ('journal_mode',?)",(json.dumps(mode),));db.commit()

    def workspace_id(self):
        """Return the stable workspace_id persisted in this platform SQLite database."""
        wid = getattr(self, '_workspace_id', None)
        if isinstance(wid, str) and wid:
            return wid
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                "SELECT document FROM work_objects WHERE kind='platform_meta' AND id='workspace_identity'"
            ).fetchone()
            doc = json.loads(row[0]) if row else None
            if not isinstance(doc, dict) or not isinstance(doc.get('workspace_id'), str) or not doc['workspace_id']:
                doc = {'id': 'workspace_identity', 'workspace_id': 'workspace-' + uuid.uuid4().hex}
                db.execute(
                    'INSERT INTO work_objects VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET document=excluded.document',
                    ('platform_meta', 'workspace_identity', json.dumps(doc, ensure_ascii=False)),
                )
            db.commit()
        self._workspace_id = doc['workspace_id']
        return self._workspace_id

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.filename, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=15000')
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('PRAGMA cache_size=-16000')
        if getattr(self, '_journal_mode', None) == 'WAL':
            db.execute('PRAGMA synchronous=NORMAL')
        try:
            yield db
        finally:
            db.close()

    def keep_awake(self, value=None, default=True):
        if value is None and self._keep_awake_cache is not _UNSET:
            return default if self._keep_awake_cache is None else self._keep_awake_cache
        with self.connection() as db:
            if value is not None:
                if type(value) is not bool:
                    raise Invalid('keep_awake must be a boolean')
                db.execute("INSERT INTO platform_settings VALUES ('keep_awake', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(value),))
                db.commit()
                self._keep_awake_cache = value
                return value
            row = db.execute("SELECT value FROM platform_settings WHERE key='keep_awake'").fetchone()
            stored = json.loads(row[0]) if row else None
            self._keep_awake_cache = stored
            return default if stored is None else stored

    def notification_channels(self, channels=None, revision=None):
        from loop_anything.runtime.notifications import validate_channels
        if channels is not None:validate_channels(channels)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE' if channels is not None else 'BEGIN')
            row = db.execute("SELECT value FROM platform_settings WHERE key='notification_channels'").fetchone()
            value = json.loads(row[0]) if row else {'revision':0,'channels':{}}
            if channels is not None:
                if revision is not None and revision != value['revision']:
                    raise Conflict('Notification channels changed; reload and try again')
                value = {'revision': value['revision'] + 1, 'channels': copy.deepcopy(channels)}
                db.execute("INSERT INTO platform_settings VALUES ('notification_channels', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(value),))
                db.commit()
            return value

    def publish(self, loop_definition, implementations):
        from loop_anything.packaging.packages import make_archive,install
        from loop_anything.runtime.run_methods import published
        return published(self,install(self,make_archive({'loop_definition':loop_definition,'implementations':implementations})))

    def catalog(self, include_archived=True, *, key=None, summary=False):
        filters, args = [], []
        if key is not None:
            filters.append('d.key=?')
            args.append(key)
        if not include_archived:
            filters.append('l.archived_at IS NULL')
        query = """SELECT d.key,d.document,d.implementations,l.archived_at,p.key AS package_key
                   FROM loop_definitions d LEFT JOIN loop_library l ON l.key=d.key
                   LEFT JOIN loop_packages p ON p.key=d.key"""
        if filters:
            query += ' WHERE '+' AND '.join(filters)
        with self.connection() as db:
            aliases_by_key = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='loop_aliases'").fetchone():
                for ar in db.execute('SELECT alias, key, previous_key, updated_at, note FROM loop_aliases ORDER BY alias ASC'):
                    aliases_by_key.setdefault(ar['key'], []).append({
                        'alias': ar['alias'],
                        'previous_key': ar['previous_key'],
                        'updated_at': ar['updated_at'],
                        'note': ar['note'] or '',
                    })
            rows = db.execute(query+' ORDER BY d.key', args)
            if summary:
                from loop_anything.runtime.implementations import options as impl_options
                result = []
                for r in rows:
                    bp = json.loads(r['document'])
                    impls = json.loads(r['implementations'])
                    nodes = bp.get('nodes') or {}
                    guide = bp.get('guide') if isinstance(bp.get('guide'), dict) else {}
                    result.append({
                        'key': r['key'],
                        'archived_at': r['archived_at'],
                        'package_key': r['package_key'],
                        'aliases': aliases_by_key.get(r['key'], []),
                        'loop_definition': {
                            'id': bp.get('id'),
                            'name': bp.get('name'),
                            'version': bp.get('version'),
                            'description': bp.get('description', ''),
                            'guide': {'purpose': guide.get('purpose', '')},
                        },
                        'node_count': len(nodes),
                        'bound_node_count': sum(1 for nid in nodes if impl_options(impls.get(nid))),
                    })
                return result
            return [dict(key=r['key'],archived_at=r['archived_at'],loop_definition=json.loads(r['document']),
                         implementations=json.loads(r['implementations']),
                         aliases=aliases_by_key.get(r['key'], []),
                         **({'package_key':r['package_key']} if r['package_key'] else {}))
                    for r in rows]

    def drafts(self, include_archived=True, *, summary=False):
        with self.connection() as db:
            if summary:
                rows = db.execute("""SELECT d.id, d.revision, d.updated_at, l.archived_at,
                    json_extract(d.document,'$.loop_definition.id') AS loop_id,
                    json_extract(d.document,'$.loop_definition.name') AS loop_name,
                    json_extract(d.document,'$.loop_definition.version') AS loop_version
                    FROM loop_drafts d LEFT JOIN loop_library l ON l.key=d.id
                    ORDER BY d.updated_at DESC""")
                return [{
                    'id': r['id'],
                    'revision': r['revision'],
                    'updated_at': r['updated_at'],
                    'archived_at': r['archived_at'],
                    'loop_definition': {
                        'id': r['loop_id'],
                        'name': r['loop_name'],
                        'version': r['loop_version'],
                    },
                } for r in rows if include_archived or not r['archived_at']]
            archived = dict(db.execute('SELECT key, archived_at FROM loop_library'))
            return [dict(id=r['id'], revision=r['revision'], updated_at=r['updated_at'], archived_at=archived.get(r['id']), **json.loads(r['document']))
                    for r in db.execute('SELECT * FROM loop_drafts ORDER BY updated_at DESC') if include_archived or not archived.get(r['id'])]

    def save_draft(self, loop_definition, implementations, draft_id=None, revision=None, assets=None, checks=None):
        # Drafts may be incomplete. Strict graph validation belongs to publish.
        if not isinstance(loop_definition, dict) or not isinstance(loop_definition.get('nodes', {}), dict) or not isinstance(implementations, dict):
            raise Invalid('Draft loop_definition, nodes and implementations must be objects')
        from loop_anything.runtime.lifecycle import materialize
        implementations = materialize(implementations)
        extra = {}
        if assets is not None:
            from loop_anything.packaging.packages import decode_assets
            decode_assets(assets)
            extra['assets'] = assets
        if checks is not None:
            extra['checks'] = checks
        loop_definition = copy.deepcopy(loop_definition)
        now = time.time()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if draft_id:
                row = db.execute('SELECT revision, document FROM loop_drafts WHERE id=?', (draft_id,)).fetchone()
                if row is None or revision != row['revision']:
                    raise Conflict('Draft changed or no longer exists; reopen the saved draft')
                from loop_anything.runtime.timeline_model import prune_removed_records
                prune_removed_records(json.loads(row['document'])['loop_definition'], loop_definition)
                revision += 1
                document = json.dumps({'loop_definition': loop_definition, 'implementations': implementations, **extra}, allow_nan=False)
                db.execute('UPDATE loop_drafts SET revision=?, updated_at=?, document=? WHERE id=?',
                           (revision, now, document, draft_id))
            else:
                draft_id, revision = uid('draft'), 1
                document = json.dumps({'loop_definition': loop_definition, 'implementations': implementations, **extra}, allow_nan=False)
                db.execute('INSERT INTO loop_drafts VALUES (?,?,?,?)', (draft_id, revision, now, document))
            db.commit()
        return {'id': draft_id, 'revision': revision, 'updated_at': now, 'loop_definition': loop_definition, 'implementations': implementations, **extra}

    def create(self, key, title, inputs=None, authorization='', acquire=False, bindings=None, fallback_node=None, global_agent_node=None, notification_command=None, notification_route=None, _db=None, created_by=None, timeline_id=None, continue_run_id=None, run_config=None, agent_executor=None, draft_only=None):
        import re
        from loop_anything.runtime.run_library import user_name
        from loop_anything.packaging.packages import resolve_key
        if draft_only is not None and type(draft_only) is not bool:
            raise Invalid('draft_only must be boolean')
        if agent_executor is not None and not isinstance(agent_executor, str):
            raise Invalid('executor must be an ID returned by executors(action=list)')
        if agent_executor:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', agent_executor):
                raise Invalid('executor must be an ID returned by executors(action=list)')
            with (self.connection() if _db is None else nullcontext(_db)) as check_db:
                has_exec_table = check_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executors'").fetchone()
                if not has_exec_table or not check_db.execute('SELECT 1 FROM executors WHERE id=? LIMIT 1', (agent_executor,)).fetchone():
                    raise Invalid(f'Unknown executor: {agent_executor}; register a receiver on this platform first (see executors(action=list))')
        created_by = user_name(created_by or '')
        if type(acquire) is not bool:
            raise Invalid('acquire must be boolean')
        with (self.connection() if _db is None else nullcontext(_db)) as resolve_db:
            resolved = resolve_key(resolve_db, key)
        key = resolved['key']
        resolved_from_alias = resolved.get('alias')
        item = next((c for c in self.catalog(key=key) if c['key'] == key), None)
        if item is None:
            raise Invalid('Unknown loop_definition')
        requested_bindings=bindings
        configuration = None
        if item.get('package_key'):
            from loop_anything.packaging.packages import load_installed, smoke
            document, root = load_installed(self.filename, key)
            readiness = smoke(document, root, database=self.filename)
            if not readiness['startable']:
                failures = [c['target'] for c in readiness['checks'] if c['status'] == 'fail' and c['kind'] in ('manifest', 'asset')]
                raise Invalid('Package is installed but not ready; run smoke and resolve: ' + ', '.join(failures))
            from loop_anything.packaging.configuration import read_file, path_for, effective
            from loop_anything.runtime.agent_models import DEFAULT_MODEL
            configuration = read_file(document, root, path_for(self.filename, key))
            if configuration.get('error'):
                raise Invalid(configuration['error'])
            configured = effective(document, root, configuration['config'], agent_model_default=DEFAULT_MODEL,
                                   run_config=run_config, agent_executor=agent_executor)
            item = dict(item, **{k: configured[k] for k in ('loop_definition', 'implementations')})
            if bindings is None:
                bindings = configured['bindings']
        elif run_config is not None or agent_executor:
            from loop_anything.packaging.configuration import effective
            from loop_anything.runtime.agent_models import DEFAULT_MODEL
            raw_doc = {'loop_definition': item['loop_definition'], 'implementations': item['implementations']}
            configured = effective(raw_doc, None, {},
                                   agent_model_default=DEFAULT_MODEL if run_config and 'agent_models' in run_config else None,
                                   run_config=run_config, agent_executor=agent_executor)
            item = dict(item, **{k: configured[k] for k in ('loop_definition', 'implementations')})
            if bindings is None and configured['bindings']:
                bindings = configured['bindings']
        loop_definition = item['loop_definition']
        report = validate(loop_definition, item['implementations'])
        if not report['valid']:
            raise Invalid('Run requires complete valid implementations: ' + '; '.join(report['errors']))
        loop_draft_only = bool((loop_definition.get('limits') or {}).get('draft_only', False))
        if draft_only is False and loop_draft_only:
            raise Conflict('Loop limits.draft_only=true cannot be disabled')
        effective_draft_only = bool(draft_only) or loop_draft_only
        defaults = dict(loop_definition.get('defaults', {}))
        defaults.update(inputs or {})
        run = {'id': uid('run'), 'title': title, 'loop_key': key, 'loop_definition': loop_definition,
               'implementations': item['implementations'], 'inputs': defaults,
               'status': 'running', 'revision': 1, 'created_at': time.time(),
               'created_by': created_by, 'metadata_revision': 0, 'archived_at': None,
               'executions': [], 'events': [], 'history': []}
        if resolved_from_alias:
            run['resolved_from_alias'] = resolved_from_alias
        if effective_draft_only:
            run['draft_only'] = True
        if configuration is not None:
            run['configuration'] = dict({k: copy.deepcopy(configuration[k]) for k in ('path', 'revision', 'config')},
                                        package_root=str(root), agent_model_default=DEFAULT_MODEL)
            if run_config:
                run['configuration']['run_overlay'] = copy.deepcopy(run_config)
        if agent_executor:
            run['run_overlay'] = {'agent_executor': agent_executor}
            if run_config and configuration is None:
                run['run_overlay']['config'] = copy.deepcopy(run_config)
        elif run_config and configuration is None:
            run['run_overlay'] = {'config': copy.deepcopy(run_config)}
        from loop_anything.runtime.timeline_runtime import initialize_run
        from loop_anything.runtime.flow_agent import materialize
        materialize(run, run.get('configuration', {}).get('package_root'))
        initialize_run(run, bindings)
        if not isinstance(authorization, str):
            raise Invalid('User authorization must be text')
        run['settings']['constraints'] = authorization
        if notification_route is not None:
            if not isinstance(notification_route,str) or not notification_route:raise Invalid('notification_route must be nonempty')
            run['settings']['notification_route']=notification_route
        if notification_command is not None:
            from loop_anything.runtime.timeline_model import validate_settings
            run['settings']['notification_command'] = copy.deepcopy(notification_command)
            validate_settings(run['settings'])
        if fallback_node is not None:
            run['settings']['fallback_node'] = fallback_node or None
        from loop_anything.runtime.timeline_model import validate_fallback
        validate_fallback(loop_definition, run['implementations'], run['settings']['fallback_node'])
        if global_agent_node is not None:
            run['settings']['global_agent_node'] = global_agent_node or None
        from loop_anything.runtime.timeline_model import validate_global_agent
        validate_global_agent(loop_definition, run['implementations'], run['settings'].get('global_agent_node'))
        if acquire:
            from loop_anything.interfaces.agent_tasks import acquire_in_run
            acquire_in_run(run, 'interactive', task_id=run['loop_definition'].get('seed',{}).get('id'))
        self.log(run, 'created', 'Run created; entry Task is recorded before scheduling')
        def attach(db):
            from loop_anything.runtime import timelines
            timelines.attach(db, run, timeline_id)
            if continue_run_id:
                prior_row = db.execute('SELECT document FROM runs WHERE id=?', (continue_run_id,)).fetchone()
                if prior_row and json.loads(prior_row[0]).get('draft_only'):
                    if draft_only is False:
                        raise Conflict('Cannot disable draft_only when continuing a draft_only Run')
                    run['draft_only'] = True
                explicit_bindings = requested_bindings if requested_bindings is not None else (
                    (run_config or {}).get('bindings') if isinstance(run_config, dict) and 'bindings' in run_config else None
                )
                explicit={name:copy.deepcopy(run['settings'][name]) for name,value in (
                    ('bindings',explicit_bindings),('fallback_node',fallback_node),('global_agent_node',global_agent_node),
                    ('notification_command',notification_command),('notification_route',notification_route)) if value is not None}
                timelines.continue_from(self, db, run, continue_run_id)
                run['settings'].update(explicit)
                if isinstance(run_config, dict) and run_config.get('inputs'):
                    run['inputs'].update(copy.deepcopy(run_config['inputs']))
                run['inputs'].update(inputs or {})
            if run['loop_definition'].get('observations'):
                from loop_anything.runtime.observations import sync
                sync(db,run)
        if _db is not None:
            attach(_db)
            self._save(_db, run)
        else:
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                attach(db)
                self._save(db, run)
                db.commit()
        return run

    @staticmethod
    def log(run, kind, message, execution=None, detail=None):
        from loop_anything.runtime.run_library import meaningful_event
        active = meaningful_event(kind, detail)
        if kind == 'transition' and (detail or {}).get('event') == 'progress':
            attempt = next((e for e in run['executions'] if e['id'] == execution), None)
            payload = detail.get('detail', {})
            progress = {k: payload[k] for k in ('external_status', 'classification', 'phase', 'progress', 'metrics') if k in payload}
            if attempt is not None and progress:
                active = active or attempt.get('activity_progress') != progress
                attempt['activity_progress'] = copy.deepcopy(progress)
                attempt['activity_progress_at'] = time.time()
        if active: run['last_activity_at'] = time.time()
        run['history'].append({'id': uid('event'), 'at': time.time(), 'kind': kind,
                               'message': message, 'execution': execution, 'detail': detail})

    def list(self):
        with self.connection() as db:
            db.execute('BEGIN')
            return [self._load(db, row[0]) for row in db.execute('SELECT id FROM runs ORDER BY rowid DESC')]

    def get(self, run_id):
        with self.connection() as db:
            db.execute('BEGIN')
            return self._load(db, run_id)

    # Timeline partitions share one SQLite transaction; task attempts and history
    # remain separate from the current task arrangements.
    PARTS = {'tasks': 'tasks', 'executions': 'attempts',
             'history': 'history', 'events': 'events',
             'notifications': 'notifications', 'hook_firings': 'hook_firings'}

    @staticmethod
    def load_method(db,run):
        loop_definition = db.execute('SELECT document, implementations FROM loop_definitions WHERE key=?', (run['loop_key'],)).fetchone()
        run.update(loop_definition=copy.deepcopy(json.loads(loop_definition[0])), implementations=json.loads(loop_definition[1]))
        overlay_config = (run.get('configuration') or {}).get('run_overlay')
        if overlay_config is None:
            overlay_config = (run.get('run_overlay') or {}).get('config')
        overlay_executor = (run.get('run_overlay') or {}).get('agent_executor')
        if run.get('configuration'):
            from loop_anything.packaging.configuration import effective
            package = db.execute('SELECT document FROM loop_packages WHERE key=?', (run['loop_key'],)).fetchone()
            snapshot = run['configuration']
            configured = effective(json.loads(package[0]), snapshot['package_root'], snapshot['config'],
                                   agent_model_default=snapshot.get('agent_model_default'),
                                   run_config=overlay_config, agent_executor=overlay_executor)
            run.update({k: configured[k] for k in ('loop_definition', 'implementations')})
        elif overlay_config is not None or overlay_executor:
            from loop_anything.packaging.configuration import effective
            from loop_anything.runtime.agent_models import DEFAULT_MODEL
            raw_doc = {'loop_definition': run['loop_definition'], 'implementations': run['implementations']}
            configured = effective(raw_doc, None, {},
                                   agent_model_default=DEFAULT_MODEL if overlay_config and 'agent_models' in overlay_config else None,
                                   run_config=overlay_config, agent_executor=overlay_executor)
            run.update({k: configured[k] for k in ('loop_definition', 'implementations')})
        from loop_anything.runtime.flow_agent import materialize
        materialize(run, run.get('configuration', {}).get('package_root'))

    def _load(self, db, run_id, *, include_history=True, include_arrangements=True, include_business_state=True, include_records=True):
        row = db.execute('SELECT document FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise Invalid('Unknown Run')
        run = json.loads(row[0])
        if not isinstance(run.get('agent_sessions'),list) or not isinstance(run.get('timeline_id'),str) or not run['timeline_id']:
            raise Invalid('Run needs a Timeline reference and agent sessions')
        self.load_method(db,run)
        for field, section in self.PARTS.items():
            if field == 'history' and not include_history:
                run[field] = []
                continue
            rows = [json.loads(r[0]) for r in db.execute(
                'SELECT document FROM timeline_parts WHERE run_id=? AND section=? ORDER BY position', (run_id, section))]
            if field == 'tasks':
                run[field] = {v['id']: v for v in rows}
            else:
                run[field] = rows
        entry_node = run['loop_definition'].get('entry')
        entry = (next((t for t in run['tasks'].values() if t['origin'].get('entry') and not t.get('contract_id') and t['spec']['node'] == entry_node), None)
                 or next((t for t in run['tasks'].values() if t['origin'].get('entry') and t['spec']['node'] == entry_node), None))
        if entry and run['loop_definition'].get('seed'):
            run['loop_definition']['seed']['id'] = entry['id']
        if run.get('timeline_id'):
            from loop_anything.runtime import timelines
            timeline=timelines.get(db,run['timeline_id'])
            timelines.project(run,timeline)
            from loop_anything.runtime import business_state
            run['business_state']=business_state.load(db,timeline) if include_business_state else {'records': []}
            if include_records is True:
                run['records']=business_state.results(db,run['timeline_id'])
            elif include_records == 'meta':
                run['records']=business_state.results_meta(db,run['timeline_id'])
            else:
                run['records']={}
            if include_arrangements:
                run['arrangements']=business_state.arrangements(db,run['timeline_id'],run['tasks'])
        return run

    def _save(self, db, run):
        if not db.in_transaction: db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM loop_definitions WHERE key=?',(run['loop_key'],)).fetchone():
            raise Conflict('Loop version was deleted before this Run could be saved')
        from loop_anything.runtime import timelines
        timelines.persist(db, run)
        from loop_anything.runtime import business_state
        business_state.save_results(db,run,self)
        business_state.save_arrangements(db,run)
        header = {k: v for k, v in run.items() if k not in self.PARTS and k not in ('loop_definition', 'implementations', 'timeline', 'business_state', 'records', 'arrangements')}
        header['settings'] = {k:v for k,v in run['settings'].items() if k not in ('objective','constraints')}
        for field, section in self.PARTS.items():
            values = run.get(field, [])
            if field == 'tasks':
                values = list(values.values())
            old = {r[0]: (r[1], r[2]) for r in db.execute(
                'SELECT item, position, document FROM timeline_parts WHERE run_id=? AND section=?', (run['id'], section))}
            retained = set()
            for position, value in enumerate(values):
                key = value['id']
                retained.add(key)
                document = json.dumps(value, ensure_ascii=False, allow_nan=False)
                if field == 'history' and key not in old and value.get('kind') in ('committed','agent_action_change','completed','terminated'):
                    timelines.append(db,run['timeline_id'],'execution:'+run['id']+':'+key,value['message'],'action',
                                     [{'run_id':run['id'],'execution_id':value.get('execution'),'detail':value.get('detail')}],actor='platform')
                if field=='hook_firings' and key not in old and value.get('action')=='signal':
                    from loop_anything.runtime.events import emit
                    emit(db,'signal',run['timeline_id'],run['id'],value['signal'],{'task_id':value['tasks'],'phase':value['phase']})
                if field=='tasks' and old.get(key) != (position,document):
                    previous=json.loads(old[key][1]) if key in old else {}
                    if value.get('status') == 'fault' and previous.get('status') != 'fault':
                        from loop_anything.runtime.recovery import record_task_fault
                        record_task_fault(db, run, value)
                    if any(value.get(k)!=previous.get(k) for k in ('status','revision','execution_id')):
                        from loop_anything.runtime.events import emit
                        emit(db,'task',run['timeline_id'],run['id'],key,{'node':value['spec']['node'],
                             'status':value['status'],'previous':previous.get('status'),'revision':value.get('revision')})
                if old.get(key) != (position, document):
                    db.execute('INSERT OR REPLACE INTO timeline_parts VALUES (?,?,?,?,?)',
                               (run['id'], section, key, position, document))
            for key in set(old) - retained:
                db.execute('DELETE FROM timeline_parts WHERE run_id=? AND section=? AND item=?', (run['id'], section, key))
        db.execute('INSERT INTO runs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document',
                   (run['id'], json.dumps(header, ensure_ascii=False, allow_nan=False)))

    def scheduling_list(self):
        """No definition, record values or attempt archives needed for scheduling."""
        with self.connection() as db:
            db.execute('BEGIN')
            rows = db.execute("""
                SELECT id, json_extract(document,'$.status') AS status FROM runs
                WHERE json_extract(document,'$.status')='running'
                   OR (json_extract(document,'$.status')='paused'
                       AND coalesce(json_extract(document,'$.settings.termination_signal'),'')!='')
                UNION
                SELECT r.id, json_extract(r.document,'$.status') AS status FROM runs r
                WHERE r.id IN (
                    SELECT DISTINCT run_id FROM timeline_parts
                    WHERE section='notifications' AND json_extract(document,'$.status')='pending'
                )
            """).fetchall()
            return [{'id': row['id'], 'status': row['status']} for row in rows]

    @contextmanager
    def edit(self, run_id, _db=None):
        with (self.connection() if _db is None else nullcontext(_db)) as db:
            if _db is None:
                db.execute('BEGIN IMMEDIATE')
            run = self._load(db, run_id)
            before = copy.deepcopy(run)
            yield run
            if run == before:
                if _db is None:
                    db.rollback()
                return
            if {k: (v['spec'], v.get('execution_id')) for k, v in run['tasks'].items()} != {k: (v['spec'], v.get('execution_id')) for k, v in before['tasks'].items()}:
                from loop_anything.runtime.timeline_plan import validate_task_dependencies
                validate_task_dependencies(run)
            run['revision'] += 1
            self._save(db, run)
            if _db is None:
                db.commit()
