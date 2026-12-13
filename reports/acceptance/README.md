# Phase 1 acceptance evidence (recorded runs)

These logs are the **actual output** of the acceptance scenarios, captured on 2026-12-13 against the
real Olist CSVs (one scratch lakehouse, `MERIDIAN_DATA_DIR=/tmp/meridian_acceptance`). Nothing here
is illustrative: each file is a verbatim CLI log.

| # | scenario | command | expected | result | log |
|---|---|---|---|---|---|
| 01 | first ingestion, empty lakehouse | `run_pipeline ingest --run-id acc-01` | 9 datasets landed, all contracts pass | **exit 0**, 1,550,922 rows landed, 0 failed | `01_first_ingest.log` |
| 02 | **identical second run (idempotency)** | `run_pipeline ingest --run-id acc-02` | every dataset `unchanged`, 0 rows written | **exit 0**, 9/9 unchanged, `rows_out=0` | `02_rerun_noop.log` |
| 03 | **corrupted file (1 byte flipped)** | flip a byte in `olist_orders_dataset.csv`, then `ingest --run-id acc-03` | loud `ChecksumMismatchError`, run failed, bronze untouched | **exit 1**, `FAILED orders: checksum mismatch ... recorded=8df58ef3d2d7... actual=94ce63319e76...`; all 9 bronze artefacts verified unchanged (`digests_before_corruption.txt`) | `03_corrupted_fails.log` |
| 04 | recovery: restore pristine file | `ingest --run-id acc-04` | clean run again | **exit 0**, 9/9 unchanged | `04_recovered.log` |
| 05 | truncated file (60 % of rows removed) **with** an accepted refresh | `ingest --accept-changed-source --datasets customers` | volume guard refuses | **exit 1**, `volume guard tripped — 39,999 rows now vs 99,441 last run (40.2% < 90%)` | `05_truncated_guard.log` |
| 06 | schema drift (column renamed) **with** an accepted refresh | `ingest --accept-changed-source --datasets sellers` | contract/schema rejects | **exit 1**, `schema drift. expected [... 'seller_city' ...] got [... 'seller_town' ...]` | `06_schema_drift.log` |
| 07 | back to a clean state | `ingest --run-id acc-07` | no-op, all green | **exit 0** | `07_final_clean.log` |

## What the `pipeline_runs` ledger shows for these runs

```
 run_id   stages  rows_out  failed_checks  statuses
 acc-01        9 1550922.0              0  success
 acc-02        9       0.0              0  success          <- idempotent no-op
 acc-03        9       0.0              1  success,failed   <- corruption caught, artefact intact
 acc-04        9       0.0              0  success
 acc-05        1       0.0              1  failed           <- volume guard
 acc-05b       1       0.0              0  success
 acc-06        1       0.0              1  failed           <- contract/schema gate
 acc-07        9       0.0              0  success
```

Reproduce locally (data must be in `data/raw`):

```bash
python -m src.run_pipeline ingest --run-id demo-1      # lands bronze
python -m src.run_pipeline ingest --run-id demo-2      # no-op (proves idempotency)
python -m src.run_pipeline status                      # shows both runs + manifest
python -m src.run_pipeline validate                    # contracts + bronze QA, exit 1 on failure
```

The same behaviours are locked in by `tests/test_idempotency.py` (11 tests), including:

* `test_second_ingestion_is_a_noop` — second run reports 9/9 unchanged and leaves byte-identical parquet;
* `test_corrupted_file_fails_loudly` — byte flip raises `ChecksumMismatchError`, artefact digest unchanged;
* `test_rejected_refresh_does_not_advance_the_checksum` — a failed refresh cannot poison the sidecar;
* `test_truncated_file_still_guarded_after_acceptance` — 60 % row loss trips the volume guard.

Full suite: **53 passed** (`pytest -q`), `ruff check .` clean, `ruff` also runs in CI.

## How the checksums work (answering the obvious question)

Two different byte streams are hashed independently, because they are different artefacts:

* `data/raw/<file>.csv.sha256` — the digest of the **accepted source bytes**. `ingest_manifest.sha256`
  records the same value: *what we accepted*.
* `data/lakehouse/bronze/<dataset>.parquet.sha256` — the digest of the **written artefact**, so
  corruption of the lakehouse itself is detectable (`quality.run_checks` → `manifest_consistency`).

A source whose bytes differ from the accepted digest is refused, because bytes changing out of band
is indistinguishable from corruption. A genuine upstream refresh is declared explicitly with
`--accept-changed-source`; the run is logged as `source bytes changed and were accepted explicitly`,
the new digest only advances **after** the contract and volume gates pass, and any failure leaves the
previous accepted checksum in place. See `DECISIONS.md` 0004.
