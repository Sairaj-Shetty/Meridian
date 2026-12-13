# Bias audit — delivery_risk

Operating threshold **0.1624** · overall flag rate **5.35%** · base rate **5.48%** · 18,603 rows.

## Verdicts

- ⚠️ customer_state: ranking is materially weaker for 'CE' — ROC-AUC 0.574 vs 0.782 best (0.73x, floor 0.85) over 211 rows. Check for a distinct fulfilment route or a thin-history population the features do not describe.
- ⚠️ customer_state: 'RS' is flagged at 0.47x the overall rate (floor 0.80) over 905 rows — its base rate (2.65%) is lower than average, so the low flag rate is expected — but the model also ranks this group poorly (0.85x the best), which is the part worth fixing.
- ⚠️ customer_state: 'SP' is flagged at 0.21x the overall rate (floor 0.80) over 8,611 rows — its base rate is 7.71%, HIGHER than the 5.48% overall, so the model is under-flagging a group that is at least as risky as average.
- ⚠️ customer_region: ranking is materially weaker for 'Northeast' — ROC-AUC 0.703 vs 0.830 best (0.85x, floor 0.85) over 1,640 rows. Check for a distinct fulfilment route or a thin-history population the features do not describe.
- ⚠️ customer_region: 'South' is flagged at 0.69x the overall rate (floor 0.80) over 2,453 rows — its base rate (2.61%) is lower than average, so the low flag rate is expected — but the model also ranks this group poorly (0.85x the best), which is the part worth fixing.
- ⚠️ customer_region: 'Southeast' is flagged at 0.79x the overall rate (floor 0.80) over 13,143 rows — its base rate is 6.18%, HIGHER than the 5.48% overall, so the model is under-flagging a group that is at least as risky as average.

## Per-group results

`ratio` is the selection-rate ratio (group flag rate / overall). `AUC ratio` is the group's ROC-AUC over the best group's — the base-rate-independent ranking measure.

