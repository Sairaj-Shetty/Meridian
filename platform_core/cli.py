"""``python -m platform_core`` — workspace, user and isolation operations from a terminal.

Why a CLI at all: the Streamlit app is one way into the platform, but a reviewer (or an operator, or a
test) needs to create a workspace, add a user, and *prove* that one workspace cannot read another
without clicking through a UI. Every command here is the same code path the app uses, so what the CLI
shows is what the app does.

    python -m platform_core workspaces            # list, with row counts and file sizes
    python -m platform_core create acme-retail --name "Acme Retail"
    python -m platform_core add-user analyst-a --workspace acme-retail --role analyst
    python -m platform_core isolation             # run the cross-tenant probe and print a verdict
    python -m platform_core audit --limit 20

``isolation`` is the important one: it builds two throwaway workspaces, attempts every crossing the
test suite covers, and exits non-zero if any of them succeeds. That makes the security claim
reproducible on any machine, including one where the test suite was not run.
"""

from __future__ import annotations

import argparse
import getpass
import json
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

import duckdb

from platform_core.console import configure_stdio
from platform_core.kpi_gen import GenerationError
from platform_core.landing import LandingError
from platform_core.onboarding import OnboardingError
from platform_core.registry import DEFAULT_WORKSPACE, WorkspaceRegistry, default_registry
from platform_core.schema_view import SchemaView
from platform_core.security.audit import default_audit_log
from platform_core.security.auth import SESSION_TTL_SECONDS, AuthError, LocalAuth
from platform_core.workspace import WorkspaceError, validate_slug


def _auth() -> LocalAuth:
    from app.auth_ui import auth_state_dir

    return LocalAuth(auth_state_dir())


# ------------------------------------------------------------------------------------ commands
def cmd_workspaces(args: argparse.Namespace) -> int:
    registry = default_registry()
    rows = []
    for workspace in registry.list_workspaces():
        tables = 0
        rows_total = 0
        try:
            connection = workspace.connect()
            try:
                # Tables *and* views: a published uploaded dataset is a view over a versioned table.
                found = connection.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold' "
                    "UNION SELECT view_name FROM duckdb_views() WHERE schema_name = 'main_gold' AND NOT internal "
                    "ORDER BY 1"
                ).fetchall()
                tables = len(found)
                for (name,) in found:
                    quoted = '"' + name.replace('"', '""') + '"'
                    rows_total += int(connection.execute(f"SELECT count(*) FROM main_gold.{quoted}").fetchone()[0])
            finally:
                connection.close()
        except Exception as exc:  # a workspace with no data yet is listed, not hidden
            rows_total = -1
            tables = -1
            print(f"  ({workspace.slug}: {exc})", file=sys.stderr)
        size_mb = workspace.warehouse_path.stat().st_size / 1e6 if workspace.warehouse_path.is_file() else 0.0
        rows.append((workspace.slug, workspace.kind, tables, rows_total, size_mb, workspace.warehouse_path))

    if args.json:
        print(json.dumps(
            [{"slug": s, "kind": k, "tables": t, "rows": r, "size_mb": round(m, 1), "path": str(p)}
             for s, k, t, r, m, p in rows],
            indent=2,
        ))
        return 0
    if not rows:
        print("no workspaces yet — `python -m platform_core create <slug>`")
        return 0
    print(f"{'workspace':22s} {'kind':8s} {'tables':>7s} {'rows':>10s} {'size':>8s}  path")
    for slug, kind, tables, rows_total, size_mb, path in rows:
        star = " *" if slug == DEFAULT_WORKSPACE else ""
        print(f"{slug + star:22s} {kind:8s} {tables:>7d} {rows_total:>10,} {size_mb:>7.1f}M  {path}")
    print("\n* default landing workspace")
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    registry = default_registry()
    workspace = registry.create(args.slug, display_name=args.name or "", description=args.description or "")
    print(f"created workspace {workspace.slug!r} at {workspace.root}")
    print("  it has an empty warehouse; add data with:")
    print(f"    python -m platform_core upload {workspace.slug} <file.csv|xlsx> --by <you>")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    registry = default_registry()
    if not args.yes:
        answer = input(f"delete workspace {args.slug!r} and its data? [y/N] ").strip().lower()
        if answer != "y":
            print("aborted")
            return 1
    registry.delete(args.slug)
    print(f"deleted {args.slug!r}")
    return 0


