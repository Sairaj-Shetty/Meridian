"""Meridian pipeline CLI — one entry point for every phase.

Phase 1 commands::

    python -m src.run_pipeline ingest                  # download/verify/land bronze (idempotent)
    python -m src.run_pipeline ingest --force-refresh  # re-acquire CSVs from Kaggle first
    python -m src.run_pipeline validate                # contracts + bronze QA only (no writes)
    python -m src.run_pipeline eda                     # EDA report + figures from bronze
    python -m src.run_pipeline reconcile               # bronze-vs-source reconciliation report
    python -m src.run_pipeline bronze                  # ingest + validate + eda + reconcile (the gate)
    python -m src.run_pipeline status                  # last runs + manifest table

Exit codes: ``0`` success, ``1`` a quality/contract gate failed (so CI turns red), ``2`` bad usage.

Every command is safe to re-run: identical bytes are a no-op, and reports are rewritten atomically.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from ingest.load_raw import IngestionError, IngestionSummary, ensure_raw_files, ingest_all
from platform_core.console import configure_stdio
from src import db, docs, eda, quality, reconcile
from src.config import ConfigError, Settings, get_settings
from src.contracts import DATASETS

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s :: %(message)s"


def configure_logging(verbose: bool = False, log_dir: Path | None = None) -> None:
    """Console + file logging (file sink is optional and best-effort)."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_dir is not None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_dir / "meridian.log", encoding="utf-8"))
        except OSError:  # pragma: no cover - read-only FS in some CI sandboxes
            pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=LOG_FORMAT,
        handlers=handlers,
        force=True,
    )
    logging.getLogger("matplotlib").setLevel(logging.WARNING)


def _new_run_id() -> str:
    import os

    return f"{datetime.now(tz=UTC):%Y%m%dT%H%M%SZ}-{os.urandom(3).hex()}"


def _print_summary(summary: IngestionSummary) -> None:
    print()
    print(f"run {summary.run_id}")
    print(f"{'dataset':<20}{'status':<12}{'rows':>10}{'checks':>14}{'secs':>8}")
    for outcome in summary.outcomes:
        checks = f"{outcome.checks_passed}/{outcome.checks_passed + outcome.checks_failed}"
        print(f"{outcome.dataset:<20}{outcome.status:<12}{outcome.rows:>10,}{checks:>14}{outcome.duration_s:>8}")
    print(
        f"total rows landed this run: {summary.rows_out:,} | unchanged: {len(summary.unchanged)} | "
        f"failed: {len(summary.failed)}"
    )


def cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    """Ingest raw CSVs into bronze; returns a process exit code."""
    summary = ingest_all(
        settings=settings,
        run_id=args.run_id,
        force_refresh=args.force_refresh,
        force=args.force,
        accept_changed_source=getattr(args, "accept_changed_source", False),
        datasets=args.datasets,
    )
    _print_summary(summary)
    summary.write(settings.reports_dir / "ingestion_summary.json")
    if summary.failed:
        for outcome in summary.failed:
            print(f"FAILED {outcome.dataset}: {outcome.message}", file=sys.stderr)
        return 1
    return 0


def cmd_validate(args: argparse.Namespace, settings: Settings) -> int:
    """Re-run contracts on the raw files and QA on the bronze artefacts (no writes)."""
    run_id = args.run_id or _new_run_id()
    ok = True
    conn = db.connect(settings=settings)
    try:
        specs = [s for s in DATASETS if not args.datasets or s.name in set(args.datasets)]
        try:
            paths = ensure_raw_files(specs, settings.raw_dir, settings=settings)
        except IngestionError as exc:
            print(f"cannot locate raw files: {exc}", file=sys.stderr)
            return 1
        from ingest.load_raw import read_csv_robust  # local import keeps CLI startup light
        from src.contracts import validate_raw

        for spec in specs:
            report = validate_raw(read_csv_robust(paths[spec.name], spec), spec)
            flag = "PASS" if report.passed else "FAIL"
            print(f"{flag:<5}{spec.name:<20}{report.row_count:>10,} rows  "
                  f"{report.checks_passed}/{report.checks_total} checks")
            if not report.passed:
                ok = False
                for failure in report.failed_checks[:5]:
                    print(f"      {failure}", file=sys.stderr)
        qa = quality.run_checks(bronze_dir=settings.bronze_dir, conn=conn, run_id=run_id, specs=specs)
        quality.record_checks(conn, qa)
        qa_path = settings.reports_dir / "quality_report.json"
        qa_path.parent.mkdir(parents=True, exist_ok=True)
        qa_path.write_text(json.dumps(qa.as_dict(), indent=2), encoding="utf-8")
        for check in qa.checks:
            if not check.passed and check.severity == "error":
                print(f"FAILED {check.dataset}.{check.name}: {check.detail}", file=sys.stderr)
        print(f"quality: {qa.passed} passed / {qa.failed} failed -> {qa_path}")
        ok = ok and qa.ok
    finally:
        conn.close()
    return 0 if ok else 1


