{# ---------------------------------------------------------------------------------------------
   Shared SQL helpers. Keeping casts and normalisation here means silver and gold cannot drift:
   every model trims, nullifies empty strings and casts timestamps through the same macros.
   --------------------------------------------------------------------------------------------- #}

{% macro clean_text(column_name) -%}
    nullif(trim(cast({{ column_name }} as varchar)), '')
{%- endmacro %}


{% macro clean_lower(column_name) -%}
    lower({{ meridian.clean_text(column_name) }})
{%- endmacro %}


{# Bronze keeps raw strings; empty string is the source's null. try_cast never raises. #}
{% macro to_ts(column_name) -%}
    try_cast({{ meridian.clean_text(column_name) }} as timestamp)
{%- endmacro %}


{% macro to_decimal(column_name, precision, scale) -%}
    cast(try_cast({{ meridian.clean_text(column_name) }} as decimal({{ precision }}, {{ scale }})) as decimal({{ precision }}, {{ scale }}))
{%- endmacro %}


{% macro to_int(column_name) -%}
    cast(try_cast({{ meridian.clean_text(column_name) }} as bigint) as bigint)
{%- endmacro %}


{# Brazilian state (UF) -> macro-region. Used for every geography rollup; see DECISIONS 0019. #}
{% macro state_to_region(state_column) -%}
    case upper({{ state_column }})
        when 'AC' then 'North'   when 'AP' then 'North'   when 'AM' then 'North'
        when 'PA' then 'North'   when 'RO' then 'North'   when 'RR' then 'North'
        when 'TO' then 'North'
        when 'AL' then 'Northeast' when 'BA' then 'Northeast' when 'CE' then 'Northeast'
        when 'MA' then 'Northeast' when 'PB' then 'Northeast' when 'PE' then 'Northeast'
        when 'PI' then 'Northeast' when 'RN' then 'Northeast' when 'SE' then 'Northeast'
        when 'DF' then 'Center-West' when 'GO' then 'Center-West' when 'MT' then 'Center-West'
        when 'MS' then 'Center-West'
        when 'ES' then 'Southeast' when 'MG' then 'Southeast' when 'RJ' then 'Southeast'
        when 'SP' then 'Southeast'
        when 'PR' then 'South'   when 'RS' then 'South'   when 'SC' then 'South'
        else 'Unknown'
    end
{%- endmacro %}


{# ---------------------------------------------------------------------------------------------
   PII policy (DECISIONS 0009): the raw 5-digit zip prefix stops at bronze. From silver onwards
   only these coarse geo attributes survive: state (UF), macro-region, and whether the zip
   prefix is known in the geolocation reference set (a benign "is this a real Brazilian
   prefix" boolean). The prefix itself is never selected.
   --------------------------------------------------------------------------------------------- #}
{% macro safe_ratio(numerator, denominator, scale=4) -%}
    case
        when {{ denominator }} is null or {{ denominator }} = 0 then null
        else round(cast({{ numerator }} as double) / cast({{ denominator }} as double), {{ scale }})
    end
{%- endmacro %}


{# First day of the calendar month a timestamp belongs to. #}
{% macro month_start(ts_column) -%}
    cast(date_trunc('month', {{ ts_column }}) as date)
{%- endmacro %}