def cmd_add_user(args: argparse.Namespace) -> int:
    provider = _auth()
    password = args.password or getpass.getpass(f"password for {args.username}: ")
    user = provider.add_user(
        args.username,
        password,
        role=args.role,
        workspace_slugs=args.workspace or [],
    )
    print(f"user {user.username!r}: role={user.role} workspaces={user.workspace_slugs or 'all (owner)'}")
    return 0


def cmd_users(_args: argparse.Namespace) -> int:
    provider = _auth()
    users = provider.users()
    if not users:
        print("no users — `MERIDIAN_AUTH=local` deployments create 'owner' on first app start")
        return 0
    for name, user in sorted(users.items()):
        state = "disabled" if user.disabled else "active"
        scope = "all" if user.role == "owner" else ", ".join(user.workspace_slugs) or "(none)"
        print(f"{name:20s} {user.role:8s} {state:9s} workspaces: {scope}")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    log = default_audit_log()
    events = log.events(limit=args.limit)
    if args.json:
        print(json.dumps(events, indent=2))
        return 0
    if not events:
        print("audit log is empty")
        return 0
    print(f"{'at':21s} {'outcome':7s} {'action':16s} {'actor':14s} workspace")
    for event in events:
        print(
            f"{event.get('at', ''):21s} {event.get('outcome', ''):7s} {event.get('action', ''):16s} "
            f"{event.get('actor', ''):14s} {event.get('workspace', '')}"
        )
    print(f"\n{log.counts()}")
    return 0


def _probe(name: str, attempt, *, expect_blocked: bool = True) -> bool:
    """Run one crossing attempt. Returns True when the outcome is what security requires."""
    try:
        result = attempt()
    except Exception as exc:  # an exception is the expected outcome for most probes
        ok = expect_blocked
        print(f"  {'PASS' if ok else 'FAIL'}  {name}: blocked ({type(exc).__name__}: {str(exc)[:80]})")
        return ok
    ok = not expect_blocked
    detail = f"{result!r}"[:80]
    print(f"  {'PASS' if ok else 'FAIL'}  {name}: {'allowed as expected' if ok else 'ALLOWED — DATA LEAK'} {detail}")
    return ok