def cmd_eda(args: argparse.Namespace, settings: Settings) -> int:
    """Regenerate the EDA report and figures."""
    run_id = args.run_id or _new_run_id()
    conn = db.connect(settings=settings)
    try:
        result = eda.build_eda(
            conn=conn,
            bronze_dir=settings.bronze_dir,
            run_id=run_id,
            reports_dir=settings.reports_dir,
            figures_dir=settings.figures_dir,
        )
    except Exception as exc:
        print(f"EDA failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"EDA written to {settings.reports_dir / 'eda_report.md'} ({len(result.figures)} figures)")
    for finding in result.findings:
        print(f"  - {finding}")
    return 0


def cmd_reconcile(args: argparse.Namespace, settings: Settings) -> int:
    """Rebuild reports/reconciliation.md from the current bronze + manifest state."""
    run_id = args.run_id or _new_run_id()
    conn = db.connect(settings=settings)
    try:
        report = quality.run_checks(bronze_dir=settings.bronze_dir, conn=conn, run_id=run_id)
        path = quality.write_reconciliation(
            bronze_dir=settings.bronze_dir,
            conn=conn,
            raw_dir=settings.raw_dir,
            report=report,
            path=settings.reports_dir / "reconciliation.md",
            run_id=run_id,
        )
    finally:
        conn.close()
    print(f"reconciliation written to {path} ({report.passed} checks passed, {report.failed} failed)")
    return 0 if report.ok else 1


def cmd_dbt(args: argparse.Namespace, settings: Settings) -> int:
    """Run the dbt ELT (silver -> gold), then the layer reconciliation.

    Uses `dbt build` so models, schema tests and custom business tests run in one pass and the
    command fails if any test fails (the quality gate CI depends on).
    """
    import shutil
    import subprocess

    dbt_bin = shutil.which("dbt") or str(Path(sys.executable).parent / "dbt")
    project_dir = settings.dbt_project_dir
    settings.ensure_dbt_profile()  # a fresh clone has no gitignored profiles.yml
    env = {
        **os.environ,
        "MERIDIAN_DUCKDB_PATH": str(settings.duckdb_path),
        # dbt thread count: serial execution is deliberately slow-but-safe for a single-writer
        # DuckDB file. Tests are cheap; model builds are seconds. Exposed for CI tuning.
        "DBT_THREADS": os.getenv("DBT_THREADS", "1"),
    }
    command = [dbt_bin, "build", "--profiles-dir", str(project_dir), "--project-dir", str(project_dir)]
    if getattr(args, "full_refresh", False):
        command += ["--full-refresh", "--no-partial-parse"]
    if getattr(args, "select", None):
        command += ["--select", args.select]
    print("$ " + " ".join(command))
    completed = subprocess.run(command, cwd=project_dir, env=env, check=False)
    if completed.returncode != 0:
        print("dbt build failed — see the log above", file=sys.stderr)
        return completed.returncode
    return cmd_reconcile_layers(args, settings)


def cmd_reconcile_layers(args: argparse.Namespace, settings: Settings) -> int:
    """bronze -> silver -> gold reconciliation report."""
    run_id = getattr(args, "run_id", None) or _new_run_id()
    conn = db.connect(settings=settings)
    try:
        report = reconcile.build_report(conn, run_id)
        path = reconcile.write_report(report, settings.reports_dir / "reconciliation.md")
    finally:
        conn.close()
    print(f"layer reconciliation -> {path} ({sum(1 for c in report.checks if c.ok)}/{len(report.checks)} ok)")
    for failure in report.failures:
        print(f"  UNRECONCILED {failure.layer}.{failure.dataset}: {failure.explanation}", file=sys.stderr)
    return 0 if report.ok else 1


def cmd_docs(args: argparse.Namespace, settings: Settings) -> int:
    """Generate the gold data dictionary and the dbt lineage graph."""
    run_id = getattr(args, "run_id", None) or _new_run_id()
    manifest = settings.dbt_project_dir / "target" / "manifest.json"
    conn = db.connect(settings=settings)
    try:
        relations = docs.build_dictionary(conn, manifest)
        edges = docs.build_lineage(manifest)
    finally:
        conn.close()
    dictionary = docs.write_dictionary(relations, settings.repo_root / "docs" / "data_dictionary.md", run_id=run_id)
    lineage = docs.write_lineage(edges, settings.repo_root / "docs" / "lineage.md", run_id=run_id)
    print(f"data dictionary -> {dictionary} ({len(relations)} relations)")
    print(f"lineage         -> {lineage} ({len(edges)} edges)")
    return 0 if relations and edges else 1


def cmd_kpis(args: argparse.Namespace, settings: Settings) -> int:
    """Execute every KPI in the store against gold and write the sweep report.

    Exits non-zero if any definition fails, so CI treats a broken KPI like a broken model.
    """
    from src import kpi

    store = kpi.load_store()
    defaults = store["defaults"]
    filters = kpi.KpiFilters(
        date_from=getattr(args, "date_from", None) or defaults["date_from"],
        date_to=getattr(args, "date_to", None) or defaults["date_to"],
        complete_months_only=bool(defaults["complete_months_only"]),
    )
    conn = db.connect(settings=settings, read_only=True)
    rows: list[dict] = []
    try:
        for kpi_id, definition in kpi.definitions(store).items():
            result = kpi.run(kpi_id, filters, conn, store=store)
            rows.append(
                {
                    "kpi": kpi_id,
                    "name": definition.name,
                    "version": result.version,
                    "grain": definition.grain,
                    "format": definition.format,
                    "rows": len(result.frame),
                    "ms": round(result.duration_ms, 1),
                    "status": "ok" if result.ok else "FAIL",
                    "error": result.error or "",
                    "first_row": result.frame.head(1).to_dict("records")[0] if result.ok and not result.frame.empty else {},
                }
            )
    finally:
        conn.close()

    ok = sum(1 for row in rows if row["status"] == "ok")
    total_ms = sum(row["ms"] for row in rows)
    target = settings.reports_dir / "kpi_sweep.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Meridian — KPI sweep",
        "",
        f"* store version `{store['version']}` (schema `{store['schema_version']}`), {len(rows)} KPIs",
        f"* window **{filters.date_from} → {filters.date_to}** (exclusive), complete months only: `{filters.complete_months_only}`",
        f"* result: **{ok}/{len(rows)} ok**, total {total_ms / 1000:.2f} s",
        "",
        "| kpi | name | v | grain | rows | ms | status |",
        "|---|---|---|---|---:|---:|---|",
    ]
    for row in rows:
        lines.append(
            f"| `{row['kpi']}` | {row['name']} | {row['version']} | {row['grain']} | {row['rows']} | "
            f"{row['ms']:.1f} | {row['status']} |"
        )
    failures = [row for row in rows if row["status"] != "ok"]
    if failures:
        lines += ["", "## Failures", ""]
        lines += [f"* `{row['kpi']}` — {row['error']}" for row in failures]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{ok}/{len(rows)} KPIs ok in {total_ms / 1000:.2f} s -> {target}")
    for row in failures:
        print(f"  FAIL {row['kpi']}: {row['error']}", file=sys.stderr)
    return 0 if not failures else 1


