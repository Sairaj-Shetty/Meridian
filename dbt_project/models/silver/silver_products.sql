{{ config(materialized='table', tags=['silver']) }}

{# ------------------------------------------------------------------------------------------
   Product conformance: translate the Portuguese category, flag the 610 uncategorised products
   instead of inventing a category, and derive physical attributes that the delivery model needs
   (volume, density band) from the 8 dimension columns.

   The two categories without an English name in the translation file keep their Portuguese
   name and are flagged `has_translation = false` — no silent NULLs.
   ------------------------------------------------------------------------------------------ #}

with products as (
    select * from {{ ref('stg_products') }}
),

translation as (
    select * from {{ ref('stg_category_translation') }}
),

items as (
    select product_id, count(*) as lifetime_lines, sum(price) as lifetime_item_value
    from {{ ref('stg_order_items') }}
    group by 1
),

joined as (
    select
        p.product_id,
        p.product_category_name                              as category_pt,
        coalesce(t.product_category_name_english, p.product_category_name) as category_en,
        (p.product_category_name is not null and t.product_category_name_english is not null) as has_translation,
        (p.product_category_name is null)                    as is_uncategorised,
        p.product_name_length,
        p.product_description_length,
        p.product_photos_qty,
        p.product_weight_g,
        p.product_length_cm,
        p.product_height_cm,
        p.product_width_cm
    from products p
    left join translation t using (product_category_name)
)

select
    substr(md5(product_id), 1, 16) as product_key,
    *,
    -- Physical volume in litres; NULL when any dimension is missing (2 products).
    case
        when product_length_cm > 0 and product_height_cm > 0 and product_width_cm > 0
        then round(product_length_cm * product_height_cm * product_width_cm / 1000.0, 3)
        else null
    end as volume_litres,
    -- Weight bands drive freight analysis; NULL weight becomes its own explicit band.
    case
        when product_weight_g is null then 'unknown'
        when product_weight_g < 500 then '0-500g'
        when product_weight_g < 1000 then '500g-1kg'
        when product_weight_g < 5000 then '1-5kg'
        when product_weight_g < 20000 then '5-20kg'
        else '20kg+'
    end as weight_band,
    coalesce(lifetime_lines, 0)     as lifetime_lines,
    coalesce(lifetime_item_value, 0) as lifetime_item_value,
    current_timestamp               as _loaded_at
from joined
left join items using (product_id)
