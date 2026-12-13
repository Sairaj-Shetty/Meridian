# Model evaluation — delivery_risk

## Context

- **feature table**: main_gold.ml_delivery_risk_features
- **features**: 47 columns after encoding
- **model**: delivery_risk
- **rows**: 96455
- **positive_rate**: 0.08113
- **train_rows**: 64305
- **valid_rows**: 13547
- **test_rows**: 18603
- **train_positive_rate**: 0.09158
- **valid_positive_rate**: 0.06769
- **test_positive_rate**: 0.05478
- **train_window**: 2016-10..2018-03
- **valid_window**: 2018-04..2018-05
- **test_window**: 2018-06..2018-08
- **operating point**: flag the riskiest 10% (threshold 0.1624)
- **validation**: n=13,547 base=6.769% roc=0.709 pr_auc=0.183 (x2.7 base) brier=0.0604 | @thr 0.16: P=0.199 R=0.293 F1=0.237

## Headline metrics

| metric | value | reading |
|---|---:|---|
| rows | 18,603 | out-of-time test fold |
| positive class | 1,019 (5.48%) | the rate a constant predictor would achieve |
| ROC-AUC | 0.743 | ranking quality (0.5 = coin flip) |
| PR-AUC | 0.116 | 2.1x the base rate |
| Brier score | 0.0505 | lower is better; calibration included |
| calibration error | 0.0194 | mean abs gap between predicted and observed |

## Operating point (threshold 0.162, chosen on validation)

| metric | value |
|---|---:|
| precision | 0.134 |
| recall | 0.131 |
| F1 | 0.132 |
| accuracy | 0.906 |

| | predicted late | predicted on time |
|---|---:|---:|
| **actually late** | 133 | 886 |
| **actually on time** | 863 | 16,721 |

## Decile lift (1 = riskiest 10%)

| decile | n | late rate | lift | capture | cumulative capture |
|---:|---:|---:|---:|---:|---:|
| 1 | 1,861 | 12.74% | 2.32x | 23.3% | 23.3% |
| 2 | 1,860 | 12.31% | 2.25x | 22.5% | 45.7% |
| 3 | 1,860 | 8.55% | 1.56x | 15.6% | 61.3% |
| 4 | 1,860 | 7.42% | 1.35x | 13.5% | 74.9% |
| 5 | 1,861 | 6.61% | 1.21x | 12.1% | 86.9% |
| 6 | 1,860 | 3.23% | 0.59x | 5.9% | 92.8% |
| 7 | 1,860 | 1.77% | 0.32x | 3.2% | 96.1% |
| 8 | 1,860 | 1.08% | 0.20x | 2.0% | 98.0% |
| 9 | 1,860 | 0.75% | 0.14x | 1.4% | 99.4% |
| 10 | 1,861 | 0.32% | 0.06x | 0.6% | 100.0% |

## Calibration

| predicted | observed | n | gap |
|---:|---:|---:|---:|
| 0.019 | 0.003 | 1,861 | +0.016 |
| 0.030 | 0.008 | 1,860 | +0.022 |
| 0.038 | 0.011 | 1,860 | +0.027 |
| 0.046 | 0.018 | 1,860 | +0.029 |
| 0.056 | 0.032 | 1,861 | +0.024 |
| 0.067 | 0.066 | 1,860 | +0.001 |
| 0.078 | 0.074 | 1,860 | +0.004 |
| 0.093 | 0.085 | 1,860 | +0.008 |
| 0.116 | 0.123 | 1,860 | -0.007 |
| 0.183 | 0.127 | 1,861 | +0.056 |

## Notes

- Threshold 0.1624 flags the riskiest 10% of the validation fold.
- Test fold: 2018-06..2018-08 (18,603 rows, 5.48% positive).
- Out-of-time: no test month was visible during training or threshold selection.
