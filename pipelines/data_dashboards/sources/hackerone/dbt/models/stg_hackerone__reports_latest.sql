-- Latest stored version of each HackerOne report, and whether it is open. Shared by
-- core.findings and core.finding_periods_hackerone (findings reads the last period, so the
-- periods can't read findings).
-- Only the columns used below, so report_text isn't carried through the sort.
with versions as (
    select
        content_hash, report_id, program_handle, observed_at, title, state, main_state,
        created_at, submitted_at, triaged_at, closed_at, disclosed_at, bounty_awarded_at,
        last_activity_at, severity, severity_score, weakness_external_id, cwe, weakness_name,
        asset_identifier, asset_type
    from {{ ref('stg_hackerone__reports') }}
),

-- Versions stored in the same run share observed_at; the one with the later activity wins.
latest as (
    select distinct on (report_id) *
    from versions
    order by report_id, {{ hackerone_version_order() }}
),

seen as (
    select report_id, min(observed_at) as first_seen_at, max(observed_at) as last_version_at
    from versions
    group by report_id
)

select
    md5('hackerone:' || l.report_id)    as finding_key,
    l.report_id                         as tool_finding_id,
    l.program_handle,
    l.title,
    l.state,
    l.main_state,
    l.severity,
    l.severity_score,
    l.weakness_external_id,
    l.cwe,
    l.weakness_name,
    l.asset_identifier,
    l.asset_type,
    l.created_at,
    l.submitted_at,
    l.triaged_at,
    l.closed_at,
    l.disclosed_at,
    l.bounty_awarded_at,
    l.last_activity_at,
    s.first_seen_at,
    s.last_version_at,
    -- * A draft (not yet submitted) is never open.
    -- * Retesting happens after a fix and is neutral: the report stays closed.
    -- * Otherwise HackerOne's main_state decides; the state list is a fallback for payloads
    --   that lack it, and an unknown status counts as open (never null).
    case
        when l.main_state = 'draft' then false
        when l.state = 'retesting' then false
        when l.main_state is not null then l.main_state = 'open'
        when l.state is null then true
        else l.state in ('new', 'pending-program-review', 'triaged', 'needs-more-info')
    end                                 as is_open
from latest l
join seen s using (report_id)
