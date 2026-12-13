# Model evaluation — customer_churn

## Context

- **feature table**: main_gold.ml_customer_churn_features
- **features**: 31 columns after encoding
- **model**: customer_churn
- **rows**: 71186
- **positive_rate**: 0.00788
- **train_rows**: 42711
- **valid_rows**: 14237
- **test_rows**: 14238
- **train_positive_rate**: 0.00789
- **valid_positive_rate**: 0.00787
- **test_positive_rate**: 0.00787
- **split**: stratified random (fixed observation date, no future to leak)
- **operating point**: flag the riskiest 10% (threshold 0.0101)
- **validation**: n=14,237 base=0.787% roc=0.577 pr_auc=0.011 (x1.4 base) brier=0.0079 | @thr 0.01: P=0.015 R=0.188 F1=0.027

## Headline metrics

| metric | value | reading |
|---|---:|---|
| rows | 14,238 | out-of-time test fold |
| positive class | 112 (0.79%) | the rate a constant predictor would achieve |
| ROC-AUC | 0.611 | ranking quality (0.5 = coin flip) |
| PR-AUC | 0.013 | 1.6x the base rate |
| Brier score | 0.0079 | lower is better; calibration included |
| calibration error | 0.0052 | mean abs gap between predicted and observed |

## Operating point (threshold 0.010, chosen on validation)

| metric | value |
|---|---:|
| precision | 0.014 |
| recall | 0.179 |
| F1 | 0.026 |
| accuracy | 0.893 |

| | predicted late | predicted on time |
|---|---:|---:|
| **actually late** | 20 | 92 |
| **actually on time** | 1,427 | 12,699 |

## Decile lift (1 = riskiest 10%)

| decile | n | late rate | lift | capture | cumulative capture |
|---:|---:|---:|---:|---:|---:|
| 1 | 1,424 | 1.40% | 1.79x | 17.9% | 17.9% |
| 2 | 1,424 | 1.12% | 1.43x | 14.3% | 32.1% |
| 3 | 1,424 | 0.77% | 0.98x | 9.8% | 42.0% |
| 4 | 1,423 | 0.91% | 1.16x | 11.6% | 53.6% |
| 5 | 1,424 | 1.12% | 1.43x | 14.3% | 67.9% |
| 6 | 1,424 | 0.56% | 0.71x | 7.1% | 75.0% |
| 7 | 1,423 | 0.42% | 0.54x | 5.4% | 80.4% |
| 8 | 1,424 | 0.77% | 0.98x | 9.8% | 90.2% |
| 9 | 1,424 | 0.63% | 0.80x | 8.0% | 98.2% |
| 10 | 1,424 | 0.14% | 0.18x | 1.8% | 100.0% |

## Calibration

| predicted | observed | n | gap |
|---:|---:|---:|---:|
| 0.000 | 0.001 | 1,424 | -0.001 |
| 0.001 | 0.006 | 1,424 | -0.006 |
| 0.001 | 0.008 | 1,424 | -0.007 |
| 0.001 | 0.004 | 1,423 | -0.003 |
| 0.002 | 0.006 | 1,424 | -0.004 |
| 0.003 | 0.011 | 1,424 | -0.009 |
| 0.004 | 0.009 | 1,423 | -0.006 |
| 0.005 | 0.008 | 1,424 | -0.003 |
| 0.008 | 0.011 | 1,424 | -0.004 |
| 0.025 | 0.014 | 1,424 | +0.011 |

## Notes

- Threshold 0.0101 flags the riskiest 10% of the validation fold.
- Test fold: held-out sample (14,238 rows, 0.79% positive).
- Out-of-time: no test month was visible during training or threshold selection.
