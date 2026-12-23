{#- Fails on rows where the SQL expression isn't true (null counts as a failure). Can sit under
    a column, whose name dbt passes as column_name; the expression names it itself. -#}
{% test expression_is_true(model, expression, column_name=none) %}
select * from {{ model }} where not coalesce({{ expression }}, false)
{% endtest %}
