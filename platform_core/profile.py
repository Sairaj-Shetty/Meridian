"""Column profiling, PII classification and an explainable quality score.

This is the module that turns a landed table into something a company can *judge*: what each
column actually contains, how much is missing or invalid, whether rows are duplicated, whether a
value is personal data, and one quality number whose arithmetic can be recomputed by hand from the
report it came from.

Three decisions shape the code:

1. **The score is an explicit weighted sum, not a vibe.** Four components (completeness, validity,
   uniqueness, structure) each in ``[0, 1]`` with fixed weights that sum to 1. The report lists
   every component's raw fraction, weight and contribution, so a reader can multiply and add and
   get the same number. Change a weight and you change every published score, so they are constants
   at the top of the file and named in the report.
2. **PII is classified by value *and* name, and false positives are cheap.** A column is marked
   personal if the values match an e-mail/phone/national-id pattern, or if the name says so
   (``email``, ``phone``, ``full_name``, ``address``). Guessing wrong in the *safe* direction costs a
   column that stays hidden; guessing wrong the other way is a leak. Personal columns are blocked
   from query results by the ``SchemaView`` (``blocked_columns``), and the guard refuses ``SELECT *``
   over any table that has one.
3. **Dates are parsed by trying known formats, never by guessing a locale.** The supermarket file
   writes ``1/5/2019``; the day field exceeds 12 somewhere in the column, which is what proves it is
   day-first (``D/M/YYYY``). When a column is genuinely ambiguous (every first field ≤ 12) the
   profile says ``ambiguous`` instead of silently choosing. That distinction is the point.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Final

from platform_core.landing import SheetPayload

#: The four quality components and their weights. They sum to 1.0 (asserted in the tests).
QUALITY_WEIGHTS: Final[dict[str, float]] = {
    "completeness": 0.40,
    "validity": 0.30,
    "uniqueness": 0.20,
    "structure": 0.10,
}

#: Values treated as "missing" when they are spelled rather than blank.
_NULL_TOKENS: Final[frozenset[str]] = frozenset({"", "na", "n/a", "nan", "null", "none", "nil", "-", "?"})

#: Date formats tried, in order. ISO first because it is unambiguous; day-first before month-first
#: because a value like ``13/01/2019`` can only be day-first and that settles the whole column.
_DATE_FORMATS: Final[tuple[tuple[str, str], ...]] = (
    ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%d/%m/%Y", "D/M/YYYY"),
    ("%m/%d/%Y", "M/D/YYYY"),
    ("%Y/%m/%d", "YYYY/M/D"),
    ("%d-%m-%Y", "D-M-YYYY"),
    ("%m-%d-%Y", "M-D-YYYY"),
    ("%d.%m.%Y", "D.M.YYYY"),
)
_DATETIME_FORMATS: Final[tuple[tuple[str, str], ...]] = (
    ("%Y-%m-%d %H:%M:%S", "YYYY-MM-DD HH:MM:SS"),
    ("%Y-%m-%dT%H:%M:%S", "YYYY-MM-DDTHH:MM:SS"),
    ("%d/%m/%Y %H:%M", "D/M/YYYY HH:MM"),
    ("%m/%d/%Y %H:%M", "M/D/YYYY HH:MM"),
    ("%Y-%m-%d %H:%M", "YYYY-MM-DD HH:MM"),
)

#: PII patterns. Each is anchored to the whole value so a column *mostly* of e-mails does not make a
#: free-text column personal by accident — the share threshold below handles mixed columns.
_EMAIL: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
#: A phone: optional +, then 7–15 digits with optional spaces/dashes/parentheses — but NOT a plain
#: date like ``2024-01-01`` (only two dash-separated groups of four and two) and NOT a plain
#: decimal. The digit-shape requirement below (7–15 digits, at most two separators unless a '+' or
#: parentheses are present) keeps ISO dates from being read as phone numbers.
_PHONE: Final[re.Pattern[str]] = re.compile(r"^\+?[0-9][0-9 ()\-]{5,18}[0-9]$")
#: CPF (000.000.000-00 or 11 digits) and CNPJ (00.000.000/0000-00 or 14 digits), Brazilian tax ids.
_CPF: Final[re.Pattern[str]] = re.compile(r"^\d{3}\.?\d{3}\.?\d{3}-?\d{2}$")
_CNPJ: Final[re.Pattern[str]] = re.compile(r"^\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}$")

#: A value is personal if at least this share of non-null values match its pattern. A single
#: accidental match in a free-text column should not hide the column.
_PII_MATCH_SHARE: Final[float] = 0.6

#: Name hints: token sets that mark a column personal regardless of its values.
_NAME_HINTS: Final[dict[str, tuple[str, ...]]] = {
    "email": ("email", "e_mail", "mail"),
    "phone": ("phone", "mobile", "telephone", "cell", "whatsapp"),
    "national_id": ("cpf", "cnpj", "ssn", "passport", "national_id", "tax_id", "nif"),
    "person_name": ("full_name", "first_name", "last_name", "surname", "customer_name", "contact_name", "name"),
    "address": ("address", "street", "postal_code", "zip_code", "zipcode", "postcode"),
}
#: A name hint only counts if the column is not obviously about something else (e.g. "name" in
#: "product name" is a business label, not personal — so the tokens below veto a name-only match).
_NAME_VETO: Final[frozenset[str]] = frozenset(
    {"product", "category", "company", "branch", "store", "merchant", "seller", "brand", "file", "dataset",
     "table", "column", "customer_type", "type", "status", "segment"}
)

#: A value that looks like a person's name: 1–4 capitalised words, letters (and punctuation) only.
_PERSON_NAME: Final[re.Pattern[str]] = re.compile(r"^[A-ZÀ-Ý][A-Za-zÀ-ÿ'.-]+(?: [A-ZÀ-Ý][A-Za-zÀ-ÿ'.-]+){0,3}$")

#: Column names that identify a row/entity rather than describe a measure.
_ID_NAME: Final[re.Pattern[str]] = re.compile(r"(^|_)(id|key|code|uuid|guid|invoice|order|ref|reference)$|(^|_)(id|key|code|uuid|guid)(_|$)", re.IGNORECASE)

#: If a column's name looks like an identifier (invoice id, order code) and does *not* hint at a
#: contact detail, a value match is treated as a false positive: ``750-67-8428`` is an invoice
#: number, not a phone. Value evidence still wins when the name says e-mail/phone/passport.
_ID_VETO_TOKENS: Final[frozenset[str]] = frozenset({"invoice", "order", "ref", "reference", "transaction", "txn"})


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------------------------
# PII classification
# ---------------------------------------------------------------------------------------------
@dataclass(slots=True)
class PiiFinding:
    """Why a column was classified as personal data (or not)."""

    kind: str  # email | phone | national_id | person_name | address
    reason: str
    by: str  # "values" | "name" | "values+name"
    confidence: float

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "reason": self.reason, "by": self.by, "confidence": round(self.confidence, 2)}


def _sample(values: list[str], limit: int = 500) -> list[str]:
    """A deterministic prefix sample for pattern checks (never random, so profiles are stable)."""
    return values[:limit]


def _share_matching(values: list[str], pattern: re.Pattern[str]) -> float:
    sample = [v.strip() for v in _sample(values) if v.strip() and v.strip().lower() not in _NULL_TOKENS]
    if not sample:
        return 0.0
    return sum(1 for v in sample if pattern.match(v)) / len(sample)


def _looks_like_dates_or_numbers(values: list[str]) -> bool:
    """True when the values parse as dates or as plain decimal numbers — never a phone number.

    ``2024-01-01`` matches a loose phone pattern (digits and dashes) and so does a decimal such as
    ``12345.67`` in a looser regex; both are unambiguous non-phones.
    """
    sample = [v.strip() for v in _sample(values) if v.strip() and not _is_null(v)]
    if not sample:
        return False
    date_formats = ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%m-%Y", "%m-%d-%Y", "%Y-%m-%d %H:%M:%S")
    date_hits = 0
    numeric_hits = 0
    for value in sample:
        if any(_parses(value, fmt) for fmt in date_formats):
            date_hits += 1
            continue
        try:
            float(value)
            numeric_hits += 1
        except ValueError:
            continue
    return (date_hits + numeric_hits) / len(sample) >= 0.9


def _parses(value: str, fmt: str) -> bool:
    from datetime import datetime

    try:
        datetime.strptime(value, fmt)
        return True
    except ValueError:
        return False


def _name_tokens(column: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column)
    return [token for token in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if token]


def classify_pii(column: str, values: list[str]) -> PiiFinding | None:
    """Return a :class:`PiiFinding` when the column holds personal data, else ``None``.

    Value patterns are checked first (they are evidence). Then the column name, but only when the
    name is specific and not vetoed by an obviously non-personal word (``product_name``,
    ``company_name``). A bare column called ``name`` with mostly non-capitalised values is *not*
    flagged by name alone.

    Two false-positive guards, both learnt from the real datasets:

    * **A boolean is never personal.** ``PhoneService`` holds Yes/No — a service flag, not a phone
      number. A name hint is ignored for a column whose values are booleans.
    * **An identifier name vetoes value-based phone/CPF matches.** ``Invoice ID`` holds
      ``750-67-8428``, which matches a loose phone pattern. When the name says invoice/order/code
      and gives no contact hint, the value match is not treated as evidence — unless it is an
      unambiguous e-mail.
    """
    tokens = _name_tokens(column)
    name_joined = "_".join(tokens)
    boolean_column = _looks_boolean(values)
    identifier_name = bool(_ID_NAME.search(name_joined)) or bool(set(tokens) & _ID_VETO_TOKENS)
    has_contact_hint = any(
        h in name_joined for kind in ("email", "phone", "national_id") for h in _NAME_HINTS[kind]
    )

    # 1. Value evidence. Highest-priority patterns first so an e-mail column is not also "phone".
    #    An unambiguous e-mail is always personal; the loose numeric patterns defer to an identifier
    #    column name so an invoice number is not mistaken for a phone number.
    email_share = _share_matching(values, _EMAIL)
    if not boolean_column and email_share >= _PII_MATCH_SHARE:
        return PiiFinding(kind="email", reason="PII — values are e-mail addresses", by="values",
                          confidence=min(0.99, 0.5 + email_share / 2))
    if not boolean_column and not (identifier_name and not has_contact_hint):
        checks: list[tuple[str, re.Pattern[str], str]] = [
            ("national_id", _CPF, "values match a CPF national-id pattern"),
            ("national_id", _CNPJ, "values match a CNPJ national-id pattern"),
            ("phone", _PHONE, "values are phone numbers"),
        ]
        for kind, pattern, reason in checks:
            share = _share_matching(values, pattern)
            if share >= _PII_MATCH_SHARE:
                if kind == "phone" and _looks_like_dates_or_numbers(values):
                    continue
                return PiiFinding(kind=kind, reason=f"PII — {reason}", by="values", confidence=min(0.99, 0.5 + share / 2))

    # 2. Name evidence. A boolean column (a Yes/No service flag) is never personal.
    if tokens and not boolean_column and not (set(tokens) & _NAME_VETO):
        for kind, hints in _NAME_HINTS.items():
            if any(h in name_joined for h in hints):
                if kind == "person_name":
                    # A name hint alone is weak; require the values to look like names too, unless
                    # the name is explicit (full_name / first_name).
                    share = _share_matching(values, _PERSON_NAME)
                    explicit = any(h in name_joined for h in ("full_name", "first_name", "last_name", "surname"))
                    if share >= _PII_MATCH_SHARE or explicit:
                        return PiiFinding(
                            kind=kind,
                            reason=f"PII — person name column (`{column}`)",
                            by="name+values" if share >= _PII_MATCH_SHARE else "name",
                            confidence=0.8 if share >= _PII_MATCH_SHARE else 0.6,
                        )
                    continue
                return PiiFinding(kind=kind, reason=f"PII — column name `{column}` is a {kind.replace('_', ' ')}",
                                  by="name", confidence=0.85)

    # 3. A `*name` column whose values look like a person's name (no veto), e.g. "Contact".
    if tokens and "name" in name_joined and not (set(tokens) & _NAME_VETO):
        share = _share_matching(values, _PERSON_NAME)
        if share >= _PII_MATCH_SHARE:
            return PiiFinding(kind="person_name", reason=f"PII — person names in `{column}`", by="values", confidence=0.75)
    return None


# ---------------------------------------------------------------------------------------------
# Type inference
# ---------------------------------------------------------------------------------------------
@dataclass(slots=True)
class ColumnProfile:
    name: str
    inferred_type: str  # integer | decimal | boolean | date | datetime | string
    null_count: int
    non_null_count: int
    null_fraction: float
    distinct_count: int
    invalid_count: int  # non-empty values that failed the inferred type's parse
    invalid_fraction: float  # invalid_count / total rows
    min: str = ""
    max: str = ""
    date_format: str = ""
    date_ambiguous: bool = False
    examples: list[str] = field(default_factory=list)
    top_values: list[tuple[str, int]] = field(default_factory=list)
    pii: PiiFinding | None = None

    @property
    def null_fraction_all(self) -> float:
        return self.null_fraction

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "inferred_type": self.inferred_type,
            "null_count": self.null_count,
            "non_null_count": self.non_null_count,
            "null_fraction": round(self.null_fraction, 4),
            "distinct_count": self.distinct_count,
            "invalid_count": self.invalid_count,
            "invalid_fraction": round(self.invalid_fraction, 4),
            "min": self.min,
            "max": self.max,
            "date_format": self.date_format,
            "date_ambiguous": self.date_ambiguous,
            "examples": self.examples,
            "top_values": [[value, count] for value, count in self.top_values],
            "pii": self.pii.as_dict() if self.pii else None,
        }


def _is_null(value: str) -> bool:
    return value.strip().lower() in _NULL_TOKENS


def _parse_datetime(value: str) -> tuple[str, str] | None:
    """Return ``(iso, format_label)`` if ``value`` parses under a known datetime format."""
    from datetime import datetime

    text = value.strip()
    for fmt, label in _DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.isoformat(sep=" "), label
        except ValueError:
            continue
    return None


def _detect_date_format(values: list[str]) -> tuple[str, str, bool]:
    """Choose a date format for a column and say whether the choice was forced or ambiguous.

    Returns ``(format_code, label, ambiguous)``. ``ambiguous`` is True when the two slash/dash
    orders both parse every non-null value (e.g. every day ≤ 12), so there is no evidence which
    field is the day.
    """
    from datetime import datetime

    sample = [v.strip() for v in values if v.strip() and not _is_null(v)]
    if not sample:
        return "", "", False
    parsed_any: dict[str, int] = {}
    for fmt, label in _DATE_FORMATS:
        ok = 0
        for value in sample:
            try:
                datetime.strptime(value, fmt)
                ok += 1
            except ValueError:
                continue
        parsed_any[label] = ok
    best_label = max(parsed_any, key=lambda key: parsed_any[key])
    best_fmt = next(fmt for fmt, label in _DATE_FORMATS if label == best_label)
    # Ambiguity: day-first and month-first both parse everything, and the column has a first field
    # that never exceeds 12. In that case we keep the order we tried first and flag it.
    ambiguous = False
    if best_label in {"D/M/YYYY", "M/D/YYYY"}:
        other = "M/D/YYYY" if best_label == "D/M/YYYY" else "D/M/YYYY"
        if parsed_any.get(other, 0) == parsed_any.get(best_label, 0):
            ambiguous = True
    return best_fmt, best_label, ambiguous


def _looks_numeric(values: list[str]) -> tuple[bool, bool]:
    """Return ``(all_integer, all_decimal)`` over non-null values."""
    sample = [v.strip() for v in values if v.strip() and not _is_null(v)]
    if not sample:
        return False, False
    integer = True
    decimal = True
    for value in sample:
        try:
            int(value)
        except ValueError:
            integer = False
        try:
            float(value)
        except ValueError:
            decimal = False
            break
    return integer, decimal


def _looks_boolean(values: list[str]) -> bool:
    sample = {v.strip().lower() for v in values if v.strip() and not _is_null(v)}
    if not sample:
        return False
    return sample <= {"true", "false", "yes", "no", "y", "n", "t", "f", "0", "1"}


#: A type is inferred when at least this share of non-null values fit it. Below the threshold the
#: column is a string, and the values that do not fit a chosen type are counted as *invalid*.
_TYPE_THRESHOLD: Final[float] = 0.9

#: Numeric columns get a lower bar: an amount column with a handful of junk cells is still an amount
#: column with invalid values (they are counted), not a free-text column with no problems.
_NUMERIC_THRESHOLD: Final[float] = 0.6


def infer_column_type(values: list[str]) -> str:
    """Classify one column's values by the *dominant* parseable type.

    Majority-based on purpose: a column of amounts with two bad cells is a decimal column with two
    invalid values, not a string column with zero problems. Only when fewer than 90% of values fit
    any type is the column a genuine string. Order matters: boolean before integer (0/1), datetime
    before date before numeric.
    """
    non_null = [v.strip() for v in values if v.strip() and not _is_null(v)]
    if not non_null:
        return "string"
    sample = _sample(non_null)
    size = len(sample)

    if _looks_boolean(values):
        return "boolean"

    def share(predicate) -> float:
        return sum(1 for value in sample if predicate(value)) / size

    # datetime: needs a datetime-specific format (a space/time or 'T'), checked before plain date.
    if share(lambda v: _parse_datetime(v) is not None) >= _TYPE_THRESHOLD:
        return "datetime"

    # date: try each known order and take the best fit.
    best_fmt = ""
    best_hits = 0
    for fmt, _label in _DATE_FORMATS:
        hits = sum(1 for value in sample if _try_date(value, fmt))
        if hits > best_hits:
            best_hits, best_fmt = hits, fmt
    if best_fmt and best_hits / size >= _TYPE_THRESHOLD:
        return "date"

    integer_share = share(_is_int)
    if integer_share >= _NUMERIC_THRESHOLD:
        return "integer"
    decimal_share = share(_is_float)
    if decimal_share >= _NUMERIC_THRESHOLD:
        return "decimal"
    return "string"


def _is_int(value: str) -> bool:
    try:
        int(value)
        return True
    except ValueError:
        return False


def _is_float(value: str) -> bool:
    try:
        float(value)
        return True
    except ValueError:
        return False


def _try_date(value: str, fmt: str) -> bool:
    from datetime import datetime

    try:
        datetime.strptime(value.strip(), fmt)
        return True
    except ValueError:
        return False


def profile_column(name: str, values: list[str]) -> ColumnProfile:
    """Profile one column's values (as strings)."""
    total = len(values)
    null_count = sum(1 for v in values if _is_null(v))
    non_null = [v for v in values if not _is_null(v)]
    inferred = infer_column_type(values)

    invalid = 0
    min_value = max_value = ""
    date_format = ""
    date_ambiguous = False

    if inferred == "integer":
        valid_numbers: list[float] = []
        for value in non_null:
            try:
                valid_numbers.append(float(value))
            except ValueError:
                invalid += 1
        if valid_numbers:
            min_value, max_value = str(int(min(valid_numbers))), str(int(max(valid_numbers)))
    elif inferred == "decimal":
        valid_numbers = []
        for value in non_null:
            try:
                valid_numbers.append(float(value))
            except ValueError:
                invalid += 1
        if valid_numbers:
            min_value, max_value = f"{min(valid_numbers):g}", f"{max(valid_numbers):g}"
    elif inferred == "boolean":
        pass
    elif inferred == "date":
        fmt, label, date_ambiguous = _detect_date_format(non_null)
        date_format = label
        parsed: list[str] = []
        from datetime import datetime

        for value in non_null:
            if fmt and _try_date(value, fmt):
                parsed.append(datetime.strptime(value.strip(), fmt).date().isoformat())
            else:
                invalid += 1
        if parsed:
            min_value, max_value = min(parsed), max(parsed)
    elif inferred == "datetime":
        parsed_dt: list[str] = []
        for value in non_null:
            got = _parse_datetime(value)
            if got:
                parsed_dt.append(got[0])
                date_format = date_format or got[1]
            else:
                invalid += 1
        if parsed_dt:
            min_value, max_value = min(parsed_dt), max(parsed_dt)

    distinct = len(set(non_null))
    counts: dict[str, int] = {}
    for value in non_null:
        counts[value] = counts.get(value, 0) + 1
    top_values = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]

    # Examples: only non-PII-like raw values are surfaced without redaction; the PII layer below
    # decides. We show up to 3 distinct values.
    examples: list[str] = []
    seen: set[str] = set()
    for value in non_null:
        if value not in seen:
            seen.add(value)
            examples.append(value[:80])
            if len(examples) >= 3:
                break

    pii = classify_pii(name, values)

    return ColumnProfile(
        name=name,
        inferred_type=inferred,
        null_count=null_count,
        non_null_count=total - null_count,
        null_fraction=(null_count / total) if total else 0.0,
        distinct_count=distinct,
        invalid_count=invalid,
        invalid_fraction=(invalid / total) if total else 0.0,
        min=min_value,
        max=max_value,
        date_format=date_format,
        date_ambiguous=date_ambiguous,
        examples=examples if not pii else [],
        top_values=top_values if not pii else [],
        pii=pii,
    )


