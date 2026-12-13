"""Generate the gold-layer data dictionary and the dbt lineage graph.

Two artefacts, both derived from what is actually in the warehouse and in dbt's manifest:

* ``docs/data_dictionary.md`` — every gold relation: declared grain, row count, column types,
  descriptions from ``schema.yml``, and which KPIs/ML features consume it.
* ``docs/lineage.md`` (plus a Mermaid graph in the README) — bronze -> silver -> gold edges,
  extracted from ``dbt_project/target/manifest.json``, so the lineage cannot drift from the code.

Run via ``python -m src.run_pipeline docs``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

log = logging.getLogger(__name__)

GOLD = "main_gold"
SILVER = "main_silver"

#: What each gold relation is used for. Kept here (not in YAML) so it is greppable in code review.
CONSUMERS: dict[str, str] = {
    "fact_orders": "KPI layer (GMV, AOV, repeat rate, on-time %, review score, payment mix); ML delay & churn features",
    "fact_order_items": "Category/seller/product GMV breakdowns; seller concentration KPI; item-level ML features",
    "dim_customer": "Customer 360 (RFM segments, cohort heatmap); churn propensity model",
    "dim_seller": "Operations (delays by seller); seller concentration; bias audit slices",
    "dim_product": "Category analysis; freight-by-weight analysis",
    "dim_date": "Every time-series chart; month completeness flag for honest trends",
    "dim_geography": "State/region drill-downs on all three dashboards; regional bias audit",
    "dim_payment_type": "Payment-mix KPI (value share by type and instalments)",
    "dim_order_status": "Funnel and cancellation analysis",
}


@dataclass(slots=True)
class ColumnDoc:
    """One column in the dictionary."""

    name: str
    dtype: str
    nullable: bool
    description: str


@dataclass(slots=True)
class RelationDoc:
    """One gold relation in the dictionary."""

    name: str
    description: str
    rows: int
    columns: list[ColumnDoc]
    tests: list[str]
    consumers: str


def _manifest_docs(manifest_path: Path) -> dict[str, dict[str, Any]]:
    """Pull model descriptions and test names out of dbt's manifest.json."""
    if not manifest_path.is_file():
        log.warning("dbt manifest not found at %s — run `dbt docs generate` for full descriptions", manifest_path)
        return {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    for key, node in manifest.get("nodes", {}).items():
        if node.get("resource_type") != "model" or node.get("schema") != GOLD:
            continue
        columns = {
            name: (col.get("description") or "").strip()
            for name, col in (node.get("columns") or {}).items()
        }
        tests: list[str] = []
        # tests are child nodes in the graph: they depend on the model they assert on
        for other in manifest.get("nodes", {}).values():
            if other.get("resource_type") != "test":
                continue
            if key in other.get("depends_on", {}).get("nodes", []):
                test_meta = other.get("test_metadata") or {}
                label = test_meta.get("name") or other.get("name", "")
                column = (other.get("column_name") or "").strip()
                tests.append(f"{label}({column})" if column else label)
        out[node["name"]] = {
            "description": (node.get("description") or "").strip(),
            "columns": columns,
            "tests": sorted(tests),
        }
    return out


def build_dictionary(conn: duckdb.DuckDBPyConnection, manifest_path: Path) -> list[RelationDoc]:
    """Assemble the dictionary from the live warehouse + dbt manifest."""
    manifest = _manifest_docs(manifest_path)
    relations = [
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM duckdb_tables() WHERE schema_name = ? ORDER BY table_name", [GOLD]
        ).fetchall()
    ]
    docs: list[RelationDoc] = []
    for name in relations:
        columns: list[ColumnDoc] = []
        rows = conn.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
            [GOLD, name],
        ).fetchall()
        described = manifest.get(name, {}).get("columns", {})
        for col_name, dtype, is_nullable in rows:
            columns.append(
                ColumnDoc(
                    name=col_name,
                    dtype=str(dtype),
                    nullable=str(is_nullable).upper() == "YES",
                    description=described.get(col_name, ""),
                )
            )
        count = conn.execute(f"SELECT count(*) FROM {GOLD}.{name}").fetchone()[0]
        docs.append(
            RelationDoc(
                name=name,
                description=manifest.get(name, {}).get("description", ""),
                rows=int(count),
                columns=columns,
                tests=manifest.get(name, {}).get("tests", []),
                consumers=CONSUMERS.get(name, "—"),
            )
        )
    return docs


