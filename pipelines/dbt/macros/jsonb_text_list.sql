{#- A JSON array of strings as one comma-separated text, in array order; null when it is
    empty, missing or not an array. -#}
{% macro jsonb_text_list(expr) -%}
(select string_agg(v, ',' order by o)
 from jsonb_array_elements_text(case when jsonb_typeof({{ expr }}) = 'array'
                                     then {{ expr }} else '[]'::jsonb end)
      with ordinality as t(v, o))
{%- endmacro %}
