"""Ask Meridian — natural language to SQL, with the refusal visible.

The page is built around one idea: **a refusal is a feature, and it must look like one.** Every answer
shows the SQL that ran, the guard verdict, how long it took and whether the result was verified — so a
reader can tell "the warehouse says 8.11%" from "the model wrote something that happened to execute".

What the page will not do: hide a refusal behind a spinner, retry silently until something runs, or
show a number whose query it cannot display. If the guard refuses, the refusal code and reason are on
screen; if the answer is unverified, the warning is next to the table, not in a log file.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import ui  # noqa: E402
from genai import agent, catalog, providers  # noqa: E402
from src.config import get_settings  # noqa: E402

st.set_page_config(page_title="Ask Meridian · Meridian", page_icon="💬", layout="wide")

EXAMPLES = [
    "What was GMV by state?",
    "Which states have the worst late delivery rate?",
    "What is the monthly on-time delivery trend?",
    "Which categories have the worst review scores?",
    "What is the payment type mix?",
    "What is the profit margin by category?",
]


def _conn():
    return ui.cached_connection()


@st.cache_resource(show_spinner=False)
def _catalogue(db_path: str) -> catalog.Catalog:
    return catalog.default_catalog(db_path)


@st.cache_resource(show_spinner=False)
def _session(provider_name: str) -> agent.AskMeridian:
    """One assistant per provider, cached so the catalogue is not rebuilt on every keystroke."""
    connection = _conn()
    provider = providers.get_provider(offline=(provider_name == "offline"))
    # Phase 7: bind the assistant to the selected workspace's allow-list. A connection opened here is
    # already authorised; the view is what tells the guard *what* may be named.
    from platform_core.schema_view import SchemaView

    view = SchemaView.olist_demo(connection)
    return agent.AskMeridian.from_connection(
        connection, provider=provider, record=True, schema_view=view
    )


def _provider_label() -> tuple[str, str]:
    """Return (selector key, human description) without pretending a key exists."""
    settings = get_settings()
    if settings.gemini_api_key:
        return "gemini", "Gemini (remote API)"
    if settings.hf_token:
        return "huggingface", "Hugging Face (remote API)"
    if settings.ollama_host:
        return "ollama", f"Ollama at {settings.ollama_host}"
    return "offline", "offline rule engine (no credentials configured)"


def _render_answer(answer: agent.Answer) -> None:
    if answer.status == "cannot_answer":
        st.warning(f"**{answer.headline()}**\n\n{answer.explanation}")
        return
    if answer.status == "refused":
        st.error(f"**Refused by the SQL guard — `{answer.guard_code}`**\n\n{answer.explanation}")
    elif answer.status == "error":
        st.error(f"**{answer.headline()}**\n\n{answer.explanation}")
    else:
        st.success(answer.explanation)

    for warning in answer.warnings:
        st.warning(warning)

    if answer.ok and not answer.frame.empty:
        frame = answer.frame
        chart_col, table_col = st.columns([3, 2])
        numeric = [c for c in frame.columns if pd.api.types.is_numeric_dtype(frame[c])]
        with chart_col:
            if numeric and len(frame) > 1:
                measure = numeric[-1] if "pct" not in numeric[-1] else numeric[-1]
                label = frame.columns[0]
                figure = px.bar(
                    frame.head(25).sort_values(measure),
                    x=measure,
                    y=label,
                    orientation="h",
                    title=f"{measure.replace('_', ' ')} by {label.replace('_', ' ')}",
                )
                figure.update_layout(height=440, margin={"l": 0, "r": 0, "t": 40, "b": 0})
                st.plotly_chart(figure, use_container_width=True)
            else:
                st.info("This answer is a table, not a ranking — see the right.")
        with table_col:
            st.dataframe(frame, use_container_width=True, height=400)
            ui.download_csv(frame, "ask_meridian_answer.csv", label="Download answer")
    elif answer.ok:
        st.info("The query was valid and ran, but matched no rows.")

    meta = st.columns(4)
    meta[0].metric("Rows", f"{answer.row_count:,}")
    meta[1].metric("Total time", f"{answer.duration_ms / 1000:.2f}s")
    meta[2].metric("Attempts", answer.attempts)
    meta[3].metric("Verified", "yes" if answer.verified else "no")

    with st.expander("SQL that ran", expanded=answer.status != "ok"):
        if answer.sql:
            st.code(answer.sql, language="sql")
        else:
            st.caption("No SQL was executed.")
        if answer.original_sql and answer.original_sql != answer.sql:
            st.caption("Before the guard rewrote it:")
            st.code(answer.original_sql, language="sql")
        st.caption(
            f"provider `{answer.provider}` · model `{answer.model}` · LLM {answer.llm_ms / 1000:.2f}s · "
            f"execution {answer.exec_ms:.0f}ms"
            + (f" · guard notes: {', '.join(answer.notes)}" if answer.notes else "")
        )


def _governance_sidebar() -> None:
    st.sidebar.markdown("### How this works")
    st.sidebar.markdown(
        """
