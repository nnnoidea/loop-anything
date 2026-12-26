"""Local same-origin workspace for loop_definition authoring and run settings."""
import json
import base64
import gzip
import hashlib
import mimetypes
import os
import re
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, quote
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.paths import platform_skill_directory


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


def serve(store, engine, port, initial_run=None, protection=None, open_browser=False, host='127.0.0.1', mailbox=None, public_url=None):
    from loop_anything.interfaces.platform_tools import PlatformTools
    from loop_anything.interfaces.schedules import ScheduleControls
    platform_tools = PlatformTools(store)
    space=getattr(store,'space','local')
    schedules = ScheduleControls(store.filename, local=space=='local',
                                 observed_directory=getattr(store,'observed_schedules',None))
    from loop_anything.runtime.tool_client import module
    personal_spaces=module('spaces')
    root = Path(__file__).resolve().parents[1] / 'web'
    timeline_guide = (platform_skill_directory() / 'references/run.md').read_text(encoding='utf-8')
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
        def log_message(self, *_):
            pass

        def send(self, data, status=200, compressible=True):
            content = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
            encoded = compressible and len(content) >= 2_048 and accepts_gzip(self.headers.get('Accept-Encoding', ''))
            if encoded:
                content = gzip.compress(content, compresslevel=1, mtime=0)
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            if compressible:
                self.send_header('Vary', 'Accept-Encoding')
            if encoded:
                self.send_header('Content-Encoding', 'gzip')
            self.send_header('Content-Length', str(len(content)))
            try:
                self.end_headers()
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The browser left the view before the response finished.

        def personal_settings_allowed(self):
            return space=='local' and host in ('127.0.0.1','localhost','::1') and self.client_address[0] in ('127.0.0.1','::1') and self.headers.get('Host') in tuple(name+':'+str(server.server_port) for name in ('127.0.0.1','localhost','[::1]'))

        def _companion_mount_forbidden(self):
            return not self.personal_settings_allowed() and not os.environ.get('LOOP_COMPANION_ALLOWED_ROOTS', '').strip()

        def _probe_command_forbidden(self, payload):
            if not isinstance(payload, dict) or payload.get('probe_command') is None:
                return False
            if self.personal_settings_allowed():
                return False
            return os.environ.get('LOOP_COMPANION_ALLOW_PROBE_COMMANDS', '').strip().lower() not in ('1', 'true', 'yes')

        def _observe_and_resolve_base(self, *, shareable_only=False):
            from loop_anything.runtime import work as work_runtime
            proto = (self.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
            if proto not in ('http', 'https'):
                origin = (self.headers.get('Origin') or '').strip().lower()
                proto = 'https' if origin.startswith('https://') else 'http'
            req_base = work_runtime.validate_host_header(self.headers.get('Host') or '', scheme=proto)
            if req_base:
                work_runtime.record_observed_web_base(store, req_base)
            return work_runtime.resolve_shareable_web_url(store, engine=engine, request_base=req_base, shareable_only=shareable_only)

        def do_GET(self):
            try:
                self.get()
            except Conflict as exc:
                self.send({'error': str(exc)}, 409)
            except Invalid as exc:
                self.send({'error': str(exc)}, 404)

        def get(self):
            parsed = urlsplit(self.path)
            parts = parsed.path.strip('/').split('/')
            query = {k:v[-1] for k,v in parse_qs(parsed.query,keep_blank_values=True).items()}
            if parts[:1] in (['api'], ['communication']):
                self._observe_and_resolve_base()
            if len(parts) == 3 and parts[:2] == ['api', 'topics']:
                from loop_anything.runtime import companion_watch
                self.send(companion_watch.read_unified_topic(store, parts[2], engine=engine), compressible=True)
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
            if parts == ['api', 'schedules']:
                self.send(schedules.list())
                return
            if parts == ['api', 'workbench']:
                from loop_anything.runtime.monitoring import workbench_runs
                self.send(workbench_runs(store))
                return
            if parts == ['api', 'companions']:
                from loop_anything.runtime import companion_watch
                if any(k in query for k in ('query', 'status')):
                    self.send(companion_watch.query_companions(
                        store,
                        companion_id=query.get('companion_id'),
                        query=query.get('query', ''),
                        status=query.get('status', ''),
                        refresh=False,
                        include_evidence=False,
                    ))
                    return
                self.send({'companions': companion_watch.list_watches(store, compact=True),
                           'outlets': companion_watch.available_outlets(store)})
                return
            if len(parts) == 3 and parts[:2] == ['api', 'companions']:
                from loop_anything.runtime import companion_watch
                self.send({'companion': companion_watch.read_watch(store, parts[2]),
                           'outlets': companion_watch.available_outlets(store)})
                return
            if parts == ['api', 'monitoring']:
                from loop_anything.runtime import monitoring
                opts = {}
                for k in ('offset', 'limit'):
                    if k in query:
                        try: opts[k] = int(query[k])
                        except ValueError: raise Invalid(k + ' must be an integer')
                for k in ('charts_only', 'include_charts', 'dashboard_only'):
                    if k in query:
                        if query[k] not in ('true', 'false'): raise Invalid(k + ' must be true or false')
                        opts[k] = query[k] == 'true'
                if 'run_group' in query:
                    opts['run_group'] = query['run_group']
                self.send(monitoring.overview(store, **opts), compressible=True)
                return
            if len(parts)==4 and parts[:2]==['api','runs'] and parts[3]=='metrics':
                from loop_anything.runtime.monitoring import charts_for_run
                self.send({'charts':charts_for_run(store,parts[2])},compressible=True)
                return
            if len(parts)==5 and parts[0]=='communication' and parts[3:]==['api','tools']:
                self.send(engine.communication.scoped_definitions(parts[1],parts[2]));return
            if len(parts)==5 and parts[0]=='communication' and parts[3:]==['api','platform']:
                if not engine.communication.authorized({'request_id':parts[1],'token':parts[2]}):raise Conflict('Invalid execution credential')
                parts=['api','platform']
            if len(parts) == 6 and parts[:2] == ['api', 'runs'] and parts[3] == 'executions' and parts[5] in ('terminal','session'):
                engine.execution(store.get(parts[2]), parts[4])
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
            if parts == ['api', 'tools']:
                from loop_anything.capabilities import service_info
                self.send({'workspace_id': engine.communication.settings()['instance_id'], 'service': service_info(), 'instructions': PlatformTools.instructions, 'tools': platform_tools.definitions()})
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
                self.end_headers()
                try:
                    self.wfile.write(html)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if len(parts)==3 and parts[:2]==['api','assignments']:
                from loop_anything.runtime.web_assignments import overview
                self.send(overview(store,parts[2]))
                return
            if parts == ['api', 'platform']:
                import platform
                from loop_anything.capabilities import service_info
                self.send({'workspace_id':engine.communication.settings()['instance_id'], 'service': service_info(), 'space':space, 'system': platform.system(), 'database': str(Path(store.filename).resolve()),
                           'keep_awake': power_status()})
            elif parts == ['api', 'resources']:
                self.send(platform_tools.call('resources', {}))
            elif len(parts) == 3 and parts[:2] == ['api', 'resources']:
                self.send(platform_tools.call('resources', {'resource_id': parts[2]}))
            elif parts == ['api', 'catalog']:
                self.send([dict(item, timeline_guide=timeline_guide) for item in store.catalog(query.get('include_archived')=='true')])
            elif parts == ['api', 'drafts']:
                self.send(store.drafts(query.get('include_archived')=='true'))
            elif parts == ['api', 'runs']:
                for k in ('limit','offset'):
                    if k in query:
                        try:query[k]=int(query[k])
                        except ValueError:raise Invalid(k+' must be an integer')
                for k in ('created_from','created_to','active_from','active_to'):
                    if k in query:
                        try:query[k]=float(query[k])
                        except ValueError:raise Invalid(k+' must be a Unix timestamp')
                if 'root_only' in query:
                    if query['root_only'] not in ('true','false'):raise Invalid('root_only must be true or false')
                    query['root_only']=query['root_only']=='true'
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
                from loop_anything.packaging.packages import load_installed
                try:
                    query = parse_qs(urlsplit(self.path).query)
                    run = store.get(parts[2])
                    attempt = engine.execution(run, query['execution'][0])
                    port = query['output'][0]
                    node = run['loop_definition']['nodes'][attempt['node']]
                    schema = run['loop_definition']['records'][node['outputs'][port]['record_type']]
                    value = attempt['outputs'][port]
                    for key in json.loads(query.get('path', ['[]'])[0]):
                        if schema['type'] == 'array' and type(key) is int:
                            schema, value = schema['items'], value[key]
                        elif schema['type'] == 'object' and isinstance(key, str):
                            schema, value = schema['properties'][key], value[key]
                        else:
                            raise Invalid('Invalid artifact field')
                    if schema.get('format') != 'file' or not isinstance(value, str):
                        raise Invalid('This output is not a declared file')
                    from loop_anything.runtime.timelines import task_resources
                    resource_key,_=task_resources(run,attempt['node'])
                    _, package_root = load_installed(store.filename, resource_key)
                    directory = Path(attempt['implementation'].get('cwd') or package_root)
                    base = (directory if directory.is_absolute() else Path(package_root) / directory).resolve()
                    target = (base / value).resolve()
                    if not target.is_relative_to(base) or not target.is_file():
                        raise Invalid('Artifact is missing or outside this execution working directory')
                    mime = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
                    inline = mime in ('image/png', 'image/jpeg', 'image/gif', 'image/webp', 'application/pdf')
                    if mime.startswith('text/') or target.suffix in ('.md', '.json', '.log', '.csv'):
                        mime, inline = 'text/plain; charset=utf-8', True
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(target.stat().st_size))
                    self.send_header('Content-Disposition', ('inline' if inline else 'attachment') + "; filename*=UTF-8''" + quote(target.name))
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    self.end_headers()
                    with target.open('rb') as source:
                        while chunk := source.read(65536):
                            self.wfile.write(chunk)
                except (KeyError, ValueError, TypeError, IndexError, OSError, StopIteration) as exc:
                    raise Invalid('Cannot open artifact: ' + str(exc)) from exc
            elif len(parts) == 4 and parts[:2] == ['api', 'runs'] and parts[3] == 'tasks':
                from loop_anything.interfaces.agent_tasks import task_list
                self.send(task_list(store.get(parts[2]), engine.timeline_runtime))
            elif len(parts) == 5 and parts[:2] == ['api', 'runs'] and parts[3] == 'snapshot':
                run = store.get(parts[2])
                execution = engine.execution(run, parts[4])
                from loop_anything.interfaces.agent_tasks import node_for
                self.send({'snapshot': run, 'execution_id': execution['id'], 'token': execution.get('token'),
                           'settings_revision': execution['settings_revision'], 'output_contract': node_for(run, execution['node'])['outputs']})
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
                        pass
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
                    pass

        def do_POST(self):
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
                    result = platform_tools.call('manage_timeline', {
                        'action': 'import', 'document': json.loads(self.rfile.read(length)), 'request_id': request_id})
                    self.send({'timeline_id': result['timeline']['id']})
                    return
                if not 0 < length <= 35_000_000:
                    raise Invalid('JSON body exceeds request limit')
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise Invalid('JSON object required')
                parts = urlsplit(self.path).path.strip('/').split('/')
                self.post(parts, body)
            except Conflict as exc:
                self.send({'error': str(exc)}, 409)
            except (Invalid, KeyError, TypeError, ValueError) as exc:
                self.send({'error': str(exc)}, 400)
            except Exception:
                traceback.print_exc()
                self.send({'error': 'Internal error; inspect engine console'}, 500)

        def post(self, parts, body):
            req_base = self._observe_and_resolve_base()
            if parts==['api','assignments']:
                from loop_anything.runtime.web_assignments import start
                self.send(start(store,body))
                return
            if len(parts)==4 and parts[:2]==['api','assignments'] and parts[3] in ('reply','instruct','stop'):
                from loop_anything.runtime import web_assignments
                result=(web_assignments.stop_plan(store,parts[2]) if parts[3]=='stop'
                        else web_assignments.follow_up(store,parts[2],body,instruction=parts[3]=='instruct'))
                self.send(result)
                return
            if body.get('expected_workspace') is not None and body['expected_workspace']!=engine.communication.settings()['instance_id']:
                raise Conflict('Request belongs to another platform workspace')
            if parts == ['api', 'notification-outlets']:
                from loop_anything.runtime import notifications
                self.send(notifications.upsert_named_outlet(store, body))
                return
            if parts == ['api', 'companions']:
                if self._companion_mount_forbidden():
                    self.send({'error': '非本机访问接入实验目录需在服务端配置 LOOP_COMPANION_ALLOWED_ROOTS 允许根目录'}, 403)
                    return
                if self._probe_command_forbidden(body):
                    self.send({'error': '非本机访问配置自定义 probe_command 需在服务端显式开启 LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1'}, 403)
                    return
                from loop_anything.runtime import companion_watch
                self.send(companion_watch.register_watch(store, body, base_url=req_base, engine=engine), 200 if body.get('preview_only') else 201)
                return
            if len(parts) == 4 and parts[:2] == ['api', 'topics'] and parts[3] in ('subscribe', 'reroot', 'incident', 'notify-test'):
                from loop_anything.runtime import companion_watch
                tid, act = parts[2], parts[3]
                if act == 'subscribe':
                    if self._probe_command_forbidden(body):
                        self.send({'error': '非本机访问配置自定义 probe_command 需在服务端显式开启 LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1'}, 403)
                        return
                    self.send(companion_watch.subscribe_unified_topic(store, tid, body, engine=engine, base_url=req_base))
                elif act == 'notify-test':
                    self.send(companion_watch.send_topic_test_notice(store, tid, body, engine=engine, base_url=req_base))
                elif act == 'reroot':
                    if self._companion_mount_forbidden():
                        self.send({'error': '非本机访问切换实验目录需在服务端配置 LOOP_COMPANION_ALLOWED_ROOTS 允许根目录'}, 403)
                        return
                    res = companion_watch.reroot_watch(store, tid, new_path=body.get('new_path') or body.get('path') or '', base_url=req_base, engine=engine)
                    self.send({'companion': res['companion'], 'topic': companion_watch.read_unified_topic(store, res['companion']['timeline_id'], engine=engine)})
                else:
                    self.send(companion_watch.companion_incident_action(store, dict(body, timeline_id=tid)))
                return
            if len(parts) == 4 and parts[:2] == ['api', 'companions'] and parts[3] in ('sync', 'subscribe', 'reroot', 'incident', 'notify-test', 'analyze', 'delete'):
                from loop_anything.runtime import companion_watch
                cid, act = parts[2], parts[3]
                if act == 'sync':
                    self.send(companion_watch.sync_watch(store, cid, base_url=req_base, engine=engine))
                elif act == 'subscribe':
                    if self._probe_command_forbidden(body):
                        self.send({'error': '非本机访问配置自定义 probe_command 需在服务端显式开启 LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1'}, 403)
                        return
                    self.send(companion_watch.subscribe_unified_topic(store, cid, body, engine=engine, base_url=req_base))
                elif act == 'reroot':
                    if self._companion_mount_forbidden():
                        self.send({'error': '非本机访问切换实验目录需在服务端配置 LOOP_COMPANION_ALLOWED_ROOTS 允许根目录'}, 403)
                        return
                    res = companion_watch.reroot_watch(store, cid, new_path=body.get('new_path') or body.get('path') or '', base_url=req_base, engine=engine)
                    self.send({'companion': res['companion'], 'topic': companion_watch.read_unified_topic(store, res['companion']['timeline_id'], engine=engine)})
                elif act == 'incident':
                    self.send(companion_watch.companion_incident_action(store, dict(body, companion_id=cid)))
                elif act == 'notify-test':
                    self.send(companion_watch.send_topic_test_notice(store, cid, body, engine=engine, base_url=req_base))
                elif act == 'analyze':
                    self.send(companion_watch.analyze_watch_with_agent(store, cid, body))
                else:
                    self.send(companion_watch.delete_watch(store, cid))
                return
            if parts==['api','spaces']:
                if not self.personal_settings_allowed():
                    self.send({'error':'Personal spaces can only be configured on the local service'},403);return
                if not isinstance(body.get('change'),dict):raise Invalid('Supply configuration change')
                self.send({'space':space,'configuration':personal_spaces.configure(body['change']),'current_url':engine.web_url});return
            if len(parts) == 4 and parts[:2] == ['api', 'schedules']:
                self.send(schedules.control(parts[2], parts[3], body))
                return
            if len(parts)==5 and parts[0]=='communication' and parts[3:]==['api','tools']:
                result=engine.communication.scoped_tool(parts[1],parts[2],body['tool'],body.get('arguments',{}))
                self.send(dict(result,ok=not bool(result.get('pending'))));return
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
            if parts == ['api', 'monitoring', 'dashboard']:
                from loop_anything.runtime import monitoring
                from loop_anything.interfaces.agent_tasks import object_schema
                from loop_anything.runtime.model import contract
                contract(body, object_schema({
                    'offset': {'type': 'integer', 'minimum': 0},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                    'run_group': {'enum': ['active', 'finished']},
                    'charts_only': {'type': 'boolean'},
                    'include_charts': {'type': 'boolean'},
                    'dashboard_only': {'type': 'boolean'},
                }, []), 'arguments')
                self.send(monitoring.overview(store, **body), compressible=True)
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
            if parts == ['api', 'tools']:
                from loop_anything.capabilities import LOADED_BUILD, service_info
                if body.get('tool') == '_skills':
                    from loop_anything.packaging.skill_bundle import bundle
                    data = bundle(None)
                    self.send({'ok': True, 'workspace_id': engine.communication.settings()['instance_id'],
                               'service': service_info(), 'service_build': LOADED_BUILD,
                               'base64': base64.b64encode(data).decode('ascii'), 'bytes': len(data)})
                    return
                if body.get('tool') == '_package':
                    from loop_anything.packaging.skill_bundle import build_wheel
                    filename, data = build_wheel()
                    self.send({'ok': True, 'workspace_id': engine.communication.settings()['instance_id'],
                               'service': service_info(), 'service_build': LOADED_BUILD,
                               'filename': filename, 'base64': base64.b64encode(data).decode('ascii'), 'bytes': len(data)})
                    return
                tool_args = body.get('arguments') if isinstance(body.get('arguments'), dict) else {}
                if body.get('tool') == 'manage_monitor' and tool_args.get('action') in ('watch_dir', 'subscribe_dir') and self._probe_command_forbidden(tool_args):
                    self.send({
                        'ok': False,
                        'error': {
                            'code': 'forbidden',
                            'message': '非本机访问配置自定义 probe_command 需在服务端显式开启 LOOP_COMPANION_ALLOW_PROBE_COMMANDS=1',
                        },
                        'workspace_id': engine.communication.settings()['instance_id'],
                        'service_build': LOADED_BUILD,
                    }, 403)
                    return
                if body.get('tool') == 'manage_monitor' and tool_args.get('action') in ('watch_dir', 'reroot_dir') and self._companion_mount_forbidden():
                    self.send({
                        'ok': False,
                        'error': {
                            'code': 'forbidden',
                            'message': '非本机访问接入或切换实验目录需在服务端配置 LOOP_COMPANION_ALLOWED_ROOTS 允许根目录',
                        },
                        'workspace_id': engine.communication.settings()['instance_id'],
                        'service_build': LOADED_BUILD,
                    }, 403)
                    return
                result = platform_tools.respond(body['tool'],body.get('arguments',{}))
                result['workspace_id'] = engine.communication.settings()['instance_id']
                result['service_build'] = LOADED_BUILD
                if result.get('ok') and body.get('tool') == 'start_run' and result.get('timeline_id'):
                    from loop_anything.runtime import work as work_runtime, timelines as tl_runtime
                    if isinstance(tool_args.get('chat_context'), dict) and tool_args['chat_context']:
                        from loop_anything.runtime.communication_conversations import remember_owner_session
                        rem = remember_owner_session(store, tool_args['chat_context'], owner=str(tool_args.get('created_by') or '').strip())
                        if rem and rem.get('route'):
                            with work_runtime.transaction(store) as db:
                                tl_doc = tl_runtime.get(db, result['timeline_id'])
                                if not tl_doc.get('origin_route'):
                                    tl_doc['origin_route'] = rem['route']
                                    tl_runtime.save(db, tl_doc)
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
                if isinstance(body.get('chat_context'), dict) and body['chat_context'] and res.get('timeline_id'):
                    from loop_anything.runtime import work as work_runtime, timelines as tl_runtime
                    from loop_anything.runtime.communication_conversations import remember_owner_session
                    rem = remember_owner_session(store, body['chat_context'], owner=str(body.get('created_by') or '').strip())
                    if rem and rem.get('route'):
                        with work_runtime.transaction(store) as db:
                            tl_doc = tl_runtime.get(db, res['timeline_id'])
                            if not tl_doc.get('origin_route'):
                                tl_doc['origin_route'] = rem['route']
                                tl_runtime.save(db, tl_doc)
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
                                require_owner(store.get(run_id), body['token'])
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
        try:
            schedules.close()
        finally:
            runtime.close()
