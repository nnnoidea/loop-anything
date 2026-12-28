"""Unit tests for passive external callbacks, wait_timeout routing, recovery, wakeup, and scenarios."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import RunTools
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.scenarios import run_scenarios
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.implementations import validate_implementation
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.tool_mailbox import ToolMailbox


def _eq(path, value):
    return {'op': 'eq', 'args': [{'path': path}, value]}


def _passive_loop_doc(work_impl, *, timeout_route=False, complete_route=False, work_lifecycle=None):
    impl = copy.deepcopy(work_impl)
    if work_lifecycle is not None:
        impl['lifecycle'] = copy.deepcopy(work_lifecycle)

    work_routes = []
    if complete_route:
        work_routes.append({
            'id': 'on_done',
            'event': 'completed',
            'plan': 'follow_up',
            'values': {'source_record': {'$': 'task.outputs.result.id'}},
        })
    if timeout_route:
        work_routes.append({
            'id': 'on_timeout',
            'event': 'timeout',
            'plan': 'timeout_fallback',
            'values': {'reason': {'$': 'detail.message'}, 'original': {'$': 'inputs.item'}},
        })

    bp = {
        'schema_version': 2,
        'id': 'passive-external-loop',
        'version': '1',
        'entry': 'work',
        'handbook': {'instructions': 'Run passive external work and handle callbacks or timeouts.'},
        'records': {
            'text': {'type': 'string'},
            'summary': {'type': 'object'},
        },
        'nodes': {
            'work': {
                'instructions': 'Run external work via passive callback.',
                'inputs': {'item': {'type': 'string'}},
                'outputs': {'result': {'record_type': 'text'}},
                'routes': work_routes,
            },
            'finish': {
                'instructions': 'Process completed work.',
                'inputs': {'value': {'type': 'string'}},
                'outputs': {'summary': {'record_type': 'summary'}},
            },
            'fallback_step': {
                'instructions': 'Handle timed-out work.',
                'inputs': {'reason': {'type': 'string'}, 'original': {'type': 'string'}},
                'outputs': {'summary': {'record_type': 'summary'}},
            },
        },
        'seed': {
            'id': 'work-1',
            'node': 'work',
            'ref': 'work:primary',
            'inputs': {'item': {'run': 'item'}},
            'outputs': {'result': {'id': 'work.result'}},
        },
        'plans': {
            'follow_up': {
                'parameters': {'type': 'object'},
                'steps': {
                    'done': {
                        'node': 'finish',
                        'ref': 'finish:primary',
                        'inputs': {'value': {'record': {'$': 'values.source_record'}}},
                    },
                },
            },
            'timeout_fallback': {
                'parameters': {'type': 'object'},
                'steps': {
                    'recover': {
                        'node': 'fallback_step',
                        'ref': 'fallback:primary',
                        'inputs': {
                            'reason': {'literal': {'$': 'values.reason'}},
                            'original': {'literal': {'$': 'values.original'}},
                        },
                    },
                },
            },
        },
        'defaults': {'item': 'alpha'},
    }
    finish_script = (
        'import json,sys;c=json.load(sys.stdin);'
        'print(json.dumps({"event":"completed","envelope":{"outputs":{"summary":{"received":c["inputs"]["value"]}}}}))'
    )
    fallback_script = (
        'import json,sys;c=json.load(sys.stdin);'
        'print(json.dumps({"event":"completed","envelope":{"outputs":{"summary":'
        '{"recovered":c["inputs"]["original"],"reason":c["inputs"]["reason"]}}}}))'
    )
    implementations = {
        'work': {'options': {'default': impl}, 'default': 'default'},
        'finish': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', finish_script]}}, 'default': 'default'},
        'fallback_step': {'options': {'default': {'kind': 'command', 'command': [sys.executable, '-c', fallback_script]}}, 'default': 'default'},
    }
    return bp, implementations


class PassiveExternalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
            'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json'),
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'runs.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)

    def settle(self):
        for future in list(self.engine.futures):
            future.result(timeout=5)

    def advance_until(self, run_id, predicate, *, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.engine.tick(run_id)
            self.settle()
            run = self.store.get(run_id)
            if predicate(run):
                return run
            time.sleep(0.01)
        self.fail('Timed out waiting for condition: ' + json.dumps(self.store.get(run_id)['tasks'], ensure_ascii=False))

    def test_validation_for_optional_observe_and_wait_timeout(self):
        # Valid external shapes: polling, passive with command, pure passive, with or without wait_timeout.
        for valid in (
            {'kind': 'external', 'command': ['submit'], 'observe': ['check']},
            {'kind': 'external', 'command': ['submit'], 'observe': ['check'], 'wait_timeout': 120},
            {'kind': 'external', 'command': ['submit']},
            {'kind': 'external', 'command': ['submit'], 'wait_timeout': 30.5},
            {'kind': 'external'},
            {'kind': 'external', 'wait_timeout': 1},
        ):
            validate_implementation(valid)

        # Invalid shapes must be rejected with Invalid.
        for invalid in (
            {'kind': 'external', 'observe': ['check']},
            {'kind': 'external', 'wait_timeout': 0},
            {'kind': 'external', 'wait_timeout': -5},
            {'kind': 'external', 'wait_timeout': True},
            {'kind': 'external', 'wait_timeout': False},
            {'kind': 'external', 'wait_timeout': '60'},
            {'kind': 'external', 'wait_timeout': None},
            {'kind': 'external', 'wait_timeout': float('inf')},
            {'kind': 'external', 'wait_timeout': float('nan')},
            {'kind': 'command', 'command': ['run'], 'wait_timeout': 10},
            {'kind': 'agent', 'wait_timeout': 10},
            {'kind': 'event', 'event': 'ready', 'wait_timeout': 10},
            {'kind': 'timer', 'wait': {'seconds': 1}, 'wait_timeout': 10},
            {'kind': 'approval', 'wait_timeout': 10},
            {'kind': 'loop', 'loop': {'key': 'pkg-1'}, 'wait_timeout': 10},
            {'kind': 'command'},
            {'kind': 'agent', 'observe': ['check']},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(Invalid):
                    validate_implementation(invalid)

        # Default external lifecycle includes waiting + timeout -> fault.
        matrix = template('external')
        self.assertIn({'from': 'waiting', 'event': 'timeout', 'to': 'fault'}, matrix['transitions'])

        # Authoring via edit_loop accepts external without observe.
        tools = PlatformTools(self.store)
        draft = tools.call('edit_loop', {'action': 'create', 'name': 'Passive external'})
        draft = tools.call('edit_loop', {
            'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
            'handbook': 'Run passive external work.',
        })
        draft = tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
            'node_id': 'ext', 'instructions': 'Wait for external callback',
            'outputs': [{'name': 'result', 'type': 'string'}],
        })
        draft = tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
            'node_id': 'ext', 'kind': 'external', 'command': ['python3', '-c', 'pass'],
        })
        self.assertTrue(draft['validation']['valid'], draft['validation'])

    def test_command_without_observe_passive_waiting_progress_completed_and_route(self):
        captured = {}
        self.engine.platform_url = 'http://127.0.0.1:8769'

        def fake_submit(command, request_text, *args, **kwargs):
            captured.update(json.loads(request_text))
            # Exit 0 cleanly with ordinary non-JSON logs without reporting a terminal state.
            return subprocess.CompletedProcess(command, 0, 'dispatched to remote worker\n', '')

        bp, impls = _passive_loop_doc(
            {'kind': 'external', 'command': ['dispatch-job'], 'wait_timeout': 600},
            complete_route=True,
        )
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Passive submit')['id']

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=fake_submit) as mocked:
            self.engine.tick(run_id)
            self.settle()
            self.assertEqual(mocked.call_count, 1)

        # Verify request JSON fields passed to submit command.
        self.assertEqual(captured['run_id'], run_id)
        self.assertEqual(captured['task_id'], 'work-1')
        self.assertEqual(captured['inputs'], {'item': 'alpha'})
        self.assertEqual(captured['parameters'], {})
        self.assertEqual(captured['tool_url'], 'http://127.0.0.1:8769/api/tools')
        self.assertEqual(captured['wait_timeout'], 600)
        self.assertTrue(captured['token'])

        run = self.store.get(run_id)
        attempt = run['executions'][0]
        self.assertEqual(run['tasks']['work-1']['status'], 'waiting')
        self.assertEqual(attempt['status'], 'waiting')
        self.assertEqual(attempt['lifecycle_state'], 'waiting')
        self.assertIsNotNone(attempt.get('wait_deadline'))
        self.assertEqual(attempt.get('wake_at'), attempt['wait_deadline'])
        self.assertNotIn('poll_after', attempt)

        # Further ticks must NEVER attempt to spawn an observe command while waiting.
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('observe must not run')):
            for _ in range(3):
                self.engine.tick(run_id)
                self.settle()

        # Report progress via RunTools (also omitting task_id to verify execution_id + token works).
        original_deadline = attempt['wait_deadline']
        rt = RunTools(self.store, run_id, attempt['token'])
        prog = rt.call('report_task', {
            'execution_id': attempt['id'],
            'report_id': 'prog-1',
            'event': 'progress',
            'detail': {'phase': 'scoring', 'progress': 0.5, 'metrics': {'loss': 0.25}, 'outputs': {'draft': 'v1'}},
        })
        self.assertTrue(prog['accepted'])
        self.assertEqual(prog['state'], 'waiting')

        task_view = RunTools(self.store, run_id).call('read_task', {'task_id': 'work-1'})
        self.assertEqual(task_view['execution_state']['wait_deadline'], original_deadline)
        self.assertEqual(task_view['execution_state']['activity_progress']['phase'], 'scoring')
        self.assertEqual(task_view['execution_state']['activity_progress']['outputs'], {'draft': 'v1'})
        self.assertIn('last_progress_at', task_view['execution_state'])

        # Complete via PlatformTools (same path as HTTP /api/tools) and verify downstream route fires.
        platform = PlatformTools(self.store, engine=self.engine)
        done = platform.call('report_task', {
            'run_id': run_id,
            'execution_id': attempt['id'],
            'token': attempt['token'],
            'report_id': 'done-1',
            'event': 'completed',
            'envelope': {'outputs': {'result': 'external-output'}},
        })
        self.assertTrue(done['accepted'])
        self.assertEqual(done['completed'], 'work-1')
        self.assertEqual(done['routes'][0]['status'], 'fired')

        finished_run = self.advance_until(
            run_id,
            lambda r: any(t['spec']['node'] == 'finish' and t['status'] == 'completed' for t in r['tasks'].values()),
        )
        finish_task = next(t for t in finished_run['tasks'].values() if t['spec']['node'] == 'finish')
        rec_id = finish_task['spec']['outputs']['summary']['id']
        self.assertEqual(finished_run['records'][rec_id][-1]['value'], {'received': 'external-output'})

    def test_command_without_observe_reporting_submitted_and_error_guards(self):
        # 1. Submitter reports submitted with external_id via stdout JSON -> enters passive waiting without polling.
        submit_cmd = [
            sys.executable, '-c',
            'import json; print(json.dumps({"event": "submitted", "external_id": "ext-99", "poll_after": 0.001}))',
        ]
        bp, impls = _passive_loop_doc({'kind': 'external', 'command': submit_cmd, 'wait_timeout': 120})
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Submitted passive')['id']
        self.advance_until(run_id, lambda r: r['tasks']['work-1']['status'] == 'waiting')
        attempt = self.store.get(run_id)['executions'][0]
        self.assertEqual(attempt['external_id'], 'ext-99')
        self.assertNotIn('poll_after', attempt)
        self.assertEqual(attempt['wake_at'], attempt['wait_deadline'])

        # Even after poll_after (0.001s) elapses, tick must not spawn observe.
        time.sleep(0.02)
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('observe must not run')):
            self.engine.tick(run_id)
            self.settle()
        self.assertEqual(self.store.get(run_id)['tasks']['work-1']['status'], 'waiting')

        # 2. Submitter printing malformed JSON report dict without event must fault cleanly.
        bad_cmd = [sys.executable, '-c', 'import json; print(json.dumps({"outputs": {"result": "nope"}}))']
        bp2, impls2 = _passive_loop_doc({'kind': 'external', 'command': bad_cmd})
        bp2['version'] = 'bad-json'
        key2 = self.store.publish(bp2, impls2)['key']
        run_id2 = self.store.create(key2, 'Malformed stdout')['id']
        self.advance_until(run_id2, lambda r: r['tasks']['work-1']['status'] == 'fault')
        self.assertIsNone(self.store.get(run_id2)['executions'][0]['token'])

        # 3. Submitter exiting non-zero must fault cleanly and revoke token.
        fail_cmd = [sys.executable, '-c', 'import sys; sys.stderr.write("boom"); raise SystemExit(2)']
        bp3, impls3 = _passive_loop_doc({'kind': 'external', 'command': fail_cmd})
        bp3['version'] = 'nonzero'
        key3 = self.store.publish(bp3, impls3)['key']
        run_id3 = self.store.create(key3, 'Nonzero exit')['id']
        self.advance_until(run_id3, lambda r: r['tasks']['work-1']['status'] == 'fault')
        self.assertIsNone(self.store.get(run_id3)['executions'][0]['token'])

    def test_pure_passive_external_without_command_and_nas_mailbox_callback(self):
        bp, impls = _passive_loop_doc({'kind': 'external', 'wait_timeout': 300}, complete_route=True)
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Pure passive')['id']

        # Dispatch transitions straight into waiting with active token and wait_deadline, running zero commands.
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('no command should run')):
            self.engine.tick(run_id)
            self.settle()

        run = self.store.get(run_id)
        attempt = run['executions'][0]
        self.assertEqual(run['tasks']['work-1']['status'], 'waiting')
        self.assertEqual(attempt['status'], 'waiting')
        self.assertEqual(attempt['lifecycle_state'], 'waiting')
        self.assertTrue(attempt['token'])
        self.assertIsNotNone(attempt['wait_deadline'])

        # Deliver callback through nas:/// ToolMailbox (transport-agnostic callback path).
        box = ToolMailbox(self.store, self.root / 'mailbox', self.engine)
        from loop_anything.runtime.tool_client import module
        transport = module('platform_transport')
        nas_url = 'nas://' + str(box.root)

        result_holder = {}
        def call_mailbox():
            result_holder['reply'] = transport.invoke(
                nas_url,
                'report_task',
                {
                    'run_id': run_id,
                    'execution_id': attempt['id'],
                    'token': attempt['token'],
                    'report_id': 'nas-done',
                    'event': 'completed',
                    'envelope': {'outputs': {'result': 'from-mailbox'}},
                },
                wait=5,
            )

        worker = threading.Thread(target=call_mailbox)
        worker.start()
        deadline = time.monotonic() + 5
        while worker.is_alive() and time.monotonic() < deadline:
            box.tick()
            time.sleep(0.01)
        worker.join(timeout=5)
        self.assertTrue(result_holder['reply']['ok'], result_holder)
        self.assertTrue(result_holder['reply']['accepted'])

        updated = self.store.get(run_id)
        self.assertEqual(updated['tasks']['work-1']['status'], 'completed')
        self.assertEqual(updated['records']['work.result'][-1]['value'], 'from-mailbox')
        self.assertIsNone(updated['executions'][0]['token'])

    def test_wait_timeout_expiration_fires_timeout_route_and_supports_custom_retry_lifecycle(self):
        # 1. Default lifecycle (waiting + timeout -> fault) + declarative timeout route -> fallback task runs.
        bp, impls = _passive_loop_doc({'kind': 'external', 'wait_timeout': 0.05}, timeout_route=True)
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Timeout fallback')['id']
        self.engine.tick(run_id)
        attempt = self.store.get(run_id)['executions'][0]
        self.assertEqual(attempt['status'], 'waiting')
        token = attempt['token']

        time.sleep(0.08)
        run = self.advance_until(
            run_id,
            lambda r: any(t['spec']['node'] == 'fallback_step' and t['status'] == 'completed' for t in r['tasks'].values()),
        )
        timed_out = next(e for e in run['executions'] if e['id'] == attempt['id'])
        self.assertEqual(timed_out['status'], 'fault')
        self.assertIsNone(timed_out['token'])
        self.assertIn('timeout:' + attempt['id'], timed_out['reports'])
        self.assertIn('External waiting deadline reached', timed_out['error'])

        fb_task = next(t for t in run['tasks'].values() if t['spec']['node'] == 'fallback_step')
        fb_rec = run['records'][fb_task['spec']['outputs']['summary']['id']][-1]['value']
        self.assertEqual(fb_rec, {'recovered': 'alpha', 'reason': 'External waiting deadline reached'})

        # Revoked token from timed-out attempt cannot report new events.
        with self.assertRaises(Conflict):
            RunTools(self.store, run_id, token).call('report_task', {
                'execution_id': attempt['id'], 'report_id': 'too-late',
                'event': 'completed', 'envelope': {'outputs': {'result': 'late'}},
            })

        # 2. Custom lifecycle overriding waiting + timeout -> retry re-runs the same Task.
        matrix = template('external')
        matrix['transitions'] = [r for r in matrix['transitions'] if (r['from'], r['event']) != ('waiting', 'timeout')]
        matrix['transitions'] += [
            {'from': 'waiting', 'event': 'timeout', 'to': 'retry',
             'when': {'op': 'le', 'args': [{'path': 'attempt'}, 1]}, 'parameters': {'retried': True}},
            {'from': 'waiting', 'event': 'timeout', 'to': 'fault',
             'when': {'op': 'ge', 'args': [{'path': 'attempt'}, 2]}},
        ]
        bp2, impls2 = _passive_loop_doc({'kind': 'external', 'wait_timeout': 0.05}, work_lifecycle=matrix)
        bp2['version'] = 'retry-on-timeout'
        key2 = self.store.publish(bp2, impls2)['key']
        run_id2 = self.store.create(key2, 'Timeout retry')['id']
        self.engine.tick(run_id2)
        first_exec = self.store.get(run_id2)['executions'][0]
        time.sleep(0.08)

        run2 = self.advance_until(run_id2, lambda r: len(r['executions']) == 2 and r['tasks']['work-1']['status'] == 'waiting')
        second_exec = run2['executions'][1]
        self.assertEqual(second_exec['attempt'], 2)
        self.assertEqual(second_exec['parameters'], {'retried': True})
        self.assertIsNone(run2['executions'][0]['token'])
        self.assertNotEqual(second_exec['token'], first_exec['token'])

        done = RunTools(self.store, run_id2, second_exec['token']).call('report_task', {
            'execution_id': second_exec['id'], 'report_id': 'attempt-2-done',
            'event': 'completed', 'envelope': {'outputs': {'result': 'succeeded-on-retry'}},
        })
        self.assertTrue(done['accepted'])
        self.assertEqual(self.store.get(run_id2)['records']['work.result'][-1]['value'], 'succeeded-on-retry')

    def test_idempotency_and_token_validation_revocation_on_terminal_state(self):
        bp, impls = _passive_loop_doc({'kind': 'external'})
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Idempotency')['id']
        self.engine.tick(run_id)
        attempt = self.store.get(run_id)['executions'][0]
        token = attempt['token']

        # Wrong token is rejected while waiting.
        with self.assertRaises(Conflict):
            RunTools(self.store, run_id, 'wrong-token').call('report_task', {
                'execution_id': attempt['id'], 'report_id': 'p0', 'event': 'progress',
            })

        # Missing execution_id for external callback is rejected.
        with self.assertRaises(Invalid):
            RunTools(self.store, run_id, token).call('report_task', {
                'task_id': 'work-1', 'report_id': 'p-no-exec', 'event': 'progress',
            })

        # Idempotent progress retry returns duplicate=True; mismatched content raises Conflict.
        rt = RunTools(self.store, run_id, token)
        p1 = rt.call('report_task', {
            'execution_id': attempt['id'], 'report_id': 'p1', 'event': 'progress', 'detail': {'phase': 'init'},
        })
        self.assertTrue(p1['accepted'])
        self.assertFalse(p1.get('duplicate', False))

        p1_dup = rt.call('report_task', {
            'execution_id': attempt['id'], 'report_id': 'p1', 'event': 'progress', 'detail': {'phase': 'init'},
        })
        self.assertTrue(p1_dup['duplicate'])
        self.assertTrue(p1_dup['accepted'])

        with self.assertRaises(Conflict):
            rt.call('report_task', {
                'execution_id': attempt['id'], 'report_id': 'p1', 'event': 'progress', 'detail': {'phase': 'different'},
            })

        # Validation error on completed must NOT revoke the token so caller can retry with valid outputs.
        with self.assertRaises(Invalid):
            rt.call('report_task', {
                'execution_id': attempt['id'], 'report_id': 'bad-complete', 'event': 'completed',
                'envelope': {'outputs': {}},
            })
        self.assertEqual(self.store.get(run_id)['executions'][0]['token'], token)

        # Valid completion commits outputs and revokes token.
        complete_args = {
            'execution_id': attempt['id'], 'report_id': 'complete-1', 'event': 'completed',
            'envelope': {'outputs': {'result': 'ok'}},
        }
        c1 = rt.call('report_task', complete_args)
        self.assertTrue(c1['accepted'])
        self.assertIsNone(self.store.get(run_id)['executions'][0]['token'])

        # Replaying the exact same committed report_id with the original token remains idempotent.
        c1_dup = rt.call('report_task', complete_args)
        self.assertTrue(c1_dup['duplicate'])
        self.assertTrue(c1_dup['accepted'])

        # Replaying the committed report_id with different content raises Conflict.
        with self.assertRaises(Conflict):
            rt.call('report_task', {
                'execution_id': attempt['id'], 'report_id': 'complete-1', 'event': 'completed',
                'envelope': {'outputs': {'result': 'tampered'}},
            })

        # Any new report_id using the revoked token is rejected with Conflict.
        for ev in ('progress', 'failed', 'completed'):
            with self.assertRaises(Conflict):
                rt.call('report_task', {
                    'execution_id': attempt['id'], 'report_id': 'after-' + ev, 'event': ev,
                    **({'envelope': {'outputs': {'result': 'late'}}} if ev == 'completed' else {}),
                })

        # Failed terminal state also revokes token immediately.
        run_id_fail = self.store.create(key, 'Fail revocation')['id']
        self.engine.tick(run_id_fail)
        fail_attempt = self.store.get(run_id_fail)['executions'][0]
        fail_rt = RunTools(self.store, run_id_fail, fail_attempt['token'])
        f1 = fail_rt.call('report_task', {
            'execution_id': fail_attempt['id'], 'report_id': 'fail-1', 'event': 'failed',
            'detail': {'message': 'remote error'},
        })
        self.assertTrue(f1['accepted'])
        self.assertEqual(f1['state'], 'fault')
        self.assertIsNone(self.store.get(run_id_fail)['executions'][0]['token'])
        self.assertTrue(fail_rt.call('report_task', {
            'execution_id': fail_attempt['id'], 'report_id': 'fail-1', 'event': 'failed',
            'detail': {'message': 'remote error'},
        })['duplicate'])
        with self.assertRaises(Conflict):
            fail_rt.call('report_task', {
                'execution_id': fail_attempt['id'], 'report_id': 'after-fail', 'event': 'progress',
            })

    def test_restart_recovery_preserves_passive_waiting_and_wait_deadline(self):
        # 1. Passive waiting with wait_timeout survives restart and still completes via callback.
        bp, impls = _passive_loop_doc({'kind': 'external', 'command': [sys.executable, '-c', 'pass'], 'wait_timeout': 120})
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Recover waiting')['id']
        self.advance_until(run_id, lambda r: r['tasks']['work-1']['status'] == 'waiting')
        before = self.store.get(run_id)['executions'][0]
        token, deadline = before['token'], before['wait_deadline']

        # Also test an expired wait_deadline across restart.
        bp_exp, impls_exp = _passive_loop_doc({'kind': 'external', 'wait_timeout': 0.05}, timeout_route=True)
        bp_exp['version'] = 'exp'
        key_exp = self.store.publish(bp_exp, impls_exp)['key']
        run_exp = self.store.create(key_exp, 'Recover expired')['id']
        self.engine.tick(run_exp)

        # Simulate process restart with a fresh Store and Engine.
        self.engine.close()
        time.sleep(0.07)
        self.store = Store(self.root / 'runs.db')
        self.engine = Engine(self.store)
        self.addCleanup(self.engine.close)
        self.engine.recover()

        # Tick active waiting run: must NOT crash trying to run missing observe; preserves token and wait_deadline.
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('observe must not run')):
            self.engine.tick(run_id)
            self.settle()
        after = self.store.get(run_id)['executions'][0]
        self.assertEqual(after['status'], 'waiting')
        self.assertEqual(after['token'], token)
        self.assertEqual(after['wait_deadline'], deadline)
        self.assertEqual(after['wake_at'], deadline)

        # Original callback token still completes cleanly after restart.
        res = RunTools(self.store, run_id, token).call('report_task', {
            'execution_id': after['id'], 'report_id': 'post-restart',
            'event': 'completed', 'envelope': {'outputs': {'result': 'survived-restart'}},
        })
        self.assertTrue(res['accepted'])
        self.assertEqual(self.store.get(run_id)['records']['work.result'][-1]['value'], 'survived-restart')

        # Expired run triggers timeout and fallback cleanly after restart.
        expired_run = self.advance_until(
            run_exp,
            lambda r: any(t['spec']['node'] == 'fallback_step' and t['status'] == 'completed' for t in r['tasks'].values()),
        )
        self.assertEqual(expired_run['tasks']['work-1']['status'], 'fault')

    def test_classic_command_and_observe_polling_external_unchanged(self):
        calls = []

        def handler(command, request_text, *args, **kwargs):
            ctx = json.loads(request_text)
            calls.append((command[0], ctx['observing']))
            rt = RunTools(self.store, ctx['run_id'], ctx['token'])
            if command[0] == 'submit':
                rt.call('report_task', {
                    'task_id': ctx['task_id'], 'execution_id': ctx['execution_id'],
                    'event': 'submitted', 'report_id': 'sub', 'external_id': 'job-classic', 'poll_after': 0.01,
                })
            elif len(calls) == 2:
                rt.call('report_task', {
                    'task_id': ctx['task_id'], 'execution_id': ctx['execution_id'],
                    'event': 'progress', 'report_id': 'prog', 'poll_after': 0.01,
                    'detail': {'phase': 'running', 'progress': 0.5},
                })
            else:
                rt.call('report_task', {
                    'task_id': ctx['task_id'], 'execution_id': ctx['execution_id'],
                    'event': 'completed', 'report_id': 'done', 'envelope': {'outputs': {'result': 'polled-ok'}},
                })
            return subprocess.CompletedProcess(command, 0, 'ok', '')

        bp, impls = _passive_loop_doc({'kind': 'external', 'command': ['submit'], 'observe': ['check']})
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Classic polling')['id']

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=handler):
            for _ in range(5):
                self.engine.tick(run_id)
                self.settle()
                if self.store.get(run_id)['tasks']['work-1']['status'] == 'completed':
                    break
                time.sleep(0.02)
        self.assertEqual(calls, [('submit', False), ('check', True), ('check', True)])
        self.assertEqual(self.store.get(run_id)['records']['work.result'][-1]['value'], 'polled-ok')

        # Polling external with optional wait_timeout also times out cleanly if deadline expires.
        bp_wt, impls_wt = _passive_loop_doc(
            {'kind': 'external', 'command': ['submit'], 'observe': ['check'], 'wait_timeout': 0.05},
            timeout_route=True,
        )
        bp_wt['version'] = 'poll-timeout'
        key_wt = self.store.publish(bp_wt, impls_wt)['key']
        run_wt = self.store.create(key_wt, 'Polling timeout')['id']

        def submit_only(command, request_text, *args, **kwargs):
            return subprocess.CompletedProcess(
                command, 0, json.dumps({'event': 'submitted', 'external_id': 'job-slow', 'poll_after': 60}), '',
            )

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=submit_only):
            self.engine.tick(run_wt)
            self.settle()
        self.assertEqual(self.store.get(run_wt)['tasks']['work-1']['status'], 'waiting')
        time.sleep(0.08)
        timed = self.advance_until(
            run_wt,
            lambda r: any(t['spec']['node'] == 'fallback_step' and t['status'] == 'completed' for t in r['tasks'].values()),
        )
        self.assertEqual(timed['tasks']['work-1']['status'], 'fault')

    def test_prompt_engine_wakeup_on_report_task_and_send_event(self):
        bp, impls = _passive_loop_doc({'kind': 'external'})
        bp['nodes']['wait_ev'] = {
            'instructions': 'Wait for event',
            'inputs': {},
            'outputs': {'payload': {'record_type': 'summary'}},
        }
        impls['wait_ev'] = {'options': {'default': {'kind': 'event', 'event': 'ping', 'wait': {'key': 'k1'}}}, 'default': 'default'}
        key = self.store.publish(bp, impls)['key']
        run_id = self.store.create(key, 'Wakeup test')['id']
        self.engine.tick(run_id)
        attempt = self.store.get(run_id)['executions'][0]

        # 1. RunTools.call('report_task') wakes live Engine bound to the same store without blocking.
        self.engine.wakeup.clear()
        woken = []
        ready = threading.Event()
        def waiter():
            ready.set()
            t0 = time.monotonic()
            ok = self.engine.wait_for_wake(timeout=3.0)
            woken.append((ok, time.monotonic() - t0))

        thread = threading.Thread(target=waiter)
        thread.start()
        self.assertTrue(ready.wait(2.0))
        time.sleep(0.01)
        RunTools(self.store, run_id, attempt['token']).call('report_task', {
            'execution_id': attempt['id'], 'report_id': 'wake-p1', 'event': 'progress',
        })
        thread.join(timeout=3.0)
        self.assertEqual(len(woken), 1)
        self.assertTrue(woken[0][0])
        self.assertLess(woken[0][1], 1.0)

        # 2. Failed report_task must not trigger spurious wake.
        self.engine.wakeup.clear()
        with self.assertRaises(Conflict):
            RunTools(self.store, run_id, 'bad-token').call('report_task', {
                'execution_id': attempt['id'], 'report_id': 'wake-bad', 'event': 'progress',
            })
        self.assertFalse(self.engine.wakeup.is_set())

        # 3. send_event via RunTools and engine.event both signal wakeup promptly.
        self.engine.wakeup.clear()
        RunTools(self.store, run_id).call('send_event', {
            'event_id': 'ev-1', 'name': 'ping', 'key': 'k1', 'payload': {'payload': {'ok': True}},
        })
        self.assertTrue(self.engine.wakeup.is_set())

        self.engine.wakeup.clear()
        self.engine.event(run_id, 'ev-2', 'ping', {'payload': {'ok': True}}, key='k1')
        self.assertTrue(self.engine.wakeup.is_set())

    def test_check_loop_scenarios_with_passive_external_and_timeout(self):
        # 1. Pure passive external (no command, no observe) with wait_timeout + routes.
        bp, impls = _passive_loop_doc(
            {'kind': 'external', 'wait_timeout': 60},
            complete_route=True,
            timeout_route=True,
        )
        draft = self.store.save_draft(bp, impls)
        tools = PlatformTools(self.store)

        scenarios = [
            {
                'name': 'passive progress then completed',
                'steps': [
                    {'ref': 'work:primary', 'report': {'event': 'progress', 'detail': {'phase': 'step-1', 'progress': 0.5}}},
                    {'ref': 'work:primary', 'report': {'event': 'completed', 'envelope': {'outputs': {'result': 'sim-ok'}}}, 'duplicate': True},
                    {'ref': 'finish:primary', 'report': {'event': 'completed', 'envelope': {'outputs': {'summary': {'received': 'sim-ok'}}}}},
                ],
                'assertions': [
                    {'message': 'Work completed', 'test': _eq(['by_ref', 'work:primary', 'status'], 'completed')},
                    {'message': 'Follow-up received output', 'test': _eq(['by_ref', 'finish:primary', 'resolved_inputs', 'value'], 'sim-ok')},
                    {'message': 'Follow-up completed', 'test': _eq(['by_ref', 'finish:primary', 'status'], 'completed')},
                ],
            },
            {
                'name': 'passive timeout fires fallback route',
                'steps': [
                    {'ref': 'work:primary', 'report': {'event': 'timeout', 'detail': {'message': 'External waiting deadline reached'}}},
                    {'ref': 'fallback:primary', 'report': {'event': 'completed', 'envelope': {'outputs': {'summary': {'recovered': 'alpha'}}}}},
                ],
                'assertions': [
                    {'message': 'Work faulted on timeout', 'test': _eq(['by_ref', 'work:primary', 'status'], 'fault')},
                    {'message': 'Fallback route fired', 'test': _eq(['by_ref', 'fallback:primary', 'status'], 'completed')},
                    {'message': 'Fallback saw timeout message', 'test': _eq(['by_ref', 'fallback:primary', 'resolved_inputs', 'reason'], 'External waiting deadline reached')},
                ],
            },
        ]

        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('no commands in scenarios')):
            result = tools.call('check_loop', {'mode': 'test', 'draft_id': draft['id'], 'scenarios': scenarios})
        self.assertTrue(result['passed'], [(s['name'], s['error'], s['assertions']) for s in result['scenarios']])
        # Pure passive external never spawned execute() at all (zero observe calls).
        self.assertFalse(any(c['observe'] for s in result['scenarios'] for c in s['intercepted_calls']))

        # 2. Passive external WITH command (no observe) also passes scenarios with direct timeout (without submitted step).
        bp_cmd, impls_cmd = _passive_loop_doc(
            {'kind': 'external', 'command': ['never-run-submit'], 'wait_timeout': 60},
            timeout_route=True,
        )
        with patch('loop_anything.runtime.timeline_runtime.run_command', side_effect=AssertionError('no commands in scenarios')):
            cmd_res = run_scenarios({'loop_definition': bp_cmd, 'implementations': impls_cmd}, [scenarios[1]])
        self.assertTrue(cmd_res['passed'], [(s['name'], s['error'], s['assertions']) for s in cmd_res['scenarios']])
        self.assertFalse(any(c['observe'] for c in cmd_res['scenarios'][0]['intercepted_calls']))

    def test_edit_loop_and_config_wait_timeout_plus_scheduler_wakeup(self):
        from loop_anything.capabilities import required_capabilities
        from loop_anything.packaging.configuration import patch as patch_impl
        from loop_anything.runtime.scheduling import Scheduler

        tools = PlatformTools(self.store)
        created = tools.call('edit_loop', {'action': 'create', 'name': 'Passive Authoring Check'})
        draft_id = created['draft_id']
        rev = created['revision']
        res = tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': draft_id, 'revision': rev,
            'node_id': 'job', 'label': 'External Job',
            'outputs': [{'name': 'result', 'type': 'string'}],
        })
        rev = res['revision']
        res = tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft_id, 'revision': rev,
            'node_id': 'job', 'kind': 'external', 'wait_timeout': 120,
        })
        draft_doc = tools.call('read_loop', {'draft_id': draft_id})['loop']
        self.assertEqual(draft_doc['implementations']['job']['options']['default']['wait_timeout'], 120)
        self.assertIn('passive_external', required_capabilities(draft_doc['loop_definition'], draft_doc['implementations']))

        patched = patch_impl({'kind': 'external', 'wait_timeout': 120}, {'wait_timeout': 300}, 'job')
        self.assertEqual(patched['wait_timeout'], 300)

        # Scheduler wired to engine.wakeup wakes promptly instead of waiting out the long interval.
        stop = threading.Event()
        fired = threading.Event()
        self.engine.wakeup.clear()
        scheduler = Scheduler(stop, wake=self.engine.wakeup)
        scheduler.add(lambda: fired.set(), interval=5.0, immediate=False)
        t = threading.Thread(target=scheduler.run, daemon=True)
        t.start()
        try:
            time.sleep(0.05)
            self.assertFalse(fired.is_set())
            t0 = time.monotonic()
            self.engine.wake('run-test')
            self.assertTrue(fired.wait(timeout=1.0), 'Scheduler did not wake promptly on engine.wake()')
            self.assertLess(time.monotonic() - t0, 0.5)
        finally:
            stop.set()
            self.engine.wake()
            t.join(timeout=2.0)


if __name__ == '__main__':
    unittest.main()
