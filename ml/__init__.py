"""Meridian ML layer — training, evaluation, bias audit and drift for the two models.

Design rules that the rest of the package depends on:

* **Features come from dbt, not from Python.** ``ml_delivery_risk_features`` and
  ``ml_customer_churn_features`` are gold models (DECISIONS 0013). This package only selects,
  encodes and splits; it never invents a business definition.
* **Point-in-time by construction.** Every feature in the delivery table is knowable at order
  approval; every feature in the churn table is knowable at a fixed observation date.
* **Labels are named ``*_target`` and are excluded by name**, so a new label cannot silently become
  a feature. ``tests/test_ml.py`` asserts the exclusion.
* **Time-based splits.** Olist is a 2016-2018 export; a random split would leak the future into the
  past and inflate the score. ``TimeSplit`` cuts by purchase month.
* **Nothing is promoted on a hunch.** ``ml/train.py`` refuses to register a model that does not beat
  the currently registered one by the margin in DECISIONS 0014.

Modules
-------
``features``   read the gold ML tables, build the feature matrix, split by time
``train``      fit, evaluate, log to MLflow, register if it beats the incumbent
``evaluate``   the metrics report (out-of-time, calibration, deciles, confusion at threshold)
``bias_audit`` performance and selection-rate parity across regions, basket size and promises
``drift``      Evidently data-drift + a hand-rolled PSI fallback for offline environments
``predict``    score new rows with the registered model (used by the app in Phase 5)
"""

from __future__ import annotations

__all__ = ["features", "train", "evaluate", "bias_audit", "drift", "predict"]
