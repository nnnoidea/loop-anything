"""Portable client included in exported Skills; calls the platform's real tools."""
import argparse
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def fetch(url, data=None, request_id=None, wait=30):
    if url.startswith('nas:'):
        try:
            nas_fetch = space_config_module('platform_transport').fetch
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


def _extract_remote_build(result):
    if not isinstance(result, dict):
        return None
    if isinstance(result.get('service_build'), str) and result['service_build']:
        return result['service_build']
    service = result.get('service')
    if isinstance(service, dict) and isinstance(service.get('build'), str) and service['build']:
        return service['build']
    platform_doc = result.get('platform')
    if isinstance(platform_doc, dict) and isinstance(platform_doc.get('service'), dict):
        build = platform_doc['service'].get('build')
        if isinstance(build, str) and build:
            return build
    return None


def _maybe_notify_build_update(result):
    remote_build = _extract_remote_build(result)
    if not remote_build:
        return
    script_path = Path(__file__).resolve()
    stamp_path = script_path.parents[1] / '.platform-build.json'
    if not stamp_path.is_file():
        return
    try:
        stamp = json.loads(stamp_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    local_build = stamp.get('build') if isinstance(stamp, dict) else None
    if isinstance(local_build, str) and local_build and local_build != remote_build:
        print(f'Notice: platform updated on server (build {remote_build}); run "python3 {script_path} sync" to update local Skill.',
              file=sys.stderr)


def _fetch_skills_archive(url, wait=30):
    clean = url.rstrip('/')
    if clean.startswith('nas:'):
        reply = fetch(clean + '/api/skills', wait=wait)
        if not isinstance(reply, dict) or not reply.get('ok') or not isinstance(reply.get('base64'), str):
            detail = reply.get('error') if isinstance(reply, dict) else reply
            raise ValueError(f'Failed to fetch platform Skill archive from {clean}: {detail}')
        return base64.b64decode(reply['base64'])
    http_timeout = max(30.0, float(wait)) if wait is not None else 30.0
    try:
        with urlopen(Request(clean + '/api/skills'), timeout=http_timeout) as response:
            return response.read()
    except (HTTPError, URLError, OSError) as exc:
        raise ValueError(f'Failed to fetch platform Skill archive from {clean}: {exc}') from exc


def sync_main(argv):
    parser = argparse.ArgumentParser(prog='call.py sync', description='Synchronize this local platform Skill directory with the target server.')
    parser.add_argument('--url', help='Explicit platform URL (defaults to configured team or active space)')
    parser.add_argument('--space', choices=['local', 'team'], help='Configured space to synchronize from')
    parser.add_argument('--wait', type=float, default=30.0, help='Seconds to wait for server response')
    args = parser.parse_args(argv)
    spaces = space_config()
    routing = space_config_module('routing')
    ledger = routing.Ledger()
    try:
        if args.url is not None or args.space is not None:
            target_url = spaces.resolve(args.url, args.space)
        else:
            cfg = spaces.read()
            target_url = cfg.get('team_url') or spaces.resolve()
        target_url = target_url.rstrip('/')
        recorded = [
            row[0] for row in ledger.db.execute(
                "SELECT DISTINCT workspace FROM works WHERE url=? AND workspace IS NOT NULL AND workspace != ''",
                (target_url,),
            ).fetchall()
        ]
        info = fetch(target_url + '/api/platform', wait=args.wait)
        if not isinstance(info, dict) or not isinstance(info.get('workspace_id'), str) or not info['workspace_id']:
            detail = info.get('error') if isinstance(info, dict) else info
            raise ValueError(f'Cannot verify platform workspace at {target_url}: {detail}')
        remote_ws = info['workspace_id']
        if recorded and any(ws != remote_ws for ws in recorded):
            raise ValueError('The address now belongs to a different platform. Skill sync aborted.')
        raw_zip = _fetch_skills_archive(target_url, wait=args.wait)
    except (ValueError, OSError) as exc:
        ledger.close()
        parser.error(str(exc))
    finally:
        try:
            ledger.close()
        except Exception:
            pass

    skill_root = Path(__file__).resolve().parents[1]
    parent = skill_root.parent
    backup_dir = spaces.path().parent / 'skill-backup'
    staging_dir = Path(tempfile.mkdtemp(prefix='.loop-anything-platform.sync-', dir=parent))
    try:
        extracted_skill = staging_dir / 'loop-anything-platform'
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue
                parts = Path(member.filename).parts
                if not parts or any(p in ('', '.', '..') for p in parts) or Path(member.filename).is_absolute():
                    continue
                if len(parts) >= 3 and parts[0] == 'platform' and parts[1] == 'loop-anything-platform':
                    rel = Path(*parts[2:])
                elif len(parts) >= 2 and parts[0] == 'loop-anything-platform':
                    rel = Path(*parts[1:])
                else:
                    continue
                dest = (extracted_skill / rel).resolve()
                if not dest.is_relative_to(extracted_skill.resolve()):
                    raise ValueError('Invalid archive member path: ' + member.filename)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read(member.filename))
        if not (extracted_skill / 'SKILL.md').is_file() or not (extracted_skill / '.platform-build.json').is_file():
            raise ValueError('Downloaded Skill archive is missing loop-anything-platform/SKILL.md or .platform-build.json')
        stamp = json.loads((extracted_skill / '.platform-build.json').read_text(encoding='utf-8'))
        synced_build = stamp.get('build') if isinstance(stamp, dict) else None
        if not isinstance(synced_build, str) or not synced_build:
            raise ValueError('Downloaded Skill archive contains an invalid .platform-build.json')

        staged_previous = staging_dir / 'previous-skill'
        skill_root.rename(staged_previous)
        try:
            extracted_skill.rename(skill_root)
        except BaseException:
            if not skill_root.exists() and staged_previous.exists():
                staged_previous.rename(skill_root)
            raise
        backup_dir.parent.mkdir(parents=True, exist_ok=True)
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.move(str(staged_previous), str(backup_dir))
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    print(json.dumps({'ok': True, 'synced_build': synced_build, 'version': stamp.get('version'),
                      'path': str(skill_root), 'backup_path': str(backup_dir)}, ensure_ascii=False, indent=2))


