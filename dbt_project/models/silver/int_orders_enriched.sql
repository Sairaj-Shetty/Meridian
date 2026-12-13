{{ config(materialized='view', tags=['silver']) }}

{# ------------------------------------------------------------------------------------------
   Order header + payment rollup + review + delivery measures. One row per order.

   This is the reusable "order 360" intermediate: gold facts and dims both read it, so the
   definition of "late", "delivered" and "paid value" exists exactly once (DECISIONS 0011).
   ------------------------------------------------------------------------------------------ #}

with orders as (
    select * from {{ ref('stg_orders') }}
),

customers as (
    -- PII policy (DECISIONS 0009): only the state leaves this CTE. city and zip never do.
    select customer_id, customer_unique_id, customer_state
    from {{ ref('stg_customers') }}
),

payments as (
    select
        order_id,
        count(*)                                              as payment_count,
        count(distinct payment_type)                          as payment_type_count,
        sum(payment_value)                                    as payment_value,
        max(payment_installments)                             as max_installments,
        -- dominant payment type by value, deterministic tie-break
        arg_max(payment_type, payment_value_sum) as primary_payment_type,
        bool_or(payment_type = 'credit_card')                 as has_credit_card,
        bool_or(payment_type = 'boleto')                      as has_boleto,
        bool_or(payment_type = 'voucher')                     as has_voucher,
        bool_or(payment_type = 'debit_card')                  as has_debit_card,
        bool_or(payment_type = 'not_defined')                 as has_undefined_payment
    from (
        select
            p.*,
            sum(payment_value) over (partition by order_id, payment_type) as payment_value_sum
        from {{ ref('stg_order_payments') }} p
    )
    group by order_id
),

reviews as (
    select order_id, review_score, review_id, reviews_for_order, comment_length, has_response
    from {{ ref('int_reviews_deduplicated') }}
),

joined as (
    select
        o.order_id,
        o.customer_id,
        c.customer_unique_id,
        c.customer_state,
        o.order_status,
        o.purchase_ts,
        o.approved_ts,
        o.delivered_carrier_ts,
        o.delivered_customer_ts,
        o.estimated_delivery_ts,
        coalesce(p.payment_count, 0)          as payment_count,
        coalesce(p.payment_type_count, 0)     as payment_type_count,
        p.payment_value,
        coalesce(p.max_installments, 0)       as max_installments,
        coalesce(p.primary_payment_type, 'no_payment') as primary_payment_type,
        coalesce(p.has_credit_card, false)    as has_credit_card,
        coalesce(p.has_boleto, false)         as has_boleto,
        coalesce(p.has_voucher, false)        as has_voucher,
        coalesce(p.has_debit_card, false)     as has_debit_card,
        coalesce(p.has_undefined_payment, false) as has_undefined_payment,
        r.review_score,
        r.review_id,
        coalesce(r.reviews_for_order, 0)      as reviews_for_order,
        r.comment_length,
        coalesce(r.has_response, false)       as review_has_response
    from orders o
    left join customers c using (customer_id)
    left join payments p using (order_id)
    left join reviews r using (order_id)
),

measured as (
    select
        *,
        -- Delivered = the status says so AND a delivery timestamp exists. 8 orders claim
        -- 'delivered' without a timestamp; they are kept but flagged, never silently fixed.
        (order_status = 'delivered' and delivered_customer_ts is not null) as is_delivered,
        (order_status = 'canceled') as is_canceled,
        (order_status in ('unavailable', 'canceled')) as is_failed,
        -- Purchase must exist for every order (contract-enforced); guard anyway.
        date_diff('second', purchase_ts, delivered_customer_ts) / 86400.0 as delivery_days,
        date_diff('second', purchase_ts, estimated_delivery_ts) / 86400.0 as promised_days,
        date_diff('second', approved_ts, delivered_carrier_ts) / 86400.0 as approval_to_carrier_days,
        date_diff('second', delivered_carrier_ts, delivered_customer_ts) / 86400.0 as carrier_to_customer_days,
        case
            when purchase_ts is null or estimated_delivery_ts is null then null
            when date_diff('second', purchase_ts, estimated_delivery_ts) < 0 then null
            else date_diff('second', purchase_ts, estimated_delivery_ts) / 86400.0
        end as promise_window_days
    from joined
)

select
    *,
    -- Late delivery is only defined for delivered orders with both timestamps.
    case
        when is_delivered and estimated_delivery_ts is not null
        then delivered_customer_ts > estimated_delivery_ts
        else null
    end as is_late,
    case
        when is_delivered and estimated_delivery_ts is not null
        then date_diff('second', estimated_delivery_ts, delivered_customer_ts) / 86400.0
        else null
    end as days_late,
    -- Data-quality flags that travel with the row so gold can reason about them.
    (order_status = 'delivered' and delivered_customer_ts is null) as flag_delivered_without_timestamp,
    (payment_count = 0)                                            as flag_no_payment,
    (review_score is null)                                         as flag_no_review,
    (delivered_customer_ts is not null and delivered_customer_ts < purchase_ts) as flag_delivered_before_purchase,
    (delivered_carrier_ts is not null and delivered_carrier_ts < purchase_ts)  as flag_carrier_before_purchase
from measured
