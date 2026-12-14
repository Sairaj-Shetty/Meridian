"""Shared Streamlit building blocks: connection, KPI rendering, filters, exports, callouts.

Every widget here takes a :class:`~src.kpi.KpiResult` and renders it — including the **SQL trace**
expander that makes the Phase-3 acceptance criterion visible in the UI: every number can be
traced to the gold query that produced it.

The module is import-safe without Streamlit (the pure helpers at the bottom are unit-tested), so
the same formatting logic backs the CSV export, the tests and the page rendering.
"""

from __future__ import annotations

import contextlib
import html
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import plotly.graph_objects as go

from src import kpi
from src.config import get_settings

# Meridian palette: muted, accessible against white, consistent across pages.
COLORS = {
    "primary": "#1f4e79",
    "accent": "#c0504d",
    "positive": "#2e7d5b",
    "warning": "#b8860b",
    "neutral": "#6b7280",
    "series": ["#1f4e79", "#4f81bd", "#9bbb59", "#c0504d", "#8064a2", "#4bacc6", "#f79646"],
}
PLOTLY_LAYOUT = {
    "margin": {"l": 10, "r": 10, "t": 40, "b": 10},
    "height": 320,
    "font": {"size": 12},
    "hovermode": "x unified",
}

#: Formatting rules live here so a KPI renders identically on every page and in exports.
#: All percent KPIs are stored as 0..1 ratios (the SQL divides by the denominator), so the
#: formatter always multiplies by 100 — no guessing based on magnitude.
FORMATTERS = {
    "currency": lambda v: f"R$ {v:,.0f}" if abs(v) >= 1000 else f"R$ {v:,.2f}",
    "percent": lambda v: f"{v * 100:,.2f}%",
    "percent_signed": lambda v: f"{v * 100:+,.2f}%",
    "integer": lambda v: f"{v:,.0f}",
    "decimal": lambda v: f"{v:,.2f}",
}


# ------------------------------------------------------------------------------- data access
def data_dir() -> Path:
    """Where the lakehouse lives (env-overridable for Streamlit Community Cloud)."""
    return get_settings().lakehouse_dir


def db_path() -> Path:
    """Path to the DuckDB file the app reads."""
    return get_settings().duckdb_path


@dataclass(slots=True)
class AppData:
    """Cached connection plus the KPI store, shared by every page."""

    conn: duckdb.DuckDBPyConnection
    store: dict[str, Any]

    @property
    def available(self) -> bool:
        return True


#: Every connection the app has opened through :func:`cached_connection`, so a caller (a test, or a
#: clean shutdown) can close them. DuckDB allows one read-write handle per file and refuses a
#: read-only handle alongside a writer, so a leaked app connection breaks any later pipeline run.
_OPEN_CONNECTIONS: list[duckdb.DuckDBPyConnection] = []
#: One-element holder so the lazily-built decorator can be stored without a `global` reassignment.
_CACHE_HOLDER: dict[str, Any] = {}


def cached_connection() -> duckdb.DuckDBPyConnection:
    """The app's shared read-only connection, cached for the life of the process.

    ``st.cache_resource`` is applied lazily because ``app/ui.py`` is imported by tests that never
    start a Streamlit runtime — importing streamlit at module scope would make the helper unusable
    exactly where it is most needed.
    """
    import streamlit as st

    if "cache" not in _CACHE_HOLDER:
        _CACHE_HOLDER["cache"] = st.cache_resource(show_spinner=False)(_open_and_track)
    return _CACHE_HOLDER["cache"]()


def _open_and_track() -> duckdb.DuckDBPyConnection:
    return connect_read_only()


def release_cached_connections() -> None:
    """Drop the cache and close every handle the app opened.

    Called by the test suite after any page rendering, and available to a shutdown hook. Without it,
    an AppTest run leaves a read-only handle open and the next write to the lakehouse fails with
    ``Can't open a connection to same database file with a different configuration``.
    """
    cache = _CACHE_HOLDER.pop("cache", None)
    if cache is not None:  # pragma: no cover - clearing outside a Streamlit runtime must not raise
        with contextlib.suppress(Exception):
            cache.clear()
    while _OPEN_CONNECTIONS:
        connection = _OPEN_CONNECTIONS.pop()
        with contextlib.suppress(duckdb.Error):  # pragma: no cover - already closed
            connection.close()


