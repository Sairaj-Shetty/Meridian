{{ config(
    materialized='incremental',
    unique_key=['order_id', 'order_item_id'],
    incremental_strategy='delete+insert',
    tags=['gold', 'fact'],
    on_schema_change='append_new_columns'
) }}

{# ------------------------------------------------------------------------------------------
   GRAIN: one row per (order_id, order_item_id) — 112,650 rows in the full history.

   This is the only place line-level revenue may be summed. Joining this fact to `fact_orders`
   will fan out; dashboards read one or the other, never both in the same aggregate
   (DECISIONS 0011 — enforced by the reconciliation test `assert_item_value_reconciles`).

   INCREMENTAL: same purchase-date watermark as fact_orders, same delete+insert merge on the
   composite key.
   ------------------------------------------------------------------------------------------ #}

with items as (
    select * from {{ ref('silver_order_items') }}
),

with_keys as (
    select
        i.order_id,
        i.order_item_id,
        cast(strftime(i.purchase_ts, '%Y%m%d') as integer) as purchase_date_key,
        i.product_key,
        i.seller_key,
        i.customer_key,
        i.customer_state,
        i.customer_region,
        i.seller_state,
        i.seller_region,
        i.category_en,
        i.category_pt,
        i.is_uncategorised,
        i.weight_band,
        i.product_weight_g,
        i.volume_litres,
        i.order_status,
        i.price,
        i.freight_value,
        i.line_total,
        i.is_zero_price,
        i.is_free_freight,
        i.seller_sla_days,
        i.purchase_ts,
        i.shipping_limit_ts,
        current_timestamp as _loaded_at
    from items i
)

select * from with_keys

{% if is_incremental() %}
where purchase_ts >= (
    select coalesce(
        max(purchase_ts) - interval '{{ var("incremental_lookback_days", 3) }} day',
        cast('1900-01-01' as timestamp)
    )
    from {{ this }}
)
{% endif %}
