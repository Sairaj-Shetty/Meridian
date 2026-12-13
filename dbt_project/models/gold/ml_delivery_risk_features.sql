{{
    config(
        materialized='incremental',
        unique_key='order_id',
        incremental_strategy='delete+insert',
        tags=['gold', 'ml', 'features'],
        on_schema_change='append_new_columns'
    )
}}

{# ------------------------------------------------------------------------------------------
   ml_delivery_risk_features — GRAIN: one row per order_id (one row per decision).

   Training/scoring table for the LATE DELIVERY RISK model. Features are built here, in SQL, not in
   Python (DECISIONS 0013): training and scoring read the same expressions, so a model can never be
   fitted on one definition of distance and served on another.

   POINT-IN-TIME CORRECTNESS. Every feature must be knowable at `decision_ts` — approval, when the
   seller still has to ship. Nothing that happens afterwards (carrier hand-off, delivery, review)
   may enter a feature, or the model learns the future and collapses in production. Hence:

     * `*_target` columns are LABELS, not features. `ml/features.py` excludes them by name and the
       leakage test asserts they never reach the matrix.
     * seller/customer history is aggregated over orders whose purchase date is strictly BEFORE the
       row's own purchase date (a join predicate that cannot see the row itself).
     * `approval_to_carrier_days` is NOT in this table on purpose: it is only known after hand-off.

   TIME SPLIT (in `ml/features.py`): train 2016-09..2018-02, validate 2018-03, test 2018-04..2018-08.
   Because the split is by purchase month, the reported test metric is an honest out-of-time
   estimate, not a random-split fantasy.
   ------------------------------------------------------------------------------------------ #}

with orders as (
    select * from {{ ref('int_orders_enriched') }}
),

line_stats as (
    select
        order_id,
        count(*)                               as n_lines,
        count(distinct seller_id)              as n_sellers,
        count(distinct product_id)              as n_products,
        count(distinct category_en)             as n_categories,
        sum(price)                              as items_value,
        sum(freight_value)                      as freight_value,
        avg(price)                              as avg_item_price,
        max(price)                              as max_item_price,
        sum(product_weight_g)                   as total_weight_g,
        avg(product_weight_g)                   as avg_item_weight_g,
        max(product_weight_g)                   as max_item_weight_g,
        sum(volume_litres)                      as total_volume_litres,
        avg(seller_sla_days)                    as avg_seller_sla_days,
        max(seller_sla_days)                    as max_seller_sla_days,
        bool_or(category_en is null)            as has_uncategorised,
        min(seller_id)                          as seller_id,
        min(product_id)                         as product_id,
        min(category_en)                        as primary_category
    from {{ ref('silver_order_items') }}
    group by 1
),

seller_history as (
    select
        cur.order_id,
        count(distinct hist.order_id)                                   as seller_prior_orders,
        avg(case when hist_o.is_late then 1.0 else 0.0 end)             as seller_prior_late_rate,
        avg(hist_o.delivery_days)                                       as seller_prior_avg_days
    from {{ ref('silver_order_items') }} cur
    join {{ ref('int_orders_enriched') }} self_o on self_o.order_id = cur.order_id
    join {{ ref('silver_order_items') }} hist
        on hist.seller_id = cur.seller_id and hist.purchase_ts < self_o.purchase_ts
    join {{ ref('int_orders_enriched') }} hist_o on hist_o.order_id = hist.order_id
    group by 1
),

customer_history as (
    select
        o.order_id,
        count(p.order_id)                                               as customer_prior_orders,
        avg(case when p.is_delivered and not p.is_late then 1.0 else 0.0 end) as customer_prior_on_time_rate
    from {{ ref('int_orders_enriched') }} o
    left join {{ ref('int_orders_enriched') }} p
        on p.customer_unique_id = o.customer_unique_id and p.purchase_ts < o.purchase_ts
    group by 1
),

seller_geo as (
    select s.seller_id, s.state as seller_state, g.latitude as seller_lat, g.longitude as seller_lon
    from {{ ref('dim_seller') }} s
    join {{ ref('dim_geography') }} g on g.state_code = s.state
),

joined as (
    select
        o.order_id,
        o.customer_unique_id,
        o.customer_state,
        o.purchase_ts,
        o.approved_ts,
        coalesce(o.approved_ts, o.purchase_ts)              as decision_ts,
        cast(strftime(o.purchase_ts, '%Y%m%d') as integer) as purchase_date_key,
        cast(strftime(o.purchase_ts, '%Y-%m') as varchar)   as purchase_month,
        -- Calendar month-of-year (1..12). This is a SEASONALITY control, not a trend: it repeats
        -- every year and cannot extrapolate the dataset's upward lateness drift. The raw month index
        -- was deliberately rejected — it lifted PR-AUC to 0.29 but only by memorising which months
        -- in this specific file were bad, which cannot generalise to a future date.
        month(o.purchase_ts)                                as month_of_year,
        coalesce(o.promise_window_days, o.promised_days)     as promised_days,
        o.primary_payment_type,
        o.payment_type_count,
        o.max_installments,
        o.payment_value,
        o.order_status,
        -- composition
        coalesce(l.n_lines, 0)                              as n_lines,
        coalesce(l.n_sellers, 0)                            as n_sellers,
        coalesce(l.n_products, 0)                           as n_products,
        coalesce(l.n_categories, 0)                         as n_categories,
        coalesce(l.items_value, 0)                          as items_value,
        coalesce(l.freight_value, 0)                        as freight_value,
        l.avg_item_price,
        l.max_item_price,
        coalesce(l.total_weight_g, 0)                       as total_weight_g,
        l.avg_item_weight_g,
        l.max_item_weight_g,
        coalesce(l.total_volume_litres, 0)                  as total_volume_litres,
        l.avg_seller_sla_days,
        l.max_seller_sla_days,
        coalesce(l.has_uncategorised, false)                as has_uncategorised,
        l.primary_category,
        -- geography via the PII-safe state dimension (centroid, never a zip)
        g.region                                            as customer_region,
        g.latitude                                          as customer_lat,
        g.longitude                                         as customer_lon,
        sg.seller_lat,
        sg.seller_lon,
        round(
            2 * 6371 * asin(sqrt(
                pow(sin(radians(sg.seller_lat - g.latitude) / 2), 2)
                + cos(radians(g.latitude)) * cos(radians(sg.seller_lat))
                * pow(sin(radians(sg.seller_lon - g.longitude) / 2), 2)
            )), 1
        )                                                   as distance_km,
        (o.customer_state = sg.seller_state)                as same_state_as_seller,
        -- point-in-time history
        coalesce(sh.seller_prior_orders, 0)                 as seller_prior_orders,
        sh.seller_prior_late_rate,
        sh.seller_prior_avg_days,
        coalesce(ch.customer_prior_orders, 0)               as customer_prior_orders,
        ch.customer_prior_on_time_rate,
        -- product attributes from the dimension
        p.weight_band,
        p.product_photos_qty,
        p.product_description_length,
        -- ---------------------------------------------------------------- labels
        o.is_delivered,
        o.is_late                                           as is_late_target,
        case when o.is_delivered then o.delivery_days end    as delivery_days_target,
        o.review_score                                      as review_score_target,
        case when o.review_score is not null then (o.review_score <= 2) end as low_review_target,
        current_timestamp                                   as _loaded_at
    from orders o
    left join line_stats l on l.order_id = o.order_id
    left join {{ ref('dim_geography') }} g on g.state_code = o.customer_state
    left join seller_geo sg on sg.seller_id = l.seller_id
    left join seller_history sh on sh.order_id = o.order_id
    left join customer_history ch on ch.order_id = o.order_id
    left join {{ ref('dim_product') }} p on p.product_id = l.product_id
)

select * from joined
-- Only orders that were actually approved can be scored: approval is the decision point.
where approved_ts is not null

{% if is_incremental() %}
  and purchase_ts >= (
      select coalesce(max(purchase_ts) - interval '{{ var("incremental_lookback_days", 3) }} day',
                      cast('1900-01-01' as timestamp))
      from {{ this }}
  )
{% endif %}
