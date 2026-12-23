{#- The statement timeout for `set local statement_timeout`, run by a project pre-hook inside
    every model's and seed's transaction: a statement that runs longer fails instead of hanging
    the refresh (refresh 8d0b00a1 ran 35+ minutes on 2026-12-04).
    A model's own meta.statement_timeout wins (set only on core.status_assertions, 60min: its
    build took 296 to 329 s on 2026-12-04, so 15 minutes isn't 10 times that); else the var
    dbt_statement_timeout, where empty means 15min, at least 10 times every other build (the
    next slowest, core.findings, took up to 75 s). A whole number with an optional unit (ms, s,
    min, h, d; none means milliseconds), above 0, so it can neither switch the guard off nor
    inject SQL; anything else stops the build. dbt runs no hooks for data tests, so the dbt
    step (dbt_models, dbt_session_timeout) also sets the var as a session statement_timeout on
    every dbt connection through PGOPTIONS (dbt-postgres has no profile `options`). A dbt run by
    hand gets it only with PGOPTIONS='-c statement_timeout=15min' in its environment. -#}
{% macro dbt_statement_timeout() -%}
{%- set override = (config.get('meta') or {}).get('statement_timeout') -%}
{%- if override is not none -%}
{%- set name = 'meta.statement_timeout (dbt_statement_timeout override)' -%}
{%- set raw = override | string | trim -%}
{%- else -%}
{%- set name = 'dbt_statement_timeout' -%}
{%- set raw = (var('dbt_statement_timeout', '15min') | string | trim) or '15min' -%}
{%- endif -%}
{%- if not modules.re.fullmatch('[1-9][0-9]*(ms|s|min|h|d)?', raw) -%}
{{- exceptions.raise_compiler_error(name ~ " must be a duration such as 15min, 90s or 2h (above 0), not '" ~ raw ~ "'") -}}
{%- endif -%}
{{- raw -}}
{%- endmacro %}
