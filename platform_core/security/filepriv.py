"""Owner-only file permissions that work on POSIX and Windows.

Two operating systems, two mechanisms, one guarantee: a file holding a password hash, a session
digest, or the audit trail is readable only by the account that owns it.

* **POSIX** — the file is ``chmod 0600``.
* **Windows** — ``chmod`` only toggles the read-only attribute; it does not restrict access at all.
  The file is given an explicit, **protected** DACL (no inherited entries) granting full control only
  to *Owner Rights*, ``SYSTEM`` and *Built-in Administrators*. ``OW`` is the SDDL SID for the object
  owner, so the ACE follows the file if ownership changes.

Both paths are *verified*, not assumed: :func:`is_owner_only` inspects the effective mode bits (POSIX)
or enumerates every ACE in the DACL (Windows). Anything else — a missing DACL, an unprotected DACL
that inherits from a shared parent directory, an allow ACE for another user or group — fails the
check. Tests assert on that outcome.

The Windows calls use ``ctypes`` against ``advapi32``/``kernel32`` directly: no extra dependency, and
the same functions the operating system's own tools use.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
from ctypes import wintypes
from pathlib import Path
from typing import Any, ClassVar, Final

#: The POSIX permission for a owner-only file.
POSIX_MODE: Final[int] = 0o600

#: SDDL for a private Windows file:
#:
#: * ``D:``  — this is a DACL
#: * ``P``   — protected: do not inherit ACEs from the parent directory
#: * ``FA``  — file all access (read, write, execute, delete, change permissions, take ownership)
#: * ``OW``  — Owner Rights (S-1-3-4): the object's owner
#: * ``SY``  — Local System (S-1-5-18)
#: * ``BA``  — Built-in Administrators (S-1-5-32-544)
WINDOWS_PRIVATE_SDDL: Final[str] = "D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)"

#: Well-known SIDs that are always acceptable on a private Windows file (besides the owner's own
#: SID, which is read from the file's security descriptor).
_WINDOWS_TRUSTED_SIDS: Final[frozenset[str]] = frozenset(
    {
        "S-1-5-18",  # LOCAL SYSTEM
        "S-1-5-32-544",  # BUILTIN\Administrators
        "S-1-3-4",  # OWNER RIGHTS
    }
)

# Windows constants (advapi32).
_SE_FILE_OBJECT: Final[int] = 1
_OWNER_SECURITY_INFORMATION: Final[int] = 0x00000001
_DACL_SECURITY_INFORMATION: Final[int] = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION: Final[int] = 0x80000000
_SE_DACL_PROTECTED: Final[int] = 0x1000
_ACL_SIZE_INFORMATION_CLASS: Final[int] = 2
_ACCESS_ALLOWED_ACE_TYPE: Final[int] = 0
_ACCESS_DENIED_ACE_TYPE: Final[int] = 1
_SDDL_REVISION_1: Final[int] = 1

#: Lazy cache for the Win32 bindings (only ever populated on Windows).
_WIN32: dict[str, Any] = {}


# Structures used to read an ACL. ``ctypes.wintypes`` imports on every platform, so they live at
# module level and the SID-pointer arithmetic below is unit-tested on Linux as well as Windows.
class _AclSizeInformation(ctypes.Structure):
    _fields_: ClassVar[list[tuple[str, Any]]] = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class _AceHeader(ctypes.Structure):
    _fields_: ClassVar[list[tuple[str, Any]]] = [
        ("AceType", wintypes.BYTE),
        ("AceFlags", wintypes.BYTE),
        ("AceSize", wintypes.WORD),
    ]


class _AccessAllowedAce(ctypes.Structure):
    _fields_: ClassVar[list[tuple[str, Any]]] = [
        ("Header", _AceHeader),
        ("Mask", wintypes.DWORD),
        ("SidStart", wintypes.DWORD),
    ]


def _sid_pointer(ace_pointer: ctypes.c_void_p) -> ctypes.c_void_p:
    """The address of the SID inside an ACCESS_ALLOWED_ACE at ``ace_pointer``.

    ``SidStart`` is declared as a ``DWORD`` because the SID is variable-length, so ctypes exposes it
    as a Python ``int`` — ``ctypes.addressof(ace.SidStart)`` raises ``TypeError``. The address has
    to be computed from the ACE address plus the field's byte offset.
    """
    base = ace_pointer.value if isinstance(ace_pointer, ctypes.c_void_p) else int(ace_pointer)
    if not base:
        raise ValueError("null ACE pointer")
    return ctypes.c_void_p(base + _AccessAllowedAce.SidStart.offset)


def is_windows() -> bool:
    """True on Windows. Kept as a function so tests can reason about the branch explicitly."""
    return os.name == "nt"


def restrict_to_owner(path: str | os.PathLike[str]) -> None:
    """Make ``path`` readable only by its owner (POSIX 0600 / Windows protected owner-only DACL).

    Raises:
        OSError: if the platform refused the permission change. That is deliberate: failing to
            restrict a file that holds a credential digest or an audit trail is a security failure,
            not something to log and continue past.
    """
    target = Path(path)
    if is_windows():
        _windows_apply_sddl(target, WINDOWS_PRIVATE_SDDL, protect=True)
    else:
        target.chmod(POSIX_MODE)


def is_owner_only(path: str | os.PathLike[str]) -> bool:
    """True when ``path`` is private to its owner, measured from the real permission.

    * POSIX: the mode bits are exactly ``0600``.
    * Windows: the DACL is present, protected against inheritance, and every allow ACE names only
      the file's owner, ``SYSTEM``, ``Administrators`` or the *Owner Rights* SID.
    """
    target = Path(path)
    if is_windows():
        return _windows_is_owner_only(target)
    try:
        return stat.S_IMODE(target.stat().st_mode) == POSIX_MODE
    except OSError:
        return False


def describe_permissions(path: str | os.PathLike[str]) -> str:
    """A short, human-readable description of the effective permission (for assertion messages)."""
    target = Path(path)
    if is_windows():
        return _windows_describe(target)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError as exc:
        return f"unreadable ({exc})"
    return f"mode={oct(mode)} (expected {oct(POSIX_MODE)})"


def symlink_unavailable(exc: BaseException) -> bool:
    """True when ``exc`` means this process genuinely cannot create a symlink.

    Used by the symlink-escape tests to skip *only* on environments where a symlink cannot be
    created at all: Windows without Developer Mode / the ``SeCreateSymbolicLinkPrivilege``
    (``WinError 1314``), or a filesystem that does not support symlinks (``EPERM``/``EOPNOTSUPP``).
    Any other failure is a real error and is re-raised by the caller rather than skipped.
    """
    if isinstance(exc, NotImplementedError):
        return True
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror == 1314:  # ERROR_PRIVILEGE_NOT_HELD
            return True
        if winerror is not None and winerror != 0:
            return False
        return exc.errno in {errno.EPERM, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)}
    return False


# --------------------------------------------------------------------------------------- Win32
def _win32() -> dict[str, Any]:
    """Configure and cache the ``advapi32``/``kernel32`` bindings (Windows only).

    Never called at import time: ``ctypes.WinDLL`` does not exist off Windows.
    """
    if _WIN32:
        return _WIN32

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    advapi32.GetSecurityDescriptorDacl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    )
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL

    advapi32.SetNamedSecurityInfoW.argtypes = (
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.GetSecurityDescriptorControl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    )
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL

    advapi32.GetAclInformation.argtypes = (
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    )
    advapi32.GetAclInformation.restype = wintypes.BOOL

    advapi32.GetAce.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.GetAce.restype = wintypes.BOOL

    advapi32.ConvertSidToStringSidW.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p

    _WIN32.update(
        {
            "ctypes": ctypes,
            "wintypes": wintypes,
            "advapi32": advapi32,
            "kernel32": kernel32,
        }
    )
    return _WIN32


def _windows_sid_to_string(sid_pointer: Any) -> str | None:
    api = _win32()
    ctypes = api["ctypes"]
    advapi32 = api["advapi32"]
    kernel32 = api["kernel32"]

    buffer = ctypes.c_void_p()
    if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(buffer)):
        return None
    try:
        return ctypes.wstring_at(buffer.value) if buffer.value else ""
    finally:
        kernel32.LocalFree(buffer)


def _windows_apply_sddl(path: Path, sddl: str, *, protect: bool = True) -> None:
    """Apply ``sddl``'s DACL to ``path``. ``protect`` also sets ``SE_DACL_PROTECTED``."""
    api = _win32()
    ctypes = api["ctypes"]
    wintypes = api["wintypes"]
    advapi32 = api["advapi32"]
    kernel32 = api["kernel32"]

    descriptor = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, ctypes.byref(descriptor), None
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        dacl = ctypes.c_void_p()
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not present.value or not dacl.value:
            raise OSError(f"The SDDL {sddl!r} did not produce a DACL.")

        info = _DACL_SECURITY_INFORMATION
        if protect:
            info |= _PROTECTED_DACL_SECURITY_INFORMATION
        name = ctypes.create_unicode_buffer(str(path.absolute()))
        error = advapi32.SetNamedSecurityInfoW(
            name,
            _SE_FILE_OBJECT,
            info,
            None,
            None,
            dacl,
            None,
        )
        if error:
            raise ctypes.WinError(error)
    finally:
        kernel32.LocalFree(descriptor)


