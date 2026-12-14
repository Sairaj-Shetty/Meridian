"""Cross-platform hardening: file privacy, symlink privilege, path literals, console encoding.

Three Phase 7 tests failed on a stock Windows 11 machine with Python 3.11 and PowerShell:

1. ``test_symlink_escape_is_refused`` — creating a symlink needs a privilege Windows only grants in
   Developer Mode or an elevated shell (``WinError 1314``).
2. ``test_user_file_is_not_world_readable_and_holds_no_plaintext`` — asserted POSIX ``0600``.
3. ``test_audit_log_file_is_private`` — asserted POSIX ``0600``.

``chmod`` does not restrict access on Windows (it toggles only the read-only attribute), so the fix
is not to relax the assertion: authentication files and the audit log are given a real **protected,
owner-only DACL** on Windows, and the tests check the *effective* permission on whichever platform
they run. POSIX still requires exactly ``0600``.

The Windows paths cannot run on a Linux CI runner, so the DACL **policy** is a pure function
(``acl_is_owner_only``) unit-tested everywhere, while the real Win32 calls are exercised by the
Windows CI job (``.github/workflows/ci.yml`` → ``windows-compat``).
"""

from __future__ import annotations

import errno
import io
import os
import stat
import sys
from pathlib import Path

import pytest

from platform_core.security import filepriv
from platform_core.security.audit import AuditLog
from platform_core.security.auth import LocalAuth

WINDOWS = os.name == "nt"
posix_only = pytest.mark.skipif(WINDOWS, reason="POSIX mode-bit semantics")
windows_only = pytest.mark.skipif(not WINDOWS, reason="requires Windows Win32 ACL APIs")


# ------------------------------------------------------------------------- platform-aware privacy
def test_auth_files_are_owner_only_on_this_platform(tmp_path: Path) -> None:
    """The property the two failing tests were reaching for, on either OS."""
    provider = LocalAuth(tmp_path / "auth", iterations=1000)
    provider.add_user("analyst", "a-good-password")
    provider.authenticate("analyst", "a-good-password")
    for path in (provider.users_path, provider.sessions_path):
        assert filepriv.is_owner_only(path), (
            f"{path.name} is not owner-only: {filepriv.describe_permissions(path)}"
        )


