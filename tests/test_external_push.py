"""End-to-end tests for Agent-native external push reporting, heartbeat watchdog, outbox, HTTP gates, and wrap_external.py."""
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import external_reports, monitoring, notifications, timeline_compare, timelines, topic_alerts, topic_view, work
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent


class ExternalPushTests(unittest.TestCase):
    def setUp(self):
        td_kwargs = {'ignore_cleanup_errors': True} if (os.name == 'nt' and sys.version_info >= (3, 10)) else {}
        self.tmp = tempfile.TemporaryDirectory(**td_kwargs)
        self.db_path = Path(self.tmp.name) / 'test.sqlite3'
        self.store = Store(self.db_path)
        self.tools = PlatformTools(self.store)
        external_reports._RATE_BUCKETS.clear()

    def tearDown(self):
        self.store = None
        self.tools = None
        if os.name == 'nt':
            gc.collect()
        self.tmp.cleanup()

    def test_zero_domain_or_im_keywords_in_core_runtime(self):
        forbidden = re.compile(r'\b(loss|epoch|checkpoint|wandb|tensorboard|gpu|f1|auc|feishu|cc_connect|open_id|chat_id)\b', re.I)
        core_files = [
            'loop_anything/runtime/external_reports.py',
            'loop_anything/runtime/topic_alerts.py',
            'loop_anything/runtime/topic_view.py',
            'loop_anything/runtime/notifications.py',
            'loop_anything/runtime/monitoring.py',
            'loop_anything/runtime/work.py',
        ]
        hits = []
        for rel in core_files:
            text = (REPO_ROOT / rel).read_text(encoding='utf-8')
            for lineno, line in enumerate(text.splitlines(), 1):
                m = forbidden.search(line)
                if m:
                    hits.append(f'{rel}:{lineno}: {m.group(0)} -> {line.strip()}')
        self.assertEqual(hits, [], 'Core runtime must stay domain- and IM-free:\n' + '\n'.join(hits))

    def test_tool_surface_has_report_external_and_removes_monitors(self):
        names = {d['name'] for d in self.tools.definitions()}
        self.assertIn('report_external', names)
        self.assertNotIn('manage_monitor', names)
        self.assertNotIn('read_monitor', names)

    def test_external_key_upsert_idempotency_and_migration_lock(self):
        r1 = self.tools.call('report_external', {
            'external_key': 'repo:exp-alpha',
            'report_id': 'rep-001',
            'title': 'Alpha External Experiment',
            'owner': 'alice',
            'tags': ['project:alpha'],
            'stage': 'stage_a',
            'status': 'running',
            'config': {'lr': 2e-5, 'sampling': 'curriculum'},
            'metrics': {'val_score': 0.78},
            'round': {'id': 'r1', 'label': 'Round 1', 'step': 1, 'metrics': {'val_score': 0.78}},
            'summary': 'Round 1 done',
        })
        self.assertTrue(r1['ok'])
        self.assertFalse(r1['duplicate'])
        tl_id = r1['timeline_id']
        self.assertEqual(r1['round_count'], 1)
        self.assertIn('val_score', r1['known_metrics'])

        # Exact duplicate report_id returns duplicate=True without mutating
        r1_dup = self.tools.call('report_external', {
            'external_key': 'repo:exp-alpha',
            'report_id': 'rep-001',
            'title': 'Alpha External Experiment',
            'owner': 'alice',
            'tags': ['project:alpha'],
            'stage': 'stage_a',
            'status': 'running',
            'config': {'lr': 2e-5, 'sampling': 'curriculum'},
            'metrics': {'val_score': 0.78},
            'round': {'id': 'r1', 'label': 'Round 1', 'step': 1, 'metrics': {'val_score': 0.78}},
            'summary': 'Round 1 done',
        })
        self.assertTrue(r1_dup['duplicate'])
        self.assertEqual(r1_dup['timeline_id'], tl_id)

        # Same report_id with conflicting payload raises 409 Conflict
        with self.assertRaises(Conflict):
            external_reports.report(self.store, {
                'external_key': 'repo:exp-alpha',
                'report_id': 'rep-001',
                'summary': 'MUTATED PAYLOAD',
            })

        # Second round reuses the exact same Timeline 1:1
        r2 = self.tools.call('report_external', {
            'external_key': 'repo:exp-alpha',
            'stage': 'stage_b',
            'metrics': {'val_score': 0.84},
            'round': {'id': 'r2', 'label': 'Round 2', 'step': 2, 'metrics': {'val_score': 0.84}},
            'summary': 'Round 2 improved',
        })
        self.assertEqual(r2['timeline_id'], tl_id)
        self.assertEqual(r2['round_count'], 2)

        # Workbench & unified topic read expose sparkline, primary_metric, stages, and handoff
        wb = monitoring.workbench_runs(self.store)
        item = next(t for t in wb['topics_triage'] if t['timeline_id'] == tl_id)
        self.assertEqual(item['source_kind'], 'external_push')
        self.assertEqual(item['sparkline']['values'], [0.78, 0.84])
        self.assertEqual(item['primary_metric']['value'], 0.84)

        topic = topic_view.read_unified_topic(self.store, tl_id)
        self.assertTrue(topic['can_migrate_to_loop'])
        self.assertEqual(len(topic['rounds']), 2)
        self.assertEqual(topic['config']['sampling'], 'curriculum')

        handoff = external_reports.build_migration_handoff(self.store, tl_id)
        self.assertIn(tl_id, handoff['prompt'])
        self.assertEqual(handoff['context']['observed_stages'], ['stage_a', 'stage_b'])
        self.assertIn('val_score', handoff['context']['observed_metrics'])

        # Once active_run_id is set (migrated to native Loop), stray external pushes are rejected with 409 Conflict
        with work.transaction(self.store) as db:
            tl = timelines.get(db, tl_id)
            tl['active_run_id'] = 'r-migrated-native'
            timelines.save(db, tl)
        with self.assertRaises(Conflict):
            external_reports.report(self.store, {'external_key': 'repo:exp-alpha', 'summary': 'stray push'})

    def test_compare_timelines_config_diffs_and_search(self):
        r1 = external_reports.report(self.store, {
            'external_key': 'cmp:run-a', 'title': 'Exp A', 'tags': ['project:cmp'],
            'config': {'lr': 3e-5, 'sampling': 'uniform'}, 'metrics': {'score': 0.71},
            'round': {'id': 'r1', 'step': 1, 'metrics': {'score': 0.71}},
        })
        r2 = external_reports.report(self.store, {
            'external_key': 'cmp:run-b', 'title': 'Exp B', 'tags': ['project:cmp'],
            'config': {'lr': 1.5e-5, 'sampling': 'hard_negative'}, 'metrics': {'score': 0.85},
            'round': {'id': 'r1', 'step': 1, 'metrics': {'score': 0.85}},
        })
        cmp_res = timeline_compare.compare_timelines(self.store, timeline_ids=[r1['timeline_id'], r2['timeline_id']])
        self.assertIn('score', cmp_res['metric_keys'])
        diff_keys = {d['key']: d['values'] for d in cmp_res['config_diffs']}
        self.assertIn('input.lr', diff_keys)
        self.assertIn('input.sampling', diff_keys)
        self.assertEqual(diff_keys['input.sampling'], ['uniform', 'hard_negative'])

        search = timeline_compare.search_timelines(self.store, tag='project:cmp', status='running')
        self.assertEqual(len(search['timelines']), 2)

    def test_push_fault_debounce_zero_outbox_retry_and_heartbeat_watchdog(self):
        sent = []
        fail_first = {'fail': True}

        class _FlakyHook(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or '0')
                body = json.loads(self.rfile.read(length).decode('utf-8'))
                if fail_first['fail']:
                    fail_first['fail'] = False
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(b'bad gateway')
                    return
                sent.append(body)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *_args):
                pass

        hook_srv = ThreadingHTTPServer(('127.0.0.1', 0), _FlakyHook)
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()
        try:
            hook_url = f'http://127.0.0.1:{hook_srv.server_port}/hook'
            notifications.upsert_named_outlet(self.store, {
                'id': 'ops_alert', 'label': 'Ops Alert', 'webhook_url': hook_url, 'is_group': False,
            })

            t0 = 1_700_000_000.0
            res = external_reports.report(self.store, {
                'external_key': 'watch:job1', 'title': 'Overnight Job', 'owner': 'bob',
                'status': 'running', 'heartbeat_ttl_seconds': 60,
                'subscription': {'route': 'ops_alert', 'preset': 'core', 'highlight': True},
                'summary': 'Started',
            }, now=t0)
            tl_id = res['timeline_id']

            # Subscribe verify highlight persists cleanly
            sub_res = topic_view.subscribe_unified_topic(self.store, tl_id, {
                'route': 'ops_alert', 'preset': 'core', 'highlight': True, 'heartbeat_ttl_seconds': 120,
            })
            self.assertTrue(sub_res['subscription']['highlight'])

            # Explicit fault fires immediately (debounce=0); first attempt hits 502 -> stays queued in outbox
            res_err = external_reports.report(self.store, {
                'external_key': 'watch:job1', 'status': 'failed',
                'error': {'key': 'oom', 'summary': 'Worker crashed: OOM', 'excerpt': 'RuntimeError: out of memory'},
            }, now=t0 + 10)
            self.assertEqual(res_err['notices_queued'], 1)
            self.assertEqual(len(sent), 0)

            # Before 60s backoff expires -> not retried yet
            self.assertEqual(len(topic_alerts.drain_topic_notices(self.store, now=t0 + 60)), 0)

            # After 60s backoff expires -> delivers the durable outbox notice!
            drained = topic_alerts.drain_topic_notices(self.store, now=t0 + 75)
            self.assertEqual(len(drained), 1)
            self.assertTrue(drained[0]['delivered'])
            self.assertEqual(len(sent), 1)
            self.assertIn('Worker crashed: OOM', sent[0]['message'])

            # Recover to running, then advance past heartbeat_ttl_seconds -> watchdog marks stalled and sends stall alert
            external_reports.report(self.store, {
                'external_key': 'watch:job1', 'status': 'running', 'heartbeat_ttl_seconds': 120, 'summary': 'Resumed',
            }, now=t0 + 100)
            tick = external_reports.tick_watchdog(self.store, now=t0 + 300, force=True)
            self.assertEqual(tick['stalled'], 1)
            self.assertEqual(len(sent), 2)
            self.assertIn('超过', sent[1]['message'])

            # Manual close resolves stalled state
            ctrl = external_reports.external_control(self.store, tl_id, {'operation': 'close', 'reason': '手动收尾'}, now=t0 + 310)
            self.assertEqual(ctrl['status'], 'completed')
        finally:
            hook_srv.shutdown()
            hook_srv.server_close()

    def test_http_endpoint_security_gates_and_wrap_external_cli(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        srv_env = dict(
            os.environ,
            LOOP_EXTERNAL_REPORT_TOKEN='secret-test-token',
        )
        proc = subprocess.Popen(
            [sys.executable, '-m', 'loop_anything', '--db', str(self.db_path), 'serve', '--space', 'team', '--port', str(port)],
            cwd=str(REPO_ROOT), env=srv_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        try:
            ready = False
            deadline = time.time() + 15.0
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise AssertionError('Server exited early: ' + proc.stderr.read().decode('utf-8', errors='replace'))
                try:
                    with urlopen(f'{base}/api/health', timeout=1) as resp:
                        if resp.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.15)
            self.assertTrue(ready, 'Server did not become healthy in time')

            # 1. Missing token -> 401
            req_no_auth = Request(
                f'{base}/api/external/report',
                data=json.dumps({'external_key': 'http:test1'}).encode(),
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with self.assertRaises(HTTPError) as ctx401:
                urlopen(req_no_auth, timeout=5)
            self.assertEqual(ctx401.exception.code, 401)

            # 2. Oversized payload (> 256 KiB) with valid token -> 413
            big_body = json.dumps({'external_key': 'http:big', 'summary': 'x' * (270 * 1024)}).encode()
            req_big = Request(
                f'{base}/api/external/report',
                data=big_body,
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer secret-test-token'},
                method='POST',
            )
            with self.assertRaises(HTTPError) as ctx413:
                urlopen(req_big, timeout=5)
            self.assertEqual(ctx413.exception.code, 413)

            # 3. Valid token & payload -> 200
            req_ok = Request(
                f'{base}/api/external/report',
                data=json.dumps({'external_key': 'http:ok', 'title': 'HTTP Ok', 'metrics': {'acc': 0.91}}).encode(),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer secret-test-token'},
                method='POST',
            )
            with urlopen(req_ok, timeout=5) as resp:
                payload = json.loads(resp.read().decode())
            self.assertTrue(payload['ok'])
            tl_id = payload['timeline_id']

            # 3b. /api/tools report_external must also enforce Bearer auth (401) and succeed with Bearer token
            req_tools_unauth = Request(
                f'{base}/api/tools',
                data=json.dumps({'tool': 'report_external', 'arguments': {'external_key': 'http:tools-unauth'}}).encode(),
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with self.assertRaises(HTTPError) as ctx_tools_401:
                urlopen(req_tools_unauth, timeout=5)
            self.assertEqual(ctx_tools_401.exception.code, 401)

            req_tools_ok = Request(
                f'{base}/api/tools',
                data=json.dumps({'tool': 'report_external', 'arguments': {'external_key': 'http:tools-ok', 'title': 'Tools OK', 'metrics': {'score': 0.88}}}).encode(),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer secret-test-token'},
                method='POST',
            )
            with urlopen(req_tools_ok, timeout=5) as resp:
                tools_payload = json.loads(resp.read().decode())
            self.assertTrue(tools_payload['ok'])
            self.assertIn('timeline_id', tools_payload)

            # 4. GET /api/external/snippets & GET /api/topics/<id>/handoff
            with urlopen(f'{base}/api/external/snippets', timeout=5) as resp:
                snips = json.loads(resp.read().decode())
            self.assertIn('/api/external/report', snips['endpoint'])
            self.assertIn('wrap_external.py', snips['cli_wrapper'])

            with urlopen(f'{base}/api/topics/{tl_id}/handoff', timeout=5) as resp:
                ho = json.loads(resp.read().decode())
            self.assertIn(tl_id, ho['prompt'])

            # 5. wrap_external.py subprocess smoke test (success with --metrics-file + failure exit code)
            wrapper = REPO_ROOT / 'skills/loop-anything-platform/scripts/wrap_external.py'
            metrics_file = Path(self.tmp.name) / 'metrics.json'
            metrics_file.write_text(json.dumps({'score': 0.93, 'step': 5}), encoding='utf-8')

            ok_proc = subprocess.run(
                [
                    sys.executable, str(wrapper),
                    '--url', base, '--key', 'wrap:smoke-ok', '--title', 'Wrap Smoke OK',
                    '--tag', 'project:wrap', '--metrics-file', str(metrics_file),
                    '--', sys.executable, '-c', 'print("hello wrap")',
                ],
                env=srv_env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

            fail_proc = subprocess.run(
                [
                    sys.executable, str(wrapper),
                    '--url', base, '--key', 'wrap:smoke-fail', '--title', 'Wrap Smoke Fail',
                    '--', sys.executable, '-c', 'import sys; sys.stderr.write("BoomError: bad batch\\n"); sys.exit(2)',
                ],
                env=srv_env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(fail_proc.returncode, 2)

            with urlopen(f'{base}/api/workbench', timeout=5) as resp:
                wb = json.loads(resp.read().decode())
            by_key = {t.get('external_key'): t for t in wb['topics_triage']}
            self.assertEqual(by_key['wrap:smoke-ok']['status'], 'completed')
            self.assertEqual(by_key['wrap:smoke-ok']['primary_metric']['value'], 0.93)
            self.assertEqual(by_key['wrap:smoke-fail']['status'], 'failed')
            self.assertIn('exit 2', by_key['wrap:smoke-fail']['top_anomaly'])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            if proc.stderr:
                proc.stderr.close()


class AuditHardeningTests(unittest.TestCase):
    def setUp(self):
        td_kwargs = {'ignore_cleanup_errors': True} if (os.name == 'nt' and sys.version_info >= (3, 10)) else {}
        self.tmp = tempfile.TemporaryDirectory(**td_kwargs)
        self.db_path = Path(self.tmp.name) / 'audit.sqlite3'
        self.store = Store(str(self.db_path))
        self.tools = PlatformTools(self.store)

    def tearDown(self):
        self.store = None
        self.tools = None
        if os.name == 'nt':
            gc.collect()
        self.tmp.cleanup()

    def test_respond_no_ok_collision_across_new_tools(self):
        r1 = self.tools.respond('report_external', {
            'external_key': 'audit:resp-1',
            'title': 'Respond Check',
            'metrics': {'score': 0.85},
        })
        self.assertTrue(r1['ok'], r1)
        tl_id = r1['timeline_id']

        r2 = self.tools.respond('manage_timeline', {
            'action': 'subscribe',
            'timeline_id': tl_id,
            'route': 'workspace',
            'preset': 'core',
            'highlight': True,
        })
        self.assertTrue(r2['ok'], r2)

        r3 = self.tools.respond('manage_timeline', {
            'action': 'external_control',
            'timeline_id': tl_id,
            'operation': 'close',
            'reason': 'done',
        })
        self.assertTrue(r3['ok'], r3)

        # Start a native run and test observations(put_view) via respond()
        from loop_anything.examples.loops import research
        bp, impls = research()
        pub = self.store.publish(bp, impls)
        run = self.tools.call('start_run', {'request_id': 'req-obs-1', 'key': pub['key'], 'title': 'Obs Run'})
        r4 = self.tools.respond('observations', {
            'action': 'put_view',
            'run_id': run['run_id'],
            'name': 'Live Trend',
            'view': {'summary': 'step 1', 'series': [{'label': 'score', 'points': [[1, 0.72], [2, 0.85]]}]},
        })
        self.assertTrue(r4['ok'], r4)
        self.assertEqual(r4['view']['summary'], 'step 1')

        # Monotonic integer job_id on repeated put_view
        r5 = self.tools.respond('observations', {
            'action': 'put_view',
            'run_id': run['run_id'],
            'name': 'Live Trend',
            'view': {'summary': 'step 2', 'series': [{'label': 'score', 'points': [[1, 0.72], [2, 0.91]]}]},
        })
        self.assertTrue(r5['ok'], r5)
        with self.store.connection() as db:
            row = db.execute("SELECT job_id FROM observation_views WHERE run_id=? AND name='Live Trend'", (run['run_id'],)).fetchone()
            self.assertIsInstance(row[0], int)
            self.assertGreaterEqual(row[0], 2)

        # Reject put_view on ended Run
        with self.store.edit(run['run_id']) as current:
            current['status'] = 'completed'
        r6 = self.tools.respond('observations', {
            'action': 'put_view',
            'run_id': run['run_id'],
            'name': 'Live Trend',
            'view': {'summary': 'late'},
        })
        self.assertFalse(r6['ok'])
        self.assertEqual(r6['error']['code'], 'conflict')

    def test_ref_wildcard_rejection_and_pre_burn_gate_validation(self):
        from loop_anything.interfaces.work_tools import _resolve_run_id_from_ref
        from loop_anything.runtime.timeline_runtime import validate_pre_burn_gate
        from loop_anything.runtime.model import Invalid

        with self.assertRaises(Invalid):
            _resolve_run_id_from_ref(self.store, ref='r-%%%%')
        with self.assertRaises(Invalid):
            _resolve_run_id_from_ref(self.store, ref='r-ab_1')
        with self.assertRaises(Invalid):
            _resolve_run_id_from_ref(self.store, ref='r-xyz1')

        nodes = {'plan': {}, 'exec': {}}
        validate_pre_burn_gate(True, nodes)
        validate_pre_burn_gate({'enabled': True, 'seconds': 60, 'nodes': ['exec'], 'gate_label': 'High-Cost'}, nodes)
        with self.assertRaises(Invalid):
            validate_pre_burn_gate({'seconds': -5}, nodes)
        with self.assertRaises(Invalid):
            validate_pre_burn_gate({'seconds': float('nan')}, nodes)
        with self.assertRaises(Invalid):
            validate_pre_burn_gate({'nodes': ['nonexistent']}, nodes)
        with self.assertRaises(Invalid):
            validate_pre_burn_gate({'unknown_field': 1}, nodes)

    def test_webhook_security_and_optimistic_concurrency(self):
        from loop_anything.runtime import notifications, timelines, work
        from loop_anything.runtime.model import Conflict, Invalid

        with self.assertRaises(Invalid):
            notifications.validate_channels({'bad-meta': {'webhook_url': 'http://169.254.169.254/latest/meta-data'}})
        with self.assertRaises(Invalid):
            notifications.validate_channels({'bad-hdr': {'webhook_url': 'https://example.com/hook', 'headers': {'X-Test': 'ok\r\nEvil: 1'}}})
        with self.assertRaises(Invalid):
            notifications.upsert_named_outlet(self.store, {'id': 'both', 'webhook_url': 'https://example.com/h', 'command': ['echo', '1']})
        with self.assertRaises(Invalid):
            notifications.upsert_named_outlet(self.store, {'id': 'badcmd', 'command': 'not-a-list'})

        # Optimistic concurrency on notification_channels and timelines.update
        self.store.notification_channels({'hook1': {'webhook_url': 'https://example.com/h'}}, revision=0)
        with self.assertRaises(Conflict):
            self.store.notification_channels({'hook2': {'webhook_url': 'https://example.com/h2'}}, revision=0)

        with work.transaction(self.store) as db:
            tl = timelines.create(db, 'obj1', 'con1', 'Rev Check')
        with work.transaction(self.store) as db:
            timelines.update(db, tl['id'], revision=tl['revision'], change={'objective': 'obj2'})
        with self.assertRaises(Conflict):
            with work.transaction(self.store) as db:
                timelines.update(db, tl['id'], revision=tl['revision'], change={'objective': 'stale'})

    def test_search_timelines_supports_external_statuses_and_large_limit(self):
        self.tools.call('report_external', {
            'external_key': 'audit:fail-ext',
            'title': 'Failed Ext',
            'status': 'failed',
            'error': {'key': 'err1', 'summary': 'boom'},
        })
        res = self.tools.call('list_timelines', {'view': 'search', 'status': 'failed', 'limit': 50})
        self.assertGreaterEqual(res['total'], 1)
        self.assertTrue(any(t['title'] == 'Failed Ext' for t in res['timelines']))

    def test_skill_docs_have_no_deleted_tool_references(self):
        skill_root = REPO_ROOT / 'skills' / 'loop-anything-platform'
        forbidden = (
            'work_session', 'collaborate(', 'wait_for', 'manage_wait',
            'lark-cli', 'cc-connect', 'base_readable', 'artifacts.md',
        )
        violations = []
        for path in sorted(skill_root.rglob('*')):
            if not path.is_file() or path.suffix not in ('.md', '.py'):
                continue
            text = path.read_text(encoding='utf-8', errors='replace')
            for needle in forbidden:
                if needle in text:
                    violations.append(f'{path.relative_to(REPO_ROOT)} contains {needle!r}')
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_native_run_deliver_supports_webhook_outlet(self):
        from loop_anything.examples.loops import research
        from loop_anything.runtime.engine import Engine
        received = []

        class _Hook(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                n = int(self.headers.get('Content-Length', '0'))
                received.append(json.loads(self.rfile.read(n).decode()))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        srv = ThreadingHTTPServer(('127.0.0.1', 0), _Hook)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        engine = Engine(self.store)
        try:
            self.store.notification_channels({'team-hook': {'webhook_url': f'http://127.0.0.1:{srv.server_port}/hook'}}, revision=0)
            bp, impls = research()
            pub = self.store.publish(bp, impls)
            created = self.tools.call('start_run', {
                'request_id': 'req-wh-1', 'key': pub['key'], 'title': 'Webhook Native Run',
                'notification_route': 'team-hook',
            })
            run_id = created['run_id']
            with self.store.edit(run_id) as current:
                notice = notifications.enqueue(self.store, current, 'n-wh-1', {'message': 'hello native webhook', 'route': 'team-hook'})
                notice.update(status='sending', token='tok-wh-1', attempt=1)
                snap = json.loads(json.dumps(current))
                notice_copy = json.loads(json.dumps(notice))
            engine.timeline_runtime.deliver(run_id, notice_copy, snap)
            after = self.store.get(run_id)
            row = next(n for n in after['notifications'] if n['id'] == 'n-wh-1')
            self.assertEqual(row['status'], 'delivered', row)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]['message'], 'hello native webhook')
        finally:
            engine.close()
            srv.shutdown()
            srv.server_close()

    def test_per_timeline_run_folding_and_overview_dedup_before_limit(self):
        from loop_anything.examples.loops import research
        bp1, impls1 = research()
        bp1['version'] = '1'
        pub1 = self.store.publish(bp1, impls1)
        bp2, impls2 = research()
        bp2['version'] = '2'
        pub2 = self.store.publish(bp2, impls2)

        # Teammate's older completed Run on its own Timeline
        peer = self.tools.call('start_run', {
            'request_id': 'req-peer-1', 'key': pub1['key'], 'title': 'Peer Task', 'created_by': 'bob',
        })
        with self.store.edit(peer['run_id']) as r:
            r['status'] = 'completed'
            r['last_activity_at'] = 1000.0

        # Busy recurring Timeline with 26 sequential Runs (v1 -> v2)
        first = self.tools.call('start_run', {
            'request_id': 'req-busy-0', 'key': pub1['key'], 'title': 'Cycle 0', 'created_by': 'alice',
        })
        busy_tl = first['timeline_id']
        with self.store.edit(first['run_id']) as r:
            r['status'] = 'completed'
            r['last_activity_at'] = 2000.0
        last_run_id = first['run_id']
        for idx in range(1, 26):
            key = pub2['key'] if idx >= 20 else pub1['key']
            created = self.tools.call('start_run', {
                'request_id': f'req-busy-{idx}', 'key': key, 'title': f'Cycle {idx}',
                'created_by': 'alice', 'timeline_id': busy_tl,
            })
            last_run_id = created['run_id']
            with self.store.edit(last_run_id) as r:
                r['status'] = 'completed'
                r['last_activity_at'] = 2000.0 + idx

        # 1. Default folded list_runs(latest_per_timeline=True) prevents crowding out Peer Task!
        folded = self.tools.call('list_runs', {'latest_per_timeline': True, 'limit': 10})
        self.assertEqual(folded['total'], 2)
        self.assertEqual(len(folded['runs']), 2)
        by_tl = {row['timeline_id']: row for row in folded['runs']}
        self.assertIn(peer['timeline_id'], by_tl)
        self.assertEqual(by_tl[busy_tl]['id'], last_run_id)
        self.assertEqual(by_tl[busy_tl]['timeline_run_count'], 26)
        self.assertEqual(by_tl[busy_tl]['loop_version'], '2')

        # 2. Lazy-load historical Runs for busy_tl via timeline_id filter
        hist = self.tools.call('list_runs', {'timeline_id': busy_tl, 'limit': 10, 'offset': 0})
        self.assertEqual(hist['total'], 26)
        self.assertEqual(len(hist['runs']), 10)
        self.assertEqual(hist['next_offset'], 10)

        # 3. workbench_runs deduplicates BEFORE LIMIT 24 so Peer Task is still visible!
        wb = monitoring.workbench_runs(self.store)
        triage_by_tl = {it['timeline_id']: it for it in wb['topics_triage']}
        self.assertIn(peer['timeline_id'], triage_by_tl)
        self.assertIn(busy_tl, triage_by_tl)
        self.assertEqual(triage_by_tl[busy_tl]['run_count'], 26)

        # 4. timelines.read exposes loop_version and timestamps for each Run
        tl_read = timelines.read(self.store, busy_tl)
        self.assertEqual(len(tl_read['runs']), 26)
        versions = {r['loop_version'] for r in tl_read['runs']}
        self.assertEqual(versions, {'1', '2'})
        self.assertTrue(all(r.get('created_at') is not None for r in tl_read['runs']))

        # 5. Direct store.create on a Timeline whose prior active Run ended advances active_run_id
        fresh_run = self.store.create(pub2['key'], 'Cycle 26 Direct', created_by='alice', timeline_id=busy_tl)
        tl_after = timelines.read(self.store, busy_tl)
        self.assertEqual(tl_after['timeline']['active_run_id'], fresh_run['id'])


class ExternalStepSkeletonTests(unittest.TestCase):
    def setUp(self):
        td_kwargs = {'ignore_cleanup_errors': True} if (os.name == 'nt' and sys.version_info >= (3, 10)) else {}
        self.tmp = tempfile.TemporaryDirectory(**td_kwargs)
        self.db_path = Path(self.tmp.name) / 'steps.sqlite3'
        self.store = Store(self.db_path)
        self.tools = PlatformTools(self.store)
        external_reports._RATE_BUCKETS.clear()

    def tearDown(self):
        self.store = None
        self.tools = None
        if os.name == 'nt':
            gc.collect()
        self.tmp.cleanup()

    def test_step_skeleton_strings_stage_derivation_and_surfaces(self):
        t0 = 1_700_000_000.0
        r1 = external_reports.report(self.store, {
            'external_key': 'pipe:v1',
            'title': 'Multi-Stage Pipeline',
            'owner': 'alice',
            'tags': ['project:pipeline'],
            'status': 'running',
            'stage': 'prepare',
            'steps': ['prepare', 'build', 'evaluate', 'archive'],
            'summary': 'Preparing inputs',
        }, now=t0)
        tl_id = r1['timeline_id']
        self.assertEqual([s['status'] for s in r1['steps']], ['running', 'pending', 'pending', 'pending'])
        self.assertEqual(r1['step_progress']['completed_count'], 0)
        self.assertEqual(r1['step_progress']['total_count'], 4)
        self.assertEqual(r1['step_progress']['active_step'], 'prepare')

        # Subsequent report sends ONLY stage + status (without repeating steps)
        r2 = external_reports.report(self.store, {
            'external_key': 'pipe:v1',
            'status': 'running',
            'stage': 'evaluate',
            'summary': 'Evaluating candidates',
        }, now=t0 + 10)
        self.assertEqual([s['status'] for s in r2['steps']], ['completed', 'completed', 'running', 'pending'])
        self.assertEqual(r2['step_progress']['completed_count'], 2)
        self.assertEqual(r2['step_progress']['total_count'], 4)
        self.assertEqual(r2['step_progress']['active_step'], 'evaluate')

        # topic_view exposes normalized steps + step_progress
        topic = topic_view.read_unified_topic(self.store, tl_id)
        self.assertEqual([s['id'] for s in topic['steps']], ['prepare', 'build', 'evaluate', 'archive'])
        self.assertEqual([s['status'] for s in topic['steps']], ['completed', 'completed', 'running', 'pending'])
        self.assertEqual(topic['step_progress']['completed_count'], 2)
        self.assertEqual(topic['step_progress']['active_step'], 'evaluate')

        # monitoring.workbench_runs exposes steps + step_progress for Overview cards
        wb = monitoring.workbench_runs(self.store)
        card = next(t for t in wb['topics_triage'] if t['timeline_id'] == tl_id)
        self.assertEqual(len(card['steps']), 4)
        self.assertEqual(card['step_progress']['completed_count'], 2)
        self.assertEqual(card['step_progress']['total_count'], 4)
        self.assertEqual(card['step_progress']['active_step'], 'evaluate')

        # build_migration_handoff includes Agent-declared step skeleton in context and prompt
        handoff = external_reports.build_migration_handoff(self.store, tl_id)
        self.assertEqual([s['id'] for s in handoff['context']['steps']], ['prepare', 'build', 'evaluate', 'archive'])
        self.assertEqual(handoff['context']['step_progress']['completed_count'], 2)
        self.assertIn('prepare(completed) -> build(completed) -> evaluate(running) -> archive(pending)', handoff['prompt'])

        # Stage failure maps matching step to failed, prior stay completed, later stay pending
        r3 = external_reports.report(self.store, {
            'external_key': 'pipe:v1',
            'status': 'failed',
            'stage': 'evaluate',
            'error': 'Threshold check failed',
        }, now=t0 + 20)
        self.assertEqual([s['status'] for s in r3['steps']], ['completed', 'completed', 'failed', 'pending'])
        self.assertEqual(r3['step_progress']['failed_count'], 1)
        self.assertEqual(r3['step_progress']['active_step'], 'evaluate')
        self.assertEqual(r3['step_progress']['active_step_status'], 'failed')

        # Recovery and final stage completion marks all steps completed
        r4 = external_reports.report(self.store, {
            'external_key': 'pipe:v1',
            'status': 'completed',
            'stage': 'archive',
            'summary': 'All stages finished',
        }, now=t0 + 30)
        self.assertEqual([s['status'] for s in r4['steps']], ['completed', 'completed', 'completed', 'completed'])
        self.assertEqual(r4['step_progress']['completed_count'], 4)
        self.assertIsNone(r4['step_progress']['active_step'])

    def test_step_skeleton_explicit_precedence_partial_merge_watchdog_and_close(self):
        t0 = 1_700_001_000.0
        r1 = external_reports.report(self.store, {
            'external_key': 'pipe:explicit',
            'report_id': 'step-rep-1',
            'title': 'Explicit Step Statuses',
            'status': 'running',
            'stage': 'run',
            'heartbeat_ttl_seconds': 60,
            'steps': [
                {'id': 'prepare', 'label': 'Prepare Data', 'status': 'completed', 'summary': '120 items'},
                {'id': 'lint', 'label': 'Lint Check', 'status': 'skipped', 'summary': 'cached'},
                {'id': 'run', 'label': 'Execute Task'},
                'evaluate',
            ],
        }, now=t0)
        tl_id = r1['timeline_id']
        self.assertEqual([s['status'] for s in r1['steps']], ['completed', 'skipped', 'running', 'pending'])
        self.assertEqual(r1['steps'][0]['label'], 'Prepare Data')
        self.assertEqual(r1['steps'][1]['summary'], 'cached')
        self.assertEqual(r1['step_progress']['skipped_count'], 1)
        self.assertEqual(r1['step_progress']['active_step_label'], 'Execute Task')

        # Duplicate report_id preserves steps & step_progress cleanly
        r1_dup = external_reports.report(self.store, {
            'external_key': 'pipe:explicit',
            'report_id': 'step-rep-1',
            'title': 'Explicit Step Statuses',
            'status': 'running',
            'stage': 'run',
            'heartbeat_ttl_seconds': 60,
            'steps': [
                {'id': 'prepare', 'label': 'Prepare Data', 'status': 'completed', 'summary': '120 items'},
                {'id': 'lint', 'label': 'Lint Check', 'status': 'skipped', 'summary': 'cached'},
                {'id': 'run', 'label': 'Execute Task'},
                'evaluate',
            ],
        }, now=t0 + 1)
        self.assertTrue(r1_dup['duplicate'])
        self.assertEqual([s['status'] for s in r1_dup['steps']], ['completed', 'skipped', 'running', 'pending'])

        # Partial step object update keeps the full 4-step skeleton and preserves label; explicit status wins over run status
        r2 = external_reports.report(self.store, {
            'external_key': 'pipe:explicit',
            'status': 'running',
            'steps': [{'id': 'run', 'status': 'failed', 'summary': 'worker exited 1'}],
        }, now=t0 + 5)
        self.assertEqual([s['id'] for s in r2['steps']], ['prepare', 'lint', 'run', 'evaluate'])
        self.assertEqual([s['status'] for s in r2['steps']], ['completed', 'skipped', 'failed', 'pending'])
        self.assertEqual(r2['steps'][2]['label'], 'Execute Task')
        self.assertEqual(r2['steps'][2]['summary'], 'worker exited 1')

        # Advancing stage later never overwrites explicit skipped/failed steps
        r3 = external_reports.report(self.store, {
            'external_key': 'pipe:explicit',
            'status': 'running',
            'stage': 'evaluate',
        }, now=t0 + 10)
        self.assertEqual([s['status'] for s in r3['steps']], ['completed', 'skipped', 'failed', 'running'])

        # Clearing explicit status on 'run' lets auto-derivation infer completed (prior to evaluate)
        r4 = external_reports.report(self.store, {
            'external_key': 'pipe:explicit',
            'status': 'running',
            'steps': [{'id': 'run', 'status': None, 'summary': ''}],
        }, now=t0 + 15)
        self.assertEqual([s['status'] for s in r4['steps']], ['completed', 'skipped', 'completed', 'running'])
        self.assertEqual(r4['steps'][2]['summary'], '')

        # Watchdog stall marks active derived step failed; heartbeat recovers it back to running
        tick = external_reports.tick_watchdog(self.store, now=t0 + 120, force=True)
        self.assertEqual(tick['stalled'], 1)
        stalled_topic = topic_view.read_unified_topic(self.store, tl_id)
        self.assertEqual([s['status'] for s in stalled_topic['steps']], ['completed', 'skipped', 'completed', 'failed'])

        hb = external_reports.report(self.store, {'external_key': 'pipe:explicit', 'heartbeat': True}, now=t0 + 130)
        self.assertEqual([s['status'] for s in hb['steps']], ['completed', 'skipped', 'completed', 'running'])

        # Manual close updates derived active step to completed while keeping explicit skipped intact
        external_reports.external_control(self.store, tl_id, {'operation': 'close', 'reason': 'done'}, now=t0 + 140)
        closed_topic = topic_view.read_unified_topic(self.store, tl_id)
        self.assertEqual([s['status'] for s in closed_topic['steps']], ['completed', 'skipped', 'completed', 'completed'])

    def test_step_skeleton_validation_limits_and_tool_surface(self):
        # Reject invalid shapes, > 30 steps, duplicates, empty IDs, and bad status
        for bad in (
            'prepare,run',
            [f'step-{i}' for i in range(31)],
            ['prepare', '   '],
            [{'label': 'Missing ID'}],
            [{'id': 'a', 'status': 'unknown_state'}],
            ['prepare', 'run', 'prepare'],
            [123],
        ):
            with self.assertRaises(Invalid, msg=f'Expected Invalid for steps={bad!r}'):
                external_reports.report(self.store, {'external_key': 'pipe:bad', 'steps': bad})

        # Exactly 30 steps is accepted cleanly
        thirty = [f's{i}' for i in range(30)]
        ok30 = external_reports.report(self.store, {'external_key': 'pipe:max30', 'steps': thirty, 'stage': 's0'})
        self.assertEqual(len(ok30['steps']), 30)
        self.assertEqual(ok30['steps'][0]['status'], 'running')
        self.assertEqual(ok30['steps'][29]['status'], 'pending')

        # Empty steps list clears declared skeleton
        cleared = external_reports.report(self.store, {'external_key': 'pipe:max30', 'steps': []})
        self.assertEqual(cleared['steps'], [])
        self.assertIsNone(cleared['step_progress'])

        # When PlatformTools schema exposes 'steps' (integrated work_tools.py), verify tool dispatch end-to-end
        tool_def = next(d for d in self.tools.definitions() if d['name'] == 'report_external')
        if 'steps' in tool_def['inputSchema']['properties']:
            tool_res = self.tools.call('report_external', {
                'external_key': 'pipe:via-tool',
                'stage': 'run',
                'status': 'running',
                'steps': ['prepare', {'id': 'run', 'label': 'Run Step', 'summary': 'active'}, 'verify'],
            })
            self.assertEqual([s['status'] for s in tool_res['steps']], ['completed', 'running', 'pending'])

    def test_wrap_external_steps_cli_flag(self):
        import importlib.util
        wrapper_path = REPO_ROOT / 'skills/loop-anything-platform/scripts/wrap_external.py'
        spec = importlib.util.spec_from_file_location('_test_wrap_external', wrapper_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod._parse_steps(' prepare , run , evaluate , run , '), ['prepare', 'run', 'evaluate'])
        self.assertEqual(len(mod._parse_steps(','.join(f's{i}' for i in range(40)))), 30)

        sent_payloads = []
        orig_send = mod._send_report
        mod._send_report = lambda url, payload, token='': sent_payloads.append(payload)
        try:
            rc = mod.main([
                '--url', 'http://127.0.0.1:9',
                '--key', 'wrap:steps-smoke',
                '--title', 'Wrapped Pipeline',
                '--steps', 'prepare,run,evaluate',
                '--', sys.executable, '-c', 'print("ok")',
            ])
        finally:
            mod._send_report = orig_send

        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0]['steps'], ['prepare', 'run', 'evaluate'])
        self.assertEqual(sent_payloads[0]['status'], 'running')
        self.assertEqual(sent_payloads[-1]['status'], 'completed')

        # Replay captured payloads into runtime: initial running -> final completed marks all 3 steps completed
        r_start = external_reports.report(self.store, sent_payloads[0])
        self.assertEqual([s['status'] for s in r_start['steps']], ['pending', 'pending', 'pending'])
        r_end = external_reports.report(self.store, sent_payloads[-1])
        self.assertEqual([s['status'] for s in r_end['steps']], ['completed', 'completed', 'completed'])
        self.assertEqual(r_end['step_progress']['completed_count'], 3)
        self.assertEqual(r_end['step_progress']['total_count'], 3)

    def test_web_step_progress_rail_and_overview_pill_xss_safe(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));
const ctx = vm.createContext({
  Date, Intl, URL, URLSearchParams,
  document: {addEventListener() {}, querySelector: () => null, querySelectorAll: () => []},
  window: {addEventListener() {}},
  $: () => null,
  page: 'overview',
  activeRoute: {type: 'overview'},
  esc,
  runDate: v => String(v),
  routeHash: r => '#' + r.type + (r.id ? '/' + r.id : ''),
  navLink: (r, l) => `<a href="#${r.type}">${esc(l)}</a>`,
  badge: s => `<span class="badge">${esc(s)}</span>`,
  readerJSON: () => '',
  toast() {},
  safely: fn => fn(),
});
vm.runInContext(fs.readFileSync('loop_anything/web/work.js', 'utf8'), ctx);

const steps = [
  {id: 'prep', label: 'Prepare', status: 'completed', summary: 'loaded'},
  {id: 'skip', label: 'Lint', status: 'skipped', summary: 'cached'},
  {id: 'eval', label: '<img src=x onerror=alert(1)>', status: 'running', summary: 'batch "2/4" <script>x</script>'},
  {id: 'fail', label: 'Verify', status: 'failed', summary: 'exit 2'},
  {id: 'ship', label: 'Archive', status: 'pending" onclick="evil()', summary: ''},
];
const stepProgress = {
  completed_count: 1, total_count: 5, running_count: 1, failed_count: 1, skipped_count: 1, pending_count: 1,
  active_step: 'eval', active_step_label: '<img src=x onerror=alert(1)>', active_step_status: 'running',
};

const panelHtml = ctx.renderExternalTopicPanelHTML({
  source_kind: 'external_push',
  status: 'running',
  status_label: '运行中',
  stage: 'eval',
  headline: 'Working',
  steps,
  step_progress: stepProgress,
  incidents: [],
  config: {},
  charts: [],
  rounds: [],
  artifacts: [],
}, 'tl-1');

assert.match(panelHtml, /ext-step-rail-card/);
assert.match(panelHtml, /ext-step-node is-completed/);
assert.match(panelHtml, /ext-step-node is-skipped/);
assert.match(panelHtml, /ext-step-node is-running/);
assert.match(panelHtml, /ext-step-node is-failed/);
assert.match(panelHtml, /ext-step-node is-pending/);
assert.match(panelHtml, /&lt;img src=x onerror=alert\(1\)&gt;/);
assert.match(panelHtml, /&lt;script&gt;x&lt;\/script&gt;/);
assert.doesNotMatch(panelHtml, /<script>|<img src=x|onclick="evil/);

const emptyPanel = ctx.renderExternalTopicPanelHTML({
  source_kind: 'external_push', status: 'running', steps: [], step_progress: null,
}, 'tl-empty');
assert.doesNotMatch(emptyPanel, /ext-step-rail-card/);

const overviewHtml = ctx.workOverviewHTML({
  topics_triage: [{
    id: 'tl-1', timeline_id: 'tl-1', source_kind: 'external_push', title: 'Pipeline Job',
    status: 'running', urgency_bucket: 'active', steps, step_progress: stepProgress,
  }, {
    id: 'tl-2', timeline_id: 'tl-2', source_kind: 'external_push', title: 'Plain Job',
    status: 'running', urgency_bucket: 'active', steps: [], step_progress: null,
  }],
});
assert.match(overviewHtml, /step-progress-pill is-failed/);
assert.match(overviewHtml, /1\/5 · &lt;img src=x onerror=alert\(1\)&gt;/);
assert.doesNotMatch(overviewHtml, /<img src=x/);
console.log('WEB_STEP_RAIL_OK');
"""
        proc = subprocess.run(['node', '-e', script], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn('WEB_STEP_RAIL_OK', proc.stdout)

    def test_topic_view_exposes_cockpit_metadata_and_sanitizes_incident_traceback(self):
        res = external_reports.report(self.store, {
            'external_key': 'cockpit:ext-meta',
            'title': 'External Cockpit Meta',
            'objective': 'Reach target benchmark',
            'constraints': 'Keep runtime under 2h',
            'status': 'running',
            'stage': 'eval',
            'heartbeat_ttl_seconds': 600,
        })
        tl_id = res['timeline_id']
        raw_tb = (
            'Traceback (most recent call last):\n'
            '  File "/runner/job.py", line 17, in run\n'
            '    step()\n'
            '    ^^^^^^\n'
            'ValueError: Invalid batch checksum\n'
        )
        truncated_summary = 'Traceback (most recent call last):\n  File "/runner/job.py", line 17, in run'
        external_reports.report(self.store, {
            'external_key': 'cockpit:ext-meta',
            'status': 'failed',
            'stage': 'eval',
            'summary': raw_tb,
            'error': {'key': 'checksum', 'summary': truncated_summary, 'excerpt': raw_tb},
        })
        topic = topic_view.read_unified_topic(self.store, tl_id)
        self.assertEqual(topic['objective'], 'Reach target benchmark')
        self.assertEqual(topic['constraints'], 'Keep runtime under 2h')
        self.assertIsInstance(topic['created_at'], float)
        self.assertGreater(topic['created_at'], 0)
        self.assertIn('stall_deadline_at', topic)
        self.assertEqual(topic['incidents'][0]['summary'], 'ValueError: Invalid batch checksum')
        self.assertEqual(topic['headline'], 'ValueError: Invalid batch checksum')


if __name__ == '__main__':
    unittest.main()
