"""Ordinary shared-manifest publication in a private local NTFS tree."""
import ctypes
from ctypes import wintypes
import os
import re
import stat
import tempfile


SCOPE_NOTICE = ('Windows 共有用 manifest は私有ローカル NTFS 用です。'
                '第三者による同時差替えへの完全な保証は Issue #57 の範囲です。')


def ordinary_info(path):
    info = path.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError('共有パスに再解析ポイントがあります')
    return info


def root_volume(root):
    if not re.fullmatch(r'[A-Za-z]:', root.drive) or '..' in root.parts:
        raise OSError('共有先はローカルドライブ上の正規パスが必要です')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    if drive_type(root.anchor) != 3:  # DRIVE_FIXED
        raise OSError('共有先は固定ローカルドライブが必要です')
    volume = kernel.GetVolumeInformationW
    volume.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                       wintypes.LPWSTR, wintypes.DWORD]
    volume.restype = wintypes.BOOL
    fs = ctypes.create_unicode_buffer(32)
    if not volume(root.anchor, None, 0, None, None, None, fs, len(fs)):
        raise ctypes.WinError(ctypes.get_last_error())
    if fs.value != 'NTFS':
        raise OSError('共有先は NTFS が必要です')
    for directory in (*reversed(root.parents), root):
        if not stat.S_ISDIR(ordinary_info(directory).st_mode):
            raise OSError('共有フォルダーの種別を確認できません')
    require_private_root(root)
    return ordinary_info(root)


def require_private_root(root):
    """Accept only DACLs granting access to the owner and local administrators."""
    security = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    get_security = security.GetNamedSecurityInfoW
    get_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                             wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID)]
    get_security.restype = wintypes.DWORD
    to_sddl = security.ConvertSecurityDescriptorToStringSecurityDescriptorW
    to_sddl.argtypes = [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                        ctypes.POINTER(wintypes.LPWSTR), wintypes.LPVOID]
    to_sddl.restype = wintypes.BOOL
    free = kernel.LocalFree
    free.argtypes = [wintypes.LPVOID]
    free.restype = wintypes.LPVOID
    descriptor = wintypes.LPVOID()
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION.
    status = get_security(str(root), 1, 5, None, None, None, None, ctypes.byref(descriptor))
    if status:
        raise ctypes.WinError(status)
    try:
        view = wintypes.LPWSTR()
        if not to_sddl(descriptor, 1, 5, ctypes.byref(view), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            sddl = view.value
        finally:
            free(view)
    finally:
        free(descriptor)

    match = re.fullmatch(r'O:([^:()]+)D:[A-Z]*((?:\([^()]+\))+)', sddl)
    if match is None:
        raise OSError('共有先の私有 ACL を確認できません')
    owner, acl = match.groups()
    for ace in re.findall(r'\(([^()]+)\)', acl):
        fields = ace.split(';')
        if len(fields) != 6 or fields[0] not in ('A', 'D'):
            raise OSError('共有先の私有 ACL を確認できません')
        if fields[0] == 'A' and fields[5] not in (owner, 'OW', 'SY', 'BA'):
            raise OSError('共有先は利用者専用 ACL が必要です')


def commit_generation(directory, name, payload):
    """Flush a fresh staging file, then rename without replacing on Windows."""
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.manifest-', delete=False) as stream:
        temporary = stream.name
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            os.unlink(temporary)
            raise
    try:
        # On Windows rename fails when the destination already exists.
        os.rename(temporary, directory / name)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