def connect_read_only() -> duckdb.DuckDBPyConnection:
    """Open the lakehouse read-only; the app must never be able to write."""
    path = db_path()
    if not path.is_file():
        raise FileNotFoundError(
            f"No lakehouse at {path}. Build it with:\n\n"
            "  python -m src.run_pipeline ingest\n  python -m src.run_pipeline dbt"
        )
    connection = duckdb.connect(str(path), read_only=True)
    # Tracked so release_cached_connections() can close it: a read-only handle left open in this
    # process blocks any later writer ("different configuration"), which is how an AppTest run used
    # to break the lakehouse suite that ran after it.
    _OPEN_CONNECTIONS.append(connection)
    return connection


# ------------------------------------------------------------------------------- formatting
def format_value(value: Any, fmt: str) -> str:
    """Render one KPI value with its declared format, tolerating nulls and weird types."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "n/a"
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return str(value)
    formatter = FORMATTERS.get(fmt)
    return formatter(numeric) if formatter else f"{numeric:,.2f}"


def pct(value: Any, digits: int = 1) -> str:
    """Format a 0..1 ratio as a percentage string."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "n/a"
    return f"{float(value) * 100:.{digits}f}%"


def label_kpi(kpi_id: str) -> str:
    """Human label for a KPI id (used in captions and tests)."""
    defs = kpi.definitions()
    return defs[kpi_id].name if kpi_id in defs else kpi_id


# ------------------------------------------------------------------------------- rendering
def kpi_card(
    result: kpi.KpiResult,
    *,
    column: str = "value",
    help_text: str | None = None,
    delta: tuple[str, str] | None = None,
    store: dict[str, Any] | None = None,
) -> None:
    """Render one metric card with its value and a traceable SQL expander underneath."""
    import streamlit as st

    defs = kpi.definitions(store)
    fmt = defs[result.kpi_id].format if result.kpi_id in defs else "decimal"
    if not result.ok:
        st.metric(result.name, "error", help=result.error)
        return
    raw = result.row().get(column)
    st.metric(result.name, format_value(raw, fmt), help=help_text or _first_sentence(result, store))
    if delta:
        st.caption(f"{delta[0]} {delta[1]}")


def _first_sentence(result: kpi.KpiResult, store: dict[str, Any] | None = None) -> str:
    definition = kpi.definitions(store).get(result.kpi_id)
    if not definition:
        return ""
    text = definition.definition.strip().replace("\n", " ")
    return text[:220] + ("…" if len(text) > 220 else "")


def sql_trace(result: kpi.KpiResult, *, expanded: bool = False, store: dict[str, Any] | None = None) -> None:
    """The audit trail: the KPI id, version, filters and the exact SQL executed."""
    import streamlit as st

    with st.expander(f"SQL trace · `{result.kpi_id}` v{result.version} · {result.duration_ms:.0f} ms", expanded=expanded):
        st.caption("Every dashboard number comes from this statement, executed read-only against the gold layer.")
        st.code(result.sql, language="sql")
        if result.params:
            st.caption(f"Bound parameters: `{result.params}`")
        if result.dropped_filters:
            st.caption(f"Filters ignored (not supported by this KPI): {', '.join(result.dropped_filters)}")
        definition = kpi.definitions(store).get(result.kpi_id)
        if definition:
            st.markdown(f"**Definition.** {definition.definition}")
            st.caption(f"Grain: `{definition.grain}` · source: `{definition.source}` · unit: `{definition.unit}`")
            for caveat in definition.caveats:
                st.markdown(f"- :gray[{caveat}]")


