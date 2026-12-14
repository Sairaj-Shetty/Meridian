"""Phase 8: the onboarding CLI and the dataops onboarding gates.

The CLI tests drive the same service the page uses and assert the *exit codes* a reviewer relies on:
a refusal (unconfirmed mapping, bad upload) is exit 2 with a message, not a traceback.
"""

from __future__ import annotations

import json
from pathlib import Path

from platform_core import cli
from platform_core.registry import WorkspaceRegistry


def _patch_registry(monkeypatch, tmp_path: Path) -> WorkspaceRegistry:
    registry = WorkspaceRegistry(tmp_path / "workspaces")
    monkeypatch.setattr(cli, "default_registry", lambda: registry)
    return registry


def test_cli_upload_confirm_publish_history(tmp_path: Path, monkeypatch, capsys, supermarket_csv: Path) -> None:
    _patch_registry(monkeypatch, tmp_path)
    assert cli.main(["create", "acme-retail"]) == 0
    capsys.readouterr()

    assert cli.main(["upload", "acme-retail", str(supermarket_csv), "--by", "owner"]) == 0
    out = capsys.readouterr().out
    assert "supermarket_sales" in out and "quality" in out and "confirm" in out.lower()

    # Publishing before confirming is refused: exit 2, with the reason on stderr.
    assert cli.main(["publish", "acme-retail", "supermarket_sales", "--by", "owner"]) == 2
    assert "confirm" in capsys.readouterr().err.lower()

    assert cli.main(["confirm", "acme-retail", "supermarket_sales", "Date", "--role", "date", "--by", "owner"]) == 0
    assert cli.main(["confirm", "acme-retail", "supermarket_sales", "Invoice ID", "--key", "--by", "owner"]) == 0
    capsys.readouterr()

    assert cli.main(["publish", "acme-retail", "supermarket_sales", "--by", "owner"]) == 0
    out = capsys.readouterr().out
    assert "v1" in out and "1,000" in out

    assert cli.main(["history", "acme-retail", "supermarket_sales"]) == 0
    history = capsys.readouterr().out
    assert "v1" in history and "1,000" in history

    # Re-publishing identical content reports unchanged rather than inventing a v2.
    assert cli.main(["publish", "acme-retail", "supermarket_sales", "--by", "owner"]) == 0
    assert "unchanged" in capsys.readouterr().out.lower()


def test_cli_catalogue_json_lists_pending(tmp_path: Path, monkeypatch, capsys, telco_csv: Path) -> None:
    _patch_registry(monkeypatch, tmp_path)
    assert cli.main(["create", "acme-retail"]) == 0
    capsys.readouterr()
    assert cli.main(["upload", "acme-retail", str(telco_csv), "--dataset", "churn", "--by", "owner"]) == 0
    capsys.readouterr()
    assert cli.main(["catalogue", "acme-retail", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "churn" in payload["datasets"]
    churn = payload["datasets"]["churn"]
    assert churn["status"] == "draft"
    assert churn["pending"], "an unconfirmed dataset must report what is pending"


def test_cli_refuses_an_invalid_upload_with_exit_two(tmp_path: Path, monkeypatch, capsys) -> None:
    _patch_registry(monkeypatch, tmp_path)
    assert cli.main(["create", "acme-retail"]) == 0
    capsys.readouterr()
    bad = tmp_path / "evil.xlsx"
    bad.write_bytes(b"not a workbook")
    assert cli.main(["upload", "acme-retail", str(bad)]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_refuses_to_publish_an_unknown_dataset(tmp_path: Path, monkeypatch, capsys) -> None:
    _patch_registry(monkeypatch, tmp_path)
    assert cli.main(["create", "acme-retail"]) == 0
    capsys.readouterr()
    assert cli.main(["publish", "acme-retail", "ghost"]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_relationships_between_two_real_datasets(
    tmp_path: Path, monkeypatch, capsys, airport_csv: Path, flight_csv: Path
) -> None:
    _patch_registry(monkeypatch, tmp_path)
    assert cli.main(["create", "acme-retail"]) == 0
    capsys.readouterr()
    assert cli.main(["upload", "acme-retail", str(airport_csv), "--dataset", "airports", "--by", "owner"]) == 0
    assert cli.main(["upload", "acme-retail", str(flight_csv), "--dataset", "flights", "--by", "owner"]) == 0
    capsys.readouterr()
    assert cli.main(["relationships", "acme-retail"]) == 0
    out = capsys.readouterr().out
    assert "flights.airport1" in out and "airports.iata" in out


# ------------------------------------------------------------------------------------ dataops gates
def _gate_report():
    from src import dataops_core

    return dataops_core.GateReport()


def test_gate_is_skipped_when_no_uploaded_workspace_exists(tmp_path: Path, monkeypatch) -> None:
    from platform_core.registry import WorkspaceRegistry
    from src import dataops_core
    from src.config import get_settings

    # An empty managed root: no uploaded workspaces at all.
    monkeypatch.setattr(
        "platform_core.registry.default_registry",
        lambda: WorkspaceRegistry(tmp_path / "workspaces"),
    )
    report = _gate_report()
    dataops_core._gate_onboarding(get_settings(), report)
    checks = {check.name: check for check in report.checks}
    assert checks["workspace.catalogue"].severity == "skipped"
    # A skipped check is never counted as ok.
    assert checks["workspace.catalogue"].ok is True
    assert checks["workspace.catalogue"].severity != "ok"


def test_gate_passes_on_a_published_workspace(tmp_path: Path, monkeypatch, supermarket_csv: Path) -> None:
    from platform_core.registry import WorkspaceRegistry
    from src import dataops_core
    from src.config import get_settings

    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    from platform_core import onboarding
    from platform_core.semantic import Catalogue, critical_unconfirmed

    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")
    for pending in critical_unconfirmed(Catalogue.load(workspace).datasets["sales"]):
        if pending.kind == "role":
            onboarding.confirm(workspace, "sales", column=pending.column, role="date", by="owner")
        else:
            onboarding.confirm_key(workspace, "sales", column=pending.column, by="owner")
    onboarding.publish(workspace, "sales", by="owner")

    monkeypatch.setattr(
        "platform_core.registry.default_registry",
        lambda: WorkspaceRegistry(tmp_path / "workspaces"),
    )
    report = _gate_report()
    dataops_core._gate_onboarding(get_settings(), report)
    checks = {check.name: check for check in report.checks}
    assert checks["workspace.catalogue"].severity == "ok"
    assert checks["workspace.quality"].severity == "ok"
    assert checks["workspace.unconfirmed"].severity == "ok"


def test_gate_flags_an_unconfirmed_draft_and_never_passes(tmp_path: Path, monkeypatch, supermarket_csv: Path) -> None:
    from platform_core import onboarding
    from platform_core.registry import WorkspaceRegistry
    from src import dataops_core
    from src.config import get_settings

    registry = WorkspaceRegistry(tmp_path / "workspaces")
    workspace = registry.create("acme-retail")
    onboarding.upload_file(workspace, supermarket_csv, dataset="sales", by="owner")

    monkeypatch.setattr(
        "platform_core.registry.default_registry",
        lambda: WorkspaceRegistry(tmp_path / "workspaces"),
    )
    report = _gate_report()
    dataops_core._gate_onboarding(get_settings(), report)
    checks = {check.name: check for check in report.checks}
    # A workspace with only an unpublished draft is "skipped" — never reported as a pass.
    assert checks["workspace.catalogue"].severity == "skipped"
    assert "published" in checks["workspace.catalogue"].detail.lower()
