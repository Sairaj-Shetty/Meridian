# Meridian — Architecture Assessment (pre-multi-company)

**Date:** 2026-12-14 · **Branch audited:** `main` @ `dc52195` (Phase 6 squashed)
**Purpose:** an honest inventory of what exists, what is genuinely reusable for a company-independent
platform, what structurally blocks it today, and what I refuse to do to it. No code was changed to
produce this document; every number below comes from inspecting and running the repository.

---

## 1. What actually exists (measured, not claimed)

| area | modules | lines | tests | state |
|---|---|---|---|---|
| Ingestion + contracts | `ingest/` (load_raw, checksums), `src/contracts.py` | 819 + 24 KB contracts | 20 contracts, 11 idempotency | works on real Olist CSVs, SHA-256 sidecars, atomic Parquet |
| ELT | `dbt_project/` (14 silver, 11 gold models, 98 tests) | 1,422 SQL | 3 dbt + 14 star-schema | `dbt build` → **PASS=138** |
| KPI layer | `src/kpi.py`, `metrics/kpi_definitions.yaml` | 16 KB, 33 KPIs | 41 | 33/33 execute in ~1.1 s |
| BI | `app/` (7 pages, `ui.py`) | 2,516 | in test_kpis | renders headless via AppTest |
| ML | `ml/` (features, train, evaluate, bias, drift, predict) | 2,426 | 30 | delivery ROC 0.743 / PR-AUC 0.116, honest churn refusal |
| GenAI | `genai/` (catalog, sql_guard, providers, agent, ledger, evaluate) | 2,606 | 37 | guard 14/14 refused; golden 30/30, held-out 2/8 |
| DataOps | `src/dataops*.py` | 41 KB | 31 | gates fail closed, 10 ok / 1 warning |
| **total** | | **~16,700** | **223 passing** | ruff clean, CI green |

This is a solid **single-tenant analytics product**. It is not yet a platform: there is exactly one
tenant, one schema, one KPI store, and one hard-coded business vocabulary — Olist's.

---

## 2. The Olist gravity well (quantified)

`main_gold` / `main_silver` are named **542 times** across 24 files. That is not itself the problem —
naming a schema is cheap to parameterise. The problem is the three *module-level constants* that decide
what a user may ask and what may be computed:

| location | what it hard-codes | why it blocks multi-company |
|---|---|---|
| `genai/catalog.py:29` `ALLOWED_TABLES` | 9 fixed Olist tables | a supermarket's `sales` table is refused as `unknown_relation` |
| `genai/sql_guard.py:142` | `if name not in ALLOWED_TABLES` | the guard imports the constant, not a per-workspace view → **isolation would be theatre**: two workspaces in one process would share one allow-list |
| `src/kpi.py:51` `ALLOWED_RELATIONS` | 9 fixed relations | a generated KPI over `sales` fails the safety check |
| `genai/catalog.py:50-79` | person identifiers, PII columns by name | a new company's `customer_email` is not in the block-list, so it would be *allowed* — the failure mode is silent exposure, not refusal |
| `src/contracts.py` | 9 pandera schemas, column-by-column | onboarding arbitrary files needs a *different* path; weakening these to accept anything would destroy the Olist guarantees |
| `metrics/kpi_definitions.yaml` | 33 SQL statements over the star schema | nothing generates definitions for a new schema |
| `genai/providers.py`, `genai/evaluate.py` | Olist vocabulary in prompts/examples (54 refs) | the assistant cannot answer about a company whose columns it has never seen |

**Verdict:** the *engineering* is reusable (parsing guard, bounds, ledger, formatting, gate framework,
CI, ML harness). The *vocabulary and the allow-lists* are not — and allow-lists are exactly where a
multi-tenant system fails if they stay global.

---

## 3. Structural blockers (ordered by how expensive they are to fix later)

1. **One warehouse file, one tenant.** `Settings.duckdb_path` is a single path; `src/db.connect()`
   opens it. There is no workspace concept anywhere (`grep workspace` → 0 hits outside prose).
