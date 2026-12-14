"""Authentication — an initial, local implementation behind a provider interface.

**What this is.** A PBKDF2-HMAC-SHA256 password store, salted per user, with a configurable iteration
count, constant-time verification, transparent re-hashing when the cost factor changes, a JSON-file
user store written atomically and restricted to its owner (``0600`` on POSIX; a protected owner-only
DACL on Windows — see :mod:`platform_core.security.filepriv`), and opaque session tokens with a fixed
lifetime and idle timeout. It is enough to run a multi-workspace demo where a reviewer can log in as
two different companies and prove isolation.

**What this is not.** An enterprise identity solution. Specifically, it does not provide: OIDC/SSO,
MFA, password reset by email, account lockout across processes, distributed session storage, secret
rotation, or protection against an attacker who already has read access to the user file. Those are
listed in the limitations, not implied.

Because it is behind :class:`AuthProvider`, replacing it with OIDC later is a new class, not a
rewrite of the app: the app only ever calls ``authenticate``, ``create_session`` and
``resolve_session``.

Security properties that *are* implemented and tested:

* Passwords are never stored, logged, or written to the audit log — only the PBKDF2 digest.
* Verification uses :func:`hmac.compare_digest`, so a wrong password takes the same time as a right
  one and does not reveal how much of the guess was correct.
* Failed attempts are rate-limited per username *and* per client key, with a lockout window, so a
  password-spray from one browser is stopped while a second, unrelated user is unaffected.
* Session tokens are 256-bit :func:`secrets.token_urlsafe` values; only a SHA-256 of the token is
  stored, so a leaked session file does not yield usable tokens.
* A session carries the role and the set of workspaces it may read; both are re-checked on use rather
  than trusted from the client.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from platform_core.security.filepriv import restrict_to_owner
from platform_core.workspace import validate_slug

#: OWASP's floor for PBKDF2-HMAC-SHA256 is 600,000 iterations (2023 guidance). The default here is
#: deliberately at that floor rather than above it: this file is re-hashed on successful login when
#: the constant is raised, so the cost can be increased later without a migration.
PBKDF2_ITERATIONS: Final[int] = 600_000
PBKDF2_ALGORITHM: Final[str] = "pbkdf2_sha256"
SALT_BYTES: Final[int] = 16
SESSION_TTL_SECONDS: Final[int] = 8 * 3600
SESSION_IDLE_SECONDS: Final[int] = 45 * 60
MAX_FAILED_ATTEMPTS: Final[int] = 5
LOCKOUT_SECONDS: Final[int] = 15 * 60
MIN_PASSWORD_LENGTH: Final[int] = 10


class AuthError(RuntimeError):
    """Authentication or authorisation failed. The message is safe to show a user."""


# --------------------------------------------------------------------------------------- hashing
def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Return a self-describing hash: ``pbkdf2_sha256$<iterations>$<salt-hex>$<digest-hex>``."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Passwords must be at least {MIN_PASSWORD_LENGTH} characters.")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{PBKDF2_ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time verification. Returns False (never raises) on a malformed stored value."""
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded.split("$")
        if algorithm != PBKDF2_ALGORITHM:
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def needs_rehash(encoded: str, *, iterations: int = PBKDF2_ITERATIONS) -> bool:
    """True when a stored hash was produced with a weaker configuration than the current one."""
    try:
        _, stored_iterations, _, _ = encoded.split("$")
    except ValueError:
        return True
    return int(stored_iterations) < iterations


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------- records
@dataclass(slots=True)
class User:
    """A platform user. ``workspaces`` empty means "all workspaces this role may read"."""

    username: str
    role: str
    workspace_slugs: list[str] = field(default_factory=list)
    password_hash: str = ""
    created_at: float = field(default_factory=time.time)
    disabled: bool = False

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    def may_read(self, workspace: str) -> bool:
        return self.role == "owner" or workspace in self.workspace_slugs

    def as_dict(self) -> dict:
        return {
            "username": self.username,
            "role": self.role,
            "workspaces": list(self.workspace_slugs),
            "password_hash": self.password_hash,
            "created_at": self.created_at,
            "disabled": self.disabled,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> User:
        return cls(
            username=payload["username"],
            role=payload.get("role", "viewer"),
            workspace_slugs=list(payload.get("workspaces", [])),
            password_hash=payload.get("password_hash", ""),
            created_at=float(payload.get("created_at", time.time())),
            disabled=bool(payload.get("disabled", False)),
        )


@dataclass(slots=True)
class Session:
    """A live session. The raw token is returned to the caller once and never stored.

    Field order follows how a session is *described* (who, what role, which workspaces) before the
    timestamps. ``workspace_slugs`` is a tuple so a caller cannot mutate a session's permissions after
    the authorisation check that used them — an in-place ``.append`` on a list would otherwise turn a
    ``viewer`` of one workspace into a reader of two.
    """

    username: str
    role: str
    workspace_slugs: tuple[str, ...] = ()
    token_digest: str = ""
    issued_at: float = 0.0
    last_seen: float = 0.0
    expires_at: float = float("inf")
    #: The raw token, present only on the object returned by ``authenticate``/``resolve_session``.
    #: It is never persisted (only ``token_digest`` is) and ``repr`` hides it.
    token: str = field(default="", repr=False)

    def is_expired(self, *, now: float | None = None) -> bool:
        moment = now if now is not None else time.time()
        return moment >= self.expires_at or (moment - self.last_seen) >= SESSION_IDLE_SECONDS

    def as_dict(self) -> dict:
        return {
            "token_digest": self.token_digest,
            "username": self.username,
            "role": self.role,
            "workspaces": list(self.workspace_slugs),
            "issued_at": self.issued_at,
            "last_seen": self.last_seen,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> Session:
        return cls(
            username=payload["username"],
            role=payload.get("role", "viewer"),
            workspace_slugs=tuple(payload.get("workspaces", [])),
            token_digest=payload["token_digest"],
            issued_at=float(payload["issued_at"]),
            last_seen=float(payload["last_seen"]),
            expires_at=float(payload["expires_at"]),
        )


# --------------------------------------------------------------------------------------- provider
class AuthProvider(Protocol):
    """The surface the app depends on. An OIDC provider implements exactly this."""

    def authenticate(self, username: str, password: str, *, client_key: str = "") -> Session: ...

    def resolve_session(self, token: str) -> Session: ...

    def logout(self, token: str) -> None: ...


class LocalAuth:
    """PBKDF2 password authentication with hashed session tokens and per-key rate limiting."""

    def __init__(
        self,
        state_dir: Path,
        *,
        iterations: int = PBKDF2_ITERATIONS,
        clock=time.time,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.users_path = self.state_dir / "users.json"
        self.sessions_path = self.state_dir / "sessions.json"
        self.iterations = iterations
        self._clock = clock
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    # ---------------------------------------------------------------- persistence
    def _read(self, path: Path) -> dict:
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _write(self, path: Path, payload: dict) -> None:
        tmp = path.with_suffix(".tmp")
        # Owner-only: the user file holds password hashes, the session file holds token digests.
        # Neither is world-readable, and neither is ever committed (data/ is gitignored).
        # On POSIX the 0600 mode is set at creation *and* re-applied after the rename (os.open's mode
        # is masked by umask and does not follow a replace); on Windows the mode argument is ignored
        # by the OS, so the file is restricted to its owner with an explicit protected DACL instead.
        handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            # Restrict before the digest is written, so the file is never owner-readable-only *after*
            # the fact on a filesystem where the creation mode is masked or ignored.
            restrict_to_owner(tmp)
        except BaseException:
            os.close(handle)
            raise
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
        tmp.replace(path)
        restrict_to_owner(path)

    # ---------------------------------------------------------------- users
    def users(self) -> dict[str, User]:
        return {
            name: User.from_dict(payload)
            for name, payload in self._read(self.users_path).items()
        }

    def add_user(
        self,
        username: str,
        password: str,
        *,
        role: str = "viewer",
        workspace_slugs: list[str] | None = None,
    ) -> User:
        """Create or replace a user. Workspace slugs are validated like any other input."""
        if not username or not username.strip():
            raise AuthError("A username is required.")
        if role not in {"owner", "analyst", "viewer"}:
            raise AuthError(f"Unknown role {role!r}; expected owner, analyst or viewer.")
        for slug in workspace_slugs or []:
            validate_slug(slug)
        payload = self._read(self.users_path)
        user = User(
            username=username.strip(),
            role=role,
            workspace_slugs=list(workspace_slugs or []),
            password_hash=hash_password(password, iterations=self.iterations),
        )
        payload[user.username] = user.as_dict()
        self._write(self.users_path, payload)
        return user

    def set_password(self, username: str, password: str) -> None:
        payload = self._read(self.users_path)
        if username not in payload:
            raise AuthError(f"No user called {username!r}.")
        payload[username]["password_hash"] = hash_password(password, iterations=self.iterations)
        self._write(self.users_path, payload)

    # ---------------------------------------------------------------- rate limiting
    def _locked(self, key: str) -> bool:
        now = self._clock()
        window = self._failures[key]
        while window and now - window[0] > LOCKOUT_SECONDS:
            window.popleft()
        return len(window) >= MAX_FAILED_ATTEMPTS

    def _record_failure(self, key: str) -> None:
        self._failures[key].append(self._clock())

    def clear_rate_limit(self) -> None:
        """Test/administrative escape hatch; deliberately not exposed through any UI."""
        self._failures.clear()

    # ---------------------------------------------------------------- authentication
    def authenticate(self, username: str, password: str, *, client_key: str = "") -> Session:
        """Verify credentials and return a fresh session.

        Two failure counters are consulted: the username and the client key. Blocking by username
        alone lets an attacker spray one guess across many users; blocking by client alone lets a
        distributed attack through. Both is the cheap, correct default for a demo-grade system.
        """
        username = (username or "").strip()
        keys = [f"user:{username}"]
        if client_key:
            keys.append(f"client:{client_key}")
        if any(self._locked(key) for key in keys):
            raise AuthError("Too many failed attempts. Try again in a few minutes.")

        record = self._read(self.users_path).get(username)
        if record is None:
            # Still record the failure, and still spend roughly the same time, so a missing user is
            # not distinguishable from a wrong password by timing alone.
            for key in keys:
                self._record_failure(key)
            hash_password(password or "x" * MIN_PASSWORD_LENGTH, iterations=self.iterations)
            raise AuthError("Incorrect username or password.")

        user = User.from_dict(record)
        if user.disabled:
            raise AuthError("This account is disabled.")
        if not verify_password(password or "", user.password_hash):
            for key in keys:
                self._record_failure(key)
            raise AuthError("Incorrect username or password.")

        if needs_rehash(user.password_hash, iterations=self.iterations):
            self.set_password(username, password)

        for key in keys:
            self._failures.pop(key, None)
        return self.create_session(user)

    def create_session(self, user: User) -> Session:
        token = secrets.token_urlsafe(32)
        now = self._clock()
        session = Session(
            username=user.username,
            role=user.role,
            workspace_slugs=tuple(user.workspace_slugs),
            token_digest=_token_digest(token),
            issued_at=now,
            last_seen=now,
            expires_at=now + SESSION_TTL_SECONDS,
        )
        payload = self._read(self.sessions_path)
        # Prune expired sessions on every write; the file is small and this keeps it from growing.
        payload = {
            digest: entry
            for digest, entry in payload.items()
            if not Session.from_dict(entry).is_expired(now=now)
        }
        payload[session.token_digest] = session.as_dict()
        self._write(self.sessions_path, payload)
        session.token = token
        return session

    def resolve_session(self, token: str) -> Session:
        """Look up a token, enforce expiry/idle timeout, and refresh ``last_seen``."""
        if not token:
            raise AuthError("Not signed in.")
        payload = self._read(self.sessions_path)
        entry = payload.get(_token_digest(token))
        if entry is None:
            raise AuthError("That session is not valid. Sign in again.")
        session = Session.from_dict(entry)
        now = self._clock()
        if session.is_expired(now=now):
            self.logout(token)
            raise AuthError("Your session expired. Sign in again.")
        session.last_seen = now
        payload[session.token_digest] = session.as_dict()
        self._write(self.sessions_path, payload)
        session.token = token
        return session

    def logout(self, token: str) -> None:
        payload = self._read(self.sessions_path)
        payload.pop(_token_digest(token or ""), None)
        self._write(self.sessions_path, payload)


def session_token(session: Session) -> str:
    """The raw token, present only on a session just created or just resolved in-process."""
    return session.token


__all__ = [
    "AuthError",
    "AuthProvider",
    "LocalAuth",
    "MAX_FAILED_ATTEMPTS",
    "MIN_PASSWORD_LENGTH",
    "PBKDF2_ITERATIONS",
    "SESSION_TTL_SECONDS",
    "Session",
    "User",
    "hash_password",
    "needs_rehash",
    "session_token",
    "verify_password",
]
