"""Atomic internal diagnostic snapshots under an invocation-owned directory."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import stat
import secrets
import tempfile


def directory_identity(path):
    info = Path(path).lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('診断フォルダーは通常のディレクトリである必要があります')
    return info.st_dev, info.st_ino


def require_directory(path, identity):
    if directory_identity(path) != identity:
        raise OSError('診断フォルダーの所有を確認できません')


def save_snapshot(directory, identity, report):
    """Replace the previous complete snapshot only after the new one is flushed."""
    directory = Path(directory)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    require_directory(directory, identity)
    if os.rename in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW'):
        _save_descriptor_relative(directory, identity, payload)
        return
    if os.name != 'nt':
        raise OSError('診断保存先を安全に固定できない環境です')
    with _windows_directory_guard(directory, identity):
        _save_windows(directory, identity, payload)


@contextmanager
def _windows_directory_guard(directory, identity):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    invalid = ctypes.c_void_p(-1).value
    directory = directory.absolute()
    with ExitStack() as handles:
        for parent in (*reversed(directory.parents), directory):
            before = directory_identity(parent)
            # List and query the directory, deny delete-sharing, and do not open through a reparse point.
            handle = create(str(parent), 0x81, 3, None, 3, 0x02200000, None)
            if handle == invalid:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.callback(close, handle)
            require_directory(parent, before)
        require_directory(directory, identity)
        yield


def _save_windows(directory, identity, payload):
    target = directory / 'input_report.json'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=directory, prefix='.input-report-', delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        require_directory(directory, identity)
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            try:
                require_directory(directory, identity)
                temporary.unlink()
            except OSError:
                pass

def _save_descriptor_relative(directory, identity, payload):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != identity:
            raise OSError('診断フォルダーの所有を確認できません')
        name = '.input-report-' + secrets.token_hex(16)
        temporary = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600, dir_fd=fd)
        try:
            with os.fdopen(temporary, 'w', encoding='utf-8') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            require_directory(directory, identity)
            os.replace(name, 'input_report.json', src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(name, dir_fd=fd)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)
