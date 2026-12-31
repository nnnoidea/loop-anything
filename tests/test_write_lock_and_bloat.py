"""Tests for Pillars 1, 3, and 4: incremental Store.edit, slim reads, heartbeat bloat prevention, and slow-lock telemetry."""
import copy
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from loop_anything.examples.loops import research
from loop_anything.interfaces.agent_tasks import RunTools, agent_calls, change_task_in_run, task_list
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.packaging.packages import install as install_pkg, make_archive
from loop_anything.runtime import flow_agent, node_details, run_methods, timelines, work
from loop_anything.runtime.agent_prompt import task_material
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.lifecycle import definition as lifecycle_definition
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.recovery_guardian import RecoveryStore
from loop_anything.runtime.store import Store, slow_lock_threshold_ms, uid
from loop_anything.runtime.timeline_runtime import MAX_EPHEMERAL_REPORTS


def _external_loop(details=None, hooks=None):
    obj = {'type': 'object'}
    train_node = {
        'label': 'Train',
        'instructions': 'Submit and monitor external job.',
        'inputs': {},
        'outputs': {'model': {'record_type': 'obj'}},
        'routes': [
            {
                'id': 'after-train',
                'event': 'completed',
                'plan': 'follow',
                'values': {},
            }
        ],
    }
    if details is not None:
        train_node['details'] = details
    bp = {
        'schema_version': 2,
        'id': 'ext-lock-test',
        'name': 'External Lock Test',
        'version': '1.0.0',
        'entry': 'train',
        'handbook': {'instructions': 'External training loop.'},
        'records': {'obj': obj},
        'nodes': {
            'train': train_node,
            'eval': {
                'label': 'Evaluate',
                'instructions': 'Evaluate output.',
                'inputs': {},
                'outputs': {'metrics': {'record_type': 'obj'}},
            },
        },
        'seed': {'id': 't-train', 'node': 'train', 'inputs': {}, 'outputs': {'model': {'id': 't-train.model'}}},
        'plans': {
            'follow': {
                'parameters': {'type': 'object'},
                'steps': {'eval': {'node': 'eval', 'inputs': {}}},
            }
        },
    }
    impls = {
        'train': {
            'options': {
                'default': {
                    'kind': 'external',
                    'command': [sys.executable, '-c', 'print("{}")'],
                    'observe': [sys.executable, '-c', 'print("{}")'],
                }
            },
            'default': 'default',
        },
        'eval': {
            'options': {'default': {'kind': 'agent'}},
            'default': 'default',
        },
    }
    return bp, impls


def _seed_history(store, run_id, count=150):
    """Bulk-insert persisted history entries to simulate a long-running Run."""
    now = time.time() - count
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        next_pos = db.execute(
            "SELECT coalesce(max(position), -1) + 1 FROM timeline_parts WHERE run_id=? AND section='history'",
            (run_id,),
        ).fetchone()[0]
        rows = []
        for i in range(count):
            doc = {
                'id': f'hist-seed-{i:04d}',
                'at': now + i,
                'kind': 'observation',
                'message': 'Seeded observation',
                'execution': None,
                'detail': {'seq': i},
            }
            rows.append((run_id, 'history', doc['id'], next_pos + i, json.dumps(doc, ensure_ascii=False)))
        db.executemany('INSERT INTO timeline_parts VALUES (?,?,?,?,?)', rows)
        db.commit()


class Pillar1IncrementalStoreAndReadsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'platform.sqlite3'
        self.store = Store(self.db_path)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)

    def test_edit_noop_skips_history_load_and_writes_and_keeps_run_json_serializable(self):
        bp, impls = _external_loop()
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'Incremental Run')
        rid = run['id']
        _seed_history(self.store, rid, 120)
        rev_before = self.store.get(rid, include_history=False)['revision']

        # No-op edit: history starts empty, run is pure JSON-serializable, revision unchanged, 0 writes
        with patch.object(Store, '_save', side_effect=AssertionError('no-op edit must not call _save')):
            with self.store.edit(rid) as cur:
                self.assertEqual(cur['history'], [])
                encoded = json.dumps(cur, ensure_ascii=False)
                self.assertIn(rid, encoded)
        self.assertEqual(self.store.execution_status(rid)['revision'], rev_before)

        # Single append-only edit: only appends 1 new row at position 121+, preserves all 120 seeded rows
        with self.store.edit(rid) as cur:
            Store.log(cur, 'user_request', 'Check status', detail={'request': 'req-1'})
            cur['history'][-1]['at'] = 12345.0
        full = self.store.get(rid)
        self.assertEqual(full['revision'], rev_before + 1)
        self.assertEqual(len(full['history']), 123)  # planned + created + 120 seeded + 1 new
        self.assertEqual(full['history'][-1]['kind'], 'user_request')
        self.assertEqual(full['history'][-1]['at'], 12345.0)
        self.assertEqual(full['history'][2]['id'], 'hist-seed-0000')

    def test_edit_dependency_validation_side_effects_and_hot_update_loop_key(self):
        bp, impls = _external_loop()
        inst_v1 = install_pkg(self.store, make_archive({'loop_definition': bp, 'implementations': impls}))
        bp_v2 = copy.deepcopy(bp)
        bp_v2['version'] = '2.0.0'
        inst_v2 = install_pkg(self.store, make_archive({'loop_definition': bp_v2, 'implementations': impls}))

        run = self.store.create(inst_v1['key'], 'Hot Update & Deps')
        rid = run['id']
        _seed_history(self.store, rid, 60)

        # Cycle in tasks triggers validate_task_dependencies and rolls back cleanly
        rev_before = self.store.execution_status(rid)['revision']
        with self.assertRaises(Invalid):
            with self.store.edit(rid) as cur:
                cur['tasks']['t-a'] = {
                    'id': 't-a', 'revision': 1, 'status': 'planned', 'origin': {}, 'wait_reasons': [],
                    'execution_id': None,
                    'spec': {'id': 't-a', 'node': 'eval', 'inputs': {}, 'outputs': {'metrics': {'id': 't-a.m'}}, 'after': ['t-b']},
                }
                cur['tasks']['t-b'] = {
                    'id': 't-b', 'revision': 1, 'status': 'planned', 'origin': {}, 'wait_reasons': [],
                    'execution_id': None,
                    'spec': {'id': 't-b', 'node': 'eval', 'inputs': {}, 'outputs': {'metrics': {'id': 't-b.m'}}, 'after': ['t-a']},
                }
        self.assertEqual(self.store.execution_status(rid)['revision'], rev_before)
        self.assertNotIn('t-a', self.store.get(rid, include_history=False)['tasks'])

        # Hot-update loop_key inside edit() registers dirty and persists new loop_key + preserves history
        with self.store.edit(rid) as cur:
            run_methods.apply(self.store, cur, inst_v2['key'])
        reloaded = self.store.get(rid)
        self.assertEqual(reloaded['loop_key'], inst_v2['key'])
        self.assertEqual(len(reloaded['history']), 63)  # planned + created + 60 seeded + 1 method_updated
        self.assertEqual(reloaded['history'][-1]['kind'], 'method_updated')

        # Task fault emits platform_events + signal hook_firing emits signal + committed appends work_entries
        with self.store.edit(rid) as cur:
            cur['tasks']['t-train']['status'] = 'fault'
            cur['hook_firings'].append({
                'id': 'sig-1', 'hook': 'h1', 'tasks': 't-train', 'action': 'signal',
                'status': 'published', 'signal': 'ready_sig', 'phase': 'after', 'at': time.time(),
            })
            Store.log(cur, 'committed', 'Committed model', detail={'model': {'record': 't-train.model', 'revision': 1}})
        with self.store.connection() as db:
            ev_kinds = {r[0] for r in db.execute('SELECT kind FROM platform_events WHERE run_id=?', (rid,))}
            self.assertIn('task', ev_kinds)
            self.assertIn('signal', ev_kinds)
            entry = db.execute(
                "SELECT 1 FROM work_entries WHERE timeline_id=? AND key LIKE ?",
                (reloaded['timeline_id'], f'execution:{rid}:%'),
            ).fetchone()
            self.assertIsNotNone(entry)

    def test_history_helpers_agent_calls_monitor_retry_route_receipts_and_continue_from(self):
        bp, impls = _external_loop()
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'History Helpers')
        rid = run['id']

        # Persist 2 background agent_acquired entries, 1 terminal check_error transition, and 1 route_fired
        with self.store.edit(rid) as cur:
            for i in range(2):
                Store.log(cur, 'agent_acquired', 'Acquired', f'ex-ag-{i}', {'kind': 'background', 'scope_task': None, 'task_id': 't-train'})
            Store.log(cur, 'agent_acquired', 'Interactive', None, {'kind': 'interactive', 'scope_task': None, 'task_id': 't-train'})
            e_impl = copy.deepcopy(impls['train']['options']['default'])
            e_impl['lifecycle'] = lifecycle_definition(e_impl)
            cur['executions'].append({
                'id': 'ex-mon', 'task_id': 't-train', 'node': 'train', 'loop_key': key,
                'inputs': {}, 'sources': {}, 'task_revision': 1, 'task_spec': cur['tasks']['t-train']['spec'],
                'parameters': {}, 'status': 'fault', 'token': 'tok-1', 'settings_revision': 1,
                'implementation_id': 'default', 'implementation': e_impl, 'created_at': time.time(),
                'attempt': 1, 'lifecycle_state': 'fault', 'external_id': 'ext-1',
                'observation_error': 'monitor failed', 'reports': {},
            })
            cur['tasks']['t-train'].update(status='fault', execution_id='ex-mon', attempts=1)
            Store.log(cur, 'transition', 'check_error', 'ex-mon', {
                'from': 'waiting', 'event': 'check_error', 'to': 'fault', 'accepted': True,
                'detail': {'message': 'boom'},
            })
            Store.log(cur, 'route_fired', 'Event expanded plan: follow', 'ex-mon', {
                'route_id': 'after-train', 'plan': 'follow', 'status': 'fired', 'task_id': 't-train',
            })

        _seed_history(self.store, rid, 80)

        # 1. agent_calls inside Store.edit combines persisted count + in-tx additions without double counting
        with self.store.edit(rid) as cur:
            self.assertEqual(agent_calls(cur), 2)
            # Reading a full run inside edit() must NOT double-count persisted agent calls
            self.assertEqual(agent_calls(self.store.get(rid)), 2)
            Store.log(cur, 'agent_acquired', 'Third bg', 'ex-ag-2', {'kind': 'background', 'scope_task': None, 'task_id': 't-train'})
            self.assertEqual(agent_calls(cur), 3)

            # 2. monitor_retry in change_task_in_run restores lifecycle_state='waiting' via indexed fallback
            change_task_in_run(cur, {'task_id': 't-train', 'operation': 'retry', 'reason': 'Retry checker'})
            self.assertEqual(cur['executions'][0]['lifecycle_state'], 'waiting')
            self.assertEqual(cur['tasks']['t-train']['status'], 'waiting')

        # 3. history_tail, route_receipts, last_transition, and read_task work on slim include_history=False runs
        with self.store.connection() as db:
            tail = Store.history_tail(db, rid, 2)
            self.assertEqual(len(tail), 2)
            self.assertEqual(tail[-1]['kind'], 'monitor_retry')
            self.assertEqual(len(Store.route_receipts(db, rid, 't-train')), 1)
            last_tr = Store.last_transition(db, rid, 'ex-mon')
            self.assertEqual(last_tr['detail']['event'], 'check_error')

        slim = self.store.get(rid, include_history=False)
        self.assertEqual(slim['history'], [])
        self.assertEqual(len(flow_agent.route_receipts(slim, 't-train', store=self.store)), 1)

        tools = RunTools(self.store, rid)
        task_view = tools.call('read_task', {'task_id': 't-train'})
        self.assertEqual(len(task_view['route_receipts']), 1)
        self.assertEqual(task_view['last_transition']['detail']['event'], 'check_error')

        # 4. read_run(snapshot|next|plans|refs) use include_history=False while full includes all history
        orig_get = self.store.get
        calls = []

        def spy_get(*args, **kwargs):
            calls.append(kwargs)
            return orig_get(*args, **kwargs)

        with patch.object(self.store, 'get', side_effect=spy_get):
            tools.call('read_run', {'view': 'snapshot'})
            tools.call('read_run', {'view': 'next'})
            tools.call('read_run', {'view': 'plans'})
            tools.call('read_run', {'view': 'refs'})
            full_res = tools.call('read_run', {'view': 'full'})
        for kw in calls[:4]:
            self.assertIs(kw.get('include_history'), False)
        self.assertGreaterEqual(len(full_res['run']['history']), 85)

        # 5. continue_from preserves all source history rows without loading/rewriting them
        hist_count_before = len(self.store.get(rid)['history'])
        cont = self.store.create(key, 'Continued Run', timeline_id=run['timeline_id'], continue_run_id=rid)
        self.assertEqual(cont['continued_from'], rid)
        self.assertEqual(len(self.store.get(rid)['history']), hist_count_before)

    def test_f6_preview_monitor_retry_on_terminal_state_and_f10_json_type_edits(self):
        """F6: edit_tasks(preview=True) succeeds on terminal monitor retry; F10: 1->True / 0->False / 1->1.0 persist cleanly."""
        bp, impls = _external_loop()
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'F6 and F10', acquire=True)
        rid = run['id']
        token = run['agent_sessions'][0]['token']

        # Seed terminal check_error state on t-train in a prior transaction
        with self.store.edit(rid) as cur:
            e_impl = copy.deepcopy(impls['train']['options']['default'])
            e_impl['lifecycle'] = lifecycle_definition(e_impl)
            cur['executions'].append({
                'id': 'ex-term', 'task_id': 't-train', 'node': 'train', 'loop_key': key,
                'inputs': {}, 'sources': {}, 'task_revision': 1, 'task_spec': cur['tasks']['t-train']['spec'],
                'parameters': {}, 'status': 'fault', 'token': 'tok-term', 'settings_revision': 1,
                'implementation_id': 'default', 'implementation': e_impl, 'created_at': time.time(),
                'attempt': 1, 'lifecycle_state': 'fault', 'external_id': 'ext-term',
                'observation_error': 'checker crashed', 'reports': {},
            })
            cur['tasks']['t-train'].update(status='fault', execution_id='ex-term', attempts=1)
            Store.log(cur, 'transition', 'check_error', 'ex-term', {
                'from': 'waiting', 'event': 'check_error', 'to': 'fault', 'accepted': True,
                'detail': {'message': 'checker crashed'},
            })

        # F6: preview=True loads include_history=False outside Store.edit() and must NOT raise StopIteration
        tools = RunTools(self.store, rid, token)
        preview = tools.call('edit_tasks', {
            'action': 'change_task',
            'task_id': 't-train',
            'operation': 'retry',
            'reason': 'Preview monitor retry',
            'preview': True,
        })
        self.assertTrue(preview['preview'])
        self.assertEqual(len(preview['changes']), 1)
        self.assertEqual(preview['changes'][0]['after']['status'], 'waiting')

        # F10: JSON type changes (int 1 -> bool True, 0 -> False, 1 -> float 1.0) in tasks & header MUST persist!
        with self.store.edit(rid) as cur:
            cur['inputs'] = {'flag': 1, 'zero': 0}
            cur['tasks']['t-train']['spec']['parameters'] = {'enabled': 1, 'scale': 1}
        rev1 = self.store.execution_status(rid)['revision']

        with self.store.edit(rid) as cur:
            cur['inputs']['flag'] = True
            cur['inputs']['zero'] = False
            cur['tasks']['t-train']['spec']['parameters']['enabled'] = True
            cur['tasks']['t-train']['spec']['parameters']['scale'] = 1.0
        reloaded = self.store.get(rid, include_history=False)
        self.assertEqual(reloaded['revision'], rev1 + 1)
        self.assertIs(reloaded['inputs']['flag'], True)
        self.assertIs(reloaded['inputs']['zero'], False)
        self.assertIs(reloaded['tasks']['t-train']['spec']['parameters']['enabled'], True)
        self.assertIs(type(reloaded['tasks']['t-train']['spec']['parameters']['scale']), float)

    def test_execution_status_recoverable_run_ids_and_slim_execute_stdin(self):
        bp, impls = _external_loop()
        key = self.store.publish(bp, impls)['key']
        r_idle = self.store.create(key, 'Completed Idle')
        with self.store.edit(r_idle['id']) as cur:
            cur['status'] = 'completed'
            cur['tasks']['t-train']['status'] = 'completed'

        r_active = self.store.create(key, 'Active Run')
        with self.store.edit(r_active['id']) as cur:
            e_impl = copy.deepcopy(impls['train']['options']['default'])
            e_impl['lifecycle'] = lifecycle_definition(e_impl)
            cur['executions'].append({
                'id': 'ex-live', 'task_id': 't-train', 'node': 'train', 'loop_key': key,
                'inputs': {}, 'sources': {}, 'task_revision': 1, 'task_spec': cur['tasks']['t-train']['spec'],
                'parameters': {}, 'status': 'executing', 'token': 'tok-live', 'settings_revision': 1,
                'implementation_id': 'default', 'implementation': e_impl, 'created_at': time.time(),
                'attempt': 1, 'lifecycle_state': 'submitting', 'worker_active': 'call-1',
                'native_session': {'provider': 'codex', 'id': 'sess-1'},
                'reports': {'r1': {'fingerprint': 'f', 'receipt': {'accepted': True}}},
                'prompt_text': 'secret prompt',
            })
            cur['tasks']['t-train'].update(status='executing', execution_id='ex-live', attempts=1)

        # execution_status point lookup
        st = self.store.execution_status(r_active['id'], 'ex-live')
        self.assertEqual(st['status'], 'running')
        self.assertEqual(st['execution']['token'], 'tok-live')
        self.assertEqual(st['execution']['native_session'], {'provider': 'codex', 'id': 'sess-1'})
        with self.assertRaises(Invalid):
            self.store.execution_status('missing-run')
        with self.assertRaises(Invalid):
            self.store.execution_status(r_active['id'], 'missing-exec')

        # recoverable_run_ids includes active run and excludes idle completed run
        rec_ids = self.store.recoverable_run_ids()
        self.assertIn(r_active['id'], rec_ids)
        self.assertNotIn(r_idle['id'], rec_ids)

        # Engine.recover() never calls store.list()
        with patch.object(Store, 'list', side_effect=AssertionError('Engine.recover must not call store.list()')):
            self.engine.recover()

        # tick() dispatches without calling copy.deepcopy(run) and strips reports/prompt_text/history from script stdin
        captured = {}

        def fake_run_command(cmd, stdin_text, *args, **kwargs):
            captured['stdin'] = json.loads(stdin_text)
            from types import SimpleNamespace
            return SimpleNamespace(returncode=0, stdout=json.dumps({'event': 'submitted', 'external_id': 'job-9'}), stderr='')

        r_sched = self.store.create(key, 'Tick Slim Snapshot')
        _seed_history(self.store, r_sched['id'], 50)
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=fake_run_command):
            self.engine.tick(r_sched['id'])
            # Wait for spawned execute future to finish
            for fut in list(self.engine.futures):
                fut.result(timeout=5)
        self.assertIn('stdin', captured)
        tl = captured['stdin']['timeline']
        self.assertEqual(tl['history'], [])
        for ex in tl['executions']:
            self.assertNotIn('reports', ex)
            self.assertNotIn('prompt_text', ex)


class Pillar3HeartbeatAndBloatPreventionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'platform.sqlite3'
        self.store = Store(self.db_path)
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)

    def _start_waiting_external(self, details=None):
        bp, impls = _external_loop(details=details)
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'Long Running External')
        rid = run['id']
        with self.store.edit(rid) as cur:
            e_impl = copy.deepcopy(impls['train']['options']['default'])
            e_impl['lifecycle'] = lifecycle_definition(e_impl)
            task = cur['tasks']['t-train']
            e = self.engine.timeline_runtime.new_execution(cur, task, e_impl, {}, {})
            self.engine.timeline_runtime.report_in_run(
                cur, e,
                {'event': 'submitted', 'report_id': 'rep-sub', 'external_id': 'ext-job-1', 'poll_after': 10},
                'script',
            )
            eid = e['id']
            token = e['token']
        return rid, eid, token

    def test_observe_polls_do_not_write_observation_history_rows(self):
        rid, eid, _tok = self._start_waiting_external()
        with self.store.edit(rid) as cur:
            e = self.engine.execution(cur, eid)
            e['wake_at'] = time.time() - 5

        def fake_run_command(cmd, stdin_text, *args, **kwargs):
            from types import SimpleNamespace
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    'event': 'progress',
                    'report_id': f'obs-prog-{uid("p")}',
                    'external_id': 'ext-job-1',
                    'poll_after': 10,
                    'detail': {'external_status': 'RUNNING', 'progress': {'step': 1}},
                }),
                stderr='',
            )

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=fake_run_command):
            for _ in range(5):
                with self.store.edit(rid) as cur:
                    e = self.engine.execution(cur, eid)
                    e['status'] = 'waiting'
                    e['wake_at'] = time.time() - 5
                    cur['tasks']['t-train']['status'] = 'waiting'
                self.engine.tick(rid)
                for fut in list(self.engine.futures):
                    fut.result(timeout=5)

        full = self.store.get(rid)
        e = self.engine.execution(full, eid)
        self.assertEqual(e['observation_count'], 5)
        self.assertIsNotNone(e.get('last_observed_at'))
        self.assertEqual([h for h in full['history'] if h['kind'] == 'observation'], [])

    def test_routine_progress_coalescing_observed_seconds_and_bounded_reports(self):
        details_cfg = [{
            'title': 'GPU Training',
            'observation': {'key': 'external_status', 'value': 'RUNNING'},
            'fields': [
                {'label': 'Active Time', 'format': 'duration', 'sources': [{'path': 'timing.observed_seconds'}]},
            ],
        }]
        rid, eid, _tok = self._start_waiting_external(details=details_cfg)

        t0 = time.time()
        # 1. 10 QUEUED polls -> only 1st progress logs
        for i in range(10):
            with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=t0 + i * 5):
                with self.store.edit(rid) as cur:
                    e = self.engine.execution(cur, eid)
                    self.engine.timeline_runtime.report_in_run(
                        cur, e,
                        {
                            'event': 'progress',
                            'report_id': f'prog-q-{i}',
                            'external_id': 'ext-job-1',
                            'poll_after': 10,
                            'detail': {'external_status': 'QUEUED', 'phase': 'queue', 'progress': {'pos': 10 - i}},
                        },
                        'monitor',
                    )

        # 2. 100 RUNNING polls (varying loss/step every time) -> only 1st RUNNING transition logs!
        for i in range(100):
            with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=t0 + 100 + i * 10):
                with self.store.edit(rid) as cur:
                    e = self.engine.execution(cur, eid)
                    self.engine.timeline_runtime.report_in_run(
                        cur, e,
                        {
                            'event': 'progress',
                            'report_id': f'prog-r-{i}',
                            'external_id': 'ext-job-1',
                            'poll_after': 10,
                            'detail': {
                                'external_status': 'RUNNING',
                                'phase': 'train',
                                'progress': {'step': i + 1},
                                'metrics': {'loss': round(2.0 - i * 0.01, 4)},
                            },
                        },
                        'monitor',
                    )

        full = self.store.get(rid)
        e = self.engine.execution(full, eid)
        prog_history = [
            h for h in full['history']
            if h['kind'] == 'transition' and (h.get('detail') or {}).get('event') == 'progress'
        ]
        # Exactly 2 progress history rows across 110 progress reports: 1st QUEUED + 1st RUNNING!
        self.assertEqual(len(prog_history), 2)
        self.assertEqual(prog_history[0]['detail']['detail']['external_status'], 'QUEUED')
        self.assertEqual(prog_history[1]['detail']['detail']['external_status'], 'RUNNING')
        # Matched transitions omit redundant matching_rules
        for h in prog_history:
            self.assertNotIn('matching_rules', h['detail'])

        # Attempt in-place counters & live progress stay completely current
        self.assertEqual(e['progress_count'], 110)
        self.assertEqual(e['activity_progress']['progress']['step'], 100)
        self.assertEqual(e['activity_progress']['metrics']['loss'], 1.01)

        # node_details.observed_seconds computes exact 990s live duration despite 0 extra RUNNING history rows
        with self.store.connection() as db:
            obs_secs = node_details.observed_seconds(db, rid, e, {'key': 'external_status', 'value': 'RUNNING'})
        self.assertEqual(obs_secs, 990)

        # Also works via read_workspace(tab='task-history', task='t-train')
        ws = read_workspace(self.store, self.engine.timeline_runtime, rid, {'tab': 'task-history', 'task': 't-train'})
        facts = ws['tasks']['t-train']['node_details']['facts']
        self.assertEqual(facts[0]['value'], 990)

        # e['reports'] bounds ephemeral routine progress entries to MAX_EPHEMERAL_REPORTS while keeping 'rep-sub' forever!
        ephemeral = [k for k, v in e['reports'].items() if v.get('ephemeral')]
        self.assertEqual(len(ephemeral), MAX_EPHEMERAL_REPORTS)
        self.assertIn('rep-sub', e['reports'])
        self.assertNotIn('prog-q-0', e['reports'])
        self.assertIn('prog-r-99', e['reports'])

        # Deduplication & conflict detection still hold for retained recent progress & permanent non-progress receipts
        with self.store.edit(rid) as cur:
            e_cur = self.engine.execution(cur, eid)
            dup = self.engine.timeline_runtime.report_in_run(
                cur, e_cur,
                {
                    'event': 'progress',
                    'report_id': 'prog-r-99',
                    'external_id': 'ext-job-1',
                    'poll_after': 10,
                    'detail': {
                        'external_status': 'RUNNING',
                        'phase': 'train',
                        'progress': {'step': 100},
                        'metrics': {'loss': 1.01},
                    },
                },
                'monitor',
            )
            self.assertTrue(dup['duplicate'])
            with self.assertRaises(Conflict):
                self.engine.timeline_runtime.report_in_run(
                    cur, e_cur,
                    {'event': 'progress', 'report_id': 'prog-r-99', 'external_id': 'ext-job-1', 'detail': {'phase': 'tampered'}},
                    'monitor',
                )
            with self.assertRaises(Conflict):
                self.engine.timeline_runtime.report_in_run(
                    cur, e_cur,
                    {'event': 'submitted', 'report_id': 'rep-sub', 'external_id': 'other-job'},
                    'script',
                )

        # Non-routine transitions (check_error + recovery progress + unmatched) ALWAYS log to history
        with self.store.edit(rid) as cur:
            e_cur = self.engine.execution(cur, eid)
            self.engine.timeline_runtime.report_in_run(
                cur, e_cur,
                {'event': 'check_error', 'report_id': 'chk-1', 'external_id': 'ext-job-1', 'detail': {'message': 'transient net'}},
                'engine',
            )
            self.engine.timeline_runtime.report_in_run(
                cur, e_cur,
                {'event': 'progress', 'report_id': 'prog-recover', 'external_id': 'ext-job-1', 'detail': {'external_status': 'RUNNING'}},
                'monitor',
            )
            # Unmatched transition keeps matching_rules in history detail
            self.engine.timeline_runtime.report_in_run(
                cur, e_cur,
                {'event': 'nonexistent_event', 'report_id': 'bad-ev', 'external_id': 'ext-job-1'},
                'monitor',
            )
        after = self.store.get(rid)
        kinds_events = [
            (h['detail']['event'], h['detail']['accepted'])
            for h in after['history'] if h['kind'] == 'transition'
        ]
        self.assertIn(('check_error', True), kinds_events)
        self.assertIn(('nonexistent_event', False), kinds_events)
        bad_tr = next(h for h in after['history'] if h['kind'] == 'transition' and h['detail']['event'] == 'nonexistent_event')
        self.assertIn('matching_rules', bad_tr['detail'])
        # Recovery progress after check_error logged a 3rd progress row
        self.assertEqual(sum(1 for ev, acc in kinds_events if ev == 'progress' and acc), 3)
        # Permanent non-progress receipts survived
        e_after = self.engine.execution(after, eid)
        for permanent_id in ('rep-sub', 'chk-1', 'prog-recover', 'bad-ev'):
            self.assertIn(permanent_id, e_after['reports'])

    def test_f7_observed_seconds_not_inflated_by_unrelated_heartbeats_and_f8_spent_once_hook(self):
        """F7: empty/outputs-only progress never inflates observed_seconds; F8: spent once-hook resumes coalescing & eviction."""
        details_cfg = [{
            'title': 'GPU Training',
            'observation': {'key': 'external_status', 'value': 'RUNNING'},
            'fields': [
                {'label': 'Active Time', 'format': 'duration', 'sources': [{'path': 'timing.observed_seconds'}]},
            ],
        }]
        rid, eid, _tok = self._start_waiting_external(details=details_cfg)

        # Install a frequency='once' transition hook on progress
        with self.store.edit(rid) as cur:
            cur['settings']['hooks'].append({
                'id': 'once-progress-signal',
                'enabled': True,
                'phase': 'transition',
                'event': 'progress',
                'frequency': 'once',
                'action': 'signal',
                'name': 'started_running',
                'target': {'node': 'train'},
            })

        t0 = time.time()
        # Poll 1: external_status='RUNNING' fires the once-hook and records first=last=t0
        with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=t0):
            with self.store.edit(rid) as cur:
                e = self.engine.execution(cur, eid)
                self.engine.timeline_runtime.report_in_run(
                    cur, e,
                    {'event': 'progress', 'report_id': 'p-match-1', 'external_id': 'ext-job-1', 'detail': {'external_status': 'RUNNING'}},
                    'monitor',
                )

        # Poll 2 (F7): outputs-only heartbeat at t0+120 must NOT inflate observed_seconds from single matching poll!
        with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=t0 + 120):
            with self.store.edit(rid) as cur:
                e = self.engine.execution(cur, eid)
                self.engine.timeline_runtime.report_in_run(
                    cur, e,
                    {'event': 'progress', 'report_id': 'p-outputs-only', 'external_id': 'ext-job-1', 'detail': {'outputs': {'step': 5}}},
                    'monitor',
                )
        mid = self.store.get(rid, include_history=False)
        e_mid = self.engine.execution(mid, eid)
        with self.store.connection() as db:
            self.assertIsNone(node_details.observed_seconds(db, rid, e_mid, {'key': 'external_status', 'value': 'RUNNING'}))

        # Polls 3..82 (F8): after the frequency='once' hook already fired, routine progress MUST coalesce & bound e['reports']!
        for i in range(80):
            with patch('loop_anything.runtime.timeline_runtime.time.time', return_value=t0 + 200 + i * 10):
                with self.store.edit(rid) as cur:
                    e = self.engine.execution(cur, eid)
                    self.engine.timeline_runtime.report_in_run(
                        cur, e,
                        {'event': 'progress', 'report_id': f'p-after-once-{i}', 'external_id': 'ext-job-1', 'detail': {'external_status': 'RUNNING', 'progress': {'step': i}}},
                        'monitor',
                    )
        full = self.store.get(rid)
        e_full = self.engine.execution(full, eid)
        prog_rows = [h for h in full['history'] if h['kind'] == 'transition' and h['detail']['event'] == 'progress']
        # Only Poll 1 logged; Polls 2..82 coalesced because once-hook was already spent!
        self.assertEqual(len(prog_rows), 1)
        ephemeral = [k for k, v in e_full['reports'].items() if v.get('ephemeral')]
        self.assertEqual(len(ephemeral), MAX_EPHEMERAL_REPORTS)
        self.assertIn('p-match-1', e_full['reports'])  # 1st progress fired the hook so it stayed permanent!


