{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: payment instalments. Not_defined/zero rows are kept and flagged, never dropped. #}
with source as (
    select * from {{ source('bronze', 'order_payments') }}
),

renamed as (
    select
        {{ meridian.clean_text('order_id') }}       as order_id,
        {{ meridian.to_int('payment_sequential') }} as payment_sequential,
        {{ meridian.clean_lower('payment_type') }}  as payment_type,
        {{ meridian.to_int('payment_installments') }} as payment_installments,
        {{ meridian.to_decimal('payment_value', 12, 2) }} as payment_value
    from source
)

select * from renamed
