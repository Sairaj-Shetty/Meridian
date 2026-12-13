{# materialised as a view: staging is a thin, always-fresh projection of bronze. #}
{{ config(materialized='view', tags=['silver', 'staging']) }}

{# Staging: survey responses. review_id repeats across orders, so the key is (review_id, order_id). #}
with source as (
    select * from {{ source('bronze', 'order_reviews') }}
),

renamed as (
    select
        {{ meridian.clean_text('review_id') }}      as review_id,
        {{ meridian.clean_text('order_id') }}       as order_id,
        {{ meridian.to_int('review_score') }}       as review_score,
        {{ meridian.clean_text('review_comment_title') }}   as review_comment_title,
        {{ meridian.clean_text('review_comment_message') }} as review_comment_message,
        {{ meridian.to_ts('review_creation_date') }}    as review_creation_ts,
        {{ meridian.to_ts('review_answer_timestamp') }} as review_answer_ts
    from source
)

select * from renamed
