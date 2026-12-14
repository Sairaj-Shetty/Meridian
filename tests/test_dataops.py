"""Phase 6 — DataOps gates, freshness SLA, retrain decision and deploy preflight.

The interesting property here is not "the good case passes". It is that **every gate can fail**:
a gate that returns ``ok`` for the wrong reason is worse than no gate, because it converts a real
incident into a green badge. So most tests below construct the *broken* world and assert the
severity, and the workflow-level tests assert that the thing a workflow greps for is actually what
the CLI prints.

Where a test needs a warehouse, it builds a throwaway DuckDB file in ``tmp_path`` rather than
touching ``data/lakehouse``. The rules themselves are not re-derived here: reconciliation is
asserted to *delegate* to ``src.reconcile`` (a second copy of those rules already produced one
false critical, see DECISIONS 0035).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from src import dataops
from src import dataops_core as ops
from src.config import REPO_ROOT

# ---------------------------------------------------------------------------------------------
# Gate verdict logic — the contract every workflow depends on
# ---------------------------------------------------------------------------------------------


def test_worst_severity_drives_the_verdict() -> None:
    report = ops.GateReport(fail_on="critical")
    report.add(ops.Check("a", "ok", "fine"))
    report.add(ops.Check("b", "warning", "meh"))
    assert report.worst == "warning"
    assert report.passed is True  # warning does not fail a fail-on=critical run

    report.add(ops.Check("c", "critical", "broken"))
    assert report.worst == "critical"
    assert report.verdict == "failed"  # `verdict` is the *outcome*, `worst` the severity
    assert report.passed is False


def test_fail_on_warning_fails_on_a_warning() -> None:
    report = ops.GateReport(fail_on="warning")
    report.add(ops.Check("only", "warning", "meh"))
    assert report.passed is False, "fail_on=warning must turn a warning into a failure"


def test_fail_on_never_passes_even_with_a_critical() -> None:
    report = ops.GateReport(fail_on="never")
    report.add(ops.Check("only", "critical", "broken"))
    assert report.passed is True


def test_skipped_is_not_a_pass() -> None:
    """A skipped gate must not be counted as ok — that distinction is the report's whole point."""
    report = ops.GateReport(fail_on="critical")
    report.add(ops.Check("absent", "skipped", "artefact missing"))
    counts = report.counts()
    assert counts["skipped"] == 1 and counts["ok"] == 0
    assert "A `skipped` check means the artefact was absent" in ops.markdown_report(report)


def test_markdown_report_lists_scope_and_failures() -> None:
    report = ops.GateReport(fail_on="critical")
    report.add(ops.Check("security.secrets", "critical", "2 possible secret(s)", group="security"))
    report.add(ops.Check("kpi.sweep", "ok", "33/33 KPIs executed", group="quality"))
    markdown = ops.markdown_report(report)
    assert "| `security.secrets` |" in markdown
    assert "| `kpi.sweep` |" in markdown
    assert "## Failures" in markdown
    assert "**security.secrets** (critical)" in markdown
    assert markdown.startswith("# DataOps gate report")
    assert "**VERDICT: FAILED**" in markdown, "a critical finding must be in the report header"


def test_report_serialises_to_json() -> None:
    report = ops.GateReport(fail_on="critical")
    report.add(ops.Check("x", "ok", "fine", value={"n": 1}, group="data"))
    payload = json.loads(json.dumps(report.as_dict(), default=str))
    assert payload["fail_on"] == "critical"
    assert payload["counts"]["ok"] == 1
    assert payload["checks"][0]["check"] == "x"


# ---------------------------------------------------------------------------------------------
# Freshness SLA
# ---------------------------------------------------------------------------------------------


