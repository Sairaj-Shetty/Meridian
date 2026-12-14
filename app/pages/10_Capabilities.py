"""Capabilities — what this workspace's data can and cannot compute, and why.

The honest answer to "why is there no margin card on my dashboard?". For the selected workspace this
page lists every capability Meridian knows how to evaluate (time series, growth, category and regional
performance, payment mix, repeat rate, margin, anomaly counts, distributions, forecasting, churn and
late-delivery prediction) with:

* **available** — and the columns that make it so (one witness per requirement, so the claim is
  checkable);
* **unavailable** — and the reason, naming what is missing: *"margin unavailable: no cost or
  unit-cost column"*.

It reads only the workspace's semantic catalogue (metadata) and its generated KPI store; nothing here
is typed by hand. The same matrix decides which KPIs are generated, so the page and the dashboard
cannot disagree.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import workspace_ui  # noqa: E402
from platform_core import capability  # noqa: E402
from platform_core.registry import default_registry  # noqa: E402
from platform_core.semantic import Catalogue  # noqa: E402

st.set_page_config(page_title="Capabilities · Meridian", page_icon="🧩", layout="wide")


def main() -> None:
    from app.auth_ui import current_user  # local import keeps the module import-safe for tests

    user = current_user()
    st.title("Capabilities")
    st.caption(
        "What this workspace's data can support — and what it cannot, with the reason. "
        "Computed from the confirmed semantic catalogue of *published* datasets only."
    )

    workspace = workspace_ui.render_selector(user)
    registry = default_registry()
    try:
        target = registry.get(workspace)
    except Exception as exc:  # a workspace whose warehouse is missing
        st.warning(str(exc))
        return

    if target.kind == "builtin":
        st.info(
            "The demo workspace (`olist-demo`) is the reference dataset with a curated 33-KPI catalogue. "
            "Create a workspace, upload data on **Data onboarding**, and return here to see what that "
            "company's data can support."
        )
        return

    catalogue = Catalogue.load(target)
    matrix = capability.matrix_for(target, catalogue=catalogue)
    published = [e.name for e in catalogue.datasets.values() if e.status == "published" and e.current_version]
    drafts = [e.name for e in catalogue.datasets.values() if e.status != "published"]

    left, middle, right = st.columns(3)
    left.metric("Published datasets", f"{len(published)}")
    middle.metric("Capabilities available", f"{len(matrix.available())} / {len(matrix.capabilities)}")
    right.metric("KPIs generated", f"{matrix.kpi_count}")

    if drafts:
        st.caption(f"Not counted (not published yet): {', '.join(sorted(drafts))}.")
    if not published:
        st.markdown("No published dataset yet. Upload and publish a dataset on **Data onboarding** first.")
        return

    st.subheader("Unavailable on this data")
    unavailable = matrix.unavailable()
    if unavailable:
        for item in unavailable:
            st.warning(f"**{item.name}** — {item.reason}")
    else:
        st.success("Every capability Meridian knows how to evaluate is supported by this data.")

    st.subheader("Available")
    available = matrix.available()
    if available:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "capability": item.name,
                        "kind": item.kind,
                        "evidence (columns)": item.evidence,
                        "unlocks": ", ".join([*item.unlocks_pages, *item.unlocks_ml]) or "—",
                    }
                    for item in available
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No capability is available yet.")

    with st.expander("All capabilities and their requirements", expanded=False):
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "capability": item.name,
                        "status": "available" if item.available else "unavailable",
                        "requirements": "; ".join(
                            f"{r.description} ({'ok' if r.satisfied else 'missing'})" for r in item.requirements
                        ),
                        "reason": item.reason or "—",
                    }
                    for item in matrix.capabilities
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )

    st.caption(
        f"Workspace **{workspace}** · catalogue fingerprint `{catalogue.kpi_fingerprint or 'not generated yet'}` · "
        "the same matrix decides which KPIs are generated for the workspace dashboard."
    )


main()
