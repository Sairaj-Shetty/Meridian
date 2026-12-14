"""Append-only audit log.

Every security-relevant event writes one JSON line: who, what, which workspace, which object, whether
it was allowed, and when. Refusals are recorded with the same weight as successes — that is the point
of an audit log; a file that only records what worked cannot explain an incident.

**What is never written:** row data, query results, passwords, session tokens, or full SQL text of a
user's chat question. SQL is recorded as a hash plus the tables it touched, which is enough to
reconstruct *what kind* of access happened without copying a company's data into a second file that
has different retention rules.

Writes append with ``O_APPEND`` and a single ``write`` per record so concurrent writers cannot
interleave a line. The log is plain JSONL: grep-able in an incident, parseable in a spreadsheet, and
it needs no database.

The log file is private to its owner: ``0600`` on POSIX, and on Windows a protected DACL granting
only the owner, ``SYSTEM`` and ``Administrators`` (:mod:`platform_core.security.filepriv`). ``chmod``
does not restrict access on Windows, so the Windows path sets the ACL explicitly.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from platform_core.security.filepriv import restrict_to_owner

AUDIT_FILENAME: Final[str] = "audit.jsonl"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def redact_sql(sql: str) -> str:
    """A stable fingerprint of a query, never the query itself.

    Whitespace is normalised first so that re-sending the same question (with a stray newline) maps to
    the same fingerprint — otherwise an audit log cannot be used to count how often one query ran.
    """
    normalised = " ".join((sql or "").split())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:16]


@dataclass(slots=True)
class AuditEvent:
    action: str
    outcome: str  # "allow" | "deny" | "error"
    actor: str
    workspace: str = ""
    object_type: str = ""
    object_id: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at or _now(),
            "action": self.action,
            "outcome": self.outcome,
            "actor": self.actor,
            "workspace": self.workspace,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "detail": self.detail,
        }


class AuditLog:
    """An append-only JSONL log rooted in a directory the caller controls."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.path = self.directory / AUDIT_FILENAME

    def record(self, event: AuditEvent) -> AuditEvent:
        event.at = event.at or _now()
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(event.as_dict(), sort_keys=True) + "\n"
        # One write per record with O_APPEND: no read-modify-write, so two processes cannot corrupt
        # each other's lines and no record is ever partially overwritten.
        created = not self.path.exists()
        handle = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            # The 0600 mode passed to os.open is masked by the umask and ignored by Windows. On a new
            # file (and always on Windows, where an existing log may have been created with inherited
            # permissions) apply the real owner-only restriction before the record is written.
            if created or os.name == "nt":
                restrict_to_owner(self.path)
            os.write(handle, payload.encode("utf-8"))
        finally:
            os.close(handle)
        return event

    # ---------------------------------------------------------------- convenience
    def allow(self, action: str, *, actor: str, workspace: str = "", **kwargs: Any) -> AuditEvent:
        return self.record(AuditEvent(action, "allow", actor, workspace, **kwargs))

    def deny(self, action: str, *, actor: str, workspace: str = "", **kwargs: Any) -> AuditEvent:
        return self.record(AuditEvent(action, "deny", actor, workspace, **kwargs))

    def error(self, action: str, *, actor: str, workspace: str = "", **kwargs: Any) -> AuditEvent:
        return self.record(AuditEvent(action, "error", actor, workspace, **kwargs))

    # ---------------------------------------------------------------- reading
    def events(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        parsed: list[dict[str, Any]] = []
        for line in lines:
            try:
                parsed.append(json.loads(line))
            except json.JSONDecodeError:  # pragma: no cover - a torn write from a killed process
                continue
        if limit is not None:
            return parsed[-limit:]
        return parsed

    def counts(self) -> dict[str, int]:
        tally: dict[str, int] = {}
        for event in self.events():
            tally[event.get("outcome", "unknown")] = tally.get(event.get("outcome", "unknown"), 0) + 1
        return tally


def default_audit_log(directory: Path | None = None) -> AuditLog:
    """The log the app uses: ``<data_dir>/audit`` unless told otherwise."""
    if directory is not None:
        return AuditLog(directory)
    from src.config import get_settings

    return AuditLog(get_settings().data_dir / "audit")


__all__ = ["AUDIT_FILENAME", "AuditEvent", "AuditLog", "default_audit_log", "redact_sql"]
