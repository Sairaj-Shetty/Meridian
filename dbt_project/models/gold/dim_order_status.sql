{{ config(materialized='table', tags=['gold', 'dimension']) }}

with observed as (
    select distinct order_status from {{ ref('int_orders_enriched') }}
),

seeded as (
    select 'created'     as order_status, 'Created'     as status_label, false as is_terminal, true  as is_pre_delivery
    union all select 'approved',    'Approved',    false, true
    union all select 'invoiced',    'Invoiced',    false, true
    union all select 'processing',  'Processing',  false, true
    union all select 'shipped',     'Shipped',     false, true
    union all select 'delivered',   'Delivered',   true,  false
    union all select 'canceled',    'Canceled',    true,  false
    union all select 'unavailable', 'Unavailable', true,  false
)

select order_status, status_label, is_terminal, is_pre_delivery
from seeded
where order_status in (select order_status from observed)
order by order_status
