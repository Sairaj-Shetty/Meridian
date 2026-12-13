{{ config(materialized='table', tags=['gold', 'dimension']) }}

{# ------------------------------------------------------------------------------------------
   Calendar spine for the whole fact range (2016-01-01 .. 2019-12-31 by default).

   `date_key` is an integer YYYYMMDD so facts join on a cheap, human-readable key. The two
   columns that matter for honest reporting:
     * `is_complete_month`  — false for 2016-09 (first data month, partial) and 2018-09/10 (the
       truncated tail). Month-over-month metrics must filter on it (DECISIONS 0018);
     * `month_index`        — dense month counter for trend maths, so gaps cannot skew slopes.
   ------------------------------------------------------------------------------------------ #}

{% set start_date = var('reporting_start', '2016-01-01') %}
{% set end_date = var('reporting_end', '2019-12-31') %}
{% set cutoff = var('data_cutoff_month', '2018-08') ~ '-01' %}
{# First month with data (2016-09): the first ~3 weeks are missing, so it is never trended. #}
{% set first_data_month = var('first_data_month', '2016-09') ~ '-01' %}

with spine as (
    select
        cast(d as date) as date_day
    from (
        select unnest(
            generate_series(
                cast('{{ start_date }}' as date),
                cast('{{ end_date }}' as date),
                interval 1 day
            )
        ) as d
    )
),

enriched as (
    select
        cast(strftime(date_day, '%Y%m%d') as integer) as date_key,
        date_day,
        date_trunc('day', date_day)   as day_start,
        date_trunc('week', date_day)  as week_start,
        date_trunc('month', date_day) as month_start,
        date_trunc('quarter', date_day) as quarter_start,
        date_trunc('year', date_day)  as year_start,
        extract(year from date_day)::int    as year,
        extract(quarter from date_day)::int as quarter,
        extract(month from date_day)::int   as month,
        extract(day from date_day)::int     as day_of_month,
        extract(dayofweek from date_day)::int as day_of_week,  -- 0=Sunday
        extract(dayofyear from date_day)::int as day_of_year,
        extract(week from date_day)::int    as iso_week,
        strftime(date_day, '%Y-%m') as year_month,
        case extract(month from date_day)
            when 1 then 'Jan' when 2 then 'Feb' when 3 then 'Mar' when 4 then 'Apr'
            when 5 then 'May' when 6 then 'Jun' when 7 then 'Jul' when 8 then 'Aug'
            when 9 then 'Sep' when 10 then 'Oct' when 11 then 'Nov' else 'Dec'
        end as month_name,
        (extract(dayofweek from date_day) in (0, 6)) as is_weekend
    from spine
)

select
    *,
    -- dense month counter relative to the spine start; gaps cannot distort trends
    (year - extract(year from cast('{{ start_date }}' as date))::int) * 12
      + (month - extract(month from cast('{{ start_date }}' as date))::int) + 1 as month_index,
    -- A month is comparable only if the dataset covers it end-to-end (DECISIONS 0018)
    (month_start >= date_trunc('month', cast('{{ first_data_month }}' as date))
     and month_start <= date_trunc('month', cast('{{ cutoff }}' as date))) as is_complete_month,
    -- Seasonality markers Brazil-specific enough to be worth a flag
    (month = 11 and day_of_month in (24, 25, 26, 27, 28, 29, 30)) as is_black_friday_window,
    (month = 12 and day_of_month >= 20) or (month = 1 and day_of_month <= 5) as is_holiday_window
from enriched
