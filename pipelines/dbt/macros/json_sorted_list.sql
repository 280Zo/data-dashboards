{#- The text values of a JSON array, sorted and comma-separated; null when the array is empty or
    missing (or the value isn't an array). -#}
{% macro json_sorted_list(expr) -%}
(select string_agg(v, ',' order by v)
 from jsonb_array_elements_text(case when jsonb_typeof({{ expr }}) = 'array'
                                     then {{ expr }} else '[]'::jsonb end) v)
{%- endmacro %}
