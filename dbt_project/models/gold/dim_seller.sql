{{ config(materialized='table', tags=['gold', 'dimension']) }}

select
    s.seller_key,
    s.seller_id,
    s.state,
    s.region,
    s.seller_city,
    s.lifetime_lines,
    s.lifetime_item_value,
    s.geo_zip_known
from {{ ref('silver_sellers') }} s
