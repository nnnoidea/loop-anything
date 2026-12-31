"""Local same-origin workspace for loop_definition authoring and run settings."""
import json
import base64
import gzip
import hashlib
import mimetypes
import os
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, quote
from loop_anything.runtime.model import Conflict, Invalid


def accepts_gzip(value):
    for entry in value.lower().split(','):
        encoding, *parameters = entry.split(';')
        if encoding.strip() != 'gzip':
            continue
        for parameter in parameters:
            name, _, weight = parameter.partition('=')
            if name.strip() == 'q':
                try:
                    return 0 < float(weight) <= 1
                except ValueError:
                    return False
        return True
    return False


def resolve_artifact_file(store, run, attempt, port, path):
    from loop_anything.packaging.packages import load_installed
    from loop_anything.runtime import timelines
    node = timelines.node_for_attempt(run, attempt)
    schemas = timelines.schemas_for_attempt(run, attempt)
    schema = schemas[node['outputs'][port]['record_type']]
    value = attempt['outputs'][port]
    for key in path:
        if isinstance(schema, dict) and schema.get('type') == 'array' and type(key) is int:
            schema, value = schema['items'], value[key]
        elif isinstance(schema, dict) and schema.get('type') == 'object' and isinstance(key, str):
            schema, value = schema['properties'][key], value[key]
        else:
            raise Invalid('Invalid artifact field')
    if not isinstance(schema, dict) or schema.get('format') != 'file' or not isinstance(value, str):
        raise Invalid('This output is not a declared file')
    artifact_origin = ((attempt.get('continuation_record_refs') or {}).get(port) or {}).get('artifact_origin')
    if artifact_origin:
        resource_key, raw_cwd = artifact_origin['loop_key'], artifact_origin.get('cwd')
    else:
        resource_key, _ = timelines.resources_for_attempt(run, attempt)
        raw_cwd = attempt['implementation'].get('cwd')
    _, package_root = load_installed(store.filename, resource_key)
    directory = Path(raw_cwd or package_root)
    base = (directory if directory.is_absolute() else Path(package_root) / directory).resolve()
    target = (base / value).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        raise Invalid('Artifact is missing or outside this execution working directory')
    return target


