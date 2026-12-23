-- The weekly history the forecast asset fits (forecast_series.py): new tickets per week
-- (Monday, UTC), every week from the first whole one to the current one, 0 when none. The
-- current week is partial; the forecast never fits it.
with opened as (
    select date_trunc('week', opened_at at time zone 'UTC')::date as week_start, count(*) as n
    from {{ ref('demo_tickets') }}
    group by 1
),

weeks as (
    select generate_series(
        (select min(week_start) from opened) + 7,
        date_trunc('week', now() at time zone 'UTC')::date,
        interval '7 days')::date                                as week_start
)

select
    'demo_new_tickets'                                          as series_id,
    w.week_start                                                as period_start,
    coalesce(o.n, 0)::int                                       as value,
    null::int                                                   as trials,
    w.week_start + 7 > (now() at time zone 'UTC')::date         as is_partial
from weeks w
left join opened o on o.week_start = w.week_start
