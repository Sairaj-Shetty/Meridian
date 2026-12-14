"""Phase 7 acceptance: the local authentication implementation.

These tests are about *properties*, not happy paths: a wrong password must be indistinguishable from
an unknown user, a stolen session file must not yield usable tokens, a lockout must actually lock, and
nothing secret may appear on disk. The iteration count is lowered in tests (600,000 PBKDF2 rounds ×
40 tests would dominate the suite) — the production constant is asserted separately.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from platform_core.security.audit import AuditEvent, AuditLog, redact_sql
from platform_core.security.auth import (
    MAX_FAILED_ATTEMPTS,
    MIN_PASSWORD_LENGTH,
    PBKDF2_ITERATIONS,
    AuthError,
    LocalAuth,
    hash_password,
    needs_rehash,
    session_token,
    verify_password,
)


@pytest.fixture()
def provider(tmp_path: Path) -> LocalAuth:
    return LocalAuth(tmp_path / "auth", iterations=1000)


@pytest.fixture()
def user(provider: LocalAuth):
    return provider.add_user("analyst", "a-good-password", role="analyst", workspace_slugs=["alpha-retail"])


# ------------------------------------------------------------------------------------ hashing
def test_hash_is_self_describing_and_salted() -> None:
    first = hash_password("same password", iterations=1000)
    second = hash_password("same password", iterations=1000)
    assert first != second, "a per-password salt must make identical passwords hash differently"
    assert first.startswith("pbkdf2_sha256$1000$")
    assert verify_password("same password", first)
    assert verify_password("same password", second)


def test_wrong_password_does_not_verify() -> None:
    encoded = hash_password("correct horse", iterations=1000)
    assert not verify_password("correct horse ", encoded)
    assert not verify_password("", encoded)


def test_malformed_hash_returns_false_instead_of_raising() -> None:
    for broken in ("", "not-a-hash", "pbkdf2_sha256$abc$def", "md5$1$2$3"):
        assert verify_password("whatever", broken) is False


def test_production_iteration_count_is_at_the_owasp_floor() -> None:
    assert PBKDF2_ITERATIONS >= 600_000


def test_short_passwords_are_refused() -> None:
    with pytest.raises(AuthError):
        hash_password("short", iterations=1000)
    assert MIN_PASSWORD_LENGTH >= 10


def test_rehash_detection_follows_the_cost_setting() -> None:
    weak = hash_password("a-good-password", iterations=1000)
    assert needs_rehash(weak, iterations=2000) is True
    assert needs_rehash(weak, iterations=1000) is False
    assert needs_rehash("garbage") is True


def test_login_transparently_upgrades_a_weak_hash(provider: LocalAuth) -> None:
    provider.add_user("legacy", "a-good-password", role="viewer")
    # Rewrite the stored hash at a lower cost, as an old deployment would have left it.
    payload = json.loads(provider.users_path.read_text(encoding="utf-8"))
    payload["legacy"]["password_hash"] = hash_password("a-good-password", iterations=100)
    provider.users_path.write_text(json.dumps(payload), encoding="utf-8")

    provider.authenticate("legacy", "a-good-password")
    upgraded = json.loads(provider.users_path.read_text(encoding="utf-8"))["legacy"]["password_hash"]
    assert upgraded.split("$")[1] == "1000", "successful login must re-hash at the current cost"


# ------------------------------------------------------------------------------------ storage
def test_user_file_is_not_world_readable_and_holds_no_plaintext(provider: LocalAuth) -> None:
    """Owner-only on both platforms: 0600 on POSIX, a protected owner-only DACL on Windows."""
    from platform_core.security.filepriv import describe_permissions, is_owner_only

    provider.add_user("analyst", "a-good-password")
    assert is_owner_only(provider.users_path), (
        f"user file is not owner-only: {describe_permissions(provider.users_path)}"
    )
    raw = provider.users_path.read_text(encoding="utf-8")
    assert "a-good-password" not in raw
    assert "pbkdf2_sha256$" in raw


def test_session_file_is_also_owner_only(provider: LocalAuth) -> None:
    from platform_core.security.filepriv import is_owner_only

    provider.add_user("analyst", "a-good-password")
    provider.authenticate("analyst", "a-good-password")
    assert is_owner_only(provider.sessions_path)


def test_session_file_stores_only_a_digest(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    session = provider.authenticate("analyst", "a-good-password")
    token = session_token(session)
    assert token and token not in provider.sessions_path.read_text(encoding="utf-8")
    assert session.token_digest in provider.sessions_path.read_text(encoding="utf-8")


def test_a_stolen_session_file_does_not_yield_a_usable_token(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    provider.authenticate("analyst", "a-good-password")
    digest = next(iter(json.loads(provider.sessions_path.read_text(encoding="utf-8"))))
    with pytest.raises(AuthError):
        provider.resolve_session(digest)  # the digest is not the token


# ------------------------------------------------------------------------------------ sessions
def test_authenticate_returns_a_session_with_the_right_scope(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password", role="analyst", workspace_slugs=["alpha-retail"])
    session = provider.authenticate("analyst", "a-good-password")
    assert (session.username, session.role) == ("analyst", "analyst")
    assert session.workspace_slugs == ("alpha-retail",)
    assert provider.resolve_session(session_token(session)).username == "analyst"


def test_logout_invalidates_the_token(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    session = provider.authenticate("analyst", "a-good-password")
    provider.logout(session_token(session))
    with pytest.raises(AuthError):
        provider.resolve_session(session_token(session))


def test_expired_session_is_refused(tmp_path: Path) -> None:
    now = [1000.0]
    provider = LocalAuth(tmp_path / "auth", iterations=1000, clock=lambda: now[0])
    provider.add_user("analyst", "a-good-password")
    session = provider.authenticate("analyst", "a-good-password")
    now[0] += 9 * 3600  # past the absolute TTL
    with pytest.raises(AuthError, match="expired"):
        provider.resolve_session(session_token(session))


def test_idle_timeout_is_shorter_than_absolute_ttl(tmp_path: Path) -> None:
    now = [1000.0]
    provider = LocalAuth(tmp_path / "auth", iterations=1000, clock=lambda: now[0])
    provider.add_user("analyst", "a-good-password")
    session = provider.authenticate("analyst", "a-good-password")
    # An activity refresh inside the idle window keeps the session alive but does not extend the TTL.
    now[0] += 30 * 60
    provider.resolve_session(session_token(session))
    now[0] += 30 * 60
    assert provider.resolve_session(session_token(session)).username == "analyst"
    # …and going quiet for longer than the idle window ends it.
    now[0] += 46 * 60
    with pytest.raises(AuthError):
        provider.resolve_session(session_token(session))


def test_unknown_and_wrong_password_look_identical(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    with pytest.raises(AuthError) as missing:
        provider.authenticate("nobody", "a-good-password")
    with pytest.raises(AuthError) as wrong:
        provider.authenticate("analyst", "not-the-password")
    assert str(missing.value) == str(wrong.value)


def test_disabled_account_cannot_authenticate(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    payload = json.loads(provider.users_path.read_text(encoding="utf-8"))
    payload["analyst"]["disabled"] = True
    provider.users_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(AuthError, match="disabled"):
        provider.authenticate("analyst", "a-good-password")


# ------------------------------------------------------------------------------------ throttling
def test_repeated_failures_lock_the_account(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    for _ in range(MAX_FAILED_ATTEMPTS):
        with pytest.raises(AuthError):
            provider.authenticate("analyst", "wrong-password")
    # Even the *correct* password is refused while the lockout is active.
    with pytest.raises(AuthError, match="Too many failed attempts"):
        provider.authenticate("analyst", "a-good-password")


def test_lockout_expires(tmp_path: Path) -> None:
    now = [1000.0]
    provider = LocalAuth(tmp_path / "auth", iterations=1000, clock=lambda: now[0])
    provider.add_user("analyst", "a-good-password")
    for _ in range(MAX_FAILED_ATTEMPTS):
        with pytest.raises(AuthError):
            provider.authenticate("analyst", "wrong-password")
    now[0] += 16 * 60
    assert provider.authenticate("analyst", "a-good-password").username == "analyst"


def test_one_client_cannot_lock_out_another_user(provider: LocalAuth) -> None:
    """Locking is per-username *and* per-client: a spray from one browser must not stop a colleague."""
    provider.add_user("analyst", "analyst-password-1")
    provider.add_user("owner", "owner-password-1", role="owner")
    for _ in range(MAX_FAILED_ATTEMPTS):
        with pytest.raises(AuthError):
            provider.authenticate("analyst", "wrong-password", client_key="browser-a")
    # The same browser is locked for the *other* username it is spraying.
    with pytest.raises(AuthError, match="Too many failed attempts"):
        provider.authenticate("owner", "wrong-password", client_key="browser-a")
    # A different browser for the untouched account still works.
    assert provider.authenticate("owner", "owner-password-1", client_key="browser-b").username == "owner"


def test_successful_login_clears_the_failure_counter(provider: LocalAuth) -> None:
    provider.add_user("analyst", "a-good-password")
    for _ in range(MAX_FAILED_ATTEMPTS - 1):
        with pytest.raises(AuthError):
            provider.authenticate("analyst", "wrong-password")
    provider.authenticate("analyst", "a-good-password")
    for _ in range(MAX_FAILED_ATTEMPTS - 1):
        with pytest.raises(AuthError):
            provider.authenticate("analyst", "wrong-password")
    # Still not locked, because the successful login reset the counter.
    assert provider.authenticate("analyst", "a-good-password").username == "analyst"


def test_role_of_a_new_user_is_validated(provider: LocalAuth) -> None:
    with pytest.raises(AuthError, match="Unknown role"):
        provider.add_user("ghost", "a-good-password", role="superadmin")


def test_workspace_assignment_is_validated(provider: LocalAuth) -> None:
    from platform_core.workspace import WorkspaceError

    with pytest.raises(WorkspaceError):
        provider.add_user("analyst", "a-good-password", workspace_slugs=["../etc"])


# ------------------------------------------------------------------------------------ audit log
def test_audit_log_appends_and_counts(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    log.allow("read_workspace", actor="analyst", workspace="alpha-retail")
    log.deny("read_workspace", actor="analyst", workspace="beta-telecom")
    log.error("workspace.resolve", actor="analyst", workspace="missing")
    events = log.events()
    assert [event["outcome"] for event in events] == ["allow", "deny", "error"]
    assert log.counts() == {"allow": 1, "deny": 1, "error": 1}


def test_audit_log_is_append_only(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    for index in range(3):
        log.allow("read_workspace", actor=f"user{index}")
    before = log.path.read_text(encoding="utf-8")
    log.allow("read_workspace", actor="late")
    after = log.path.read_text(encoding="utf-8")
    assert after.startswith(before), "existing records must never be rewritten"
    assert len(log.events()) == 4


def test_audit_log_file_is_private(tmp_path: Path) -> None:
    """Owner-only on both platforms (see ``test_user_file_is_not_world_readable_and_holds_no_plaintext``)."""
    from platform_core.security.filepriv import describe_permissions, is_owner_only

    log = AuditLog(tmp_path / "audit")
    log.allow("read_workspace", actor="analyst")
    assert is_owner_only(log.path), f"audit log is not owner-only: {describe_permissions(log.path)}"


def test_sql_is_recorded_as_a_fingerprint_only(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    sql = "SELECT Branch, sum(Total) FROM sales GROUP BY 1"
    log.allow("sql.validate", actor="analyst", object_id=redact_sql(sql))
    raw = log.path.read_text(encoding="utf-8")
    assert sql not in raw
    assert redact_sql(sql) in raw
    assert redact_sql(sql) == redact_sql("  " + sql + "  "), "fingerprint ignores surrounding whitespace"


def test_audit_event_serialises_with_a_timestamp() -> None:
    payload = AuditEvent("read_workspace", "allow", "analyst", workspace="alpha-retail").as_dict()
    assert payload["at"].endswith("Z") and payload["workspace"] == "alpha-retail"


def test_torn_line_does_not_break_reading(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit")
    log.allow("read_workspace", actor="analyst")
    with log.path.open("a", encoding="utf-8") as stream:
        stream.write('{"at": "broken"\n')  # a killed process mid-write
    assert len(log.events()) == 1


def test_audit_directory_is_created_on_first_write(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "deep" / "audit")
    assert not log.path.exists()
    log.allow("read_workspace", actor="analyst")
    assert log.path.is_file()
    assert log.path.name == "audit.jsonl"


# ------------------------------------------------------------------------------------ Phase 8 security fixes
def test_demo_session_is_scoped_to_the_demo_workspace() -> None:
    """Phase 7's demo session was an unscoped ``owner``; it must not reach an uploaded workspace."""
    from app.auth_ui import demo_session
    from platform_core.security.rbac import Action, allowed_actions, may_access_workspace

    session = demo_session()
    assert session.role == "demo"
    assert session.role != "owner"
    assert may_access_workspace(session, "olist-demo") is True
    assert may_access_workspace(session, "acme-retail") is False
    assert Action.ONBOARD not in allowed_actions(session.role)
    assert Action.EXPORT not in allowed_actions(session.role)
    assert Action.READ_WORKSPACE in allowed_actions(session.role)
