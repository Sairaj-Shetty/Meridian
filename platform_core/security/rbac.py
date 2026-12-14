"""Role-based access control — the authorisation half of workspace isolation.

Isolation has two halves and both are required. The *storage* half (one DuckDB file per workspace)
means a query physically cannot reach another tenant. The *authorisation* half means a signed-in user
cannot legitimately ask for a workspace they do not belong to, and cannot perform an action their role
does not allow. Neither is sufficient alone: a correct database with a missing permission check leaks
through the UI, and a correct permission check with a shared database leaks through a path nobody
thought of.

Roles are deliberately few. More roles is more surface, and a portfolio-scale platform has no use for
a fourth one.

===================  ========  =========  =======  ======  =============  ========
action               owner     analyst    viewer   demo    definition
===================  ========  =========  =======  ======  =============  ========
read workspace       any       assigned   assigned assigned list
run analytics        yes       yes        yes      yes
ask (NL→SQL)         yes       yes        yes      yes
export data          yes       yes        no       no      CSV/report download
onboard datasets     yes       no         no       no      Phase 8 upload
manage users         yes       no         no       no
delete workspace     yes       no         no       no
===================  ========  =========  =======  ======  =============  ========

``demo`` is the synthetic session used when ``MERIDIAN_AUTH=off``. It is **not** an owner: it is
scoped to the one workspace it was issued for (``olist-demo``) and has no onboarding, export or
administration rights. Phase 7's demo session was an owner, which would have exposed the first
company dataset uploaded into any deployment left in demo mode — the role exists so that "auth is
off" can never mean "every tenant is readable".
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from platform_core.security.auth import AuthError, Session


class Action(StrEnum):
    """Everything worth authorising, named once."""

    READ_WORKSPACE = "read_workspace"
    RUN_ANALYTICS = "run_analytics"
    ASK = "ask"
    EXPORT = "export"
    ONBOARD = "onboard"
    MANAGE_USERS = "manage_users"
    DELETE_WORKSPACE = "delete_workspace"


#: Role -> the actions it may perform. Anything absent is denied; there is no default-allow path.
ROLE_ACTIONS: Final[dict[str, frozenset[Action]]] = {
    "owner": frozenset(Action),
    "analyst": frozenset({Action.READ_WORKSPACE, Action.RUN_ANALYTICS, Action.ASK, Action.EXPORT}),
    "viewer": frozenset({Action.READ_WORKSPACE, Action.RUN_ANALYTICS, Action.ASK}),
    # Synthetic session for MERIDIAN_AUTH=off. Read-only, scoped to its assigned workspace(s).
    "demo": frozenset({Action.READ_WORKSPACE, Action.RUN_ANALYTICS, Action.ASK}),
}

#: Actions that require the workspace to be explicitly assigned (owners see every workspace).
SCOPED_ACTIONS: Final[frozenset[Action]] = frozenset(
    {Action.READ_WORKSPACE, Action.RUN_ANALYTICS, Action.ASK, Action.EXPORT}
)


class PermissionDenied(AuthError):
    """The authenticated user may not do this. Carries the rule that refused, for the audit log."""

    def __init__(self, message: str, *, action: str, workspace: str = "", username: str = "") -> None:
        super().__init__(message)
        self.action = action
        self.workspace = workspace
        self.username = username


def allowed_actions(role: str) -> frozenset[Action]:
    return ROLE_ACTIONS.get(role, frozenset())


def may_access_workspace(session: Session, workspace: str) -> bool:
    """Owners reach every workspace; every other role (including ``demo``) only its assigned ones."""
    if session.role not in ROLE_ACTIONS:
        return False
    if session.role == "owner":
        return True
    return workspace in session.workspace_slugs


def authorize(session: Session, action: Action, *, workspace: str = "") -> None:
    """Raise :class:`PermissionDenied` unless this session may perform ``action``.

    Call this at the *boundary* — the function that opens a connection, the endpoint that executes a
    query — not only in the UI. A hidden button is presentation; this is the control.
    """
    if action not in allowed_actions(session.role):
        raise PermissionDenied(
            f"Your role ({session.role}) cannot {action.value.replace('_', ' ')}.",
            action=action.value,
            workspace=workspace,
            username=session.username,
        )
    if action in SCOPED_ACTIONS and workspace and not may_access_workspace(session, workspace):
        raise PermissionDenied(
            f"You do not have access to workspace {workspace!r}.",
            action=action.value,
            workspace=workspace,
            username=session.username,
        )


def visible_workspaces(session: Session, all_slugs: list[str]) -> list[str]:
    """The workspaces to show in a selector: everything for an owner, the assigned set otherwise."""
    if session.role == "owner":
        return sorted(all_slugs)
    if session.role not in ROLE_ACTIONS:
        return []
    return sorted(slug for slug in all_slugs if slug in session.workspace_slugs)


@dataclass(slots=True)
class Principal:
    """A resolved caller: who they are, what they may do, and which workspace they are acting in.

    Passing a ``Principal`` (rather than a bare username) into analytics functions is what makes the
    authorisation check hard to forget: the workspace and the role travel together with the caller.
    """

    username: str
    role: str
    workspace: str

    @classmethod
    def from_session(cls, session: Session, workspace: str) -> Principal:
        authorize(session, Action.READ_WORKSPACE, workspace=workspace)
        return cls(username=session.username, role=session.role, workspace=workspace)

    def require(self, action: Action) -> None:
        if action not in allowed_actions(self.role):
            raise PermissionDenied(
                f"Your role ({self.role}) cannot {action.value.replace('_', ' ')}.",
                action=action.value,
                workspace=self.workspace,
                username=self.username,
            )


__all__ = [
    "Action",
    "PermissionDenied",
    "Principal",
    "ROLE_ACTIONS",
    "allowed_actions",
    "authorize",
    "may_access_workspace",
    "visible_workspaces",
]