2. **No authentication, no users, no RBAC.** Zero hits for `st.login`, `authenticator`, `current_user`.
   Streamlit is pinned at **1.40.2**, and `st.login` does not exist before 1.42 — so OIDC login is not
   available without a dependency decision (see §7).
3. **No upload path.** No `st.file_uploader`, no CSV/Excel ingestion for user data. `openpyxl` is not
   even installed, so `.xlsx` cannot be read today.
4. **No dataset versioning or upload history.** Bronze is keyed by *contract name*, not by
   `(workspace, dataset, version)`. "Replace this dataset" has no representation.
5. **No semantic catalogue.** Column meaning is expressed in dbt `schema.yml` prose and in the KPI
   store — neither is queryable metadata a new dataset can be registered into.
6. **No capability model.** Nothing today can say "margin analytics are unavailable: no cost column",
   because nothing tracks which business concepts exist. Every page assumes Olist's full star schema.
7. **ML is model-specific.** `ml/features.py` defines two fixed specs; there is no problem-detection
   step, no capability ladder, no generic forecasting path.
8. **The guard's PII policy is a name list.** It protects Olist because the names are known. For an
   unknown upload, protection must come from *classification* (detect email/phone/CPF-like columns at
   profile time and block them by role), not from enumeration.

---

## 4. What is genuinely reusable (the assets worth protecting)

- **`genai/sql_guard.py`** — AST-based, single-statement, bounds-injecting, read-only, with a
  semantic-code error taxonomy and a 14-case hostile corpus. Reusable *if* the allow-list becomes an
  injected object. This is the single highest-value refactor in the programme: it converts a
  one-tenant security control into a multi-tenant one, and the existing corpus becomes its regression
  harness.
- **`src/dataops_core.py`** — gates with severities, honest `skipped ≠ ok`, JSON+markdown reports.
  Workspace onboarding gates are the same shape.
- **`src/kpi.py`** — definition/execution separation, filter placeholders, formatter allow-list, SQL
  trace on every number. Universal KPIs can be *generated definitions* in the same store format, so
  the whole UI and trace story keeps working.
- **`ml/evaluate.py`, `ml/train.py`, `ml/bias_audit.py`** — time-aware splits, leakage guard, capacity
  selection, promotion gate. The harness generalises; only the feature specs do not.
- **`src/reconcile.py`** — single source of truth for layer invariants. New pipelines must delegate to
  their own equivalent rather than re-deriving (ADR 0035).
- **CI + `tests/`** — 223 tests, ruff, four workflows, bare-checkout gate job. Every new phase extends
  this, none of it gets relaxed.

---

## 5. Target architecture (the design this roadmap builds toward)

A **separate universal core** that Olist becomes a *client* of, not the substrate of.

```
platform/                      # universal, imports nothing Olist-specific
  workspace.py                 # Workspace = id + root; owns its DuckDB file
  landing.py                   # safe CSV/Excel intake: size/type checks, hash, version, quarantine
  profile.py                   # profiling, quality score, PII/role classification
  infer.py                     # type/role inference, PK + relationship candidates, confirmations
  semantic.py                  # semantic catalogue: datasets, columns, roles, mappings, lineage
  capability.py                # "what can we compute?" matrix -> which pages/KPIs/ML are available
  schema_view.py               # per-workspace allow-list object (table + column + PII policy)
  kpi_gen.py                   # role-driven KPI candidate generation -> definitions in existing format
  dashboard.py                 # chart specs derived from roles, not from a fixed template
  insights.py                  # evidence-first findings (metric, period, why, action, confidence)
  ml/
    problem_scan.py            # which prediction problems the data actually supports
    forecast.py classify.py anomaly.py   # generic, gated by the capability matrix
  security/
    auth.py rbac.py audit.py   # sessions, roles, per-workspace ACL, append-only audit log

connections/                   # data-source adapters (CSV, Excel, DuckDB; then Postgres/MySQL)
demo/olist.py                  # Olist registered as workspace `olist-demo` — first client, unchanged
```

