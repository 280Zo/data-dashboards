{{ config(materialized='view') }}

-- A view so "minutes since" is computed when the dashboard asks, not when dbt last ran.
-- A failing source doesn't stop the refresh, so its failures show here. Introspection refused
-- on two or more attempts in a row (since the last success) also counts as failing: a one-off
-- refusal may be transient, a repeated one means the source isn't being collected. A dataset
-- turned off in settings (skipped / turned_off) starts its failure count again from zero. A
-- dataset whose latest attempt used a smaller query because the source rejected some fields
-- (fields_dropped:<n>) or a shallower query (depth_reduced:<d>) also counts as failing: those
-- fields aren't being collected. Drops the owner accepted (fields_dropped_accepted:<n>, a
-- source setting) are only has_accepted_drops, a warning.
with runs as (
    select * from {{ source('ops', 'collection_runs') }}
),

latest as (
    select distinct on (source, dataset)
        source, dataset, status as last_status, error_class as last_error_class,
        started_at as last_attempt_at
    from runs
    order by source, dataset, started_at desc
),

last_success as (
    select source, dataset, max(ended_at) as last_success_at
    from runs
    where status = 'success'
    group by source, dataset
),

last_turned_off as (
    select source, dataset, max(started_at) as turned_off_at
    from runs
    where status = 'skipped' and error_class = 'turned_off'
    group by source, dataset
),

counted as (
    select
        l.*,
        s.last_success_at,
        (select count(*) from runs r
         where r.source = l.source and r.dataset = l.dataset and r.status = 'failure'
           and r.started_at > greatest(coalesce(s.last_success_at, '-infinity'::timestamptz),
                                       coalesce(o.turned_off_at, '-infinity'::timestamptz)))
            as failures_since_success,
        (select count(*) from runs r
         where r.source = l.source and r.dataset = l.dataset
           and r.error_class = 'introspection_blocked'
           and r.started_at > coalesce(s.last_success_at, '-infinity'::timestamptz))
            as blocked_since_success
    from latest l
    left join last_success s using (source, dataset)
    left join last_turned_off o using (source, dataset)
)

select
    source,
    dataset,
    last_status,
    last_error_class,
    last_attempt_at,
    last_success_at,
    (extract(epoch from (now() - last_success_at)) / 60)::integer as minutes_since_success,
    last_status = 'failure'
        or (last_error_class = 'introspection_blocked' and blocked_since_success >= 2)
        or coalesce(last_error_class ~ '(^|;)(fields_dropped|depth_reduced):', false)
        as is_failing,
    failures_since_success,
    coalesce(last_error_class like '%record_cap_reached%', false) as is_capped,
    -- The latest attempt resumed from a cursor older than the source keeps the records: some
    -- are lost.
    coalesce(last_error_class like '%retention_gap%', false) as has_retention_gap,
    -- The latest attempt ran without fields the source rejected, or shallower (a collector retries
    -- approved datasets daily, up to three times; standing_drop after that).
    coalesce(last_error_class ~ '(^|;)(fields_dropped|depth_reduced):', false)
        as has_dropped_fields,
    -- ... or without fields the owner accepted losing: a warning, not a failure.
    coalesce(last_error_class ~ '(^|;)fields_dropped_accepted:', false) as has_accepted_drops
from counted
