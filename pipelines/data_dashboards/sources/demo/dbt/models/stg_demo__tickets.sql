-- One row per demo ticket: what's fixed when it's opened (its lifecycle is in the events).
select
    content_hash,
    natural_id                                  as ticket_id,
    first_fetched_at                            as observed_at,
    (payload ->> 'opened_at')::timestamptz      as opened_at,
    payload ->> 'team_id'                       as team_id,
    payload ->> 'priority'                      as priority,
    payload ->> 'channel'                       as channel,
    payload ->> 'category'                      as category,
    payload ->> 'customer'                      as customer
from {{ source('raw_demo', 'tickets') }}
