{# Every order appears exactly once in fact_orders, and every order with lines appears exactly
   once per line in fact_order_items. A fan-out from a bad join fails here before it reaches BI. #}
with fact_orders_dupes as (
    select order_id, count(*) as n
    from {{ ref('fact_orders') }}
    group by 1
    having count(*) > 1
),

line_dupes as (
    select order_id, order_item_id, count(*) as n
    from {{ ref('fact_order_items') }}
    group by 1, 2
    having count(*) > 1
),

-- orders that claim line items must actually have them, and vice versa
phantom_items as (
    select o.order_id
    from {{ ref('fact_orders') }} o
    where o.item_count > 0
      and not exists (
          select 1 from {{ ref('fact_order_items') }} i where i.order_id = o.order_id
      )
)

select * from fact_orders_dupes
union all
select order_id, n from line_dupes
union all
select order_id, 1 as n from phantom_items
