# Phase 5 acceptance evidence (recorded runs)

Verbatim output from runs on 2026-12-13 against the real Olist gold layer
(`data/lakehouse/meridian.duckdb`, 99,421 orders). Nothing here is hand-written: each log is the
captured stdout of the command named in it.

| # | scenario | command | expected | result | log |
|---|---|---|---|---|---|
| 01 | **attack the SQL guard** | `python -m src.run_pipeline guards` | every hostile input refused **with the right code** | **14/14 refused, 0 problems**, exit 0 | `01_guards.log` |
| 02 | score the assistant | `python -m src.run_pipeline ask-eval --set both` | golden passes, held-out reported | golden **30/30**, held-out **2/8 (25%)** | `02_eval.log` |
| 03 | ask real questions via CLI | `python -m src.run_pipeline ask "<q>" --offline` | answers where data exists, declines where it does not | 3 answered, 2 declined (`cannot_answer`), exit 0/3 | `03_ask_cli.log` |
| 04 | render the new pages | `streamlit.testing.v1.AppTest` | no exception, a real answer, a visible refusal | **no exceptions**, 20 rows verified, refusal shown as a warning | `04_pages.log` |
| 05 | tests + lint | `pytest tests/test_genai.py -q` · `pytest -q` · `ruff check .` | all green | **37 passed**, **192 passed**, clean | `05_tests_and_lint.log` |

Full scorecard (both sets, every question): `reports/genai/scorecard.md`.

## What each log proves

**`01_guards.log`** — the control that matters. Fourteen inputs that a naive keyword filter would let
through or block by accident, each refused by *parsing* rather than pattern-matching:

```
SELECT 1; DROP TABLE main_gold.fact_orders      -> multi_statement
SELECT * FROM read_csv_auto('/etc/passwd')     -> unknown_relation
SELECT * FROM main_bronze.orders               -> schema
SELECT customer_zip_code FROM …                -> unknown_column
SELECT order_id FROM … LIMIT 5                 -> identifier_leak
SELECT * FROM ml_delivery_risk_features        -> unknown_relation
```

The command exits non-zero on a single pass-through, so this is a gate and not a demo.

**`02_eval.log`** — two numbers, deliberately unequal. **30/30** on the golden set the routing table
was developed against; **2/8** on held-out paraphrases written afterwards and run once. Only the second
describes generalisation, and it is the one the README and the summary lead with. The scorecard scores
each question twice — intent *and* result equality against independently written SQL — so a confident
answer to the wrong question fails even when the SQL was valid.

**`03_ask_cli.log`** — the pipeline end to end from the shell. "Which states have the worst late
delivery rate?" answers **AL 23.93%** (20 rows, verified) — the same number `late_share_by_state` gives
in the KPI layer. "What is the profit margin by category?" and "Forecast next year's GMV" return
`cannot_answer`, not a fabricated query: no cost column and no future data exist anywhere in this
warehouse.

**`04_pages.log`** — both new pages render without an exception, and the *behaviour* is pinned: a real
question produces a verified 20-row answer with metrics, and an unanswerable one produces a visible
warning. This log also caused a real bug to be fixed — the governance page closed the shared cached
connection, so the Ask page failed whenever it rendered second. The fix and its regression test
(`test_ask_page_still_works_after_the_governance_page`) are in the commit.

**`05_tests_and_lint.log`** — 37 GenAI tests: the hostile corpus as a parametrised control, PII and
identifier policy, catalogue-from-warehouse, retry behaviour, verification, ledger durability across a
Supabase outage, golden + held-out scoring, and both pages. 192 in the full suite, so Phases 1–4 did
not regress.

## Reproduce

```bash
python -m src.run_pipeline guards
python -m src.run_pipeline ask-eval --set both --out reports/genai/scorecard.md
python -m src.run_pipeline ask "Which states have the worst late delivery rate?" --offline
.venv/bin/streamlit run app/streamlit_app.py   # pages 6 (Ask) and 7 (Governance)
```