def acl_is_owner_only(
    *,
    present: bool,
    protected: bool,
    allow_sids: list[str],
    unexpected_aces: int,
    owner_sid: str,
) -> bool:
    """Pure policy decision for a Windows DACL — unit-tested without a Windows machine.

    A private file has a DACL that is present, protected from inheritance, contains only plain
    allow ACEs, grants access to at least one principal, and names nobody except the owner,
    ``SYSTEM``, ``Administrators`` or *Owner Rights*.
    """
    if not present or not protected or unexpected_aces or not allow_sids:
        return False
    return all(
        sid in _WINDOWS_TRUSTED_SIDS or (bool(owner_sid) and sid == owner_sid) for sid in allow_sids
    )


def _windows_acl(path: Path) -> tuple[bool, bool, list[str], int, str]:
    """Read ``path``'s DACL: ``(present, protected, allow_sids, unexpected_aces, owner_sid)``."""
    api = _win32()
    ctypes = api["ctypes"]
    wintypes = api["wintypes"]
    advapi32 = api["advapi32"]
    kernel32 = api["kernel32"]

    owner = ctypes.c_void_p()
    group = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    name = ctypes.create_unicode_buffer(str(path.absolute()))
    error = advapi32.GetNamedSecurityInfoW(
        name,
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        ctypes.byref(group),
        ctypes.byref(dacl),
        ctypes.byref(sacl),
        ctypes.byref(descriptor),
    )
    if error or not descriptor.value:
        return False, False, [], 0, ""
    try:
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision)
        ):
            return False, False, [], 0, ""
        protected = bool(control.value & _SE_DACL_PROTECTED)
        if not dacl.value:
            return False, protected, [], 0, ""

        size = _AclSizeInformation()
        if not advapi32.GetAclInformation(
            dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION_CLASS
        ):
            return False, protected, [], 0, ""

        allow_sids: list[str] = []
        unexpected = 0
        for index in range(size.AceCount):
            ace_pointer = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace_pointer)):
                return False, protected, [], 0, ""
            header = ctypes.cast(ace_pointer, ctypes.POINTER(_AceHeader)).contents
            if header.AceType == _ACCESS_ALLOWED_ACE_TYPE:
                if header.AceSize < ctypes.sizeof(_AccessAllowedAce):
                    return False, protected, [], 0, ""  # malformed: fail closed
                allow_sids.append(_windows_sid_to_string(_sid_pointer(ace_pointer)) or "")
            else:
                unexpected += 1  # deny, audit or system ACE: not something this module writes
        owner_sid = (_windows_sid_to_string(owner) or "") if owner.value else ""
        return True, protected, allow_sids, unexpected, owner_sid
    finally:
        kernel32.LocalFree(descriptor)


def _windows_is_owner_only(path: Path) -> bool:
    try:
        present, protected, allow_sids, unexpected, owner_sid = _windows_acl(path)
    except OSError:
        return False
    return acl_is_owner_only(
        present=present,
        protected=protected,
        allow_sids=allow_sids,
        unexpected_aces=unexpected,
        owner_sid=owner_sid,
    )


def _windows_describe(path: Path) -> str:
    present, protected, allow_sids, unexpected, owner_sid = _windows_acl(path)
    return (
        f"DACL present={present} protected={protected} allow={sorted(allow_sids)} "
        f"unexpected={unexpected} owner={owner_sid}"
    )


__all__ = [
    "POSIX_MODE",
    "acl_is_owner_only",
    "WINDOWS_PRIVATE_SDDL",
    "describe_permissions",
    "is_owner_only",
    "is_windows",
    "restrict_to_owner",
    "symlink_unavailable",
]
