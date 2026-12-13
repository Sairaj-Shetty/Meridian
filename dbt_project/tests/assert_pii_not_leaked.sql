{# ------------------------------------------------------------------------------------------
   Governance test — PII policy (DECISIONS 0009).

   The 5-digit customer zip prefix is the only pseudo-identifier in this dataset. Policy: it may
   exist only in the staging views that read bronze and in `int_geolocation_by_zip`, which turns
   it into (state, region, centroid) and drops it. Silver entities and every gold relation must
   expose geography no finer than the state.

   Implemented as a *catalogue* assertion, so a new model that forgets the policy fails this test
   even before anyone looks at its rows. Safe aggregates (`geo_zip_known` boolean, `zip_prefixes`
   count) are explicitly not matched.
   ------------------------------------------------------------------------------------------ #}

with raw_identifier_columns as (
    select table_schema, table_name, column_name
    from information_schema.columns
    where table_schema in ('main_silver', 'main_gold')
      and column_name in (
          'customer_zip_code_prefix',
          'seller_zip_code_prefix',
          'geolocation_zip_code_prefix',
          'zip_code',
          'postal_code',
          'address',
          'customer_address'
      )
),

-- relations allowed to hold the prefix, with the reason they are exempt
allowed as (
    select 'main_silver' as table_schema, 'stg_customers' as table_name, 'customer_zip_code_prefix' as column_name
    union all select 'main_silver', 'stg_sellers', 'seller_zip_code_prefix'
    union all select 'main_silver', 'stg_geolocation', 'geolocation_zip_code_prefix'
    union all select 'main_silver', 'int_geolocation_by_zip', 'geolocation_zip_code_prefix'
),

-- any personal address attribute finer than the state
personal_address_columns as (
    select table_schema, table_name, column_name
    from information_schema.columns
    where table_schema in ('main_silver', 'main_gold')
      and column_name in ('customer_city', 'customer_neighbourhood', 'customer_street')
      -- staging is 1:1 over bronze and is never consumed by BI, ML or the GenAI layer
      and table_name not like 'stg_%'
),

violations as (
    select r.*, 'raw_zip_prefix_exposed' as rule
    from raw_identifier_columns r
    where not exists (
        select 1 from allowed a
        where a.table_schema = r.table_schema
          and a.table_name = r.table_name
          and a.column_name = r.column_name
    )

    union all

    select p.*, 'personal_address_exposed'
    from personal_address_columns p
)

select * from violations
