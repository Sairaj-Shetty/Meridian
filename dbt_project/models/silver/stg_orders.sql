{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: the order header and its five lifecycle timestamps. #}
with source as (
    select * from {{ source('bronze', 'orders') }}
),

renamed as (
    select
        {{ meridian.clean_text('order_id') }}             as order_id,
        {{ meridian.clean_text('customer_id') }}          as customer_id,
        {{ meridian.clean_lower('order_status') }}        as order_status,
        {{ meridian.to_ts('order_purchase_timestamp') }}  as purchase_ts,
        {{ meridian.to_ts('order_approved_at') }}         as approved_ts,
        {{ meridian.to_ts('order_delivered_carrier_date') }}  as delivered_carrier_ts,
        {{ meridian.to_ts('order_delivered_customer_date') }} as delivered_customer_ts,
        {{ meridian.to_ts('order_estimated_delivery_date') }} as estimated_delivery_ts
    from source
)

select * from renamed
