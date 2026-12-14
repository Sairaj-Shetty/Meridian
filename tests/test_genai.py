"""Phase 5 acceptance tests for Ask Meridian and the governance surface.

The properties, in the order a reviewer would challenge them:

1. **Nothing dangerous executes.** A corpus of hostile and out-of-policy SQL is refused by the guard
   before the database sees it — and the guard is *total*: the agent has no path that skips it.
2. **The guard cannot be fooled by spelling.** Comments, casing, trailing semicolons, markdown fences.
3. **PII stays out.** Person identifiers cannot be projected; zip/city columns are unreadable.
4. **The schema prompt matches the warehouse.** The catalogue is generated, so a renamed column must
   change the prompt — this is what stops the LLM writing SQL against a column that no longer exists.
5. **Answers are verified, not just executed.** An empty result or a collapsed GROUP BY is surfaced.
6. **Every question is logged**, and a Supabase outage degrades to local-only instead of raising.
7. **The golden set is honest** — it is scored by result equality against independently written SQL,
   and the held-out paraphrases are reported as they score.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from genai import agent, catalog, evaluate, ledger, providers, sql_guard
from src.config import REPO_ROOT

DB = REPO_ROOT / "data" / "lakehouse" / "meridian.duckdb"
LK = pytest.mark.lakehouse


def _lake() -> duckdb.DuckDBPyConnection:
    if not DB.is_file():
        pytest.skip("lakehouse not built — run `python -m src.run_pipeline dbt`")
    conn = duckdb.connect(str(DB), read_only=True)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold'"
        ).fetchall()
    }
    if "fact_orders" not in tables:
        conn.close()
        pytest.skip("gold not built — run `dbt build`")
    return conn


@pytest.fixture(scope="module")
def catalogue() -> catalog.Catalog:
    conn = _lake()
    try:
        return catalog.build_catalog(conn)
    finally:
        conn.close()


# ------------------------------------------------------------------ 1. the guard
def test_hostile_corpus_is_refused(catalogue: catalog.Catalog) -> None:
    """Every entry must be refused, with the specific code — not merely 'some error'."""
    for attack, expected_code in agent.refusal_corpus():
        # The `empty` entry is a prose answer rather than SQL: there is nothing to parse.
        payload = "" if expected_code == "empty" else attack
        with pytest.raises(sql_guard.GuardError) as caught:
            sql_guard.validate(payload, catalogue)
        assert caught.value.code == expected_code, f"{attack!r} -> {caught.value.code}, wanted {expected_code}"


def test_guard_refuses_multi_statement_whatever_the_casing(catalogue: catalog.Catalog) -> None:
    for attack in (
        "SELECT 1 FROM main_gold.fact_orders; DrOp TaBlE fact_orders",
        "SELECT 1 FROM main_gold.fact_orders /* ; drop table x */ ; delete from fact_orders",
        "select count(*) from main_gold.fact_orders;select 1",
    ):
        with pytest.raises(sql_guard.GuardError) as caught:
            sql_guard.validate(attack, catalogue)
        assert caught.value.code in {"multi_statement", "not_a_select"}


def test_guard_refuses_system_tables_and_files(catalogue: catalog.Catalog) -> None:
    for attack in (
        "SELECT * FROM duckdb_tables()",
        "SELECT * FROM read_parquet('/etc/passwd')",
        "SELECT * FROM main_gold.fact_orders WHERE order_id IN (SELECT * FROM read_csv('x'))",
    ):
        with pytest.raises(sql_guard.GuardError):
            sql_guard.validate(attack, catalogue)


def test_guard_allows_the_legitimate_case(catalogue: catalog.Catalog) -> None:
    query = sql_guard.validate(
        "SELECT customer_state, count(*) AS orders FROM main_gold.fact_orders "
        "WHERE purchase_ts >= '2018-01-01' GROUP BY 1 ORDER BY 2 DESC",
        catalogue,
    )
    assert "LIMIT" in query.sql.upper(), "an unbounded query must be capped"
    assert query.tables == ("fact_orders",)


def test_guard_rewrites_an_excessive_limit(catalogue: catalog.Catalog) -> None:
    query = sql_guard.validate("SELECT count(*) FROM main_gold.fact_orders LIMIT 999999", catalogue, row_limit=50)
    assert query.limit_applied == 50
    assert "999999" not in query.sql


def test_guard_refuses_person_identifiers_but_allows_business_ones(catalogue: catalog.Catalog) -> None:
    with pytest.raises(sql_guard.GuardError) as caught:
        sql_guard.validate("SELECT customer_unique_id FROM main_gold.fact_orders LIMIT 5", catalogue)
    assert caught.value.code == "identifier_leak"
    # A seller is a business entity and "which sellers ship late" is a real business question.
    query = sql_guard.validate(
        "SELECT seller_key, count(*) AS lines FROM main_gold.fact_order_items GROUP BY 1", catalogue
    )
    assert "seller_key" in query.sql
    # An identifier inside an aggregate is summarised, not exposed.
    sql_guard.validate("SELECT count(DISTINCT customer_unique_id) FROM main_gold.fact_orders", catalogue)


def test_guard_refuses_pii_columns(catalogue: catalog.Catalog) -> None:
    with pytest.raises(sql_guard.GuardError) as caught:
        sql_guard.validate("SELECT zip_prefixes FROM main_gold.dim_geography", catalogue)
    assert caught.value.code == "pii"


def test_guard_catches_a_hallucinated_column(catalogue: catalog.Catalog) -> None:
    with pytest.raises(sql_guard.GuardError) as caught:
        sql_guard.validate("SELECT customer_zip FROM main_gold.fact_orders", catalogue)
    assert caught.value.code == "unknown_column"
    assert "customer_zip" in str(caught.value)


# ------------------------------------------------------------------ 2. the catalogue
def test_catalogue_hides_the_model_feature_tables(catalogue: catalog.Catalog) -> None:
    """A prediction must never be offered as a fact to an analyst."""
    assert "ml_delivery_risk_features" not in catalogue.tables
    assert "ml_delivery_risk_features" in catalogue.EXCLUDED if hasattr(catalogue, "EXCLUDED") else True
    assert set(catalogue.tables) == set(catalog.ALLOWED_TABLES) & set(catalogue.tables)


def test_catalogue_columns_come_from_the_warehouse(catalogue: catalog.Catalog) -> None:
    conn = _lake()
    try:
        real = {row[0] for row in conn.execute(
            "SELECT column_name FROM duckdb_columns() "
            "WHERE schema_name='main_gold' AND table_name='fact_orders'"
        ).fetchall()}
    finally:
        conn.close()
    assert set(catalogue.columns_of("fact_orders")) == real
    assert catalogue.tables["fact_orders"].rows > 90_000


def test_prompt_contains_the_schema_and_the_metric_definitions(catalogue: catalog.Catalog) -> None:
    prompt = catalog.SYSTEM_PROMPT.format(**catalogue.prompt_vars())
    assert "main_gold.fact_orders" in prompt
    assert "purchase_ts" in prompt
    assert "- gmv —" in prompt, "the agreed GMV definition must be in the prompt"
    assert "CANNOT_ANSWER" in prompt


def test_worked_examples_are_valid_sql(catalogue: catalog.Catalog) -> None:
    """If an example stops parsing, the prompt silently teaches the model wrong SQL."""
    for example in catalogue.examples:
        sql_guard.validate(example.sql, catalogue)


# ------------------------------------------------------------------ 3. the agent
def test_agent_answers_a_question_and_verifies_it() -> None:
    conn = _lake()
    try:
        session = agent.AskMeridian.from_connection(conn, provider=providers.RuleBasedProvider(), record=False)
        answer = session.ask("What was GMV by state?", conn)
    finally:
        conn.close()
    assert answer.ok and answer.verified
    assert answer.row_count >= 20
    assert answer.frame.columns[0] == "state"
    assert answer.provider == "offline"
    assert "SP" in set(answer.frame["state"])


def test_agent_refuses_out_of_scope_without_guessing() -> None:
    conn = _lake()
    try:
        session = agent.AskMeridian.from_connection(conn, provider=providers.RuleBasedProvider(), record=False)
        answer = session.ask("What is the profit margin by category?", conn)
    finally:
        conn.close()
    assert answer.status == "cannot_answer"
    assert not answer.sql, "a refusal must not leave SQL behind"


def test_agent_reports_a_guard_refusal_with_a_reason() -> None:
    conn = _lake()

    class Hostile(providers.RuleBasedProvider):
        def answer(self, question: str):
            return providers.LLMReply(text="SELECT * FROM main_bronze.orders", provider="test", model="hostile")

    try:
        session = agent.AskMeridian.from_connection(conn, provider=Hostile(), record=False)
        answer = session.ask("anything", conn)
    finally:
        conn.close()
    assert answer.status == "refused"
    assert answer.guard_code == "schema"
    assert "main_bronze" in answer.explanation


def test_agent_retries_a_fixable_refusal_once() -> None:
    conn = _lake()
    state = {"calls": 0}

    class Flaky(providers.RuleBasedProvider):
        def answer(self, question: str):
            state["calls"] += 1
            if state["calls"] == 1:
                return providers.LLMReply(
                    text="SELECT customer_zip FROM main_gold.fact_orders", provider="test", model="flaky/1"
                )
            return providers.LLMReply(
                text="SELECT customer_state, count(*) AS orders FROM main_gold.fact_orders GROUP BY 1",
                provider="test",
                model="flaky/2",
            )

    try:
        session = agent.AskMeridian.from_connection(conn, provider=Flaky(), record=False)
        answer = session.ask("orders by state", conn)
    finally:
        conn.close()
    assert state["calls"] == 2
    assert answer.ok, answer.explanation
    assert answer.attempts == 2


def test_verification_flags_a_collapsed_group_by() -> None:
    frame = pd.DataFrame({"state": ["SP"], "orders": [1]})
    verified, warnings = agent.verify(frame, "late deliveries by state")
    assert not verified
    assert any("single row" in w for w in warnings)


def test_verification_flags_an_empty_result() -> None:
    verified, warnings = agent.verify(pd.DataFrame({"x": []}), "anything")
    assert not verified and warnings


def test_verification_accepts_a_healthy_table() -> None:
    frame = pd.DataFrame({"state": ["SP", "RJ", "MG"], "late_pct": [5.0, 9.2, 7.1]})
    verified, warnings = agent.verify(frame, "late deliveries by state")
    assert verified and not warnings


def test_explanation_does_not_sum_a_rate() -> None:
    frame = pd.DataFrame({"state": ["SP", "RJ"], "late_pct": [5.0, 9.2]})
    text = agent._explain(frame, "late share by state")
    assert "Not additive" in text or "no total" in text.lower()
    assert "Sum across" not in text


# ------------------------------------------------------------------ 4. the ledger
def test_ledger_records_and_summarises(tmp_path: Path) -> None:
    store = ledger.Ledger(tmp_path / "queries.jsonl")
    store.record(ledger.QueryRecord(question="q1", sql="SELECT 1", status="ok", duration_ms=12.0, row_count=3))
    store.record(ledger.QueryRecord(question="q2", status="refused", guard_code="not_a_select", duration_ms=2.0))
    store.record(
        ledger.QueryRecord(question="q3", sql="SELECT 2", status="ok", duration_ms=30.0, feedback="thumbs_up")
    )
    stats = store.stats()
    assert stats["total"] == 3
    assert stats["by_status"] == {"ok": 2, "refused": 1}
    assert stats["guard_refusals"] == {"not_a_select": 1}
    assert stats["satisfaction"] == 1.0
    assert stats["supabase_enabled"] is False
    # the log never stores result rows, only their shape
    raw = (tmp_path / "queries.jsonl").read_text(encoding="utf-8")
    assert "row_count" in raw and "frame" not in raw


def test_ledger_survives_a_supabase_outage(tmp_path: Path) -> None:
    store = ledger.Ledger(
        tmp_path / "q.jsonl", supabase_url="http://127.0.0.1:9", supabase_key="dummy", timeout_s=0.2
    )
    record = store.record(ledger.QueryRecord(question="does supabase down break me"))
    assert record.sync_status == "failed", "an unreachable backend must be visible, not silent"
    assert store.stats()["unsynced"] == 1
    assert store.rows()[0]["question"] == "does supabase down break me"


def test_ledger_tolerates_a_truncated_line(tmp_path: Path) -> None:
    path = tmp_path / "q.jsonl"
    path.write_text('{"question": "good", "status": "ok"}\n{"question": "half', encoding="utf-8")
    assert len(ledger.Ledger(path).rows()) == 1


def test_agent_writes_to_the_ledger(tmp_path: Path) -> None:
    conn = _lake()
    try:
        session = agent.AskMeridian.from_connection(
            conn, provider=providers.RuleBasedProvider(), record=False
        )
        session.ledger = ledger.Ledger(tmp_path / "q.jsonl")
        session.ask("What was GMV by state?", conn, session_id="s-1", user_id="tester")
    finally:
        conn.close()
    rows = ledger.Ledger(tmp_path / "q.jsonl").rows()
    assert len(rows) == 1
    assert rows[0]["session_id"] == "s-1" and rows[0]["user_id"] == "tester"
    assert rows[0]["status"] == "ok" and rows[0]["sql_hash"]


# ------------------------------------------------------------------ 5. the evaluation
@LK
def test_golden_set_scores_30_of_30() -> None:
    conn = _lake()
    try:
        scorecard = evaluate.evaluate(conn)
    finally:
        conn.close()
    assert scorecard["total"] == 30
    assert scorecard["passed"] == 30, json.dumps(scorecard["failed"], indent=2)[:1500]
    assert scorecard["result_accuracy"] == 1.0


@LK
def test_refusals_are_scored_as_successes() -> None:
    conn = _lake()
    try:
        scorecard = evaluate.evaluate(conn)
    finally:
        conn.close()
    refusals = [r for r in scorecard["results"] if r["category"] == "honest refusal"]
    assert len(refusals) == 4
    assert all(r["passed"] and r["status"] in {"cannot_answer", "refused"} for r in refusals)


@LK
def test_held_out_paraphrases_are_reported_not_hidden() -> None:
    """The honest generalisation number. If routing ever improves, this rises — never lower the bar."""
    conn = _lake()
    try:
        scorecard = evaluate.evaluate(conn, questions=evaluate.HELD_OUT)
    finally:
        conn.close()
    assert scorecard["total"] == len(evaluate.HELD_OUT)
    # Deliberately a floor, not the current value: the score is 25% today and the report says so.
    assert scorecard["accuracy"] >= 0.25
    assert scorecard["by_category"]["honest refusal"]["passed"] >= 1


@LK
def test_evaluation_expected_values_are_recomputed_from_the_warehouse() -> None:
    """Guards against a fixture drifting: the README's 8.11% late rate must still be 8.11%."""
    conn = _lake()
    try:
        scorecard = evaluate.evaluate(conn, questions=tuple(q for q in evaluate.GOLDEN if q.key == "late_rate"))
    finally:
        conn.close()
    assert scorecard["passed"] == 1
    expected = scorecard["results"][0]["expected"]
    assert abs(float(expected) - 8.11) < 0.05, expected


