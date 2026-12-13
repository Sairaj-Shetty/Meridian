{{ config(materialized='table', tags=['gold', 'dimension']) }}

{# Small conformed dimension for payment analytics; unknown types fail the relationship test
   rather than silently becoming "other". #}
with observed as (
    select distinct primary_payment_type as payment_type
    from {{ ref('int_orders_enriched') }}
),

seeded as (
    select 'credit_card' as payment_type, 'Card instalments'  as payment_description, true  as is_instalment_capable
    union all select 'boleto',      'Bank slip (boleto)',     false
    union all select 'voucher',     'Store voucher',          false
    union all select 'debit_card',  'Debit card',             false
    union all select 'not_defined', 'Payment type not provided by source', false
    union all select 'no_payment',  'Order has no payment row', false
)

select
    md5(s.payment_type) as payment_type_key,
    s.payment_type,
    s.payment_description,
    s.is_instalment_capable
from seeded s
where s.payment_type in (select payment_type from observed)
order by s.payment_type
