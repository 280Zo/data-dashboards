{{ config(materialized='view') }}

-- ops.schema_drift as counts, for the dashboards' reader role (which can't read ops): per
-- source dataset, day (UTC) and kind of change, how many changes were recorded. The change
-- itself (type and field names, the source's request ids, warning text) is never copied: change_kind
-- comes from a fixed vocabulary, anything else reads 'other'. The allow-list test
-- source_health_marts_allowed_columns keeps the column list fixed.
with kinds as (
    select
        source,
        dataset,
        (detected_at at time zone 'UTC')::date as change_date,
        case
            when change->>'change' in ('type_added', 'type_removed', 'field_added',
                                       'field_removed', 'field_type_changed')
                then change->>'change'
            when change->>'type' in ('api_warning', 'auto_reduced')
                then change->>'type'
            else 'other'
        end as change_kind
    from {{ source('ops', 'schema_drift') }}
)

select source, dataset, change_date, change_kind, count(*)::integer as changes
from kinds
group by 1, 2, 3, 4