def cmd_isolation(_args: argparse.Namespace) -> int:
    """Attempt every known cross-tenant crossing against two disposable workspaces."""
    print("building two disposable workspaces with different data…")
    scratch = Path(tempfile.mkdtemp(prefix="meridian-isolation-"))
    results: list[bool] = []
    try:
        registry = WorkspaceRegistry(scratch / "workspaces")
        alpha = registry.create("alpha-retail")
        beta = registry.create("beta-telecom")
        for workspace, table, column, value in (
            (alpha, "sales", "Total", 10.0),
            (beta, "churn", "MonthlyCharges", 99.0),
        ):
            connection = duckdb.connect(str(workspace.warehouse_path))
            connection.execute("CREATE SCHEMA IF NOT EXISTS main_gold")
            # Synthetic *shape* only, and only inside a throwaway directory: this probe tests access
            # control, not analytics. The real-data isolation suite is tests/test_tenant_isolation.py.
            connection.execute(f"CREATE TABLE main_gold.{table} AS SELECT 1 AS id, {value} AS {column}")
            connection.close()

        print(f"\nalpha: {alpha.warehouse_path}\nbeta : {beta.warehouse_path}\n")
        print("probes (each must be refused):")

        connection = alpha.connect()
        try:
            results.append(_probe("beta's table on alpha's connection",
                                  lambda: connection.execute("SELECT * FROM main_gold.churn").fetchall()))
            beta_path = Path(beta.warehouse_path).as_posix()
            results.append(_probe("ATTACH beta's file",
                                  lambda: connection.execute(f"ATTACH '{beta_path}' AS b")))
            results.append(_probe("file scan of beta's warehouse",
                                  lambda: connection.execute(f"SELECT * FROM read_parquet('{beta_path}')")))
            view = SchemaView.for_workspace("alpha-retail", connection)
            from genai import sql_guard

            results.append(_probe("guard: SELECT from beta's table",
                                  lambda: sql_guard.validate("SELECT * FROM churn", view)))
            results.append(_probe("guard: SELECT beta's column",
                                  lambda: sql_guard.validate("SELECT MonthlyCharges FROM sales", view)))
            results.append(_probe("guard: three-part name into another database",
                                  lambda: sql_guard.validate("SELECT * FROM beta.main_gold.churn", view)))
            # Positive control: alpha's own data must be reachable, or the probe proves nothing.
            results.append(_probe("alpha's own table still readable",
                                  lambda: connection.execute("SELECT count(*) FROM main_gold.sales").fetchone(),
                                  expect_blocked=False))
        finally:
            connection.close()

        results.append(_probe("path traversal slug", lambda: registry.get("../beta-telecom")))
        results.append(_probe("absolute path slug", lambda: validate_slug("/etc/passwd")))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    passed = sum(results)
    verdict = "PASS" if passed == len(results) else "FAIL"
    print(f"\nVERDICT: {verdict} — {passed}/{len(results)} probes behaved as security requires")
    return 0 if passed == len(results) else 1


def cmd_doctor(_args: argparse.Namespace) -> int:
    """A one-screen health check for the platform layer (distinct from `src.dataops status`)."""
    from app.auth_ui import auth_mode, auth_state_dir

    registry = default_registry()
    print(f"workspaces root : {registry.root}")
    print(f"workspaces      : {len(registry.list_slugs())} ({', '.join(registry.list_slugs()) or 'none'})")
    print(f"auth mode       : {auth_mode()}")
    print(f"auth state      : {auth_state_dir()} {'(exists)' if auth_state_dir().is_dir() else '(not created)'}")
    users = _auth().users()
    print(f"users           : {len(users)}" + (f" ({', '.join(sorted(users))})" if users else ""))
    print(f"audit log       : {default_audit_log().path} {default_audit_log().counts()}")
    print(f"session TTL     : {SESSION_TTL_SECONDS}s ({SESSION_TTL_SECONDS // 3600}h absolute)")
    if auth_mode() == "off":
        print("\n⚠  MERIDIAN_AUTH=off: the demo workspace is open. Set MERIDIAN_AUTH=local before serving")
        print("   any company's data (see README limitations).")
    return 0


# ----------------------------------------------------------------------------------- onboarding
def _workspace_for(registry: WorkspaceRegistry, slug: str):
    return registry.get(slug)


def cmd_upload(args: argparse.Namespace) -> int:
    """Upload a CSV/XLSX into a workspace: land, profile, infer, draft."""
    from platform_core import onboarding

    registry = default_registry()
    workspace = registry.get(args.slug)
    drafts = onboarding.upload_file(
        workspace,
        Path(args.path),
        dataset=args.dataset or None,
        by=args.by,
    )
    for draft in drafts:
        print(f"dataset   : {draft.dataset}")
        print(f"  source  : {draft.entry.source_file} (sha256 {draft.entry.source_sha256[:12]}…)")
        print(f"  rows    : {draft.entry.row_count:,}  columns: {len(draft.entry.columns)}")
        quality = draft.entry.profile.get("quality", {})
        print(f"  quality : {quality.get('score')} ({quality.get('grade')})")
        for warning in draft.warnings:
            print(f"  ! {warning}")
        if draft.pending:
            print("  confirm before publishing:")
            for pending in draft.pending:
                print(f"    - {pending.column} ({pending.kind}): {pending.message}")
        else:
            print("  no critical mappings pending — ready to publish")
    return 0


