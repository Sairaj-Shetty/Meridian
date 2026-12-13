{{ config(materialized='table', tags=['silver', 'pii']) }}

{# ------------------------------------------------------------------------------------------
   MDM-lite customer identity resolution (DECISIONS 0010).

   `customer_id` is per ORDER (99,441) while `customer_unique_id` is the PERSON (96,096).
   Repeat purchase, RFM and churn all need the person, so this model:
     * keys the entity on customer_unique_id;
     * derives a deterministic surrogate `customer_key` (md5 prefix) that is stable across
       rebuilds — no sequence numbers, so a full refresh never renumbers a customer;
     * picks one address per person: the most recently observed (state, city) pair. 39 people
       appear in more than one state and 250 in more than one zip; picking the latest keeps the
       rule explainable ("where we last shipped").
     * applies the PII policy (DECISIONS 0009): the zip prefix and city are dropped, only the
       UF and macro-region survive.

   The model is a table, not a view: it is joined by every fact and read by BI on each page load.
   ------------------------------------------------------------------------------------------ #}

with customers as (
    select * from {{ ref('stg_customers') }}
),

orders as (
    select order_id, customer_id, purchase_ts
    from {{ ref('stg_orders') }}
),

{# One row per (customer_id) with the first known purchase, so we can rank addresses in time. #}
customer_orders as (
    select
        c.customer_id,
        c.customer_unique_id,
        c.customer_state,
        c.customer_city,
        c.customer_zip_code_prefix,
        o.order_id,
        o.purchase_ts
    from customers c
    left join orders o using (customer_id)
),

ranked as (
    select
        *,
        row_number() over (
            partition by customer_unique_id
            order by purchase_ts desc nulls last, customer_id desc
        ) as rn_latest
    from customer_orders
),

current_address as (
    select
        customer_unique_id,
        customer_state,
        customer_city,
        customer_zip_code_prefix
    from ranked
    where rn_latest = 1
),

history as (
    select
        customer_unique_id,
        count(distinct order_id)              as lifetime_orders,
        count(distinct customer_id)           as customer_ids,
        min(purchase_ts)                      as first_order_ts,
        max(purchase_ts)                      as last_order_ts,
        count(distinct customer_state)        as states_seen
    from customer_orders
    group by 1
),

geo_known as (
    {# A boolean "is this a real Brazilian prefix we can geocode" — no prefix value leaves silver. #}
    select distinct geolocation_zip_code_prefix
    from {{ ref('int_geolocation_by_zip') }}
)

select
    substr(md5(ca.customer_unique_id), 1, 16)      as customer_key,
    ca.customer_unique_id,
    upper(ca.customer_state)                       as state,
    {{ meridian.state_to_region('ca.customer_state') }} as region,
    h.lifetime_orders,
    h.customer_ids,
    h.states_seen,
    h.first_order_ts,
    h.last_order_ts,
    cast(date_trunc('month', h.first_order_ts) as date) as first_order_month,
    cast(date_trunc('month', h.last_order_ts) as date)  as last_order_month,
    (h.lifetime_orders > 1)                        as is_repeat_customer,
    (g.geolocation_zip_code_prefix is not null)    as geo_zip_known,
    -- provenance: which silver build produced this row (rebuilds are auditable)
    current_timestamp                              as _loaded_at
from current_address ca
join history h using (customer_unique_id)
left join geo_known g
       on g.geolocation_zip_code_prefix = ca.customer_zip_code_prefix
