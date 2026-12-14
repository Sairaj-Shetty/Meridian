"""Inference: what each column *means*, which column is the key, which files relate.

A profile says what the bytes are; this module says what they are *for*. Every inference carries a
confidence and a reason, because a company has to be able to disagree with it:

* **Role** — date, amount, quantity, id, category, status, geo, text, flag. Role drives which
  analytics a dataset can support (a dataset with no date cannot have a trend KPI) and is therefore
  the input to the capability matrix in Phase 9.
* **Primary key** — a column that is unique, non-null and looks like an identifier. A key is a
  *suggestion*: publish requires it to be confirmed, because a wrong key silently changes every
  count.
* **Relationship** — a foreign key between two tables, found by value overlap: if ≥ 80% of a
  child column's distinct values appear in a candidate parent key, they are related. The evidence is
  the overlap fraction, never a guess from the name alone.

Nothing here is authoritative. Each inference is stored with ``confirmed_by`` empty (inferred) and a
human confirmation flips it; a critical mapping (a key, a date, a PII block) cannot be published
unconfirmed. That is the point of the confirmation step: inference proposes, a person disposes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Final

from platform_core.profile import ColumnProfile, DatasetProfile

#: Column-name tokens -> role. Ordered from most specific to least so "order_date" is a date before
#: it is an id. A value-based check backs the name check (a date column named "d" still works).
#:
#: Vocabulary note: "payment" is a *method or channel* (card, cash, wallet), not an amount; "month"
#: is a date only when the values parse as one (MonthlyCharges is a price, not a month). Those two
#: cost real misclassifications on the telco dataset before the vocabulary was narrowed, which is why
#: a name hint for a numeric column also requires the *type* to agree.
_ROLE_HINTS: Final[dict[str, tuple[str, ...]]] = {
    "date": ("date", "timestamp", "created_at", "updated_at", "order_ts", "purchase_ts", "when"),
    "amount": ("amount", "revenue", "gmv", "price", "total", "cost", "income", "charge", "charges",
               "value", "balance", "salary", "fee", "spend", "profit", "margin", "cogs"),
    "quantity": ("quantity", "qty", "count", "units", "volume", "items", "tenure", "frequency"),
    "id": ("id", "uuid", "guid", "key", "code", "number", "invoice", "reference"),
    "status": ("status", "stage", "churn", "delivered", "cancelled", "paid", "subscribed", "active"),
    "category": ("category", "product", "type", "line", "segment", "group", "class", "department", "brand",
                 "payment", "method", "channel", "service", "plan", "contract"),
    "geo": ("state", "city", "country", "region", "branch", "zone", "district", "province", "location", "lat",
            "lon", "lng", "latitude", "longitude", "geography"),
    "flag": ("is_", "has_", "eligible", "enabled"),
    "text": ("description", "comment", "notes", "text", "message", "reason", "review"),
}

#: Low-cardinality string columns are categories; a column with > this many distinct values is text.
_LOW_CARDINALITY: Final[int] = 40

#: A relationship needs at least this fraction of the child's distinct values to appear in the parent.
RELATIONSHIP_OVERLAP: Final[float] = 0.8

#: A primary-key candidate must be (near-)unique and near-complete.
KEY_UNIQUENESS_MIN: Final[float] = 0.98
KEY_COMPLETENESS_MIN: Final[float] = 0.98


@dataclass(slots=True)
class RoleInference:
    column: str
    role: str
    confidence: float
    why: str
    confirmed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"column": self.column, "role": self.role, "confidence": round(self.confidence, 2),
                "why": self.why, "confirmed": self.confirmed}


@dataclass(slots=True)
class KeyCandidate:
    table: str
    column: str
    kind: str  # "primary" | "foreign"
    confidence: float
    why: str
    references: str = ""  # for foreign keys: "table.column"
    confirmed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"table": self.table, "column": self.column, "kind": self.kind,
                "confidence": round(self.confidence, 2), "why": self.why,
                "references": self.references, "confirmed": self.confirmed}


@dataclass(slots=True)
class Relationship:
    child_table: str
    child_column: str
    parent_table: str
    parent_column: str
    overlap: float  # shared distinct values / child distinct values
    cardinality: str  # "many-to-one" (child values repeat) | "one-to-one"
    why: str
    confirmed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"child_table": self.child_table, "child_column": self.child_column,
                "parent_table": self.parent_table, "parent_column": self.parent_column,
                "overlap": round(self.overlap, 3), "cardinality": self.cardinality,
                "why": self.why, "confirmed": self.confirmed}


@dataclass(slots=True)
class Inferences:
    """Everything inferred for one dataset: roles, key candidates and nothing confirmed yet."""

    table: str
    roles: list[RoleInference] = field(default_factory=list)
    keys: list[KeyCandidate] = field(default_factory=list)

    def role_of(self, column: str) -> str:
        return next((role.role for role in self.roles if role.column == column), "unknown")

    def as_dict(self) -> dict[str, Any]:
        return {"table": self.table, "roles": [r.as_dict() for r in self.roles],
                "keys": [k.as_dict() for k in self.keys]}


def _tokens(column: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column)
    return [token for token in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if token]


def _matches(tokens: list[str], hints: tuple[str, ...]) -> bool:
    """True when a hint matches a whole token (so ``payment`` does not match inside ``prepayment``,
    and ``id`` does not match inside ``paid``), or when a hint is a multi-word phrase contained in the
    column name."""
    joined = "_".join(tokens)
    for hint in hints:
        if "_" in hint and hint in joined:
            return True
        if hint.endswith("_") and any(token.startswith(hint) for token in tokens):
            return True
        if hint in tokens:
            return True
    return False


def infer_role(column: ColumnProfile) -> RoleInference:
    """The business role of one column, with a confidence and a reason."""
    tokens = _tokens(column.name)
    joined = "_".join(tokens)

    # A date/datetime type is a date role no matter what it is called.
    if column.inferred_type in {"date", "datetime"}:
        return RoleInference(column.name, "date", 0.95 if column.inferred_type == "date" else 0.9,
                             f"values parse as {column.inferred_type}")

    # A primary key is its own role, inferred from uniqueness.
    if column.distinct_count == column.non_null_count and column.non_null_count > 0 and column.inferred_type in {"string", "integer"}:
        key_hint = any(token in {"id", "key", "uuid", "guid", "code", "number"} for token in tokens) or joined.endswith("id")
        if key_hint or column.inferred_type == "string":
            return RoleInference(column.name, "id", 0.8 if key_hint else 0.6,
                                 "unique and complete" + (" with an identifier-like name" if key_hint else ""))

    # Value-based role checks first for booleans.
    if column.inferred_type == "boolean":
        return RoleInference(column.name, "flag", 0.85, "two-valued true/false or yes/no")

    # Name hints, most specific first. A name hint whose role implies a type must agree with the
    # inferred type: a column named "monthly charges" that holds numbers is an amount, never a date.
    numeric = column.inferred_type in {"decimal", "integer"}
    for role in ("date", "amount", "quantity", "id", "geo", "status", "category", "text"):
        if not _matches(tokens, _ROLE_HINTS[role]):
            continue
        if role in {"amount", "quantity"} and not numeric:
            continue
        if role in {"date", "status", "category"} and numeric:
            continue
        confidence = 0.75
        if role == "amount":
            confidence = 0.9
        elif role == "quantity" or (role == "geo" and column.distinct_count <= 200):
            confidence = 0.85
        elif role == "id" and column.inferred_type in {"string", "integer"}:
            confidence = 0.7
        return RoleInference(column.name, role, confidence, f"name matches `{role}` vocabulary")

    # A numeric column with a low distinct count relative to rows is a measure; a low-cardinality
    # string column is a category.
    if column.inferred_type in {"integer", "decimal"}:
        kind = "quantity" if column.inferred_type == "integer" else "amount"
        return RoleInference(column.name, kind, 0.55, f"numeric ({column.inferred_type}) with no name hint")
    if column.inferred_type == "string" and 0 < column.distinct_count <= _LOW_CARDINALITY:
        return RoleInference(column.name, "category", 0.6, f"{column.distinct_count} distinct values (low cardinality)")
    if column.inferred_type == "string":
        return RoleInference(column.name, "text", 0.5, "free text")
    return RoleInference(column.name, "unknown", 0.3, "no signal")


def infer_keys(table: str, profile: DatasetProfile) -> list[KeyCandidate]:
    """Primary-key candidates: (near-)unique, (near-)complete identifier-like columns."""
    candidates: list[KeyCandidate] = []
    for column in profile.columns:
        if profile.row_count == 0 or column.non_null_count == 0:
            continue
        uniqueness = column.distinct_count / column.non_null_count
        completeness = column.non_null_count / profile.row_count
        if uniqueness < KEY_UNIQUENESS_MIN or completeness < KEY_COMPLETENESS_MIN:
            continue
        tokens = _tokens(column.name)
        looks_like_id = (
            column.inferred_type in {"string", "integer"}
            and (any(token in {"id", "key", "uuid", "guid", "code", "number", "invoice"} for token in tokens)
                 or column.name.lower().endswith("id"))
        )
        if not looks_like_id:
            continue
        confidence = 0.9 if (uniqueness == 1.0 and completeness == 1.0) else 0.75
        candidates.append(
            KeyCandidate(
                table=table,
                column=column.name,
                kind="primary",
                confidence=confidence,
                why=f"{column.distinct_count:,} distinct of {column.non_null_count:,} non-null "
                    f"({uniqueness:.0%} unique), {completeness:.0%} complete, identifier-like name",
            )
        )
    candidates.sort(key=lambda c: (-c.confidence, c.column))
    return candidates


def infer_dataset(table: str, profile: DatasetProfile) -> Inferences:
    inferences = Inferences(table=table)
    inferences.roles = [infer_role(column) for column in profile.columns]
    inferences.keys = infer_keys(table, profile)
    return inferences


# ------------------------------------------------------------------------------------ relationships
#: A relationship *parent* must be a near-unique column: a value set that repeats heavily in the
#: parent is not a key to point at. Without this, two unrelated files that both have a Gender column
#: "relate" 100% — a false positive that would make every relationship suggestion worthless.
_PARENT_UNIQUENESS_MIN: Final[float] = 0.9


@dataclass(slots=True)
class _ColumnValues:
    table: str
    column: str
    distinct: set[str]
    non_null: int = 0
    rows: int = 0

    @property
    def uniqueness(self) -> float:
        return len(self.distinct) / self.non_null if self.non_null else 0.0

    @property
    def is_low_cardinality_category(self) -> bool:
        """A handful of repeating values (gender, status, payment type) is a category, not a key."""
        return len(self.distinct) <= 40 and self.uniqueness < _PARENT_UNIQUENESS_MIN


def _distinct_values(tables: dict[str, list[list[str]]], columns: dict[str, list[str]]) -> list[_ColumnValues]:
    out: list[_ColumnValues] = []
    for table, rows in tables.items():
        for index, column in enumerate(columns[table]):
            values = {row[index] for row in rows if index < len(row) and row[index].strip()}
            non_null = sum(1 for row in rows if index < len(row) and row[index].strip())
            if 1 < len(values) <= 50_000:
                out.append(_ColumnValues(table, column, values, non_null=non_null, rows=len(rows)))
    return out


def infer_relationships(
    tables: dict[str, list[list[str]]],
    columns: dict[str, list[str]],
    *,
    profiles: dict[str, DatasetProfile] | None = None,  # noqa: ARG001 - kept for API stability
) -> list[Relationship]:
    """Find foreign-key relationships between tables by value overlap.

    A pair is related when at least :data:`RELATIONSHIP_OVERLAP` of the child's distinct values appear
    in the parent's. Strings are compared case-insensitively and stripped (``"ORD"`` == ``"ord"``),
    which matters for real exports. A self-column (same table, same column) is skipped.

    The **parent** must be a near-unique column (:data:`_PARENT_UNIQUENESS_MIN`). That single rule is
    what stops two unrelated files that both contain a ``Gender`` or ``Status`` column from "relating"
    100% — a low-cardinality category repeats in the parent and is not a key. An integer parent that
    is only a small range (1..5) is skipped for the same reason.
    """
    per_table: dict[str, _ColumnValues] = {}
    for spec in _distinct_values(tables, columns):
        per_table[f"{spec.table}\x00{spec.column}"] = spec
    helpers = list(per_table.values())
    if len(helpers) < 2:
        return []

    relationships: list[Relationship] = []
    seen: set[tuple[str, str, str, str]] = set()
    for child in helpers:
        if len(child.distinct) < 2:
            continue
        for parent in helpers:
            if child.table == parent.table and child.column == parent.column:
                continue
            if (child.table, child.column) == (parent.table, parent.column):
                continue
            key = (child.table, child.column, parent.table, parent.column)
            if key in seen:
                continue
            # A parent key must be (near-)unique: a value set that is repeated many times in the
            # parent is not a key to point at. This is intrinsic (computed from the column itself),
            # so it holds even when no profiles were supplied.
            if parent.uniqueness < _PARENT_UNIQUENESS_MIN or parent.is_low_cardinality_category:
                continue
            child_lower = {v.strip().lower() for v in child.distinct}
            parent_lower = {v.strip().lower() for v in parent.distinct}
            # Skip trivially tiny integer ranges as parents (1..5 overlaps with almost anything).
            if parent_lower and all(v.isdigit() and int(v) <= 10 for v in parent_lower):
                continue
            shared = child_lower & parent_lower
            overlap = len(shared) / len(child_lower) if child_lower else 0.0
            if overlap < RELATIONSHIP_OVERLAP:
                continue
            # Do not propose the reverse when the child is itself unique and the overlap is 1.0 in
            # both directions: treat the smaller-domain (more "key-like") side as the parent.
            reverse_share = len(shared) / len(parent_lower) if parent_lower else 0.0
            cardinality = "one-to-one" if reverse_share >= KEY_UNIQUENESS_MIN else "many-to-one"
            # Prefer the direction child-many -> parent-one. If this direction is one-to-one and the
            # parent has more distinct values than the child, skip — the reverse is the better guess.
            if cardinality == "one-to-one" and len(parent.distinct) > len(child.distinct):
                continue
            seen.add(key)
            relationships.append(
                Relationship(
                    child_table=child.table,
                    child_column=child.column,
                    parent_table=parent.table,
                    parent_column=parent.column,
                    overlap=overlap,
                    cardinality=cardinality,
                    why=f"{len(shared):,} of {len(child.distinct):,} distinct `{child.column}` values "
                        f"({overlap:.0%}) appear in `{parent.table}.{parent.column}`",
                )
            )
    # Deterministic order: strongest first, then by name.
    relationships.sort(key=lambda r: (-r.overlap, r.child_table, r.child_column, r.parent_table, r.parent_column))
    return relationships


__all__ = [
    "KEY_COMPLETENESS_MIN",
    "KEY_UNIQUENESS_MIN",
    "RELATIONSHIP_OVERLAP",
    "Inferences",
    "KeyCandidate",
    "Relationship",
    "RoleInference",
    "infer_dataset",
    "infer_keys",
    "infer_relationships",
    "infer_role",
]
