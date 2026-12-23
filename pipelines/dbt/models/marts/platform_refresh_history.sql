{{ config(materialized='view') }}

select
    run_id,
    job_name,
    status,
    started_at,
    ended_at,
    extract(epoch from (ended_at - started_at))::numeric(12, 1) as duration_seconds
from {{ source('ops', 'refresh_runs') }}
