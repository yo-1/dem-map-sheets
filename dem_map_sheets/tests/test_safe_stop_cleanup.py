"""Run-owned DEM cleanup on typed safety stops; no QGIS Desktop required."""
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from osgeo import gdal, osr
from dem_map_sheets.engine import dem_pipeline as dp
from dem_map_sheets.engine.input_sources import NoDataCollisionError


class Feedback:
    def isCanceled(self):
        return True


class ActiveFeedback(Feedback):
    def isCanceled(self):
        return False
    def setProgress(self,value):
        pass


class SafeStopCleanupTests(unittest.TestCase):
    def test_run_removes_previous_dem_on_later_collision_regardless_of_keep_work(self):
        for keep in (False,True):
            with self.subTest(keep_work=keep),tempfile.TemporaryDirectory() as root:
                out=Path(root)/'out'
                (Path(root)/'a.tif').write_bytes(b'fixture')
                cfg={'input_type':'raster','inputs':[str(Path(root)/'a.tif')],
                     'target_crs':'EPSG:6677','cell_size':1,'merge_priority':'first',
                     'keep_work':keep}
                def materialize(path,dest,*args,**kwargs):
                    if path=='second':
                        exc=NoDataCollisionError('collision')
                        exc.detail={'role':'input_declared'}
                        raise exc
                    Path(dest).write_bytes(b'dem')
                    return str(dest)
                with mock.patch.object(dp,'prepare_inputs',return_value=({'inputs':['first','second']},{})),mock.patch.object(dp,'materialize_geotiff',side_effect=materialize):
                    with self.assertRaisesRegex(NoDataCollisionError,'collision'):
                        dp.run(cfg,out,gdal,osr,ActiveFeedback())
                record=json.loads((out/'run.json').read_text())
                self.assertEqual(record['status'],'failed')
                self.assertEqual(record['safe_stop_cleanup']['status'],'completed')
                self.assertFalse((out/'01_source_dem'/'dem_00001.tif').exists())
                self.assertEqual(record['outputs_present'],[])

    def test_run_warns_of_retained_product_and_preserves_collision(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / 'out'
            source = Path(root) / 'input.tif'
            source.write_bytes(b'fixture')
            config = {'input_type': 'raster', 'inputs': [str(source)],
                      'target_crs': 'EPSG:6677', 'cell_size': 1, 'merge_priority': 'first'}
            feedback = ActiveFeedback()
            feedback.pushWarning = mock.Mock()
            collision = NoDataCollisionError('original collision')
            collision.detail = {'role': 'output'}

            def materialize(path, dest, *args, **kwargs):
                if path == 'second':
                    raise collision
                Path(dest).write_bytes(b'dem')
                return str(dest)

            with mock.patch.object(dp, 'prepare_inputs', return_value=(
                    {'inputs': ['first', 'second']}, {})), mock.patch.object(
                    dp, 'materialize_geotiff', side_effect=materialize), mock.patch.object(
                    dp, '_remove_verified_product', side_effect=PermissionError('locked')):
                with self.assertRaises(NoDataCollisionError) as caught:
                    dp.run(config, out, gdal, osr, feedback)

            self.assertIs(caught.exception, collision)
            feedback.pushWarning.assert_called_once()
            message = feedback.pushWarning.call_args.args[0]
            self.assertIn('01_source_dem/dem_00001.tif: locked', message)
            record = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            self.assertEqual(record['status'], 'failed')
            self.assertEqual(record['failure_detail'], collision.detail)
            self.assertEqual(record['safe_stop_cleanup']['remaining'], [
                {'path': '01_source_dem/dem_00001.tif', 'reason': 'locked'}
            ])
            self.assertEqual((out / '01_source_dem' / 'dem_00001.tif').read_bytes(), b'dem')

    def _owned(self, root):
        out=Path(root)/'out';out.mkdir()
        source=out/'01_source_dem';source.mkdir()
        owned={'dirs':{},'files':{},'token':uuid.uuid4().hex,'marker_name':'.dem_run_owner'}
        dp._mark_directory(out,owned);dp._mark_directory(source,owned)
        return out,source,owned

    def test_owned_only_and_empty(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            (source/'dem_00001.tif').write_bytes(b'dem')
            owned['files'][source/'dem_00001.tif']=dp._product_identity(source/'dem_00001.tif')
            (source/'unregistered.tif').write_bytes(b'keep')
            result=dp._cleanup_safe_stop(out,owned)
            self.assertFalse((source/'dem_00001.tif').exists())
            self.assertTrue((source/'unregistered.tif').exists())
            self.assertEqual(result['status'],'failed')
            self.assertEqual(result['remaining'][0]['reason'],'not registered')
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            self.assertEqual(dp._cleanup_safe_stop(out,owned)['status'],'empty')

    def test_auto_removes_registered_sheet_and_merged_dem(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            sheet=out/'02_merged_sheets';sheet.mkdir()
            dp._mark_directory(sheet,owned)
            product=sheet/'sheet.tif';product.write_bytes(b'sheet')
            merged=out/'02_merged_dem.tif';merged.write_bytes(b'merged')
            owned['files'].update({product:dp._product_identity(product),merged:dp._product_identity(merged)})
            result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'completed')
            self.assertEqual(set(result['removed']),{'02_merged_sheets/sheet.tif',
                                                       '02_merged_dem.tif'})
            self.assertFalse(product.exists())
            self.assertFalse(merged.exists())

    def test_link_and_replaced_directory_are_not_traversed(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            external=Path(root)/'external.tif';external.write_bytes(b'keep')
            (source/'dem_00001.tif').write_bytes(b'original')
            owned['files'][source/'dem_00001.tif']=dp._product_identity(source/'dem_00001.tif')
            (source/'dem_00001.tif').unlink()
            (source/'dem_00001.tif').symlink_to(external)
            result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(external.read_bytes(),b'keep')
            (source/'dem_00001.tif').unlink()
            source.rename(out/'replaced_source_dem')
            source.mkdir()
            (source/'dem_00001.tif').write_bytes(b'keep')
            result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            self.assertTrue((source/'dem_00001.tif').exists())

    def test_replaced_regular_file_is_retained(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            dest=source/'dem_00001.tif';dest.write_bytes(b'generated')
            owned['files'][dest]=dp._product_identity(dest)
            dest.rename(source/'original_dem.tif')
            dest.write_bytes(b'external')
            result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(dest.read_bytes(),b'external')
            self.assertIn({'path':'01_source_dem/dem_00001.tif','reason':'generated file was replaced'},result['remaining'])

    def test_unlink_failure_preserves_original_and_records_residual(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            dest=source/'dem_00001.tif';dest.write_bytes(b'dem')
            owned['files'][dest]=dp._product_identity(dest)
            original=Path.unlink
            def blocked(path,*args,**kwargs):
                if path.parent==source and path.name.startswith('.safe_stop_'):raise PermissionError('locked')
                return original(path,*args,**kwargs)
            with mock.patch.object(Path,'unlink',blocked):
                result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            self.assertTrue(result['remaining'][0]['path'].startswith('01_source_dem/.safe_stop_'))
            self.assertTrue((out/result['remaining'][0]['path']).exists())
            work=out/'work';work.mkdir()
            exc=NoDataCollisionError('original collision')
            exc.detail={'role':'input_declared'}
            dp._record_failure(out,work,{'keep_work':True},exc,Feedback(),cleanup=result)
            record=json.loads((out/'run.json').read_text())
            self.assertEqual(record['status'],'failed')
            self.assertEqual(record['failure_detail']['role'],'input_declared')
            self.assertEqual(record['safe_stop_cleanup'],result)

    def test_root_replacement_does_not_write_or_prune_external(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            out.rename(Path(root)/'original')
            out.mkdir();(out/'work').mkdir();(out/'work'/'diagnostic.txt').write_text('external')
            exc=NoDataCollisionError('collision')
            result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            dp._record_failure(out,out/'work',{},exc,Feedback(),cleanup=result,owned=owned)
            self.assertFalse((out/'run.json').exists())
            self.assertEqual((out/'work'/'diagnostic.txt').read_text(),'external')

    def test_disappeared_or_linked_source_preserves_original_collision(self):
        cfg={'input_type':'raster','inputs':['unused.tif'],'target_crs':'EPSG:6677',
             'cell_size':1,'merge_priority':'first','keep_work':True}
        for mode in ('missing','link'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as root:
                out=Path(root)/'out';external=Path(root)/'external';external.mkdir()
                (Path(root)/'unused.tif').write_bytes(b'fixture')
                cfg['inputs']=[str(Path(root)/'unused.tif')]
                exc=NoDataCollisionError('original collision')
                exc.detail={'role':'input_mask'}
                def collision(*args):
                    source=out/'01_source_dem'
                    (source/'.dem_run_owner').unlink()
                    source.rmdir()
                    if mode=='link':source.symlink_to(external,target_is_directory=True)
                    raise exc
                with mock.patch.object(dp,'prepare_inputs',side_effect=collision):
                    with self.assertRaises(NoDataCollisionError) as caught:
                        dp.run(cfg.copy(),out,gdal,osr,ActiveFeedback())
                self.assertIs(caught.exception,exc)
                record=json.loads((out/'run.json').read_text())
                self.assertEqual(record['failure_detail']['role'],'input_mask')
                self.assertEqual(record['safe_stop_cleanup']['status'],'failed')
                self.assertFalse((external/'run.json').exists())

    def test_reused_inode_metadata_does_not_authorize_deletion(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            dest=source/'dem_00001.tif';dest.write_bytes(b'original')
            old=dp._product_identity(dest)
            owned['files'][dest]=old[:2]+(old[2]-1,)+old[3:]
            result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(dest.read_bytes(),b'original')

    def test_swap_between_check_and_rename_retains_substitute(self):
        with tempfile.TemporaryDirectory() as root:
            out,source,owned=self._owned(root)
            dest=source/'dem_00001.tif';dest.write_bytes(b'original')
            owned['files'][dest]=dp._product_identity(dest)
            replace=os.replace
            def swap(src,dst):
                if Path(src)==dest:
                    dest.rename(source/'original.tif')
                    dest.write_bytes(b'external')
                return replace(src,dst)
            with mock.patch.object(dp.os,'replace',side_effect=swap):
                result=dp._cleanup_safe_stop(out,owned)
            self.assertEqual(result['status'],'failed')
            self.assertEqual(dest.read_bytes(),b'external')
