# Meridian — Architecture Decision Records

Every non-obvious choice is written down *before* the code lands, with the option that lost and why.
Statuses: **Accepted** (in force), **Superseded** (replaced by a later ADR), **Draft** (decided, not
yet implemented — the phase is named).

| # | Decision | Status | Phase |
|---|---|---|---|
| 0001 | Lakehouse layout: local Parquet lake + DuckDB, dbt for ELT | Accepted | 1 |
| 0002 | Contracts are strict, schema drift is a breaking change | Accepted | 1 |
| 0003 | Raw files are immutable and hashed; two checksums per dataset | Accepted | 1 |
| 0004 | Changed source bytes require an explicit accepted refresh | Accepted | 1 |
| 0005 | Bronze is landed as-is: everything stays a string | Accepted | 1 |
| 0006 | Idempotency by content hash + manifest upsert, not by "delete and reload" | Accepted | 1 |
| 0007 | `pipeline_runs` is written to DuckDB first, Supabase best-effort | Accepted | 1 |
| 0008 | `review_id` is not a key; `(review_id, order_id)` is | Accepted (silver dedupe) | 2 |
| 0009 | PII: zip prefixes are masked to state/region level from silver onwards | Draft | 2 |
| 0010 | Customer identity resolution (MDM-lite) on `customer_unique_id` | Draft | 2 |
| 0011 | Star schema grain: `fact_order_items` = order line, `fact_orders` = order header | Draft | 2 |
| 0012 | KPI definitions live in `metrics/kpi_definitions.yaml`, never in app code | Draft | 3 |
| 0013 | ML features are built by dbt in gold, never recomputed in Python | Draft | 4 |
| 0014 | Model promotion requires a ≥1 % PR-AUC improvement over the registered model | Draft | 4 |
| 0015 | GenAI SQL execution: read-only connection, SELECT-only AST, row cap, timeout, full log | Draft | 5 |
| 0016 | LLM is optional: rule-based NL→SQL fallback is a first-class code path | Draft | 5 |
| 0017 | dbt-duckdb pinned to the 1.7 LTS line | Accepted | 1 |

---

## 0001 — Lakehouse layout: local Parquet lake + DuckDB, dbt for ELT

**Status:** Accepted (Phase 1)

**Context.** The brief asks for a medallion lakehouse (bronze/silver/gold) with SQL transformations
managed by dbt, runnable by a reviewer on a laptop and in CI, with no cloud account.

**Options.**

1. *Postgres + dbt-postgres*: closest to "enterprise", but needs a server, credentials, and a
   separate kind of compute from the Python jobs. Local Docker only.
2. *DuckDB in-process + Parquet files*: zero-ops, single file, reads Parquet natively, dbt-duckdb
   supports models/tests/docs exactly like the warehouse adapters.
3. *PySpark/Delta*: realistic at very large scale, but the Olist dataset is ~120 MB — Spark would
   add minutes of overhead per run and a JVM.

**Decision.** Option 2. Bronze = Parquet files under `data/lakehouse/bronze/`; the analytical store
is `data/lakehouse/meridian.duckdb`; dbt-duckdb owns silver and gold. Everything a reviewer runs is
`python -m src.run_pipeline …` and `dbt build`.

**Consequences.** The whole platform is reproducible offline and costs nothing to run; a cloud
warehouse swap (Snowflake/BigQuery/Synapse) is a profile change plus SQL dialect review, which is
documented in `docs/cloud_mapping.md` (Phase 5). DuckDB is single-writer: concurrent pipeline runs
are not supported, so CI is serialised per branch (`concurrency:` in `ci.yml`).

---

## 0002 — Contracts are strict, schema drift is a breaking change

**Status:** Accepted (Phase 1)

**Context.** Source CSVs are external. A column rename, a new column or a reordered header must
never be silently absorbed into the lake, because downstream SQL would quietly return wrong numbers.

**Options.** (a) lenient — take what arrives, log a warning; (b) strict — reject the file and fail
the run; (c) auto-map by name and cast.

