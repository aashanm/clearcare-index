{# Path to a Parquet file written by the Python stages for this run. #}
{% macro src(rel) -%}
read_parquet('{{ var("data_dir") }}/{{ var("month") }}/{{ rel }}')
{%- endmacro %}
