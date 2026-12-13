{{ config(materialized='table', tags=['silver', 'pii']) }}

{# ------------------------------------------------------------------------------------------
   Conformed seller dimension source. Sellers are businesses, so the city survives here (it is
   genuinely useful for logistics analysis) while the zip prefix does not. The customer side is
   stricter — natural persons only keep UF/region (DECISIONS 0009, resolution recorded there).
   ------------------------------------------------------------------------------------------ #}

with sellers as (
    select * from {{ ref('stg_sellers') }}
),

items as (
    select seller_id, count(*) as lifetime_lines, sum(price) as lifetime_item_value
    from {{ ref('stg_order_items') }}
    group by 1
),

geo_known as (
    select distinct geolocation_zip_code_prefix
    from {{ ref('int_geolocation_by_zip') }}
)

select
    substr(md5(s.seller_id), 1, 16)                    as seller_key,
    s.seller_id,
    upper(s.seller_state)                              as state,
    {{ meridian.state_to_region('s.seller_state') }}   as region,
    s.seller_city,
    coalesce(i.lifetime_lines, 0)                       as lifetime_lines,
    coalesce(i.lifetime_item_value, 0)                  as lifetime_item_value,
    (g.geolocation_zip_code_prefix is not null)         as geo_zip_known,
    current_timestamp                                   as _loaded_at
from sellers s
left join items i using (seller_id)
left join geo_known g
       on g.geolocation_zip_code_prefix = s.seller_zip_code_prefix
