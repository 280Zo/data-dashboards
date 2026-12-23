{#- The elements of a JSON array, or none when the value is missing or not an array (for
    cross join lateral). -#}
{% macro json_array_items(expr) -%}
jsonb_array_elements(case when jsonb_typeof({{ expr }}) = 'array' then {{ expr }} else '[]'::jsonb end)
{%- endmacro %}