**Isolation primitive: one DuckDB file per workspace**, not a schema prefix in a shared file.
With a shared file, every query path must cooperate to be safe; with separate files, a query physically
cannot reach another tenant's data, and the analytics connection is read-only at the file level. Cost:
no cross-workspace joins (nobody needs them) and one more file to back up. The guard receives a
`SchemaView` built from *that* workspace's semantic catalogue, so even a confused query gets a refusal
naming the right tables.

**Olist stays intact.** `src/`, `dbt_project/`, `ml/features.py` and the 223 tests are not rewritten;
Olist is registered as the first workspace and its pipeline keeps running exactly as it does now. The
universal path is new code beside it, and a parity test asserts the demo workspace still reproduces
7,386,050.80 GMV / 99,421 orders.

---

## 6. Environment constraints (they shape the claims, not the design)

- 2 vCPU, 3 GB RAM, 15 GB free disk — enough for DuckDB + sklearn; not for a Spark/Flink story.
- **No Docker daemon** → container changes stay unbuilt, as in Phase 6.
- **No Kaggle credentials** → the Olist CSVs already landed are reused; new demo data must come from
  `github.com` via `gh api`. Two real, structurally different datasets are reachable and will be used
  for validation instead of synthetic fixtures:
  `plotly/datasets → supermarket_sales.csv` (and `.xlsx`) and `telco-customer-churn-by-IBM.csv`.
- **Streamlit 1.40.2** — no `st.login`/`st.user` (1.42+). `st.experimental_user` exists but only
  carries Cloud headers.

Anything a phase cannot execute here will be labelled *not exercised*, as in Phase 6.

---

## 7. Decisions I need from you before building

1. **Authentication approach.** (a) Thin auth interface with a local, salted-hash session provider now,
   OIDC pluggable later — no dependency risk; (b) bump Streamlit to ≥1.42 and use `st.login` for real
   OIDC — better end state, but it touches every page and the AppTest suite. Default recommendation:
   (a) now, (b) once the universal core is stable.
2. **Scope of "connect to databases".** Supporting Postgres/MySQL read-only connectors is real work and
   unverifiable here (no servers). Recommend: ship a DuckDB *attachment* adapter + a documented,
   tested-by-contract Postgres adapter that is explicitly labelled unexercised.
3. **Workspace storage model.** One DuckDB file per workspace (recommended, above) vs one file with
   schema prefixes. The second is cheaper to implement and materially weaker.
4. **Where the demo lives.** Keep Olist as `olist-demo` workspace (recommended) vs making the universal
   landing page the default entry with Olist behind a selector.

---

## 8. Risks

| risk | mitigation |
|---|---|
| Universal engine silently weakens Olist guarantees | Olist path untouched; parity test on GMV/orders/GMVs every run; contracts not relaxed |
| Guard becomes permissive once allow-lists are dynamic | `SchemaView` is derived, never user-edited; the 14-case corpus runs against both tenants; a test asserts workspace A cannot name workspace B's tables |
| PII policy degrades on unknown uploads | role *classification* at profile time (email/phone/document patterns) + default-deny projection of classified columns; blocked columns confirmed by the user, not inferred silently |
| "Auto-dashboard" produces beautiful nonsense | every KPI carries its definition, period, and row count; capability matrix hides what the data cannot support; no metric without a computable definition |
| ML claimed on data that cannot support it | capability ladder with volume/label/coverage floors; a model that fails floors is *not shown*, with the reason |
| Scope explosion | phases below are sized to land with tests and recorded evidence; anything cut is listed as deferred, not implied |

---

## 9. What I will not do

- Rewrite the Olist dbt project, weaken its contracts, or drop its tests.
- Replace real data with mock data anywhere in a claim.
- Put any uploaded company data, or a real credential, in the repository.
- Build a fixed "universal" dashboard that shows the same charts to every company.
- Describe manually uploaded CSVs as real-time.
- Call anything production-ready before it is implemented, tested, and recorded.
