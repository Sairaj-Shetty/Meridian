{{ config(materialized='view', tags=['silver', 'quality']) }}

{# ------------------------------------------------------------------------------------------
   Resolve the review mess (DECISIONS 0008).

   Facts from the source profile:
   * review_id repeats 814 times -> it is NOT a key;
   * 547 orders have more than one review row;
   * 789 review_ids appear on more than one order.

   Policy: maintain exactly one review per ORDER (the grain every downstream model wants),
   choosing the review answered last. Ties are broken by review_id so the pick is deterministic
   and a rebuild produces identical rows. Nothing is deleted from bronze; this is a view.
   ------------------------------------------------------------------------------------------ #}

with reviews as (
    select * from {{ ref('stg_order_reviews') }}
    where order_id is not null
),

ranked as (
    select
        r.*,
        row_number() over (
            partition by order_id
            order by review_answer_ts desc nulls last, review_creation_ts desc nulls last, review_id desc
        ) as rn,
        count(*) over (partition by order_id) as reviews_for_order
    from reviews r
)

select
    order_id,
    review_id,
    review_score,
    review_comment_title,
    review_comment_message,
    review_creation_ts,
    review_answer_ts,
    reviews_for_order,
    review_answer_ts is not null as has_response,
    coalesce(length(review_comment_message), 0) as comment_length
from ranked
where rn = 1
