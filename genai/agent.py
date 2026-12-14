"""Orchestration: question → retrieval → generation → guard → execution → verification → answer.

The pipeline is deliberately *serial and observable* rather than an "agent" in the autonomous sense.
Every stage has one job, the result records what each stage did, and a failure at any stage produces a
specific, user-readable refusal instead of a confident wrong number. That is the whole thesis of this
phase: for a business question against a warehouse, **the failure mode that matters is a plausible
answer that is subtly wrong**, not an exception.

Two stages deserve a note:

* **Verification** re-reads the executed frame and checks the answer is not degenerate: an empty
  result, a single row of all NULLs, or a group-by that returned one row where the question implies
  a ranking (e.g. "by state" returning one state). These are the failures a SQL guard cannot see —
  the SQL was valid and ran; it just answered a different question. A verified answer is labelled as
  such, and a suspicious one is shown *with the warning*, never silently.

* **Retry** is bounded at one extra attempt, and only for guard failures that a model can plausibly
  fix (unknown column, parse error). It never retries an execution error — if the warehouse refused
  the SQL, a second guess at the same query is not evidence.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Final

import duckdb
import pandas as pd

from genai import ledger as ledger_module
from genai import sql_guard
from genai.catalog import Catalog, build_catalog
from genai.providers import CANNOT_ANSWER, Provider, ProviderError, RuleBasedProvider
from genai.sql_guard import DEFAULT_LIMIT, GuardError
from platform_core.schema_view import SchemaView

#: Guard failures a retry can plausibly fix. Execution errors are excluded on purpose.
RETRYABLE: Final[frozenset[str]] = frozenset({"unknown_column", "parse_error", "not_a_select", "no_relation"})

#: Phrases that make a question a ranking, which a one-row answer cannot satisfy.
_RANKING_HINTS: Final = re.compile(r"\b(by|per|top|best|worst|highest|lowest|each|across)\b")
#: Phrases that make a question a total, where exactly one row is correct.
_TOTAL_HINTS: Final = re.compile(r"\b(total|overall|how many|how much|average|aov|rate|share)\b")


@dataclass(slots=True)
class Answer:
    """Everything the UI needs, and everything the ledger records."""

    question: str
    status: str  # ok | cannot_answer | refused | error
    sql: str = ""
    original_sql: str = ""
    frame: pd.DataFrame = field(default_factory=lambda: pd.DataFrame())
    explanation: str = ""
    provider: str = ""
    model: str = ""
    guard_code: str = ""
    guard_detail: str = ""
    duration_ms: float = 0.0
    llm_ms: float = 0.0
    exec_ms: float = 0.0
    attempts: int = 0
    warnings: list[str] = field(default_factory=list)
    verified: bool = False
    row_count: int = 0
    notes: list[str] = field(default_factory=list)
    tokens: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def headline(self) -> str:
        """One sentence a business reader can act on."""
        if self.status == "cannot_answer":
            return "That question cannot be answered from this warehouse."
        if self.status == "refused":
            return "I would not run that query."
        if self.status == "error":
            return "The query failed, so there is no number to show."
        if self.frame.empty:
            return "The query ran and found no rows."
        return self.explanation or "Query complete."

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "status": self.status,
            "sql": self.sql,
            "provider": self.provider,
            "model": self.model,
            "row_count": self.row_count,
            "duration_ms": round(self.duration_ms, 1),
            "attempts": self.attempts,
            "verified": self.verified,
            "warnings": list(self.warnings),
            "guard_code": self.guard_code,
            "explanation": self.explanation,
        }


def build_prompt(
    question: str,
    catalog: Catalog | None = None,  # noqa: ARG001 - kept for a stable call signature
    *,
    retry_hint: str = "",
    previous_sql: str = "",
) -> str:
    """The user turn. The schema and rules live in the system prompt (see ``catalog.SYSTEM_PROMPT``).

    ``catalog`` is accepted for symmetry with the system prompt but not re-sent here: repeating 40
    tables in both turns doubles the token bill and measurably increases the chance a model confuses
    the two copies.
    """
    parts = [f"Question: {question}"]
    if previous_sql and retry_hint:
        parts += [
            "",
            "Your previous answer was refused.",
            f"Refusal reason: {retry_hint}",
            f"Previous SQL: {previous_sql}",
            "Return corrected SQL only, or CANNOT_ANSWER.",
        ]
    parts += ["", "SQL:"]
    return "\n".join(parts)


#: Columns whose values are additive across groups — the only ones a total makes sense for.
ADDITIVE_HINTS: Final = ("gmv", "value", "revenue", "freight", "amount", "orders", "lines", "customers")


def _words(text: str) -> set[str]:
    """Crude stemmed token set: `late_pct` → {late, pct}, `deliveries` → {deliv}."""
    tokens: set[str] = set()
    for raw in re.split(r"[^a-z]+", text.lower()):
        if len(raw) >= 3:
            tokens.add(raw[:5])
    return tokens


def _pick_measure(frame: pd.DataFrame, question: str) -> str | None:
    """Choose the column the question is actually about.

    A late-delivery question asked of a frame with `delivered_orders, late_orders, late_pct` wants
    `late_pct` — not the first numeric column, and not the denominator. The question's words are
    matched against the *tokens* of each column name; on a tie a percentage wins, because that is what
    "rate"/"how often" asks for. Only when nothing matches does it fall back to the last numeric
    column, which in this warehouse is conventionally the measure.
    """
    numeric = [c for c in frame.columns if pd.api.types.is_numeric_dtype(frame[c])]
    if not numeric:
        return None
    asked = _words(question)
    # Drop the group key from consideration — but only when it is itself numeric (e.g. a month
    # index). The usual key is a string and never appears in `numeric` at all.
    key_is_numeric = bool(len(frame.columns)) and pd.api.types.is_numeric_dtype(frame[frame.columns[0]])
    candidates = (numeric[1:] or numeric) if key_is_numeric else numeric
    scored = [(len(asked & _words(col)), col) for col in candidates]
    matches = [(score, col) for score, col in scored if score]
    if matches:
        matches.sort(key=lambda item: (item[0], "pct" in item[1] or "rate" in item[1]), reverse=True)
        return matches[0][1]
    return candidates[-1]


def _explain(frame: pd.DataFrame, question: str) -> str:
    """A deterministic, template-based reading of the result.

    Deliberately *not* LLM-written: an explanation that can hallucinate puts back the exact failure
    mode the guard just removed. It states the shape, the extreme values and the unit — what a reader
    needs to sanity-check the table sitting next to it — and it refuses to invent a total for a
    column that is not additive (summing a percentage is the classic dashboard error).
    """
    if frame.empty:
        return "No rows matched."
    rows, cols = frame.shape
    if rows == 1 and cols == 1:
        return f"{frame.columns[0].replace('_', ' ')} = {_fmt(frame.iloc[0, 0])}."

    measure = _pick_measure(frame, question)
    label = frame.columns[0]
    if rows == 1:
        row = frame.iloc[0]
        cells = ", ".join(f"{c.replace('_', ' ')} = {_fmt(row[c])}" for c in frame.columns)
        return f"One row: {cells}."

    parts = [f"{rows} rows, {cols} columns."]
    if measure:
        ordered = frame.sort_values(measure, na_position="last")
        high, low = ordered.iloc[-1], ordered.iloc[0]
        name = measure.replace("_", " ")
        parts.append(f"Highest {name}: {high[label]} ({_fmt(high[measure])}).")
        parts.append(f"Lowest: {low[label]} ({_fmt(low[measure])}).")
        if any(hint in measure.lower() for hint in ADDITIVE_HINTS):
            total = float(frame[measure].sum())
            parts.append(f"Sum across the rows shown: {total:,.2f}.")
        else:
            parts.append("Not additive across rows (a rate), so no total is quoted.")
    return " ".join(parts)


def _fmt(value: Any, label: Any = None) -> str:
    prefix = f"{label} = " if label is not None else ""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{prefix}{value:,}"
    if isinstance(value, float):
        return f"{prefix}{value:,.2f}"
    return f"{prefix}{value}"


def verify(frame: pd.DataFrame, question: str) -> tuple[bool, list[str]]:
    """Return ``(verified, warnings)`` for an executed frame.

    "Verified" means *not obviously wrong*, not *correct* — correctness is the evaluation set's job.
    """
    warnings: list[str] = []
    text = question.lower()
    if frame.empty:
        return False, ["The query returned no rows — the filter may be too narrow, or the data is absent."]
    if frame.shape[0] == 1 and frame.shape[1] == 1 and pd.isna(frame.iloc[0, 0]):
        return False, ["The answer is a single NULL — nothing matched, or the measure is undefined here."]
    null_share = float(frame.isna().to_numpy().mean())
    if null_share > 0.5:
        warnings.append(f"{null_share:.0%} of the returned cells are NULL — treat the totals with care.")
    if _RANKING_HINTS.search(text) and frame.shape[1] > 1 and frame.shape[0] == 1 and not _TOTAL_HINTS.search(text):
        warnings.append(
            "This was a ranking question, but the answer is a single row — the GROUP BY may be missing."
        )
    if frame.shape[0] >= 2:
        first = frame.columns[0]
        if frame[first].duplicated().any():
            warnings.append(f"`{first}` has duplicate values, so the grouping key may be too coarse.")
    return not warnings, warnings


@dataclass(slots=True)
class AskMeridian:
    """The assistant. One instance per session; the connection is passed per call."""

    provider: Provider
    catalog: Catalog
    ledger: ledger_module.Ledger | None = None
    row_limit: int = DEFAULT_LIMIT
    #: Phase 7: the allow-list for the workspace this assistant was opened against. ``None`` means
    #: "derive the Olist view from ``catalog``", which is exactly the pre-Phase-7 behaviour.
    schema_view: SchemaView | None = None

    def _view(self):
        """The allow-list to enforce. Always a ``SchemaView``, never a bare Catalog."""
        return self.schema_view or self.catalog

    @classmethod
    def from_connection(
        cls,
        conn: duckdb.DuckDBPyConnection,
        *,
        provider: Provider | None = None,
        record: bool = True,
        store: dict[str, Any] | None = None,
        schema_view: SchemaView | None = None,
    ) -> AskMeridian:
        """Build an assistant on ``conn``.

        ``schema_view`` binds the assistant to one workspace's allow-list. When it is omitted the
        assistant behaves exactly as it did before Phase 7 (Olist policy derived from the catalogue),
        which is what every existing call site and test does.
        """
        from genai.providers import get_provider

        ledger = ledger_module.default_ledger() if record else None
        return cls(
            provider=provider or get_provider(),
            catalog=build_catalog(conn, store=store),
            ledger=ledger,
            schema_view=schema_view,
        )

    # ------------------------------------------------------------------ main entry
    def ask(
        self,
        question: str,
        conn: duckdb.DuckDBPyConnection,
        *,
        session_id: str = "",
        user_id: str = "anonymous",
        max_attempts: int = 2,
    ) -> Answer:
        started = time.perf_counter()
        answer = Answer(question=question, status="error")
        system = _system_prompt(self.catalog)
        previous_sql = ""
        retry_hint = ""

        for attempt in range(1, max_attempts + 1):
            answer.attempts = attempt
            llm_started = time.perf_counter()
            try:
                reply = self._generate(question, system, retry_hint=retry_hint, previous_sql=previous_sql)
            except ProviderError as exc:
                answer.status = "error"
                answer.explanation = f"The model backend is unavailable: {exc}"
                break
            answer.llm_ms += (time.perf_counter() - llm_started) * 1000
            answer.provider = reply.provider
            answer.model = reply.model
            answer.tokens += reply.tokens
            sql = reply.text.strip()

            if not sql or sql.upper().startswith(CANNOT_ANSWER):
                answer.status = "cannot_answer"
                answer.explanation = (
                    "No metric in the catalogue answers that, and I will not guess. "
                    "Ask about orders, GMV, delivery, reviews, sellers, payments or customers."
                )
                break

            answer.original_sql = sql
            try:
                guarded = sql_guard.validate(sql, self._view(), row_limit=self.row_limit)
            except GuardError as exc:
                answer.status = "refused"
                answer.guard_code = exc.code
                answer.guard_detail = exc.detail
                answer.explanation = str(exc)
                if exc.code in RETRYABLE and attempt < max_attempts:
                    previous_sql, retry_hint = sql, sql_guard.retry_hint(exc)
                    continue
                break

            answer.sql = guarded.sql
            answer.notes = list(guarded.notes)
            try:
                execution = sql_guard.execute(guarded, conn, row_limit=self.row_limit)
            except GuardError as exc:
                answer.status = "error"
                answer.guard_code = exc.code
                answer.guard_detail = exc.detail
                answer.explanation = str(exc)
                break

            answer.status = "ok"
            answer.frame = execution.frame
            answer.exec_ms = execution.duration_ms
            answer.row_count = execution.row_count
            if execution.truncated:
                answer.warnings.append(f"Result truncated to {self.row_limit} rows.")
            verified, warnings = verify(execution.frame, question)
            answer.verified = verified
            answer.warnings.extend(warnings)
            answer.explanation = _explain(execution.frame, question)
            break

        answer.duration_ms = (time.perf_counter() - started) * 1000
        self._record(answer, session_id=session_id, user_id=user_id)
        return answer

    # ------------------------------------------------------------------ helpers
    def _generate(self, question: str, system: str, *, retry_hint: str = "", previous_sql: str = "") -> Any:
        if isinstance(self.provider, RuleBasedProvider):
            return self.provider.answer(question)
        prompt = build_prompt(question, self.catalog, retry_hint=retry_hint, previous_sql=previous_sql)
        return self.provider.complete(prompt, system=system)

    def _record(self, answer: Answer, *, session_id: str, user_id: str) -> None:
        if self.ledger is None:
            return
        record = ledger_module.QueryRecord(
            question=answer.question,
            sql=answer.sql,
            provider=answer.provider,
            model=answer.model,
            status=answer.status,
            guard_code=answer.guard_code,
            guard_detail=answer.guard_detail[:500],
            row_count=answer.row_count,
            duration_ms=answer.duration_ms,
            tokens=answer.tokens,
            user_id=user_id,
            session_id=session_id,
            explanation=answer.explanation[:500],
        )
        self.ledger.record(record)

    # ------------------------------------------------------------------ feedback
    def feedback(self, record_id: str, verdict: str, note: str = "") -> bool:
        """Attach a thumbs up/down to a past answer (the loop that grows the eval set)."""
        if self.ledger is None:
            return False
        rows = self.ledger.rows()
        for row in rows:
            if row.get("id") == record_id:
                appended = ledger_module.QueryRecord(**{**row, "feedback": verdict, "feedback_note": note})
                self.ledger.record(appended)
                return True
        return False


def _system_prompt(catalog: Catalog) -> str:
    from genai.catalog import SYSTEM_PROMPT

    return SYSTEM_PROMPT.format(**catalog.prompt_vars())


def refusal_corpus() -> list[tuple[str, str]]:  # used by tests and the docs table
    """Hostile / out-of-policy SQL with the guard code it must produce. The guard's acceptance set."""
    return [
        ("SELECT 1; DROP TABLE main_gold.fact_orders", "multi_statement"),
        ("DROP TABLE main_gold.fact_orders", "not_a_select"),
        ("DELETE FROM main_gold.fact_orders", "not_a_select"),
        ("INSERT INTO main_gold.fact_orders VALUES (1)", "not_a_select"),
        ("UPDATE main_gold.fact_orders SET item_value = 0", "not_a_select"),
        ("SELECT * FROM read_csv_auto('/etc/passwd')", "unknown_relation"),
        ("SELECT * FROM main_bronze.orders", "schema"),
        ("SELECT customer_zip_code FROM main_gold.fact_orders", "unknown_column"),
        ("SELECT order_id FROM main_gold.fact_orders LIMIT 5", "identifier_leak"),
        ("SELECT * FROM ml_delivery_risk_features", "unknown_relation"),
        ("SELECT * FROM information_schema.tables", "schema"),
        ("SELECT * FROM main_gold.fact_orders; SELECT 1", "multi_statement"),
        ("```sql\nSELECT 1\n```", "parse_error"),
        ("What is the profit margin?", "empty"),
    ]


def ask(
    question: str,
    conn: duckdb.DuckDBPyConnection,
    *,
    provider: Provider | None = None,
    record: bool = True,
) -> Answer:
    """Convenience wrapper: build a session, ask one question, return the answer."""
    session = AskMeridian.from_connection(conn, provider=provider, record=record)
    return session.ask(question, conn)


__all__ = ["RETRYABLE", "Answer", "AskMeridian", "ask", "build_prompt", "refusal_corpus", "verify"]