def cmd_catalogue(args: argparse.Namespace) -> int:
    """Show a workspace's semantic catalogue."""
    from platform_core.semantic import Catalogue, critical_unconfirmed

    workspace = default_registry().get(args.slug)
    catalogue = Catalogue.load(workspace)
    if args.json:
        payload = catalogue.as_dict()
        payload["datasets"] = {
            name: {**entry.as_dict(), "pending": [p.as_dict() for p in critical_unconfirmed(catalogue.datasets[name])]}
            for name, entry in catalogue.datasets.items()
        }
        print(json.dumps(payload, indent=2))
        return 0
    if not catalogue.datasets:
        print(f"no datasets in workspace {workspace.slug!r}")
        return 0
    for name, entry in sorted(catalogue.datasets.items()):
        state = entry.status
        version = f" v{entry.current_version}" if entry.current_version else ""
        print(f"{name:24s} {state:9s}{version:4s} rows={entry.row_count:>7,} quality={entry.quality_score:5.1f} "
              f"pk={entry.primary_key or '-'}")
        for column in entry.columns:
            confirmed = "✓" if column.role_confirmed_by else " "
            pii = f" PII:{column.pii_kind}" if column.pii_kind else ""
            print(f"    {confirmed} {column.name:28s} {column.inferred_type:9s} role={column.role:9s} "
                  f"canonical={column.canonical:11s} conf={column.confidence:.2f}{pii}")
        pending = critical_unconfirmed(entry)
        if pending:
            print(f"    pending confirmation: {', '.join(p.column for p in pending)}")
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    """Confirm or correct an inferred mapping."""
    from platform_core import onboarding

    workspace = default_registry().get(args.slug)
    if args.key:
        entry = onboarding.confirm_key(workspace, args.dataset, column=args.column or "", by=args.by)
        print(f"primary key for {args.dataset!r} confirmed as {entry.primary_key!r} by {args.by}")
        return 0
    entry = onboarding.confirm(
        workspace, args.dataset, column=args.column, role=args.role, canonical=args.canonical, by=args.by
    )
    column = entry.column(args.column)
    print(f"confirmed {args.dataset}.{args.column}: role={column.role} canonical={column.canonical} by {args.by}")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    """Publish a confirmed dataset (creates a new version and repoints the gold view)."""
    from platform_core import onboarding

    workspace = default_registry().get(args.slug)
    result = onboarding.publish(workspace, args.dataset, by=args.by)
    verb = "published" if result.created else "unchanged"
    print(f"{verb}: {result.dataset} v{result.version} ({result.rows:,} rows) -> {result.view}")
    for warning in result.warnings:
        print(f"  ! {warning}")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    """Show a dataset's version history."""
    from platform_core.publish import dataset_history
    from platform_core.semantic import Catalogue

    workspace = default_registry().get(args.slug)
    catalogue = Catalogue.load(workspace)
    history = dataset_history(workspace, catalogue, args.dataset)
    if args.json:
        print(json.dumps(history, indent=2))
        return 0
    for record in history:
        cols = f"+{record['added_columns']} -{record['removed_columns']}" if record["added_columns"] or record["removed_columns"] else ""
        print(f"v{record['version']}  {record['published_at']}  rows={record['rows']:>7,}  "
              f"by {record['published_by']:12s} table={record['table']} {cols}".rstrip())
    return 0


def cmd_relationships(args: argparse.Namespace) -> int:
    """Show relationships detected across a workspace's datasets."""
    from platform_core import onboarding
    from platform_core.semantic import Catalogue

    workspace = default_registry().get(args.slug)
    catalogue = Catalogue.load(workspace)
    relationships = onboarding.discover_relationships(workspace, catalogue)
    if args.json:
        print(json.dumps([r.as_dict() for r in relationships], indent=2))
        return 0
    if not relationships:
        print("no relationships detected")
        return 0
    for relationship in relationships:
        print(f"  {relationship.child_table}.{relationship.child_column} -> "
              f"{relationship.parent_table}.{relationship.parent_column}  ({relationship.overlap:.0%} overlap, "
              f"{relationship.cardinality})")
    return 0


