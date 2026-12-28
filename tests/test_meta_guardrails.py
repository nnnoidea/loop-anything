"""Tests for Meta-Loop Safety Guardrails (locked eval_cases + server-enforced draft_only scope)."""
import copy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from loop_anything.interfaces.agent_tasks import acquire
from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import install, make_archive, set_alias
from loop_anything.packaging import replay as replay_mod
from loop_anything.runtime.agent_prompt import mask_prompt, receiver_context, task_context
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.timeline_model import validate_v2
from loop_anything.runtime.tool_mailbox import ToolMailbox

REPO_ROOT = Path(__file__).resolve().parent.parent


def _agent_loop_doc(loop_id='meta-opt', version='1', draft_only_limit=None):
    bp = {
        'schema_version': 2,
        'id': loop_id,
        'version': version,
        'name': f'Loop {loop_id}',
        'entry': 'decide',
        'handbook': {'instructions': 'Review metrics and propose an improved draft.'},
        'records': {'decision': {'type': 'object'}},
        'nodes': {
            'decide': {
                'instructions': 'Make a decision and report outputs.',
                'inputs': {},
                'outputs': {'decision': {'record_type': 'decision'}},
            },
        },
        'seed': {'id': 'decide-1', 'node': 'decide', 'inputs': {}, 'outputs': {'decision': {'id': 'decision'}}},
        'plans': {},
    }
    if draft_only_limit is not None:
        bp['limits'] = {'draft_only': draft_only_limit}
    impls = {
        'decide': {
            'options': {
                'default': {'kind': 'agent'},
            },
            'default': 'default',
        },
    }
    return {'loop_definition': bp, 'implementations': impls}


def _parent_calling_child_doc(child_key, loop_id='meta-parent', draft_only_limit=None):
    bp = {
        'schema_version': 2,
        'id': loop_id,
        'version': '1',
        'name': 'Meta Parent',
        'entry': 'delegate',
        'handbook': {'instructions': 'Delegate optimization to child Loop.'},
        'records': {'decision': {'type': 'object'}},
        'nodes': {
            'delegate': {
                'instructions': 'Call child Loop',
                'inputs': {},
                'outputs': {'decision': {'record_type': 'decision'}},
            },
        },
        'seed': {'id': 'delegate-1', 'node': 'delegate', 'inputs': {}, 'outputs': {'decision': {'id': 'decision'}}},
        'plans': {},
    }
    if draft_only_limit is not None:
        bp['limits'] = {'draft_only': draft_only_limit}
    impls = {
        'delegate': {
            'options': {
                'default': {
                    'kind': 'loop',
                    'loop': {
                        'key': child_key,
                        'inputs': {},
                        'result': {'outputs': {'decision': {'$': 'records.decision'}}},
                    },
                },
            },
            'default': 'default',
        },
    }
    return {'loop_definition': bp, 'implementations': impls}


class MetaGuardrailsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'data' / 'platform.sqlite3')
        self.tools = PlatformTools(self.store)

    def _seed_completed_agent_run(self, loop_key):
        started = self.tools.call('start_run', {'request_id': f'seed-{os.urandom(4).hex()}', 'key': loop_key, 'title': 'Historical Run'})
        run_id = started['run_id']
        token = started['token']
        task_id = started['entry_task_id']
        # Attach a synthetic completed execution record and finish the entry task
        self.tools.call('report_task', {
            'run_id': run_id, 'token': token, 'task_id': task_id,
            'event': 'completed', 'report_id': 'rep-1',
            'envelope': {'outputs': {'decision': {'action': 'keep', 'score': 0.9}}},
        })
        self.tools.call('finish', {'run_id': run_id, 'token': token})
        return run_id, task_id

    def test_locked_eval_cases_protect_mutations_and_delete_until_explicit_unlock(self):
        key = install(self.store, make_archive(_agent_loop_doc()))['key']
        run_id, task_id = self._seed_completed_agent_run(key)

        # Default capture is unlocked (locked=False)
        c_open = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': run_id, 'task_id': task_id, 'name': 'Open benchmark',
            'notes': 'initial note', 'tags': ['core'],
        })
        self.assertFalse(c_open['case']['locked'])
        unlocked_id = c_open['case_id']

        # Unlocked case can be updated freely and locked via update(locked=True)
        updated = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update',
            'case_id': unlocked_id, 'notes': 'refined note', 'locked': True,
        })
        self.assertTrue(updated['case']['locked'])

        # Direct capture with locked=True creates a locked case immediately
        c_locked = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': run_id, 'task_id': task_id, 'name': 'Frozen benchmark',
            'locked': True,
            'assertions': [{'message': 'Action must stay keep', 'test': {'op': 'eq', 'args': [{'path': 'candidate.outputs.decision.action'}, 'keep']}}],
        })
        self.assertTrue(c_locked['case']['locked'])
        locked_id = c_locked['case_id']

        # List and read expose locked indicator
        listed = self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'list', 'loop_id': 'meta-opt'})
        by_id = {c['id']: c for c in listed['cases']}
        self.assertTrue(by_id[locked_id]['locked'])
        self.assertTrue(by_id[unlocked_id]['locked'])
        self.assertTrue(self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'read', 'case_id': locked_id})['case']['locked'])

        # Every protected mutation field on a locked case fails with Conflict without unlock=True
        extra_file = self.root / 'extra.txt'
        extra_file.write_text('sample\n', encoding='utf-8')
        for payload in (
            {'name': 'Tampered'},
            {'notes': 'Tampered notes'},
            {'tags': ['tampered']},
            {'assertions': []},
            {'extra_paths': [str(extra_file)]},
            {'locked': False},
        ):
            with self.assertRaisesRegex(Conflict, 'Eval case is locked; explicit unlock is required'):
                self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'update', 'case_id': locked_id, **payload})

        # Deleting a locked case fails with Conflict without unlock=True
        with self.assertRaisesRegex(Conflict, 'Eval case is locked; explicit unlock is required'):
            self.tools.call('check_loop', {'mode': 'eval_cases', 'operation': 'delete', 'case_id': locked_id})

        # Adding NEW cases via capture is ALWAYS allowed
        c_new = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': run_id, 'task_id': task_id, 'name': 'Additional case',
        })
        self.assertFalse(c_new['case']['locked'])

        # Authorized non-draft-only caller with unlock=True can update and re-lock or unlock, and can delete
        relocked = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update',
            'case_id': locked_id, 'unlock': True, 'notes': 'reviewed update', 'locked': True,
        })
        self.assertTrue(relocked['case']['locked'])
        self.assertEqual(relocked['case']['notes'], 'reviewed update')

        unlocked = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update',
            'case_id': locked_id, 'unlock': True, 'name': 'Unlocked benchmark',
        })
        self.assertFalse(unlocked['case']['locked'])
        self.assertEqual(unlocked['case']['name'], 'Unlocked benchmark')

        # Delete a locked case with unlock=True
        deleted = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'delete', 'case_id': unlocked_id, 'unlock': True,
        })
        self.assertTrue(deleted['deleted'])

    def test_limits_draft_only_validation_and_inheritance(self):
        # Non-boolean limits.draft_only fails validation
        bad_doc = _agent_loop_doc(draft_only_limit='yes')
        report = validate_v2(bad_doc['loop_definition'], bad_doc['implementations'])
        self.assertFalse(report['valid'])
        self.assertTrue(any('draft_only' in err for err in report['errors']))

        # Boolean limits.draft_only=True validates and publishes cleanly
        good_doc = _agent_loop_doc(loop_id='meta-guarded', draft_only_limit=True)
        self.assertTrue(validate_v2(good_doc['loop_definition'], good_doc['implementations'])['valid'])
        guarded_key = install(self.store, make_archive(good_doc))['key']

        # start_run without draft_only inherits True from limits.draft_only
        started = self.tools.call('start_run', {'request_id': 'lim-1', 'key': guarded_key, 'title': 'Guarded Run'})
        self.assertTrue(started['draft_only'])
        self.assertTrue(self.store.get(started['run_id'])['draft_only'])

        # Explicitly trying to disable draft_only on a limits.draft_only=True Loop fails with Conflict
        with self.assertRaisesRegex(Conflict, 'draft_only'):
            self.tools.call('start_run', {'request_id': 'lim-2', 'key': guarded_key, 'title': 'Bypass', 'draft_only': False})

        # Child Runs inherit draft_only=True from parent Run
        child_key = install(self.store, make_archive(_agent_loop_doc(loop_id='meta-child')))['key']
        parent_key = install(self.store, make_archive(_parent_calling_child_doc(child_key)))['key']
        parent_started = self.tools.call('start_run', {
            'request_id': 'parent-draft-only', 'key': parent_key, 'title': 'Parent Draft Only', 'draft_only': True,
        })
        self.assertTrue(parent_started['draft_only'])
        engine = Engine(self.store)
        self.addCleanup(engine.close)
        engine.tick(parent_started['run_id'])
        engine.tick(parent_started['run_id'])
        child_id = self.store.get(parent_started['run_id'])['tasks']['delegate-1']['child_call']['run_id']
        child_run = self.store.get(child_id)
        self.assertTrue(child_run['draft_only'])

        # Continuations inherit draft_only=True and reject draft_only=False
        self.tools.call('control_run', {
            'action': 'terminate', 'run_id': started['run_id'], 'token': started['token'],
        })
        plain_key = install(self.store, make_archive(_agent_loop_doc(loop_id='meta-plain')))['key']
        with self.assertRaisesRegex(Conflict, 'draft_only'):
            self.tools.call('start_run', {
                'request_id': 'cont-bypass', 'key': plain_key, 'title': 'Cont Bypass',
                'continue_run_id': started['run_id'], 'draft_only': False,
            })
        cont = self.tools.call('start_run', {
            'request_id': 'cont-ok', 'key': plain_key, 'title': 'Cont Inherit',
            'continue_run_id': started['run_id'],
        })
        self.assertTrue(cont['draft_only'])
        self.assertTrue(self.store.get(cont['run_id'])['draft_only'])

    def test_agent_prompt_scopes_tool_url_and_binds_caller_credentials_for_draft_only(self):
        key = install(self.store, make_archive(_agent_loop_doc()))['key']
        # 1. Ordinary (non-draft-only) Run keeps standard platform_url and omits tool_url/draft_only
        normal = self.tools.call('start_run', {'request_id': 'prompt-normal', 'key': key, 'title': 'Normal'})
        normal_run = self.store.get(normal['run_id'])
        exec_norm = {
            'id': 'exec-n', 'task_id': normal['entry_task_id'], 'node': 'decide',
            'token': normal['token'], 'implementation': {'kind': 'agent'},
            'inputs': {}, 'sources': {}, 'parameters': {}, 'record_refs': {},
        }
        ctx_norm = task_context(self.store, normal_run, exec_norm, 'http://127.0.0.1:8787', None)
        self.assertEqual(ctx_norm['platform_url'], 'http://127.0.0.1:8787')
        self.assertNotIn('tool_url', ctx_norm)
        self.assertNotIn('draft_only', ctx_norm)

        # 2. draft_only Run over HTTP gets scoped platform_url, tool_url, and bound caller credentials
        guarded = self.tools.call('start_run', {'request_id': 'prompt-guarded', 'key': key, 'title': 'Guarded', 'draft_only': True})
        guarded_run = self.store.get(guarded['run_id'])
        tok = guarded['token']
        exec_g = {
            'id': 'exec-g', 'task_id': guarded['entry_task_id'], 'node': 'decide',
            'token': tok, 'implementation': {'kind': 'agent'},
            'inputs': {}, 'sources': {}, 'parameters': {}, 'record_refs': {},
        }
        ctx_http = task_context(self.store, guarded_run, exec_g, 'http://127.0.0.1:8787', None)
        expected_base = f"http://127.0.0.1:8787/runs/{guarded['run_id']}/executions/{tok}"
        self.assertEqual(ctx_http['platform_url'], expected_base)
        self.assertEqual(ctx_http['tool_url'], expected_base + '/api/tools')
        self.assertTrue(ctx_http['draft_only'])
        self.assertEqual(ctx_http['caller_run_id'], guarded['run_id'])
        self.assertEqual(ctx_http['caller_token'], tok)
        self.assertIn('caller_run_id', ctx_http['tools']['manage_loop']['bound'])
        self.assertIn('caller_token', ctx_http['tools']['manage_loop']['bound'])
        self.assertIn('caller_run_id', ctx_http['tools']['check_loop']['bound'])
        self.assertIn('caller_token', ctx_http['tools']['check_loop']['bound'])

        # receiver_context preserves scoped run/execution path when rewriting server_url
        rewritten = receiver_context(ctx_http, server_url='https://team.example.com')
        self.assertEqual(rewritten['platform_url'], f"https://team.example.com/runs/{guarded['run_id']}/executions/{tok}")
        self.assertEqual(rewritten['tool_url'], f"https://team.example.com/runs/{guarded['run_id']}/executions/{tok}/api/tools")

        # mask_prompt redacts the token from both platform_url and tool_url
        masked = mask_prompt(json.dumps(ctx_http), tok)
        self.assertNotIn(tok, masked)

        # 3. draft_only Run over NAS keeps nas:/// platform_url intact and binds caller credentials
        ctx_nas = task_context(self.store, guarded_run, exec_g, 'nas:///shared/team-box', None)
        self.assertEqual(ctx_nas['platform_url'], 'nas:///shared/team-box')
        self.assertEqual(ctx_nas['tool_url'], 'nas:///shared/team-box/api/tools')
        self.assertIn('caller_run_id', ctx_nas['tools']['manage_loop']['bound'])
        self.assertIn('caller_token', ctx_nas['tools']['manage_loop']['bound'])

    def test_server_side_draft_only_enforcement_via_scoped_and_mailbox_paths(self):
        key_v1 = install(self.store, make_archive(_agent_loop_doc(version='1')))['key']
        key_v2 = install(self.store, make_archive(_agent_loop_doc(version='2')))['key']
        set_alias(self.store, 'stable', key_v1)

        hist_run_id, hist_task_id = self._seed_completed_agent_run(key_v1)
        locked_case = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': hist_run_id, 'task_id': hist_task_id, 'name': 'Locked Eval', 'locked': True,
        })['case_id']
        open_case = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': hist_run_id, 'task_id': hist_task_id, 'name': 'Open Eval', 'locked': False,
        })['case_id']

        # Start a draft_only Run and get its active operation token
        started = self.tools.call('start_run', {
            'request_id': 'meta-draft-run', 'key': key_v1, 'title': 'Meta Optimize', 'draft_only': True,
        })
        run_id, token = started['run_id'], started['token']

        # ALLOWED under draft_only (testing via keyword scope = HTTP scoped route)
        self.assertIn('loops', self.tools.call('list_loops', {}, caller_run_id=run_id, caller_token=token))
        self.assertEqual(self.tools.call('read_loop', {'key': key_v1}, caller_run_id=run_id, caller_token=token)['loop']['key'], key_v1)
        self.assertEqual(len(self.tools.call('manage_loop', {'action': 'list_aliases'}, caller_run_id=run_id, caller_token=token)['aliases']), 1)

        draft = self.tools.call('edit_loop', {'action': 'copy', 'key': key_v1, 'new_version': True}, caller_run_id=run_id, caller_token=token)
        draft_id, draft_rev = draft['draft_id'], draft['revision']
        edited = self.tools.call('edit_loop', {
            'action': 'set_loop', 'draft_id': draft_id, 'revision': draft_rev, 'description': 'Improved draft',
        }, caller_run_id=run_id, caller_token=token)
        draft_rev = edited['revision']

        val = self.tools.call('check_loop', {'mode': 'validate', 'draft_id': draft_id}, caller_run_id=run_id, caller_token=token)
        self.assertTrue(val['valid'])

        exp = self.tools.call('manage_loop', {'action': 'export', 'draft_id': draft_id}, caller_run_id=run_id, caller_token=token)
        self.assertTrue(exp['base64'])

        # Capturing NEW cases and running offline replay (dry_run) are ALLOWED
        captured_new = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': hist_run_id, 'task_id': hist_task_id, 'name': 'New case from draft_only',
        }, caller_run_id=run_id, caller_token=token)
        self.assertTrue(captured_new['case_id'].startswith('eval-'))

        dry_replay = self.tools.call('check_loop', {
            'mode': 'replay', 'draft_id': draft_id, 'case_id': locked_case, 'dry_run': True,
        }, caller_run_id=run_id, caller_token=token)
        self.assertTrue(dry_replay['passed'])

        # Updating an UNLOCKED case without unlock=True is allowed
        upd_open = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'update', 'case_id': open_case, 'notes': 'draft note',
        }, caller_run_id=run_id, caller_token=token)
        self.assertEqual(upd_open['case']['notes'], 'draft note')

        # DETERMINISTICALLY REJECTED with Conflict under draft_only:
        blocked_calls = [
            ('manage_loop', {'action': 'publish', 'draft_id': draft_id, 'revision': draft_rev}),
            ('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': key_v2}),
            ('manage_loop', {'action': 'delete_alias', 'alias': 'stable'}),
            ('manage_loop', {'action': 'archive', 'key': key_v2, 'archived': True}),
            ('manage_loop', {'action': 'delete', 'key': key_v2}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'update', 'case_id': locked_case, 'notes': 'hacked'}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'update', 'case_id': locked_case, 'notes': 'hacked', 'unlock': True}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'delete', 'case_id': locked_case}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'delete', 'case_id': locked_case, 'unlock': True}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'update', 'case_id': open_case, 'notes': 'try unlock', 'unlock': True}),
            ('check_loop', {'mode': 'eval_cases', 'operation': 'delete', 'case_id': open_case, 'unlock': True}),
            ('start_run', {'request_id': 'escape-1', 'key': key_v1, 'title': 'Escape', 'draft_only': False}),
        ]
        for tool_name, tool_args in blocked_calls:
            # 1. Scoped HTTP path (keyword caller_run_id / caller_token)
            res_http = self.tools.respond(tool_name, tool_args, caller_run_id=run_id, caller_token=token)
            self.assertFalse(res_http['ok'], f'Expected block for {tool_name} {tool_args}')
            self.assertEqual(res_http['error']['code'], 'conflict', f'Expected conflict for {tool_name} {tool_args}: {res_http}')

            # 2. NAS / JSON arguments path (caller_run_id / caller_token in arguments)
            res_args = self.tools.respond(tool_name, {**tool_args, 'caller_run_id': run_id, 'caller_token': token})
            self.assertFalse(res_args['ok'], f'Expected block via args for {tool_name} {tool_args}')
            self.assertEqual(res_args['error']['code'], 'conflict', f'Expected conflict via args for {tool_name} {tool_args}: {res_args}')

        # Spoofing a different caller_run_id/caller_token inside JSON body when scoped by URL fails with Conflict
        other = self.tools.call('start_run', {'request_id': 'other-normal', 'key': key_v1, 'title': 'Other Normal'})
        spoof = self.tools.respond(
            'manage_loop',
            {'action': 'publish', 'draft_id': draft_id, 'revision': draft_rev,
             'caller_run_id': other['run_id'], 'caller_token': other['token']},
            caller_run_id=run_id, caller_token=token,
        )
        self.assertFalse(spoof['ok'])
        self.assertEqual(spoof['error']['code'], 'conflict')
        self.assertIn('mismatch', spoof['error']['message'].lower())

        # Spawning a Run from a draft_only caller automatically inherits draft_only=True
        spawned = self.tools.call('start_run', {
            'request_id': 'spawned-from-draft', 'key': key_v1, 'title': 'Spawned',
        }, caller_run_id=run_id, caller_token=token)
        self.assertTrue(spawned['draft_only'])
        self.assertTrue(self.store.get(spawned['run_id'])['draft_only'])

        # ToolMailbox (nas:///) dispatch enforces draft_only identically via caller_run_id/caller_token
        engine = Engine(self.store)
        self.addCleanup(engine.close)
        mailbox = ToolMailbox(self.store, self.root / 'nas-box', engine)
        mb_blocked = mailbox.dispatch({
            'tool': 'manage_loop',
            'arguments': {'action': 'publish', 'draft_id': draft_id, 'revision': draft_rev,
                          'caller_run_id': run_id, 'caller_token': token},
            'scope': [],
        })
        self.assertFalse(mb_blocked['ok'])
        self.assertEqual(mb_blocked['error']['code'], 'conflict')

        mb_allowed = mailbox.dispatch({
            'tool': 'check_loop',
            'arguments': {'mode': 'validate', 'draft_id': draft_id, 'caller_run_id': run_id, 'caller_token': token},
            'scope': [],
        })
        self.assertTrue(mb_allowed['ok'])
        self.assertTrue(mb_allowed['valid'])

        # Non-draft-only caller with valid token CAN publish
        allowed_normal = self.tools.call('manage_loop', {
            'action': 'publish', 'draft_id': draft_id, 'revision': draft_rev,
        }, caller_run_id=other['run_id'], caller_token=other['token'])
        self.assertTrue(allowed_normal['installed'])

        # Revoked token (after completing entry task and calling finish) is rejected with Conflict
        self.tools.call('report_task', {
            'run_id': run_id, 'token': token, 'task_id': started['entry_task_id'],
            'event': 'completed', 'report_id': 'done-meta',
            'envelope': {'outputs': {'decision': {'action': 'draft_ready'}}},
        })
        self.tools.call('finish', {'run_id': run_id, 'token': token})
        after_finish = self.tools.respond('list_loops', {}, caller_run_id=run_id, caller_token=token)
        self.assertFalse(after_finish['ok'])
        self.assertEqual(after_finish['error']['code'], 'conflict')

    def test_scoped_http_route_dispatch_in_server_without_sockets(self):
        """Exercise /runs/<run_id>/executions/<token>/api/tools GET & POST routes directly."""
        from loop_anything.interfaces import server as server_mod
        key = install(self.store, make_archive(_agent_loop_doc()))['key']
        started = self.tools.call('start_run', {'request_id': 'srv-1', 'key': key, 'title': 'Scoped HTTP', 'draft_only': True})
        run_id, token = started['run_id'], started['token']
        draft = self.tools.call('edit_loop', {'action': 'copy', 'key': key, 'new_version': True})

        # Verify server.py contains the exact scoped route handler and invoke it by intercepting LocalHTTPServer
        captured_handler_cls = []

        class _CaptureServer:
            def __init__(self, addr, handler_cls):
                captured_handler_cls.append(handler_cls)
                self.server_port = 9999
                self.server_address = ('127.0.0.1', 9999)

            def serve_forever(self):
                raise KeyboardInterrupt()

            def server_close(self):
                pass

        engine = Engine(self.store)
        self.addCleanup(engine.close)
        with patch.object(server_mod, 'ThreadingHTTPServer', _CaptureServer), \
             patch('loop_anything.runtime.service_host.ServiceHost.start', lambda s: s), \
             patch('loop_anything.runtime.service_host.ServiceHost.close', lambda s: None):
            try:
                server_mod.serve(self.store, engine, 0)
            except KeyboardInterrupt:
                pass
        self.assertEqual(len(captured_handler_cls), 1)
        handler_cls = captured_handler_cls[0]

        def _invoke(method, path, payload=None):
            h = object.__new__(handler_cls)
            h.path = path
            h.client_address = ('127.0.0.1', 12345)
            body_bytes = json.dumps(payload).encode('utf-8') if payload is not None else b''
            h.headers = {'Host': '127.0.0.1:9999', 'Content-Type': 'application/json', 'Content-Length': str(len(body_bytes))}
            h.rfile = io.BytesIO(body_bytes)
            sent = []
            h.send = lambda data, status=200, compressible=True: sent.append((status, data))
            if method == 'GET':
                h.do_GET()
            else:
                h.do_POST()
            self.assertEqual(len(sent), 1)
            return sent[0]

        scoped_path = f'/runs/{run_id}/executions/{token}/api/tools'
        status_get, data_get = _invoke('GET', scoped_path)
        self.assertEqual(status_get, 200)
        self.assertTrue(data_get['ok'])
        self.assertTrue(data_get['draft_only'])
        self.assertEqual(data_get['scoped_run_id'], run_id)

        # POST publish via scoped route -> 409 Conflict
        status_pub, data_pub = _invoke('POST', scoped_path, {
            'tool': 'manage_loop',
            'arguments': {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']},
        })
        self.assertEqual(status_pub, 409)
        self.assertFalse(data_pub['ok'])
        self.assertEqual(data_pub['error']['code'], 'conflict')

        # POST validate via scoped route -> 200 OK
        status_val, data_val = _invoke('POST', scoped_path, {
            'tool': 'check_loop',
            'arguments': {'mode': 'validate', 'draft_id': draft['draft_id']},
        })
        self.assertEqual(status_val, 200)
        self.assertTrue(data_val['ok'])
        self.assertTrue(data_val['valid'])

        # Bad token -> 409 Conflict
        status_bad, _ = _invoke('GET', f'/runs/{run_id}/executions/bad-token/api/tools')
        self.assertEqual(status_bad, 409)

    def test_web_evals_renders_lock_indicator(self):
        if shutil.which('node') is None:
            self.skipTest('node not available')
        script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(REPO_ROOT / 'loop_anything/web/evals.js'))}, 'utf8');
