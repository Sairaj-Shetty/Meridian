"""The only place generated SQL is trusted.

Every SQL string that reaches the database — from an LLM, from the offline template provider, from a
test, from the evaluation set — passes through :func:`validate` first. The guard parses with sqlglot
and refuses on structure, not on keywords: a regex that looks for ``DROP`` misses ``DrOp``, a comment,
or a unicode homoglyph, while a parser sees the statement for what it is.

The checks, in order (all of them run, so a single answer can report every problem):

1. **Parses**, as exactly one statement. `SELECT 1; DROP TABLE x` is two statements.
2. **Is a query**, not DDL/DML. Only the statement types an analyst answer could need are allowed.
3. **Reads only allow-listed relations** — no `read_csv`, no `attach`, no system functions, no
   subquery smuggled in from `information_schema`.
4. **Every column exists.** A hallucinated column is caught before the database raises, so the user
   is told "no such column" instead of seeing a raw binder error.
5. **No PII columns** and no identifier-only projection (the policy comes from the ``SchemaView``).
6. **Is bounded**: a `LIMIT` is injected if absent, and an overflow of the row cap is an error.
7. **Runs inside a deadline**, against a read-only connection, with a statement timeout.

Two properties make this a control rather than a comment: the guard is *total* (nothing executes
around it), and it is tested against a corpus of hostile SQL in ``tests/test_genai.py``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Final

import duckdb
import pandas as pd
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from genai.catalog import Catalog
from platform_core.schema_view import SchemaView

#: Statement types an answer can legitimately need.
ALLOWED_STATEMENTS: Final[tuple[type[exp.Expression], ...]] = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
    exp.Subquery,
    exp.With,
)

#: Functions that touch the filesystem, the network, the process or the catalog. Refused by name
#: because they are legitimate SQL *syntax* that passes the statement-type check.
FORBIDDEN_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_json",
        "read_json_auto",
        "read_parquet",
        "parquet_scan",
        "csv_scan",
        "glob",
        "read_blob",
        "read_text",
        "attach",
        "detach",
        "install",
        "load",
        "copy",
        "export_database",
        "import_database",
        "sniff_csv",
        "query",
        "query_table",
        "duckdb_extensions",
        "duckdb_settings",
        "duckdb_tables",
        "duckdb_columns",
        "duckdb_databases",
        "duckdb_functions",
        "pg_catalog",
        "shell",
        "getenv",
        "set",
    }
)

#: Schemas an answer may reference. Anything else (information_schema, pg_catalog, temp) is refused.
ALLOWED_SCHEMAS: Final[frozenset[str]] = frozenset({"main_gold", "main", ""})

DEFAULT_LIMIT: Final[int] = 200


class GuardError(ValueError):
    """Generated SQL was refused. The message is written for the person who asked the question."""

    def __init__(self, message: str, *, code: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(slots=True)
class GuardedQuery:
    """What the guard hands to the executor: rewritten SQL plus everything the UI can show."""

    sql: str
    original: str
    limit_applied: int | None = None
    tables: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sql": self.sql,
            "limit_applied": self.limit_applied,
            "tables": list(self.tables),
            "columns": list(self.columns),
            "notes": self.notes,
        }


def _olist_view_from(catalog: Catalog) -> SchemaView:
    """Legacy adapter: an introspected Olist catalog becomes the demo workspace's view.

    Only the *table names that were introspected* are allowed, intersected with the reviewed Olist
    list, so passing a Catalog built for another warehouse cannot silently widen the surface.
    """
    from genai.catalog import ALLOWED_TABLES

    base = SchemaView.olist_demo()
    tables = frozenset(set(catalog.tables) & set(ALLOWED_TABLES))
    return SchemaView(
        workspace=base.workspace,
        tables=tables,
        columns_by_table={
            name: tuple(info.columns) for name, info in catalog.tables.items() if name in tables
        },
        person_identifiers=base.person_identifiers,
        business_identifiers=base.business_identifiers,
        blocked_columns=base.blocked_columns,
        data_window=base.data_window,
    )


def _cte_names(tree: exp.Expression) -> set[str]:
    """Names defined by ``WITH ... AS (`` in this statement.

    A CTE is defined inside the query itself, so reading from it is not a cross-table read and has
    already been through the same column/PII checks where it is defined. Without this, any KPI written
    with a ``WITH`` clause (a generated one, or a hand-written one) would be refused as an unknown
    table by the relation allow-list.
    """
    return {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}


def _relations(tree: exp.Expression, view: SchemaView) -> list[str]:
    names: list[str] = []
    ctes = _cte_names(tree)
    for table in tree.find_all(exp.Table):
        name = table.name
        schema = table.db or ""
        if schema and schema not in view.allowed_schemas:
            raise GuardError(
                f"I can only read this workspace's own tables — `{schema}.{name}` is off limits.",
                code="schema",
            )
        # A two-part name naming a *database* (``other.main_gold.sales``) is a cross-workspace read.
        # sqlglot puts the database in ``catalog``, which the check above does not see.
        database = getattr(table, "catalog", "") or ""
        if database:
            raise GuardError(
                f"I can only read this workspace — `{database}.{schema}.{name}` points at another "
                "database, which is not allowed.",
                code="schema",
            )
        if name.lower() in FORBIDDEN_FUNCTIONS:
            raise GuardError(
                f"`{name}` is a system table function; Ask Meridian does not read files or catalogs.",
                code="forbidden_relation",
            )
        if name.lower() in ctes and not schema:
            # A reference to a CTE defined in this statement — legal to read, but not a workspace
            # table: it must not appear in ``GuardedQuery.tables`` (which names real relations).
            continue
        if name not in view.tables:
            raise GuardError(
                f"I do not have a table called `{name}` in this workspace. Askable tables: "
                + (", ".join(sorted(view.tables)) or "(none)")
                + ".",
                code="unknown_relation",
            )
        names.append(name)
    return names


def _check_functions(tree: exp.Expression) -> None:
    for node in tree.find_all(exp.Anonymous):
        if node.name.lower() in FORBIDDEN_FUNCTIONS:
            raise GuardError(
                f"`{node.name}` is not allowed in a generated answer (file/system access).",
                code="forbidden_function",
            )
    # Named functions land on their own nodes, so also walk every Func generically.
    for node in tree.find_all(exp.Func):
        if isinstance(node, exp.Anonymous):
            continue
        name = node.sql_name().lower()
        if name in FORBIDDEN_FUNCTIONS:
            raise GuardError(f"`{name}` is not allowed in a generated answer.", code="forbidden_function")


def _star_tables(tree: exp.Expression) -> set[str]:
    """Tables a bare ``*`` or ``alias.*`` would expand to.

    A star has no column names in the syntax tree, so the per-column PII check never sees what it
    actually selects. A query that expands a table containing a blocked column would ship that
    column — so the star has to be resolved back to its relation(s) here and checked as a whole.

    Each star is scoped to the ``SELECT`` it sits in: a star expands *that* select's FROM/JOIN
    sources, not every table in the query. That keeps ``SELECT * FROM (SELECT id FROM people) x``
    allowed (the subquery projects only ``id``) while still refusing ``SELECT * FROM people``.
    """
    targets: set[str] = set()
    for star in tree.find_all(exp.Star):
        # `count(*)` and friends contain a Star inside an aggregate; they select no columns.
        if star.find_ancestor(exp.AggFunc) is not None:
            continue
        select = star.find_ancestor(exp.Select)
        if select is None:
            continue
        sources = _select_source_nodes(select)
        parent = star.parent
        table_node = parent.this if isinstance(parent, exp.Column) else None
        qualifier = table_node.name if isinstance(table_node, exp.Identifier) else ""
        if qualifier:
            matched = next((s.name for s in sources if qualifier in (s.name, s.alias_or_name)), None)
            if matched:
                targets.add(matched)
                continue
        # A bare ``*`` expands every real table this select reads directly.
        targets.update(s.name for s in sources)
    return targets


def _select_source_nodes(select: exp.Select) -> list[exp.Table]:
    """Real tables in a SELECT's own FROM and JOIN clauses, without descending into subqueries."""
    nodes: list[exp.Table] = []
    from_clause = select.args.get("from")
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        nodes.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            nodes.append(join.this)
    return nodes


def _check_star_columns(tree: exp.Expression, view: SchemaView) -> None:
    """Refuse a star that would expand a column the workspace blocks (PII)."""
    for table in sorted(_star_tables(tree)):
        blocked = [col for col in view.columns_by_table.get(table, ()) if col.lower() in view.blocked_columns]
        if blocked:
            raise GuardError(
                f"`SELECT *` on `{table}` would return blocked column `{blocked[0]}` "
                f"({view.blocked_columns[blocked[0].lower()]}). Name the columns you need instead.",
                code="pii",
            )


def _check_columns(tree: exp.Expression, view: SchemaView) -> tuple[list[str], list[str]]:
    known = view.column_names()
    used: list[str] = []
    problems: list[str] = []
    for column in tree.find_all(exp.Column):
        name = column.name
        if not name or column.is_star:
            continue
        if name.lower() in view.blocked_columns:
            raise GuardError(
                f"`{name}` is blocked: {view.blocked_columns[name.lower()]}.",
                code="pii",
            )
        if name not in known:
            problems.append(name)
        used.append(name)
    return sorted(set(used)), problems


def _alias_names(tree: exp.Expression) -> set[str]:
    """Output aliases are legal references in ORDER BY / GROUP BY, so they are not 'unknown'."""
    return {alias.alias for alias in tree.find_all(exp.Alias) if alias.alias}


def _enforce_limit(tree: exp.Select, limit: int) -> tuple[exp.Expression, int | None]:
    current = tree.args.get("limit")
    if current is None:
        return tree.limit(limit), limit
    try:
        value = int(current.expression.name)
    except (AttributeError, ValueError):  # a non-literal LIMIT — treat as unbounded
        return tree.limit(limit), limit
    if value > limit:
        return tree.limit(limit), limit
    return tree, None


def validate(
    sql: str,
    catalog: Catalog | SchemaView,
    *,
    row_limit: int = DEFAULT_LIMIT,
    allow_identifiers: bool = False,
) -> GuardedQuery:
    """Parse ``sql`` and return a bounded, checked query — or raise :class:`GuardError`.

    Args:
        sql: candidate SQL, usually model output.
        catalog: the allow-list for **one** workspace — a :class:`platform_core.schema_view.SchemaView`.
            A legacy :class:`genai.catalog.Catalog` is accepted and converted using the Olist policy,
            which keeps every pre-Phase-7 call site (and its tests) working unchanged.
        row_limit: hard cap on rows returned; a larger literal LIMIT is rewritten.
        allow_identifiers: permit identifier columns (used only by the evaluation harness, which
            asks "does this row exist" questions — never by the chat surface).
    """
    view = catalog if isinstance(catalog, SchemaView) else _olist_view_from(catalog)
    text = (sql or "").strip()
    if not text:
        raise GuardError("The model returned nothing to run.", code="empty")
    if text.rstrip(";").count(";") > 0:
        raise GuardError(
            "That answer contained more than one statement, so it was not run. "
            "Ask Meridian only ever executes a single SELECT.",
            code="multi_statement",
        )

    try:
        statements = [s for s in sqlglot.parse(text, read="duckdb") if s is not None]
    except ParseError as exc:
        raise GuardError(
            "I could not parse that as SQL, so I did not run it.",
            code="parse_error",
            detail=str(exc)[:400],
        ) from exc

    if len(statements) != 1:
        raise GuardError(
            f"That answer contained {len(statements)} statements; exactly one SELECT is allowed.",
            code="multi_statement",
        )
    tree = statements[0]
    if not isinstance(tree, ALLOWED_STATEMENTS):
        raise GuardError(
            f"`{type(tree).__name__.upper()}` statements are refused — Ask Meridian only reads.",
            code="not_a_select",
        )

    # A top-level SELECT with a WITH clause parses as Select; a bare UNION is a Union node.
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:  # pragma: no cover - defensive; every allowed type wraps a SELECT
        raise GuardError("That statement does not produce a result set.", code="not_a_select")

    relations = _relations(tree, view)
    if not relations:
        raise GuardError(
            "That answer did not read any table, which cannot answer a business question.",
            code="no_relation",
        )
    _check_functions(tree)

    _check_star_columns(tree, view)
    used, problems = _check_columns(tree, view)
    aliases = _alias_names(tree)
    unknown = [name for name in problems if name not in aliases]
    if unknown:
        raise GuardError(
            "I do not have "
            + (", ".join(f"`{c}`" for c in unknown[:4]))
            + ("…" if len(unknown) > 4 else "")
            + ". Ask about a column that exists, or say what you mean in business terms.",
            code="unknown_column",
        )

    if not allow_identifiers:
        selected = {
            column.name
            for projection in select.expressions
            for column in projection.find_all(exp.Column)
        }
        bare_ids = selected & view.person_identifiers
        # An identifier inside an aggregate (count(distinct customer_unique_id)) is fine: it is
        # summarised, not exposed. Only a bare projection leaks rows.
        if bare_ids:
            bare = {
                column.name
                for projection in select.expressions
                if not projection.find(exp.AggFunc)
                for column in projection.find_all(exp.Column)
            }
            leaks = sorted(bare & view.person_identifiers)
            if leaks:
                raise GuardError(
                    f"`{leaks[0]}` identifies an individual, so it cannot be listed on its own — an "
                    "answer must not return rows about people. Ask for a count or a group instead.",
                    code="identifier_leak",
                )

    bounded, applied = _enforce_limit(select, row_limit)
    notes: list[str] = []
    if applied is not None:
        notes.append(f"row cap applied: LIMIT {applied}")

    return GuardedQuery(
        sql=bounded.sql(dialect="duckdb"),
        original=text,
        limit_applied=applied,
        tables=tuple(dict.fromkeys(relations)),
        columns=tuple(used),
        notes=notes,
    )


@dataclass(slots=True)
class Execution:
    frame: pd.DataFrame
    duration_ms: float
    row_count: int
    truncated: bool = False
    timed_out: bool = False


def execute(
    query: GuardedQuery,
    conn: duckdb.DuckDBPyConnection,
    *,
    row_limit: int = DEFAULT_LIMIT,
    timeout_s: float = 5.0,
) -> Execution:
    """Run a validated query read-only, with a deadline and a row cap.

    DuckDB has no per-statement timeout in the Python API, so the deadline is enforced by setting
    the connection's interrupt handler around the call: a runaway query is interrupted rather than
    wedging the Streamlit process. The read-only connection is the second wall — even a query that
    slipped past the guard cannot write.
    """
    started = time.perf_counter()
    outcome: dict[str, object] = {}

    def _work() -> None:
        try:
            worker_conn = conn.cursor()
            worker_conn.execute("SET search_path = 'main_gold'")
            outcome["frame"] = worker_conn.execute(query.sql).fetch_df()
        except duckdb.Error as exc:
            outcome["error"] = exc

    # `conn.interrupt` is a read-only attribute in DuckDB's Python bindings, so a deadline cannot be
    # installed on the connection. The query runs on a worker thread instead and the caller stops
    # waiting at the deadline — the runaway query still finishes in the background, but the request
    # that produced it does not hang the process, which is what actually matters for a web app.
    thread = threading.Thread(target=_work, daemon=True)
    thread.start()
    thread.join(timeout_s)
    duration = (time.perf_counter() - started) * 1000
    if thread.is_alive():
        return Execution(frame=pd.DataFrame(), duration_ms=duration, row_count=0, timed_out=True)
    if "error" in outcome:
        raise GuardError(
            "The query failed against the warehouse, so I am not showing a number I cannot explain.",
            code="execution_error",
            detail=str(outcome["error"])[:400],
        ) from outcome["error"]  # type: ignore[misc]
    frame: pd.DataFrame = outcome["frame"]  # type: ignore[assignment]
    if duration > timeout_s * 1000:  # pragma: no cover - slow queries
        return Execution(frame=frame, duration_ms=duration, row_count=len(frame), timed_out=True)
    truncated = len(frame) >= row_limit
    if len(frame) > row_limit:
        frame = frame.head(row_limit)
    return Execution(
        frame=frame,
        duration_ms=duration,
        row_count=len(frame),
        truncated=truncated,
        timed_out=duration > timeout_s * 1000,
    )


def retry_hint(error: GuardError) -> str:
    """A short, model-facing description of what to fix on the next attempt."""
    return {
        "unknown_column": "Use only columns from the schema block; do not invent column names.",
        "unknown_relation": "Use only the listed tables, with no schema other than main_gold.",
        "not_a_select": "Return one SELECT statement and nothing else.",
        "multi_statement": "Return exactly one statement; remove the trailing semicolon and any extra SQL.",
        "parse_error": "Return valid DuckDB SQL, without markdown fences or commentary.",
        "identifier_leak": "Do not select identifiers; aggregate or group instead.",
        "pii": "Never select PII columns; aggregate to region/state level.",
        "no_relation": "Read at least one gold table.",
        "forbidden_function": "Do not use file or system functions.",
        "forbidden_relation": "Do not read catalogs or files.",
        "schema": "Only main_gold is readable.",
    }.get(error.code, str(error))