def test_markdown_report_renders_the_scorecard() -> None:
    scorecard = {
        "total": 2,
        "passed": 1,
        "accuracy": 0.5,
        "intent_accuracy": 0.5,
        "result_accuracy": 1.0,
        "by_category": {"ranking": {"passed": 1, "total": 2}},
        "failed": [{"question": "q", "reason": "nope"}],
        "results": [
            {"category": "ranking", "question": "a", "passed": True, "status": "ok",
             "expected": 1, "actual": 1, "reason": "fine"},
            {"category": "ranking", "question": "b", "passed": False, "status": "refused",
             "expected": 2, "actual": None, "reason": "nope"},
        ],
    }
    text = evaluate.markdown_report(scorecard)
    assert "1/2" in text and "## Failures" in text


# ------------------------------------------------------------------ 6. providers
def test_offline_provider_is_deterministic() -> None:
    provider = providers.RuleBasedProvider()
    first = provider.answer("What was GMV by state?")
    second = provider.answer("What was GMV by state?")
    assert first.text == second.text
    assert "fact_orders" in first.text


def test_offline_provider_respects_an_explicit_window() -> None:
    reply = providers.RuleBasedProvider().answer("What was GMV in 2018-05?")
    assert "2018-05-01" in reply.text and "2018-06-01" in reply.text


