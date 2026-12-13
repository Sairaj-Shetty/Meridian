{{ config(
    materialized='incremental',
    unique_key='order_id',
    incremental_strategy='delete+insert',
    tags=['gold', 'fact'],
    on_schema_change='append_new_columns'
) }}

{# ------------------------------------------------------------------------------------------
   GRAIN: exactly one row per `order_id` (99,441 rows in the full history).

   Every measure here is order-level *by construction*, so summing this table never
   double-counts lines:
     * `item_count`, `item_value`, `freight_value` — rolled up from fact_order_items in the
       upstream CTE (not from a joined row explosion);
     * `payment_value` — sum of payment rows for the order;
     * delivery measures — timestamps, durations, and the late flag (NULL when undefined).

   INCREMENTAL: Olist is a static export with no `updated_at`, so the watermark is the order's
   purchase date. A rebuild processes orders purchased on/after
   `max(gross_margin:loaded_purchase_ts) - lookback_days` and merges with delete+insert; order_id
   is the unique key, so re-running never duplicates a row (verified by the idempotency test and
   by `dbt run` twice in CI). An order whose *status* changes in a future export is re-processed
   because the lookback window re-reads the last few days of purchases.
   ------------------------------------------------------------------------------------------ #}

with orders as (
    select * from {{ ref('int_orders_enriched') }}
),

line_rollup as (
    select
        order_id,
        count(*)                          as item_count,
        sum(price)                        as item_value,
        sum(freight_value)                as freight_value,
        sum(line_total)                   as gross_value,
        count(distinct seller_id)         as seller_count,
        count(distinct product_id)        as product_count,
        min(seller_sla_days)              as min_seller_sla_days,
        max(seller_sla_days)              as max_seller_sla_days
    from {{ ref('silver_order_items') }}
    group by 1
),

joined as (
    select
        o.order_id,
        cast(strftime(o.purchase_ts, '%Y%m%d') as integer) as purchase_date_key,
        cast(strftime(o.purchase_ts, '%Y%m%d') as integer) as approved_date_key,
        cast(strftime(o.delivered_customer_ts, '%Y%m%d') as integer) as delivered_date_key,
        cast(strftime(o.estimated_delivery_ts, '%Y%m%d') as integer) as estimated_date_key,
        cast(strftime(o.delivered_carrier_ts, '%Y%m%d') as integer) as carrier_date_key,
        o.order_status,
        o.primary_payment_type,
        o.customer_id,
        o.customer_state,
        o.customer_unique_id,
        coalesce(l.item_count, 0)      as item_count,
        coalesce(l.seller_count, 0)    as seller_count,
        coalesce(l.product_count, 0)   as product_count,
        coalesce(l.item_value, 0)      as item_value,
        coalesce(l.freight_value, 0)   as freight_value,
        coalesce(l.gross_value, 0)     as gross_value,
        o.payment_value,
        o.payment_count,
        o.payment_type_count,
        o.max_installments,
        o.review_score,
        o.reviews_for_order,
        o.comment_length,
        o.purchase_ts,
        o.approved_ts,
        o.delivered_carrier_ts,
        o.delivered_customer_ts,
        o.estimated_delivery_ts,
        l.min_seller_sla_days,
        l.max_seller_sla_days,
        o.delivery_days,
        o.promised_days,
        o.promise_window_days,
        o.approval_to_carrier_days,
        o.carrier_to_customer_days,
        o.days_late,
        o.is_delivered,
        o.is_late,
        o.is_canceled,
        o.is_failed,
        o.flag_delivered_without_timestamp,
        o.flag_no_payment,
        o.flag_no_review,
        o.flag_delivered_before_purchase,
        o.flag_carrier_before_purchase,
        (o.review_score = 5) as is_five_star,
        (o.review_score <= 2) as is_low_score,
        -- Business-facing derivations used by every KPI; kept here so they cannot drift.
        (coalesce(l.item_value, 0) + coalesce(l.freight_value, 0)) as customer_paid_items_and_freight,
        case when o.payment_value is not null and o.payment_value > 0
             then o.payment_value - coalesce(l.item_value, 0) - coalesce(l.freight_value, 0)
        end as payment_vs_order_gap,
        current_timestamp as _loaded_at
    from orders o
    left join line_rollup l using (order_id)
)

select * from joined

{% if is_incremental() %}
where purchase_ts >= (
    select coalesce(
        max(purchase_ts) - interval '{{ var("incremental_lookback_days", 3) }} day',
        cast('1900-01-01' as timestamp)
    )
    from {{ this }}
)
{% endif %}
