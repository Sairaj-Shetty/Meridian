"""Every question, every answer, every refusal — recorded.

Two sinks, one schema:

* **Local JSONL** at ``data/lakehouse/genai/queries.jsonl`` — always written, no credentials needed,
  and the source of the governance page's numbers. This is what makes the logging claim testable.
* **Supabase** (``public.sql_queries``) — written when ``SUPABASE_URL``/``SUPABASE_KEY`` are set,
  through the REST API with a short timeout. A Supabase outage must never break the assistant, so a
  failed write is logged locally with ``sync_status='failed'`` and the answer still returns. The
  queue is visible on the governance page rather than silently dropped.

The row shape is deliberately the one a real deployment needs: who asked, what they asked, the SQL
that ran, whether a guard refused it and why, how long it took, how many rows came back, and whether
the user said it was wrong. Feedback is what turns the eval set from a guess into a corpus.

PII note: the question text is user-authored and may contain anything, so the ledger stores it as
given but **never stores result rows** — only the shape (``row_count``) and a hash of the SQL.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

log = logging.getLogger(__name__)

FLUSH_EVERY_S: Final[float] = 10.0


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class QueryRecord:
    """One row of ``public.sql_queries``."""

    question: str
    sql: str = ""
    provider: str = ""
    model: str = ""
    status: str = "ok"  # ok | refused | error | cannot_answer
    guard_code: str = ""
    guard_detail: str = ""
    row_count: int = 0
    duration_ms: float = 0.0
    tokens: int = 0
    user_id: str = "anonymous"
    session_id: str = ""
    created_at: str = field(default_factory=_now)
    feedback: str = ""  # thumbs_up | thumbs_down | ""
    feedback_note: str = ""
    sync_status: str = "local"  # local | synced | failed
    id: str = ""
    explanation: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            digest = hashlib.sha256(f"{self.created_at}{self.question}{self.sql}".encode()).hexdigest()
            self.id = digest[:32]

    @property
    def sql_hash(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()[:16] if self.sql else ""

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["sql_hash"] = self.sql_hash
        return payload


class Ledger:
    """Append-only local store with an optional Supabase mirror."""

    def __init__(
        self,
        path: Path,
        *,
        supabase_url: str | None = None,
        supabase_key: str | None = None,
        timeout_s: float = 4.0,
    ) -> None:
        self.path = path
        self.supabase_url = (supabase_url or "").rstrip("/")
        self.supabase_key = supabase_key or ""
        self.timeout_s = timeout_s
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def supabase_enabled(self) -> bool:
        return bool(self.supabase_url and self.supabase_key)

    # ------------------------------------------------------------------ write
    def record(self, record: QueryRecord) -> QueryRecord:
        """Persist locally, then mirror to Supabase when configured."""
        if self.supabase_enabled:
            ok, detail = self._push(record)
            record.sync_status = "synced" if ok else "failed"
            if not ok:
                log.warning("Supabase write failed (%s); kept the row locally", detail)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record.as_dict(), ensure_ascii=False) + "\n")
        return record

    def _push(self, record: QueryRecord) -> tuple[bool, str]:  # pragma: no cover - network path
        payload = {k: v for k, v in record.as_dict().items() if k != "sync_status"}
        request = urllib.request.Request(
            f"{self.supabase_url}/rest/v1/sql_queries",
            data=json.dumps(payload).encode(),
            headers={
                "apikey": self.supabase_key,
                "Authorization": f"Bearer {self.supabase_key}",
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                return 200 <= response.status < 300, f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}"
        except (urllib.error.URLError, TimeoutError) as exc:
            return False, str(exc)[:200]

    # ------------------------------------------------------------------ read
    def rows(self, limit: int | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        with self.path.open(encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:  # a half-written line from a killed process
                    continue
        rows.sort(key=lambda row: row.get("created_at", ""), reverse=True)
        return rows[:limit] if limit else rows

    def stats(self) -> dict[str, Any]:
        """The numbers the governance page shows — computed from the log, not asserted."""
        rows = self.rows()
        total = len(rows)
        by_status: dict[str, int] = {}
        by_code: dict[str, int] = {}
        for row in rows:
            by_status[row.get("status", "?")] = by_status.get(row.get("status", "?"), 0) + 1
            if row.get("guard_code"):
                by_code[row["guard_code"]] = by_code.get(row["guard_code"], 0) + 1
        answered = [row for row in rows if row.get("status") == "ok"]
        latencies = sorted(float(row.get("duration_ms", 0.0)) for row in answered)
        feedback = [row for row in rows if row.get("feedback")]
        thumbs_up = sum(1 for row in feedback if row["feedback"] == "thumbs_up")
        return {
            "total": total,
            "by_status": by_status,
            "guard_refusals": by_code,
            "answered": len(answered),
            "refusal_rate": (1 - len(answered) / total) if total else 0.0,
            "p50_ms": latencies[len(latencies) // 2] if latencies else 0.0,
            "p95_ms": latencies[int(len(latencies) * 0.95)] if latencies else 0.0,
            "feedback_count": len(feedback),
            "satisfaction": (thumbs_up / len(feedback)) if feedback else None,
            "unsynced": sum(1 for row in rows if row.get("sync_status") == "failed"),
            "supabase_enabled": self.supabase_enabled,
        }


def default_ledger() -> Ledger:  # pragma: no cover - env-dependent
    """Ledger at the lakehouse's ``genai/`` folder, mirroring to Supabase if configured."""
    from src.config import get_settings

    settings = get_settings()
    path = settings.lakehouse_dir / "genai" / "queries.jsonl"
    return Ledger(path, supabase_url=settings.supabase_url, supabase_key=settings.supabase_key)


def timed(fn):  # pragma: no cover - tiny helper kept for symmetry with other modules
    """Return ``(result, elapsed_ms)`` for a callable."""
    started = time.perf_counter()
    result = fn()
    return result, (time.perf_counter() - started) * 1000


__all__ = ["FLUSH_EVERY_S", "Ledger", "QueryRecord", "default_ledger", "os", "timed"]
