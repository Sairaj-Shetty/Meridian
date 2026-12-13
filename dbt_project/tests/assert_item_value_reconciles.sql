{# Business test: the order-level rollup must equal the line-level truth, to the cent.
   This is the guard against the classic double-counting bug (DECISIONS 0011). #}
with order_side as (
    select round(sum(item_value), 2) as item_value, round(sum(freight_value), 2) as freight
    from {{ ref('fact_orders') }}
),

line_side as (
    select round(sum(price), 2) as item_value, round(sum(freight_value), 2) as freight
    from {{ ref('fact_order_items') }}
)

select
    o.item_value as order_item_value,
    l.item_value as line_item_value,
    o.freight    as order_freight,
    l.freight    as line_freight
from order_side o
cross join line_side l
where abs(coalesce(o.item_value, 0) - coalesce(l.item_value, 0)) > 0.01
   or abs(coalesce(o.freight, 0) - coalesce(l.freight, 0)) > 0.01
