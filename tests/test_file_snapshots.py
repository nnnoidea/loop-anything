import os
from pathlib import Path
import tempfile
import unittest

from loop_anything.packaging import file_snapshots
from loop_anything.runtime.store import Store


class FileSnapshotsUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / 'data' / 'platform.sqlite3'
        self.store = Store(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_capture_deduplicates_blobs_enforces_guardrails_and_collapses_nested_roots(self):
        ws = self.root / 'project'
        kb = ws / 'kb'
        kb.mkdir(parents=True)
        (ws / 'config.yaml').write_text('lr: 0.01\n', encoding='utf-8')
        (kb / 'notes.md').write_text('lr: 0.01\n', encoding='utf-8')  # identical bytes -> deduplicated blob
        (ws / '.env').write_text('SECRET=topsecret\n', encoding='utf-8')
        (ws / '.git').mkdir()
        (ws / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        big = ws / 'big_weights.bin'
        big.write_bytes(b'x' * (file_snapshots.MAX_FILE_BYTES + 16))
        link = ws / 'link.txt'
        os.symlink(ws / 'config.yaml', link)

        ext_dir = self.root / 'external'
        ext_dir.mkdir()
        ext_small = ext_dir / 'metrics.json'
        ext_small.write_text('{"f1": 0.88}\n', encoding='utf-8')
        ext_big = ext_dir / 'checkpoint.pt'
        ext_big.write_bytes(b'y' * (file_snapshots.MAX_FILE_BYTES + 64))

        snap = file_snapshots._capture_targets(
            self.store.filename,
            [
                {'path': str(ws), 'role': 'cwd'},
                {'path': str(kb), 'role': 'shared_resource', 'resource_id': 'exp-kb'},
                {'path': str(Path.home()), 'role': 'cwd'},
                {'path': str(self.db_path.parent), 'role': 'cwd'},
            ],
            [
                {'path': str(ext_small), 'role': 'referenced_file'},
                {'path': str(ext_big), 'role': 'referenced_file'},
            ],
            source='execution_before',
        )

        # Nested kb collapsed under ws; unsafe home and platform data dir rejected
        self.assertEqual(len(snap['roots']), 1)
        root_entry = snap['roots'][0]
        self.assertEqual(set(root_entry['files'].keys()), {'config.yaml', 'kb/notes.md'})
        self.assertEqual(root_entry['files']['config.yaml']['sha256'], root_entry['files']['kb/notes.md']['sha256'])
        self.assertEqual(set(root_entry['roles']), {'cwd', 'shared_resource'})
        skipped_reasons = {s['path']: s['reason'] for s in root_entry['skipped']}
        self.assertEqual(skipped_reasons.get('.env'), 'excluded')
        self.assertEqual(skipped_reasons.get('big_weights.bin'), 'too_large')
        self.assertEqual(skipped_reasons.get('link.txt'), 'symlink')
        self.assertTrue(any(r['reason'] == 'unsafe_root' for r in snap['skipped_roots']))
        self.assertTrue(any(r['reason'] == 'platform_data_dir' for r in snap['skipped_roots']))

        # External small file captured standalone; external large binary skipped
        self.assertEqual(len(snap['files']), 1)
        self.assertEqual(snap['files'][0]['path'], str(ext_small))

        # Blob pool stores only 2 unique blobs (identical ws/config.yaml + kb/notes.md share 1 blob)
        blobs = [p for p in (self.db_path.parent / 'file_blobs').rglob('*') if p.is_file()]
        self.assertEqual(len(blobs), 2)

    def test_materialize_boundary_safe_remap_unmap_and_sandbox_diff(self):
        ws = self.root / 'proj'
        ws.mkdir()
        (ws / 'cfg.yaml').write_text('mode: old\n', encoding='utf-8')
        ext = self.root / 'ext'
        ext.mkdir()
        ext_file = ext / 'metrics.json'
        ext_file.write_text('{"score": 0.5}\n', encoding='utf-8')

        snap = file_snapshots.capture_live_snapshot(
            self.store.filename,
            cwd=str(ws),
            context_values={'report': f'Read {ext_file} and {ws}/cfg.yaml; ignore {ws}2/other.yaml'},
            source='execution_before',
        )
        sb_dir = self.root / 'sandbox'
        sb = file_snapshots.materialize_sandbox(self.store.filename, snap, sb_dir)
        self.assertTrue(sb['active'])

        payload = {
            'cwd': str(ws),
            'cfg': f'{ws}/cfg.yaml',
            'sibling_dir': f'{ws}2/cfg.yaml',
            'ext_small': str(ext_file),
            'ext_sibling': f'{ext}/checkpoint.pt',
            'prose': f'file://{ws}/cfg.yaml --metrics={ext_file} other={ws}2/x',
        }
        remapped = file_snapshots.remap_value(payload, sb['forward'])
        sb_root = sb['root_mounts'][0]['sandbox_path']
        sb_ext = sb['file_mounts'][0]['sandbox_path']
        self.assertEqual(remapped['cwd'], sb_root)
        self.assertEqual(remapped['cfg'], f'{sb_root}/cfg.yaml')
        self.assertEqual(remapped['sibling_dir'], f'{ws}2/cfg.yaml')
        self.assertEqual(remapped['ext_small'], sb_ext)
        self.assertEqual(remapped['ext_sibling'], f'{ext}/checkpoint.pt')
        self.assertIn(f'file://{sb_root}/cfg.yaml', remapped['prose'])
        self.assertIn(f'--metrics={sb_ext}', remapped['prose'])
        self.assertIn(f'other={ws}2/x', remapped['prose'])

        restored = file_snapshots.remap_value(remapped, sb['reverse'])
        ws_res = str(ws.resolve())
        self.assertEqual(restored['cwd'], ws_res)
        self.assertEqual(restored['cfg'], f'{ws_res}/cfg.yaml')
        self.assertEqual(restored['sibling_dir'], f'{ws}2/cfg.yaml')
        self.assertEqual(restored['ext_small'], str(ext_file))
        self.assertEqual(restored['ext_sibling'], f'{ext}/checkpoint.pt')

        # Mutate files inside sandbox; host files remain untouched and diff reports logical paths
        (Path(sb_root) / 'cfg.yaml').write_text(f'mode: new\nref: {sb_root}/note.md\n', encoding='utf-8')
        (Path(sb_root) / 'note.md').write_text('added note\n', encoding='utf-8')
        Path(sb_ext).write_text('{"score": 0.9}\n', encoding='utf-8')
        self.assertEqual((ws / 'cfg.yaml').read_text(encoding='utf-8'), 'mode: old\n')
        self.assertEqual(ext_file.read_text(encoding='utf-8'), '{"score": 0.5}\n')

        changes = file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb)
        by_path = {c['path']: c for c in changes}
        self.assertEqual(set(by_path.keys()), {f'{ws}/cfg.yaml', f'{ws}/note.md', str(ext_file)})
        self.assertEqual(by_path[f'{ws}/cfg.yaml']['kind'], 'modified')
        self.assertIn('-mode: old', by_path[f'{ws}/cfg.yaml']['diff'])
        self.assertIn('+mode: new', by_path[f'{ws}/cfg.yaml']['diff'])
        # Sandbox prefix inside written text is unmapped to resolved logical path so live vs replay & A/B hashes match
        self.assertIn(f'+ref: {ws_res}/note.md', by_path[f'{ws}/cfg.yaml']['diff'])
        self.assertEqual(by_path[f'{ws}/note.md']['kind'], 'added')
        self.assertEqual(by_path[str(ext_file)]['kind'], 'modified')

    def test_nested_shared_resource_subpath_large_passthrough_and_runtime_venv_remap(self):
        ws = self.root / 'proj_nested'
        kb = ws / 'knowledge'
        venv_bin = ws / '.venv' / 'bin'
        kb.mkdir(parents=True)
        venv_bin.mkdir(parents=True)
        (ws / 'rules.md').write_text('ROOT_RULES\n', encoding='utf-8')
        (kb / 'rules.md').write_text('KNOWLEDGE_SUBDIR_RULES\n', encoding='utf-8')
        big_devset = ws / 'devset.jsonl'
        big_devset.write_bytes(b'{"id":1}\n' * ((file_snapshots.MAX_FILE_BYTES // 9) + 1024))
        fake_py = venv_bin / 'python'
        fake_py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        fake_py.chmod(0o755)

        snap = file_snapshots._capture_targets(
            self.store.filename,
            [
                {'path': str(ws), 'role': 'cwd'},
                {'path': str(kb), 'role': 'shared_resource', 'resource_id': 'kb-sub'},
            ],
            [],
            source='execution_before',
        )
        sb = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sb_nested')
        fwd = sb['forward']
        sb_root = Path(sb['root_mounts'][0]['sandbox_path'])

        # 1. Nested knowledge/ maps to <sandbox>/knowledge, never <sandbox> root!
        mapped_kb = Path(fwd(str(kb)))
        self.assertEqual(mapped_kb, sb_root / 'knowledge')
        self.assertEqual((mapped_kb / 'rules.md').read_text(encoding='utf-8'), 'KNOWLEDGE_SUBDIR_RULES\n')
        self.assertEqual((sb_root / 'rules.md').read_text(encoding='utf-8'), 'ROOT_RULES\n')

        # 2. >2 MiB (<=64 MiB) devset.jsonl inside project root is copied into sandbox for write isolation and omitted from untouched diff
        sb_devset = sb_root / 'devset.jsonl'
        self.assertTrue(sb_devset.is_file())
        self.assertFalse(sb_devset.is_symlink())
        orig_host_size = big_devset.stat().st_size
        self.assertGreater(sb_devset.stat().st_size, file_snapshots.MAX_FILE_BYTES)
        self.assertEqual(file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb), [])

        # In-place write inside sandbox MUST NOT corrupt host devset.jsonl, and MUST surface as 'modified' in diff!
        sb_devset.write_text('{"id":999,"overwritten_in_sandbox":true}\n', encoding='utf-8')
        self.assertEqual(big_devset.stat().st_size, orig_host_size)
        p_changes = file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb)
        self.assertEqual(len(p_changes), 1)
        self.assertEqual(p_changes[0]['path'], f'{ws}/devset.jsonl')
        self.assertEqual(p_changes[0]['kind'], 'modified')

        # 3. .venv interpreter path is NOT rewritten into a non-existent path, and relative .venv symlink exists
        self.assertEqual(fwd(str(fake_py)), str(fake_py))
        self.assertTrue((sb_root / '.venv' / 'bin' / 'python').is_file())

    def test_code_overlay_preserves_repo_for_ai_cli_but_overlays_local_runner_and_deletes_stale_helper(self):
        ws = self.root / 'repo_ws'
        ws.mkdir()
        (ws / 'runner.py').write_text('import helper\nprint("v1")\n', encoding='utf-8')
        (ws / 'service.py').write_text('BUGGY_ROUND_1 = True\n', encoding='utf-8')
        (ws / 'old_helper.py').write_text('STALE = 1\n', encoding='utf-8')
        ext_ai_cli = self.root / 'fake_codex_cli.py'
        ext_ai_cli.write_text('print("external ai cli")\n', encoding='utf-8')

        snap = file_snapshots._capture_targets(self.store.filename, [{'path': str(ws), 'role': 'cwd'}], [], source='execution_before')

        # Live workspace moves forward to Round 5 (fixes service.py, updates runner.py, deletes old_helper.py)
        (ws / 'runner.py').write_text('print("v2")\n', encoding='utf-8')
        (ws / 'service.py').write_text('BUGGY_ROUND_1 = False\n', encoding='utf-8')
        (ws / 'old_helper.py').unlink()

        # Case A: External AI CLI inspecting cwd repo -> MUST preserve historical Round 1 service.py!
        sb_ai = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sb_ai')
        file_snapshots.overlay_candidate_code(self.store.filename, sb_ai, argv=['/usr/bin/python3', str(ext_ai_cli)], raw_cwd=str(ws))
        sb_ai_root = Path(sb_ai['root_mounts'][0]['sandbox_path'])
        self.assertEqual((sb_ai_root / 'service.py').read_text(encoding='utf-8'), 'BUGGY_ROUND_1 = True\n')
        self.assertTrue((sb_ai_root / 'old_helper.py').is_file())

        # Case B: Local script runner inside cwd (even via sh -c) -> MUST overlay v2 scripts and remove deleted old_helper.py!
        sb_local = file_snapshots.materialize_sandbox(self.store.filename, snap, self.root / 'sb_local')
        file_snapshots.overlay_candidate_code(self.store.filename, sb_local, argv=['/bin/sh', '-c', 'python3 runner.py'], raw_cwd=str(ws))
        sb_local_root = Path(sb_local['root_mounts'][0]['sandbox_path'])
        self.assertEqual((sb_local_root / 'runner.py').read_text(encoding='utf-8'), 'print("v2")\n')
        self.assertEqual((sb_local_root / 'service.py').read_text(encoding='utf-8'), 'BUGGY_ROUND_1 = False\n')
        self.assertFalse((sb_local_root / 'old_helper.py').exists())
        self.assertEqual(file_snapshots.diff_sandbox_vs_snapshot(self.store.filename, sb_local), [])


if __name__ == '__main__':
    unittest.main()
