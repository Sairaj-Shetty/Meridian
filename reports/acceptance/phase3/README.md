# Phase 3 acceptance evidence (recorded runs)

Verbatim output from runs on 2026-12-13 against the real Olist gold layer
(`data/lakehouse/meridian.duckdb`, 99,441 orders / 112,650 lines). Nothing here is hand-written: each
log is the captured stdout of the command named in it.

| # | scenario | command | expected | result | log |
|---|---|---|---|---|---|
| 01 | execute every KPI in the store | sweep script (see header of the log) | 33/33 green, no error card | **exit 0**, `33 passed, 0 failed, total 1.14 s` | `kpi_sweep.log` |
| 02 | render every page headless | `streamlit.testing.v1.AppTest` | no exception on any page, real values | **exit 0**, 5 pages, `failures: 0` | `apptest.log` |
| 03 | KPI acceptance tests | `pytest tests/test_kpis.py -q` | all green | **49 passed** (16 of them without any data — the fast CI job runs those) | `tests_and_lint.log` |
| 04 | full suite (no regression in Phases 1–2) | `pytest -q` | all green | **121 passed** | `tests_and_lint.log` |
| 05 | lint | `ruff check .` | clean | **All checks passed!** | `tests_and_lint.log` |

## What each log proves

**`kpi_sweep.log`** — every one of the 33 KPI definitions executes against `main_gold` with the default
window (2016-09-01 → 2018-08-31, complete months). The table lists KPI id, definition version, grain,
row count, latency and the first row of the result, so a reviewer can check the number *and* the shape.
It also records the two behaviours that are easy to get wrong:

* **dropped filters are reported** — a seller filter on `gmv` (order grain) returns
  `dropped=['sellers']` rather than an error or a wrong number; the same filter on
  `seller_performance` (line grain) is applied and returns 85 rows.
* **region shares partition the total exactly** — the five regional GMVs sum to
  R$ 13,591,498.70, delta `+0.000000` versus the unfiltered KPI.

**`apptest.log`** — Streamlit's own test harness renders the landing page and all four dashboards in a
script runner against the real lakehouse. Each page reports zero exceptions, zero `st.error` calls,
and the metric values it actually displayed (e.g. Executive: GMV `R$ 13,591,499`, on-time `91.89%`,
NPS proxy `+62.40%`). The catalogue page's **Run all KPIs** button is clicked inside the harness and
reports `passed=33 / 33`, slowest KPI `248 ms`, total `1.08 s` — the acceptance criterion for the KPI
catalogue page, executed rather than asserted.

**`tests_and_lint.log`** — the automated gates. The `-m "not lakehouse"` line is what the fast CI job
executes before any data is downloaded: 16 store-structure and SQL-safety tests prove the KPI file
itself is well-formed and cannot write, without needing a lakehouse. `tests/test_kpis.py` (49 tests) covers store structure,
SQL safety, execution, reconciliation to the gold facts, filter semantics, catalogue integrity and the
four pages. The full suite (121 tests) proves Phase 3 did not regress Phases 1–2. Ruff is clean.

## Notes a reviewer should read

* The KPI window total (R$ 13,591,498.70) is **not** the full-history total (R$ 13,591,643.70), and
  the window counts 99,420 orders against 99,441 in full history. Both differences are the same
  boundary: bounds are half-open and `date_to` is the day *after* the last complete month, so the 21
  orders booked on/after 2018-08-31 are tail. Two tests pin this —
  `test_kpi_window_is_a_subset_of_full_history_and_the_gap_is_explained` (value) and
  `test_window_boundary_is_the_first_day_after_the_last_complete_month` (count).
* Line-grain region views differ from order-grain region views by ≤0.07 %: 49 source lines carry a
  `customer_state` that differs from their order's. This is a documented source quirk
  (DECISIONS 0025), pinned by a test rather than smoothed away.
* Percent KPIs are stored as 0..1 ratios; `test_share_kpis_are_ratios_not_percentages` fails the build
  if any definition returns a 0..100 value (DECISIONS 0026).
