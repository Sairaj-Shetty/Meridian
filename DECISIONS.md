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
| 0008 | `review_id` is not a key; `(review_id, order_id)` is | **Accepted — implemented** | 2 |
| 0009 | PII: zip prefixes are masked to state/region level from silver onwards | **Accepted — implemented** | 2 |
| 0010 | Customer identity resolution (MDM-lite) on `customer_unique_id` | **Accepted — implemented** | 2 |
| 0011 | Star schema grain: `fact_order_items` = order line, `fact_orders` = order header | **Accepted — implemented** | 2 |
| 0012 | KPI definitions live in `metrics/kpi_definitions.yaml`, never in app code | **Accepted — implemented** | 3 |
| 0013 | ML features are built by dbt in gold, never recomputed in Python | **Accepted — implemented** | 4 |
| 0014 | Model promotion requires a ≥1 % PR-AUC improvement over the registered model | **Accepted — implemented** | 4 |
| 0015 | GenAI SQL execution: read-only connection, SELECT-only AST, row cap, timeout, full log | Draft | 5 |
| 0016 | LLM is optional: rule-based NL→SQL fallback is a first-class code path | Draft | 5 |
| 0017 | dbt-duckdb pinned to the 1.7 LTS line | Accepted | 1 |
| 0018 | Reporting window: months outside 2016-09 .. 2018-08 are flagged, not dropped | Accepted | 2 |
| 0019 | Geography is keyed on state, not zip | Accepted — implemented | 2 |
| 0020 | Source anomalies are flagged and bounded by tests, never deleted | Accepted — implemented | 2 |
| 0021 | dbt-duckdb needs a custom `alter_relation_comment` for `persist_docs` | Accepted | 2 |
| 0022 | Every quality gate must be proven able to fail | Accepted | 2 |
| 0023 | dbt runs single-threaded on DuckDB | Accepted | 2 |
| 0024 | Incremental facts use a purchase-date watermark, not `updated_at` | Accepted — implemented | 2 |
| 0025 | Every KPI declares its grain and its supported filters; unsupported filters are dropped *and reported* | Accepted — implemented | 3 |
| 0026 | Percent KPIs store 0..1 ratios; the formatter is the only place that multiplies by 100 | Accepted — implemented | 3 |
| 0027 | BI page structure: four pages, no aggregation SQL outside the KPI layer, AppTest in CI | Accepted — implemented | 3 |
| 0028 | Point-in-time features and a leakage guard, not a comment | Accepted — implemented | 4 |
| 0029 | Select on validation at a capacity, score test once | Accepted — implemented | 4 |
| 0030 | Two models, one of them honestly undeliverable | Accepted — implemented | 4 |
| 0031 | Generated SQL is parsed, not regex-checked, and the guard is total | Accepted — implemented | 5 |
| 0032 | The offline provider is the eval baseline; LLM quality is not claimed unmeasured | Accepted — implemented | 5 |
| 0033 | Business identifiers are queryable, person identifiers are not | Accepted — implemented | 5 |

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

**Status:** Accepted — implemented in `models/silver/int_reviews_deduplicated.sql`

**Context.** The profile found **814 duplicated `review_id` values** across 99,224 rows, 547 orders
carrying more than one survey, and 789 review ids appearing on more than one order.

**Decision.** The raw contract asserts uniqueness on `(review_id, order_id)`. Silver keeps exactly
one survey **per order**, choosing the one answered last
(`review_answer_ts DESC, review_creation_ts DESC, review_id DESC` for determinism). No bronze row is
deleted; the intermediate is a view.

**Result.** 99,224 survey rows → 98,673 reviewed orders, i.e. **551 surplus rows removed from 547
orders**. The reconciliation report asserts that arithmetic exactly — an earlier version of the
check subtracted the *number of orders* (547) instead of the *surplus rows* (551) and was caught by
the reconciliation gate, not by a dashboard.

---

## 0009 — PII: zip prefixes are masked to state/region level from silver onwards

**Status:** Accepted — implemented; enforced by the `assert_pii_not_leaked` dbt test

**Context.** `customer_zip_code_prefix` is the only pseudo-identifier in the dataset. The brief
requires region-level masking in every silver+ output, while geo analysis must still work.

**Decision.**
* **Bronze** keeps the prefix (immutable landing zone).
* `int_geolocation_by_zip` is the single consumer: it collapses 1.0 M samples into 19,010 validated
  prefix centroids and is the only silver relation allowed to hold the prefix.
* `silver_customers`, `dim_customer`, `dim_geography` and the gold facts expose only **UF +
  macro-region** (plus a benign `geo_zip_known` boolean and a count of prefixes per state).
* **Sellers keep their city** (`dim_seller.seller_city`): they are companies, and city is genuinely
  used for logistics analysis. The asymmetry is deliberate and documented — the test allows it
  explicitly rather than by omission.
* `assert_pii_not_leaked` reads `information_schema.columns`, so a *new* model that forgets the
  policy fails CI even if no row-level assertion would notice.

**Result.** 42 out-of-bbox geolocation rows and 8 prefixes claiming two UFs are excluded from the
centroids; 27 states survive with populated coordinates.

---

## 0010 — Customer identity resolution (MDM-lite) on `customer_unique_id`

