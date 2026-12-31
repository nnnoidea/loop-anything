"""Concurrency, read/write separation, head-of-line unblocking, and durability tests for ToolMailbox."""
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from loop_anything.examples.loops import research
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.service_host import ServiceHost
from loop_anything.runtime.store import Store
from loop_anything.runtime.team_transport import core
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox, _is_read_only_packet


def _write_packet(mailbox, ident, tool, arguments=None):
    packet = {
        'version': 1,
        'id': ident,
        'team_id': mailbox.ident,
        'tool': tool,
        'arguments': {} if arguments is None else arguments,
        'client_root': str(mailbox.root),
    }
    path = mailbox.root / 'api/requests' / (ident + '.json')
    core.publish_message(path, packet)
    return path, packet


class ToolMailboxConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / 'server/platform.sqlite3'
        self.store = Store(self.db_path)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.mailbox = ToolMailbox(self.store, self.root / 'team', self.engine)
        self.addCleanup(self.mailbox.close)
        self.transport = module('platform_transport')
        self.nas_url = 'nas://' + str(self.mailbox.root)

    def _tool_request_count(self):
        with self.store.connection() as db:
            return db.execute('SELECT count(*) FROM tool_requests').fetchone()[0]

    def test_read_only_allowlist_precision(self):
        # 1. Every PlatformTools definition with readOnlyHint=True must classify as read-only.
        tools = PlatformTools(self.store, engine=self.engine)
        for defn in tools.definitions():
            if defn['annotations'].get('readOnlyHint') is True:
                self.assertTrue(
                    _is_read_only_packet({'tool': defn['name'], 'arguments': {}}),
                    f"Expected readOnlyHint tool {defn['name']!r} to be read-only",
                )

        # 2. Internal pseudo-tools and pure read-only sub-actions.
        read_cases = [
            ('_platform', {}),
            ('_list', {}),
            ('_skills', {}),
            ('_package', {}),
            ('read_capabilities', {}),
            ('list_loops', {}),
            ('read_loop', {'key': 'k'}),
            ('list_runs', {}),
            ('list_timelines', {}),
            ('compare_timelines', {}),
            ('read_timeline', {'timeline_id': 'tl-1'}),
            ('read_timeline_data', {'timeline_id': 'tl-1', 'collection': 'state'}),
            ('read_run', {'run_id': 'run-1', 'view': 'snapshot'}),
            ('read_task', {'run_id': 'run-1', 'task_id': 't-1'}),
            ('resources', {}),
            ('resources', {'action': None}),
            ('resources', {'action': 'read'}),
            ('notifications_config', {'action': 'read_channels'}),
            ('loop_config', {'action': 'read_models', 'key': 'k'}),
            ('loop_config', {'action': 'read_config', 'key': 'k'}),
            ('manage_loop', {'action': 'list_aliases'}),
            ('manage_loop', {'action': 'export', 'draft_id': 'd-1'}),
            ('check_loop', {'mode': 'validate', 'draft_id': 'd-1'}),
            ('check_loop', {'mode': 'preview_plan', 'draft_id': 'd-1'}),
            ('check_loop', {'mode': 'validate_parameters', 'draft_id': 'd-1'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'list'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': 'c-1'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'list_runs'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'read_run', 'eval_run_id': 'er-1'}),
            ('executors', {'action': 'list'}),
            ('executors', {'action': 'read_call', 'id': 'call-1'}),
            ('executors', {'action': 'read_session', 'run_id': 'r-1', 'execution_id': 'e-1'}),
            ('observations', {'action': 'read', 'timeline_id': 'tl-1'}),
            ('control_run', {'action': 'read_request', 'request_id': 'req-1'}),
            ('manage_timeline', {'action': 'export', 'timeline_id': 'tl-1'}),
        ]
        for tool, args in read_cases:
            self.assertTrue(
                _is_read_only_packet({'tool': tool, 'arguments': args}),
                f'Expected read-only for ({tool!r}, {args!r})',
            )

        # 3. Every mutating tool, mutating sub-action, or side-effectful probe MUST stay mutating.
        write_cases = [
            ('edit_loop', {'action': 'create', 'name': 'X'}),
            ('acquire_run', {'run_id': 'run-1'}),
            ('start_run', {'request_id': 'r1', 'title': 'T', 'key': 'k'}),
            ('append_timeline', {'timeline_id': 'tl-1', 'key': 'k', 'text': 'hi'}),
            ('report_external', {'external_key': 'ext-1', 'status': 'running'}),
            ('edit_tasks', {'run_id': 'run-1', 'preview': True}),
            ('edit_tasks', {'run_id': 'run-1', 'action': 'add_task'}),
            ('notify', {'run_id': 'run-1', 'key': 'n1', 'message': 'hi'}),
            ('send_event', {'run_id': 'run-1', 'event_id': 'e1', 'name': 'ev', 'payload': {}}),
            ('report_task', {'run_id': 'run-1', 'report_id': 'rp-1', 'event': 'progress'}),
            ('defer_task', {'run_id': 'run-1', 'task_id': 't1', 'reason': 'wait'}),
            ('finish', {'run_id': 'run-1'}),
            ('resources', {'action': 'set'}),
            ('resources', {'action': 'update_preview'}),
            ('notifications_config', {'action': 'set_channels'}),
            ('loop_config', {'action': 'set_models'}),
            ('loop_config', {'action': 'set_config'}),
            ('manage_loop', {'action': 'publish'}),
            ('manage_loop', {'action': 'archive'}),
            ('manage_loop', {'action': 'delete'}),
            ('manage_loop', {'action': 'set_alias'}),
            ('manage_loop', {'action': 'delete_alias'}),
            ('check_loop', {'mode': 'test'}),
            ('check_loop', {'mode': 'smoke'}),
            ('check_loop', {'mode': 'replay'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'capture'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'update'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'delete'}),
            ('executors', {'action': 'confirm_stopped'}),
            ('executors', {'action': 'control_session'}),
            ('observations', {'action': 'put_view'}),
            ('observations', {'action': 'refresh'}),
            ('control_run', {'action': 'pause'}),
            ('control_run', {'action': 'resume'}),
            ('control_run', {'action': 'terminate'}),
            ('control_run', {'action': 'submit_request'}),
            ('manage_timeline', {'action': 'create'}),
            ('manage_timeline', {'action': 'update'}),
            ('manage_timeline', {'action': 'set_tags'}),
            ('manage_timeline', {'action': 'set_external_ref'}),
            ('manage_timeline', {'action': 'import'}),
            ('manage_timeline', {'action': 'subscribe'}),
            ('manage_timeline', {'action': 'external_control'}),
            ('unknown_tool', {}),
        ]
        for tool, args in write_cases:
            self.assertFalse(
                _is_read_only_packet({'tool': tool, 'arguments': args}),
                f'Expected mutating for ({tool!r}, {args!r})',
            )

        # 4. Malformed packets never classify as read-only.
        for bad in (None, 'str', {}, {'tool': 123, 'arguments': {}}, {'tool': 'read_run', 'arguments': []}):
            self.assertFalse(_is_read_only_packet(bad))

    def test_read_only_skips_tool_requests_and_succeeds_while_wal_write_lock_held(self):
        bp, impls = research()
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'WAL Read Probe')['id']

        # Hold SQLite's global write lock on a separate connection in WAL mode.
        locker = sqlite3.connect(str(self.db_path), timeout=5)
        self.addCleanup(locker.close)
        self.assertEqual(locker.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
        locker.execute('BEGIN IMMEDIATE')
        try:
            _write_packet(self.mailbox, 'ro-platform', '_platform', {})
            _write_packet(self.mailbox, 'ro-snap', 'read_run', {'run_id': run_id, 'view': 'snapshot'})
            _write_packet(self.mailbox, 'ro-runs', 'list_runs', {'limit': 5})
            _write_packet(self.mailbox, 'ro-caps', 'read_capabilities', {})

            started = time.monotonic()
            self.mailbox.tick()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0, f'Read-only requests blocked on write lock ({elapsed:.2f}s)')

            plat = self.transport.result(self.nas_url, 'ro-platform')
            self.assertEqual(plat['workspace_id'], self.engine.workspace_id)
            snap = self.transport.result(self.nas_url, 'ro-snap')
            self.assertTrue(snap['ok'], snap)
            self.assertEqual(snap['run_id'], run_id)
            runs = self.transport.result(self.nas_url, 'ro-runs')
            self.assertTrue(runs['ok'], runs)
            self.assertEqual(runs['total'], 1)
            caps = self.transport.result(self.nas_url, 'ro-caps')
            self.assertTrue(caps['ok'], caps)

            # Zero rows inserted into tool_requests for read-only calls.
            self.assertEqual(self._tool_request_count(), 0)
        finally:
            locker.rollback()

        # Mutating request still records its durable receipt in tool_requests.
        _write_packet(self.mailbox, 'mut-tl', 'manage_timeline', {'action': 'create', 'title': 'Durable'})
        self.mailbox.tick()
        res = self.transport.result(self.nas_url, 'mut-tl')
        self.assertTrue(res['ok'], res)
        self.assertEqual(self._tool_request_count(), 1)
        with self.store.connection() as db:
            row = db.execute('SELECT response FROM tool_requests WHERE id=?', ('mut-tl',)).fetchone()
            self.assertIsNotNone(row)
            self.assertTrue(json.loads(row[0])['ok'])

    def test_head_of_line_unblocking_behind_blocked_write_and_40_queued_writes(self):
        bp, impls = research()
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'HoL Test Run')['id']

        write_entered = threading.Event()
        release_write = threading.Event()
        orig_dispatch = self.mailbox.dispatch

        def slow_first_write(packet):
            if packet['id'] == '000-slow-write':
                write_entered.set()
                release_write.wait(timeout=10)
            return orig_dispatch(packet)

        host = ServiceHost(self.engine, self.mailbox)
        with patch.object(self.mailbox, 'dispatch', side_effect=slow_first_write):
            # Queue 40 mutating requests (exceeding batch size 32), starting with a blocked write.
            _write_packet(self.mailbox, '000-slow-write', 'manage_timeline', {'action': 'create', 'title': 'Slow 0'})
            for idx in range(1, 40):
                _write_packet(
                    self.mailbox,
                    f'{idx:03d}-queued-write',
                    'manage_timeline',
                    {'action': 'create', 'title': f'Queued {idx}'},
                )
            host.start()
            try:
                self.assertTrue(write_entered.wait(timeout=5), 'Slow write did not start on mailbox-write lane')

                # Drop read-only probes with lexicographically late names AFTER 40 writes.
                _write_packet(self.mailbox, 'zzz-read-platform', '_platform', {})
                _write_packet(self.mailbox, 'zzz-read-run', 'read_run', {'run_id': run_id, 'view': 'snapshot'})

                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    p_ans = self.transport.result(self.nas_url, 'zzz-read-platform')
                    r_ans = self.transport.result(self.nas_url, 'zzz-read-run')
                    if not p_ans.get('pending') and not r_ans.get('pending'):
                        break
                    time.sleep(0.02)

                self.assertFalse(release_write.is_set())
                self.assertEqual(p_ans['workspace_id'], self.engine.workspace_id)
                self.assertTrue(r_ans['ok'], r_ans)
                self.assertEqual(r_ans['run_id'], run_id)
            finally:
                release_write.set()
                host.close()

        # Verify ServiceHost.close() cleanly shut down all mailbox worker threads and read pool.
        self.assertIsNone(self.mailbox._read_pool)
        leaked = [t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith('loop-mailbox')]
        self.assertEqual(leaked, [], f'Leaked mailbox threads after ServiceHost.close(): {leaked}')

    def test_in_flight_null_response_does_not_brick_reply_or_unlink_request(self):
        path, packet = _write_packet(self.mailbox, 'mut-inflight', 'manage_timeline', {'action': 'create', 'title': 'Inflight'})
        encoded = json.dumps(packet, sort_keys=True, ensure_ascii=False)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO tool_requests VALUES (?,?,NULL)', ('mut-inflight', encoded))
            db.commit()

        # Calling tick(), tick_writes(), or process() while response IS NULL must NOT publish pending or unlink!
        self.mailbox.tick()
        self.mailbox.tick_writes()
        self.mailbox.process(path)

        reply_path = self.mailbox.root / 'api/replies/mut-inflight.json'
        self.assertFalse(reply_path.exists(), 'In-flight request must NOT write pending into immutable api/replies')
        self.assertTrue(path.exists(), 'In-flight request file must stay in api/requests until response is saved')
        self.assertTrue(self.transport.result(self.nas_url, 'mut-inflight')['pending'])

        # Once the committed response is stored, the next tick publishes the real answer and unlinks the request.
        real_answer = {'ok': True, 'timeline': {'id': 'tl-real'}}
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE tool_requests SET response=? WHERE id=?', (json.dumps(real_answer), 'mut-inflight'))
            db.commit()

        self.mailbox.tick()
        self.assertFalse(path.exists())
        self.assertEqual(self.transport.result(self.nas_url, 'mut-inflight'), real_answer)

    def test_update_retries_transient_sqlite_busy_after_dispatch(self):
        _write_packet(self.mailbox, 'mut-retry-upd', 'manage_timeline', {'action': 'create', 'title': 'RetryUpdate'})
        orig_conn = self.store.connection
        attempts = {'count': 0}

        class _FlakyUpdateDB:
            def __init__(self, real_db):
                self._real = real_db

            def execute(self, sql, *args, **kwargs):
                if 'UPDATE tool_requests SET response=?' in sql:
                    attempts['count'] += 1
                    if attempts['count'] <= 2:
                        raise sqlite3.OperationalError('database is locked')
                return self._real.execute(sql, *args, **kwargs)

            def __getattr__(self, item):
                return getattr(self._real, item)

        from contextlib import contextmanager

        @contextmanager
        def flaky_connection():
            with orig_conn() as db:
                yield _FlakyUpdateDB(db)

        with patch.object(self.store, 'connection', side_effect=flaky_connection), patch('sys.stderr', io.StringIO()):
            self.mailbox.tick()

        self.assertEqual(attempts['count'], 3)
        ans = self.transport.result(self.nas_url, 'mut-retry-upd')
        self.assertTrue(ans['ok'], ans)
        self.assertIn('timeline', ans)
        with self.store.connection() as db:
            saved = db.execute('SELECT response FROM tool_requests WHERE id=?', ('mut-retry-upd',)).fetchone()
            self.assertEqual(json.loads(saved[0]), ans)

    def test_read_only_transient_sqlite_busy_defers_for_retry_and_parallel_reads_do_not_block(self):
        # 1. Transient sqlite_busy on a read-only request leaves request file queued (never caches a bogus error reply).
        path, _ = _write_packet(self.mailbox, 'ro-busy', 'list_runs', {})
        orig_dispatch = self.mailbox.dispatch
        calls = {'n': 0}

        def flaky_read(packet):
            if packet['id'] == 'ro-busy' and calls['n'] == 0:
                calls['n'] += 1
                raise sqlite3.OperationalError('database is locked')
            return orig_dispatch(packet)

        with patch.object(self.mailbox, 'dispatch', side_effect=flaky_read):
            self.mailbox.tick()
            self.assertTrue(path.exists())
            self.assertFalse((self.mailbox.root / 'api/replies/ro-busy.json').exists())
            self.mailbox.tick()
        self.assertFalse(path.exists())
        self.assertTrue(self.transport.result(self.nas_url, 'ro-busy')['ok'])

        # 2. A slow read-only packet on tick_reads() does not head-of-line block a concurrent fast read.
        entered = threading.Event()
        release = threading.Event()

        def slow_one_read(packet):
            if packet['id'] == 'ro-slow':
                entered.set()
                release.wait(timeout=10)
            return orig_dispatch(packet)

        with patch.object(self.mailbox, 'dispatch', side_effect=slow_one_read):
            _write_packet(self.mailbox, 'ro-slow', 'list_runs', {})
            _write_packet(self.mailbox, 'ro-fast', '_platform', {})
            self.mailbox.tick_reads()
            try:
                self.assertTrue(entered.wait(timeout=3))
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    fast_ans = self.transport.result(self.nas_url, 'ro-fast')
                    if not fast_ans.get('pending'):
                        break
                    time.sleep(0.01)
                self.assertEqual(fast_ans['workspace_id'], self.engine.workspace_id)
            finally:
                release.set()
                self.mailbox.close()

    def test_conflict_detection_across_read_and_write_request_ids(self):
        # 1. Read -> Read conflict (same request_id, different payload)
        _write_packet(self.mailbox, 'id-rr', 'read_capabilities', {})
        self.mailbox.tick()
        orig_rr = self.transport.result(self.nas_url, 'id-rr')
        self.assertTrue(orig_rr['ok'])

        # Exact replay unlinks cleanly without invoking dispatch again.
        p_replay, _ = _write_packet(self.mailbox, 'id-rr', 'read_capabilities', {})
        with patch.object(self.mailbox, 'dispatch', side_effect=AssertionError('Replay should not re-dispatch')):
            self.mailbox.tick()
        self.assertFalse(p_replay.exists())

        # Conflicting read payload moves to api/rejected/ and keeps original reply intact.
        _write_packet(self.mailbox, 'id-rr', 'list_runs', {'limit': 1})
        self.mailbox.tick()
        self.assertTrue((self.mailbox.root / 'api/rejected/id-rr.json').exists())
        err_rr = core.read_message(self.mailbox.root / 'api/rejected/id-rr.error.json')
        self.assertFalse(err_rr['ok'])
        self.assertIn('another operation', err_rr['error'])
        self.assertEqual(self.transport.result(self.nas_url, 'id-rr'), orig_rr)

        # 2. Read -> Write conflict (read skipped tool_requests, caught via api/history)
        _write_packet(self.mailbox, 'id-rw', '_platform', {})
        self.mailbox.tick()
        self.assertEqual(self._tool_request_count(), 0)
        _write_packet(self.mailbox, 'id-rw', 'manage_timeline', {'action': 'create', 'title': 'Hijack'})
        self.mailbox.tick()
        self.assertTrue((self.mailbox.root / 'api/rejected/id-rw.json').exists())
        self.assertEqual(self._tool_request_count(), 0)

        # 3. Write -> Read conflict (even if api/history was missing, caught via non-blocking tool_requests SELECT)
        _write_packet(self.mailbox, 'id-wr', 'manage_timeline', {'action': 'create', 'title': 'Original'})
        self.mailbox.tick()
        (self.mailbox.root / 'api/history/id-wr.json').unlink()
        _write_packet(self.mailbox, 'id-wr', 'list_runs', {})
        self.mailbox.tick()
        self.assertTrue((self.mailbox.root / 'api/rejected/id-wr.json').exists())
        err_wr = core.read_message(self.mailbox.root / 'api/rejected/id-wr.error.json')
        self.assertIn('another operation', err_wr['error'])

        # 4. Write -> Write conflict
        _write_packet(self.mailbox, 'id-ww', 'manage_timeline', {'action': 'create', 'title': 'First'})
        self.mailbox.tick()
        _write_packet(self.mailbox, 'id-ww', 'manage_timeline', {'action': 'create', 'title': 'Second'})
        self.mailbox.tick()
        self.assertTrue((self.mailbox.root / 'api/rejected/id-ww.json').exists())

    def test_slow_lock_telemetry_on_mutating_mailbox_transactions(self):
        # Threshold 0.0001ms triggers structured [loop-slow-lock] stderr output on insert + update.
        _write_packet(self.mailbox, 'mut-tele-1', 'manage_timeline', {'action': 'create', 'title': 'Tele'})
        buf = io.StringIO()
        with patch.dict(os.environ, {'LOOP_SLOW_LOCK_MS': '0.0001'}), patch('sys.stderr', buf):
            self.mailbox.tick()
        lines = [ln for ln in buf.getvalue().splitlines() if ln.startswith('[loop-slow-lock] ')]
        events = [json.loads(ln[len('[loop-slow-lock] '):]) for ln in lines]
        mb_events = [ev for ev in events if ev['op'].startswith('tool_mailbox.')]
        self.assertEqual([ev['op'] for ev in mb_events], ['tool_mailbox.insert', 'tool_mailbox.update'], buf.getvalue())
        self.assertIn('work.transaction', [ev['op'] for ev in events])
        for ev in mb_events:
            self.assertEqual(ev['outcome'], 'commit')
            self.assertEqual(ev['written_parts'], 1)
            self.assertGreater(ev['serialized_bytes'], 0)
            self.assertFalse(ev['nested'])
            for field in ('wait_ms', 'load_ms', 'body_ms', 'save_ms', 'commit_ms', 'hold_ms', 'total_ms', 'thread', 'caller'):
                self.assertIn(field, ev)

        # High threshold or disabled (0) emits zero noise.
        for val in ('60000', '0'):
            _write_packet(self.mailbox, 'mut-tele-' + val, 'manage_timeline', {'action': 'create', 'title': 'Quiet ' + val})
            quiet_buf = io.StringIO()
            with patch.dict(os.environ, {'LOOP_SLOW_LOCK_MS': val}), patch('sys.stderr', quiet_buf):
                self.mailbox.tick()
            self.assertEqual(quiet_buf.getvalue(), '')

    def test_f1_pending_response_recovers_after_update_busy_exhaustion_without_redispatch(self):
        """F1: Exhausting UPDATE busy retries caches receipt in memory and completes on next tick without re-dispatching."""
        _write_packet(self.mailbox, 'f1-mut', 'manage_timeline', {'action': 'create', 'title': 'OnceOnly'})
        dispatch_calls = []
        real_dispatch = self.mailbox.dispatch

        def counting_dispatch(packet):
            dispatch_calls.append(packet['id'])
            return real_dispatch(packet)

        with patch.object(self.mailbox, 'dispatch', side_effect=counting_dispatch):
            with patch.object(
                self.mailbox, '_persist_mutating_response',
                side_effect=sqlite3.OperationalError('database is locked'),
            ):
                with self.assertRaises(sqlite3.OperationalError):
                    self.mailbox.tick_writes()

            # Dispatch ran exactly once; request still on disk, reply not published, DB row still response=NULL
            self.assertEqual(dispatch_calls, ['f1-mut'])
            self.assertTrue((self.mailbox.root / 'api/requests/f1-mut.json').exists())
            self.assertFalse((self.mailbox.root / 'api/replies/f1-mut.json').exists())
            with self.store.connection() as db:
                row = db.execute('SELECT response FROM tool_requests WHERE id=?', ('f1-mut',)).fetchone()
                self.assertIsNotNone(row)
                self.assertIsNone(row[0])

            # Next tick_writes persists cached response WITHOUT calling dispatch again!
            self.mailbox.tick_writes()
            self.assertEqual(dispatch_calls, ['f1-mut'])
            self.assertFalse((self.mailbox.root / 'api/requests/f1-mut.json').exists())
            reply = core.read_message(self.mailbox.root / 'api/replies/f1-mut.json')
            self.assertTrue(reply['ok'])
            with self.store.connection() as db:
                row = db.execute('SELECT response FROM tool_requests WHERE id=?', ('f1-mut',)).fetchone()
                self.assertEqual(json.loads(row[0]), reply)

    def test_f4_unhashable_action_or_mode_does_not_leak_inflight_or_abort_tick_reads(self):
        """F4: Unhashable JSON values in action/mode/operation classify as mutating cleanly and never leak _inflight."""
        bad_packets = [
            {'tool': 'manage_loop', 'arguments': {'action': ['export']}},
            {'tool': 'check_loop', 'arguments': {'mode': ['validate']}},
            {'tool': 'check_loop', 'arguments': {'mode': 'eval_cases', 'operation': {'k': 'list'}}},
        ]
        for pkt in bad_packets:
            self.assertFalse(_is_read_only_packet(pkt))

        _write_packet(self.mailbox, 'f4-bad', 'manage_loop', {'action': ['export']})
        _write_packet(self.mailbox, 'f4-good-ro', '_platform', {})
        self.mailbox.tick_reads()
        # Wait for read pool to complete f4-good-ro
        deadline = time.time() + 5
        while not (self.mailbox.root / 'api/replies/f4-good-ro.json').exists() and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue((self.mailbox.root / 'api/replies/f4-good-ro.json').exists())
        self.assertNotIn('f4-bad.json', self.mailbox._inflight)

        # Write lane processes f4-bad cleanly and returns invalid_request instead of stranding it
        self.mailbox.tick_writes()
        self.assertFalse((self.mailbox.root / 'api/requests/f4-bad.json').exists())
        bad_reply = core.read_message(self.mailbox.root / 'api/replies/f4-bad.json')
        self.assertFalse(bad_reply['ok'])
        self.assertEqual(bad_reply['error']['code'], 'invalid_request')


if __name__ == '__main__':
    unittest.main()
