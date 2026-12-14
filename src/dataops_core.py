"""The DataOps core: quality gates, freshness, retrain decisions and deploy preflight.

These are the checks a scheduled workflow runs *around* the pipeline. Two principles shape every
function here:

1. **A gate reports, then decides.** It never stops at collecting problems: each check carries a
   severity and the caller is told, unambiguously, whether the run may continue. A report nobody
   acts on is a log file with better formatting.
2. **A gate is honest about what it could not check.** A missing artefact is ``skipped`` with the
   command that would produce it — never ``ok``. "I could not run this" and "this passed" are
   different facts and the JSON keeps them apart.

The freshness check is the one that encodes a real operational decision. This lakehouse is built from
a **static snapshot** (2016-09 … 2018-10), so a naive "data must be newer than yesterday" alert would
fire forever and be muted within a week — the worst outcome for an alert. Instead the SLA is declared
against the *snapshot's* end: a rebuild is stale only when it was ingested after the dataset's last
complete month and still lacks it, or when the ingest itself is older than the declared window.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import duckdb
import pandas as pd

from src.config import REPO_ROOT, Settings, get_settings

#: The dataset's last *complete* month. Everything after it (2018-09/10) is partial and is excluded
#: from comparisons — the same half-open convention the KPI store uses.
SNAPSHOT_END: Final = "2018-08-31"
SNAPSHOT_END_TS: Final = datetime(2018, 9, 1, tzinfo=UTC)

#: Default freshness SLA, in days of *ingest* age. A static snapshot is rebuilt rarely; this says
#: "if you have not rebuilt in a week, say so" without pretending the source publishes daily.
DEFAULT_MAX_AGE_DAYS: Final = float(os.getenv("MERIDIAN_FRESHNESS_DAYS", "30"))

SEVERITY_ORDER: Final[dict[str, int]] = {"ok": 0, "skipped": 0, "warning": 1, "critical": 2}

#: Phase 8: the quality floor below which a published dataset raises a *warning* (not a failure —
#: a company may knowingly publish a rough dataset, but the gate must say so).
ONBOARDING_QUALITY_FLOOR: Final[float] = 60.0


@dataclass(slots=True)
class Check:
    """One gate result. ``severity`` is what the workflow acts on; ``detail`` is for a human."""

    name: str
    severity: str  # ok | warning | critical | skipped
    detail: str
    value: Any = None
    group: str = "data"

    @property
    def ok(self) -> bool:
        return self.severity in {"ok", "skipped"}

    def as_dict(self) -> dict[str, Any]:
        return {
            "check": self.name,
            "group": self.group,
            "severity": self.severity,
            "detail": self.detail,
            "value": self.value,
        }


@dataclass(slots=True)
class GateReport:
    checks: list[Check] = field(default_factory=list)
    generated_at: str = field(default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    fail_on: str = "critical"

    def add(self, check: Check) -> None:
        self.checks.append(check)

    def counts(self) -> dict[str, int]:
        counts = {"ok": 0, "warning": 0, "critical": 0, "skipped": 0}
        for check in self.checks:
            counts[check.severity] = counts.get(check.severity, 0) + 1
        return counts

    @property
    def worst(self) -> str:
        return max((check.severity for check in self.checks), key=lambda s: SEVERITY_ORDER[s], default="ok")

    @property
    def passed(self) -> bool:
        threshold = SEVERITY_ORDER["critical" if self.fail_on == "critical" else "warning"]
        if self.fail_on == "never":
            return True
        return SEVERITY_ORDER[self.worst] < threshold

    @property
    def verdict(self) -> str:
        if self.fail_on == "never":
            return self.worst
        return self.worst if self.passed else "failed"

    def failures(self) -> list[Check]:
        threshold = SEVERITY_ORDER["critical" if self.fail_on == "critical" else "warning"]
        return [c for c in self.checks if SEVERITY_ORDER[c.severity] >= threshold]

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "fail_on": self.fail_on,
            "verdict": self.verdict,
            "passed": self.passed,
            "counts": self.counts(),
            "checks": [check.as_dict() for check in self.checks],
        }


# ----------------------------------------------------------------------------- gates
def _connect(settings: Settings, *, read_only: bool = True) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(settings.duckdb_path), read_only=read_only)


def _gate_bronze(conn: duckdb.DuckDBPyConnection, report: GateReport) -> None:
    """Bronze row counts must match the ingest manifest, dataset by dataset."""
    try:
        manifest = conn.execute("SELECT dataset, row_count, sha256 FROM ingest_manifest").fetch_df()
        # One metadata row per *bronze table*, and the `dataset` column on it names the Kaggle source,
        # not the table — so the join key is the row count table-by-table, checked against the
        # manifest's own per-dataset counts.
        bronze = conn.execute("SELECT row_count, sha256 FROM bronze_ingest_metadata").fetch_df()
    except duckdb.Error as exc:
        report.add(Check("bronze.manifest", "critical", f"cannot read the manifest: {exc}", group="data"))
        return
    declared_rows = sorted(int(v) for v in manifest["row_count"].tolist())
    actual_rows = sorted(int(v) for v in bronze["row_count"].tolist())
    declared_hashes = set(manifest["sha256"].astype(str))
    actual_hashes = set(bronze["sha256"].astype(str))
    mismatched = {}
    if declared_rows != actual_rows:
        mismatched["row_counts"] = (declared_rows[:3], actual_rows[:3])
    if declared_hashes != actual_hashes:
        mismatched["sha256"] = (len(declared_hashes), len(actual_hashes))
    actual = {f"dataset_{i}": rows for i, rows in enumerate(actual_rows)}
    if mismatched:
        report.add(
            Check(
                "bronze.manifest",
                "critical",
                f"{len(mismatched)} dataset(s) disagree with the manifest, e.g. {next(iter(mismatched.items()))}",
                value=mismatched,
                group="data",
            )
        )
    else:
        report.add(
            Check(
                "bronze.manifest",
                "ok",
                f"{len(actual)} datasets, every bronze row count matches the manifest",
                value=sum(actual.values()),
                group="data",
            )
        )


def _gate_reconciliation(conn: duckdb.DuckDBPyConnection, report: GateReport) -> None:
    """Defer to the project's own reconciliation report rather than re-deriving the rules here.

    An earlier draft of this gate compared `count(DISTINCT order_id)` in gold to raw silver rows and
    failed on a 775-row gap — but that gap is not a defect: 775 orders genuinely have no line items,
    which is exactly why the platform reports `orders_without_items` as its own KPI. Re-implementing
    the invariants in a second place is how a green build and a red gate disagree. `src.reconcile`
    already encodes every documented tolerance, so the gate runs *it* and reports its verdict.
    """
    from src import reconcile

    try:
        result = reconcile.build_report(conn, run_id="dataops-gate")
    except (duckdb.Error, KeyError, ValueError) as exc:
        report.add(Check("layer.reconciliation", "critical", f"reconciliation could not run: {exc}", group="data"))
        return
    failed = [check for check in result.checks if not check.ok]
    if failed:
        names = ", ".join(f"{check.layer}.{check.dataset}" for check in failed[:4])
        report.add(
            Check(
                "layer.reconciliation",
                "critical",
                f"{len(failed)}/{len(result.checks)} layer checks failed: {names}",
                value=[check.as_dict() for check in failed],
                group="data",
            )
        )
    else:
        report.add(
            Check(
                "layer.reconciliation",
                "ok",
                f"{len(result.checks)}/{len(result.checks)} layer checks reconcile "
                "(exact counts, documented dedupe, value invariants)",
                value=len(result.checks),
                group="data",
            )
        )


def _gate_grains(conn: duckdb.DuckDBPyConnection, report: GateReport) -> None:
    """Every gold/silver relation states its grain (the same rule the dbt test enforces)."""
    rows = conn.execute(
        """
        SELECT table_name, coalesce(comment, '')
        FROM duckdb_tables()
        WHERE schema_name IN ('main_gold', 'main_silver')
        """
    ).fetchall()
    undocumented = [name for name, comment in rows if "grain" not in comment.lower()]
    if undocumented:
        report.add(
            Check(
                "docs.grains",
                "warning",
                f"{len(undocumented)} relation(s) without a grain comment: {', '.join(undocumented[:5])}",
                value=undocumented,
                group="docs",
            )
        )
    else:
        report.add(Check("docs.grains", "ok", f"{len(rows)} relations documented with a grain", value=len(rows), group="docs"))


def _gate_kpis(conn: duckdb.DuckDBPyConnection, report: GateReport) -> None:
    """Every KPI in the store must execute. A broken definition is a broken dashboard."""
    from src import kpi

    store = kpi.load_store()
    filters = kpi.KpiFilters(
        date_from=store["defaults"]["date_from"],
        date_to=store["defaults"]["date_to"],
        complete_months_only=True,
    )
    failures: list[str] = []
    started = time.perf_counter()
    for kpi_id in kpi.definitions(store):
        result = kpi.run(kpi_id, filters, conn, store=store)
        if result.error:
            failures.append(f"{kpi_id}: {result.error[:80]}")
    elapsed = (time.perf_counter() - started) * 1000
    total = len(kpi.definitions(store))
    if failures:
        report.add(
            Check("kpi.sweep", "critical", f"{len(failures)}/{total} KPIs failed: {failures[:3]}", value=failures, group="quality")
        )
    else:
        report.add(
            Check("kpi.sweep", "ok", f"{total}/{total} KPIs executed in {elapsed:.0f} ms", value=total, group="quality")
        )


def _gate_model_artifacts(settings: Settings, report: GateReport) -> None:
    """Model artefacts must exist, and the champion must clear the deployment floor."""
    summary_path = settings.reports_dir / "ml" / "delivery_risk" / "summary.json"
    if not summary_path.is_file():
        report.add(
            Check(
                "model.artifacts",
                "skipped",
                "no delivery_risk summary — run `python -m ml.train delivery_risk --register`",
                group="model",
            )
        )
        return
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    test = summary.get("test_metrics", {})
    pr_auc = float(test.get("pr_auc", 0.0))
    roc_auc = float(test.get("roc_auc", 0.0))
    from ml.predict import MIN_DEPLOYABLE_PR_AUC

    severity = "ok" if pr_auc >= MIN_DEPLOYABLE_PR_AUC else "critical"
    report.add(
        Check(
            "model.skill",
            severity,
            f"delivery_risk out-of-time ROC {roc_auc:.3f} / PR-AUC {pr_auc:.3f} "
            f"(floor {MIN_DEPLOYABLE_PR_AUC:.2f})",
            value={"roc_auc": roc_auc, "pr_auc": pr_auc},
            group="model",
        )
    )
    drift_path = settings.reports_dir / "ml" / "delivery_risk" / "drift.json"
    drift: dict[str, Any] = {}
    drift_source = "report"
    if drift_path.is_file():
        drift = json.loads(drift_path.read_text(encoding="utf-8"))
    else:
        # No committed report: measure instead of assuming "no drift". Absence of evidence is not green.
        try:
            from ml import drift as ml_drift

            drift = ml_drift.compute_drift("delivery_risk", conn=_connect(settings))
            drift_source = "live"
        except (ValueError, KeyError, duckdb.Error) as exc:
            report.add(Check("model.drift", "skipped", f"drift unavailable: {exc}"[:160], group="model"))
            drift = {}
    if drift:
        shifted = drift.get("summary", {}).get("shifted", [])
        share = len(shifted) / max(len(drift.get("columns", shifted)) or 1, 1)
        report.add(
            Check(
                "model.drift",
                "warning" if shifted else "ok",
                f"{len(shifted)} feature(s) shifted ({share:.0%} of tested columns)"
                + (f": {', '.join(shifted[:4])}" if shifted else ""),
                value={"shifted": shifted, "source": drift_source},
                group="model",
            )
        )


def _gate_contracts_files(settings: Settings, report: GateReport) -> None:
    """Sidecars, the dbt manifest and the KPI store must all be present and coherent."""
    from ingest.checksums import read_sidecar, sha256_file
    from src.contracts import DATASETS

    missing = [spec.name for spec in DATASETS if not (settings.bronze_dir / f"{spec.name}.parquet").is_file()]
    has_bronze = settings.bronze_dir.is_dir() and any(settings.bronze_dir.glob("*.parquet"))
    if missing and not has_bronze:
        # A checkout with no data at all: report the artefact as absent, not as corrupt. This is the
        # `skipped` case the report explicitly refuses to count as a pass.
        report.add(Check("bronze.artefacts", "skipped", "no bronze layer on disk (bare checkout)", group="data"))
    elif missing:
        report.add(Check("bronze.artefacts", "critical", f"missing parquet: {missing[:4]}", value=missing, group="data"))
    else:
        report.add(Check("bronze.artefacts", "ok", f"{len(DATASETS)} parquet artefacts present", group="data"))

    sidecar_bad = [
        spec.name
        for spec in DATASETS
        if (settings.bronze_dir / f"{spec.name}.parquet").is_file()
        and (recorded := read_sidecar(settings.bronze_dir / f"{spec.name}.parquet")) is not None
        and recorded != sha256_file(settings.bronze_dir / f"{spec.name}.parquet")
    ]
    if sidecar_bad:
        report.add(Check("bronze.checksums", "critical", f"checksum mismatch: {sidecar_bad[:4]}", value=sidecar_bad, group="data"))
    elif not has_bronze:
        report.add(Check("bronze.checksums", "skipped", "no bronze layer on disk (bare checkout)", group="data"))
    else:
        report.add(Check("bronze.checksums", "ok", "every sidecar matches its parquet file", group="data"))

    manifest = settings.dbt_project_dir / "target" / "manifest.json"
    if manifest.is_file():
        nodes = json.loads(manifest.read_text(encoding="utf-8")).get("nodes", {})
        report.add(Check("dbt.manifest", "ok", f"{len(nodes)} dbt nodes in the built manifest", value=len(nodes), group="docs"))
    else:
        report.add(Check("dbt.manifest", "warning", "no dbt manifest — run `dbt build` (lineage cannot be shown)", group="docs"))


def _gate_secrets(report: GateReport) -> None:
    """No secret may be committed. Cheap, and the one gate whose absence is unrecoverable."""
    # A real secret is `NAME=<value>` with a value that looks like a credential. A file that merely
    # names the variable (documentation, this gate's own pattern list, `.env.example` with `# NAME=`)
    # is not a leak — flagging those trains people to ignore the gate, which is worse than not having it.
    import re as _re

    patterns = ("SUPABASE_KEY", "GEMINI_API_KEY", "HF_TOKEN", "KAGGLE_KEY", "SUPABASE_URL", "AWS_SECRET_ACCESS_KEY")
    assignment_re = _re.compile(
        r"^\s*(?:export\s+)?(" + "|".join(patterns) + r")\s*=\s*(.+)$"
    )
    allowed_suffixes = {".py", ".yml", ".yaml", ".toml", ".txt", ".sql", ".env", ".example", ".sh", ".md"}
    skip_parts = {".git", ".venv", "data", "logs", "__pycache__", ".pytest_cache", ".ruff_cache"}
    hits: list[str] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file() or skip_parts & set(path.parts):
            continue
        if path.name.startswith((".env.example", ".env.sample")):
            continue
        if path.suffix not in allowed_suffixes and path.name != ".env.example":
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            if line.lstrip().startswith(("#", "//", "<!--", "--")):
                continue
            match = assignment_re.match(line)
            if not match:
                continue
            value = match.group(2).strip().strip('"').strip("'").rstrip(",")
            # Placeholders, f-strings and env lookups are not secrets.
            looks_real = (
                len(value) >= 20
                and " " not in value
                and not value.startswith(('$', '{{', 'os.environ', 'getenv'))
                and not value.startswith('...')
                and value not in {"<your-key>", "changeme", "dummy"}
            )
            if looks_real:
                hits.append(f"{path.relative_to(REPO_ROOT)}: {match.group(1)}=<{len(value)} chars>")
    if hits:
        report.add(Check("security.secrets", "critical", f"{len(hits)} possible secret(s) in the tree", value=hits[:5], group="security"))
    else:
        report.add(Check("security.secrets", "ok", "no credential-shaped assignment in tracked text files", group="security"))


def _gate_onboarding(settings: Settings, report: GateReport) -> None:  # noqa: ARG001
    """Phase 8: every uploaded workspace's catalogue must be coherent and safe to query.

    Three checks, each a *fail-able* gate rather than an informational line:

    * **``workspace.catalogue``** — each uploaded workspace's semantic catalogue loads and every
      published dataset points at a version table that exists in that workspace's own database. A
      dangling version is a dataset that can no longer be read.
    * **``workspace.quality``** — every published dataset's quality score is at or above the floor
      (:data:`ONBOARDING_QUALITY_FLOOR`). A dataset published below the floor is a warning, not a
      failure: a company may knowingly publish a rough dataset, but it must not be silent about it.
    * **``workspace.unconfirmed``** — no *published* dataset has a critical mapping still
      unconfirmed. This one is critical: the publisher refuses it, so reaching this state means
      somebody bypassed the publisher, which is exactly what a gate is for.

    The demo workspace is skipped: it is pipeline output, not an onboarded dataset, and has no
    catalogue. A machine with no uploaded workspaces is also ``skipped`` against the *second* half of
    the check, never ``ok`` — the absence of an upload and an upload that passed are different facts.
    """
    from platform_core.registry import default_registry
    from platform_core.semantic import Catalogue, critical_unconfirmed

    try:
        registry = default_registry()
        workspaces = [w for w in registry.list_workspaces() if w.kind != "builtin"]
    except Exception as exc:  # pragma: no cover - an unreadable registry must surface, not hide
        report.add(Check("workspace.catalogue", "warning", f"could not list workspaces: {exc}"[:160], group="onboarding"))
        return

    if not workspaces:
        report.add(
            Check(
                "workspace.catalogue",
                "skipped",
                "no uploaded workspaces yet — nothing onboarded to check",
                group="onboarding",
            )
        )
        return

    quality_floor = ONBOARDING_QUALITY_FLOOR
    catalogue_problems: list[str] = []
    unconfirmed: list[str] = []
    below_floor: list[str] = []
    published_total = 0

    for workspace in workspaces:
        try:
            catalogue = Catalogue.load(workspace)
        except Exception as exc:
            catalogue_problems.append(f"{workspace.slug}: catalogue unreadable ({exc})"[:120])
            continue
        if not catalogue.datasets:
            continue
        connection = None
        try:
            connection = workspace.connect()
            for name, entry in catalogue.datasets.items():
                if entry.status == "removed":
                    continue
                if entry.status != "published":
                    continue
                published_total += 1
                latest = max((v.version for v in entry.versions), default=0)
                if latest and not entry.versions[-1].table:
                    catalogue_problems.append(f"{workspace.slug}/{name}: version metadata is incomplete")
                if entry.current_version:
                    try:
                        found = connection.execute(
                            "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_versions'"
                        ).fetchall()
                        present = {row[0] for row in found}
                        expected = f"{name}__v{entry.current_version}"
                        if expected not in present:
                            catalogue_problems.append(f"{workspace.slug}/{name}: missing version table {expected}")
                    except duckdb.Error as exc:
                        catalogue_problems.append(f"{workspace.slug}/{name}: could not introspect ({exc})"[:120])
                pending = critical_unconfirmed(entry)
                if pending:
                    unconfirmed.append(
                        f"{workspace.slug}/{name}: " + ", ".join(f"{p.column} ({p.kind})" for p in pending)
                    )
                if entry.quality_score < quality_floor:
                    below_floor.append(f"{workspace.slug}/{name}: {entry.quality_score:.1f} < {quality_floor:.0f}")
        except Exception as exc:
            catalogue_problems.append(f"{workspace.slug}: unreadable warehouse ({exc})"[:120])
        finally:
            if connection is not None:
                connection.close()

    if not published_total:
        report.add(
            Check(
                "workspace.catalogue",
                "skipped",
                "uploaded workspaces exist but no dataset is published yet",
                group="onboarding",
            )
        )
        return

    if catalogue_problems:
        report.add(
            Check(
                "workspace.catalogue",
                "critical",
                f"{len(catalogue_problems)} published dataset(s) are inconsistent: {catalogue_problems[:3]}",
                value=catalogue_problems[:10],
                group="onboarding",
            )
        )
    else:
        report.add(
            Check(
                "workspace.catalogue",
                "ok",
                f"{published_total} published dataset(s) across {len(workspaces)} workspace(s) are consistent",
                value=published_total,
                group="onboarding",
            )
        )

    if below_floor:
        report.add(
            Check(
                "workspace.quality",
                "warning",
                f"{len(below_floor)} published dataset(s) below the quality floor {quality_floor:.0f}: {below_floor[:3]}",
                value=below_floor[:10],
                group="onboarding",
            )
        )
    else:
        report.add(
            Check(
                "workspace.quality",
                "ok",
                f"every published dataset clears the quality floor ({quality_floor:.0f})",
                value=published_total,
                group="onboarding",
            )
        )

    if unconfirmed:
        report.add(
            Check(
                "workspace.unconfirmed",
                "critical",
                f"{len(unconfirmed)} published dataset(s) carry an unconfirmed critical mapping: {unconfirmed[:3]}",
                value=unconfirmed[:10],
                group="onboarding",
            )
        )
    else:
        report.add(
            Check(
                "workspace.unconfirmed",
                "ok",
                "every published dataset has its critical mappings confirmed",
                value=published_total,
                group="onboarding",
            )
        )


def run_gates(
    settings: Settings | None = None,
    *,
    fail_on: str = "critical",
    allow_missing: bool = False,
) -> GateReport:
    """Run every gate and return the report (the caller decides the exit code).

    ``allow_missing`` downgrades "there is no warehouse at all" from *critical* to *skipped* so the
    CI job that runs on a bare checkout can still exercise the secret scan and the repository
    checks. It is deliberately **off** for the scheduled pipeline and the deploy preflight: there,
    a missing warehouse must fail the run rather than produce a reassuring empty report.
    """
    settings = settings or get_settings()
    report = GateReport(fail_on=fail_on)
    if not settings.duckdb_path.is_file():
        severity = "skipped" if allow_missing else "critical"
        report.add(
            Check(
                "lakehouse.exists",
                severity,
                f"no lakehouse at {settings.duckdb_path} — run `python -m src.run_pipeline ingest` then `dbt`",
                group="data",
            )
        )
        if not allow_missing:
            return report
    else:
        report.add(Check("lakehouse.exists", "ok", f"{settings.duckdb_path.name} is present", group="data"))
    _gate_contracts_files(settings, report)
    _gate_secrets(report)
    _gate_onboarding(settings, report)

    if not settings.duckdb_path.is_file():
        _gate_model_artifacts(settings, report)
        return report
    conn = _connect(settings)
    try:
        _gate_bronze(conn, report)
        _gate_reconciliation(conn, report)
        _gate_grains(conn, report)
        _gate_kpis(conn, report)
    except duckdb.Error as exc:
        report.add(Check("lakehouse.queryable", "critical", f"a gate could not query the lakehouse: {exc}", group="data"))
    finally:
        conn.close()
    _gate_model_artifacts(settings, report)
    return report


def markdown_report(report: GateReport) -> str:
    counts = report.counts()
    lines = [
        "# DataOps gate report",
        "",
        f"**VERDICT: {report.verdict.upper()}** · generated {report.generated_at} · fail-on `{report.fail_on}`",
        "",
        f"{counts['ok']} ok · {counts['warning']} warning · {counts['critical']} critical · {counts['skipped']} skipped",
        "",
        "| gate | group | severity | detail |",
        "|---|---|---|---|",
    ]
    mark = {"ok": "✅", "warning": "⚠️", "critical": "❌", "skipped": "⏭️"}
    for check in sorted(report.checks, key=lambda c: (-SEVERITY_ORDER[c.severity], c.group, c.name)):
        lines.append(f"| `{check.name}` | {check.group} | {mark[check.severity]} {check.severity} | {check.detail} |")
    if report.failures():
        lines += ["", "## Failures", ""]
        for check in report.failures():
            lines.append(f"- **{check.name}** ({check.severity}) — {check.detail}")
    lines += [
        "",
        "A `skipped` check means the artefact was absent, not that it passed. The distinction is the",
        "point: a gate that reports green because it could not run is worse than no gate.",
    ]
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- freshness
def check_freshness(
    *,
    settings: Settings | None = None,
    max_age_days: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Is the lakehouse fresh enough to serve its declared SLA?

    The SLA is measured against the *dataset's* end, not wall-clock today: this is a static snapshot,
    so "data from 2018" is not stale — it is complete. A rebuild is stale when its ingest is older
    than ``max_age_days``, or when the snapshot's last complete month is missing from gold.
    """
    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    sla = max_age_days if max_age_days is not None else DEFAULT_MAX_AGE_DAYS
    result: dict[str, Any] = {
        "path": str(settings.duckdb_path),
        "expected_as_of": SNAPSHOT_END,
        "max_age_days": sla,
        "latest_ingest": None,
        "age_days": None,
        "covers_last_complete_month": False,
        "ok": False,
        "message": "",
    }
    if not settings.duckdb_path.is_file():
        result["message"] = "no lakehouse — nothing to serve"
        return result
    conn = _connect(settings)
    try:
        latest = conn.execute("SELECT max(accepted_at) FROM ingest_manifest").fetchone()[0]
        max_key = conn.execute("SELECT max(purchase_date_key) FROM main_gold.fact_orders").fetchone()[0]
    finally:
        conn.close()
    if latest is not None:
        latest_dt = latest if latest.tzinfo else latest.replace(tzinfo=UTC)
        result["latest_ingest"] = latest_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        result["age_days"] = (now - latest_dt).total_seconds() / 86400
    # Gold must reach at least the snapshot's last complete month's start.
    result["covers_last_complete_month"] = bool(max_key is not None and int(max_key) >= 20180801)
    age_ok = result["age_days"] is not None and result["age_days"] <= sla
    result["ok"] = bool(age_ok and result["covers_last_complete_month"])
    if result["age_days"] is None:
        result["message"] = "the manifest has no accepted ingest — the bronze layer was never built"
    elif not age_ok:
        result["message"] = f"ingest is {result['age_days']:.1f} days old, beyond the {sla:.0f}-day SLA"
    elif not result["covers_last_complete_month"]:
        result["message"] = "gold does not reach 2018-08, the snapshot's last complete month"
    else:
        result["message"] = (
            f"ingest {result['age_days']:.1f} days old (SLA {sla:.0f}d) and gold covers through "
            f"{SNAPSHOT_END}"
        )
    return result


