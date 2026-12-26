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
from loop_anything.runtime.model import Conflict
from loop_anything.runtime.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent


class ExternalPushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == 'nt'))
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
            LOOP_ANYTHING_IDENTITY_DIR=str(Path(self.tmp.name) / 'identity'),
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


if __name__ == '__main__':
    unittest.main()
