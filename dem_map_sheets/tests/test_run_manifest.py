"""Sharing contract and descriptor-bound publication regressions."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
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

    @unittest.skipUnless(sys.platform == 'win32', 'Windows ACL inheritance')
    def test_windows_normal_output_inherits_acl_and_publishes(self):
        from subprocess import run as subprocess_run
        from dem_map_sheets.engine import dem_pipeline
        from dem_map_sheets.tests.test_run_provenance_hash import ProvenanceRunTests, gdal, osr

        fixture = ProvenanceRunTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        subprocess_run(['icacls', str(fixture.root), '/grant', '*S-1-1-0:(OI)(CI)(RX)'],
                       check=True, capture_output=True)
        out = fixture.root / 'normal'
        record, reference = dem_pipeline.run_with_publication(
            fixture._cfg([fixture.a]), out, gdal, osr)
        self.assertEqual(record['status'], 'completed')
        self.assertIsNotNone(reference)
        self.assertTrue(shared.verify_publication(out, reference)['shareable'])
        acl = subprocess_run(['icacls', str(out), '/findsid', '*S-1-1-0'],
                             check=True, capture_output=True).stdout
        self.assertIn(str(out).encode(), acl)

    def test_commit_leaves_existing_publication_untouched(self):
        existing = self.root / shared.MANIFEST_NAME
        existing.write_bytes(b'existing')
        with self.assertRaises(FileExistsError):
            shared._commit_generation(self.root, b'new')
        self.assertEqual(existing.read_bytes(), b'existing')
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ['run.json', shared.MANIFEST_NAME])

    def test_legacy_manifest_retained_without_a_reference(self):
        legacy = self.root / shared.MANIFEST_NAME
        legacy.write_bytes(b'{"shareable":true}')
        with mock.patch.object(shared.os, 'unlink', side_effect=PermissionError('locked')) as remove:
            self.assertIsNone(self.publish(self.complete()))
        remove.assert_not_called()
        self.assertEqual(legacy.read_bytes(), b'{"shareable":true}')
        self.assertIn('旧 run_manifest.json', self.warnings[0])
        self.assertFalse((self.root / 'shared').exists())

    def test_allowlist_receipt_and_verified_artifact(self):
        artifact = self.root / '02_merged_dem.tif'
        artifact.write_bytes(b'good')
        digest = hashlib.sha256(b'good').hexdigest()
        restricted_path = r'C:\Users\PRIVATE~1\秘密?token=private'
        record = self.complete([
            {'path': name, 'bytes': 4, 'sha256': digest}
            for name in (artifact.name, restricted_path, '../external', 'run_manifest.json',
                         '03_terrainrgb_xyz/0/0/0.png')
        ])
        record.update(error=restricted_path, failure_detail=[restricted_path], target_crs='EPSG:6677',
                      vertical_reference='測地成果2011（標高）',
                      warnings=['all_nodata_output', restricted_path])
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

    def test_nodata_collision_warnings_reach_shared_manifest(self):
        # Issue #67 follow-up: a run continued past an output NoData
        # collision must stay distinguishable in the shared manifest,
        # while remaining shareable.
        for code in ('nodata_collision_overwritten', 'nodata_collision_skipped'):
            root = self.fresh(code)
            record = self.complete()
            record['warnings'] = [code]
            ref = self.publish(record, root)
            self.assertIsNotNone(ref, code)
            result = shared.verify_publication(root, ref)
            self.assertEqual(result['warnings'], [code])
            self.assertTrue(result['shareable'])
            self.assertEqual(result['status'], 'completed')
        clean = self.fresh('clean')
        ref = self.publish(self.complete(), clean)
        result = shared.verify_publication(clean, ref)
        self.assertEqual(result['warnings'], [])
        self.assertTrue(result['shareable'])

    def test_failed_and_cancelled_are_diagnostic_only(self):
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
        with mock.patch.object(shared.os, 'replace', side_effect=PermissionError('denied')):
            self.assertIsNone(self.publish(self.complete()))
        self.assertTrue(self.warnings)
        self.assertEqual(list(self.root.glob('shared/*/*')), [])

    def test_ancestor_replacement_after_commit_has_no_reference(self):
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

    @unittest.skipIf(sys.platform == 'win32', 'requires symlink creation privilege')
    def test_symlink_cannot_redirect_artifact_or_generation(self):
        outside = self.fresh('outside')
        (outside / 'dem_00001.tif').write_bytes(b'file')
        (self.root / '01_source_dem').symlink_to(outside, target_is_directory=True)
        record = self.complete([{'path': '01_source_dem/dem_00001.tif', 'bytes': 4,
                                 'sha256': hashlib.sha256(b'file').hexdigest()}])
        self.assertIsNone(self.publish(record))
        (self.root / 'shared').symlink_to(outside, target_is_directory=True)
        self.assertIsNone(self.publish(self.complete()))
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['dem_00001.tif', 'run.json'])

    @unittest.skipIf(sys.platform == 'win32', 'requires symlink creation privilege')
    def test_generation_replacement_before_open_is_refused(self):
        outside = self.fresh('other')
        original = shared._directory

        def find_directory(path):
            if path == self.root / 'shared':
                (self.root / 'shared').rename(self.root / 'detached')
                (self.root / 'shared').symlink_to(outside, target_is_directory=True)
            return original(path)

        with mock.patch.object(shared, '_directory', find_directory):
            self.assertIsNone(self.publish(self.complete()))
        self.assertEqual([path.name for path in outside.iterdir()], ['run.json'])
        self.assertTrue(self.warnings)

    def test_parallel_publications_do_not_reuse_generations(self):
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
        self.assertIsNotNone(reference)
        self.assertTrue(shared.verify_publication(out, reference)['shareable'])
        with self.assertRaises((OSError, ValueError)):
            dem_pipeline.run(config, out, gdal, osr)
        self.assertEqual(json.loads((out / 'run.json').read_text(encoding='utf-8')), internal)
