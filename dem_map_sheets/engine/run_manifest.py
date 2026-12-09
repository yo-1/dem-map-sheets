"""Publish a shareable allowlist alongside the internal processing record."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys

from . import _windows_manifest as windows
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


@contextmanager
def _directory(name, parent=None):
    if isinstance(parent, Path):
        path = parent / name
        if not stat.S_ISDIR(windows.ordinary_info(path).st_mode):
            raise OSError('共有フォルダーの種別を確認できません')
        yield path
        return
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _directory_info(fd):
    return windows.ordinary_info(fd) if isinstance(fd, Path) else os.fstat(fd)


def _mount(fd):
    if isinstance(fd, Path):
        return _directory_info(fd).st_dev
    with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as stream:
        for line in stream:
            if line.startswith('mnt_id:'):
                return line.split()[1]
    raise OSError('cannot verify mount identity')


def _local_filesystem(fd):
    mount = _mount(fd)
    with open('/proc/self/mountinfo', encoding='utf-8') as stream:
        for line in stream:
            before, after = line.split(' - ', 1)
            if before.split()[0] == mount and after.split()[0] in ('ext4', 'tmpfs'):
                return mount
    raise OSError('出力ファイルシステムの安全性を確認できません')


@contextmanager
def _owned_root(root, identity=None):
    if _windows_enabled():
        info = windows.root_volume(root)
        if identity is not None and (info.st_dev, info.st_ino) != identity:
            raise OSError('出力フォルダーが置き換えられました')
        yield root, info.st_dev
        return
    if sys.platform != 'linux' or not hasattr(os, 'O_TMPFILE'):
        raise OSError('この環境の安全な共有ファイル操作は検証されていません')
    if '..' in root.parts:
        raise OSError('出力パスの所有を確認できません')
    with ExitStack() as stack:
        fd = stack.enter_context(_directory(root.anchor))
        for part in root.parts[1:]:
            fd = stack.enter_context(_directory(part, fd))
        info = os.fstat(fd)
        if identity is not None and (info.st_dev, info.st_ino) != identity:
            raise OSError('出力フォルダーが置き換えられました')
        yield fd, _local_filesystem(fd)


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _named_stat(fd, name):
    if isinstance(fd, Path):
        return windows.ordinary_info(fd / name)
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _read_verified(fd, name, size, digest, mount, *, collect=False):
    before = _named_stat(fd, name)
    if not stat.S_ISREG(before.st_mode):
        raise OSError('共有ファイルの種別を確認できません')
    if isinstance(fd, Path):
        stream = (fd / name).open('rb')
    else:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        stream = os.fdopen(os.open(name, flags, dir_fd=fd), 'rb')
    with stream:
        opened = os.fstat(stream.fileno())
        opened_mount = opened.st_dev if isinstance(fd, Path) else _mount(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                opened.st_size != size or not os.path.samestat(before, opened) or
                opened_mount != mount):
            raise OSError('共有ファイルの種別・サイズ・マウントが一致しません')
        checksum = hashlib.sha256()
        data = bytearray()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
            if collect:
                data.extend(block)
        # Windows path stat and descriptor stat can expose distinct creation/change times.
        # Compare each source to its own baseline; the inode and volume were matched above.
        named_baseline = before if isinstance(fd, Path) else opened
        if (checksum.hexdigest() != digest
                or _signature(opened) != _signature(os.fstat(stream.fileno()))
                or _signature(named_baseline) != _signature(_named_stat(fd, name))):
            raise OSError('共有ファイルが記録後に変更されました')
        return bytes(data)


def _verify_output(name, size, digest, descriptor, mount):
    components = name.split('/')
    if len(components) == 1:
        _read_verified(descriptor, name, size, digest, mount)
        return
    with _directory(components[0], descriptor) as child:
        expected = _directory_info(child)
        if _mount(child) != mount:
            raise OSError('成果物が別のマウントにあります')
        _read_verified(child, components[1], size, digest, mount)
        if not os.path.samestat(expected, _named_stat(descriptor, components[0])):
            raise OSError('成果物のフォルダーが置き換えられました')


def _outputs(record, descriptor, mount):
    output = {}
    for item in record.get('provenance', {}).get('outputs', []):
        name, digest, size = item.get('path'), item.get('sha256'), item.get('bytes')
        if not (_matches(OUTPUT_NAME, name) and _matches(r'[0-9a-f]{64}', digest)
                and type(size) is int and size >= 0):
            continue
        _verify_output(name, size, digest, descriptor, mount)
        output[name] = {'path': name, 'sha256': digest, 'bytes': size}
    return [output[name] for name in sorted(output)]


def _build(record, code, descriptor, mount):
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
    result['outputs'] = _outputs(record, descriptor, mount) if result['shareable'] else []
    return result


def _reject_legacy(fd):
    try:
        _named_stat(fd, MANIFEST_NAME)
    except FileNotFoundError:
        return
    raise OSError('旧 run_manifest.json が残っています。今回の共有参照はありません')


def _generation_path(run_id):
    return f'shared/{run_id}/{MANIFEST_NAME}'


@contextmanager
def _new_private_directory(name, parent, mount):
    if isinstance(parent, Path):
        (parent / name).mkdir(mode=0o700)
    else:
        os.mkdir(name, 0o700, dir_fd=parent)
    expected = _named_stat(parent, name)
    with _directory(name, parent) as fd:
        info = _directory_info(fd)
        if (not os.path.samestat(expected, info) or _mount(fd) != mount
                or (not isinstance(fd, Path) and
                    (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise OSError('共有フォルダーの所有を確認できません')
        yield fd


def _commit_generation(fd, payload):
    if isinstance(fd, Path):
        windows.commit_generation(fd, MANIFEST_NAME, payload)
        return
    # Publish the same anonymous inode whose contents were written.
    # linkat through the kernel's fd alias is non-overwriting.
    flags = os.O_WRONLY | os.O_TMPFILE
    with os.fdopen(os.open('.', flags, 0o600, dir_fd=fd), 'wb') as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(f'/proc/self/fd/{stream.fileno()}', MANIFEST_NAME,
                dst_dir_fd=fd, follow_symlinks=True)


def print_publication_notice(message):
    try:
        print(message)
    except UnicodeEncodeError:
        if message == WINDOWS_OPT_IN_NOTICE:
            print('Windows shared manifest is disabled. Normal output access is preserved.')
            return
        if message == windows.SCOPE_NOTICE:
            print('Windows shared manifests require private local NTFS. Concurrent third-party '
                  'path replacement protection is tracked in Issue #57.')
            return
        print('Shared output is unavailable on this platform. No reference was issued. '
              'Legacy run_manifest.json is not valid publication evidence.')


def _windows_enabled():
    return sys.platform == 'win32' and os.name == 'nt'


WINDOWS_OPT_IN_NOTICE = ('Windows の共有用 manifest を作成していません。'
                         '通常の出力アクセス権を維持しています。'
                         '生成するには Windows 専用の共有オプションを有効にしてください。')


def publish_manifest(out, identity, record, code=None, *, warn,
                     inform=print_publication_notice, windows_private=True):
    """Return a success-only reference for this run's verified publication."""
    if _windows_enabled() and not windows_private:
        if record.get('status') == 'completed':
            inform(WINDOWS_OPT_IN_NOTICE)
        return None
    if not _windows_enabled() and (sys.platform != 'linux' or not hasattr(os, 'O_TMPFILE')):
        inform('この環境では共有出力を利用できません。今回の共有参照はありません。'
               '旧固定名 run_manifest.json は共有証跡として無効です。')
        return None
    root = Path(out).absolute()
    try:
        if identity is None:
            raise OSError('出力フォルダーの所有を確認できません')
        with _owned_root(root, identity) as (fd, mount):
            _reject_legacy(fd)
            root_info = _directory_info(fd)
            if (not isinstance(fd, Path) and
                    (root_info.st_uid != os.geteuid() or root_info.st_mode & 0o022)):
                raise OSError('出力フォルダーの書込み権限を安全と判断できません')
            if not stat.S_ISREG(_named_stat(fd, 'run.json').st_mode):
                raise OSError('内部記録の種別を確認できません')
            data = _build(record, code, fd, mount)
            if data is None:
                return None
            run_id = secrets.token_hex(16)
            data['run_id'] = run_id
            payload = (json.dumps(data, ensure_ascii=True, allow_nan=False, indent=2) + '\n').encode('ascii')
            if len(payload) > MAX_MANIFEST_BYTES:
                raise OSError('共有用ファイルのサイズ上限を超えました')
            # The engine reserves each result root exclusively with mkdir.
            with _new_private_directory('shared', fd, mount) as shared:
                shared_info = _directory_info(shared)
                with _new_private_directory(run_id, shared, mount) as generation:
                    generation_info = _directory_info(generation)
                    _commit_generation(generation, payload)
                    digest = hashlib.sha256(payload).hexdigest()
                    with _owned_root(root, identity) as (current, current_mount):
                        _reject_legacy(current)
                        if (current_mount != mount or
                                not os.path.samestat(shared_info, _named_stat(current, 'shared')) or
                                not os.path.samestat(generation_info, _named_stat(shared, run_id))):
                            raise OSError('共有フォルダーが置き換えられました')
                        _read_verified(generation, MANIFEST_NAME, len(payload), digest, mount)
            if data['shareable']:
                if isinstance(fd, Path):
                    inform(windows.SCOPE_NOTICE)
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
    with _owned_root(Path(out).absolute()) as (fd, mount):
        _reject_legacy(fd)
        with _directory('shared', fd) as shared, _directory(run_id, shared) as generation:
            shared_info = _directory_info(shared)
            generation_info = _directory_info(generation)
            if _mount(shared) != mount or _mount(generation) != mount:
                raise OSError('公開世代が別のマウントにあります')
            data = json.loads(_read_verified(generation, MANIFEST_NAME, size, digest, mount, collect=True))
            if (data.get('run_id') != run_id or data.get('schema_version') != 1
                    or data.get('status') != 'completed' or data.get('shareable') is not True):
                raise ValueError('manifest does not identify a successful publication')
            for output in data['outputs']:
                name, output_size, output_digest = output['path'], output['bytes'], output['sha256']
                if (not _matches(OUTPUT_NAME, name) or type(output_size) is not int or output_size < 0
                        or not _matches(r'[0-9a-f]{64}', output_digest)):
                    raise ValueError('invalid shared artifact reference')
                _verify_output(name, output_size, output_digest, fd, mount)
            info = _directory_info(fd)
            with _owned_root(Path(out).absolute(), (info.st_dev, info.st_ino)) as (current, current_mount):
                _reject_legacy(current)
                if (current_mount != mount
                        or not os.path.samestat(shared_info, _named_stat(current, 'shared'))
                        or not os.path.samestat(generation_info, _named_stat(shared, run_id))):
                    raise OSError('共有フォルダーが置き換えられました')
                _read_verified(generation, MANIFEST_NAME, size, digest, mount)
        return data
