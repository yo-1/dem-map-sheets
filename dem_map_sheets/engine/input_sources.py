"""Input discovery and conversion shared by FME and QGIS. GPL-3.0-only."""
import csv
import errno
import glob
import math
import os
from pathlib import Path
import stat

import time
import zipfile
import numpy as np
try:
    from .diagnostic_save import directory_identity, require_directory, save_snapshot
    from .progress import warn_processing
except ImportError:
    from diagnostic_save import directory_identity, require_directory, save_snapshot
    from progress import warn_processing

try:
    from ._constants import NODATA, DEFAULT_OUTPUT_NODATA, nodata_window
except ImportError:
    from _constants import NODATA, DEFAULT_OUTPUT_NODATA, nodata_window
try:
    from .gsi_dem import parse_dem
    from .forest_dem import expand_sources, classify_sources, read_lem, autodetect_xyz
except ImportError:
    from gsi_dem import parse_dem
    from forest_dem import expand_sources, classify_sources, read_lem, autodetect_xyz
DEFAULTS = dict(input_type='raster', recursive=True, normalize_rasters=False,
    skip_invalid_rasters=False, nodata_collision_mode='stop',
    input_crs='', vertical_reference='', text_delimiter='comma', text_encoding='utf-8-sig',
    text_skip_rows=1, text_columns=[1,2,3], text_axis_order='east_north',
    text_mode='grid', text_grid_cell=1.0, point_method='idw', point_radius=2.0,
    lidar_mode='classified', ground_classes=[2], pdal_path='', point_tile_size=512,
    forest_axis_order='north_east', forest_grid_cell='auto',
    # forest_grid_coordinate_reference is deliberately NOT in DEFAULTS:
    # its presence in a config is what marks the choice as explicit
    # (recorded as coordinate_reference_source in the input report).
    forest_lem_coordinate_scale='auto', forest_nodata=-9999.0,
    max_points_auto=10000000, max_input_pixels=25000000, max_input_files=100000,
    smrf_cell=1.0, smrf_slope=0.15, smrf_threshold=0.5, smrf_scalar=1.25, smrf_window=18.0)
EXTENSIONS = {'raster': {'.tif','.tiff','.img','.asc','.vrt'}, 'gsi': {'.xml','.zip'},
              'text': {'.xyz','.csv','.txt'}, 'lidar': {'.las','.laz'},
              'forest': {'.lem','.csv','.txt','.xyz','.tif','.tiff','.zip'}}

# TIFFワールドファイル等、単独では入力になり得ない「同梱物」専用の拡張子。
# フォルダー選択時はこれらを無条件で黙ってスキップしている（EXTENSIONSに
# 含まれないため）。個別ファイル選択時のみ「Input extension does not match
# input_type」で強制停止していたが、フォルダー経由と個別選択経由とで
# ユーザーの体感結果が変わってしまう（同じ.tfwが混ざったフォルダを対象に
# しても、フォルダー全体を選ぶか個別チェックボックスで選ぶかで挙動が違う）
# のは筋が悪いため、v0.9.3でここに限り個別選択でも黙ってスキップするように
# 統一する（ユーザー報告、2026-09-30）。あくまで「そもそも主入力になり得ない
# 同梱物」という性質が既知の拡張子に限定し、それ以外の拡張子不一致は
# 従来どおり明確なエラーで停止する（黙ったフォールバックの拡大はしない）。
COMPANION_ONLY_EXTENSIONS = {'.tfw', '.tifw', '.wld'}


def explicit_file_parameter(value):
    """Decode the raw QGIS multiple-file value without consulting layer state."""
    if value is None:return []
    values=value if isinstance(value,(list,tuple)) else [value]
    result=[]
    for item in values:
        if item is None:continue
        source=getattr(item,'source',None)
        text=str(source() if callable(source) else item).strip()
        if not text:continue
        # QGIS model/history serialization may use semicolon separated values.
        for part in text.split(';'):
            path=part.strip().strip('"')
            if path:result.append(path)
    return result


def epsg_dataset_version(db_path):
    """EPSG dataset version recorded in a proj.db (e.g. 'v13.102'),
    or None when the database or the value is unavailable."""
    try:
        import sqlite3
        con = sqlite3.connect('file:' + str(db_path) + '?mode=ro', uri=True)
        try:
            row = con.execute(
                "SELECT value FROM metadata WHERE key='EPSG.VERSION'").fetchone()
        finally:
            con.close()
        return row[0] if row else None
    except Exception:
        return None


def proj_epsg_version(osr):
    """EPSG dataset version of the PROJ data in effect, or None.

    The version lives in proj.db's metadata and the database is
    located through PROJ's search paths. Any failure (no osr, no
    database found, unreadable) yields None: callers record the
    version as unavailable rather than guessing one."""
    try:
        candidates = []
        get_paths = getattr(osr, 'GetPROJSearchPaths', None)
        if get_paths is not None:
            candidates.extend(get_paths())
        for var in ('PROJ_DATA', 'PROJ_LIB'):
            value = os.environ.get(var)
            if value:
                candidates.append(value)
        for base in candidates:
            db = Path(base) / 'proj.db'
            if db.is_file():
                version = epsg_dataset_version(db)
                if version:
                    return version
        return None
    except Exception:
        return None


def cancelled(feedback):
    if feedback is not None and feedback.isCanceled():
        raise RuntimeError('Input conversion cancelled; partial outputs are incomplete（処理がキャンセルされました。途中まで生成された出力ファイルは不完全なため、使用しないでください）')


def say(feedback, text):
    cancelled(feedback)
    if feedback is not None: feedback.pushInfo(text)
    else: print(text, flush=True)


_NETWORK_WINERRORS = {53, 64, 67, 121, 1231}
_NETWORK_ERRNOS = {getattr(errno, name) for name in
                   ('EIO', 'ENETDOWN', 'ENETUNREACH', 'ECONNRESET', 'ETIMEDOUT')
                   if hasattr(errno, name)}


def _is_network_error(exc):
    return (getattr(exc, 'winerror', None) in _NETWORK_WINERRORS or
            getattr(exc, 'errno', None) in _NETWORK_ERRNOS)


def _network_call(operation, callback, feedback=None, retries=3, delay=1.0):
    """Retry transient SMB/network errors, then report the exact failed operation."""
    for attempt in range(retries + 1):
        try:
            return callback()
        except OSError as exc:
            if not _is_network_error(exc):
                raise
            if attempt >= retries:
                raise OSError(
                    f'ネットワーク共有へアクセスできません（{operation}）。'
                    f'共有接続を確認して再実行してください。元のエラー: {exc}'
                ) from exc
            say(feedback, f'ネットワーク共有への接続エラーを検出しました。'
                f'{delay:g}秒後に再試行します（{attempt + 1}/{retries}）: {operation}')
            time.sleep(delay)


