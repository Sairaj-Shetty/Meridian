"""Chart specifications chosen by a KPI's *shape*, not by a fixed template.

A generated KPI store (Phase 9) knows for each metric what it returns: a single scalar, a monthly
series, a ranked breakdown, or a small distribution. A dashboard page that hard-code charts per KPI
would only ever work for the Olist dataset it was written for. Instead, :func:`spec_for` reads the
result's columns and the definition's grain/format and returns a :class:`ChartSpec` naming the chart
type and the columns to plot; :func:`figure_for` turns that into a Plotly figure.

The decision rules, in order:

1. no/errored result → ``empty`` (the page shows the reason, never a made-up zero);
2. one row, non-table format → ``metric`` (a card);
3. a ``label`` column whose values are ``YYYY-MM`` (month grain) → ``time_series``;
4. ``label`` values that are quantile names (``p50``/``p90``/``p99``) → ``distribution``;
5. ``label`` + ``value`` columns otherwise → ``bar`` (ranked breakdown);
6. anything else → ``table``.

The spec is pure data — no Streamlit — so the choice can be unit-tested on frames alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final

import pandas as pd

_MONTH_LABEL = re.compile(r"^\d{4}-\d{2}$")
_QUANTILE_LABEL = re.compile(r"^p\d{1,3}(\.\d+)?$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ChartSpec:
    """What to draw for one KPI result, and why that shape was chosen."""

    kind: str  # metric | time_series | bar | distribution | table | empty
    title: str
    x: str = ""
    y: str = ""
    y_title: str = ""
    x_title: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "title": self.title,
            "x": self.x,
            "y": self.y,
            "y_title": self.y_title,
            "x_title": self.x_title,
            "reason": self.reason,
        }


def _labels(frame: pd.DataFrame) -> list[str]:
    if "label" not in frame.columns:
        return []
    return [str(value) for value in frame["label"].dropna().tolist()]


def spec_for(
    *,
    name: str,
    frame: pd.DataFrame,
    ok: bool,
    error: str = "",
    grain: str = "",
    fmt: str = "",
) -> ChartSpec:
    """Choose a chart shape for one result frame."""
    if not ok:
        return ChartSpec(kind="empty", title=name, reason=error or "The KPI failed to execute.")
    if frame is None or frame.empty:
        return ChartSpec(kind="empty", title=name, reason="The KPI returned no rows for this window.")

    columns = list(frame.columns)
    value_column = "value" if "value" in columns else (columns[1] if len(columns) > 1 else columns[0])

    if fmt != "table" and len(frame) == 1:
        return ChartSpec(
            kind="metric",
            title=name,
            y=value_column,
            reason="a single scalar value is shown as a card",
        )

    if "label" in columns:
        labels = _labels(frame)
        if labels and all(_MONTH_LABEL.match(label) for label in labels):
            return ChartSpec(
                kind="time_series",
                title=name,
                x="label",
                y=value_column,
                x_title="month",
                reason="the label is a calendar month, so the shape is a trend",
            )
        if labels and all(_QUANTILE_LABEL.match(label) for label in labels):
            return ChartSpec(
                kind="distribution",
                title=name,
                x="label",
                y=value_column,
                x_title="quantile",
                reason="the labels are quantiles, so the shape is a distribution",
            )
        if len(frame) > 1:
            return ChartSpec(
                kind="bar",
                title=name,
                x="label",
                y=value_column,
                x_title=grain or "category",
                reason="a labelled multi-row result is a ranked breakdown",
            )

    return ChartSpec(kind="table", title=name, reason="no label/value shape — shown as a table")


def spec_for_result(result: Any, definition: Any = None) -> ChartSpec:
    """Convenience wrapper accepting a :class:`src.kpi.KpiResult` (and its definition, if loaded)."""
    return spec_for(
        name=getattr(result, "name", getattr(result, "kpi_id", "")),
        frame=getattr(result, "frame", pd.DataFrame()),
        ok=bool(getattr(result, "ok", False)),
        error=getattr(result, "error", "") or "",
        grain=getattr(definition, "grain", "") if definition is not None else "",
        fmt=getattr(definition, "format", "") if definition is not None else "",
    )


#: The house palette, mirrored from ``app/ui.py`` so this module does not import Streamlit or Plotly.
_SERIES_COLOR: Final[str] = "#1f4e79"


def figure_for(spec: ChartSpec, frame: pd.DataFrame) -> Any:
    """Build a Plotly figure for a spec. Imported lazily; returns ``None`` for non-plot shapes."""
    if spec.kind in {"empty", "metric", "table"}:
        return None
    import plotly.graph_objects as go

    layout: dict[str, Any] = {
        "margin": {"l": 10, "r": 10, "t": 40, "b": 10},
        "height": 320,
        "font": {"size": 12},
        "title": spec.title,
        "showlegend": False,
    }
    if spec.kind == "time_series":
        fig = go.Figure(
            go.Scatter(
                x=frame[spec.x],
                y=frame[spec.y],
                mode="lines+markers",
                line={"width": 2, "color": _SERIES_COLOR},
                marker={"size": 4},
            )
        )
        fig.update_layout(**layout, hovermode="x unified")
        fig.update_xaxes(title_text=spec.x_title)
        fig.update_yaxes(title_text=spec.y_title or spec.y)
        return fig
    if spec.kind in {"bar", "distribution"}:
        ordered = frame
        if spec.kind == "bar":
            ordered = frame.sort_values(spec.y, ascending=False, na_position="last")
        fig = go.Figure(
            go.Bar(
                x=ordered[spec.x].astype(str),
                y=ordered[spec.y],
                marker_color=_SERIES_COLOR,
            )
        )
        fig.update_layout(**layout)
        fig.update_xaxes(title_text=spec.x_title)
        fig.update_yaxes(title_text=spec.y_title or spec.y)
        return fig
    return None


def render(spec: ChartSpec, frame: pd.DataFrame, *, key: str = "") -> None:
    """Render a spec in Streamlit: a card for a metric, a chart for a plot, a table otherwise."""
    import streamlit as st

    if spec.kind == "empty":
        st.caption(f"{spec.title}: {spec.reason}")
        return
    if spec.kind == "metric":
        st.metric(spec.title, _format(frame.iloc[0][spec.y]) if spec.y in frame.columns else "n/a")
        return
    figure = figure_for(spec, frame)
    if figure is not None:
        st.plotly_chart(figure, use_container_width=True, key=key or None)
        return
    st.dataframe(frame, use_container_width=True, hide_index=True)


def _format(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return f"{int(number):,}"
    return f"{number:,.2f}"


__all__ = ["ChartSpec", "figure_for", "render", "spec_for", "spec_for_result"]
