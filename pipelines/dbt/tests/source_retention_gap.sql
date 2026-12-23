{{ config(severity='warn') }}

-- A dataset resumed from a cursor older than its source keeps the records (some sources keep
-- events only about 90 days), so records from the gap are lost for good. Shown in every dbt
-- build while it lasts.
select source, dataset, last_error_class, last_attempt_at
from {{ ref('source_freshness') }}
where has_retention_gap
