"""Lightweight work and resource affinity for the portable client. Standard library only."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid


def sibling(name):
    spec = importlib.util.spec_from_file_location('_routing_' + name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _is_scoped_url(url):
    return not isinstance(url, str) or '/communication/' in url or '#communication/' in url


def probe_workspace(url, timeout=2.0):
    """Best-effort workspace_id probe over HTTP (/api/tools) or NAS (team.json)."""
    if not isinstance(url, str) or not url.strip():
        return None
    clean = url.strip().rstrip('/')
    try:
        if clean.startswith('nas:'):
            root, _ = sibling('platform_transport').endpoint(clean)
            manifest = json.loads((root / 'team.json').read_text(encoding='utf-8'))
            ws = manifest.get('workspace_id') if isinstance(manifest, dict) else None
            return ws if isinstance(ws, str) and ws else None
        if clean.startswith(('http://', 'https://')):
            req = Request(clean + '/api/tools', headers={'Content-Type': 'application/json'})
            with urlopen(req, timeout=timeout) as response:
                payload = json.load(response)
            ws = payload.get('workspace_id') if isinstance(payload, dict) else None
            return ws if isinstance(ws, str) and ws else None
    except (HTTPError, URLError, OSError, ValueError, KeyError):
        return None
    return None


FIELDS = {
    'goal_id': 'goal', 'parent_goal_id': 'goal', 'consumer_timeline_id': 'timeline',
    'need_id': 'need', 'result_id': 'goal_result', 'notice_id': 'goal_notice',
    'run_id': 'run', 'active_run_id': 'run', 'source_run_id': 'run', 'continue_run_id': 'run', 'parent_run_id': 'run', 'collaboration_id': 'run',
    'timeline_id': 'timeline', 'draft_id': 'draft', 'monitor_id': 'monitor', 'wait_id': 'wait',
    'case_id': 'eval_case', 'eval_run_id': 'eval_run',
    'script_id': 'script', 'resource_id': 'resource', 'group_id': 'group', 'agent_id': 'agent',
    'context_id': 'context', 'space_id': 'space', 'binding_id': 'binding', 'loop_key': 'loop',
    'loop_id': 'loop_id', 'executor': 'executor', 'call_id': 'call', 'session_id': 'session',
}
LIST_FIELDS = {'source_result_ids': 'goal_result', 'timeline_ids': 'timeline', 'run_ids': 'run', 'request_ids': 'request', 'case_ids': 'eval_case'}


def references(tool, a):
    if not isinstance(a, dict):
        return []
    refs = []
    def add(kind, value):
        if isinstance(value, str) and value:
            refs.append((kind, value))
    for field, kind in FIELDS.items():
        if field == 'script_id' and tool == 'manage_monitor' and a.get('action') == 'register' and a.get('revision') == 0:
            continue
        if field == 'resource_id' and tool == 'resources' and a.get('action') == 'set' and a.get('revision') == 0:
            continue
        add(kind, a.get(field))
    if isinstance(a.get('key'), str) and tool in ('read_loop', 'edit_loop', 'check_loop', 'manage_loop', 'loop_config', 'start_run', 'control_run'):
        add('loop', a['key'])
    if tool == 'executors' and a.get('action') in ('read_call', 'confirm_stopped') and isinstance(a.get('id'), str):
        add('call', a['id'])
    if isinstance(a.get('request_id'), str):
        add('request', a['request_id'])
    if tool == 'list_runs':
        for run in a.get('known_revisions', []):
            if isinstance(run, dict):
                add('run', run.get('id'))
    for field, kind in LIST_FIELDS.items():
        for ident in a.get(field, []) if isinstance(a.get(field), list) else []:
            add(kind, ident)
    if isinstance(a.get('source'), dict):
        add('run', a['source'].get('run_id'))
    if isinstance(a.get('loop'), dict):
        add('loop', a['loop'].get('key'))
    if isinstance(a.get('dispatch'), dict):
        add('agent', a['dispatch'].get('agent_id'))
    if isinstance(a.get('target'), dict):
        add('timeline', a['target'].get('timeline_id'))
    if isinstance(a.get('record'), dict):
        add('timeline', a['record'].get('timeline_id'))
    if isinstance(a.get('change'), dict):
        for ident in a['change'].get('timeline_ids', []):
            add('timeline', ident)
    if isinstance(a.get('sources'), dict):
        for source in a['sources'].values():
            if isinstance(source, dict) and source.get('kind') not in (None, 'schedule'):
                add('run' if source.get('kind') == 'task' else source['kind'], source.get('id'))
    if tool == 'communication_execute' and isinstance(a.get('arguments'), dict):
        refs += references(a.get('tool'), a['arguments'])
    return list(dict.fromkeys(refs))


def resources(tool, result):
    """Extract protocol-owned resource IDs returned by platform responses."""
    if not isinstance(result, dict):
        return []
    found = []
    def row(value, kind=None):
        if not isinstance(value, dict):
            return
        if kind and isinstance(value.get('id'), str):
            found.append((kind, value['id']))
        if kind == 'need' and isinstance(value.get('target'), dict):
            row({'timeline_id': value['target'].get('timeline_id')})
        if isinstance(value.get('active_run'), dict):
            row(value['active_run'], 'run')
        for nested in ('collaboration', 'source'):
            if isinstance(value.get(nested), dict):
                row(value[nested])
        for field, typ in FIELDS.items():
            if isinstance(value.get(field), str):
                found.append((typ, value[field]))
        for field, typ in (('key', 'loop'), ('request_id', 'request')):
            if field == 'key' and kind != 'loop' and 'loop' not in (tool or ''):
                continue
            if isinstance(value.get(field), str):
                found.append((typ, value[field]))
    row(result)
    for key, kind in (
        ('goals', 'goal'), ('ancestors', 'goal'), ('tree_goals', 'goal'), ('dependencies', 'need'),
        ('results', 'goal_result'), ('needs', 'need'), ('notices', 'goal_notice'),
        ('runs', 'run'), ('timelines', 'timeline'), ('drafts', 'draft'), ('sessions', 'session'),
        ('monitors', 'monitor'), ('waits', 'wait'), ('calls', 'call'), ('scripts', 'script'),
        ('requests', 'request'), ('resources', 'resource'), ('agents', 'agent'), ('groups', 'group'),
        ('spaces', 'space'), ('executors', 'executor'), ('bindings', 'binding'), ('contexts', 'context'),
        ('cases', 'eval_case'), ('eval_runs', 'eval_run'),
    ):
        for item in result.get(key, []) if isinstance(result.get(key), list) else []:
            row(item, kind)
    for key, kind in (
        ('goal', 'goal'), ('result', 'goal_result'), ('need', 'need'), ('run', 'run'),
        ('timeline', 'timeline'), ('draft', 'draft'), ('session', 'session'), ('monitor', 'monitor'),
        ('wait', 'wait'), ('call', 'call'), ('script', 'script'), ('request', 'request'), ('resource', 'resource'),
        ('case', 'eval_case'), ('eval_run', 'eval_run'),
    ):
        if isinstance(result.get(key), dict):
            row(result[key], kind)
            if key == 'call':
                row(result[key].get('metadata'))
    if tool in {'list_loops', 'list_runs'}:
        for item in result.get('loops', []) if isinstance(result.get('loops'), list) else []:
            row(item, 'loop')
    if tool == 'read_run':
        for task in result.get('tasks', []) if isinstance(result.get('tasks'), list) else []:
            if isinstance(task, dict):
                row(task.get('continuation_source'))
    if isinstance(result.get('loop'), dict):
        row(result['loop'], 'loop')
        row(result['loop'].get('loop_definition'), 'loop_id')
    if isinstance(result.get('configuration'), dict):
        config = result['configuration']
        for field, kind in (('agents', 'agent'), ('groups', 'group'), ('spaces', 'space'), ('contexts', 'context')):
            values = config.get(field, {})
            if isinstance(values, dict):
                for ident, value in values.items():
                    found.append((kind, ident))
                    row(value, kind)
    if isinstance(result.get('directory'), dict):
        found += resources('communication', result['directory'])
    for space in result.get('shared_spaces', []) if isinstance(result.get('shared_spaces'), list) else []:
        row(space, 'space')
        for group in space.get('groups', []) if isinstance(space, dict) else []:
            row(group, 'group')
    return list(dict.fromkeys(found))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class Ledger:
    def __init__(self, path=None):
        path = Path(path) if path is not None else sibling('spaces').path().with_suffix('.routing.sqlite3')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        if os.name != 'nt':
            path.chmod(0o600)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS works (id TEXT PRIMARY KEY, url TEXT NOT NULL, workspace TEXT);
            CREATE TABLE IF NOT EXISTS refs (kind TEXT, ident TEXT, work TEXT, PRIMARY KEY(kind, ident, work));
            CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, work TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS ref_lookup ON refs(kind, ident);
        ''')

    def close(self):
        self.db.close()

    def get(self, work):
        row = self.db.execute('SELECT id, url, workspace FROM works WHERE id=?', (work,)).fetchone()
        if not row:
            raise ValueError('Unknown work reference. Discover the resource in its platform before continuing; no request was sent.')
        return dict(zip(('id', 'url', 'workspace'), row))

    def remember(self, work, refs):
        self.db.executemany('INSERT OR IGNORE INTO refs VALUES (?,?,?)', [(k, i, work) for k, i in refs])

    @staticmethod
    def origin(work):
        return (work['url'], work['workspace'])

    @staticmethod
    def same_origin(first, second):
        if first.get('workspace') and second.get('workspace'):
            return first['workspace'] == second['workspace']
        return first['url'] == second['url'] and first.get('workspace') == second.get('workspace')

    def _url_conflicts_workspace(self, url, workspace):
        rows = self.db.execute(
            "SELECT DISTINCT workspace FROM works WHERE url=? AND workspace IS NOT NULL AND workspace != ''",
            (url,),
        ).fetchall()
        return any(row[0] != workspace for row in rows)

    def _url_matches_workspace(self, url, workspace):
        return self.db.execute(
            'SELECT 1 FROM works WHERE url=? AND workspace=? LIMIT 1',
            (url, workspace),
        ).fetchone() is not None

    def rebind(self, url, workspace_id=None):
        if not isinstance(url, str) or not url.strip():
            return 0
        clean = url.strip().rstrip('/')
        if _is_scoped_url(clean):
            return 0
        if workspace_id is None:
            candidate = self.db.execute(
                "SELECT 1 FROM works WHERE workspace IS NOT NULL AND workspace != '' AND url != ? LIMIT 1",
                (clean,),
            ).fetchone()
            if candidate is None:
                return 0
            workspace_id = probe_workspace(clean)
        if not isinstance(workspace_id, str) or not workspace_id:
            return 0
        with self.db:
            cur = self.db.execute(
                "UPDATE works SET url=? WHERE workspace=? AND url!=? AND url NOT LIKE '%/communication/%' AND url NOT LIKE '%#communication/%'",
                (clean, workspace_id, clean),
            )
            return cur.rowcount

    def _can_rebind_target(self, old_url, target_url, workspace):
        if not workspace or not target_url or _is_scoped_url(old_url) or _is_scoped_url(target_url):
            return False
        if self._url_conflicts_workspace(target_url, workspace):
            return False
        if self._url_matches_workspace(target_url, workspace):
            return True
        return probe_workspace(target_url) == workspace

    def origins(self, ref):
        rows = self.db.execute(
            'SELECT w.id, w.url, w.workspace FROM refs r JOIN works w ON w.id=r.work WHERE r.kind=? AND r.ident=? ORDER BY w.rowid',
            ref,
        )
        found = {}
        for row in rows:
            work = dict(zip(('id', 'url', 'workspace'), row))
            found.setdefault(self.origin(work), work)
        return found

    def create(self, url, workspace=None):
        work = 'work-' + uuid.uuid4().hex
        self.db.execute('INSERT INTO works VALUES (?,?,?)', (work, url, workspace))
        return work

    def choose(self, tool, args, url=None, space=None, work=None, request_id=None, save_request=False):
        spaces = sibling('spaces')
        if url is not None and space is not None:
            raise ValueError('Supply --url or --space, not both')
        config = spaces.read()
        explicit = spaces.resolve(url, space) if url is not None or space is not None else None
        injected = os.environ.get('LOOP_ANYTHING_WORK')
        refs = references(tool, args)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            selected = self.get(work or injected) if work or injected else None
            if injected and work and not self.same_origin(self.get(injected), selected):
                raise ValueError('Explicit work conflicts with the injected work platform; no request was sent.')
            retry = self.db.execute('SELECT work, tool, args FROM requests WHERE id=?', (request_id,)).fetchone() if request_id else None
            if retry:
                if tool != 'result' and (retry[1] != tool or retry[2] != encode(args)):
                    raise ValueError('Request ID belongs to different arguments or tool; no request was sent.')
                original = self.get(retry[0])
                if selected and not self.same_origin(selected, original):
                    raise ValueError('Request belongs to another work platform; no request was sent.')
                selected = original
            if tool == 'result' and not retry:
                raise ValueError('Unknown request receipt. Do not use the current default to find old work.')
            known_origins = [found for ref in refs if (found := self.origins(ref))]
            if known_origins:
                common = set.intersection(*(set(o) for o in known_origins))
                ws_sets = [{o[1] for o in found if o[1]} for found in known_origins]
                common_ws = set.intersection(*ws_sets) if all(ws_sets) else set()
                if selected:
                    matches_origin = any(
                        (o[0] == selected['url'] and (o[1] is None or selected['workspace'] is None or o[1] == selected['workspace']))
                        or (o[1] and selected['workspace'] and o[1] == selected['workspace'])
                        for o in common
                    ) or bool(selected['workspace'] and selected['workspace'] in common_ws)
                    if not matches_origin:
                        raise ValueError('Resources belong to another work platform; no request was sent.')
                elif explicit:
                    matching = [o for o in common if o[0] == explicit]
                    if matching:
                        selected = known_origins[0][matching[0]]
                    else:
                        shared_ws = next(iter(common_ws)) if len(common_ws) == 1 else None
                        rep_work = None
                        if shared_ws:
                            for o, w in known_origins[0].items():
                                if o[1] == shared_ws:
                                    rep_work = w
                                    if o[0] == explicit:
                                        break
                        if rep_work and self._can_rebind_target(rep_work['url'], explicit, shared_ws):
                            selected = dict(rep_work, url=explicit)
                        else:
                            raise ValueError('Existing work belongs to its original platform; an explicit target cannot override it.')
                elif len(common) == 1:
                    selected = known_origins[0][next(iter(common))]
                elif len(common_ws) == 1:
                    shared_ws = next(iter(common_ws))
                    preferred_urls = [u for u in (config.get('team_url'), config.get('local_url')) if u]
                    candidates = [w for found in known_origins for o, w in found.items() if o[1] == shared_ws]
                    selected = next((w for u in preferred_urls for w in candidates if w['url'] == u), candidates[-1])
                else:
                    raise ValueError('Ambiguous or mixed-platform resources. Supply --work or --space; no request was sent.')
            if selected and explicit and selected['url'] != explicit:
                if not retry and selected.get('workspace') and self._can_rebind_target(selected['url'], explicit, selected['workspace']):
                    selected = dict(selected, url=explicit)
                else:
                    raise ValueError('Existing work belongs to its original platform; an explicit target cannot override it.')
            if selected and not explicit and not retry and not work and not injected and selected.get('workspace'):
                active_urls = {u for u in (config.get('local_url'), config.get('team_url')) if u}
                if selected['url'] not in active_urls and not _is_scoped_url(selected['url']):
                    ws = selected['workspace']
                    sel_space = spaces.selected_space(config)
                    default_url = config.get(sel_space + '_url') if sel_space in ('local', 'team') else None
                    ordered = list(dict.fromkeys(u for u in (default_url, config.get('team_url'), config.get('local_url')) if u and u != selected['url']))
                    for cand in ordered:
                        if not self._url_conflicts_workspace(cand, ws) and (self._url_matches_workspace(cand, ws) or probe_workspace(cand) == ws):
                            selected = dict(selected, url=cand)
                            break
            if not selected:
                selected = self.get(self.create(explicit or spaces.resolve()))
            if request_id and not retry and (save_request or selected['url'].startswith('nas:')):
                self.db.execute('INSERT INTO requests VALUES (?,?,?,?)', (request_id, selected['id'], tool, encode(args)))
            self.db.commit()
            return dict(selected, request_id=request_id)
        except Exception:
            self.db.rollback()
            raise

    def verify(self, work, identity, url=None):
        if not isinstance(identity, str) or not identity:
            return
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.get(work)
            original = row['workspace']
            if original and original != identity:
                raise ValueError('The address now belongs to a different platform. Original work was not sent.')
            if not original:
                self.db.execute('UPDATE works SET workspace=? WHERE id=?', (identity, work))
            if isinstance(url, str) and url.strip():
                clean = url.strip().rstrip('/')
                if not _is_scoped_url(clean):
                    self.db.execute(
                        "UPDATE works SET url=? WHERE workspace=? AND url!=? AND url NOT LIKE '%/communication/%' AND url NOT LIKE '%#communication/%'",
                        (clean, identity, clean),
                    )
                elif row['url'] != clean:
                    self.db.execute('UPDATE works SET url=? WHERE id=?', (clean, work))

    def finish(self, work, tool, args, result, url=None):
        identity = result.get('workspace_id') if isinstance(result, dict) else None
        if not identity and isinstance(result, dict) and isinstance(result.get('platform'), dict):
            identity = result['platform'].get('workspace_id')
        ok_for_rebind = isinstance(result, dict) and (result.get('ok', False) or tool == 'list')
        if identity:
            self.verify(work, identity, url=url if ok_for_rebind else None)
        with self.db:
            if isinstance(result, dict) and (result.get('ok', False) or result.get('pending') or tool == 'list'):
                self.remember(work, references(tool, args) + resources(tool, result))


def bind_context(context, ledger_path=None):
    """Bind a managed Agent subprocess to its launching platform origin."""
    url = context.get('platform_url')
    if not url:
        return None
    ledger = Ledger(ledger_path)
    try:
        with ledger.db:
            identity = context.get('workspace_id') or (context.get('self') or {}).get('workspace_id')
            work = ledger.create(url.rstrip('/'), identity)
            refs = resources('', context)
            refs += resources('', {'requests': context.get('assistance_results', [])})
            if isinstance(context.get('continued_from'), dict):
                refs += resources('', context['continued_from'])
            for wait in context.get('waits', []):
                if not isinstance(wait, dict):
                    continue
                sources = wait.get('sources', {})
                refs += references('wait_for', {'sources': sources})
                for alias, source in sources.items():
                    evidence = wait.get('evidence', {}).get(alias)
                    if source.get('kind') == 'need' and isinstance(evidence, dict):
                        refs += resources('', {'need': evidence})
            if context.get('loop_key'):
                refs.append(('loop', context['loop_key']))
            ledger.remember(work, refs)
        return work
    finally:
        ledger.close()
