{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: seller directory. #}
with source as (
    select * from {{ source('bronze', 'sellers') }}
),

renamed as (
    select
        {{ meridian.clean_text('seller_id') }}             as seller_id,
        {{ meridian.clean_text('seller_zip_code_prefix') }} as seller_zip_code_prefix,
        {{ meridian.clean_lower('seller_city') }}          as seller_city,
        upper({{ meridian.clean_text('seller_state') }})   as seller_state
    from source
)

select * from renamed