# ----------------------------------------------------------------------------------- Phase 9
def cmd_kpi_generate(args: argparse.Namespace) -> int:
    """Generate (and verify) a workspace's KPI store from its published semantic catalogue."""
    from platform_core import kpi_gen
    from platform_core.semantic import Catalogue

    workspace = default_registry().get(args.slug)
    result = kpi_gen.generate_for_workspace(workspace, by=args.by)
    store = Catalogue.load(workspace).kpi_store
    connection = workspace.connect()
    try:
        verification = kpi_gen.verify_store(store, connection)
    finally:
        connection.close()
    failed = [row for row in verification if not row.ok]
    if args.json:
        print(
            json.dumps(
                {
                    **result.as_dict(),
                    "verified": len(verification) - len(failed),
                    "failed": [row.as_dict() for row in failed],
                },
                indent=2,
            )
        )
        return 0 if not failed else 1
    print(f"workspace  : {workspace.slug}")
    print(f"datasets   : {', '.join(result.datasets)}")
    print(f"generated  : {result.kpi_count} KPI(s)  fingerprint={result.fingerprint}")
    print(f"verified   : {len(verification) - len(failed)}/{len(verification)} executed with rows and a count check")
    if failed:
        for row in failed:
            print(f"  FAIL {row.kpi_id}: {row.error}")
    return 0 if not failed else 1


def cmd_capabilities(args: argparse.Namespace) -> int:
    """Show what a workspace's data can and cannot support, with the reason for each gap."""
    from platform_core import capability

    workspace = default_registry().get(args.slug)
    matrix = capability.matrix_for(workspace)
    if args.json:
        print(json.dumps(matrix.as_dict(), indent=2))
        return 0
    print(f"workspace : {workspace.slug}   datasets: {', '.join(matrix.datasets) or 'none published'}")
    if not matrix.datasets:
        print("no published dataset yet — publish one before asking what it can support")
    print(f"\n{'capability':26s} {'status':12s} {'evidence / reason'}")
    for row in capability.rows(matrix):
        detail = row["columns"] if row["status"] == "available" else row["why"]
        print(f"{row['capability']:26s} {row['status']:12s} {detail}")
    available = len(matrix.available())
    print(f"\nVERDICT: {available}/{len(matrix.capabilities)} capabilities available")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Execute a workspace's persisted KPI store and exit non-zero if any KPI is not ok."""
    from platform_core import kpi_gen
    from platform_core.semantic import Catalogue

    workspace = default_registry().get(args.slug)
    store = Catalogue.load(workspace).kpi_store
    if not store.get("kpis"):
        print(f"error: no KPI store for {workspace.slug!r}; run `kpi-generate {workspace.slug}` first", file=sys.stderr)
        return 2
    connection = workspace.connect()
    try:
        verification = kpi_gen.verify_store(store, connection)
    finally:
        connection.close()
    failed = [row for row in verification if not row.ok]
    if args.json:
        print(json.dumps([row.as_dict() for row in verification], indent=2))
        return 0 if not failed else 1
    print(f"workspace  : {workspace.slug}")
    print(f"verified   : {len(verification) - len(failed)}/{len(verification)} KPI(s) executed and reconciled")
    for row in failed:
        print(f"  FAIL {row.kpi_id}: {row.error}")
    return 0 if not failed else 1