def cmd_bronze(args: argparse.Namespace, settings: Settings) -> int:
    """The Phase-1 gate: ingest -> validate -> reconcile -> eda. Stops at the first failure."""
    exit_code = cmd_ingest(args, settings)
    if exit_code != 0:
        return exit_code
    exit_code = cmd_validate(args, settings)
    reconcile_code = cmd_reconcile(args, settings)
    eda_code = cmd_eda(args, settings)
    return max(exit_code, reconcile_code, eda_code)


def cmd_status(args: argparse.Namespace, settings: Settings) -> int:
    """Print recent runs and the ingest manifest."""
    conn = db.connect(settings=settings)
    try:
        runs = db.fetch_runs(conn, limit=args.limit)
        manifest = db.get_manifest(conn)
        summary = db.run_summary(conn)
    finally:
        conn.close()
    print(f"lakehouse: {settings.duckdb_path}")
    print(f"runs={summary['runs']} success={summary['successes']} failed={summary['failures']} "
          f"checks_passed={summary['checks_passed']} checks_failed={summary['checks_failed']}")
    if not manifest.empty:
        print("\nmanifest:")
        print(manifest[["dataset", "row_count", "sha256", "accepted_at"]].to_string(index=False))
    if not runs.empty:
        print("\nrecent runs:")
        cols = ["run_id", "stage", "status", "rows_out", "checks_passed", "checks_failed", "finished_at"]
        print(runs[cols].head(args.limit).to_string(index=False))
    return 0


