"""Login gate for the Streamlit app.

The gate is *opt-in by environment* and that is a deliberate, documented decision rather than a
shortcut. Set ``MERIDIAN_AUTH=local`` to require a login:

* **off (default)** — a synthetic, read-only, demo-scoped session for the built-in demo workspace. This is what the AppTest
  suite, the CI e2e job and anyone running `streamlit run` against the Olist lakehouse get, so the
  existing single-tenant product keeps working exactly as it did.
* **local** — a real PBKDF2 login (see :mod:`platform_core.security.auth`), a workspace selector
  filtered by role, and every query path bound to the signed-in user's workspace.

A deployment that serves more than one company **must** set ``MERIDIAN_AUTH=local``; the README says
so next to the limitations, because an auth gate that silently defaults to "open" is the exact failure
mode this phase exists to prevent. The demo default is safe only because it grants access to a public
dataset and to nothing else — .gitignore keeps uploaded company data out of the repository, and the
synthetic session cannot reach a managed workspace because it is not owned by the demo user.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from platform_core.registry import DEFAULT_WORKSPACE  # noqa: E402
from platform_core.security.auth import AuthError, LocalAuth, Session, User, session_token  # noqa: E402
from platform_core.security.filepriv import restrict_to_owner  # noqa: E402

SESSION_KEY = "meridian_session_token"
WORKSPACE_KEY = "meridian_workspace"

#: The username the synthetic demo session is recorded as. Audit entries name it, so a reviewer can
#: tell "nobody was signed in" from "an owner did this".
DEMO_USER = "demo-user"


def auth_mode() -> str:
    """``off`` (demo) or ``local``. Anything else is treated as ``local`` — fail closed on typos."""
    value = os.getenv("MERIDIAN_AUTH", "off").strip().lower()
    if value in {"", "off", "none", "demo"}:
        return "off"
    return "local"


def auth_state_dir() -> Path:
    """Where ``users.json`` / ``sessions.json`` live: next to the workspace metadata, not in the repo."""
    from src.config import get_settings

    return Path(os.getenv("MERIDIAN_AUTH_DIR") or (get_settings().data_dir / "auth"))


def _provider() -> LocalAuth:
    return LocalAuth(auth_state_dir())


def demo_session() -> Session:
    """A synthetic session for the public demo dataset. Never persisted, never a real user.

    The role is ``demo``, not ``owner``: it is scoped to ``olist-demo`` and cannot reach an uploaded
    company workspace or onboard/export. Phase 7 used ``owner`` here, which meant anyone reaching an
    ``MERIDIAN_AUTH=off`` deployment could read the first company dataset uploaded to it.
    """
    return Session(
        username=DEMO_USER,
        role="demo",
        workspace_slugs=(DEFAULT_WORKSPACE,),
        token_digest="",
        issued_at=0.0,
        last_seen=0.0,
        expires_at=float("inf"),
    )


def current_user() -> Session:
    """The signed-in session, or the demo session when auth is off.

    Calls :func:`st.stop` after rendering the login form when auth is on and nobody is signed in, so a
    page cannot render past this point unauthenticated.
    """
    if auth_mode() == "off":
        return demo_session()

    token = st.session_state.get(SESSION_KEY, "")
    if token:
        try:
            return _provider().resolve_session(token)
        except AuthError:
            st.session_state.pop(SESSION_KEY, None)

    _login_form()
    st.stop()
    raise RuntimeError("unreachable")  # pragma: no cover - st.stop raises


def _login_form() -> None:
    st.title("Meridian")
    st.caption("Sign in to your company workspace")
    with st.form("login", clear_on_submit=False):
        username = st.text_input("Username", autocomplete="username")
        password = st.text_input("Password", type="password", autocomplete="current-password")
        submitted = st.form_submit_button("Sign in", type="primary")
    if submitted:
        provider = _provider()
        try:
            session = provider.authenticate(username, password, client_key=_client_key())
        except AuthError as exc:
            # The message is deliberately identical for "no such user" and "wrong password".
            st.error(str(exc))
            return
        st.session_state[SESSION_KEY] = session_token(session)
        st.session_state.pop(WORKSPACE_KEY, None)
        st.rerun()
    st.caption(
        "Authentication is an initial local implementation (PBKDF2, hashed session tokens, per-user "
        "rate limiting). It is not an enterprise identity solution — see the README limitations."
    )


def _client_key() -> str:
    """A coarse per-browser key for rate limiting. Never an IP lookup behind a proxy."""
    try:  # Streamlit exposes the request context only inside a script run
        headers = getattr(st.context, "headers", {}) or {}
        agent = headers.get("User-Agent", "unknown")[:80]
        return f"{agent}"
    except Exception:  # pragma: no cover - older Streamlit
        return "unknown"


def logout_button() -> None:
    """Render a sign-out control in the sidebar (no-op in demo mode)."""
    if auth_mode() == "off":
        return
    user = st.session_state.get("meridian_user", "")
    with st.sidebar:
        st.caption(f"Signed in as **{user or 'unknown'}**")
        if st.button("Sign out", key="logout"):
            token = st.session_state.pop(SESSION_KEY, "")
            if token:
                _provider().logout(token)
            st.session_state.pop(WORKSPACE_KEY, None)
            st.rerun()


def ensure_demo_user() -> User | None:
    """Create the demo owner account on first run when auth is on, with a printed one-time password.

    Deliberately *not* a hardcoded password in the repository: the generated value is printed to the
    server console once and written to a file with 0600 permissions, so a public clone has no usable
    credential.
    """
    if auth_mode() == "off":
        return None
    provider = _provider()
    if provider.users():
        return None
    import secrets

    password = secrets.token_urlsafe(18)
    user = provider.add_user("owner", password, role="owner")
    notice = auth_state_dir() / "FIRST_LOGIN.txt"
    notice.parent.mkdir(parents=True, exist_ok=True)
    # Create the notice already owner-only so the password is never world-readable, not even briefly.
    # `mode` is honoured on POSIX and ignored on Windows, hence the explicit ACL restriction below.
    notice.touch(mode=0o600, exist_ok=True)
    restrict_to_owner(notice)
    notice.write_text(
        "Meridian initial administrator\n"
        "==============================\n"
        f"username: {user.username}\npassword: {password}\n\n"
        "Sign in, then rotate this password. Delete this file afterwards.\n",
        encoding="utf-8",
    )
    restrict_to_owner(notice)
    print(f"[meridian] created initial user 'owner'; credentials in {notice}", file=sys.stderr)
    return user


__all__ = [
    "DEMO_USER",
    "SESSION_KEY",
    "WORKSPACE_KEY",
    "auth_mode",
    "auth_state_dir",
    "current_user",
    "demo_session",
    "ensure_demo_user",
    "logout_button",
]
