{# Governance test: every gold table must carry a catalogue comment that states its GRAIN.
   `dbt docs` and the Phase-5 governance page both read these comments, so an undocumented
   grain is a documentation bug that CI catches.

   DuckDB exposes comments through `duckdb_tables()` (obj_description needs an OID). #}
with gold_tables as (
    select
        schema_name,
        table_name,
        coalesce(comment, '') as comment
    from duckdb_tables()
    where schema_name = 'main_gold'
)

select schema_name, table_name, comment
from gold_tables
where comment = ''
   or not contains(lower(comment), 'grain')
