# Phase 6 acceptance evidence (recorded runs)

Verbatim output from runs on 2026-12-13 against the real Olist gold layer
(`data/lakehouse/meridian.duckdb`, 99,421 orders, ingested 2026-12-13T03:42:36Z). Each log is the
captured stdout of the command named in it.

| # | scenario | command | expected | result | log |
|---|---|---|---|---|---|
| 01 | **full gate sweep** | `python -m src.dataops gate` | every gate runs against the real warehouse | **10 ok, 1 warning, 0 critical, 0 skipped**, exit 0 | `01_gate_report.txt` |
| 02 | **prove the gates can fail** | `gate --fail-on warning` · `freshness --now 2027-06-01` · `preflight` (no warehouse) | non-zero exit on every degraded input | **exit 1, 1, 1** | `02_gate_negatives.txt` |
| 03 | status, deploy contract, workflow parse, gate-closed contract | `status` · static contract · `yaml` parse · `dataops` with no warehouse | all pass, and **docker absent is stated** | **11/11 contract checks**, 4 workflows parsed, 3/3 commands exit 1 | `03_status_and_deploy.txt` |
| 05 | **the bare-checkout CI job, honestly** | `gate --allow-missing --fail-on critical` with no `data/` | skipped ≠ failed on absent data, **and still exit 1 on a leak** | `SKIPPED` / exit 0; with one planted credential → **FAILED / exit 1** | `05_bare_checkout_ci_job.txt` |

## What each log proves

**`01_gate_report.txt`** — the sweep against real data. The one warning is genuine:
`model.drift` reports **7/32 features shifted (22%)**, below the 25% retrain trigger but worth
surfacing. `layer.reconciliation` reports **25/25** because it delegates to `src.reconcile` rather
than re-deriving the invariants (DECISIONS 0035). `security.secrets` reports **ok** on the tree.

**`02_gate_negatives.txt`** — the point of the phase. A gate that cannot fail is a green badge
attached to nothing:

```
gate --fail-on warning          -> VERDICT: FAILED   exit 1
freshness --now 2027-06-01      -> 169.8 days old     exit 1
freshness (live, 0.6d old)      -> PASS               exit 0
preflight (no warehouse)        -> 0/1 checks         exit 1
retrain (live drift 22%)        -> no_action          exit 0
```

**`05_bare_checkout_ci_job.txt`** — this log exists because the first CI run of the phase failed. The
`dataops-gates` job demanded `--fail-on warning` while the warehouse had a *genuine* 22% drift warning,
so it failed every push on a true signal; and `bronze.artefacts` called an absent bronze layer a
critical corruption. Both are now correct: absent data is `skipped` (never a pass), real drift is a
warning that only the retrain workflow acts on, and a planted credential still fails the job with no
warehouse present. The failing run is `49144929204`; the fix is this log.

**`03_status_and_deploy.txt`** — the deployment half. `status` shows the freshness verdict, the gate
verdict and both model aliases on one screen. The deployment contract asserts the eleven static
properties a container deploy depends on, and the same shell block asserts that `gate`, `preflight`
and `freshness` all exit 1 against a nonexistent warehouse — which is what the `dataops-gates` CI job
runs on every push.

## What is *not* proven here, deliberately

* **The Docker image has never been built in this environment** — there is no Docker daemon
  (`docker: not installed`, recorded in log 03). The Dockerfile and `docker-compose.yml` are
  validated by YAML parse and by the static deployment contract, nothing more. The README says so.
* **The GitHub schedules have not fired.** `pipeline.yml` (daily 04:15 UTC) and `retrain.yml`
  (Mondays 05:30 UTC) are committed and parsed; a cron trigger cannot be exercised from a branch.
  Their *steps* are exercised: every command they run was executed here, and the CLI exit codes
  those steps depend on are asserted in `tests/test_dataops.py`.
* **Streamlit Community Cloud is not deployed.** There is no cloud credential in this environment and
  no API call in `deploy.yml` that pretends to make one. What the workflow proves is that a deploy
  *would* serve: the warehouse is present, gold answers, the guard refuses writes, 33 KPI definitions
  load, the champion clears its floor, and the app renders headless.

## Test and lint state

```
ruff check .                                   All checks passed!
pytest -q -m "not lakehouse and not slow"      152 passed, 70 deselected
pytest -q                                      222 passed
```

`tests/test_dataops.py` (30 tests) covers verdict logic, `fail_on` in all three modes, `skipped ≠ ok`,
the freshness SLA (stale, fresh, no warehouse, truncated coverage, declared snapshot date), the
retrain decision on both sides of the trigger, the secret scan (catches a real assignment, ignores
placeholders/comments/`.env.example`/its own pattern list), and the workflow files themselves —
including that `retrain.yml` never merges and `pipeline.yml` never swallows a failing gate with
`|| true`.
