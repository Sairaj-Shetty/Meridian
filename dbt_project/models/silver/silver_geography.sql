{{ config(materialized='table', tags=['silver', 'pii']) }}

{# ------------------------------------------------------------------------------------------
   PII-safe geography dimension: one row per Brazilian state (27 rows).

   The zip prefix — the only pseudo-identifier in this dataset — is deliberately not selected.
   Coordinates are the sample-weighted centroid of every prefix in the state, computed from the
   prefix-level aggregate and then discarded (DECISIONS 0009).
   ------------------------------------------------------------------------------------------ #}

with prefixes as (
    select * from {{ ref('int_geolocation_by_zip') }}
),

customers as (
    select upper(customer_state) as state, count(*) as customers
    from {{ ref('stg_customers') }}
    group by 1
),

sellers as (
    select upper(seller_state) as state, count(*) as sellers
    from {{ ref('stg_sellers') }}
    group by 1
)

select
    p.state,
    p.region,
    round(sum(p.latitude * p.sample_size) / sum(p.sample_size), 4)  as latitude,
    round(sum(p.longitude * p.sample_size) / sum(p.sample_size), 4) as longitude,
    count(*)                        as zip_prefixes,
    sum(p.sample_size)              as geo_samples,
    coalesce(max(c.customers), 0)   as customers,
    coalesce(max(s.sellers), 0)     as sellers,
    current_timestamp               as _loaded_at
from prefixes p
left join customers c on c.state = p.state
left join sellers s on s.state = p.state
group by p.state, p.region
