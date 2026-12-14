"""Prove, on a real Windows runner, that the credential and audit files are owner-only.

Called by the ``windows-compat`` CI job. On Windows ``chmod`` does not restrict access, so this
exercises the actual Win32 path in :mod:`platform_core.security.filepriv` and exits non-zero if the
effective DACL is not protected and owner-only. Also runs on POSIX (where it checks ``0600``) so the
same command is meaningful on a developer machine.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    from platform_core.security.audit import AuditLog
    from platform_core.security.auth import LocalAuth
    from platform_core.security.filepriv import describe_permissions, is_owner_only

    root = Path(tempfile.mkdtemp(prefix="meridian-acl-"))
    provider = LocalAuth(root / "auth", iterations=1000)
    provider.add_user("analyst", "a-good-password")
    provider.authenticate("analyst", "a-good-password")
    log = AuditLog(root / "audit")
    log.allow("read_workspace", actor="analyst")

    failed = False
    for label, path in (
        ("users.json", provider.users_path),
        ("sessions.json", provider.sessions_path),
        ("audit.jsonl", log.path),
    ):
        ok = is_owner_only(path)
        print(f"{'PASS' if ok else 'FAIL'}  {label:14s} {describe_permissions(path)}")
        failed = failed or not ok

    print(f"\nVERDICT: {'PASS — every credential/audit file is owner-only' if not failed else 'FAIL'}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
