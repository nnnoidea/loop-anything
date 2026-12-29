import copy
import io
import json
from contextlib import closing
import os
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch
from urllib.request import Request

from loop_anything.capabilities import CAPABILITIES, EXTENSION_CAPABILITIES, discover
from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.runtime import observations, recovery, recovery_guardian, work
from loop_anything.runtime.host_runtime import CommandNotStopped
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.service_host import ServiceHost
from tests.runtime_fixture import WorkContextFixture, agent_loop_definition, agent_task_spec, enable_fallback, node, task_spec


class RecoveryPolicyTests(WorkContextFixture):
    def test_shared_writer_outage_recorded_once_outside_primary_without_pausing_run(self):
        receipt = self.start()
        host = ServiceHost(self.engine)
        with patch.object(self.engine.work, 'tick'), patch.object(self.engine.executors, 'advance'), \
                patch.object(self.engine, 'tick', side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):
                host.tick()
        self.assertEqual(self.store.get(receipt['run_id'])['status'], 'running')
        probe = recovery_guardian.RecoveryStore(self.store.filename)
        with self.store.connection() as writer:
            writer.execute('BEGIN IMMEDIATE')
            recovery_guardian.record(self.store.filename, 'sqlite_writer_busy')
            self.assertEqual(recovery_guardian.check(probe)['database'], 'sqlite_writer_busy')
            writer.rollback()
        self.assertEqual(recovery_guardian.check(probe)['database'], 'writable')
        with closing(sqlite3.connect(recovery_guardian.journal(self.store.filename))) as db:
            self.assertEqual(db.execute('SELECT kind,samples,resolved IS NOT NULL FROM platform_incidents').fetchall(),
                             [('sqlite_writer_busy', 2, 1)])
            self.assertEqual(db.execute('SELECT state FROM alerts').fetchall(), [('pending',)])

    def failed_checkpoint(self, mode='agent_view'):
        receipt = self.start(recovery_policy={'mode': mode, 'notify': 'unverified' if mode != 'off' else 'existing'},
                             notification_route='workspace')
        proof = self.root / 'executed'
        code = (f'from pathlib import Path; p=Path({str(proof)!r}); '
                'p.write_text("x"+(p.read_text() if p.exists() else "")); '
                'print(\'{"summary":"original result"}\')')
        with work.transaction(self.store) as db, self.store.edit(receipt['run_id'], _db=db) as run:
            run['observation_overrides'] = {'summary_view': {'steps': [{'kind': 'command', 'command': [sys.executable, '-c', code]}], 'on': None}}
            observations.sync(db, run)
            db.execute("CREATE TRIGGER write_interrupted BEFORE INSERT ON observation_views BEGIN SELECT RAISE(ABORT,'view write failed'); END")
        job, = observations.collect(self.store)
        observations.execute(self.engine, job)
        with work.transaction(self.store) as db:
            db.execute('DROP TRIGGER write_interrupted')
            self.assertEqual(db.execute('SELECT status FROM observation_jobs').fetchone()[0], 'failed')
        return receipt, proof

    def test_agent_republishes_original_checkpoint_without_rerunning_command(self):
        receipt, proof = self.failed_checkpoint()

        def decide():
            recovery.advance(self.store, lambda: self.fail('duplicate Agent'))
            return 'publish_view'

        recovery.advance(self.store, decide)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM view_repairs').fetchone()[0], 'applied')
            self.assertEqual(json.loads(db.execute('SELECT document FROM observation_views').fetchone()[0])['view']['summary'], 'original result')
        recovery.advance(self.store)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM view_repairs').fetchone()[0], 'verified')
            self.assertIsNone(db.execute('SELECT id FROM recovery_notices').fetchone())
        self.assertEqual(proof.read_text(), 'x')
        self.assertEqual(self.store.get(receipt['run_id'])['status'], 'running')

    def test_disabling_during_agent_proposal_fences_old_action(self):
        receipt, proof = self.failed_checkpoint()

        def take_over():
            self.tools.call('control_run', dict(action='submit_request', request_id='stop-repair', operation='set_recovery',
                run_id=receipt['run_id'], arguments={'mode': 'off'}))
            return 'publish_view'

        recovery.advance(self.store, take_over)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM view_repairs').fetchone()[0], 'cancelled')
            self.assertIsNone(db.execute('SELECT job_id FROM observation_views').fetchone())
        self.assertEqual(proof.read_text(), 'x')

    def test_expired_repair_notifies_once_without_calling_agent(self):
        receipt, _ = self.failed_checkpoint()
        with work.transaction(self.store) as db:
            db.execute('UPDATE view_repairs SET detected=detected-60')
        recovery.advance(self.store, lambda: self.fail('expired incident called Agent'))
        recovery.drain_notices(self.store)
        recovery.drain_notices(self.store)
        notices = [item for item in self.store.get(receipt['run_id'])['notifications'] if item['id'].startswith('view-repair:')]
        self.assertEqual(len(notices), 1)
        self.assertIn('未重跑', notices[0]['message'])

    def test_new_policy_does_not_pick_up_preexisting_failure(self):
        receipt, _ = self.failed_checkpoint(mode='off')
        self.tools.call('control_run', dict(action='submit_request', request_id='opt-in', operation='set_recovery',
            run_id=receipt['run_id'], arguments={'mode': 'agent_view'}))
        recovery.advance(self.store, lambda: self.fail('old failure dispatched'))
        with self.store.connection() as db:
            self.assertIsNone(db.execute('SELECT * FROM view_repairs').fetchone())

    def test_only_selected_run_fault_reaches_read_only_agent(self):
        selected = self.start(recovery_policy={'mode': 'agent_tasks', 'notify': 'unverified'}, notification_route='workspace')
        unselected = self.tools.call('start_run', dict(key=self.key, title='no extra handling', request_id='another-run'))
        for receipt in (selected, unselected):
            self.initialize(receipt)
            with self.store.edit(receipt['run_id']) as run:
                task = next(iter(run['tasks'].values()))
                task.update(status='fault', budget_error='secret raw diagnostic must not reach agent')
        with patch.object(recovery, 'model_choice') as agent:
            agent.return_value = 'check_budget'
            recovery.review_tasks(self.store, agent)
            recovery.review_tasks(self.store, agent)
            agent.assert_called_once()
            self.assertNotIn('secret', str(agent.call_args))
        with self.store.connection() as db:
            row, = db.execute('SELECT run_id,state,detail FROM task_reviews').fetchall()
            self.assertEqual((row['run_id'], row['state']), (selected['run_id'], 'manual'))
            self.assertIn('预算', row['detail'])
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_notices').fetchone()[0], 1)
        self.assertEqual(next(iter(self.store.get(selected['run_id'])['tasks'].values()))['status'], 'fault')

    def test_pause_then_resume_invalidates_inflight_agent(self):
        receipt, _ = self.failed_checkpoint()

        def pause_resume():
            self.engine.command(receipt['run_id'], 'pause')
            self.engine.command(receipt['run_id'], 'resume')
            return 'publish_view'

        recovery.advance(self.store, pause_resume)
        with self.store.connection() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM observation_views').fetchone())
            self.assertEqual(db.execute('SELECT state FROM view_repairs').fetchone()[0], 'cancelled')

    def test_lost_observation_receipt_reconciles_once_without_replaying_script(self):
        receipt, _ = self.failed_checkpoint(mode='off')
        with work.transaction(self.store) as db:
            job = db.execute('SELECT id,run_id,generation FROM observation_jobs').fetchone()
            db.execute("UPDATE observation_jobs SET status='running',error=NULL WHERE id=?", (job['id'],))
        with recovery_guardian.persist_outcome(self.store, 'observation', job['run_id'], job['id'], job['generation']):
            raise sqlite3.OperationalError('database is locked')
        recovery_guardian.reconcile_receipts(self.store)
        recovery_guardian.reconcile_receipts(self.store)
        with self.store.connection() as db:
            status, error = db.execute('SELECT status,error FROM observation_jobs WHERE id=?', (job['id'],)).fetchone()
            self.assertEqual(status, 'failed')
            self.assertIn('写锁超时', error)
        with closing(sqlite3.connect(recovery_guardian.journal(self.store.filename))) as ledger:
            self.assertEqual(ledger.execute('SELECT count(*) FROM lost_receipts').fetchone()[0], 0)

    def test_unknown_local_observation_step_is_not_replayed_on_restart(self):
        receipt, _ = self.failed_checkpoint(mode='off')
        with work.transaction(self.store) as db:
            db.execute("""UPDATE observation_jobs SET status='running',input='{"executing_step":0}' WHERE run_id=?""", (receipt['run_id'],))
            observations.recover(db, self.store)
            status, error = db.execute('SELECT status,error FROM observation_jobs').fetchone()
            self.assertEqual(status, 'failed')
            self.assertIn('结果未知', error)

    def test_deadline_can_revoke_inflight_model_without_waiting_for_response(self):
        self.failed_checkpoint()

        def late_agent():
            with patch('loop_anything.runtime.recovery.time.time', return_value=time.time() + 40):
                recovery.expire_claims(self.store)
            return 'publish_view'

        recovery.advance(self.store, late_agent)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM view_repairs').fetchone()[0], 'manual')
            self.assertIsNone(db.execute('SELECT 1 FROM observation_views').fetchone())
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_notices').fetchone()[0], 1)

    def test_agent_transport_accepts_only_allowlisted_decisions(self):
        with patch.dict(os.environ, {'LOOP_REPAIR_AGENT_URL': 'https://model.example.invalid/chat', 'LOOP_REPAIR_AGENT_MODEL': 'test'}):
            for decision, expected in [({'action': 'publish_view'}, 'publish_view'),
                                       ({'action': 'publish_view', 'command': 'anything'}, 'manual'),
                                       ({'action': 'restart_run'}, 'manual')]:
                response = {'choices': [{'message': {'content': json.dumps(decision)}}]}
                with patch.object(recovery, 'post', return_value=io.BytesIO(json.dumps(response).encode())):
                    self.assertEqual(recovery.propose(), expected)

    def test_platform_alarm_unknown_receipt_is_not_repeated(self):
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy')
        with patch.dict(os.environ, {'LOOP_RECOVERY_OPERATIONS_WEBHOOK': 'https://outlet.example.invalid/ops'}), \
                patch.object(recovery, 'post', side_effect=OSError('receipt unknown')) as transport:
            recovery_guardian.deliver_alarm(self.store.filename)
            recovery_guardian.deliver_alarm(self.store.filename)
            transport.assert_called_once()
        with closing(sqlite3.connect(recovery_guardian.journal(self.store.filename))) as db:
            self.assertEqual(db.execute('SELECT state FROM alerts').fetchone()[0], 'unknown')

    def test_guardian_once_workspace_capability_and_non_inheritance_on_continuation(self):
        self.assertIn('recovery_guardian', CAPABILITIES)
        self.assertIn('recovery_guardian', EXTENSION_CAPABILITIES)
        self.assertEqual(discover('recovery_guardian')['guide']['recovery_guardian']['tier'], 'extension')

        receipt = self.start(recovery_policy={'mode': 'agent_view_and_tasks', 'notify': 'unverified'})
        buf = io.StringIO()
        with patch.dict(os.environ, {'LOOP_REPAIR_AGENT_URL': 'https://model.example.invalid/chat',
                                     'LOOP_REPAIR_AGENT_MODEL': 'test'}), \
                patch('sys.stdout', buf):
            recovery_guardian.run(self.store.filename, once=True)
        report = json.loads(buf.getvalue().strip())
        self.assertEqual(report['database'], 'writable')

        ws = read_workspace(self.store, self.engine.timeline_runtime, receipt['run_id'], {})
        self.assertEqual(ws['recovery']['mode'], 'agent_view_and_tasks')
        self.assertEqual(ws['recovery']['notify'], 'unverified')
        self.assertTrue(ws['recovery']['guardian']['active'])
        self.assertTrue(ws['recovery']['guardian']['agent'])
        self.assertFalse(ws['recovery']['loop_owned'])

        self.engine.command(receipt['run_id'], 'pause')
        continued = self.tools.call('start_run', dict(
            key=self.key, title='continued', request_id='continue-no-inherit', continue_run_id=receipt['run_id'],
        ))
        ws_next = read_workspace(self.store, self.engine.timeline_runtime, continued['run_id'], {})
        self.assertEqual(ws_next['recovery']['mode'], 'off')
        self.assertEqual(ws_next['recovery']['notify'], 'existing')

    def test_recovery_rejects_non_https_endpoints_and_loop_owned_runs(self):
        with self.assertRaises(Invalid):
            recovery.post(Request('http://remote.example.invalid/ops', method='POST'), timeout=5)
        with self.assertRaises(Invalid):
            self.tools.call('start_run', dict(
                key=self.key, title='bad-notify', request_id='bad-notify',
                recovery_policy={'mode': 'off', 'notify': 'unverified'},
            ))

        bp, impls = agent_loop_definition()
        enable_fallback(bp, impls)
        fb_key = self.store.publish(bp, impls)['key']
        with self.assertRaises(Invalid):
            self.tools.call('start_run', dict(
                key=fb_key, title='loop-owned', request_id='fb-run',
                recovery_policy={'mode': 'agent_tasks'},
            ))

    def _create_external_run(self, *, suffix='ext', executor=None):
        bp = {
            'schema_version': 2, 'id': 'busy-' + suffix, 'version': '1', 'entry': 'init',
            'handbook': {'instructions': 'Run external task.'},
            'records': {'text': {'type': 'string'}},
            'nodes': {
                'init': node(outputs={'a': 'text'}, plan_nodes=['job']),
                'job': node({'source': {'type': 'string'}}, {'text': 'text'}),
            },
            'seed': task_spec('init', 'init', outputs={'a': 'a'}),
        }
        job_impl = {'kind': 'external', 'command': ['submit'], 'observe': ['check']}
        if executor:
            job_impl['executor'] = executor
        impls = {
            'init': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'},
            'job': {'options': {'default': job_impl}, 'default': 'default'},
        }
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'Busy ' + suffix, acquire=True)
        run_id = run['id']
        tools = RunTools(self.store, run_id, run['agent_sessions'][0]['token'])
        tools.call('report_task', {
            'task_id': 'init', 'event': 'completed', 'report_id': 'init-done',
            'envelope': {'outputs': {'a': 'A'}, 'tasks': [task_spec('job', 'job', {'source': {'record': 'a'}}, {'text': 'out'})]},
        })
        tools.call('finish', {})
        return run_id

    def _settle(self):
        for future in list(self.engine.futures):
            future.result(timeout=5)

    def _busy_edit(self, fail_on_calls):
        orig_edit = self.store.edit
        counter = {'n': 0}

        def wrapped(run_id, *args, **kwargs):
            counter['n'] += 1
            if counter['n'] in fail_on_calls:
                raise sqlite3.OperationalError('database is locked')
            return orig_edit(run_id, *args, **kwargs)

        return wrapped, counter

    def _lost_rows(self):
        with closing(sqlite3.connect(recovery_guardian.journal(self.store.filename))) as db:
            return db.execute('SELECT kind,resource,call,generation FROM lost_receipts').fetchall()

    def test_execute_observe_sqlite_busy_handoff_and_reconcile_without_observation_error(self):
        run_id = self._create_external_run(suffix='obs')

        def submit_ok(command, request, *args, **kw):
            return subprocess.CompletedProcess(command, 0, json.dumps({'event': 'submitted', 'external_id': 'ext-1', 'poll_after': 30}), '')

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=submit_ok):
            self.engine.tick(run_id)
            self._settle()
        attempt = next(e for e in self.store.get(run_id)['executions'] if e['task_id'] == 'job')

        def prep_executing():
            with self.store.edit(run_id) as saved:
                cur = next(e for e in saved['executions'] if e['id'] == attempt['id'])
                cur['status'] = saved['tasks']['job']['status'] = 'executing'
                cur['wake_at'] = 0
            snap = self.store.get(run_id)
            return copy.deepcopy(next(e for e in snap['executions'] if e['id'] == attempt['id'])), snap

        # 1. Phase 1 sqlite_busy: no subprocess launched, no second Store.edit, no raw token in journal
        e_copy, snap = prep_executing()
        wrapped, counter = self._busy_edit({1})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command') as mock_run:
            self.engine.timeline_runtime.execute(run_id, e_copy, snap, observe=True, invocation='inv-p1')
        mock_run.assert_not_called()
        self.assertEqual(counter['n'], 1)
        rows = self._lost_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1], rows[0][2]), ('execution', run_id, 'inv-p1'))
        self.assertNotIn(e_copy['token'], ''.join(str(c) for c in rows[0]))
        woken = []
        self.engine.on_wake = woken.append
        recovery_guardian.reconcile_receipts(self.store)
        run = self.store.get(run_id)
        cur = next(e for e in run['executions'] if e['id'] == attempt['id'])
        self.assertEqual((cur['status'], run['tasks']['job']['status']), ('waiting', 'waiting'))
        self.assertNotIn('observation_error', cur)
        self.assertNotIn('check_error_count', cur)
        self.assertTrue(any(h['kind'] == 'observation_deferred' for h in run['history']))
        self.assertIn(run_id, woken)
        self.assertEqual(self._lost_rows(), [])

        # 2. Phase 3 sqlite_busy: single failed Store.edit (no second 15s wait), reconciled back to waiting
        e_copy, snap = prep_executing()
        wrapped, counter = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command',
                      return_value=subprocess.CompletedProcess(['check'], 0, json.dumps({'event': 'progress'}), '')):
            self.engine.timeline_runtime.execute(run_id, e_copy, snap, observe=True, invocation='inv-p3')
        self.assertEqual(counter['n'], 2)  # Phase 1 + Phase 3 only (no fallback edit)
        self.assertEqual(next(e for e in self.store.get(run_id)['executions'] if e['id'] == attempt['id']).get('worker_active'), 'inv-p3')
        recovery_guardian.reconcile_receipts(self.store)
        cur = next(e for e in self.store.get(run_id)['executions'] if e['id'] == attempt['id'])
        self.assertEqual(cur['status'], 'waiting')
        self.assertNotIn('worker_active', cur)
        self.assertNotIn('observation_error', cur)

        # 3. except: sqlite_busy (non-zero monitor exit + locked DB): restores waiting without observation_error, zero leak of stderr/token
        e_copy, snap = prep_executing()
        wrapped, counter = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command',
                      return_value=subprocess.CompletedProcess(['check'], 1, 'SECRET_STDOUT_SENTINEL', 'SECRET_STDERR_SENTINEL')):
            self.engine.timeline_runtime.execute(run_id, e_copy, snap, observe=True, invocation='inv-exc')
        self.assertEqual(counter['n'], 2)
        joined = ''.join(str(c) for row in self._lost_rows() for c in row)
        for secret in (e_copy['token'], 'SECRET_STDOUT_SENTINEL', 'SECRET_STDERR_SENTINEL'):
            self.assertNotIn(secret, joined)
        recovery_guardian.reconcile_receipts(self.store)
        cur = next(e for e in self.store.get(run_id)['executions'] if e['id'] == attempt['id'])
        self.assertEqual(cur['status'], 'waiting')
        self.assertNotIn('worker_active', cur)
        self.assertNotIn('observation_error', cur)

        # 4. CommandNotStopped + sqlite_busy: keeps worker_active and latches observation_error immediately
        e_copy, snap = prep_executing()
        wrapped, counter = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=CommandNotStopped('unstopped')):
            self.engine.timeline_runtime.execute(run_id, e_copy, snap, observe=True, invocation='inv-cns')
        self.assertEqual(counter['n'], 2)
        recovery_guardian.reconcile_receipts(self.store)
        cur = next(e for e in self.store.get(run_id)['executions'] if e['id'] == attempt['id'])
        self.assertEqual(cur.get('worker_active'), 'inv-cns')
        self.assertIn('unconfirmed', cur['observation_error'].lower())

        # Clear CommandNotStopped state to test HTTP already-completed + Phase 3 sqlite_busy
        with self.store.edit(run_id) as saved:
            cur = next(e for e in saved['executions'] if e['id'] == attempt['id'])
            cur.pop('worker_active', None)
            cur.pop('observation_error', None)
            cur.pop('check_error_count', None)
            cur['status'] = saved['tasks']['job']['status'] = 'executing'
        snap = self.store.get(run_id)
        e_copy = copy.deepcopy(next(e for e in snap['executions'] if e['id'] == attempt['id']))

        def http_complete(command, request, *args, **kw):
            ctx = json.loads(request)
            RunTools(self.store, run_id, ctx['token']).call('report_task', {
                'task_id': 'job', 'execution_id': ctx['execution_id'], 'event': 'completed',
                'report_id': 'http-done', 'envelope': {'outputs': {'text': 'saved-via-http'}},
            })
            return subprocess.CompletedProcess(command, 0, '', '')

        # Call 1 = Phase 1 edit, Call 2 = RunTools report_task edit, Call 3 = Phase 3 edit (fails busy!)
        wrapped, counter = self._busy_edit({3})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=http_complete):
            self.engine.timeline_runtime.execute(run_id, e_copy, snap, observe=True, invocation='inv-http-done')
        self.assertEqual(counter['n'], 3)
        recovery_guardian.reconcile_receipts(self.store)
        run = self.store.get(run_id)
        cur = next(e for e in run['executions'] if e['id'] == attempt['id'])
        self.assertEqual((cur['status'], run['tasks']['job']['status']), ('completed', 'completed'))
        self.assertEqual(run['records']['out'][0]['value'], 'saved-via-http')
        self.assertNotIn('worker_active', cur)

    def test_execute_side_effect_sqlite_busy_never_reruns_and_cleans_up_owners(self):
        # 1. Command execution Phase 3 sqlite_busy -> strict never-re-run (process_error + block_retry + revoked token)
        bp, impls = agent_loop_definition()
        bp['version'] = 'busy-cmd'
        impls['script'] = {'options': {'default': {'kind': 'command', 'command': ['run-cmd']}}, 'default': 'default'}
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'Cmd busy', acquire=True)
        run_id = run['id']
        tools = RunTools(self.store, run_id, run['agent_sessions'][0]['token'])
        tools.call('report_task', {
            'task_id': 'init', 'event': 'completed', 'report_id': 'init',
            'envelope': {'outputs': {'result': 'ok'}, 'tasks': [agent_task_spec('s1', 'script')]},
        })
        tools.call('finish', {})
        with patch.object(self.engine, 'spawn'):
            self.engine.tick(run_id)
        snap = self.store.get(run_id)
        cmd_attempt = copy.deepcopy(next(e for e in snap['executions'] if e['task_id'] == 's1'))
        wrapped, counter = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command',
                      return_value=subprocess.CompletedProcess(['run-cmd'], 0, json.dumps({'event': 'completed', 'envelope': {'outputs': {'result': 'done'}}}), '')):
            self.engine.timeline_runtime.execute(run_id, cmd_attempt, snap, observe=False, invocation='cmd-busy')
        self.assertEqual(counter['n'], 2)
        recovery_guardian.reconcile_receipts(self.store)
        run = self.store.get(run_id)
        cur = next(e for e in run['executions'] if e['id'] == cmd_attempt['id'])
        self.assertEqual((cur['status'], run['tasks']['s1']['status']), ('fault', 'fault'))
        self.assertIsNone(cur['token'])
        self.assertNotIn('worker_active', cur)
        with patch('loop_anything.runtime.timeline_runtime.run_command') as mock_run:
            self.engine.tick(run_id)
            self._settle()
        mock_run.assert_not_called()
        self.assertEqual(len([e for e in self.store.get(run_id)['executions'] if e['task_id'] == 's1']), 1)

        # 2. External submit Phase 3 sqlite_busy: (a) without HTTP submitted -> fault, never rerun; (b) with HTTP submitted -> preserved waiting
        ext_run_a = self._create_external_run(suffix='sub-a')
        with patch.object(self.engine, 'spawn'):
            self.engine.tick(ext_run_a)
        snap_a = self.store.get(ext_run_a)
        att_a = copy.deepcopy(next(e for e in snap_a['executions'] if e['task_id'] == 'job'))
        wrapped, _ = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command',
                      return_value=subprocess.CompletedProcess(['submit'], 0, json.dumps({'event': 'submitted', 'external_id': 'x1'}), '')):
            self.engine.timeline_runtime.execute(ext_run_a, att_a, snap_a, observe=False, invocation='sub-busy-a')
        recovery_guardian.reconcile_receipts(self.store)
        run_a = self.store.get(ext_run_a)
        cur_a = next(e for e in run_a['executions'] if e['id'] == att_a['id'])
        self.assertEqual((cur_a['status'], run_a['tasks']['job']['status']), ('fault', 'fault'))
        self.assertIsNone(cur_a['token'])

        ext_run_b = self._create_external_run(suffix='sub-b')
        with patch.object(self.engine, 'spawn'):
            self.engine.tick(ext_run_b)
        snap_b = self.store.get(ext_run_b)
        att_b = copy.deepcopy(next(e for e in snap_b['executions'] if e['task_id'] == 'job'))

        def http_submit(command, request, *args, **kw):
            ctx = json.loads(request)
            RunTools(self.store, ext_run_b, ctx['token']).call('report_task', {
                'task_id': 'job', 'execution_id': ctx['execution_id'], 'event': 'submitted',
                'report_id': 'sub-http', 'external_id': 'remote-b', 'poll_after': 60,
            })
            return subprocess.CompletedProcess(command, 0, '', '')

        wrapped, _ = self._busy_edit({3})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=http_submit):
            self.engine.timeline_runtime.execute(ext_run_b, att_b, snap_b, observe=False, invocation='sub-busy-b')
        recovery_guardian.reconcile_receipts(self.store)
        run_b = self.store.get(ext_run_b)
        cur_b = next(e for e in run_b['executions'] if e['id'] == att_b['id'])
        self.assertEqual((cur_b['status'], cur_b['external_id']), ('waiting', 'remote-b'))
        self.assertIsNotNone(cur_b['token'])
        self.assertNotIn('worker_active', cur_b)

        # 3. Agent execution sqlite_busy: (a) without finish -> process_error + owner released; (b) with HTTP finish -> completed preserved, agent_failures=0; (c) CommandNotStopped -> recovery_required=True
        for case in ('no_finish', 'with_finish', 'unstopped'):
            bp_ag, impls_ag = agent_loop_definition()
            bp_ag['version'] = 'busy-ag-' + case
            impls_ag['init'] = {'options': {'default': {'kind': 'agent', 'command': ['ag']}}, 'default': 'default'}
            ag_key = self.store.publish(bp_ag, impls_ag)['key']
            ag_run_id = self.store.create(ag_key, 'Agent ' + case)['id']
            with patch.object(self.engine, 'spawn'):
                self.engine.tick(ag_run_id)
            snap_ag = self.store.get(ag_run_id)
            att_ag = copy.deepcopy(next(e for e in snap_ag['executions'] if e['task_id'] == 'init'))
            if case == 'no_finish':
                wrapped, _ = self._busy_edit({2})
                with patch.object(self.store, 'edit', side_effect=wrapped), \
                        patch('loop_anything.runtime.timeline_runtime.run_command',
                              return_value=subprocess.CompletedProcess(['ag'], 0, '', '')):
                    self.engine.timeline_runtime.execute(ag_run_id, att_ag, snap_ag, observe=False, invocation='ag-' + case)
                recovery_guardian.reconcile_receipts(self.store)
                r = self.store.get(ag_run_id)
                cur = next(e for e in r['executions'] if e['id'] == att_ag['id'])
                self.assertEqual((cur['status'], r['tasks']['init']['status']), ('fault', 'fault'))
                self.assertEqual(r['agent_sessions'], [])
                self.assertEqual(r['agent_failures'], 1)
                self.assertNotIn('worker_active', cur)
            elif case == 'with_finish':
                def ag_finish(command, request, *args, **kw):
                    t = RunTools(self.store, ag_run_id, att_ag['token'])
                    t.call('report_task', {'task_id': 'init', 'event': 'completed', 'report_id': 'done', 'envelope': {'outputs': {'result': 'ok'}}})
                    t.call('finish', {})
                    return subprocess.CompletedProcess(command, 0, '', '')

                # Edit 1 = Phase 1, Edit 2 = report_task, Edit 3 = finish, Edit 4 = Phase 3 (busy!)
                wrapped, _ = self._busy_edit({4})
                with patch.object(self.store, 'edit', side_effect=wrapped), \
                        patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=ag_finish):
                    self.engine.timeline_runtime.execute(ag_run_id, att_ag, snap_ag, observe=False, invocation='ag-' + case)
                recovery_guardian.reconcile_receipts(self.store)
                r = self.store.get(ag_run_id)
                cur = next(e for e in r['executions'] if e['id'] == att_ag['id'])
                self.assertEqual((cur['status'], r['tasks']['init']['status']), ('completed', 'completed'))
                self.assertEqual(r['agent_sessions'], [])
                self.assertEqual(r['agent_failures'], 0)
                self.assertNotIn('worker_active', cur)
            else:
                wrapped, _ = self._busy_edit({2})
                with patch.object(self.store, 'edit', side_effect=wrapped), \
                        patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=CommandNotStopped('still running')):
                    self.engine.timeline_runtime.execute(ag_run_id, att_ag, snap_ag, observe=False, invocation='ag-' + case)
                recovery_guardian.reconcile_receipts(self.store)
                r = self.store.get(ag_run_id)
                cur = next(e for e in r['executions'] if e['id'] == att_ag['id'])
                self.assertEqual(cur.get('worker_active'), 'ag-' + case)
                self.assertEqual(cur['status'], 'fault')
                self.assertEqual(len(r['agent_sessions']), 1)
                self.assertTrue(r['agent_sessions'][0].get('recovery_required'))
                self.assertTrue(r.get('attention_error'))

    def test_remote_reconnect_sqlite_busy_requeues_and_applies_losslessly(self):
        self.engine.executors.register({
            'id': 'worker-1', 'name': 'Worker 1', 'owner': 'tester',
            'machine': 'box-1', 'capacity': 2, 'receiver_revision': 2,
        })
        run_id = self._create_external_run(suffix='remote', executor='worker-1')
        self.engine.tick(run_id)
        self._settle()
        calls = self.engine.executors.calls()
        self.assertEqual(len(calls), 1)
        job = calls[0]
        self.assertIn(job['id'], self.engine.executors.waiting)

        # Remote worker completes the submission and reports FINAL result into executor_calls
        payload_out = json.dumps({'event': 'submitted', 'external_id': 'rem-job-1', 'poll_after': 60})
        # Lock Phase 3 edit on first advance() completion so reconnect=True requeues instead of losing result
        wrapped, counter = self._busy_edit({1})
        with patch.object(self.store, 'edit', side_effect=wrapped):
            self.engine.executors.report(job['id'], job['token'], {
                'state': 'completed', 'sequence': 1,
                'result': {'returncode': 0, 'stdout': payload_out, 'stderr': ''},
            })
            self._settle()
        self.assertEqual(counter['n'], 1)
        self.assertIn(job['id'], self.engine.executors.waiting)
        self.assertFalse(self.engine.executors.get(job['id']).get('applied'))
        self.assertEqual(self._lost_rows(), [])
        with closing(sqlite3.connect(recovery_guardian.journal(self.store.filename))) as db:
            self.assertTrue(db.execute("SELECT 1 FROM platform_incidents WHERE kind='sqlite_writer_busy'").fetchone())

        # Next advance() tick applies the saved FINAL receipt losslessly without any second remote job
        self.engine.executors.advance()
        self._settle()
        self.assertEqual(len(self.engine.executors.calls()), 1)
        self.assertTrue(self.engine.executors.get(job['id']).get('applied'))
        run = self.store.get(run_id)
        cur = next(e for e in run['executions'] if e['task_id'] == 'job')
        self.assertEqual((cur['status'], cur['external_id']), ('waiting', 'rem-job-1'))
        self.assertNotIn('worker_active', cur)

        # Also verify: reconnect=True where Phase 3 commits and ONLY applied() hits sqlite_busy -> executor_ack receipt
        # never touches Timeline even when a subsequent monitor poll is active on the same execution & token.
        with self.store.edit(run_id) as saved:
            next(e for e in saved['executions'] if e['id'] == cur['id'])['wake_at'] = 0
        self.engine.tick(run_id)
        self._settle()
        obs_job = [c for c in self.engine.executors.calls() if c['id'] != job['id']][0]
        obs_out = json.dumps({'event': 'progress', 'detail': {'pct': 50}})
        with patch.object(self.engine.executors, 'applied', side_effect=sqlite3.OperationalError('database is locked')):
            self.engine.executors.report(obs_job['id'], obs_job['token'], {
                'state': 'completed', 'sequence': 1,
                'result': {'returncode': 0, 'stdout': obs_out, 'stderr': ''},
            })
            self._settle()
        self.assertFalse(self.engine.executors.get(obs_job['id']).get('applied'))
        ack_rows = self._lost_rows()
        self.assertEqual(len(ack_rows), 1)
        self.assertEqual((ack_rows[0][0], ack_rows[0][1], ack_rows[0][2]), ('executor_ack', run_id, obs_job['id']))
        # Simulate a subsequent monitor poll actively executing on the same execution & token
        with self.store.edit(run_id) as saved:
            att = next(e for e in saved['executions'] if e['id'] == cur['id'])
            att['status'] = saved['tasks']['job']['status'] = 'executing'
            att['worker_active'] = 'obs-next-poll'
        rev_before = self.store.get(run_id)['revision']
        recovery_guardian.reconcile_receipts(self.store)
        self.assertTrue(self.engine.executors.get(obs_job['id']).get('applied'))
        self.assertEqual(self._lost_rows(), [])
        after_ack = self.store.get(run_id)
        self.assertEqual(after_ack['revision'], rev_before)
        att_after = next(e for e in after_ack['executions'] if e['id'] == cur['id'])
        self.assertEqual((att_after['status'], att_after.get('worker_active')), ('executing', 'obs-next-poll'))

    def test_reconcile_receipts_per_row_isolation_deleted_paused_and_superseded_runs(self):
        # Create two runs with submitted external jobs: one paused, one superseded
        paused_id = self._create_external_run(suffix='paused')
        super_id = self._create_external_run(suffix='superseded')

        def submit_ok(command, request, *args, **kw):
            return subprocess.CompletedProcess(command, 0, json.dumps({'event': 'submitted', 'external_id': 'ext-iso', 'poll_after': 30}), '')

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=submit_ok):
            self.engine.tick(paused_id)
            self.engine.tick(super_id)
            self._settle()

        # Put both into executing with worker_active, then pause one and supersede the other
        from loop_anything.runtime.model import digest as token_digest
        metas = {}
        for rid, inv in ((paused_id, 'inv-paused'), (super_id, 'inv-super')):
            with self.store.edit(rid) as saved:
                att = next(e for e in saved['executions'] if e['task_id'] == 'job')
                att['status'] = saved['tasks']['job']['status'] = 'executing'
                att['worker_active'] = inv
                metas[rid] = json.dumps({
                    'execution_id': att['id'], 'observe': True, 'token_digest': token_digest(att['token']),
                    'stopped': True, 'remote': False, 'had_owner': False, 'scope_task': None, 'had_error': False,
                })
        self.engine.command(paused_id, 'pause')
        self.engine.command(super_id, 'pause')
        self.tools.call('start_run', {
            'key': self.store.get(super_id)['loop_key'], 'title': 'Successor', 'request_id': 'sup-next',
            'continue_run_id': super_id,
        })
        self.assertTrue(self.store.get(super_id).get('superseded_by'))

        # Seed corrupt JSON row, deleted-Run row, and the two valid rows
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=('execution', 'run-deleted', 'inv-del', metas[paused_id]))
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=('execution', paused_id, 'inv-corrupt', '{not-json'))
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=('execution', paused_id, 'inv-paused', metas[paused_id]))
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=('execution', super_id, 'inv-super', metas[super_id]))

        # When sqlite_busy hits during reconcile, rows are preserved and NOT deleted
        with patch.object(self.store, 'edit', side_effect=sqlite3.OperationalError('database is locked')):
            recovery_guardian.reconcile_receipts(self.store)
        self.assertGreaterEqual(len(self._lost_rows()), 2)

        # Once unlocked, corrupt + deleted rows are dropped without poisoning paused + superseded rows
        woken = []
        self.engine.on_wake = woken.append
        recovery_guardian.reconcile_receipts(self.store)
        self.assertEqual(self._lost_rows(), [])
        for rid in (paused_id, super_id):
            r = self.store.get(rid)
            att = next(e for e in r['executions'] if e['task_id'] == 'job')
            self.assertEqual((att['status'], r['tasks']['job']['status']), ('waiting', 'waiting'))
            self.assertNotIn('worker_active', att)
            self.assertNotIn('observation_error', att)
            self.assertIn(rid, woken)

        # Drain mode clears >32 rows in one Engine.recover() call, and string booleans fail closed
        with self.store.edit(paused_id) as saved:
            att = next(e for e in saved['executions'] if e['task_id'] == 'job')
            att['status'] = saved['tasks']['job']['status'] = 'executing'
            att['worker_active'] = 'inv-str-bool'
            bad_meta = json.dumps({
                'execution_id': att['id'], 'observe': 'true', 'token_digest': token_digest(att['token']),
                'stopped': 'true', 'had_owner': 'false', 'scope_task': None, 'had_error': 'false',
            })
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=('execution', paused_id, 'inv-str-bool', bad_meta))
        for i in range(35):
            recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=('execution', f'run-missing-{i}', f'inv-{i}', '{}'))
        recovery_guardian.reconcile_receipts(self.store, drain=True)
        self.assertEqual(self._lost_rows(), [])
        att_bad = next(e for e in self.store.get(paused_id)['executions'] if e['task_id'] == 'job')
        self.assertEqual(att_bad.get('worker_active'), 'inv-str-bool')
        self.assertEqual(att_bad['status'], 'fault')

    def test_audit_regression_guards(self):
        from loop_anything.runtime.lifecycle import template as lifecycle_template
        from loop_anything.runtime.model import digest as token_digest

        # 1. Py 3.9 sqlite_busy fallback handles table/schema-qualified lock messages when sqlite_errorcode is None
        class Py39OpError(sqlite3.OperationalError):
            sqlite_errorcode = None

        for msg in ('database is locked', 'database is busy', 'database table is locked: timeline_parts', 'database schema is locked: main'):
            self.assertTrue(recovery.sqlite_busy(Py39OpError(msg)), msg)
        self.assertFalse(recovery.sqlite_busy(Py39OpError('no such table: runs')))

        # 2. Side-effecting command with process_error -> retry lifecycle blocks retry on sqlite_busy (never reruns)
        bp, impls = agent_loop_definition()
        bp['version'] = 'busy-retry-block'
        cmd_matrix = lifecycle_template('command')
        for row in cmd_matrix['transitions']:
            if row['event'] == 'process_error':
                row['to'] = 'retry'
        impls['script'] = {'options': {'default': {'kind': 'command', 'command': ['run-cmd'], 'lifecycle': cmd_matrix}}, 'default': 'default'}
        key = self.store.publish(bp, impls)['key']
        run = self.store.create(key, 'Block retry', acquire=True)
        run_id = run['id']
        tools = RunTools(self.store, run_id, run['agent_sessions'][0]['token'])
        tools.call('report_task', {
            'task_id': 'init', 'event': 'completed', 'report_id': 'init',
            'envelope': {'outputs': {'result': 'ok'}, 'tasks': [agent_task_spec('s1', 'script')]},
        })
        tools.call('finish', {})
        with patch.object(self.engine, 'spawn'):
            self.engine.tick(run_id)
        snap = self.store.get(run_id)
        cmd_att = copy.deepcopy(next(e for e in snap['executions'] if e['task_id'] == 's1'))
        wrapped, _ = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command',
                      return_value=subprocess.CompletedProcess(['run-cmd'], 0, json.dumps({'event': 'completed', 'envelope': {'outputs': {'result': 'x'}}}), '')):
            self.engine.timeline_runtime.execute(run_id, cmd_att, snap, observe=False, invocation='cmd-retry-busy')
        recovery_guardian.reconcile_receipts(self.store)
        after = self.store.get(run_id)
        cur = next(e for e in after['executions'] if e['id'] == cmd_att['id'])
        self.assertEqual(cur['retry']['status'], 'blocked')
        self.assertEqual(after['tasks']['s1']['status'], 'fault')
        self.assertIsNone(cur['token'])
        with patch('loop_anything.runtime.timeline_runtime.run_command') as mock_run:
            self.engine.tick(run_id)
            self._settle()
        mock_run.assert_not_called()
        self.assertEqual(len([e for e in self.store.get(run_id)['executions'] if e['task_id'] == 's1']), 1)

        # 3. Repeated reconcile_receipts on agent execution increments agent_failures exactly once (idempotent)
        bp_ag, impls_ag = agent_loop_definition()
        bp_ag['version'] = 'idem-agent'
        impls_ag['init'] = {'options': {'default': {'kind': 'agent', 'command': ['ag']}}, 'default': 'default'}
        ag_key = self.store.publish(bp_ag, impls_ag)['key']
        ag_run_id = self.store.create(ag_key, 'Idem agent')['id']
        with patch.object(self.engine, 'spawn'):
            self.engine.tick(ag_run_id)
        snap_ag = self.store.get(ag_run_id)
        att_ag = copy.deepcopy(next(e for e in snap_ag['executions'] if e['task_id'] == 'init'))
        wrapped, _ = self._busy_edit({2})
        with patch.object(self.store, 'edit', side_effect=wrapped), \
                patch('loop_anything.runtime.timeline_runtime.run_command',
                      return_value=subprocess.CompletedProcess(['ag'], 1, '', 'SECRET_ERR')):
            self.engine.timeline_runtime.execute(ag_run_id, att_ag, snap_ag, observe=False, invocation='ag-idem')
        saved_receipt = self._lost_rows()[0]
        self.assertNotIn('SECRET_ERR', ''.join(str(c) for c in saved_receipt))
        recovery_guardian.reconcile_receipts(self.store)
        self.assertEqual(self.store.get(ag_run_id)['agent_failures'], 1)
        # Re-inserting the same receipt and re-reconciling must NOT double-increment agent_failures
        recovery_guardian.record(self.store.filename, 'sqlite_writer_busy', receipt=saved_receipt)
        recovery_guardian.reconcile_receipts(self.store)
        self.assertEqual(self.store.get(ag_run_id)['agent_failures'], 1)

        # 4. Remote agent reconnect=False post-commit sqlite_busy on session.save() raises RemotePending without faulting
        self.engine.executors.register({
            'id': 'agent-worker', 'name': 'Agent Worker', 'owner': 'tester',
            'machine': 'box-2', 'capacity': 2, 'receiver_revision': 2,
        })
        bp_ra, impls_ra = agent_loop_definition()
        bp_ra['version'] = 'remote-ag-busy'
        impls_ra['init'] = {'options': {'default': {'kind': 'agent', 'command': ['ag'], 'executor': 'agent-worker'}}, 'default': 'default'}
        ra_key = self.store.publish(bp_ra, impls_ra)['key']
        ra_run_id = self.store.create(ra_key, 'Remote agent busy')['id']
        with patch.object(self.engine, 'spawn'):
            self.engine.tick(ra_run_id)
        snap_ra = self.store.get(ra_run_id)
        att_ra = copy.deepcopy(next(e for e in snap_ra['executions'] if e['task_id'] == 'init'))
        from loop_anything.runtime.terminal import Session
        orig_save = Session.save
        save_calls = {'n': 0}

        def busy_second_save(sess):
            save_calls['n'] += 1
            if save_calls['n'] == 1:
                raise sqlite3.OperationalError('database is locked')
            return orig_save(sess)

        with patch.object(Session, 'save', busy_second_save):
            self.engine.timeline_runtime.execute(ra_run_id, att_ra, snap_ra, observe=False, invocation='ra-post-commit')
        self.assertIn('ra-post-commit', self.engine.executors.waiting)
        ra_after = self.store.get(ra_run_id)
        self.assertEqual(ra_after['tasks']['init']['status'], 'executing')
        self.assertEqual(len(ra_after['agent_sessions']), 1)
        self.assertEqual(self._lost_rows(), [])

        # 5. terminal.py CommandNotStopped survives self.save() raising sqlite_busy in finally:
        term_sess = self.engine.terminals.create(ra_run_id, att_ra['id'], 'term-cns', False, [att_ra['token']])
        fake_proc = type('FakeProc', (), {
            'pid': 99999, 'stdin': None, 'stdout': None, 'stderr': None, 'poll': lambda self: None,
        })()
        with patch('loop_anything.runtime.terminal.subprocess.Popen', return_value=fake_proc), \
                patch('loop_anything.runtime.terminal.stop_command', side_effect=CommandNotStopped('still alive')), \
                patch.object(term_sess, 'save', side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(CommandNotStopped):
                term_sess.run(['ag'], 'prompt', 0.01, None, None)

        # 6. reattach_resume() hitting sqlite_busy preserves owner & applied=False and requeues cleanly
        bp_res, impls_res = agent_loop_definition()
        bp_res['version'] = 'resume-busy'
        res_key = self.store.publish(bp_res, impls_res)['key']
        res_run = self.store.create(res_key, 'Resume busy', acquire=True)
        res_run_id = res_run['id']
        res_att_id = 'exec-res-1'
        res_job_id = 'call-res-1'
        with self.store.edit(res_run_id) as saved:
            saved['executions'].append({
                'id': res_att_id, 'task_id': 'init', 'node': 'init', 'status': 'executing',
                'worker_active': res_job_id, 'implementation': {'kind': 'agent', 'executor': 'agent-worker'},
            })
            saved['agent_sessions'][0]['resume_session'] = res_job_id
            saved['agent_sessions'][0]['execution_id'] = res_att_id
        self.engine.terminals.create(res_run_id, res_att_id, res_job_id, False, [res_run['agent_sessions'][0]['token']])
        resume_job = {
            'id': res_job_id, 'executor': 'agent-worker', 'token': 'tok-res',
            'state': 'completed', 'created_at': time.time(),
            'payload': {'command': ['ag'], 'prompt': '', 'kind': 'agent'},
            'result': {'returncode': 0, 'stdout': '', 'stderr': ''},
            'metadata': {'kind': 'resume', 'run_id': res_run_id, 'execution_id': res_att_id},
        }
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.engine.executors.save(db, resume_job)
            db.commit()
        with patch.object(self.engine.executors, 'run', side_effect=sqlite3.OperationalError('database is locked')):
            self.engine.executors.complete(resume_job)
        self.assertIn(res_job_id, self.engine.executors.waiting)
        self.assertFalse(self.engine.executors.get(res_job_id).get('applied'))
        self.assertEqual(len(self.store.get(res_run_id)['agent_sessions']), 1)
        self.assertEqual(self.store.get(res_run_id)['executions'][0].get('worker_active'), res_job_id)
        self.engine.executors.advance()
        self._settle()
        self.assertTrue(self.engine.executors.get(res_job_id).get('applied'))
        self.assertEqual(self.store.get(res_run_id)['agent_sessions'], [])
        self.assertNotIn('worker_active', self.store.get(res_run_id)['executions'][0])

        # 7. _capture_after_snapshot does not overwrite existing 'after' snapshot on reconnect retry
        from loop_anything.packaging import file_snapshots
        with patch.object(file_snapshots, 'read_execution_snapshot', return_value={'phase': 'after'}) as mock_read, \
                patch.object(file_snapshots, 'capture_execution_snapshot') as mock_cap:
            self.engine.timeline_runtime._capture_after_snapshot(
                ra_run_id, att_ra, {'kind': 'agent'}, False, True, None, None,
            )
        mock_read.assert_called_once_with(self.store, ra_run_id, att_ra['id'], 'after')
        mock_cap.assert_not_called()
