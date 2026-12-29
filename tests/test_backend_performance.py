"""Backend performance contract tests: HTTP/1.1 + Weak ETag, summary APIs, SQLite triggers/indexes, embedded topics, and scheduling parity."""
import base64
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from loop_anything.examples.loops import research
from loop_anything.interfaces import server as server_mod
from loop_anything.interfaces.agent_tasks import task_list
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.packaging.packages import install as install_pkg, make_archive, set_alias
from loop_anything.runtime import business_state, external_reports, monitoring, observations, service_host, timelines, topic_view
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.store import Store


def _start_live_http_server(store, engine):
    """Launch the real ThreadingHTTPServer on an ephemeral loopback port for HTTP/1.1 keep-alive tests."""
    holder = {}
    ready = threading.Event()

    class _DummyHost:
        def __init__(self, *_a, **_kw):
            pass

        def start(self):
            return self

        def close(self):
            pass

    orig_serve_forever = server_mod.ThreadingHTTPServer.serve_forever

    def _capture_and_serve(srv_self, *args, **kwargs):
        holder['server'] = srv_self
        ready.set()
        return orig_serve_forever(srv_self, *args, **kwargs)

    def _runner():
        with (
            patch.object(server_mod.ThreadingHTTPServer, 'serve_forever', _capture_and_serve),
            patch.object(service_host, 'ServiceHost', _DummyHost),
            patch('builtins.print'),
        ):
            server_mod.serve(store, engine, 0, host='127.0.0.1')

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    if not ready.wait(5):
        raise RuntimeError('Test HTTP server failed to start')
    srv = holder['server']

    def close():
        srv.shutdown()
        thread.join(timeout=5)

    return srv.server_port, srv, close


class BackendPerformanceContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'platform.sqlite3'
        self.store = Store(self.db_path)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.tools = PlatformTools(self.store, engine=self.engine)

    def test_http11_keep_alive_weak_etag_304_and_no_store(self):
        port, srv, close_srv = _start_live_http_server(self.store, self.engine)
        self.addCleanup(close_srv)
        self.assertTrue(srv.daemon_threads)

        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)

        # 1. First GET returns 200 with HTTP/1.1, Cache-Control: no-store, and Weak ETag
        conn.request('GET', '/api/health')
        r1 = conn.getresponse()
        body1 = json.loads(r1.read().decode('utf-8'))
        sock_fd_1 = conn.sock.fileno()
        self.assertEqual(r1.version, 11)
        self.assertEqual(r1.status, 200)
        self.assertEqual(r1.getheader('Cache-Control'), 'no-store')
        etag = r1.getheader('ETag')
        self.assertIsNotNone(etag)
        self.assertTrue(etag.startswith('W/"'))
        self.assertTrue(body1['ok'])

        # 2. Second request on SAME TCP connection with exact Weak ETag returns 304 + empty body
        conn.request('GET', '/api/health', headers={'If-None-Match': etag})
        r2 = conn.getresponse()
        raw2 = r2.read()
        self.assertEqual(conn.sock.fileno(), sock_fd_1)
        self.assertEqual(r2.status, 304)
        self.assertEqual(raw2, b'')
        self.assertEqual(r2.getheader('ETag'), etag)
        self.assertEqual(r2.getheader('Cache-Control'), 'no-store')
        self.assertEqual(r2.getheader('Content-Length'), '0')

        # 3. Strong/bare tag, comma-separated list, and wildcard '*' all match
        bare = etag[2:]
        for inm in (bare, f'"unrelated", {etag}', '*'):
            conn.request('GET', '/api/health', headers={'If-None-Match': inm})
            resp = conn.getresponse()
            self.assertEqual(resp.read(), b'')
            self.assertEqual(resp.status, 304)
            self.assertEqual(conn.sock.fileno(), sock_fd_1)

        # 4. Non-matching ETag returns 200 with full JSON body on same keep-alive socket
        conn.request('GET', '/api/health', headers={'If-None-Match': 'W/"0000000000000000"'})
        r5 = conn.getresponse()
        body5 = json.loads(r5.read().decode('utf-8'))
        self.assertEqual(r5.status, 200)
        self.assertEqual(body5, body1)
        self.assertEqual(conn.sock.fileno(), sock_fd_1)

    def test_catalog_and_drafts_summary_no_timeline_guide_and_keep_awake_cache(self):
        bp, impls = research()
        bp['guide'] = {'purpose': 'Run controlled ML ablations'}
        # Mark one node unbound (empty options dict) and delete another node's implementation
        impls['finish'] = {'options': {}, 'default': None}
        impls.pop('predict', None)
        installed = install_pkg(self.store, make_archive({'loop_definition': bp, 'implementations': impls}))
        set_alias(self.store, 'research-prod', installed['key'], note='stable')

        asset_b64 = base64.b64encode(b'print("heavy asset payload")\n' * 100).decode('ascii')
        draft = self.store.save_draft(
            bp, impls, assets=[{'path': 'scripts/heavy.py', 'base64': asset_b64, 'executable': True}],
        )

        port, _srv, close_srv = _start_live_http_server(self.store, self.engine)
        self.addCleanup(close_srv)
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)

        # Full /api/catalog has NO timeline_guide and preserves full loop_definition/implementations
        conn.request('GET', '/api/catalog')
        r_full = conn.getresponse()
        full_cat = json.loads(r_full.read().decode('utf-8'))
        self.assertEqual(len(full_cat), 1)
        self.assertNotIn('timeline_guide', full_cat[0])
        self.assertIn('nodes', full_cat[0]['loop_definition'])
        self.assertIn('implementations', full_cat[0])

        # /api/catalog?summary=true returns exact slim summary contract
        conn.request('GET', '/api/catalog?summary=true')
        r_sum = conn.getresponse()
        sum_cat = json.loads(r_sum.read().decode('utf-8'))
        self.assertEqual(len(sum_cat), 1)
        item = sum_cat[0]
        self.assertEqual(
            set(item.keys()),
            {'key', 'archived_at', 'package_key', 'aliases', 'loop_definition', 'node_count', 'bound_node_count'},
        )
        self.assertEqual(item['key'], installed['key'])
        self.assertEqual(item['package_key'], installed['key'])
        self.assertEqual([a['alias'] for a in item['aliases']], ['research-prod'])
        self.assertEqual(item['loop_definition'], {
            'id': bp['id'],
            'name': bp['name'],
            'version': bp['version'],
            'description': bp['description'],
            'guide': {'purpose': 'Run controlled ML ablations'},
        })
        self.assertEqual(item['node_count'], len(bp['nodes']))
        self.assertEqual(item['bound_node_count'], len(bp['nodes']) - 2)

        # /api/drafts?summary=true omits base64 assets & node bodies; default /api/drafts keeps them
        conn.request('GET', '/api/drafts?summary=true')
        sum_drafts = json.loads(conn.getresponse().read().decode('utf-8'))
        self.assertEqual(len(sum_drafts), 1)
        self.assertEqual(set(sum_drafts[0].keys()), {'id', 'revision', 'updated_at', 'archived_at', 'loop_definition'})
        self.assertEqual(sum_drafts[0]['id'], draft['id'])
        self.assertEqual(sum_drafts[0]['loop_definition'], {'id': bp['id'], 'name': bp['name'], 'version': bp['version']})

        conn.request('GET', '/api/drafts')
        full_drafts = json.loads(conn.getresponse().read().decode('utf-8'))
        self.assertEqual(len(full_drafts[0]['assets']), 1)

        # keep_awake caches reads and invalidates on writes
        self.assertTrue(self.store.keep_awake(default=True))
        self.assertFalse(self.store.keep_awake(default=False))
        with patch.object(self.store, 'connection', side_effect=AssertionError('should use cache')):
            self.assertTrue(self.store.keep_awake(default=True))
            self.assertFalse(self.store.keep_awake(default=False))
        self.assertFalse(self.store.keep_awake(False))
        with patch.object(self.store, 'connection', side_effect=AssertionError('should use cached False')):
            self.assertFalse(self.store.keep_awake(default=True))
        self.assertTrue(self.store.keep_awake(True))

    def test_loop_definition_meta_triggers_and_backfill(self):
        # Positional 4-column INSERT stays 100% compatible and fires AFTER INSERT trigger
        doc_v1 = json.dumps({'id': 'meta-loop', 'name': 'Meta Loop v1', 'version': '1'})
        doc_v2 = json.dumps({'id': 'meta-loop', 'name': 'Meta Loop v2', 'version': '2'})
        with self.store.connection() as db:
            db.execute('INSERT INTO loop_definitions VALUES (?,?,?,?)', ('k1', 'd1', doc_v1, '{}'))
            db.commit()
            row = db.execute('SELECT key, loop_id, loop_name, version FROM loop_definition_meta WHERE key=?', ('k1',)).fetchone()
            self.assertEqual(tuple(row), ('k1', 'meta-loop', 'Meta Loop v1', '1'))

            # UPDATE trigger syncs metadata
            db.execute('UPDATE loop_definitions SET document=? WHERE key=?', (doc_v2, 'k1'))
            db.commit()
            row = db.execute('SELECT key, loop_id, loop_name, version FROM loop_definition_meta WHERE key=?', ('k1',)).fetchone()
            self.assertEqual(tuple(row), ('k1', 'meta-loop', 'Meta Loop v2', '2'))

            # Simulate legacy DB missing meta row + stale orphan row; re-opening Store backfills & cleans
            db.execute('DELETE FROM loop_definition_meta')
            db.execute("INSERT INTO loop_definition_meta VALUES ('orphan', 'x', 'y', '0')")
            db.commit()

        Store(self.db_path)
        with self.store.connection() as db:
            rows = [tuple(r) for r in db.execute('SELECT key, loop_id, loop_name, version FROM loop_definition_meta ORDER BY key')]
            self.assertEqual(rows, [('k1', 'meta-loop', 'Meta Loop v2', '2')])

            # DELETE trigger removes row
            db.execute('DELETE FROM loop_definitions WHERE key=?', ('k1',))
            db.commit()
            self.assertIsNone(db.execute('SELECT 1 FROM loop_definition_meta WHERE key=?', ('k1',)).fetchone())

    def test_topics_embedded_detail_meta_only_and_external(self):
        bp, impls = research()
        published = self.store.publish(bp, impls)
        started = self.tools.call('start_run', {
            'request_id': 'req-topic-native',
            'key': published['key'],
            'title': 'Native Topic Run',
            'created_by': 'alice',
            'objective': 'Measure embedded topic detail',
        })
        tl_id = started['timeline_id']
        run_id = started['run_id']
        self.tools.call('append_timeline', {
            'timeline_id': tl_id, 'key': 'note-1', 'text': 'Initial experiment progress', 'kind': 'progress',
        })

        ext_res = external_reports.report(self.store, {
            'external_key': 'team/ext-embed-1',
            'title': 'External Topic',
            'status': 'running',
            'summary': 'Epoch 1 complete',
            'metrics': {'acc': 0.88},
        })
        ext_tl_id = ext_res['timeline_id']

        # Direct Python caller defaults to include_detail=False
        light = topic_view.read_unified_topic(self.store, tl_id, engine=self.engine)
        self.assertNotIn('entries', light)
        self.assertNotIn('workspace_run', light)

        port, _srv, close_srv = _start_live_http_server(self.store, self.engine)
        self.addCleanup(close_srv)
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)

        # GET /api/topics/<native_id> embeds timeline detail + workspace_run in 1 RTT
        conn.request('GET', f'/api/topics/{tl_id}')
        native_data = json.loads(conn.getresponse().read().decode('utf-8'))
        self.assertEqual(native_data['source_kind'], 'native_run')
        self.assertIsInstance(native_data['entries'], list)
        self.assertTrue(any(e.get('key') == 'note-1' for e in native_data['entries']))
        for key in ('timeline', 'runs', 'recent_entries', 'has_more', 'cursor', 'progress', 'observations', 'business_state', 'results'):
            self.assertIn(key, native_data)
        self.assertIn('workspace_run', native_data)
        self.assertEqual(native_data['workspace_run']['id'], run_id)

        # GET /api/topics/<native_id>?meta_only=1 omits heavy detail & workspace_run
        conn.request('GET', f'/api/topics/{tl_id}?meta_only=1')
        meta_data = json.loads(conn.getresponse().read().decode('utf-8'))
        self.assertEqual(meta_data['topic_id'], tl_id)
        self.assertNotIn('entries', meta_data)
        self.assertNotIn('workspace_run', meta_data)

        # GET /api/topics/<ext_id> embeds entries without workspace_run
        conn.request('GET', f'/api/topics/{ext_tl_id}')
        ext_data = json.loads(conn.getresponse().read().decode('utf-8'))
        self.assertEqual(ext_data['source_kind'], 'external_push')
        self.assertIsInstance(ext_data['entries'], list)
        self.assertNotIn('workspace_run', ext_data)

    def test_list_timelines_active_run_user_action_and_groups(self):
        bp, impls = research()
        published = self.store.publish(bp, impls)
        started = self.tools.call('start_run', {
            'request_id': 'req-tl-list-1',
            'key': published['key'],
            'title': 'Active Waiting Run',
            'created_by': 'bob',
        })
        run_id = started['run_id']
        tl_id = started['timeline_id']
        with self.store.edit(run_id) as run:
            entry_tid = next(iter(run['tasks']))
            run['tasks'][entry_tid]['status'] = 'waiting_user'
            run['task_dispositions'][entry_tid] = {'reason': 'Confirm GPU allocation'}

        unbound = self.tools.call('manage_timeline', {'action': 'create', 'title': 'Temp Research', 'objective': 'Explore'})
        unbound_id = unbound['timeline']['id']

        listed = timelines.list_timelines(self.store, limit=20)
        by_id = {item['id']: item for item in listed['timelines']}
        self.assertIn(tl_id, by_id)
        self.assertIn(unbound_id, by_id)

        managed = by_id[tl_id]
        self.assertEqual(managed['active_run']['id'], run_id)
        self.assertEqual(managed['active_run']['title'], 'Active Waiting Run')
        self.assertEqual(managed['active_run']['status'], 'running')
        self.assertEqual(managed['active_run']['created_by'], 'bob')
        self.assertEqual(managed['active_run']['attention_count'], 1)
        self.assertEqual(managed['user_action'], {'task_id': entry_tid, 'label': 'Confirm GPU allocation'})
        self.assertNotIn('active_run', by_id[unbound_id])

        groups_by_loop = {g['loop_id']: g for g in listed['groups']}
        self.assertEqual(groups_by_loop[bp['id']]['count'], 1)
        self.assertEqual(groups_by_loop[bp['id']]['name'], bp['name'])
        self.assertEqual(groups_by_loop[None]['count'], 1)
        self.assertEqual(groups_by_loop[None]['name'], '临时工作')

    def test_scheduling_list_parity_and_idle_observations_collect(self):
        bp, impls = research()
        published = self.store.publish(bp, impls)

        r_running = self.store.create(published['key'], 'Running')['id']
        r_paused_idle = self.store.create(published['key'], 'Paused Idle')['id']
        r_paused_term = self.store.create(published['key'], 'Paused Term')['id']
        r_done_idle = self.store.create(published['key'], 'Done Idle')['id']
        r_done_notif = self.store.create(published['key'], 'Done Pending Notif')['id']

        with self.store.edit(r_paused_idle) as r:
            r['status'] = 'paused'
        with self.store.edit(r_paused_term) as r:
            r['status'] = 'paused'
            r['settings']['termination_signal'] = 'stop now'
        with self.store.edit(r_done_idle) as r:
            r['status'] = 'completed'
            r['notifications'].append({'id': 'n-sent', 'status': 'sent', 'message': 'done'})
        with self.store.edit(r_done_notif) as r:
            r['status'] = 'completed'
            r['notifications'].append({'id': 'n-pend', 'status': 'pending', 'message': 'alert'})

        sched = {item['id']: item['status'] for item in self.store.scheduling_list()}
        self.assertEqual(sched, {
            r_running: 'running',
            r_paused_term: 'paused',
            r_done_notif: 'completed',
        })

        # Drain any initial platform_events, then confirm idle observations.collect() opens ZERO write transactions
        observations.collect(self.store)
        with patch('loop_anything.runtime.work.transaction', side_effect=AssertionError('idle collect must not start write tx')):
            self.assertEqual(observations.collect(self.store), [])

    def test_workspace_pending_task_consumes_committed_record_without_invalid_input(self):
        """F8: read_workspace loads full values for records referenced by pending tasks so resolve_inputs never raises KeyError('value')."""
        bp = {
            'schema_version': 2,
            'id': 'f8-record-chain',
            'name': 'F8 Record Chain',
            'version': '1.0.0',
            'handbook': {'name': 'F8', 'instructions': 'Test record chain.'},
            'records': {
                'Data': {
                    'type': 'object',
                    'properties': {'metric': {'type': 'number'}},
                    'required': ['metric'],
                },
                'Done': {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok']},
            },
            'nodes': {
                'produce': {
                    'label': 'Produce',
                    'instructions': 'Produce data.',
                    'inputs': {},
                    'outputs': {'data': {'record_type': 'Data'}},
                },
                'consume': {
                    'label': 'Consume',
                    'instructions': 'Consume data.',
                    'inputs': {'data': {'type': 'number'}},
                    'outputs': {'done': {'record_type': 'Done'}},
                },
            },
        }
        impls = {
            'produce': {'options': {'a': {'kind': 'agent'}}, 'default': 'a'},
            'consume': {'options': {'a': {'kind': 'agent'}}, 'default': 'a'},
        }
        installed = install_pkg(self.store, make_archive({'loop_definition': bp, 'implementations': impls}))
        started = self.tools.call('start_run', {
            'request_id': 'req-f8', 'key': installed['key'], 'title': 'F8 Run', 'created_by': 'alice',
        })
        rid = started['run_id']
        tl_id = started['timeline_id']
        now = time.time()

        # Commit two records (one consumed by pending task, one unrelated) and stage a pending task reading 'rec-needed'
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            for rec_id, val in (('rec-needed', {'metric': 42.5}), ('rec-unused', {'metric': 99.0})):
                doc = {'id': rec_id, 'type': 'Data', 'revision': 1, 'value': val, 'producer': 'ex-1', 'tasks': 't-prod', 'at': now}
                db.execute('INSERT INTO work_results VALUES (?,?,?,?)', (tl_id, rec_id, 1, json.dumps(doc)))
            db.commit()

        with self.store.edit(rid) as r:
            r['tasks']['t-prod'] = {
                'id': 't-prod',
                'status': 'completed',
                'attempts': 1,
                'execution_id': 'ex-1',
                'created_at': now,
                'origin': {},
                'spec': {'id': 't-prod', 'node': 'produce', 'inputs': {}, 'outputs': {'data': {'id': 'rec-needed', 'record_type': 'Data'}}, 'after': []},
            }
            r['tasks']['t-consume'] = {
                'id': 't-consume',
                'status': 'planned',
                'attempts': 0,
                'execution_id': None,
                'created_at': now + 1,
                'origin': {},
                'spec': {
                    'id': 't-consume',
                    'node': 'consume',
                    'inputs': {'data': {'record': 'rec-needed', 'path': 'metric'}},
                    'outputs': {'done': {'id': 'rec-done', 'record_type': 'Done'}},
                    'after': ['t-prod'],
                },
            }

        # Verify results_meta selective hydration keeps unused records compact while hydrating full_ids
        with self.store.connection() as db:
            meta = business_state.results_meta(db, tl_id, full_ids={'rec-needed'})
        self.assertEqual(meta['rec-needed'][0]['value'], {'metric': 42.5})
        self.assertNotIn('value', meta['rec-unused'][0])

        # Verify read_workspace matches full task_list and reports zero bogus invalid_input faults
        full_tasks = task_list(self.store.get(rid), self.engine.timeline_runtime)
        ws = read_workspace(self.store, self.engine.timeline_runtime, rid, {'tab': 'task-history'})
        self.assertEqual(full_tasks['state'], 'normal')
        ws_items = ws['agent_tasks']['items']
        self.assertEqual([i['id'] for i in ws_items], [i['id'] for i in full_tasks['items']])
        unexpected = [i for i in ws_items if i['kind'] == 'unexpected']
        self.assertEqual(unexpected, [])
        self.assertTrue(any(i.get('task_id') == 't-consume' and i['kind'] == 'task' for i in ws_items))

    def test_early_post_rejection_emits_connection_close(self):
        """F3: When do_POST rejects a request before consuming its body, response emits Connection: close so HTTP/1.1 clients stay healthy."""
        port, _srv, close_srv = _start_live_http_server(self.store, self.engine)
        self.addCleanup(close_srv)

        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)

        # Normal GET stays keep-alive (no Connection: close)
        conn.request('GET', '/api/health')
        r0 = conn.getresponse()
        r0.read()
        self.assertEqual(r0.status, 200)
        self.assertNotEqual((r0.getheader('Connection') or '').lower(), 'close')

        # Early POST rejection (text/plain Content-Type) does not drain body and MUST emit Connection: close
        conn.request('POST', '/api/tools', body=b'{"tool":"list_runs"}', headers={'Content-Type': 'text/plain'})
        r1 = conn.getresponse()
        err1 = json.loads(r1.read().decode('utf-8'))
        self.assertEqual(r1.status, 400)
        self.assertEqual((r1.getheader('Connection') or '').lower(), 'close')
        self.assertIn('JSON content type required', err1['error'])

        # Cross-origin POST rejection also emits Connection: close; HTTPConnection cleanly reconnects on subsequent requests
        conn.request('POST', '/api/tools', body=b'{}', headers={'Content-Type': 'application/json', 'Origin': 'http://evil.example'})
        r2 = conn.getresponse()
        err2 = json.loads(r2.read().decode('utf-8'))
        self.assertEqual(r2.status, 400)
        self.assertEqual((r2.getheader('Connection') or '').lower(), 'close')
        self.assertIn('Cross-origin', err2['error'])

        # Subsequent request succeeds cleanly (no RemoteDisconnected)
        conn.request('GET', '/api/health')
        r3 = conn.getresponse()
        self.assertEqual(r3.status, 200)
        self.assertTrue(json.loads(r3.read().decode('utf-8'))['ok'])

    def test_artifact_download_fstat_and_post_header_error_safety(self):
        """F1: Artifact download opens & fstats before headers, streams exact size on keep-alive, and never appends a second response on post-header truncation."""
        bp = {
            'schema_version': 2,
            'id': 'f1-artifact',
            'name': 'F1 Artifact',
            'version': '1.0.0',
            'handbook': {'name': 'F1', 'instructions': 'Test artifact.'},
            'records': {'FileOut': {'type': 'string', 'format': 'file'}},
            'nodes': {'emit': {'label': 'Emit', 'instructions': 'Emit file.', 'inputs': {}, 'outputs': {'out': {'record_type': 'FileOut'}}}},
        }
        impls = {'emit': {'options': {'a': {'kind': 'agent'}}, 'default': 'a'}}
        installed = install_pkg(
            self.store,
            make_archive({'loop_definition': bp, 'implementations': impls}, {'report.txt': (b'hello artifact!\n', False)}),
        )
        started = self.tools.call('start_run', {
            'request_id': 'req-f1', 'key': installed['key'], 'title': 'F1 Run', 'created_by': 'alice',
        })
        rid = started['run_id']
        now = time.time()
        with self.store.edit(rid) as r:
            r['executions'].append({
                'id': 'ex-art',
                'task_id': 't-emit',
                'node': 'emit',
                'attempt': 1,
                'status': 'completed',
                'created_at': now,
                'implementation': {'kind': 'agent'},
                'outputs': {'out': 'report.txt'},
            })

        port, _srv, close_srv = _start_live_http_server(self.store, self.engine)
        self.addCleanup(close_srv)
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)

        # 1. Normal artifact download on HTTP/1.1 keep-alive reuses socket cleanly
        conn.request('GET', f'/api/runs/{rid}/artifact?execution=ex-art&output=out')
        r1 = conn.getresponse()
        body1 = r1.read()
        sock_fd = conn.sock.fileno()
        self.assertEqual(r1.status, 200)
        self.assertEqual(r1.getheader('Content-Length'), str(len(b'hello artifact!\n')))
        self.assertEqual(body1, b'hello artifact!\n')

        conn.request('GET', '/api/health')
        r_health = conn.getresponse()
        r_health.read()
        self.assertEqual(r_health.status, 200)
        self.assertEqual(conn.sock.fileno(), sock_fd)

        # 2. Truncated file mid-stream (fstat larger than readable bytes) closes cleanly without writing a second 400 JSON body
        real_fstat = os.fstat

        def _inflated_fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size + 50, st.st_atime, st.st_mtime, st.st_ctime))

        raw_conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(raw_conn.close)
        with patch.object(server_mod.os, 'fstat', side_effect=_inflated_fstat):
            raw_conn.request('GET', f'/api/runs/{rid}/artifact?execution=ex-art&output=out')
            r_trunc = raw_conn.getresponse()
            self.assertEqual(r_trunc.status, 200)
            try:
                partial = r_trunc.read()
            except http.client.IncompleteRead as exc:
                partial = exc.partial
        self.assertEqual(partial, b'hello artifact!\n')
        self.assertNotIn(b'"error"', partial)

        # 3. Missing artifact file fails BEFORE headers with a single clean 404 JSON response
        from loop_anything.packaging.packages import load_installed
        _, pkg_root = load_installed(self.store.filename, installed['key'])
        (Path(pkg_root) / 'report.txt').unlink()
        conn.request('GET', f'/api/runs/{rid}/artifact?execution=ex-art&output=out')
        r_miss = conn.getresponse()
        miss_body = json.loads(r_miss.read().decode('utf-8'))
        self.assertEqual(r_miss.status, 404)
        self.assertIn('Cannot open artifact', miss_body['error'])

    def test_workbench_runs_active_run_state_def_beats_older_completed_run(self):
        """F10: On a reused Timeline with an older completed Run (v1) and a newer active Run (v2), workbench_runs uses v2's state definition."""
        def _make_bp(version, summary_field):
            return {
                'schema_version': 2,
                'id': 'f10-reused-tl',
                'name': 'F10 Reused',
                'version': version,
                'handbook': {'name': 'F10', 'instructions': 'Test state def precedence.'},
                'records': {'Out': {'type': 'string'}},
                'nodes': {'step': {'label': 'Step', 'instructions': 'Run step.', 'inputs': {}, 'outputs': {'o': {'record_type': 'Out'}}}},
                'state': {'types': {'progress': {'mode': 'current', 'summary': [summary_field]}}},
            }
        impls = {'step': {'options': {'a': {'kind': 'agent'}}, 'default': 'a'}}
        inst_v1 = install_pkg(self.store, make_archive({'loop_definition': _make_bp('1.0.0', 'v1_field'), 'implementations': impls}))
        inst_v2 = install_pkg(self.store, make_archive({'loop_definition': _make_bp('2.0.0', 'v2_field'), 'implementations': impls}))

        old_started = self.tools.call('start_run', {
            'request_id': 'req-f10-old', 'key': inst_v1['key'], 'title': 'Older Completed Run', 'created_by': 'alice',
        })
        old_run_id = old_started['run_id']
        tl_id = old_started['timeline_id']
        with self.store.edit(old_run_id) as r:
            r['status'] = 'completed'
            r['superseded_by'] = None

        new_started = self.tools.call('start_run', {
            'request_id': 'req-f10-new', 'key': inst_v2['key'], 'title': 'Newer Active Run', 'created_by': 'alice', 'timeline_id': tl_id,
        })
        new_run_id = new_started['run_id']
        # Ensure old_run remains unsuperseded (simulating reused timeline history) so it appears in all_recent
        with self.store.edit(old_run_id) as r:
            r['superseded_by'] = None

        now = time.time()
        state_row = {
            'type': 'progress', 'id': 'p1', 'revision': 1, 'at': now,
            'run_id': new_run_id, 'task_id': 't1', 'refs': [],
            'value': {'v1_field': 'STALE_V1_PROGRESS', 'v2_field': 'FRESH_V2_PROGRESS'},
        }
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)', (tl_id, 'progress', 'p1', 1, json.dumps(state_row)))
            db.commit()

        wb = monitoring.workbench_runs(self.store)
        active_hit = next(item for item in wb['active'] if item['id'] == new_run_id)
        self.assertIn('FRESH_V2_PROGRESS', active_hit.get('latest_progress', ''))
        self.assertNotIn('STALE_V1_PROGRESS', active_hit.get('latest_progress', ''))


if __name__ == '__main__':
    unittest.main()