# ----------------------------------------------------------------------------- retrain
def retrain(
    *,
    model: str,
    settings: Settings | None = None,
    register: bool = False,
    force: bool = False,
    drift_threshold: float = 0.25,
) -> dict[str, Any]:
    """Decide whether to retrain, then do it. Drift is the trigger, not the calendar.

    A scheduled retrain that runs regardless of evidence is how a model silently changes under a
    business. So: measure drift first. If the shifted-column share is below the threshold and the
    champion is still above the deployment floor, the honest action is ``no_action`` — and the run
    says so instead of burning 40 seconds and a registry version to prove nothing changed.
    """
    from ml import drift as ml_drift
    from ml import train as ml_train

    settings = settings or get_settings()
    outcome: dict[str, Any] = {"model": model, "drift": None, "decision": "", "failed": False}
    if not settings.duckdb_path.is_file():
        outcome.update(decision="failed", failed=True, drift="no lakehouse")
        return outcome

    # Measure drift *now*, not from a report file: a stale drift.json is exactly the artefact that
    # would make a retrain workflow quietly decide "nothing changed" for a month.
    drift_payload: dict[str, Any] = {}
    try:
        drift_payload = ml_drift.compute_drift(model, conn=_connect(settings))
    except (RuntimeError, ValueError, KeyError, duckdb.Error) as exc:
        outcome["drift_detail"] = str(exc)[:200]
        drift_payload = {}

    summary = drift_payload.get("summary", {})
    shifted = summary.get("shifted", [])
    tested = summary.get("columns_tested") or len(drift_payload.get("columns", [])) or len(shifted)
    share = (len(shifted) / tested) if tested else 0.0
    outcome["drift"] = f"{len(shifted)}/{tested} columns shifted ({share:.0%}); threshold {drift_threshold:.0%}"

    champion_ok = True
    summary_path = settings.reports_dir / "ml" / model / "summary.json"
    if summary_path.is_file():
        from ml.predict import MIN_DEPLOYABLE_PR_AUC

        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        champion_ok = float(payload.get("test_metrics", {}).get("pr_auc", 0)) >= MIN_DEPLOYABLE_PR_AUC
        outcome["champion_pr_auc"] = payload.get("test_metrics", {}).get("pr_auc")

    outcome["trained"] = False
    if not force and share < drift_threshold and champion_ok:
        outcome["decision"] = (
            f"no_action: drift {share:.0%} is below the {drift_threshold:.0%} trigger and the champion "
            "is above its floor"
        )
        return outcome

    outcome["decision"] = "retrain: " + (
        "forced" if force else f"drift {share:.0%} ≥ {drift_threshold:.0%} or champion below floor"
    )
    conn = _connect(settings)
    try:
        result = ml_train.train_model(model, settings=settings, conn=conn, register=register)
    finally:
        conn.close()
    outcome.update(
        trained=True,
        valid_roc_auc=result.valid_metrics.get("roc_auc"),
        test_roc_auc=result.metrics.get("roc_auc"),
        test_pr_auc=result.metrics.get("pr_auc"),
        threshold=result.threshold,
        registered=result.registered,
        promotion=result.decision,
    )
    return outcome


