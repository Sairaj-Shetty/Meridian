# Phase 8 acceptance evidence — data onboarding

Recorded on 2026-12-14 against **real datasets**: supermarket sales (1,000 rows) and telco churn
(7,043 rows) for the end-to-end run, the real three-sheet Excel workbook for intake, and a real
related pair (airport traffic + AA flight paths) for relationship detection. Every log is captured
command output.

| # | scenario | command | result | log |
|---|---|---|---|---|
| 01 | **two unrelated real datasets onboarded end to end**, incl. a replacement that becomes v2 while v1 stays queryable | `platform_core create/upload/confirm/publish/history` | sales v2 500 rows live, v1 1,000 rows still queryable; churn v1 7,043 rows | `01_end_to_end.txt` |
| 02 | **quality score arithmetic reproducible** from the stored report | recompute `100 × Σ(w·s)` from `catalogue.json` | sales 100.0, churn 100.0, both reproduced exactly | `02_quality_arithmetic.txt` |
| 03 | **messy dataset** — quality 82.3 repro, PII detected, guard refuses PII via `SELECT` and `SELECT *` | `upload` + `open_session` + `sql_guard.validate` | 82.3 B reproduced; `email` blocked; aggregates allowed | `03_messy_and_pii.txt` |
| 04 | regression / lint / isolation / gates | `pytest -q` · `ruff check` · `isolation` · `dataops gate` | **381 passed**, ruff clean, isolation 9/9, gate WARNING 0 critical | `04_verification.txt` |

## Exit criteria, measured

**Two unrelated real datasets onboarded end to end.** `supermarket_sales.csv` (1,000 × 17) and
`telco_churn.csv` (7,043 × 21) were uploaded through the same service the Streamlit page and CLI use,
profiled, inferred, confirmed, and published to typed version tables + gold views. No dataset was
invented for the acceptance run.

**Quality score arithmetic reproducible from the report.** The stored breakdown carries each
component's weight, its score, and the counts behind it. Recomputing `100 × Σ(weight × score)`
from `catalogue.json` reproduces the stored score to the reported precision — on the clean datasets
(it is 100.0) and on the messy one (82.3), where completeness 0.7333 / validity 0.9545 /
uniqueness 0.8000 / structure 0.8333 gives 100 × 0.8230 = 82.30.

**Version history survives a replacement.** A 500-row file with an extra `Region` column replaced
the 1,000-row v1: publishing created `main_versions."sales__v2"`, repointed `main_gold."sales"` to
it, reported `added_columns = ['Region']`, and left `sales__v1` in place — still 1,000 rows and
still without `Region`.

## Safety behaviours exercised (not just described)

| behaviour | evidence |
|---|---|
| publish refused until critical mappings are confirmed | `publish` exits 2 with "confirm"; the dataset stays `draft` |
| every mutation audited | `dataset.draft`, `dataset.confirm`, `dataset.confirm_key`, `dataset.publish`; no row data in the log |
| bad uploads refused, quarantined | wrong-type/binary/zip-bomb/oversize refused; raw copy addressed by SHA-256 |
| PII blocked through the query boundary | `SELECT email` and `SELECT *` refused with `code=pii`; `count(*)` and typed aggregates allowed |
| workspace isolation still holds after publish | two published workspaces; alpha's warehouse has no beta table |
| Excel multi-sheet intake | `supermarket_sales.xlsx` → January (16 cols) / February (17) / March (17), kept distinct |

## A false positive that a test had to catch

Relationship detection initially linked `gender` → `Gender` across the two *unrelated* real datasets
(a 100% overlap of two values). A categorical is not a key. The parent side now has to be
near-unique; the rule suppressed that hit and kept all six real airport/flight relationships
(`flights.airport1→airports.iata`, etc., overlap 0.91, many-to-one).

## Tests added (62)

| file | tests | covers |
|---|---|---|
| `tests/test_onboarding_core.py` | 35 | intake safety, profiling, PII positives **and** negatives, quality maths, role/key inference, relationship detection + non-detection |
| `tests/test_onboarding_publish.py` | 14 | upload→confirm→publish, idempotence, v2 replacement with v1 intact, audit trail, removal, PII guard, isolation post-publish |
| `tests/test_onboarding_cli.py` | 8 | CLI exit codes and JSON, relationships across two real files, the three onboarding gates (skipped vs ok vs flagged) |
| `tests/test_auth.py` + `tests/test_genai.py` | +2 | the two Phase 8 security fixes: demo role scoping, `SELECT *` no longer bypassing the PII block-list |

Full suite: **381 passed** (up from 321). `python -m platform_core isolation` → **9/9 PASS**.
`dataops gate` → **WARNING — 0 critical, 1 warning, 10 ok, 1 skipped** (the onboarding gate is
`skipped` on a machine with no uploads, and skipped is never a pass).