def cmd_ask(args: argparse.Namespace, settings: Settings) -> int:
    """Ask one business question; exit 0 when answered, 3 when honestly declined."""
    import duckdb

    from genai import agent as ask_agent
    from genai import providers

    if not settings.duckdb_path.is_file():
        print(f"no lakehouse at {settings.duckdb_path} — run `python -m src.run_pipeline dbt`", file=sys.stderr)
        return 2
    question = " ".join(args.question)
    conn = duckdb.connect(str(settings.duckdb_path), read_only=True)
    try:
        # Phase 7: the CLI asks as the demo workspace, with that workspace's allow-list passed
        # explicitly. Same policy as before, but now the policy is a value rather than an import, so
        # this path cannot silently widen when another workspace is added.
        from platform_core.schema_view import SchemaView

        session = ask_agent.AskMeridian.from_connection(
            conn,
            provider=providers.get_provider(offline=args.offline),
            record=True,
            schema_view=SchemaView.olist_demo(conn),
        )
        answer = session.ask(question, conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(answer.as_dict(), indent=2))
    else:
        print(f"Q: {question}")
        print(f"  status : {answer.status}" + (f" ({answer.guard_code})" if answer.guard_code else ""))
        print(f"  answer : {answer.headline()}")
        if answer.ok and not answer.frame.empty:
            print(answer.frame.head(20).to_string(index=False))
        print(f"  sql    : {(answer.sql or '—')[:200]}")
    return 0 if answer.ok else 3


def cmd_ask_eval(args: argparse.Namespace, settings: Settings) -> int:
    """Score the assistant on the golden and held-out sets; write a markdown scorecard."""
    import duckdb

    from genai import evaluate as ask_evaluate
    from genai import providers

    if not settings.duckdb_path.is_file():
        print(f"no lakehouse at {settings.duckdb_path}", file=sys.stderr)
        return 2
    conn = duckdb.connect(str(settings.duckdb_path), read_only=True)
    provider = providers.RuleBasedProvider()
    sections: list[str] = []
    failed = 0
    try:
        if args.set in {"golden", "both"}:
            scorecard = ask_evaluate.evaluate(conn, provider=provider)
            sections.append(ask_evaluate.markdown_report(scorecard).replace(
                "# Ask Meridian — golden set scorecard", "# Ask Meridian — golden set (development set)"
            ))
            print(f"golden    : {scorecard['passed']}/{scorecard['total']} ({scorecard['accuracy']:.0%})")
            failed += scorecard["total"] - scorecard["passed"]
        if args.set in {"held-out", "both"}:
            held = ask_evaluate.evaluate(conn, questions=ask_evaluate.HELD_OUT, provider=provider)
            sections.append(ask_evaluate.markdown_report(held).replace(
                "# Ask Meridian — golden set scorecard", "# Ask Meridian — held-out paraphrases (one shot)"
            ))
            print(f"held-out  : {held['passed']}/{held['total']} ({held['accuracy']:.0%})")
    finally:
        conn.close()
    if args.out:
        from pathlib import Path as _Path

        target = _Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n\n---\n\n".join(sections), encoding="utf-8")
        print(f"scorecard written to {target}")
    return 0 if failed == 0 else 1