**Status:** Accepted — implemented in `models/silver/silver_customers.sql`

**Decision.** One row per person (`customer_unique_id`, 96,096 values from 99,441 per-order ids).
`customer_key = substr(md5(customer_unique_id), 1, 16)` — a deterministic surrogate, so a full
refresh never renumbers a customer and facts/dims stay joinable across rebuilds. The address is the
most recently observed one (`purchase_ts DESC`), which is explainable to a business user as "where
we last shipped". `lifetime_orders` is computed from the customer's distinct orders.

**Result.** 2,997 repeat customers (3.1 % of people), average 1.035 orders per person.

---

## 0011 — Star schema grain: `fact_order_items` = order line, `fact_orders` = order header

**Status:** Accepted — implemented; grain stated in each model's dbt description and DuckDB comment

**Decision.**
* `fact_order_items` — one row per `(order_id, order_item_id)`, 112,650 rows. The **only** relation
  where line-level revenue may be summed.
* `fact_orders` — one row per `order_id`, 99,441 rows. Item and freight values are **rolled up
  upstream** in a CTE, never by joining the line fact (which would fan out).
* `dim_customer`, `dim_seller`, `dim_product`, `dim_date`, `dim_geography`, plus two conformed
  mini-dims (`dim_payment_type`, `dim_order_status`) so dashboards never hardcode status strings.

**Enforcement.** `assert_item_value_reconciles` (order rollup == line sum, to the cent),
`assert_no_double_counting_by_order` (no duplicate order lines, no phantom item counts), and the
`relationships` tests on every foreign key.

**Result.** GMV is identical at every layer: bronze 13,591,643.70 → silver 13,591,643.70 →
`fact_order_items` 13,591,643.70 → `fact_orders` rollup 13,591,643.70 BRL.

---

## 0018 — Reporting window: months outside 2016-09 .. 2018-08 are flagged, not dropped

**Status:** Accepted — implemented in `models/gold/dim_date.sql`

**Context.** The EDA showed the source is truncated: 2017-11 peaks at 7,544 orders while 2018-10 has
4. Naive month-over-month charts therefore show a 99.9 % "collapse" that never happened.

**Options.** (a) filter the tail out of the fact tables (loses data, hides the problem);
(b) leave it to each dashboard to remember (drifts); (c) carry an explicit flag.

**Decision.** (c). `dim_date.is_complete_month` is false for 2016-08 and earlier and for 2018-09
onwards; the fact keeps every order. Trend KPIs filter on the flag and state the window in their
definition. `test_month_completeness_flag_matches_the_truncation_finding` pins it to 24 complete
months.

---

## 0019 — Geography is keyed on state, not zip

**Status:** Accepted — implemented (`dim_geography`)

**Decision.** One row per UF (27), with a population-weighted centroid, a customer/seller count, a
market-size band, and the macro-region. Zip-level joins are impossible by design (PII), so the
company's drill-down is region → state, which is also how its operations are actually organised.

---

## 0020 — Source anomalies are flagged and bounded by tests, never deleted

**Status:** Accepted — implemented (`fact_orders.flag_*`) 

**Context.** 166 orders have a carrier timestamp *before* the purchase, 8 are marked delivered
without a delivery timestamp, and 61 were delivered before approval.

**Options.** (a) delete the rows; (b) silently correct them; (c) keep them, flag them, and assert
they do not grow.

**Decision.** (c). Gold keeps the rows and exposes `flag_carrier_before_purchase`,
`flag_delivered_without_timestamp`, etc. `assert_business_rules` asserts the *impossible* cases are
zero (delivered before purchase, negative money, inconsistent late flags) while the *implausible but
real* ones are reported. A dashboard can filter them; nothing is hidden.

---

## 0021 — dbt-duckdb needs a custom `alter_relation_comment` for `persist_docs`

**Status:** Accepted — implemented in `macros/duckdb_persist_docs.sql`

**Context.** With `+persist_docs: {relation: true, columns: true}`, dbt-duckdb 1.7 raises
`alter_relation_comment macro not implemented for adapter duckdb` and every gold model fails to
build. This was hit on the first `dbt build` of gold.

**Decision.** Provide `duckdb__alter_relation_comment` and `duckdb__alter_column_comment` using
`COMMENT ON`. Descriptions then live in the DuckDB catalogue, where `dbt docs generate`, the data
dictionary generator and the `assert_grain_documented` test all read them.

---

## 0022 — Every quality gate must be proven able to fail

**Status:** Accepted — implemented in `tests/test_dbt_project.py`

**Context.** A green CI badge is meaningless if the checks cannot go red.

**Decision.** `test_dbt_tests_fail_loudly_on_a_broken_model` mutates `dim_geography` to emit a
duplicate state and asserts the build exits non-zero. Phase 6 will add the same evidence for the
pipeline workflow (a deliberately failing quality gate, recorded).

---

## 0023 — dbt runs single-threaded on DuckDB

**Status:** Accepted

**Context.** A 4-thread `dbt build` intermittently died with `SIGSEGV` (exit -11) immediately after
the two incremental models committed, and DuckDB's single-writer lock blocks a second process from
building concurrently with a reader.

