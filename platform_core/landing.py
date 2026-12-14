"""Safe intake for uploaded datasets — the only door company files come through.

An upload endpoint is the most exposed code in a multi-tenant platform: it takes bytes from an
untrusted caller and writes them to disk inside a workspace. Three properties are non-negotiable,
and all three are tested:

1. **Nothing is written until it has been validated.** The name is checked (extension *and* magic
   bytes, because ``report.csv`` can be a zip bomb or an executable), the size is checked against a
   hard ceiling, and the bytes must parse as a table. A file that fails is *quarantined* — moved to
   ``raw/quarantine/`` with a reason — never silently dropped and never partially ingested.
2. **The original upload is immutable.** The raw bytes are copied once to ``raw/uploads/<sha256>.<ext>``
   with a temp-file + rename, so a concurrent reader sees either nothing or a complete file. Every
   landing record points at that file; nothing ever rewrites it. Versioning works by *adding* a new
   landing and a new physical table, never by editing an old one.
3. **Filenames are never trusted as paths.** Only a sanitised display name is kept; the file on disk
   is addressed by its content hash. A filename containing ``../`` cannot escape because it is never
   used as a path component.

CSV and Excel (``.xlsx`` via openpyxl) are supported. A workbook may carry several sheets: each
becomes a candidate dataset, which is the multi-file case a company actually hits (one workbook per
month, one sheet per region) rather than a single tidy CSV.

What this module deliberately does *not* do: infer business meaning, score quality, or write to the
warehouse. That is :mod:`platform_core.profile`, :mod:`platform_core.infer` and the publish path.
Keeping intake separate is what lets the raw copy be immutable while profiling re-runs freely.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

#: Extension -> the accepted format family.
ALLOWED_EXTENSIONS: Final[dict[str, str]] = {
    ".csv": "csv",
    ".xlsx": "xlsx",
}

#: Hard size ceiling for one uploaded file: 50 MB. A bigger file is refused, not truncated — a
#: truncated dataset that still "publishes" is a silently wrong number waiting to happen.
MAX_UPLOAD_BYTES: Final[int] = 50 * 1024 * 1024

#: Hard ceiling on rows for profiling/inference: a 50 MB CSV of wide rows can be millions of lines,
#: and profiling every cell in a request is a denial of service. The full file is still landed;
#: profiling samples up to this many rows and says so.
MAX_PROFILE_ROWS: Final[int] = 500_000

#: Ceiling on sheets in a workbook and columns per sheet — bounded work per request.
MAX_SHEETS: Final[int] = 40
MAX_COLUMNS: Final[int] = 500

#: Magic bytes. A ``.csv`` is text (no reliable magic), so CSV is checked for *not* being a binary
#: container; xlsx must be a ZIP whose first entry is the workbook structure.
_ZIP_MAGIC: Final[bytes] = b"PK\x03\x04"
#: A CSV is refused if it begins with these signatures — a renamed binary, not a table.
_BINARY_SIGNATURES: Final[tuple[bytes, ...]] = (
    b"\x7fELF",  # ELF executable
    b"MZ",  # PE/DOS executable
    b"%PDF",  # PDF with a .csv name
    b"\x89PNG",  # PNG
    b"\xff\xd8\xff",  # JPEG
    b"GIF8",  # GIF
)

#: A display name is reduced to a safe basename. It is only ever used for messages and metadata —
#: the file on disk is addressed by hash — so this is defence in depth, not the boundary.
_SAFE_NAME: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._ -]")


class LandingError(ValueError):
    """An upload was refused, with a reason a user can act on."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class SheetPayload:
    """One parsed table: the columns as text (first row) and the body rows (also text).

    Values are carried as strings at this stage. Type inference happens later and records what it
    inferred; keeping the parsed table untyped here means a re-profile can change its mind without
    re-uploading, and it keeps the raw copy the single source of truth.
    """

    name: str
    columns: list[str]
    rows: list[list[str]]
    truncated: bool = False

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "columns": self.columns,
            "row_count": len(self.rows),
            "truncated": self.truncated,
        }


@dataclass(slots=True)
class Landing:
    """A validated, immutable upload.

    ``sha256`` is the identity: the same bytes uploaded twice resolve to the same raw file and are
    recognised as the same content (an idempotent re-upload rather than a silent new version).
    """

    workspace: str
    filename: str
    format: str  # csv | xlsx
    sha256: str
    bytes_size: int
    raw_path: Path
    landings_dir: Path
    landed_at: str = ""
    sheets: list[SheetPayload] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def dataset_names(self) -> list[str]:
        return [sheet.name for sheet in self.sheets]

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "filename": self.filename,
            "format": self.format,
            "sha256": self.sha256,
            "bytes": self.bytes_size,
            "landed_at": self.landed_at,
            "warnings": list(self.warnings),
            "sheets": [sheet.as_dict() for sheet in self.sheets],
        }

    def write_record(self) -> Path:
        """Persist the landing manifest next to the raw copy (metadata only)."""
        target = self.landings_dir / f"{self.sha256}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.as_dict(), indent=2), encoding="utf-8")
        return target