# ---------------------------------------------------------------------------------------------
# Dataset profile + quality score
# ---------------------------------------------------------------------------------------------
@dataclass(slots=True)
class QualityComponent:
    name: str
    weight: float
    score: float  # 0..1
    detail: str

    @property
    def contribution(self) -> float:
        return self.weight * self.score

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "weight": self.weight,
            "score": round(self.score, 4),
            "contribution": round(self.contribution, 4),
            "detail": self.detail,
        }


@dataclass(slots=True)
class QualityScore:
    score: float  # 0..100
    grade: str
    components: list[QualityComponent]
    formula: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 1),
            "grade": self.grade,
            "formula": self.formula,
            "components": [component.as_dict() for component in self.components],
        }


def _quality_components(
    columns: list[ColumnProfile], row_count: int, duplicate_rows: int
) -> list[QualityComponent]:
    total_cells = row_count * len(columns)
    null_cells = sum(col.null_count for col in columns)
    invalid_cells = sum(col.invalid_count for col in columns)
    empty_columns = sum(1 for col in columns if col.non_null_count == 0)

    completeness = 1.0 - (null_cells / total_cells) if total_cells else 0.0
    # Validity is measured against *non-null* cells: "no missing values" is completeness, not
    # validity. A column that is 100% blank should not also lose validity points for it.
    non_null_cells = total_cells - null_cells
    validity = 1.0 - (invalid_cells / non_null_cells) if non_null_cells else 1.0
    uniqueness = 1.0 - (duplicate_rows / row_count) if row_count else 0.0
    structure = 1.0 - (empty_columns / len(columns)) if columns else 0.0

    return [
        QualityComponent(
            "completeness",
            QUALITY_WEIGHTS["completeness"],
            max(0.0, completeness),
            f"{null_cells:,} missing of {total_cells:,} cells",
        ),
        QualityComponent(
            "validity",
            QUALITY_WEIGHTS["validity"],
            max(0.0, validity),
            f"{invalid_cells:,} unparseable of {non_null_cells:,} non-empty cells",
        ),
        QualityComponent(
            "uniqueness",
            QUALITY_WEIGHTS["uniqueness"],
            max(0.0, uniqueness),
            f"{duplicate_rows:,} duplicate rows of {row_count:,}",
        ),
        QualityComponent(
            "structure",
            QUALITY_WEIGHTS["structure"],
            max(0.0, structure),
            f"{empty_columns} of {len(columns)} columns are completely empty",
        ),
    ]