**Decision.** `threads: 1` by default (`DBT_THREADS` to override). The full graph takes ~20 s
serial on this dataset, which is cheaper than a flaky pipeline. Tests that build the project use
their own throw-away database so they never contend for the lock.

---

## 0024 — Incremental facts use a purchase-date watermark, not `updated_at`

**Status:** Accepted — implemented in `fact_orders`, `fact_order_items`

**Context.** The brief asks for incremental loading watermarked by `updated_at`. Olist has no such
column — it is a static export. Inventing one would be fake.

**Decision.** Watermark on `purchase_ts` with a 3-day lookback (`incremental_lookback_days`) and
`delete+insert` on the natural key. Consequences, stated honestly:

* re-running is idempotent (proved by `test_running_dbt_twice_does_not_duplicate_rows`);
* late-arriving corrections older than the lookback window require `--full-refresh` (documented in
  the README failure story);
* when a real `updated_at` arrives (Phase 6 cloud story), only the watermark expression changes.

**Verified.** After a build, the incremental branch re-processes exactly the rows inside the
window (2 orders on the static dataset), not all 99,441.

## 0012 — KPI definitions live in `metrics/kpi_definitions.yaml`, never in app code

**Status:** Accepted — implemented in `metrics/kpi_definitions.yaml` (33 KPIs, store `v2`) + `src/kpi.py`

**Decision.** Each KPI is a YAML record: `name`, `version`, `description`, `grain`,
`formula` (human), `sql` (single statement, parameterised by date/state/category), `unit`,
`owner`, `caveats`. The Streamlit pages *only* render the result of a KPI id, so every number on a
dashboard can be traced to one SQL statement. A test asserts every KPI id used by the app exists in
the file and that its SQL runs and returns one row.

**Delivered.** `src/kpi.py` loads and validates the store (unique ids, known formats, known
placeholders, no write keywords, no relation outside `main_gold`), executes one KPI or many, and
returns a `KpiResult` carrying the SQL, the bound parameters, the duration and the filters it had to
drop. `tests/test_kpis.py` proves all 33 execute, that the window totals equal the gold facts, and
that every page renders headless. Amended by 0025/0026.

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

---

## 0025 — Every KPI declares its grain and its supported filters; unsupported filters are dropped *and reported*

**Status:** Accepted — implemented

**Context.** The naive dashboard pattern is to build one `WHERE` clause and apply it to every query.
That silently breaks two ways: a customer-grain KPI filtered by state double-counts or under-counts,
and an order-grain KPI filtered by *seller* or *category* — dimensions that only exist at line grain —
either fans the fact out (inflating GMV) or throws an error the user cannot interpret.

**Options.**

1. *One filter clause for all KPIs.* Simple, and silently wrong. Rejected.
2. *Refuse the query when a filter cannot be honoured.* Honest, but hostile: a page dies because the
   user ticked a category for a GMV card.
3. **Declare `supports` per KPI; apply what is supported, drop the rest, and surface the drop.**

**Decision.** Option 3. `src/kpi.py` builds each filter clause only if the KPI declares the dimension
in `supports`; otherwise the filter is added to `KpiResult.dropped_filters`, shown in the SQL-trace
expander and asserted in tests. `fact_orders` has no `customer_region` column (facts stay narrow), so
region filters on order-grain KPIs resolve through a **semi-join** on `dim_customer` — never a JOIN,
which would multiply rows.

**Consequences.**

* A card can never show a number computed at the wrong grain; the worst case is an unfiltered card
  that says so.
* The category picker on Operations only moves item-level KPIs (seller quality, line-item SLA); the
  sidebar states this explicitly.
* Region shares partition the unfiltered GMV exactly (asserted). A handful of source lines carry a
  `customer_state` that differs from their order's, so line-grain region views differ from order-grain
  by up to 0.07 % — bounded by a test rather than hand-waved.

---

## 0026 — Percent KPIs store 0..1 ratios; the formatter is the only place that multiplies by 100

**Status:** Accepted — implemented

**Context.** During the Phase-3 build the same store returned some shares as `0.783` and others as
`78.33`, and the formatter guessed from magnitude (`v * 100 if v < 10 else v`). That heuristic is
right only by luck: a genuine 0.0061 ratio rendered as `0.61%` by accident of scale, and any ratio
above 0.10 — a repeat-purchase rate of 11 %, say — would have been multiplied by 100 a second time
and shown as `11.00%` when it meant `1100 %`. The magnitude of a number is not evidence about its
unit.

**Decision.** SQL always returns a ratio in `[-1, 1]`; `app/ui.FORMATTERS` is the only place that
multiplies by 100, with an explicit `percent_signed` for the NPS proxy (which ranges -1..1). `nps_proxy` was
re-expressed as a ratio, its version bumped to `1.1.0`, and `test_share_kpis_are_ratios_not_percentages`
fails the build if any percent-format KPI leaks a 0..100 value.

**Consequences.** One convention, checked by a test. Store version moved to `v2`; the seven KPIs whose
SQL changed carry `1.1.0`, so an old screenshot is still identifiable.

---

## 0027 — BI page structure: four pages, no aggregation SQL outside the KPI layer, AppTest in CI

**Status:** Accepted — implemented

