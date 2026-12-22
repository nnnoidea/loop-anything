"""Portable Loop packaging, validation, smoke checking, and archive integrity tests."""
import base64
import copy
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import (
    FORMAT, collect_assets, install, installed_assets, json_bytes,
    load_installed, make_archive, read_archive, resolve_skill, smoke,
)
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.lifecycle import template
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.run_library import manage_loop
from loop_anything.runtime.store import Store
from loop_anything.runtime.timeline_model import validate_v2


HANDLER = b"""import json,sys
request=json.load(sys.stdin)
if sys.argv[1]=='initialize':
    print(json.dumps({'event':'completed','envelope':{'settings':{'objective':'Portable loop','completion_rule':{'op': 'and', 'args': [{'op': 'ge', 'args': [{'path': ['completed', 'finish']}, 1]}, {'op': 'eq', 'args': [{'path': 'active_tasks'}, 0]}]}},'outputs':{'result':'portable'},'tasks':[{'id':'last','node':'finish','inputs':{'value':{'record':'result'}},'outputs':{'done':{'id':'done'}}}]}}))
else:
    print(json.dumps({'event':'completed','envelope':{'outputs':{'done':request['inputs']['value']=='portable'}}}))
"""


def document():
    bp = {
        'schema_version': 2, 'id': 'portable', 'version': '1', 'name': 'Portable loop', 'entry': 'initialize',
        'handbook': {'instructions': 'Initialize intent, write result, finish after result.'},
        'records': {'text': {'type': 'string'}, 'flag': {'type': 'boolean'}},
        'nodes': {
            'initialize': {'instructions': 'Initialize', 'plan_nodes': ['finish'],
                           'inputs': {}, 'outputs': {'result': {'record_type': 'text'}}},
            'finish': {'instructions': 'Finish',
                       'inputs': {'value': {'type': 'string'}}, 'outputs': {'done': {'record_type': 'flag'}}},
        },
        'seed': {'id': 'first', 'node': 'initialize', 'inputs': {}, 'outputs': {'result': {'id': 'result'}}},
        'plans': {},
    }
    return {
        'loop_definition': bp,
        'implementations': {
            n: {'options': {'default': {'kind': 'command', 'command': ['python3', 'scripts/handler.py', n]}}, 'default': 'default'}
            for n in bp['nodes']
        },
    }


