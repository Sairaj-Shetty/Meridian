{{ config(materialized='view', tags=['silver', 'pii']) }}

{# ------------------------------------------------------------------------------------------
   Collapse the 1,000,163 geolocation rows into one trustworthy coordinate per zip prefix.

   Why this model exists:
   * the raw file has ~52 samples per prefix (max 1,146) — joining it directly would fan out
     every customer/order by ~50x;
   * 42 rows carry coordinates outside Brazil's bounding box and 8 prefixes carry more than one
     UF; those rows are excluded, not averaged, because a wrong coordinate is worse than none.

   The output is keyed on the zip prefix and is the ONLY model allowed to select it. Downstream
   models consume `dim_geography`, which drops the prefix (PII policy, DECISIONS 0009).
   ------------------------------------------------------------------------------------------ #}

with raw as (
    select * from {{ ref('stg_geolocation') }}
),

validated as (
    select
        geolocation_zip_code_prefix,
        geolocation_lat,
        geolocation_lng,
        geolocation_city,
        geolocation_state,
        -- Brazil's bounding box (mainland + coastal islands, generous margins)
        (geolocation_lat between -34.0 and 5.5
         and geolocation_lng between -74.0 and -34.0) as is_within_brazil_bbox
    from raw
    where geolocation_zip_code_prefix is not null
      and geolocation_lat is not null
      and geolocation_lng is not null
),

in_bbox as (
    select * from validated where is_within_brazil_bbox
),

{# A prefix that claims two UFs is ambiguous: keep only the modal UF, ties broken by the
   alphabetically-first UF so the result is deterministic across rebuilds. #}
state_modal as (
    select
        geolocation_zip_code_prefix,
        geolocation_state
    from (
        select
            geolocation_zip_code_prefix,
            geolocation_state,
            count(*) as n_rows,
            row_number() over (
                partition by geolocation_zip_code_prefix
                order by count(*) desc, geolocation_state asc
            ) as rn
        from in_bbox
        group by 1, 2
    )
    where rn = 1
),

aggregated as (
    select
        g.geolocation_zip_code_prefix,
        median(g.geolocation_lat) as latitude,
        median(g.geolocation_lng) as longitude,
        count(*)                  as sample_size,
        stddev_pop(g.geolocation_lat) as lat_stddev,
        stddev_pop(g.geolocation_lng) as lng_stddev,
        -- city spelling is inconsistent in the source; the modal (most frequent) spelling wins
        arg_max(g.geolocation_city, g.n_city) as city
    from (
        select
            g.*,
            count(*) over (partition by geolocation_zip_code_prefix, geolocation_city) as n_city
        from in_bbox g
    ) g
    group by 1
)

select
    a.geolocation_zip_code_prefix,
    a.city,
    s.geolocation_state as state,
    {{ meridian.state_to_region('s.geolocation_state') }} as region,
    round(a.latitude, 6)  as latitude,
    round(a.longitude, 6) as longitude,
    a.sample_size,
    round(a.lat_stddev, 5) as lat_stddev,
    round(a.lng_stddev, 5) as lng_stddev
from aggregated a
join state_modal s using (geolocation_zip_code_prefix)
