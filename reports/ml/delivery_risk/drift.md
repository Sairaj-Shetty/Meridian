# Data drift — delivery_risk

Reference **2018-06:2018-08** (18,917 rows) vs current **2018-04:2018-05** (13,811 rows).

- columns tested: **32**
- shifted (PSI > 0.25): **7** — avg_seller_sla_days, max_seller_sla_days, seller_prior_avg_days, month_of_year, primary_payment_type, weight_band, primary_category
- watch (0.1–0.25): **3** — promised_days, seller_prior_late_rate, customer_state

| column | kind | statistic | p | status | detail |
|---|---|---:|---:|---|---|
| `primary_category` | categorical | 428.740 | 3.58e-52 | shifted | 38 level(s) changed by >25%: agro_industry_and_commerce, arts_and_craftmanship, books_general_interest, books_technical |
| `primary_payment_type` | categorical | 220.982 | 1.23e-47 | shifted | 1 level(s) changed by >25%: debit_card |
| `weight_band` | categorical | 81.359 | 4.36e-16 | shifted |  |
| `customer_state` | categorical | 44.156 | 1.45e-02 | watch | 4 level(s) changed by >25%: AM, AP, RR, SE |
| `month_of_year` | numeric | 4.036 | n/a | shifted | median 7 -> 4 |
| `customer_region` | categorical | 2.046 | 7.27e-01 | stable |  |
| `max_seller_sla_days` | numeric | 0.572 | n/a | shifted | median 5.01 -> 6.02 |
| `avg_seller_sla_days` | numeric | 0.569 | n/a | shifted | median 5.01 -> 6.02 |
| `seller_prior_avg_days` | numeric | 0.255 | n/a | shifted | median 11.5 -> 13.1 |
| `promised_days` | numeric | 0.248 | n/a | watch | median 19.8 -> 22.5 |
| `seller_prior_late_rate` | numeric | 0.106 | n/a | watch | median 0.0635 -> 0.0822 |
| `seller_prior_orders` | numeric | 0.030 | n/a | stable | median 77 -> 87 |
| `freight_value` | numeric | 0.023 | n/a | stable | median 18.6 -> 18.2 |
| `total_volume_litres` | numeric | 0.023 | n/a | stable | median 6 -> 6.86 |
| `total_weight_g` | numeric | 0.020 | n/a | stable | median 650 -> 750 |
| `max_item_weight_g` | numeric | 0.017 | n/a | stable | median 600 -> 673 |
| `avg_item_weight_g` | numeric | 0.016 | n/a | stable | median 600 -> 650 |
| `product_description_length` | numeric | 0.007 | n/a | stable | median 648 -> 639 |
| `avg_item_price` | numeric | 0.005 | n/a | stable | median 79 -> 80 |
| `product_photos_qty` | numeric | 0.005 | n/a | stable | median 1 -> 1 |
| `items_value` | numeric | 0.005 | n/a | stable | median 85.7 -> 90 |
| `max_item_price` | numeric | 0.004 | n/a | stable | median 79.5 -> 80 |
| `distance_km` | numeric | 0.003 | n/a | stable | median 405 -> 405 |
| `payment_type_count` | numeric | 0.002 | n/a | stable | median 1 -> 1 |
| `payment_value` | numeric | 0.002 | n/a | stable | median 108 -> 109 |
| `n_categories` | numeric | 0.001 | n/a | stable | median 1 -> 1 |
| `max_installments` | numeric | 0.001 | n/a | stable | median 1 -> 2 |
| `customer_prior_orders` | numeric | 0.001 | n/a | stable | median 0 -> 0 |
| `customer_prior_on_time_rate` | numeric | 0.001 | n/a | stable | median 0 -> 0 |
| `n_lines` | numeric | 0.000 | n/a | stable | median 1 -> 1 |
| `n_sellers` | numeric | 0.000 | n/a | stable | median 1 -> 1 |
| `n_products` | numeric | 0.000 | n/a | stable | median 1 -> 1 |

## Performance drift

- **evidently**: engine=evidently==0.4.x, share_of_drifted_columns=0.2222222222222222

## Notes

- Olist is a static export: 'current' means a later time window of the same file, not a live feed. This is the honest analogue of production monitoring, and the machinery is what a live deployment would run unchanged.
- PSI thresholds: <0.10 stable, 0.10-0.25 watch, >0.25 shifted (standard banding).
- Categorical columns use a chi-square homogeneity test; p<0.01 is flagged as shifted.
