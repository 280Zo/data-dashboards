{#- Use the configured schema name as-is (marts, core, ...) instead of prefixing the target schema.
    The ci target (scripts/test-changed.sh) prefixes every schema with its own ci_<id> instead,
    and refuses any target schema that isn't one, so a CI build never writes production. -#}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if target.name == 'ci' -%}
        {%- if not target.schema -%}
            {{ exceptions.raise_compiler_error("The ci target needs DBT_CI_SCHEMA (a ci_<id> schema).") }}
        {%- endif -%}
        {%- if not modules.re.fullmatch('ci_[a-z0-9][a-z0-9_]{0,39}', target.schema) -%}
            {{ exceptions.raise_compiler_error("The ci target's schema must look like ci_<id> (lower case, digits, _), not " ~ target.schema) }}
        {%- endif -%}
        {%- if custom_schema_name is none -%}
            {{ target.schema }}
        {%- else -%}
            {{ target.schema }}_{{ custom_schema_name | trim }}
        {%- endif -%}
    {%- elif custom_schema_name is none -%}
        {{ target.schema }}
    {%- else -%}
        {{ custom_schema_name | trim }}
    {%- endif -%}
{%- endmacro %}
