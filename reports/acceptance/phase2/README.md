# Phase 2 acceptance evidence (recorded runs)

Verbatim CLI output from a **clean-slate** run on 2026-12-13: empty lakehouse, fresh copy of
`dbt_project/`, real Olist CSVs in `data/raw`. Commands and exit codes are in each log's first line
context; the summary line at the end of every dbt log is the evidence.

| # | scenario | command | expected | result | log |
|---|---|---|---|---|---|
| 01 | build silver + gold from bronze | `python -m src.run_pipeline dbt` | every model and test green | **exit 0**, `PASS=111 WARN=0 ERROR=0` | `01_dbt_build.log` |
| 02 | rebuild immediately (incremental path) | same again | identical row counts, still green | **exit 0**, `PASS=111`, `fact_orders` 99,441 → 99,441 | `02_dbt_build_again.log` |
| 03 | full refresh (no incremental state) | `dbt --full-refresh` | reproduces the same star schema | **exit 0**, `PASS=111` | `03_dbt_full_refresh.log` |
| 04 | tests in isolation | `dbt test` | 85/85 | **exit 0**, `PASS=85` | `04_dbt_tests.log` |
| 05 | docs + data dictionary | `run_pipeline docs` | 9 relations, 43 lineage edges | **exit 0** | `05_docs.log` |

## `dbt build` node inventory (111 nodes)

| kind | count | what it proves |
|---|---:|---|
| models — staging views | 9 | bronze parses, types cast, no row added or lost |
| models — silver (int_* + silver_*) | 8 | dedupe, identity resolution, PII masking, conformance |
| models — gold dimensions | 7 | unique, non-null, FK-complete surrogate keys |
| models — gold facts | 2 | exact grain, incremental, GMV conserved |
| schema tests (dbt built-ins) | 74 | unique / not_null / accepted_values / relationships |
| custom SQL tests | 5 | money conservation, no double counting, 13 business rules, PII, grain docs |
| source tests | 6 | bronze natural keys are unique and not null |

## Reconciliation (every row accounted for)

The full table is committed as `reconciliation.md`. Summary:

* 9/9 bronze datasets unchanged from the source CSV;
* silver: 0 rows lost in enrichment and conforming; reviews 99,224 → 98,673, **exactly** the 551
  surplus rows from 547 multi-survey orders;
* gold: 99,441 orders, 112,650 lines, 96,096 people, 3,095 sellers, 32,951 products, 27 states;
* **GMV 13,591,643.70 BRL identical at all four layers.**

## The one failure that was caught (worth documenting)

The first version of the reconciliation code computed the expected reviewed-order count as
`bronze_rows - orders_with_duplicates` (99,224 − 547 = 98,677) instead of
`bronze_rows - surplus_rows` (99,224 − 551 = 98,673). The gate failed by **4 rows**, which surfaced
the real arithmetic: 547 orders carry 551 extra survey rows (four orders carry three reviews).
That is why reconciliation compares against the *documented transformation* rather than a tolerance
— a "within 1 %" check would have hidden the bug.

## Reproduce

```bash
MERIDIAN_RAW_SOURCE=manual python -m src.run_pipeline ingest
python -m src.run_pipeline dbt          # dbt build + layer reconciliation
python -m src.run_pipeline dbt          # again: proves incremental idempotency
python -m src.run_pipeline docs         # data dictionary + lineage
python -m pytest -q                     # 72 tests, including the dbt e2e on a scratch database
```
