-- One row per answered demo satisfaction survey (score 1 to 5).
select
    content_hash,
    natural_id                                  as survey_id,
    first_fetched_at                            as observed_at,
    payload ->> 'ticket_id'                     as ticket_id,
    (payload ->> 'answered_at')::timestamptz    as answered_at,
    (payload ->> 'score')::int                  as score
from {{ source('raw_demo', 'csat') }}
