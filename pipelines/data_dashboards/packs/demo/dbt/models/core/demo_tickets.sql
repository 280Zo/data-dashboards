-- One row per demo ticket with where it stands now: its team, when it was first answered, and
-- when it was resolved for good (a reopened ticket counts as open until it's resolved again).
with tickets as (
    select distinct on (ticket_id) *
    from {{ ref('stg_demo__tickets') }}
    order by ticket_id, observed_at desc
),

teams as (
    select distinct on (team_id) team_id, team_name, target_hours
    from {{ ref('stg_demo__teams') }}
    order by team_id, observed_at desc
),

events as (
    select
        ticket_id,
        min(event_at) filter (where kind = 'first_response')    as first_response_at,
        max(event_at) filter (where kind = 'resolved')          as last_resolved_at,
        max(event_at) filter (where kind = 'reopened')          as last_reopened_at,
        bool_or(kind = 'reopened')                              as was_reopened
    from {{ ref('stg_demo__ticket_events') }}
    group by ticket_id
)

select
    t.ticket_id,
    t.opened_at,
    t.team_id,
    tm.team_name,
    tm.target_hours,
    t.priority,
    t.channel,
    t.category,
    e.first_response_at,
    case when e.last_resolved_at is not null
              and (e.last_reopened_at is null or e.last_resolved_at > e.last_reopened_at)
         then e.last_resolved_at end                            as resolved_at,
    coalesce(e.was_reopened, false)                             as was_reopened
from tickets t
left join teams tm on tm.team_id = t.team_id
left join events e on e.ticket_id = t.ticket_id
