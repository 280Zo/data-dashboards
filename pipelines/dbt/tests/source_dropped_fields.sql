{{ config(severity='warn') }}

-- A dataset's latest attempt used a smaller query because its source rejected some of its
-- fields, or a shallower one: those fields aren't being collected. Shown in every dbt build
-- while it lasts; a collector may retry approved datasets once the reduction is a day old, up
-- to three times (standing_drop in last_error_class after that).
select source, dataset, last_error_class, last_attempt_at
from {{ ref('source_freshness') }}
where has_dropped_fields