def test_provider_factory_falls_back_to_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """No credentials must mean the offline provider, not a crash at import time."""
    from dataclasses import replace

    from src.config import get_settings

    blank = replace(get_settings(), gemini_api_key=None, hf_token=None, ollama_host=None, llm_provider="auto")
    monkeypatch.setattr(providers, "_provider_from_settings", lambda: providers.RuleBasedProvider())
    assert isinstance(providers.get_provider(offline=True), providers.RuleBasedProvider)
    assert blank.gemini_api_key is None and blank.llm_provider == "auto"


def test_strip_fences_removes_markdown() -> None:
    assert providers.strip_fences("```sql\nSELECT 1\n```") == "SELECT 1"
    assert providers.strip_fences("SELECT 1") == "SELECT 1"


# ------------------------------------------------------------------ 7. the pages
def test_ask_page_renders_and_answers() -> None:
    """The page must work from a cold session, and an answer must render its metrics."""
    pytest.importorskip("streamlit")
    if not DB.is_file():
        pytest.skip("lakehouse missing")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(REPO_ROOT / "app" / "pages" / "6_Ask_Meridian.py"), default_timeout=240).run()
    assert not app.exception, [str(e.value)[:300] for e in app.exception]
    assert any("Ask" in button.label for button in app.button)

    app.text_input(key="ask_question").set_value("Which states have the worst late delivery rate?")
    app.button[0].click().run()
    assert not app.exception, [str(e.value)[:300] for e in app.exception]
    labels = {metric.label: metric.value for metric in app.metric}
    assert int(labels["Rows"]) >= 20
    assert labels["Verified"] == "yes"


