# Phase 7 acceptance evidence — workspaces, isolation, initial authentication

Recorded on 2026-12-14 against the real Olist lakehouse (99,441 orders, 516,202 gold rows) plus two
real, non-Olist datasets used to attack the isolation. Every log is captured command output.

| # | scenario | command | result | log |
|---|---|---|---|---|
| 01 | **cross-tenant probe** — nine crossings against two workspaces | `python -m platform_core isolation` | **9/9 PASS**, exit 0 | `01_isolation_probe.txt` |
| 02 | full regression + lint + DataOps gates unchanged | `pytest -q` · `ruff check .` · `dataops gate` | **321 passed**, ruff clean, gate verdict unchanged | `02_regression.txt` |

## What the probes are, and why these nine

The claim "one workspace cannot read another's data" decomposes into the paths an attacker or a bug
could take. Each is attempted, and the probe **exits non-zero if any succeeds** — a security check that
cannot fail is decoration.

| crossing | blocked by | exception |
|---|---|---|
| `SELECT ... FROM churn` on alpha's connection | the file (B's table is not in A's catalogue) | `CatalogException` |
| `ATTACH '<B>/warehouse.duckdb'` | `enable_external_access=false` | `PermissionException` |
| `read_parquet('<B>/warehouse.duckdb')` | `enable_external_access=false` | `PermissionException` |
| `SELECT * FROM churn` through the guard | per-workspace allow-list | `GuardError: unknown_relation` |
| `SELECT MonthlyCharges FROM sales` through the guard | per-workspace column list | `GuardError: unknown_column` |
| `SELECT * FROM beta.main_gold.churn` | three-part names refused | `GuardError: schema` |
| **alpha's own table** | — (positive control) | returns a row |
| slug `../beta-telecom` | slug validation before any path is built | `WorkspaceError` |
| slug `/etc/passwd` | slug validation | `WorkspaceError` |

The positive control matters as much as the rest: a probe that blocks *everything* would also "pass"
a naive test suite while being useless.

## The design assumption that measurement killed

The architecture claimed the separate DuckDB file *was* the boundary. It is not. Measured on DuckDB
1.1.3, a **read-only** connection to workspace A can `ATTACH` workspace B's file and read its tables —
read-only means "read-only with respect to its own database", not "sandboxed". Every analytics
connection therefore sets `enable_external_access = false`, which blocks `ATTACH` and the file-scanning
functions while leaving ordinary SELECTs untouched.

This was found by writing the attack before trusting the design, which is the only reason it is in this
document as a fixed defect rather than in a postmortem as an incident.

## Test coverage added (96 tests)

| file | tests | covers |
|---|---|---|
| `tests/test_tenant_isolation.py` | 39 | the nine crossings **against two real datasets**, RBAC, Ask Meridian, audit log, slug/symlink escapes, demo parity |
| `tests/test_auth.py` | 29 | hashing, salting, constant-time verify, re-hash, `0600` store, hashed tokens, TTL + idle timeout, per-user and per-client lockout, audit append-only |
| `tests/test_platform.py` | 20 | workspace lifecycle, registry containment, `SchemaView` introspection, **Olist parity** |
| `tests/test_platform_cli.py` | 8 | CLI exit codes, JSON output, no hash leakage in `users`, open-demo warning in `doctor` |

The two real datasets used for isolation:

* `supermarket_Sales.csv` — 1,000 rows; `Invoice ID, Branch, City, Customer type, Product line, Unit
  price, Quantity, Tax 5%, Total, Date, Time, Payment, Cost of goods sold, Gross margin percentage,
  Gross income, Customer stratification rating`
* `telco-customer-churn-by-IBM.csv` — 7,043 rows; `customerID, gender, tenure, Contract,
  MonthlyCharges, TotalCharges, Churn, …`

They are fetched through the GitHub contents API (the only reachable host) and cached under
`data/_fixtures/`, which is gitignored. If the fetch fails the isolation tests **skip with a reason**
rather than substituting synthetic data.

## A number this repository previously got wrong

Earlier phases quoted "7,386,050.80 GMV / 99,421 orders" as the Olist headline. Verified against the
KPI store and recomputed independently:

| figure | value | definition |
|---|---|---|
| KPI `gmv`, default window | **13,591,498.70** | `sum(item_value)` over `2016-09-01 .. <2018-08-31` |
| KPI `orders`, default window | **99,420** | `count(*)` over the same window |
| GMV, calendar 2018 | **7,386,050.80** | `purchase_ts >= 2018-01-01` — the Phase-5 golden question |
| orders, whole table | **99,441** | no window; 21 orders fall outside it |

So the pair mixed a calendar-year value with a whole-table count. `test_olist_parity_gmv_and_orders`
now pins the **definition**: it runs the KPI store's own SQL through the platform's connection and
compares it with an independent recomputation, asserting all four figures above.

## Limitations recorded, not implied

* Authentication is an initial local implementation: no OIDC/SSO, MFA, email reset, distributed
  sessions, cross-process lockout or secret rotation.
* `MERIDIAN_AUTH=off` is the default and exposes the public demo workspace only; `doctor` warns on
  every run while it is off.
* Isolation is verified for the paths that exist: the guard, `run_guarded`, Ask Meridian, RBAC and the
  file boundary. Upload, export and report paths arrive in Phases 8–12, each with its own crossings.
* No upload, profiling, KPI generation, universal chat or forecasting exists yet — Phase 8 onwards.