**Context.** A BI layer can be portfolio theatre — pretty charts with numbers computed ad hoc in the
page. The Phase-3 acceptance criteria require the opposite: every displayed number traceable to the
KPI store, filters that work, CSV export, and a visible SQL trace.

**Decision.**

* **Four pages**, each mapped to a review that actually happens: *Executive* (monthly business
  review), *Operations* (fulfilment/seller quality), *Customer 360* (buyer base, RFM, cohorts,
  satisfaction), *KPI catalogue* (definition review + a live health sweep of all 33 KPIs).
* **No aggregation SQL in `app/`.** Pages call `kpi.run` / `kpi.run_many` and render. The only
  arithmetic in the app layer is presentation (a delta against the previous window, computed by
  re-running the *same* KPI over a shifted window so the comparison can never drift from the KPI).
* **Traceability in the UI.** Every KPI results in an expander showing id, version, bound parameters,
  the exact SQL, the grain and the caveats — the acceptance criterion made literal.
* **Acceptance by `AppTest`.** `tests/test_kpis.py` runs all four pages headless against the real
  gold layer and asserts no exception, plus a catalogue sweep that must report 33/33.

**Consequences.** The pages cannot drift from the definitions, and CI catches a broken KPI before a
reviewer does. The cost is that a new visualisation needs a KPI in the store first — which is the
point.

---

## 0028 — Point-in-time features and a leakage guard, not a comment

**Status:** Accepted — implemented in `dbt_project/models/gold/ml_delivery_risk_features.sql` + `ml/features.py`

**Context.** The delivery model predicts whether an order will miss its promised delivery date. The
temptation is to train on everything in the fact table: delivery days, the review score, the carrier
hand-off. All of those are known only *after* the decision the model is meant to support (deciding at
approval which orders need expediting). A model trained that way scores beautifully offline and is
useless in production.

**Decision.**

1. Features are built in dbt with an explicit `decision_ts`, and every one of them is knowable at
   approval. Seller and customer history are aggregated with a join predicate
   (`hist.purchase_ts < self.purchase_ts`) that *cannot* see the row itself.
2. Labels end in `_target`. `assert_no_leakage` inspects the specification — not the data, so an empty
   fold cannot skip it — and rejects identifiers, timestamps, `*_target` columns and a per-spec list of
   post-decision tokens.
3. One exception is stated rather than smuggled: the churn model *is* allowed pre-observation delivery
   and review history, because that history closed before its observation date. That is why
   `forbidden_tokens` is per-spec.

**Consequences.** `tests/test_ml.py` proves the guard fires on an injected post-decision column and an
identifier. Adding a promising new column now requires saying, in code, why it was knowable in time.

---

## 0029 — Select on validation at a capacity, score test once

**Status:** Accepted — implemented in `ml/train.py` + `ml/evaluate.py`

**Context.** Three traps were hit while building Phase 4, and each one is a rule now:

* **Tuning against test.** The first candidate grid was compared by eyeballing test PR-AUC across
  runs. That silently turns the reported score into a training statistic. Candidate selection now
  reads the validation fold only, and test is scored exactly once per run.
* **A precision-target threshold.** Picking "the threshold that reaches 30% precision" produced a
  threshold with *recall 0.001* — it flagged nine rows. An operations team cannot act on a
  probability cut; it has a fixed number of expedite slots. The operating point is now a **capacity**
  ("flag the riskiest 10%"), chosen on validation, which degrades gracefully when a month is worse
  than expected instead of producing no alerts at all.
* **A validation window that was a single shock.** The first split validated on 2018‑03 alone — the
  Brazilian truckers' strike — where the late rate was 21.4% against 6.0% in test. The split is now
  train ≤2018‑03, validate 2018‑04..05, test 2018‑06..08, and the reason is in the code comment.

**Consequences.** The reported out-of-time numbers are lower than a random split would give
(ROC 0.743 / PR-AUC 0.116 vs 0.761 / 0.262) and that is the point: they are the numbers a deployment
would see.

---

## 0030 — Two models, one of them honestly undeliverable

**Status:** Accepted — implemented in `ml/predict.py` (`MIN_DEPLOYABLE_PR_AUC`)

**Context.** Two models were built. Late-delivery risk works: ROC 0.743, PR-AUC 0.116 at a 5.48% base
rate (2.1× base), 3.0× lift in the riskiest decile. Repurchase propensity does not: ROC 0.611, PR-AUC
0.013 on a 0.79% base rate. The target is rare and Olist buyers overwhelmingly buy once, so there is
almost no behavioural signal to learn.

**Decision.** Ship both, but gate the second one. `ml.predict` attaches `deployable=False` to any
model whose out-of-time PR-AUC is below 0.05, and the app renders a red banner instead of a number to
act on. The model is still tracked, aged and drift-monitored, because the honest comparison is the
point — and because the churn model becoming *worth deploying* after better features is a result worth
being able to see.

**Consequences.** A reviewer sees a failed model reported as a failure. The alternative — quietly
dropping it, or presenting its ranking as advice — is how ML dashboards lose trust.

---

## 0031 — Generated SQL is parsed, not regex-checked, and the guard is total

**Status:** Accepted — implemented in `genai/sql_guard.py`

**Context.** Ask Meridian lets a model write SQL against a warehouse. `if "drop" in sql.lower()` is
the obvious defence and it is worse than useless: `DrOp` defeats it, `SELECT 1; DROP TABLE x` defeats
it, a comment defeats it, and it gives false confidence to everyone who reads the code.