def serve(store, engine, port, initial_run=None, protection=None, open_browser=False, host='127.0.0.1', mailbox=None, public_url=None):
    from loop_anything.interfaces.platform_tools import PlatformTools
    platform_tools = PlatformTools(store, engine=engine)
    space=getattr(store,'space','local')
    from loop_anything.runtime.tool_client import module
    personal_spaces=module('spaces')
    root = Path(__file__).resolve().parents[1] / 'web'
    static_cache = {}

    def _etag_matches(header_value, current_etag):
        if not header_value:
            return False
        if header_value.strip() == '*':
            return True
        bare = current_etag[2:] if current_etag.startswith('W/') else current_etag
        for token in header_value.split(','):
            cand = token.strip()
            if cand.startswith('W/'):
                cand = cand[2:].strip()
            if cand == bare:
                return True
        return False

    def power_status():
        state = protection.status() if protection else {'requested': False, 'active': False, 'backend': None, 'error': None}
        requested = store.keep_awake(default=state['requested'])
        return dict(state, requested=requested, controllable=protection is not None,
                    updating=bool(state.get('updating') or protection and requested != state['requested']))

    from loop_anything.runtime.store import Store

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        timeout = 15

        def setup(self):
            if self.timeout is not None and not hasattr(self.request, 'settimeout'):
                self.timeout = None
            super().setup()

        def log_message(self, *_):
            pass

        def send(self, data, status=200, compressible=True):
            content = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
            etag = None
            if getattr(self, 'command', '') == 'GET' and status == 200:
                etag = 'W/"' + hashlib.sha256(content).hexdigest()[:16] + '"'
                if _etag_matches(self.headers.get('If-None-Match', ''), etag):
                    self.send_response(304)
                    self.send_header('ETag', etag)
                    self.send_header('Cache-Control', 'no-store')
                    if compressible:
                        self.send_header('Vary', 'Accept-Encoding')
                    self.send_header('Content-Length', '0')
                    if getattr(self, 'close_connection', False):
                        self.send_header('Connection', 'close')
                    try:
                        self.end_headers()
                    except (BrokenPipeError, ConnectionResetError):
                        self.close_connection = True
                    return
            encoded = compressible and len(content) >= 2_048 and accepts_gzip(self.headers.get('Accept-Encoding', ''))
            if encoded:
                content = gzip.compress(content, compresslevel=1, mtime=0)
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            if etag is not None:
                self.send_header('ETag', etag)
            if compressible:
                self.send_header('Vary', 'Accept-Encoding')
            if encoded:
                self.send_header('Content-Encoding', 'gzip')
            self.send_header('Content-Length', str(len(content)))
            if getattr(self, 'close_connection', False):
                self.send_header('Connection', 'close')
            try:
                self.end_headers()
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True  # The browser left the view before the response finished.

        def personal_settings_allowed(self):
            return space=='local' and host in ('127.0.0.1','localhost','::1') and self.client_address[0] in ('127.0.0.1','::1') and self.headers.get('Host') in tuple(name+':'+str(server.server_port) for name in ('127.0.0.1','localhost','[::1]'))

        def _external_report_authorized(self):
            expected = os.environ.get('LOOP_EXTERNAL_REPORT_TOKEN', '').strip()
            if not expected:
                return True
            import hmac
            auth = (self.headers.get('Authorization') or '').strip()
            token = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
            return bool(token) and hmac.compare_digest(token, expected)

        def _observe_and_resolve_base(self, *, shareable_only=False):
            from loop_anything.runtime import work as work_runtime
            proto = (self.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
            if proto not in ('http', 'https'):
                origin = (self.headers.get('Origin') or '').strip().lower()
                proto = 'https' if origin.startswith('https://') else 'http'
            req_base = work_runtime.validate_host_header(self.headers.get('Host') or '', scheme=proto)
            return work_runtime.resolve_shareable_web_url(store, engine=engine, request_base=req_base, shareable_only=shareable_only)

        def do_GET(self):
            try:
                self.get()
            except Conflict as exc:
                self.send({'error': str(exc)}, 409)
            except Invalid as exc:
                self.send({'error': str(exc)}, 404)
            except Exception:
                traceback.print_exc()
                self.send({'error': 'Internal error; inspect engine console'}, 500)

        def get(self):
            parsed = urlsplit(self.path)
            parts = parsed.path.strip('/').split('/')
            query = {k:v[-1] for k,v in parse_qs(parsed.query,keep_blank_values=True).items()}
            if len(parts) == 3 and parts[:2] == ['api', 'topics']:
                from loop_anything.runtime import topic_view
                meta_only = query.get('meta_only', '')
                include_detail = meta_only in ('', '0', 'false')
                self.send(
                    topic_view.read_unified_topic(store, parts[2], engine=engine, include_detail=include_detail),
                    compressible=True,
                )
                return
            if len(parts) == 4 and parts[:2] == ['api', 'topics'] and parts[3] == 'handoff':
                from loop_anything.runtime import external_reports
                req_base = self._observe_and_resolve_base()
                self.send(external_reports.build_migration_handoff(store, parts[2], engine=engine, base_url=req_base))
                return
            if parts == ['api', 'external', 'snippets']:
                from loop_anything.runtime import external_reports
                req_base = self._observe_and_resolve_base()
                self.send(external_reports.quick_connect_snippets(store, engine=engine, base_url=req_base))
                return
            if len(parts)==4 and parts[:2]==['api','timelines'] and parts[3]=='file':
                exported = platform_tools.call('manage_timeline', {'action': 'export', 'timeline_id': parts[2]})
                self.send(exported['document'])
                return
            if parts == ['api','spaces']:
                if not self.personal_settings_allowed():
                    self.send({'space':space,'configuration':None});return
                try:config=personal_spaces.read()
                except (ValueError,OSError) as exc:self.send({'error':str(exc)},400);return
                self.send({'space':space,'configuration':config,'current_url':engine.web_url});return
            if parts == ['api', 'health']:
                from loop_anything.capabilities import VERSION
                self.send({'ok': True, 'service': 'loop-anything', 'version': VERSION})
                return
            if parts == ['api', 'workbench']:
                from loop_anything.runtime.monitoring import workbench_runs
                self.send(workbench_runs(store))
                return
            if parts == ['api', 'loop-optimization']:
                from loop_anything.runtime import run_facts
                loop_id = query.get('loop_id') or None
                self.send(run_facts.loop_optimization_summary(store, loop_id=loop_id), compressible=True)
                return
            if parts == ['api', 'loop-optimization', 'handoff']:
                from loop_anything.runtime import web_assignments
                req_base = self._observe_and_resolve_base()
                self.send(web_assignments.build_review_handoff(
                    store,
                    loop_id=query.get('loop_id') or None,
                    mode=query.get('mode') or 'review',
                    source_node=query.get('source_node') or None,
                    event=query.get('event') or None,
                    engine=engine,
                    base_url=req_base,
                ))
                return
            if parts == ['api', 'executors']:
                self.send({'executors': engine.executors.list()})
                return
            if len(parts) == 6 and parts[:2] == ['api', 'runs'] and parts[3] == 'executions' and parts[5] in ('terminal','session'):
                store.execution_status(parts[2], parts[4])
                if parts[5]=='session':
                    from loop_anything.runtime.native_sessions import preparation
                    self.send(preparation(engine,parts[2],parts[4]));return
                query = parse_qs(urlsplit(self.path).query)
                try:
                    after = int(query.get('after', ['0'])[0])
                except ValueError:
                    raise Invalid('Invalid output cursor')
                self.send(engine.terminals.read(parts[2], parts[4], query.get('session', [None])[0], after))
                return
            if parts == ['api', 'lifecycles']:
                from loop_anything.runtime.lifecycle import template, KINDS
                self.send({kind: template(kind) for kind in KINDS})
                return
            if parts == ['api', 'agent-prompts']:
                from loop_anything.runtime.agent_prompt import DEFAULTS
                self.send(DEFAULTS)
                return
            if len(parts) == 6 and parts[0] == 'runs' and parts[2] == 'executions' and parts[4:] == ['api', 'tools']:
                scope = platform_tools._resolve_caller_scope(parts[1], parts[3])
                from loop_anything.capabilities import service_info
                self.send({
                    'ok': True,
                    'workspace_id': engine.workspace_id,
                    'service': service_info(),
                    'instructions': PlatformTools.instructions,
                    'tools': platform_tools.definitions(),
                    'scoped_run_id': parts[1],
                    'draft_only': bool(scope['draft_only']),
                })
                return
            if len(parts) == 6 and parts[0] == 'runs' and parts[2] == 'executions' and parts[4:] == ['api', 'platform']:
                scope = platform_tools._resolve_caller_scope(parts[1], parts[3])
                import platform
                from loop_anything.capabilities import service_info
                self.send({
                    'workspace_id': engine.workspace_id,
                    'service': service_info(),
                    'space': space,
                    'system': platform.system(),
                    'database': str(Path(store.filename).resolve()),
                    'keep_awake': power_status(),
                    'scoped_run_id': parts[1],
                    'draft_only': bool(scope['draft_only']),
                })
                return
            if parts == ['api', 'tools']:
                from loop_anything.capabilities import service_info
                self.send({'workspace_id': engine.workspace_id, 'service': service_info(), 'instructions': PlatformTools.instructions, 'tools': platform_tools.definitions()})
                return
            if parts == ['api', 'skills']:
                from loop_anything.packaging.skill_bundle import bundle
                data = bundle(None)
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Disposition', 'attachment; filename=loop-anything-skills.zip')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if parts == ['api', 'package']:
                from loop_anything.packaging.skill_bundle import build_wheel
                filename, data = build_wheel()
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Disposition', 'attachment; filename=' + filename)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if parts == ['api','notification-channels']:
                self.send(platform_tools.call('notifications_config', {'action': 'read_channels'}))
                return
            if parts == ['api','assignments','review','report']:
                from loop_anything.runtime.web_assignments import read_report_html
                html=read_report_html(store,query.get('timeline_id'),query.get('key'))
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(html)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('Content-Security-Policy', "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:")
                try:
                    self.end_headers()
                    self.wfile.write(html)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                return
            if len(parts)==3 and parts[:2]==['api','assignments']:
                from loop_anything.runtime.web_assignments import overview
                self.send(overview(store,parts[2]))
                return
            if parts == ['api', 'platform']:
                import platform
                from loop_anything.capabilities import service_info
                self.send({'workspace_id': engine.workspace_id, 'service': service_info(), 'space': space, 'system': platform.system(), 'database': str(Path(store.filename).resolve()),
                           'keep_awake': power_status()})
            elif parts == ['api', 'resources']:
                self.send(platform_tools.call('resources', {}))
            elif len(parts) == 3 and parts[:2] == ['api', 'resources']:
                self.send(platform_tools.call('resources', {'resource_id': parts[2]}))
            elif parts == ['api', 'catalog']:
                self.send(store.catalog(
                    query.get('include_archived') == 'true',
                    summary=query.get('summary') == 'true',
                ))
            elif parts == ['api', 'drafts']:
                self.send(store.drafts(
                    query.get('include_archived') == 'true',
                    summary=query.get('summary') == 'true',
                ))
            elif parts == ['api', 'runs']:
                for k in ('limit','offset'):
                    if k in query:
                        try:query[k]=int(query[k])
                        except ValueError:raise Invalid(k+' must be an integer')
                for k in ('created_from','created_to','active_from','active_to'):
                    if k in query:
                        try:query[k]=float(query[k])
                        except ValueError:raise Invalid(k+' must be a Unix timestamp')
                for flag in ('root_only', 'latest_per_timeline'):
                    if flag in query:
                        if query[flag] not in ('true','false'):raise Invalid(flag + ' must be true or false')
                        query[flag]=query[flag]=='true'
                self.send(platform_tools.call('list_runs',query))
            elif len(parts) == 3 and parts[:2] == ['api', 'runs']:
                if query.get('view') == 'workspace':
                    from loop_anything.interfaces.run_workspace import read_workspace
                    self.send(read_workspace(store, engine.timeline_runtime, parts[2], query), compressible=True)
                    return
                current = store.get(parts[2])
                from loop_anything.interfaces.agent_tasks import task_list
                current['agent_tasks'] = task_list(current, engine.timeline_runtime)
                for owner in current['agent_sessions']:
                    wakeup = next((e for e in current['executions'] if e['id'] == owner.get('execution_id')), None)
                    if wakeup and not wakeup['implementation'].get('command'):
                        owner['tasks'] = task_list(current, engine.timeline_runtime, owner)['items']
                from loop_anything.runtime.timeline_plan import task_dependencies
                current['task_dependencies'] = task_dependencies(current)
                from loop_anything.runtime.timelines import public_status
                current['status']=public_status(current)
                self.send(current, compressible=True)
            elif len(parts) == 4 and parts[:2] == ['api', 'runs'] and parts[3] == 'artifact':
                source = None
                try:
                    query = parse_qs(urlsplit(self.path).query)
                    run = store.get(
                        parts[2], include_history=False, include_arrangements=False,
                        include_business_state=False, include_records=False,
                    )
                    attempt = engine.execution(run, query['execution'][0])
                    target = resolve_artifact_file(store, run, attempt, query['output'][0], json.loads(query.get('path', ['[]'])[0]))
                    mime = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
                    inline = mime in ('image/png', 'image/jpeg', 'image/gif', 'image/webp', 'application/pdf')
                    if mime.startswith('text/') or target.suffix in ('.md', '.json', '.log', '.csv'):
                        mime, inline = 'text/plain; charset=utf-8', True
                    source = target.open('rb')
                    size = os.fstat(source.fileno()).st_size
                except (KeyError, ValueError, TypeError, IndexError, OSError, StopIteration) as exc:
                    if source is not None:
                        try:
                            source.close()
                        except OSError:
                            pass
                    raise Invalid('Cannot open artifact: ' + str(exc)) from exc
                with source:
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(size))
                    self.send_header('Content-Disposition', ('inline' if inline else 'attachment') + "; filename*=UTF-8''" + quote(target.name))
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    if getattr(self, 'close_connection', False):
                        self.send_header('Connection', 'close')
                    try:
                        self.end_headers()
                        remaining = size
                        while remaining > 0:
                            chunk = source.read(min(65536, remaining))
                            if not chunk:
                                self.close_connection = True
                                return
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        self.close_connection = True
                        return
            elif len(parts) == 4 and parts[:2] == ['api', 'runs'] and parts[3] == 'tasks':
                from loop_anything.interfaces.agent_tasks import task_list
                self.send(task_list(
                    store.get(parts[2], include_history=False, include_arrangements=False, include_business_state=False),
                    engine.timeline_runtime,
                ))
            elif len(parts) == 5 and parts[:2] == ['api', 'runs'] and parts[3] == 'snapshot':
                run = store.get(parts[2])
                execution = engine.execution(run, parts[4])
                from loop_anything.runtime import timelines
                self.send({'snapshot': run, 'execution_id': execution['id'], 'token': execution.get('token'),
                           'settings_revision': execution['settings_revision'], 'output_contract': timelines.node_for_attempt(run, execution)['outputs']})
            else:
                if parts == ['favicon.ico']:
                    self.send_response(204)
                    self.send_header('Cache-Control', 'public, max-age=86400')
                    self.end_headers()
                    return
                rel = '/'.join(parts) if parts != [''] else 'index.html'
                target = (root / rel).resolve()
                if target.parent != root or target.suffix not in ('.html', '.js', '.css') or not target.is_file():
                    self.send({'error': 'Not found'}, 404)
                    return
                try:
                    st = target.stat()
                except OSError:
                    self.send({'error': 'Not found'}, 404)
                    return
                from loop_anything.capabilities import LOADED_BUILD
                filename = target.name
                cache_key = (filename, st.st_mtime_ns, LOADED_BUILD if filename == 'index.html' else '')
                cached_entry = static_cache.get(cache_key)
                if cached_entry is None:
                    raw_bytes = target.read_bytes()
                    if filename == 'index.html':
                        version = LOADED_BUILD.encode('ascii')
                        raw_bytes = re.sub(rb'((?:src|href)="/[\w.-]+\.(?:css|js))"',
                                           lambda match: match[1] + b'?v=' + version + b'"', raw_bytes)
                    gzip_bytes = gzip.compress(raw_bytes, compresslevel=6, mtime=0) if len(raw_bytes) >= 1024 else None
                    etag = '"' + hashlib.sha256(raw_bytes).hexdigest()[:16] + '"'
                    for old_k in [k for k in static_cache if k[0] == filename and k != cache_key]:
                        static_cache.pop(old_k, None)
                    cached_entry = (raw_bytes, gzip_bytes, etag)
                    static_cache[cache_key] = cached_entry
                raw_bytes, gzip_bytes, etag = cached_entry
                if target.suffix in ('.js', '.css') and query.get('v') == LOADED_BUILD:
                    cache_control = 'public, max-age=31536000, immutable'
                else:
                    cache_control = 'no-cache'
                if _etag_matches(self.headers.get('If-None-Match', ''), etag):
                    self.send_response(304)
                    self.send_header('ETag', etag)
                    self.send_header('Cache-Control', cache_control)
                    if gzip_bytes is not None:
                        self.send_header('Vary', 'Accept-Encoding')
                    try:
                        self.end_headers()
                    except (BrokenPipeError, ConnectionResetError):
                        self.close_connection = True
                    return
                use_gzip = gzip_bytes is not None and accepts_gzip(self.headers.get('Accept-Encoding', ''))
                body = gzip_bytes if use_gzip else raw_bytes
                self.send_response(200)
                self.send_header('Content-Type', (mimetypes.guess_type(filename)[0] or 'application/octet-stream') + '; charset=utf-8')
                self.send_header('Cache-Control', cache_control)
                self.send_header('ETag', etag)
                if gzip_bytes is not None:
                    self.send_header('Vary', 'Accept-Encoding')
                if use_gzip:
                    self.send_header('Content-Encoding', 'gzip')
                self.send_header('Content-Length', str(len(body)))
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True

        def do_POST(self):
            body_consumed = False
            try:
                # Block cross-origin browser mutations while supporting HTTP/HTTPS proxies, tunnels, and IPv6.
                origin = self.headers.get('Origin')
                request_host = self.headers.get('Host', '')
                if origin and urlsplit(origin).netloc != request_host:
                    raise Invalid('Cross-origin mutation rejected')
                content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
                if content_type in ('application/x-www-form-urlencoded', 'multipart/form-data', 'text/plain'):
                    raise Invalid('JSON content type required')
                length = int(self.headers.get('Content-Length', '0'))
                if urlsplit(self.path).path == '/api/timelines/import':
                    from loop_anything.runtime.timeline_transfer import MAX_BYTES
                    if not 0 < length <= MAX_BYTES:
                        raise Invalid('Timeline 文件大小须在 20 MiB 以内')
                    request_id = self.headers.get('X-Request-Id', '')
                    raw_import = self.rfile.read(length)
                    body_consumed = True
                    result = platform_tools.call('manage_timeline', {
                        'action': 'import', 'document': json.loads(raw_import), 'request_id': request_id})
                    self.send({'timeline_id': result['timeline']['id']})
                    return
                parts = urlsplit(self.path).path.strip('/').split('/')
                if parts == ['api', 'external', 'report']:
                    from loop_anything.runtime.external_reports import MAX_HTTP_REPORT_BYTES
                    if not self._external_report_authorized():
                        if 0 < length <= 512 * 1024:
                            self.rfile.read(length)
                            body_consumed = True
                        else:
                            self.close_connection = True
                        self.send({'ok': False, 'error': 'Unauthorized: invalid or missing Bearer token'}, 401)
                        return
                    if not 0 < length <= MAX_HTTP_REPORT_BYTES:
                        if 0 < length <= 1024 * 1024:
                            self.rfile.read(length)
                            body_consumed = True
                        else:
                            self.close_connection = True
                        self.send({'ok': False, 'error': f'External report payload must be <= {MAX_HTTP_REPORT_BYTES} bytes'}, 413)
                        return
                if not 0 < length <= 35_000_000:
                    raise Invalid('JSON body exceeds request limit')
                raw_bytes = self.rfile.read(length)
                body_consumed = True
                body = json.loads(raw_bytes)
                if not isinstance(body, dict):
                    raise Invalid('JSON object required')
                is_tools_route = (
                    parts == ['api', 'tools']
                    or (len(parts) == 6 and parts[0] == 'runs' and parts[2] == 'executions' and parts[4:] == ['api', 'tools'])
                )
                if is_tools_route and body.get('tool') == 'report_external':
                    from loop_anything.runtime.external_reports import MAX_HTTP_REPORT_BYTES
                    if not self._external_report_authorized():
                        self.send({'ok': False, 'error': 'Unauthorized: invalid or missing Bearer token'}, 401)
                        return
                    if length > MAX_HTTP_REPORT_BYTES:
                        self.send({'ok': False, 'error': f'External report payload must be <= {MAX_HTTP_REPORT_BYTES} bytes'}, 413)
                        return
                self.post(parts, body)
            except Conflict as exc:
                if not body_consumed:
                    self.close_connection = True
                self.send({'error': str(exc)}, 409)
            except (Invalid, KeyError, TypeError, ValueError) as exc:
                if not body_consumed:
                    self.close_connection = True
                self.send({'error': str(exc)}, 400)
            except Exception:
                if not body_consumed:
                    self.close_connection = True
                traceback.print_exc()
                self.send({'error': 'Internal error; inspect engine console'}, 500)

        def post(self, parts, body):
            req_base = self._observe_and_resolve_base()
            if body.get('expected_workspace') is not None and body['expected_workspace']!=engine.workspace_id:
                raise Conflict('Request belongs to another platform workspace')
            if parts == ['api', 'notification-outlets']:
                from loop_anything.runtime import notifications
                self.send(notifications.upsert_named_outlet(store, body))
                return
            if parts == ['api', 'external', 'report']:
                from loop_anything.runtime import external_reports
                self.send(external_reports.report(store, body, engine=engine, base_url=req_base))
                return
            if len(parts) == 4 and parts[:2] == ['api', 'topics'] and parts[3] in ('subscribe', 'notify-test', 'external-control'):
                from loop_anything.runtime import external_reports, topic_alerts, topic_view
                tid, act = parts[2], parts[3]
                if act == 'subscribe':
                    self.send(topic_view.subscribe_unified_topic(store, tid, body, engine=engine, base_url=req_base))
                elif act == 'notify-test':
                    self.send(topic_alerts.send_topic_test_notice(store, tid, body, engine=engine, base_url=req_base))
                else:
                    self.send(external_reports.external_control(store, tid, body))
                return
            if parts==['api','spaces']:
                if not self.personal_settings_allowed():
                    self.send({'error':'Personal spaces can only be configured on the local service'},403);return
                if not isinstance(body.get('change'),dict):raise Invalid('Supply configuration change')
                try:
                    updated=personal_spaces.configure(body['change'], revision=body.get('revision'))
                except ValueError as exc:
                    if 'revision' in str(exc).lower() or 'changed' in str(exc).lower():
                        raise Conflict(str(exc)) from exc
                    raise
                self.send({'space':space,'configuration':updated,'current_url':engine.web_url});return
            if len(parts)==6 and parts[:2]==['api','runs'] and parts[3]=='executions' and parts[5]=='resume':
                from loop_anything.runtime.native_sessions import resume
                self.send(resume(engine,parts[2],parts[4],body));return
            if len(parts) == 6 and parts[:2] == ['api', 'runs'] and parts[3] == 'executions' and parts[5] == 'terminal':
                if body.get('action')=='confirm_stopped':
                    if body.get('confirmed_stopped') is not True:raise Invalid('Explicit confirmation that the old process stopped is required')
                    from loop_anything.runtime.native_sessions import confirm_stopped
                    self.send(confirm_stopped(engine,parts[2],parts[4],body.get('session_id')));return
                self.send(engine.terminals.control(parts[2], parts[4], body.get('session_id'), body.get('data'), body.get('cols'), body.get('rows')))
                return
            if parts == ['api', 'platform', 'keep-awake']:
                if not protection or type(body.get('enabled')) is not bool:
                    raise Invalid('Supply enabled as a boolean; sleep protection must be available')
                store.keep_awake(body['enabled'])
                self.send(power_status())
                return
            if parts == ['api', 'executors', 'poll']:
                if not isinstance(body.get('worker'), dict):
                    raise Invalid('worker object required')
                self.send(dict(ok=True, **engine.executors.poll(body['worker'])))
                return
            if parts == ['api', 'executors', 'report']:
                if not isinstance(body.get('id'), str) or not isinstance(body.get('token'), str) or not isinstance(body.get('update'), dict):
                    raise Invalid('id, token and update object required')
                self.send(dict(ok=True, **engine.executors.report(body['id'], body['token'], body['update'])))
                return
            if len(parts) == 6 and parts[0] == 'runs' and parts[2] == 'executions' and parts[4:] == ['api', 'tools']:
                from loop_anything.capabilities import LOADED_BUILD
                run_id, token = parts[1], parts[3]
                if not isinstance(body.get('tool'), str) or not body['tool']:
                    raise Invalid('tool name required')
                result = platform_tools.respond(
                    body['tool'],
                    body.get('arguments', {}),
                    base_url=req_base,
                    caller_run_id=run_id,
                    caller_token=token,
                )
                result['workspace_id'] = engine.workspace_id
                result['service_build'] = LOADED_BUILD
                if result.get('ok') and body.get('tool') == 'start_run' and result.get('timeline_id'):
                    from loop_anything.runtime import work as work_runtime
                    share_base = self._observe_and_resolve_base(shareable_only=True) or req_base
                    work_runtime.attach_run_urls(store, result, share_base)
                self.send(result, 200 if result['ok'] else 409 if result['error']['code'] == 'conflict' else 400)
                return
            if parts == ['api', 'tools']:
                from loop_anything.capabilities import LOADED_BUILD, service_info
                if body.get('tool') == '_skills':
                    from loop_anything.packaging.skill_bundle import bundle
                    data = bundle(None)
                    self.send({'ok': True, 'workspace_id': engine.workspace_id,
                               'service': service_info(), 'service_build': LOADED_BUILD,
                               'base64': base64.b64encode(data).decode('ascii'), 'bytes': len(data)})
                    return
                if body.get('tool') == '_package':
                    from loop_anything.packaging.skill_bundle import build_wheel
                    filename, data = build_wheel()
                    self.send({'ok': True, 'workspace_id': engine.workspace_id,
                               'service': service_info(), 'service_build': LOADED_BUILD,
                               'filename': filename, 'base64': base64.b64encode(data).decode('ascii'), 'bytes': len(data)})
                    return
                result = platform_tools.respond(body['tool'],body.get('arguments',{}),base_url=req_base)
                result['workspace_id'] = engine.workspace_id
                result['service_build'] = LOADED_BUILD
                if result.get('ok') and body.get('tool') == 'start_run' and result.get('timeline_id'):
                    from loop_anything.runtime import work as work_runtime
                    share_base = self._observe_and_resolve_base(shareable_only=True) or req_base
                    work_runtime.attach_run_urls(store, result, share_base)
                self.send(result, 200 if result['ok'] else 409 if result['error']['code'] == 'conflict' else 400)
                return
            if parts == ['api', 'packages', 'export']:
                from loop_anything.packaging.packages import make_archive, decode_assets
                assets=decode_assets(body.get('assets',[]))
                data=make_archive(body['document'],assets)
                self.send({'base64': base64.b64encode(data).decode(), 'bytes': len(data)})
            elif parts == ['api', 'packages', 'inspect']:
                from loop_anything.packaging.packages import read_archive, validate_document, effective_definition
                data = base64.b64decode(body['base64'], validate=True)
                document, assets, key, _ = read_archive(data)
                self.send({'document': dict(document, loop_definition=effective_definition(document)), 'key': key, 'report': validate_document(document),
                           'assets': [{'path': n, 'base64': base64.b64encode(v[0]).decode(), 'executable': v[1]} for n, v in assets.items()]})
            elif parts == ['api', 'packages', 'install']:
                from loop_anything.packaging.packages import install
                self.send(install(store,base64.b64decode(body['base64'],validate=True)),201)
            elif parts == ['api', 'packages', 'draft']:
                from loop_anything.packaging.packages import import_draft
                self.send(import_draft(store,base64.b64decode(body['base64'],validate=True)),201)
            elif parts == ['api', 'packages', 'read']:
                from loop_anything.packaging.packages import load_installed, installed_assets, effective_definition
                document, directory = load_installed(store.filename, body['key'])
                assets = installed_assets(document, directory)
                self.send({'document': dict(document, loop_definition=effective_definition(document)),
                           'assets': [{'path': n, 'base64': base64.b64encode(v[0]).decode(), 'executable': v[1]} for n, v in assets.items()]})
            elif parts == ['api', 'packages', 'smoke']:
                from loop_anything.packaging.packages import load_installed, smoke
                from loop_anything.packaging.configuration import installed
                document, directory, configuration = installed(store.filename, body['key'])
                self.send(smoke(document, directory, configuration=configuration['config']))
            elif parts == ['api', 'runs']:
                res = platform_tools.call('start_run', body)
                self.send(res, 201)
            elif len(parts) == 4 and parts[:2] == ['api', 'runs']:
                run_id, action = parts[2:]
                if action == 'request':
                    from loop_anything.interfaces.agent_tasks import user_request
                    result = user_request(store,run_id,body['text'])
                elif action == 'agent':
                    from loop_anything.interfaces.agent_tasks import RunTools
                    if body.get('operation') == 'release_stopped':
                        from loop_anything.interfaces.agent_tasks import recover_owner
                        recover_owner(store, run_id, body['token'], body.get('confirmed_stopped'))
                        result = {'released': True}
                    else:
                        session = RunTools(store, run_id, body.get('token'))
                        if body.get('tool') == 'list':
                            from loop_anything.interfaces.agent_tasks import require_owner
                            if body.get('token') is not None:
                                require_owner(
                                    store.get(
                                        run_id, include_history=False, include_arrangements=False,
                                        include_business_state=False, include_records=False,
                                    ),
                                    body['token'],
                                )
                            self.send(session.definitions())
                            return
                        arguments=dict(body.get('arguments',{}),run_id=run_id)
                        if 'token' in body:arguments['token']=body['token']
                        result=platform_tools.respond(body['tool'],arguments)
                        self.send(result, 200 if result['ok'] else 409 if result['error']['code'] == 'conflict' else 400)
                        return
                elif action == 'command':
                    if not body.get('operator_token'):
                        from loop_anything.runtime.store import uid
                        result = platform_tools.call('control_run', {'action': 'submit_request',
                            'request_id': body.get('request_id') or uid('control'),
                            'operation': 'command', 'run_id': run_id,
                            'arguments': {k: body[k] for k in ('action', 'hook_firing', 'notification_id', 'ref', 'parameters') if k in body}})
                    else:
                        result = engine.command(run_id, body['action'], body.get('execution_id'),
                                                **{k: body[k] for k in ('hook_firing', 'notification_id', 'operator_token', 'parameters') if k in body})
                elif action == 'submit':
                    result = engine.submit(run_id, body['execution_id'], body['token'], body['envelope'])
                elif action == 'event':
                    engine.event(run_id, body['event_id'], body['name'], body['payload'], body.get('key'))
                    result = store.get(run_id)
                else:
                    raise Invalid('Unknown operation')
                self.send(result)
            else:
                raise Invalid('Unknown route')

    class LocalHTTPServer(ThreadingHTTPServer):
        daemon_threads = True

        def service_actions(self):
            # Windows execution-state assertions belong to their calling thread.
            if protection:
                protection.set_enabled(store.keep_awake(default=protection.enabled))

        def server_bind(self):
            # Loopback needs no reverse DNS; a broken resolver must not block startup.
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address

    server = LocalHTTPServer((host, port), Handler)
    from loop_anything.runtime.work import format_http_host
    engine.web_url = format_http_host(host, server.server_port)
    engine.platform_url = public_url or engine.web_url
    if initial_run is not None:
        try:
            created = platform_tools.call('start_run', initial_run)
            print(json.dumps(created, ensure_ascii=False), flush=True)
        except Exception:
            server.server_close()
            engine.close()
            raise
    from loop_anything.runtime.service_host import ServiceHost
    runtime=ServiceHost(engine,mailbox).start()
    print('Loop Anything platform: http://127.0.0.1:%s' % server.server_port, flush=True)
    print('Health check: ' + engine.web_url + '/api/health', flush=True)
    if host not in ('127.0.0.1', 'localhost'):
        print('Team platform: http://<server-address>:%s' % server.server_port, flush=True)
    print('Database: ' + str(Path(store.filename).resolve()), flush=True)
    if protection and protection.status()['error']:
        print('WARNING: sleep protection unavailable: ' + protection.status()['error'], flush=True)
    if open_browser:
        import webbrowser
        try:target=personal_spaces.browser_url(personal_spaces.read()) if space=='local' else engine.web_url
        except ValueError as exc:print(str(exc),flush=True)
        else:webbrowser.open(target)
    print('Local engine active. Keep this process running; Ctrl+C exits.', flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        runtime.close()