def _warehouse(path: Path, *, accepted_at: str, max_date_key: int) -> None:
    """A minimal but *real* warehouse: the two tables the freshness SLA reads.

    Freshness is measured from the ingest manifest and from gold's coverage — not from the file's
    mtime. Touching the file would test the wrong thing (and DuckDB refuses a file that is not a
    database, which is how the first version of this test failed).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(path))
    try:
        conn.execute("CREATE SCHEMA main_gold")
        conn.execute("CREATE TABLE ingest_manifest (accepted_at TIMESTAMP)")
        conn.execute(f"INSERT INTO ingest_manifest VALUES (TIMESTAMP '{accepted_at}')")
        conn.execute("CREATE TABLE main_gold.fact_orders (purchase_date_key INTEGER)")
        conn.execute(f"INSERT INTO main_gold.fact_orders VALUES ({max_date_key})")
    finally:
        conn.close()


def test_freshness_fails_when_the_ingest_is_older_than_the_sla(test_settings) -> None:
    _warehouse(test_settings.duckdb_path, accepted_at="2026-01-01 00:00:00", max_date_key=20180831)
    result = ops.check_freshness(
        settings=test_settings, max_age_days=30, now=datetime(2026, 6, 1, tzinfo=UTC)
    )
    assert result["ok"] is False
    assert "beyond the 30-day SLA" in result["message"]
    assert result["age_days"] > 30


def test_freshness_passes_inside_the_sla(test_settings) -> None:
    _warehouse(test_settings.duckdb_path, accepted_at="2026-05-30 00:00:00", max_date_key=20180831)
    result = ops.check_freshness(
        settings=test_settings, max_age_days=30, now=datetime(2026, 6, 1, tzinfo=UTC)
    )
    assert result["ok"] is True, result["message"]


def test_freshness_fails_when_gold_does_not_reach_the_last_complete_month(test_settings) -> None:
    """A fresh ingest of a *truncated* build must not pass: the SLA is about coverage too."""
    _warehouse(test_settings.duckdb_path, accepted_at="2026-05-30 00:00:00", max_date_key=20180731)
    result = ops.check_freshness(
        settings=test_settings, max_age_days=30, now=datetime(2026, 6, 1, tzinfo=UTC)
    )
    assert result["ok"] is False
    assert "does not reach 2018-08" in result["message"]


def test_freshness_fails_when_there_is_no_warehouse(test_settings) -> None:
    test_settings.duckdb_path.unlink(missing_ok=True)
    result = ops.check_freshness(settings=test_settings, now=datetime(2026, 6, 1, tzinfo=UTC))
    assert result["ok"] is False
    assert result["latest_ingest"] is None
    assert "no lakehouse" in result["message"]


def test_freshness_declares_the_expected_as_of_date(test_settings) -> None:
    """The SLA is measured against the dataset's last month, not against 'today'."""
    _warehouse(test_settings.duckdb_path, accepted_at="2026-05-30 00:00:00", max_date_key=20180831)
    result = ops.check_freshness(
        settings=test_settings, max_age_days=30, now=datetime(2026, 6, 1, tzinfo=UTC)
    )
    assert result["expected_as_of"] == ops.SNAPSHOT_END
    assert result["max_age_days"] == 30


# ---------------------------------------------------------------------------------------------
# Retrain decision — must not train for no reason, must not silently skip when it should train
# ---------------------------------------------------------------------------------------------


class _Drift:
    def __init__(self, shifted: int, tested: int = 32) -> None:
        self.shifted = [f"f{i}" for i in range(shifted)]
        self.payload = {
            "summary": {
                "shifted": self.shifted,
                "watching": [],
                "columns_tested": tested,
                "share_shifted": shifted / tested,
            },
            "columns": [{"column": c, "status": "shifted"} for c in self.shifted],
        }


def test_retrain_says_no_action_below_the_drift_trigger(monkeypatch, test_settings) -> None:
    from ml import drift

    monkeypatch.setattr(drift, "compute_drift", lambda *_args, **_kwargs: _Drift(2).payload)
    monkeypatch.setattr(ops, "_connect", lambda _settings: duckdb.connect(":memory:"))
    test_settings.duckdb_path.write_bytes(b"")  # the existence check only, never opened
    outcome = ops.retrain(model="delivery_risk", settings=test_settings)
    assert outcome["decision"].startswith("no_action")
    assert "below the 25% trigger" in outcome["decision"]
    assert outcome.get("trained") is False


def test_retrain_skips_training_when_the_lakehouse_is_absent(monkeypatch, test_settings) -> None:
    outcome = ops.retrain(model="delivery_risk", settings=test_settings, force=True)
    assert outcome["failed"] is True
    assert outcome["drift"] == "no lakehouse"


