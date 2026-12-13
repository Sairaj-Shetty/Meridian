{{ config(materialized='table', tags=['gold', 'dimension']) }}

{# Category is deliberately kept as three parallel attributes:
   category_en (display), category_pt (source truth) and is_uncategorised (so BI can show
   "unknown" as a real category instead of dropping 610 products from every chart). #}
select
    p.product_key,
    p.product_id,
    p.category_en,
    p.category_pt,
    p.is_uncategorised,
    p.has_translation,
    p.weight_band,
    p.product_weight_g,
    p.volume_litres,
    p.product_name_length,
    p.product_description_length,
    p.product_photos_qty,
    p.lifetime_lines,
    p.lifetime_item_value
from {{ ref('silver_products') }} p