1. The question goes to the model with a schema **generated from the warehouse**.
2. The answer must be one `SELECT`; it is parsed (not regex-matched) and refused unless every table,
   column and function is on the allow-list.
3. Only then does it run — read-only, with a row cap and a deadline.
4. The result is re-read: an empty answer or a collapsed `GROUP BY` is flagged, not shown clean.
5. Every question, refusal and SQL is logged. Nothing is stored about the result rows.
        """
    )
    st.sidebar.caption("Try a question the warehouse cannot answer — the refusal is the demo.")


def main() -> None:
    st.title("💬 Ask Meridian")
    st.caption(
        "Questions in English, answers in SQL against the gold layer — with the guardrail in the open.\n"
        "Every number here is executed, verified and logged; a refusal is shown as a refusal."
    )

    if not ui.db_path().is_file():
        st.error(
            "No lakehouse found. Build it with `python -m src.run_pipeline ingest` and "
            "`python -m src.run_pipeline dbt`, then reload."
        )
        return

    _governance_sidebar()
    provider_key, provider_text = _provider_label()
    st.sidebar.markdown("### Backend")
    st.sidebar.info(provider_text)
    if provider_key == "offline":
        st.sidebar.caption(
            "No model credentials are configured, so routing is deterministic: a declarative intent "
            "table answers the golden questions and **declines everything else**. That is why the "
            "refusal path is easy to try — and why the held-out paraphrase score is only 25%."
        )

    session = _session(provider_key)

    if "ask_history" not in st.session_state:
        st.session_state.ask_history = []

    with st.form("ask", clear_on_submit=False):
        question = st.text_input(
            "Your question",
            placeholder="e.g. Which states have the worst late delivery rate?",
            key="ask_question",
        )
        submitted = st.form_submit_button("Ask", type="primary")

    if submitted and question.strip():
        with st.spinner("Thinking, then checking its own SQL…"):
            answer = session.ask(question.strip(), _conn(), session_id=st.session_state.get("session_id", ""))
        st.session_state.ask_history.insert(0, answer)

    st.markdown("#### Try one of these")
    columns = st.columns(3)
    for index, example in enumerate(EXAMPLES):
        if columns[index % 3].button(example, key=f"ex-{index}", use_container_width=True):
            st.session_state.ask_question = example
            st.rerun()

    history = st.session_state.ask_history
    if not history:
        st.info("Ask a question above — or press an example to see the guardrail work.")
        return

    latest = history[0]
    st.markdown(f"#### {latest.question}")
    _render_answer(latest)

    if len(history) > 1:
        with st.expander(f"Earlier questions ({len(history) - 1})"):
            for past in history[1:]:
                badge = {"ok": "✅", "cannot_answer": "🤷", "refused": "🛑", "error": "⚠️"}.get(past.status, "•")
                st.markdown(f"{badge} **{past.question}** — {past.headline()[:160]}")


main()
