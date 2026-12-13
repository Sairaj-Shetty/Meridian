{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: one row per order line with typed money and the shipping deadline. #}
with source as (
    select * from {{ source('bronze', 'order_items') }}
),

renamed as (
    select
        {{ meridian.clean_text('order_id') }}          as order_id,
        {{ meridian.to_int('order_item_id') }}         as order_item_id,
        {{ meridian.clean_text('product_id') }}        as product_id,
        {{ meridian.clean_text('seller_id') }}         as seller_id,
        {{ meridian.to_ts('shipping_limit_date') }}    as shipping_limit_ts,
        {{ meridian.to_decimal('price', 12, 2) }}      as price,
        {{ meridian.to_decimal('freight_value', 12, 2) }} as freight_value
    from source
)

select * from renamed
