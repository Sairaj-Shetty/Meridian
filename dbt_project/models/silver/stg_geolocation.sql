{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: keep the raw coordinates and the prefix here (this model is the only place the
   prefix is used); the PII-safe aggregate is built in int_geolocation_by_zip. #}
with source as (
    select * from {{ source('bronze', 'geolocation') }}
),

renamed as (
    select
        {{ meridian.clean_text('geolocation_zip_code_prefix') }} as geolocation_zip_code_prefix,
        cast({{ meridian.clean_text('geolocation_lat') }} as double) as geolocation_lat,
        cast({{ meridian.clean_text('geolocation_lng') }} as double) as geolocation_lng,
        {{ meridian.clean_lower('geolocation_city') }} as geolocation_city,
        upper({{ meridian.clean_text('geolocation_state') }}) as geolocation_state
    from source
)

select * from renamed
