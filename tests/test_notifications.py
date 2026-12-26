"""Tests for the unified generic notification pipeline (HTTP webhook + command outlets, presets, backoff, Run fallback)."""
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import notifications
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store


class UnifiedNotificationPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == 'nt'))
        self.addCleanup(self.tmp.cleanup)
        if os.name == 'nt':
            self.addCleanup(gc.collect)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'notify.db')
        self.tools = PlatformTools(self.store)

    def test_webhook_outlet_delivery_and_stop_loss_filtering(self):
        received = []

        class _Hook(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or '0')
                received.append(json.loads(self.rfile.read(length).decode('utf-8')))
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(('127.0.0.1', 0), _Hook)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f'http://127.0.0.1:{srv.server_port}/hook'
            saved = notifications.upsert_named_outlet(self.store, {
                'id': 'ops-group', 'label': 'Ops Group Webhook', 'webhook_url': url, 'is_group': True,
            })
            self.assertEqual(saved['id'], 'ops-group')

            topic = {'timeline_id': 'tl-1', 'title': 'Nightly Eval', 'owner': 'alice',
                     'subscription': {'route': 'ops-group', 'preset': 'core', 'highlight': False}}
            # Group outlets always cap at stop_loss -> completed suppressed, fault delivered
            r_comp = notifications.send_topic_notice(self.store, topic, {'key': 'k1', 'event_kind': 'completed', 'message': 'done'})
            self.assertEqual(r_comp['status'], 'skipped')
            self.assertEqual(len(received), 0)

            r_fault = notifications.send_topic_notice(self.store, topic, {'key': 'k2', 'event_kind': 'fault', 'message': 'OOM on step 42'})
            self.assertTrue(r_fault['delivered'])
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]['event_kind'], 'fault')
            self.assertEqual(received[0]['message'], 'OOM on step 42')
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

    def test_command_outlet_not_sent_backoff_and_default_workspace_fallback(self):
        fail_script = self.root / 'offline_adapter.py'
        fail_script.write_text('import json, sys; sys.stdin.read(); print(json.dumps({"delivered": False, "not_sent": True, "error": "bridge offline"}))\n', encoding='utf-8')
        notifications.upsert_named_outlet(self.store, {
            'id': 'cmd-out', 'label': 'CLI Adapter', 'command': [sys.executable, str(fail_script)], 'owner': 'bob',
        })
        topic = {'timeline_id': 'tl-2', 'title': 'ETL Job', 'owner': 'bob',
                 'subscription': {'route': 'cmd-out', 'preset': 'core', 'highlight': True}}
        res = notifications.send_topic_notice(self.store, topic, {'key': 'k-err', 'event_kind': 'stall', 'message': 'No progress for 20m'})
        self.assertFalse(res['delivered'])
        self.assertEqual(res['status'], 'failed')
        self.assertTrue(res['retryable_not_sent'])
        self.assertIn('next_retry_at', res)

        # Default Run route falls back cleanly to workspace when unconfigured
        route, sender = notifications.sender_for(self.store, {'settings': {}}, 'default')
        self.assertEqual(route, 'workspace')
        self.assertEqual(sender['channel'], 'workspace')

        # Validation rejects channel declaring both webhook_url and command
        with self.assertRaises(Invalid):
            notifications.validate_channels({'bad': {'webhook_url': 'https://example.com', 'command': ['echo', 'hi']}})


if __name__ == '__main__':
    unittest.main()
