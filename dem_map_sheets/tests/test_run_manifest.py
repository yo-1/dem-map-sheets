"""Shared manifest disclosure and publication checks without QGIS."""
import hashlib
import json
from pathlib import Path
import tempfile
import os
import subprocess
import unittest
from unittest import mock

from dem_map_sheets.engine import run_manifest
from dem_map_sheets.engine.input_sources import InputNotFoundError, NoDataCollisionError


class SharedManifestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'run'
        self.root.mkdir()
        info = self.root.stat()
        self.identity = info.st_dev, info.st_ino
        self.path = self.root / run_manifest.MANIFEST_NAME
        self.warnings = []
        self.internal = self.root / 'run.json'
        self.internal.write_text('internal evidence', encoding='utf-8')

    def publish(self, record, code=None):
        run_manifest.publish_manifest(
            self.root, self.identity, record, code, warn=self.warnings.append)
        self.assertEqual(self.internal.read_text(encoding='utf-8'), 'internal evidence')
        return json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else None

    def complete(self, outputs=()):
        return {
            'status': 'completed', 'merged_dem': 'private', 'source_dems': [],
            'work_retained': 'none', 'provenance': {'outputs': list(outputs)}
        }

    def test_allowlist_validates_names_and_values(self):
        output = self.root / '02_merged_dem.tif'
        output.write_bytes(b'dem')
        digest = hashlib.sha256(b'dem').hexdigest()
        private = [r'C:\Users\PRIVATE~1\secret.tif', r'\\server\秘密\secret.tif',
                   'https://example.org/?token=private', '/home/private/secret.tif',
                   '../private', '01_source_dem/private.tif']
        record = self.complete([
            dict(path=name, sha256=digest, bytes=3)
            for name in [output.name, *private, 'run_manifest.json', '03_terrainrgb_xyz/0/0/0.png']
        ])
        record.update(error=private[0], failure_detail=private, work_dir=private[1],
                      qa_status='passed', target_crs=private[2], vertical_reference=private[3],
                      cell_size=1.0, output_nodata=-32768, source_count=1,
                      merge_priority='auto', warnings=['all_nodata_output', *private])
        record['provenance']['environment'] = {
            'python': '3.12.2', 'qgis': '3.44.15-private', 'commit': 'a' * 40,
            'host': private[0], 'gdal': '3.13.3', 'pdal': 'pdal 2.10.2',
        }
        result = self.publish(record)
        self.assertEqual(self.warnings, [])
        self.assertEqual(result, {
            'schema_version': 1, 'status': 'completed', 'shareable': True,
            'qa_status': 'not_evaluated', 'failure_code': None, 'cell_size': 1.0,
            'output_nodata': -32768, 'source_count': 1, 'merge_priority': 'auto',
            'environment': {'python': '3.12.2', 'commit': 'a' * 40,
                            'gdal': '3.13.3', 'pdal': 'pdal 2.10.2'},
            'warnings': ['all_nodata_output'],
            'outputs': [{'path': output.name, 'sha256': digest, 'bytes': 3}],
        })
        for value in private:
            self.assertNotIn(value, json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.warnings, [])

    def test_windows_path_and_open_file_identifiers_need_not_have_same_format(self):
        from types import SimpleNamespace
        path = SimpleNamespace(st_dev=5, st_ino=123456, st_nlink=1, st_size=3)
        opened = SimpleNamespace(st_dev=0, st_ino=0, st_nlink=0, st_size=3)
        self.assertTrue(run_manifest._opened_output_matches(path, opened, 3, windows=True))
        self.assertFalse(run_manifest._opened_output_matches(path, opened, 3, windows=False))
        self.assertFalse(run_manifest._opened_output_matches(path, opened, 4, windows=True))

    def test_final_status_and_typed_failure_codes(self):
        collision = NoDataCollisionError('private')
        collision.detail = [{'role': 'input_mask_revival', 'source': 'secret'}]
        for exception, code in ((collision, 'input_mask_revival'),
                                (NoDataCollisionError('private'), 'nodata_collision'),
                                (InputNotFoundError('private'), 'input_not_found'),
                                (ValueError('nodata_collision'), 'unknown')):
            with self.subTest(code=code):
                record = self.complete()
                record.update(status='failed', error='private')
                record['provenance']['status'] = 'complete'
                result = self.publish(record, run_manifest.failure_code('failed', exception))
                self.assertEqual((result['status'], result['shareable'], result['failure_code']),
                                 ('failed', False, code))
                self.assertEqual(result['outputs'], [])
        cancelled = self.publish({'status': 'cancelled', 'outputs_present': []}, 'unknown')
        self.assertEqual((cancelled['shareable'], cancelled['failure_code']), (False, 'cancelled'))

    def test_minimal_or_missing_record_removes_stale_manifest(self):
        self.path.write_text('stale', encoding='utf-8')
        self.assertIsNone(self.publish({'status': 'failed', 'error': 'ignored'}))
        self.path.write_text('stale', encoding='utf-8')
        self.internal.unlink()
        run_manifest.publish_manifest(self.root, self.identity, self.complete(), warn=self.warnings.append)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.warnings), 1)

    def test_write_failure_leaves_no_stale_manifest_and_keeps_status(self):
        self.path.write_text('stale', encoding='utf-8')
        record = self.complete()
        with mock.patch.object(run_manifest.os, 'replace', side_effect=PermissionError('denied')):
            self.assertIsNone(self.publish(record))
        self.assertEqual(record['status'], 'completed')
        self.assertEqual(list(self.root.iterdir()), [self.internal])
        self.assertEqual(len(self.warnings), 1)

    def test_replaced_root_never_receives_a_manifest(self):
        self.root.rename(self.root.with_name('original'))
        self.root.mkdir()
        self.internal.write_text('external evidence', encoding='utf-8')
        run_manifest.publish_manifest(self.root, self.identity, self.complete(), warn=self.warnings.append)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.internal.read_text(encoding='utf-8'), 'external evidence')
        self.assertEqual(len(self.warnings), 1)

    def test_symlinked_output_directory_rejects_publication(self):
        external = self.root.with_name('external')
        external.mkdir()
        product = external / 'dem_00001.tif'
        product.write_bytes(b'dem')
        try:
            (self.root / '01_source_dem').symlink_to(external, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'symlink unavailable: {exc}')
        record = self.complete([{
            'path': '01_source_dem/dem_00001.tif',
            'sha256': hashlib.sha256(b'dem').hexdigest(), 'bytes': 3
        }])
        self.assertIsNone(self.publish(record))
        self.assertEqual(product.read_bytes(), b'dem')
        self.assertEqual(len(self.warnings), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows junction required')
    def test_junction_output_directory_rejects_publication(self):
        external = self.root.with_name('external')
        external.mkdir()
        product = external / 'dem_00001.tif'
        product.write_bytes(b'dem')
        junction = self.root / '01_source_dem'
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(external)],
                       check=True, capture_output=True)
        self.addCleanup(junction.rmdir)
        record = self.complete([{
            'path': '01_source_dem/dem_00001.tif',
            'sha256': hashlib.sha256(b'dem').hexdigest(), 'bytes': 3
        }])
        self.assertIsNone(self.publish(record))
        self.assertEqual(product.read_bytes(), b'dem')
        self.assertEqual(len(self.warnings), 1)

    def test_engine_publishes_success_and_typed_failure(self):
        from dem_map_sheets.engine import dem_pipeline
        from dem_map_sheets.tests.test_run_provenance_hash import ProvenanceRunTests

        if getattr(ProvenanceRunTests, '__unittest_skip__', False):
            self.skipTest('GDAL required')
        fixture = ProvenanceRunTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        out, internal, error = fixture._run('shared', [fixture.a, fixture.b])
        self.assertIsNone(error)
        shared = json.loads((out / run_manifest.MANIFEST_NAME).read_text(encoding='utf-8'))
        self.assertEqual((shared['status'], shared['shareable']), ('completed', True))
        self.assertEqual(len(shared['outputs']), 3)
        self.assertEqual(internal['schema_version'], 1)
        self.assertNotIn('shareable', internal)
        collision = NoDataCollisionError('private')
        collision.detail = [{'role': 'input_mask_revival'}]
        with mock.patch.object(dem_pipeline, 'prepare_inputs', side_effect=collision):
            out, internal, error = fixture._run('shared_failed', [fixture.a])
        self.assertIs(error, collision)
        shared = json.loads((out / run_manifest.MANIFEST_NAME).read_text(encoding='utf-8'))
        self.assertEqual((shared['status'], shared['shareable'], shared['failure_code']),
                         ('failed', False, 'input_mask_revival'))
        self.assertEqual(internal['failure_detail'], collision.detail)