# ----------------------------------------------------------------------------- preflight
@dataclass(slots=True)
class PreflightCheck:
    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"check": self.name, "ok": self.ok, "detail": self.detail}


def preflight(settings: Settings | None = None, *, model: str = "delivery_risk") -> list[PreflightCheck]:
    """Prove a deployment can serve *before* it is deployed.

    This is deliberately a small, fast, side-effect-free set — the checks whose failure would leave a
    live app showing an error page: the lakehouse opens read-only, gold answers a query, the KPI store
    loads, the app's own connection path works, model artefacts are readable, and the assistant's guard
    can validate a query (i.e. sqlglot is installed on the deployment image).
    """
    settings = settings or get_settings()
    checks: list[PreflightCheck] = []

    if not settings.duckdb_path.is_file():
        checks.append(PreflightCheck("lakehouse.present", False, f"missing {settings.duckdb_path}"))
        return checks
    checks.append(PreflightCheck("lakehouse.present", True, f"{settings.duckdb_path.name}"))

    try:
        conn = duckdb.connect(str(settings.duckdb_path), read_only=True)
        try:
            orders = conn.execute("SELECT count(*) FROM main_gold.fact_orders").fetchone()[0]
            checks.append(PreflightCheck("gold.queryable", orders > 90_000, f"{orders:,} orders in fact_orders"))
            from genai import catalog as ask_catalog
            from genai import sql_guard

            catalogue = ask_catalog.build_catalog(conn)
            guarded = sql_guard.validate("SELECT count(*) FROM main_gold.fact_orders", catalogue)
            checks.append(PreflightCheck("genai.guard", bool(guarded.sql), "parsed and bounded a test query"))
            try:
                sql_guard.validate("DROP TABLE main_gold.fact_orders", catalogue)
            except sql_guard.GuardError:
                checks.append(PreflightCheck("genai.guard.blocks_writes", True, "refused a DROP"))
            else:  # pragma: no cover - would be a security regression
                checks.append(PreflightCheck("genai.guard.blocks_writes", False, "a DROP was NOT refused"))
        finally:
            conn.close()
    except (duckdb.Error, ValueError) as exc:
        checks.append(PreflightCheck("gold.queryable", False, str(exc)[:200]))

    try:
        from src import kpi

        checks.append(PreflightCheck("kpi.store", len(kpi.definitions()) == 33, f"{len(kpi.definitions())} definitions"))
    except (RuntimeError, ValueError, OSError) as exc:
        checks.append(PreflightCheck("kpi.store", False, str(exc)[:200]))

    summary = settings.reports_dir / "ml" / model / "summary.json"
    if summary.is_file():
        payload = json.loads(summary.read_text(encoding="utf-8"))
        pr_auc = float(payload.get("test_metrics", {}).get("pr_auc", 0))
        from ml.predict import MIN_DEPLOYABLE_PR_AUC

        checks.append(
            PreflightCheck(
                f"model.{model}",
                pr_auc >= MIN_DEPLOYABLE_PR_AUC,
                f"out-of-time PR-AUC {pr_auc:.3f} (floor {MIN_DEPLOYABLE_PR_AUC:.2f})",
            )
        )
    else:
        checks.append(PreflightCheck(f"model.{model}", True, "not trained here — the Models page will say so"))
    return checks


