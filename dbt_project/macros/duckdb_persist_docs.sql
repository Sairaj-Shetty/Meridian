{#
  dbt-duckdb 1.7 does not implement `alter_relation_comment`, but it does support
  `COMMENT ON`. Without this macro `+persist_docs` makes every gold model fail to build
  (discovered the first time gold was built — see DECISIONS 0021).

  The three macros dbt calls when persist_docs is enabled are implemented below. Comments are
  written to the DuckDB catalogue, which is exactly what `dbt docs generate` and the governance
  page read back.
#}

{% macro duckdb__alter_relation_comment(relation, comment) %}
    comment on {{ 'view' if relation.type == 'view' else 'table' }} {{ relation }} is
        {{ "'" ~ comment | replace("'", "''") ~ "'" }}
{% endmacro %}


{% macro duckdb__alter_column_comment(relation, column_dict) %}
    {% for column_name, column_comment in column_dict.items() %}
        {% if column_comment is not none %}
            comment on column {{ relation }}.{{ adapter.quote(column_name) }} is
                {{ "'" ~ column_comment | replace("'", "''") ~ "'" }};
        {% endif %}
    {% endfor %}
{% endmacro %}
