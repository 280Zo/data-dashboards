-- One row per demo ticket event: opened, assigned, first_response, resolved, reopened.
select
    content_hash,
    natural_id                                  as event_id,
    first_fetched_at                            as observed_at,
    payload ->> 'ticket_id'                     as ticket_id,
    payload ->> 'kind'                          as kind,
    (payload ->> 'at')::timestamptz             as event_at,
    payload ->> 'agent'                         as agent
from {{ source('raw_demo', 'ticket_events') }}