**Decision.**

1. **Parse, then allow-list.** sqlglot parses the text; the guard walks the AST for statement count
   and type, every relation, every column, and every function. Three statements is an error even when
   the second one is harmless.
2. **Validate columns against the live catalogue**, so a hallucinated column is a readable refusal
   rather than a binder exception.
3. **The guard is total.** `execute()` accepts a `GuardedQuery`, not a string; the only path to the
   database is `validate() → execute()`. There is no "trusted" bypass for tests or the app.
4. **Bounds are part of the guard**: a missing `LIMIT` is injected, an oversized one rewritten, the
   connection is read-only, and the query runs on a worker thread with a deadline (DuckDB's `interrupt`
   is read-only in Python, so the caller stops waiting rather than pretending it can cancel).
5. **Attack it on purpose.** `python -m src.run_pipeline guards` runs 14 hostile inputs and exits
   non-zero if any executes. A control that cannot fail is documentation.

**Consequences.** Every prompt/guard change is measured, not argued. The refused-attack table is in
`reports/acceptance/phase5/guards.log`, and `tests/test_genai.py` fails the build if any attack gets
through or gets refused for the wrong reason.

---

## 0032 — The offline provider is the eval baseline; LLM quality is not claimed unmeasured

**Status:** Accepted — implemented in `genai/providers.py`

**Context.** No LLM credential exists in this environment. The tempting move is to describe the
assistant as if an LLM were driving it, quote the golden-set score, and let the reader assume it
measures model quality. That is the same dishonesty the churn model in Phase 4 was built to avoid.

**Decision.** Ship four providers — Gemini, Hugging Face, Ollama and a deterministic rule engine — and
make the rule engine the one every measured number is produced by. State, in the README, on the page
and in the scorecard, which provider produced which number.

**Consequences.** The 30/30 golden score is a statement about the *pipeline* (retrieval, guard,
execution, verification, logging), not about a model's language understanding. The held-out paraphrase
set — written after routing was frozen, run once — scores **2/8**, and that is the number the summary
leads with. An LLM provider will beat it; the plumbing to measure that already exists, and the prompt
already contains the generated schema and all 33 metric definitions.

---

## 0033 — Business identifiers are queryable, person identifiers are not

**Status:** Accepted — implemented in `genai/catalog.py`, `genai/sql_guard.py`

**Context.** The first draft blocked *all* identifier columns from being projected. That is a clean
rule and it broke a real question: "which sellers ship after their deadline most often?" — a
legitimate operational query whose honest answer names sellers. Refusing it produces an
obscurely-aggregated answer ("85 sellers flagged") that nobody can act on.

**Decision.** Split the set. `customer_unique_id`, `customer_id`, `order_id` and `customer_key`
identify a natural person or a single transaction and cannot be projected; they remain legal inside
an aggregate. `seller_key`, `seller_id`, `product_key`, `product_id` identify a business or a product,
are surrogate keys rather than contactable identities, and may be group keys.

**Consequences.** The distinction is the one GDPR itself draws, and it is stated in code with the
reason attached so the next person does not "fix" it. PII columns (zip prefixes, city, coordinate
samples) remain blocked outright — a seller *name* is not a seller *address*.

---

## 0034 — The gates are the product; every one of them must be able to fail

**Status:** Accepted — implemented in `src/dataops_core.py`, `src/dataops.py`

**Context.** A pipeline that runs on a schedule and prints "OK" every night is indistinguishable from
one that is broken and printing "OK" every night. The Phase-6 requirement was blunt: a workflow gate
that cannot fail is not a gate.

**Decision.**

1. **One CLI, five verbs** (`gate`, `freshness`, `retrain`, `preflight`, `status`) so no workflow file
   has to inline a shell condition nobody tests. Exit code 0/1 is the API.
2. **Severity is explicit, and the verdict is `worst >= fail_on`.** `skipped` is *not* `ok`: an
   artefact that was missing is reported as skipped and never counted as a pass. A report that reads
   green because the check could not run is worse than no report.
3. **`--allow-missing` is opt-in and used in exactly one place** — the bare-checkout CI job, where no
   warehouse exists by design. The scheduled pipeline, the retrain job and the deploy preflight never
   pass it, so "there is no data" fails those runs. Verified: `gate`, `preflight` and `freshness` all
   exit 1 against a nonexistent warehouse (`reports/acceptance/phase6/03_status_and_deploy.txt`).

**Consequences.** Two real defects surfaced only because the gates were made to be able to fail.
(a) `ml/drift.py` wrote `report.as_dict()`, which had no `summary` key, so `drift.json` reported
**zero shifted columns regardless of what the comparison found** — the drift gate could never warn.
(b) `dataops retrain` read that stale file instead of measuring, so a weekly retrain would have said
"nothing changed" forever. Both now share one `compute_drift()` and the live measurement reports
**7/32 columns shifted (22%)** against the 25% trigger — a warning, and the honest one.

---

## 0035 — Reconciliation is delegated, never re-derived

**Status:** Accepted — implemented in `src/dataops_core._gate_reconciliation`

