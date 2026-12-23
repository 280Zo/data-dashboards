{#- The ci target (scripts/test-changed.sh) runs as ci_builder, which has no CREATE on the database:
    its ci_* schemas come from the superuser-owned, name-checking functions in ci_admin
    (data_dashboards/devtools/ci_role.sql). Every other target runs dbt-postgres's own macros,
    copied verbatim below (test_ci_target checks they match the installed version). -#}
{% macro postgres__create_schema(relation) -%}
  {%- if target.name == 'ci' -%}
    {%- call statement('create_schema') -%}
      select ci_admin.create_schema('{{ relation.without_identifier().schema }}')
    {%- endcall -%}
  {%- else -%}
  {% if relation.database -%}
    {{ adapter.verify_database(relation.database) }}
  {%- endif -%}
  {%- call statement('create_schema') -%}
    create schema if not exists {{ relation.without_identifier().include(database=False) }}
  {%- endcall -%}
  {%- endif -%}
{% endmacro %}

{% macro postgres__drop_schema(relation) -%}
  {%- if target.name == 'ci' -%}
    {%- call statement('drop_schema') -%}
      select ci_admin.drop_schema('{{ relation.without_identifier().schema }}')
    {%- endcall -%}
  {%- else -%}
  {% if relation.database -%}
    {{ adapter.verify_database(relation.database) }}
  {%- endif -%}
  {%- call statement('drop_schema') -%}
    drop schema if exists {{ relation.without_identifier().include(database=False) }} cascade
  {%- endcall -%}
  {%- endif -%}
{% endmacro %}
