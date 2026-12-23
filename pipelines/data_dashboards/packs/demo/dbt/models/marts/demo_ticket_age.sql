-- Tickets open at the start of today (UTC), with their age and an age band.
with as_of as (
    select date_trunc('day', now() at time zone 'UTC') at time zone 'UTC' as at
)

select
    t.ticket_id,
    t.team_name,
    initcap(t.priority)                                         as priority,
    t.category,
    t.opened_at,
    round((extract(epoch from (a.at - t.opened_at)) / 86400)::numeric, 1) as age_days,
    case
        when a.at - t.opened_at < interval '1 day' then 'Under a day'
        when a.at - t.opened_at < interval '3 days' then 'One to three days'
        when a.at - t.opened_at < interval '7 days' then 'Three to seven days'
        else 'Over a week'
    end                                                         as age_band,
    case
        when a.at - t.opened_at < interval '1 day' then 1
        when a.at - t.opened_at < interval '3 days' then 2
        when a.at - t.opened_at < interval '7 days' then 3
        else 4
    end                                                         as age_order
from {{ ref('demo_tickets') }} t
cross join as_of a
where t.resolved_at is null
