{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: type and normalise the customer directory. No business rules beyond cleaning. #}
with source as (
    select * from {{ source('bronze', 'customers') }}
),

renamed as (
    select
        {{ meridian.clean_text('customer_id') }}            as customer_id,
        {{ meridian.clean_text('customer_unique_id') }}     as customer_unique_id,
        {{ meridian.clean_text('customer_zip_code_prefix') }} as customer_zip_code_prefix,
        {{ meridian.clean_lower('customer_city') }}         as customer_city,
        upper({{ meridian.clean_text('customer_state') }})  as customer_state
    from source
)

select * from renamed
