"""``SchemaView`` — the per-workspace allow-list the guard and KPI layer consume.

Before Phase 7 the SQL guard imported four module-level constants from ``genai.catalog``: which
tables exist, which identifiers are people, which columns are PII, which schemas are readable. That
is correct for one tenant and **unsafe for two**: every workspace in the process would share one
allow-list, so the guard would happily resolve a table name belonging to another company, and a PII
column it had never heard of would pass.

A ``SchemaView`` is that policy as a *value*: built once per workspace, passed explicitly, and never
derived from user input. Two properties matter and are tested:

1. **Parity.** ``SchemaView.olist_demo()`` reproduces the pre-Phase-7 constants exactly, so the demo
   workspace's behaviour is byte-identical and the 223 existing tests keep meaning what they meant.
2. **Non-transferability.** A view built for workspace A, asked about a table that exists only in
   workspace B, refuses. The view is not the security boundary on its own — the separate database
   file is — but the refusal is what the user sees, and it must be right.

PII policy differs by workspace on purpose. The Olist view blocks a fixed, reviewed set of columns by
name because those names were audited. An uploaded dataset has no such list yet, so it falls back to
*classification*: any column the profiler marks as personal data is blocked, whatever it is called.
That is Phase 8's job; the hook exists here so the policy is not retrofitted later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final

#: Schemas a generated query may name. Every workspace keeps its gold data in ``main_gold`` so that
#: promoted SQL from the demo keeps working; the *file* is what separates tenants.
DEFAULT_ALLOWED_SCHEMAS: Final[frozenset[str]] = frozenset({"main_gold", "main", ""})


@dataclass(slots=True, frozen=True)
class SchemaView:
    """The readable surface of one workspace, as a value the guard can be given.

    Attributes
    ----------
    workspace: the slug this view was built for. Carried so an error message can name the tenant,
        and so a test can assert a view is never used against a different workspace's connection.
    tables: allowed table names. Anything else is ``unknown_relation``.
    columns_by_table: column names per allowed table (used for unknown-column refusals and for the
        prompt's schema block).
    person_identifiers: identifier columns that may be aggregated but never projected bare.
    business_identifiers: identifier columns that identify a legal entity, not a person (ADR 0033).
    blocked_columns: column -> human-readable reason. Never projected, never mentioned in a prompt.
    allowed_schemas: schema qualifiers accepted in SQL.
    data_window: the default reporting window, ``(from, to)`` ISO dates.
    metrics: KPI briefs available to this workspace (id/name/unit/definition).
    """

    workspace: str
    tables: frozenset[str]
    columns_by_table: dict[str, tuple[str, ...]] = field(default_factory=dict)
    person_identifiers: frozenset[str] = frozenset()
    business_identifiers: frozenset[str] = frozenset()
    blocked_columns: dict[str, str] = field(default_factory=dict)
    allowed_schemas: frozenset[str] = DEFAULT_ALLOWED_SCHEMAS
    data_window: tuple[str, str] = ("", "")
    metrics: tuple[dict[str, Any], ...] = ()

    # ------------------------------------------------------------------ lookups
    @property
    def identifier_columns(self) -> frozenset[str]:
        return self.person_identifiers | self.business_identifiers

    def column_names(self) -> set[str]:
        return {column for columns in self.columns_by_table.values() for column in columns}

    def has_table(self, name: str) -> bool:
        return name in self.tables

    def describe(self) -> str:
        """Compact schema block for a prompt: one line per table with its columns."""
        lines = [
            f"- main_gold.{name} ({len(self.columns_by_table.get(name, ()))} columns): "
            + ", ".join(self.columns_by_table.get(name, ()))
            for name in sorted(self.tables)
        ]
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "tables": sorted(self.tables),
            "blocked_columns": sorted(self.blocked_columns),
            "person_identifiers": sorted(self.person_identifiers),
            "business_identifiers": sorted(self.business_identifiers),
            "data_window": list(self.data_window),
        }

    # ------------------------------------------------------------------ construction
    @classmethod
    def olist_demo(cls, conn=None, *, workspace: str = "olist-demo") -> SchemaView:
        """The reviewed Olist surface — exactly the pre-Phase-7 constants, plus its columns.

        Passing ``conn`` introspects the live catalogue so the view can answer "does this column
        exist?" (which is what the guard needs to refuse a hallucinated column). Omitting it yields
        the *policy* only — table names, PII blocks, identifier rules — which is what the parity test
        compares against the old module constants.

        Imported lazily so this module never imports ``genai`` at import time (``genai.catalog``
        imports ``src.kpi``, which imports pandas and YAML; building a view should be cheap).
        """
        from genai.catalog import (
            ALLOWED_TABLES,
            BLOCKED_COLUMNS,
            BUSINESS_IDENTIFIERS,
            DEFAULT_WINDOW,
            PERSON_IDENTIFIERS,
        )

        tables = frozenset(ALLOWED_TABLES)
        columns_by_table: dict[str, tuple[str, ...]] = {}
        if conn is not None:
            try:
                existing = {
                    row[0]
                    for row in conn.execute(
                        "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main_gold'"
                    ).fetchall()
                }
            except Exception:  # pragma: no cover - a connection without a catalogue
                existing = set()
            for name in tables & existing:
                columns_by_table[name] = tuple(
                    row[0]
                    for row in conn.execute(
                        "SELECT column_name FROM duckdb_columns() "
                        "WHERE schema_name = 'main_gold' AND table_name = ? ORDER BY column_index",
                        [name],
                    ).fetchall()
                )

        return cls(
            workspace=workspace,
            tables=tables,
            columns_by_table=columns_by_table,
            person_identifiers=frozenset(PERSON_IDENTIFIERS),
            business_identifiers=frozenset(BUSINESS_IDENTIFIERS),
            blocked_columns=dict(BLOCKED_COLUMNS),
            data_window=DEFAULT_WINDOW,
        )

    @classmethod
    def for_workspace(
        cls,
        workspace: str,
        conn,
        *,
        schema: str = "main_gold",
        personal_columns: dict[str, str] | None = None,
    ) -> SchemaView:
        """Introspect a workspace's own database and build its view.

        Reads the live catalogue of the connection it is given, so the view can only ever describe
        **that** file: a workspace with three uploaded tables gets a view with three tables, and a
        table that exists solely in another company's database is not in this catalogue to begin with.

        ``personal_columns`` is the profiler's PII classification (column → reason), supplied by
        :func:`platform_core.session.guard_view` from the workspace catalogue. Every column the
        profiler marked personal is put in ``blocked_columns``, so the guard refuses to project it
        (and refuses ``SELECT *`` over a table that contains one). When it is omitted the policy is
        the conservative default — no column is assumed to be PII, because guessing wrong is a leak,
        and the guard refuses anything not listed rather than waving it through.
        """
        tables: dict[str, tuple[str, ...]] = {}
        try:
            # Both physical tables and views: a published dataset is a view over a versioned table,
            # and the view is what every query path reads. Reading only duckdb_tables() would make
            # every uploaded dataset invisible to the guard.
            rows = conn.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name = ? "
                "UNION SELECT view_name FROM duckdb_views() WHERE schema_name = ? AND NOT internal "
                "ORDER BY 1",
                [schema, schema],
            ).fetchall()
        except Exception:  # pragma: no cover - a database with no catalogue (should not happen)
            rows = []
        for (table_name,) in rows:
            columns = [
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM duckdb_columns() WHERE schema_name = ? AND table_name = ? "
                    "ORDER BY column_index",
                    [schema, table_name],
                ).fetchall()
            ]
            tables[table_name] = tuple(columns)
        blocked = {name.lower(): reason for name, reason in (personal_columns or {}).items()}
        return cls(
            workspace=workspace,
            tables=frozenset(tables),
            columns_by_table=tables,
            blocked_columns=blocked,
        )

    @classmethod
    def from_catalog(
        cls,
        catalog: Any,
        *,
        workspace: str,
        person_identifiers: frozenset[str] | set[str] = frozenset(),
        business_identifiers: frozenset[str] | set[str] = frozenset(),
        blocked_columns: dict[str, str] | None = None,
        data_window: tuple[str, str] = ("", ""),
        metrics: tuple[dict[str, Any], ...] = (),
    ) -> SchemaView:
        """Build a view from an introspected catalogue object.

        Accepts anything with ``tables`` mapping names to objects exposing ``columns`` (a
        :class:`genai.catalog.Catalog` — or, from Phase 8, the semantic catalogue's dataset view).
        The keyword arguments are how a *non-Olist* workspace supplies its own policy; nothing here
        guesses at PII, because guessing is how a leak ships.
        """
        columns_by_table = {
            name: tuple(table.columns.keys() if hasattr(table, "columns") else ())
            for name, table in getattr(catalog, "tables", {}).items()
        }
        return cls(
            workspace=workspace,
            tables=frozenset(columns_by_table),
            columns_by_table=columns_by_table,
            person_identifiers=frozenset(person_identifiers),
            business_identifiers=frozenset(business_identifiers),
            blocked_columns=dict(blocked_columns or {}),
            data_window=data_window,
            metrics=tuple(metrics),
        )


__all__ = ["DEFAULT_ALLOWED_SCHEMAS", "SchemaView"]
