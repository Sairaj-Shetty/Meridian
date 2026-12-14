"""Data onboarding — upload a company file, see what Meridian inferred, confirm, publish.

The page is a *review* screen, not a magic button. An upload lands as a draft; the page shows the
profile and quality score, the column roles and canonical concepts that were inferred, and the
specific mappings that are still waiting for a person. Publishing is refused until those are
confirmed — so the screen cannot be clicked past into a dataset nobody agreed to.

Every step routes through :mod:`platform_core.onboarding` (the same service the CLI uses) and the
session boundary, so the UI cannot do anything the authorization layer would refuse: the role check
is done first, and a workspace the user may not reach never appears.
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
from platform_core import onboarding  # noqa: E402
from platform_core.landing import ALLOWED_EXTENSIONS, MAX_UPLOAD_BYTES  # noqa: E402
from platform_core.registry import default_registry  # noqa: E402
from platform_core.security import rbac  # noqa: E402
from platform_core.semantic import (  # noqa: E402
    CANONICAL_CONCEPTS,
    Catalogue,
    critical_unconfirmed,
)

st.set_page_config(page_title="Data onboarding · Meridian", page_icon="📥", layout="wide")

#: The roles a person may confirm a column as. Kept here so the selectbox and the stored value agree.
ROLES = ("date", "amount", "quantity", "id", "category", "status", "geo", "flag", "text", "unknown")


def _may_onboard(user) -> bool:
    return rbac.Action.ONBOARD in rbac.allowed_actions(user.role)


def _quality_table(profile: dict) -> pd.DataFrame:
    components = profile.get("quality", {}).get("components", [])
    return pd.DataFrame(
        [
            {
                "component": component["name"],
                "weight": component["weight"],
                "score": component["score"],
                "contribution": component["contribution"],
                "detail": component["detail"],
            }
            for component in components
        ]
    )


def _columns_table(entry) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "column": column.name,
                "type": column.inferred_type,
                "role": column.role,
                "canonical": column.canonical,
                "confidence": column.confidence,
                "confirmed by": column.role_confirmed_by or "—",
                "nulls": f"{column.null_fraction:.0%}",
                "invalid": column.invalid_count,
                "distinct": column.distinct_count,
                "PII": column.pii_kind or "",
            }
            for column in entry.columns
        ]
    )


def _render_confirm(workspace, dataset: str, entry, user) -> None:
    """Confirm/correct the inferences that gate publishing."""
    pending = critical_unconfirmed(entry)
    st.subheader("Confirm the inferences that matter")

    if not pending:
        st.success("Every critical mapping is confirmed — this dataset can be published.")
    else:
        st.warning(
            "A wrong primary key or date silently changes every published number. "
            "Confirm or correct each of these before publishing."
        )

    with st.expander("Columns", expanded=True):
        st.dataframe(_columns_table(entry), use_container_width=True, hide_index=True)

    columns = [column.name for column in entry.columns]
    left, right = st.columns(2)
    with left:
        chosen_column = st.selectbox("Column", columns, key=f"confirm-column-{dataset}")
        current = entry.column(chosen_column)
        chosen_role = st.selectbox(
            "Role",
            ROLES,
            index=ROLES.index(current.role) if current and current.role in ROLES else 0,
            key=f"confirm-role-{dataset}",
        )
        chosen_canonical = st.selectbox(
            "Canonical concept",
            sorted(CANONICAL_CONCEPTS),
            index=sorted(CANONICAL_CONCEPTS).index(current.canonical)
            if current and current.canonical in CANONICAL_CONCEPTS
            else 0,
            key=f"confirm-canonical-{dataset}",
        )
        if st.button("Confirm column", key=f"confirm-button-{dataset}"):
            try:
                onboarding.confirm(
                    workspace,
                    dataset,
                    column=chosen_column,
                    role=chosen_role,
                    canonical=chosen_canonical,
                    by=user.username,
                )
                st.rerun()
            except onboarding.OnboardingError as exc:
                st.warning(str(exc))
    with right:
        key_column = st.selectbox(
            "Primary key",
            ["(none)", *columns],
            index=(["(none)", *columns].index(entry.primary_key) if entry.primary_key in columns else 0),
            key=f"confirm-key-{dataset}",
        )
        if st.button("Confirm primary key", key=f"confirm-key-button-{dataset}"):
            try:
                onboarding.confirm_key(
                    workspace,
                    dataset,
                    column="" if key_column == "(none)" else key_column,
                    by=user.username,
                )
                st.rerun()
            except onboarding.OnboardingError as exc:
                st.warning(str(exc))


def _render_history(workspace, catalogue: Catalogue, dataset: str) -> None:
    entry = catalogue.datasets[dataset]
    if not entry.versions:
        st.caption("No published version yet.")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "version": version.version,
                    "published": version.published_at,
                    "by": version.published_by,
                    "rows": version.rows,
                    "quality": version.quality_score,
                    "table": version.table,
                    "added": ", ".join(version.added_columns) or "—",
                    "removed": ", ".join(version.removed_columns) or "—",
                }
                for version in sorted(entry.versions, key=lambda v: -v.version)
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )


def main() -> None:
    from app.auth_ui import current_user  # local import keeps the module import-safe for tests

    user = current_user()
    st.title("Data onboarding")
    st.caption(
        "Upload a CSV or Excel workbook. Meridian lands the original immutably, profiles it, "
        "infers what each column means — and waits for you to confirm before publishing."
    )

    if not _may_onboard(user):
        st.info(
            "Onboarding is available to workspace owners. "
            f"Your role is **{user.role}**, which can read and analyse but not upload datasets."
        )
        return

    workspace = workspace_ui.render_selector(user)
    registry = default_registry()
    try:
        target = registry.get(workspace)
    except Exception as exc:  # a workspace whose warehouse is missing
        st.warning(str(exc))
        return

    if target.kind == "builtin":
        st.info(
            "The demo workspace is read-only pipeline output. Create a workspace "
            "(`python -m platform_core create <slug>`) and upload into that."
        )
        return

    catalogue = Catalogue.load(target)
    st.caption(
        f"Workspace **{workspace}** · {len(catalogue.datasets)} dataset(s) · "
        f"uploads up to {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
    )

    upload_col, info_col = st.columns([2, 1])
    with info_col:
        st.markdown("**Accepted formats**")
        st.caption(", ".join(sorted(ALLOWED_EXTENSIONS)))
        st.caption("An .xlsx workbook may hold several sheets; each becomes a dataset.")
    with upload_col:
        uploaded = st.file_uploader(
            "Upload a file",
            type=[extension.lstrip(".") for extension in ALLOWED_EXTENSIONS],
            key="onboarding-uploader",
        )
        dataset_name = st.text_input(
            "Dataset name (optional)",
            key="onboarding-dataset-name",
            help="Defaults to the file name (plus the sheet name for multi-sheet workbooks).",
        )
        if uploaded is not None and st.button("Upload and profile", type="primary", key="onboarding-upload"):
            scratch = target.raw_dir / "incoming"
            scratch.mkdir(parents=True, exist_ok=True)
            landing_path = scratch / Path(uploaded.name).name
            landing_path.write_bytes(uploaded.getvalue())
            try:
                onboarding.upload_file(
                    target, landing_path, dataset=dataset_name.strip() or None, by=user.username
                )
                st.rerun()
            except onboarding.OnboardingError as exc:
                st.warning(str(exc))
            finally:
                landing_path.unlink(missing_ok=True)

    catalogue = Catalogue.load(target)
    if not catalogue.datasets:
        st.markdown("---")
        st.caption("No datasets yet. Upload a file above to begin.")
        return

    st.markdown("---")
    names = sorted(catalogue.datasets)
    selected = st.selectbox("Dataset", names, key="onboarding-dataset")
    entry = catalogue.datasets[selected]
    profile = entry.profile

    status = entry.status
    version = f" · v{entry.current_version}" if entry.current_version else ""
    st.subheader(f"{selected} · {status}{version}")
    metrics = st.columns(4)
    metrics[0].metric("Rows", f"{entry.row_count:,}")
    metrics[1].metric("Columns", f"{len(entry.columns)}")
    metrics[2].metric("Quality", f"{entry.quality_score:.1f} / 100")
    metrics[3].metric("Duplicates", f"{entry.duplicate_rows:,}")

    st.markdown("#### Quality score breakdown")
    st.caption(profile.get("quality", {}).get("formula", ""))
    st.dataframe(_quality_table(profile), use_container_width=True, hide_index=True)
    for warning in profile.get("warnings", []):
        st.caption(f"⚠ {warning}")

    _render_confirm(target, selected, entry, user)

    st.markdown("#### Publish")
    pending = critical_unconfirmed(entry)
    if pending:
        st.caption("Publishing is blocked until the mappings above are confirmed.")
    if st.button("Publish dataset", type="primary", key="onboarding-publish", disabled=bool(pending)):
        try:
            result = onboarding.publish(target, selected, by=user.username)
            if result.created:
                st.success(f"Published {result.dataset} v{result.version} ({result.rows:,} rows) → {result.view}")
            else:
                st.info("Content is unchanged since the last published version; no new version was created.")
        except onboarding.OnboardingError as exc:
            st.warning(str(exc))

    st.markdown("#### Version history")
    _render_history(target, catalogue, selected)

    st.markdown("#### Relationships across datasets")
    try:
        relationships = onboarding.discover_relationships(target, catalogue)
    except Exception as exc:  # pragma: no cover - a malformed upload should not crash the page
        st.caption(f"Relationships unavailable: {exc}")
        relationships = []
    if relationships:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "child": f"{r.child_table}.{r.child_column}",
                        "parent": f"{r.parent_table}.{r.parent_column}",
                        "overlap": f"{r.overlap:.0%}",
                        "cardinality": r.cardinality,
                        "why": r.why,
                    }
                    for r in relationships
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.caption("No relationships detected yet (need at least two datasets with overlapping keys).")

    st.caption(
        "This page is an onboarding preview. Dashboard, Ask Meridian and predictive analytics for "
        "uploaded workspaces arrive in later phases — today the published dataset is queryable "
        "through the platform boundary and recorded in the semantic catalogue."
    )


main()