# ----------------------------------------------------------------------------- status
def platform_status(settings: Settings | None = None) -> dict[str, Any]:
    """Everything an on-call engineer wants on one screen."""
    settings = settings or get_settings()
    lakehouse: dict[str, Any] = {"path": str(settings.duckdb_path), "exists": settings.duckdb_path.is_file()}
    if settings.duckdb_path.is_file():
        lakehouse["size_mb"] = settings.duckdb_path.stat().st_size / 1e6
        conn = _connect(settings)
        try:
            row = conn.execute("SELECT max(accepted_at) FROM ingest_manifest").fetchone()
            lakehouse["latest_ingest"] = row[0].strftime("%Y-%m-%dT%H:%M:%SZ") if row and row[0] else None
            runs = conn.execute(
                "SELECT status, count(*) FROM pipeline_runs GROUP BY 1 ORDER BY 2 DESC"
            ).fetchdf()
            lakehouse["pipeline_runs"] = dict(zip(runs.iloc[:, 0], runs.iloc[:, 1], strict=False))
        finally:
            conn.close()
    gates = run_gates(settings).as_dict()
    models: dict[str, str] = {}
    directory = settings.reports_dir / "ml"
    if directory.is_dir():
        for path in sorted(directory.glob("*/summary.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            models[path.parent.name] = (
                f"ROC {payload.get('test_metrics', {}).get('roc_auc', 0):.3f} · "
                f"{'registered' if payload.get('registered') else 'held'}"
            )
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lakehouse": lakehouse,
        "freshness": check_freshness(settings=settings),
        "gates": {"verdict": gates["verdict"], "counts": gates["counts"]},
        "models": models,
    }


def iso(ts: datetime | str | None) -> str | None:
    """Render a timestamp consistently (used by the workflow summaries)."""
    if ts is None:
        return None
    if isinstance(ts, str):
        return ts
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_days(ts: datetime | None, now: datetime | None = None) -> float | None:
    if ts is None:
        return None
    now = now or datetime.now(UTC)
    ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    return (now - ts).total_seconds() / 86400


def date_window(days: int) -> tuple[datetime, datetime]:
    """A closed-open window ending now — handy for log queries in a workflow."""
    end = datetime.now(UTC)
    return end - timedelta(days=days), end


__all__ = [
    "DEFAULT_MAX_AGE_DAYS",
    "SNAPSHOT_END",
    "Check",
    "GateReport",
    "PreflightCheck",
    "age_days",
    "check_freshness",
    "date_window",
    "iso",
    "markdown_report",
    "platform_status",
    "preflight",
    "retrain",
    "run_gates",
]

# `pandas` is imported for the notebook-friendly frames returned by platform_status.
_ = pd
