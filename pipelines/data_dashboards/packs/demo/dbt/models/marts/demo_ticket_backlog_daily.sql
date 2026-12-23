-- Per day and team: tickets opened, tickets resolved for good, and tickets open at the end of
-- the day. Days run from the first ticket to yesterday (UTC); the demo has nothing from today.
with t as (
    select
        team_name,
        (opened_at at time zone 'UTC')::date                    as opened_day,
        (resolved_at at time zone 'UTC')::date                  as resolved_day
    from {{ ref('demo_tickets') }}
),

days as (
    select generate_series(
        (select min(opened_day) from t),
        (now() at time zone 'UTC')::date - 1,
        interval '1 day')::date                                 as day
),

grid as (
    select d.day, tm.team_name
    from days d cross join (select distinct team_name from t) tm
),

opened as (
    select opened_day as day, team_name, count(*) as n from t group by 1, 2
),

resolved as (
    select resolved_day as day, team_name, count(*) as n from t
    where resolved_day is not null group by 1, 2
)

select
    g.day::timestamp                                            as day,
    g.team_name,
    coalesce(o.n, 0)                                            as opened,
    coalesce(r.n, 0)                                            as resolved,
    sum(coalesce(o.n, 0) - coalesce(r.n, 0))
        over (partition by g.team_name order by g.day)          as open_at_end
from grid g
left join opened o on o.day = g.day and o.team_name = g.team_name
left join resolved r on r.day = g.day and r.team_name = g.team_name