**Context.** The first version of the gate re-implemented the layer invariants inline (grand-total
bronze rows vs silver rows vs gold rows) and produced a critical finding: 98,666 order-item rows
should have become 99,441 gold orders. It is not a defect — 775 orders genuinely have no line items,
which is why `orders_without_items` exists as its own KPI. The gate was confidently wrong about a
documented, visible fact.

**Decision.** The gate calls `src.reconcile.build_report(conn, run_id)` and reports *its* verdict —
25/25 layer checks. Where a rule already exists and is tested, the gate's job is to run it, not to
restate it in a second dialect.

**Consequences.** One source of truth for the invariants. When the rule changes, the gate changes with
it instead of drifting into a second, subtly different opinion.

---

## 0036 — Deployment is proven by a preflight, not by a screenshot

**Status:** Accepted — implemented in `src/dataops.preflight`, `Dockerfile`, `docker-compose.yml`,
`.github/workflows/deploy.yml`

**Context.** "It's deployed" is not verifiable from a repository, and a screenshot of a Streamlit page
is not evidence. What *is* verifiable is whether the thing to be deployed has something correct to
serve.

**Decision.**

1. `dataops preflight` runs six checks offline: warehouse present, gold queryable, the SQL guard parses
   a query, the guard refuses `DROP`, all 33 KPI definitions load, the champion clears its PR-AUC floor.
   It is also the Docker `HEALTHCHECK` — a container that is up but cannot read the warehouse is
   unhealthy, not healthy-with-blank-pages.
2. **Eleven static deployment-contract checks** run in the deploy workflow and are recorded verbatim
   (bind address, headless, port agreement, non-root user, runtime-only requirements, the warehouse
   bind-mounted rather than baked into the image, no committed `secrets.toml`).
3. **No Docker daemon exists in this environment.** So the image is *not* claimed to build: the
   Dockerfile and compose file are validated by parsing and by the static contract, and the README and
   the acceptance log say exactly that. Anything stronger would be an unexercised claim.

**Consequences.** The deploy workflow gates a merge to `main` on the app having data it can serve, and
the honest gap — "the image has never been built here" — is written down where a reviewer will read it.

---

## 0037 — Scheduled retraining is drift-triggered and never self-merging

**Status:** Accepted — implemented in `src/dataops.retrain`, `.github/workflows/retrain.yml`

**Context.** Two failure modes are common and opposite. A retrain on a calendar re-fits the model
because the date changed, so the model silently moves under the business. A retrain that requires a
human to remember it does not happen during the incident that needs it.

**Decision.** Measure drift live; train only when the shifted-column share crosses the trigger
(default 25%) or the champion has fallen below `MIN_DEPLOYABLE_PR_AUC`. Below the trigger the run
returns `no_action` and says so — a green weekly run means "we looked and nothing needed to change".
When a candidate *is* trained, the workflow opens a pull request with the refreshed reports; it never
merges and never pushes an alias change to `main`.

**Consequences.** Current state is a `no_action`: 22% drift, champion PR-AUC 0.116 against a 0.05
floor. `--force` and `--drift-threshold` exist for the human who wants to override; the default path
does not need one.

---

## 0038 — One DuckDB file per workspace, and the connection is hardened on top of it

**Status:** Accepted — implemented in `platform_core/workspace.py`, `platform_core/registry.py`

**Context.** Multi-tenancy has one decision that cannot be retrofitted: where the boundary lives. The
tempting option is one database with a schema per tenant, because it makes a per-tenant *file* look
wasteful. But then isolation becomes a property of every query path — the app, the KPI layer, the
assistant, the CLI, and every onboarding path written later — and one forgotten `SET search_path` is a
cross-company data leak.

**Decision.** One workspace = one directory = one `warehouse.duckdb`. The demo workspace is an
*external* registration pointing at the existing `data/lakehouse/meridian.duckdb`, so Phase 7 adds no
migration and no pipeline change.

**What measurement changed.** The separately-stored file was assumed to be the whole boundary. It is
not. On DuckDB 1.1.3 a **read-only** connection to workspace A can run
`ATTACH '<B>/warehouse.duckdb' AS other` and then read B's tables, and `read_csv_auto`/`read_parquet`
read any path the process can read. That was found by writing the attack before trusting the design
(`tests/test_tenant_isolation.py::test_attach_of_another_workspace_is_blocked_by_the_connection`).
Every analytics connection therefore sets `enable_external_access = false`, which turns `ATTACH` into
a `PermissionException` and disables file scanning while leaving ordinary SELECTs untouched. If the
setting cannot be applied, the connection is refused rather than opened unsafe.

**Consequences.** No cross-tenant joins (a product requirement, not a limitation). Two walls instead of
one, and the guard is the wall a user *sees*: it refuses the foreign table by name before the
connection ever executes anything.

---

## 0039 — The SQL guard takes its allow-list as a value, and Olist becomes its first client

**Status:** Accepted — implemented in `platform_core/schema_view.py`, `genai/sql_guard.py`

**Context.** The guard imported four module-level constants — allowed tables, person identifiers, PII
columns, allowed schemas. Correct for one tenant; unsafe for two. Every workspace in one process would
have shared a single allow-list, so a query naming another company's table would have *passed* the
guard, and a PII column the constants had never heard of would not have been blocked at all.

