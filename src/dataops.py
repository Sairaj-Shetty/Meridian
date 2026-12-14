#!/usr/bin/env python3
"""Meridian DataOps CLI — the one command CI, cron and a human all run.

Why a separate entry point from ``src.run_pipeline``: that CLI is *the pipeline* (ingest → dbt →
docs), and it should stay honest about doing exactly one thing. This one owns the things around it —
the quality gates, the freshness contract, the training run, the drift check and the deploy
preflight — so a workflow file never has to inline a shell condition that nobody tests.

Every gate here **exits non-zero on failure** and **prints what it checked**. That is the whole
point of the Phase-6 acceptance: a workflow that cannot fail is a workflow that cannot protect you.

Commands
--------
``gate``      run the quality gates against the built lakehouse, as a JSON + markdown report
``freshness`` assert the lakehouse is fresh enough for its declared SLA
``retrain``   train, evaluate and (optionally) register, with a drift-triggered decision
``preflight`` prove the deployment can serve before a deploy is attempted
``status``    one screen: last run, gate verdict, freshness, model alias

Examples
--------
    python -m src.dataops gate --fail-on warning
    python -m src.dataops freshness --max-age-days 0
    python -m src.dataops retrain --model delivery_risk --register
    python -m src.dataops preflight
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from platform_core.console import configure_stdio
from src import dataops_core as ops
from src.config import ConfigError, get_settings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m src.dataops", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    gate = sub.add_parser("gate", help="run the data + platform quality gates")
    gate.add_argument(
        "--fail-on",
        choices=("critical", "warning", "never"),
        default="critical",
        help="lowest severity that fails the command (default: critical)",
    )
    gate.add_argument("--out", default=None, help="write the markdown report here")
    gate.add_argument(
        "--allow-missing",
        action="store_true",
        help="treat an absent warehouse as skipped, not critical (bare-checkout CI only)",
    )
    gate.add_argument("--json", action="store_true", help="print the machine-readable report")

    fresh = sub.add_parser("freshness", help="assert the lakehouse meets its freshness SLA")
    fresh.add_argument("--max-age-days", type=float, default=None, help="override the SLA")
    fresh.add_argument("--now", default=None, help="override 'now' (ISO date) for recorded runs")
    fresh.add_argument("--json", action="store_true")

    retrain = sub.add_parser("retrain", help="train a model and decide whether to register it")
    retrain.add_argument("--model", default="delivery_risk", help="all | delivery_risk | customer_churn")
    retrain.add_argument("--register", action="store_true", help="attempt registration (promotion gate applies)")
    retrain.add_argument("--force", action="store_true", help="train even when drift says not to")
    retrain.add_argument("--drift-threshold", type=float, default=0.25, help="PSI share that triggers a retrain")
    retrain.add_argument("--json", action="store_true")

    pre = sub.add_parser("preflight", help="prove the deployment can serve before deploying")
    pre.add_argument("--model", default="delivery_risk")
    pre.add_argument("--json", action="store_true")

    status = sub.add_parser("status", help="one screen: last run, gates, freshness, model alias")
    status.add_argument("--json", action="store_true")
    return parser


def _print_report(report: ops.GateReport) -> None:
    print(ops.markdown_report(report))
    print()
    counts = report.counts()
    print(
        f"VERDICT: {report.verdict.upper()} — "
        f"{counts['critical']} critical, {counts['warning']} warning, {counts['ok']} ok, "
        f"{counts['skipped']} skipped"
    )


def cmd_gate(args: argparse.Namespace) -> int:
    settings = get_settings()
    report = ops.run_gates(settings=settings, fail_on=args.fail_on, allow_missing=args.allow_missing)
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(ops.markdown_report(report), encoding="utf-8")
        print(f"report written to {target}")
    if args.json:
        print(json.dumps(report.as_dict(), indent=2, default=str))
    else:
        _print_report(report)
    return 0 if report.passed else 1


def cmd_freshness(args: argparse.Namespace) -> int:
    settings = get_settings()
    now = datetime.fromisoformat(args.now).replace(tzinfo=UTC) if args.now else None
    result = ops.check_freshness(settings=settings, max_age_days=args.max_age_days, now=now)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"lakehouse : {result['path']}")
        print(f"expected  : {result['expected_as_of']}")
        print(f"ingested  : {result['latest_ingest'] or 'never'}")
        print(f"age       : {result['age_days']:.2f} days (SLA {result['max_age_days']:.2f})")
        print(f"VERDICT   : {'PASS' if result['ok'] else 'FAIL'} — {result['message']}")
    return 0 if result["ok"] else 1


def cmd_retrain(args: argparse.Namespace) -> int:
    settings = get_settings()
    outcome = ops.retrain(
        model=args.model,
        settings=settings,
        register=args.register,
        force=args.force,
        drift_threshold=args.drift_threshold,
    )
    if args.json:
        print(json.dumps(outcome, indent=2, default=str))
    else:
        print(f"model      : {outcome['model']}")
        print(f"decision   : {outcome['decision']}")
        print(f"drift      : {outcome['drift']}")
        for key in ("valid_roc_auc", "test_roc_auc", "test_pr_auc", "threshold", "registered"):
            if key in outcome:
                print(f"{key:11s}: {outcome[key]}")
    return 0 if not outcome.get("failed") else 1


def cmd_preflight(args: argparse.Namespace) -> int:
    checks = ops.preflight(get_settings(), model=args.model)
    if args.json:
        print(json.dumps([c.as_dict() for c in checks], indent=2))
    else:
        for check in checks:
            mark = "✅" if check.ok else "❌"
            print(f"{mark} {check.name:28s} {check.detail}")
    failed = [c for c in checks if not c.ok]
    print(f"\nVERDICT: {'PASS' if not failed else 'FAIL'} — {len(checks) - len(failed)}/{len(checks)} checks")
    return 0 if not failed else 1


def cmd_status(args: argparse.Namespace) -> int:
    settings = get_settings()
    payload = ops.platform_status(settings)
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(f"lakehouse   : {payload['lakehouse']['path']}  ({payload['lakehouse'].get('size_mb', 0):.0f} MB)")
    print(f"last ingest : {payload['lakehouse'].get('latest_ingest') or 'never'}")
    print(f"freshness   : {'PASS' if payload['freshness']['ok'] else 'FAIL'} — {payload['freshness']['message']}")
    gates = payload["gates"]
    print(f"gates       : {gates['verdict'].upper()} ({gates['counts']['critical']} critical, {gates['counts']['warning']} warning)")
    for model, info in payload["models"].items():
        print(f"model {model:14s}: {info}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    configure_stdio()
    args = _build_parser().parse_args(argv)
    handlers = {
        "gate": cmd_gate,
        "freshness": cmd_freshness,
        "retrain": cmd_retrain,
        "preflight": cmd_preflight,
        "status": cmd_status,
    }
    try:
        get_settings()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
