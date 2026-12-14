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
                found = connection.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold'"
                ).fetchall()
                tables = len(found)
                for (name,) in found:
                    rows_total += int(connection.execute(f"SELECT count(*) FROM main_gold.{name}").fetchone()[0])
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
    print("  it has an empty warehouse; Phase 8 adds upload + profiling to fill it.")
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
            results.append(_probe("ATTACH beta's file",
                                  lambda: connection.execute(f"ATTACH '{beta.warehouse_path}' AS b")))
            results.append(_probe("file scan of beta's warehouse",
                                  lambda: connection.execute(f"SELECT * FROM read_parquet('{beta.warehouse_path}')")))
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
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
    }
    try:
        return handlers[args.command](args)
    except (WorkspaceError, AuthError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