**Decision.** A `SchemaView` is built per workspace and passed explicitly. Two properties are tested:
**parity** (`SchemaView.olist_demo()` reproduces the old constants exactly, so behaviour is unchanged)
and **non-transferability** (a view built for A refuses a table that exists only in B). Legacy call
sites that still pass a `Catalog` are converted through an adapter that *intersects* the introspected
tables with the reviewed list, so passing the wrong catalogue cannot widen the surface.

**Consequences.** The 14-case hostile corpus still passes, the 37 GenAI tests are untouched, and a new
workspace gets a view built from its own catalogue. The guard is now the second wall behind the file,
not the only one — which is what makes "isolation" a claim that survives a bug in the first.

---

## 0040 — Local PBKDF2 authentication now, behind the interface OIDC will implement

**Status:** Accepted — implemented in `platform_core/security/auth.py`, `app/auth_ui.py`

**Context.** Two honest options: bump Streamlit to ≥1.42 for real OIDC (`st.login`), or build a local
provider now. The bump touches every page and the AppTest suite; the local provider defers that work
without weakening the *authorisation* model, which is what actually protects customer data.

**Decision.** `LocalAuth` implements an `AuthProvider` protocol: PBKDF2-HMAC-SHA256 at 600,000
iterations with a per-user salt, constant-time verification, transparent re-hash on login when the
cost rises, a `0600` JSON user store, 256-bit session tokens of which only a SHA-256 digest is stored,
an 8-hour absolute TTL plus a 45-minute idle timeout, and per-username *and* per-client lockout.

**Explicitly not provided, and stated in the README:** OIDC/SSO, MFA, password reset by email,
cross-process lockout, distributed sessions, secret rotation, or protection against an attacker who
already has read access to the user file. This is an initial implementation, not an enterprise identity
solution.

**Consequences.** `MERIDIAN_AUTH=local` turns the gate on; the default is `off` and grants only the
public demo dataset. The default is a documented risk, not a hidden one: a deployment serving company
data must set it, and `python -m platform_core doctor` prints a warning while it is off.

---

## 0041 — Authorisation is enforced at the boundary, not in the UI

**Status:** Accepted — implemented in `platform_core/session.py`, `platform_core/security/rbac.py`

**Context.** Hiding a button is presentation. If the only check is in Streamlit, then a saved query, a
CLI call or a future API endpoint bypasses it — and "we hid the link" is not an answer to an auditor.

**Decision.** Every analytics path goes through `open_session`, which resolves the workspace, checks
the role and workspace assignment, records the decision (including refusals) in an append-only JSONL
audit log, and *then* returns a read-only connection bound to that workspace. `run_guarded` wraps the
validate-then-execute pair so Ask Meridian, the KPI layer and the CLI cannot open a connection without
authorising first. The audit log records a query *fingerprint* and the tables touched — never row data
and never the SQL text, because a second copy of a customer's data with different retention rules is
its own incident.

**Consequences.** Three roles (`owner`, `analyst`, `viewer`) with an explicit action matrix, tested
both ways. A refusal is as visible as a success in the log, which is what makes the log useful during
an incident.

---

## 0042 — Onboarding is a draft-then-confirm workflow over an immutable raw copy

**Status:** Accepted — implemented in `platform_core/{landing,profile,infer,semantic,publish,onboarding}.py`

**Context.** Phase 8 lets a company upload its own CSV or Excel file. The danger is not the upload —
it is trusting what the machine inferred. A wrong date format or a wrong primary key silently changes
every number downstream, and it is invisible in a dashboard.

