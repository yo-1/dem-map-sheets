"""Publish a shareable allowlist alongside the internal processing record."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import uuid

from .input_sources import InputNotFoundError, NoDataCollisionError

MANIFEST_NAME = 'run_manifest.json'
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
WARNING_CODES = ('all_nodata_output', 'provenance_incomplete')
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


def _checked_stat(path, *, directory):
    info = path.lstat()
    correct_kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    reparse = getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not correct_kind or reparse:
        raise OSError('unsafe shared manifest path')
    return info


def _check_root(root, identity):
    if identity is None or '..' in root.parts:
        raise OSError('shared manifest root ownership cannot be confirmed')
    for ancestor in reversed(root.parents):
        _checked_stat(ancestor, directory=True)
    info = _checked_stat(root, directory=True)
    if (info.st_dev, info.st_ino) != identity:
        raise OSError('shared manifest root was replaced')


@contextmanager
def _owned_root(root, identity):
    _check_root(root, identity)
    descriptor = None
    if os.name == 'posix':
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if descriptor is not None:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != identity:
                raise OSError('shared manifest root was replaced')
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _unlink(root, name, descriptor):
    try:
        if descriptor is None:
            (root / name).unlink()
        else:
            os.unlink(name, dir_fd=descriptor)
    except FileNotFoundError:
        pass


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _opened_output_matches(path_info, file_info, size, *, windows):
    if path_info.st_nlink != 1 or path_info.st_size != size or file_info.st_size != size:
        return False
    # Windows lstat() and the CRT-backed fstat() may use different file
    # identifiers. Compare each with a later sample from the same API.
    return windows or os.path.samestat(path_info, file_info)


def _verify_output(root, name, size, digest, descriptor):
    path = root / name
    parent_fd = None
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    if path.parent != root:
        _checked_stat(path.parent, directory=True)
        if descriptor is not None:
            parent_fd = os.open(path.parent.name, flags | os.O_DIRECTORY, dir_fd=descriptor)
    try:
        info = _checked_stat(path, directory=False)
        directory = parent_fd if parent_fd is not None else descriptor
        fd = os.open(path if directory is None else path.name, flags, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not _opened_output_matches(info, opened, size, windows=os.name == 'nt'):
                raise OSError('shared output identity or size changed')
            computed = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                computed.update(block)
            if (_signature(opened) != _signature(os.fstat(stream.fileno()))
                    or computed.hexdigest() != digest
                    or _signature(info) != _signature(_checked_stat(path, directory=False))):
                raise OSError('shared output changed after recording')
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def _outputs(record, root, descriptor):
    output = {}
    for item in record.get('provenance', {}).get('outputs', []):
        name, digest, size = item.get('path'), item.get('sha256'), item.get('bytes')
        if not (_matches(OUTPUT_NAME, name) and _matches(r'[0-9a-f]{64}', digest)
                and type(size) is int and size >= 0):
            continue
        _verify_output(root, name, size, digest, descriptor)
        output[name] = {'path': name, 'sha256': digest, 'bytes': size}
    return [output[name] for name in sorted(output)]


def _build(record, root, code, descriptor):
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
    result['outputs'] = _outputs(record, root, descriptor) if result['shareable'] else []
    return result


def publish_manifest(out, identity, record, code=None, *, warn):
    """Atomically publish from a finalized internal record, or warn on failure."""
    root = Path(out).absolute()
    temp = '.run_manifest-' + uuid.uuid4().hex
    try:
        with _owned_root(root, identity) as descriptor:
            # Invalidate a stale publication before reading/building a new one.
            _unlink(root, MANIFEST_NAME, descriptor)
            _checked_stat(root / 'run.json', directory=False)
            data = _build(record, root, code, descriptor)
            if data is None:
                return
            _check_root(root, identity)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
            path = root / temp if descriptor is None else temp
            fd = os.open(path, flags, 0o600, dir_fd=descriptor)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(data, stream, ensure_ascii=True, allow_nan=False, indent=2)
                    stream.write('\n')
                _check_root(root, identity)
                if descriptor is None:
                    os.replace(root / temp, root / MANIFEST_NAME)
                else:
                    os.replace(temp, MANIFEST_NAME, src_dir_fd=descriptor, dst_dir_fd=descriptor)
            finally:
                if descriptor is None:
                    _check_root(root, identity)
                _unlink(root, temp, descriptor)
    except (OSError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        warn(f'共有用 run_manifest.json を保存できませんでした: {exc}')