| attribute | group | n | base rate | ROC-AUC | AUC ratio | PR-AUC | flag rate | ratio | recall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| customer_state | AC | 10 | 0.00% | n/a | n/a | n/a | 0.00% | 0.00x | 0.00% |
| customer_state | AL | 62 | 6.45% | 0.737 | n/a | 0.139 | 41.94% | 7.83x | 75.00% |
| customer_state | AM | 29 | 3.45% | 0.964 | n/a | 0.500 | 0.00% | 0.00x | 0.00% |
| customer_state | AP | 10 | 0.00% | n/a | n/a | n/a | 0.00% | 0.00x | 0.00% |
| customer_state | BA | 602 | 5.48% | 0.641 | 0.82x | 0.100 | 17.44% | 3.26x | 33.33% |
| customer_state | CE | 211 | 0.95% | 0.574 | 0.73x | 0.016 | 16.59% | 3.10x | 0.00% |
| customer_state | DF | 455 | 3.30% | 0.718 | 0.92x | 0.207 | 2.20% | 0.41x | 20.00% |
| customer_state | ES | 348 | 5.46% | 0.579 | 0.74x | 0.066 | 18.10% | 3.38x | 21.05% |
| customer_state | GO | 334 | 3.59% | 0.707 | 0.90x | 0.136 | 4.19% | 0.78x | 16.67% |
| customer_state | MA | 109 | 14.68% | 0.690 | n/a | 0.290 | 29.36% | 5.48x | 50.00% |
| customer_state | MG | 2,058 | 1.65% | 0.782 | 1.00x | 0.045 | 2.53% | 0.47x | 8.82% |
| customer_state | MS | 133 | 12.03% | 0.677 | n/a | 0.259 | 15.04% | 2.81x | 37.50% |
| customer_state | MT | 144 | 1.39% | 0.613 | n/a | 0.065 | 2.08% | 0.39x | 0.00% |
| customer_state | PA | 154 | 1.95% | 0.799 | n/a | 0.088 | 3.90% | 0.73x | 0.00% |
| customer_state | PB | 107 | 4.67% | 0.857 | n/a | 0.270 | 12.15% | 2.27x | 60.00% |
| customer_state | PE | 310 | 4.52% | 0.710 | 0.91x | 0.111 | 13.55% | 2.53x | 35.71% |
| customer_state | PI | 81 | 14.81% | 0.680 | n/a | 0.257 | 16.05% | 3.00x | 25.00% |
| customer_state | PR | 947 | 2.53% | 0.753 | 0.96x | 0.059 | 2.32% | 0.43x | 4.17% |
| customer_state | RJ | 2,126 | 4.47% | 0.726 | 0.93x | 0.093 | 16.04% | 3.00x | 28.42% |
| customer_state | RN | 84 | 1.19% | 0.988 | n/a | 0.500 | 8.33% | 1.56x | 100.00% |
| customer_state | RO | 35 | 0.00% | n/a | n/a | n/a | 0.00% | 0.00x | 0.00% |
| customer_state | RR | 10 | 0.00% | n/a | n/a | n/a | 0.00% | 0.00x | 0.00% |
| customer_state | RS | 905 | 2.65% | 0.661 | 0.85x | 0.099 | 2.54% | 0.47x | 16.67% |
| customer_state | SC | 601 | 2.66% | 0.708 | 0.91x | 0.113 | 7.65% | 1.43x | 18.75% |
| customer_state | SE | 74 | 2.70% | 0.715 | n/a | 0.523 | 18.92% | 3.53x | 50.00% |
| customer_state | SP | 8,611 | 7.71% | 0.776 | 0.99x | 0.222 | 1.14% | 0.21x | 6.17% |
| customer_state | TO | 53 | 9.43% | 0.854 | n/a | 0.663 | 20.75% | 3.88x | 80.00% |
| customer_region | Center-West | 1,066 | 4.22% | 0.729 | 0.88x | 0.159 | 4.41% | 0.82x | 24.44% |
| customer_region | North | 301 | 2.99% | 0.830 | 1.00x | 0.230 | 5.65% | 1.05x | 44.44% |
| customer_region | Northeast | 1,640 | 5.43% | 0.703 | 0.85x | 0.116 | 17.50% | 3.27x | 39.33% |
| customer_region | South | 2,453 | 2.61% | 0.704 | 0.85x | 0.061 | 3.71% | 0.69x | 12.50% |
| customer_region | Southeast | 13,143 | 6.18% | 0.758 | 0.91x | 0.132 | 4.22% | 0.79x | 9.24% |
| weight_band | 0-500g | 8,177 | 5.53% | 0.739 | 0.98x | 0.111 | 4.93% | 0.92x | 10.18% |
| weight_band | 1-5kg | 4,805 | 5.02% | 0.745 | 0.99x | 0.101 | 6.10% | 1.14x | 11.62% |
| weight_band | 20kg+ | 106 | 10.38% | 0.829 | n/a | 0.490 | 6.60% | 1.23x | 27.27% |
| weight_band | 5-20kg | 1,904 | 6.41% | 0.754 | 1.00x | 0.197 | 6.04% | 1.13x | 23.77% |
| weight_band | 500g-1kg | 3,611 | 5.34% | 0.743 | 0.98x | 0.119 | 4.93% | 0.92x | 13.99% |

## Limitations

- The dataset carries NO protected attributes (no gender, race, age, income or disability). This audit therefore measures GEOGRAPHIC and MARKET-SIZE parity, which is a proxy at best. It cannot certify the model as fair; it can only show which groups it serves less well.
- Groups below the minimum size are reported but excluded from ratio verdicts: their rates are noise and acting on them is how an audit loses credibility.
- A selection-rate gap is not automatically a defect. Where the base rate differs, the correct flag rate differs too — the verdict text prints the base rate so a reader can tell which is which.
