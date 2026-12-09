"""M-1b verification for algorithm.py failure recording (QGIS required).

Skipped when QGIS is not importable (the normal CI has no QGIS); run
it in a QGIS 3.44 environment. Verifies the r4 checklist:
- the original exception always reaches the caller as
  QgsProcessingException, even when recording itself fails;
- a corrupt run.json falls back to a minimal record with
  status/error instead of masking the original error;
- keys written earlier by dem_pipeline.run() (work_dir,
  work_retained, ...) survive algorithm.py's status/error update.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from qgis.core import (
        QgsProcessingContext, QgsProcessingException,
        QgsProcessingFeedback)
    _HAS_QGIS = True
except Exception:
    _HAS_QGIS = False

def _algorithm_and_params(parent, files, input_type=2):
    from dem_map_sheets.algorithm import DEMMapSheetsAlgorithm
    algo = DEMMapSheetsAlgorithm()
    algo.initAlgorithm()
    params = {
        'INPUT_TYPE': input_type,
        'FILES': files,
        'INPUT_FOLDER': '',
        'RECURSIVE': True,
        'INPUT_CRS': 'EPSG:6677',
        'CRS': 'EPSG:6677',
        'CELL': 10.0,
        'VERTICAL_MODE': 0,
        'VERTICAL': '',
        'MERGE_PRIORITY': 0,
        'TERRAINRGB': False,
        'LIDAR_MODE': 0,
        'GROUND_CLASSES': '2',
        'PDAL': '',
        'POINT_METHOD': 0,
        'POINT_RADIUS': 2.0,
        'TEXT_MODE': 0,
        'TEXT_DELIMITER': 0,
        'TEXT_ENCODING': 'utf-8-sig',
        'TEXT_SKIP': 1,
        'TEXT_COLUMNS': '1,2,3',
        'TEXT_AXES': 0,
        'TEXT_CELL': 10.0,
        'FOREST_AXES': 0,
        'FOREST_CELL': 'auto',
        'LEM_SCALE': 'auto',
        'FOREST_NODATA': -9999.0,
        'KEEP_WORK': False,
        'OUTPUT': str(parent),
    }
    return algo, params


@unittest.skipUnless(_HAS_QGIS, 'QGIS is not available in this environment')
class AlgorithmFailureRecordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from dem_map_sheets.tests.qgis_test_runtime import qgis_test_application
        cls._qgis_context = qgis_test_application()
        cls._qgis_context.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._qgis_context.__exit__(None, None, None)
        finally:
            super().tearDownClass()

    def _run_expecting_failure(self, algo, params, feedback=None):
        context = QgsProcessingContext()
        if feedback is None:
            feedback = QgsProcessingFeedback()
        with self.assertRaises(QgsProcessingException) as ctx:
            algo.processAlgorithm(params, context, feedback)
        return ctx.exception

    def _only_result_dir(self, parent):
        dirs = [p for p in Path(parent).iterdir() if p.is_dir()]
        self.assertEqual(len(dirs), 1)
        return dirs[0]

    def test_run_failure_record_is_preserved(self):
        # Real run(): a junk text file fails inside prepare_inputs,
        # run() writes its own failure record, and algorithm.py must
        # keep work_dir/work_retained while updating status/error.
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / 'bad.csv'
            bad.write_text('not,a,grid\nx,y,z\n', encoding='utf-8')
            parent = Path(td) / 'out'
            parent.mkdir()
            algo, params = _algorithm_and_params(parent, [str(bad)])
            exc = self._run_expecting_failure(algo, params)
            result_dir = self._only_result_dir(parent)
            record = json.loads((result_dir / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(record['status'], 'failed')
            self.assertEqual(record['error'], str(exc))
            self.assertEqual(record['work_retained'], 'diagnostics_only')
            self.assertIn('work_dir', record)

    def test_corrupt_run_json_falls_back(self):
        import dem_map_sheets.engine.dem_pipeline as pipeline

        def fake_run(config, output_dir, gdal, osr, feedback=None):
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            config['_result_dir_identity']=pipeline._identity(out)
            (out / 'run.json').write_text('{{{ not json', encoding='utf-8')
            raise RuntimeError('original failure')

        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / 'out'
            parent.mkdir()
            algo, params = _algorithm_and_params(parent, ['unused.csv'])
            with mock.patch.object(pipeline, 'run', fake_run):
                exc = self._run_expecting_failure(algo, params)
            self.assertEqual(str(exc), 'original failure')
            result_dir = self._only_result_dir(parent)
            record = json.loads((result_dir / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(record['status'], 'failed')
            self.assertEqual(record['error'], 'original failure')

    def test_existing_record_keys_survive_update(self):
        import dem_map_sheets.engine.dem_pipeline as pipeline

        def fake_run(config, output_dir, gdal, osr, feedback=None):
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            config['_result_dir_identity']=pipeline._identity(out)
            (out / 'run.json').write_text(json.dumps({
                'status': 'failed', 'error': 'first',
                'work_dir': '/somewhere/work',
                'work_retained': 'diagnostics_only',
                'custom_key': 'keep-me'}), encoding='utf-8')
            raise RuntimeError('second failure')

        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / 'out'
            parent.mkdir()
            algo, params = _algorithm_and_params(parent, ['unused.csv'])
            with mock.patch.object(pipeline, 'run', fake_run):
                exc = self._run_expecting_failure(algo, params)
            self.assertEqual(str(exc), 'second failure')
            result_dir = self._only_result_dir(parent)
            record = json.loads((result_dir / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(record['error'], 'second failure')
            self.assertEqual(record['work_retained'], 'diagnostics_only')
            self.assertEqual(record['work_dir'], '/somewhere/work')
            self.assertEqual(record['custom_key'], 'keep-me')

    def test_replaced_root_does_not_write_to_external_directory(self):
        import dem_map_sheets.engine.dem_pipeline as pipeline

        def fake_run(config, output_dir, gdal, osr, feedback=None):
            out=Path(output_dir)
            out.mkdir()
            config['_result_dir_identity']=pipeline._identity(out)
            out.rename(out.with_name('original'))
            out.mkdir()
            (out/'external.txt').write_text('keep')
            raise RuntimeError('original failure')

        with tempfile.TemporaryDirectory() as td:
            parent=Path(td)/'out';parent.mkdir()
            algo,params=_algorithm_and_params(parent,['unused.csv'])
            with mock.patch.object(pipeline,'run',fake_run):
                exc=self._run_expecting_failure(algo,params)
            self.assertEqual(str(exc),'original failure')
            external=next(p for p in parent.iterdir() if p.name.startswith('demmap_') and not p.name.endswith('original'))
            self.assertFalse((external/'run.json').exists())
            self.assertEqual((external/'external.txt').read_text(),'keep')

    def test_replacement_before_first_gui_identity_check_is_not_adopted(self):
        import dem_map_sheets.engine.terrainrgb as terrainrgb
        import dem_map_sheets.engine.dem_pipeline as pipeline

        def fake_run(config, output_dir, gdal, osr, feedback=None):
            out = Path(output_dir)
            out.mkdir()
            config['_result_dir_identity'] = pipeline._identity(out)
            (out / 'run.json').write_text('original record', encoding='utf-8')
            out.rename(out.with_name('original'))
            out.mkdir()
            (out / 'external.txt').write_text('keep', encoding='utf-8')
            return {}

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            algo, params = _algorithm_and_params(parent, ['unused.csv'])
            params['TERRAINRGB'] = True
            feedback = QgsProcessingFeedback()
            with mock.patch.object(pipeline, 'run', fake_run), mock.patch.object(
                    terrainrgb, 'write_terrainrgb_xyz') as write_tiles:
                exc = self._run_expecting_failure(algo, params, feedback)
            write_tiles.assert_not_called()
            self.assertIn('結果フォルダーの所有', str(exc))
            self.assertIn('失敗記録を run.json へ保存できませんでした', feedback.textLog())
            replacement = next(path for path in parent.iterdir() if path.name != 'original')
            self.assertEqual(list(replacement.iterdir()), [replacement / 'external.txt'])
            self.assertEqual((replacement / 'external.txt').read_text(encoding='utf-8'), 'keep')
            self.assertEqual((parent / 'original' / 'run.json').read_text(encoding='utf-8'),
                             'original record')

    def test_unwritable_failure_record_warns_and_preserves_original_exception(self):
        import dem_map_sheets.engine.dem_pipeline as pipeline

        def fake_run(config, output_dir, gdal, osr, feedback=None):
            out = Path(output_dir)
            out.mkdir()
            config['_result_dir_identity'] = pipeline._identity(out)
            (out / 'run.json').mkdir()
            feedback.cancel()
            raise pipeline.NoDataCollisionError('original collision')

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            algo, params = _algorithm_and_params(parent, ['unused.csv'])
            feedback = QgsProcessingFeedback()
            with mock.patch.object(pipeline, 'run', fake_run):
                exc = self._run_expecting_failure(algo, params, feedback)
            self.assertEqual(str(exc), 'original collision')
            self.assertIn('失敗記録を run.json へ保存できませんでした', feedback.textLog())
            self.assertTrue((self._only_result_dir(parent) / 'run.json').is_dir())

    def test_shared_manifest_is_finalized_after_terrainrgb(self):
        from dem_map_sheets.engine import dem_pipeline, terrainrgb

        def fake_run(config, output_dir, gdal, osr, feedback=None):
            self.assertTrue(config['_defer_shared_manifest'])
            out = Path(output_dir)
            self.assertTrue(config['windows_private_publication'])
            out.mkdir(mode=0o700)
            config['_result_dir_identity'] = dem_pipeline._identity(out)
            record = dict(status='completed', merged_dem=str(out / '02_merged_dem.tif'),
                          source_dems=[], output_nodata=-32768, work_retained='none',
                          provenance={'status': 'complete', 'outputs': []})
            (out / 'run.json').write_text(json.dumps(record), encoding='utf-8')
            return record

        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                parent = Path(directory)
                algo, params = _algorithm_and_params(parent, ['unused.csv'])
                params['TERRAINRGB'] = True
                params['WINDOWS_PRIVATE_PUBLICATION'] = True

                def write_tiles(_dem, xyz, *args, **kwargs):
                    path = Path(xyz)
                    self.assertFalse((path.parent / 'shared').exists())
                    if fail:
                        raise RuntimeError('private post-process exception')
                    path.mkdir()
                    (path / 'xyz.json').write_text('{}', encoding='utf-8')
                    return {}

                with mock.patch.object(dem_pipeline, 'run', fake_run), mock.patch.object(
                        terrainrgb, 'write_terrainrgb_xyz', write_tiles):
                    if fail:
                        self._run_expecting_failure(algo, params)
                    else:
                        processing_result = algo.processAlgorithm(params, QgsProcessingContext(), QgsProcessingFeedback())
                root = self._only_result_dir(parent)
                paths = list(root.glob('shared/*/run_manifest.json'))
                if sys.platform not in ('linux', 'win32'):
                    self.assertFalse(paths)
                    if not fail:
                        self.assertEqual(processing_result['SHARED_MANIFEST_REFERENCE'], '')
                    continue
                self.assertEqual(len(paths), 1)
                result = json.loads(paths[0].read_text(encoding='utf-8'))
                if fail:
                    self.assertEqual((result['status'], result['shareable'], result['failure_code']),
                                     ('failed', False, 'post_process_failed'))
                    self.assertEqual(result['outputs'], [])
                else:
                    receipt = json.loads(processing_result['SHARED_MANIFEST_REFERENCE'])
                    self.assertEqual(receipt['run_id'], result['run_id'])
                    self.assertEqual(processing_result['MANIFEST'], str(root / 'run.json'))
                    self.assertTrue(result['shareable'])
                    self.assertEqual(result['outputs'][0]['path'], '03_terrainrgb_xyz/xyz.json')
                    from dem_map_sheets.engine.run_manifest import verify_publication
                    self.assertEqual(verify_publication(root, receipt), result)


if __name__ == '__main__':
    unittest.main()
