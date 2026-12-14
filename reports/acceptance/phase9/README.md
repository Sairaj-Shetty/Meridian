# Phase 9 acceptance evidence — semantic layer → dynamic KPI layer + capability matrix

Recorded on 2026-12-14 against the **real Phase-8 datasets** — `supermarket_sales.csv` (1,000 × 17)
and `telco_churn.csv` (7,043 × 21) — each uploaded, confirmed and published through the same service
the Streamlit page and CLI use. Every log is captured command output, except the reconciliation table
(`05`), which is a captured Python script run against the published warehouse. All workspaces were
built from scratch under `/tmp/p9ev`; no result was copied from an earlier run.

| # | scenario | command | result | log |
|---|---|---|---|---|
| 01 | **publish both Phase-8 datasets** (the inputs Phase 9 consumes) | `platform_core create/upload/confirm/publish` | sales v1 1,000 rows, churn v1 7,043 rows; quality 100.0 each | `01_datasets_published.txt` |
| 02 | **generate the KPI store and execute every KPI** | `platform_core kpi-generate` + `verify` | 41 KPIs across both datasets, 41/41 executed with rows and a row-count check | `02_kpi_generation.txt` |
| 03 | **capability matrix** with available/unavailable + reasons | `platform_core capabilities acme-retail` | 13/15 available; 2 unavailable, each naming the missing data | `03_capabilities.txt` |
| 04 | **crippled dataset** (date stripped) and **churn-only** | `platform_core kpi-generate` + `capabilities` on fresh workspaces | crippled: 20 KPIs, **zero** time-series; churn-only: 19 KPIs, zero time-series, **no margin KPI**, "margin unavailable: no cost or unit-cost column" | `04_crippled_and_churn.txt` |
| 05 | **generated KPIs reconcile with independent SQL** | hand-written SQL vs `src.kpi.run` on the same connection | 6/6 exact matches; 41/41 KPIs verify | `05_reconciliation.txt` |
| 06 | regression / lint / isolation | `ruff check` · `pytest -q` · `isolation` | **431 passed**, 2 skipped, ruff clean, isolation 9/9 | `06_verification.txt` |

## Exit criteria, measured

**KPI count > 0 and every KPI executes, for both datasets.** `supermarket_sales.csv` and
`telco_churn.csv` were published into `acme-retail`; `kpi-generate` emitted **41 definitions** in the
existing `metrics/kpi_definitions.yaml` schema (`id, name, version, unit, format, grain, source,
supports, definition, caveats, sql`). `verify` executed all 41 against the workspace's read-only
connection: **41/41 ok**, every one returning ≥ 1 row and passing its own `count(*)` source check
(`200` in the 20-KPI crippled workspace, `19` in churn-only). The independent-SQL reconciliation
(`05`) matches `sum(Total)=322,966.749`, `count(sales)=1,000`, margin `0.047619`, `sum(TotalCharges)
=16,056,168.70`, `avg(MonthlyCharges)=64.761692`, and the monthly counts 352 / 303 / 345 exactly.

**The capability matrix lists available and unavailable analytics with reasons.** For `acme-retail`:
13 of 15 capabilities available (with column witnesses, e.g. `Time series — date: sales.Date`);
2 unavailable, with no hand-waving:

- `Forecasting — forecasting unavailable: fewer than 6 months of history (3 months)`
- `Late-delivery prediction — late-delivery prediction unavailable: no promised-delivery date
  column; no actual-delivery date column`

**A dataset with no date column correctly loses every time-series KPI.** Stripping the `Date` column
from `supermarket_sales.csv` (1,000 rows, 16 columns) and republishing gave a **20-KPI** store with
**zero** time-series KPIs (`*_monthly` / `*_growth` absent), and the matrix reports
`Time series unavailable: no date column` and `Period-over-period growth unavailable: no date
column`. `telco_churn.csv` (no date, no cost) gives **19 KPIs**, no time-series KPI, **no margin
KPI**, and `Margin unavailable: no cost or unit-cost column`.

## What the generator refused to invent

- **No margin without cost.** `telco_churn.csv` has no cost column: the generator emits no margin
  KPI at all (asserted in `tests/test_semantic_kpi_gen.py`) and the matrix names the missing column.
- **No time series without a date.** Time-series KPIs are emitted only when a `role == date` column
  exists; every other generated KPI records "No date column: this KPI is not filtered by the date
  window" in its `caveats` rather than silently applying `{date_from}`.
- **No Olist relation.** Generated SQL reads only `main_gold."<dataset>"` for the workspace's own
  published datasets; the test suite asserts `fact_orders`, `dim_customer`, `dim_seller`,
  `main_silver`, `main_versions`, `bronze` never appear, and that every definition passes
  `_assert_safe_sql(..., allowed_relations=<published>)` **and** `sql_guard.validate` against the
  workspace's own `SchemaView`.
- **Revenue is disambiguated by name, not guessed.** Six `supermarket_sales.csv` columns share
  canonical `amount`. The headline measure is the line total (`Total`), ranked ahead of `Tax 5%` and
  `Gross income`; the margin ratio uses `Total` against `Cost of goods sold` (the initial build
  picked `Tax 5%` and produced a −19 margin — a test caught it, the ranking rule fixed it).
- **Charts follow the result's shape.** `platform_core.dashboard.spec_for` maps one scalar → card,
  `YYYY-MM` labels → time-series line, quantile labels → distribution bars, labelled multi-row →
  ranked bar, otherwise → table; an errored result → an "empty" spec showing the error, never a zero.

## A gap the generator surfaced in the shared guard

`genai.sql_guard._relations` treated every `exp.Table` as a workspace relation, so a KPI written with
a CTE (`WITH per_customer AS (...) SELECT ...`) was refused as an unknown table. The guard now
resolves CTE names defined in the same statement (they are not workspace tables and are excluded
from `GuardedQuery.tables`); the unknown-relation refusal is unchanged and covered by a test. In the
same pass, `src.kpi._assert_safe_sql` now matches a **double-quoted** relation name, so
`FROM "bronze_orders_raw"` can no longer bypass the allow-list.

## Tests added (23, in `tests/test_semantic_kpi_gen.py`)

| group | tests | covers |
|---|---|---|
| `kpi_gen` | 9 | schema parity with the Olist store; every KPI executes on both datasets; reconciliation vs hand SQL; no-margin-without-cost; safe-SQL + guard per definition; no Olist relations; quoting of spaced / `%` column names; stale-store detection; refusal with no published dataset; workspace-scoped store on a non-Olist schema |
| `capability` | 3 | available/unavailable + reasons; churn has no time series; the exact "no cost or unit-cost column" sentence |
| crippled / churn | 2 | date stripped → zero time-series KPIs; churn → zero time-series but >0 KPIs |
| `dashboard` | 2 | shape-driven spec choice; figure construction |
| guard + CLI + pages | 4 | quoted-relation bypass closed; CTE allowed by the guard; `kpi-generate` / `capabilities` / `verify` exit codes and JSON; curated Olist pages guarded against a company workspace |

Full suite: **431 passed, 2 skipped** (up from 405 / 2; the 2 skips are the POSIX-only Windows ACL
tests). `ruff check .` clean. `python -m platform_core isolation` → **9/9 PASS**.
