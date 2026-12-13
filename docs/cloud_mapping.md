# Cloud mapping — what each Meridian component becomes in a real deployment

This repository runs entirely on one machine: DuckDB on disk, dbt on the local CLI, Streamlit in
process, MLflow in a local file store. That is a deliberate choice — everything is reproducible and
verifiable without cloud credentials, which is the only way an acceptance log can be evidence rather
than a screenshot.

This document maps every component to its managed equivalent, with the **cost and the trade-off**
stated. It is a plan, not a claim: nothing below is deployed, and the README says so.

---

## 1. Component-by-component

| Meridian (local) | Free/cheap managed | Enterprise equivalent | What actually changes |
|---|---|---|---|
| `data/lakehouse/bronze/*.parquet` | **Cloudflare R2** or Backblaze B2 (S3 API, no egress fee) | S3 with lifecycle → Glacier IR | Nothing in the code: DuckDB reads S3 via `httpfs`, so the bronze reader swaps a path for a URL. |
| DuckDB (`meridian.duckdb`) | **MotherDuck** (DuckDB, cloud) | Snowflake / BigQuery / Databricks SQL | SQL is written against `main_gold.*`; a schema variable plus one adapter is the whole change (see §3). |
| dbt models + tests | dbt Cloud (free tier) or GitHub Actions cron | dbt Cloud Enterprise + CI on every PR | `profiles.yml` gains a target. The tests are the asset; they move unchanged. |
| `ingest/load_raw.py` (SHA-256, contracts, volume guard) | GitHub Actions scheduled job | Airflow / Dagster / Prefect | The guard logic stays; only the scheduler moves. Contracts become a schema registry entry. |
| `metrics/kpi_definitions.yaml` (33 KPIs) | **Cube** or MetricFlow | dbt Semantic Layer / Looker | Definitions become semantic-layer measures. The SQL is already one statement per metric, so it ports directly. |
| Streamlit app (7 pages) | **Streamlit Community Cloud** | Looker / Superset / Tableau | `MERIDIAN_ENV` + `MERIDIAN_DUCKDB_PATH` are already env-driven; the app currently expects a local file, so a hosted deploy needs MotherDuck or a Parquet-in-R2 read path. |
| MLflow tracking (`data/lakehouse/mlruns`) | **MLflow on a small VM** + Postgres backend | Databricks MLflow / SageMaker / Vertex AI | The registry API is identical; `tracking_uri` is the only change. Artefacts to S3. |
| Models (HistGradientBoosting, joblib) | **Modal** or **Hugging Face Inference Endpoints** | SageMaker Endpoints / Vertex | `ml/predict.py` already loads from the registry by alias; serving is a wrapper around it. |
| `genai/` (NL→SQL, guard, ledger) | **Groq / Gemini free tier** for the model; Supabase free tier for the ledger | Vertex AI + BigQuery + IAM | The guard is model-independent by design — swapping providers changes one class. See §4. |
| Supabase (`supabase/schema.sql`) | Supabase free (500 MB, 2 projects) | Postgres on RDS + IAM auth | Schema is plain Postgres + RLS; it moves as-is. |
| `reports/` + acceptance logs | GitHub Actions artefacts | S3 + a BI "data quality" page | Already plain files. |

## 2. The three tiers, honestly costed

**Tier A — free, demo-grade (~$0/month).** Streamlit Community Cloud (sleeps when idle, 1 GB RAM),
MotherDuck free tier (10 GB), Supabase free (500 MB), Gemini or Groq free tier for the LLM, GitHub
Actions for scheduling. This is what "put the portfolio online" looks like. It is enough to click
through every page, not enough for a team.

**Tier B — small team (~$100–250/month).** One small VM runs MLflow + Postgres; R2 for the lake
(no egress fee, which is the line item that surprises people); dbt Cloud Team for scheduling; a paid
LLM tier for the assistant. The main cost driver is the **LLM calls**, not the compute: at 32¢ per
1k requests it is cheap until someone points a crawler at the assistant, which is why the guard and
the ledger exist.

**Tier C — enterprise.** Snowflake or BigQuery for the warehouse, dbt Cloud for the ELT, Vertex or
SageMaker for serving, Unity Catalog or Purview for lineage. At this tier the interesting engineering
is no longer the SQL — it is access control, data contracts across teams, and cost attribution per
query. Meridian's contribution here is the shape it already enforces: one statement per metric,
documented grains, and a tested guard on the only component that generates SQL at runtime.

## 3. The DuckDB → warehouse boundary

Everything analytical goes through `dbt_project/models/**` and `src/kpi.py`, and both are written in
portable SQL with two local concessions:

1. **`SET search_path = 'main_gold'`** before running a KPI (DuckDB's way of defaulting a schema).
   Snowflake/BigQuery need a fully-qualified `database.schema.table` instead — one line in
   `kpi.run()`, or a `target.schema` template in dbt.
2. **DuckDB-specific functions** in a handful of models: `strftime`, `date_trunc`, `list_*`,
   `percentile_cont` over a `FILTER` clause. dbt's `dbt_utils` cross-database macros cover most of
   these; the rest is a Jinja macro per warehouse.

The reason this is a short section: the hard part of a warehouse migration is not the SQL dialect, it
is discovering which numbers people trust. Meridian's answer — every number is a versioned definition
with caveats and a test — is the part that transfers unchanged.

## 4. What the guardrail buys in the cloud

The single most common way an NL→SQL product becomes an incident is not a bad answer; it is an
expensive or dangerous query. The guard in `genai/sql_guard.py` is the difference between:

* a demo where the model can `SELECT * FROM read_csv('s3://...')` and read another tenant's bucket, and
* a product where the only reachable relations are nine documented gold tables, every query carries a
  row cap, runs read-only, and dies at a deadline.

In a cloud deployment this becomes **IAM plus the guard**, not instead of it. IAM cannot express
"aggregate this, never project the identifier" — that is a policy about the *shape* of an answer, and
it belongs in code that is tested. The 14-attack corpus in `python -m src.run_pipeline guards` is the
regression test for that policy.

## 5. What is deliberately not here

* **No Terraform / IaC.** A half-written Terraform module that has never been applied is worse than a
  clear mapping table: it implies a deployment that does not exist.
* **No Kubernetes.** Nothing in this platform needs an orchestrator; a cron job and a VM do the work.
* **No streaming.** The dataset is a static snapshot. Adding Kafka would be theatre, and the README
  says the snapshot boundary out loud rather than pretending otherwise.
