# Model cards — Meridian Phase 4

Two cards, one per model. The delivery card documents a model that is deployed; the churn card documents
one that is deliberately **not**. Both were written from the artefacts in this directory, not from memory.

## Model card — late-delivery risk (`meridian_delivery_risk`)

| | |
|---|---|
| **Version** | 1 · registry alias `champion` · experiment `meridian/delivery_risk` |
| **Owner** | Data platform team · retrained by `ml/train.py`, promoted by the margin gate (ADR 0014) |
| **Type** | binary classification — will this order be delivered after the quoted date? |
| **Algorithm** | `HistGradientBoostingClassifier` (the `hgb_conservative` candidate) |
| **Grain** | one row per **order** at approval time (`ml_delivery_risk_features`, 99,281 rows) |
| **Features** | 47 encoded columns built from the dbt gold feature table (raw columns + 3 engineered ratios + one-hot categories): promise (quoted days), distance, price/freight, instalments, item count/weight band, category, payment type, customer state/region, month-of-year, point-in-time seller history |
| **Labels (not features)** | `is_late_target`, `delivery_days_target`, `review_score_target`, `low_review_target` |
| **Output** | `risk_score` in [0,1] + `risk_flag` at the capacity threshold 0.1624 + `risk_rank` |

## Intended use

Decide, **at order approval**, which ~10% of orders to route into a proactive "your delivery may be
late" workflow (expedite, alternate carrier, customer comms). Secondary use: explain *why* a route or
region under-performs. **Not** intended for: refunds, seller penalties, credit decisions, or any use
where a false positive is a legal or financial harm — precision at the operating point is 0.17.

## Performance (out-of-time, test = 2018-06..08, never used for selection or tuning)

| metric | value | reading |
|---|---:|---|
| ROC-AUC | **0.7435** | good ranking for tabular fulfilment data |
| PR-AUC | **0.1160** | 2.1× the 5.48% base rate |
| Brier | 0.0505 | probability quality is adequate for ranking, not for pricing |
| calibration error (MACE) | 0.0194 | predicted ≈ observed in aggregate |
| precision @ capacity 10% | 0.134 | ~1 in 7 flagged orders is genuinely late |
| recall @ capacity 10% | 0.131 | catches 13% of late orders |
| lift, riskiest decile | **2.325×** | top decile is 2.3× as likely to be late |
| flagged volume | 1,860 of 18,603 | the operating constraint is slots, not a probability |

Validation fold (2018-04..05): ROC 0.7091, PR-AUC 0.1826. Candidates were compared on **validation
only**; see `evaluation.md` and `deciles.csv` in this directory.

## Limitations

* **Absolute scores are not prices.** Act on the top-N ranking; a score of 0.16 is a rank position,
  not a 16% audit-grade probability.
* **No protected attributes.** Olist carries none, so the audit covers geography and weight band
  only — it is a parity check, not a fairness certificate.
* **Geographic ranking gaps.** CE ranks at 0.73× the best state's ROC-AUC; Northeast at 0.85× the
  best region. SP is flagged at 0.21× the overall rate *while* its base rate is 7.71% vs 5.48% —
  the most actionable finding in `bias_audit.md`.
* **Drift already visible inside the training window.** Reference 2018-06..08 vs current
  2018-04..05 shows 7 shifted columns, including seller SLA history and `promised_days`. Re-run
  `python -m ml.drift delivery_risk` before any real deployment.
* **Trained on 2016-10..2018-03 only.** No data after 2018-08 exists; behaviour on 2019+ logistics
  is unknown.

## Ethical & operational notes

The model is used to *allocate attention*, never to deny service. Because precision is low by design,
the workflow it feeds must be cheap and non-punitive. Seller history features mean a new seller is
scored on the population prior — that is deliberate (a zero would read as "perfectly reliable").

## Provenance

`ml/train.py` logs the estimator (pickle), the feature fingerprint, the encoder contract
(`encoding/contract.json`) and every candidate's validation metrics to MLflow. Reproduce with
`python -m ml.train delivery_risk`; score with `python -m ml.predict delivery_risk --rows 300`.

---

## Model card — repurchase propensity (`meridian_customer_churn`)

| | |
|---|---|
| **Version** | 1 · **not promoted to a serving alias** · experiment `meridian/customer_churn` |
| **Type** | binary classification — will this customer buy again within 4 months? |
| **Algorithm** | `HistGradientBoostingClassifier` (selected on validation ROC-AUC) |
| **Grain** | one row per `customer_unique_id` with history before 2018-05-01 (71,186 rows) |
| **Observation window** | features ≤ 2018-05-01; label = purchase in [2018-05-01, 2018-09-01) |
| **Verdict** | ❌ **not deployable** — out-of-time PR-AUC 0.0128 is below the 0.05 floor |

## Performance (out-of-time, test)

| metric | value |
|---|---:|
| ROC-AUC | 0.6112 |
| PR-AUC | **0.0128** (1.6× the 0.79% base rate) |
| precision / recall @ 10% capacity | 0.0138 / 0.1786 |
| lift, riskiest decile | 1.79× |

Validation: ROC 0.5766, PR-AUC 0.0108.

## Why it is published anyway

The honest reading is that **Olist customers mostly buy once**, so repurchase has almost no
behavioural signal to learn from: 0.79% of customers in the test window bought again. A model that
ranks them at 1.8× the base rate is not useless for *targeting a small test campaign*, but it is far
too weak to drive an automated retention motion or a discount budget.

`ml/predict.py` therefore attaches `deployable=False`, and the Models page shows a red banner
instead of an actionable number. Keeping the model — tracked, aged, drift-monitored — makes the gap
visible: if better features (category affinity, seller mix, first-review sentiment) move PR-AUC over
the floor, the same gate promotes it without a code change. Quietly deleting a model that does not
work is how a dashboard loses the ability to be trusted.
