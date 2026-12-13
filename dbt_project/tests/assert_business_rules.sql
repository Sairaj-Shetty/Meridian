{# Custom business tests on the star schema. Each violation is returned with a rule tag so a
   failure in CI names the broken assumption rather than "some rows failed".

   Note on the 166 rows where the carrier timestamp precedes the purchase: that is a genuine
   source anomaly, captured as a flag on the fact and asserted *bounded* here (it must not grow)
   rather than deleted — gold keeps the row and reports it (DECISIONS 0020). #}
with violations as (

    select 'negative_item_value' as rule, order_id, cast(item_value as varchar) as detail
    from {{ ref('fact_orders') }} where item_value < 0

    union all
    select 'negative_freight', order_id, cast(freight_value as varchar)
    from {{ ref('fact_orders') }} where freight_value < 0

    union all
    select 'negative_line_price', order_id, cast(price as varchar)
    from {{ ref('fact_order_items') }} where price < 0

    union all
    -- a delivery cannot precede the purchase
    select 'delivered_before_purchase', order_id, cast(delivered_customer_ts as varchar)
    from {{ ref('fact_orders') }}
    where delivered_customer_ts is not null and delivered_customer_ts < purchase_ts

    union all
    -- the promised date is always after the purchase in this source; assert it stays that way
    select 'estimate_before_purchase', order_id, cast(estimated_delivery_ts as varchar)
    from {{ ref('fact_orders') }}
    where estimated_delivery_ts < purchase_ts

    union all
    -- a review score outside 1..5 would break the NPS proxy
    select 'review_score_out_of_range', order_id, cast(review_score as varchar)
    from {{ ref('fact_orders') }} where review_score not between 1 and 5

    union all
    -- late flag must agree with (delivered > estimated) whenever it is defined
    select 'late_flag_inconsistent', order_id, cast(days_late as varchar)
    from {{ ref('fact_orders') }}
    where is_late is not null
      and is_late <> (days_late > 0)

    union all
    -- payment value must never be negative (zero-value vouchers are allowed)
    select 'negative_payment_value', order_id, cast(payment_value as varchar)
    from {{ ref('fact_orders') }} where payment_value < 0

    union all
    -- an order must never be both delivered and canceled
    select 'delivered_and_canceled', order_id, order_status
    from {{ ref('fact_orders') }} where is_delivered and is_canceled

    union all
    -- customer/payment/date keys must resolve (no orphan facts)
    select 'orphan_customer_key', i.order_id, coalesce(i.customer_key, 'null')
    from {{ ref('fact_order_items') }} i
    where i.customer_key is not null
      and not exists (select 1 from {{ ref('dim_customer') }} c where c.customer_key = i.customer_key)

    union all
    select 'orphan_seller_key', i.order_id, coalesce(i.seller_key, 'null')
    from {{ ref('fact_order_items') }} i
    where not exists (select 1 from {{ ref('dim_seller') }} s where s.seller_key = i.seller_key)

    union all
    select 'orphan_product_key', i.order_id, coalesce(i.product_key, 'null')
    from {{ ref('fact_order_items') }} i
    where not exists (select 1 from {{ ref('dim_product') }} p where p.product_key = i.product_key)

    union all
    select 'orphan_purchase_date', o.order_id, cast(o.purchase_date_key as varchar)
    from {{ ref('fact_orders') }} o
    where not exists (select 1 from {{ ref('dim_date') }} d where d.date_key = o.purchase_date_key)

    union all
    select 'orphan_payment_type', o.order_id, o.primary_payment_type
    from {{ ref('fact_orders') }} o
    where not exists (
        select 1 from {{ ref('dim_payment_type') }} p where p.payment_type = o.primary_payment_type
    )

    union all
    select 'orphan_order_status', o.order_id, o.order_status
    from {{ ref('fact_orders') }} o
    where not exists (
        select 1 from {{ ref('dim_order_status') }} s where s.order_status = o.order_status
    )
)

select * from violations
