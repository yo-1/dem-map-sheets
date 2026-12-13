"""Issue #67: operator-chosen handling of output NoData collisions.

stop (default) keeps the pre-0.4.0 safety stop; overwrite continues
with the colliding cells missing; skip drops the colliding input and
lists it. Only output-NoData collisions honour the mode -
input_declared / input_mask_revival / point collisions always stop.
Continued runs must record the mode, a warning and the structured
collision entries in run.json.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from input_fixtures import have_gdal, make_geotiff  # noqa: E402

HAVE_GDAL = have_gdal()
if HAVE_GDAL:
    from osgeo import gdal, osr
    from dem_map_sheets.engine.dem_pipeline import materialize_geotiff, run
    from dem_map_sheets.engine.input_sources import (
        DEFAULTS, NoDataCollisionError, NoUsableInputError, validate_input)


class _Feedback:
    def __init__(self):
        self.warnings = []

    def isCanceled(self):
        return False

    def setProgress(self, _value):
        pass

    def pushWarning(self, message):
        self.warnings.append(message)

    def pushInfo(self, _message):
        pass


def colliding_values():
    return np.array([[100, -9999, 102, 103],
                     [104, 105, -999999, 107],
                     [108, 109, 110, 111]], dtype='float32')


def clean_values(fill=50.0):
    return np.full((3, 4), fill, dtype='float32')


@unittest.skipUnless(HAVE_GDAL, 'GDAL (osgeo) is not available')
class CollisionModeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gdal.UseExceptions()
        osr.UseExceptions()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._n = 0
        self.bad = make_geotiff(self.root / 'bad.tif', colliding_values(),
                                nodata=-999999.0)
        self.good = make_geotiff(self.root / 'good.tif', clean_values(),
                                 nodata=-999999.0)

    def config(self, inputs, **kw):
        c = dict(DEFAULTS)
        c.update(input_type='raster', inputs=[str(p) for p in inputs],
                 input_crs='EPSG:6677', target_crs='EPSG:6677', cell_size=10.0,
                 source_nodata=None, max_pixels=10 ** 9, normalize_rasters=True)
        c.update(kw)
        return c

    def run_dem(self, inputs, **kw):
        self._n += 1
        feedback = _Feedback()
        out = self.root / f'out{self._n}'
        manifest = run(self.config(inputs, **kw), out, gdal, osr, feedback)
        record = json.loads((out / 'run.json').read_text(encoding='utf-8'))
        return manifest, out, feedback, record

    def shared_manifest(self, out):
        paths = list(Path(out).glob('shared/*/run_manifest.json'))
        self.assertEqual(len(paths), 1)
        return json.loads(paths[0].read_text(encoding='utf-8'))

    def read(self, path):
        ds = gdal.Open(str(path))
        array = ds.GetRasterBand(1).ReadAsArray()
        nodata = ds.GetRasterBand(1).GetNoDataValue()
        ds = None
        return array, nodata


class ValidationTests(unittest.TestCase):
    def test_invalid_mode_is_rejected(self):
        for bad in ('warn', '', None, True, 1):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_input({**DEFAULTS, 'nodata_collision_mode': bad})
        for good in ('stop', 'overwrite', 'skip'):
            validate_input({**DEFAULTS, 'nodata_collision_mode': good})


class NormalizePathTests(CollisionModeCase):
    def test_stop_is_the_default(self):
        out = self.root / 'stop_out'
        with self.assertRaises(NoDataCollisionError):
            run(self.config([self.bad]), out, gdal, osr, _Feedback())
        record = json.loads((out / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(record['nodata_collision_mode'], 'stop')
        self.assertFalse((out / '02_merged_dem.tif').exists())

    def test_overwrite_continues_and_records(self):
        manifest, _out, feedback, record = self.run_dem(
            [self.bad], nodata_collision_mode='overwrite')
        self.assertEqual(manifest['nodata_collision_mode'], 'overwrite')
        self.assertIn('nodata_collision_overwritten', manifest['warnings'])
        entries = [e for e in manifest['nodata_value_collisions']
                   if (e.get('role') or 'output') == 'output']
        self.assertTrue(entries)
        self.assertTrue(any('bad.tif' in str(e['source']) for e in entries))
        self.assertEqual(record['nodata_collision_mode'], 'overwrite')
        self.assertIn('nodata_collision_overwritten', record['warnings'])
        self.assertTrue(any('上書き' in w for w in feedback.warnings))
        array, nodata = self.read(manifest['merged_dem'])
        self.assertEqual(nodata, -9999.0)
        self.assertEqual(array[0, 0], 100.0)
        self.assertTrue(np.any(array == -9999.0))

    def test_skip_drops_the_colliding_input_and_lists_it(self):
        manifest, _out, feedback, record = self.run_dem(
            [self.bad, self.good], nodata_collision_mode='skip')
        self.assertEqual(manifest['nodata_collision_mode'], 'skip')
        self.assertIn('nodata_collision_skipped', manifest['warnings'])
        self.assertEqual(manifest['source_count'], 1)
        skipped = manifest['input_report']['nodata_collision_skipped_inputs']
        self.assertEqual(len(skipped), 1)
        self.assertIn('bad.tif', str(skipped[0]['source']))
        self.assertTrue(manifest['nodata_value_collisions'])
        self.assertIn('nodata_collision_skipped', record['warnings'])
        self.assertTrue(any('飛ばして' in w for w in feedback.warnings))
        array, _nodata = self.read(manifest['merged_dem'])
        self.assertTrue(np.all(array == 50.0))

    def test_shared_manifest_carries_collision_warnings(self):
        # The shared manifest is what a third party receives: a run
        # continued past a collision must not look clean there.
        _manifest, out, _feedback, _record = self.run_dem(
            [self.bad], nodata_collision_mode='overwrite')
        shared = self.shared_manifest(out)
        self.assertEqual(shared['warnings'], ['nodata_collision_overwritten'])
        self.assertTrue(shared['shareable'])

        _manifest, out, _feedback, _record = self.run_dem(
            [self.bad, self.good], nodata_collision_mode='skip')
        shared = self.shared_manifest(out)
        self.assertEqual(shared['warnings'], ['nodata_collision_skipped'])
        self.assertTrue(shared['shareable'])

        _manifest, out, _feedback, _record = self.run_dem([self.good])
        shared = self.shared_manifest(out)
        self.assertEqual(shared['warnings'], [])
        self.assertTrue(shared['shareable'])

    def test_skip_with_nothing_left_fails_and_records(self):
        out = self.root / 'skip_empty'
        with self.assertRaises(NoUsableInputError) as ctx:
            run(self.config([self.bad], nodata_collision_mode='skip'),
                out, gdal, osr, _Feedback())
        self.assertIn('0件', str(ctx.exception))
        self.assertIn('bad.tif', str(ctx.exception))
        record = json.loads((out / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertEqual(record['nodata_collision_mode'], 'skip')
        self.assertTrue(record['failure_detail'])
        self.assertFalse((out / '02_merged_dem.tif').exists())

    def test_input_declared_collision_stops_even_in_overwrite(self):
        values = clean_values(100.0)
        values[0, 1] = -9999.002
        tif = make_geotiff(self.root / 'near.tif', values, nodata=-9999.0)
        out = self.root / 'near_out'
        with self.assertRaises(NoDataCollisionError) as ctx:
            run(self.config([tif], nodata_collision_mode='overwrite',
                            output_nodata=-32768.0),
                out, gdal, osr, _Feedback())
        self.assertIn('この設定でも停止します', str(ctx.exception))


class PassthroughPathTests(CollisionModeCase):
    def passthrough(self, inputs, **kw):
        return self.run_dem(inputs, normalize_rasters=False, input_crs='', **kw)

    def test_passthrough_stop(self):
        with self.assertRaises(NoDataCollisionError):
            run(self.config([self.bad], normalize_rasters=False, input_crs=''),
                self.root / 'pass_stop', gdal, osr, _Feedback())

    def test_passthrough_overwrite(self):
        manifest, _out, feedback, _record = self.passthrough(
            [self.bad], nodata_collision_mode='overwrite')
        self.assertIn('nodata_collision_overwritten', manifest['warnings'])
        self.assertTrue(manifest['nodata_value_collisions'])
        self.assertTrue(any('上書き' in w for w in feedback.warnings))
        array, nodata = self.read(manifest['merged_dem'])
        self.assertEqual(nodata, -9999.0)
        self.assertEqual(array[0, 1], -9999.0)

    def test_passthrough_skip(self):
        manifest, _out, feedback, _record = self.passthrough(
            [self.bad, self.good], nodata_collision_mode='skip')
        self.assertIn('nodata_collision_skipped', manifest['warnings'])
        self.assertEqual(manifest['source_count'], 1)
        skipped = manifest['input_report']['nodata_collision_skipped_inputs']
        self.assertEqual(len(skipped), 1)
        self.assertTrue(any('飛ばして' in w for w in feedback.warnings))
        array, _nodata = self.read(manifest['merged_dem'])
        self.assertTrue(np.all(array == 50.0))

    def test_passthrough_skip_with_nothing_left(self):
        out = self.root / 'pass_skip_empty'
        with self.assertRaises(NoUsableInputError):
            run(self.config([self.bad], normalize_rasters=False, input_crs='',
                            nodata_collision_mode='skip'),
                out, gdal, osr, _Feedback())
        record = json.loads((out / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertTrue(record['failure_detail'])

    def test_materialize_overwrite_direct(self):
        notes = []
        dest = self.root / 'm.tif'
        materialize_geotiff(self.bad, dest, gdal, -9999.0, notes,
                            collision_mode='overwrite')
        self.assertTrue(dest.exists())
        self.assertEqual(len(notes), 1)
        array, nodata = self.read(dest)
        self.assertEqual(array[0, 1], -9999.0)


class AutoPathTests(CollisionModeCase):
    def test_auto_skip_drops_the_colliding_group(self):
        manifest, _out, _feedback, record = self.run_dem(
            [self.bad, self.good], merge_priority='auto',
            nodata_collision_mode='skip')
        self.assertIn('nodata_collision_skipped', manifest['warnings'])
        self.assertEqual(manifest['source_count'], 1)
        dropped = [e for e in manifest['input_report']['sources']
                   if e.get('dropped')]
        self.assertEqual(len(dropped), 1)
        self.assertIn('bad.tif', dropped[0]['source'])
        self.assertTrue(manifest['nodata_value_collisions'])
        self.assertEqual(record['nodata_collision_mode'], 'skip')

    def test_auto_passthrough_skip_drops_the_colliding_group(self):
        manifest, _out, feedback, _record = self.run_dem(
            [self.bad, self.good], merge_priority='auto',
            normalize_rasters=False, input_crs='',
            nodata_collision_mode='skip')
        self.assertIn('nodata_collision_skipped', manifest['warnings'])
        self.assertEqual(manifest['source_count'], 1)
        dropped = [e for e in manifest['input_report']['sources']
                   if e.get('dropped')]
        self.assertEqual(len(dropped), 1)
        self.assertTrue(any('飛ばして' in w for w in feedback.warnings))

    def test_auto_skip_all_colliding_fails(self):
        out = self.root / 'auto_skip_empty'
        with self.assertRaises(NoUsableInputError) as ctx:
            run(self.config([self.bad], merge_priority='auto',
                            nodata_collision_mode='skip'),
                out, gdal, osr, _Feedback())
        self.assertIn('skip', str(ctx.exception))
        record = json.loads((out / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertTrue(record['failure_detail'])


if __name__ == '__main__':
    unittest.main()