def test_retrain_threshold_is_configurable(monkeypatch, test_settings) -> None:
    """18.75% drift is below a 30% trigger, so no training — the threshold is honoured."""
    from ml import drift

    monkeypatch.setattr(drift, "compute_drift", lambda *_args, **_kwargs: _Drift(6).payload)
    monkeypatch.setattr(ops, "_connect", lambda _settings: duckdb.connect(":memory:"))
    test_settings.duckdb_path.write_bytes(b"")  # only needs to exist for this branch
    outcome = ops.retrain(model="delivery_risk", settings=test_settings, drift_threshold=0.30)
    assert outcome["decision"].startswith("no_action")
    assert "30%" in outcome["decision"]
    assert outcome["trained"] is False


def test_retrain_above_the_trigger_decides_to_train(monkeypatch, test_settings) -> None:
    """The other side of the same switch: 50% drift must *not* return no_action."""
    from ml import drift
    from ml import train as ml_train

    monkeypatch.setattr(drift, "compute_drift", lambda *_args, **_kwargs: _Drift(16).payload)
    monkeypatch.setattr(ops, "_connect", lambda _settings: duckdb.connect(":memory:"))
    test_settings.duckdb_path.write_bytes(b"")

    class _Result:
        def __init__(self) -> None:
            self.valid_metrics = {"roc_auc": 0.71}
            self.metrics = {"roc_auc": 0.74, "pr_auc": 0.12}
            self.threshold = 0.16
            self.registered = False
            self.decision = "candidate-not-promoted"

    monkeypatch.setattr(ml_train, "train_model", lambda *_args, **_kwargs: _Result())
    outcome = ops.retrain(model="delivery_risk", settings=test_settings)
    assert outcome["decision"].startswith("retrain")
    assert outcome["trained"] is True
    assert outcome["test_pr_auc"] == 0.12


# ---------------------------------------------------------------------------------------------
# Preflight and platform status
# ---------------------------------------------------------------------------------------------


def test_preflight_fails_without_a_warehouse(test_settings) -> None:
    test_settings.duckdb_path.unlink(missing_ok=True)
    checks = ops.preflight(test_settings)
    assert any(not c.ok for c in checks)
    assert checks[0].name == "lakehouse.present"


def test_preflight_check_serialises() -> None:
    check = ops.PreflightCheck("lakehouse.present", True, "meridian.duckdb")
    assert check.as_dict() == {
        "check": "lakehouse.present",
        "ok": True,
        "detail": "meridian.duckdb",
    }


def test_platform_status_reports_every_section(test_settings) -> None:
    payload = ops.platform_status(test_settings)
    assert set(payload) >= {"lakehouse", "freshness", "gates", "models"}


# ---------------------------------------------------------------------------------------------
# Secret scan — the gate must catch a real credential and must not cry wolf
# ---------------------------------------------------------------------------------------------


def _fake_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(ops, "REPO_ROOT", root)
    return root


def test_secret_gate_catches_a_real_assignment(tmp_path, monkeypatch) -> None:
    root = _fake_root(tmp_path, monkeypatch)
    (root / "leak.py").write_text('HF_TOKEN = "hf_' + "a" * 34 + '"\n')
    report = ops.GateReport()
    ops._gate_secrets(report)
    assert report.checks[0].severity == "critical"
    assert "leak.py" in report.checks[0].detail or "HF_TOKEN" in str(report.checks[0].value)


def test_secret_gate_ignores_placeholders_and_comments(tmp_path, monkeypatch) -> None:
    root = _fake_root(tmp_path, monkeypatch)
    (root / "docs.md").write_text(
        "# Set HF_TOKEN=<your-token> in the environment\n"
        "SUPABASE_KEY=\n"
        'GEMINI_API_KEY="${GEMINI_API_KEY}"\n'
    )
    (root / ".env.example").write_text("SUPABASE_KEY=\nGEMINI_API_KEY=\n")
    report = ops.GateReport()
    ops._gate_secrets(report)
    assert report.checks[0].severity == "ok", report.checks[0].detail


def test_secret_gate_ignores_its_own_pattern_list() -> None:
    """The gate named every secret variable it looks for — that must not be a finding."""
    report = ops.GateReport()
    ops._gate_secrets(report)
    assert report.checks[0].severity == "ok"


