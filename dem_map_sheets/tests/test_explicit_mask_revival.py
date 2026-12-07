"""Issue #42: explicit-mask holes must not silently become elevations."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parent))
from input_fixtures import have_gdal, make_geotiff  # noqa: E402

HAVE_GDAL=have_gdal()
if HAVE_GDAL:
    from osgeo import gdal,osr
    from dem_map_sheets.engine.dem_pipeline import run
    from dem_map_sheets.engine.input_sources import DEFAULTS,NoDataCollisionError


@unittest.skipUnless(HAVE_GDAL,'GDAL unavailable')
class ExplicitMaskRevival(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gdal.UseExceptions();osr.UseExceptions()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.serial=0

    def source(self, name='source', *, value=100, band_nodata=-9999, external=False,
               masked=True):
        a=np.full((20,20),100,dtype='float32');a[5,3]=value
        path=make_geotiff(self.root/f'{name}.tif',a,nodata=band_nodata,
                          gt=(1000,1,0,2020,0,-1))
        ds=gdal.Open(str(path),gdal.GA_Update)
        band=ds.GetRasterBand(1)
        previous=gdal.GetConfigOption('GDAL_TIFF_INTERNAL_MASK')
        gdal.SetConfigOption('GDAL_TIFF_INTERNAL_MASK','NO' if external else 'YES')
        try:band.CreateMaskBand(gdal.GMF_PER_DATASET)
        finally:gdal.SetConfigOption('GDAL_TIFF_INTERNAL_MASK',previous)
        mask=np.full((20,20),255,dtype='uint8')
        if masked:mask[5,3]=0
        band.GetMaskBand().WriteArray(mask);ds.FlushCache();ds=None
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
            record=json.loads((out/'run.json').read_text())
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
                    self.assertTrue(entry['gdal_version'])
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),before)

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


if __name__=='__main__':unittest.main()