**Decision.** An uploaded file is **landed first, immutably** (SHA-256 content address under
`raw/uploads/`, refusals quarantined), then **profiled** (per-column type, nulls, invalid values,
PII, and a weighted quality score whose arithmetic is stored in the report), then **inferred**
(role, key, cross-file relationships — each with a confidence), and left as a **draft**. Publishing
is refused while any *critical* mapping is unconfirmed (a date's role, the primary key). A
confirmation records **who** confirmed it. Publishing creates a typed version table
(`main_versions."<ds>__vN"`) and repoints a gold view at it; a replacement that changes the content
becomes a new version, and the previous version table stays queryable. Every mutation is audited.

**Consequences.** The same service backs the page, the CLI and the gates, so they cannot drift.
The quality score and each inference are *explainable from the stored catalogue* rather than a
number on a screen. Re-uploading identical bytes is idempotent (no duplicate version). PII
classified at upload time is carried into the query boundary as a blocked column — including
through `SELECT *`.

**Deliberately not done yet.** Uploaded workspaces are not yet wired into the dashboards, Ask
Meridian's prompt catalogue or ML training; those arrive in later phases. Phase 8 makes a dataset
*correct and queryable through the boundary*, not yet *fully featured*.

---

## 0043 — Credential and audit files are protected by the platform's own mechanism, not `chmod`

**Status:** Accepted — implemented in `platform_core/security/filepriv.py`, wired into `auth.py`, `audit.py`, `app/auth_ui.py`

**Context.** Phase 7 created the user store, session store and audit log with POSIX `0600` and asserted
`stat.S_IMODE(...) == 0o600` in two tests. On Windows `chmod` only toggles the read-only attribute and
does not restrict access at all, so those tests failed on a stock Windows 11 machine and — more
importantly — the files they claimed were private were *not* private there. A separate test created a
symlink and failed with `WinError 1314` because creating one needs `SeCreateSymbolicLinkPrivilege`.

**Decision.** A single module, `platform_core.security.filepriv`, enforces "owner-only" per platform:
`0600` on POSIX, and on Windows an explicit **protected** DACL (`D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)`)
granting full control only to *Owner Rights*, `SYSTEM` and *Built-in Administrators*, set through
`advapi32` via `ctypes` (no new dependency). The restriction is applied **before** any secret is written
and re-applied after the atomic rename, and a verifier (`is_owner_only`) reads the *effective*
permission back — mode bits on POSIX, the ACE list and inheritance flag on Windows. The tests assert
that verifier rather than one OS's representation. The symlink-escape test skips **only** on the
specific "symlink creation unavailable" errors (`WinError 1314`, `EPERM`/`ENOTSUP`/`NotImplementedError`)
and raises on anything else.

**Consequences.** The Windows DACL policy is a pure function, unit-tested on every OS; the real Win32
calls run in a `windows-compat` CI job on `windows-latest`. The same pass fixed other Windows hazards:
paths interpolated into DuckDB statements use `as_posix()`; the registry's delete containment uses
`is_relative_to` (component-based, case-insensitive on Windows) instead of a string prefix; display
names strip both path separators; CLI stdio is reconfigured to be lossy on a legacy code page rather
than raising `UnicodeEncodeError`; committed evidence files are written with LF newlines.

**Not claimed.** Windows was verified by CI on `windows-latest` and by the pure-unit tests here; this
sandbox runs Linux, so the Win32 branch is exercised by the Windows runner rather than locally. ACLs on
a domain-joined or FAT32 volume inherit different behaviour and are outside what this pass measured.

## 0044 — KPIs are generated from the semantic catalogue, and a missing column is a named answer

**Status:** Accepted — implemented in `platform_core/kpi_gen.py`, `platform_core/capability.py`, `platform_core/dashboard.py`, `app/pages/9_Workspace_Dashboard.py`, `app/pages/10_Capabilities.py`, with `src/kpi.py` and `platform_core/semantic.py` extended

**Context.** Phase 3 hand-wrote 33 Olist KPIs. Phase 7/8 let a company publish its own spreadsheet,
but every dashboard page still read the Olist store — a telecom churn table shown a GMV card it could
never compute. The product had to compute only what a company's data can support, and say so when it
cannot.

**Decision.** The semantic catalogue (column roles + canonical concepts, confirmed by a person) is
the single input to a **generator**. `platform_core.kpi_gen` reads the *published* datasets, resolves
what roles a dataset offers (date, measures, category, region, payment method, customer id, revenue,
cost), and emits definitions in exactly the existing `kpi_definitions.yaml` schema — `id, name,
version, unit, format, grain, source, supports, definition, caveats, sql` — so `src.kpi.run`, the SQL
trace expander and the KPI-shaped tests are reused, not forked. The store is persisted in
`Catalogue.kpi_store` beside a `kpi_fingerprint` of the published source versions, so a later publish
marks it stale.

The **capability matrix** (`platform_core.capability`) evaluates each capability as a set of
requirements against the same confirmed catalogue and reports availability together with the
**missing column** in the reason (`"margin unavailable: no cost or unit-cost column"`), plus the
pages / ML problems it unlocks. The matrix and the generator read one catalogue, so they cannot
disagree. `platform_core.dashboard` picks a chart from the *shape of the result* (scalar → card,
`YYYY-MM` → trend, quantiles → distribution, labelled rows → bar, else table), never a template per
dataset. `src.kpi` gained workspace-scoped `validate_store` / `_assert_safe_sql(allowed_relations,
blocked_columns)` and `run(..., view=SchemaView)`, keeping the Olist allow-list as the default.

**Consequences.** A workspace with no cost column never gets a margin KPI and is told why; a
crippled dataset with no date column loses every time-series KPI (20 KPIs, zero `*_monthly` /
`*_growth` on the date-stripped supermarket file). Every generated definition is validated against
the workspace's own published relations (not the Olist star schema) and blocked-column list, and the
store carries a row-count check per KPI — `kpi-generate`/`verify` only report success when every KPI
executes with ≥1 row. Revenue among several `amount`-canonical columns is chosen by name rank (a
line total ahead of a tax column), recorded in the definition, never guessed silently. The curated
Olist pages stop rendering (via `workspace_ui.require_demo_workspace`) when a company workspace is
selected, pointing at the workspace dashboard instead.

**Two guard fixes that fell out of this.** `genai.sql_guard._relations` now recognises CTE names
defined in the same statement (they are not workspace tables and are excluded from
`GuardedQuery.tables`); `src.kpi._assert_safe_sql` now matches double-quoted relation names, closing
a bypass where `FROM "bronze_orders_raw"` passed validation.

**Not claimed.** The capability matrix decides *support from metadata*; it does not prove a KPI is
statistically meaningful (a 3-row dataset still yields KPIs). Forecasting/unlock flags are reported
for Phase 11 to consume; no model is trained here. The Ask Meridian page remains Olist-only until
Phase 10.