**Decision.** (b). `src/contracts.py` declares a pandera schema per dataset with `strict=True`:
unexpected columns, missing columns, bad values and duplicate keys all fail. The file is not landed,
the dataset is recorded as `failed` in `pipeline_runs`, and the CLI exits 1.

**Consequences.** Adding a column to the source requires a contract PR (schema change + docs +
`DECISIONS` note) before ingestion resumes — the same ceremony an enterprise data contract imposes.
This is deliberate and is the "schema change policy" in the README failure story.

---

## 0003 — Raw files are immutable and hashed; two checksums per dataset

**Status:** Accepted (Phase 1)

**Context.** Idempotency and lineage both need a stable identity for "the bytes we accepted".

**Options.** (a) hash only the CSV; (b) hash only the Parquet; (c) hash both.

**Decision.** (c), because they are different artefacts:

* `data/raw/<file>.csv.sha256` and `ingest_manifest.sha256` = digest of the **accepted source**;
* `data/lakehouse/bronze/<dataset>.parquet.sha256` = digest of the **written artefact**.

The first proves "this is the file we validated"; the second proves "the lakehouse has not rotted".
`quality.run_checks` asserts `manifest == source sidecar` **and** `artefact == artefact sidecar`.

**Consequences.** Corruption in either layer is detectable and actionable (the message names the file
and both digests). Cost: one extra file read per dataset per run (~1.5 M rows, 9 files, < 3 s).

---

## 0004 — Changed source bytes require an explicit accepted refresh

**Status:** Accepted (Phase 1) · supersedes the first implementation, which refused changed bytes
with no way forward.

**Context.** Found while running the acceptance scenarios: with only a checksum, a *legitimate*
upstream refresh and a *corrupted* file look identical, so the pipeline could never ingest a new
month of data without hand-editing sidecars.

**Options.** (a) always trust the new bytes (corruption becomes invisible); (b) always refuse
(refresh impossible); (c) refuse by default, allow an explicit, logged override.

**Decision.** (c). `--accept-changed-source` (also implied by `--force-refresh`) declares "these new
bytes are expected". Even then:

1. the new digest is computed but **not** written until validation passes (a failed refresh cannot
   poison the sidecar — regression-tested by `test_rejected_refresh_does_not_advance_the_checksum`);
2. the volume guard still applies (a 60 % row drop is refused);
3. the contract still applies (schema drift is refused);
4. `pipeline_runs.notes` records `source bytes changed and were accepted explicitly`.

**Consequences.** Operators get loud failures by default and a single documented lever for refreshes.
A refresh is always visible in the run ledger.

---

## 0005 — Bronze is landed as-is: everything stays a string

**Status:** Accepted (Phase 1)

**Context.** Olist CSVs mix messy representations (`""` for null, unquoted commas inside review
text, `14409` zip prefixes that pandas would like to make float).

**Options.** (a) let pandas infer types at ingest; (b) read everything as `str` with
`keep_default_na=False` and type it in silver.

**Decision.** (b). Bronze is a faithful copy: same values, same order, plus an `_ingest_metadata`
struct. Types, trimming, masking and de-duplication happen in dbt silver models where they are
tested and documented.

**Consequences.** Bronze→silver is where every type decision is visible in SQL and covered by dbt
tests. Cost: silver must cast explicitly (done in Phase 2), and `""` is preserved instead of being
turned into `NULL` early — which is what the PII policy needs to reason about.

---

## 0006 — Idempotency by content hash + manifest upsert, not "delete and reload"

**Status:** Accepted (Phase 1)

**Context.** The brief requires: run ingestion twice, the second run is a no-op.

**Options.** (a) truncate and reload every run (idempotent but wasteful and destroys lineage);
(b) compare hashes and skip (idempotent *and* incremental); (c) `MERGE` row-by-row.

**Decision.** (b). A dataset is skipped when **all** hold: manifest digest == source digest, the
bronze artefact exists, and the artefact's sidecar matches its bytes. `ingest_manifest` is keyed by
dataset and upserted; `pipeline_runs` is an append-only ledger (that is *not* duplication — it is the
audit trail). Writes are atomic (`*.tmp` → `replace`), so a crash never leaves a half-written file.