# ------------------------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m platform_core", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    workspaces = sub.add_parser("workspaces", help="list workspaces with row counts")
    workspaces.add_argument("--json", action="store_true")

    create = sub.add_parser("create", help="create a workspace")
    create.add_argument("slug")
    create.add_argument("--name", default="")
    create.add_argument("--description", default="")

    delete = sub.add_parser("delete", help="delete a managed workspace")
    delete.add_argument("slug")
    delete.add_argument("--yes", action="store_true")

    add_user = sub.add_parser("add-user", help="create or replace a user")
    add_user.add_argument("username")
    add_user.add_argument("--password", default=None, help="prompt when omitted")
    add_user.add_argument("--role", default="viewer", choices=["owner", "analyst", "viewer"])
    add_user.add_argument("--workspace", action="append", metavar="SLUG")

    sub.add_parser("users", help="list users (no password material is shown)")

    audit = sub.add_parser("audit", help="show the audit log")
    audit.add_argument("--limit", type=int, default=20)
    audit.add_argument("--json", action="store_true")

    sub.add_parser("isolation", help="run the cross-tenant probe (exit 1 on any leak)")
    sub.add_parser("doctor", help="platform health check")

    # Phase 8 onboarding
    upload = sub.add_parser("upload", help="upload a CSV/XLSX into a workspace (land, profile, infer, draft)")
    upload.add_argument("slug")
    upload.add_argument("path")
    upload.add_argument("--dataset", default="", help="override the dataset name")
    upload.add_argument("--by", default="cli", help="who is performing the upload")

    catalogue_cmd = sub.add_parser("catalogue", help="show a workspace's semantic catalogue")
    catalogue_cmd.add_argument("slug")
    catalogue_cmd.add_argument("--json", action="store_true")

    confirm_cmd = sub.add_parser("confirm", help="confirm or correct an inferred mapping")
    confirm_cmd.add_argument("slug")
    confirm_cmd.add_argument("dataset")
    confirm_cmd.add_argument("column")
    confirm_cmd.add_argument("--role", default=None, help="confirm/correct the column's role")
    confirm_cmd.add_argument("--canonical", default=None, help="confirm/correct its canonical concept")
    confirm_cmd.add_argument("--key", action="store_true", help="confirm this column as the primary key")
    confirm_cmd.add_argument("--by", default="cli")
    confirm_cmd.add_argument("--role-override", default=None, help=argparse.SUPPRESS)

    publish_cmd = sub.add_parser("publish", help="publish a confirmed dataset")
    publish_cmd.add_argument("slug")
    publish_cmd.add_argument("dataset")
    publish_cmd.add_argument("--by", default="cli")

    history_cmd = sub.add_parser("history", help="show a dataset's version history")
    history_cmd.add_argument("slug")
    history_cmd.add_argument("dataset")
    history_cmd.add_argument("--json", action="store_true")

    rel_cmd = sub.add_parser("relationships", help="show relationships detected across a workspace")
    rel_cmd.add_argument("slug")
    rel_cmd.add_argument("--json", action="store_true")

    # Phase 9 semantic layer
    kpi_gen_cmd = sub.add_parser("kpi-generate", help="generate and verify a workspace's KPI store")
    kpi_gen_cmd.add_argument("slug")
    kpi_gen_cmd.add_argument("--by", default="cli")
    kpi_gen_cmd.add_argument("--json", action="store_true")

    caps_cmd = sub.add_parser("capabilities", help="what a workspace's data can and cannot support")
    caps_cmd.add_argument("slug")
    caps_cmd.add_argument("--json", action="store_true")

    verify_cmd = sub.add_parser("verify", help="execute a workspace's KPI store; exit 1 on any failure")
    verify_cmd.add_argument("slug")
    verify_cmd.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_stdio()
    args = build_parser().parse_args(argv)
    handlers = {
        "workspaces": cmd_workspaces,
        "create": cmd_create,
        "delete": cmd_delete,
        "add-user": cmd_add_user,
        "users": cmd_users,
        "audit": cmd_audit,
        "isolation": cmd_isolation,
        "doctor": cmd_doctor,
        "upload": cmd_upload,
        "catalogue": cmd_catalogue,
        "confirm": cmd_confirm,
        "publish": cmd_publish,
        "history": cmd_history,
        "relationships": cmd_relationships,
        "kpi-generate": cmd_kpi_generate,
        "capabilities": cmd_capabilities,
        "verify": cmd_verify,
    }
    try:
        return handlers[args.command](args)
    except (
        WorkspaceError,
        AuthError,
        LandingError,
        OnboardingError,
        GenerationError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