# ---------------------------------------------------------------------------------------------
# The CLI is what the workflows call: exit codes are the API
# ---------------------------------------------------------------------------------------------


def test_cli_gate_exits_non_zero_on_a_missing_warehouse(monkeypatch, test_settings) -> None:
    monkeypatch.setenv("MERIDIAN_DUCKDB_PATH", str(test_settings.duckdb_path))
    test_settings.duckdb_path.unlink(missing_ok=True)
    assert dataops.main(["gate"]) == 1


def test_cli_gate_allow_missing_does_not_fail_on_a_bare_checkout(monkeypatch, test_settings) -> None:
    """The bare-checkout CI job must still run the repo-level gates instead of dying on step one."""
    test_settings.duckdb_path.unlink(missing_ok=True)
    report = ops.run_gates(settings=test_settings, allow_missing=True)
    assert any(c.name == "lakehouse.exists" and c.severity == "skipped" for c in report.checks)
    assert any(c.name == "security.secrets" for c in report.checks), "repo gates still ran"
    # No bronze layer at all is *skipped*, not a critical "corrupt bronze" — and still not a pass.
    assert any(c.name == "bronze.artefacts" and c.severity == "skipped" for c in report.checks)
    assert report.counts()["skipped"] >= 2


def test_bare_checkout_reports_skipped_but_does_not_fail(test_settings) -> None:
    """The CI job that runs on a bare checkout must be green *and* honest about having no data."""
    test_settings.duckdb_path.unlink(missing_ok=True)
    report = ops.run_gates(settings=test_settings, allow_missing=True, fail_on="critical")
    assert report.passed is True
    assert report.counts()["ok"] >= 1, "the secret scan is a real check, not a skip"


def test_cli_freshness_exit_code_tracks_the_verdict(monkeypatch, test_settings) -> None:
    monkeypatch.setattr(dataops, "get_settings", lambda **_: test_settings)
    test_settings.duckdb_path.unlink(missing_ok=True)
    assert dataops.main(["freshness", "--json"]) == 1


# ---------------------------------------------------------------------------------------------
# Workflow files — the YAML must agree with the CLI it claims to run
# ---------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def workflows() -> dict[str, dict]:
    import yaml

    root = REPO_ROOT / ".github" / "workflows"
    return {path.name: yaml.safe_load(path.read_text()) for path in root.glob("*.yml")}


def test_phase6_workflows_exist(workflows) -> None:
    assert {"pipeline.yml", "retrain.yml", "deploy.yml"} <= set(workflows)


def test_pipeline_workflow_is_scheduled_and_manual(workflows) -> None:
    triggers = workflows["pipeline.yml"][True]  # YAML 1.1 parses the bare key `on` as True
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert triggers["schedule"][0]["cron"].count(" ") == 4


def test_pipeline_runs_the_gates_and_freshness(workflows) -> None:
    steps = workflows["pipeline.yml"]["jobs"]["pipeline"]["steps"]
    commands = " ".join(str(step.get("run", "")) for step in steps)
    assert "src.dataops gate" in commands
    assert "src.dataops freshness" in commands
    # No step may swallow a failing gate.
    assert "|| true" not in commands.split("status --json")[0]


def test_retrain_workflow_never_merges(workflows) -> None:
    steps = workflows["retrain.yml"]["jobs"]["retrain"]["steps"]
    commands = " ".join(str(step.get("run", "")) for step in steps)
    assert "src.dataops retrain" in commands
    assert "gh pr create" in commands
    assert "gh pr merge" not in commands
    assert "git push origin main" not in commands


def test_deploy_workflow_runs_the_preflight(workflows) -> None:
    steps = workflows["deploy.yml"]["jobs"]["preflight"]["steps"]
    commands = " ".join(str(step.get("run", "")) for step in steps)
    assert "src.dataops preflight" in commands
    assert "src.dataops freshness" in commands


def test_compose_declares_the_app_and_a_pipeline_profile() -> None:
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    assert compose["services"]["app"]["ports"] == ["8501:8501"]
    assert compose["services"]["pipeline"]["profiles"] == ["pipeline"]
    assert any("preflight" in str(hc) for hc in [compose["services"]["app"]["healthcheck"]["test"]])
