{{ config(materialized='table', tags=['silver']) }}

{# ------------------------------------------------------------------------------------------
   Conformed order lines: the grain gold's `fact_order_items` is built on.

   Adds product and seller attributes now (so the fact stays a single join), flags zero-price and
   free-freight lines explicitly instead of letting them look like missing data, and keeps the
   shipping deadline relationship to the purchase as a measure the delivery model can use.
   ------------------------------------------------------------------------------------------ #}

with items as (
    select * from {{ ref('stg_order_items') }}
),

orders as (
    select order_id, customer_id, purchase_ts, order_status from {{ ref('stg_orders') }}
),

products as (
    select product_key, product_id, category_pt, category_en, is_uncategorised, weight_band,
           product_weight_g, volume_litres
    from {{ ref('silver_products') }}
),

sellers as (
    select seller_key, seller_id, state as seller_state, region as seller_region
    from {{ ref('silver_sellers') }}
),

customers as (
    select customer_id, customer_key, state as customer_state, region as customer_region
    from {{ ref('stg_customers') }} c
    join {{ ref('silver_customers') }} sc
      on sc.customer_unique_id = c.customer_unique_id
)

select
    i.order_id,
    i.order_item_id,
    i.product_id,
    p.product_key,
    i.seller_id,
    s.seller_key,
    c.customer_key,
    c.customer_state,
    c.customer_region,
    o.purchase_ts,
    i.shipping_limit_ts,
    o.order_status,
    i.price,
    i.freight_value,
    (i.price + i.freight_value)                         as line_total,
    p.category_pt,
    p.category_en,
    p.is_uncategorised,
    p.weight_band,
    p.product_weight_g,
    p.volume_litres,
    s.seller_state,
    s.seller_region,
    (i.price = 0)                                       as is_zero_price,
    (i.freight_value = 0)                               as is_free_freight,
    date_diff('second', o.purchase_ts, i.shipping_limit_ts) / 86400.0 as seller_sla_days,
    current_timestamp                                   as _loaded_at
from items i
left join orders o using (order_id)
left join products p using (product_id)
left join sellers s using (seller_id)
left join customers c using (customer_id)
