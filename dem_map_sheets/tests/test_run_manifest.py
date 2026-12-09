"""Sharing contract and descriptor-bound publication regressions."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from dem_map_sheets.engine import run_manifest as shared
from dem_map_sheets.engine.input_sources import NoDataCollisionError


class SharedManifestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.fresh('run')
        self.warnings = []

    def fresh(self, name):
        root = self.base / name
        root.mkdir(mode=0o700)
        (root / 'run.json').write_text('private original', encoding='utf-8')
        return root

    def publish(self, record, root=None, code=None):
        root = root or self.root
        info = root.stat()
        return shared.publish_manifest(root, (info.st_dev, info.st_ino), record, code,
                                       warn=self.warnings.append)

    def complete(self, outputs=None):
        return {'status': 'completed', 'merged_dem': 'private', 'source_dems': [],
                'work_retained': 'none', 'provenance': {'outputs': outputs or []}}

    def require_supported(self):
        if sys.platform != 'linux':
            self.skipTest('Linux publication backend')

    def test_unverified_backend_denies_before_path_operations(self):
        legacy = self.root / shared.MANIFEST_NAME
        legacy.write_text('{"shareable": true}', encoding='utf-8')
        identity = self.root.stat()
        notices = []
        with mock.patch.object(shared.sys, 'platform', 'unsupported'), mock.patch.object(
                shared, '_directory') as directory:
            result = shared.publish_manifest(
                self.root, (identity.st_dev, identity.st_ino), self.complete(),
                warn=self.warnings.append, inform=notices.append)
        directory.assert_not_called()
        self.assertIsNone(result)
        self.assertEqual(self.warnings, [])
        self.assertEqual(len(notices), 1)
        self.assertIn('今回の共有参照はありません', notices[0])
        self.assertIn('旧固定名 run_manifest.json は共有証跡として無効', notices[0])
        self.assertEqual(legacy.read_text(encoding='utf-8'), '{"shareable": true}')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows ACL inheritance')
    def test_windows_default_inherits_acl_and_private_is_explicit(self):
        from subprocess import run as subprocess_run
        from dem_map_sheets.engine import dem_pipeline
        from dem_map_sheets.tests.test_run_provenance_hash import ProvenanceRunTests, gdal, osr

        fixture = ProvenanceRunTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        # Add an inheritable read ACE to make default inheritance observable.
        subprocess_run(['icacls', str(fixture.root), '/grant', '*S-1-1-0:(OI)(CI)(RX)'],
                       check=True, capture_output=True)
        normal = fixture.root / 'normal'
        record, reference = dem_pipeline.run_with_publication(
            fixture._cfg([fixture.a]), normal, gdal, osr)
        self.assertEqual(record['status'], 'completed')
        self.assertIsNone(reference)
        self.assertFalse((normal / 'shared').exists())
        with self.assertRaisesRegex(OSError, '私有 ACL|利用者専用 ACL'):
            shared.windows.require_private_root(normal)

        private = fixture.root / 'private'
        config = dict(fixture._cfg([fixture.a]), windows_private_publication=True)
        record, reference = dem_pipeline.run_with_publication(config, private, gdal, osr)
        self.assertEqual(record['status'], 'completed')
        self.assertIsNotNone(reference)
        self.assertTrue(shared.verify_publication(private, reference)['shareable'])

    @unittest.skipUnless(sys.platform == 'win32', 'Windows publication backend')
    def test_windows_product_publication_and_verification(self):
        artifact = self.root / '02_merged_dem.tif'
        artifact.write_bytes(b'good')
        record = self.complete([{'path': artifact.name, 'bytes': 4,
                                 'sha256': hashlib.sha256(b'good').hexdigest()}])
        reference = self.publish(record)
        self.assertIsNotNone(reference, self.warnings)
        self.assertEqual(self.warnings, [])
        self.assertTrue(shared.verify_publication(self.root, reference)['shareable'])
        self.assertIsNone(self.publish(record))
        self.assertTrue(self.warnings)
        self.assertTrue(shared.verify_publication(self.root, reference)['shareable'])
        self.assertEqual((self.root / 'run.json').read_text(), 'private original')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows publication backend')
    def test_windows_legacy_and_rename_denial_leave_no_reference(self):
        legacy = self.root / shared.MANIFEST_NAME
        legacy.write_bytes(b'old')
        self.assertIsNone(self.publish(self.complete()))
        self.assertIn('旧 run_manifest.json', self.warnings[-1])
        self.assertEqual(legacy.read_bytes(), b'old')
        legacy.unlink()
        with mock.patch.object(shared.windows.os, 'rename', side_effect=PermissionError('denied')):
            self.assertIsNone(self.publish(self.complete()))
        self.assertIn('denied', self.warnings[-1])
        self.assertEqual(list((self.root / 'shared').glob('*/*')), [])
        self.assertEqual((self.root / 'run.json').read_text(), 'private original')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows filesystem API required')
    def test_windows_directory_handles_prevent_moves_during_publication_probe(self):
        # Pilot only: keep the product backend disabled until independently verified.
        import ctypes
        from contextlib import ExitStack
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        invalid = ctypes.c_void_p(-1).value
        ancestor = self.root / 'ancestor'
        owner = ancestor / 'result'
        generation = owner / 'generation'
        generation.mkdir(parents=True)
        volume = generation.anchor
        drive_type = kernel.GetDriveTypeW
        drive_type.argtypes = [wintypes.LPCWSTR]
        drive_type.restype = wintypes.UINT
        if drive_type(volume) != 3:
            self.skipTest('probe requires a fixed local drive')

        with ExitStack() as locks:
            for directory in [*reversed(generation.parents), generation]:
                if directory.lstat().st_file_attributes & 0x400:
                    self.skipTest('probe path contains a reparse point')
                # FILE_LIST_DIRECTORY + FILE_READ_ATTRIBUTES, share read/write only, OPEN_EXISTING,
                # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
                handle = create(str(directory), 0x81, 3, None, 3, 0x02200000, None)
                if handle == invalid:
                    self.skipTest(f'directory handle unavailable: {ctypes.get_last_error()}')
                locks.callback(close, handle)
            fs_name = ctypes.create_unicode_buffer(32)
            volume_info = kernel.GetVolumeInformationByHandleW
            volume_info.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                                    wintypes.LPWSTR, wintypes.DWORD]
            volume_info.restype = wintypes.BOOL
            if not volume_info(handle, None, 0, None, None, None, fs_name, len(fs_name)):
                self.skipTest(f'volume identity unavailable: {ctypes.get_last_error()}')
            self.assertEqual(fs_name.value, 'NTFS')
            for directory in (ancestor, owner, generation):
                with self.subTest(directory=directory.name):
                    with self.assertRaises(PermissionError):
                        directory.rename(directory.with_name(directory.name + '-moved'))
            from dem_map_sheets.engine._ntfs_generation import commit_generation

            commit_generation(handle, shared.MANIFEST_NAME, b'probe')
            with self.assertRaisesRegex(OSError, 'FileRenameInformation'):
                commit_generation(handle, shared.MANIFEST_NAME, b'no replacement')
            with self.assertRaises(ValueError):
                commit_generation(handle, '../external', b'no escape')
            self.assertEqual(list(generation.iterdir()), [generation / shared.MANIFEST_NAME])
            self.assertEqual((generation / shared.MANIFEST_NAME).read_bytes(), b'probe')
        generation.rename(generation.with_name('released'))

    def test_legacy_manifest_retained_without_a_reference(self):
        self.require_supported()
        legacy = self.root / shared.MANIFEST_NAME
        legacy.write_bytes(b'{"shareable":true}')
        with mock.patch.object(shared.os, 'unlink', side_effect=PermissionError('locked')) as remove:
            self.assertIsNone(self.publish(self.complete()))
        remove.assert_not_called()
        self.assertEqual(legacy.read_bytes(), b'{"shareable":true}')
        self.assertIn('旧 run_manifest.json', self.warnings[0])
        self.assertFalse((self.root / 'shared').exists())

    def test_allowlist_receipt_and_verified_artifact(self):
        self.require_supported()
        artifact = self.root / '02_merged_dem.tif'
        artifact.write_bytes(b'good')
        digest = hashlib.sha256(b'good').hexdigest()
        secret = r'C:\Users\PRIVATE~1\秘密?token=private'
        record = self.complete([
            {'path': name, 'bytes': 4, 'sha256': digest}
            for name in (artifact.name, secret, '../external', 'run_manifest.json',
                         '03_terrainrgb_xyz/0/0/0.png')
        ])
        record.update(error=secret, failure_detail=[secret], target_crs='EPSG:6677',
                      vertical_reference='測地成果2011（標高）',
                      warnings=['all_nodata_output', secret])
        ref = self.publish(record)
        self.assertEqual(self.warnings, [])
        self.assertEqual(set(ref), {'run_id', 'path', 'sha256', 'bytes'})
        result = shared.verify_publication(self.root, ref)
        self.assertEqual((result['run_id'], result['schema_version'], result['qa_status']),
                         (ref['run_id'], 1, 'not_evaluated'))
        self.assertEqual(result['vertical_reference'], 'jgd2011_height')
        self.assertEqual(result['warnings'], ['all_nodata_output'])
        self.assertEqual([f['path'] for f in result['outputs']], [artifact.name])
        self.assertNotIn('private', json.dumps(result))
        self.assertEqual((self.root / 'run.json').read_text(encoding='utf-8'), 'private original')
        with self.assertRaises(ValueError):
            shared.verify_publication(self.root, {**ref, 'path': 'run_manifest.json'})
        artifact.write_bytes(b'evil')
        with self.assertRaises(OSError):
            shared.verify_publication(self.root, ref)

    def test_failed_and_cancelled_are_diagnostic_only(self):
        self.require_supported()
        for status, code in (('failed', 'input_mask_revival'), ('cancelled', 'cancelled')):
            root = self.fresh(status)
            self.assertIsNone(self.publish({'status': status, 'outputs_present': []}, root, code))
            paths = list(root.glob('shared/*/run_manifest.json'))
            self.assertEqual(len(paths), 1)
            result = json.loads(paths[0].read_text(encoding='utf-8'))
            self.assertEqual((result['shareable'], result['failure_code']), (False, code))
        self.assertIsNone(self.publish({'status': 'failed'}))
        self.assertFalse((self.root / 'shared').exists())
        collision = NoDataCollisionError('private')
        collision.detail = [{'role': 'input_mask_revival'}]
        self.assertEqual(shared.failure_code('failed', collision), 'input_mask_revival')

    def test_non_overwriting_commit_failure_returns_no_reference(self):
        self.require_supported()
        with mock.patch.object(shared.os, 'link', side_effect=PermissionError('denied')):
            self.assertIsNone(self.publish(self.complete()))
        self.assertTrue(self.warnings)
        self.assertEqual(list(self.root.glob('shared/*/*')), [])

    def test_ancestor_replacement_after_commit_has_no_reference(self):
        self.require_supported()
        original = self.base / 'moved'
        commit = shared._commit_generation

        def moved_after_commit(fd, payload):
            commit(fd, payload)
            self.root.rename(original)
            self.root.mkdir()

        with mock.patch.object(shared, '_commit_generation', moved_after_commit):
            self.assertIsNone(self.publish(self.complete()))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(self.warnings)

    def test_symlink_cannot_redirect_artifact_or_generation(self):
        self.require_supported()
        outside = self.fresh('outside')
        (outside / 'dem_00001.tif').write_bytes(b'file')
        (self.root / '01_source_dem').symlink_to(outside, target_is_directory=True)
        record = self.complete([{'path': '01_source_dem/dem_00001.tif', 'bytes': 4,
                                 'sha256': hashlib.sha256(b'file').hexdigest()}])
        self.assertIsNone(self.publish(record))
        (self.root / 'shared').symlink_to(outside, target_is_directory=True)
        self.assertIsNone(self.publish(self.complete()))
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['dem_00001.tif', 'run.json'])

    def test_generation_replacement_before_open_is_refused(self):
        self.require_supported()
        outside = self.fresh('other')
        original = shared._directory

        def find_directory(name, parent=None):
            if name == 'shared' and parent is not None:
                (self.root / 'shared').rename(self.root / 'detached')
                (self.root / 'shared').symlink_to(outside, target_is_directory=True)
            return original(name, parent)

        with mock.patch.object(shared, '_directory', find_directory):
            self.assertIsNone(self.publish(self.complete()))
        self.assertEqual([path.name for path in outside.iterdir()], ['run.json'])
        self.assertTrue(self.warnings)

    def test_parallel_publications_do_not_reuse_generations(self):
        self.require_supported()
        other = self.fresh('second')
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda root: self.publish(self.complete(), root),
                                     (self.root, other))
        self.assertNotEqual(first['run_id'], second['run_id'])
        with self.assertRaises(OSError):
            shared.verify_publication(other, first)
        self.assertIsNone(self.publish(self.complete()))
        self.assertTrue(shared.verify_publication(self.root, first)['shareable'])

    def test_engine_api_preserves_legacy_record_and_rejects_existing_root(self):
        from dem_map_sheets.engine import dem_pipeline
        from dem_map_sheets.tests.test_run_provenance_hash import ProvenanceRunTests, gdal, osr

        fixture = ProvenanceRunTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        out = fixture.root / 'api'
        config = fixture._cfg([fixture.a])
        if sys.platform == 'win32':
            config['windows_private_publication'] = True
        internal, reference = dem_pipeline.run_with_publication(config, out, gdal, osr)
        self.assertEqual(internal['status'], 'completed')
        self.assertEqual(json.loads((out / 'run.json').read_text(encoding='utf-8')), internal)
        if sys.platform in ('linux', 'win32'):
            self.assertIsNotNone(reference)
            self.assertTrue(shared.verify_publication(out, reference)['shareable'])
        else:
            self.assertIsNone(reference)
            self.assertFalse((out / 'shared').exists())
        with self.assertRaises((OSError, ValueError)):
            dem_pipeline.run(config, out, gdal, osr)
        self.assertEqual(json.loads((out / 'run.json').read_text(encoding='utf-8')), internal)
