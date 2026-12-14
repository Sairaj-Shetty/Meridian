# Meridian — Multi-Company Platform: Phased Roadmap

Companion to [`architecture_assessment.md`](architecture_assessment.md).
**Rule for every phase:** implement → test → run the full regression suite → record evidence in
`reports/acceptance/phase<N>/` → state limitations → **stop for approval**.

The sequence is ordered so that nothing is built on a foundation that a later phase would have to
demolish. Security-shaped foundations (isolation, the schema view, PII classification) come before the
features that depend on them, because retrofitting isolation is the classic multi-tenant failure.

---

## Phase 7 — Tenant foundation: workspace, isolation, schema view, auth skeleton

**Purpose.** Make "company" a first-class object with data that physically cannot leak, and make the
SQL guard take its allow-list as a parameter. Nothing user-facing changes yet; this is the phase that
decides whether the platform is safe.

**Files**
- new `platform/workspace.py` — `Workspace` (id, slug, root, duckdb path, read-only handle),
  `WorkspaceRegistry` (create/list/resolve, slug validation, path traversal refusal).
- new `platform/schema_view.py` — `SchemaView(tables → columns, roles, forbidden columns)` built from
  a workspace's catalogue; `from_olist()` produces today's view so behaviour is provably unchanged.
- new `platform/security/auth.py` — `AuthProvider` protocol + `LocalAuth` (PBKDF2-HMAC, per-user salt,
  constant-time compare, session token with expiry, no plaintext anywhere).
- new `platform/security/rbac.py` — roles `owner|analyst|viewer`, capability checks, per-workspace ACL.
- new `platform/security/audit.py` — append-only JSONL audit log (actor, action, workspace, object,
  timestamp); never contains row data.
- edit `genai/sql_guard.py`, `genai/catalog.py` — accept a `SchemaView`; the module constants remain
  as the *default* for the Olist tenant (backwards compatible).
- edit `src/config.py` — `workspaces_root`, optional; defaults so existing behaviour is byte-identical.

**Tests.** Isolation (workspace A's query naming B's table is refused *and* physically cannot open B's
file); `SchemaView` parity with the old constants; the 14-case hostile corpus re-run against a
non-Olist view; auth (hash round-trip, wrong password, expiry, no plaintext on disk); RBAC matrix;
audit entries written for every refusal; path-traversal attempts.

**Exit criteria.** 223 existing tests still pass untouched; the Olist demo workspace opens through the
new registry and reproduces 7,386,050.80 GMV / 99,421 orders.

**Not in this phase.** No login UI, no upload, no new pages.

---

## Phase 8 — Onboarding: upload → profile → quality → confirm → publish

**Purpose.** A company can bring its own files and get a trustworthy, versioned dataset with an honest
quality score — plus a human confirmation step for the inferences that matter.

**Files**
- new `platform/landing.py` — safe intake (extension + magic-byte + size limits, SHA-256, immutable
  raw copy, version number, quarantine on failure), CSV **and** Excel (`openpyxl` added to
  `requirements.txt`).
- new `platform/profile.py` — per-column profile (type, null %, distinct, min/max, example values,
  top values), duplicate rows, invalid values, date parsing, **PII classification** (email, phone,
  CPF/CNPJ-like, free-text name heuristics), quality score with a weighted, explained breakdown.
- new `platform/infer.py` — type/role inference (date, amount, quantity, id, category, status, geo),
  primary-key candidates, relationship candidates across files, confidence per inference.
- new `platform/semantic.py` — catalogue persistence: datasets, columns, roles, confirmations,
  source→canonical mappings, lineage. **Every inferred mapping carries `confirmed_by` or `inferred`.**
- new `app/pages/10_Data_Onboarding.py` — upload, preview, quality report, relationship preview,
  confirm/correct mappings, publish, version history.
- edit `src/dataops_core.py` — onboarding gates (schema drift, quality floor, unconfirmed critical
  mapping) reuse the existing severity/report machinery.

**Tests.** Real CSVs from `plotly/datasets` (supermarket sales, telco churn) landed as actual files;
oversize/wrong-type/macro-injected workbook refused; quality score maths on hand-computed cases; PII
classifier on positives *and* negatives; relationship detection across two related files; versioning
(replace → v2, history intact, old version still queryable); publish blocked on unconfirmed critical
mappings; audit entries for every mutation.

**Exit criteria.** Two unrelated real datasets onboarded end to end, each with a quality score whose
arithmetic is reproducible from the report, and a version history that survives a replacement.

**Delivered (2026-12-14).** All exit criteria met on real data (see `reports/acceptance/phase8/`):
`supermarket_sales.csv` and `telco_churn.csv` onboarded end to end, the quality arithmetic
reproduced from the stored breakdown on both a clean and a messy dataset, and a replacement that
created v2 while v1 stayed queryable.

