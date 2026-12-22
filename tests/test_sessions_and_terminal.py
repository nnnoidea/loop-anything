"""Native CLI session identity/resume leases, PTY & pipe terminal streaming, and secret redaction."""
from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from loop_anything.capabilities import discover, required_capabilities
from loop_anything.interfaces.agent_tasks import RunTools, acquire
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.host_runtime import run_command
from loop_anything.runtime.implementations import validate_implementation
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.native_sessions import (
    Capture,
    configure_capture,
    confirm_stopped,
    preparation,
    resume,
    validate_resume,
)
from loop_anything.runtime.store import Store
from loop_anything.runtime.terminal import TerminalSessions
from tests.runtime_fixture import agent_loop_definition, seeded_draft


def _until(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.005)
    raise AssertionError('Timed out waiting for observable state')


class NativeSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'run.db')
        self.engine = Engine(self.store)
        self.bp, self.impl = agent_loop_definition()
        self.resume_args = {
            'provider': 'codex', 'native_session_id': 'native-exact-123', 'message': 'Explain',
            'command': ['codex', 'resume', '{{session_id}}', '{{prompt}}'],
        }

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def initial(self, thread_id='native-exact-123'):
        code = (
            "import sys,json\n"
            "from loop_anything.runtime.store import Store\nfrom loop_anything.interfaces.agent_tasks import RunTools\n"
            "r=json.loads(sys.stdin.read().split('Run context:'+chr(10),1)[1]);t=RunTools(Store(sys.argv[1]),r['run_id'],r['token'])\n"
            f"print(json.dumps({{'type':'thread.started','thread_id':{thread_id!r}}}),flush=True)\n"
            "t.call('read_task',{'task_id':'init'})\n"
            "t.call('report_task',{'event':'completed','report_id':'complete','task_id':'init','envelope':{'settings':{'objective':'Keep running'},'outputs':{'result':'original result'}}})\n"
            "t.call('finish',{})\n"
        )
        self.bp['version'] = f'v-{time.monotonic_ns()}'
        self.impl['init'] = {'options': {'default': {'kind': 'agent', 'agent_cli': 'codex',
                                                     'command': [sys.executable, '-u', '-c', code, self.store.filename],
                                                     'cwd': str(Path(__file__).resolve().parents[1])}}, 'default': 'default'}
        key = self.store.publish(self.bp, self.impl)['key']
        self.rid = self.store.create(key, 'Native sessions')['id']
        self.engine.tick(self.rid)
        for future in list(self.engine.futures):
            future.result(8)
        self.original = self.store.get(self.rid)
        self.eid = self.original['executions'][0]['id']

    def test_capture_bounds_and_known_cli_resume_validation(self):
        rows = []
        c = Capture('codex', lambda p, i: rows.append((p, i)))
        c.feed('stdout', '{"type":"thread.st')
        c.feed('stderr', 'business output\n')
        c.feed('stdout', 'arted","thread_id":"exact-one"}\n{"type":"thread.started","thread_id":"wrong-two"}\n')
        self.assertEqual([('codex', 'exact-one')], rows)

        c_claude = Capture('claude', lambda p, i: rows.append(i))
        c_claude.feed('stdout', '{"type":"system","subtype":"init","session_id":"claude-id"}\n')
        self.assertIn('claude-id', rows)

        c_big = Capture('codex', lambda *_: None)
        c_big.feed('stdout', 'x' * 100000)
        self.assertLessEqual(len(c_big.buffers['stdout']), 32768)

        for argv in (['codex', '{{session_id}} {{prompt}}'], ['claude', '{{session_id}}', '{{prompt}}'],
                     ['claude', '-c', '--resume', '{{session_id}}', '{{prompt}}']):
            with self.assertRaises(Invalid):
                validate_resume(argv)
        validate_resume(['codex', 'resume', '{{session_id}}', '{{prompt}}'])
        validate_resume(['claude', '--resume', '{{session_id}}', '{{prompt}}'])

    @unittest.skipUnless(os.name == 'posix', 'PTY requires POSIX')
    def test_pty_resume_same_native_id_duplicate_attach_and_process_claim_until_exit(self):
        self.initial()
        info = preparation(self.engine, self.rid, self.eid)
        self.assertEqual('native-exact-123', info['native_session']['id'])
        code = (
            "import sys,json,time,os\nfrom pathlib import Path\n"
            "from loop_anything.runtime.store import Store\nfrom loop_anything.interfaces.agent_tasks import RunTools\n"
            "assert sys.argv[1]=='native-exact-123' and os.isatty(0)\n"
            "r=json.loads(Path(sys.argv[2]).read_text().split('Run context:'+chr(10),1)[1]);assert r['token']!=sys.argv[4]\n"
            "assert r['user_message']=='Explain the saved result' and r['task_status']=='completed'\n"
            "t=RunTools(Store(sys.argv[3]),r['run_id'],r['token'])\n"
            "assert not RunTools(Store(sys.argv[3]),r['run_id'],sys.argv[4]).respond('finish',{})['ok']\n"
            "assert not t.respond('report_task',{'event':'completed','report_id':'c','task_id':'init','envelope':{'outputs':{'result':'overwrite'}}})['ok']\n"
            "print('RESUMED-EXACT',flush=True);input();t.call('finish',{});time.sleep(60)\n"
        )
        args = dict(revision=info['revision'], provider='codex', native_session_id='native-exact-123',
                    message='Explain the saved result',
                    command=[sys.executable, '-u', '-c', code, '{{session_id}}', '{{prompt_file}}', self.store.filename, self.original['executions'][0]['token']])
        response = resume(self.engine, self.rid, self.eid, args)
        _until(lambda: 'RESUMED-EXACT' in str(self.engine.terminals.read(self.rid, self.eid, response['session_id'])['output']))
        again = resume(self.engine, self.rid, self.eid, args)
        self.assertTrue(again['attached'])
        self.assertEqual(response['session_id'], again['session_id'])
        self.engine.terminals.control(self.rid, self.eid, response['session_id'], data='continue\n')
        for f in list(self.engine.futures):
            f.result(8)
        after = self.store.get(self.rid)
        self.assertEqual((self.original['records'], self.original['tasks'], after['agent_sessions']),
                         (after['records'], after['tasks'], []))
        state = self.engine.terminals.read(self.rid, self.eid, response['session_id'])['session']
        self.assertEqual((0, True), (state['returncode'], state['finished_by_tool']))

        # finish() releases Run agent_sessions while holding Task process claim until actual CLI exit
        released, exit_allowed = threading.Event(), threading.Event()
        self.addCleanup(exit_allowed.set)

        def hold_after_finish(argv, prompt, *_a, **_kw):
            ctx = json.loads(prompt.split('Run context:\n', 1)[1])
            RunTools(self.store, self.rid, ctx['token']).call('finish', {})
            released.set()
            exit_allowed.wait(5)
            return subprocess.CompletedProcess(argv, 0, '', '')

        with patch('loop_anything.runtime.native_sessions.run_command', side_effect=hold_after_finish):
            resume(self.engine, self.rid, self.eid, dict(provider='codex', native_session_id='native-exact-123', message='Explain',
                                                         command=[sys.executable, '{{session_id}}', '{{prompt}}']))
            self.assertTrue(released.wait(5))
            with self.assertRaises(Conflict):
                acquire(self.store, self.rid, 'init')
            other = acquire(self.store, self.rid)
            RunTools(self.store, self.rid, other['token']).call('finish', {})
            exit_allowed.set()
            for f in list(self.engine.futures):
                f.result(8)
        self.assertTrue(acquire(self.store, self.rid, 'init')['token'])

    def test_session_leases_cross_run_exclusivity_interrupted_recovery_and_registration(self):
        self.initial()
        rid1, eid1 = self.rid, self.eid
        self.initial()
        rid2, eid2 = self.rid, self.eid

        # Cross-run exclusivity & duplicate-attach before process exit + interrupted lease stop confirmation
        with patch.object(self.engine.pool, 'submit', side_effect=lambda *_: Future()) as submit:
            first = resume(self.engine, rid1, eid1, self.resume_args)
            with self.assertRaises(Conflict):
                resume(self.engine, rid2, eid2, self.resume_args)
            owner = self.store.get(rid1)['agent_sessions'][0]
            RunTools(self.store, rid1, owner['token']).call('finish', {})
            second = resume(self.engine, rid1, eid1, self.resume_args)
            self.assertTrue(second['attached'] and submit.call_count == 1)

            # Interrupted recovery does not change business agent_failures and requires confirm_stopped
            with self.store.edit(rid1) as run:
                run['tasks']['init']['agent_failures'] = 2
            self.engine.recover()
            with self.assertRaises(Conflict):
                resume(self.engine, rid1, eid1, self.resume_args)
            confirm_stopped(self.engine, rid1, eid1, first['session_id'])
            self.assertEqual(2, self.store.get(rid1)['tasks']['init']['agent_failures'])
            resumed = resume(self.engine, rid1, eid1, self.resume_args)
            self.assertNotEqual(first['session_id'], resumed['session_id'])
            self.engine.recover()
            confirm_stopped(self.engine, rid1, eid1, resumed['session_id'])

        # Capture conflict records native_session_error without killing business process
        cap_sess = self.engine.terminals.create(rid1, eid1, 'capture-conflict')
        configure_capture(self.store, rid1, eid1, cap_sess, {'agent_cli': 'codex'})
        cap_res = run_command([sys.executable, '-u', '-c', "import json;print(json.dumps({'type':'thread.started','thread_id':'different'}));print('business-ok')"],
                              '', 3, session=cap_sess)
        self.assertEqual(0, cap_res.returncode)
        self.assertTrue(cap_sess.doc.get('native_session_error'))

        # User-operated Agent can register its own execution and block cross-run resume until finished
        bp, impl = agent_loop_definition()
        manual_run = self.store.create(self.store.publish(bp, impl)['key'], 'User operated', acquire=True)
        mtools = RunTools(self.store, manual_run['id'], manual_run['agent_sessions'][0]['token'])
        mtools.call('report_task', {'event': 'completed', 'report_id': 'c', 'task_id': 'init',
                                    'envelope': {'settings': {'objective': 'Inspect'}, 'outputs': {'result': 'manual'}}})
        meid = self.store.get(manual_run['id'])['executions'][0]['id']
        reg = mtools.call('control_run', {'action': 'register_session', 'execution_id': meid, 'provider': 'codex',
                                          'session_id': 'native-exact-123', 'cwd': self.tmp.name})
        self.assertEqual('native-exact-123', reg['native_session']['id'])
        with self.assertRaises(Conflict):
            resume(self.engine, rid2, eid2, self.resume_args)
        mtools.call('finish', {})

    def test_generated_session_id_failed_manual_correction_and_child_cleanup(self):
        # Claude configured_id generation
        self.bp['version'] = 'claude-gen'
        self.impl['init'] = {'options': {'default': {'kind': 'agent', 'agent_cli': 'claude',
                                                     'command': [sys.executable, '-c', "import sys,uuid;uuid.UUID(sys.argv[1]);print(sys.argv[1])", '{{session_id}}']}}, 'default': 'default'}
        rid = self.store.create(self.store.publish(self.bp, self.impl)['key'], 'Assigned ID')['id']
        self.engine.tick(rid)
        for f in list(self.engine.futures):
            f.result(8)
        exec0 = self.store.get(rid)['executions'][0]
        self.assertEqual('configured_id', exec0['native_session']['source'])
        self.assertEqual('native_session', self.engine.terminals.read(rid, exec0['id'])['session']['output_source'])

        # Correcting a typo manual native_session_id after exit code 4 preserves history
        self.initial()
        with self.store.edit(self.rid) as run:
            run['executions'][0].pop('native_session')
        failed = dict(self.resume_args, native_session_id='typo-id',
                      command=[sys.executable, '-c', 'import sys;sys.exit(4)', '{{session_id}}', '{{prompt}}'])
        first = resume(self.engine, self.rid, self.eid, failed)
        for f in list(self.engine.futures):
            f.result(5)
        with self.assertRaises(Invalid):
            resume(self.engine, self.rid, self.eid, dict(failed, native_session_id='--last'))
        prev = self.store.get(self.rid)['executions'][0]['native_session']
        second = resume(self.engine, self.rid, self.eid, dict(failed, native_session_id='corrected-id', previous_native_session=prev))
        for f in list(self.engine.futures):
            f.result(5)
        self.assertEqual('corrected-id', self.store.get(self.rid)['executions'][0]['native_session']['id'])
        self.assertNotEqual(first['session_id'], second['session_id'])

        # Naturally exiting interactive CLI cleans up background child processes
        marker = Path(self.tmp.name) / 'child-pid'
        beat = Path(self.tmp.name) / 'child-beat'
        child = f"import time\nwhile True:\n open({str(beat)!r},'a').write('x');time.sleep(.005)"
        code = (f"import subprocess,sys,time;from pathlib import Path;"
                f"p=subprocess.Popen([sys.executable,'-c',{child!r}],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
                f"Path({str(marker)!r}).write_text(str(p.pid))\nwhile not Path({str(beat)!r}).exists():time.sleep(.005)")
        sess = self.engine.terminals.create(self.rid, self.eid, 'child-cleanup', True)
        try:
            res = run_command([sys.executable, '-c', code, '{{prompt}}'], '', 3, session=sess)
            self.assertEqual(0, res.returncode)
            before = beat.stat().st_size
            time.sleep(.03)
            self.assertEqual(before, beat.stat().st_size)
        finally:
            if marker.exists():
                try:
                    os.kill(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'runs.db')
        self.sessions = TerminalSessions(self.store)
        self.pool = ThreadPoolExecutor(2)
        self.stop = threading.Event()

    def tearDown(self):
        self.stop.set()
        self.pool.shutdown(wait=True)
        self.tmp.cleanup()

    def launch(self, code, interactive=False, ident='first', prompt='hello', secrets=()):
        session = self.sessions.create('run', 'attempt', ident, interactive, secrets)
        command = [sys.executable, '-u', '-c', code] + (['{{prompt}}'] if interactive else [])
        future = self.pool.submit(run_command, command, prompt, 10, None, self.stop, session)
        return session, future

    def text(self, ident=None):
        return ''.join(r['text'] for r in self.sessions.read('run', 'attempt', ident)['output'])

    def test_output_retention_secret_redaction_and_interrupted_recovery(self):
        # Native session keeps live tail of 8 rows then drops output after clean exit; custom keeps diagnostics
        native = self.sessions.create('', 'native-attempt', 'native', metadata={
            'native_session': {'provider': 'custom', 'id': 'rec-sess', 'cwd': self.tmp.name}, 'native_history': True})
        for i in range(20):
            native.append('stdout', f'chunk-{i}\n')
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM execution_output WHERE session_id=?', ('native',)).fetchone()[0], 8)
        self.assertEqual(0, run_command([sys.executable, '-c', 'print("done")'], '', 10, None, self.stop, native).returncode)
        saved_native = self.sessions.read('', 'native-attempt')
        self.assertEqual(([], 'native_session'), (saved_native['output'], saved_native['session']['output_source']))

        custom = self.sessions.create('', 'custom-attempt', 'custom', metadata={'native_session': {'provider': 'custom', 'id': 'cid'}})
        run_command([sys.executable, '-c', 'print("diag output")'], '', 10, None, self.stop, custom)
        self.assertIn('diag output', str(self.sessions.read('', 'custom-attempt')['output']))

        # Single & split-chunk secret redaction + safe partial prefix flush
        secret = 'operator-super-secret-token-987654'
        sec_sess = self.sessions.create('run-sec', 'exec-sec', 'sess-sec', interactive=False, secrets=[secret])
        sec_sess.append('stdout', f'header token={secret} footer\n')
        sec_sess.append('stdout', 'split start ' + secret[:12])
        sec_sess.append('stdout', secret[12:] + ' split end\n')
        sec_sess.append('stdout', 'safe prefix ' + secret[:6])
        sec_sess.append('stdout', '', final=True)
        sec_sess.doc['error'] = f'failed with {secret}'
        sec_sess.save()
        stored = self.sessions.read('run-sec', 'exec-sec', 'sess-sec')
        combined = ''.join(r['text'] for r in stored['output'])
        self.assertNotIn(secret, combined)
        self.assertNotIn(secret, stored['session'].get('error', ''))
        self.assertEqual(combined.count('[REDACTED]'), 2)
        self.assertIn('safe prefix ' + secret[:6], combined)

        # Interrupted recovery blocks further input
        self.sessions.create('run', 'attempt', 'interrupted', True)
        self.sessions.recover()
        self.assertEqual('interrupted', self.sessions.read('run', 'attempt')['session']['state'])
        with self.assertRaises(Conflict):
            self.sessions.control('run', 'attempt', 'interrupted', data='x')

    def test_live_pipe_streaming_early_exit_and_timeout_cleanup(self):
        release = Path(self.tmp.name) / 'release'
        code = f"import sys,time;from pathlib import Path;assert sys.stdin.read()=='hello';print('early');print('error',file=sys.stderr)\nwhile not Path({str(release)!r}).exists():time.sleep(.005)\nprint('late')"
        _, future = self.launch(code)
        _until(lambda: 'early' in self.text() and 'error' in self.text())
        current = self.sessions.read('run', 'attempt')
        self.assertFalse(current['session']['can_input'])
        with self.assertRaises(Conflict):
            self.sessions.control('run', 'attempt', 'first', data='ignored')
        release.touch()
        self.assertEqual(0, future.result(5).returncode)
        tail = self.sessions.read('run', 'attempt', 'first', current['cursor'])
        self.assertIn('late', ''.join(r['text'] for r in tail['output']))

        # Early exit before reading 1MB prompt produces no writer thread exception
        errors = []
        with patch('threading.excepthook', side_effect=lambda args: errors.append(args.exc_value)):
            _, efut = self.launch("print('early exit')", ident='early', prompt='x' * 1_000_000)
            self.assertEqual(0, efut.result(5).returncode)
            time.sleep(.02)
        self.assertEqual([], errors)

        # Timeout preserves partial output and kills subprocess
        tsess = self.sessions.create('run', 'attempt', 'timeout')
        with self.assertRaises(Invalid):
            run_command([sys.executable, '-u', '-c', "import time;print('before timeout');time.sleep(30)"], '', .08, session=tsess)
        self.assertIn('before timeout', self.text('timeout'))
        self.assertIsNotNone(tsess.process.poll())

    @unittest.skipUnless(os.name == 'posix', 'PTY requires POSIX')
    def test_pty_interactive_resize_cursor_query_capabilities_and_engine_tui_finish(self):
        # Capability configuration & validation
        tools = PlatformTools(self.store)
        draft = seeded_draft(tools, {'name': 'Terminal'})
        tools.call('edit_loop', {'action': 'set_implementation', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
                                 'node_id': 'initialize', 'kind': 'agent', 'terminal': True, 'command': ['codex', '{{prompt}}']})
        doc = tools.call('read_loop', {'draft_id': draft['draft_id']})['loop']
        self.assertIn('agent_terminal', required_capabilities(doc['loop_definition'], doc['implementations']))
        self.assertIn('edit_loop', discover('agent_terminal')['guide']['agent_terminal']['tools'])
        for bad in ({'kind': 'command', 'terminal': True, 'command': ['x', '{{prompt}}']},
                    {'kind': 'agent', 'terminal': True, 'command': ['x']},
                    {'kind': 'agent', 'terminal': 'true'}):
            with self.assertRaises(Invalid):
                validate_implementation(bad)

        # PTY input, terminal size update, and \x1b[6n cursor query reply without browser
        code = ("import os,sys,tty;assert os.isatty(0) and os.isatty(1)\n"
                "print('prompt:'+sys.argv[1],flush=True);a=input();print('received:'+a);print('size:'+str(os.get_terminal_size()))\n"
                "tty.setraw(0);os.write(1,b'abc\\x1b[6n');reply=os.read(0,64);assert b'R' in reply;os.write(1,b'query-ok')")
        _, future = self.launch(code, True, prompt='line1')
        _until(lambda: 'prompt:line1' in self.text())
        self.sessions.control('run', 'attempt', 'first', cols=121, rows=39)
        self.sessions.control('run', 'attempt', 'first', data='来自用户\n')
        self.assertEqual(0, future.result(5).returncode)
        out = self.text()
        self.assertTrue('received:来自用户' in out and 'columns=121' in out and 'query-ok' in out)
        with self.assertRaises(Conflict):
            self.sessions.control('run', 'attempt', 'first', data='too late\n')

        # Engine TUI agent reports result and finish() closes lingering TUI process cleanly
        engine = Engine(self.store)
        bp, impl = agent_loop_definition()
        tui_code = (
            "import os,sys,json,time\nfrom pathlib import Path\n"
            "from loop_anything.runtime.store import Store\nfrom loop_anything.interfaces.agent_tasks import RunTools\n"
            "r=json.loads(Path(sys.argv[2]).read_text().split('Run context:'+chr(10),1)[1])\n"
            "t=RunTools(Store(sys.argv[1]),r['run_id'],r['token']);assert os.isatty(0)\n"
            "print('ready for user',flush=True);answer=input()\n"
            "t.call('read_task',{'task_id':'init'})\n"
            "t.call('report_task',{'event':'completed','report_id':'complete','task_id':'init','envelope':{'settings':{'objective':'Terminal'},'outputs':{'result':answer}}})\n"
            "t.call('finish',{});time.sleep(60)\n"
        )
        impl['init'] = {'options': {'default': {'kind': 'agent', 'terminal': True,
                                                'command': [sys.executable, '-u', '-c', tui_code, self.store.filename, '{{prompt_file}}'],
                                                'cwd': str(Path(__file__).resolve().parents[1])}}, 'default': 'default'}
        run = self.store.create(self.store.publish(bp, impl)['key'], 'Terminal')
        try:
            engine.tick(run['id'])
            attempt = self.store.get(run['id'])['executions'][0]
            def _ready():
                res = engine.terminals.read(run['id'], attempt['id'])
                return res if 'ready for user' in str(res['output']) else None

            output = _until(_ready)
            engine.terminals.control(run['id'], attempt['id'], output['session']['id'], data='用户补充内容\n')
            for f in list(engine.futures):
                f.result(8)
            latest = self.store.get(run['id'])
            self.assertEqual(('completed', '用户补充内容', []),
                             (latest['tasks']['init']['status'], latest['records']['init.result'][-1]['value'], latest['agent_sessions']))
            sess_doc = engine.terminals.read(run['id'], attempt['id'])['session']
            self.assertEqual((True, 0), (sess_doc['finished_by_tool'], sess_doc['returncode']))
        finally:
            engine.close()


if __name__ == '__main__':
    unittest.main()
