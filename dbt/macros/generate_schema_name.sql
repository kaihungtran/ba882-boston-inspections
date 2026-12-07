-- prod target: models go to the plain dataset (marts, intermediate, staging, seeds) shared by the team.
-- Any other target keeps dbt's default, <target dataset>_<schema>, e.g. dev_granthan_marts.
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if target.name == 'prod' and custom_schema_name is not none -%}
        {{ custom_schema_name | trim }}
    {%- else -%}
        {{ default__generate_schema_name(custom_schema_name, node) }}
    {%- endif -%}
{%- endmacro %}
