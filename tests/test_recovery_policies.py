import io
import json
from contextlib import closing
import os
import sqlite3
import sys
import time
from unittest.mock import patch
from urllib.request import Request

from loop_anything.capabilities import CAPABILITIES, EXTENSION_CAPABILITIES, discover
from loop_anything.interfaces.run_workspace import read_workspace
from loop_anything.runtime import observations, recovery, recovery_guardian, work
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.service_host import ServiceHost
from tests.runtime_fixture import WorkContextFixture, agent_loop_definition, enable_fallback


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
