import argparse
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = 'loop_anything'
from loop_anything.runtime.model import Invalid, validate
from loop_anything.runtime.host_runtime import lock_database, KeepAwake
from loop_anything.paths import default_database, DEFAULT_PORT, DEFAULT_URL, platform_skill_directory


def read(filename):
    return json.loads(Path(filename).read_text(encoding='utf-8'))


def _pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _detect_running_platform_service():
    candidates = [Path(default_database()).expanduser().resolve()]
    launchd_loaded = False
    if sys.platform == 'darwin':
        try:
            from loop_anything.runtime.service import configuration, launchctl, option, target
            svc_cfg = configuration()
            if svc_cfg:
                svc_db = option(svc_cfg, '--db', None)
                if svc_db:
                    candidates.append(Path(svc_db).expanduser().resolve())
                launchd_loaded = launchctl('print', target(), check=False).returncode == 0
        except (OSError, ValueError, RuntimeError):
            pass
    if launchd_loaded:
        return True
    for db_path in dict.fromkeys(candidates):
        lock_file = Path(str(db_path) + '.engine.lock')
        if not lock_file.is_file():
            continue
        try:
            handle = lock_database(db_path)
            handle.close()
        except Invalid:
            return True
        except OSError:
            pass
    return False


def upgrade_main(args):
    import base64
    import io
    import re
    import subprocess
    import tempfile
    import zipfile
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen
    from loop_anything.runtime.local_tasks import TaskRegistry, registry_directory
    from loop_anything.runtime.tool_client import module

    reg_dir = Path(args.root).expanduser().resolve() if args.root else Path(registry_directory(default_database(), local=True))
    if reg_dir.is_dir():
        active_ids = []
        for item in TaskRegistry(reg_dir).list():
            status = item['runtime'].get('status')
            exec_doc = item.get('execution') or {}
            exec_active = exec_doc.get('state') in ('starting', 'running')
            if status in ('waiting', 'checking', 'running') or (exec_active and (type(exec_doc.get('pid')) is not int or _pid_alive(exec_doc['pid']))):
                active_ids.append(item['id'])
        if active_ids:
            raise Invalid('Active local receiver/job running (' + ', '.join(active_ids) + '); stop first with: loop-anything client local stop ' + ' '.join(active_ids))

    spaces_mod = module('spaces')
    call_mod = module('call')
    routing_mod = module('routing')
    if args.url is not None or args.space is not None:
        target_url = spaces_mod.resolve(args.url, args.space)
    else:
        cfg = spaces_mod.read()
        target_url = cfg.get('team_url') or spaces_mod.resolve()
    target_url = target_url.rstrip('/')

    ledger = routing_mod.Ledger()
    try:
        recorded = [
            row[0] for row in ledger.db.execute(
                "SELECT DISTINCT workspace FROM works WHERE url=? AND workspace IS NOT NULL AND workspace != ''",
                (target_url,),
            ).fetchall()
        ]
    finally:
        ledger.close()

    info = call_mod.fetch(target_url + '/api/platform', wait=args.wait)
    if not isinstance(info, dict) or not isinstance(info.get('workspace_id'), str) or not info['workspace_id']:
        detail = info.get('error') if isinstance(info, dict) else info
        raise Invalid(f'Cannot verify target platform at {target_url}: {detail}')
    if recorded and any(ws != info['workspace_id'] for ws in recorded):
        raise Invalid('The address now belongs to a different platform workspace; upgrade aborted.')

    if target_url.startswith('nas:'):
        reply = call_mod.fetch(target_url + '/api/package', wait=args.wait)
        if not isinstance(reply, dict) or not reply.get('ok') or not isinstance(reply.get('base64'), str):
            detail = reply.get('error') if isinstance(reply, dict) else reply
            raise Invalid(f'Failed to download package from {target_url}: {detail}')
        wheel_bytes = base64.b64decode(reply['base64'])
    else:
        http_timeout = max(30.0, float(args.wait)) if args.wait is not None else 30.0
        try:
            with urlopen(Request(target_url + '/api/package'), timeout=http_timeout) as response:
                wheel_bytes = response.read()
        except (HTTPError, URLError, OSError) as exc:
            raise Invalid(f'Failed to download package from {target_url}: {exc}') from exc

    if not wheel_bytes:
        raise Invalid('Downloaded wheel package is empty')
    wheel_version = '0.0.0'
    try:
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as zf:
            if zf.testzip() is not None:
                raise Invalid('Downloaded wheel package failed ZIP integrity check')
            names = zf.namelist()
            metadata_name = next((n for n in names if n.endswith('.dist-info/METADATA')), None)
            wheel_meta_name = next((n for n in names if n.endswith('.dist-info/WHEEL')), None)
            if not metadata_name or not wheel_meta_name or 'loop_anything/__main__.py' not in names:
                raise Invalid('Downloaded archive is not a valid loop-anything wheel')
            meta_text = zf.read(metadata_name).decode('utf-8', errors='replace')
            match = re.search(r'^Version:\s*([A-Za-z0-9_.+-]+)\s*$', meta_text, flags=re.MULTILINE)
            if match:
                wheel_version = match.group(1)
    except zipfile.BadZipFile as exc:
        raise Invalid('Downloaded package is not a valid ZIP wheel: ' + str(exc)) from exc

    wheel_filename = f'loop_anything-{wheel_version}-py3-none-any.whl'
    with tempfile.TemporaryDirectory() as tmpdir:
        wheel_path = Path(tmpdir) / wheel_filename
        wheel_path.write_bytes(wheel_bytes)
        cmd = [sys.executable, '-m', 'pip', '--disable-pip-version-check', 'install',
               '--upgrade', '--force-reinstall', '--no-deps', str(wheel_path)]
        completed = subprocess.run(cmd, capture_output=True, text=True)
        if completed.returncode != 0:
            raise Invalid('pip upgrade failed: ' + (completed.stderr or completed.stdout).strip())

    result = {'ok': True, 'upgraded': True, 'url': target_url, 'version': wheel_version, 'wheel': wheel_filename}
    if _detect_running_platform_service():
        notice = ('Notice: a local Loop Anything platform service is currently running; '
                  'restart it (e.g. "loop-anything service start" or restart your running "serve" process) '
                  'so the upgraded backend matches the new package.')
        result['restart_required'] = True
        result['notice'] = notice
        print(notice, file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def client_main(argv):
    parser = argparse.ArgumentParser(prog='loop-anything client', description='Operate a team service and optionally execute work on this machine. No server or receiver starts automatically.')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('tool', add_help=False, help='Call service tools over NAS/HTTP; tool --help lists connection options')
    commands.add_parser('spaces', add_help=False, help='View/configure personal local and team spaces')
    commands.add_parser('dispatch', add_help=False, help='Dispatch to named agents and read results; dispatch --help lists operations')
    commands.add_parser('local', add_help=False, help='Register, inspect, start or stop local jobs and receivers; local --help lists options')
    if not argv or argv[0] in ('-h', '--help'):
        parser.print_help()
        return
    # Keep one implementation of each capability, including its argument parser.
    if argv[0] == 'spaces':
        from loop_anything.runtime.tool_client import module
        return module('spaces').main(argv[1:])
    if argv[0] == 'local':
        from loop_anything.runtime.local_tasks import main as local_main
        return local_main(argv[1:])
    if argv[0] in ('tool', 'dispatch'):
        import subprocess
        script = 'dispatch.py' if argv[0] == 'dispatch' else 'call.py'
        client = platform_skill_directory() / 'scripts' / script
        raise SystemExit(subprocess.call([sys.executable, str(client), *argv[1:]]))
    parser.parse_args(argv)


def main():
    if len(sys.argv)>1 and sys.argv[1]=='spaces':
        from loop_anything.runtime.tool_client import module
        return module('spaces').main(sys.argv[2:])
    if len(sys.argv)>1 and sys.argv[1]=='client':
        return client_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description='Loop Anything — local and team platforms, Loops, and task tools')
    parser.add_argument('--db', help='Platform database (defaults to the user data directory); use an absolute path for existing platform data')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('spaces',add_help=False,help='Configure personal local/team addresses and default space')
    commands.add_parser('client', help='NAS/HTTP calls and local scheduling/receiving tools')
    service = commands.add_parser('service', help='Manage the macOS background platform')
    service.add_argument('action', choices=['install', 'start', 'stop', 'status', 'remove'])
    service.add_argument('--port', type=int)
    service.add_argument('--host')
    service.add_argument('--open', action='store_true')
    service.add_argument('--space',choices=['local','team'])
    start = commands.add_parser('serve')
    start.add_argument('--port', type=int, default=DEFAULT_PORT)
    start.add_argument('--demo', action='store_true', help='Register simulated example implementations')
    start.add_argument('--team-dir',help='NAS request/receipt mailbox; --db independently selects server storage')
    start.add_argument('--no-web',action='store_true',help='Run the NAS service without an HTTP listener or webpage')
    start.add_argument('--public-url',help='Reachable HTTP URL for callbacks; NAS is used by default with --team-dir')
    start.add_argument('--observed-schedules',help='Existing host schedule directory to display read-only in the workspace')
    for name in ('validate', 'publish'):
        cmd = commands.add_parser(name)
        cmd.add_argument('loop_definition')
        cmd.add_argument('implementations')
    pack = commands.add_parser('pack', help='Package a v2 definition with zero, partial or complete implementations')
    pack.add_argument('definition', help='JSON containing loop_definition and optional implementations/checks')
    pack.add_argument('--include', action='append', default=[], help='Explicit file/directory relative to definition file')
    pack.add_argument('--output', required=True)
    install = commands.add_parser('install', help='Install a Loop ZIP without executing it')
    install.add_argument('package')
    smoke = commands.add_parser('smoke', help='Read-only checks of an installed package; never repairs or executes')
    smoke.add_argument('key')
    runtime_smoke = commands.add_parser('smoke-runtime', help='Opt-in Agent startup and isolated lifecycle probes; may call configured models')
    runtime_smoke.add_argument('key')
    runtime_smoke.add_argument('--node', dest='node_id')
    runtime_smoke.add_argument('--implementation', dest='implementation_id')
    runtime_smoke.add_argument('--timeout', type=float, default=30, help='Maximum seconds per Agent probe')
    runtime_smoke.add_argument('--cases', help='JSON array of conditional lifecycle examples')
    tool = commands.add_parser('tool', help='Use the same structured tools as the UI and Agent')
    tool.add_argument('name', nargs='?', default='list')
    tool.add_argument('--url',help='Explicit platform for service tool calls; cannot combine with --db')
    tool.add_argument('--space',choices=['local','team'],help='Configured platform for service tool calls; cannot combine with --db')
    tool.add_argument('--arguments', default='{}', help='JSON arguments or @JSON_FILE')
    tool.add_argument('--work', help='Returned work_id; resolves the original platform automatically')
    tool.add_argument('--request-id', help='Stable invocation/receipt ID for safe retries')
    tool.add_argument('--wait', type=float, default=30)
    tool.add_argument('--output', help='Save an export result instead of printing base64')
    resource = commands.add_parser('set-resource', help='Register or update a shared resource on the database host')
    resource.add_argument('registration', help='JSON resource registration with its expected revision')
    skills = commands.add_parser('skills', help='Export the platform Skill or thin business Loop launcher Skills')
    skills.add_argument('--url', help='Explicit platform URL (defaults to configured space for Loop launchers, or local default URL for offline platform export)')
    skills.add_argument('--space', choices=['local', 'team'], help='Configured local or team platform when exporting Loop launchers')
    skills.add_argument('--loop', action='append', default=[], help='Export a thin launcher Skill for an installed Loop ID or key (repeatable)')
    skills.add_argument('--sync-loops', action='store_true', help='Export thin launcher Skills for all active installed Loops on the target platform')
    destination = skills.add_mutually_exclusive_group(required=True)
    destination.add_argument('--output', help='Export a ZIP')
    destination.add_argument('--install-dir', help='Install generated Skill(s) into your Agent skill directory')
    skills.add_argument('--replace', action='store_true', help='Update generated Skill files at --install-dir, preserving other files')
    check = commands.add_parser('check', help='Read-only connection check; never calls a model or starts a Run')
    check.add_argument('--url')
    check.add_argument('--space',choices=['local','team'])
    create = commands.add_parser('create', help='Start in the current registered server Agent session')
    create.add_argument('key')
    create.add_argument('--title', default='New Loop')
    create.add_argument('--inputs', help='JSON file with agreed Run inputs')
    create.add_argument('--authorization', default='', help='User authorization in natural language')
    run = commands.add_parser('run', help='Start an installed package and the local foreground platform service')
    run.add_argument('key')
    run.add_argument('--title', default='Installed Loop')
    run.add_argument('--inputs', help='Optional JSON file with Run inputs')
    run.add_argument('--authorization', default='', help='User authorization in natural language')
    for cmd in (create, run):
        cmd.add_argument('--created-by', default='', help='Human display name for Run grouping')
        cmd.add_argument('--session-id', help='Current registered server Agent session')
        cmd.add_argument('--session-token', help='Token returned by work_session(action=register)')
        cmd.add_argument('--timeline-id', help='Independent Timeline to continue')
        cmd.add_argument('--continue-run-id', help='Interrupted Run whose progress should be resumed')
        cmd.add_argument('--request-id', required=True, help='Stable startup request ID; reuse on retry')
        cmd.add_argument('--bindings', help='Optional JSON file mapping node IDs to candidate implementation IDs')
    run.add_argument('--port', type=int, default=DEFAULT_PORT)
    for cmd in (start, run):
        cmd.add_argument('--host', default='127.0.0.1', help='Bind address; use 0.0.0.0 in the trusted internal network')
        cmd.add_argument('--space',choices=['local','team'],default='local',help='Local private platform or shared team platform')
        cmd.add_argument('--allow-sleep', action='store_true', help='Initial sleep preference; a saved webpage choice takes precedence')
        cmd.add_argument('--open', action='store_true', help='Open the platform page in the default browser')
    register = commands.add_parser('register', help='Register this installation in your user PATH; safe to repeat after moving/upgrading it')
    register.add_argument('--launcher', type=Path, help='Optional installed launcher path')
    upgrade = commands.add_parser('upgrade', help='Download the matching package wheel from the target platform and upgrade this installation')
    upgrade.add_argument('--url', help='Explicit platform URL (defaults to configured team or active space)')
    upgrade.add_argument('--space', choices=['local', 'team'], help='Configured space to upgrade from')
    upgrade.add_argument('--root', help='Optional local schedule registry directory to inspect for active tasks')
    upgrade.add_argument('--wait', type=float, default=30)
    args = parser.parse_args(sys.argv[1:] or ['serve', '--open'])
    if args.command == 'register':
        from loop_anything.packaging.launcher import register as register_launcher
        print(json.dumps(register_launcher(args.launcher), ensure_ascii=False, indent=2))
        return
    if args.command == 'upgrade':
        if args.db is not None:
            parser.error('upgrade downloads from a remote or configured platform URL/space, not --db')
        return upgrade_main(args)
    if args.command in ('client', 'local'):
        parser.error('Client commands use NAS/HTTP or a local registration directory, not --db. Put client/local directly after loop_anything.')
    if args.command == 'service':
        from loop_anything.runtime.service import manage
        print(json.dumps(manage(args.action, args.db, args.port, args.host, args.open,space=args.space), ensure_ascii=False, indent=2))
        return
    if args.command in ('serve','run') and args.space=='local' and args.host not in ('127.0.0.1','localhost','::1'):
        raise Invalid('Local space only listens on loopback. Use --space team for a shared service.')
    explicit_db = args.db is not None
    if args.command=='tool':
        if explicit_db and (args.url or args.space or args.work or args.request_id):parser.error('--db explicitly selects a local platform; do not combine it with --url or --space')
        if not explicit_db:
            return client_main(['tool',args.name,'--arguments',args.arguments,*(['--url',args.url] if args.url is not None else []),*(['--space',args.space] if args.space else []),*(['--output',args.output] if args.output else []),*(['--work',args.work] if args.work else []),*(['--request-id',args.request_id] if args.request_id else []),'--wait',str(args.wait)])
    args.db = args.db or str(default_database())
    if args.command == 'check':
        import subprocess
        client = platform_skill_directory() / 'scripts/call.py'
        raise SystemExit(subprocess.call([sys.executable, str(client), 'check',
            *(['--url',args.url] if args.url is not None else []),
            *(['--space',args.space] if args.space else [])]))
    if args.command == 'pack':
        from loop_anything.packaging.packages import make_archive, collect_assets
        source = Path(args.definition).resolve()
        data = make_archive(read(source), collect_assets(source.parent, args.include))
        # Never overwrite an author's existing package accidentally.
        with Path(args.output).open('xb') as output:
            output.write(data)
        print(json.dumps({'package': str(Path(args.output).resolve()), 'bytes': len(data)}))
        return
    if args.command in ('smoke', 'smoke-runtime'):
        from loop_anything.packaging.packages import load_installed, smoke
        from loop_anything.packaging.configuration import installed
        document, root, configuration = installed(args.db, args.key)
        if args.command == 'smoke-runtime':
            from loop_anything.packaging.runtime_smoke import runtime_smoke
            result = runtime_smoke(document, root, configuration=configuration['config'], timeout=args.timeout, node_id=args.node_id,
                                   implementation_id=args.implementation_id, cases=read(args.cases) if args.cases else None)
        else:
            result = smoke(document, root, configuration=configuration['config'], database=args.db)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        raise SystemExit(0 if result['ready'] else 2)
    if args.command == 'validate':
        result = validate(read(args.loop_definition), read(args.implementations))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        raise SystemExit(0 if result['valid'] else 1)
    if args.command == 'skills':
        from loop_anything.packaging.skill_bundle import bundle, bundle_loop_launchers, fetch_loops_for_launchers, install_skills
        if args.replace and not args.install_dir:
            parser.error('--replace requires --install-dir')
        if args.loop or args.sync_loops:
            if explicit_db and (args.url or args.space):
                parser.error('--db explicitly selects a local platform; do not combine it with --url or --space')
            from loop_anything.runtime.store import Store
            store = Store(args.db) if explicit_db else None
            loops, resolved_url = fetch_loops_for_launchers(
                selectors=args.loop, sync_all=args.sync_loops, store=store, url=args.url, space=args.space)
            data = bundle_loop_launchers(loops, platform_url=resolved_url)
        else:
            if args.space:
                parser.error('--space is only used with --loop or --sync-loops')
            data = bundle(args.url or DEFAULT_URL)
        if args.install_dir:
            print(json.dumps(install_skills(data, args.install_dir, replace=args.replace), ensure_ascii=False, indent=2))
            return
        with Path(args.output).open('xb') as target:
            target.write(data)
        print(json.dumps({'file': str(Path(args.output).resolve())}))
        return
    from loop_anything.runtime.store import Store
    if args.command == 'set-resource':
        if not explicit_db or not Path(args.db).is_file():
            parser.error('set-resource requires --db pointing to an existing platform database')
        from loop_anything.runtime.shared_resources import set_resource
        result = set_resource(Store(args.db), read(args.registration))
        print(json.dumps({'resource': result}, ensure_ascii=False, indent=2))
        return
    team_dir=Path(args.team_dir).expanduser().resolve() if getattr(args,'team_dir',None) else None
    if getattr(args,'no_web',False) and not team_dir:parser.error('--no-web requires --team-dir')
    if team_dir:
        team_dir.mkdir(parents=True,exist_ok=True)
    elif (Path(args.db).resolve().parent/'team.json').exists():
        parser.error('This is a shared team platform. Start its service with --team-dir; use the NAS/HTTP Skill client for operations instead of --db.')
    with ExitStack() as locks:
        # Claim the service before opening its database, including on NAS.
        if args.command in ('serve','run'):Path(args.db).expanduser().resolve().parent.mkdir(parents=True,exist_ok=True)
        if args.command in ('serve','run'):
            # Different databases must not consume the same mailbox concurrently.
            if team_dir:
                locks.enter_context(lock_database(team_dir/'.mailbox',resource='NAS mailbox'))
            locks.enter_context(lock_database(args.db))
        # NAS is only the mailbox when --db points elsewhere; keep local SQLite WAL.
        database_on_nas = bool(team_dir and Path(args.db).expanduser().resolve().is_relative_to(team_dir))
        store = Store(args.db,journal_mode='DELETE' if database_on_nas else None)
        store.hosting_team=bool(team_dir)
        if args.command == 'tool':
            from loop_anything.interfaces.platform_tools import PlatformTools
            tools = PlatformTools(store)
            values = read(args.arguments[1:]) if args.arguments.startswith('@') else json.loads(args.arguments)
            from loop_anything.capabilities import service_info
            result = {'ok': True, 'service': service_info(), 'instructions': tools.instructions, 'tools': tools.definitions()} if args.name == 'list' else tools.respond(args.name, values)
            if args.output and result.get('ok') and 'base64' in result:
                import base64
                with Path(args.output).open('xb') as target:
                    target.write(base64.b64decode(result.pop('base64')))
                result['file'] = str(Path(args.output).resolve())
            print(json.dumps(result, ensure_ascii=False, indent=2))
            raise SystemExit(0 if result.get('ok') else 2)
        if args.command == 'install':
            from loop_anything.packaging.packages import install
            print(json.dumps(install(store, Path(args.package).read_bytes()), ensure_ascii=False, indent=2))
            return
        if args.command == 'publish':
            print(json.dumps(store.publish(read(args.loop_definition), read(args.implementations)), ensure_ascii=False, indent=2))
            return
        if args.command == 'create':
            from loop_anything.interfaces.platform_tools import PlatformTools
            result = PlatformTools(store).call('start_run', {
                'key': args.key, 'title': args.title, 'inputs': read(args.inputs) if args.inputs else {},
                'constraints': args.authorization, 'created_by': args.created_by,
                'request_id': args.request_id, **({'session_id':args.session_id,'session_token':args.session_token} if args.session_id or args.session_token else {}), **({'timeline_id':args.timeline_id} if args.timeline_id else {}), **({'continue_run_id':args.continue_run_id} if args.continue_run_id else {}),
                **({'bindings': read(args.bindings)} if args.bindings else {})})
            print(json.dumps(result, ensure_ascii=False))
            return
        # A second server must not recover an execution owned by the first.
        if getattr(args, 'demo', False):
            from loop_anything.examples.loops import research, trip
            for factory in (research, trip):
                loop_definition, implementations = factory()
                store.publish(loop_definition, implementations)
        initial_run = None
        if args.command == 'run':
            initial_run = {'key': args.key, 'title': args.title, 'created_by':args.created_by, 'inputs': read(args.inputs) if args.inputs else {}, 'constraints': args.authorization, 'request_id': args.request_id, **({'session_id':args.session_id,'session_token':args.session_token} if args.session_id or args.session_token else {}), **({'timeline_id':args.timeline_id} if args.timeline_id else {}), **({'continue_run_id':args.continue_run_id} if args.continue_run_id else {}), **({'bindings': read(args.bindings)} if args.bindings else {})}
        from loop_anything.runtime.engine import Engine
        engine = Engine(store)
        store.space=args.space
        store.observed_schedules=getattr(args,'observed_schedules',None)
        mailbox=None
        if getattr(args,'public_url',None):engine.platform_url=args.public_url
        if team_dir:
            from loop_anything.runtime.tool_mailbox import ToolMailbox
            mailbox=ToolMailbox(store,team_dir,engine)
            engine.platform_url=getattr(args,'public_url',None) or 'nas://'+str(team_dir)
        engine.recover()
        import signal
        def stop_service(signum, frame):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise KeyboardInterrupt
        previous_term = signal.signal(signal.SIGTERM, stop_service)
        try:
            with KeepAwake(store.keep_awake(default=args.space=='team' and not args.allow_sleep)) as protection:
                if mailbox:mailbox.protection=protection
                if getattr(args,'no_web',False):
                    from loop_anything.runtime.service_host import ServiceHost
                    host=ServiceHost(engine,mailbox).start()
                    print(json.dumps({'endpoint':engine.platform_url,'database':store.filename}),flush=True)
                    try:host.stop.wait()
                    finally:host.close()
                else:
                    from loop_anything.interfaces.server import serve
                    serve(store, engine, args.port, initial_run=initial_run, protection=protection, open_browser=args.open, host=args.host,mailbox=mailbox,public_url=getattr(engine,'platform_url',None))
        except KeyboardInterrupt:
            pass
        finally:
            signal.signal(signal.SIGTERM, previous_term)



if __name__ == '__main__':
    try:
        main()
    except (Invalid, OSError, ValueError) as exc:
        raise SystemExit(str(exc))
