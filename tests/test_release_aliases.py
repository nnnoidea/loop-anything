"""Tests for Published Loop Release Aliases (`alias -> immutable published key`)."""
import copy
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import (
    MAX_ALIAS_HISTORY, _child_loop_installed, delete_alias, install, list_aliases,
    load_installed, make_archive, resolve_key, set_alias, smoke, validate_alias,
)
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _command_loop_doc(loop_id='worker', version='1', name='Worker Loop', output_value='v1-out'):
    payload = {
        'event': 'completed',
        'envelope': {
            'settings': {
                'objective': f'Run {loop_id} v{version}',
                'completion_rule': {
                    'op': 'and',
                    'args': [
                        {'op': 'ge', 'args': [{'path': ['completed', 'step']}, 1]},
                        {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]},
                    ],
                },
            },
            'outputs': {'result': output_value},
        },
    }
    script = (
        'import json, sys\n'
        'json.load(sys.stdin)\n'
        f'print(json.dumps({payload!r}))\n'
    ).encode('utf-8')
    bp = {
        'schema_version': 2,
        'id': loop_id,
        'version': version,
        'name': name,
        'entry': 'step',
        'handbook': {'instructions': f'Run {loop_id} version {version}.'},
        'records': {'text': {'type': 'string'}},
        'nodes': {
            'step': {
                'instructions': 'Produce output',
                'inputs': {},
                'outputs': {'result': {'record_type': 'text'}},
            },
        },
        'seed': {'id': 'step-1', 'node': 'step', 'inputs': {}, 'outputs': {'result': {'id': 'result'}}},
        'plans': {},
    }
    impls = {
        'step': {
            'options': {
                'default': {'kind': 'command', 'command': ['python3', 'scripts/run.py']},
            },
            'default': 'default',
        },
    }
    return {'loop_definition': bp, 'implementations': impls}, {'scripts/run.py': (script, False)}


def _parent_calling_child_doc(child_ref, loop_id='caller', version='1'):
    bp = {
        'schema_version': 2,
        'id': loop_id,
        'version': version,
        'name': 'Caller Loop',
        'entry': 'invoke',
        'handbook': {'instructions': 'Delegate work to a child Loop via release alias.'},
        'records': {'text': {'type': 'string'}},
        'nodes': {
            'invoke': {
                'instructions': 'Call child Loop',
                'inputs': {},
                'outputs': {'result': {'record_type': 'text'}},
            },
        },
        'seed': {'id': 'call-1', 'node': 'invoke', 'inputs': {}, 'outputs': {'result': {'id': 'out'}}},
        'plans': {},
    }
    impls = {
        'invoke': {
            'options': {
                'default': {
                    'kind': 'loop',
                    'loop': {
                        'key': child_ref,
                        'inputs': {},
                        'result': {'outputs': {'result': {'$': 'records.result'}}},
                    },
                },
            },
            'default': 'default',
        },
    }
    return {'loop_definition': bp, 'implementations': impls}


class ReleaseAliasesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'data' / 'platform.sqlite3')
        self.tools = PlatformTools(self.store)

    def _install_worker(self, version='1', output_value=None, loop_id='worker'):
        doc, assets = _command_loop_doc(loop_id=loop_id, version=version, name=f'{loop_id} Loop',
                                        output_value=output_value or f'out-v{version}')
        return install(self.store, make_archive(doc, assets))['key']

    def test_alias_validation_and_prefix_collision_rules(self):
        for valid in ('stable', 'canary', 'release-1', 'v2.0_rc1', 'A' * 64):
            self.assertEqual(validate_alias(valid), valid)
        for bad in ('', 'pkg-abc', 'pkg-1234567890', '-leading', '.leading', '_leading', 'has space', 'alias:foo', 'a/b', 'A' * 65, 123):
            with self.assertRaises(Invalid, msg=f'Expected rejection for {bad!r}'):
                validate_alias(bad)

    def test_set_swap_history_rollback_delete_and_protection(self):
        v1 = self._install_worker('1')
        v2 = self._install_worker('2')
        v3 = self._install_worker('3')

        # Non-existent key rejected
        with self.assertRaises(Invalid):
            self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': 'pkg-doesnotexist'})

        # Alias-to-alias indirection rejected
        with self.assertRaises(Invalid):
            self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': 'alias:other'})

        # Archived key rejected
        self.tools.call('manage_loop', {'action': 'archive', 'key': v3, 'archived': True})
        with self.assertRaises(Conflict):
            self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': v3})

        # Initial set_alias
        a1 = self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': v1, 'note': 'initial release'})
        self.assertEqual(a1['alias'], 'stable')
        self.assertEqual(a1['key'], v1)
        self.assertEqual(a1['loop_id'], 'worker')
        self.assertEqual(a1['version'], '1')
        self.assertIsNone(a1['previous_key'])
        self.assertEqual(a1['note'], 'initial release')
        self.assertEqual(len(a1['history']), 1)

        # Atomic pointer promotion v1 -> v2 records previous_key and swap history
        a2 = self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': v2, 'note': 'promote v2'})
        self.assertEqual(a2['key'], v2)
        self.assertEqual(a2['version'], '2')
        self.assertEqual(a2['previous_key'], v1)
        self.assertEqual(len(a2['history']), 2)
        self.assertEqual(a2['history'][-1]['from_key'], v1)
        self.assertEqual(a2['history'][-1]['to_key'], v2)

        # Idempotent note update on same key preserves previous_key for rollback
        a2_note = self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': v2, 'note': 'verified v2'})
        self.assertEqual(a2_note['previous_key'], v1)
        self.assertEqual(a2_note['note'], 'verified v2')
        self.assertEqual(len(a2_note['history']), 2)

        # Instant rollback using previous_key
        rb = self.tools.call('manage_loop', {'action': 'set_alias', 'alias': 'stable', 'key': a2_note['previous_key'], 'note': 'rollback'})
        self.assertEqual(rb['key'], v1)
        self.assertEqual(rb['previous_key'], v2)
        self.assertEqual(len(rb['history']), 3)

        # History is bounded to MAX_ALIAS_HISTORY
        for i in range(MAX_ALIAS_HISTORY + 5):
            target = v2 if i % 2 == 0 else v1
            swapped = set_alias(self.store, 'stable', target, note=f'swap-{i}')
        self.assertEqual(len(swapped['history']), MAX_ALIAS_HISTORY)

        # Active alias surfaced in list_aliases, list_loops, and Store.catalog()
        set_alias(self.store, 'stable', v1, note='pinned v1')
        set_alias(self.store, 'canary', v2, note='testing v2')
        listed_aliases = self.tools.call('manage_loop', {'action': 'list_aliases', 'loop_id': 'worker'})['aliases']
        self.assertEqual([x['alias'] for x in listed_aliases], ['canary', 'stable'])
        self.assertEqual(self.tools.call('manage_loop', {'action': 'list_aliases', 'loop_id': 'other'})['aliases'], [])

        listed_loops = self.tools.call('list_loops', {})
        by_key = {item['key']: item for item in listed_loops['loops']}
        self.assertEqual(by_key[v1]['aliases'], ['stable'])
        self.assertEqual(by_key[v2]['aliases'], ['canary'])
        self.assertEqual({a['alias'] for a in listed_loops['aliases']}, {'stable', 'canary'})

        cat_by_key = {item['key']: item for item in self.store.catalog(include_archived=False)}
        self.assertEqual([a['alias'] for a in cat_by_key[v1]['aliases']], ['stable'])
        self.assertEqual([a['alias'] for a in cat_by_key[v2]['aliases']], ['canary'])

        # Deleting an installed package still referenced by an active alias fails with Conflict
        with self.assertRaisesRegex(Conflict, 'active release alias'):
            self.tools.call('manage_loop', {'action': 'delete', 'key': v1})

        # Database trigger also protects against direct SQL deletion
        with self.store.connection() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('DELETE FROM loop_definitions WHERE key=?', (v1,))

        # Once unaliased, deletion succeeds cleanly
        deleted_alias = self.tools.call('manage_loop', {'action': 'delete_alias', 'alias': 'stable'})
        self.assertTrue(deleted_alias['deleted'])
        self.assertEqual(deleted_alias['previous_key'], v1)
        self.assertTrue(self.tools.call('manage_loop', {'action': 'delete', 'key': v1})['deleted'])

        # Deleting unknown alias fails with Invalid
        with self.assertRaises(Invalid):
            delete_alias(self.store, 'stable')

    def test_resolve_key_supports_direct_prefix_and_bare_alias(self):
        v1 = self._install_worker('1')
        set_alias(self.store, 'stable', v1)

        with self.store.connection() as db:
            r_direct = resolve_key(db, v1)
            self.assertEqual(r_direct, {'key': v1, 'alias': None})

            r_prefixed = resolve_key(db, 'alias:stable')
            self.assertEqual(r_prefixed['key'], v1)
            self.assertEqual(r_prefixed['alias'], 'stable')

            r_bare = resolve_key(db, 'stable')
            self.assertEqual(r_bare['key'], v1)
            self.assertEqual(r_bare['alias'], 'stable')

            with self.assertRaises(Invalid):
                resolve_key(db, 'alias:missing')
            with self.assertRaises(Invalid):
                resolve_key(db, 'missing-alias')

        # Also works when passed Store directly
        self.assertEqual(resolve_key(self.store, 'alias:stable')['key'], v1)

        # read_loop and edit_loop(copy) accept alias keys seamlessly
        read_res = self.tools.call('read_loop', {'key': 'alias:stable'})
        self.assertEqual(read_res['loop']['key'], v1)
        copy_res = self.tools.call('edit_loop', {'action': 'copy', 'key': 'stable', 'new_version': True})
        self.assertTrue(copy_res['draft_id'].startswith('draft-'))

    def test_start_run_pins_resolved_key_and_records_alias_without_drift(self):
        v1 = self._install_worker('1')
        v2 = self._install_worker('2')
        set_alias(self.store, 'stable', v1, note='v1 active')

        # 1. Start via alias:<name>
        s1 = self.tools.call('start_run', {'request_id': 'req-alias-1', 'key': 'alias:stable', 'title': 'Run via prefixed alias'})
        self.assertEqual(s1['key'], v1)
        self.assertEqual(s1['resolved_from_alias'], 'stable')
        run1 = self.store.get(s1['run_id'])
        self.assertEqual(run1['loop_key'], v1)
        self.assertEqual(run1['resolved_from_alias'], 'stable')

        # 2. Start via bare alias in key
        s2 = self.tools.call('start_run', {'request_id': 'req-alias-2', 'key': 'stable', 'title': 'Run via bare alias'})
        self.assertEqual(s2['key'], v1)
        self.assertEqual(s2['resolved_from_alias'], 'stable')

        # 3. Start via explicit alias parameter
        s3 = self.tools.call('start_run', {'request_id': 'req-alias-3', 'alias': 'stable', 'title': 'Run via alias param'})
        self.assertEqual(s3['key'], v1)
        self.assertEqual(s3['resolved_from_alias'], 'stable')

        # Supplying both key and alias, or neither, is rejected
        with self.assertRaises(Invalid):
            self.tools.call('start_run', {'request_id': 'req-both', 'key': v1, 'alias': 'stable', 'title': 'Conflict'})
        with self.assertRaises(Invalid):
            self.tools.call('start_run', {'request_id': 'req-none', 'title': 'Missing key and alias'})

        # Promote alias to v2: in-flight runs stay pinned to v1, new runs pin v2
        set_alias(self.store, 'stable', v2, note='promote v2')
        reloaded1 = self.store.get(s1['run_id'])
        self.assertEqual(reloaded1['loop_key'], v1)
        self.assertEqual(reloaded1['loop_definition']['version'], '1')
        self.assertEqual(reloaded1['resolved_from_alias'], 'stable')

        s4 = self.tools.call('start_run', {'request_id': 'req-alias-4', 'key': 'alias:stable', 'title': 'Run after promote'})
        self.assertEqual(s4['key'], v2)
        self.assertEqual(s4['resolved_from_alias'], 'stable')
        run4 = self.store.get(s4['run_id'])
        self.assertEqual(run4['loop_key'], v2)
        self.assertEqual(run4['loop_definition']['version'], '2')

        # Direct pkg key records no resolved_from_alias
        s_direct = self.tools.call('start_run', {'request_id': 'req-direct', 'key': v1, 'title': 'Direct key run'})
        self.assertEqual(s_direct['key'], v1)
        self.assertNotIn('resolved_from_alias', s_direct)
        self.assertNotIn('resolved_from_alias', self.store.get(s_direct['run_id']))

    def test_child_loop_calls_and_smoke_resolve_aliases_and_pin_child_key(self):
        v1 = self._install_worker('1', output_value='child-v1')
        v2 = self._install_worker('2', output_value='child-v2')
        set_alias(self.store, 'worker-stable', v1)

        parent_doc = _parent_calling_child_doc('alias:worker-stable')
        parent_key = install(self.store, make_archive(parent_doc))['key']

        # _child_loop_installed and smoke resolve alias:worker-stable and bare worker-stable
        self.assertTrue(_child_loop_installed(self.store.filename, 'alias:worker-stable'))
        self.assertTrue(_child_loop_installed(self.store.filename, 'worker-stable'))
        self.assertFalse(_child_loop_installed(self.store.filename, 'alias:missing-worker'))

        loaded_parent, parent_root = load_installed(self.store.filename, parent_key)
        smoke_ok = smoke(loaded_parent, parent_root, database=self.store.filename)
        child_checks = [c for c in smoke_ok['checks'] if c['kind'] == 'child_loop']
        self.assertEqual(len(child_checks), 1)
        self.assertEqual(child_checks[0]['status'], 'pass')

        # Launch parent Run 1 while worker-stable -> v1
        engine = Engine(self.store)
        self.addCleanup(engine.close)
        p1 = self.tools.call('start_run', {'request_id': 'parent-1', 'key': parent_key, 'title': 'Parent 1'})
        engine.tick(p1['run_id'])  # moves invoke to waiting
        engine.tick(p1['run_id'])  # loop_calls.advance creates child Run pinned to v1
        parent_run1 = self.store.get(p1['run_id'])
        child_call = parent_run1['tasks']['call-1']['child_call']
        self.assertEqual(child_call['key'], v1)
        self.assertEqual(child_call['configured_key'], 'alias:worker-stable')
        self.assertEqual(child_call['resolved_from_alias'], 'worker-stable')
        child_id_1 = child_call['run_id']
        child_run1 = self.store.get(child_id_1)
        self.assertEqual(child_run1['loop_key'], v1)
        self.assertEqual(child_run1['resolved_from_alias'], 'worker-stable')

        # Promote alias to v2 BEFORE child_run1 finishes -> child_run1 stays pinned to v1!
        set_alias(self.store, 'worker-stable', v2)
        engine.tick(child_id_1)
        for fut in list(engine.futures):
            fut.result(timeout=15)
        engine.tick(child_id_1)
        engine.tick(p1['run_id'])
        parent_run1_done = self.store.get(p1['run_id'])
        self.assertEqual(parent_run1_done['tasks']['call-1']['status'], 'completed')
        self.assertEqual(parent_run1_done['records']['out'][-1]['value'], 'child-v1')
        self.assertEqual(self.store.get(child_id_1)['loop_key'], v1)

        # Launch parent Run 2 after promotion -> child Run pins v2!
        p2 = self.tools.call('start_run', {'request_id': 'parent-2', 'key': parent_key, 'title': 'Parent 2'})
        engine.tick(p2['run_id'])
        engine.tick(p2['run_id'])
        child_call_2 = self.store.get(p2['run_id'])['tasks']['call-1']['child_call']
        self.assertEqual(child_call_2['key'], v2)
        self.assertEqual(child_call_2['resolved_from_alias'], 'worker-stable')
        child_id_2 = child_call_2['run_id']
        engine.tick(child_id_2)
        for fut in list(engine.futures):
            fut.result(timeout=15)
        engine.tick(child_id_2)
        engine.tick(p2['run_id'])
        self.assertEqual(self.store.get(p2['run_id'])['records']['out'][-1]['value'], 'child-v2')

        # Deleting alias causes smoke child_loop check to fail
        delete_alias(self.store, 'worker-stable')
        smoke_missing = smoke(loaded_parent, parent_root, database=self.store.filename)
        child_checks_missing = [c for c in smoke_missing['checks'] if c['kind'] == 'child_loop']
        self.assertEqual(child_checks_missing[0]['status'], 'fail')

    def test_recursive_loop_call_via_alias_is_rejected(self):
        # Create a Loop that calls alias:self-loop, then point self-loop to itself
        self_doc = _parent_calling_child_doc('alias:self-loop', loop_id='self-caller', version='1')
        self_key = install(self.store, make_archive(self_doc))['key']
        set_alias(self.store, 'self-loop', self_key)

        engine = Engine(self.store)
        self.addCleanup(engine.close)
        started = self.tools.call('start_run', {'request_id': 'self-rec', 'key': self_key, 'title': 'Self recursion'})
        engine.tick(started['run_id'])
        engine.tick(started['run_id'])
        run = self.store.get(started['run_id'])
        self.assertEqual(run['tasks']['call-1']['status'], 'fault')
        self.assertIn('Recursive Loop calls', json.dumps(run['executions']))

    def test_web_library_card_renders_escaped_alias_badges(self):
        if shutil.which('node') is None:
            self.skipTest('node not available')
        script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(REPO_ROOT / 'loop_anything/web/library.js'))}, 'utf8');
const ctx = {{
  esc: v => String(v ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c])),
  pretty: v => JSON.stringify(v, null, 2),
  document: {{ addEventListener() {{}} }},
  safely: fn => fn(),
  navigateTo: () => {{}},
}};
vm.runInNewContext(src, ctx);
const html = ctx.libraryCard({{
  key: 'pkg-abc',
  loop_definition: {{ id: 'demo', name: 'Demo Loop', version: '2', nodes: {{ a: {{}} }} }},
  implementations: {{ a: {{ options: {{ d: {{ kind: 'command' }} }}, default: 'd' }} }},
  aliases: [
    {{ alias: 'stable', previous_key: 'pkg-old', note: '<b>ready</b>' }},
    {{ alias: 'canary', previous_key: null, note: '' }},
  ],
}}, null);
console.log(html);
"""
        proc = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True)
        out = proc.stdout
        self.assertIn('@stable', out)
        self.assertIn('@canary', out)
        self.assertIn('data-loop-aliases="pkg-abc"', out)
        self.assertIn('&lt;b&gt;ready&lt;/b&gt;', out)
        self.assertNotIn('<b>ready</b>', out)


if __name__ == '__main__':
    unittest.main()
