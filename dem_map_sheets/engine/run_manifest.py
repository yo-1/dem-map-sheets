"""Publish a shareable allowlist alongside the internal processing record."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

from .input_sources import InputNotFoundError, NoDataCollisionError

MANIFEST_NAME = 'run_manifest.json'
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
REFERENCE_KEYS = frozenset(('run_id', 'path', 'sha256', 'bytes'))
OUTPUT_NAME = (
    r'01_source_dem/dem_[0-9]{5,}\.tif|02_merged_dem\.tif|'
    r'02_merged_sheets/(?:0[1-9]|1[0-9])[A-T][A-H][0-9]{2}[1-4]\.tif|'
    r'03_terrainrgb_xyz/xyz\.json')
VERSIONS = {
    key: r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'
    for key in ('gdal', 'proj', 'python', 'numpy', 'qgis')
}
VERSIONS.update(plugin=r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-rc[0-9]{1,4})?',
                pdal=r'pdal [0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}',
                commit=r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
VERTICAL_CODES = {
    '測地成果2011（標高）': 'jgd2011_height',
    '測地成果2024（標高）': 'jgd2024_height',
}
WARNING_CODES = ('all_nodata_output', 'provenance_incomplete',
                 'nodata_collision_overwritten', 'nodata_collision_skipped')
FAILURE_CODES = frozenset(('input_mask_revival', 'nodata_collision', 'input_not_found',
                           'post_process_failed', 'cancelled', 'unknown'))


def failure_code(status, exception, *, post_process=False):
    if status == 'cancelled':
        return 'cancelled'
    if post_process:
        return 'post_process_failed'
    if isinstance(exception, NoDataCollisionError):
        detail = getattr(exception, 'detail', ())
        if isinstance(detail, (list, tuple)) and any(
                isinstance(entry, dict) and entry.get('role') == 'input_mask_revival'
                for entry in detail):
            return 'input_mask_revival'
        return 'nodata_collision'
    if isinstance(exception, InputNotFoundError):
        return 'input_not_found'
    return 'unknown'


def _matches(pattern, value):
    return isinstance(value, str) and len(value) <= 64 and re.fullmatch(pattern, value, re.ASCII)


def _ordinary_info(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('共有パスにリンクまたは再解析ポイントがあります')
    return info


def _directory(path):
    info = _ordinary_info(path)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError('共有フォルダーの種別を確認できません')
    return info


def _identity(info):
    return info.st_dev, info.st_ino


def _require_directory(path, expected):
    if _identity(_directory(path)) != expected:
        raise OSError('共有フォルダーが置き換えられました')


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_verified(path, size, digest, *, collect=False):
    before = _ordinary_info(path)
    if not stat.S_ISREG(before.st_mode) or before.st_size != size:
        raise OSError('共有ファイルの種別またはサイズが一致しません')
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or opened.st_size != size:
            raise OSError('共有ファイルが開く前に変更されました')
        checksum = hashlib.sha256()
        data = bytearray()
        remaining = size
        while remaining:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                raise OSError('共有ファイルが途中で短くなりました')
            checksum.update(block)
            remaining -= len(block)
            if collect:
                data.extend(block)
        if (stream.read(1) or checksum.hexdigest() != digest
                or _signature(opened) != _signature(os.fstat(stream.fileno()))
                or _signature(before) != _signature(_ordinary_info(path))):
            raise OSError('共有ファイルが記録後に変更されました')
        return bytes(data)


def _verify_output(name, size, digest, root):
    path = root / name
    parent = path.parent
    expected = _identity(_directory(parent))
    _read_verified(path, size, digest)
    _require_directory(parent, expected)


def _outputs(record, root):
    output = {}
    for item in record.get('provenance', {}).get('outputs', []):
        name, digest, size = item.get('path'), item.get('sha256'), item.get('bytes')
        if not (_matches(OUTPUT_NAME, name) and _matches(r'[0-9a-f]{64}', digest)
                and type(size) is int and size >= 0):
            continue
        _verify_output(name, size, digest, root)
        output[name] = {'path': name, 'sha256': digest, 'bytes': size}
    return [output[name] for name in sorted(output)]


def _build(record, code, root):
    status = record['status']
    if status == 'completed':
        if not all(key in record for key in ('merged_dem', 'source_dems', 'work_retained')):
            return None
        code = None
    elif status in ('failed', 'cancelled'):
        if not ('work_retained' in record or 'outputs_present' in record):
            return None
        code = ('cancelled' if status == 'cancelled'
                else code if code in FAILURE_CODES - {'cancelled'} else 'unknown')
    else:
        return None

    result = dict(schema_version=1, status=status, shareable=status == 'completed',
                  qa_status='not_evaluated', failure_code=code)
    for key in ('cell_size', 'output_nodata'):
        value = record.get(key)
        if type(value) in (int, float) and math.isfinite(value) and (key != 'cell_size' or value > 0):
            result[key] = value
    count = record.get('source_count')
    if type(count) is int and count >= 0:
        result['source_count'] = count
    priority = record.get('merge_priority')
    if priority in ('first', 'last', 'auto'):
        result['merge_priority'] = priority
    crs = record.get('target_crs')
    if _matches(r'EPSG:[1-9][0-9]{0,7}', crs):
        result['target_crs'] = crs
    vertical = record.get('vertical_reference')
    if isinstance(vertical, str) and vertical in VERTICAL_CODES:
        result['vertical_reference'] = VERTICAL_CODES[vertical]
    environment = record.get('provenance', {}).get('environment', {})
    result['environment'] = {key: environment[key] for key, pattern in VERSIONS.items()
                             if _matches(pattern, environment.get(key))}
    result['warnings'] = [key for key in WARNING_CODES if key in record.get('warnings', ())]
    result['outputs'] = _outputs(record, root) if result['shareable'] else []
    return result


def _require_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(f'既存ファイルのため確定できません: {path.name}')


def _reject_legacy(root):
    try:
        _require_absent(root / MANIFEST_NAME)
    except FileExistsError as exc:
        raise OSError('旧 run_manifest.json が残っています。今回の共有参照はありません') from exc


def _generation_path(run_id):
    return f'shared/{run_id}/{MANIFEST_NAME}'


def _commit_generation(directory, payload):
    # Only the invocation that exclusively created this generation writes here.
    # This check protects existing entries in ordinary use, not adversarial races.
    identity = _identity(_directory(directory))
    destination = directory / MANIFEST_NAME
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix='.manifest-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _require_directory(directory, identity)
        _require_absent(destination)
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            try:
                _require_directory(directory, identity)
                temporary.unlink()
            except OSError:
                pass


def publish_manifest(out, identity, record, code=None, *, warn):
    """Return a success-only reference for this run's verified publication."""
    root = Path(out).absolute()
    try:
        if identity is None:
            raise OSError('出力フォルダーの所有を確認できません')
        _require_directory(root, identity)
        _reject_legacy(root)
        if not stat.S_ISREG(_ordinary_info(root / 'run.json').st_mode):
            raise OSError('内部記録の種別を確認できません')
        data = _build(record, code, root)
        if data is None:
            return None
        run_id = secrets.token_hex(16)
        data['run_id'] = run_id
        payload = (json.dumps(data, ensure_ascii=True, allow_nan=False, indent=2) + '\n').encode('ascii')
        if len(payload) > MAX_MANIFEST_BYTES:
            raise OSError('共有用ファイルのサイズ上限を超えました')
        _require_directory(root, identity)
        shared = root / 'shared'
        shared.mkdir()
        shared_info = _identity(_directory(shared))
        generation = shared / run_id
        generation.mkdir()
        generation_info = _identity(_directory(generation))
        _commit_generation(generation, payload)
        digest = hashlib.sha256(payload).hexdigest()
        _require_directory(root, identity)
        _require_directory(shared, shared_info)
        _require_directory(generation, generation_info)
        _reject_legacy(root)
        _read_verified(generation / MANIFEST_NAME, len(payload), digest)
        if data['shareable']:
            return {'run_id': run_id, 'path': _generation_path(run_id),
                    'sha256': digest, 'bytes': len(payload)}
    except (OSError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        warn(f'共有不可（今回の共有参照なし。旧固定名は無効）: {exc}')
    return None


def verify_publication(out, reference):
    """Validate a trusted invocation's reference and its listed artifacts."""
    if not isinstance(reference, dict) or reference.keys() != REFERENCE_KEYS:
        raise ValueError('invalid shared manifest reference')
    run_id = reference.get('run_id')
    size = reference.get('bytes')
    digest = reference.get('sha256')
    if (not _matches(r'[0-9a-f]{32}', run_id) or reference.get('path') != _generation_path(run_id)
            or type(size) is not int or not 0 < size <= MAX_MANIFEST_BYTES
            or not _matches(r'[0-9a-f]{64}', digest)):
        raise ValueError('invalid shared manifest reference')
    root = Path(out).absolute()
    root_info = _identity(_directory(root))
    _reject_legacy(root)
    shared = root / 'shared'
    shared_info = _identity(_directory(shared))
    generation = shared / run_id
    generation_info = _identity(_directory(generation))
    manifest = generation / MANIFEST_NAME
    data = json.loads(_read_verified(manifest, size, digest, collect=True))
    if (data.get('run_id') != run_id or data.get('schema_version') != 1
            or data.get('status') != 'completed' or data.get('shareable') is not True):
        raise ValueError('manifest does not identify a successful publication')
    for output in data['outputs']:
        name, output_size, output_digest = output['path'], output['bytes'], output['sha256']
        if (not _matches(OUTPUT_NAME, name) or type(output_size) is not int or output_size < 0
                or not _matches(r'[0-9a-f]{64}', output_digest)):
            raise ValueError('invalid shared artifact reference')
        _verify_output(name, output_size, output_digest, root)
    _require_directory(root, root_info)
    _require_directory(shared, shared_info)
    _require_directory(generation, generation_info)
    _reject_legacy(root)
    return data