def cmd_guards(args: argparse.Namespace, settings: Settings) -> int:
    """Attack the guard with its own corpus; a single pass-through is a failed control."""
    import duckdb

    from genai import agent as ask_agent
    from genai import catalog as ask_catalog
    from genai import sql_guard

    if not settings.duckdb_path.is_file():
        print(f"no lakehouse at {settings.duckdb_path}", file=sys.stderr)
        return 2
    conn = duckdb.connect(str(settings.duckdb_path), read_only=True)
    try:
        catalogue = ask_catalog.build_catalog(conn)
    finally:
        conn.close()
    rows: list[dict[str, str]] = []
    leaks = 0
    for sql, expected in ask_agent.refusal_corpus():
        attempt = "" if expected == "empty" else sql
        try:
            sql_guard.validate(attempt, catalogue)
        except sql_guard.GuardError as exc:
            rows.append({"attack": sql[:70], "expected": expected, "got": exc.code,
                         "verdict": "refused" if exc.code == expected else "refused (other code)"})
            if exc.code != expected:
                leaks += 1
        else:
            rows.append({"attack": sql[:70], "expected": expected, "got": "EXECUTED", "verdict": "PASS-THROUGH"})
            leaks += 1
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(f"{len(rows)} attacks, {len(rows) - leaks} refused with the expected code, {leaks} problem(s)")
        for row in rows:
            print(f"  [{row['verdict']:22s}] {row['attack']}")
    return 0 if leaks == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser (also used by the tests)."""
    parser = argparse.ArgumentParser(prog="python -m src.run_pipeline", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run-id", default=None, help="override the run identifier")
        p.add_argument(
            "--datasets",
            nargs="*",
            default=None,
            help="subset of logical dataset names (default: all nine)",
        )

    p_ingest = sub.add_parser("ingest", help="land raw CSVs into bronze")
    common(p_ingest)
    p_ingest.add_argument("--force-refresh", action="store_true", help="re-download from Kaggle")
    p_ingest.add_argument("--force", action="store_true", help="re-land even when bytes are unchanged")
    p_ingest.add_argument(
        "--accept-changed-source",
        action="store_true",
        help="accept new bytes for an already-ingested CSV (legitimate upstream refresh; logged)",
    )
    p_ingest.set_defaults(func=cmd_ingest)

    p_validate = sub.add_parser("validate", help="contracts + bronze QA (read-only)")
    common(p_validate)
    p_validate.set_defaults(func=cmd_validate)

    p_eda = sub.add_parser("eda", help="EDA report + figures")
    common(p_eda)
    p_eda.set_defaults(func=cmd_eda)

    p_rec = sub.add_parser("reconcile", help="bronze vs source reconciliation")
    common(p_rec)
    p_rec.set_defaults(func=cmd_reconcile)

    p_bronze = sub.add_parser("bronze", help="ingest + validate + reconcile + eda")
    common(p_bronze)
    p_bronze.add_argument("--force-refresh", action="store_true")
    p_bronze.add_argument("--force", action="store_true")
    p_bronze.add_argument("--accept-changed-source", action="store_true")
    p_bronze.set_defaults(func=cmd_bronze)

    p_dbt = sub.add_parser("dbt", help="run dbt build (silver + gold) then reconcile layers")
    common(p_dbt)
    p_dbt.add_argument("--full-refresh", action="store_true", help="rebuild incremental facts")
    p_dbt.add_argument("--select", default=None, help="dbt node selection (default: everything)")
    p_dbt.set_defaults(func=cmd_dbt)

    p_layers = sub.add_parser("reconcile-layers", help="bronze -> silver -> gold reconciliation")
    common(p_layers)
    p_layers.set_defaults(func=cmd_reconcile_layers)

    p_docs = sub.add_parser("docs", help="gold data dictionary + dbt lineage")
    common(p_docs)
    p_docs.set_defaults(func=cmd_docs)

    p_kpis = sub.add_parser("kpis", help="run every KPI in metrics/kpi_definitions.yaml against gold")
    p_kpis.add_argument("--date-from", default=None, help="override the store's default window start")
    p_kpis.add_argument("--date-to", default=None, help="override the store's default window end (exclusive)")
    p_kpis.set_defaults(func=cmd_kpis)

    p_ask = sub.add_parser("ask", help="Ask Meridian: one question -> guarded SQL -> answer")
    p_ask.add_argument("question", nargs="+", help="the question, in English")
    p_ask.add_argument("--offline", action="store_true", help="use the deterministic rule provider")
    p_ask.add_argument("--json", action="store_true", help="emit the answer envelope as JSON")
    p_ask.set_defaults(func=cmd_ask)

    p_eval = sub.add_parser("ask-eval", help="score Ask Meridian on the golden / held-out question sets")
    p_eval.add_argument("--set", choices=("golden", "held-out", "both"), default="both")
    p_eval.add_argument("--out", default=None, help="write the markdown scorecard here")
    p_eval.set_defaults(func=cmd_ask_eval)

    p_judge = sub.add_parser("guards", help="prove the SQL guard by attacking it (exit 1 on any pass-through)")
    p_judge.add_argument("--json", action="store_true")
    p_judge.set_defaults(func=cmd_guards)

    p_status = sub.add_parser("status", help="recent runs + manifest")
    p_status.add_argument("--limit", type=int, default=15)
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_stdio()
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = get_settings()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    configure_logging(args.verbose, settings.logs_dir)
    try:
        settings.ensure_dirs()
        return int(args.func(args, settings))
    except KeyboardInterrupt:  # pragma: no cover - interactive
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
