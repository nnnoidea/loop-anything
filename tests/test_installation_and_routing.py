"""Consolidated installation, launcher, host/service runtime, web schedules, spaces, client/node routing, team priority, and machine identity tests."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import plistlib
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from loop_anything.capabilities import VERSION, _source_build
from loop_anything.interfaces import server as server_mod
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.interfaces.schedules import ScheduleControls
from loop_anything.packaging.launcher import BEGIN, _section, register as register_launcher
from loop_anything.packaging.packages import install as install_pkg, make_archive
from loop_anything.packaging.skill_bundle import bundle, bundle_loop_launchers, fetch_loops_for_launchers, install_skills
from loop_anything.paths import default_database
from loop_anything.runtime import service_host
from loop_anything.runtime.agent_prompt import author_context, tool_context
from loop_anything.runtime.collaboration import ensure_loop
from loop_anything.runtime.communication import Communication, service as comm_service
from loop_anything.runtime.communication_archive import enqueue as archive_enqueue
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.host_runtime import KeepAwake, lock_database, run_command, stop_command
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.local_tasks import LocalRuntime, TaskRegistry, main as local_main
from loop_anything.runtime.machine_identity import MachineIdentity
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.service import available as service_available, definition as service_definition, option as service_option
from loop_anything.runtime.service_host import ServiceHost
from loop_anything.runtime.store import Store
from loop_anything.runtime.team_transport import connect as team_connect, core
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import runtime_run, seeded_draft

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'skills/loop-anything-platform/scripts'
CLIENT = SCRIPTS / 'call.py'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from dispatch import Client as DispatchClient


def _memory_server_caller(store, engine, host='127.0.0.1', port=8767):
    captured = {}

    class _StopServe(Exception):
        pass

    def _fake_bind(srv_self):
        srv_self.server_name = host
        srv_self.server_port = port
        captured['server'] = srv_self
        captured['handler_cls'] = srv_self.RequestHandlerClass

    class _DummyHost:
        def __init__(self, *_a, **_kw):
            pass

        def start(self):
            return self

        def close(self):
            pass

    real_sched_close = ScheduleControls.close
    closed_scheds = []
    with (
        patch.object(server_mod.TCPServer, 'server_bind', _fake_bind),
        patch.object(server_mod.ThreadingHTTPServer, 'server_activate', lambda self: None),
        patch.object(server_mod.ThreadingHTTPServer, 'server_close', lambda self: None),
        patch.object(server_mod.ThreadingHTTPServer, 'serve_forever', side_effect=_StopServe),
        patch.object(service_host, 'ServiceHost', _DummyHost),
        patch.object(ScheduleControls, 'close', lambda self: closed_scheds.append(self)),
        patch('builtins.print'),
    ):
        try:
            server_mod.serve(store, engine, port, host=host)
        except _StopServe:
            pass

    handler_cls = captured['handler_cls']
    srv_obj = captured['server']

    def cleanup():
        for s in closed_scheds:
            real_sched_close(s)
        srv_obj.socket.close()

    class _MemSock:
        def __init__(self, raw):
            self._r = io.BytesIO(raw)
            self._w = io.BytesIO()

        def makefile(self, mode, *_a, **_kw):
            return self._r if 'r' in mode else self._w

        def sendall(self, data):
            self._w.write(data)

        def close(self):
            pass

    def request(method, path, body=None, headers=None):
        hdrs = {'Host': f'127.0.0.1:{port}', 'X-Loop-Anything': 'workspace', **(headers or {})}
        raw_body = b''
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
            hdrs['Content-Length'] = str(len(raw_body))
        raw_req = (f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in hdrs.items()) + '\r\n').encode('utf-8') + raw_body
        sock = _MemSock(raw_req)
        handler_cls(sock, ('127.0.0.1', 54321), srv_obj)
        head, _, payload = sock._w.getvalue().partition(b'\r\n\r\n')
        status_line, *header_lines = head.decode('utf-8').splitlines()
        resp_headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(':') for line in header_lines)}
        return int(status_line.split()[1]), resp_headers, json.loads(payload.decode('utf-8'))

    return request, cleanup


class _MiniBase(core.Base):
    def __init__(self):
        super().__init__({'app_token': 'base-priority', 'transport': 'feishu_base'})
        self.table_rows = []
        self.records = {}
        self.counter = 0
        self.files = {}

    def setup_views(self):
        pass

    def call(self, operation, *, table=True, body=None, **options):
        if operation == '+table-list':
            return {'tables': self.table_rows, 'total': len(self.table_rows)}
        if operation == '+table-create':
            self.table_rows.append({'id': 'tbl-test', 'name': options['name']})
            return {'table': self.table_rows[-1]}
        if operation == '+field-list':
            return {'fields': [{'name': n, 'type': t} for n, t in self.fields.items()]}
        if operation == '+record-delete':
            self.records.pop(options['record_id'], None)
            return {}
        if operation == '+record-upsert':
            rid = options.get('record_id')
            if rid:
                self.records[rid]['fields'].update(body)
            else:
                self.counter += 1
                rid = f'rec{self.counter}'
                self.records[rid] = {'record_id': rid, 'fields': dict(body)}
            return {'record': {'update': body} if options.get('record_id') else {'record_id_list': [rid]}}
        if operation == '+record-get':
            rows = [self.records[options['record_id']]]
        else:
            rows = list(self.records.values())
            if options.get('filter_json'):
                field, _, value = json.loads(options['filter_json'])['conditions'][0]
                rows = [r for r in rows if r['fields'].get(field) == value]
        offset = int(options.get('offset', 0))
        selected = rows[offset:offset + 50]
        names = list(self.fields)
        return {
            'fields': names,
            'record_id_list': [r['record_id'] for r in selected],
            'data': [[r['fields'].get(n) for n in names] for r in selected],
            'has_more': offset + 50 < len(rows),
        }


class InstallationAndLauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.personal = self.root / 'spaces.json'
        env = patch.dict(os.environ, LOOP_ANYTHING_SPACES=str(self.personal), LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'identity'))
        env.start()
        self.addCleanup(env.stop)

    def test_cli_guards_build_identity_and_default_database_paths(self):
        from loop_anything.__main__ import main

        with patch('sys.argv', ['loop-anything', '--db', 'unused.sqlite3', 'client']), \
             patch('loop_anything.runtime.store.Store', side_effect=AssertionError('Client must not open Store')), \
             patch('sys.stderr'), self.assertRaises(SystemExit) as err:
            main()
        self.assertEqual(err.exception.code, 2)

        with patch('sys.argv', ['loop-anything', 'register']), \
             patch('loop_anything.packaging.launcher.register', return_value={'command': 'registered'}) as reg_call, \
             patch('loop_anything.runtime.store.Store', side_effect=AssertionError('No database for PATH registration')), \
             patch('builtins.print'):
            main()
        reg_call.assert_called_once_with(None)

        scripts = self.root / 'loop-anything-platform/scripts'
        scripts.mkdir(parents=True)
        src = scripts / 'team_transport.py'
        src.write_text('VERSION=1')
        with patch('loop_anything.paths.platform_skill_directory', return_value=self.root / 'loop-anything-platform'):
            before = _source_build()
            src.write_text('VERSION=2')
            self.assertNotEqual(before, _source_build())

        home = self.root / 'fake-home'
        home.mkdir()
        with patch('loop_anything.paths.Path.home', return_value=home):
            for system in ('darwin', 'win32', 'linux'):
                with patch('loop_anything.paths.sys.platform', system), \
                     patch.dict(os.environ, {'LOCALAPPDATA': str(home), 'XDG_DATA_HOME': 'relative-is-ignored'}):
                    first = default_database()
                    prev = Path.cwd()
                    try:
                        os.chdir(home)
                        self.assertEqual(first, default_database())
                        self.assertTrue(first.is_absolute())
                    finally:
                        os.chdir(prev)

    def test_foreground_and_macos_install_upgrade_and_service_port_guards(self):
        import install as installer

        spaces = module('spaces')
        # 1. Foreground linux/win32 install + existing venv preservation + personal task preservation + team flag updates
        for system in ('linux', 'win32'):
            prefix = self.root / f'fg-{system}'
            env_dir = prefix / 'venv'
            (env_dir / 'bin').mkdir(parents=True)
            (env_dir / 'pyvenv.cfg').write_text('home = /another/python\nversion = 3.10\n')
            exe = env_dir / ('Scripts/python.exe' if system == 'win32' else 'bin/python')
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_bytes(b'original-interpreter')
            wheel = prefix / 'local.whl'
            wheel.write_bytes(b'wheel')
            self.personal.unlink(missing_ok=True)

            with patch.object(installer.sys, 'argv', ['install.py', '--prefix', str(prefix), '--package', str(wheel)]), \
                 patch.object(installer.sys, 'platform', system), \
                 patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                 patch.object(installer.venv.EnvBuilder, 'create', side_effect=AssertionError('Must preserve existing venv')), \
                 patch('loop_anything.runtime.service.configuration', side_effect=AssertionError('No macOS service on foreground OS')), \
                 patch.object(installer, 'register', return_value={'command': 'loop-anything', 'current_terminal': 'ok'}), \
                 patch('builtins.print'):
                installer.main()
            launcher = prefix / ('Loop Anything.cmd' if system == 'win32' else 'loop-anything')
            self.assertIn('--space local', launcher.read_text())
            self.assertEqual(exe.read_bytes(), b'original-interpreter')
            self.assertEqual(spaces.read()['local_url'], 'http://127.0.0.1:8767')
            self.assertFalse(any('service' in c.args[0] for c in run.call_args_list))

            # Reinstall preserves custom foreground DB & personal tasks; explicit team flags update port without losing DB
            reg = prefix / 'personal-tasks'
            TaskRegistry(reg).register({'name': 'Existing', 'every': 3600, 'command': ['unused']}, 'existing')
            spaces.configure({'local_url': 'http://127.0.0.1:9876', 'local_registry': str(reg), 'team_url': 'https://team.example', 'default_space': 'local'})
            custom_cmd = 'custom-python --db "original workspace.db" serve --port 9876 --space local\n'
            launcher.write_text(custom_cmd)
            with patch.object(installer.sys, 'argv', ['install.py', '--prefix', str(prefix), '--package', str(wheel),
                                                      '--team-url', 'nas:///mounted/team', '--team-web-url', 'https://team.example',
                                                      '--default-space', 'team', '--port', '9877']), \
                 patch.object(installer.sys, 'platform', system), \
                 patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                 patch.object(installer, 'register', return_value={'command': 'test', 'current_terminal': 'test'}), \
                 patch('builtins.print'):
                installer.main()
            cfg = spaces.read()
            self.assertEqual((cfg['team_url'], cfg['default_space'], cfg['local_url']), ('nas:///mounted/team', 'team', 'http://127.0.0.1:9877'))
            self.assertIn('--db "original workspace.db" serve --port 9877', launcher.read_text())
            self.assertEqual(TaskRegistry(reg).show('existing')['runtime']['status'], 'registered')

        # 2. Invalid personal settings abort before stopping service or running pip; macOS first install & upgrade stop-before-check
        self.personal.unlink(missing_ok=True)
        with patch.object(installer.sys, 'argv', ['install.py', '--prefix', str(self.root / 'bad'), '--default-space', 'team']), \
             patch.object(installer.sys, 'platform', 'darwin'), \
             patch('loop_anything.runtime.service.configuration', return_value=None), \
             patch.object(installer.subprocess, 'run') as bad_run, \
             patch('loop_anything.runtime.service.manage') as bad_manage:
            with self.assertRaises(ValueError):
                installer.main()
        bad_run.assert_not_called()
        bad_manage.assert_not_called()

        mac_prefix = self.root / 'mac-app'
        (mac_prefix / 'venv/bin').mkdir(parents=True)
        (mac_prefix / 'venv/pyvenv.cfg').write_text('version=3.9\n')
        mac_wheel = mac_prefix / 'pkg.whl'
        mac_wheel.write_bytes(b'wheel')
        with patch.object(installer.sys, 'argv', ['install.py', '--prefix', str(mac_prefix), '--package', str(mac_wheel), '--port', '8876']), \
             patch.object(installer.sys, 'platform', 'darwin'), \
             patch.object(installer, 'default_database', return_value=self.root / 'private.db'), \
             patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as mac_run, \
             patch('loop_anything.runtime.service.configuration', return_value=None), \
             patch('loop_anything.runtime.service.available'), \
             patch.object(installer, 'register', return_value={'command': 'test', 'current_terminal': 'test'}), \
             patch('builtins.print'):
            installer.main()
        svc_cmd = next(c.args[0] for c in mac_run.call_args_list if 'service' in c.args[0])
        self.assertEqual(svc_cmd[-4:], ['service', 'install', '--port', '8876'])
        self.assertIn('service start --open', (mac_prefix / 'Loop Anything.command').read_text())
        self.assertEqual(spaces.read()['local_url'], 'http://127.0.0.1:8876')

        # Upgrade preserves saved workspace, port, env, and stops existing service BEFORE checking port availability
        db_file = self.root / 'existing workspace.db'
        Store(db_file)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            busy_port = listener.getsockname()[1]
            prev = service_definition('/app with spaces/venv/bin/python', db_file, busy_port, '127.0.0.1', space='local')
            prev['EnvironmentVariables']['CUSTOM_PLATFORM_ENV'] = 'shared'
            upgraded = service_definition('/app with spaces/venv/bin/python', previous=plistlib.loads(plistlib.dumps(prev)))
            self.assertEqual((service_option(upgraded, '--db', None), service_option(upgraded, '--port', None)),
                             (str(db_file.resolve()), str(busy_port)))
            self.assertEqual(upgraded['EnvironmentVariables']['CUSTOM_PLATFORM_ENV'], 'shared')
            with self.assertRaises(Invalid):
                service_available(upgraded)
        service_available(upgraded)

        events_order = []
        mac_prev = service_definition(mac_prefix / 'venv/bin/python', db_file, 9876, '127.0.0.1', space='local')
        with patch.object(installer.sys, 'argv', ['install.py', '--prefix', str(mac_prefix), '--package', str(mac_wheel)]), \
             patch.object(installer.sys, 'platform', 'darwin'), \
             patch.object(installer.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
             patch('loop_anything.runtime.service.configuration', return_value=mac_prev), \
             patch('loop_anything.runtime.service.manage', side_effect=events_order.append), \
             patch('loop_anything.runtime.service.available', side_effect=lambda _c: (events_order.append('available'), (_ for _ in ()).throw(Invalid('occupied')))), \
             patch.object(installer, 'register', return_value={'command': 'test', 'current_terminal': 'test'}), \
             patch('builtins.print'):
            with self.assertRaises(Invalid):
                installer.main()
        self.assertEqual(events_order, ['stop', 'available'])

    def test_skill_bundle_symlinks_provenance_and_loop_launcher_export(self):
        spaces = module('spaces')
        spaces.configure({'team_url': 'https://chosen.example', 'default_space': 'team'})
        saved_spaces = self.personal.read_bytes()

        real_skills = self.root / 'real-skills'
        real_skills.mkdir()
        link_skills = self.root / 'linked-skills'
        link_skills.symlink_to(real_skills)

        installed = install_skills(bundle('http://127.0.0.1:8767'), link_skills)
        self.assertEqual(installed['skills'], ['loop-anything-platform'])
        skill_dir = real_skills / 'loop-anything-platform'
        for ref in ('local-scheduling.md', 'dispatch.md', 'artifacts.md'):
            self.assertTrue((skill_dir / 'references' / ref).is_file())
        extra = skill_dir / 'personal.txt'
        extra.write_text('keep')

        with self.assertRaisesRegex(Invalid, '--replace'):
            install_skills(bundle('http://127.0.0.1:9876'), link_skills)
        install_skills(bundle('http://127.0.0.1:9876'), link_skills, replace=True)
        self.assertEqual(extra.read_text(), 'keep')
        self.assertEqual(self.personal.read_bytes(), saved_spaces)
        self.assertEqual(json.loads((skill_dir / 'platform-source.json').read_text())['platform_url'], 'http://127.0.0.1:9876')

        # Loop launcher export selects highest numeric version & guards dispatched nodes
        import loop_anything.__main__ as cli
        store = Store(self.root / 'runs.db')
        keys = {}
        for ver in ('2', '10', '12'):
            bp = {
                'schema_version': 2, 'id': 'auto-research-structure', 'name': 'Auto Research', 'version': ver,
                'description': '提出研究问题与实验方案。', 'handbook': {'instructions': 'Follow constraints.'},
                'defaults': {}, 'records': {}, 'plans': {},
                'nodes': {'design': {'label': '研究决策', 'instructions': 'Plan next.', 'inputs': {}, 'outputs': {}}},
            }
            keys[ver] = install_pkg(store, make_archive({'loop_definition': bp, 'implementations': {}}, {}))['key']
        loops, _ = fetch_loops_for_launchers(sync_all=True, store=store)
        self.assertEqual([item['key'] for item in loops], [keys['12']])
        install_skills(bundle_loop_launchers(loops, platform_url='http://127.0.0.1:9876'), link_skills)
        launcher_md = (real_skills / 'loop-auto-research-structure/SKILL.md').read_text(encoding='utf-8')
        self.assertIn(keys['12'], launcher_md)
        self.assertIn('Skip this Skill if your prompt already contains an assigned Run task dispatch', launcher_md)
        with patch.object(cli.sys, 'argv', ['loop-anything', '--db', str(self.root / 'runs.db'),
                                            'skills', '--loop', 'auto-research-structure', '--install-dir', str(link_skills), '--replace']), \
             patch('builtins.print'):
            cli.main()
        self.assertTrue((real_skills / 'loop-auto-research-structure/SKILL.md').is_file())

    def test_launcher_shell_profiles_symlinks_and_windows_path(self):
        # 1. Atomic symlink update
        home = self.root / 'home'
        home.mkdir()
        dotfiles = home / 'dotfiles-zshrc'
        dotfiles.write_text('# keep personal settings\nexport CUSTOM_VALUE=keep\n')
        profile = home / '.zshrc'
        profile.symlink_to(dotfiles)
        with patch('loop_anything.packaging.launcher.os.replace', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                _section(profile, 'export PATH=/test:"$PATH"')
        self.assertTrue(profile.is_symlink())

        # 2. zsh / bash idempotent registration, upgrade, and unrelated binary guard
        if Path('/bin/zsh').is_file():
            launcher = self.root / '程序 with spaces.command'
            launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$1"\n')
            launcher.chmod(0o755)
            with patch('loop_anything.packaging.launcher.sys.platform', 'darwin'):
                res = register_launcher(launcher, home=home, environ={'SHELL': '/bin/zsh'})
                self.assertEqual(res, register_launcher(launcher, home=home, environ={'SHELL': '/bin/zsh'}))
            self.assertEqual(dotfiles.read_text().count(BEGIN), 1)
            shell = subprocess.run(['/bin/zsh', '-d', '-i', '-c', 'loop-anything "two words"; echo "$CUSTOM_VALUE"'],
                                   env=dict(os.environ, ZDOTDIR=str(home), PATH='/usr/bin:/bin'),
                                   text=True, capture_output=True, check=True)
            self.assertEqual(shell.stdout.splitlines(), ['two words', 'keep'])

        bash_home = self.root / 'bash-home'
        bash_home.mkdir()
        (bash_home / '.bash_profile').write_text('# existing login\n')
        src = bash_home / 'app'
        src.write_text('#!/bin/sh\necho ready\n')
        src.chmod(0o755)
        with patch('loop_anything.packaging.launcher.sys.platform', 'linux'):
            b_res = register_launcher(src, home=bash_home, environ={'SHELL': '/bin/bash'})
        self.assertEqual(set(b_res['profiles']), {str(bash_home / '.bashrc'), str(bash_home / '.bash_profile')})
        Path(b_res['command']).write_text('Unrelated user command')
        with patch('loop_anything.packaging.launcher.sys.platform', 'linux'), self.assertRaises(FileExistsError):
            register_launcher(src, home=bash_home, environ={'SHELL': '/bin/bash'})

        win_home = self.root / 'win-home'
        win_home.mkdir()
        win_src = win_home / 'Loop Anything.cmd'
        win_src.write_text('@echo off\n')
        with patch('loop_anything.packaging.launcher.sys.platform', 'win32'), patch('loop_anything.packaging.launcher._windows_path') as wp:
            w_res = register_launcher(win_src, home=win_home, environ={})
            wp.assert_called_once_with(win_home / '.local' / 'bin')
        self.assertIn('%*', Path(w_res['command']).read_text())


class HostServiceAndScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'identity'), LOOP_ANYTHING_SPACES=str(self.root / 'spaces.json'))
        env.start()
        self.addCleanup(env.stop)

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups')
    def test_host_process_group_timeout_database_lock_and_keep_awake(self):
        proc = Mock(pid=12345)
        proc.poll.return_value = 0
        with patch('os.killpg', side_effect=[PermissionError(), PermissionError(), ProcessLookupError()]) as kill:
            stop_command(proc, drain=False)
        self.assertEqual([c.args[1] for c in kill.call_args_list], [signal.SIGTERM, signal.SIGKILL, 0])
        proc.poll.return_value = None
        with patch('os.killpg', side_effect=PermissionError()), self.assertRaises(PermissionError):
            stop_command(proc, drain=False)

        # Timeout terminates both parent and detached child ignoring SIGTERM
        beat = self.root / 'beat'
        child = f"import signal,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);p=Path({str(beat)!r})\nwhile True:p.write_text(str(time.time()));time.sleep(.02)"
        parent = f"import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',{child!r}],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);time.sleep(30)"
        with self.assertRaises(Invalid):
            run_command([sys.executable, '-c', parent], '', 0.15)
        if beat.exists():
            snap = beat.read_text()
            time.sleep(0.06)
            self.assertEqual(snap, beat.read_text())

        # Database lock exclusion & release
        db_path = str(self.root / 'runs.db')
        lock = lock_database(db_path)
        try:
            with self.assertRaises(Invalid):
                lock_database(db_path)
        finally:
            lock.close()
        lock_database(db_path).close()

        # Windows & Linux KeepAwake lifecycle
        with patch('loop_anything.runtime.host_runtime.sys.platform', 'win32'), \
             patch('loop_anything.runtime.host_runtime.windows_execution_state', return_value=0x80000000) as wcall:
            protection = KeepAwake()
            with self.assertRaises(RuntimeError), protection:
                self.assertTrue(protection.status()['active'])
                protection.set_enabled(False)
                protection.set_enabled(True)
                raise RuntimeError('stopped')
            self.assertEqual([0x80000001, 0x80000000, 0x80000001, 0x80000000], [c.args[0] for c in wcall.call_args_list])

        helper = self.root / 'inhibit'
        helper.write_text(f'#!{sys.executable}\nimport sys\nprint("ready",flush=True)\nsys.stdin.read()\n')
        helper.chmod(0o700)
        with patch('loop_anything.runtime.host_runtime.sys.platform', 'linux'), \
             patch('loop_anything.runtime.host_runtime.shutil.which', return_value=str(helper)):
            with KeepAwake() as protection:
                self.assertTrue(protection.status()['active'])
                helper_proc = protection.process
            self.assertIsNotNone(helper_proc.poll())

    def test_service_host_run_error_isolation_and_non_blocking_team_threads(self):
        store = Store(self.root / 'runs.sqlite3')
        loop = {
            'schema_version': 2, 'id': 'service-host', 'version': '1',
            'handbook': {'instructions': 'Run independently.'},
            'nodes': {'step': {'instructions': 'Complete.', 'inputs': {}, 'outputs': {}}},
        }
        key = store.publish(loop, {'step': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}})['key']
        failed = store.create(key, 'Failing Run')['id']
        healthy = store.create(key, 'Healthy Run')['id']
        engine = SimpleNamespace(store=store, work=Mock(), executors=Mock(),
                                 tick=Mock(side_effect=[RuntimeError('Run tick failed'), None]))
        with patch.object(store, 'scheduling_list', return_value=[{'id': failed}, {'id': healthy}]), \
             patch('loop_anything.runtime.service_host.traceback.print_exc'):
            ServiceHost(engine).tick()
        self.assertEqual(store.get(failed)['status'], 'paused')
        self.assertEqual(store.get(failed)['history'][-1]['kind'], 'engine_error')
        self.assertEqual(store.get(healthy)['status'], 'running')

        release, scanning, waiting_for_lock, syncing, verify, sampled, advanced = [threading.Event() for _ in range(7)]
        comm_lock = threading.Lock()

        def scan():
            with comm_lock:
                scanning.set()
                release.wait()

        def communicate():
            waiting_for_lock.set()
            with comm_lock:
                pass

        live_engine = SimpleNamespace(
            work=SimpleNamespace(tick=lambda: sampled.set() if verify.is_set() else None),
            executors=SimpleNamespace(advance=lambda: None, sync=lambda: (syncing.set(), release.wait())),
            communication=SimpleNamespace(scan=scan, tick=communicate),
            store=SimpleNamespace(scheduling_list=lambda: [{'id': 'existing-run'}]),
            tick=lambda rid: advanced.set() if verify.is_set() and rid == 'existing-run' else None,
            close=lambda: None,
        )
        host = ServiceHost(live_engine, SimpleNamespace(root='team', tick=lambda: None)).start()
        try:
            self.assertTrue(scanning.wait(3) and waiting_for_lock.wait(3) and syncing.wait(3))
            verify.set()
            self.assertTrue(sampled.wait(3) and advanced.wait(3))
        finally:
            release.set()
            host.close()

    def test_http_health_web_schedules_and_team_schedule_auto_recovery(self):
        # 1. LocalRuntime stop between polls & stop during condition check
        reg_fast = TaskRegistry(self.root / 'fast-sched')
        wait_id = reg_fast.register({'name': 'Waiting job', 'every': 60, 'command': [sys.executable, '-c', 'pass']})['id']
        rt = LocalRuntime(reg_fast, [wait_id])
        try:
            rt.tick()
            self.assertTrue(reg_fast.stop(wait_id)['stop_requested'])
            rt.items[wait_id]['state']['next_at'] = time.time() - 1
            rt.last_control = time.monotonic()
            rt.tick()
            self.assertEqual(reg_fast.show(wait_id)['runtime']['status'], 'stopped')
        finally:
            rt.close()

        cond_marker = self.root / 'cond-ran'
        reg_fast.register({
            'name': 'Conditional', 'every': 60,
            'check': [sys.executable, '-c', f'from loop_anything.runtime.local_tasks import TaskRegistry; TaskRegistry({str(reg_fast.root)!r}).stop("conditional")'],
            'command': [sys.executable, '-c', f'from pathlib import Path; Path({str(cond_marker)!r}).touch()'],
        }, 'conditional')
        rt2 = LocalRuntime(reg_fast, ['conditional'])
        try:
            rt2.tick()
            rt2.items['conditional']['future'].result(timeout=5)
            self.assertFalse(cond_marker.exists())
            self.assertEqual(reg_fast.show('conditional')['runtime']['status'], 'stopped')
        finally:
            rt2.close()

        # 2. HTTP /api/health, /api/platform, and /api/schedules controls via real server.py Handler
        db_file = self.root / 'web.sqlite3'
        store = Store(db_file)
        registry = TaskRegistry(str(db_file) + '.schedules')
        module('spaces').configure({'local_registry': str(registry.root), 'local_url': 'http://127.0.0.1:8767'})
        marker = self.root / 'once-ran'
        cmd = [sys.executable, '-c', f'from pathlib import Path; Path({str(marker)!r}).touch(); print("done")']
        job = registry.register({'name': 'One shot', 'every': 0.05, 'repeat': False, 'command': cmd}, 'once')
        registry.register({'name': 'Waiting', 'every': 60, 'command': cmd}, 'waiting')
        registry.register({'name': 'Receiver', 'every': 1, 'receiver': {'server': 'nas:///unused'}}, 'receiver')

        external = TaskRegistry(self.root / 'host-jobs')
        external.register({'name': 'Backup', 'every': 600, 'command': cmd}, 'backup')
        now = time.time()
        (external.path('backup') / 'state.json').write_text(json.dumps({
            'status': 'waiting', 'heartbeat': now, 'next_at': now + 600, 'owner': 'host-only',
            'last_result': {'at': now, 'returncode': 0, 'stdout': 'private'},
        }))
        store.observed_schedules = str(external.root)
        engine = Engine(store)
        self.addCleanup(engine.close)
        http_req, close_srv = _memory_server_caller(store, engine)
        self.addCleanup(close_srv)

        code, hdrs, health = http_req('GET', '/api/health')
        self.assertEqual((code, hdrs['cache-control'], health), (200, 'no-store', {'ok': True, 'service': 'loop-anything', 'version': VERSION}))
        self.assertIn('keep_awake', http_req('GET', '/api/platform')[2])
        with sqlite3.connect(db_file) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 0)

        _, _, listed = http_req('GET', '/api/schedules')
        self.assertEqual([it['id'] for it in listed['tasks']], ['once', 'waiting'])
        self.assertNotIn('command', listed['observed'][0]['definition'])
        self.assertEqual(http_req('POST', '/api/schedules/backup/stop', {'directory': listed['directory'], 'owner': 'host-only'})[0], 400)

        init_body = {'directory': listed['directory'], 'revision': job['revision'], 'owner': None}
        self.assertTrue(http_req('POST', '/api/schedules/once/start', init_body)[2]['started'])
        self.assertEqual(http_req('POST', '/api/schedules/once/start', init_body)[0], 409)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if next(t for t in http_req('GET', '/api/schedules')[2]['tasks'] if t['id'] == 'once')['runtime']['status'] == 'completed':
                break
            time.sleep(0.02)
        self.assertTrue(marker.exists())

        http_req('POST', '/api/schedules/waiting/start', {'directory': listed['directory'], 'revision': 1, 'owner': None})
        owner = next(t for t in http_req('GET', '/api/schedules')[2]['tasks'] if t['id'] == 'waiting')['runtime']['owner']
        self.assertEqual(http_req('POST', '/api/schedules/waiting/stop', {'directory': listed['directory'], 'owner': 'stale'})[0], 409)
        self.assertTrue(http_req('POST', '/api/schedules/waiting/stop', {'directory': listed['directory'], 'owner': owner})[2]['stop_requested'])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if next(t for t in http_req('GET', '/api/schedules')[2]['tasks'] if t['id'] == 'waiting')['runtime']['status'] == 'stopped':
                break
            time.sleep(0.02)

        # 3. Team ScheduleControls persists team_enabled.json, skips interrupted tasks, and clears on stop/terminal states
        team_db = self.root / 'team.sqlite3'
        team_reg = TaskRegistry(str(team_db) + '.schedules')
        p_log = self.root / 'periodic.log'
        periodic = team_reg.register({
            'name': 'Team periodic', 'every': 0.03, 'repeat': True,
            'command': [sys.executable, '-c', f'from pathlib import Path; Path({str(p_log)!r}).write_text("tick")'],
        }, 'periodic')
        controls = ScheduleControls(team_db, local=False)
        try:
            controls.control('periodic', 'start', {'revision': periodic['revision'], 'owner': None})
            self.assertTrue((team_reg.path('periodic') / 'team_enabled.json').is_file())
            deadline = time.monotonic() + 5
            while not p_log.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            controls.close()

        p_log.unlink(missing_ok=True)
        team_reg.register({'name': 'Interrupted', 'every': 0.03, 'repeat': False, 'command': cmd}, 'interrupted')
        core.atomic_json(team_reg.path('interrupted') / 'team_enabled.json', {'enabled': True, 'revision': 1})
        core.atomic_json(team_reg.path('interrupted') / 'execution.json', {
            'id': 'crashed', 'owner': 'crashed', 'machine': 'other', 'state': 'running', 'phase': 'action', 'pid': 999999, 'started_at': now - 100,
        })
        recovered = ScheduleControls(team_db, local=False)
        try:
            self.assertNotIn((team_reg.root, 'interrupted'), recovered.active)
            deadline = time.monotonic() + 5
            while not p_log.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            p_owner = team_reg.show('periodic')['runtime']['owner']
            recovered.control('periodic', 'stop', {'owner': p_owner})
            self.assertFalse((team_reg.path('periodic') / 'team_enabled.json').exists())
        finally:
            recovered.close()


class SpacesClientRoutingAndPriorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.env = {
            'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json'),
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
            'LOOP_ANYTHING_PLATFORM_URL': '',
            'LOOP_ANYTHING_WORK': '',
        }
        env_patch = patch.dict(os.environ, self.env)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.spaces = module('spaces')
        self.routing = module('routing')
        self.call_mod = module('call')

    def test_spaces_resolution_personal_registry_and_http_isolation(self):
        with self.assertRaisesRegex(ValueError, 'No platform address'):
            self.spaces.resolve()
        for bad in ({'default_space': 'team'}, {'local_url': 'http://remote:80'}, {'team_url': 'javascript:alert(1)'},
                    {'team_web_url': 'nas:///team'}, {'unknown': True}):
            with self.assertRaises(ValueError):
                self.spaces.configure(bad)

        self.spaces.configure({'local_url': 'http://127.0.0.1:8767', 'team_url': 'https://team.example', 'default_space': 'auto'})
        self.assertEqual(self.spaces.resolve(), 'https://team.example')
        self.spaces.configure({'default_space': 'local'})
        self.assertEqual(self.spaces.resolve(), 'http://127.0.0.1:8767')
        self.spaces.configure({'default_space': 'team'})
        with patch('sys.stdout', new_callable=io.StringIO):
            self.spaces.main(['--clear-team'])
        self.assertEqual((self.spaces.read()['default_space'], self.spaces.resolve()), ('auto', 'http://127.0.0.1:8767'))

        cfg = self.spaces.configure({'team_url': 'nas:///team', 'default_space': 'team'})
        with self.assertRaisesRegex(ValueError, 'team_web_url'):
            self.spaces.browser_url(cfg)
        cfg = self.spaces.configure({'team_web_url': 'https://team.example'})
        self.assertEqual(self.spaces.browser_url(cfg), 'https://team.example')

        # Personal schedules always use local_registry even when team is default
        my_reg = self.root / 'my-tasks'
        self.spaces.configure({'local_registry': str(my_reg), 'team_url': 'https://team.example', 'default_space': 'team'})
        task_def = self.root / 'task.json'
        task_def.write_text(json.dumps({'name': 'Private task', 'every': 600, 'command': ['unused']}))
        with patch('sys.stdout', new_callable=io.StringIO):
            local_main(['register', str(task_def), '--id', 'private'])
        self.assertEqual([it['id'] for it in ScheduleControls(self.root / 'local.db').list()['tasks']], ['private'])
        self.assertEqual(ScheduleControls(self.root / 'team.db', local=False).list()['tasks'], [])

        # HTTP /api/spaces isolation between local and team stores (no slow serve subprocesses!)
        local_store = Store(self.root / 'local-http.db')
        local_store.space = 'local'
        local_engine = Engine(local_store)
        self.addCleanup(local_engine.close)
        local_req, close_local = _memory_server_caller(local_store, local_engine, port=8767)
        self.addCleanup(close_local)

        team_store = Store(self.root / 'team-http.db')
        team_store.space = 'team'
        team_engine = Engine(team_store)
        self.addCleanup(team_engine.close)
        team_req, close_team = _memory_server_caller(team_store, team_engine, port=8768)
        self.addCleanup(close_team)

        self.assertIsNotNone(local_req('GET', '/api/spaces')[2]['configuration'])
        self.assertIsNone(local_req('GET', '/api/spaces', headers={'Host': 'outside.example:8767'})[2]['configuration'])
        self.assertIsNone(team_req('GET', '/api/spaces')[2]['configuration'])
        self.assertEqual(team_req('POST', '/api/spaces', {'revision': 1, 'change': {'default_space': 'local'}},
                                  headers={'Origin': 'http://127.0.0.1:8768'})[0], 403)
        self.assertEqual(local_req('POST', '/api/spaces', {'revision': 1, 'change': {'default_space': 'local'}},
                                   headers={'Origin': 'http://127.0.0.1:8768'})[0], 400)

    def test_routing_ledger_affinity_concurrent_reservation_and_workspace_replacement_guard(self):
        self.spaces.configure({'local_url': 'http://127.0.0.1:1111', 'team_url': 'http://127.0.0.1:2222', 'default_space': 'local'})
        ledger = self.routing.Ledger()
        self.addCleanup(ledger.close)

        # 1. Origin affinity, unseen explicit --space, ambiguous duplicate IDs, shared resource revision=0, run_ids, wake context
        local = ledger.choose('manage_timeline', {'action': 'create'}, request_id='first', save_request=True)
        ledger.finish(local['id'], 'manage_timeline', {'action': 'create'}, {'ok': True, 'timeline': {'id': 'tl-1'}, 'workspace_id': 'local-ws'})
        self.spaces.configure({'default_space': 'team'})
        self.assertEqual(ledger.choose('read_timeline', {'timeline_id': 'tl-1'})['url'], local['url'])
        with self.assertRaisesRegex(ValueError, 'cannot override'):
            ledger.choose('read_timeline', {'timeline_id': 'tl-1'}, space='team')
        self.assertEqual(ledger.choose('read_run', {'run_id': 'unseen-run'}, space='team')['url'], 'http://127.0.0.1:2222')

        # Same shared resource_id allowed on team with revision=0
        res_local = ledger.choose('resources', {'action': 'set', 'resource_id': 'exp-lib', 'revision': 0}, space='local')
        ledger.finish(res_local['id'], 'resources', {'action': 'set', 'resource_id': 'exp-lib', 'revision': 0},
                      {'ok': True, 'resource': {'id': 'exp-lib'}, 'workspace_id': 'local-ws'})
        self.assertEqual(ledger.choose('resources', {'action': 'set', 'resource_id': 'exp-lib', 'revision': 0}, space='team')['url'],
                         'http://127.0.0.1:2222')
        self.assertEqual(ledger.choose('resources', {'action': 'set', 'resource_id': 'exp-lib', 'revision': 1})['url'], local['url'])

        # Run list affinity & cross-platform mixed list rejection
        team = ledger.choose('list_runs', {}, space='team')
        ledger.verify(team['id'], 'team-ws')
        with ledger.db:
            ledger.remember(local['id'], [('run', 'run-a'), ('run', 'run-b'), ('draft', 'draft-a'), ('session', 'sess-a')])
            ledger.remember(team['id'], [('run', 'run-c'), ('loop', 'remote-loop')])
        self.assertEqual(ledger.choose('list_runs', {'run_ids': ['run-a', 'run-b']})['url'], local['url'])
        with self.assertRaisesRegex(ValueError, 'Ambiguous|platform'):
            ledger.choose('list_runs', {'run_ids': ['run-a', 'run-c']})
        with self.assertRaises(ValueError):
            ledger.choose('edit_loop', {'action': 'set_implementation', 'draft_id': 'draft-a', 'loop': {'key': 'remote-loop'}}, work=local['id'])

        # Wake context binds wait sources, assistance, and goal need target timeline; injected LOOP_ANYTHING_WORK locks work
        wake_work = self.routing.bind_context({
            'platform_url': 'http://127.0.0.1:1111', 'workspace_id': 'local-ws', 'session_id': 'sess-w',
            'waits': [{
                'id': 'w1', 'timeline_id': 'tl-w',
                'sources': {'a': {'kind': 'run', 'id': 'prior-run'}, 'b': {'kind': 'need', 'id': 'need-a'}},
                'evidence': {'b': {'id': 'need-a', 'goal_id': 'goal-a', 'target': {'timeline_id': 'training-tl', 'id': 'm', 'revision': 2}}},
            }],
            'assistance_results': [{'id': 'assist-1'}],
        })
        self.assertEqual(ledger.choose('read_run', {'run_id': 'prior-run'}, work=wake_work)['url'], 'http://127.0.0.1:1111')
        self.assertEqual(ledger.choose('collaborate', {'action': 'read', 'request_id': 'assist-1'}, work=wake_work)['url'], 'http://127.0.0.1:1111')
        self.assertEqual(ledger.choose('read_timeline_data', {'collection': 'results', 'timeline_id': 'training-tl', 'id': 'm', 'revision': 2}, work=wake_work)['url'], 'http://127.0.0.1:1111')
        with patch.dict(os.environ, LOOP_ANYTHING_WORK=local['id']), self.assertRaises(ValueError):
            ledger.choose('manage_timeline', {'action': 'create'}, work=team['id'])

        # Concurrent transport reservation on business request_id
        b_args = {'action': 'start', 'request_id': 'pending-business', 'script': {}, 'interval': 1}

        def _choose(transport):
            lg = self.routing.Ledger()
            try:
                return lg.choose('manage_monitor', b_args, request_id=transport, save_request=True)
            finally:
                lg.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            w1, w2 = list(pool.map(_choose, ['same-transport', 'same-transport']))
        self.assertEqual((w1['id'], w1['request_id']), (w2['id'], w2['request_id']))

        # 2. In-memory call.py transport: business_id idempotency, lost-response timeline import retry, and expected_workspace conflict!
        stores = {
            'http://127.0.0.1:1111': Store(self.root / 'ws-a.db'),
            'http://127.0.0.1:2222': Store(self.root / 'ws-b.db'),
        }
        active_ws = {'http://127.0.0.1:1111': ('ws-a', stores['http://127.0.0.1:1111']),
                     'http://127.0.0.1:2222': ('ws-b', stores['http://127.0.0.1:2222'])}
        lose_next = [False]

        def fake_fetch(url, data=None, **kwargs):
            base = url.rsplit('/api/', 1)[0]
            ws_id, st = active_ws[base]
            if data is None:
                return {'ok': True, 'workspace_id': ws_id, 'tools': PlatformTools(st).definitions()}
            packet = json.loads(data)
            if packet.get('expected_workspace') is not None and packet['expected_workspace'] != ws_id:
                return {'ok': False, 'error': {'code': 'conflict', 'message': 'Request belongs to another platform workspace'}}
            res = dict(PlatformTools(st).respond(packet['tool'], packet.get('arguments', {})), workspace_id=ws_id)
            if lose_next[0]:
                lose_next[0] = False
                return {'ok': False, 'transport_error': True, 'error': 'simulated lost response after commit'}
            return res

        def invoke(tool, args_dict=None, flags=(), ok=True):
            argv = ['call', tool, '--arguments', json.dumps(args_dict or {}), *flags]
            with patch.object(sys, 'argv', argv), patch.object(self.call_mod, 'fetch', side_effect=fake_fetch), \
                 patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit) as done:
                    self.call_mod.main()
            self.assertEqual(done.exception.code == 0, ok, out.getvalue() + err.getvalue())
            return json.loads(out.getvalue()) if ok and out.getvalue() else (out.getvalue() + err.getvalue())

        self.spaces.configure({'default_space': 'local'})
        created_tl = invoke('manage_timeline', {'action': 'create', 'title': 'local-tl'})
        exported = invoke('manage_timeline', {'action': 'export', 'timeline_id': created_tl['timeline']['id']})
        lose_next[0] = True
        invoke('manage_timeline', {'action': 'import', 'request_id': 'idem-import', 'document': exported['document']},
               ['--work', created_tl['work_id'], '--request-id', 'lost-import'], ok=False)
        retried = invoke('retry', flags=['--request-id', 'lost-import'])
        self.assertTrue(retried['duplicate'])

        # Port reused by a different database/workspace -> expected_workspace blocks mutation!
        active_ws['http://127.0.0.1:1111'] = ('ws-replaced', Store(self.root / 'ws-replaced.db'))
        conflict_out = invoke('manage_timeline', {
            'action': 'update', 'timeline_id': created_tl['timeline']['id'],
            'revision': created_tl['timeline']['revision'], 'change': {'objective': 'wrong workspace'},
        }, ok=False)
        self.assertTrue('another platform workspace' in conflict_out or 'different platform' in conflict_out, conflict_out)

        # Managed Agent bound tool_context hides token and binds run_id/token without leaking
        ctx = {'platform_url': 'http://127.0.0.1:2222', 'run_id': 'run-1', 'timeline_id': 'tl-1',
               'token': 'secret-run-token', 'instructions': 'work', 'handbook': {}, 'skills': [], 'output_contract': {}}
        ctx.update(tool_context(PlatformTools(stores['http://127.0.0.1:2222']).definitions(), ctx))
        self.assertEqual(set(ctx['tools']['control_run']['bound']), {'run_id', 'token'})
        self.assertNotIn('token', ctx['tools']['read_capabilities'].get('bound', []))

    def test_base_vs_nas_media_priority_and_existing_request_affinity(self):
        base = _MiniBase().ensure()
        base.config.update(id='team-base', name='Base', enabled=True, link='https://example/base/test')
        nas = core.join(str(self.root / 'nas'), create=True)
        client = DispatchClient(self.root / 'client')

        def fake_join(link, *args, **kw):
            return dict(base.config) if link.startswith('https:') else core.join(link, *args, **kw)

        def fake_connect(team):
            return base if team.get('transport') == 'feishu_base' else core.connect(team)

        with patch('dispatch.join', side_effect=fake_join), \
             patch('dispatch.connect', side_effect=fake_connect), \
             patch('loop_anything.runtime.team_transport.connect', side_effect=fake_connect), \
             patch('loop_anything.runtime.team_transport.join', side_effect=fake_join):
            for media in (base, core.connect(nas)):
                media.put('members/worker.json', {'instance_id': 'worker', 'revision': '1', 'updated_at': 0, 'agents': [
                    {'id': 'papers', 'instance_id': 'worker', 'name': '论文 Agent', 'description': 'Find papers', 'enabled': True},
                ]})

            client.configure(nas['link'])
            old = client.submit({'agent_id': 'papers', 'message': 'old'})['request']['id']
            client.configure(base.config['link'])
            self.assertEqual(client.team()['id'], 'team-base')

            # Base error never silently fails over to NAS
            with patch.object(base, 'list', side_effect=ValueError('permission denied')):
                with self.assertRaisesRegex(ValueError, 'permission denied'):
                    client.submit({'agent_id': 'papers', 'message': 'blocked'})
            self.assertEqual(len(list(core.connect(nas).list('messages/worker'))), 1)

            new = client.submit({'agent_id': 'papers', 'message': 'new'})['request']['id']
            for ident, media, ans in ((old, core.connect(nas), nas['id']), (new, base, 'team-base')):
                pkt = client.request_record(ident)
                media.put(f'results/{ident}.json', dict(pkt['payload'], state='completed', result={'answer': ans},
                                                        native_session={'provider': 'custom', 'id': f'sess-{ident}'}))
            waited = client.wait({'request_ids': [new, old], 'timeout': 0})
            self.assertEqual([r['result']['answer'] for r in waited['requests']], ['team-base', nas['id']])
            followup = client.control({'request_id': old, 'action': 'followup', 'message': 'continue'})['request']['id']
            self.assertEqual(client.request_team(followup)['id'], nas['id'])

            # Platform default_team prefers Base while old Run & collaboration keep NAS scope
            engine = Engine(Store(self.root / 'platform.db'))
            self.addCleanup(engine.close)
            comm = engine.communication
            comm.config('team', link=nas['link'])
            key = ensure_loop(comm.store)
            old_run = comm.store.create(key, 'Old NAS run', {'message': 'before'}, acquire=True)
            comm.config('team', link=base.config['link'])
            comm.config('team', link=nas['link'])
            self.assertEqual(comm.settings()['default_team'], 'team-base')
            self.assertEqual(comm.run_group(comm.store.get(old_run['id'])), nas['id'])
            scoped = comm.request({
                'location': 'group', 'agent_id': 'papers', 'message': 'scoped',
                'source': {'run_id': old_run['id'], 'task_id': old_run['loop_definition']['seed']['id']},
                'token': old_run['agent_sessions'][0]['token'],
            })['request']
            self.assertEqual(scoped['group_id'], nas['id'])


class NodePlanRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'run.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.platform = PlatformTools(self.store)
        self.draft = seeded_draft(self.platform, {'name': 'Event-driven work'})
        self.edit('set_loop', handbook='Submit experiment parameters; platform arranges execution.')
        self.edit('put_node', node_id='initialize', outputs=[{'name': 'requests', 'type': 'array'}])
        self.edit('put_node', node_id='evaluate', instructions='Run parameters', inputs=[], outputs=[{'name': 'score', 'type': 'number'}])
        self.edit('set_implementation', node_id='evaluate', implementation_id='local', kind='command', default=True,
                  command=[sys.executable, '-c', 'import json,sys;r=json.load(sys.stdin);print(json.dumps({"event":"completed","envelope":{"outputs":{"score":r["parameters"]["batch"]*2}}}))'],
                  parameter_schema={'type': 'object', 'properties': {'batch': {'type': 'integer'}}, 'required': ['batch']})
        self.edit('put_node', node_id='review', instructions='Review scores', inputs=[{'name': 'scores', 'type': 'array'}], outputs=[{'name': 'decision', 'type': 'object'}])
        self.edit('set_implementation', node_id='review', kind='agent')
        self.edit('put_step', plan='round', step='evaluate', node_id='evaluate', each='experiments', parameters={'$': 'item'}, inputs={})
        self.edit('put_step', plan='round', step='review', node_id='review', after=['evaluate'],
                  inputs={'scores': {'from': 'evaluate', 'port': 'score', 'collect': True}})
        self.route = {'id': 'experiments', 'event': 'completed', 'plan': 'round', 'values': {'experiments': {'$': 'outputs.requests'}}}
        self.edit('put_node', node_id='initialize', routes=[self.route])
        self.edit('put_node', node_id='review', routes=[{
            'id': 'next_round', 'event': 'completed', 'plan': 'round',
            'when': {'path': 'outputs.decision.again'}, 'values': {'experiments': {'$': 'outputs.decision.requests'}},
        }])

    def edit(self, action, **values):
        self.draft = self.platform.call('edit_loop', dict(action=action, draft_id=self.draft['draft_id'], revision=self.draft['revision'], **values))
        return self.draft

    def start(self):
        self.assertTrue(self.platform.call('check_loop', {'mode': 'validate', 'draft_id': self.draft['draft_id']})['valid'])
        self.key = self.platform.call('manage_loop', {'action': 'publish', 'draft_id': self.draft['draft_id'], 'revision': self.draft['revision']})['key']
        started = runtime_run(self.store, {'key': self.key, 'title': 'Parameters only', 'authorization': 'Run requested work'})
        self.id, self.task_id = started['run_id'], started['entry_task_id']
        self.tools = RunTools(self.store, self.id, started['token'])
        self.tools.call('read_task', {'task_id': self.task_id})

    def initial_report(self, requests, **fields):
        settings = {'objective': 'Two rounds', 'completion_rule': {'op': 'and', 'args': [
            {'op': 'ge', 'args': [{'path': ['completed', 'review']}, 2]},
            {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]},
        ]}}
        return {'task_id': self.task_id, 'report_id': 'init-res', 'event': 'completed',
                'envelope': {'outputs': {'requests': requests}, 'settings': settings, **fields}}

    def until_review(self):
        for _ in range(100):
            self.engine.tick(self.id)
            for f in list(self.engine.futures):
                f.result(timeout=5)
            run = self.store.get(self.id)
            task = next((t for t in run['tasks'].values() if t['spec']['node'] == 'review' and t['status'] == 'decision'), None)
            if task:
                return task, RunTools(self.store, self.id, self.engine.execution(run, task['execution_id'])['token'])
            time.sleep(0.01)
        self.fail('No review task dispatched')

    def test_two_round_plan_aggregation_dedup_and_explicit_rounds(self):
        self.start()
        args = self.initial_report([{'batch': 2}, {'batch': 3}])
        receipt = self.tools.call('report_task', args)
        self.assertEqual(len(receipt['routes'][0]['batches'][0]['task_ids']), 3)
        self.assertTrue(self.tools.call('report_task', args)['duplicate'])
        view = read_workspace(self.store, self.engine.timeline_runtime, self.id, {})
        self.assertTrue(all('round' not in t['spec'] for t in view['tasks'].values()))
        self.tools.call('finish', {})

        task, rtools = self.until_review()
        self.assertEqual(rtools.call('read_task', {'task_id': task['id']})['inputs']['scores'], [4, 6])
        rtools.call('report_task', {'task_id': task['id'], 'event': 'completed', 'report_id': 'next',
                                    'envelope': {'outputs': {'decision': {'again': True, 'requests': [{'batch': 5}]}}}})
        rtools.call('finish', {})

        task2, rtools2 = self.until_review()
        self.assertEqual(rtools2.call('read_task', {'task_id': task2['id']})['inputs']['scores'], [10])
        rtools2.call('report_task', {'task_id': task2['id'], 'event': 'completed', 'report_id': 'end',
                                     'envelope': {'outputs': {'decision': {'again': False}}}})
        rtools2.call('finish', {})
        self.engine.tick(self.id)
        run = self.store.get(self.id)
        self.assertEqual(run['status'], 'completed')
        self.assertEqual((sum(h['kind'] == 'route_fired' for h in run['history']), sum(h['kind'] == 'route_skipped' for h in run['history'])), (2, 1))

    def test_each_conditional_custom_events_validation_and_atomic_rollbacks(self):
        # Invalid route declarations & referenced plan removal guard
        for bad_routes in ([self.route, self.route], [dict(self.route, plan='missing')]):
            self.assertFalse(self.edit('put_node', node_id='initialize', routes=bad_routes)['validation']['valid'])
        self.edit('put_node', node_id='initialize', routes=[self.route])

        # Atomic rollback on invalid item, max_tasks budget, or later route failure
        self.edit('set_loop', limits={'max_tasks': 4})
        self.edit('put_node', node_id='initialize', routes=[self.route, dict(self.route, id='bad_second', when={'path': 'outputs.fail'}, values={'experiments': [{}]})])
        self.start()
        before = self.store.get(self.id)
        with self.assertRaises(Invalid):
            self.tools.call('report_task', self.initial_report([{'batch': 2}, {}]))
        self.assertEqual(self.store.get(self.id), before)
        with self.assertRaises(Invalid):
            self.tools.call('report_task', self.initial_report([{'batch': 2}], outputs={'requests': [{'batch': 2}], 'fail': True}))
        self.assertEqual(self.store.get(self.id), before)

        # Conditional each route + candidate implementation override + custom lifecycle event detail
        matrix = template('agent')
        matrix['transitions'].append({'from': 'executing', 'event': 'proposal', 'to': 'executing'})
        self.edit('set_loop', limits={'max_tasks': 20})
        self.edit('set_implementation', node_id='initialize', kind='agent', lifecycle=matrix)
        each_route = dict(self.route, event='proposal', each='detail.requests', when={'path': 'item.enabled'},
                          values={'experiments': {'$': 'item.experiments'}},
                          steps={'evaluate': {'implementation': {'$': 'item.implementation'}}}, round='{item.name}')
        self.edit('put_node', node_id='initialize', routes=[each_route])
        self.start()
        prop = {'task_id': self.task_id, 'report_id': 'prop-1', 'event': 'proposal', 'detail': {'requests': [
            {'enabled': False},
            {'enabled': True, 'name': 'r-one', 'experiments': [{'batch': 2}], 'implementation': 'local'},
        ]}}
        res = self.tools.call('report_task', prop)
        self.assertEqual(res['routes'][0]['omitted_items'], [0])
        created_tasks = list(self.store.get(self.id)['tasks'].values())[1:]
        self.assertEqual({t['spec']['round'] for t in created_tasks}, {'r-one'})
        self.assertFalse(self.tools.call('report_task', dict(prop, report_id='unknown', event='unknown'))['accepted'])

    def test_event_timer_and_engine_error_route_fault_with_stale_guard(self):
        # Event & timer tasks share route expansion; bad event payload rolls back cleanly
        self.edit('put_node', node_id='wait', instructions='Wait', outputs=[{'name': 'requests', 'type': 'array'}], routes=[self.route])
        self.edit('set_implementation', node_id='wait', kind='event', event='experiment', wait={'key': 'exp'})
        self.edit('put_step', plan='listen', step='wait', node_id='wait', inputs={})
        self.edit('put_node', node_id='initialize', routes=[dict(self.route, plan='listen', values={})])
        self.start()
        self.tools.call('report_task', self.initial_report([]))
        self.tools.call('finish', {})
        self.engine.tick(self.id)
        wait_id = next(t['id'] for t in self.store.get(self.id)['tasks'].values() if t['spec']['node'] == 'wait')
        user = RunTools(self.store, self.id)
        user.call('send_event', {'event_id': 'bad', 'name': 'experiment', 'key': 'exp', 'payload': {'requests': [{'batch': 2}, {}]}})
        self.engine.tick(self.id)
        self.assertEqual(self.store.get(self.id)['tasks'][wait_id]['status'], 'waiting')
        user.call('send_event', {'event_id': 'good', 'name': 'experiment', 'key': 'exp', 'payload': {'requests': [{'batch': 2}]}})
        self.engine.tick(self.id)
        self.assertEqual((self.store.get(self.id)['tasks'][wait_id]['status'], len(self.store.get(self.id)['tasks'])), ('completed', 4))

        # Invalid process_error route becomes visible fault; stale report never expands routes
        self.edit('put_node', node_id='initialize', routes=[self.route])
        self.edit('put_node', node_id='evaluate', routes=[dict(self.route, event='process_error', values={'experiments': {'$': 'detail.missing'}})])
        self.edit('set_implementation', node_id='evaluate', implementation_id='local', command=[sys.executable, '-c', 'raise SystemExit(1)'])
        self.start()
        self.tools.call('report_task', self.initial_report([{'batch': 2}]))
        self.tools.call('finish', {})
        for _ in range(4):
            self.engine.tick(self.id)
            for f in list(self.engine.futures):
                f.result(timeout=5)
        run = self.store.get(self.id)
        failed = next(e for e in run['executions'] if e['node'] == 'evaluate')
        self.assertEqual(failed['status'], 'fault')
        self.assertIn('Route experiments', failed['error'])
        with self.assertRaises(Conflict), self.store.edit(self.id) as current:
            self.engine.timeline_runtime.report_in_run(current, self.engine.execution(current, failed['id']),
                                                        {'event': 'process_error', 'report_id': 'stale', 'detail': {'missing': [{'batch': 9}]}},
                                                        'engine', stale=True)


class MachineIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)

    def comm(self, name):
        return comm_service(Store(self.root / f'{name}.db'))

    @staticmethod
    def copy_database(src, dst):
        a, b = sqlite3.connect(src), sqlite3.connect(dst)
        try:
            a.backup(b)
        finally:
            a.close()
            b.close()

    def test_lazy_creation_registration_discovery_rename_move_and_public_directory(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            identities = list(pool.map(lambda _: MachineIdentity().read(), range(4)))
        self.assertTrue(all(v == identities[0] for v in identities))
        self.assertRegex(identities[0]['machine_id'], r'^machine-[0-9a-f]{32}$')

        first, second, missing = self.comm('first'), self.comm('second'), self.comm('missing')
        profile = {'name': 'Research', 'description': 'Read papers', 'enabled': False,
                   'implementation': {'kind': 'agent', 'command': ['codex', '--secret', 'DO-NOT-EXPOSE'], 'cwd': str(self.root)}}
        first.config('agent', agent_id='research', agent=profile)
        second.config('agent', agent_id='research', agent=profile)
        Path(missing.store.filename).unlink()

        res = PlatformTools(second.store).call('communication', {'action': 'workspace', 'registered_agents': True})
        self.assertEqual(len(res['registered_agents']), 2)
        self.assertEqual(len(res['unavailable_workspaces']), 1)
        self.assertNotIn('DO-NOT-EXPOSE', json.dumps(res))
        self.assertEqual(author_context(first.store, None, {})['self']['machine_id'], identities[0]['machine_id'])

        # Rename, restart, DB move, and public member fields without identity path leak
        orig = first.self_info()
        first.config('identity', name='Research host')
        moved = self.root / 'moved.db'
        Path(first.store.filename).rename(moved)
        with patch('socket.gethostname', return_value='renamed-os-host'):
            moved_comm = Communication(Store(moved))
        self.assertFalse(moved_comm.identity_conflict)
        self.assertEqual((moved_comm.self_info()['machine_name'], moved_comm.self_info()['workspace_id']), ('Research host', orig['workspace_id']))

        gid = next(iter(moved_comm.config('team', link=str(self.root / 'nas'), create=True)['configuration']['groups']))
        second.config('team', link=str(self.root / 'nas'))
        second.config('agent', agent_id='helper', task_confirmed=True, agent={
            'name': 'Helper', 'description': 'Test help', 'groups': [gid],
            'implementation': {'kind': 'agent', 'command': [sys.executable, '-c', 'pass']},
        })
        second.scan()
        moved_comm.scan()
        member = next(m for m in moved_comm.directory(gid)['agents'] if m['id'] == 'helper')
        self.assertEqual((member['machine_id'], member['instance_id']), (second.self_info()['machine_id'], second.self_info()['workspace_id']))
        self.assertNotIn(str(self.root / 'identity'), json.dumps(moved_comm.directory()))

    def test_copied_database_conflict_and_explicit_fork_read_only_protection(self):
        a = self.comm('a')
        tools = PlatformTools(a.store)
        draft = seeded_draft(tools, {'name': 'Original'})
        draft = tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'], 'handbook': 'Init.'})
        key = tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']})['key']
        started = runtime_run(a.store, {'key': key, 'title': 'Original work', 'authorization': 'Init'})
        original = a.store.get(started['run_id'])

        # Enqueue an archive entry on A to ensure same-machine copy never drains A's archive journal
        gid = next(iter(a.config('team', link=str(self.root / 'nas'), create=True)['configuration']['groups']))
        team_connect(a.settings()['groups'][gid]).put('members/receiver.json', {
            'instance_id': 'receiver', 'revision': 1, 'updated_at': 0,
            'agents': [{'id': 'missing', 'instance_id': 'receiver', 'name': 'Receiver', 'enabled': True, 'description': 'Test'}],
        })
        a.last_scan = 0
        a.scan()
        req = a.request({'location': 'group', 'group_id': gid, 'agent_id': 'missing', 'instance_id': 'receiver', 'message': 'Pending'})
        a.last_scan = 0
        a.scan()
        pub_file = next((self.root / 'nas/agents/messages/receiver').glob('*.json'))
        a.control(req['request']['id'], 'cancel')
        with a.transaction() as db:
            archive_enqueue(db, json.loads(pub_file.read_text()))

        # 1) Same-machine copy conflicts without changing machine_id and never drains source archive queue
        same_copy = self.root / 'same-copy.db'
        self.copy_database(a.store.filename, same_copy)
        b_same = Communication(Store(same_copy))
        self.assertTrue(b_same.identity_conflict)
        with self.assertRaises(Conflict):
            b_same.request({'location': 'local', 'message': 'blocked'})
        with self.assertRaises(Invalid):
            b_same.config('identity', name='', regenerate=True)
        self.assertTrue(b_same.identity_conflict)
        b_same.config('identity', name=a.self_info()['machine_name'], regenerate=True)
        self.assertNotEqual(b_same.self_info()['workspace_id'], a.self_info()['workspace_id'])
        b_same.scan()
        self.assertTrue(pub_file.exists())

        # 2) Other-machine copy locks copied runs as identity_read_only after regenerate=True while allowing new runs
        other_copy = self.root / 'other-copy.db'
        self.copy_database(a.store.filename, other_copy)
        with patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'other-machine')}):
            engine = Engine(Store(other_copy))
        self.addCleanup(engine.close)
        self.assertTrue(engine.communication.identity_conflict)
        engine.recover()
        engine.communication.config('identity', name='Second host', regenerate=True)
        copied_run = engine.store.get(original['id'])
        self.assertTrue(copied_run['identity_read_only'])
        with self.assertRaises(Conflict), engine.store.edit(original['id']):
            pass
        new_run = runtime_run(engine.store, {'key': key, 'title': 'New work', 'authorization': 'Init'})
        self.assertNotIn('identity_read_only', engine.store.get(new_run['run_id']))


if __name__ == '__main__':
    unittest.main()
