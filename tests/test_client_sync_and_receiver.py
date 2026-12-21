"""Tests for workspace_id routing rebind, personal agent_executor, HTTP receiver callbacks, platform_skill sync, and wheel upgrade."""
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
import venv
import zipfile

from loop_anything.capabilities import LOADED_BUILD, VERSION
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.skill_bundle import build_wheel, bundle, install_skills
from loop_anything.runtime.agent_prompt import process_prompt, receiver_context
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.executor_client import RECEIVER_REVISION, Receiver
from loop_anything.runtime.executor_resources import materialize, platform_skill_bundle, snapshot
from loop_anything.runtime.executors import MIN_RECEIVER_REVISION, RemotePending, run as remote_run
from loop_anything.runtime.local_tasks import TaskRegistry
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / 'skills/loop-anything-platform/scripts/call.py'


class SpaceAgentExecutorAndRoutingRebindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spaces_file = self.root / 'config/spaces.json'
        self.profile_file = self.root / 'config/profile.json'
        self.identity_dir = self.root / 'identity'
        self.env_vars = {
            'LOOP_ANYTHING_SPACES': str(self.spaces_file),
            'LOOP_ANYTHING_PROFILE': str(self.profile_file),
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.identity_dir),
            'LOOP_ANYTHING_WORK': '',
        }
        env = patch.dict(os.environ, self.env_vars)
        env.start()
        self.addCleanup(env.stop)
        self.spaces = module('spaces')
        self.routing = module('routing')
        self.call_mod = module('call')

    def test_spaces_agent_executor_validation_and_start_run_auto_injection(self):
        self.assertEqual(self.spaces.read()['agent_executor'], '')
        for bad in ('bad space', '../escape', 'exec@host', 'a' * 101, 123):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.spaces.configure({'agent_executor': bad})

        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.spaces.main([
                '--local-url', 'http://127.0.0.1:8767',
                '--team-url', 'https://team.example',
                '--agent-executor', 'macbook_exec-01',
            ])
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed['agent_executor'], 'macbook_exec-01')
        self.assertEqual(self.spaces.read()['agent_executor'], 'macbook_exec-01')

        captured = []

        def fake_fetch(url, data=None, **kwargs):
            packet = json.loads(data)
            captured.append((url, packet))
            ws = 'ws-local' if '127.0.0.1' in url else ('ws-team' if 'team.example' in url else 'ws-other')
            return {'ok': True, 'run_id': 'run-1', 'timeline_id': 'tl-1', 'workspace_id': ws}

        def run_call(tool, args_dict, flags=()):
            argv = ['call.py', tool, '--arguments', json.dumps(args_dict), *flags]
            with patch.object(sys, 'argv', argv), patch.object(self.call_mod, 'fetch', side_effect=fake_fetch), \
                 patch('sys.stdout', new_callable=io.StringIO) as stdout, patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as exited:
                    self.call_mod.main()
                self.assertEqual(exited.exception.code, 0, stdout.getvalue())
            return json.loads(stdout.getvalue())

        # Targeting team_url injects personal agent_executor.
        run_call('start_run', {'key': 'demo-loop', 'request_id': 'req-1'})
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], 'macbook_exec-01')

        # Explicit --request-id retry of start_run reuses the saved injected agent_executor without mismatch!
        run_call('start_run', {'key': 'demo-loop', 'request_id': 'req-idem'}, ['--request-id', 'transport-retry-1'])
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], 'macbook_exec-01')
        run_call('start_run', {'key': 'demo-loop', 'request_id': 'req-idem'}, ['--request-id', 'transport-retry-1'])
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], 'macbook_exec-01')
        # Changing arguments on the same --request-id is still rejected!
        bad_retry = ['call.py', 'start_run', '--request-id', 'transport-retry-1', '--arguments', json.dumps({'key': 'demo-loop', 'request_id': 'req-different'})]
        with patch.object(sys, 'argv', bad_retry), patch.object(self.call_mod, 'fetch', side_effect=fake_fetch), \
             patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as bad_exit:
                self.call_mod.main()
            self.assertNotEqual(bad_exit.exception.code, 0)

        # Targeting local space or another explicit URL MUST NOT inject personal team agent_executor!
        run_call('start_run', {'key': 'local-loop', 'request_id': 'req-local'}, ['--space', 'local'])
        self.assertNotIn('agent_executor', captured[-1][1]['arguments'])
        run_call('start_run', {'key': 'other-loop', 'request_id': 'req-other'}, ['--url', 'https://other.example'])
        self.assertNotIn('agent_executor', captured[-1][1]['arguments'])

        # Explicit agent_executor (including "" or another ID) on team_url is never overwritten.
        run_call('start_run', {'key': 'demo-loop', 'request_id': 'req-2', 'agent_executor': ''})
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], '')
        run_call('start_run', {'key': 'demo-loop', 'request_id': 'req-3', 'agent_executor': 'cluster-exec'})
        self.assertEqual(captured[-1][1]['arguments']['agent_executor'], 'cluster-exec')

        # Clearing with "" stops auto-injection.
        with patch('sys.stdout', new_callable=io.StringIO):
            self.spaces.main(['--agent-executor', ''])
        self.assertEqual(self.spaces.read()['agent_executor'], '')
        run_call('start_run', {'key': 'demo-loop', 'request_id': 'req-4'})
        self.assertNotIn('agent_executor', captured[-1][1]['arguments'])

    def test_routing_rebinds_url_for_same_workspace_and_blocks_different_workspace(self):
        # Create team workspace with NAS mailbox, plus an unrelated workspace.
        team_store = Store(self.root / 'team/platform.sqlite3')
        team_store.hosting_team = True
        team_engine = Engine(team_store)
        self.addCleanup(team_engine.close)
        team_box = ToolMailbox(team_store, self.root / 'team-nas', team_engine)
        team_ws = team_engine.communication.settings()['instance_id']
        nas_url = 'nas://' + str(team_box.root)

        other_store = Store(self.root / 'other/platform.sqlite3')
        other_store.hosting_team = True
        other_engine = Engine(other_store)
        self.addCleanup(other_engine.close)
        other_box = ToolMailbox(other_store, self.root / 'other-nas', other_engine)
        other_ws = other_engine.communication.settings()['instance_id']
        other_nas_url = 'nas://' + str(other_box.root)
        self.assertNotEqual(team_ws, other_ws)

        # 1. Start on old Devbox HTTPS URL; create timeline-migrated.
        old_url = 'https://old-devbox.example.org'
        new_url = 'https://new-devbox.example.org'
        self.spaces.configure({'team_url': old_url, 'default_space': 'team'})

        endpoints = {
            old_url: (team_store, team_ws),
        }

        def fake_fetch(url, data=None, **kwargs):
            if url.startswith('nas:'):
                res = module('platform_transport').fetch(url, data=data, wait=0)
                if res.get('pending'):
                    box = team_box if url.startswith(nas_url) else other_box
                    box.tick()
                    res = module('platform_transport').result(url.rsplit('/api/', 1)[0], res['request_id'])
                    res.setdefault('workspace_id', team_ws if box is team_box else other_ws)
                return res
            base = url.rsplit('/api/', 1)[0]
            if base not in endpoints:
                return {'ok': False, 'transport_error': True, 'error': 'host unreachable'}
            store, ws = endpoints[base]
            if data is None:
                return {'ok': True, 'workspace_id': ws, 'tools': PlatformTools(store).definitions()}
            packet = json.loads(data)
            if packet.get('expected_workspace') is not None and packet['expected_workspace'] != ws:
                return {'ok': False, 'error': {'code': 'conflict', 'message': 'Request belongs to another platform workspace'}}
            reply = PlatformTools(store).respond(packet['tool'], packet.get('arguments', {}))
            reply['workspace_id'] = ws
            return reply

        def fake_urlopen(req, timeout=None):
            req_url = req.full_url if hasattr(req, 'full_url') else str(req)
            base = req_url.rsplit('/api/', 1)[0]
            if base not in endpoints:
                from urllib.error import URLError
                raise URLError('host unreachable')
            store, ws = endpoints[base]
            body = json.dumps({'ok': True, 'workspace_id': ws, 'tools': PlatformTools(store).definitions()}).encode('utf-8')
            resp = io.BytesIO(body)
            resp.__enter__ = lambda: resp
            resp.__exit__ = lambda *a: None
            return resp

        def invoke(tool, args_dict=None, flags=(), expect_ok=True):
            argv = ['call.py', tool, '--arguments', json.dumps(args_dict or {}), *flags]
            with patch.object(sys, 'argv', argv), patch.object(self.call_mod, 'fetch', side_effect=fake_fetch), \
                 patch('urllib.request.urlopen', side_effect=fake_urlopen), \
                 patch('sys.stdout', new_callable=io.StringIO) as stdout, patch('sys.stderr', new_callable=io.StringIO) as stderr:
                with self.assertRaises(SystemExit) as exited:
                    self.call_mod.main()
                if expect_ok:
                    self.assertEqual(exited.exception.code, 0, stderr.getvalue() + stdout.getvalue())
                    return json.loads(stdout.getvalue())
                self.assertNotEqual(exited.exception.code, 0, stdout.getvalue())
                return stderr.getvalue() + stdout.getvalue()

        created = invoke('manage_timeline', {'action': 'create', 'title': 'Devbox migration'})
        tl_id = created['timeline']['id']
        work_id = created['work_id']

        # 2. Switch spaces --team-url to NAS URL of the SAME workspace -> spaces.configure probes team.json and rebinds works.url immediately!
        self.spaces.configure({'team_url': nas_url})
        ledger = self.routing.Ledger()
        try:
            self.assertEqual(ledger.get(work_id)['url'], nas_url)
        finally:
            ledger.close()
        via_nas = invoke('read_timeline', {'timeline_id': tl_id})
        self.assertEqual(via_nas['platform_url'], nas_url)
        self.assertEqual(via_nas['timeline']['id'], tl_id)

        # 3. Devbox migrates to new_url while offline at configure time:
        # While new_url is still offline (workspace_id cannot be verified), explicit override refuses to guess/rebind!
        self.spaces.configure({'team_url': new_url})
        endpoints.pop(old_url, None)
        unverified_err = invoke('read_timeline', {'timeline_id': tl_id}, ['--space', 'team'], expect_ok=False)
        self.assertIn('original platform', unverified_err)

        # Once new_url comes online and probes as team_ws, runtime fallback verifies workspace_id and rebinds works.url!
        endpoints[new_url] = (team_store, team_ws)
        via_new_http = invoke('read_timeline', {'timeline_id': tl_id}, ['--space', 'team'])
        self.assertEqual(via_new_http['platform_url'], new_url)
        ledger = self.routing.Ledger()
        try:
            self.assertEqual(ledger.get(work_id)['url'], new_url)
        finally:
            ledger.close()

        # Also test no-flag invocation when old URL is gone and new URL comes online after offline spaces.configure.
        newer_url = 'https://newer-devbox.example.org'
        self.spaces.configure({'team_url': newer_url})
        endpoints.pop(new_url, None)
        endpoints[newer_url] = (team_store, team_ws)
        via_default = invoke('read_timeline', {'timeline_id': tl_id})
        self.assertEqual(via_default['platform_url'], newer_url)
        ledger = self.routing.Ledger()
        try:
            self.assertEqual(ledger.get(work_id)['url'], newer_url)
        finally:
            ledger.close()

        # 4. Different workspace_id MUST be rejected both via explicit --url and after changing team_url!
        err = invoke('read_timeline', {'timeline_id': tl_id}, ['--url', other_nas_url], expect_ok=False)
        self.assertTrue('original platform' in err or 'another platform workspace' in err, err)
        other_http = 'https://other-team.example.org'
        endpoints[other_http] = (other_store, other_ws)
        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.spaces.configure({'team_url': other_http})
        err2 = invoke('read_timeline', {'timeline_id': tl_id}, ['--space', 'team'], expect_ok=False)
        self.assertTrue('original platform' in err2 or 'another platform workspace' in err2, err2)
        ledger = self.routing.Ledger()
        try:
            # Failed cross-workspace attempt must NOT overwrite the recorded URL!
            self.assertEqual(ledger.get(work_id)['url'], newer_url)
        finally:
            ledger.close()


class HttpReceiverAndHandshakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(
            os.environ,
            LOOP_ANYTHING_SPACES=str(self.root / 'spaces.json'),
            LOOP_ANYTHING_IDENTITY_DIR=str(self.root / 'identity'),
            LOOP_ANYTHING_WORK='',
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_receiver_context_rewrites_http_urls_and_platform_skill_helpers(self):
        skill_cache = materialize(platform_skill_bundle(), self.root / 'cached-skill')
        raw = {
            'platform_url': 'nas:///mnt/cluster/team#communication/req-42/tok-secret',
            'execution_url': 'nas:///mnt/cluster/team',
            'platform_client': '/server/skills/loop-anything-platform/scripts/call.py',
            'report_client': '/server/skills/loop-anything-platform/scripts/report.py',
            'client': '/server/skills/loop-anything-platform/scripts/communication.py',
            'dispatch_script': '/server/skills/loop-anything-platform/scripts/dispatch.py',
            'platform_guide': '/server/skills/loop-anything-platform/references/communication.md',
            'context': {
                'platform_url': 'http://127.0.0.1:8767/communication/req-42/tok-secret',
                'execution_url': None,
            },
        }
        rewritten = receiver_context(
            raw,
            server_url='https://gateway.team.example/',
            platform_skill_root=skill_cache,
        )
        self.assertEqual(
            rewritten['platform_url'],
            'https://gateway.team.example/communication/req-42/tok-secret',
        )
        self.assertEqual(rewritten['execution_url'], 'https://gateway.team.example')
        self.assertEqual(
            rewritten['context']['platform_url'],
            'https://gateway.team.example/communication/req-42/tok-secret',
        )
        self.assertEqual(rewritten['context']['execution_url'], 'https://gateway.team.example')
        self.assertEqual(rewritten['platform_client'], str(skill_cache / 'scripts/call.py'))
        self.assertEqual(rewritten['report_client'], str(skill_cache / 'scripts/report.py'))
        self.assertEqual(rewritten['client'], str(skill_cache / 'scripts/communication.py'))
        self.assertEqual(rewritten['dispatch_script'], str(skill_cache / 'scripts/dispatch.py'))
        self.assertEqual(rewritten['platform_guide'], str(skill_cache / 'references/communication.md'))
        self.assertTrue(Path(rewritten['platform_guide']).is_file())

        # Missing guide in cache never rewrites to a non-existent cached path.
        missing_guide = receiver_context(
            {'platform_guide': '/custom/references/nonexistent-guide.md'},
            platform_skill_root=skill_cache,
        )
        self.assertEqual(missing_guide['platform_guide'], '/custom/references/nonexistent-guide.md')

        # Unscoped NAS platform_url rewrites cleanly to server_url base.
        unscoped = receiver_context({'platform_url': 'nas:///mnt/cluster/team'}, server_url='https://devbox.example/')
        self.assertEqual(unscoped['platform_url'], 'https://devbox.example')

    def test_platform_skill_bundle_excludes_vendor_and_caches_once_per_build(self):
        pkg = platform_skill_bundle()
        self.assertEqual(pkg['key'], 'platform-skill-' + LOADED_BUILD)
        paths = {f['path'] for f in pkg['files']}
        self.assertIn('SKILL.md', paths)
        self.assertIn('scripts/call.py', paths)
        self.assertIn('scripts/report.py', paths)
        self.assertEqual({p for p in paths if p.startswith('references/')},
                         {'references/run.md', 'references/scoped-entry.md', 'references/communication.md'})
        self.assertFalse(any(p.startswith('scripts/vendor/') for p in paths))

        cache_dir = self.root / 'platform_skills'
        first = materialize(pkg, cache_dir)
        second = materialize(pkg, cache_dir)
        self.assertEqual(first, second)
        self.assertEqual(len([p for p in cache_dir.iterdir() if p.is_dir()]), 1)
        self.assertTrue((first / 'scripts/call.py').is_file())

    def test_accept_kinds_and_receiver_revision_handshake(self):
        reg = TaskRegistry(self.root / 'schedules')
        for bad_kinds in ([], ['gpu'], ['agent', 1]):
            with self.assertRaises(ValueError):
                reg.register({'name': 'Bad', 'every': 5, 'receiver': {'server': 'https://team.example', 'accept_kinds': bad_kinds}})
        saved = reg.register({
            'name': 'Laptop agent receiver',
            'every': 5,
            'receiver': {'server': 'https://team.example', 'accept_kinds': ['agent', 'external', 'agent']},
        })
        self.assertEqual(saved['definition']['receiver']['accept_kinds'], ['agent', 'external'])

        store = Store(self.root / 'server.sqlite3')
        engine = Engine(store)
        self.addCleanup(engine.close)

        receiver = Receiver({'server': 'https://team.example', 'name': 'Laptop', 'accept_kinds': ['agent', 'agent']},
                            self.root / 'laptop-receiver')
        self.addCleanup(receiver.close)
        meta = receiver.metadata()
        self.assertEqual(meta['receiver_revision'], RECEIVER_REVISION)
        self.assertEqual(meta['accept_kinds'], ['agent'])

        # Register laptop executor that only accepts agent tasks.
        poll_ok = engine.executors.poll(meta)
        self.assertFalse(poll_ok.get('upgrade_required', False))
        listed = next(item for item in engine.executors.list() if item['id'] == receiver.ident)
        self.assertEqual(listed['accept_kinds'], ['agent'])
        self.assertFalse(listed['upgrade_required'])

        # Dispatching command task to agent-only executor must raise clear Invalid error.
        with self.assertRaisesRegex(Invalid, rf'Executor {re.escape(receiver.ident)} only accepts agent tasks \(got command\)'):
            remote_run(engine, {'kind': 'command', 'executor': receiver.ident}, [sys.executable, '-c', 'pass'], '', 5, None, engine.stopping, None, 'cmd-rejected', {})

        # Dispatching agent task succeeds (queues and raises RemotePending).
        with self.assertRaises(RemotePending):
            remote_run(engine, {'kind': 'agent', 'executor': receiver.ident}, [sys.executable, '-c', 'pass'], '', 5, None, engine.stopping, None, 'agent-accepted', {})

        # Old receiver with receiver_revision < MIN_RECEIVER_REVISION gets upgrade_required and no jobs.
        old_meta = dict(meta, receiver_revision=MIN_RECEIVER_REVISION - 1)
        outdated_poll = engine.executors.poll(old_meta)
        self.assertEqual(outdated_poll, {
            'jobs': [],
            'controls': {},
            'upgrade_required': True,
            'min_receiver_revision': MIN_RECEIVER_REVISION,
        })
        self.assertTrue(next(item for item in engine.executors.list() if item['id'] == receiver.ident)['upgrade_required'])

        # Missing receiver_revision (pre-upgrade receiver) defaults to 0 -> upgrade_required=True and receives NO jobs!
        legacy_poll = engine.executors.poll({k: v for k, v in meta.items() if k != 'receiver_revision'})
        self.assertEqual(legacy_poll, {
            'jobs': [],
            'controls': {},
            'upgrade_required': True,
            'min_receiver_revision': MIN_RECEIVER_REVISION,
        })
        listed_legacy = next(item for item in engine.executors.list() if item['id'] == receiver.ident)
        self.assertEqual(listed_legacy['receiver_revision'], 0)
        self.assertTrue(listed_legacy['upgrade_required'])

        # Upgraded poll (receiver_revision >= MIN_RECEIVER_REVISION) clears upgrade_required and delivers the queued job!
        upgraded_poll = engine.executors.poll(meta)
        self.assertFalse(upgraded_poll.get('upgrade_required', False))
        self.assertEqual([j['id'] for j in upgraded_poll['jobs']], ['agent-accepted'])

    def test_http_receiver_runs_agent_with_rewritten_url_and_synced_helpers_against_nas_team_server(self):
        # End-to-end over real HTTP server + NAS --team-dir without --public-url!
        team_db = self.root / 'central/team.sqlite3'
        nas_dir = self.root / 'central/nas-mailbox'
        server_log = self.root / 'central/server.log'
        server_log.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        with server_log.open('w') as log_out:
            server_proc = subprocess.Popen(
                [sys.executable, '-m', 'loop_anything', '--db', str(team_db), 'serve',
                 '--port', '0', '--space', 'team', '--team-dir', str(nas_dir), '--allow-sleep'],
                cwd=ROOT, env=env, stdout=log_out, stderr=log_out,
            )
            try:
                http_url = None
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    match = re.search(r'Health check: (http://127\.0\.0\.1:\d+)/api/health', server_log.read_text())
                    if match:
                        http_url = match.group(1)
                        break
                    self.assertIsNone(server_proc.poll(), server_log.read_text())
                    time.sleep(0.05)
                self.assertIsNotNone(http_url, server_log.read_text())

                receiver = Receiver({'server': http_url, 'name': 'LocalMac', 'accept_kinds': ['agent']},
                                    self.root / 'mac-receiver')
                self.addCleanup(receiver.close)
                receiver.tick()

                def api_tool(tool, arguments):
                    req = Request(
                        http_url + '/api/tools',
                        data=json.dumps({'tool': tool, 'arguments': arguments}).encode('utf-8'),
                        headers={'Content-Type': 'application/json'},
                    )
                    with urlopen(req, timeout=10) as resp:
                        return json.load(resp)

                execs = api_tool('executors', {'action': 'list'})['executors']
                found = next(e for e in execs if e['id'] == receiver.ident)
                self.assertEqual(found['accept_kinds'], ['agent'])
                self.assertEqual(found['receiver_revision'], RECEIVER_REVISION)
                self.assertFalse(found['upgrade_required'])

                # Install a Loop with an unbound agent node, then start_run with agent_executor=receiver.ident!
                from loop_anything.packaging.packages import make_archive
                agent_record_file = self.root / 'observed_context.json'
                agent_code = (
                    'import json, subprocess, sys\n'
                    'from pathlib import Path\n'
                    'ctx = json.loads(sys.stdin.read().rsplit("Run context:\\n", 1)[1])\n'
                    f'Path({str(agent_record_file)!r}).write_text(json.dumps({{"platform_url": ctx["platform_url"], "platform_client": ctx["platform_client"]}}))\n'
                    'def call_tool(name, payload):\n'
                    '    r = subprocess.run([sys.executable, ctx["platform_client"], name, "--arguments", json.dumps(payload)], capture_output=True, text=True)\n'
                    '    assert r.returncode == 0, r.stderr + r.stdout\n'
                    '    return json.loads(r.stdout)\n'
                    'call_tool("report_task", {"report_id": "done-1", "event": "completed", "envelope": {"settings": {"objective": "HTTP remote agent", "completion_rule": {"op": "eq", "args": [{"path": "active_tasks"}, 0]}}, "outputs": {"answer": "from-local-mac"}}})\n'
                    'call_tool("finish", {})\n'
                )
                bp = {
                    'schema_version': 2, 'id': 'central-loop-local-agent', 'name': 'CentralLoopLocalAgent',
                    'version': '1', 'entry': 'initialize',
                    'seed': {'id': 'initialize', 'node': 'initialize', 'inputs': {}, 'outputs': {'answer': {'id': 'answer'}}},
                    'handbook': {'instructions': 'Report answer via platform_client.'},
                    'defaults': {}, 'records': {'answer_rec': {'type': 'string'}},
                    'nodes': {
                        'initialize': {
                            'label': 'Init', 'instructions': 'Produce answer.',
                            'inputs': {}, 'outputs': {'answer': {'record_type': 'answer_rec'}},
                        },
                    },
                    'plans': {},
                }
                impl = {
                    'initialize': {
                        'options': {'default': {'kind': 'agent', 'command': [sys.executable, '-c', agent_code]}},
                        'default': 'default',
                    },
                }
                pkg_bytes = make_archive({'loop_definition': bp, 'implementations': impl}, {})
                install_req = Request(
                    http_url + '/api/packages/install',
                    data=json.dumps({'base64': base64.b64encode(pkg_bytes).decode('ascii')}).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                )
                with urlopen(install_req, timeout=10) as resp:
                    installed_loop = json.load(resp)
                started = api_tool('start_run', {
                    'key': installed_loop['key'], 'title': 'HTTP Receiver Run',
                    'request_id': 'start-http-recv', 'agent_executor': receiver.ident,
                })
                run_id = started['run_id']

                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    receiver.tick()
                    snap = api_tool('read_run', {'run_id': run_id})
                    if snap.get('status') in ('completed', 'terminated') or any(t['status'] == 'fault' for t in snap.get('tasks', [])):
                        break
                    time.sleep(0.05)

                snap = api_tool('read_run', {'run_id': run_id})
                self.assertEqual(snap.get('status'), 'completed', snap)
                observed = json.loads(agent_record_file.read_text(encoding='utf-8'))
                # Server had nas:// platform_url because --team-dir was active without --public-url; HTTP Receiver rewrote it to http_url!
                self.assertEqual(observed['platform_url'], http_url)
                self.assertTrue(Path(observed['platform_client']).is_relative_to(receiver.root / 'platform_skills'))
                self.assertTrue(Path(observed['platform_client']).is_file())
            finally:
                server_proc.terminate()
                try:
                    server_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server_proc.kill()
                    server_proc.wait(timeout=5)


class SkillSyncWheelPackageAndInstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spaces_file = self.root / 'config/spaces.json'
        self.profile_file = self.root / 'config/profile.json'
        self.identity_dir = self.root / 'identity'
        self.env_vars = {
            'LOOP_ANYTHING_SPACES': str(self.spaces_file),
            'LOOP_ANYTHING_PROFILE': str(self.profile_file),
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.identity_dir),
            'LOOP_ANYTHING_WORK': '',
        }
        env = patch.dict(os.environ, self.env_vars)
        env.start()
        self.addCleanup(env.stop)

    def test_bundle_none_has_build_stamp_without_hardcoded_url_and_wheel_is_pip_installable(self):
        raw_skill = bundle(None)
        with zipfile.ZipFile(io.BytesIO(raw_skill)) as zf:
            names = set(zf.namelist())
            self.assertIn('platform/loop-anything-platform/SKILL.md', names)
            self.assertIn('platform/loop-anything-platform/.platform-build.json', names)
            self.assertNotIn('platform/loop-anything-platform/platform-source.json', names)
            stamp = json.loads(zf.read('platform/loop-anything-platform/.platform-build.json'))
            self.assertEqual(stamp, {'version': VERSION, 'build': LOADED_BUILD})

        wheel_name, wheel_bytes = build_wheel()
        self.assertEqual(wheel_name, f'loop_anything-{VERSION}-py3-none-any.whl')
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as zf:
            self.assertIsNone(zf.testzip())
            names = set(zf.namelist())
            dist_info = f'loop_anything-{VERSION}.dist-info'
            data_skill = f'loop_anything-{VERSION}.data/data/share/loop-anything/skills/loop-anything-platform'
            self.assertIn('loop_anything/__main__.py', names)
            self.assertIn(f'{data_skill}/SKILL.md', names)
            self.assertIn(f'{data_skill}/scripts/call.py', names)
            self.assertIn(f'{data_skill}/.platform-build.json', names)
            for req in ('METADATA', 'WHEEL', 'entry_points.txt', 'RECORD'):
                self.assertIn(f'{dist_info}/{req}', names)
            # Verify every RECORD sha256 & byte count per PEP 427.
            record_rows = list(csv.reader(io.StringIO(zf.read(f'{dist_info}/RECORD').decode('utf-8'))))
            recorded_files = set()
            for arcname, hash_spec, size_str in record_rows:
                recorded_files.add(arcname)
                if arcname == f'{dist_info}/RECORD':
                    self.assertEqual((hash_spec, size_str), ('', ''))
                    continue
                payload = zf.read(arcname)
                expected_hash = 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b'=').decode('ascii')
                self.assertEqual(hash_spec, expected_hash, arcname)
                self.assertEqual(int(size_str), len(payload), arcname)
            self.assertEqual(recorded_files, names)

        # Actually install the dynamically generated wheel into a fresh venv using pip install --no-deps!
        venv_dir = self.root / 'wheel-venv'
        venv.EnvBuilder(with_pip=True).create(venv_dir)
        vpy = venv_dir / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')
        wheel_path = self.root / wheel_name
        wheel_path.write_bytes(wheel_bytes)
        pip_res = subprocess.run(
            [str(vpy), '-m', 'pip', '--disable-pip-version-check', 'install', '--no-deps', str(wheel_path)],
            capture_output=True, text=True,
        )
        self.assertEqual(pip_res.returncode, 0, pip_res.stderr + pip_res.stdout)
        verify_res = subprocess.run(
            [
                str(vpy), '-I', '-c',
                'import json, sys; from pathlib import Path; '
                'from loop_anything.paths import platform_skill_directory; '
                'd = platform_skill_directory(); '
                'assert Path(d).is_relative_to(Path(sys.prefix)), d; '
                'assert (d / "SKILL.md").is_file(); '
                'assert (d / "scripts/call.py").is_file(); '
                'print(json.loads((d / ".platform-build.json").read_text())["version"])',
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(verify_res.returncode, 0, verify_res.stderr + verify_res.stdout)
        self.assertEqual(verify_res.stdout.strip(), VERSION)
        cli_entry = venv_dir / ('Scripts/loop-anything.exe' if sys.platform == 'win32' else 'bin/loop-anything')
        help_res = subprocess.run([str(cli_entry), '--help'], capture_output=True, text=True)
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn('upgrade', help_res.stdout)

    def test_call_sync_build_notice_and_cli_upgrade_over_http_and_nas(self):
        team_db = self.root / 'server/team.sqlite3'
        nas_dir = self.root / 'server/nas'
        server_log = self.root / 'server/server.log'
        server_log.parent.mkdir(parents=True, exist_ok=True)
        sub_env = dict(os.environ, **self.env_vars, PYTHONPATH=str(ROOT))
        with server_log.open('w') as log_out:
            server_proc = subprocess.Popen(
                [sys.executable, '-m', 'loop_anything', '--db', str(team_db), 'serve',
                 '--port', '0', '--space', 'team', '--team-dir', str(nas_dir), '--allow-sleep'],
                cwd=ROOT, env=sub_env, stdout=log_out, stderr=log_out,
            )
            try:
                http_url = None
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    match = re.search(r'Health check: (http://127\.0\.0\.1:\d+)/api/health', server_log.read_text())
                    if match:
                        http_url = match.group(1)
                        break
                    self.assertIsNone(server_proc.poll(), server_log.read_text())
                    time.sleep(0.05)
                self.assertIsNotNone(http_url, server_log.read_text())
                nas_url = 'nas://' + str(nas_dir)

                # Configure personal spaces and profile, then install local Skill copy.
                module('spaces').configure({'team_url': http_url, 'default_space': 'team', 'agent_executor': 'my-mac'})
                self.profile_file.write_text(json.dumps({'user_name': 'Alice'}), encoding='utf-8')
                spaces_before = self.spaces_file.read_bytes()
                profile_before = self.profile_file.read_bytes()

                skill_parent = self.root / 'agent-skills'
                install_skills(bundle(None), skill_parent)
                skill_dir = skill_parent / 'loop-anything-platform'
                installed_call = skill_dir / 'scripts/call.py'

                # Simulate outdated local Skill stamp + marker file to verify stderr notice & backup.
                (skill_dir / '.platform-build.json').write_text(json.dumps({'version': '0.0.1', 'build': 'outdated0000'}), encoding='utf-8')
                (skill_dir / 'old-marker.txt').write_text('previous-skill-version', encoding='utf-8')

                check_res = subprocess.run(
                    [sys.executable, str(installed_call), 'list_loops'],
                    env=sub_env, capture_output=True, text=True,
                )
                self.assertEqual(check_res.returncode, 0, check_res.stderr + check_res.stdout)
                self.assertTrue(json.loads(check_res.stdout)['ok'])
                self.assertIn(f'Notice: platform updated on server (build {LOADED_BUILD}); run "python3 ', check_res.stderr)
                self.assertIn(' sync" to update local Skill.', check_res.stderr)

                # Sync over HTTP.
                sync_http = subprocess.run(
                    [sys.executable, str(installed_call), 'sync'],
                    env=sub_env, capture_output=True, text=True,
                )
                self.assertEqual(sync_http.returncode, 0, sync_http.stderr + sync_http.stdout)
                sync_payload = json.loads(sync_http.stdout)
                self.assertEqual(sync_payload['ok'], True)
                self.assertEqual(sync_payload['synced_build'], LOADED_BUILD)
                self.assertEqual(Path(sync_payload['path']).resolve(), skill_dir.resolve())
                # Backup is stored alongside personal spaces config, NEVER inside Agent skills directory!
                self.assertTrue((self.spaces_file.parent / 'skill-backup/old-marker.txt').is_file())
                self.assertEqual([p.name for p in skill_parent.iterdir()], ['loop-anything-platform'])
                self.assertFalse((skill_dir / 'old-marker.txt').exists())
                # Personal config files untouched!
                self.assertEqual(self.spaces_file.read_bytes(), spaces_before)
                self.assertEqual(self.profile_file.read_bytes(), profile_before)

                # Subsequent tool call emits no outdated notice.
                after_sync = subprocess.run(
                    [sys.executable, str(installed_call), 'list_loops'],
                    env=sub_env, capture_output=True, text=True,
                )
                self.assertEqual(after_sync.returncode, 0, after_sync.stderr)
                self.assertEqual(after_sync.stderr.strip(), '')

                # Sync over NAS (_skills) also works atomically.
                (skill_dir / '.platform-build.json').write_text(json.dumps({'version': '0.0.1', 'build': 'outdated-nas'}), encoding='utf-8')
                sync_nas = subprocess.run(
                    [sys.executable, str(installed_call), 'sync', '--url', nas_url],
                    env=sub_env, capture_output=True, text=True,
                )
                self.assertEqual(sync_nas.returncode, 0, sync_nas.stderr + sync_nas.stdout)
                self.assertEqual(json.loads(sync_nas.stdout)['synced_build'], LOADED_BUILD)

                # Workspace mismatch in ledger aborts sync!
                ledger = module('routing').Ledger()
                try:
                    with ledger.db:
                        ledger.create('http://127.0.0.1:19999', 'different-workspace-id')
                        # Record conflicting workspace on http_url in a separate temporary ledger check:
                        bad_url = http_url
                        ledger.db.execute('UPDATE works SET workspace=? WHERE url=?', ('wrong-ws-id', bad_url))
                finally:
                    ledger.close()
                bad_sync = subprocess.run(
                    [sys.executable, str(installed_call), 'sync', '--url', http_url],
                    env=sub_env, capture_output=True, text=True,
                )
                self.assertNotEqual(bad_sync.returncode, 0)
                self.assertIn('different platform', bad_sync.stderr)

                # Reset ledger workspace to actual server workspace for upgrade tests.
                (self.spaces_file.with_suffix('.routing.sqlite3')).unlink(missing_ok=True)

                # Test loop-anything upgrade blocks when an active local receiver/job is running, and succeeds once stopped.
                import loop_anything.__main__ as cli_main
                local_sched_dir = self.root / 'local-schedules'
                reg = TaskRegistry(local_sched_dir)
                reg.register({'name': 'Active receiver', 'every': 5, 'receiver': {'server': http_url}}, 'my-recv')
                (reg.path('my-recv') / 'state.json').write_text(
                    json.dumps({'status': 'waiting', 'owner': 'live-owner', 'heartbeat': time.time()}),
                    encoding='utf-8',
                )
                with patch.object(sys, 'argv', ['loop-anything', 'upgrade', '--url', http_url, '--root', str(local_sched_dir)]):
                    with self.assertRaisesRegex(Invalid, 'client local stop'):
                        cli_main.main()

                # Mark stopped, then verify upgrade downloads valid wheel from both HTTP and NAS and runs exact pip flags.
                (reg.path('my-recv') / 'state.json').write_text(
                    json.dumps({'status': 'stopped', 'heartbeat': time.time()}),
                    encoding='utf-8',
                )
                for target in (http_url, nas_url):
                    pip_calls = []

                    def fake_pip_run(cmd, **kwargs):
                        pip_calls.append(list(cmd))
                        wheel_arg = Path(cmd[-1])
                        self.assertTrue(wheel_arg.is_file())
                        self.assertGreater(wheel_arg.stat().st_size, 1000)
                        with zipfile.ZipFile(wheel_arg) as zf:
                            self.assertIn('loop_anything/__main__.py', zf.namelist())
                        return subprocess.CompletedProcess(cmd, 0, stdout='Successfully installed', stderr='')

                    with patch.object(sys, 'argv', ['loop-anything', 'upgrade', '--url', target, '--root', str(local_sched_dir)]), \
                         patch('subprocess.run', side_effect=fake_pip_run), \
                         patch('loop_anything.runtime.service.configuration', return_value=None), \
                         patch.object(cli_main, 'default_database', return_value=team_db), \
                         patch('sys.stdout', new_callable=io.StringIO) as up_out, \
                         patch('sys.stderr', new_callable=io.StringIO) as up_err:
                        cli_main.main()
                    out_doc = json.loads(up_out.getvalue())
                    self.assertTrue(out_doc['ok'])
                    self.assertEqual(out_doc['version'], VERSION)
                    # Running server holds team_db lock -> upgrade explicitly warns to restart the service!
                    self.assertTrue(out_doc.get('restart_required'))
                    self.assertIn('currently running; restart it', up_err.getvalue())
                    self.assertEqual(len(pip_calls), 1)
                    self.assertEqual(
                        pip_calls[0][:-1],
                        [sys.executable, '-m', 'pip', '--disable-pip-version-check', 'install', '--upgrade', '--force-reinstall', '--no-deps'],
                    )
            finally:
                server_proc.terminate()
                try:
                    server_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server_proc.kill()
                    server_proc.wait(timeout=5)

    def test_installer_skips_local_background_service_when_team_url_configured(self):
        import install as installer

        # Case 1: --team-url passed on fresh macOS install -> skips service install & does not set local_url.
        prefix1 = self.root / 'app1'
        (prefix1 / 'venv/bin').mkdir(parents=True)
        (prefix1 / 'venv/pyvenv.cfg').write_text('version = 3.9\n', encoding='utf-8')
        wheel = self.root / 'pkg.whl'
        wheel.write_bytes(b'wheel')
        printed1 = []
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(prefix1), '--package', str(wheel), '--team-url', 'https://team.example']), \
             patch.object(sys, 'platform', 'darwin'), \
             patch.object(installer, 'default_database', return_value=self.root / 'private1.db'), \
             patch.object(installer.subprocess, 'run') as run1, \
             patch('loop_anything.runtime.service.configuration', return_value=None), \
             patch('loop_anything.runtime.service.available') as avail1, \
             patch.object(installer, 'register', return_value={'command': 'loop-anything', 'current_terminal': 'ok'}), \
             patch('builtins.print', side_effect=lambda *a, **k: printed1.append(' '.join(str(x) for x in a))):
            installer.main()
        calls1 = [c.args[0] for c in run1.call_args_list]
        self.assertFalse(any('service' in c for c in calls1), calls1)
        avail1.assert_not_called()
        cfg1 = module('spaces').read()
        self.assertEqual(cfg1['team_url'], 'https://team.example')
        self.assertIsNone(cfg1['local_url'])
        self.assertTrue(any('Team platform configured; local background service was skipped (enable anytime with: loop-anything service install).' in line for line in printed1))

        # Case 2: Re-running install.py with no --team-url flag when personal spaces ALREADY has team_url and no previous launchd service.
        prefix2 = self.root / 'app2'
        (prefix2 / 'venv/bin').mkdir(parents=True)
        (prefix2 / 'venv/pyvenv.cfg').write_text('version = 3.9\n', encoding='utf-8')
        printed2 = []
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(prefix2), '--package', str(wheel)]), \
             patch.object(sys, 'platform', 'darwin'), \
             patch.object(installer, 'default_database', return_value=self.root / 'private2.db'), \
             patch.object(installer.subprocess, 'run') as run2, \
             patch('loop_anything.runtime.service.configuration', return_value=None), \
             patch('loop_anything.runtime.service.available') as avail2, \
             patch.object(installer, 'register', return_value={'command': 'loop-anything', 'current_terminal': 'ok'}), \
             patch('builtins.print', side_effect=lambda *a, **k: printed2.append(' '.join(str(x) for x in a))):
            installer.main()
        calls2 = [c.args[0] for c in run2.call_args_list]
        self.assertFalse(any('service' in c for c in calls2), calls2)
        avail2.assert_not_called()
        self.assertIsNone(module('spaces').read()['local_url'])
        self.assertTrue(any('Team platform configured; local background service was skipped (enable anytime with: loop-anything service install).' in line for line in printed2))

        # Case 3: When an existing launchd service ALREADY exists (previous is not None), reinstalling with --team-url keeps and updates the service!
        from loop_anything.runtime.service import definition
        prefix3 = self.root.resolve() / 'app3'
        (prefix3 / 'venv/bin').mkdir(parents=True)
        (prefix3 / 'venv/pyvenv.cfg').write_text('version = 3.9\n', encoding='utf-8')
        prev_svc = definition(prefix3 / 'venv/bin/python', self.root / 'private3.db', 9876, '127.0.0.1', space='local')
        with patch.object(sys, 'argv', ['install.py', '--prefix', str(prefix3), '--package', str(wheel), '--team-url', 'https://team2.example']), \
             patch.object(sys, 'platform', 'darwin'), \
             patch.object(installer.subprocess, 'run') as run3, \
             patch('loop_anything.runtime.service.configuration', return_value=prev_svc), \
             patch('loop_anything.runtime.service.manage') as manage3, \
             patch('loop_anything.runtime.service.available') as avail3, \
             patch.object(installer, 'register', return_value={'command': 'loop-anything', 'current_terminal': 'ok'}), \
             patch('builtins.print'):
            installer.main()
        manage3.assert_called_once_with('stop')
        avail3.assert_called_once()
        calls3 = [c.args[0] for c in run3.call_args_list]
        self.assertTrue(any(c[-4:] == ['service', 'install', '--port', '9876'] for c in calls3), calls3)


if __name__ == '__main__':
    unittest.main()
