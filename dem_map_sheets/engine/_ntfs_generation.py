"""Write a generation file relative to an already verified NTFS directory handle."""

import ctypes
from ctypes import wintypes
import re
import secrets


class _UnicodeString(ctypes.Structure):
    _fields_ = [('length', wintypes.USHORT), ('capacity', wintypes.USHORT),
                ('buffer', wintypes.LPWSTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [('length', wintypes.ULONG), ('root', wintypes.HANDLE),
                ('name', ctypes.POINTER(_UnicodeString)), ('flags', wintypes.ULONG),
                ('security_descriptor', wintypes.LPVOID), ('security_quality', wintypes.LPVOID)]


class _IoStatus(ctypes.Structure):
    _fields_ = [('status_or_pointer', ctypes.c_void_p), ('information', ctypes.c_size_t)]


class _RenameHeader(ctypes.Structure):
    _fields_ = [('replace', ctypes.c_ubyte), ('root', wintypes.HANDLE),
                ('filename_length', wintypes.ULONG), ('filename', wintypes.WCHAR * 1)]


def _bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


def _check_status(status, operation):
    if status != 0:
        raise OSError(f'{operation}: NTSTATUS 0x{status & 0xffffffff:08x}')


def commit_generation(parent, filename, payload):
    """Publish a complete file without replacing any existing entry.

    The caller must hold a verified local NTFS directory handle throughout.
    A failure discards the temporary file by handle.
    """
    if not re.fullmatch(r'[a-z][a-z0-9_.-]{0,63}', filename) or filename.endswith('.'):
        raise ValueError('invalid publication filename')
    if not isinstance(payload, bytes) or not 0 < len(payload) <= 16 * 1024 * 1024:
        raise ValueError('invalid publication payload')

    native = ctypes.WinDLL('ntdll')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = _bind(native, 'NtCreateFile', wintypes.LONG,
                   ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
                   ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatus),
                   wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
                   wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG)
    set_info = _bind(native, 'NtSetInformationFile', wintypes.LONG,
                     wintypes.HANDLE, ctypes.POINTER(_IoStatus), wintypes.LPVOID,
                     wintypes.ULONG, wintypes.ULONG)
    write = _bind(kernel, 'WriteFile', wintypes.BOOL, wintypes.HANDLE, wintypes.LPVOID,
                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)
    flush = _bind(kernel, 'FlushFileBuffers', wintypes.BOOL, wintypes.HANDLE)
    close = _bind(kernel, 'CloseHandle', wintypes.BOOL, wintypes.HANDLE)

    temporary = 'manifest-' + secrets.token_hex(16) + '.tmp'
    name_buffer = ctypes.create_unicode_buffer(temporary)
    name = _UnicodeString(len(temporary.encode('utf-16-le')), ctypes.sizeof(name_buffer),
                          ctypes.cast(name_buffer, wintypes.LPWSTR))
    attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                  ctypes.pointer(name), 0x40)
    io = _IoStatus()
    handle = wintypes.HANDLE()
    # GENERIC_WRITE | DELETE | SYNCHRONIZE, exclusive FILE_CREATE,
    # FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT | FILE_NON_DIRECTORY_FILE.
    _check_status(create(ctypes.byref(handle), 0x40110000, ctypes.byref(attributes),
                         ctypes.byref(io), None, 0x80, 0, 2, 0x00200060, None, 0),
                  'NtCreateFile')
    try:
        written = wintypes.DWORD()
        if not write(handle, ctypes.create_string_buffer(payload), len(payload),
                     ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != len(payload):
            raise OSError('short NTFS publication write')
        if not flush(handle):
            raise ctypes.WinError(ctypes.get_last_error())

        encoded = filename.encode('utf-16-le')
        offset = _RenameHeader.filename.offset
        info = ctypes.create_string_buffer(max(ctypes.sizeof(_RenameHeader), offset + len(encoded)))
        header = _RenameHeader.from_buffer(info)
        header.root = parent
        header.filename_length = len(encoded)
        ctypes.memmove(ctypes.addressof(info) + offset, encoded, len(encoded))
        # FileRenameInformation with ReplaceIfExists left false.
        _check_status(set_info(handle, ctypes.byref(io), info, len(info), 10), 'FileRenameInformation')
    except BaseException:
        # FileDispositionInformation requests deletion of this handle's file.
        # If cleanup is denied, the random staging name remains unpublished.
        disposition = ctypes.c_ubyte(1)
        set_info(handle, ctypes.byref(io), ctypes.byref(disposition), ctypes.sizeof(disposition), 13)
        raise
    finally:
        close(handle)