# ------------------------------------------------------------------------------------ validation
def safe_display_name(filename: str) -> str:
    """A harmless name for logs and metadata. Never used as a filesystem path.

    Both separators are treated as directory boundaries, whatever platform this runs on: a
    Windows-style path received on Linux (``..\\evil.csv``) must be reduced to its basename there
    too, so the same upload is displayed and stored identically on Windows and POSIX.
    """
    normalised = (filename or "upload").replace("\\", "/")
    base = Path(normalised).name  # strips any directory component, either separator
    cleaned = _SAFE_NAME.sub("_", base).strip(" .") or "upload"
    return cleaned[:120]


def validate_upload(filename: str, payload: bytes) -> tuple[str, str]:
    """Return ``(display_name, format)`` or raise :class:`LandingError`.

    Checks, in order: non-empty, size ceiling, extension allow-list, magic bytes. A file is refused
    on the first check that fails, with a message naming the limit it broke.
    """
    if not payload:
        raise LandingError("The uploaded file is empty.")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise LandingError(
            f"The file is {len(payload) / 1e6:.1f} MB; the upload limit is "
            f"{MAX_UPLOAD_BYTES / 1e6:.0f} MB. Split it into smaller files."
        )
    display = safe_display_name(filename)
    suffix = Path(display).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise LandingError(f"`{display}` is not an accepted format. Upload one of: {allowed}.")
    fmt = ALLOWED_EXTENSIONS[suffix]

    if fmt == "xlsx":
        if not payload.startswith(_ZIP_MAGIC):
            raise LandingError(f"`{display}` is named .xlsx but is not a valid workbook (not a ZIP).")
        # The archive must actually contain a workbook and must not be a decompression bomb: a tiny
        # xlsx can expand to gigabytes. Check the declared uncompressed size before opening it.
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                names = archive.namelist()
                if not any(name.endswith("workbook.xml") or "xl/worksheets/" in name for name in names):
                    raise LandingError(f"`{display}` is a ZIP but not an Excel workbook.")
                declared = sum(info.file_size for info in archive.infolist())
                if declared > MAX_UPLOAD_BYTES * 4:
                    raise LandingError(
                        f"`{display}` expands to {declared / 1e6:.0f} MB; refusing a possible zip bomb."
                    )
        except zipfile.BadZipFile as exc:
            raise LandingError(f"`{display}` is not a readable workbook: {exc}") from exc
    else:  # csv
        head = payload[:16]
        if any(head.startswith(sig) for sig in _BINARY_SIGNATURES):
            raise LandingError(f"`{display}` looks like a binary file, not a CSV.")

    return display, fmt


# ------------------------------------------------------------------------------------ parsing
def _decode_text(payload: bytes) -> str:
    """Decode a CSV's bytes with BOM awareness; refuse undecodable content rather than mangling it."""
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise LandingError("The file could not be decoded as text (UTF-8 or Latin-1).")


def _normalise_header(raw: list[str]) -> list[str]:
    """Trim a header row, give empty columns a positional name, and de-duplicate."""
    header: list[str] = []
    seen: dict[str, int] = {}
    for index, cell in enumerate(raw):
        name = (cell or "").strip() or f"column_{index + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        header.append(name)
    return header


def _parse_csv(payload: bytes, name: str) -> SheetPayload:
    text = _decode_text(payload)
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration as exc:
        raise LandingError("The CSV is empty (no header row).") from exc
    columns = _normalise_header(header)
    if len(columns) > MAX_COLUMNS:
        raise LandingError(f"The CSV has {len(columns)} columns; the limit is {MAX_COLUMNS}.")
    rows: list[list[str]] = []
    truncated = False
    for record in reader:
        if not any((cell or "").strip() for cell in record):
            continue  # skip blank lines, a common trailing artefact
        if len(record) < len(columns):
            cells = [*record, *([""] * (len(columns) - len(record)))]
        elif len(record) > len(columns):
            cells = record[: len(columns)]  # ragged row: keep the columns the header declared
        else:
            cells = record
        rows.append(cells)
        if len(rows) >= MAX_PROFILE_ROWS:
            truncated = True
            break
    return SheetPayload(name=name, columns=columns, rows=rows, truncated=truncated)


