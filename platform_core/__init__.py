"""Meridian platform core — the company-independent half of the product.

The package is named ``platform_core`` rather than ``platform`` on purpose: ``platform`` is a Python
standard-library module (``uuid``, ``logging`` and ``pytest`` all import it), and a top-level package
with that name shadows it, which fails at import time in a way that looks unrelated to the change.
That was caught by the first test run of this phase, not by review.

This package is the multi-workspace layer. **It must not import Olist-specific modules** and it must
not contain Olist column names. The Olist demo warehouse is registered here as a *client* of the
platform (see :mod:`platform_core.builtin`), not as its substrate, which is the whole point of Phase 7: a
second company can be onboarded without touching anything in ``src/``, ``dbt_project/`` or ``ml/``.

Modules
-------
``workspace``     one company = one directory + one DuckDB file; the isolation primitive
``registry``      create / list / resolve workspaces; slug validation and path-traversal refusal
``schema_view``   the per-workspace allow-list the SQL guard and KPI layer consume
``builtin``       the ``olist-demo`` workspace definition (default landing workspace)

Design invariant, enforced by tests rather than convention: **a workspace's data is reachable only
through its own DuckDB file.** There is no cross-workspace handle, no shared connection, and the
read-only connection is opened with ``read_only=True`` so a query that slipped past every other
control still cannot write.
"""

from __future__ import annotations

__all__ = ["builtin", "registry", "schema_view", "workspace"]