**Deviations from the plan above, and why:**
- the package is `platform_core`, not `platform` (a top-level `platform` shadows the stdlib module);
- the page is `app/pages/8_Data_Onboarding.py` (the next free slot; `10_` is already occupied by
  Phase 10's plan and the numbering would have left a gap);
- `publish.py` is a sixth module beside the four planned, so version-table creation and the gold-view
  repoint are isolated from the catalogue and can be tested on their own;
- the gates check **published** datasets' catalogue coherence, quality floor and unconfirmed critical
  mappings (the plan's "schema drift" is covered by the version record's `added_columns`/`removed_columns`,
  not a separate gate);
- two Phase 7 security gaps were fixed here, because Phase 8 made them reachable: the demo session
  was an unscoped `owner` (now a slug-scoped `demo` role) and `SELECT *` bypassed the PII block-list
  (now expanded and checked).

---

## Phase 9 — Semantic layer → dynamic KPI layer + capability matrix

**Status: delivered 2026-12-14** — `platform_core/{kpi_gen,capability,dashboard}.py`,
`app/pages/{9_Workspace_Dashboard,10_Capabilities}.py`, `src/kpi.py` workspace-scoped store + view.
41 generated KPIs on the two Phase-8 datasets, 41/41 execute; 13/15 capabilities available with the
2 gaps named; date-stripped file loses every time-series KPI; churn has no margin KPI. See ADR 0044
and `reports/acceptance/phase9/`. Page filenames are `9_Workspace_Dashboard.py` and
`10_Capabilities.py` (the next free slots; Phase 8 used `8_` for the same reason).

**Purpose.** Stop showing Olist's dashboards to everyone. Compute only what the company's data can
support, and say so when it cannot.

**Files**
- new `platform/capability.py` — the matrix: concept → available/unavailable **with the missing
  column named** (e.g. "margin unavailable: no cost or unit-cost column"), which pages and ML problems
  it unlocks.
- new `platform/kpi_gen.py` — role-driven KPI candidate generation (revenue, orders, AOV, growth,
  retention, category performance, regional, payment mix, anomaly counts) emitted as definitions in the
  **existing** `kpi_definitions.yaml` schema, so `src/kpi.run`, the SQL trace and the KPI catalogue
  page all work unchanged.
- new `platform/dashboard.py` — chart specs chosen by role/shape (time series vs categorical vs
  distribution), never a fixed template.
- new `app/pages/11_Capabilities.py` — "what we can and cannot compute here, and why".
- edit `src/kpi.py` — accept a workspace-scoped store + `SchemaView`; keep the Olist store as default.

**Tests.** Generated KPIs must execute and reconcile against independent SQL (the same technique the
Olist golden set uses); every generated definition passes `_assert_safe_sql` against its own view; a
workspace without cost data must report margin *unavailable* (assert the reason string names the
missing column); no generated KPI without a non-empty definition and row-count check.

**Exit criteria.** For both Phase-8 datasets: KPI count > 0, every KPI executes, capability matrix
lists both available and unavailable analytics with reasons, and a deliberately crippled dataset
(no date column) correctly loses every time-series KPI.

---

## Phase 10 — Ask Meridian, universal

**Purpose.** The assistant must answer questions about a schema it was not written for, without
inventing anything.

**Files**
- rewrite `genai/catalog.py` → schema view + metric briefs from the *workspace* catalogue (Olist
  examples stay as few-shot for the demo only).
- edit `genai/agent.py` — intent → relevant tables/columns → SQL → `SchemaView` validation → read-only
  execution with bounds → chart suggestion → explanation citing period/filters/definitions → refusal
  when unsupported.
- new `genai/clarify.py` — ambiguity detection ("revenue" vs "orders"; fiscal vs calendar month) that
  asks one question instead of guessing.
- new `genai/evaluate_universal.py` — per-workspace golden sets built by writing expected results as
  **independent SQL**, recomputed each run.
- edit `app/pages/6_Ask_Meridian.py` — workspace-aware, shows the guard decision and the SQL trace.

**Tests.** Golden set per workspace; unseen paraphrases reported honestly (the 2/8 lesson is kept);
refusals for out-of-scope questions naming what data is missing; every answer's numbers reconciled
against independent SQL; injection corpus extended with workspace-crossing attempts; no answer without
a result set.

**Exit criteria.** Two workspaces answer a hand-written question set, N/N on the golden sets, held-out
score reported as measured (not tuned), zero fabricated numbers.

---

## Phase 11 — Predictive analytics, universal and gated

**Purpose.** Train only where the data supports it, and say why when it does not.

**Files**
- new `platform/ml/problem_scan.py` — candidate problems from the catalogue: forecast (needs a date +
  a measure + ≥N periods), churn (needs customer id + repeat events), late delivery (needs promised and
  actual dates), payment failure (needs status), anomaly detection (needs a measure + time).
- new `platform/ml/forecast.py` — seasonal-naive and Holt-Winters baselines first; a model is only
  presented if it beats the naive baseline on a rolling-origin backtest, with intervals from residuals.
- new `platform/ml/classify.py` — reuses `ml/train.py`'s harness (time-aware split, capacity selection,
  leakage guard); target/threshold decided per problem.