const ctx = {{
  esc: v => String(v ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c])),
  routeHash: () => '#evals',
  document: {{ addEventListener() {{}} }},
  $: () => null,
}};
vm.runInNewContext(src, ctx);
const html = ctx.evalCasesHTML([
  {{ id: 'eval-1', loop_id: 'demo', loop_name: 'Demo', node_id: 'n1', node_label: 'Decide', name: 'Frozen Case', locked: true, tags: [], baseline_summary: {{}}, assertion_count: 1 }},
  {{ id: 'eval-2', loop_id: 'demo', loop_name: 'Demo', node_id: 'n1', node_label: 'Decide', name: 'Open Case', locked: false, tags: [], baseline_summary: {{}}, assertion_count: 0 }},
]);
console.log(html);
"""
        proc = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True)
        out = proc.stdout
        self.assertIn('已锁定', out)
        self.assertEqual(out.count('已锁定'), 2)  # title attr + visible badge on the locked case only

    def test_routing_ledger_preserves_scoped_execution_url_isolation(self):
        from loop_anything.runtime.tool_client import module as client_module
        routing = client_module('routing')
        ledger_path = Path(self.tmp.name) / 'routing.sqlite3'
        ledger = routing.Ledger(ledger_path)
        try:
            base_url = 'http://127.0.0.1:8877'
            scoped_url = f'{base_url}/runs/run-draft/executions/tok-secret'
            self.assertTrue(routing._is_scoped_url(scoped_url))
            self.assertFalse(routing._is_scoped_url(base_url))

            with ledger.db:
                normal_work = ledger.create(base_url, 'ws-1')
                scoped_work = ledger.create(scoped_url, 'ws-1')

            # Completing a call on the scoped URL must NEVER overwrite normal_work's URL.
            ledger.verify(scoped_work, 'ws-1', url=scoped_url)
            self.assertEqual(ledger.get(normal_work)['url'], base_url)
            self.assertEqual(ledger.get(scoped_work)['url'], scoped_url)

            # Completing a normal call or rebinding workspace must NEVER strip scoped_work's URL.
            ledger.verify(normal_work, 'ws-1', url='http://127.0.0.1:9900')
            self.assertEqual(ledger.get(normal_work)['url'], 'http://127.0.0.1:9900')
            self.assertEqual(ledger.get(scoped_work)['url'], scoped_url)

            ledger.rebind('http://127.0.0.1:9911', workspace_id='ws-1')
            self.assertEqual(ledger.get(normal_work)['url'], 'http://127.0.0.1:9911')
            self.assertEqual(ledger.get(scoped_work)['url'], scoped_url)
        finally:
            ledger.close()


if __name__ == '__main__':
    unittest.main()