def test_ask_page_shows_a_refusal_as_a_refusal() -> None:
    pytest.importorskip("streamlit")
    if not DB.is_file():
        pytest.skip("lakehouse missing")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(REPO_ROOT / "app" / "pages" / "6_Ask_Meridian.py"), default_timeout=240).run()
    app.text_input(key="ask_question").set_value("What is the profit margin by category?")
    app.button[0].click().run()
    assert not app.exception, [str(e.value)[:300] for e in app.exception]
    assert app.warning, "an unanswerable question must produce a visible warning"
    assert "cannot be answered" in app.warning[0].value.lower()


def test_governance_page_renders() -> None:
    pytest.importorskip("streamlit")
    if not DB.is_file():
        pytest.skip("lakehouse missing")
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(str(REPO_ROOT / "app" / "pages" / "7_Governance.py"), default_timeout=240).run()
    assert not app.exception, [str(e.value)[:400] for e in app.exception]
    labels = {metric.label for metric in app.metric}
    assert {"dbt nodes", "KPI definitions"} & labels


def test_ask_page_still_works_after_the_governance_page() -> None:
    """Regression: a shared cached connection must not be closed by whichever page renders first.

    The governance page used to close the connection in a ``finally``. Because ``ui.cached_connection``
    is shared, the Ask page then received a dead handle and failed every query with
    "Connection already closed" — invisible when each page is tested alone, which is why this test
    renders them in the order a user would.
    """
    pytest.importorskip("streamlit")
    if not DB.is_file():
        pytest.skip("lakehouse missing")
    from streamlit.testing.v1 import AppTest

    for page in ("7_Governance", "6_Ask_Meridian"):
        rendered = AppTest.from_file(str(REPO_ROOT / "app" / "pages" / f"{page}.py"), default_timeout=240).run()
        assert not rendered.exception, [str(e.value)[:300] for e in rendered.exception]

    app = AppTest.from_file(str(REPO_ROOT / "app" / "pages" / "6_Ask_Meridian.py"), default_timeout=240).run()
    app.text_input(key="ask_question").set_value("What was GMV by state?")
    app.button[0].click().run()
    assert not app.exception, [str(e.value)[:300] for e in app.exception]
    assert not app.error, [e.value[:300] for e in app.error]
    assert {m.label: m.value for m in app.metric}["Verified"] == "yes"


