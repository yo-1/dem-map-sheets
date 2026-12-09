"""Issue #42: explicit-mask holes must not silently become elevations."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parent))
from input_fixtures import have_gdal, make_geotiff  # noqa: E402

HAVE_GDAL=have_gdal()
if HAVE_GDAL:
    from osgeo import gdal,osr
    from dem_map_sheets.engine.dem_pipeline import run
    from dem_map_sheets.engine.input_sources import DEFAULTS,NoDataCollisionError,_is_explicit_mask


@unittest.skipUnless(HAVE_GDAL,'GDAL unavailable')
class ExplicitMaskRevival(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gdal.UseExceptions();osr.UseExceptions()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.serial=0

    def source(self, name='source', *, value=100, band_nodata=-9999, external=False,
               masked=True, per_band=False):
        a=np.full((20,20),100,dtype='float32');a[5,3]=value
        path=make_geotiff(self.root/f'{name}.tif',a,nodata=band_nodata,
                          gt=(1000,1,0,2020,0,-1))
        ds=gdal.Open(str(path),gdal.GA_Update)
        band=ds.GetRasterBand(1)
        previous=gdal.GetConfigOption('GDAL_TIFF_INTERNAL_MASK')
        gdal.SetConfigOption('GDAL_TIFF_INTERNAL_MASK','NO' if external else 'YES')
        try:band.CreateMaskBand(0 if per_band else gdal.GMF_PER_DATASET)
        finally:gdal.SetConfigOption('GDAL_TIFF_INTERNAL_MASK',previous)
        mask=np.full((20,20),255,dtype='uint8')
        if masked:mask[5,3]=0
        band.GetMaskBand().WriteArray(mask);ds.FlushCache();band=ds=None
        ds=gdal.Open(str(path))
        self.assertEqual(ds.GetRasterBand(1).GetMaskFlags(),0 if per_band else gdal.GMF_PER_DATASET)
        ds=None
        self.assertEqual(Path(str(path)+'.msk').exists(),external)
        return path

    def execute(self, inputs, *, expect_stop=True, **kw):
        self.serial+=1;out=self.root/f'out{self.serial}'
        config={**DEFAULTS,'input_type':'raster','inputs':[str(p) for p in inputs],
                'input_crs':'','target_crs':'EPSG:6677','cell_size':1,
                'normalize_rasters':True,'output_nodata':-32768,
                'source_nodata':None,**kw}
        if expect_stop:
            with self.assertRaises(NoDataCollisionError):run(config,out,gdal,osr)
            record=json.loads((out/'run.json').read_text(encoding='utf-8'))
            self.assertEqual(record['status'],'failed')
            self.assertFalse((out/'02_merged_dem.tif').exists())
            return record
        return run(config,out,gdal,osr)

    def test_internal_and_external_masks_stop_in_three_paths(self):
        for external in (False,True):
            for normalize in (False,True):
                with self.subTest(external=external,normalize=normalize):
                    path=self.source(f's{external}{normalize}',external=external)
                    before=hashlib.sha256(path.read_bytes()).hexdigest()
                    record=self.execute([path],normalize_rasters=normalize,
                                        skip_invalid_rasters=True)
                    entry=record['failure_detail'][0]
                    self.assertEqual(entry['role'],'input_mask_revival')
                    self.assertEqual(entry['count_kind'],'potential_input_risk_cells')
                    self.assertEqual(entry['count'],1)
                    self.assertEqual((entry['positions'][0]['row'],entry['positions'][0]['col']),(5,3))
                    self.assertEqual(entry['gdal_version'], gdal.VersionInfo('--version'))
                    version = entry['gdal_version'].removeprefix('GDAL ')
                    self.assertIn(f'; GDAL {version}.', record['error'])
                    self.assertNotIn('GDAL GDAL ', record['error'])
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),before)

    def test_external_band_mask_stops_for_all_prepare_and_priority_modes(self):
        for nodata, override in ((-9999,None),(-8888,-9999),(None,-9999)):
            path=self.source(f'band-{nodata}',band_nodata=nodata,external=True,per_band=True)
            inputs=(path,Path(str(path)+'.msk'))
            hashes=[hashlib.sha256(item.read_bytes()).digest() for item in inputs]
            for normalize in (False,True):
                for mode in ('first','last','auto'):
                    for skip in (False,True):
                        with self.subTest(nodata=nodata,normalize=normalize,mode=mode,skip=skip):
                            record=self.execute([path],normalize_rasters=normalize,merge_priority=mode,
                                                skip_invalid_rasters=skip,source_nodata=override,cell_size=10 if normalize else 1)
                            entry=record['failure_detail'][0]
                            self.assertEqual((entry['role'],entry['count']),('input_mask_revival',1))
                            self.assertEqual(entry['count_kind'],'potential_input_risk_cells')
                            out=self.root/f'out{self.serial}'
                            reports=list((out/'work').rglob('input_report.json'))
                            self.assertEqual(len(reports),1)
                            report=json.loads(reports[0].read_text(encoding='utf-8'))
                            self.assertEqual(report['status'],'failed')
                            self.assertEqual(report['failure_detail'],record['failure_detail'])
                            self.assertEqual([hashlib.sha256(item.read_bytes()).digest() for item in inputs],hashes)

    def test_explicit_mask_flags_exclude_derived_and_alpha_masks(self):
        self.assertTrue(_is_explicit_mask(0,gdal))
        self.assertTrue(_is_explicit_mask(gdal.GMF_PER_DATASET,gdal))
        for flags in (gdal.GMF_ALL_VALID,gdal.GMF_NODATA,gdal.GMF_ALPHA,
                      gdal.GMF_ALPHA|gdal.GMF_PER_DATASET):
            with self.subTest(flags=flags):
                self.assertFalse(_is_explicit_mask(flags,gdal))

    def test_normal_external_band_mask_keeps_valid_values(self):
        path=self.source('valid-band',external=True,per_band=True,masked=False)
        for normalize in (False,True):
            with self.subTest(normalize=normalize):
                record=self.execute([path],expect_stop=False,normalize_rasters=normalize)
                raster=gdal.Open(record['merged_dem'])
                self.assertEqual(raster.ReadAsArray()[5,3],100)

    def test_diagnostic_write_failure_preserves_passthrough_stop(self):
        path=self.source('locked-report',external=True,per_band=True)
        out=self.root/'locked-report-out'
        feedback=Mock()
        feedback.isCanceled.return_value=False
        from dem_map_sheets.engine import diagnostic_save

        config={**DEFAULTS,'input_type':'raster','inputs':[str(path)],'target_crs':'EPSG:6677',
                'cell_size':1,'normalize_rasters':False}
        with patch.object(diagnostic_save.os, 'fsync', side_effect=PermissionError('input report denied')):
            with self.assertRaises(NoDataCollisionError) as caught:
                run(config,out,gdal,osr,feedback)
        record=json.loads((out/'run.json').read_text(encoding='utf-8'))
        self.assertEqual(record['failure_detail'],caught.exception.detail)
        self.assertEqual(record['status'],'failed')
        self.assertFalse((out/'02_merged_dem.tif').exists())
        self.assertTrue(any('input report denied' in call.args[0] for call in feedback.pushWarning.call_args_list))
        self.assertEqual(list((out / 'work').iterdir()), [])

    def test_failed_terminal_diagnostic_does_not_replace_original_exception(self):
        from dem_map_sheets.engine import input_sources
        original_save = input_sources.save_snapshot
        path = self.source('terminal-report')
        out = self.root / 'terminal-report-out'
        feedback = Mock()
        feedback.isCanceled.return_value = False

        def deny_terminal(directory, identity, report):
            if report['status'] == 'failed':
                raise PermissionError('terminal report denied')
            original_save(directory, identity, report)

        config = {**DEFAULTS, 'input_type': 'raster', 'inputs': [str(path)],
                  'target_crs': 'EPSG:6677', 'cell_size': 1, 'normalize_rasters': True}
        with patch.object(input_sources, 'save_snapshot', deny_terminal), patch.object(
                input_sources, 'normalize', side_effect=RuntimeError('original raster error')):
            with self.assertRaisesRegex(ValueError, 'original raster error'):
                run(config, out, gdal, osr, feedback)
        report = json.loads((out / 'work' / 'input_report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['status'], 'running')
        self.assertTrue(any('terminal report denied' in call.args[0]
                            for call in feedback.pushWarning.call_args_list))


    def test_declared_nodata_headline_has_priority_across_inputs(self):
        revival=self.source('revival-first',external=True,per_band=True)
        declared=self.source('declared-second',value=-9999.001,masked=False)
        for inputs in ([revival,declared],[declared,revival]):
            for mode in ('first','last'):
                with self.subTest(inputs=inputs,mode=mode):
                    record=self.execute(inputs,merge_priority=mode)
                    self.assertEqual({entry['role'] for entry in record['failure_detail']},
                                     {'input_mask_revival','input_declared'})
                    self.assertTrue(record['error'].startswith(f'入力「{declared}」'))

    def test_override_without_band_declaration_and_different_band_value(self):
        for nodata in (None,-8888):
            with self.subTest(nodata=nodata):
                path=self.source(f'override{nodata}',band_nodata=nodata)
                record=self.execute([path],source_nodata=-9999)
                entry=record['failure_detail'][0]
                self.assertEqual(entry['role'],'input_mask_revival')
                self.assertEqual(entry['effective_source_nodata_origin'],'override')
                self.assertEqual(entry['band_declared_nodata'],nodata)

    def test_priority_cannot_hide_input_risk(self):
        clean=make_geotiff(self.root/'clean.tif',np.full((20,20),200,dtype='float32'),
                           gt=(1000,1,0,2020,0,-1),nodata=-9999)
        bad=self.source('bad')
        for mode in ('first','last','auto'):
            with self.subTest(mode=mode):
                record=self.execute([clean,bad],merge_priority=mode)
                self.assertTrue(any(e['role']=='input_mask_revival' for e in record['failure_detail']))

    def test_one_masked_cell_is_not_double_counted_as_output_collision(self):
        path=self.source('same',value=-32768)
        record=self.execute([path])
        self.assertEqual([(e['role'],e['count']) for e in record['failure_detail']],
                         [('input_mask_revival',1)])

    def test_numeric_validity_uses_actual_gdal_mask(self):
        for value in (-9999.004,-9999.008):
            path=self.source(f'near{abs(value)}',value=value)
            ds=gdal.Open(str(path));band=ds.GetRasterBand(1)
            # A separate numeric-only GDAL band is the oracle for the active version.
            probe=gdal.GetDriverByName('MEM').Create('',1,1,1,gdal.GDT_Float32)
            pb=probe.GetRasterBand(1);pb.SetNoDataValue(-9999)
            pb.WriteArray(np.array([[value]],dtype='float32'))
            numeric_valid=bool(pb.GetMaskBand().ReadAsArray()[0,0])
            ds=None;probe=None
            if numeric_valid:
                self.assertEqual(self.execute([path])['failure_detail'][0]['role'],
                                 'input_mask_revival')
            else:
                self.execute([path],expect_stop=False)

    def test_valid_mask_and_no_effective_nodata_are_not_new_stops(self):
        valid=self.source('valid',masked=False)
        self.execute([valid],expect_stop=False)
        absent=self.source('absent',band_nodata=None)
        # Existing no-definition behavior is outside the new detector.
        with self.assertRaises(ValueError):
            self.execute([absent],expect_stop=False)

    def test_unverifiable_mask_stops_even_when_skip_is_enabled(self):
        path=self.source('unverifiable')
        for normalize in (True,False):
            with self.subTest(normalize=normalize):
                with patch('dem_map_sheets.engine.input_sources._scan_explicit_mask_revival',
                           side_effect=RuntimeError('probe failure')):
                    record=self.execute([path],normalize_rasters=normalize,
                                        skip_invalid_rasters=True)
                self.assertEqual(record['failure_detail'][0]['role'],'input_mask_revival')
                self.assertEqual(record['failure_detail'][0]['count_kind'],
                                 'undetermined_input_risk_cells')
                report_path=self.root/f'out{self.serial}'/'work'/'input_report.json'
                report=json.loads(report_path.read_text(encoding='utf-8'))
                self.assertEqual(report['failure_detail'],record['failure_detail'])


if __name__=='__main__':unittest.main()
