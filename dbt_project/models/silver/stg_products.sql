{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: catalogue. Category may be missing (610 rows) and dimensions may be missing (2 rows). #}
with source as (
    select * from {{ source('bronze', 'products') }}
),

renamed as (
    select
        {{ meridian.clean_text('product_id') }}          as product_id,
        {{ meridian.clean_text('product_category_name') }} as product_category_name,
        {{ meridian.to_int('product_name_lenght') }}     as product_name_length,
        {{ meridian.to_int('product_description_lenght') }} as product_description_length,
        {{ meridian.to_int('product_photos_qty') }}      as product_photos_qty,
        cast({{ meridian.clean_text('product_weight_g') }} as double) as product_weight_g,
        cast({{ meridian.clean_text('product_length_cm') }} as double) as product_length_cm,
        cast({{ meridian.clean_text('product_height_cm') }} as double) as product_height_cm,
        cast({{ meridian.clean_text('product_width_cm') }} as double) as product_width_cm
    from source
)

select * from renamed
