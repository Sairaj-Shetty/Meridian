# Meridian — gold layer data dictionary

*Generated* 2026-12-13 06:12 UTC · *run* `20261213T061227Z-f4832d`

9 relations · 151 columns · 46 columns carry a business description (30%). Descriptions come from `dbt_project/models/gold/schema.yml`; row counts and types are read from the live warehouse.

## Relations at a glance

| relation | grain | rows | columns | dbt tests |
|---|---|---:|---:|---:|
| `dim_customer` | one row per resolved person (`customer_unique_id`), 96,096 rows | 96,096 | 14 | 11 |
| `dim_date` | one row per calendar day | 1,461 | 21 | 10 |
| `dim_geography` | one row per Brazilian state (UF), 27 rows | 27 | 9 | 8 |
| `dim_order_status` | one row per observed order status (8 rows) | 8 | 4 | 4 |
| `dim_payment_type` | one row per observed primary payment type (6 rows) | 6 | 4 | 6 |
| `dim_product` | one row per product, 32,951 rows | 32,951 | 14 | 10 |
| `dim_seller` | one row per seller, 3,095 rows | 3,095 | 8 | 9 |
| `fact_order_items` | one row per order line (`order_id`, `order_item_id`) — 112,650 rows | 112,650 | 26 | 15 |
| `fact_orders` | one row per order (`order_id`) — 99,441 rows | 99,441 | 51 | 20 |

## `dim_customer`

**Grain: one row per resolved person (`customer_unique_id`), 96,096 rows.** MDM-lite identity resolution (DECISIONS 0010): the per-order `customer_id` collapses to the person; `customer_key` is a deterministic md5 surrogate so rebuilds never renumber. Geography is masked to state/region (DECISIONS 0009).

**Rows:** 96,096 · **Consumers:** Customer 360 (RFM segments, cohort heatmap); churn propensity model

| column | type | null? | description |
|---|---|---|---|
| `customer_key` | VARCHAR | yes | Deterministic 16-char surrogate key (md5 prefix of customer_unique_id). |
| `customer_unique_id` | VARCHAR | yes | The natural key from the source; stable per person. |
| `state` | VARCHAR | yes | UF of the most recently observed address for this person. |
| `region` | VARCHAR | yes | — |
| `market_band` | VARCHAR | yes | — |
| `lifetime_orders` | BIGINT | yes | Count of distinct orders attributed to the person. |
| `customer_ids` | BIGINT | yes | — |
| `states_seen` | BIGINT | yes | — |
| `first_order_ts` | TIMESTAMP | yes | — |
| `last_order_ts` | TIMESTAMP | yes | — |
| `first_order_month` | DATE | yes | — |
| `last_order_month` | DATE | yes | — |
| `is_repeat_customer` | BOOLEAN | yes | True when lifetime_orders > 1. |
| `geo_zip_known` | BOOLEAN | yes | — |

**Tests:** `accepted_values(is_repeat_customer)`, `assert_business_rules`, `not_null(customer_key)`, `not_null(customer_unique_id)`, `not_null(is_repeat_customer)`, `not_null(lifetime_orders)`, `not_null(state)`, `relationships(customer_key)`, `relationships(state)`, `unique(customer_key)`, `unique(customer_unique_id)`

## `dim_date`

**Grain: one row per calendar day** (2016-01-01 .. 2019-12-31, 1,461 rows). Conformed calendar for every fact. `is_complete_month` is the honest-reporting switch: false for 2016-08 and earlier (no data) and for 2018-09 onwards (truncated source tail).

**Rows:** 1,461 · **Consumers:** Every time-series chart; month completeness flag for honest trends

| column | type | null? | description |
|---|---|---|---|
| `date_key` | INTEGER | yes | Integer YYYYMMDD surrogate key; the join key used by all facts. |
| `date_day` | DATE | yes | The calendar date. |
| `day_start` | DATE | yes | — |
| `week_start` | DATE | yes | — |
| `month_start` | DATE | yes | — |
| `quarter_start` | DATE | yes | — |
| `year_start` | DATE | yes | — |
| `year` | INTEGER | yes | — |
| `quarter` | INTEGER | yes | — |
| `month` | INTEGER | yes | — |
| `day_of_month` | INTEGER | yes | — |
| `day_of_week` | INTEGER | yes | — |
| `day_of_year` | INTEGER | yes | — |
| `iso_week` | INTEGER | yes | — |
| `year_month` | VARCHAR | yes | `YYYY-MM` label for month-level rollups. |
| `month_name` | VARCHAR | yes | — |
| `is_weekend` | BOOLEAN | yes | — |
| `month_index` | INTEGER | yes | Dense month counter from the spine start; immune to calendar gaps. |
| `is_complete_month` | BOOLEAN | yes | True only for months fully covered by the dataset (2016-09 .. 2018-08). |
| `is_black_friday_window` | BOOLEAN | yes | — |
| `is_holiday_window` | BOOLEAN | yes | — |