def _parse_xlsx(payload: bytes, filename: str) -> list[SheetPayload]:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - openpyxl is pinned in requirements
        raise LandingError("Excel uploads need the `openpyxl` package; it is not installed.") from exc
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises several unrelated types for a corrupt file
        raise LandingError(f"`{filename}` could not be opened as an Excel workbook: {exc}") from exc
    try:
        sheet_names = workbook.sheetnames[:MAX_SHEETS]
        sheets: list[SheetPayload] = []
        for sheet_name in sheet_names:
            worksheet = workbook[sheet_name]
            iterator = worksheet.iter_rows(values_only=True)
            try:
                header_row = next(iterator)
            except StopIteration:
                continue  # an empty sheet is not a dataset
            columns = _normalise_header([_cell_text(cell) for cell in header_row])
            if not columns or all(col.startswith("column_") and not col[7:].isdigit() for col in columns):
                continue
            if len(columns) > MAX_COLUMNS:
                raise LandingError(f"Sheet `{sheet_name}` has {len(columns)} columns; the limit is {MAX_COLUMNS}.")
            rows: list[list[str]] = []
            truncated = False
            for record in iterator:
                values = [_cell_text(cell) for cell in record]
                if not any(value.strip() for value in values):
                    continue
                if len(values) < len(columns):
                    values = [*values, *([""] * (len(columns) - len(values)))]
                elif len(values) > len(columns):
                    values = values[: len(columns)]
                rows.append(values)
                if len(rows) >= MAX_PROFILE_ROWS:
                    truncated = True
                    break
            sheets.append(SheetPayload(name=sheet_name, columns=columns, rows=rows, truncated=truncated))
        if not sheets:
            raise LandingError(f"`{filename}` has no sheet with a header row and data.")
        return sheets
    finally:
        workbook.close()


def _cell_text(value: Any) -> str:
    """Render one spreadsheet cell as text, matching how the CSV path stores values."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    return str(value)


def parse_payload(payload: bytes, *, filename: str, fmt: str) -> list[SheetPayload]:
    """Parse validated bytes into one payload per table (one for CSV, one per sheet for xlsx)."""
    if fmt == "csv":
        return [_parse_csv(payload, name=safe_display_name(filename))]
    return _parse_xlsx(payload, filename=safe_display_name(filename))


# ------------------------------------------------------------------------------------ landing
def land_file(workspace, source_path: Path, *, filename: str | None = None) -> Landing:
    """Validate and land the file at ``source_path`` into ``workspace``.

    ``source_path`` is read once. The bytes are hashed, validated, parsed to prove they are a table,
    then written to ``<workspace>/raw/uploads/<sha256>.<ext>`` via temp-file + rename. A file that
    fails validation is copied to ``<workspace>/raw/quarantine/`` (so an operator can see what was
    rejected and why) and :class:`LandingError` is raised.

    Returns a :class:`Landing` whose raw file is immutable and whose ``sheets`` are the parsed tables.
    """
    display = safe_display_name(filename or Path(source_path).name)
    payload = Path(source_path).read_bytes()
    try:
        display, fmt = validate_upload(display, payload)
        sheets = parse_payload(payload, filename=display, fmt=fmt)
    except LandingError as exc:
        _quarantine(workspace, payload, display, str(exc))
        raise

    digest = hashlib.sha256(payload).hexdigest()
    uploads = workspace.raw_dir / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    raw_path = uploads / f"{digest}.{fmt}"
    if not raw_path.is_file():
        _atomic_write(raw_path, payload)

    warnings: list[str] = []
    if any(sheet.truncated for sheet in sheets):
        warnings.append(
            f"Only the first {MAX_PROFILE_ROWS:,} rows were profiled; the full file was landed."
        )
    if fmt == "xlsx" and len(sheets) > 1:
        warnings.append(f"The workbook has {len(sheets)} sheets; each becomes its own dataset.")

    landing = Landing(
        workspace=workspace.slug,
        filename=display,
        format=fmt,
        sha256=digest,
        bytes_size=len(payload),
        raw_path=raw_path,
        landings_dir=workspace.raw_dir / "landings",
        landed_at=_now(),
        sheets=sheets,
        warnings=warnings,
    )
    landing.write_record()
    return landing


def _atomic_write(target: Path, payload: bytes) -> None:
    """Write bytes to ``target`` atomically: a reader sees the old file or the new one, never half."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".land-", suffix=".part")
    os.close(handle)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(payload)
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _quarantine(workspace, payload: bytes, display: str, reason: str) -> None:
    """Keep a refused upload for inspection, with the reason beside it."""
    quarantine = workspace.raw_dir / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()[:16]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        data_path = quarantine / f"{stamp}-{digest}-{display}"
        _atomic_write(data_path, payload)
        (quarantine / f"{stamp}-{digest}.reason.txt").write_text(reason, encoding="utf-8")
    except OSError:  # pragma: no cover - quarantine is best effort; the refusal already happened
        pass


__all__ = [
    "ALLOWED_EXTENSIONS",
    "MAX_COLUMNS",
    "MAX_PROFILE_ROWS",
    "MAX_UPLOAD_BYTES",
    "Landing",
    "LandingError",
    "SheetPayload",
    "land_file",
    "parse_payload",
    "safe_display_name",
    "validate_upload",
]
