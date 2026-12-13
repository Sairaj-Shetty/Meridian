"""Meridian — Retail Data & AI Platform.

Top-level package holding shared configuration, database access, data contracts and the
pipeline orchestrator. Phase 1 exposes:

* :mod:`src.config`     — pydantic-settings style config loaded from environment / .env
* :mod:`src.db`         — DuckDB + Supabase (DataOps metadata) access, pipeline_runs logging
* :mod:`src.contracts`  — pandera raw + bronze contracts and the dataset registry
* :mod:`src.run_pipeline` — CLI orchestrator (ingest -> validate -> reconcile -> EDA)
"""

from __future__ import annotations

__version__ = "0.1.0"
__all__ = ["__version__"]