def assets():
    return {'scripts/handler.py': (HANDLER, False)}


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'target machine' / 'runs.sqlite3')

    def test_package_variants_idempotent_install_reexport_and_requires_preservation(self):
        keys = []
        for count in (0, 1, 2):
            doc = document()
            doc['implementations'] = dict(list(doc['implementations'].items())[:count])
            before = copy.deepcopy(doc)
            data = make_archive(doc, assets() if count else {})
            unpacked, _, key, _ = read_archive(data)
            self.assertEqual(FORMAT, unpacked['format'])
            self.assertEqual(doc['implementations'], unpacked['implementations'])
            result = install(self.store, data)
            self.assertEqual(result, install(self.store, data))  # idempotent install
            self.assertEqual(2 - count, len(result['unbound_nodes']))
            self.assertFalse(result['started'])
            self.assertEqual(before, doc)
            loaded, root = load_installed(self.store.filename, key)
            if count == 2:
                self.assertEqual(data, make_archive(loaded, installed_assets(loaded, root)))
            self.assertEqual(count == 2, smoke(loaded, root)['ready'])
            self.assertTrue(smoke(loaded, root)['startable'])
            self.assertEqual('running', self.store.create(key, 'Optional implementations')['status'])
            keys.append(key)
        self.assertEqual(3, len(set(keys)))
        self.assertEqual(3, len(self.store.catalog()))

        # Explicit package `requires` survive install -> edit_loop(copy) -> export, while unknown capabilities fail read_archive
        tools = PlatformTools(self.store)
        pkg_with_req = document()
        pkg_with_req['requires'] = ['notifications']
        req_key = install(self.store, make_archive(pkg_with_req, assets()))['key']
        copied = tools.call('edit_loop', {'action': 'copy', 'key': req_key, 'new_version': True})
        loop_doc = tools.call('read_loop', {'draft_id': copied['draft_id']})['loop']
        restored = {k: loop_doc[k] for k in ('loop_definition', 'implementations')}
        manifest = read_archive(make_archive(restored))[0]
        self.assertIn('notifications', manifest['requires'])

        manifest['requires'] = list(manifest.get('requires', [])) + ['future-capability']
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('loop.json', json.dumps(manifest))
        with self.assertRaisesRegex(Invalid, 'future-capability'):
            read_archive(buf.getvalue())

    def test_manifest_identity_delete_cleanup_and_draft_asset_roundtrip(self):
        data = make_archive(document(), assets())
        manifest, _, key, _ = read_archive(data)
        compact = json_bytes(manifest)
        old_zip = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as current, zipfile.ZipFile(old_zip, 'w') as old:
            formatted = current.read('loop.json')
            self.assertIn(b'\n  "loop_definition": {\n', formatted)
            for name in current.namelist():
                old.writestr(name, compact if name == 'loop.json' else current.read(name))
        installed = install(self.store, old_zip.getvalue())
        self.assertEqual(installed['key'], key)
        root = Path(installed['root'])
        path = root / 'loop.json'
        self.assertEqual(path.read_bytes(), formatted)

        path.write_bytes(compact)
        self.assertTrue(smoke(manifest, root)['startable'])
        self.assertEqual(install(self.store, data)['key'], key)
        self.assertFalse(manage_loop(self.store, key=key, delete=True)['package_files_retained'])
        self.assertFalse(root.exists())

        selected = [{'path': 'scripts/handler.py', 'base64': base64.b64encode(HANDLER).decode(), 'executable': False}]
        saved_draft = self.store.save_draft(document()['loop_definition'], {}, assets=selected, checks={'env': ['TOKEN_NAME']})
        restored = self.store.drafts()[0]
        self.assertEqual(selected, restored['assets'])
        self.assertEqual(saved_draft['checks'], restored['checks'])
        self.assertEqual({}, restored['implementations'])

    def test_implementation_and_pack_validation_guardrails(self):
        doc = document()
        self.assertTrue(validate_v2(doc['loop_definition'], {})['valid'])
        for implementation in (None, {'options': []}, {'kind': 'command', 'command': 'wrong'}):
            self.assertFalse(validate_v2(doc['loop_definition'], {'finish': implementation})['valid'])
        no_impl = copy.deepcopy(doc)
        no_impl.pop('implementations')
        self.assertEqual({}, read_archive(make_archive(no_impl))[0]['implementations'])

        # Repack must not silently drop declared assets
        manifest = read_archive(make_archive(document(), assets()))[0]
        with self.assertRaises(Invalid):
            make_archive(manifest)

        # Non-finite timeout, private notify routes, and invalid $notifications implementations rejected at pack
        nan_timeout = document()
        nan_timeout['implementations']['initialize']['options']['default']['timeout'] = float('nan')
        with self.assertRaises(Invalid):
            make_archive(nan_timeout, assets())

        personal = document()
        matrix = template('agent')
        matrix['transitions'][1]['notify'] = [{'message': 'done', 'route': 'my-private-chat'}]
        personal['implementations']['initialize']['options']['default']['lifecycle'] = matrix
        with self.assertRaises(Invalid):
            make_archive(personal, assets())
        matrix['transitions'][1]['notify'][0]['route'] = 'default'
        self.assertTrue(make_archive(personal, assets()))

        for bad_notif in (None, {'command': ['bad\x00command']}, {'kind': 'command', 'command': ['sender', 'private-recipient']}):
            bad = document()
            bad['implementations']['$notifications'] = {'options': {'default': bad_notif}, 'default': 'default'}
            with self.assertRaises(Invalid):
                make_archive(bad, assets())

    def test_complete_package_runs_in_new_directory_without_source_project(self):
        source = self.root / 'author project'
        (source / 'scripts').mkdir(parents=True)
        script = source / 'scripts/handler.py'
        script.write_bytes(HANDLER)
        data = make_archive(document(), collect_assets(source, ['scripts']))
        script.unlink()
        installed = install(self.store, data)
        run_id = self.store.create(installed['key'], 'Transferred')['id']
        runtime = Engine(self.store)
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                runtime.tick(run_id)
                run = self.store.get(run_id)
                if any(e['status'] == 'fault' for e in run['executions']):
                    self.fail(str(run['executions']))
                if run['status'] == 'completed':
                    break
                time.sleep(0.01)
            self.assertEqual('completed', run['status'])
            self.assertTrue(run['records']['done'][-1]['value'])
            self.assertEqual(2, len(run['executions']))
            self.assertEqual(['python3', 'scripts/handler.py', 'initialize'], run['implementations']['initialize']['options']['default']['command'])
        finally:
            runtime.close()

    def test_archive_path_collisions_symlinks_and_zip_tampering_rejected(self):
        for name in ('../escape', '/absolute', 'a/../b', 'C:/bad', 'a\\b', '.env', '.codex/auth.json', 'loop.json'):
            with self.subTest(name=name), self.assertRaises(Invalid):
                make_archive(document(), {name: (b'x', False)})
        for contents in ({'a': (b'x', False), 'a/b': (b'y', False)}, {'A': (b'x', False), 'a': (b'y', False)}):
            with self.assertRaises(Invalid):
                make_archive(document(), contents)

        source = self.root / 'source'
        source.mkdir()
        (source / 'target').write_text('fixture')
        (source / 'alias').symlink_to(source / 'target')
        with self.assertRaises(Invalid):
            collect_assets(source, ['alias'])

        data = make_archive(document(), assets())
        manifest, _, _, fingerprint = read_archive(data)
        for kind in ('traversal', 'symlink', 'undeclared', 'checksum'):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as archive:
                archive.writestr('loop.json', json_bytes(manifest))
                archive.writestr('scripts/handler.py', b'tampered' if kind == 'checksum' else HANDLER)
                if kind == 'traversal':
                    archive.writestr('../outside', b'bad')
                elif kind == 'undeclared':
                    archive.writestr('extra', b'bad')
                elif kind == 'symlink':
                    info = zipfile.ZipInfo('link')
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    archive.writestr(info, '../outside')
            with self.subTest(kind=kind), self.assertRaises(Invalid):
                install(self.store, stream.getvalue())
        self.assertEqual([], self.store.catalog())
        self.assertFalse((self.root / 'target machine/packages').exists())

        # Dangling install symlink target is never overwritten
        parent = Path(self.store.filename).parent / 'packages'
        parent.mkdir(parents=True)
        dangling = parent / fingerprint
        dangling.symlink_to(self.root / 'absent-target', target_is_directory=True)
        with self.assertRaises(Conflict):
            install(self.store, data)
        self.assertTrue(dangling.is_symlink())
        self.assertFalse((self.root / 'absent-target').exists())

    def test_tampered_installed_files_or_manifest_block_run_while_missing_handbook_keeps_snapshot_readable(self):
        # Missing handbook after run creation leaves read_run(snapshot) readable with handbook error
        hb_doc = document()
        handbook = {'path': 'skills/guide.md'}
        hb_doc['loop_definition']['handbook'] = handbook
        hb_key = install(self.store, make_archive(hb_doc, dict(assets(), **{'skills/guide.md': (b'guide', False)})))['key']
        existing_run = self.store.create(hb_key, 'read progress')
        Path(resolve_skill(self.store.filename, hb_key, handbook)['resolved_path']).unlink()
        snap = PlatformTools(self.store).call('read_run', {'run_id': existing_run['id'], 'view': 'snapshot'})
        self.assertEqual({task['task_id'] for task in snap['tasks']}, set(existing_run['tasks']))
        self.assertEqual(snap['handbook']['path'], handbook['path'])
        self.assertTrue(snap['handbook']['error'])

        # Tampered installed script blocks new Run and refuses reinstall overwrite
        data = make_archive(document(), assets())
        info = install(self.store, data)
        script = Path(info['root']) / 'scripts/handler.py'
        script.write_text('changed by fixture')
        with self.assertRaises(Invalid):
            self.store.create(info['key'], 'Must refuse')
        with self.assertRaises(Conflict):
            install(self.store, data)
        self.assertEqual('changed by fixture', script.read_text())

        # Tampered manifest also blocks new Run without auto-repair
        second_store = Store(self.root / 'second' / 'runs.sqlite3')
        res2 = install(second_store, data)
        manifest_file = Path(res2['root']) / 'loop.json'
        manifest_file.write_text('{"changed":true}')
        loaded2, root2 = load_installed(second_store.filename, res2['key'])
        self.assertFalse(smoke(loaded2, root2)['ready'])
        with self.assertRaises(Invalid):
            second_store.create(res2['key'], 'Blocked')
        self.assertEqual('{"changed":true}', manifest_file.read_text())

    def test_smoke_read_only_path_lookup_and_child_loop_checks(self):
        doc = document()
        doc['implementations']['initialize']['options']['default']['command'] = ['/missing/original/python', '/missing/original/handler.py']
        doc['implementations']['finish']['options']['default']['cwd'] = '/missing/original/workdir'
        doc['checks'] = {'paths': ['/missing/original/data'], 'env': ['STATELOOP_TEST_REQUIRED'], 'programs': ['missing-loop-program']}
        result = install(self.store, make_archive(doc, assets()))
        loaded, root = load_installed(self.store.filename, result['key'])
        before = snapshot(root)
        original = copy.deepcopy(loaded)
        with patch('subprocess.run', side_effect=AssertionError('smoke must never execute')), \
             patch.dict(os.environ, {'STATELOOP_TEST_REQUIRED': 'private-test-value'}):
            report = smoke(loaded, root)
        self.assertFalse(report['ready'])
        self.assertNotIn('private-test-value', json.dumps(report))
        self.assertEqual(before, snapshot(root))
        self.assertEqual(original, loaded)
        self.assertEqual([], self.store.list())

        # Relative PATH lookup inside declared cwd
        rel_doc = document()
        rel_doc['implementations']['initialize'] = {'options': {'default': {'kind': 'command', 'command': ['local-handler']}}, 'default': 'default'}
        rel_assets = dict(assets(), **{'bin/local-handler': (b'#!/bin/sh\nexit 0\n', True)})
        rel_res = install(self.store, make_archive(rel_doc, rel_assets))
        rel_loaded, rel_root = load_installed(self.store.filename, rel_res['key'])
        with patch.dict(os.environ, {'PATH': 'bin'}):
            rel_report = smoke(rel_loaded, rel_root)
        self.assertEqual('pass', next(c for c in rel_report['checks'] if c['kind'] == 'executable' and c['node'] == 'initialize')['status'])

        # Child loop presence & absent DB non-creation
        parent_missing = document()
        parent_missing['implementations']['finish'] = {
            'options': {'default': {'kind': 'loop', 'loop': {'key': 'pkg-not-installed', 'result': {'outputs': {'done': True}}}}},
            'default': 'default',
        }
        installed_missing = install(self.store, make_archive(parent_missing, assets()))
        loaded_missing, root_missing = load_installed(self.store.filename, installed_missing['key'])
        without_db = smoke(loaded_missing, root_missing)
        self.assertEqual(next(c for c in without_db['checks'] if c['kind'] == 'child_loop')['status'], 'unknown')
        self.assertEqual(next(c for c in without_db['checks'] if c['kind'] == 'execution_host' and c['node'] == 'initialize')['status'], 'unknown')

        absent_db = self.root / 'uncreated-dir' / 'absent.sqlite3'
        self.assertFalse(smoke(loaded_missing, root_missing, database=absent_db)['ready'])
        self.assertFalse(absent_db.parent.exists())

        with_db_missing = smoke(loaded_missing, root_missing, database=self.store.filename)
        self.assertEqual(next(c for c in with_db_missing['checks'] if c['kind'] == 'child_loop')['status'], 'fail')
        self.assertFalse(with_db_missing['ready'])
        self.assertTrue(with_db_missing['startable'])
        self.assertEqual(self.store.create(installed_missing['key'], 'Startable despite missing child')['status'], 'running')

        child_info = install(self.store, make_archive(document(), assets()))
        parent_ok = document()
        parent_ok['implementations']['finish'] = {
            'options': {'default': {'kind': 'loop', 'loop': {'key': child_info['key'], 'result': {'outputs': {'done': True}}}}},
            'default': 'default',
        }
        installed_ok = install(self.store, make_archive(parent_ok, assets()))
        loaded_ok, root_ok = load_installed(self.store.filename, installed_ok['key'])
        with_db_ok = smoke(loaded_ok, root_ok, database=self.store.filename)
        self.assertEqual(next(c for c in with_db_ok['checks'] if c['kind'] == 'child_loop')['status'], 'pass')
        self.assertTrue(with_db_ok['ready'])

    def test_cli_pack_install_and_smoke_without_unwanted_db_creation(self):
        source = self.root / 'definition.json'
        source.write_text(json.dumps({'loop_definition': document()['loop_definition']}))
        package = self.root / 'pure.loop.zip'
        absent_db = self.root / 'must-not-exist' / 'state.sqlite3'
        cmd_absent = [sys.executable, '-m', 'loop_anything', '--db', str(absent_db)]
        packed = subprocess.run(cmd_absent + ['pack', str(source), '--output', str(package)], capture_output=True, text=True)
        self.assertEqual(0, packed.returncode, packed.stderr)
        self.assertFalse(absent_db.parent.exists())
        unknown_smoke = subprocess.run(cmd_absent + ['smoke', 'unknown'], capture_output=True, text=True)
        self.assertNotEqual(0, unknown_smoke.returncode)
        self.assertFalse(absent_db.parent.exists())

        partial_doc = document()
        partial_doc['implementations'].pop('finish')
        partial_zip = self.root / 'partial.loop.zip'
        partial_zip.write_bytes(make_archive(partial_doc, assets()))
        cmd_store = [sys.executable, '-m', 'loop_anything', '--db', self.store.filename]
        installed = subprocess.run(cmd_store + ['install', str(partial_zip)], capture_output=True, text=True)
        self.assertEqual(0, installed.returncode, installed.stderr)
        res = json.loads(installed.stdout)
        self.assertFalse(res['started'])
        checked = subprocess.run(cmd_store + ['smoke', res['key']], capture_output=True, text=True)
        self.assertEqual(2, checked.returncode, checked.stderr)
        self.assertEqual(['finish'], json.loads(checked.stdout)['unbound_nodes'])


if __name__ == '__main__':
    unittest.main()
