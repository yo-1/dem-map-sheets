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
        root.mkdir()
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
        with mock.patch.object(shared.sys, 'platform', 'win32'), mock.patch.object(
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
            self._probe_relative_windows_publish(handle)
            self.assertEqual((generation / 'manifest').read_bytes(), b'probe')
        generation.rename(generation.with_name('released'))

    def _probe_relative_windows_publish(self, parent):
        import ctypes as c
        from ctypes import wintypes as w

        class UnicodeString(c.Structure):
            _fields_ = [('Length', w.USHORT), ('MaximumLength', w.USHORT),
                        ('Buffer', w.LPWSTR)]

        class ObjectAttributes(c.Structure):
            _fields_ = [('Length', w.ULONG), ('RootDirectory', w.HANDLE),
                        ('ObjectName', c.POINTER(UnicodeString)), ('Attributes', w.ULONG),
                        ('SecurityDescriptor', w.LPVOID), ('SecurityQualityOfService', w.LPVOID)]

        class IoStatus(c.Structure):
            _fields_ = [('StatusOrPointer', c.c_void_p), ('Information', c.c_size_t)]

        class RenameInformation(c.Structure):
            _fields_ = [('ReplaceIfExists', c.c_ubyte), ('RootDirectory', w.HANDLE),
                        ('FileNameLength', w.ULONG), ('FileName', w.WCHAR * 8)]

        ntdll = c.WinDLL('ntdll')
        kernel = c.WinDLL('kernel32', use_last_error=True)
        create = ntdll.NtCreateFile
        create.argtypes = [c.POINTER(w.HANDLE), w.ULONG, c.POINTER(ObjectAttributes),
                           c.POINTER(IoStatus), w.LPVOID, w.ULONG, w.ULONG,
                           w.ULONG, w.ULONG, w.LPVOID, w.ULONG]
        create.restype = w.LONG
        rename = ntdll.NtSetInformationFile
        rename.argtypes = [w.HANDLE, c.POINTER(IoStatus), w.LPVOID, w.ULONG, w.ULONG]
        rename.restype = w.LONG
        kernel.WriteFile.argtypes = [w.HANDLE, w.LPVOID, w.DWORD, c.POINTER(w.DWORD), w.LPVOID]
        kernel.WriteFile.restype = w.BOOL
        kernel.FlushFileBuffers.argtypes = [w.HANDLE]
        kernel.FlushFileBuffers.restype = w.BOOL
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.CloseHandle.restype = w.BOOL

        source = 'temporary'
        buffer = c.create_unicode_buffer(source)
        length = len(source.encode('utf-16-le'))
        name = UnicodeString(length, c.sizeof(buffer), c.cast(buffer, w.LPWSTR))
        attributes = ObjectAttributes(c.sizeof(ObjectAttributes), parent, c.pointer(name), 0x40)
        status_block = IoStatus()
        file_handle = w.HANDLE()
        # GENERIC_WRITE | DELETE | SYNCHRONIZE; exclusive FILE_CREATE; no reparse traversal.
        status = create(c.byref(file_handle), 0x40110000, c.byref(attributes),
                        c.byref(status_block), None, 0x80, 0, 2, 0x00200060, None, 0)
        self.assertEqual(status, 0, f'NtCreateFile: 0x{status & 0xffffffff:08x}')
        try:
            written = w.DWORD()
            self.assertTrue(kernel.WriteFile(file_handle, c.create_string_buffer(b'probe'), 5, c.byref(written), None))
            self.assertEqual(written.value, 5)
            self.assertTrue(kernel.FlushFileBuffers(file_handle))
            dest = 'manifest'
            length = len(dest.encode('utf-16-le'))
            info = RenameInformation(0, parent, length, dest)
            status = rename(file_handle, c.byref(status_block), c.byref(info),
                            RenameInformation.FileName.offset + length, 10)
            self.assertEqual(status, 0, f'FileRenameInformation: 0x{status & 0xffffffff:08x}')
        finally:
            kernel.CloseHandle(file_handle)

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
        internal, reference = dem_pipeline.run_with_publication(config, out, gdal, osr)
        self.assertEqual(internal['status'], 'completed')
        self.assertEqual(json.loads((out / 'run.json').read_text(encoding='utf-8')), internal)
        if sys.platform == 'linux':
            self.assertTrue(shared.verify_publication(out, reference)['shareable'])
        else:
            self.assertIsNone(reference)
            self.assertFalse((out / 'shared').exists())
        with self.assertRaises((OSError, ValueError)):
            dem_pipeline.run(config, out, gdal, osr)
        self.assertEqual(json.loads((out / 'run.json').read_text(encoding='utf-8')), internal)
