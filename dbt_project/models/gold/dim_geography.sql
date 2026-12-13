{{ config(materialized='table', tags=['gold', 'dimension']) }}

{# One row per state (27). The zip prefix never reaches gold (PII policy, DECISIONS 0009). #}
select
    {{ meridian.state_to_region('state') }} as region,
    state as state_code,
    s.latitude,
    s.longitude,
    s.zip_prefixes,
    s.geo_samples,
    s.customers,
    s.sellers,
    -- A coarse, stable market-size band used by dashboards to group states.
    case
        when s.customers >= 20000 then 'A - large'
        when s.customers >= 5000  then 'B - medium'
        when s.customers >= 1000  then 'C - small'
        else 'D - emerging'
    end as market_band
from {{ ref('silver_geography') }} s
order by s.customers desc
