# Ask Meridian — design note

A natural-language interface to a warehouse is easy to demo and hard to make trustworthy. The failure
that matters is not an exception: it is **a fluent, plausible answer to a slightly different question**.
This note explains the five decisions that exist to make that failure loud instead of silent, and
states the measured limits of what is here.

---

## 1. The pipeline, and why each stage can refuse

```
question
   │
   ├─ catalogue   schema + metric definitions generated from the live warehouse
   │              (ml_* feature tables excluded — they hold predictions, not facts)
   │
   ├─ provider    Gemini · Hugging Face · Ollama · offline rule engine
   │              returns SQL or CANNOT_ANSWER; nothing else is accepted
   │
   ├─ guard       parse (sqlglot) → exactly one SELECT → allow-listed relations,
   │              columns and functions → no person identifiers → row cap → deadline
   │
   ├─ execute     read-only connection, worker thread with a timeout
   │
   ├─ verify      empty result? all-NULL? a "by state" answer with one row?
   │              → the table is shown WITH the warning, never silently
   │
   └─ ledger      every question, refusal and SQL is appended before the call returns
```

Each arrow can stop the request. That is the point: the stages are not a chain of transformations that
must succeed, they are five chances to say "no, and here is why".

## 2. The guard parses; it does not pattern-match

The temptation is `if "drop" in sql.lower(): reject()`. That is defeated by `DrOp`, by a comment, by
`SELECT 1; DROP …`, and by a unicode homoglyph. The guard parses with sqlglot and then walks the AST:

* **Statement count.** `SELECT 1; DROP TABLE x` parses to three nodes — refused.
* **Statement type.** Only `SELECT` / `UNION` / `INTERSECT` / `EXCEPT` / `WITH` are allowed; `INSERT`,
  `UPDATE`, `DELETE`, `CREATE`, `ATTACH`, `PRAGMA` are refused by node type, not by keyword.
* **Relations.** Every `exp.Table` must be one of nine gold tables. This blocks
  `read_csv_auto('/etc/passwd')`, `read_parquet`, `duckdb_tables()`, `information_schema` and
  `main_bronze.*` — all of which are *valid SQL* and would otherwise execute.
* **Columns.** Every `exp.Column` must exist in the introspected schema, so a hallucinated column is
  caught before DuckDB raises a binder error, and the user gets "I do not have `customer_zip`" instead
  of a stack trace.
* **PII.** `zip_prefixes`, `geo_samples`, `customer_city`, `seller_city` are refused outright (ADR 0009).
* **Person identifiers.** `customer_unique_id`, `order_id`, `customer_id` cannot be projected. They may
  appear inside an aggregate — `count(distinct customer_unique_id)` is summarised, not exposed.
  **Seller and product identifiers are allowed** as group keys: "which sellers ship late?" has a
  legitimate answer that names a business entity, and GDPR's logic is about natural persons.
* **Bounds.** A missing `LIMIT` is injected; an oversized one is rewritten.

The guard is total: `AskMeridian._generate` → `validate` → `execute` is the only path, and the
execution function takes a `GuardedQuery`, not a string. There is no way to hand the connection raw SQL.

**The control is tested by attacking it.** `python -m src.run_pipeline guards` runs 14 hostile inputs
and exits non-zero if any executes. In the acceptance run: 14/14 refused with the expected code.

## 3. Verification is about shape, not truth

The guard cannot see that a valid query answered the wrong question. `verify()` looks at the *result*:

| symptom | meaning |
|---|---|
| zero rows | the filter is too narrow, or the data is absent |
| one row, one NULL | nothing matched; a measure that does not exist here |
| >50% NULLs | the join or the window is wrong |
| a ranking question answered in one row | the `GROUP BY` was dropped |
| a duplicated group key | the grouping is too coarse |

"Verified" is therefore a **weak** claim — *not obviously wrong* — and the UI says "Verified: yes",
not "Correct". Correctness is the golden set's job.

## 4. The explanation is generated deterministically

No LLM writes the summary sentence. An explanation that can hallucinate reintroduces the failure the
guard just removed. `_explain()` picks the column the question is *about* (so "late deliveries by
state" describes `late_pct`, not `delivered_orders`), states the max/min and the row count, and
**refuses to total a rate** — summing percentages is the classic dashboard error, and the same code
that makes the number is a good place to not make it.

## 5. Every question is logged, and nothing about the rows is

`genai/ledger.py` appends one JSONL row per call: question, SQL, guard code, row count, latency,
provider, feedback. Result rows are never stored — only their shape. Supabase mirroring is attempted
when configured, with a 4-second timeout; a failure is recorded as `sync_status='failed'` and counted
on the governance page rather than dropped. `supabase/schema.sql` carries the same schema with RLS so
a deployed app cannot read another session's questions.

---

## What is measured — and what is not

| claim | number | how |
|---|---|---|
| Golden set (development) | **30/30** | intent + result equality vs independently written SQL |
| Held-out paraphrases (one shot) | **2/8 (25%)** | written after routing was frozen, run once, reported as-is |
| Hostile SQL refused | **14/14** | `src.run_pipeline guards` |
| PII / identifier leaks | **0** | guard tests + the corpus |
| Ledger durability across a Supabase outage | **passes** | `test_ledger_survives_a_supabase_outage` |

**What 30/30 does not mean.** The routing table was developed against those 30 questions; the score is
a *fit*, not a generalisation estimate. The 25% on held-out paraphrases is the honest number, and it is
the reason this phase's summary says so in the first sentence rather than the last:

* "where do we sell the most?" → **declined** (no template matches; the offline provider will not guess)
* "are deliveries getting slower?" → **declined**
* "what do people complain about the most?" → **declined**
* "how big is the average basket?" → **declined** (the word "basket" is not in any pattern)

An LLM provider would answer most of these — that is precisely what it is for — but no credential
exists in this environment, so **no LLM answer quality is claimed here**. Inventing a number for it
would repeat exactly the dishonesty the Phase-4 churn model was built to avoid.

## Why the offline provider exists at all

Because a guardrail you cannot exercise without an API key is a guardrail nobody tests. The
deterministic provider makes the whole pipeline — retrieval, guard, execution, verification, logging —
runnable in CI, offline, and in this repository's acceptance evidence. It also gives the system a
*floor*: when nothing understands the question, the answer is "I cannot answer that", which is a
correct answer, and the golden set scores it as one.

## Next steps that would actually move the number

1. **LLM provider with the guard in front.** The plumbing is already there (`GeminiProvider`,
   `HuggingFaceProvider`, `OllamaProvider`, prompt with generated schema + metric definitions). The
   held-out set exists to measure it the day a key does.
2. **Schema retrieval instead of a 40-table prompt.** At nine tables it fits; at ninety it will not.
3. **Feedback → eval loop.** The ledger already records thumbs and notes; a weekly job that promotes
   corrected questions into the golden set is a small amount of code and the only way the set stays
   representative.
4. **Do not** add a "confidence" score that is not calibrated. A percentage next to a wrong answer is
   worse than no percentage.