class Pillar4SlowWriteLockTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'platform.sqlite3'
        self.store = Store(self.db_path)

    def _parse_slow_lines(self, stderr_text):
        records = []
        for line in stderr_text.splitlines():
            if line.startswith('[loop-slow-lock] '):
                records.append(json.loads(line[len('[loop-slow-lock] '):]))
        return records

    def test_fast_transactions_silent_and_disable_flag(self):
        bp, impls = research()
        key = self.store.publish(bp, impls)['key']
        rid = self.store.create(key, 'Fast Telemetry')['id']

        buf = io.StringIO()
        with patch.dict(os.environ, {'LOOP_SLOW_LOCK_MS': '5000'}), redirect_stderr(buf):
            with self.store.edit(rid) as r:
                r['title'] = 'Fast Updated'
            with work.transaction(self.store) as db:
                db.execute('SELECT 1').fetchone()
        self.assertEqual(self._parse_slow_lines(buf.getvalue()), [])

        buf2 = io.StringIO()
        with patch.dict(os.environ, {'LOOP_SLOW_LOCK_MS': '0'}), redirect_stderr(buf2):
            self.assertEqual(slow_lock_threshold_ms(), 0.0)
            with self.store.edit(rid) as r:
                time.sleep(0.02)
                r['title'] = 'Disabled Telemetry'
        self.assertEqual(self._parse_slow_lines(buf2.getvalue()), [])

    def test_slow_store_edit_and_work_transaction_emit_structured_json(self):
        bp, impls = research()
        key = self.store.publish(bp, impls)['key']
        rid = self.store.create(key, 'Slow Telemetry')['id']

        buf = io.StringIO()
        with patch.dict(os.environ, {'LOOP_SLOW_LOCK_MS': '15'}), redirect_stderr(buf):
            with self.store.edit(rid) as r:
                time.sleep(0.03)
                Store.log(r, 'user_request', 'Slow write', detail={'request': 'req-slow'})
            with work.transaction(self.store) as db:
                time.sleep(0.03)
                db.execute('SELECT 1').fetchone()

        records = self._parse_slow_lines(buf.getvalue())
        self.assertEqual(len(records), 2)
        edit_rec, tx_rec = records[0], records[1]

        self.assertEqual(edit_rec['op'], 'store.edit')
        self.assertEqual(edit_rec['run_id'], rid)
        self.assertEqual(edit_rec['outcome'], 'commit')
        self.assertFalse(edit_rec['nested'])
        self.assertGreaterEqual(edit_rec['total_ms'], 15.0)
        self.assertGreaterEqual(edit_rec['body_ms'], 15.0)
        self.assertEqual(edit_rec['new_history_count'], 1)
        self.assertGreaterEqual(edit_rec['written_parts'], 1)
        self.assertGreater(edit_rec['serialized_bytes'], 0)
        self.assertTrue(edit_rec['caller'])
        self.assertTrue(edit_rec['thread'])

        self.assertEqual(tx_rec['op'], 'work.transaction')
        self.assertIsNone(tx_rec['run_id'])
        self.assertEqual(tx_rec['outcome'], 'commit')
        self.assertGreaterEqual(tx_rec['total_ms'], 15.0)

    def test_recovery_store_subclass_sqlite_busy_emits_telemetry_and_reraises(self):
        bp, impls = research()
        key = self.store.publish(bp, impls)['key']
        rid = self.store.create(key, 'Busy Telemetry')['id']

        # Hold an exclusive write lock on a separate connection so RecoveryStore (0.25s timeout) hits sqlite_busy
        holder = sqlite3.connect(str(self.db_path), timeout=5)
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        holder.execute("INSERT OR REPLACE INTO platform_settings VALUES ('_lock_test', '1')")

        rec_store = RecoveryStore(self.db_path)
        buf = io.StringIO()
        try:
            with patch.dict(os.environ, {'LOOP_SLOW_LOCK_MS': '0'}), redirect_stderr(buf):
                with self.assertRaises(sqlite3.OperationalError):
                    with rec_store.edit(rid) as _r:
                        pass
        finally:
            holder.rollback()

        records = self._parse_slow_lines(buf.getvalue())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['op'], 'store.edit')
        self.assertEqual(records[0]['run_id'], rid)
        self.assertEqual(records[0]['outcome'], 'busy')
        self.assertGreaterEqual(records[0]['wait_ms'], 100.0)


if __name__ == '__main__':
    unittest.main()
