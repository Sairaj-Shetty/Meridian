"""Phase 7: the platform CLI, including the reproducible cross-tenant probe.

``python -m platform_core isolation`` is the command a reviewer can run on a fresh clone to check the
security claim without reading the test suite. So the test for it asserts the *exit code*, not just the
output: a probe that printed "PASS" but returned 0 on a leak would be worse than no probe.
"""

from __future__ import annotations

import json

from platform_core import cli


def test_isolation_probe_passes_and_returns_zero() -> None:
    assert cli.main(["isolation"]) == 0


def test_workspaces_lists_the_demo_workspace(capsys, demo_warehouse) -> None:
    assert cli.main(["workspaces"]) == 0
    out = capsys.readouterr().out
    assert "olist-demo" in out
    assert "builtin" in out


def test_workspaces_json_is_machine_readable(capsys, demo_warehouse) -> None:
    assert cli.main(["workspaces", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert any(entry["slug"] == "olist-demo" for entry in payload)
    assert all({"slug", "kind", "tables", "rows", "path"} <= set(entry) for entry in payload)


def test_create_and_delete_a_workspace(tmp_path, monkeypatch, capsys) -> None:
    from platform_core.registry import WorkspaceRegistry

    monkeypatch.setattr(cli, "default_registry", lambda: WorkspaceRegistry(tmp_path / "workspaces"))
    assert cli.main(["create", "acme-retail", "--name", "Acme Retail"]) == 0
    assert "acme-retail" in capsys.readouterr().out
    assert cli.main(["delete", "acme-retail", "--yes"]) == 0
    assert "deleted" in capsys.readouterr().out


def test_creating_an_invalid_slug_exits_two(tmp_path, monkeypatch, capsys) -> None:
    from platform_core.registry import WorkspaceRegistry

    monkeypatch.setattr(cli, "default_registry", lambda: WorkspaceRegistry(tmp_path / "workspaces"))
    assert cli.main(["create", "../evil"]) == 2
    assert "error:" in capsys.readouterr().err


def test_add_user_and_list_without_leaking_hashes(tmp_path, monkeypatch, capsys) -> None:
    from platform_core.security.auth import LocalAuth

    provider = LocalAuth(tmp_path / "auth", iterations=1000)
    monkeypatch.setattr(cli, "_auth", lambda: provider)
    assert cli.main(["add-user", "analyst-a", "--password", "a-good-password", "--role", "analyst",
                     "--workspace", "alpha-retail"]) == 0
    capsys.readouterr()
    assert cli.main(["users"]) == 0
    out = capsys.readouterr().out
    assert "analyst-a" in out and "analyst" in out
    assert "pbkdf2" not in out and "a-good-password" not in out


def test_audit_command_renders_events(tmp_path, monkeypatch, capsys) -> None:
    from platform_core.security.audit import AuditLog

    log = AuditLog(tmp_path / "audit")
    log.allow("read_workspace", actor="analyst", workspace="alpha-retail")
    log.deny("read_workspace", actor="analyst", workspace="beta-telecom")
    monkeypatch.setattr(cli, "default_audit_log", lambda: log)

    assert cli.main(["audit", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "alpha-retail" in out and "beta-telecom" in out
    assert "deny" in out


def test_doctor_reports_the_open_demo_mode(monkeypatch, capsys, demo_warehouse) -> None:
    monkeypatch.setenv("MERIDIAN_AUTH", "off")
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "auth mode       : off" in out
    assert "MERIDIAN_AUTH=local before serving" in out
