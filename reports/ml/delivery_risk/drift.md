# Drift — delivery_risk

reference `2018-06:2018-08` (18,917 rows) → current `2018-04:2018-05` (13,811 rows)

**7 of 32 columns shifted** (22%); threshold for retraining is 25%.

| column | kind | status | statistic |
|---|---|---|---|
| promised_days | numeric | 🟡 watch | 0.24789 |
| n_lines | numeric | 🟢 stable | 0.0 |
| n_sellers | numeric | 🟢 stable | 0.0 |
| n_products | numeric | 🟢 stable | 0.0 |
| n_categories | numeric | 🟢 stable | 0.00111 |
| items_value | numeric | 🟢 stable | 0.00456 |
| freight_value | numeric | 🟢 stable | 0.02289 |
| avg_item_price | numeric | 🟢 stable | 0.00545 |
| max_item_price | numeric | 🟢 stable | 0.00448 |
| total_weight_g | numeric | 🟢 stable | 0.02019 |
| avg_item_weight_g | numeric | 🟢 stable | 0.01624 |
| max_item_weight_g | numeric | 🟢 stable | 0.01703 |
| total_volume_litres | numeric | 🟢 stable | 0.02266 |
| avg_seller_sla_days | numeric | 🔴 shifted | 0.56946 |
| max_seller_sla_days | numeric | 🔴 shifted | 0.57188 |
| payment_type_count | numeric | 🟢 stable | 0.00202 |
| max_installments | numeric | 🟢 stable | 0.00106 |
| payment_value | numeric | 🟢 stable | 0.00188 |
| distance_km | numeric | 🟢 stable | 0.0034 |
| seller_prior_orders | numeric | 🟢 stable | 0.03045 |
| seller_prior_late_rate | numeric | 🟡 watch | 0.10607 |
| seller_prior_avg_days | numeric | 🔴 shifted | 0.25493 |
| customer_prior_orders | numeric | 🟢 stable | 0.0009 |
| customer_prior_on_time_rate | numeric | 🟢 stable | 0.00088 |
| product_photos_qty | numeric | 🟢 stable | 0.00508 |
| product_description_length | numeric | 🟢 stable | 0.00705 |
| month_of_year | numeric | 🔴 shifted | 4.03607 |
| primary_payment_type | categorical | 🔴 shifted | 220.98182 |
| weight_band | categorical | 🔴 shifted | 81.35938 |
| customer_region | categorical | 🟢 stable | 2.04602 |
| customer_state | categorical | 🟡 watch | 44.15596 |
| primary_category | categorical | 🔴 shifted | 428.73975 |

## Notes
- Olist is a static export: 'current' means a later time window of the same file, not a live feed. This is the honest analogue of production monitoring, and the machinery is what a live deployment would run unchanged.
- PSI thresholds: <0.10 stable, 0.10-0.25 watch, >0.25 shifted (standard banding).
- Categorical columns use a chi-square homogeneity test; p<0.01 is flagged as shifted.