**Tests:** `accepted_values(is_complete_month)`, `assert_business_rules`, `not_null(date_day)`, `not_null(date_key)`, `not_null(is_complete_month)`, `not_null(month_index)`, `not_null(year_month)`, `relationships(purchase_date_key)`, `relationships(purchase_date_key)`, `unique(date_key)`

## `dim_geography`

**Grain: one row per Brazilian state (UF), 27 rows.** PII-safe rollup: the zip prefix is aggregated away, coordinates are population-weighted centroids of the state's prefixes.

**Rows:** 27 · **Consumers:** State/region drill-downs on all three dashboards; regional bias audit

| column | type | null? | description |
|---|---|---|---|
| `region` | VARCHAR | yes | Brazilian macro-region (North, Northeast, Center-West, Southeast, South). |
| `state_code` | VARCHAR | yes | Two-letter UF code (source `customer_state` / `seller_state`). |
| `latitude` | DOUBLE | yes | — |
| `longitude` | DOUBLE | yes | — |
| `zip_prefixes` | BIGINT | yes | — |
| `geo_samples` | HUGEINT | yes | — |
| `customers` | BIGINT | yes | — |
| `sellers` | BIGINT | yes | — |
| `market_band` | VARCHAR | yes | Customer-volume band A-large .. D-emerging, used to group states in BI. |

**Tests:** `accepted_values(market_band)`, `accepted_values(region)`, `accepted_values(state_code)`, `not_null(region)`, `not_null(state_code)`, `relationships(state)`, `relationships(state)`, `unique(state_code)`

## `dim_order_status`

**Grain: one row per observed order status (8 rows).** Adds lifecycle semantics (`is_terminal`, `is_pre_delivery`) so dashboards do not hardcode status strings.

**Rows:** 8 · **Consumers:** Funnel and cancellation analysis

| column | type | null? | description |
|---|---|---|---|
| `order_status` | VARCHAR | yes | Status value from the source. |
| `status_label` | VARCHAR | yes | — |
| `is_terminal` | BOOLEAN | yes | — |
| `is_pre_delivery` | BOOLEAN | yes | — |

**Tests:** `assert_business_rules`, `not_null(order_status)`, `relationships(order_status)`, `unique(order_status)`

## `dim_payment_type`

**Grain: one row per observed primary payment type (6 rows).** Conformed dimension for the payment-mix KPI; `not_defined` and `no_payment` are modelled explicitly.

**Rows:** 6 · **Consumers:** Payment-mix KPI (value share by type and instalments)

| column | type | null? | description |
|---|---|---|---|
| `payment_type_key` | VARCHAR | yes | Deterministic md5 surrogate key. |
| `payment_type` | VARCHAR | yes | Source payment type (dominant by value per order). |
| `payment_description` | VARCHAR | yes | — |
| `is_instalment_capable` | BOOLEAN | yes | — |

**Tests:** `assert_business_rules`, `not_null(payment_type)`, `not_null(payment_type_key)`, `relationships(primary_payment_type)`, `unique(payment_type)`, `unique(payment_type_key)`

## `dim_product`

**Grain: one row per product, 32,951 rows.** Category is exposed three ways so the 610 uncategorised products stay visible rather than silently dropped: `category_en` (display), `category_pt` (source truth), `is_uncategorised` (flag).

**Rows:** 32,951 · **Consumers:** Category analysis; freight-by-weight analysis

| column | type | null? | description |
|---|---|---|---|
| `product_key` | VARCHAR | yes | Deterministic md5 surrogate key over product_id. |
| `product_id` | VARCHAR | yes | Natural key from the source. |
| `category_en` | VARCHAR | yes | — |
| `category_pt` | VARCHAR | yes | — |
| `is_uncategorised` | BOOLEAN | yes | True for the 610 products whose source category is missing. |
| `has_translation` | BOOLEAN | yes | — |
| `weight_band` | VARCHAR | yes | Freight analysis band; 'unknown' is an explicit band for the 2 weightless products. |
| `product_weight_g` | DOUBLE | yes | — |
| `volume_litres` | DOUBLE | yes | — |
| `product_name_length` | BIGINT | yes | — |
| `product_description_length` | BIGINT | yes | — |
| `product_photos_qty` | BIGINT | yes | — |
| `lifetime_lines` | BIGINT | yes | — |
| `lifetime_item_value` | DECIMAL(38,2) | yes | — |

