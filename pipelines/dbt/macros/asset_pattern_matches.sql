{#- Whether a lower-cased host or asset identifier matches a lower-cased asset_map pattern: the
    same text, or for a "*.example.com" pattern any subdomain of example.com (not example.com
    itself, nor a look-alike such as badexample.com). No LIKE, so "_" and "%" are literal. -#}
{% macro asset_pattern_matches(value, pattern) -%}
({{ value }} = {{ pattern }}
 or (left({{ pattern }}, 2) = '*.'
     and length({{ value }}) > length({{ pattern }}) - 1
     and right({{ value }}, length({{ pattern }}) - 1) = substr({{ pattern }}, 2)))
{%- endmacro %}