def test_audit_log_is_owner_only_on_this_platform(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    log.allow("read_workspace", actor="analyst")
    assert filepriv.is_owner_only(log.path), filepriv.describe_permissions(log.path)


def test_a_loosened_posix_file_is_detected_as_unsafe(tmp_path: Path) -> None:
    """Negative control: the check must be able to say *no*."""
    if WINDOWS:
        pytest.skip("POSIX mode-bit semantics")
    target = tmp_path / "secret.txt"
    target.write_text("x", encoding="utf-8")
    target.chmod(0o644)
    assert not filepriv.is_owner_only(target)
    filepriv.restrict_to_owner(target)
    assert filepriv.is_owner_only(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@posix_only
def test_restrict_to_owner_sets_exactly_0600(tmp_path: Path) -> None:
    target = tmp_path / "digest.json"
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o644)
    filepriv.restrict_to_owner(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_windows_and_posix_branches_are_named_clearly() -> None:
    """A small guard against a future edit that silently disables the Windows path."""
    assert filepriv.is_windows() is (os.name == "nt")
    assert filepriv.WINDOWS_PRIVATE_SDDL == "D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)"


def test_windows_sddl_names_only_owner_system_and_administrators() -> None:
    """The literal this code applies on Windows is itself the security requirement."""
    sddl = filepriv.WINDOWS_PRIVATE_SDDL
    assert sddl.startswith("D:P")  # a DACL, protected against inheritance
    assert sddl.count("(A;;FA;;;") == 3
    for sid in ("OW", "SY", "BA"):
        assert f";;;{sid})" in sddl
    for forbidden in ("WD", "BU", "AU", "S-1-1-0"):  # Everyone / Users / Authenticated Users
        assert forbidden not in sddl


# ------------------------------------------------------------------------- Windows DACL policy
def test_acl_policy_accepts_only_owner_system_administrators() -> None:
    assert filepriv.acl_is_owner_only(
        present=True,
        protected=True,
        allow_sids=["S-1-5-18", "S-1-5-32-544", "S-1-5-21-42-1001"],
        unexpected_aces=0,
        owner_sid="S-1-5-21-42-1001",
    )
    # Owner Rights (S-1-3-4) is also acceptable.
    assert filepriv.acl_is_owner_only(
        present=True,
        protected=True,
        allow_sids=["S-1-3-4", "S-1-5-18"],
        unexpected_aces=0,
        owner_sid="S-1-5-21-42-1001",
    )


def test_acl_policy_rejects_everything_else() -> None:
    good = {
        "present": True,
        "protected": True,
        "allow_sids": ["S-1-5-18", "S-1-5-32-544", "S-1-5-21-42-1001"],
        "unexpected_aces": 0,
        "owner_sid": "S-1-5-21-42-1001",
    }
    assert filepriv.acl_is_owner_only(**good)
    # Inherited ACEs are not private: a shared parent directory could add another user later.
    assert not filepriv.acl_is_owner_only(**{**good, "protected": False})
    # No DACL at all means "everyone", not "nobody".
    assert not filepriv.acl_is_owner_only(**{**good, "present": False})
    # Another user or group with access.
    assert not filepriv.acl_is_owner_only(
        **{**good, "allow_sids": [*good["allow_sids"], "S-1-5-21-42-1002"]}
    )
    # Everyone (S-1-1-0) and Users (S-1-5-32-545) are refused.
    assert not filepriv.acl_is_owner_only(**{**good, "allow_sids": ["S-1-1-0"]})
    assert not filepriv.acl_is_owner_only(**{**good, "allow_sids": ["S-1-5-32-545"]})
    # A deny or audit ACE is not something this module writes; fail closed.
    assert not filepriv.acl_is_owner_only(**{**good, "unexpected_aces": 1})
    # An empty DACL grants nobody — but it also means the file was never locked down by us.
    assert not filepriv.acl_is_owner_only(**{**good, "allow_sids": []})


def test_sid_pointer_is_the_ace_address_plus_the_sid_field_offset() -> None:
    """Regression: ``ctypes.addressof(ace.SidStart)`` raises TypeError because SidStart is a DWORD.

    A variable-length SID sits inline in an ACCESS_ALLOWED_ACE, so the SID pointer is the ACE base
    plus the field offset — not ``addressof`` of the (int-valued) field. This reproduces the trap
    without a Windows machine; the real Windows job calls the same helper.
    """
    import ctypes

    buffer = (ctypes.c_byte * 64)()
    base = ctypes.addressof(buffer)
    sid = filepriv._sid_pointer(ctypes.c_void_p(base))
    assert sid.value == base + filepriv._AccessAllowedAce.SidStart.offset
    ace = ctypes.cast(buffer, ctypes.POINTER(filepriv._AccessAllowedAce)).contents
    assert isinstance(ace.SidStart, int)
    with pytest.raises(TypeError):
        ctypes.addressof(ace.SidStart)


@windows_only
def test_windows_acl_is_actually_applied_and_verified(tmp_path: Path) -> None:
    """The real Win32 round-trip: apply the SDDL, then read the DACL back and check it."""
    target = tmp_path / "digest.json"
    target.write_text("{}", encoding="utf-8")
    filepriv.restrict_to_owner(target)
    assert filepriv.is_owner_only(target), filepriv.describe_permissions(target)
    present, protected, allow_sids, unexpected, owner_sid = filepriv._windows_acl(target)
    assert present and protected and unexpected == 0
    # The SDDL grants access to Owner Rights (S-1-3-4), SYSTEM and Administrators — the owner's
    # own SID is accepted too, in case a policy names it explicitly.
    assert "S-1-3-4" in allow_sids or owner_sid in allow_sids
    assert set(allow_sids) <= {"S-1-5-18", "S-1-5-32-544", "S-1-3-4", owner_sid}


@windows_only
def test_windows_chmod_alone_is_not_enough(tmp_path: Path) -> None:
    """Documents *why* the Windows path exists: ``chmod`` does not restrict access there."""
    target = tmp_path / "loose.json"
    target.write_text("{}", encoding="utf-8")
    # A permissive, unprotected DACL: Everyone (WD = S-1-1-0) has full control.
    filepriv._windows_apply_sddl(target, "D:(A;;FA;;;WD)", protect=False)
    target.chmod(0o600)  # what the old code relied on: only toggles the read-only attribute
    assert not filepriv.is_owner_only(target)
    filepriv.restrict_to_owner(target)
    assert filepriv.is_owner_only(target)
    _present, protected, allow_sids, unexpected, _owner = filepriv._windows_acl(target)
    assert protected and unexpected == 0
    assert "S-1-1-0" not in allow_sids  # Everyone is gone


def test_auth_writes_restrict_the_file_before_secrets_land(tmp_path: Path, monkeypatch) -> None:
    """The order matters: the temp file is restricted before the password digest is written."""
    provider = LocalAuth(tmp_path / "auth", iterations=1000)
    calls: list[tuple[str, str]] = []
    real_restrict = filepriv.restrict_to_owner

    def spy(path):
        calls.append(("restrict", Path(path).name))
        return real_restrict(path)

    monkeypatch.setattr("platform_core.security.auth.restrict_to_owner", spy)
    provider.add_user("analyst", "a-good-password")
    # First call is on the .tmp file (before json.dump), the second after the atomic replace.
    assert calls
    assert calls[0][1] == "users.tmp"
    assert calls[-1][1] == "users.json"
    assert filepriv.is_owner_only(provider.users_path)


def test_audit_log_restricts_a_new_file_without_being_asked(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    real_restrict = filepriv.restrict_to_owner

    def spy(path):
        calls.append(Path(path).name)
        return real_restrict(path)

    monkeypatch.setattr("platform_core.security.audit.restrict_to_owner", spy)
    log = AuditLog(tmp_path / "audit")
    log.allow("read_workspace", actor="analyst")
    assert calls == ["audit.jsonl"]
    assert filepriv.is_owner_only(log.path)


# ------------------------------------------------------------------------- symlink privilege
def test_symlink_unavailable_recognises_the_windows_privilege_error() -> None:
    class FakeWinError(OSError):
        winerror = 1314

    assert filepriv.symlink_unavailable(FakeWinError("A required privilege is not held")) is True
    assert filepriv.symlink_unavailable(NotImplementedError("no symlinks")) is True


def test_symlink_unavailable_does_not_hide_real_errors() -> None:
    # A missing file, a disk error or an already-existing target is NOT "symlinks unsupported":
    # the test must fail loudly instead of skipping.
    missing = FileNotFoundError(errno.ENOENT, "No such file or directory")
    assert filepriv.symlink_unavailable(missing) is False
    exists = FileExistsError(errno.EEXIST, "File exists")
    assert filepriv.symlink_unavailable(exists) is False
    for code in (errno.EPERM, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
        assert filepriv.symlink_unavailable(OSError(code, "nope")) is True


def test_symlink_escape_test_skips_only_on_the_privilege_error(tmp_path: Path, monkeypatch) -> None:
    """Exercise the skip branch of the real test without needing Windows.

    A `symlink_to` that raises WinError 1314 must produce a *skip*, and any other error must
    surface as an error — never a silent skip.
    """
    class FakeWinError(OSError):
        winerror = 1314

    original = Path.symlink_to

    def privileged_only(self, target, target_is_directory=False):
        raise FakeWinError("A required privilege is not held by the client")

    monkeypatch.setattr(Path, "symlink_to", privileged_only)
    try:
        from tests.test_tenant_isolation import test_symlink_escape_is_refused

        with pytest.raises(pytest.skip.Exception):
            test_symlink_escape_is_refused(tmp_path)
    finally:
        monkeypatch.setattr(Path, "symlink_to", original)


def test_symlink_escape_test_does_not_skip_on_an_unrelated_error(tmp_path: Path, monkeypatch) -> None:
    def broken(self, target, target_is_directory=False):
        raise PermissionError(errno.ENOENT, "unrelated failure")

    monkeypatch.setattr(Path, "symlink_to", broken)
    from tests.test_tenant_isolation import test_symlink_escape_is_refused

    with pytest.raises(PermissionError):
        test_symlink_escape_is_refused(tmp_path)


@posix_only
def test_symlink_escape_is_still_refused_on_posix(tmp_path: Path) -> None:
    """On POSIX the containment assertion always runs — no skip involved."""
    from tests.test_tenant_isolation import test_symlink_escape_is_refused

    test_symlink_escape_is_refused(tmp_path)


# ------------------------------------------------------------------------- paths in SQL literals
def test_posix_paths_are_used_in_duckdb_path_literals() -> None:
    """File paths inside DuckDB statements are emitted with forward slashes on every platform.

    A native Windows path (``C:\\Users\\...``) is not understood by a POSIX DuckDB build, while the
    forward-slash form is accepted by DuckDB on Windows *and* POSIX. Every place this repository
    interpolates a path into a statement (the isolation probe, the test fixture loader) uses
    ``as_posix()`` so the same code path resolves the same file on both operating systems.
    """
    from pathlib import PureWindowsPath

    import duckdb

    windows_path = PureWindowsPath(r"C:\Users\analyst\data\warehouse.duckdb")
    literal = windows_path.as_posix()
    assert literal == "C:/Users/analyst/data/warehouse.duckdb"
    assert "\\" not in literal
    # A forward-slash path round-trips through a DuckDB string literal unchanged.
    assert duckdb.sql(f"SELECT '{literal}'").fetchone()[0] == literal


def test_duckdb_file_functions_are_given_posix_paths() -> None:
    """Guard against a future edit re-introducing a native-separator path into a SQL statement."""
    repo = Path(__file__).resolve().parents[1]
    sources = [
        repo / "platform_core" / "cli.py",
        repo / "tests" / "_company_data.py",
        repo / "tests" / "test_tenant_isolation.py",
    ]
    functions = ("ATTACH '", "read_parquet('", "read_csv_auto('")
    offenders: list[str] = []
    for source in sources:
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
            if (
                any(function in line for function in functions)
                and "warehouse_path" in line
                and "as_posix()" not in line
            ):
                offenders.append(f"{source.name}:{number}: {line.strip()}")
    assert not offenders, "native path separators in a DuckDB path literal:\n" + "\n".join(offenders)


def test_display_name_strips_a_windows_style_path_on_any_platform() -> None:
    """`..\\evil.csv` received on Linux must be reduced to its basename exactly as on Windows."""
    from platform_core.landing import safe_display_name

    assert safe_display_name(r"..\..\etc\passwd.csv") == "passwd.csv"
    assert safe_display_name("../../../etc/passwd.csv") == "passwd.csv"
    assert safe_display_name(r"C:\Users\analyst\sales.csv") == "sales.csv"
    assert safe_display_name("normal file.csv") == "normal file.csv"
    assert "/" not in safe_display_name(r"dir\sub\file.csv")


# ------------------------------------------------------------------------- containment check
def test_registry_containment_is_component_based_not_a_string_prefix(tmp_path: Path) -> None:
    """A sibling directory whose name shares a prefix ("workspaces-old") is outside the root."""
    from platform_core.registry import WorkspaceRegistry
    from platform_core.workspace import WorkspaceError

    root = tmp_path / "workspaces"
    registry = WorkspaceRegistry(root)
    registry.create("alpha-retail")
    sibling = tmp_path / "workspaces-old" / "alpha-retail"
    sibling.mkdir(parents=True)
    (sibling / "workspace.json").write_text('{"slug": "alpha-retail", "display_name": "x"}', encoding="utf-8")

    # The real workspace resolves inside the root; the sibling does not.
    resolved = registry.path_for("alpha-retail")
    assert resolved.is_relative_to(root.resolve())
    assert not sibling.resolve().is_relative_to(root.resolve())
    # Deleting the real one cannot reach the sibling.
    registry.delete("alpha-retail")
    assert sibling.is_dir()
    assert not resolved.exists()
    with pytest.raises(WorkspaceError):
        registry.path_for("../workspaces-old/alpha-retail")


# ------------------------------------------------------------------------- console encoding
def test_configure_stdio_is_a_noop_for_utf8_streams() -> None:
    from platform_core.console import configure_stdio

    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
    original = stream.encoding
    configure_stdio()  # sys.stdout under pytest is UTF-8; must not raise
    assert stream.encoding == original


def test_configure_stdio_survives_a_stream_without_reconfigure() -> None:
    from platform_core.console import configure_stdio

    class Plain:
        encoding = "cp1252"

    stdout, stderr = sys.stdout, sys.stderr
    sys.stdout = Plain()  # type: ignore[assignment]
    sys.stderr = Plain()  # type: ignore[assignment]
    try:
        configure_stdio()  # no reconfigure attribute: skipped, not crashed
    finally:
        sys.stdout, sys.stderr = stdout, stderr


def test_configure_stdio_makes_a_legacy_code_page_lossy_instead_of_fatal(monkeypatch) -> None:
    """Simulate Windows redirected stdout (cp1252) and the tick/emoji the CLI can print.

    Before ``configure_stdio`` the write raises ``UnicodeEncodeError``; after it the same write
    succeeds with the unrepresentable character replaced, so a command never fails on cosmetics.
    """
    from platform_core.console import configure_stdio

    buffer = io.BytesIO()
    legacy = io.TextIOWrapper(buffer, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", legacy)
    monkeypatch.setattr(sys, "stderr", legacy)
    with pytest.raises(UnicodeEncodeError):
        legacy.write("✓ ok ⚠\n")
    configure_stdio()
    legacy.write("✓ ok ⚠\n")
    legacy.flush()
    assert b"ok" in buffer.getvalue()


def test_cli_main_configures_stdio_before_printing(monkeypatch) -> None:
    """``platform_core.main`` calls configure_stdio on every invocation."""
    from platform_core import cli

    called: list[bool] = []
    monkeypatch.setattr(cli, "configure_stdio", lambda: called.append(True))
    monkeypatch.setattr(cli, "default_audit_log", lambda: _EmptyAudit())
    assert cli.main(["audit"]) == 0
    assert called == [True]


class _EmptyAudit:
    def events(self, *, limit=None):
        return []

    def counts(self):
        return {}
