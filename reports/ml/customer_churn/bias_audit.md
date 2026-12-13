# Bias audit — customer_churn

Operating threshold **0.0101** · overall flag rate **10.16%** · base rate **0.79%** · 14,238 rows.

## Verdicts

- ⚠️ market_band: ranking is materially weaker for 'B - medium' — ROC-AUC 0.548 vs 0.720 best (0.76x, floor 0.85) over 5,085 rows. Check for a distinct fulfilment route or a thin-history population the features do not describe.
- ⚠️ market_band: 'D - emerging' is flagged at 0.62x the overall rate (floor 0.80) over 956 rows — its base rate (0.63%) is lower than average, so the low flag rate is expected — but the model also ranks this group poorly (0.76x the best), which is the part worth fixing.
- ⚠️ customer_region: ranking is materially weaker for 'South' — ROC-AUC 0.449 vs 0.751 best (0.60x, floor 0.85) over 2,108 rows. Check for a distinct fulfilment route or a thin-history population the features do not describe.
- ⚠️ customer_region: 'North' is flagged at 0.59x the overall rate (floor 0.80) over 249 rows — its base rate is 0.80%, HIGHER than the 0.79% overall, so the model is under-flagging a group that is at least as risky as average.
- ⚠️ customer_region: 'South' is flagged at 0.75x the overall rate (floor 0.80) over 2,108 rows — its base rate is 0.81% against 0.79% overall AND its ranking is weak (0.60x the best group).

## Per-group results

`ratio` is the selection-rate ratio (group flag rate / overall). `AUC ratio` is the group's ROC-AUC over the best group's — the base-rate-independent ranking measure.

| attribute | group | n | base rate | ROC-AUC | AUC ratio | PR-AUC | flag rate | ratio | recall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| market_band | A - large | 5,781 | 0.83% | 0.618 | 0.86x | 0.014 | 14.44% | 1.42x | 22.92% |
| market_band | B - medium | 5,085 | 0.81% | 0.548 | 0.76x | 0.011 | 8.91% | 0.88x | 14.63% |
| market_band | C - small | 2,416 | 0.70% | 0.720 | 1.00x | 0.046 | 4.10% | 0.40x | 17.65% |
| market_band | D - emerging | 956 | 0.63% | 0.551 | 0.76x | 0.010 | 6.28% | 0.62x | 0.00% |
| customer_region | Center-West | 854 | 0.59% | 0.751 | 1.00x | 0.029 | 9.02% | 0.89x | 20.00% |
| customer_region | North | 249 | 0.80% | 0.650 | 0.86x | 0.026 | 6.02% | 0.59x | 0.00% |
| customer_region | Northeast | 1,427 | 0.63% | 0.722 | 0.96x | 0.071 | 2.87% | 0.28x | 22.22% |
| customer_region | South | 2,108 | 0.81% | 0.449 | 0.60x | 0.007 | 7.59% | 0.75x | 0.00% |
| customer_region | Southeast | 9,600 | 0.82% | 0.613 | 0.82x | 0.013 | 12.02% | 1.18x | 21.52% |

## Limitations

- The dataset carries NO protected attributes (no gender, race, age, income or disability). This audit therefore measures GEOGRAPHIC and MARKET-SIZE parity, which is a proxy at best. It cannot certify the model as fair; it can only show which groups it serves less well.
- Groups below the minimum size are reported but excluded from ratio verdicts: their rates are noise and acting on them is how an audit loses credibility.
- A selection-rate gap is not automatically a defect. Where the base rate differs, the correct flag rate differs too — the verdict text prints the base rate so a reader can tell which is which.
