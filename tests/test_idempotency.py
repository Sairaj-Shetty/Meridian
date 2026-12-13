"""Acceptance tests for Phase 1: idempotency and loud failure on corruption.

Three behaviours are contractual:

1. **Run ingestion twice** — the second run is a no-op: every dataset reports ``unchanged``,
   zero rows are rewritten, the bronze byte digest is identical and the manifest does not grow.
2. **Corrupted file fails loudly** — flipping a byte in a landed CSV raises
   :class:`ChecksumMismatchError` naming the file and both digests; the dataset is recorded as
   ``failed`` in ``pipeline_runs`` and **no** bronze artefact is modified.
3. **Truncated file fails loudly** — a 90 %-shorter file trips the volume guard and a
   contract-invalid file trips the pandera contract.
"""

from __future__ import annotations

import filecmp
from pathlib import Path

import pytest

from ingest import load_raw
from ingest.checksums import ChecksumMismatchError, sha256_file
from src import db
from src.config import Settings
from src.contracts import get_spec

pytestmark = pytest.mark.usefixtures("patched_min_rows")


def _bronze_digests(bronze_dir: Path) -> dict[str, str]:
    return {p.name: sha256_file(p) for p in sorted(bronze_dir.glob("*.parquet"))}


def test_second_ingestion_is_a_noop(test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run 1 lands everything; run 2 reports unchanged and touches no bytes."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    first = load_raw.ingest_all(settings=test_settings, run_id="test-run-0001")
    assert first.ok, [(o.dataset, o.message) for o in first.failed]
    assert len(first.succeeded) == 9, "first run must land every dataset"

    digests_after_first = _bronze_digests(test_settings.bronze_dir)
    manifest_first = db.connect(settings=test_settings)
    try:
        rows_first = int(manifest_first.execute("SELECT count(*) FROM ingest_manifest").fetchone()[0])
    finally:
        manifest_first.close()

    second = load_raw.ingest_all(settings=test_settings, run_id="test-run-0002")
    assert second.ok, [(o.dataset, o.message) for o in second.failed]
    assert len(second.unchanged) == 9, f"second run should be a no-op, got {[o.status for o in second.outcomes]}"
    assert second.rows_out == 0, "a no-op run must not rewrite any rows"
    assert _bronze_digests(test_settings.bronze_dir) == digests_after_first, "bronze bytes changed on a no-op run"

    manifest_second = db.connect(settings=test_settings)
    try:
        rows_second = int(manifest_second.execute("SELECT count(*) FROM ingest_manifest").fetchone()[0])
        run_rows = manifest_second.execute(
            "SELECT stage, status, rows_out FROM pipeline_runs WHERE run_id = 'test-run-0002'"
        ).fetchall()
    finally:
        manifest_second.close()
    assert rows_second == rows_first == 9, "manifest must not grow on re-run (upsert, not append)"
    assert all(status == "success" for _, status, _ in run_rows)
    assert all(rows_out == 0 for _, _, rows_out in run_rows)


def test_forced_rerun_rewrites_identical_bytes(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``force=True`` re-lands, but the parquet is deterministic up to the metadata block."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="force-0001")
    target = test_settings.bronze_dir / "orders.parquet"
    snapshot = target.with_suffix(".snapshot")
    snapshot.write_bytes(target.read_bytes())

    forced = load_raw.ingest_all(settings=test_settings, run_id="force-0002", force=True)
    assert forced.ok
    assert len(forced.succeeded) == 9
    # Same row count, same schema; only _ingest_metadata.run_id differs.
    cmp = filecmp.cmp(snapshot, target, shallow=False)
    assert cmp is False, "metadata run_id should differ after a forced re-land"
    conn = db.connect(settings=test_settings)
    try:
        same_rows = conn.execute(
            f"SELECT count(*) FROM read_parquet('{target.as_posix()}')"
        ).fetchone()[0]
        runs = conn.execute(
            f"SELECT count(DISTINCT _ingest_metadata.run_id) FROM read_parquet('{target.as_posix()}')"
        ).fetchone()[0]
    finally:
        conn.close()
    assert same_rows == 3
    assert runs == 1, "a re-land replaces the file; it must never append duplicate rows"


def test_corrupted_file_fails_loudly(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A byte flip on a landed CSV must abort that dataset with an actionable error."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="corrupt-0001")
    bronze_before = _bronze_digests(test_settings.bronze_dir)

    victim = synthetic_raw / "olist_orders_dataset.csv"
    payload = bytearray(victim.read_bytes())
    payload[120] = ord("X") if payload[120] != ord("X") else ord("Y")
    victim.write_bytes(bytes(payload))

    corrupted = load_raw.ingest_all(settings=test_settings, run_id="corrupt-0002")
    failed = {o.dataset: o.message for o in corrupted.failed}
    assert "orders" in failed, "the corrupted dataset must be reported as failed"
    assert "checksum mismatch" in failed["orders"].lower()
    assert victim.name in failed["orders"]

    bronze_after = _bronze_digests(test_settings.bronze_dir)
    assert bronze_after["orders.parquet"] == bronze_before["orders.parquet"], (
        "a rejected file must never overwrite the last good bronze artefact"
    )
    conn = db.connect(settings=test_settings)
    try:
        status = conn.execute(
            "SELECT status, checks_failed FROM pipeline_runs WHERE run_id = 'corrupt-0002' AND stage = 'bronze.orders'"
        ).fetchone()
    finally:
        conn.close()
    assert status is not None and status[0] == "failed"
    assert status[1] >= 1, "the failed run must record at least one failed check"


def test_checksum_mismatch_is_actionable(tmp_path: Path) -> None:
    """The exception text must name the file and both digests (operators read this at 3 a.m.)."""
    from ingest.checksums import check_or_raise, write_sidecar

    target = tmp_path / "sample.csv"
    target.write_text("a,b\n1,2\n", encoding="utf-8")
    result = check_or_raise(target)
    assert result.new and result.unchanged is False
    write_sidecar(target, result.sha256)
    assert check_or_raise(target).unchanged

    target.write_text("a,b\n1,3\n", encoding="utf-8")
    with pytest.raises(ChecksumMismatchError) as excinfo:
        check_or_raise(target)
    message = str(excinfo.value)
    assert "sample.csv" in message
    assert result.sha256[:12] in message and "actual=" in message


def test_truncated_file_trips_volume_guard(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that shrinks by more than the allowed ratio is rejected, not silently accepted."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="volume-0001")

    victim = synthetic_raw / "olist_customers_dataset.csv"
    lines = victim.read_text(encoding="utf-8").splitlines()
    victim.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")  # -> 1 data row
    (victim.with_suffix(".csv.sha256")).unlink(missing_ok=True)

    result = load_raw.ingest_all(settings=test_settings, run_id="volume-0002")
    failures = {o.dataset: o.message for o in result.failed}
    assert "customers" in failures
    assert "volume guard" in failures["customers"] or "floor" in failures["customers"]


def test_contract_breach_fails_loudly(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A negative price (contract breach) must be rejected before landing."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    path = synthetic_raw / "olist_order_items_dataset.csv"
    text = path.read_text(encoding="utf-8").replace("10.50", "-1.00", 1)
    path.write_text(text, encoding="utf-8")

    result = load_raw.ingest_all(settings=test_settings, run_id="contract-0001", datasets=["order_items"])
    assert not result.ok
    assert "contract" in result.failed[0].message.lower()
    assert not (test_settings.bronze_dir / "order_items.parquet").exists()


def test_manifest_is_upserted_not_appended(test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="upsert-0001")
    load_raw.ingest_all(settings=test_settings, run_id="upsert-0002")
    conn = db.connect(settings=test_settings)
    try:
        rows = conn.execute("SELECT dataset, count(*) c FROM ingest_manifest GROUP BY 1 HAVING c > 1").fetchall()
        total = conn.execute("SELECT count(*) FROM ingest_manifest").fetchone()[0]
    finally:
        conn.close()
    assert rows == [], f"duplicate manifest rows: {rows}"
    assert total == 9


def test_spec_lookup_and_unknown_dataset() -> None:
    spec = get_spec("olist_orders_dataset.csv")
    assert spec.name == "orders"
    assert spec.key == ("order_id",)
    with pytest.raises(KeyError):
        get_spec("not_a_dataset")


def test_changed_source_requires_explicit_acceptance(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legitimate upstream refresh is refused by default and accepted only when declared."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="refresh-0001")
    path = synthetic_raw / "olist_products_dataset.csv"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("beleza_saude", "perfumaria"), encoding="utf-8")

    refused = load_raw.ingest_all(settings=test_settings, run_id="refresh-0002", datasets=["products"])
    assert not refused.ok and "checksum mismatch" in refused.failed[0].message.lower()

    accepted = load_raw.ingest_all(
        settings=test_settings,
        run_id="refresh-0003",
        datasets=["products"],
        accept_changed_source=True,
    )
    assert accepted.ok and accepted.succeeded[0].dataset == "products"
    conn = db.connect(settings=test_settings)
    try:
        notes = conn.execute(
            "SELECT notes FROM pipeline_runs WHERE run_id = 'refresh-0003' AND stage = 'bronze.products'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert "accepted explicitly" in notes


def test_truncated_file_still_guarded_after_acceptance(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even with ``accept_changed_source``, the volume guard trips on a 60%-shorter file."""
    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="trunc-0001")
    victim = synthetic_raw / "olist_customers_dataset.csv"
    lines = victim.read_text(encoding="utf-8").splitlines()
    victim.write_text(lines[0] + "\n" + lines[1] + "\n", encoding="utf-8")
    result = load_raw.ingest_all(
        settings=test_settings, run_id="trunc-0002", datasets=["customers"], accept_changed_source=True
    )
    assert not result.ok
    message = result.failed[0].message
    assert "volume guard" in message or "floor" in message or "contract" in message


def test_rejected_refresh_does_not_advance_the_checksum(
    test_settings: Settings, synthetic_raw: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh that fails validation must leave the accepted checksum untouched.

    Regression guard: an earlier version wrote the new sidecar before validating, so a corrupt
    refresh would have been silently "accepted" on the next attempt.
    """
    from ingest.checksums import read_sidecar

    monkeypatch.setenv("MERIDIAN_RAW_SOURCE", "manual")
    load_raw.ingest_all(settings=test_settings, run_id="poison-0001", datasets=["sellers"])
    path = synthetic_raw / "olist_sellers_dataset.csv"
    accepted_checksum = read_sidecar(path)
    assert accepted_checksum is not None

    broken = path.read_text(encoding="utf-8").replace("sao paulo", "curitiba").replace(",SP", ",ZZ")
    path.write_text(broken, encoding="utf-8")
    outcome = load_raw.ingest_all(
        settings=test_settings,
        run_id="poison-0002",
        datasets=["sellers"],
        accept_changed_source=True,
    )
    assert not outcome.ok, "an invalid refresh must be rejected"
    assert read_sidecar(path) == accepted_checksum, "the accepted checksum must not advance on failure"

    path.write_text(path.read_text(encoding="utf-8").replace(",ZZ", ",SP"), encoding="utf-8")
    good = load_raw.ingest_all(
        settings=test_settings,
        run_id="poison-0003",
        datasets=["sellers"],
        accept_changed_source=True,
    )
    assert good.ok
    assert read_sidecar(path) != accepted_checksum
