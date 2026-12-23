-- marts.source_collection_daily and marts.source_api_changes_daily copy ops into marts, which
-- the dashboards' reader role reads, so they carry counts, status codes, dates and source and
-- dataset names only: never error text, a URL, an id or a payload.
-- 1. Each column list is exactly its allow-list: any extra or missing column fails, so a new
--    column needs a deliberate change here.
-- 2. Second check: no column name looks like one of those values.
-- A missing relation fails too (every allowed column is then missing).
{% set marts = {
    'source_collection_daily': [ref('source_collection_daily'), ['source', 'dataset', 'run_date', 'status', 'runs', 'abandoned_runs', 'records_seen', 'records_new', 'requests', 'http_429', 'failed_requests']],
    'source_api_changes_daily': [ref('source_api_changes_daily'), ['source', 'dataset', 'change_date', 'change_kind', 'changes']],
} %}
with actual as (
    {% for name, pair in marts.items() %}
    select '{{ name }}' as mart, column_name::text as column_name
    from information_schema.columns
    where table_schema = '{{ pair[0].schema }}' and table_name = '{{ pair[0].identifier }}'
    {% if not loop.last %}union all{% endif %}
    {% endfor %}
),

allowed as (
    {% for name, pair in marts.items() %}
    select '{{ name }}' as mart, unnest(array['{{ pair[1] | join("', '") }}']) as column_name
    {% if not loop.last %}union all{% endif %}
    {% endfor %}
)

select coalesce(a.mart, w.mart) as mart, coalesce(a.column_name, w.column_name) as column_name,
       case when w.column_name is null then 'not in the allow-list' else 'missing' end as problem
from actual a
full join allowed w on w.mart = a.mart and w.column_name = a.column_name
where a.column_name is null or w.column_name is null
union all
select mart, column_name, 'looks like error text, a URL, an id or a payload'
from actual
where column_name ~ '(error|message|url|host|payload|note|text|reason|detail|request_id|^id$|_id$|^change$)'