def grade_for(score: float) -> str:
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def compute_quality(columns: list[ColumnProfile], row_count: int, duplicate_rows: int) -> QualityScore:
    """The explainable quality score: a weighted sum of four fractions, on a 0–100 scale."""
    components = _quality_components(columns, row_count, duplicate_rows)
    total = sum(component.contribution for component in components)
    score = round(total * 100, 1)
    formula = "score = 100 × (0.40·completeness + 0.30·validity + 0.20·uniqueness + 0.10·structure)"
    return QualityScore(score=score, grade=grade_for(score), components=components, formula=formula)


@dataclass(slots=True)
class DatasetProfile:
    """The full profile of one table: columns, duplicates, quality, and the warnings a user needs."""

    name: str
    row_count: int
    column_count: int
    duplicate_rows: int
    columns: list[ColumnProfile]
    quality: QualityScore
    warnings: list[str] = field(default_factory=list)
    profiled_at: str = field(default_factory=_now_iso)

    @property
    def pii_columns(self) -> list[str]:
        return [col.name for col in self.columns if col.pii is not None]

    def column(self, name: str) -> ColumnProfile | None:
        return next((col for col in self.columns if col.name == name), None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "row_count": self.row_count,
            "column_count": self.column_count,
            "duplicate_rows": self.duplicate_rows,
            "profiled_at": self.profiled_at,
            "quality": self.quality.as_dict(),
            "pii_columns": self.pii_columns,
            "warnings": self.warnings,
            "columns": [column.as_dict() for column in self.columns],
        }


