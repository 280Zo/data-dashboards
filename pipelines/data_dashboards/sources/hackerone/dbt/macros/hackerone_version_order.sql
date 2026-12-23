{#- The order of a HackerOne report's stored versions, latest first, as
    stg_hackerone__reports_latest picks it: versions stored in the same run share observed_at,
    so the later activity (then content hash) wins. -#}
{% macro hackerone_version_order() -%}
observed_at desc, last_activity_at desc nulls last, content_hash desc
{%- endmacro %}
