{{ config(materialized='view') }}

-- ops.collection_runs as counts, for the dashboards' reader role (which can't read ops): per
-- source dataset, day (UTC, by start) and status, how many phases ran and what they did.
-- Counts, status codes, dates and names only: never error_class text, run ids or anything a
-- run recorded about what it read. abandoned_runs counts the rows the startup closed because
-- their process was gone (status failure). The allow-list test source_health_marts_allowed_columns
-- keeps the column list fixed.
select
    source,
    dataset,
    (started_at at time zone 'UTC')::date as run_date,
    status,
    count(*)::integer as runs,
    (count(*) filter (where error_class = 'abandoned'))::integer as abandoned_runs,
    sum(records_seen)::bigint as records_seen,
    sum(records_new)::bigint as records_new,
    sum(requests)::bigint as requests,
    sum(http_429)::bigint as http_429,
    sum(http_errors)::bigint as failed_requests
from {{ source('ops', 'collection_runs') }}
group by 1, 2, 3, 4