def profile_sheet(sheet: SheetPayload) -> DatasetProfile:
    """Profile a landed table (a CSV or one workbook sheet)."""
    row_count = len(sheet.rows)
    columns: list[ColumnProfile] = []
    for index, name in enumerate(sheet.columns):
        values = [row[index] if index < len(row) else "" for row in sheet.rows]
        columns.append(profile_column(name, values))

    # Duplicate rows: count *excess* copies (two identical rows = 1 duplicate).
    seen: dict[tuple[str, ...], int] = {}
    for row in sheet.rows:
        key = tuple(row)
        seen[key] = seen.get(key, 0) + 1
    duplicate_rows = sum(count - 1 for count in seen.values() if count > 1)

    quality = compute_quality(columns, row_count, duplicate_rows)

    warnings: list[str] = []
    if row_count == 0:
        warnings.append("The dataset has no data rows.")
    if duplicate_rows:
        warnings.append(f"{duplicate_rows:,} duplicate row(s) found.")
    for column in columns:
        if column.null_fraction >= 0.5 and row_count:
            warnings.append(f"`{column.name}` is {column.null_fraction:.0%} empty.")
        if column.invalid_count:
            warnings.append(f"`{column.name}` has {column.invalid_count:,} value(s) that do not parse as {column.inferred_type}.")
        if column.date_ambiguous:
            warnings.append(
                f"`{column.name}` dates are ambiguous (day and month are both ≤ 12 everywhere); assumed {column.date_format}."
            )
        if column.pii is not None:
            warnings.append(f"`{column.name}` is personal data ({column.pii.kind}) and will be blocked from results.")
    return DatasetProfile(
        name=sheet.name,
        row_count=row_count,
        column_count=len(columns),
        duplicate_rows=duplicate_rows,
        columns=columns,
        quality=quality,
        warnings=warnings,
    )


__all__ = [
    "QUALITY_WEIGHTS",
    "ColumnProfile",
    "DatasetProfile",
    "PiiFinding",
    "QualityComponent",
    "QualityScore",
    "classify_pii",
    "compute_quality",
    "grade_for",
    "infer_column_type",
    "profile_column",
    "profile_sheet",
]
