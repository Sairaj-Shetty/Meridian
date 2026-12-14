"""Security primitives: local authentication, RBAC, and an append-only audit log.

This subpackage is the one place platform code is allowed to be defensive to the point of pedantry.
The three modules answer three different questions and are deliberately not merged:

* ``auth``       — *who is this?* (credentials → session)
* ``rbac``       — *may they do this, here?* (session + action + workspace)
* ``audit``      — *what happened?* (append-only record, refusals included)
* ``filepriv``   — owner-only file permissions on POSIX (``0600``) and Windows (a protected DACL)

The isolation guarantee itself lives in :mod:`platform_core.workspace` (one database file per company);
these modules make the *intent* machine-checkable so a UI bug cannot become a data leak.
"""

from __future__ import annotations

__all__ = ["audit", "auth", "filepriv", "rbac"]