def callout(title: str, body: str, *, tone: str = "neutral") -> None:
    """A data-storytelling box: what the number means, in a business-review voice."""
    import streamlit as st

    accent = {
        "neutral": COLORS["primary"],
        "positive": COLORS["positive"],
        "warning": COLORS["warning"],
        "risk": COLORS["accent"],
    }.get(tone, COLORS["primary"])
    st.markdown(
        f"""
        <div style="border-left:4px solid {accent};background:#f7f9fb;padding:12px 16px;margin:6px 0 14px 0;
                    border-radius:0 6px 6px 0;">
          <div style="font-weight:600;color:{accent};margin-bottom:4px;">{html.escape(title)}</div>
          <div style="font-size:0.92rem;color:#1f2937;line-height:1.45;">{body}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def caveat_box(result: kpi.KpiResult, *, store: dict[str, Any] | None = None) -> None:
    """Surface a KPI's caveats next to the chart, not buried in documentation."""
    import streamlit as st

    definition = kpi.definitions(store).get(result.kpi_id)
    if not definition or not definition.caveats:
        return
    with st.expander("Read with care", expanded=False):
        for caveat in definition.caveats:
            st.markdown(f"- {caveat}")


def bar_chart(
    frame: pd.DataFrame,
    x: str,
    y: str,
    *,
    title: str,
    color: str | None = None,
    orientation: str = "v",
    text_format: str = ".2s",
    height: int = 320,
) -> go.Figure:
    """Horizontal/vertical bar chart with the house style applied."""
    fig = go.Figure()
    if orientation == "h":
        fig.add_trace(
            go.Bar(
                x=frame[y],
                y=frame[x],
                orientation="h",
                marker_color=color or COLORS["primary"],
                text=frame[y],
                texttemplate="%" + text_format,
                textposition="outside",
            )
        )
        fig.update_layout(yaxis={"autorange": "reversed"})
    else:
        fig.add_trace(
            go.Bar(
                x=frame[x],
                y=frame[y],
                marker_color=color or COLORS["primary"],
                text=frame[y],
                texttemplate="%" + text_format,
                textposition="outside",
            )
        )
    fig.update_layout(**{**PLOTLY_LAYOUT, "height": height, "title": title, "showlegend": False})
    return fig


def line_chart(
    frame: pd.DataFrame,
    x: str,
    series: Sequence[str],
    *,
    title: str,
    y_title: str = "",
    percent_axis: bool = False,
    height: int = 340,
) -> go.Figure:
    """Multi-series time trend."""
    fig = go.Figure()
    for i, column in enumerate(series):
        fig.add_trace(
            go.Scatter(
                x=frame[x],
                y=frame[column],
                mode="lines+markers",
                name=column.replace("_", " "),
                line={"width": 2, "color": COLORS["series"][i % len(COLORS["series"])]},
                marker={"size": 4},
            )
        )
    fig.update_layout(**{**PLOTLY_LAYOUT, "height": height, "title": title, "yaxis_title": y_title})
    fig.update_yaxes(tickformat=".0%" if percent_axis else None)
    return fig


def pie_chart(frame: pd.DataFrame, labels: str, values: str, *, title: str) -> go.Figure:
    """Donut for mix-style KPIs (payment mix, region split)."""
    fig = go.Figure(
        go.Pie(
            labels=frame[labels],
            values=frame[values],
            hole=0.55,
            marker={"colors": COLORS["series"]},
            textinfo="label+percent",
        )
    )
    fig.update_layout(**{**PLOTLY_LAYOUT, "height": 340, "title": title, "showlegend": False})
    return fig


# ------------------------------------------------------------------------------- export
def download_csv(frame: pd.DataFrame, filename: str, *, label: str = "Download CSV") -> None:
    """CSV export for any rendered table (acceptance requirement: export to CSV)."""
    import streamlit as st

    st.download_button(
        label,
        data=frame.to_csv(index=False).encode("utf-8"),
        file_name=filename,
        mime="text/csv",
        key=f"download-{filename}-{len(frame)}",
    )


def data_table(frame: pd.DataFrame, *, height: int | None = None) -> None:
    """A plain, sortable table (no styling games — the numbers are the point)."""
    import streamlit as st

    st.dataframe(frame, use_container_width=True, hide_index=True, height=height)


# ------------------------------------------------------------------------------- filters
@dataclass(slots=True)
class FilterBar:
    """The date / state / region filter state shared by the Executive and Operations pages."""

    filters: kpi.KpiFilters

    @property
    def active(self) -> list[str]:
        active = []
        if self.filters.states:
            active.append(f"{len(self.filters.states)} state(s)")
        if self.filters.regions:
            active.append(f"{len(self.filters.regions)} region(s)")
        if self.filters.categories:
            active.append(f"{len(self.filters.categories)} category(ies)")
        return active


def date_window(store: dict[str, Any]) -> tuple[str, str]:
    """Default window from the KPI store (complete months only)."""
    defaults = store.get("defaults", {})
    return defaults.get("date_from", "2016-09-01"), defaults.get("date_to", "2018-08-31")


def sidebar_filters(
    conn: duckdb.DuckDBPyConnection,
    store: dict[str, Any],
    *,
    with_categories: bool = False,
    key_prefix: str = "",
) -> kpi.KpiFilters:
    """Render the shared filter controls and return the resulting filter state."""
    import streamlit as st

    default_from, default_to = date_window(store)
    st.sidebar.markdown("### Filters")
    window = st.sidebar.date_input(
        "Purchase window",
        value=(date.fromisoformat(default_from), date.fromisoformat(default_to)),
        min_value=date(2016, 9, 1),
        max_value=date(2018, 10, 17),
        key=f"{key_prefix}window",
        help="Defaults to the complete months in the dataset (2016-09 .. 2018-08).",
    )
    if isinstance(window, tuple) and len(window) == 2:
        date_from, date_to = window[0].isoformat(), window[1].isoformat()
    else:  # user picked a single date mid-interaction
        date_from, date_to = default_from, default_to

    states = st.sidebar.multiselect(
        "Customer state",
        kpi.dimension_values(conn, "state", store),
        key=f"{key_prefix}states",
        placeholder="All states",
    )
    regions = st.sidebar.multiselect(
        "Region",
        kpi.dimension_values(conn, "region", store),
        key=f"{key_prefix}regions",
        placeholder="All regions",
    )
    categories: list[str] = []
    if with_categories:
        categories = st.sidebar.multiselect(
            "Category (top 25 by GMV)",
            _top_categories(conn, store),
            key=f"{key_prefix}categories",
            placeholder="All categories",
        )
    st.sidebar.caption(
        f"Window: **{date_from} → {date_to}**. All KPIs apply it to `purchase_ts`; "
        "trend KPIs additionally drop truncated months."
    )
    if categories:
        st.sidebar.caption(
            "Category applies to item-level KPIs (seller quality, line-item SLA). Order-level KPIs "
            "declare that they cannot honour it, so they ignore it rather than return a wrong number — "
            "each card's SQL trace names the filters it dropped."
        )
    return kpi.KpiFilters(
        date_from=date_from,
        date_to=date_to,
        states=tuple(states),
        regions=tuple(regions),
        categories=tuple(categories),
    )


def _top_categories(conn: duckdb.DuckDBPyConnection, store: dict[str, Any], limit: int = 25) -> list[str]:
    """The 25 biggest categories by GMV — the ones a merchant actually filters on."""
    values = kpi.dimension_values(conn, "category_by_gmv", store)
    if not values:
        return []
    return values[:limit]


__all__ = [
    "COLORS",
    "AppData",
    "FilterBar",
    "bar_chart",
    "callout",
    "caveat_box",
    "connect_read_only",
    "data_table",
    "date_window",
    "db_path",
    "download_csv",
    "format_value",
    "kpi_card",
    "label_kpi",
    "line_chart",
    "pct",
    "pie_chart",
    "sidebar_filters",
    "sql_trace",
]