**Tests:** `accepted_values(is_uncategorised)`, `accepted_values(weight_band)`, `assert_business_rules`, `not_null(is_uncategorised)`, `not_null(product_id)`, `not_null(product_key)`, `not_null(weight_band)`, `relationships(product_key)`, `unique(product_id)`, `unique(product_key)`

## `dim_seller`

**Grain: one row per seller, 3,095 rows.** Business address keeps the city (sellers are companies); the zip prefix is dropped.

**Rows:** 3,095 · **Consumers:** Operations (delays by seller); seller concentration; bias audit slices

| column | type | null? | description |
|---|---|---|---|
| `seller_key` | VARCHAR | yes | Deterministic md5 surrogate key over seller_id. |
| `seller_id` | VARCHAR | yes | Natural key from the source. |
| `state` | VARCHAR | yes | Seller UF. |
| `region` | VARCHAR | yes | — |
| `seller_city` | VARCHAR | yes | — |
| `lifetime_lines` | BIGINT | yes | — |
| `lifetime_item_value` | DECIMAL(38,2) | yes | Sum of item price over the seller's lines (all history). |
| `geo_zip_known` | BOOLEAN | yes | — |

**Tests:** `assert_business_rules`, `not_null(lifetime_item_value)`, `not_null(seller_id)`, `not_null(seller_key)`, `not_null(state)`, `relationships(seller_key)`, `relationships(state)`, `unique(seller_id)`, `unique(seller_key)`

## `fact_order_items`

**Grain: one row per order line (`order_id`, `order_item_id`) — 112,650 rows.** The only relation where line-level revenue may be summed. Carries product/seller/customer keys and the attributes needed to slice without extra joins. Incremental delete+insert on the composite key with the same purchase-date watermark as fact_orders.

**Rows:** 112,650 · **Consumers:** Category/seller/product GMV breakdowns; seller concentration KPI; item-level ML features

| column | type | null? | description |
|---|---|---|---|
| `order_id` | VARCHAR | yes | FK to fact_orders (an order may have 1..21 lines). |
| `order_item_id` | BIGINT | yes | Line number within the order (1..21). |
| `purchase_date_key` | INTEGER | yes | FK to dim_date (order purchase date). |
| `product_key` | VARCHAR | yes | FK to dim_product. |
| `seller_key` | VARCHAR | yes | FK to dim_seller. |
| `customer_key` | VARCHAR | yes | FK to dim_customer (resolved person). |
| `customer_state` | VARCHAR | yes | — |
| `customer_region` | VARCHAR | yes | — |
| `seller_state` | VARCHAR | yes | — |
| `seller_region` | VARCHAR | yes | — |
| `category_en` | VARCHAR | yes | — |
| `category_pt` | VARCHAR | yes | — |
| `is_uncategorised` | BOOLEAN | yes | — |
| `weight_band` | VARCHAR | yes | Product weight band at the time of sale (denormalised for slicing). |
| `product_weight_g` | DOUBLE | yes | — |
| `volume_litres` | DOUBLE | yes | — |
| `order_status` | VARCHAR | yes | — |
| `price` | DECIMAL(12,2) | yes | Item price in BRL (20 % of GMV sits in the top decile — use median too). |
| `freight_value` | DECIMAL(12,2) | yes | Freight charged for the line in BRL (>= 0; 0 = free shipping). |
| `line_total` | DECIMAL(13,2) | yes | — |
| `is_zero_price` | BOOLEAN | yes | — |
| `is_free_freight` | BOOLEAN | yes | — |
| `seller_sla_days` | DOUBLE | yes | — |
| `purchase_ts` | TIMESTAMP | yes | — |
| `shipping_limit_ts` | TIMESTAMP | yes | — |
| `_loaded_at` | TIMESTAMP WITH TIME ZONE | yes | — |

**Tests:** `assert_business_rules`, `assert_item_value_reconciles`, `assert_no_double_counting_by_order`, `not_null(freight_value)`, `not_null(order_id)`, `not_null(order_item_id)`, `not_null(price)`, `not_null(product_key)`, `not_null(purchase_date_key)`, `not_null(seller_key)`, `relationships(customer_key)`, `relationships(order_id)`, `relationships(product_key)`, `relationships(purchase_date_key)`, `relationships(seller_key)`

## `fact_orders`

**Grain: one row per order (`order_id`) — 99,441 rows.** Order-level measures only: item/freight/payment values rolled up upstream, delivery durations, review score and the late flag. Summing this table never double-counts lines (see fact_order_items). Incremental with delete+insert on `order_id`, watermark = purchase date minus `incremental_lookback_days`.

