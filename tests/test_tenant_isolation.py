"""Phase 7 acceptance: one workspace must not be able to read another's data.

This is the test file the phase exists for. "Workspace isolation is secure" is not a claim anyone
should accept from a README, so every crossing an attacker (or a bug) could take is attempted here
against **two real, separately populated warehouses** — a supermarket chain and a telecom churn
table, neither of them Olist:

1. a query naming the other workspace's table,
2. a query naming the other workspace's column,
3. a schema-qualified reference to the other workspace's schema,
4. ``ATTACH`` of the other workspace's database file,
5. ``read_parquet`` / ``read_csv_auto`` against a path outside the workspace,
6. a path traversal in the slug (``../other``, absolute paths, symlinks),
7. a signed-in user asking for a workspace they were not assigned (RBAC),
8. a viewer trying to export or onboard (role matrix),
9. the Ask Meridian NL→SQL path, which is a *separate* code path to the guard,
10. the audit log, which must contain the refusal.

Each test asserts the *outcome*, not the intention: an exception of the right type, or a result set
that provably cannot contain the other tenant's data.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from platform_core.registry import WorkspaceRegistry, default_registry
from platform_core.schema_view import SchemaView
from platform_core.security.audit import AuditLog
from platform_core.security.auth import LocalAuth, Session
from platform_core.security.rbac import Action, PermissionDenied, Principal, authorize
from platform_core.session import open_session, run_guarded, workspace_connection
from platform_core.workspace import WorkspaceError, validate_slug
from tests._company_data import describe, dump, load_into_workspace, workspace_columns


# --------------------------------------------------------------------------------------- fixtures
@pytest.fixture()
def two_companies(tmp_path, supermarket_csv, telco_csv):
    """Two real workspaces with genuinely different data, plus a registry over them."""
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    alpha = registry.create("alpha-retail", display_name="Alpha Retail")
    beta = registry.create("beta-telecom", display_name="Beta Telecom")
    assert load_into_workspace(alpha, supermarket_csv, "sales") == 1000
    assert load_into_workspace(beta, telco_csv, "customers_churn") == 7043
    return registry, alpha, beta


@pytest.fixture()
def auth(tmp_path) -> LocalAuth:
    # A low iteration count keeps the suite fast; production uses 600,000 (see auth.PBKDF2_ITERATIONS).
    return LocalAuth(tmp_path / "auth", iterations=1000)


@pytest.fixture()
def owner_session(auth) -> Session:
    auth.add_user("owner", "owner-password-1", role="owner")
    return auth.authenticate("owner", "owner-password-1")


@pytest.fixture()
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path / "audit")


# ---------------------------------------------------------------------------------- slug safety
@pytest.mark.parametrize(
    "hostile",
    ["../beta-telecom", "../../etc", "/etc/passwd", "alpha/../beta", "..", ".", "alpha retail", "A-Upper"],
)
def test_hostile_slugs_are_refused(hostile: str) -> None:
    with pytest.raises(WorkspaceError):
        validate_slug(hostile)


def test_registry_containment_holds_for_every_resolved_path(tmp_path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    registry.create("alpha-retail")
    root = (tmp_path / "workspaces").resolve()
    for slug in registry.list_slugs():
        resolved = registry.path_for(slug).resolve()
        # is_relative_to compares path components (and is case-insensitive on Windows), unlike a
        # string prefix which a sibling like "workspaces-old" could satisfy.
        assert resolved.is_relative_to(root)


def test_symlink_escape_is_refused(tmp_path) -> None:
    """A symlinked workspace directory must not resolve outside the managed root.

    Creating a symlink needs a privilege on Windows (``SeCreateSymbolicLinkPrivilege``, Developer
    Mode or an elevated shell); without it the OS raises ``WinError 1314``. That is the *only*
    condition under which this test skips — the containment assertion itself runs wherever a symlink
    can be created, on Windows and POSIX alike. Any other failure is a real error and is raised.
    """
    from platform_core.security.filepriv import symlink_unavailable

    root = tmp_path / "workspaces"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "workspace.json").write_text(
        json.dumps({"slug": "evil", "display_name": "evil"}), encoding="utf-8"
    )
    try:
        (root / "evil").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if symlink_unavailable(exc):
            pytest.skip(
                f"cannot create a symlink on this system ({type(exc).__name__}: {exc}); "
                "the containment rule itself is still asserted by the path tests"
            )
        raise
    registry = WorkspaceRegistry(root)
    # path_for resolves the symlink, so containment fails and the workspace is not resolvable.
    with pytest.raises(WorkspaceError):
        registry.get("evil")


def test_reserved_names_are_refused(tmp_path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    for slug in ("admin", "platform", "workspaces"):
        with pytest.raises(WorkspaceError):
            registry.create(slug)


def test_workspace_cannot_be_created_twice(tmp_path) -> None:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    registry.create("alpha-retail")
    with pytest.raises(WorkspaceError):
        registry.create("alpha-retail")


# ------------------------------------------------------------------- the storage boundary itself
def test_alpha_database_physically_lacks_betas_table(two_companies) -> None:
    """The first wall: beta's table is not in alpha's catalogue at all."""
    registry, alpha, beta = two_companies
    connection = alpha.connect()
    try:
        assert connection.execute("SELECT count(*) FROM main_gold.sales").fetchone()[0] == 1000
        with pytest.raises(duckdb.Error):
            connection.execute("SELECT count(*) FROM main_gold.customers_churn")
    finally:
        connection.close()


def test_attach_of_another_workspace_is_blocked_by_the_connection(two_companies) -> None:
    """The second wall. Measured on DuckDB 1.1.3: without ``enable_external_access=false`` a
    **read-only** handle happily ATTACHes another database file, so this assertion is the difference
    between a real boundary and a claimed one."""
    registry, alpha, beta = two_companies
    connection = alpha.connect()
    try:
        with pytest.raises(duckdb.Error) as excinfo:
            connection.execute(f"ATTACH '{beta.warehouse_path.as_posix()}' AS other")
        assert "external access" in str(excinfo.value).lower() or "permission" in str(excinfo.value).lower()
    finally:
        connection.close()


def test_file_scanning_outside_the_workspace_is_blocked(two_companies) -> None:
    registry, alpha, beta = two_companies
    connection = alpha.connect()
    try:
        # as_posix(): a Windows path contains backslashes, which are escape characters inside a
        # DuckDB string literal. Forward slashes are accepted on both platforms.
        with pytest.raises(duckdb.Error):
            connection.execute(f"SELECT * FROM read_csv_auto('{beta.warehouse_path.as_posix()}')")
    finally:
        connection.close()


# ------------------------------------------------------------- the guard refuses cross-tenant SQL
def test_guard_refuses_the_other_workspace_table(two_companies) -> None:
    from genai import sql_guard

    registry, alpha, beta = two_companies
    connection = alpha.connect()
    try:
        view = SchemaView.for_workspace("alpha-retail", connection)
    finally:
        connection.close()
    with pytest.raises(sql_guard.GuardError) as excinfo:
        sql_guard.validate("SELECT * FROM customers_churn", view)
    assert excinfo.value.code == "unknown_relation"
    # The refusal names the workspace's own tables, not the other tenant's.
    assert "sales" in str(excinfo.value)
    assert "customers_churn" not in str(excinfo.value).split("Askable")[-1]


def test_guard_refuses_the_other_workspace_column(two_companies) -> None:
    from genai import sql_guard

    registry, alpha, beta = two_companies
    connection = alpha.connect()
    try:
        view = SchemaView.for_workspace("alpha-retail", connection)
    finally:
        connection.close()
    with pytest.raises(sql_guard.GuardError) as excinfo:
        sql_guard.validate("SELECT Churn FROM sales", view)
    assert excinfo.value.code == "unknown_column"


def test_guard_refuses_a_schema_qualified_foreign_reference(two_companies) -> None:
    from genai import sql_guard

    registry, alpha, beta = two_companies
    connection = alpha.connect()
    try:
        view = SchemaView.for_workspace("alpha-retail", connection)
    finally:
        connection.close()
    with pytest.raises(sql_guard.GuardError) as excinfo:
        sql_guard.validate("SELECT * FROM beta.main_gold.customers_churn", view)
    assert excinfo.value.code == "schema"


def test_guard_view_sees_only_its_own_tables(two_companies) -> None:
    registry, alpha, beta = two_companies
    for workspace, expected, forbidden in (
        (alpha, "sales", "customers_churn"),
        (beta, "customers_churn", "sales"),
    ):
        connection = workspace.connect()
        try:
            view = SchemaView.for_workspace(workspace.slug, connection)
        finally:
            connection.close()
        assert expected in view.tables
        assert forbidden not in view.tables


# ------------------------------------------------------------------------- end-to-end via session
def test_run_guarded_reads_own_data_and_audits_it(two_companies, owner_session, audit) -> None:
    registry, alpha, beta = two_companies
    execution = run_guarded(
        slug="alpha-retail",
        user=owner_session,
        sql="SELECT Branch, sum(Total) AS revenue FROM sales GROUP BY Branch ORDER BY 2 DESC",
        registry=registry,
        audit=audit,
    )
    assert len(execution.frame) == 3  # three branches in the supermarket data
    events = audit.events()
    assert events[-1]["action"] == "sql.validate"
    assert events[-1]["outcome"] == "allow"
    assert events[-1]["workspace"] == "alpha-retail"


def test_run_guarded_refuses_cross_tenant_sql_and_records_a_denial(two_companies, owner_session, audit) -> None:
    from genai import sql_guard

    registry, alpha, beta = two_companies
    with pytest.raises(sql_guard.GuardError):
        run_guarded(
            slug="alpha-retail",
            user=owner_session,
            sql="SELECT customerID, Churn FROM customers_churn",
            registry=registry,
            audit=audit,
        )
    denials = [event for event in audit.events() if event["outcome"] == "deny"]
    assert denials, "a refused cross-tenant query must appear in the audit log"
    assert denials[-1]["workspace"] == "alpha-retail"
    assert denials[-1]["object_id"], "the query fingerprint is recorded instead of the SQL text"


# -------------------------------------------------------------------------------- RBAC boundary
def test_user_without_the_workspace_is_refused(two_companies, auth, audit) -> None:
    registry, alpha, beta = two_companies
    auth.add_user("analyst-a", "analyst-a-pass", role="analyst", workspace_slugs=["alpha-retail"])
    session = auth.authenticate("analyst-a", "analyst-a-pass")

    assert open_session(slug="alpha-retail", user=session, registry=registry, audit=audit).workspace.slug == "alpha-retail"
    with pytest.raises(PermissionDenied) as excinfo:
        open_session(slug="beta-telecom", user=session, registry=registry, audit=audit)
    assert "beta-telecom" in str(excinfo.value)
    assert any(event["outcome"] == "deny" for event in audit.events())


def test_owner_sees_every_workspace_but_analyst_sees_one(two_companies, auth) -> None:
    from platform_core.security.rbac import visible_workspaces

    registry, alpha, beta = two_companies
    auth.add_user("owner", "owner-password-1", role="owner")
    auth.add_user("analyst-a", "analyst-a-pass", role="analyst", workspace_slugs=["alpha-retail"])
    slugs = registry.list_slugs()
    assert visible_workspaces(auth.authenticate("owner", "owner-password-1"), slugs) == slugs
    assert visible_workspaces(auth.authenticate("analyst-a", "analyst-a-pass"), slugs) == ["alpha-retail"]


@pytest.mark.parametrize(
    ("role", "action", "allowed"),
    [
        ("viewer", Action.RUN_ANALYTICS, True),
        ("viewer", Action.EXPORT, False),
        ("viewer", Action.ONBOARD, False),
        ("analyst", Action.EXPORT, True),
        ("analyst", Action.ONBOARD, False),
        ("analyst", Action.MANAGE_USERS, False),
        ("owner", Action.MANAGE_USERS, True),
        ("owner", Action.DELETE_WORKSPACE, True),
    ],
)
def test_role_matrix(role: str, action: Action, allowed: bool) -> None:
    session = Session(username="u", role=role, workspace_slugs=("alpha-retail",))
    if allowed:
        authorize(session, action, workspace="alpha-retail")
    else:
        with pytest.raises(PermissionDenied):
            authorize(session, action, workspace="alpha-retail")


def test_unknown_role_is_denied_everything() -> None:
    session = Session(username="u", role="intern", workspace_slugs=("alpha-retail",))
    with pytest.raises(PermissionDenied):
        authorize(session, Action.RUN_ANALYTICS, workspace="alpha-retail")


def test_audit_log_contains_no_row_data(two_companies, owner_session, audit) -> None:
    registry, alpha, beta = two_companies
    run_guarded(
        slug="alpha-retail",
        user=owner_session,
        sql="SELECT Payment, count(*) AS n FROM sales GROUP BY 1",
        registry=registry,
        audit=audit,
    )
    raw = audit.path.read_text(encoding="utf-8")
    assert "Ewallet" not in raw and "Cash" not in raw, "result rows must never reach the audit log"
    assert "SELECT Payment" not in raw, "raw SQL is not stored; a fingerprint is"


# --------------------------------------------------------------------- Ask Meridian's own path
def test_ask_meridian_cannot_reach_the_other_workspace(two_companies, owner_session) -> None:
    """The assistant is a second code path into the database, so it gets its own attack.

    A hostile "provider" emits cross-tenant SQL; the guard must refuse it before execution.
    """
    from genai import agent, providers

    registry, alpha, beta = two_companies

    class Hostile:
        """A provider that emits cross-tenant SQL, standing in for a confused or adversarial model."""

        name = "hostile"
        model = "hostile-1"

        def complete(self, prompt: str, *, system: str):
            return providers.LLMReply(
                text="SELECT customerID, Churn FROM customers_churn",
                provider="hostile",
                model="hostile-1",
                tokens=1,
            )

    with workspace_connection(slug="alpha-retail", user=owner_session, registry=registry) as bound:
        assistant = agent.AskMeridian.from_connection(
            bound.connection,
            provider=Hostile(),
            record=False,
            schema_view=bound.guard_view(),
        )
        answer = assistant.ask("Show me customer churn", bound.connection)

    assert answer.status == "refused"
    assert answer.guard_code == "unknown_relation"
    assert answer.frame is None or answer.frame.empty


def test_ask_meridian_answers_inside_its_own_workspace(two_companies, owner_session) -> None:
    """The positive half: the same path works on the workspace's own (non-Olist) schema."""
    from genai import agent, providers

    registry, alpha, beta = two_companies

    class Scripted:
        """Correct SQL for this workspace, but written against a schema the provider has never seen —
        which is the point: the catalogue, not the model, decides what is legal."""

        name = "scripted"
        model = "scripted-1"

        def complete(self, prompt: str, *, system: str):
            return providers.LLMReply(
                text="SELECT Branch, sum(Total) AS revenue FROM main_gold.sales GROUP BY 1 ORDER BY 2 DESC",
                provider="scripted",
                model="scripted-1",
                tokens=1,
            )

    with workspace_connection(slug="alpha-retail", user=owner_session, registry=registry) as bound:
        assistant = agent.AskMeridian.from_connection(
            bound.connection,
            provider=Scripted(),
            record=False,
            schema_view=bound.guard_view(),
        )
        answer = assistant.ask("Which branch has the highest revenue?", bound.connection)

    assert answer.status == "ok", answer.explanation
    assert len(answer.frame) == 3


