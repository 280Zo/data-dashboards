{{ config(materialized='view') }}

-- Per source: stretches with no run in which the source collected anything (at least one
-- dataset other than 'all' succeeded) for longer than the threshold. Unlike coverage_gaps
-- (refreshes), this shows a total outage of one source while refreshes keep succeeding.
-- Data that only exists "right now" in a tool cannot be recovered for these windows.
{% set gap_minutes = var('coverage_gap_minutes', 75) %}
{% set now_at = "'" ~ var('coverage_now') ~ "'::timestamptz" if var('coverage_now', none) else "now()" %}

with ok as (
    select source, run_id, min(started_at) as started_at, max(ended_at) as ended_at
    from {{ source('ops', 'collection_runs') }}
    where status = 'success' and dataset <> 'all' and ended_at is not null
    group by source, run_id
),

ordered as (
    select
        source,
        lag(ended_at) over (partition by source order by started_at) as gap_start,
        started_at as gap_end
    from ok
),

closed_gaps as (
    select source, gap_start, gap_end, false as is_ongoing
    from ordered
    where gap_start is not null
      and gap_end - gap_start > interval '{{ gap_minutes }} minutes'
),

ongoing_gap as (
    select source, max(ended_at) as gap_start, {{ now_at }} as gap_end, true as is_ongoing
    from ok
    group by source
    having {{ now_at }} - max(ended_at) > interval '{{ gap_minutes }} minutes'
)

select
    source,
    gap_start,
    gap_end,
    is_ongoing,
    (extract(epoch from (gap_end - gap_start)) / 3600)::numeric(10, 2) as gap_hours
from (
    select * from closed_gaps
    union all
    select * from ongoing_gap
) gaps