**Rows:** 99,441 · **Consumers:** KPI layer (GMV, AOV, repeat rate, on-time %, review score, payment mix); ML delay & churn features

| column | type | null? | description |
|---|---|---|---|
| `order_id` | VARCHAR | yes | Degenerate dimension / natural key; unique at this grain. |
| `purchase_date_key` | INTEGER | yes | FK to dim_date (purchase date). |
| `approved_date_key` | INTEGER | yes | — |
| `delivered_date_key` | INTEGER | yes | — |
| `estimated_date_key` | INTEGER | yes | — |
| `carrier_date_key` | INTEGER | yes | — |
| `order_status` | VARCHAR | yes | FK to dim_order_status. |
| `primary_payment_type` | VARCHAR | yes | FK to dim_payment_type (dominant by value). |
| `customer_id` | VARCHAR | yes | Per-order customer id (source). Person-level analytics use dim_customer. |
| `customer_state` | VARCHAR | yes | — |
| `customer_unique_id` | VARCHAR | yes | — |
| `item_count` | BIGINT | yes | Number of order lines (0 for the 775 orders with no items). |
| `seller_count` | BIGINT | yes | — |
| `product_count` | BIGINT | yes | — |
| `item_value` | DECIMAL(38,2) | yes | Sum of line prices (BRL). GMV measure. |
| `freight_value` | DECIMAL(38,2) | yes | Sum of freight on the order's lines (BRL). |
| `gross_value` | DECIMAL(38,2) | yes | — |
| `payment_value` | DECIMAL(38,2) | yes | Sum of payment rows (BRL); null when the order has no payment (1 order). |
| `payment_count` | BIGINT | yes | — |
| `payment_type_count` | BIGINT | yes | — |
| `max_installments` | BIGINT | yes | — |
| `review_score` | BIGINT | yes | Deduplicated review score 1..5, null when unreviewed (768 orders). |
| `reviews_for_order` | BIGINT | yes | — |
| `comment_length` | BIGINT | yes | — |
| `purchase_ts` | TIMESTAMP | yes | — |
| `approved_ts` | TIMESTAMP | yes | — |
| `delivered_carrier_ts` | TIMESTAMP | yes | — |
| `delivered_customer_ts` | TIMESTAMP | yes | — |
| `estimated_delivery_ts` | TIMESTAMP | yes | — |
| `min_seller_sla_days` | DOUBLE | yes | — |
| `max_seller_sla_days` | DOUBLE | yes | — |
| `delivery_days` | DOUBLE | yes | Purchase -> customer delivery, in days (null unless delivered). |
| `promised_days` | DOUBLE | yes | — |
| `promise_window_days` | DOUBLE | yes | — |
| `approval_to_carrier_days` | DOUBLE | yes | — |
| `carrier_to_customer_days` | DOUBLE | yes | — |
| `days_late` | DOUBLE | yes | — |
| `is_delivered` | BOOLEAN | yes | order_status = 'delivered' AND a delivery timestamp exists. |
| `is_late` | BOOLEAN | yes | Delivery after the estimated date; null when not delivered. |
| `is_canceled` | BOOLEAN | yes | — |
| `is_failed` | BOOLEAN | yes | — |
| `flag_delivered_without_timestamp` | BOOLEAN | yes | — |
| `flag_no_payment` | BOOLEAN | yes | — |
| `flag_no_review` | BOOLEAN | yes | — |
| `flag_delivered_before_purchase` | BOOLEAN | yes | — |
| `flag_carrier_before_purchase` | BOOLEAN | yes | — |
| `is_five_star` | BOOLEAN | yes | — |
| `is_low_score` | BOOLEAN | yes | — |
| `customer_paid_items_and_freight` | DECIMAL(38,2) | yes | — |
| `payment_vs_order_gap` | DECIMAL(38,2) | yes | — |
| `_loaded_at` | TIMESTAMP WITH TIME ZONE | yes | — |

**Tests:** `accepted_values(is_delivered)`, `accepted_values(is_late)`, `accepted_values(review_score)`, `assert_business_rules`, `assert_item_value_reconciles`, `assert_no_double_counting_by_order`, `not_null(customer_id)`, `not_null(freight_value)`, `not_null(is_delivered)`, `not_null(item_count)`, `not_null(item_value)`, `not_null(order_id)`, `not_null(order_status)`, `not_null(primary_payment_type)`, `not_null(purchase_date_key)`, `relationships(order_id)`, `relationships(order_status)`, `relationships(primary_payment_type)`, `relationships(purchase_date_key)`, `unique(order_id)`
