"""Focused tests for single-source workspace_id identity with zero identity.sqlite3 pollution."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import external_reports, timeline_transfer
from loop_anything.runtime.agent_prompt import author_context, task_context
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.store import Store
from loop_anything.runtime.tool_client import module
from loop_anything.runtime.tool_mailbox import ToolMailbox
from tests.runtime_fixture import seeded_draft


class WorkspaceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_workspace_id_stored_cleanly_in_db_without_identity_sqlite_pollution(self):
        fake_data_dir = self.root / 'app-support'
        db_path = self.root / 'platform.sqlite3'
        with patch('loop_anything.paths.data_directory', return_value=fake_data_dir):
            store = Store(db_path)
            engine = Engine(store)
            self.addCleanup(engine.close)

        wid = store.workspace_id()
        self.assertRegex(wid, r'^workspace-[0-9a-f]{32}$')
        self.assertEqual(engine.workspace_id, wid)
        self.assertFalse(hasattr(engine, 'identity'))
        self.assertFalse((fake_data_dir / 'identity.sqlite3').exists())
        self.assertFalse(fake_data_dir.exists())

        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT document FROM work_objects WHERE kind='platform_meta' AND id='workspace_identity'"
            ).fetchone()
        doc = json.loads(row[0])
        self.assertEqual(doc, {'id': 'workspace_identity', 'workspace_id': wid})
        for legacy in ('instance_id', 'machine_id', 'machine_name'):
            self.assertNotIn(legacy, doc)

        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module('loop_anything.runtime.machine_identity')

    def test_concurrent_workspace_id_creation_db_move_and_existing_legacy_row_preserved(self):
        db_path = self.root / 'concurrent.sqlite3'
        base = Store(db_path)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DELETE FROM work_objects WHERE kind='platform_meta' AND id='workspace_identity'")
            conn.commit()
        stores = [Store.__new__(Store) for _ in range(4)]
        for st in stores:
            st.filename = base.filename
        with ThreadPoolExecutor(max_workers=4) as pool:
            wids = list(pool.map(lambda st: st.workspace_id(), stores))
        self.assertTrue(all(w == wids[0] for w in wids))
        self.assertRegex(wids[0], r'^workspace-[0-9a-f]{32}$')

        moved = self.root / 'moved.sqlite3'
        db_path.rename(moved)
        self.assertEqual(Store(moved).workspace_id(), wids[0])

        # Existing DB rows written by older versions with extra fields still read workspace_id naturally
        legacy_db = self.root / 'legacy.sqlite3'
        Store(legacy_db)
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.execute(
                "UPDATE work_objects SET document=? WHERE kind='platform_meta' AND id='workspace_identity'",
                (json.dumps({
                    'id': 'workspace_identity',
                    'workspace_id': 'workspace-11112222333344445555666677778888',
                    'instance_id': 'workspace-11112222333344445555666677778888',
                    'machine_id': 'machine-old',
                    'machine_name': 'old-host',
                }),),
            )
            conn.commit()
        self.assertEqual(Store(legacy_db).workspace_id(), 'workspace-11112222333344445555666677778888')

    def test_contexts_mailbox_lock_external_reports_transfer_and_routing(self):
        store = Store(self.root / 'team.sqlite3', journal_mode='DELETE')
        engine = Engine(store)
        self.addCleanup(engine.close)
        wid = engine.workspace_id

        # author_context and task_context carry top-level workspace_id with no self/legacy fields
        a_ctx = author_context(store, None, {})
        self.assertEqual(a_ctx['workspace_id'], wid)
        self.assertNotIn('self', a_ctx)
        self.assertNotIn('instance_id', a_ctx)
        self.assertNotIn('machine_id', a_ctx)

        tools = PlatformTools(store)
        draft = seeded_draft(tools, {'name': 'Identity Check'})
        draft = tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'], 'handbook': 'Check.'})
        key = tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': draft['revision']})['key']
        created = store.create(key, 'Check run')
        engine.tick(created['id'])
        run = store.get(created['id'])
        execution = run['executions'][0]
        t_ctx = task_context(store, run, execution, 'http://127.0.0.1:8767', None)
        self.assertEqual(t_ctx['workspace_id'], wid)
        self.assertNotIn('self', t_ctx)

        # ToolMailbox locks team.json to workspace_id
        box = ToolMailbox(store, self.root / 'nas-team', engine)
        manifest = json.loads((box.root / 'team.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['workspace_id'], wid)
        self.assertNotIn('instance_id', manifest)

        other_store = Store(self.root / 'other.sqlite3')
        other_engine = Engine(other_store)
        self.addCleanup(other_engine.close)
        with self.assertRaisesRegex(Invalid, 'another workspace'):
            ToolMailbox(other_store, box.root, other_engine)

        # timeline_transfer.export_timeline includes workspace_id (even in DELETE journal mode)
        exported = timeline_transfer.export_timeline(store, run['timeline_id'])
        self.assertEqual(exported['document']['source']['workspace_id'], wid)

        # external_reports.report checks expected_workspace & build_migration_handoff emits workspace_id
        with self.assertRaises(Conflict):
            external_reports.report(store, {'external_key': 'ext-1', 'expected_workspace': 'workspace-wrong'})
        pushed = external_reports.report(store, {'external_key': 'ext-1', 'expected_workspace': wid, 'summary': 'ok'})
        self.assertTrue(pushed['ok'])
        handoff = external_reports.build_migration_handoff(store, pushed['timeline_id'])
        self.assertEqual(handoff['context']['workspace_id'], wid)

        # routing.bind_context binds using top-level workspace_id
        with patch.dict(os.environ, {'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json')}):
            routing = module('routing')
            work_id = routing.bind_context({'platform_url': 'http://127.0.0.1:8767', 'workspace_id': wid, 'run_id': run['id']})
            ledger = routing.Ledger()
            try:
                row = ledger.get(work_id)
                self.assertEqual(row['workspace'], wid)
                ledger.verify(work_id, wid, url='nas://' + str(box.root))
                self.assertEqual(ledger.get(work_id)['url'], 'nas://' + str(box.root))
                with self.assertRaises(ValueError):
                    ledger.verify(work_id, other_engine.workspace_id)
            finally:
                ledger.close()


if __name__ == '__main__':
    unittest.main()