def main():
    if len(sys.argv)>1 and sys.argv[1]=='spaces':
        return space_config().main(sys.argv[2:])
    if len(sys.argv)>1 and sys.argv[1]=='sync':
        return sync_main(sys.argv[2:])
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
    if args.tool in ('profile','start_run','collaborate','manage_monitor','manage_timeline'):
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
    carries_owner_and_chat = (
        (args.tool == 'manage_monitor' and values.get('action') in ('watch_dir', 'subscribe_dir'))
        or (args.tool == 'manage_timeline' and values.get('action') in ('subscribe', 'bind_chat'))
    )
    if args.created_by is not None and not (creates_attributed or carries_owner_and_chat):
        parser.error('--created-by is only for start_run, collaborate(action=start|request), manage_monitor(action=watch_dir|subscribe_dir) or manage_timeline(action=subscribe|bind_chat)')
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
    if args.created_by is not None and creates_attributed:
        values['created_by']=args.created_by
    if creates_attributed and 'created_by' not in values:
        author=args.created_by if args.created_by is not None else os.environ.get('LOOP_ANYTHING_USER_NAME',profile.get('user_name',''))
        if author:values['created_by']=author
    if carries_owner_and_chat:
        if args.created_by is not None:
            values['owner'] = args.created_by
        elif not values.get('owner'):
            author = os.environ.get('LOOP_ANYTHING_USER_NAME', profile.get('user_name', '')).strip()
            if author:
                values['owner'] = author
    if args.notification_command is not None:
        target = values if args.tool == 'start_run' else values.setdefault('change', {})
        if 'notification_command' in target:
            parser.error('Supply notification_command once, in arguments or --notification-command')
        target['notification_command'] = load_json(args.notification_command)
    has_feishu_env = bool(os.environ.get('CC_PROJECT') and os.environ.get('CC_SESSION_KEY','').split(':')[0] in ('feishu','lark'))
    if has_feishu_env and 'chat_context' not in values:
        inject_chat = (
            carries_owner_and_chat
            or (creates_attributed and not any(k in values for k in ('notification_route','notification_command')) and not values.get('source',{}).get('run_id'))
        )
        if inject_chat:
            # Carry bridge provenance only; platform adapters resolve and deliver later.
            values['chat_context']={'platform':os.environ['CC_SESSION_KEY'].split(':')[0],
                                    'entry_project':os.environ['CC_PROJECT'],
                                    'session_key':os.environ['CC_SESSION_KEY']}
    routing = space_config_module('routing')
    ledger = routing.Ledger()
    explicit_request = args.request_id is not None
    request_id = args.request_id or ('api-' + uuid.uuid4().hex)
    saved_tool, saved_args = args.tool, json.dumps(values)
    try:
        is_retry = args.tool == 'retry'
        if is_retry:
            prior = ledger.db.execute('SELECT tool, args FROM requests WHERE id=?', (args.request_id,)).fetchone()
            if not prior:
                raise ValueError('Unknown retry reference; no default platform was contacted.')
            if values:
                raise ValueError('retry uses the saved arguments; do not supply new arguments')
            args.tool, encoded = prior
            values = json.loads(encoded)
            saved_tool, saved_args = args.tool, encoded
        if not is_retry and explicit_request and args.tool == 'start_run' and 'agent_executor' not in values:
            prior_req = ledger.db.execute('SELECT tool, args FROM requests WHERE id=?', (request_id,)).fetchone()
            if prior_req and prior_req[0] == 'start_run':
                prior_values = json.loads(prior_req[1])
                if (isinstance(prior_values, dict) and 'agent_executor' in prior_values
                        and {k: v for k, v in prior_values.items() if k != 'agent_executor'} == values):
                    values = prior_values
                    saved_args = json.dumps(values)
        work = ledger.choose(args.tool, values, args.url, args.space, args.work, request_id, save_request=explicit_request)
        url = work['url']
        if args.tool == 'start_run' and not is_retry and 'agent_executor' not in values:
            try:
                cfg = space_config().read()
                team_cfg_url = (cfg.get('team_url') or '').strip().rstrip('/')
                saved_executor = (cfg.get('agent_executor') or '').strip()
            except (OSError, ValueError):
                team_cfg_url, saved_executor = '', ''
            if saved_executor and team_cfg_url and url.rstrip('/') == team_cfg_url:
                values = dict(values, agent_executor=saved_executor)
                saved_args = json.dumps(values)
                if explicit_request or url.startswith('nas:'):
                    with ledger.db:
                        ledger.db.execute('UPDATE requests SET args=? WHERE id=?', (routing.encode(values), request_id))
        if args.tool == 'result':
            row = ledger.db.execute('SELECT tool, args FROM requests WHERE id=?', (request_id,)).fetchone()
            saved_tool, saved_args = row[0], row[1]
            if not url.startswith('nas:'):
                raise ValueError('result is only for pending NAS requests')
            transport = space_config_module('platform_transport')
            result = transport.result(url, request_id)
            ledger.finish(work['id'], saved_tool, json.loads(saved_args), result, url=url)
        elif args.tool == 'check':
            result = check_connection(url)
            ledger.finish(work['id'], args.tool, values, result, url=url)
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
            ledger.finish(work['id'], args.tool, values, result, url=url)
        _maybe_notify_build_update(result)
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
