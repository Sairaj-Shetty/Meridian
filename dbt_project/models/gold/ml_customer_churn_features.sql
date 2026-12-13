{{
    config(
        materialized='table',
        tags=['gold', 'ml', 'features']
    )
}}

{# ------------------------------------------------------------------------------------------
   ml_customer_churn_features — GRAIN: one row per customer_unique_id.

   Training table for the "will this customer buy again?" propensity model. Unlike the delivery
   model this is a *snapshot* problem, so the table is rebuilt in full and the observation point is
   fixed and explicit:

     OBSERVATION_DATE = 2018-05-01. Every feature uses only orders purchased BEFORE that date;
     the label is whether the customer purchased anything in the FOLLOW-UP window
     [2018-05-01, 2018-08-31]. That is a 4-month target horizon.

   Why a fixed date instead of "now": the source is a static export whose tail is truncated. A
   "recency as of the last row" design would make every customer look churned at the end of the
   file, and the model would learn the truncation instead of the behaviour. The horizon sits inside
   the complete-month window, so both the features and the label are honestly observed.

   Customers who first purchase on/after the observation date have no history to score and are
   excluded (`has_history` filter) — they are not churned, they are new, and mixing the two is the
   classic churn-modelling bug.
   ------------------------------------------------------------------------------------------ #}

{% set observation_date = var('churn_observation_date', '2018-05-01') %}
{% set horizon_end = var('churn_horizon_end', '2018-09-01') %}

with orders as (
    select * from {{ ref('int_orders_enriched') }}
),

-- Everything the customer did BEFORE the observation date.
history as (
    select
        customer_unique_id,
        count(*)                                                    as orders_before,
        sum(case when is_delivered then 1 else 0 end)                as delivered_before,
        sum(case when is_late then 1 else 0 end)                     as late_before,
        sum(case when is_canceled then 1 else 0 end)                 as canceled_before,
        min(purchase_ts)                                             as first_order_ts,
        max(purchase_ts)                                             as last_order_ts,
        avg(payment_value)                                           as avg_order_value,
        sum(payment_value)                                           as lifetime_value,
        avg(review_score)                                            as avg_review_score,
        min(review_score)                                            as min_review_score,
        avg(delivery_days)                                           as avg_delivery_days,
        avg(promised_days)                                           as avg_promised_days,
        avg(max_installments)                                        as avg_installments,
        count(distinct customer_state)                               as distinct_states,
        -- dominant payment type and dominant state (deterministic)
        arg_max(primary_payment_type, purchase_ts)                   as last_payment_type,
        arg_max(customer_state, purchase_ts)                         as last_state,
        count(distinct cast(strftime(purchase_ts, '%Y-%m') as varchar)) as active_months,
        date_diff('day', min(purchase_ts), max(purchase_ts))         as tenure_span_days
    from orders
    where purchase_ts < DATE '{{ observation_date }}'
    group by 1
),

-- The label: did they come back inside the horizon?
followup as (
    select
        customer_unique_id,
        count(*)                              as orders_in_horizon,
        sum(payment_value)                    as value_in_horizon
    from orders
    where purchase_ts >= DATE '{{ observation_date }}'
      and purchase_ts < DATE '{{ horizon_end }}'
    group by 1
),

customers as (
    select * from {{ ref('dim_customer') }}
),

final as (
    select
        h.customer_unique_id,
        c.customer_key,
        c.state                                                    as customer_state,
        c.region                                                   as customer_region,
        c.market_band,
        -- observation frame
        DATE '{{ observation_date }}'                              as observation_date,
        DATE '{{ horizon_end }}'                                   as horizon_end,
        -- recency & frequency
        date_diff('day', h.last_order_ts, DATE '{{ observation_date }}')  as recency_days,
        date_diff('day', h.first_order_ts, h.last_order_ts)         as tenure_days,
        h.orders_before,
        h.active_months,
        h.tenure_span_days,
        h.orders_before * 1.0 / nullif(h.active_months, 0)          as orders_per_active_month,
        -- monetary
        h.lifetime_value,
        h.avg_order_value,
        h.avg_installments,
        -- experience
        h.avg_review_score,
        h.min_review_score,
        h.avg_delivery_days,
        h.avg_promised_days,
        h.avg_delivery_days - h.avg_promised_days                   as avg_delivery_gap_days,
        h.late_before * 1.0 / nullif(h.delivered_before, 0)         as late_share_before,
        h.canceled_before * 1.0 / nullif(h.orders_before, 0)        as cancel_share_before,
        h.distinct_states,
        h.last_payment_type,
        h.last_state,
        -- ---------------------------------------------------------------- label
        case when coalesce(f.orders_in_horizon, 0) > 0 then true else false end as repurchase_target,
        coalesce(f.orders_in_horizon, 0)                            as orders_in_horizon,
        coalesce(f.value_in_horizon, 0)                             as value_in_horizon,
        current_timestamp                                           as _loaded_at
    from history h
    join customers c using (customer_unique_id)
    left join followup f using (customer_unique_id)
)

select * from final
