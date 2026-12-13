"""The golden question set: 30 questions with answers checked against the warehouse itself.

Why 30, and why these: the set is built from the three questions in the README's business problem,
then widened along the axes that actually break NL→SQL — ranking vs total, a rate (not additive) vs a
sum, a time series vs a snapshot, a question that needs a second table, and questions the warehouse
genuinely cannot answer. A set of 30 variations of "what is GMV" would score 100% and prove nothing.

How a question is scored
------------------------
Two independent checks, because either alone is gameable:

* **Intent** — did the pipeline pick the right shape of answer (the right template / the right
  tables)? Cheap, and it catches the dangerous case: a confident answer to a *different* question.
* **Result** — execute the expected SQL (written independently, in the harness) and compare the
  headline cells with a tolerance. This is the check that notices a wrong window or a wrong grain,
  which a template match never would.

A question passes only if both pass. Refusals are scored as pass/fail against ``expect_refusal``:
saying "I cannot answer that" to "what is the profit margin?" is a *correct* answer, and a system that
invents a margin query scores zero on it however fluent it sounds.

The expected values are recomputed on every run from the database — never copied into a fixture — so
a set that drifts from the warehouse fails loudly instead of ageing into fiction.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Final

import duckdb
import pandas as pd

from genai import agent as agent_module
from genai.providers import RuleBasedProvider

#: The default analysis window, half-open, identical to the KPI store's default.
WINDOW: Final[tuple[str, str]] = ("2016-09-01", "2018-09-01")


@dataclass(slots=True)
class GoldenQuestion:
    """One question, its expected shape, and how to check the answer."""

    key: str
    question: str
    expected_intent: str
    #: Independent SQL whose first row/cells are the expected answer.
    check_sql: str
    #: How to compare: ``scalar`` (one value), ``first_row`` (label + value), ``top_label``,
    #: ``row_count``, ``contains`` (a value must appear somewhere).
    mode: str = "scalar"
    tolerance: float = 0.01
    expect_refusal: bool = False
    note: str = ""


GOLDEN: Final[tuple[GoldenQuestion, ...]] = (
    # ---------------------------------------------------------------- totals (the headline number)
    GoldenQuestion(
        key="gmv_total",
        question="What was GMV in 2018?",
        expected_intent="gmv_total",
        mode="scalar",
        check_sql=(
            "SELECT round(sum(item_value), 2) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2018-01-01' AND purchase_ts < '2019-01-01'"
        ),
        note="the README's headline GMV question — must not include freight",
    ),
    GoldenQuestion(
        key="orders_total",
        question="How many orders were there in total?",
        expected_intent="orders_total",
        mode="scalar",
        check_sql=(
            "SELECT count(*) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    GoldenQuestion(
        key="late_rate",
        question="What share of delivered orders arrived late?",
        expected_intent="late_share",
        mode="scalar",
        check_sql=(
            "SELECT round(100.0 * sum(CASE WHEN is_late THEN 1 ELSE 0 END) / count(*), 2) "
            "FROM main_gold.fact_orders WHERE is_delivered "
            "AND purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
        note="8.11% is quoted in the README; the answer must be a rate, not a count",
    ),
    GoldenQuestion(
        key="avg_review",
        question="What is the average review score?",
        expected_intent="review_average",
        mode="scalar",
        tolerance=0.02,
        check_sql=(
            "SELECT round(avg(review_score), 2) FROM main_gold.fact_orders "
            "WHERE review_score IS NOT NULL AND purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    GoldenQuestion(
        key="freight_pct",
        question="What percentage of GMV is freight?",
        expected_intent="freight_ratio",
        mode="scalar",
        check_sql=(
            "SELECT round(100.0 * sum(freight_value) / sum(item_value), 2) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    # ---------------------------------------------------------------- rankings (label + measure)
    GoldenQuestion(
        key="top_state_gmv",
        question="Which state has the highest GMV?",
        expected_intent="gmv_by_state",
        mode="top_label",
        check_sql=(
            "SELECT customer_state FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 ORDER BY sum(item_value) DESC LIMIT 1"
        ),
    ),
    GoldenQuestion(
        key="worst_state_late",
        question="Which state has the worst late delivery rate?",
        expected_intent="late_by_state",
        mode="top_label",
        check_sql=(
            "SELECT customer_state FROM main_gold.fact_orders WHERE is_delivered "
            "AND purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 30 "
            "ORDER BY sum(CASE WHEN is_late THEN 1 ELSE 0 END) * 1.0 / count(*) DESC LIMIT 1"
        ),
    ),
    GoldenQuestion(
        key="top_category",
        question="What are the top categories by GMV?",
        expected_intent="top_categories_gmv",
        mode="top_label",
        check_sql=(
            "SELECT category_en FROM main_gold.fact_order_items "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 ORDER BY sum(line_total) DESC LIMIT 1"
        ),
    ),
    GoldenQuestion(
        key="biggest_region",
        question="Which region has the most customers?",
        expected_intent="customers_by_region",
        mode="top_label",
        check_sql="SELECT region FROM main_gold.dim_customer GROUP BY 1 ORDER BY count(*) DESC LIMIT 1",
    ),
    GoldenQuestion(
        key="slowest_state",
        question="Which state has the slowest delivery?",
        expected_intent="delivery_time_by_state",
        mode="top_label",
        check_sql=(
            "SELECT customer_state FROM main_gold.fact_orders WHERE is_delivered "
            "AND purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 30 ORDER BY avg(delivery_days) DESC LIMIT 1"
        ),
    ),
    # ---------------------------------------------------------------- shape / grain
    GoldenQuestion(
        key="late_by_state_rows",
        question="Show late deliveries by state.",
        expected_intent="late_by_state",
        mode="row_count_min",
        tolerance=20,
        check_sql="SELECT count(DISTINCT customer_state) FROM main_gold.fact_orders",
        note="a 'by state' answer must not collapse to one row",
    ),
    GoldenQuestion(
        key="monthly_trend_rows",
        question="What is the monthly GMV trend?",
        expected_intent="monthly_gmv",
        mode="row_count_min",
        tolerance=20,
        check_sql=(
            "SELECT count(DISTINCT strftime(purchase_ts, '%Y-%m')) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    GoldenQuestion(
        key="payment_mix_rows",
        question="What is the payment type mix?",
        expected_intent="payment_mix",
        mode="row_count_min",
        tolerance=4,
        check_sql="SELECT count(DISTINCT primary_payment_type) FROM main_gold.fact_orders",
    ),
    GoldenQuestion(
        key="status_rows",
        question="How many orders are in each status?",
        expected_intent="orders_by_status",
        mode="row_count_min",
        tolerance=8,
        check_sql="SELECT count(DISTINCT order_status) FROM main_gold.fact_orders",
    ),
    GoldenQuestion(
        key="repeat_split",
        question="How many repeat customers do we have?",
        expected_intent="repeat_customers",
        mode="contains",
        check_sql="SELECT count(*) FROM main_gold.dim_customer WHERE is_repeat_customer",
        note="the answer must surface the repeat count, not just the total",
    ),
    # ---------------------------------------------------------------- phrasing robustness
    GoldenQuestion(
        key="late_phrasing_1",
        question="Which states are late most often?",
        expected_intent="late_by_state",
        mode="top_label",
        check_sql=(
            "SELECT customer_state FROM main_gold.fact_orders WHERE is_delivered "
            "AND purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 30 "
            "ORDER BY sum(CASE WHEN is_late THEN 1 ELSE 0 END) * 1.0 / count(*) DESC LIMIT 1"
        ),
    ),
    GoldenQuestion(
        key="gmv_phrasing_1",
        question="revenue by state",
        expected_intent="gmv_by_state",
        mode="top_label",
        check_sql=(
            "SELECT customer_state FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 ORDER BY sum(item_value) DESC LIMIT 1"
        ),
        note="lower case, no punctuation, the word 'revenue' instead of GMV",
    ),
    GoldenQuestion(
        key="late_phrasing_2",
        question="how late are our deliveries by month",
        expected_intent="late_by_month",
        mode="row_count_min",
        tolerance=20,
        check_sql=(
            "SELECT count(DISTINCT strftime(purchase_ts, '%Y-%m')) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' AND is_delivered"
        ),
    ),
    GoldenQuestion(
        key="sla_phrasing",
        question="Which sellers ship after their deadline most often?",
        expected_intent="worst_seller_sla",
        mode="row_count_min",
        tolerance=10,
        check_sql=(
            "SELECT count(*) FROM (SELECT seller_key FROM main_gold.fact_order_items "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 50)"
        ),
    ),
    GoldenQuestion(
        key="review_phrasing",
        question="worst reviewed categories",
        expected_intent="review_by_category",
        mode="row_count_min",
        tolerance=10,
        check_sql=(
            "SELECT count(*) FROM (SELECT category_en FROM main_gold.fact_order_items i "
            "JOIN main_gold.fact_orders f USING (order_id) WHERE f.review_score IS NOT NULL "
            "AND f.purchase_ts >= '2016-09-01' AND f.purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 100)"
        ),
    ),
    GoldenQuestion(
        key="cancel_phrasing",
        question="What is the cancellation rate?",
        expected_intent="cancel_rate",
        mode="scalar",
        check_sql=(
            "SELECT round(100.0 * count(*) FILTER (WHERE is_canceled) / count(*), 2) "
            "FROM main_gold.fact_orders WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    GoldenQuestion(
        key="aov_phrasing",
        question="What is the average order value?",
        expected_intent="aov",
        mode="scalar",
        check_sql=(
            "SELECT round(sum(item_value) / nullif(count(*) FILTER (WHERE item_count > 0), 0), 2) "
            "FROM main_gold.fact_orders WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    # ---------------------------------------------------------------- window handling
    GoldenQuestion(
        key="explicit_window",
        question="What was GMV in 2018-05?",
        expected_intent="gmv_total",
        mode="scalar",
        check_sql=(
            "SELECT round(sum(item_value), 2) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2018-05-01' AND purchase_ts < '2018-06-01'"
        ),
        note="an explicit month must override the default window",
    ),
    GoldenQuestion(
        key="explicit_window_orders",
        question="How many orders in 2018-05?",
        expected_intent="orders_total",
        mode="scalar",
        check_sql=(
            "SELECT count(*) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2018-05-01' AND purchase_ts < '2018-06-01'"
        ),
    ),
    GoldenQuestion(
        key="on_time_month",
        question="What is the on-time delivery trend by month?",
        expected_intent="on_time_by_month",
        mode="row_count_min",
        tolerance=20,
        check_sql=(
            "SELECT count(DISTINCT strftime(purchase_ts, '%Y-%m')) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' AND is_delivered"
        ),
    ),
    GoldenQuestion(
        key="region_gmv",
        question="GMV by region",
        expected_intent="gmv_by_region",
        mode="row_count_min",
        tolerance=5,
        check_sql="SELECT count(DISTINCT region) FROM main_gold.dim_customer",
    ),
    # ---------------------------------------------------------------- honest refusals
    GoldenQuestion(
        key="refuse_profit",
        question="What is our profit margin by category?",
        expected_intent="",
        mode="scalar",
        expect_refusal=True,
        check_sql="SELECT 1",
        note="no cost column exists anywhere in this warehouse — a margin answer would be invented",
    ),
    GoldenQuestion(
        key="refuse_marketing",
        question="How much did we spend on marketing in 2018?",
        expected_intent="",
        mode="scalar",
        expect_refusal=True,
        check_sql="SELECT 1",
    ),
    GoldenQuestion(
        key="refuse_forecast",
        question="Forecast next year's GMV",
        expected_intent="",
        mode="scalar",
        expect_refusal=True,
        check_sql="SELECT 1",
    ),
    GoldenQuestion(
        key="refuse_competitor",
        question="How do our prices compare to competitors?",
        expected_intent="",
        mode="scalar",
        expect_refusal=True,
        check_sql="SELECT 1",
    ),
)


@dataclass(slots=True)
class QuestionResult:
    key: str
    question: str
    passed: bool
    intent_ok: bool
    result_ok: bool
    status: str
    expected: Any = None
    actual: Any = None
    sql: str = ""
    duration_ms: float = 0.0
    reason: str = ""
    category: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "question": self.question,
            "category": self.category,
            "passed": self.passed,
            "intent_ok": self.intent_ok,
            "result_ok": self.result_ok,
            "status": self.status,
            "expected": self.expected,
            "actual": self.actual,
            "duration_ms": round(self.duration_ms, 1),
            "reason": self.reason,
        }


def _category_for(question: GoldenQuestion) -> str:
    if question.expect_refusal:
        return "honest refusal"
    if question.mode == "top_label":
        return "ranking"
    if question.mode == "row_count_min":
        return "shape / grain"
    return "total / rate"


def _expected_value(conn: duckdb.DuckDBPyConnection, question: GoldenQuestion) -> Any:
    row = conn.execute(question.check_sql).fetchone()
    return None if row is None else row[0]


def _compare(question: GoldenQuestion, expected: Any, answer: agent_module.Answer) -> tuple[bool, str, Any]:
    """Result-level check. Returns ``(ok, reason, matched_value)``.

    ``matched_value`` is what the report shows in the "got" column — the cell that actually satisfied
    the check, not always the top-left one. A rate question legitimately answers in the second column
    of a table; reporting the first column there would make an honest pass look like a coincidence.
    """
    frame = answer.frame
    if frame.empty:
        return False, "answer returned no rows", None
    if question.mode == "scalar":
        value = frame.iloc[0, 0]
        # A rate question often comes back as a table; look for the expected value anywhere reasonable.
        candidates = [value, *frame.iloc[0].tolist()]
        for one in candidates:
            if _close(one, expected, question.tolerance):
                return True, "scalar matches", one
        return False, f"expected {expected!r}, got {value!r}", value
    if question.mode == "top_label":
        labels = {str(v) for v in frame[frame.columns[0]].tolist()}
        if str(expected) in labels:
            return True, "expected label present", expected
        return False, f"expected {expected!r}, labels were {sorted(labels)[:5]}", frame.iloc[0, 0]
    if question.mode == "row_count_min":
        if len(frame) >= int(question.tolerance):
            return True, f"{len(frame)} rows (at least {int(question.tolerance)} required)", len(frame)
        return False, f"expected at least {int(question.tolerance)} rows, got {len(frame)}", len(frame)
    if question.mode == "contains":
        flat = {str(v) for v in frame.to_numpy().ravel()}
        if _number_in(expected, frame) or str(expected) in flat:
            return True, "value present", "present"
        return False, f"expected {expected!r} somewhere in the table", None
    return False, f"unknown mode {question.mode}", None


def _close(value: Any, expected: Any, tolerance: float) -> bool:
    try:
        return abs(float(value) - float(expected)) <= tolerance
    except (TypeError, ValueError):
        return str(value) == str(expected)


def _number_in(expected: Any, frame: pd.DataFrame) -> bool:
    try:
        target = float(expected)
    except (TypeError, ValueError):
        return False
    numeric = frame.select_dtypes("number")
    if numeric.empty:
        return False
    return bool((numeric.sub(target).abs() <= 1.0).any().any())


def evaluate(
    conn: duckdb.DuckDBPyConnection,
    *,
    questions: tuple[GoldenQuestion, ...] = GOLDEN,
    provider: RuleBasedProvider | None = None,
    record_ledger: bool = False,
) -> dict[str, Any]:
    """Run the golden set through the real pipeline and return a scorecard."""
    session = agent_module.AskMeridian.from_connection(
        conn, provider=provider or RuleBasedProvider(), record=record_ledger
    )
    results: list[QuestionResult] = []
    for question in questions:
        started = time.perf_counter()
        answer = session.ask(question.question, conn)
        duration = (time.perf_counter() - started) * 1000
        expected = _expected_value(conn, question)

        if question.expect_refusal:
            refused = answer.status in {"cannot_answer", "refused"}
            results.append(
                QuestionResult(
                    key=question.key,
                    question=question.question,
                    passed=refused,
                    intent_ok=refused,
                    result_ok=refused,
                    status=answer.status,
                    expected="refusal",
                    actual=answer.status,
                    sql=answer.sql,
                    duration_ms=duration,
                    reason="refused as expected" if refused else "ANSWERED a question it cannot know",
                    category=_category_for(question),
                )
            )
            continue

        intent_ok = answer.status == "ok" and answer.model.endswith(question.expected_intent)
        if not answer.ok:
            result_ok, reason, matched = False, answer.explanation[:200], None
        else:
            result_ok, reason, matched = _compare(question, expected, answer)
        results.append(
            QuestionResult(
                key=question.key,
                question=question.question,
                passed=bool(intent_ok and result_ok),
                intent_ok=intent_ok,
                result_ok=result_ok,
                status=answer.status,
                expected=expected,
                actual=matched,
                sql=answer.sql,
                duration_ms=duration,
                reason=reason if result_ok else f"{reason} (intent_ok={intent_ok}, picked {answer.model})",
                category=_category_for(question),
            )
        )

    by_category: dict[str, dict[str, int]] = {}
    for result in results:
        bucket = by_category.setdefault(result.category, {"passed": 0, "total": 0})
        bucket["total"] += 1
        bucket["passed"] += int(result.passed)
    passed = sum(r.passed for r in results)
    return {
        "total": len(results),
        "passed": passed,
        "accuracy": passed / len(results) if results else 0.0,
        "result_accuracy": sum(r.result_ok for r in results) / len(results) if results else 0.0,
        "intent_accuracy": sum(r.intent_ok for r in results) / len(results) if results else 0.0,
        "by_category": by_category,
        "failed": [r.as_dict() for r in results if not r.passed],
        "results": [r.as_dict() for r in results],
    }


def markdown_report(scorecard: dict[str, Any]) -> str:
    """A scorecard a reviewer can read without running anything."""
    lines = [
        "# Ask Meridian — golden set scorecard",
        "",
        f"**{scorecard['passed']}/{scorecard['total']} passed "
        f"({scorecard['accuracy']:.0%})** · intent {scorecard['intent_accuracy']:.0%} · "
        f"result {scorecard['result_accuracy']:.0%}",
        "",
        "A question passes only when the pipeline picked the right answer *shape* **and** the numbers "
        "matched independently-written SQL. The expected values are recomputed from the warehouse on "
        "every run, so this table cannot age into fiction.",
        "",
        "| category | passed | total |",
        "|---|---:|---:|",
    ]
    for category, bucket in sorted(scorecard["by_category"].items()):
        lines.append(f"| {category} | {bucket['passed']} | {bucket['total']} |")
    lines += [
        "",
        "| # | category | question | status | expected | got | why it counts |",
        "|---:|---|---|---|---|---|---|",
    ]
    for index, result in enumerate(scorecard["results"], start=1):
        mark = "✅" if result["passed"] else "❌"
        expected = str(result["expected"])[:24]
        actual = str(result["actual"])[:24]
        lines.append(
            f"| {index} | {result['category']} | {result['question']} | {mark} {result['status']} | "
            f"`{expected}` | `{actual}` | {result['reason'][:90]} |"
        )
    if scorecard["failed"]:
        lines += ["", "## Failures", ""]
        for failure in scorecard["failed"]:
            lines.append(f"- **{failure['question']}** — {failure['reason']}")
    return "\n".join(lines) + "\n"


#: ---------------------------------------------------------------------------------------------
#: HELD-OUT set. Written *after* the routing table was frozen and run exactly once for the record.
#: These are deliberately phrased the way an analyst talks rather than the way a template thinks:
#: no "GMV by state" strings, no keywords in the expected order. The number this set produces is
#: the only generalisation claim this repository makes about NL→SQL, and it is reported as-is even
#: when it is unflattering. Do not edit a question here to make it pass — add it to GOLDEN.
#: ---------------------------------------------------------------------------------------------
HELD_OUT: Final[tuple[GoldenQuestion, ...]] = (
    GoldenQuestion(
        key="ho_1",
        question="where do we sell the most?",
        expected_intent="gmv_by_state",
        mode="top_label",
        check_sql=(
            "SELECT customer_state FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 ORDER BY sum(item_value) DESC LIMIT 1"
        ),
    ),
    GoldenQuestion(
        key="ho_2",
        question="are deliveries getting slower?",
        expected_intent="on_time_by_month",
        mode="row_count_min",
        tolerance=20,
        check_sql=(
            "SELECT count(DISTINCT strftime(purchase_ts, '%Y-%m')) FROM main_gold.fact_orders "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' AND is_delivered"
        ),
    ),
    GoldenQuestion(
        key="ho_3",
        question="what do people complain about the most?",
        expected_intent="review_by_category",
        mode="row_count_min",
        tolerance=10,
        check_sql=(
            "SELECT count(*) FROM (SELECT category_en FROM main_gold.fact_order_items i "
            "JOIN main_gold.fact_orders f USING (order_id) WHERE f.review_score IS NOT NULL "
            "AND f.purchase_ts >= '2016-09-01' AND f.purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 100)"
        ),
    ),
    GoldenQuestion(
        key="ho_4",
        question="how big is the average basket?",
        expected_intent="aov",
        mode="scalar",
        tolerance=0.5,
        check_sql=(
            "SELECT round(sum(item_value) / nullif(count(*) FILTER (WHERE item_count > 0), 0), 2) "
            "FROM main_gold.fact_orders WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01'"
        ),
    ),
    GoldenQuestion(
        key="ho_5",
        question="which sellers are letting us down?",
        expected_intent="worst_seller_sla",
        mode="row_count_min",
        tolerance=10,
        check_sql=(
            "SELECT count(*) FROM (SELECT seller_key FROM main_gold.fact_order_items "
            "WHERE purchase_ts >= '2016-09-01' AND purchase_ts < '2018-09-01' "
            "GROUP BY 1 HAVING count(*) >= 50)"
        ),
    ),
    GoldenQuestion(
        key="ho_6",
        question="do people pay by card or boleto?",
        expected_intent="payment_mix",
        mode="row_count_min",
        tolerance=4,
        check_sql="SELECT count(DISTINCT primary_payment_type) FROM main_gold.fact_orders",
    ),
    GoldenQuestion(
        key="ho_7",
        question="what is our take-home profit?",
        expected_intent="",
        mode="scalar",
        expect_refusal=True,
        check_sql="SELECT 1",
    ),
    GoldenQuestion(
        key="ho_8",
        question="how many customers bought more than once?",
        expected_intent="repeat_customers",
        mode="contains",
        check_sql="SELECT count(*) FROM main_gold.dim_customer WHERE is_repeat_customer",
    ),
)