- new `platform/ml/anomaly.py` — robust z-score / STL residual flags with an explicit false-positive
  cost statement.
- edit `ml/features.py` — feature specs become *generated* from roles for universal workspaces; the
  Olist specs stay byte-identical.
- new `app/pages/12_Predictions.py` — problem, why it is trainable, backtest metrics vs baseline,
  confidence, drift, and an explicit "experimental" badge where metrics are weak.

**Tests.** A dataset that cannot support a forecast must produce *no model* and a named reason; a
forecast must beat seasonal-naive or be reported as not better; backtest is time-ordered (no leakage
test); drift monitors wired; churn class-imbalance honesty retained.

**Exit criteria.** On the real supermarket dataset: demand/revenue forecast with a measured backtest
and intervals; on telco churn: a classifier with reported PR-AUC and threshold, plus the honest verdict
if it fails the floor.

---

## Phase 12 — Insights, alerts, monitoring, reports

**Purpose.** Turn computation into decisions, on a schedule, with delivery.

**Files**
- new `platform/insights.py` — findings with observation, metric, period, data used, why it matters,
  suggested action, confidence; factual findings separated from generated narrative.
- new `platform/alerts.py` — rules (KPI threshold, freshness, quality drop, drift), severity, dedupe,
  quiet hours; delivery adapters (file, email/SMTP, webhook) with the *unconfigured* path returning a
  clear "not configured" instead of silently dropping.
- new `plotting.py`-backed `platform/reports.py` — CSV/Excel export, PDF (reportlab), scheduled report
  manifests; reports embed definitions, periods, sources.
- edit `.github/workflows/pipeline.yml` + `retrain.yml` — per-workspace matrix runs; edit
  `src/dataops_core.py` for workspace gates.
- new `app/pages/13_Insights.py`, `14_Alerts.py`, `15_Reports.py`.

**Tests.** Insight arithmetic reconcilable to its cited metric; a deliberately flat series produces no
"declining" insight; alert dedupe and quiet hours; report manifest round-trip; a missing SMTP config
reports "not configured" and never pretends to have sent.

**Exit criteria.** A scheduled refresh produces alerts and a PDF from real data; every insight carries
a reconcilable metric.

---

## Phase 13 — Platform hardening and the honest story

**Purpose.** Make the multi-tenant claims testable and the demo credible.

**Files**
- cross-tenant penetration test suite (`tests/test_tenant_isolation.py`) — every path: query, upload,
  export, report, ledger, cache, Streamlit session.
- performance guardrails (query budgets, upload size caps, pagination) with measured numbers.
- `docs/platform.md` — onboarding a company in 10 minutes, capability matrix semantics, what is
  supported vs deferred.
- README rewritten as a product spec: Olist demo **and** a second real company, both with numbers.
- ADRs 0038+ for every consequential choice (isolation primitive, inference confirmation, capability
  ladder, universal KPI generation, forecast honesty rule).

**Exit criteria.** Isolation suite green; two real workspaces demonstrated side by side; measured
performance statement; every deferred item listed as deferred.

---

## Deferred on purpose (not silently dropped)

| item | why deferred |
|---|---|
| Live Postgres/MySQL connectors | no servers here to verify against; ship contract-tested adapters, labelled unexercised |
| OIDC / SSO | blocked by Streamlit 1.40.2; `AuthProvider` makes it a drop-in once upgraded |
| True streaming ingestion | the honest categories are batch/manual; Kafka is a different product |
| Spark/Databricks scale-out | DuckDB is the right engine at the data sizes this platform claims |
| Docker rebuild | no daemon in this environment; unchanged from Phase 6 |
| Fine-tuned/LLM-quality benchmarks | no credentials; the offline provider remains the measured baseline, stated as such |

---

## Sequencing rationale

Phases 7–8 are foundations that cannot be retrofitted safely. Phase 9 is where the product visibly stops
being Olist-shaped, and it is gated on Phase 8's real data. Phase 10 depends on 9's catalogue. Phase 11
depends on role inference from 8 and the capability gate from 9. Phases 12–13 are delivery and proof,
and are the only ones that can be cut without invalidating anything before them.

**Immediate next step on approval:** Phase 7 only — workspace isolation, schema view, auth skeleton —
behind tests, with the Olist demo proving byte-identical behaviour, then stop.

---

## Open questions (answers change the plan)

1. Auth: local provider now + OIDC later (recommended), or Streamlit ≥1.42 with real OIDC now?
2. Database connectors: DuckDB-attachment + contract-tested Postgres adapter (recommended), or defer?
3. Isolation: one DuckDB file per workspace (recommended), or schema prefixes in one file?
4. Demo: keep `olist-demo` as the default landing workspace (recommended), or make a blank universal
   workspace the default entry?

Provide uploads in this conversation for any real company dataset you want used instead of the two
public datasets I plan to validate against (`supermarket_sales`, `telco-customer-churn`).