def write_dictionary(docs: list[RelationDoc], path: Path, *, run_id: str) -> Path:
    """Render the markdown data dictionary."""
    path.parent.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    total_cols = sum(len(d.columns) for d in docs)
    documented = sum(1 for d in docs for c in d.columns if c.description)
    lines = [
        "# Meridian — gold layer data dictionary",
        "",
        f"*Generated* {generated} · *run* `{run_id}`",
        "",
        f"{len(docs)} relations · {total_cols} columns · {documented} columns carry a business "
        f"description ({documented / total_cols:.0%}). Descriptions come from `dbt_project/models/"
        f"gold/schema.yml`; row counts and types are read from the live warehouse.",
        "",
        "## Relations at a glance",
        "",
        "| relation | grain | rows | columns | dbt tests |",
        "|---|---|---:|---:|---:|",
    ]
    for d in docs:
        grain = _grain(d.description)
        lines.append(f"| `{d.name}` | {grain} | {d.rows:,} | {len(d.columns)} | {len(d.tests)} |")
    lines.append("")

    for d in docs:
        lines += [
            f"## `{d.name}`",
            "",
            d.description or "_No description._",
            "",
            f"**Rows:** {d.rows:,} · **Consumers:** {d.consumers}",
            "",
            "| column | type | null? | description |",
            "|---|---|---|---|",
        ]
        for c in d.columns:
            lines.append(
                f"| `{c.name}` | {c.dtype} | {'yes' if c.nullable else 'no'} | {c.description or '—'} |"
            )
        if d.tests:
            lines += ["", "**Tests:** " + ", ".join(f"`{t}`" for t in d.tests)]
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _grain(description: str) -> str:
    """Extract the declared grain from a description (all gold models state it explicitly)."""
    marker = "Grain:"
    idx = description.find(marker)
    if idx == -1:
        return "—"
    snippet = description[idx + len(marker):].split("**")[0].split(".")[0]
    return snippet.strip().strip("_* ")[:90] or "—"


def build_lineage(manifest_path: Path) -> list[tuple[str, str]]:
    """Return (parent, child) edges among meridian-owned models."""
    if not manifest_path.is_file():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    edges: set[tuple[str, str]] = set()
    for node in manifest.get("nodes", {}).values():
        if node.get("resource_type") != "model" or node.get("package_name") != "meridian":
            continue
        child = node["name"]
        for parent_key in node.get("depends_on", {}).get("nodes", []):
            # sources live in a separate manifest section, not in `nodes`
            parent = manifest["nodes"].get(parent_key) or manifest.get("sources", {}).get(parent_key, {})
            if parent.get("resource_type") == "model":
                edges.add((parent["name"], child))
            elif parent_key.startswith("source."):
                edges.add((str(parent.get("source_name", "source")) + "." + str(parent.get("name", parent_key)), child))
    return sorted(edges)


def write_lineage(edges: list[tuple[str, str]], path: Path, *, run_id: str) -> Path:
    """Render a Mermaid lineage graph (renders on GitHub and in dbt docs)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Meridian — dbt lineage",
        "",
        f"*Generated* from `dbt_project/target/manifest.json` · *run* `{run_id}`",
        "",
        "Generated, never hand-drawn: if a model's `ref` changes, this graph changes.",
        "",
        "```mermaid",
        "flowchart LR",
        "  subgraph bronze_sg[BRONZE]",
    ]
    sources = sorted({p for p, _ in edges if "." in p})
    for s in sources:
        lines.append(f'    src_{_node_id(s)}["{s}"]')
    lines += ["  end", "  subgraph silver_sg[SILVER]"]
    silver_nodes = sorted({c for _, c in edges if c.startswith(("stg_", "silver_", "int_"))})
    for n in silver_nodes:
        lines.append(f'    {_node_id(n)}["{n}"]')
    lines += ["  end", "  subgraph gold_sg[GOLD]"]
    gold_nodes = sorted({c for _, c in edges if c.startswith(("dim_", "fact_"))})
    for n in gold_nodes:
        lines.append(f'    {_node_id(n)}["{n}"]')
    lines.append("  end")
    for parent, child in edges:
        prefix = "src_" if "." in parent else ""
        lines.append(f"    {prefix}{_node_id(parent)} --> {_node_id(child)}")
    lines += ["```", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _node_id(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in name)


__all__ = [
    "CONSUMERS",
    "ColumnDoc",
    "RelationDoc",
    "build_dictionary",
    "build_lineage",
    "write_dictionary",
    "write_lineage",
]
