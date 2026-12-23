-- Per week (Monday, UTC) and team: survey answers, the average score and the share satisfied
-- (4 or 5), plus how many tickets that week were resolved within their team's target.
with answers as (
    select
        date_trunc('week', c.answered_at at time zone 'UTC')::date as week_start,
        t.team_name,
        c.score
    from {{ ref('stg_demo__csat') }} c
    join {{ ref('demo_tickets') }} t on t.ticket_id = c.ticket_id
),

resolutions as (
    select
        date_trunc('week', resolved_at at time zone 'UTC')::date as week_start,
        team_name,
        count(*)                                                as resolved,
        count(*) filter (where resolved_at - opened_at
                         <= make_interval(hours => target_hours)) as within_target
    from {{ ref('demo_tickets') }}
    where resolved_at is not null
    group by 1, 2
),

weeks as (
    select week_start, team_name, count(*) as responses, avg(score) as avg_score,
           count(*) filter (where score >= 4) as satisfied
    from answers
    group by 1, 2
)

select
    coalesce(w.week_start, r.week_start)::timestamp             as week_start,
    coalesce(w.team_name, r.team_name)                          as team_name,
    coalesce(w.responses, 0)                                    as responses,
    round(w.avg_score::numeric, 2)                              as avg_score,
    coalesce(w.satisfied, 0)                                    as satisfied,
    coalesce(r.resolved, 0)                                     as resolved,
    coalesce(r.within_target, 0)                                as within_target,
    coalesce(w.week_start, r.week_start) + 7
        > (now() at time zone 'UTC')::date                      as is_partial_week
from weeks w
full join resolutions r on r.week_start = w.week_start and r.team_name = w.team_name
