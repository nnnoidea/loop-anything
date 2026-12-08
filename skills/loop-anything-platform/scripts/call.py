"""Portable client included in exported Skills; calls the platform's real tools."""
import argparse
import base64
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def fetch(url, data=None, request_id=None, wait=30):
    if url.startswith('nas:'):
        try:
            from platform_transport import fetch as nas_fetch
            return nas_fetch(url,data,request_id,wait)
        except (OSError,ValueError) as exc:return {'ok':False,'transport_error':True,'error':str(exc)}
    headers = {'Content-Type': 'application/json'}
    request = Request(url, data=data, headers=headers)
    try:
        http_timeout = max(30.0, float(wait)) if wait is not None else 30.0
        with urlopen(request, timeout=http_timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            return {'ok': False, 'error': json.load(exc)}
        except (ValueError, OSError):
            return {'ok': False, 'error': 'HTTP %s' % exc.code}
    except (URLError, OSError, ValueError) as exc:
        return {'ok': False, 'transport_error':True, 'error': str(exc), 'hint': 'Start Loop Anything and check your local/team spaces configuration or the explicit --url. No other space was contacted.'}


def check_connection(url):
    url = url.rstrip('/')
    status = fetch(url + '/api/platform')
    tools = fetch(url + '/api/tools')
    if not isinstance(status, dict) or 'keep_awake' not in status:
        return {'ok': False, 'url': url, 'error': status}
    if not isinstance(tools, dict) or not isinstance(tools.get('tools'), list):
        return {'ok': False, 'url': url, 'error': tools}
    return {'ok': True, 'url': url, 'tool_count': len(tools['tools']),
            'platform': status, 'service': tools.get('service', status.get('service')), 'agent_execution': 'not_checked'}


def load_json(value):
    return json.loads(Path(value[1:]).read_text(encoding='utf-8') if value.startswith('@') else value)


def space_config_module(name):
    import importlib.util
    spec=importlib.util.spec_from_file_location('_personal_spaces',Path(__file__).with_name(name+'.py'))
    config=importlib.util.module_from_spec(spec);spec.loader.exec_module(config)
    return config


def space_config():return space_config_module('spaces')


def main():
    if len(sys.argv)>1 and sys.argv[1]=='spaces':
        return space_config().main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tool', nargs='?', default='list')
    parser.add_argument('--arguments', default='{}', help='JSON object or @UTF8_JSON_FILE')
    parser.add_argument('--name', help='With list, show one tool and its full arguments. With profile, set the local display name.')
    parser.add_argument('--created-by', help='Override human attribution for a new Run or standalone collaboration')
    parser.add_argument('--url', help='Target for new work/discovery; cannot override existing work')
    parser.add_argument('--space',choices=['local','team'],help='Choose a configured space for this call')
    parser.add_argument('--work', help='Returned work_id for same-name resources or platform-wide follow-up; no address needed')
    parser.add_argument('--request-id', help='Reuse a NAS operation ID, or read it with the result command')
    parser.add_argument('--wait', type=float, default=None, help='Seconds to wait for a platform HTTP/NAS response (defaults to 30, or longer for check_loop replay/smoke); timeout never cancels the operation')
    parser.add_argument('--notification-command', help='Sender argv as JSON or @UTF8_JSON_FILE (start_run or control_run action=change_settings only)')
    parser.add_argument('--output', help='Write an exported Loop ZIP or Timeline JSON to this new file')
    parser.add_argument('--if-changed',action='store_true',help='For list_runs with known_revisions: exit 0 on changes, 1 if unchanged, 2 on error.')
    args = parser.parse_args()
    values = load_json(args.arguments)
    if not isinstance(values,dict):parser.error('Arguments must be an object')
    if args.notification_command is not None and not (args.tool == 'start_run' or (args.tool == 'control_run' and values.get('action') == 'change_settings')):
        parser.error('--notification-command is only for start_run or control_run(action=change_settings)')
    profile_path = Path(os.environ.get('LOOP_ANYTHING_PROFILE') or Path.home()/'.config/loop-anything/profile.json')
    profile = {}
    if args.tool in ('profile','start_run','collaborate'):
        try:
            saved=json.loads(profile_path.read_text(encoding='utf-8')) if profile_path.exists() else {}
            name=saved.get('user_name','') if isinstance(saved,dict) else None
            if not isinstance(name,str):raise ValueError('invalid user_name')
            profile=saved
        except (OSError,ValueError) as exc:
            if args.tool=='profile' and args.name is None:parser.error('Cannot read name profile '+str(profile_path)+': '+str(exc))
            print('Ignoring unavailable optional name profile '+str(profile_path)+'; explicit attribution remains available.',file=sys.stderr)
    if args.tool == 'profile':
        if args.name is not None:
            name=args.name.strip()
            profile['user_name']=name
            profile_path.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=profile_path.parent,prefix=profile_path.name+'.',delete=False) as stream:
                temporary=Path(stream.name)
                stream.write(json.dumps(profile,ensure_ascii=False,indent=2)+'\n')
            try:temporary.replace(profile_path)
            finally:temporary.unlink(missing_ok=True)
        print(json.dumps({'user_name':profile.get('user_name',''),'path':str(profile_path)},ensure_ascii=False))
        return
    if args.name is not None and args.tool != 'list':parser.error('--name is for list or profile')
    creates_attributed = args.tool == 'start_run' or (args.tool == 'collaborate' and values.get('action') in ('start', 'request'))
    if args.created_by is not None and not creates_attributed:
        parser.error('--created-by is only for start_run or collaborate(action=start|request)')
    if args.tool == 'list' and args.name is not None:
        values['name'] = args.name
    bindings = {}
    if os.environ.get('LOOP_ANYTHING_WORK') and not (args.url or args.space or args.work):
        bindings = json.loads(os.environ.get('LOOP_ANYTHING_TOOL_ARGS', '{}'))
        defaults = dict(bindings.get(args.tool, {}))
        action = values.get('action')
        if args.tool == 'collaborate':
            if action == 'request':
                defaults = {k: defaults[k] for k in ('source', 'token') if k in defaults}
                if values.get('source') == {}:
                    values.pop('source')
                if values.get('collaboration_id') or values.get('context_id') or ('source' in defaults and values.get('source', defaults['source']) != defaults['source']):
                    defaults = {}
            elif action == 'wait':
                defaults = {k: defaults[k] for k in ('run_id', 'token') if k in defaults}
            else:
                defaults = {}
        elif args.tool == 'communication':
            defaults = {k: defaults[k] for k in ('run_id',) if k in defaults} if action == 'status' else {}
        elif args.tool == 'control_run':
            if action == 'read_request':
                defaults = {}
            elif action in ('submit_request', 'resolve_continuation'):
                defaults = {k: defaults[k] for k in ('run_id',) if k in defaults}
            elif action == 'register_session':
                defaults = {k: defaults[k] for k in ('run_id', 'token', 'execution_id') if k in defaults}
            else:
                defaults = {k: defaults[k] for k in ('run_id', 'token') if k in defaults}
        elif args.tool == 'read_run':
            view = values.get('view', 'snapshot')
            if view == 'facts':
                defaults = {} if 'run_ids' in values else {k: defaults[k] for k in ('run_id',) if k in defaults}
            elif view == 'attempt':
                defaults = {k: defaults[k] for k in ('run_id',) if k in defaults}
            else:
                defaults = {k: defaults[k] for k in ('run_id', 'token') if k in defaults}
        elif args.tool == 'read_timeline':
            defaults = {} if 'timeline_id' in values else {k: defaults[k] for k in ('run_id', 'token') if k in defaults}
        elif args.tool == 'read_timeline_data':
            defaults = {} if ('run_id' in values or 'timeline_id' in values) else defaults
        elif args.tool == 'observations':
            if action == 'read':
                defaults = {k: defaults[k] for k in ('timeline_id',) if k in defaults}
            elif action == 'refresh':
                defaults = {k: defaults[k] for k in ('run_id', 'token') if k in defaults}
            else:
                defaults = {}
        if values.get('run_id', defaults.get('run_id')) == defaults.get('run_id'):
            values = {**defaults, **values}
    if args.if_changed and (args.tool!='list_runs' or 'known_revisions' not in values):
        parser.error('--if-changed needs list_runs with known_revisions')
    if args.created_by is not None:values['created_by']=args.created_by
    if creates_attributed and 'created_by' not in values:
        author=args.created_by if args.created_by is not None else os.environ.get('LOOP_ANYTHING_USER_NAME',profile.get('user_name',''))
        if author:values['created_by']=author
    if args.notification_command is not None:
        target = values if args.tool == 'start_run' else values.setdefault('change', {})
        if 'notification_command' in target:
            parser.error('Supply notification_command once, in arguments or --notification-command')
        target['notification_command'] = load_json(args.notification_command)
    carries_chat_context = creates_attributed
    if carries_chat_context and not any(k in values for k in ('notification_route','notification_command')) and not values.get('source',{}).get('run_id') and os.environ.get('CC_PROJECT') and os.environ.get('CC_SESSION_KEY','').split(':')[0] in ('feishu','lark'):
        # Carry bridge provenance only; platform adapters resolve and deliver later.
        if 'chat_context' not in values:
            values['chat_context']={'platform':os.environ['CC_SESSION_KEY'].split(':')[0],
                                    'entry_project':os.environ['CC_PROJECT'],
                                    'session_key':os.environ['CC_SESSION_KEY']}
    routing = space_config_module('routing')
    ledger = routing.Ledger()
    explicit_request = args.request_id is not None
    request_id = args.request_id or ('api-' + uuid.uuid4().hex)
    saved_tool, saved_args = args.tool, json.dumps(values)
    try:
        if args.tool == 'retry':
            prior = ledger.db.execute('SELECT tool, args FROM requests WHERE id=?', (args.request_id,)).fetchone()
            if not prior:
                raise ValueError('Unknown retry reference; no default platform was contacted.')
            if values:
                raise ValueError('retry uses the saved arguments; do not supply new arguments')
            args.tool, encoded = prior
            values = json.loads(encoded)
            saved_tool, saved_args = args.tool, encoded
        work = ledger.choose(args.tool, values, args.url, args.space, args.work, request_id, save_request=explicit_request)
        url = work['url']
        if args.tool == 'result':
            row = ledger.db.execute('SELECT tool, args FROM requests WHERE id=?', (request_id,)).fetchone()
            saved_tool, saved_args = row[0], row[1]
            if not url.startswith('nas:'):
                raise ValueError('result is only for pending NAS requests')
            transport = space_config_module('platform_transport')
            result = transport.result(url, request_id)
            ledger.finish(work['id'], saved_tool, json.loads(saved_args), result)
        elif args.tool == 'check':
            result = check_connection(url)
            ledger.finish(work['id'], args.tool, values, result)
        else:
            payload = {'tool': args.tool, 'arguments': values}
            if work['workspace']:
                payload['expected_workspace'] = work['workspace']
            data = None if args.tool == 'list' else json.dumps(payload, ensure_ascii=False).encode('utf-8')
            effective_wait = args.wait
            if effective_wait is None:
                if args.tool == 'check_loop' and values.get('mode') in ('replay', 'smoke'):
                    per_case = values.get('timeout', 180)
                    effective_wait = max(240.0, float(per_case) + 60.0) if isinstance(per_case, (int, float)) else 240.0
                else:
                    effective_wait = 30.0
            result = fetch(url + '/api/tools', data=data, request_id=request_id, wait=effective_wait)
            ledger.finish(work['id'], args.tool, values, result)
        result.update(platform_url=url, work_id=work['id'])
        if explicit_request or url.startswith('nas:'):
            result['routing_request_id'] = request_id
        if saved_tool == 'start_run' and result.get('ok') and url.startswith('nas:') and not result.get('web_url') and result.get('timeline_id'):
            team_web = (space_config().read().get('team_web_url') or '').strip().rstrip('/')
            if team_web.startswith(('http://', 'https://')) and not any(ord(c) <= 32 for c in team_web):
                from urllib.parse import quote
                result['web_url'] = f"{team_web}/#work/timelines/{quote(result['timeline_id'], safe='')}"
                if result.get('run_id'):
                    result['run_url'] = f"{team_web}/#run/{quote(result['run_id'], safe='')}"
                start_tags = json.loads(saved_args).get('tags') or []
                if isinstance(start_tags, list) and start_tags and isinstance(start_tags[0], str) and start_tags[0].strip():
                    result['compare_url'] = f"{team_web}/#work/compare?tag={quote(start_tags[0].strip(), safe='')}"
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))
    finally:
        ledger.close()
    name = json.loads(saved_args).get('name') if saved_tool == 'list' else None
    if name is not None and 'tools' in result:
        tool = next((t for t in result['tools'] if t['name'] == name), None)
        if tool is None:
            parser.error(f'Tool is not listed by this endpoint: {name}')
        bound = list(bindings.get(name, {}))
        result = {'ok': True, **tool, 'bound': bound,
                  'required': [k for k in tool['inputSchema'].get('required', []) if k not in bound]}
    if args.output and result.get('ok') and 'base64' in result:
        with Path(args.output).open('xb') as output:
            output.write(base64.b64decode(result.pop('base64')))
        result['file'] = str(Path(args.output).resolve())
    if args.output and result.get('ok') and not result.get('pending') and saved_tool=='manage_timeline' and json.loads(saved_args).get('action')=='export':
        with Path(args.output).open('x',encoding='utf-8') as output:
            json.dump(result.pop('document'),output,ensure_ascii=False,separators=(',',':'))
        result['file']=str(Path(args.output).resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.if_changed:
        if not result.get('ok') or 'removed_run_ids' not in result:raise SystemExit(2)
        raise SystemExit(0 if result['total'] or result['removed_run_ids'] else 1)
    raise SystemExit(0 if result.get('ok', args.tool == 'list') and result.get('accepted', True) else 2)


if __name__ == '__main__':
    main()
