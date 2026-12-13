"""SHA-256 checksum utilities: hashing, sidecar files and corruption detection.

A checksum sidecar (``<file>.sha256``) is written next to every landed artefact. The sidecar is
the record of *exactly which bytes* Meridian accepted, which makes ingestion idempotent:

* a file whose hash matches the sidecar is a no-op on re-run;
* a file whose hash differs is either a legitimate upstream refresh or corruption — the run log
  and the ``_ingest_metadata.sha256`` column tell you which.

Corrupted-file test (see ``tests/test_idempotency.py``): flip a byte in a landed CSV and the
first rescan raises :class:`ChecksumMismatchError` with a message that names the file and both
hashes. It never silently "fixes" data.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

CHUNK_SIZE: Final[int] = 1024 * 1024  # 1 MiB


class ChecksumError(RuntimeError):
    """Base class for checksum problems."""


class ChecksumMismatchError(ChecksumError):
    """Raised when a file's bytes no longer match the recorded checksum."""


def sha256_file(path: Path | str) -> str:
    """Return the hex SHA-256 digest of ``path`` (streamed, memory-safe).

    Args:
        path: File to hash.

    Raises:
        FileNotFoundError: if ``path`` does not exist.
        OSError: on read errors.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"cannot hash missing file: {p}")
    digest = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(payload: bytes) -> str:
    """Hex SHA-256 of an in-memory payload (used for logical fingerprints)."""
    return hashlib.sha256(payload).hexdigest()


def sidecar_path(path: Path) -> Path:
    """Location of the checksum sidecar for ``path``."""
    return path.with_suffix(path.suffix + ".sha256")


def read_sidecar(path: Path) -> str | None:
    """Return the recorded checksum for ``path``, or ``None`` when no sidecar exists.

    A sidecar is a single-line file holding ``<sha256>``.
    """
    sc = sidecar_path(path)
    if not sc.is_file():
        return None
    recorded = sc.read_text(encoding="utf-8").strip().split()[0].lower()
    if len(recorded) != 64 or any(c not in "0123456789abcdef" for c in recorded):
        raise ChecksumError(f"malformed checksum sidecar {sc.name!r}: {recorded!r}")
    return recorded


def write_sidecar(path: Path, digest: str) -> None:
    """Atomically write ``<sha256>`` to ``<path>.sha256``."""
    sc = sidecar_path(path)
    tmp = sc.with_suffix(sc.suffix + ".tmp")
    tmp.write_text(digest.strip().lower() + "\n", encoding="utf-8")
    tmp.replace(sc)


def verify(path: Path, expected: str) -> bool:
    """Constant-time comparison of ``expected`` with the file's digest."""
    actual = sha256_file(path)
    return hmac.compare_digest(actual.lower(), expected.strip().lower())


@dataclass(frozen=True, slots=True)
class ChecksumResult:
    """Outcome of :func:`check_or_raise`."""

    path: Path
    sha256: str
    previous: str | None

    @property
    def unchanged(self) -> bool:
        """True when the bytes are identical to the last accepted version."""
        return self.previous is not None and hmac.compare_digest(self.sha256, self.previous)

    @property
    def new(self) -> bool:
        """True when there was no sidecar before (first landing)."""
        return self.previous is None


def check_or_raise(path: Path, *, trust_new: bool = True) -> ChecksumResult:
    """Hash ``path`` and compare it with its sidecar.

    Args:
        path: File to check.
        trust_new: When ``True`` a missing sidecar is accepted (first ingestion) and recorded.

    Raises:
        ChecksumMismatchError: when the file hash differs from the sidecar. The message lists the
            file, recorded digest and actual digest so the failure is actionable in a log.
    """
    actual = sha256_file(path)
    previous = read_sidecar(path)
    if previous is None:
        if not trust_new:
            raise ChecksumError(f"{path.name}: no checksum sidecar and trust_new=False")
        return ChecksumResult(path=path, sha256=actual, previous=None)
    if not hmac.compare_digest(actual, previous):
        raise ChecksumMismatchError(
            f"checksum mismatch for {path.name}: recorded={previous} actual={actual}. "
            "The file changed after it was accepted. Re-download a pristine copy "
            "(python -m src.run_pipeline ingest --force-refresh) or investigate corruption."
        )
    return ChecksumResult(path=path, sha256=actual, previous=previous)


def verify_manifest(manifest_path: Path) -> tuple[list[str], list[str]]:
    """Verify every entry of a JSON manifest of ``{filename: sha256}``.

    Returns:
        ``(ok_files, bad_files)`` — files whose bytes match vs. files that are missing or changed.
    """
    try:
        manifest: dict[str, str] = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover - defensive
        raise ChecksumError(f"cannot read manifest {manifest_path}: {exc}") from exc
    base = manifest_path.parent
    ok: list[str] = []
    bad: list[str] = []
    for name, digest in sorted(manifest.items()):
        candidate = base / name
        if not candidate.is_file() or not verify(candidate, digest):
            bad.append(name)
        else:
            ok.append(name)
    return ok, bad


def digest_many(paths: Iterable[Path]) -> dict[str, str]:
    """Hash many files, returning ``{filename: sha256}`` in the order given."""
    return {p.name: sha256_file(p) for p in paths if p.is_file()}


__all__ = [
    "ChecksumError",
    "ChecksumMismatchError",
    "ChecksumResult",
    "check_or_raise",
    "digest_many",
    "read_sidecar",
    "sha256_bytes",
    "sha256_file",
    "sidecar_path",
    "verify",
    "verify_manifest",
    "write_sidecar",
]