# ---------------------------------------------------------------------------- demo parity
def test_demo_workspace_is_registered_and_default(demo_warehouse) -> None:
    registry = default_registry()
    assert "olist-demo" in registry.list_slugs()
    workspace = registry.get(None)  # default
    assert workspace.slug == "olist-demo"
    assert workspace.kind == "builtin"
    assert workspace.warehouse_path.name == "meridian.duckdb"


def test_demo_view_matches_the_pre_phase7_constants() -> None:
    """Parity: the demo tenant's policy is exactly what the guard used before Phase 7."""
    from genai.catalog import ALLOWED_TABLES, BLOCKED_COLUMNS, PERSON_IDENTIFIERS

    view = SchemaView.olist_demo()
    assert view.tables == frozenset(ALLOWED_TABLES)
    assert view.person_identifiers == frozenset(PERSON_IDENTIFIERS)
    assert view.blocked_columns == dict(BLOCKED_COLUMNS)


def test_principal_carries_workspace_and_role() -> None:
    session = Session(username="u", role="analyst", workspace_slugs=("alpha-retail",))
    principal = Principal.from_session(session, "alpha-retail")
    assert (principal.username, principal.role, principal.workspace) == ("u", "analyst", "alpha-retail")
    with pytest.raises(PermissionDenied):
        Principal.from_session(session, "beta-telecom")


def test_evidence_is_recorded_for_this_phase(two_companies) -> None:
    """Write the two-workspace description to reports/acceptance/phase7/ (best effort, gitignored data)."""
    registry, alpha, beta = two_companies
    target = Path("reports") / "acceptance" / "phase7" / "workspaces_under_test.json"
    payload = {"alpha": describe(alpha), "beta": describe(beta)}
    payload["alpha"]["columns"] = workspace_columns(alpha, "sales")[:6]
    payload["beta"]["columns"] = workspace_columns(beta, "customers_churn")[:6]
    dump(payload, target)
    assert target.is_file()
