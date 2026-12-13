"""Ask Meridian — natural language to SQL, with guardrails that fail closed.

The package is deliberately small and layered so each guard can be tested on its own:

``genai.catalog``   what the model is allowed to know (tables, columns, metrics, examples)
``genai.sql_guard`` the only place SQL is trusted: parse → single SELECT → allow-listed relations
                    and columns → no file/system functions → row cap → bounded runtime
``genai.providers`` LLM backends (Gemini, Hugging Face, Ollama) plus a deterministic offline one
``genai.agent``     orchestration: retrieve → generate → guard → execute → verify → explain
``genai.ledger``    the Supabase-shaped audit trail (local JSONL always, Supabase when configured)
``genai.evaluate``  the 30-question golden set, scored by result equality, not string similarity

The design rule that matters: **a guardrail that cannot be tested without a model is not a
guardrail.** Every stated quality figure in this repository is measured against an offline
provider, and the LLM path is an upgrade, not a dependency.
"""

from __future__ import annotations

__all__ = ["agent", "catalog", "evaluate", "ledger", "providers", "sql_guard"]
