"""Meridian Streamlit application (BI layer).

The app is deliberately thin: it reads the KPI store, renders results, and shows the SQL behind
every number. There is no aggregation logic in this package — if a number needs a new definition,
it is added to ``metrics/kpi_definitions.yaml`` (and versioned there), not to a page.
"""

from __future__ import annotations

__all__: list[str] = []