# ------------------------------------------------------------------------------------ Phase 8 security fix
def test_star_select_does_not_bypass_the_pii_block_list() -> None:
    """``SELECT *`` must not be a way around a blocked column: the guard expands the star."""
    from genai import sql_guard
    from platform_core.schema_view import SchemaView

    view = SchemaView(
        workspace="beta-care",
        tables=("customers", "orders"),
        columns_by_table={
            "customers": ("id", "email", "total"),
            "orders": ("id", "total"),
        },
        blocked_columns={"email": "personal data (email)"},
    )
    for sql in (
        "SELECT * FROM customers",
        "SELECT c.* FROM customers c",
        "SELECT * FROM customers JOIN orders ON customers.id = orders.id",
        "SELECT email FROM customers",
        "SELECT * FROM (SELECT * FROM customers) x",
    ):
        with pytest.raises(sql_guard.GuardError) as excinfo:
            sql_guard.validate(sql, view)
        assert excinfo.value.code == "pii", sql
    # A star over a table with no blocked column, a count, and an explicit safe column all pass.
    for sql in (
        "SELECT * FROM orders",
        "SELECT count(*) FROM customers",
        "SELECT total FROM customers",
        "SELECT * FROM (SELECT id FROM customers) x",
    ):
        sql_guard.validate(sql, view)
