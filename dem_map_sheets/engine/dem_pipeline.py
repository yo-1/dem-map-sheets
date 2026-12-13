"""DEM normalization, metadata-aware overlap selection and merge pipeline. GPL-3.0-only."""
from pathlib import Path
import csv
import json
import math
import os
import shutil
import stat
import sys
import uuid
import numpy as np
from .input_sources import DEFAULTS as INPUT_DEFAULTS, DEFAULT_OUTPUT_NODATA, NoDataCollisionError, add_collision_detail, collision_cells, collision_entry, NoUsableInputError, _invalid_raster_reason, _warn_collision_action, crs_of, discover, nodata_collision_error, nodata_collision_mode_of, output_nodata_of, prepare_inputs, proj_epsg_version, validate_input
from .map_sheets import intersecting_sheets, dimensions
from .run_record import finalize_run_record
from .run_manifest import failure_code, publish_manifest
from .progress import warn_processing as _warn_processing
from .provenance import build_failure_provenance, build_success_provenance


def _identity(path):
    info=os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or (os.name=='nt' and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Run output directory is not an ordinary directory')
    return info.st_dev,info.st_ino


def _product_identity(path):
    info=os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or (os.name=='nt' and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('not an ordinary file')
    return info.st_dev,info.st_ino,info.st_ctime_ns,info.st_mtime_ns,info.st_size


def _owned_directory(path,owned):
    try:
        if _identity(path)!=owned['dirs'][path]:return False
        marker=path/owned['marker_name']
        return marker.read_text(encoding='ascii')==owned['token'] and not marker.is_symlink()
    except (OSError,ValueError,UnicodeError,KeyError):return False


def _mark_directory(path,owned):
    owned['dirs'][path]=_identity(path)
    (path/owned['marker_name']).write_text(owned['token'],encoding='ascii')


def _remove_owned_markers(owned):
    for directory in owned['dirs']:
        try:
            if _owned_directory(directory,owned):
                (directory/owned['marker_name']).unlink()
        except (OSError,ValueError):pass


def _remove_verified_product(path,expected):
    """Move to a private sibling first; never delete a substituted file."""
    quarantine=path.with_name('.safe_stop_'+uuid.uuid4().hex)
    os.replace(path,quarantine)
    try:
        moved=_product_identity(quarantine)
        if (moved[0],moved[1],moved[3],moved[4])!=(expected[0],expected[1],expected[3],expected[4]):
            try:
                if not os.path.lexists(path):os.replace(quarantine,path)
            except OSError:pass
            raise OSError('generated file was replaced; retained at '+str(quarantine.name if quarantine.exists() else path.name))
        quarantine.unlink()
    except OSError as exc:
        # Report the actual surviving name after a failed quarantine unlink.
        exc.residual_path=quarantine if os.path.lexists(quarantine) else path
        raise


def _cleanup_safe_stop(out,owned):
    """Remove only generated DEMs in directories created by this run.

    Never traverse a link/reparse point or an unexpected directory. A failed
    deletion is recorded without replacing the original NoData exception.
    """
    result={'status':'completed','removed':[],'remaining':[]}
    out=Path(out)
    try:
        if not _owned_directory(out,owned):
            raise OSError('run output directory was replaced')
    except (OSError,ValueError) as exc:
        return {'status':'failed','removed':[],'remaining':[{'path':'.','reason':str(exc)}]}
    for directory in sorted(owned['dirs'],key=lambda p:len(p.parts),reverse=True):
        if directory==out:continue
        rel=directory.relative_to(out).as_posix()
        try:
            if not _owned_directory(directory,owned):
                raise OSError('generated directory was replaced')
            # os.scandir does not follow links; only explicitly named products
            # may be removed. Unknown entries remain for investigation.
            with os.scandir(directory) as entries:
                names=[entry.name for entry in entries]
            for name in names:
                path=directory/name
                if name==owned['marker_name']:continue
                if path not in owned['files']:
                    result['remaining'].append({'path':path.relative_to(out).as_posix(),'reason':'not registered'})
                    continue
                try:
                    if _product_identity(path)!=owned['files'][path]:
                        raise OSError('generated file was replaced')
                    _remove_verified_product(path,owned['files'][path])
                    result['removed'].append(path.relative_to(out).as_posix())
                except OSError as exc:
                    result['remaining'].append({'path':getattr(exc,'residual_path',path).relative_to(out).as_posix(),'reason':str(exc)})
        except (OSError,ValueError) as exc:
            result['remaining'].append({'path':rel,'reason':str(exc)})
    merged=out/'02_merged_dem.tif'
    if merged in owned['files']:
        try:
            if _product_identity(merged)!=owned['files'][merged]:
                raise OSError('generated file was replaced')
            _remove_verified_product(merged,owned['files'][merged]);result['removed'].append(merged.name)
        except FileNotFoundError:pass
        except OSError as exc:result['remaining'].append({'path':getattr(exc,'residual_path',merged).relative_to(out).as_posix(),'reason':str(exc)})
    if result['remaining']:result['status']='failed'
    elif not result['removed']:result['status']='empty'
    return result


def _has_valid_cells(path,gdal):
    """True when the raster holds at least one finite, non-NoData cell.

    Scans in row blocks and stops at the first valid cell, so the
    common case costs one block read; only a genuinely empty output
    is read in full.
    """
    ds=gdal.Open(str(path))
    if ds is None:return False
    band=ds.GetRasterBand(1);nodata=band.GetNoDataValue()
    try:
        for y in range(0,band.YSize,512):
            block=band.ReadAsArray(0,y,band.XSize,min(512,band.YSize-y))
            valid=np.isfinite(block)
            if nodata is not None:valid&=block!=nodata
            if valid.any():return True
        return False
    finally:
        ds=None


def gtiff_options():
    return ['TILED=YES','COMPRESS=DEFLATE','PREDICTOR=3','BIGTIFF=IF_SAFER']


def materialize_geotiff(source,dest,gdal,output_nodata=DEFAULT_OUTPUT_NODATA,notes=None,collision_mode='stop'):
    # Write to a temporary sibling and rename, so a failure can never
    # leave a partial file at the final path (deliverable protection:
    # every output file is complete-or-absent).
    output_nodata=float(output_nodata)
    # Capture the source's own NoData definitions before Translate
    # overwrites them; if the source cannot be inspected at all,
    # Translate fails with the real error just below, exactly as it
    # did before the value rewrite existed.
    src_nodatas=None
    try:
        src=gdal.Open(str(source))
        if src is not None:
            src_nodatas=[src.GetRasterBand(i+1).GetNoDataValue() for i in range(src.RasterCount)]
    except Exception:
        src_nodatas=None
    src=None
    dest=Path(dest);tmp=dest.with_name(dest.name+'.part')
    try:
        ds=gdal.Translate(str(tmp),str(source),format='GTiff',outputType=gdal.GDT_Float32,
            noData=output_nodata,creationOptions=gtiff_options())
        if ds is None: raise RuntimeError('GeoTIFF creation failed: '+str(dest))
        ds.FlushCache();ds=None
        # Translate rewrites only the NoData *metadata*: the cells
        # still carry the source's missing value, which downstream
        # would read as valid elevations (audit P2). Rewrite the
        # values themselves - cells missing under the source's own
        # definition, and non-finite cells (NaN/inf are not
        # elevations), become output_nodata. Array rewriting is used
        # because Translate alone cannot remap values.
        upd=gdal.Open(str(tmp),gdal.GA_Update)
        if upd is None: raise RuntimeError('GeoTIFF creation failed: '+str(dest))
        collisions=0;scan_detail={};geotransform=upd.GetGeoTransform()
        for band_index in range(1,upd.RasterCount+1):
            band=upd.GetRasterBand(band_index)
            src_nodata=src_nodatas[band_index-1] if src_nodatas is not None else None
            for y in range(0,band.YSize,512):
                block=band.ReadAsArray(0,y,band.XSize,min(512,band.YSize-y))
                if block is None: raise RuntimeError('GeoTIFF creation failed: '+str(dest))
                finite=np.isfinite(block)
                # Missing = exactly the source's own NoData value (the
                # normalized inputs carry exactly output_nodata there) or
                # non-finite. A cell merely NEAR it is valid data and, when
                # near the output NoData, a collision (counted below).
                if src_nodata is not None and math.isfinite(src_nodata):
                    missing=~finite|(block==src_nodata)
                else:
                    missing=~finite
                # Valid cells equal to - or inside GDAL's NoData
                # tolerance of - output_nodata cannot be told apart from
                # missing ones once the band NoData is set; count and
                # locate them so the run can stop instead of silently
                # reclassifying them (below).
                hits=collision_cells(block,finite&~missing,None,output_nodata)
                n=int(hits.sum());collisions+=n
                if n:add_collision_detail(scan_detail,hits,y,block,geotransform)
                if missing.any():
                    block=np.where(missing,output_nodata,block).astype('float32')
                    if band.WriteArray(block,0,y)!=0:
                        raise RuntimeError('GeoTIFF creation failed: '+str(dest))
            band.SetNoDataValue(output_nodata)
        upd.FlushCache();upd=None
        entry=collision_entry(source,'materialize',output_nodata,collisions,scan_detail) if collisions else None
        if notes is not None and collisions:
            notes.append(entry)
        if collisions and collision_mode=='overwrite':
            # Issue #67 (案A): the operator chose to continue; the
            # colliding cells keep the output NoData value and are
            # read back as missing. The entry above stays in notes
            # so the run records exactly what was overwritten.
            pass
        elif collisions:
            # Issue #8 independent audit (2026-11-11): in stop mode
            # never publish a file whose valid cells the new NoData
            # metadata would reclassify as missing. In skip mode the
            # caller catches this and drops the input (案B). Raising
            # routes through the
            # except below, which removes the temporary file, so the
            # destination is never created.
            raise nodata_collision_error(source,output_nodata,collisions,[entry])
        os.replace(tmp,dest)
    except BaseException:
        try:tmp.unlink()
        except OSError:pass
        raise
    return str(dest)


def prune_work_after_failure(work,keep_suffixes=('.log','.stderr','.stdout','.json','.txt')):
    """Delete bulky intermediates under work after a failure, keeping
    diagnostic files (PDAL/GDAL logs, stderr captures, JSON records,
    version text). Returns (removed_bytes, retained_bytes). Never
    raises: pruning must not mask the original failure."""
    work=Path(work);removed=0;retained=0
    if not work.is_dir():return removed,retained
    entries=sorted(work.rglob('*'),key=lambda p:len(p.parts),reverse=True)
    for path in entries:
        try:
            if path.is_dir() and not path.is_symlink():
                try:path.rmdir()
                except OSError:pass
                continue
            size=path.stat().st_size
            if path.name.endswith(keep_suffixes):retained+=size
            else:path.unlink();removed+=size
        except OSError:pass
    return removed,retained


def _record_failure(out,work,config,exc,feedback,inputs=None,gdal=None,osr=None,cleanup=None,owned=None):
    """Prune the failed run's work directory (unless keep_work) and
    record the failure in run.json. Never raises."""
    try:
        if owned is not None and not _owned_directory(Path(out),owned):
            _warn_processing(feedback, '失敗記録を run.json へ保存できませんでした: 結果フォルダーの所有を確認できません')
            return
        if owned is not None:_remove_owned_markers(owned)
        keep=bool(config.get('keep_work',False))
        removed=None;retained=None
        if keep:
            retained_mode='all'
            retained=sum(f.stat().st_size for f in Path(work).rglob('*')
                         if f.is_file()) if Path(work).is_dir() else 0
            removed=0
        elif Path(work).is_dir():
            removed,retained=prune_work_after_failure(work)
            retained_mode='diagnostics_only'
        else:
            retained_mode='none'
        # Inventory what the failed run leaves outside work/ (r4 O-1):
        # the per-source GeoTIFFs in 01_source_dem are large, so
        # run.json records exactly which files remain and their sizes.
        # They are kept deliberately: the run directory is created
        # fresh for every run (never a pre-existing deliverable
        # location), a completed per-source DEM is a valid product,
        # and materialize/merge now guarantee complete-or-absent, so
        # nothing partial masquerades as a deliverable.
        try:
            outputs_present=[]
            def visit(directory):
                with os.scandir(directory) as entries:
                    for entry in entries:
                        info=entry.stat(follow_symlinks=False)
                        rel=Path(entry.path).relative_to(out)
                        if os.name=='nt' and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:continue
                        if stat.S_ISDIR(info.st_mode):
                            if rel.parts[0]!='work':visit(entry.path)
                        elif stat.S_ISREG(info.st_mode) and rel.parts[0]!='work' and entry.name not in ('run.json',owned['marker_name'] if owned else ''):
                            outputs_present.append({'path':rel.as_posix(),'bytes':info.st_size})
            visit(out)
            outputs_present.sort(key=lambda item:item['path'])
        except OSError:
            outputs_present='unknown'
        record={'status':'cancelled' if (feedback is not None and feedback.isCanceled() and not isinstance(exc,NoDataCollisionError)) else 'failed',
            'error':str(exc),'merge_priority':config.get('merge_priority','last'),
            'nodata_collision_mode':config.get('nodata_collision_mode','stop'),
            'work_dir':str(work),'work_retained':retained_mode,
            'work_removed_bytes':removed,'work_retained_bytes':retained,
            'outputs_present':outputs_present}
        # Structured cause for failures that carry one (e.g. NoData point
        # collisions: input, colliding value, role, point count), so the
        # record does not depend on parsing the message text.
        detail=getattr(exc,'detail',None)
        if detail is not None:record['failure_detail']=detail
        if cleanup is not None:
            record['safe_stop_cleanup']=cleanup
        try:record['provenance']=build_failure_provenance(config,out,inputs,gdal,osr)
        except Exception:pass  # nosec B110: 来歴の失敗で失敗記録そのものを損なわない（ベストエフォート）
        (Path(out)/'run.json').write_text(json.dumps(finalize_run_record(record),ensure_ascii=False,indent=2),encoding='utf-8')
        if not config.get('_defer_shared_manifest'):
            publish_manifest(out, config.get('_result_dir_identity'), record,
                             failure_code(record['status'], exc),
                             warn=lambda message: _warn_processing(feedback, message))
    except Exception as record_exc:
        # Recording must never mask the original error; leave a
        # trace on stderr and let the original exception propagate.
        _warn_processing(feedback, f'失敗記録を run.json へ保存できませんでした: {record_exc}')


def merge_geotiffs(inputs,dest,gdal,first_wins=False,output_bounds=None,width=None,height=None,
                   output_nodata=DEFAULT_OUTPUT_NODATA):
    output_nodata=float(output_nodata)
    ordered=list(reversed(inputs)) if first_wins else list(inputs)
    vrt_path=Path(dest).with_suffix('.vrt')
    try:
        vrt=gdal.BuildVRT(str(vrt_path),ordered,srcNodata=output_nodata,VRTNodata=output_nodata,
                          resolution='highest',strict=True)
        if vrt is None: raise RuntimeError('DEM mosaic VRT creation failed')
        vrt.FlushCache();vrt=None
        if output_bounds is not None:
            # Translate outputBounds assigns georeferencing; Warp actually clips.
            ds=gdal.Warp(str(dest),str(vrt_path),format='GTiff',outputType=gdal.GDT_Float32,
                dstNodata=output_nodata,creationOptions=gtiff_options(),outputBounds=output_bounds,
                width=width,height=height,resampleAlg='near',errorThreshold=0)
        else:
            ds=gdal.Translate(str(dest),str(vrt_path),format='GTiff',outputType=gdal.GDT_Float32,
                noData=output_nodata,creationOptions=gtiff_options())
        if ds is None: raise RuntimeError('GeoTIFF creation failed: '+str(dest))
        ds.FlushCache();ds=None
        return str(dest)
    except BaseException:
        # Do not leave a partial mosaic behind on failure (M-1/R-10).
        Path(dest).unlink(missing_ok=True)
        raise
    finally:
        vrt_path.unlink(missing_ok=True)

def _finite_number(value,name,positive=False,integer=False):
    if value in (None,''): return None
    try: number=int(value) if integer else float(value)
    except (TypeError,ValueError) as exc: raise ValueError(f'{name} must be numeric') from exc
    if not math.isfinite(float(number)) or (positive and number<=0):
        raise ValueError(f'{name} must be finite'+(' and positive' if positive else ''))
    return number


def normalize_priority_record(record):
    """Normalize one priority-metadata record without guessing missing values."""
    source=str(record.get('source') or record.get('path') or '').strip()
    if not source: raise ValueError('Priority metadata record requires source/path')
    return dict(source=source,
        survey_year=_finite_number(record.get('survey_year'), 'survey_year', integer=True),
        accuracy_m=_finite_number(record.get('accuracy_m'), 'accuracy_m', positive=True),
        ground_density=_finite_number(record.get('ground_density'), 'ground_density', positive=True))


def load_priority_metadata(path):
    """Read optional CSV/JSON source metadata used by automatic overlap selection.

    CSV columns: source,survey_year,accuracy_m,ground_density
    JSON: a list of records, or {"sources": [...]}.
    """
    if not path: return []
    p=Path(path)
    if not p.is_file(): raise ValueError('Priority metadata file not found: '+str(p)+'（優先順位メタデータファイルが見つかりません。パスを確認してください）')
    if p.suffix.lower()=='.json':
        data=json.loads(p.read_text(encoding='utf-8-sig'))
        rows=data.get('sources',[]) if isinstance(data,dict) else data
        if not isinstance(rows,list): raise ValueError('Priority JSON must be a list or {"sources": [...]}')
    elif p.suffix.lower()=='.csv':
        with p.open('r',encoding='utf-8-sig',newline='') as f: rows=list(csv.DictReader(f))
    else: raise ValueError('Priority metadata must be CSV or JSON')
    return [normalize_priority_record(r) for r in rows]


def priority_key(meta,coverage):
    """Lexicographic priority: year desc, accuracy asc, density desc, coverage desc.

    Known values always outrank unknown values at the criterion where they are compared.
    """
    year=meta.get('survey_year');acc=meta.get('accuracy_m');density=meta.get('ground_density')
    return ((year is not None), year if year is not None else -math.inf,
            (acc is not None), -acc if acc is not None else -math.inf,
            (density is not None), density if density is not None else -math.inf,
            float(coverage))


def infer_plane_zone_from_epsg(epsg):
    """Return Japanese plane rectangular zone for JGD2011/JGD2000 EPSG codes."""
    if 6669<=epsg<=6687:return epsg-6668
    if 2443<=epsg<=2461:return epsg-2442
    raise ValueError('Automatic sheet priority requires a JGD2011/JGD2000 plane rectangular CRS (zones I-XIX)')


def _zone_from_dataset(path,gdal,osr):
    ds=gdal.Open(str(path))
    if ds is None: raise ValueError('Cannot open DEM for CRS inspection: '+str(path))
    srs=ds.GetSpatialRef()
    if srs is None: raise ValueError('DEM CRS is missing')
    srs=srs.Clone();srs.AutoIdentifyEPSG()
    code=srs.GetAuthorityCode(None) or srs.GetAuthorityCode('PROJCS')
    ds=None
    if not code: raise ValueError('Could not identify EPSG code of output CRS')
    return infer_plane_zone_from_epsg(int(code))


def _bounds(path,gdal):
    ds=gdal.Open(str(path));gt=ds.GetGeoTransform()
    corners=[(gt[0]+gt[1]*x+gt[2]*y, gt[3]+gt[4]*x+gt[5]*y)
             for x in (0,ds.RasterXSize) for y in (0,ds.RasterYSize)]
    ds=None
    return (min(x for x,y in corners), min(y for x,y in corners),
            max(x for x,y in corners), max(y for x,y in corners))


def _union_bounds(paths,gdal):
    values=[_bounds(p,gdal) for p in paths]
    return (min(b[0] for b in values),min(b[1] for b in values),max(b[2] for b in values),max(b[3] for b in values))


def _group_vrt(paths,path,gdal,output_nodata=DEFAULT_OUTPUT_NODATA):
    vrt=gdal.BuildVRT(str(path),paths,srcNodata=float(output_nodata),VRTNodata=float(output_nodata),resolution='highest',strict=True)
    if vrt is None: raise RuntimeError('Source-group VRT creation failed')
    vrt.FlushCache();vrt=None
    return str(path)


def _coverage_for_sheet(path,sheet,cell,gdal,output_nodata=DEFAULT_OUTPUT_NODATA):
    output_nodata=float(output_nodata)
    width=int(round((sheet.east-sheet.west)/cell));height=int(round((sheet.north-sheet.south)/cell))
    if width<=0 or height<=0: raise ValueError('Invalid sheet/cell dimensions')
    mem=gdal.Warp('',str(path),format='MEM',outputBounds=(sheet.west,sheet.south,sheet.east,sheet.north),
                  width=width,height=height,outputType=gdal.GDT_Float32,dstNodata=output_nodata,
                  resampleAlg='near',errorThreshold=0)
    if mem is None:return 0.0
    a=mem.GetRasterBand(1).ReadAsArray();nd=mem.GetRasterBand(1).GetNoDataValue();mem=None
    if a is None:return 0.0
    valid=np.isfinite(a)&(a!=(nd if nd is not None else output_nodata))
    return float(valid.sum()/valid.size)


def _metadata_lookup(records,sources):
    """Match metadata by normalized full path first, then unique basename."""
    full={}
    for r in records:
        key=os.path.normcase(os.path.abspath(os.path.expanduser(r['source'])))
        if key in full:raise ValueError('Duplicate priority metadata source: '+r['source'])
        full[key]=r
    source_names={}
    for source in sources:
        name=Path(source).name.lower();source_names[name]=source_names.get(name,0)+1
    by_name={}
    for r in records: by_name.setdefault(Path(r['source']).name.lower(),[]).append(r)
    result=[]
    for source in sources:
        key=os.path.normcase(os.path.abspath(os.path.expanduser(source)))
        r=full.get(key)
        if r is None:
            matches=by_name.get(Path(source).name.lower(),[])
            if len(matches)==1 and source_names.get(Path(source).name.lower())==1:r=matches[0]
        result.append(dict(r) if r else dict(source=source,survey_year=None,accuracy_m=None,ground_density=None))
    return result


def _report_year(report):
    years=[]
    def walk(value):
        if isinstance(value,dict):
            for k,v in value.items():
                if k=='survey_year' and v not in (None,''):
                    try: years.append(int(float(v)))
                    except (TypeError,ValueError): pass
                else: walk(v)
        elif isinstance(value,list):
            for v in value:walk(v)
    walk(report)
    # Mixed-year archives cannot be assigned their newest member's year.
    return years[0] if years and len(set(years))==1 else None


def _collect_collisions(node,found=None,seen=None):
    """Every nodata_value_collisions entry recorded anywhere in an
    input report (per-source reports and dropped groups included),
    de-duplicated, for the success manifest (Issue #67)."""
    if found is None:found=[];seen=set()
    if isinstance(node,dict):
        for key,value in node.items():
            if key=='nodata_value_collisions' and isinstance(value,list):
                for entry in value:
                    if not isinstance(entry,dict):continue
                    marker=(str(entry.get('source')),entry.get('stage'),
                            entry.get('role') or 'output',
                            entry.get('nodata_collision_cells',entry.get('count')))
                    if marker not in seen:
                        seen.add(marker);found.append(entry)
            else:
                _collect_collisions(value,found,seen)
    elif isinstance(node,(list,tuple)):
        for item in node:_collect_collisions(item,found,seen)
    return found


def _prepare_source_groups(c,work,source_dir,gdal,osr,feedback=None,owned=None):
    """Normalize each top-level source independently so provenance survives overlap selection."""
    metadata=load_priority_metadata(c.get('priority_metadata',''))
    meta_rows=_metadata_lookup(metadata,c['inputs'])
    collision_mode=nodata_collision_mode_of(c)
    groups=[];dropped=[];counter=0
    for source_index,(source,meta) in enumerate(zip(c['inputs'],meta_rows),1):
        source_work=work/f'source_{source_index:05d}'
        try:
            prepared,report=prepare_inputs({**c,'inputs':[source]},source_work,gdal,osr,feedback)
        except NoUsableInputError as exc:
            # This one source yielded nothing at all. With skipping on,
            # that is a skippable source, not a fatal run: drop it and
            # keep its record (D-2). With skipping off, prepare_inputs
            # raises the specific invalid-input error before this one,
            # so reaching here with skipping off stays fatal.
            # Issue #67: a source dropped by nodata_collision_mode=
            # skip is dropped on that decision alone, independent of
            # skip_invalid_rasters.
            collision_skipped=bool(getattr(exc,'nodata_collision_skipped',False))
            if not collision_skipped and not c.get('skip_invalid_rasters'):
                raise
            record={'source':str(source),'dropped':True,
                    'ignored':[{'path':str(source),'reason':str(exc)}]}
            if collision_skipped:
                record['nodata_collision_skipped_inputs']=getattr(exc,'skipped_inputs',[])
                record['nodata_value_collisions']=getattr(exc,'detail',[])
            dropped.append(record)
            continue
        rasters=[];group_notes=[];group_dropped=False
        for path in prepared['inputs']:
            counter+=1;dest=source_dir/f'dem_{counter:05d}.tif'
            notes_before=len(group_notes)
            try:
                rasters.append(materialize_geotiff(path,dest,gdal,output_nodata_of(c),
                                                   group_notes,collision_mode=collision_mode))
            except NoDataCollisionError as exc:
                if collision_mode!='skip':
                    raise
                # 案B at the materialize enforcement point (passthrough
                # inputs): drop the whole source group and remove the
                # per-source DEMs already written for it.
                _warn_collision_action(feedback,'skip',
                    [{**e,'nodata_collision_cells':e.get('nodata_collision_cells',e.get('count'))}
                     for e in getattr(exc,'detail',[])])
                for written in rasters:
                    Path(written).unlink(missing_ok=True)
                    if owned is not None:owned['files'].pop(Path(written),None)
                dropped.append({'source':str(source),'dropped':True,
                                'ignored':[{'path':str(source),'reason':str(exc)}],
                                'nodata_value_collisions':group_notes})
                group_dropped=True
                break
            if owned is not None:owned['files'][dest]=_product_identity(dest)
            if (collision_mode=='overwrite' and len(group_notes)>notes_before
                    and report.get('mode')=='raster_passthrough'):
                _warn_collision_action(feedback,'overwrite',group_notes[notes_before:])
        if group_dropped:
            continue
        if group_notes:report.setdefault('nodata_value_collisions',[]).extend(group_notes)
        auto_year=_report_year(report)
        if meta['survey_year'] is None and auto_year is not None:meta['survey_year']=auto_year
        # When input is explicitly ground-only point data, raw point count / bounds area is a valid ground density.
        if meta['ground_density'] is None and c['input_type']=='lidar' and c.get('lidar_mode')=='ground_only':
            records=report.get('sources',[]);dens=[]
            for r in records:
                b=r.get('bounds');count=r.get('count')
                if b and count and (b[2]-b[0])>0 and (b[3]-b[1])>0:
                    dens.append(float(count)/((b[2]-b[0])*(b[3]-b[1])))
            target=osr.SpatialReference();target.SetFromUserInput(c['target_crs'])
            if len(dens)==1 and target.IsProjected() and abs(target.GetLinearUnits()-1.0)<1e-9:
                meta['ground_density']=dens[0]
        group_vrt=_group_vrt(rasters,work/f'source_{source_index:05d}.vrt',gdal,output_nodata_of(c))
        groups.append(dict(source=source,rasters=rasters,vrt=group_vrt,metadata=meta,input_report=report))
    if not groups:
        error=NoUsableInputError('使用可能なDEMが見つかりません（No usable DEMs found）: '
            f'{len(dropped)} source(s) skipped as unusable'
            +('（nodata_collision_mode=skip による除外を含みます。'
              '衝突の詳細は run.json の failure_detail を参照してください）'
              if collision_mode=='skip' else ''))
        detail=_collect_collisions(dropped)
        if detail:error.detail=detail
        raise error
    return groups, dropped


def _merge_auto(c,groups,out,gdal,osr,feedback=None,owned=None):
    cell=float(c['cell_size']);all_vrts=[g['vrt'] for g in groups]
    zone=_zone_from_dataset(all_vrts[0],gdal,osr);bounds=_union_bounds(all_vrts,gdal)
    sheet_dir=out/'02_merged_sheets';sheet_dir.mkdir()
    if owned is not None:_mark_directory(sheet_dir,owned)
    width_m,height_m=dimensions(2500);width=int(round(width_m/cell));height=int(round(height_m/cell))
    if abs(width*cell-width_m)>1e-6 or abs(height*cell-height_m)>1e-6:
        raise ValueError('Automatic sheet priority requires cell size to divide 2000 m and 1500 m exactly')
    candidates=list(intersecting_sheets(bounds,zone,2500,c.get('max_priority_sheets',100000)))
    decisions=[];written=[]
    for number,sheet in enumerate(candidates,1):
        if feedback is not None and feedback.isCanceled():raise RuntimeError('Cancelled（処理がキャンセルされました。途中まで生成された出力ファイルは不完全なため、使用しないでください）')
        scored=[]
        for i,g in enumerate(groups):
            coverage=_coverage_for_sheet(g['vrt'],sheet,cell,gdal,output_nodata_of(c))
            if coverage>0:
                scored.append((priority_key(g['metadata'],coverage),i,coverage))
        if not scored:continue
        scored.sort()
        ordered=[groups[i]['vrt'] for _,i,_ in scored]  # low -> high; GDAL VRT last valid pixel wins
        dest=sheet_dir/f'{sheet.code}.tif'
        merge_geotiffs(ordered,dest,gdal,False,(sheet.west,sheet.south,sheet.east,sheet.north),width,height,output_nodata_of(c))
        if owned is not None:owned['files'][dest]=_product_identity(dest)
        written.append(str(dest))
        ranking=[]
        for rank,(_,i,coverage) in enumerate(reversed(scored),1):
            g=groups[i];ranking.append(dict(rank=rank,source=g['source'],survey_year=g['metadata'].get('survey_year'),
                accuracy_m=g['metadata'].get('accuracy_m'),ground_density=g['metadata'].get('ground_density'),
                sheet_coverage=round(coverage,8)))
        decisions.append(dict(sheet_code=sheet.code,selected_source=ranking[0]['source'],ranking=ranking))
        if feedback is not None:
            feedback.pushInfo(f'Priority sheet {sheet.code}: {Path(ranking[0]["source"]).name}')
            feedback.setProgress(min(65,10+55*number/max(1,len(candidates))))
    if not written:raise ValueError('Automatic priority produced no nonempty map sheets（自動優先順位の結果、対象範囲に重なる図郭が1件もありませんでした。入力DEMの範囲と座標系が対象地域に合っているか、優先順位メタデータの対象範囲を確認してください）')
    merged=merge_geotiffs(written,out/'02_merged_dem.tif',gdal,False,output_nodata=output_nodata_of(c))
    if owned is not None:owned['files'][out/'02_merged_dem.tif']=_product_identity(merged)
    return merged,dict(mode='automatic',plane_zone=zone,sheet_level=2500,
        criteria=['survey_year_desc','accuracy_m_asc','ground_density_desc','sheet_coverage_desc'],
        missing_values='known values outrank unknown values at each criterion',sheet_count=len(written),decisions=decisions)


def _source_datum_labels(node,found=None):
    """Original datum/CRS labels declared by the inputs, collected
    from the input report (GSI sources record them as original_srs).
    These are the labels as written in the source data - not names
    derived from the output CRS - so a run can be traced to the
    realization its inputs declared."""
    if found is None:found=set()
    if isinstance(node,dict):
        for key,value in node.items():
            if key=='original_srs' and isinstance(value,str) and value:
                found.add(value)
            else:
                _source_datum_labels(value,found)
    elif isinstance(node,(list,tuple)):
        for item in node:_source_datum_labels(item,found)
    return found


def _path_error(exc,output_dir):
    """Japanese guidance for an OS path failure, or None when the
    error is not a path problem. A Windows long path surfaces as a
    bare '[WinError 3]' with no hint which path failed or what to
    do; the failing path is carried on the exception, so name it,
    say which side it belongs to (under the output dir, or an
    input-side path) and give the remedy. The original error text
    stays in run.json via the failure record."""
    filename=getattr(exc,'filename',None)
    if not filename or getattr(exc,'errno',None) not in (2,3,36,206):
        return None
    path=str(filename)
    # Compare normalized components, not a raw string prefix. This handles
    # relative output directories and avoids treating output2 as output.
    # Two Windows shapes broke this comparison (D-1): an extended-length
    # \\?\ prefix on the failing path, and the failing path being an
    # ANCESTOR of the output dir (creating a long output path fails on
    # an intermediate folder first). Strip the prefix textually, and
    # count both directions of containment as the output side.
    def _clean(value):
        text=str(value)
        if text.startswith('\\\\?\\UNC\\'):
            text='\\\\'+text[8:]
        elif text.startswith('\\\\?\\'):
            text=text[4:]
        return os.path.normcase(os.path.abspath(os.path.normpath(text)))
    try:
        normalized_path = _clean(path)
        normalized_output = _clean(output_dir)
        common = os.path.commonpath((normalized_path, normalized_output))
        side = '出力先' if common in (normalized_output, normalized_path) else '入力側'
    except (ValueError, OSError, TypeError):
        side = '入力側'
    length=f'パスの長さは{len(path)}文字です。' if len(path)>200 else ''
    return (f'ファイルのパスにアクセスできませんでした（{side}）。対象: {path}。'
        f'{length}フォルダーのパスが長すぎるとWindowsでは開けません。'
        '出力先には短いパスのフォルダーを指定し、入力ファイルも短いパスへ置いてください。'
        '対象ファイルが存在することも確認してください。'
        f'（OSエラー{exc.errno}）')


def run(config,output_dir,gdal,osr,feedback=None):
    record, _reference = run_with_publication(config,output_dir,gdal,osr,feedback)
    return record


def run_with_publication(config,output_dir,gdal,osr,feedback=None):
    # Preserve run() callers while exposing a reference for the current invocation.
    try:
        return _run_scoped(config,output_dir,gdal,osr,feedback)
    except OSError as exc:
        message=_path_error(exc,output_dir)
        if message is None:raise
        raise ValueError(message) from exc


def _run_scoped(config,output_dir,gdal,osr,feedback=None):
    # The pipeline relies on GDAL raising exceptions, but enabling
    # them is process-global state (W-13): scope it to this call and
    # restore the caller's setting - QGIS, another plugin, a script -
    # exactly on exit. The restore is a manual flag flip on purpose:
    # GDAL 3.8.4's ExceptionMgr.__exit__ re-raises a still-pending
    # GDAL error (e.g. a failed CRS lookup) and would mask the
    # pipeline's own exception (found by CI).
    get_state=getattr(gdal,'GetUseExceptions',None)
    if get_state is None:
        return _run(config,output_dir,gdal,osr,feedback)
    previous=get_state()
    try:
        if not previous:gdal.UseExceptions()
        return _run(config,output_dir,gdal,osr,feedback)
    finally:
        if not previous:gdal.DontUseExceptions()


def _run(config,output_dir,gdal,osr,feedback=None):
    caller_config=config
    # Whether the grid coordinate reference was chosen by the caller
    # or left to the default must be judged on the raw config, before
    # DEFAULTS fills the key in.
    config={**config,'forest_grid_coordinate_reference_source':
        'explicit' if 'forest_grid_coordinate_reference' in config else 'default'}
    c={**INPUT_DEFAULTS,**config}
    # KD-2: validate_input existed but was never called; configuration
    # inconsistencies now fail here with a clear error, before any
    # directory is created or GDAL is invoked (also covers KD-1).
    for key in ('cell_size','target_crs'):
        if key not in c:
            ja={'cell_size':'セルサイズ','target_crs':'対象CRS'}[key]
            raise ValueError(f'{key} is required（{ja}を指定してください）')
    c.setdefault('max_pixels',25000000)
    c.setdefault('output_nodata',DEFAULT_OUTPUT_NODATA)
    validate_input(c)
    out_nd=output_nodata_of(c)
    # CRS validation depth (r5): reject an unparseable, compound or
    # 3D target CRS here, before any directory or GDAL work, instead
    # of failing midway through PDAL/GDAL processing.
    try:
        crs_of(c['target_crs'],osr)
    except ValueError as exc:
        raise ValueError('Invalid target_crs: '+str(c['target_crs'])
            +'（対象CRSが解釈できません。有効なCRS（例：EPSG:6677）を指定してください）') from exc
    out=Path(output_dir)
    out.mkdir(parents=True,exist_ok=False)
    work=out/'work';source_dir=out/'01_source_dem';source_dir.mkdir()
    owned={'dirs':{},'files':{},'token':uuid.uuid4().hex,'marker_name':'.dem_run_owner'}
    _mark_directory(out,owned);_mark_directory(source_dir,owned)
    caller_config['_result_dir_identity']=config['_result_dir_identity']=owned['dirs'][out]
    c['inputs']=discover(c['inputs'],'',c,feedback)
    mat_notes=[]
    try:
        mode=config.get('merge_priority','last')
        if mode=='auto':
            work.mkdir(parents=True,exist_ok=False)
            groups,dropped=_prepare_source_groups(c,work,source_dir,gdal,osr,feedback,owned)
            materialized=[p for g in groups for p in g['rasters']]
            merged,priority_report=_merge_auto(c,groups,out,gdal,osr,feedback,owned)
            report={'mode':'per_source','sources':[g['input_report'] for g in groups]+dropped}
        else:
            prepared,report=prepare_inputs(c,work,gdal,osr,feedback)
            collision_mode=nodata_collision_mode_of(c)
            materialized=[];mat_notes=[];mat_skipped=[]
            for i,path in enumerate(prepared['inputs'],1):
                if feedback is not None and feedback.isCanceled():raise RuntimeError('Cancelled（処理がキャンセルされました。途中まで生成された出力ファイルは不完全なため、使用しないでください）')
                dest=source_dir/f'dem_{len(materialized)+1:05d}.tif'
                notes_before=len(mat_notes)
                try:
                    materialized.append(materialize_geotiff(path,dest,gdal,out_nd,mat_notes,
                                                            collision_mode=collision_mode))
                    owned['files'][dest]=_product_identity(dest)
                    if (collision_mode=='overwrite' and len(mat_notes)>notes_before
                            and report.get('mode')=='raster_passthrough'):
                        _warn_collision_action(feedback,'overwrite',mat_notes[notes_before:])
                except NoDataCollisionError as exc:
                    if collision_mode!='skip':
                        # A collision stop is a specification decision,
                        # not an unreadable input: keep its message intact.
                        raise
                    # 案B at the materialize enforcement point
                    # (passthrough inputs are not scanned by
                    # normalize): drop this input, keep the record.
                    _warn_collision_action(feedback,'skip',
                        [{**e,'nodata_collision_cells':e.get('nodata_collision_cells',e.get('count'))}
                         for e in getattr(exc,'detail',[])])
                    mat_skipped.append({'source':str(path),'prepared_raster':str(path),
                                        'collisions':mat_notes[notes_before:]})
                except Exception as exc:
                    raise ValueError(_invalid_raster_reason(path,exc)) from exc
                if feedback is not None:feedback.setProgress(min(55,5+50*i/max(1,len(prepared['inputs']))))
            if mat_skipped:
                report.setdefault('nodata_collision_skipped_inputs',[]).extend(mat_skipped)
            if not materialized:
                listing='、'.join(item['source'] for item in mat_skipped)
                error=NoUsableInputError(
                    '使用可能なDEMが見つかりません（No usable DEMs found）: '
                    'nodata_collision_mode=skip により出力NoData衝突の入力を'
                    f'除外した結果、使用可能な入力が0件になりました。除外した入力: {listing}。'
                    '衝突の詳細は run.json の failure_detail（nodata_value_collisions）を参照してください。')
                error.detail=mat_notes
                error.nodata_collision_skipped=True
                error.skipped_inputs=mat_skipped
                raise error
            merged=merge_geotiffs(materialized,out/'02_merged_dem.tif',gdal,first_wins=(mode=='first'),output_nodata=out_nd)
            owned['files'][out/'02_merged_dem.tif']=_product_identity(merged)
            priority_report={'mode':mode}
        # An output with no valid cells at all (e.g. a 5x5 m input
        # rendered at a 10 m cell, whose single output pixel centre
        # falls outside the input) must not look like a successful
        # DEM: warn loudly, but do not fail the run - the cause may
        # be a legitimate (if useless) parameter combination.
        output_warnings=[]
        # Issue #67: in stop mode collisions never reach this point
        # (prepare_inputs / materialize_geotiff stop the run). In
        # overwrite/skip mode the run continues, and every recorded
        # collision is folded into the manifest with a warning, so a
        # continued run is never indistinguishable from a clean one.
        collision_mode=nodata_collision_mode_of(c)
        collision_entries=_collect_collisions(report)
        for entry in mat_notes:
            if entry not in collision_entries:
                collision_entries.append(entry)
        output_collision_entries=[e for e in collision_entries
                                  if (e.get('role') or 'output')=='output']
        if output_collision_entries and collision_mode=='overwrite':
            output_warnings.append('nodata_collision_overwritten')
        elif output_collision_entries and collision_mode=='skip':
            output_warnings.append('nodata_collision_skipped')
        if not _has_valid_cells(merged,gdal):
            message=('出力DEMの全セルがNoDataです。入力の標高値が1つも反映されていません。'
                'セルサイズが入力範囲に対して大きすぎる、入力と出力の座標系・範囲のずれ、'
                'source_nodata（元データの無効値）の設定が実データと合っていない、'
                'などの可能性があります。入力範囲とセルサイズ、座標系、NoData設定を確認してください。'
                ' (The merged DEM contains no valid elevation cells.)')
            output_warnings.append('all_nodata_output')
            if feedback is not None and hasattr(feedback,'pushWarning'):
                feedback.pushWarning(message)
        datum_labels=sorted(_source_datum_labels(report))
        manifest={'status':'completed','input_type':c['input_type'],'source_count':len(materialized),
            'warnings':output_warnings,
            'source_dems':materialized,'merged_dem':merged,'target_crs':c['target_crs'],'cell_size':c['cell_size'],
            'vertical_reference':c['vertical_reference'],'vertical_conversion':False,'merge_priority':mode,
            'priority_selection':priority_report,'input_report':report,'output_nodata':out_nd,
            'nodata_collision_mode':collision_mode,
            'nodata_value_collisions':collision_entries,
            'source_datum_label':datum_labels[0] if len(datum_labels)==1 else (datum_labels or None),
            'proj_epsg_version':proj_epsg_version(osr),
            'work_retained':'all' if config.get('keep_work') else 'none'}
        # 成功時のみ SHA-256 を計算（失敗経路は計算しない）。キャンセルは尊重する。
        _remove_owned_markers(owned)
        manifest['provenance']=build_success_provenance(config,out,c['inputs'],gdal,osr,report,
            (feedback.isCanceled if feedback is not None else None))
        if manifest['provenance']['status']=='incomplete':output_warnings.append('provenance_incomplete')
    except BaseException as exc:
        safety=isinstance(exc,NoDataCollisionError)
        try:
            cleanup=_cleanup_safe_stop(out,owned) if safety else None
            if cleanup is not None and cleanup['remaining']:
                remaining = '\n'.join(f"{item['path']}: {item['reason']}" for item in cleanup['remaining'])
                _warn_processing(feedback, f'安全停止後に削除できなかった成果物があります。\n{remaining}')
            if not safety:_remove_owned_markers(owned)
            _record_failure(out,work,config,exc,feedback,c.get('inputs'),gdal,osr,cleanup,owned if safety else None)
        except BaseException as record_exc:
            _warn_processing(feedback, f'安全停止の後処理に失敗しました。run.json の失敗記録を確認できません: {record_exc}')
        finally:
            try:_remove_owned_markers(owned)
            except BaseException as marker_exc:
                print(f'所有マーカーの後処理に失敗しました: {marker_exc}',file=sys.stderr)
        raise
    _remove_owned_markers(owned)
    (out/'run.json').write_text(json.dumps(finalize_run_record(manifest),ensure_ascii=False,indent=2),encoding='utf-8')
    if not config.get('keep_work',False):shutil.rmtree(work,ignore_errors=True)
    if not config.get('_defer_shared_manifest'):
        reference = publish_manifest(out, config['_result_dir_identity'], manifest,
                                     warn=lambda message: _warn_processing(feedback, message))
    else:
        reference = None
    return manifest, reference