**Consequences.** Re-runs are cheap (9 no-op datasets in ~0.3 s) and auditable. Not yet incremental
by *row*: Olist is a static snapshot with no `updated_at`, so the watermark design is deferred to
Phase 2 (`fact_*` incremental models) where the timestamps exist. Phase 1 is idempotent by file.

---

## 0007 — `pipeline_runs` is written to DuckDB first, Supabase best-effort

**Status:** Accepted (Phase 1)

**Context.** The DataOps schema lives in Supabase/Postgres, but CI and reviewers often have no
credentials, and a metadata outage must never stop a data load.

**Options.** (a) Supabase as the only ledger (blocks offline runs); (b) DuckDB only (no central
observability); (c) DuckDB authoritative + mirrored to Supabase when configured.

**Decision.** (c). `src/db.py` writes the row locally and posts it to PostgREST afterwards; any
network/auth failure logs a warning and returns `False`. The schema is identical in both places
(`supabase/schema.sql` and `PIPELINE_RUNS_DDL`), so the observability page can read either.

**Consequences.** Offline-first, no secrets needed to run the pipeline. Supabase rows can lag or be
missing if the network is down; the local ledger is the source of truth for reconciliation reports.

---

## 0008 — `review_id` is not a key; `(review_id, order_id)` is

**Status:** Accepted for the contract; silver de-duplication lands in Phase 2

**Context.** The EDA found **814 duplicated `review_id` values** in 99,224 review rows. A naive
`unique(review_id)` test would either fail forever or force dropping real reviews.

**Decision.** The raw contract asserts uniqueness on `(review_id, order_id)`. Silver keeps one row
per `(review_id, order_id)` pair, choosing the latest `review_answer_timestamp` deterministically.
The duplicate count is reported in `reconciliation.md` so the messiness stays visible.

**Consequences.** Review counts in gold trace back to distinct survey responses per order, not to a
technically-unique id that the source does not actually guarantee.

---

## 0009 — PII: zip prefixes are masked to state/region level from silver onwards

**Status:** Draft (Phase 2)

**Context.** The brief requires `customer_zip_code_prefix` to be masked to region level in every
silver+ output, while geo analytics still need to work.

**Proposed decision.** Silver stores `geo_region` (Brazilian macro-region derived from the UF) and
never the raw 5-digit prefix. `dim_geography` is keyed on `(state, region)` with centroid
coordinates aggregated from the geolocation file (median lat/lng per prefix, computed **before** the
prefix is dropped, never exposed). Model features use region-level aggregates, so no per-customer
location is learnable. Bronze keeps the raw prefix (it is the immutable landing zone) and access is
documented in the governance page.

**Open question to close in Phase 2.** Whether seller zips follow the same rule (sellers are
businesses; the brief only names customers). Default: same treatment, for symmetry, unless it breaks
a seller-concentration KPI.

---

## 0010 — Customer identity resolution (MDM-lite) on `customer_unique_id`

**Status:** Draft (Phase 2)

**Context.** `customer_id` is *per order* (99,441 values) while `customer_unique_id` identifies the
person (96,096 values). Repeat-purchase and RFM metrics need the person.

**Proposed decision.** `dim_customer` is keyed on a stable surrogate `customer_key` derived from
`customer_unique_id` (deterministic hash → reproducible across rebuilds), with `customer_unique_id`
kept as the natural key and the *first observed* city/state as the attribute. Collisions are
impossible in practice (md5 of a 32-hex id) and the mapping is tested (`unique`, `not_null`,
`relationships` to `fact_*`).

---

## 0011 — Star schema grain: `fact_order_items` = order line, `fact_orders` = order header

**Status:** Draft (Phase 2)

**Context.** Mixing line-level revenue with header-level timestamps is the classic double-counting
bug. Delivery SLA and GMV must not be computed from the same fact at the same grain.

**Proposed decision.** Two facts, documented grains:

* `fact_order_items` — one row per `(order_id, order_item_id)`; measures: price, freight, quantity=1;
* `fact_orders` — one row per `order_id`; measures: payment value, review score, delivery durations,
  late flag, plus `item_count`/`item_value` as **degenerate aggregates** computed upstream.

Every KPI names the fact it reads from. dbt tests assert `sum(fact_order_items.price)` reconciles to
`fact_orders.item_value` within tolerance, and that `fact_orders` has exactly one row per order.

---

## 0012 — KPI definitions live in `metrics/kpi_definitions.yaml`, never in app code

**Status:** Draft (Phase 3)

**Proposed decision.** Each KPI is a YAML record: `name`, `version`, `description`, `grain`,
`formula` (human), `sql` (single statement, parameterised by date/state/category), `unit`,
`owner`, `caveats`. The Streamlit pages *only* render the result of a KPI id, so every number on a
dashboard can be traced to one SQL statement. A test asserts every KPI id used by the app exists in
the file and that its SQL runs and returns one row.

---

## 0013 — ML features are built by dbt in gold, never recomputed in Python

**Status:** Draft (Phase 4)

**Proposed decision.** `gold.ml_delivery_features` and `gold.ml_churn_features` are dbt models with
`is_train`/`scoring_date` columns. `ml/features.py` only *reads* them. This removes training/serving
skew by construction: there is exactly one definition of every feature, and the drift report compares
the training window against the scoring window from the same model.

---

## 0014 — Model promotion requires a ≥ 1 % PR-AUC improvement over the registered model

**Status:** Draft (Phase 4)

**Proposed decision.** `retrain.yml` trains, evaluates, and compares against the current registered
`champion` version in MLflow. A candidate is registered *only* if PR-AUC improves by ≥ 1 % absolute;
otherwise the run is logged with `registered=false` and the champion stays. Evaluation slices
(per-region, per-category) are stored with the model card so a promotion that helps the average but
harms a region is visible in the bias audit.

---

## 0015 — GenAI SQL execution guardrails

**Status:** Draft (Phase 5)

**Proposed decision.** Five independent layers, because prompting is not a security control:
(1) DuckDB opened `read_only=True`; (2) SQL parsed and the statement must be a single `SELECT`
(no `INSERT/UPDATE/DELETE/COPY/ATTACH/PRAGMA/CALL` anywhere in the AST); (3) `LIMIT` enforced to
`MERIDIAN_ROW_CAP=500` by rewriting the query; (4) statement timeout; (5) every question, generated
SQL, execution flag and error written to `sql_queries` (DuckDB + Supabase mirror).

**Consequences.** The guardrail tests (`tests/test_guardrails.py`, Phase 5) run the parser against an
attack corpus and must reject every non-read statement *and* every attempt to escape one.

---

## 0016 — LLM is optional: the rule-based NL→SQL engine is a first-class path

**Status:** Draft (Phase 5)

**Proposed decision.** `genai/nl2sql.py` exposes one interface with two implementations: `LlmPlanner`
(Gemini/Ollama) and `TemplatePlanner` (intent matching over the KPI/table registry). The no-key path
is tested in CI with `GEMINI_API_KEY` unset, so "Ask Meridian" is never a dead page — it answers the
30 eval questions with a lower but honest accuracy, reported separately in `genai_eval.md`.

---

## 0017 — dbt-duckdb pinned to the 1.7 LTS line

**Status:** Accepted (Phase 1)

**Context.** `dbt-duckdb>=1.8` resolves `dbt-core-experimental-parser`, whose wheel is downloaded
from GitHub releases during install; in locked-down CI images that download fails with
`TLS/SSL connection has been closed` and installation aborts.

**Decision.** Pin `dbt-core==1.7.20` + `dbt-duckdb==1.7.3`. Models, tests, docs and the DuckDB
adapter API used by Meridian are identical.

**Consequences.** No newest-adapter features (some 1.8+ macros) — acceptable here. Documented so a
future upgrade is a conscious decision, not an accident.