def _absolute_path(value):
    """Make a lexical absolute path without resolving/statting a network share."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(value))))


def _scan_directory(directory, recursive, extensions, feedback=None):
    """Enumerate supported files with explicit error handling for SMB disconnects."""
    pending = [Path(directory)]
    found = []
    while pending:
        current = pending.pop()
        entries = _network_call(
            f'フォルダー列挙: {current}',
            lambda current=current: list(os.scandir(str(current))), feedback)
        subdirs = []
        for entry in entries:
            path = Path(entry.path)
            try:
                is_dir = _network_call(
                    f'入力属性確認: {path}',
                    lambda entry=entry: entry.is_dir(follow_symlinks=False), feedback)
            except FileNotFoundError:
                # A concurrently removed entry is not an input; SMB disconnects
                # are retried and raised separately above.
                continue
            if is_dir:
                if recursive:
                    subdirs.append(path)
                continue
            if path.suffix.lower() not in extensions:
                continue
            try:
                is_file = _network_call(
                    f'入力ファイル属性確認: {path}',
                    lambda entry=entry: entry.is_file(follow_symlinks=False), feedback)
            except FileNotFoundError:
                continue
            if is_file:
                found.append(path)
        # Reverse push keeps the resulting depth-first traversal stable.
        pending.extend(sorted(subdirs, key=lambda p: str(p).lower(), reverse=True))
    return sorted(found, key=lambda p: str(p).lower())


def check_output_nodata(value):
    """Validate an output NoData value and return it as a float.

    Every deliverable is Float32, so a value Float32 cannot hold
    exactly would silently differ from the value recorded in
    run.json and from the value a user specified; reject it here
    instead of letting it drift downstream.
    """
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
        raise ValueError('output_nodata must be a finite number（出力NoData値は有限の数で指定してください）')
    if float(np.float32(value)) != float(value):
        raise ValueError('output_nodata must be exactly representable in Float32（出力NoData値はFloat32で正確に表せる値で指定してください）')
    return float(value)


NODATA_COLLISION_MODES = ('stop', 'overwrite', 'skip')


def nodata_collision_mode_of(c):
    """Effective output-NoData collision mode (Issue #67): 'stop'
    (default, the pre-0.4.0 safety stop), 'overwrite' (continue; the
    colliding cells become missing in the output) or 'skip' (drop the
    colliding input and continue, listing what was dropped). Only
    output-NoData collisions (role 'output') honour the mode;
    input_declared / input_mask_revival / point collisions always
    stop. Direct engine callers without the key get 'stop'."""
    mode = c.get('nodata_collision_mode', 'stop')
    if mode not in NODATA_COLLISION_MODES:
        raise ValueError('nodata_collision_mode must be stop, overwrite or skip'
                         '（出力NoData衝突時の扱いは stop／overwrite／skip のいずれかを指定してください）')
    return mode


def output_nodata_of(c):
    """Effective output NoData for a pipeline config: the configured
    value when present (validate_input checks it), else the default.
    Direct engine callers that build configs without the
    pipeline-level key get the same default run() applies."""
    if 'output_nodata' in c and c['output_nodata'] is not None:
        return check_output_nodata(c['output_nodata'])
    return DEFAULT_OUTPUT_NODATA


def validate_input(c):
    if c['input_type'] not in EXTENSIONS:
        raise ValueError('input_type: raster, gsi, text, lidar or forest')
    # KD-1/KD-2: pipeline-level keys, validated when present (they
    # are not part of the input-side defaults; run() requires them).
    # An invalid cell_size previously reached GDAL unchecked and
    # could hang or abort the host process.
    if 'cell_size' in c and (isinstance(c['cell_size'],bool)
            or not isinstance(c['cell_size'],(int,float))
            or not math.isfinite(c['cell_size']) or c['cell_size']<=0):
        raise ValueError('cell_size must be finite and positive（セルサイズは有限の正数を指定してください）')
    if 'output_nodata' in c:
        check_output_nodata(c['output_nodata'])
    if 'nodata_collision_mode' in c:
        nodata_collision_mode_of(c)
    if 'target_crs' in c and (not isinstance(c['target_crs'],str)
            or not c['target_crs'].strip()):
        raise ValueError('target_crs is required（対象CRSを指定してください）')
    if 'max_pixels' in c and (type(c['max_pixels']) is not int or c['max_pixels']<1):
        raise ValueError('max_pixels must be a positive integer（最大画素数は正の整数で指定してください）')
    for key in ('recursive','normalize_rasters'):
        if type(c[key]) is not bool: raise ValueError(key+' must be boolean')
    for key in ('text_skip_rows','point_tile_size','max_points_auto','max_input_pixels','max_input_files'):
        if type(c[key]) is not int or c[key] < (0 if key=='text_skip_rows' else 1):
            raise ValueError(key+' must be an integer in range')
    if not 64 <= c['point_tile_size'] <= 2048: raise ValueError('point_tile_size: 64..2048')
    for key in ('text_grid_cell','point_radius','smrf_cell','smrf_slope','smrf_threshold','smrf_scalar','smrf_window'):
        if isinstance(c[key],bool) or not isinstance(c[key],(int,float)) or not math.isfinite(c[key]) or c[key]<=0:
            raise ValueError(key+' must be finite and positive')
    for key,choices in [('text_delimiter',('comma','tab','space','semicolon')),
        ('text_axis_order',('east_north','north_east')),('text_mode',('grid','points')),
        ('point_method',('idw','mean','min')),('lidar_mode',('classified','ground_only','auto')),
        ('forest_axis_order',('east_north','north_east'))]:
        if c[key] not in choices: raise ValueError('Invalid '+key)
    cols=c['text_columns']
    if not isinstance(cols,list) or len(cols)!=3 or len(set(cols))!=3 or any(type(i)is not int or i<1 for i in cols):
        raise ValueError('text_columns requires three distinct 1-based column numbers')
    classes=c['ground_classes']
    if not isinstance(classes,list) or not classes or any(type(i)is not int or not 0<=i<=255 for i in classes):
        raise ValueError('ground_classes must contain integers in 0..255')
    for key in ('input_crs','vertical_reference','text_encoding','pdal_path'):
        if not isinstance(c[key],str): raise ValueError(key+' must be text')
    if c['input_type']=='text' and not c['input_crs'].strip():
        raise ValueError('Text data requires input_crs (source CRS)（テキストデータには入力CRS（元の座標系）が必須です。入力データの座標系（例：EPSG:6677）を指定してください）')
    if c['forest_lem_coordinate_scale'] != 'auto':
        try: scale=float(c['forest_lem_coordinate_scale'])
        except (TypeError,ValueError) as exc: raise ValueError('forest_lem_coordinate_scale must be auto or positive') from exc
        if not math.isfinite(scale) or scale<=0: raise ValueError('forest_lem_coordinate_scale must be auto or positive')
    if c.get('forest_grid_coordinate_reference','center') not in ('center','upper_left'):
        raise ValueError('forest_grid_coordinate_reference は center（セル中心）または upper_left（セル左上角）を指定してください')
    if c.get('forest_grid_coordinate_reference_source') not in (None,'explicit','default'):
        raise ValueError('forest_grid_coordinate_reference_source は explicit または default を指定してください')
    if c['forest_grid_cell'] != 'auto':
        try: grid_cell=float(c['forest_grid_cell'])
        except (TypeError,ValueError) as exc: raise ValueError('forest_grid_cell must be auto or positive（森林格子セルは auto または正の値を指定してください）') from exc
        if not math.isfinite(grid_cell) or grid_cell<=0: raise ValueError('forest_grid_cell must be auto or positive（森林格子セルは auto または正の値を指定してください）')
    if c['forest_nodata'] is not None and (isinstance(c['forest_nodata'],bool) or
            not isinstance(c['forest_nodata'],(int,float)) or not math.isfinite(c['forest_nodata'])):
        raise ValueError('forest_nodata must be null or a finite number')



def _stat_input_path(path):
    """Stat Windows long paths using an extended path for metadata checks only."""
    raw = os.fspath(path)
    if os.name == 'nt' and len(raw) >= 248 and not raw.startswith('\\\\?\\'):
        absolute = os.path.abspath(raw)
        extended = ('\\\\?\\UNC\\' + absolute[2:]
                    if absolute.startswith('\\\\') else '\\\\?\\' + absolute)
        return os.stat(extended)
    return os.stat(raw)


def discover(inputs, base_dir, c, feedback=None):
    if not isinstance(inputs,list) or not inputs: raise ValueError('Specify input files or folders')
    files=[]; seen=set(); extensions=EXTENSIONS[c['input_type']]
    for entry in inputs:
        p=Path(entry).expanduser()
        if not p.is_absolute():p=Path(base_dir)/p
        if glob.has_magic(str(p)):
            # Windows os.stat('*.tif') raises WinError 123, not FileNotFoundError.
            # Expand wildcard paths before attempting to stat individual matches.
            mode = None
            matches = [Path(x) for x in _network_call(
                f'入力パターン検索: {p}',
                lambda: sorted(glob.glob(str(p), recursive=c['recursive'])), feedback)]
        else:
            try:
                mode = _network_call(f'入力パス確認: {p}', lambda: _stat_input_path(p).st_mode, feedback)
                matches = [p]
            except FileNotFoundError:
                mode = None
                matches = []
        if not matches:raise InputNotFoundError('No input matched: '+str(entry)+'（入力ファイルが見つかりません。パスの綴りとファイルの存在を確認してください）')
        found=0
        companion_only=0
        for match in matches:
            match_mode = mode if match == p and mode is not None else _network_call(
                f'入力属性確認: {match}', lambda match=match: _stat_input_path(match).st_mode, feedback)
            is_directory = stat.S_ISDIR(match_mode)
            if is_directory:
                items=_scan_directory(match,c['recursive'],extensions,feedback)
            else:
                items=[match] if stat.S_ISREG(match_mode) else []
            for f in items:
                if f.suffix.lower() not in extensions:
                    if not is_directory:
                        if f.suffix.lower() in COMPANION_ONLY_EXTENSIONS:
                            companion_only+=1
                            continue
                        raise ValueError('Input extension does not match input_type: '+str(f))
                    continue
                found+=1
                path=_absolute_path(f)
                identity=os.path.normcase(path)
                if identity not in seen:files.append(path);seen.add(identity)
                if len(files)>c['max_input_files']:raise ValueError('Too many input files')
        if not found and not companion_only:raise ValueError('No supported files in: '+str(entry)+'（このフォルダーには対応形式のファイルがありません。対応形式のファイルを含むフォルダーを指定してください）')
    if not files:
        # 個々のentryは「同梱物のみ」で有効化(companion_only>0)されたため上の
        # per-entryチェックは通過したが、全entryを合算した結果、有効な入力が
        # 1件も無いケース(例: .tfwだけを個別選択した場合)。ここで検出しないと
        # 後続処理が「入力0件」のまま静かに進んでしまうため、明確なエラーで
        # 停止する。
        raise ValueError('No supported files found (only companion-only files such as .tfw were selected)')
    return files


def crs_of(value, osr):
    crs=osr.SpatialReference()
    # GDAL builds differ: SetFromUserInput returns a code on some
    # builds and raises on others (exception-enabled bindings).
    try: rc=crs.SetFromUserInput(value) if value else 1
    except Exception as exc: raise ValueError('Invalid/missing input CRS: '+str(value)) from exc
    if rc!=0:raise ValueError('Invalid/missing input CRS: '+value)
    if crs.IsCompound() or crs.GetAxesCount()!=2:
        raise ValueError('Use an explicit two-dimensional horizontal CRS; heights are preserved without vertical conversion')
    crs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return crs


def raster_write(path, array, gt, crs, gdal):
    h,w=array.shape
    ds=gdal.GetDriverByName('GTiff').Create(str(path),w,h,1,gdal.GDT_Float32,
        options=['TILED=YES','COMPRESS=DEFLATE','PREDICTOR=3','BIGTIFF=IF_SAFER'])
    if ds is None:raise RuntimeError('Cannot create '+str(path))
    ds.SetGeoTransform(gt);ds.SetProjection(crs.ExportToWkt())
    ds.GetRasterBand(1).SetNoDataValue(NODATA)
    for row in range(0,h,512):
        if ds.GetRasterBand(1).WriteArray(array[row:row+512],0,row)!=0:raise RuntimeError('Raster write failed')
    ds.FlushCache();ds=None


def has_world_file(path):
    """Return True when a TIFF has a same-stem world file (case-insensitive)."""
    path=Path(path)
    expected={path.stem.lower()+suffix for suffix in ('.tfw','.tifw','.wld')}
    return any(p.is_file() and p.name.lower() in expected for p in path.parent.iterdir())


def collision_cells(block, finite, declared_nodata, output_nodata):
    """Mask of valid cells GDAL would re-read as the output NoData value.

    Valid means finite and not exactly the declared NoData. The comparison
    with the OUTPUT value uses the GDAL-equivalent window (nodata_window),
    not exact equality: GDAL reads a cell near a NoData value as NoData
    (-9999 +-4 float32 steps), so a valid -9999.002 would vanish in the
    deliverable although it differs from -9999.  Such cells are never
    converted here.
    """
    _v,lo,hi=nodata_window(output_nodata)
    valid=finite
    if declared_nodata is not None and math.isfinite(declared_nodata):
        # The declaration is an exact value: a cell that merely lies near it is
        # different data (and is reported as a collision when it is also near the
        # output NoData), never silently treated as missing.
        valid=valid&(block!=np.float32(declared_nodata))
    return valid&(block>=lo)&(block<=hi)


def add_collision_detail(detail, hits, y0, values, geotransform, limit=5):
    """Fold one block's collision cells into ``detail`` (first positions, distinct values)."""
    rows,cols=np.nonzero(hits)
    found=detail.setdefault('values',set())
    if len(found)<16:found.update(float(v) for v in np.unique(values[hits])[:16])
    positions=detail.setdefault('positions',[])
    for r,c in zip(rows[:limit],cols[:limit]):
        if len(positions)>=limit:break
        row=int(y0+r);col=int(c);entry={'row':row,'col':col,'value':float(values[r,c])}
        if geotransform is not None:
            gt=geotransform
            entry['x']=gt[0]+(col+0.5)*gt[1]+(row+0.5)*gt[2]
            entry['y']=gt[3]+(col+0.5)*gt[4]+(row+0.5)*gt[5]
        positions.append(entry)


def collision_entry(source, stage, output_nodata, count, detail):
    """One structured collision record (input_report / run.json failure_detail)."""
    _v,lo,hi=nodata_window(output_nodata)
    return {'source':str(source),'stage':stage,'role':'output','output_nodata':float(output_nodata),
            'nodata_window':[lo,hi],'count':int(count),'nodata_collision_cells':int(count),
            'values':sorted(detail.get('values',())),'positions':detail.get('positions',[]),
            'value':(sorted(detail.get('values',()))[0] if detail.get('values') else float(output_nodata))}


def input_mask_collision_entry(source, stage, declared_nodata, count, detail,
                               origin='band', band_nodata=None):
    """One structured record for cells near the effective INPUT NoData
    (band declaration or active override; input_report / run.json
    failure_detail, role 'input_declared'). The window is the declared
    value's own nodata_window: the cells lie inside it but are not
    exactly the declared value."""
    _v,lo,hi=nodata_window(declared_nodata)
    actual=band_nodata if origin=='override' or band_nodata is not None else declared_nodata
    band_definition=(float(actual) if actual is not None and math.isfinite(actual) else
                     str(actual) if actual is not None else None)
    return {'source':str(source),'stage':stage,'role':'input_declared',
            'declared_nodata':float(declared_nodata),
            # Keep declared_nodata as the legacy effective value for consumers.
            'effective_source_nodata':float(declared_nodata),
            'effective_source_nodata_origin':origin,
            'band_declared_nodata':band_definition,
            'nodata_window':[lo,hi],'count':int(count),'nodata_collision_cells':int(count),
            'values':sorted(detail.get('values',())),'positions':detail.get('positions',[]),
            'value':(sorted(detail.get('values',()))[0] if detail.get('values') else float(declared_nodata))}


def mask_revival_entry(source, stage, declared_nodata, band_nodata, origin, count, detail, gdal):
    """Explicitly masked-out cells whose values are numerically valid to GDAL.

    The count is a potential input risk, not a count of cells actually
    restored to the deliverable (priority selection can hide them).
    """
    return {'source':str(source),'stage':stage,'role':'input_mask_revival',
            'effective_source_nodata':float(declared_nodata),
            'effective_source_nodata_origin':origin,
            'band_declared_nodata':float(band_nodata) if band_nodata is not None else None,
            'gdal_version':gdal.VersionInfo('--version'),
            'count_kind':'potential_input_risk_cells','count':int(count),
            'nodata_collision_cells':int(count),
            'values':sorted(detail.get('values',())), 'positions':detail.get('positions',[])}


def _is_explicit_mask(flags, gdal):
    # RFC 15: a per-band mask can have no flags. A shared explicit
    # mask sets PER_DATASET; an alpha mask can set it as well.
    return flags in (0, gdal.GMF_PER_DATASET)


def _scan_explicit_mask_revival(band, declared, gdal, geotransform=None):
    """Compare the explicit mask to GDAL's numeric NoData mask blockwise.

    A MEM band of the source data type delegates the equality/tolerance
    decision to the running GDAL version, including Float32 rounding.
    """
    flags=band.GetMaskFlags()
    if declared is None or not math.isfinite(declared) or not _is_explicit_mask(flags, gdal):
        return 0,{}
    mask_band=band.GetMaskBand()
    height=min(512,band.YSize)
    probe=gdal.GetDriverByName('MEM').Create('',band.XSize,height,1,band.DataType)
    if probe is None:raise RuntimeError('Cannot create GDAL NoData mask probe')
    numeric=probe.GetRasterBand(1)
    numeric.SetNoDataValue(float(declared))
    detail={};count=0
    for y in range(0,band.YSize,512):
        rows=min(512,band.YSize-y)
        block=band.ReadAsArray(0,y,band.XSize,rows)
        explicit=mask_band.ReadAsArray(0,y,band.XSize,rows)
        if block is None or explicit is None:
            raise RuntimeError('Raster or explicit mask read failed during NoData scan')
        if numeric.WriteArray(block,0,0)!=0:
            raise RuntimeError('GDAL NoData mask probe write failed')
        numeric.FlushCache()
        valid=numeric.GetMaskBand().ReadAsArray(0,0,band.XSize,rows)
        if valid is None:raise RuntimeError('GDAL NoData mask probe read failed')
        hits=(explicit==0)&(valid!=0)&np.isfinite(block)
        n=int(hits.sum());count+=n
        if n:add_collision_detail(detail,hits,y,block,geotransform)
    numeric=None;probe=None
    return count,detail


def _mask_revival_unknown(source, stage, declared, gdal, cause):
    """A failed comparison cannot authorize successful output or source skipping."""
    entry={'source':str(source),'stage':stage,'role':'input_mask_revival',
           'effective_source_nodata':float(declared) if declared is not None else None,
           'gdal_version':gdal.VersionInfo('--version'),
           'count_kind':'undetermined_input_risk_cells','count':None,
           'reason':str(cause)}
    error=NoDataCollisionError(
        f'入力「{source}」の明示マスクとGDAL数値NoData判定を照合できません。'
        f'安全を確認できないため処理を停止しました。原因: {cause} '
        '(Could not verify the explicit input mask against numeric GDAL NoData; processing stopped.)')
    error.detail=[entry]
    return error


def _scan_source_band(band, declared_nodata, output_nodata, geotransform=None, detail=None,
                      mask_band=None, input_detail=None, mask_from_nodata=True, scan_override_window=False):
    """One blockwise pass over a source band before warping.

    Returns (nonfinite, collisions, input_collisions). Non-finite
    cells (NaN and +/-inf) are not elevations; the caller
    materializes them as missing. Collisions are valid cells equal
    to - or within GDAL's NoData tolerance of - output_nodata (see
    collision_cells): valid data the output would silently re-read
    as NoData. They are counted (and, when ``detail`` is given,
    located) so the caller can stop with a precise report; nothing
    is converted here.

    ``mask_band`` may be NoData-derived (GMF_NODATA) or explicit
    (flags 0 or GMF_PER_DATASET). For NoData-derived masks, near-declaration cells
    with mask=0 are at risk. For explicit masks, near-declaration cells
    marked valid (mask!=0) can still be dropped by GDAL Warp. Only
    finite values near but not exactly equal to declared NoData count.
    Output collisions are excluded to avoid double counting.
    """
    nonfinite=0;collisions=0;input_collisions=0
    for y in range(0,band.YSize,512):
        block=band.ReadAsArray(0,y,band.XSize,min(512,band.YSize-y))
        if block is None:raise RuntimeError('Raster read failed during NoData scan')
        finite=np.isfinite(block)
        nonfinite+=int((~finite).sum())
        mask=None
        if mask_band is not None:
            mask=mask_band.ReadAsArray(0,y,band.XSize,min(512,band.YSize-y))
            if mask is None:raise RuntimeError('Raster mask read failed during NoData scan')
        hits=collision_cells(block,finite,declared_nodata,output_nodata)
        if mask is not None and not mask_from_nodata:
            # Explicitly invalid pixels cannot also be valid elevations
            # colliding with the output NoData value.
            hits=hits&(mask!=0)
        n=int(hits.sum());collisions+=n
        if n and detail is not None:add_collision_detail(detail,hits,y,block,geotransform)
        if mask_band is not None or scan_override_window:
            # A NoData-derived mask marks near-declaration cells invalid (0).
            # An explicit mask can mark the same cells valid (255), yet GDAL
            # Warp still treats them as source NoData. Guard both cases.
            _v,lo,hi=nodata_window(declared_nodata)
            near_value=finite&(block!=block.dtype.type(declared_nodata))&(block>=lo)&(block<=hi)
            # An explicit srcNodata override is interpreted by GDAL Warp
            # even without a source mask or band NoData declaration.
            if mask is not None and (not scan_override_window or not mask_from_nodata):
                near_value &= (mask==0) if mask_from_nodata else (mask!=0)
            near=near_value&~hits
            m=int(near.sum());input_collisions+=m
            if m and input_detail is not None:add_collision_detail(input_detail,near,y,block,geotransform)
    return nonfinite,collisions,input_collisions


def _write_cleaned_source(src, band, dest, fill, gdal):
    """Copy a single-band source with every non-finite cell replaced
    by fill and the band NoData set to fill. Used only when a source
    actually carries NaN/inf cells: how the GDAL warper treats NaN
    as a missing value alongside a declared srcNodata is not
    portable across GDAL versions (audit P5/P6), so the conversion
    happens here, explicitly, instead of relying on warper quirks.
    The copy lives next to the warp destination inside the run's
    work directory and shares its lifetime.
    """
    driver=gdal.GetDriverByName('GTiff')
    out=driver.Create(str(dest),src.RasterXSize,src.RasterYSize,1,gdal.GDT_Float32,
        options=['TILED=YES','COMPRESS=DEFLATE','PREDICTOR=3','BIGTIFF=IF_SAFER'])
    if out is None:raise RuntimeError('Cannot create '+str(dest))
    out.SetGeoTransform(src.GetGeoTransform())
    projection=src.GetProjection()
    if projection:out.SetProjection(projection)
    oband=out.GetRasterBand(1)
    oband.SetNoDataValue(float(fill))
    for y in range(0,band.YSize,512):
        block=band.ReadAsArray(0,y,band.XSize,min(512,band.YSize-y))
        if block is None:raise RuntimeError('Raster read failed: '+str(dest))
        block=np.where(np.isfinite(block),block,fill).astype('float32')
        if oband.WriteArray(block,0,y)!=0:raise RuntimeError('Raster write failed')
    out.FlushCache();out=None


def normalize(path, dest, c, gdal, osr, feedback=None, override_nodata=True, notes=None):
    """Create a disk-backed warped VRT on the common target grid.

    A VRT keeps province-scale inputs virtual.  The pipeline later reads only
    the map sheet being rendered, so total source pixel count is not a RAM
    limit and no full-size normalized copy is materialized here.

    Missing cells in the result always carry the config's
    output_nodata. Which finite cells are missing is decided by the
    source's own declared definition - the band NoData, or
    source_nodata when the caller overrides - never by guessing
    -9999/-999999. Non-finite cells (NaN/inf) are missing by
    construction: they are materialized to the declared value (or
    to output_nodata when the source declares nothing) before
    warping, so they can neither leak through as numbers nor hide
    valid lower-priority data at merge time. A raster with no
    definition and no non-finite cells still stops with an error:
    there is nothing to interpret its values with.
    """
    cancelled(feedback)
    src=gdal.Open(str(path))
    if src is None or src.RasterCount!=1:raise ValueError('Expected single-band elevation raster: '+str(path))
    band=src.GetRasterBand(1)
    if band.GetScale() not in (None,1) or band.GetOffset() not in (None,0):
        raise ValueError('Apply raster scale/offset to elevation values before import: '+str(path))
    out_nd=output_nodata_of(c)
    band_nodata=band.GetNoDataValue()
    if override_nodata and c['source_nodata'] is not None:
        declared=c['source_nodata']
    else:
        declared=band_nodata
    mask_band=None
    mask_from_nodata=True
    mask_flags=band.GetMaskFlags()
    if _is_explicit_mask(mask_flags, gdal):
        mask_band=band.GetMaskBand();mask_from_nodata=False
    elif band_nodata is not None and math.isfinite(band_nodata) and declared==band_nodata:
        # The warp uses the band's own NoData declaration. Inspect both
        # NoData-derived and explicit per-dataset masks; a valid explicit
        # mask does not guarantee Warp preserves near-declaration values.
        if mask_flags==gdal.GMF_NODATA:
            mask_band=band.GetMaskBand()
            mask_from_nodata=(mask_flags==gdal.GMF_NODATA)
    scan_override_window=(override_nodata and c['source_nodata'] is not None and
                          declared!=band_nodata)
    try:
        revival_count,revival_detail=_scan_explicit_mask_revival(
            band,declared,gdal,src.GetGeoTransform())
    except Exception as exc:
        raise _mask_revival_unknown(path,'normalize',declared,gdal,exc) from exc
    scan_detail={};input_detail={}
    nonfinite,collisions,input_collisions=_scan_source_band(
        band,declared,out_nd,src.GetGeoTransform(),scan_detail,mask_band,input_detail,
        mask_from_nodata,scan_override_window)
    if override_nodata and c['source_nodata'] is None and band_nodata is None and not nonfinite:
        raise ValueError('Source raster has no NoData definition; specify source_nodata: '+str(path)+'（入力ラスタにNoDataが定義されていません。source_nodata（元データの無効値）を指定してください）')
    source=crs_of(c['input_crs'] or src.GetProjection(),osr)
    kwargs=dict(format='VRT',srcSRS=source.ExportToWkt(),dstSRS=c['target_crs'],
        xRes=c['cell_size'],yRes=c['cell_size'],targetAlignedPixels=True,
        outputType=gdal.GDT_Float32,resampleAlg='bilinear',dstNodata=out_nd,errorThreshold=0)
    if override_nodata and c['source_nodata'] is not None:kwargs['srcNodata']=c['source_nodata']
    warp_source=src
    if nonfinite:
        fill=declared if (declared is not None and math.isfinite(declared)) else out_nd
        clean_dest=Path(str(dest)).with_name(Path(str(dest)).stem+'_src.tif')
        _write_cleaned_source(src,band,clean_dest,fill,gdal)
        warp_source=gdal.Open(str(clean_dest))
        if warp_source is None:raise RuntimeError('Input reprojection failed: '+str(path))
    dest=Path(dest).with_suffix('.vrt')
    vrt=gdal.Warp(str(dest),warp_source,**kwargs)
    if vrt is None:raise RuntimeError('Input reprojection failed: '+str(path))
    vrt.FlushCache();vrt=src=None
    if notes is not None and (nonfinite or collisions):
        entry={'source':str(path),'nonfinite_cells':int(nonfinite),
               'nodata_collision_cells':int(collisions)}
        if collisions:entry.update(collision_entry(path,'normalize',out_nd,collisions,scan_detail))
        notes.append(entry)
    if notes is not None and input_collisions:
        entry={'source':str(path),'nonfinite_cells':0,
               'nodata_collision_cells':int(input_collisions)}
        origin='override' if override_nodata and c['source_nodata'] is not None else 'band'
        entry.update(input_mask_collision_entry(path,'normalize',declared,input_collisions,input_detail,
                                               origin,band_nodata))
        notes.append(entry)
    if notes is not None and revival_count:
        origin='override' if override_nodata and c['source_nodata'] is not None else 'band'
        notes.append(mask_revival_entry(path,'normalize',declared,band_nodata,origin,
                                        revival_count,revival_detail,gdal))
    cancelled(feedback)
    return str(dest)


def text_rows(path,c,feedback=None):
    separators={'comma':',','tab':'\t','semicolon':';'}
    with open(path,encoding=c['text_encoding'],newline='') as f:
        for _ in range(c['text_skip_rows']):next(f,None)
        rows=(line.split() for line in f) if c['text_delimiter']=='space' else csv.reader(f,delimiter=separators[c['text_delimiter']])
        for line,row in enumerate(rows,c['text_skip_rows']+1):
            if line%100000==0:cancelled(feedback)
            if not row or not any(x.strip() for x in row):continue
            try:a,b,z=(float(row[i-1]) for i in c['text_columns'])
            except (IndexError,ValueError) as exc:raise ValueError(f'{path}:{line}: check columns, delimiter and skipped rows') from exc
            if not all(math.isfinite(v) for v in (a,b,z)):
                raise ValueError(f'{path}:{line}: non-finite point')
            if c['source_nodata'] is not None and z==c['source_nodata']:continue
            yield (b,a,z) if c['text_axis_order']=='north_east' else (a,b,z)


def text_grid(path,dest,c,gdal,osr,feedback=None):
    crs=crs_of(c['input_crs'],osr)
    if not crs.IsProjected() or abs(crs.GetLinearUnits()-1)>1e-9:
        raise ValueError('Regular text grid requires a projected metre CRS; use point interpolation for longitude/latitude')
    xmin=ymin=math.inf;xmax=ymax=-math.inf;count=0
    for x,y,z in text_rows(path,c,feedback):
        xmin=min(xmin,x);xmax=max(xmax,x);ymin=min(ymin,y);ymax=max(ymax,y);count+=1
    if not count:raise ValueError('No valid text elevations: '+str(path))
    step=c['text_grid_cell']
    if not math.isfinite(step) or step<=0:
        raise ValueError('text_grid_cell must be a positive finite number')
    if not all(math.isfinite(v) for v in (xmin,ymin,xmax,ymax)):
        raise ValueError('Text grid extent is not finite')
    try: w=round((xmax-xmin)/step)+1;h=round((ymax-ymin)/step)+1
    except OverflowError as exc: raise ValueError('Text grid dimensions are too large') from exc
    limit=c.get('max_input_pixels') or c.get('max_pixels') or 25000000
    if w*h>limit:
        raise ValueError(f'Text grid exceeds input pixel limit: {w}x{h} > {limit}')
    backing=Path(str(dest)+'.grid.bin')
    a=np.memmap(backing,dtype='float32',mode='w+',shape=(h,w))
    try:
        for row0 in range(0,h,512):a[row0:row0+512].fill(NODATA)
        for x,y,z in text_rows(path,c,feedback):
            col=(x-xmin)/step;row=(ymax-y)/step;ix=round(col);iy=round(row)
            if abs(col-ix)>1e-5 or abs(row-iy)>1e-5 or not 0<=ix<w or not 0<=iy<h:
                raise ValueError('Text points are not a regular grid at text_grid_cell; select point interpolation')
            if a[iy,ix]!=NODATA and not np.isclose(a[iy,ix],z,rtol=0,atol=1e-4):
                raise ValueError('Conflicting elevations at duplicate text coordinates')
            a[iy,ix]=z
        reference=c.get('grid_coordinate_reference','center')
        if reference not in ('center','upper_left'):
            raise ValueError('grid_coordinate_reference must be center or upper_left')
        origin=(xmin-step/2,ymax+step/2) if reference=='center' else (xmin,ymax)
        a.flush();raster_write(dest,a,(origin[0],step,0,origin[1],0,-step),crs,gdal)
    finally:
        del a;backing.unlink(missing_ok=True)
    return count


def infer_grid_cell(path,c,feedback=None):
    """Infer a square regular-grid interval from conventional row-major XYZ points."""
    previous=None;dx=dy=math.inf
    for x,y,z in text_rows(path,c,feedback):
        if previous is not None:
            px,py=previous
            change_x=abs(x-px);change_y=abs(y-py)
            if change_x>1e-9: dx=min(dx,change_x)
            if change_y>1e-9: dy=min(dy,change_y)
        previous=(x,y)
    candidates=[value for value in (dx,dy) if math.isfinite(value)]
    if not candidates: raise ValueError('Cannot infer forest CSV/XYZ grid interval from fewer than two coordinate positions')
    step=min(candidates)
    if len(candidates)==2 and not math.isclose(dx,dy,rel_tol=1e-5,abs_tol=1e-8):
        raise ValueError('Forest CSV/XYZ has different X/Y intervals; specify forest_grid_cell after checking the grid')
    return step



def normalize_gsi_groups(paths,work,c,gdal,osr,feedback=None,notes=None,group_info=None):
    groups=[];base=None
    for path in paths:
        ds=gdal.Open(path);srs=ds.GetSpatialRef();gt=ds.GetGeoTransform()
        same=False
        if base is not None:
            bs,bg=base
            same=bool(srs.IsSame(bs) and np.allclose([gt[1],gt[5]],[bg[1],bg[5]],rtol=1e-7,atol=0))
            if same:
                shifts=[(gt[0]-bg[0])/gt[1],(gt[3]-bg[3])/gt[5]]
                same=all(abs(v-round(v))<1e-5 for v in shifts)
        if not same:
            groups.append([]);base=(srs.Clone(),gt)
        groups[-1].append(path);ds=None
    results=[]
    for i,files in enumerate(groups):
        cancelled(feedback)
        mosaicpath=work/f'gsi_group_{i:06d}.vrt'
        mosaic=gdal.BuildVRT(str(mosaicpath),files,resolution='highest',srcNodata=NODATA,VRTNodata=NODATA,strict=True)
        if mosaic is None:raise RuntimeError('GSI mosaic failed')
        mosaic.FlushCache();mosaic=None
        result=normalize(mosaicpath,work/f'aligned_group_{i:06d}.tif',
            {**c,'input_crs':'','max_input_pixels':c['max_input_pixels']},gdal,osr,feedback,False,notes)
        results.append(result)
        if group_info is not None:
            # Lets the caller map a collision recorded against the
            # mosaic back to the group output (skip mode, Issue #67).
            group_info.append({'mosaic':str(mosaicpath),'files':list(files),'result':result})
    return results


class InputNotFoundError(ValueError):
    """An explicitly requested input did not resolve to a file."""


class NoUsableInputError(ValueError):
    """Every input was unusable. A ValueError subclass so per-source
    callers (auto priority) can tell 'this source alone yielded
    nothing' apart from other input errors when skipping is on."""


class NoDataCollisionError(ValueError):
    """A valid input cell equals the configured output NoData value.

    Raised instead of warning-and-continue (Issue #8 independent
    audit, 2026-11-11): such a cell would be re-read as missing in
    every deliverable, so the run stops and no successful product is
    published. The enforcement points raise it outside the per-input
    skip handlers, so skip_invalid_rasters never converts a
    collision into a silent skip."""


def nodata_collision_error(source, output_nodata, cells, entries=None):
    """The bilingual stop for a NoData collision: it names the input,
    the colliding value(s), example positions and the detected cell
    count, and gives the remedy (choose a different output NoData value
    and re-run).

    A collision is a valid cell equal to - or inside GDAL's NoData
    tolerance of - the output NoData value (nodata_window), because GDAL
    would read it back as missing. ``entries`` (collision_entry dicts)
    become ``error.detail`` and are recorded in run.json failure_detail.
    """
    first=(entries or [{}])[0]
    _v,lo,hi=nodata_window(output_nodata)
    values=first.get('values') or []
    shown=', '.join(f'{v:.4f}' for v in values[:6])
    where=''
    positions=first.get('positions') or []
    if positions:
        shown_pos=[]
        for p in positions[:3]:
            shown_pos.append(f"行{p['row']}・列{p['col']}"+(f"（x={p['x']:.3f}, y={p['y']:.3f}）" if 'x' in p else ''))
        where=' 位置の例: '+'、'.join(shown_pos)+'。'
        where_en=' Example positions: '+'; '.join(
            f"row {p['row']}, col {p['col']}"+(f" (x={p['x']:.3f}, y={p['y']:.3f})" if 'x' in p else '') for p in positions[:3])+'.'
    else:
        where_en=''
    detail_ja=f' 該当値の例: {shown}。' if shown else ''
    detail_en=f' Example values: {shown}.' if shown else ''
    error=NoDataCollisionError(
        f'出力NoData値（{output_nodata}）と一致する、またはGDALが欠測と読み取る近傍（{lo:.4f}〜{hi:.4f}）の有効な標高セルが、入力「{source}」に {cells} 件あります。'
        f'{detail_ja}{where}'
        'このまま出力すると、それらのセルは欠測として読み取られてしまうため、処理を停止しました（値の置換や補間は行っていません）。'
        '別の出力NoData値を指定して、再実行してください。'
        f' (Valid elevation cells equal to the output NoData value ({output_nodata}), or inside the range GDAL reads as NoData '
        f'({lo:.4f} to {hi:.4f}), were found in {source}: {cells} cell(s).{detail_en}{where_en} '
        'Processing stopped; no value was replaced or interpolated. Specify a different output NoData value and re-run.)')
    error.detail=[dict(e) for e in entries] if entries else [
        {'source':str(source),'role':'output','output_nodata':float(output_nodata),'count':int(cells)}]
    return error


def input_mask_collision_error(source, declared_nodata, cells, entries=None):
    """The bilingual stop for an input-mask near-collision: valid cells
    that do not exactly equal the input's declared NoData value but lie
    inside the range GDAL reads as that NoData, so GDAL already treats
    them as missing and the warp would drop them whatever the output
    NoData value is. It names the input, the declared value, example
    values and positions and the detected cell count, and gives the
    remedies. ``entries`` (input_mask_collision_entry dicts) become
    ``error.detail`` and are recorded in run.json failure_detail."""
    first=(entries or [{}])[0]
    _v,lo,hi=nodata_window(declared_nodata)
    values=first.get('values') or []
    shown=', '.join(f'{v:.4f}' for v in values[:6])
    where='';where_en=''
    positions=first.get('positions') or []
    if positions:
        shown_pos=[]
        for p in positions[:3]:
            shown_pos.append(f"行{p['row']}・列{p['col']}"+(f"（x={p['x']:.3f}, y={p['y']:.3f}）" if 'x' in p else ''))
        where=' 位置の例: '+'、'.join(shown_pos)+'。'
        where_en=' Example positions: '+'; '.join(
            f"row {p['row']}, col {p['col']}"+(f" (x={p['x']:.3f}, y={p['y']:.3f})" if 'x' in p else '') for p in positions[:3])+'.'
    detail_ja=f' 該当値の例: {shown}。' if shown else ''
    detail_en=f' Example values: {shown}.' if shown else ''
    overridden=first.get('effective_source_nodata_origin')=='override'
    definition=(f'source_nodata上書き値（{declared_nodata}）' if overridden else
                f'宣言NoData値（{declared_nodata}）')
    band_definition=first.get('band_declared_nodata')
    origin_ja=((' 入力ファイルの宣言NoData値は未設定です。' if band_definition is None else
                f' 入力ファイルの宣言NoData値は {band_definition} です。') if overridden else '')
    remedy_ja=('元データの欠測定義と有効な標高値を確認し、source_nodataの設定を見直してください。'
               '上書きが有効な間は入力ファイルのNoData宣言だけを変更しても回避できません。' if overridden else
               'これらの値が有効な標高なら、入力ファイルのNoData宣言をデータと重ならない値に変更するか、元データの無効値（source_nodata）に宣言値と異なる値を指定して、再実行してください。'
               '欠測を表す値なら、宣言NoData値と完全一致する値に直してください。')
    definition_en=('source_nodata override' if overridden else 'input declared NoData value')
    remedy_en=('Review source_nodata against the actual missing-data definition and valid elevations. '
               'Changing only the band declaration cannot bypass an active override.' if overridden else
               'If they are valid elevations, change the input file\'s NoData declaration to a value clear '
               'of the data, or specify a different source_nodata, and re-run. '
               'If they represent missing data, store them as exactly the declared NoData value.')
    impact_ja=('このsource_nodata上書きを入力欠測判定に適用して処理すると、それらのセルが欠測として扱われるため、'
               '処理を停止しました。出力NoData値だけを変更しても回避できません（値の置換や補間は行っていません）。' if overridden else
               'このまま処理すると、それらのセルは入力の読み取りの時点で欠測として扱われ、出力NoData値にかかわらず失われてしまうため、処理を停止しました（値の置換や補間は行っていません）。')
    impact_en=('Applying this source_nodata override would treat them as missing; '
               'changing only output NoData cannot prevent this. ' if overridden else
               'GDAL already reads them as missing, so they would be lost whatever the output NoData value is; ')
    error=NoDataCollisionError(
        f'入力「{source}」の{definition}と完全一致はしないが、GDALが欠測として読み取る近傍（{lo:.4f}〜{hi:.4f}）の有効な標高セルが {cells} 件あります。'
        f'{origin_ja}{detail_ja}{where}'
        f'{impact_ja}'
        f'{remedy_ja}'
        f' (Valid elevation cells that do not exactly equal the {definition_en} ({declared_nodata}) '
        f'but lie inside the range GDAL reads as that NoData ({lo:.4f} to {hi:.4f}) were found in {source}: {cells} cell(s).'
        f'{detail_en}{where_en} '
        f'{impact_en}'
        f'{"Processing" if overridden else "processing"} stopped and no value was replaced or interpolated. {remedy_en})')
    error.detail=[dict(e) for e in entries] if entries else [
        {'source':str(source),'role':'input_declared','declared_nodata':float(declared_nodata),'count':int(cells)}]
    return error


def mask_revival_error(first, entries):
    """Report input-side risk even when an output or another DEM hides it."""
    positions=first.get('positions',[])
    version = first['gdal_version'].removeprefix('GDAL ')
    where=', '.join(f"({p['row']},{p['col']})" for p in positions[:3])
    error=NoDataCollisionError(
        f"入力「{first['source']}」の明示マスクで無効（mask=0）とされたセルのうち、"
        f"GDALの数値NoData判定では有効なセルが {first['count']} 件あります。"
        f"位置例: {where}。元データのマスクとNoData定義を確認してください。"
        "出力で実際に復活した件数ではなく潜在的リスク件数です。処理を停止しました。 "
        f"(Explicit mask=0 cells numerically valid under GDAL NoData: {first['count']} "
        f"potential input risk cell(s) in {first['source']}; GDAL {version}. "
        "Processing stopped; this does not claim actual output revival.)")
    error.detail=[dict(e) for e in entries]
    return error


def point_nodata_collision_error(hits):
    """The bilingual stop for point inputs whose elevation equals a value that
    cannot be a point elevation: the output NoData value (interpolation would
    blend it into neighbouring cells and the result could no longer be told
    from missing data) or the internal missing-value sentinel (a data cell
    would be indistinguishable from an empty one).

    ``hits`` is a non-empty list of dicts: source, value, role ('output' or
    'internal') and count (points). The first hit is named in the message;
    all hits are kept on ``error.detail`` (recorded in run.json on failure).
    The message names the input, the colliding value and the point count,
    and gives the remedy for both readings of the data."""
    first=hits[0];source=first['source'];value=first['value'];cells=first['count']
    more=''
    if len(hits)>1:
        more=f' ほか {len(hits)-1} 件の入力／値でも検出されています（詳細は run.json の failure_detail）。'
    if first['role']=='internal':
        ja=(f'入力点「{source}」に、内部で欠測の印として使う値（{value:g}）と一致する標高の点が {cells} 件あります。'
            'この値は有効な標高として扱えないため、黙って欠測にせず処理を停止しました。'
            f'この値が欠測を表すデータなら、元データの無効値（NODATA／source_nodata）に {value:g} を指定して再実行してください。')
        en=(f'Input points in {source} have elevation {value:g} ({cells} point(s)), the value reserved as the '
            'internal missing-value marker. Processing stopped instead of silently treating them as missing; '
            f'if {value:g} marks missing data, specify it as the input NoData (NODATA / source_nodata) and re-run.')
    else:
        ja=(f'入力点「{source}」に、出力NoData値（{value:g}）と一致する標高の点が {cells} 件あります。'
            '補間（IDW・平均・最低値のいずれでも）すると周辺セルの標高が汚染され、欠測とも区別できなくなるため、処理を停止しました。'
            f'この値が欠測を表すデータなら、元データの無効値（NODATA／source_nodata）に {value:g} を指定し、'
            '有効な標高なら別の出力NoData値を指定して、再実行してください。')
        en=(f'Input points in {source} have elevation {value:g} ({cells} point(s)), equal to the output NoData value. '
            'Interpolating them would contaminate neighbouring cells and make the result indistinguishable from '
            f'missing data, so processing stopped. If {value:g} marks missing data, specify it as the input NoData '
            '(NODATA / source_nodata); if it is a valid elevation, choose a different output NoData value and re-run.')
    error=NoDataCollisionError(f'{ja}{more} ({en})')
    error.detail=[dict(h) for h in hits]
    return error


def _invalid_raster_reason(path,exc):
    return (f'入力ラスターを読み込めません: {path}。ファイルが破損していないか、TIFF等の対応形式か、'
            f'単一バンドの標高データかを確認してください。GDAL詳細: {exc}')


def _save_input_diagnostic(save, feedback):
    """Keep diagnostic I/O from replacing a processing result or exception."""
    try:
        save()
    except Exception as record_error:
        message=f'入力診断を input_report.json に保存できませんでした: {record_error}'
        warn_processing(feedback, message, fallback='Could not save input_report.json.')


def _record_input_safety_stop(report, error, save, feedback):
    report.update(status='failed', error=str(error), failure_detail=error.detail)
    _save_input_diagnostic(save, feedback)


def _warn_collision_action(feedback, mode, entries):
    """One feedback warning naming every input a non-stop collision
    mode acted on (Issue #67), so continuing is never silent."""
    listing='、'.join(f"{e['source']}（{e['nodata_collision_cells']}件）" for e in entries)
    if mode=='overwrite':
        message=('NoData衝突でも上書きして続行します（衝突セルは欠測になります）: '
                 f'{listing}。詳細は run.json の nodata_value_collisions を参照してください。'
                 'なお、入力宣言NoData近傍・マスク復活・点群の衝突はこの設定でも停止します。')
    else:
        message=('出力NoData衝突のため、次の入力を飛ばして続行します: '
                 f'{listing}。詳細は run.json の nodata_value_collisions を参照してください。'
                 'なお、入力宣言NoData近傍・マスク復活・点群の衝突はこの設定でも停止します。')
    warn_processing(feedback, message)


def prepare_inputs(c,work,gdal,osr,feedback=None):
    if c['input_type']=='raster' and not c['normalize_rasters'] and not c['input_crs']:
        # Passthrough must not be a blind spot: the inputs are never
        # opened on this path, so a corrupt file would otherwise sail
        # through preparation and fail later with a raw GDAL error
        # (or worse). Open-check every input and apply the same
        # policy as the normalize path: stop explicitly by default,
        # or record and skip when skip_invalid_rasters is set.
        report={'mode':'raster_passthrough','ignored':[],
                'nodata_collision_mode':nodata_collision_mode_of(c),
                'skip_invalid_rasters':bool(c.get('skip_invalid_rasters',False))}
        kept=[];revivals=[]
        directory = Path(work)
        try:
            parent_identity = directory_identity(directory.parent)
        except OSError:
            parent_identity = None

        def save_safety_report():
            require_directory(directory.parent, parent_identity)
            directory.mkdir(exist_ok=False)
            save_snapshot(directory, directory_identity(directory), report)

        for path in c['inputs']:
            cancelled(feedback)
            ds=None;error=None
            try:
                ds=gdal.Open(str(path))
                if ds is None or ds.RasterCount<1:
                    error=ValueError('GDAL could not open the raster or it has no bands')
                else:
                    # Opening is not enough: a file whose header is
                    # intact but whose strips are damaged opens fine
                    # and only fails when the data is read. A checksum
                    # pass reads every strip without reprojecting or
                    # resampling anything, so passthrough stays cheap
                    # but stops being blind.
                    for band_index in range(1,ds.RasterCount+1):
                        if ds.GetRasterBand(band_index).Checksum()==-1:
                            error=ValueError('GDAL could not read the raster data (checksum failed)')
                            break
                    if error is None and ds.RasterCount==1:
                        band=ds.GetRasterBand(1)
                        override=c.get('source_nodata')
                        declared=override if override is not None else band.GetNoDataValue()
                        try:
                            count,detail=_scan_explicit_mask_revival(
                                band,declared,gdal,ds.GetGeoTransform())
                        except Exception as exc:
                            raise _mask_revival_unknown(path,'passthrough',declared,gdal,exc) from exc
                        if count:
                            revivals.append(mask_revival_entry(
                                path,'passthrough',declared,band.GetNoDataValue(),
                                'override' if override is not None else 'band',
                                count,detail,gdal))
            except NoDataCollisionError as exc:
                exc.detail=[*revivals,*exc.detail]
                report['nodata_value_collisions']=exc.detail
                _record_input_safety_stop(report,exc,save_safety_report,feedback)
                raise
            except Exception as exc:
                error=exc
            finally:
                ds=None
            if error is None:
                kept.append(path);continue
            report['ignored'].append({'path':str(path),'reason':str(error)})
            if not report['skip_invalid_rasters']:
                raise ValueError(_invalid_raster_reason(path,error) + '。処理を停止しました。') from error
            if feedback is not None and len(report['ignored'])<=20:
                feedback.pushWarning(f'入力を無視: {path}。ファイル形式・破損・バンド数を確認してください。GDAL詳細: {error}')
        if len(report['ignored'])>20 and feedback is not None:
            feedback.pushWarning(f"入力を無視: ほか {len(report['ignored'])-20} 件（詳細は input_report.json を参照）")
        if not kept:
            raise NoUsableInputError('使用可能なDEMが見つかりません（No usable DEMs found）: '
                f"{len(report['ignored'])} input(s) could not be opened")
        if revivals:
            report['nodata_value_collisions']=revivals
            error=mask_revival_error(revivals[0],revivals)
            _record_input_safety_stop(report,error,save_safety_report,feedback)
            raise error
        return {**c,'inputs':kept}, report
    if c['input_type']=='forest' and c['forest_grid_cell']!='auto':
        # Configuration, not input data: an invalid configured cell
        # size must raise here instead of marking every input as
        # ignored inside the per-input ValueError handler (M-3).
        try:
            configured_cell=float(c['forest_grid_cell'])
        except (TypeError,ValueError) as exc:
            raise ValueError('forest_grid_cell must be auto or positive（森林格子セルは auto または正の値を指定してください）') from exc
        if not math.isfinite(configured_cell) or configured_cell<=0:
            raise ValueError('forest_grid_cell must be auto or positive（森林格子セルは auto または正の値を指定してください）')
    if type(c.get('skip_invalid_rasters', False)) is not bool:
        raise ValueError('skip_invalid_rasters は true または false を指定してください')
    work=Path(work);work.mkdir(parents=True,exist_ok=False)
    report={'status':'running','input_type':c['input_type'],'sources':[],
             'ignored':[], 'skip_invalid_rasters':c.get('skip_invalid_rasters', False),
             'nodata_collision_mode':nodata_collision_mode_of(c),
            'vertical_reference':c['vertical_reference'],'vertical_conversion':False}
    diagnostic_identity = directory_identity(work)

    def save_report():
        save_snapshot(work, diagnostic_identity, report)

    def save():
        _save_input_diagnostic(save_report, feedback)
    save();outputs=[];output_keys=[];ordinal=0
    notes=[]
    def fold_notes():
        # Per-source NoData scan results from normalize(): non-finite
        # cells materialized as missing, and valid cells colliding
        # with the output NoData value. Folded into the report (and
        # thus run.json) instead of vanishing with the work dir.
        if notes:
            report.setdefault('nodata_scan',[]).extend(notes)
            for entry in notes:
                if entry['nodata_collision_cells']:
                    report.setdefault('nodata_value_collisions',[]).append(entry)
            notes.clear()
    try:
        if c['input_type']=='lidar' or (c['input_type']=='text' and c['text_mode']=='points'):
            try:from .point_inputs import points_to_rasters
            except ImportError:from point_inputs import points_to_rasters
            outputs,detail=points_to_rasters(c,work,gdal,osr,feedback)
            output_keys=[{'match':None,'source':None} for _ in outputs]
            report.update(detail)
        elif c['input_type']=='forest':
            expanded,archives=expand_sources(c['inputs'],work)
            records=classify_sources(expanded)
            report['archives']=archives;report['detected']=[];report['ignored']=[]
            for record in records:
                cancelled(feedback);ordinal+=1;path=record['path'];kind=record['kind']
                say(feedback,f'Forest DEM ({kind}): {path}')
                if kind=='lem':
                    if not c['input_crs'].strip():
                        raise ValueError('LEMには入力CRS（元の座標系）の指定が必要です。系番号だけでは測地基準系を特定できません。入力データの測地系を確認し、EPSGコード（例：EPSG:6677）を指定してください。')
                    array,gt,detail=read_lem(path,record['metadata'],c['max_input_pixels'],
                        c['forest_lem_coordinate_scale'],feedback)
                    raw=work/f'forest_lem_{ordinal:06d}.tif'
                    raster_write(raw,array,gt,crs_of(c['input_crs'],osr),gdal);del array
                    source={**c,'source_nodata':None}
                    report['detected'].append({'path':str(path),'kind':'lem','metadata':str(record['metadata']),
                                               'zone':detail.get('zone'),'survey_year':detail.get('survey_year'),'coordinate_scale':detail['coordinate_scale']})
                elif kind=='grid':
                    if not c['input_crs'].strip(): raise ValueError('森林格子CSV/XYZには入力CRS（元の座標系）の指定が必要です。元データの座標系を確認し、EPSGコード（例：EPSG:6677）を指定してください。')
                    try:
                        detected=autodetect_xyz(path,c['forest_axis_order'])
                        grid_cell=(infer_grid_cell(path,{**c,**detected,'source_nodata':c['forest_nodata']},feedback)
                                   if c['forest_grid_cell']=='auto' else float(c['forest_grid_cell']))
                        source={**c,**detected,'source_nodata':c['forest_nodata'],
                                'text_grid_cell':grid_cell,
                                'grid_coordinate_reference':c.get('forest_grid_coordinate_reference','center')}
                        raw=work/f'forest_grid_{ordinal:06d}.tif'
                        count=text_grid(path,raw,source,gdal,osr,feedback)
                    except ValueError as exc:
                        # M-3: an unusable input is skipped with a user-visible
                        # warning, not silently. Other inputs continue. The
                        # first 20 are warned individually; the rest are
                        # summarised after the loop. report['ignored'] and
                        # input_report.json always keep every record.
                        report['ignored'].append({'path':str(path),'reason':str(exc)})
                        if feedback is not None and len(report['ignored'])<=20:
                            feedback.pushWarning(f'入力を無視: {path} ({exc})')
                        ordinal-=1;continue
                    report['detected'].append({'path':str(path),'kind':'xyz_grid','points':count,
                                               'grid_cell':grid_cell,
                                               'coordinate_reference':source['grid_coordinate_reference'],
                                               'coordinate_reference_source':(c.get('forest_grid_coordinate_reference_source')
                                                   or ('explicit' if 'forest_grid_coordinate_reference' in c else 'default')),
                                               **detected})
                else:
                    ds=gdal.Open(str(path))
                    if ds is None: raise ValueError('Cannot open forestry TIFF: '+str(path))
                    embedded=bool(ds.GetProjection());band_nodata=ds.GetRasterBand(1).GetNoDataValue();ds=None
                    if not embedded and not has_world_file(path):
                        raise ValueError('Non-GeoTIFF forestry TIFF requires a same-stem TFW/TIFW/WLD: '+str(path))
                    if not embedded and not c['input_crs'].strip():
                        raise ValueError('TIFF/world-file input has no embedded CRS; specify input_crs: '+str(path))
                    raw=path;source={**c,'source_nodata':band_nodata if band_nodata is not None else c['forest_nodata']}
                    report['detected'].append({'path':str(path),'kind':'geotiff' if embedded else 'tiff_worldfile'})
                aligned=work/f'aligned_{ordinal:06d}.tif'
                outputs.append(normalize(raw,aligned,source,gdal,osr,feedback,kind=='raster',notes=notes))
                output_keys.append({'match':str(raw),'source':str(path)})
                report['sources'].append({'path':str(path),'kind':kind});save()
            if len(report['ignored'])>20 and feedback is not None:
                feedback.pushWarning(f"入力を無視: ほか {len(report['ignored'])-20} 件（詳細は input_report.json を参照）")
        else:
            gsi_datums=set()
            for path in c['inputs']:
                say(feedback,'Input: '+path)
                if c['input_type']=='gsi':
                    members=[]
                    if Path(path).suffix.lower()=='.zip':
                        with zipfile.ZipFile(path) as archive:
                            for entry in sorted(archive.infolist(),key=lambda e:e.filename):
                                if entry.is_dir() or not entry.filename.lower().endswith('.xml'):continue
                                if entry.file_size>256*1024*1024:raise ValueError('ZIP XML member exceeds 256 MiB')
                                # Members are read directly; never extract user-controlled paths.
                                members.append(entry.filename)
                                with archive.open(entry) as f:
                                    data=f.read(256*1024*1024+1)
                                for a,gt,srs,meta in parse_dem(data,c['max_input_pixels'],c['input_crs'],feedback):
                                    ordinal+=1
                                    raw=work/f'gsi_{ordinal:06d}.tif'
                                    crs=crs_of(srs,osr)
                                    if not crs.IsGeographic():raise ValueError('GSI input_crs must be geographic latitude/longitude')
                                    raster_write(raw,a,gt,crs,gdal)
                                    del a
                                    outputs.append(str(raw))
                                    output_keys.append({'match':str(raw),'source':path})
                                    report['sources'].append({'path':path,'member':entry.filename,**meta})
                                    gsi_datums.add(meta['original_srs'].lower())
                    else:
                        if Path(path).stat().st_size>256*1024*1024:raise ValueError('XML exceeds 256 MiB')
                        for a,gt,srs,meta in parse_dem(Path(path).read_bytes(),c['max_input_pixels'],c['input_crs'],feedback):
                            ordinal+=1
                            raw=work/f'gsi_{ordinal:06d}.tif';crs=crs_of(srs,osr)
                            if not crs.IsGeographic():raise ValueError('GSI input_crs must be geographic')
                            raster_write(raw,a,gt,crs,gdal);del a
                            outputs.append(str(raw))
                            output_keys.append({'match':str(raw),'source':path})
                            report['sources'].append({'path':path,**meta});gsi_datums.add(meta['original_srs'].lower())
                    if len(outputs)>c['max_input_files']:raise ValueError('Too many DEM members')
                else:
                    ordinal+=1;raw=path
                    if c['input_type']=='text':
                        raw=work/f'text_{ordinal:06d}.tif'
                        count=text_grid(path,raw,c,gdal,osr,feedback)
                        report['sources'].append({'path':path,'points':count})
                    else:report['sources'].append({'path':path})
                    if c['input_type']=='raster':
                        try:
                            aligned=normalize(raw,work/f'aligned_{ordinal:06d}.tif',c,gdal,osr,feedback,True,notes)
                        except NoDataCollisionError:
                            raise
                        except (ValueError, RuntimeError) as exc:
                            reason=(f'入力ラスターを読み込めません: {path}。ファイルが破損していないか、TIFF等の対応形式か、'
                                    f'単一バンドの標高データかを確認してください。GDAL詳細: {exc}')
                            report['ignored'].append({'path':str(path),'reason':str(exc)})
                            save()
                            if not c.get('skip_invalid_rasters',False):
                                raise ValueError(reason + '。処理を停止しました。') from exc
                            if feedback is not None and len(report['ignored'])<=20:
                                feedback.pushWarning(f'入力を無視: {path}。ファイル形式・破損・バンド数を確認してください。GDAL詳細: {exc}')
                            ordinal-=1
                            continue
                        outputs.append(aligned)
                        output_keys.append({'match':str(path),'source':str(path)})
                    else:
                        outputs.append(normalize(raw,work/f'aligned_{ordinal:06d}.tif',c,gdal,osr,feedback,False,notes))
                        output_keys.append({'match':str(raw),'source':str(path)})
                save()
            if c['input_type']=='raster' and len(report['ignored'])>20 and feedback is not None:
                feedback.pushWarning(f"入力を無視: ほか {len(report['ignored'])-20} 件（詳細は input_report.json を参照）")
            # A horizontal CRS override cannot make old/new vertical realizations agree.
            if any('jgd2024' in d for d in gsi_datums) and any('jgd2011' in d or 'jgd2000' in d for d in gsi_datums):
                raise ValueError('GSI old/new datum labels are mixed. Unify elevation realizations before merging.')
            if c['input_type']=='gsi' and outputs:
                group_info=[]
                grouped=normalize_gsi_groups(outputs,work,c,gdal,osr,feedback,notes,group_info)
                by_output=dict(zip(outputs,output_keys))
                output_keys=[]
                for info in group_info:
                    sources=[]
                    for member in info['files']:
                        source=by_output.get(member,{}).get('source')
                        if source and source not in sources:sources.append(source)
                    output_keys.append({'match':info['mosaic'],
                                        'source':sources[0] if len(sources)==1 else sources})
                outputs=grouped
        if any(isinstance(s,dict) and str(s.get('original_srs','')).lower() in
               ('fguuid:jgd2011.bl','fguuid:jgd2024.bl') for s in report['sources']):
            # r6: newer EPSG datasets label this horizontal CRS
            # JGD2024 instead of JGD2011. That is a name change only:
            # the CRS definition and the coordinate values are
            # unchanged (verified: WKT numeric structure and PROJ
            # transformation results are identical across dataset
            # versions). The vertical realization of the elevation
            # data is a separate matter (see README) and is not
            # converted by this mapping.
            report['crs_alias_note']=('GSI files declaring fguuid:jgd2011.bl or fguuid:jgd2024.bl are '
                'treated as EPSG:6668. Newer EPSG datasets label this horizontal CRS JGD2024 instead '
                'of JGD2011; that is a name change only - the CRS definition and coordinate values '
                'are unchanged. The vertical (elevation) realization of the source data is a '
                'separate matter and is not converted by this mapping.')
        if not outputs:
            ignored=report.get('ignored') or []
            if ignored:
                first='; '.join(f"{i['path']}: {i['reason']}" for i in ignored[:3])
                raise NoUsableInputError(f'使用可能なDEMが見つかりません（No usable DEMs found）: {len(ignored)} input(s) ignored; '
                                 f'first reasons: {first}')
            raise ValueError('使用可能なDEMが見つかりません（No usable DEMs found (XML may contain metadata only)）')
        fold_notes()
        collisions=report.get('nodata_value_collisions') or []
        collision_mode=nodata_collision_mode_of(c)
        if collisions and collision_mode!='stop':
            # Issue #67: only output-NoData collisions honour the
            # mode. Any input_declared / input_mask_revival entry
            # keeps the safety stop below, whatever the mode says.
            output_entries=[e for e in collisions if (e.get('role') or 'output')=='output']
            if len(output_entries)==len(collisions):
                if collision_mode=='overwrite':
                    report['nodata_collision_action']='overwritten'
                    _warn_collision_action(feedback,'overwrite',output_entries)
                    collisions=[]
                else:
                    colliding={str(e['source']) for e in output_entries}
                    kept_outputs=[];kept_keys=[];skipped=[];matched=set()
                    for output,key in zip(outputs,output_keys):
                        if key.get('match') in colliding:
                            matched.add(key['match'])
                            skipped.append({'source':key.get('source'),
                                            'prepared_raster':output,
                                            'collisions':[e for e in output_entries
                                                          if str(e['source'])==key['match']]})
                        else:
                            kept_outputs.append(output);kept_keys.append(key)
                    if matched==colliding:
                        outputs=kept_outputs;output_keys=kept_keys
                        report['nodata_collision_action']='skipped'
                        report['nodata_collision_skipped_inputs']=skipped
                        _warn_collision_action(feedback,'skip',output_entries)
                        collisions=[]
                        if not outputs:
                            listing='、'.join(str(item['source']) for item in skipped)
                            error=NoUsableInputError(
                                '使用可能なDEMが見つかりません（No usable DEMs found）: '
                                'nodata_collision_mode=skip により出力NoData衝突の入力を'
                                f'除外した結果、使用可能な入力が0件になりました。除外した入力: {listing}。'
                                '衝突の詳細は run.json の failure_detail（nodata_value_collisions）を参照してください。')
                            error.detail=[{k:v for k,v in e.items()
                                           if k not in ('nonfinite_cells','nodata_collision_cells')}
                                          for e in output_entries]
                            error.nodata_collision_skipped=True
                            error.skipped_inputs=skipped
                            raise error
                    # An unidentifiable colliding input cannot be
                    # skipped safely: fall through to the stop below.
        if collisions:
            # Issue #8 independent audit (2026-11-11): warning-and-
            # continue is not acceptable - a valid cell equal to the
            # output NoData value would be re-read as missing in the
            # deliverable. Stop here, after every source was scanned
            # so the report names each colliding input; the except
            # below records the run as failed in input_report.json.
            entries=[{k:v for k,v in e.items() if k not in ('nonfinite_cells','nodata_collision_cells')} for e in collisions]
            # The headline message describes the first entry's kind, so it
            # carries only that kind's subtotal: charging the other kind's
            # cells to it would misstate both the count and the remedy
            # (PR #27 review). The other kind, when present, is named
            # with its own subtotal; every entry stays in failure_detail.
            first=collisions[0]
            # Revival was added after the declared-NoData guard. For a mixed
            # scan keep the existing declared-NoData message as the headline,
            # even if a different input was scanned first.
            if any(entry.get('role')=='input_mask_revival' for entry in collisions):
                first=next((entry for entry in collisions if entry.get('role')=='input_declared'),first)
            first_role=first.get('role') or 'output'
            # The headline names the first entry's file, so its count is
            # that file's own cell count - never a multi-file subtotal
            # (PR #27 wording review: 'Bに6件' read as B alone holding 6
            # when B held 2 and the role subtotal was 6). A same-kind
            # subtotal across files is stated separately, as a subtotal.
            first_count=first['nodata_collision_cells']
            own=[e for e in collisions if (e.get('role') or 'output')==first_role]
            own_total=sum(e['nodata_collision_cells'] for e in own)
            other=[e for e in collisions if (e.get('role') or 'output')!=first_role]
            if first_role=='input_declared':
                error=input_mask_collision_error(first['source'],first['declared_nodata'],first_count,entries)
            elif first_role=='input_mask_revival':
                error=mask_revival_error(first,entries)
            else:
                error=nodata_collision_error(first['source'],output_nodata_of(c),first_count,entries)
            if len(collisions)>1:
                detail=error.detail
                extra=(f' ほか {len(collisions)-1} 件の入力でも衝突が検出されています'
                       '（詳細は input_report.json の nodata_value_collisions と run.json の failure_detail）。')
                if len(own)>1:
                    extra+=(f' なお、見出しと同種の衝突の小計は全入力で {own_total} 件です'
                            '（見出しの件数は先頭の入力ファイル分のみ）。')
                if other:
                    by_role={role:sum(e['nodata_collision_cells'] for e in other if e.get('role')==role)
                             for role in ('output','input_declared','input_mask_revival')}
                    if by_role['output']:
                        extra+=f" なお、出力NoData値との衝突も {by_role['output']} 件あります（詳細は同じ failure_detail）。"
                    if by_role['input_declared']:
                        label=('入力NoData（source_nodata上書きを含む）' if any(
                            e.get('role')=='input_declared' and e.get('effective_source_nodata_origin')=='override'
                            for e in other) else '入力の宣言NoData')
                        extra+=f" なお、{label}近傍の衝突も {by_role['input_declared']} 件あります（詳細は同じ failure_detail）。"
                    if by_role['input_mask_revival']:
                        extra+=f" なお、明示マスク無効セルの復活リスクも {by_role['input_mask_revival']} 件あります（詳細は同じ failure_detail）。"
                error=NoDataCollisionError(str(error)+extra)
                error.detail=detail
            if collision_mode!='stop':
                detail=error.detail
                error=NoDataCollisionError(str(error)+
                    ' なお、nodata_collision_mode の overwrite／skip は出力NoData衝突のみが対象で、'
                    '入力宣言NoData近傍・マスク復活・点群の衝突はこの設定でも停止します。')
                error.detail=detail
            raise error
        report.update(status='completed',prepared_rasters=outputs);save()
        return {**c,'inputs':outputs,'source_nodata':None},report
    except BaseException as exc:
        fold_notes()
        if isinstance(exc,NoDataCollisionError):
            _record_input_safety_stop(report,exc,save_report,feedback)
        else:
            report.update(status='cancelled' if feedback is not None and feedback.isCanceled() else 'failed',error=str(exc));save()
        raise
