{{ config(materialized='table', tags=['gold', 'dimension']) }}

{# Customer dimension keyed on the resolved person (MDM-lite), not the per-order id. #}
select
    c.customer_key,
    c.customer_unique_id,
    c.state,
    c.region,
    g.market_band,
    c.lifetime_orders,
    c.customer_ids,
    c.states_seen,
    c.first_order_ts,
    c.last_order_ts,
    c.first_order_month,
    c.last_order_month,
    c.is_repeat_customer,
    c.geo_zip_known
from {{ ref('silver_customers') }} c
left join {{ ref('dim_geography') }} g on g.state_code = c.state
