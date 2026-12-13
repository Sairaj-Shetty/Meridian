{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: the Portuguese -> English category dictionary. #}
with source as (
    select * from {{ source('bronze', 'category_translation') }}
),

renamed as (
    select
        {{ meridian.clean_text('product_category_name') }}         as product_category_name,
        {{ meridian.clean_text('product_category_name_english') }} as product_category_name_english
    from source
)

select * from renamed
