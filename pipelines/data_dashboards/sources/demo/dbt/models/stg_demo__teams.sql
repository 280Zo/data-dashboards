-- One row per stored version of a demo team.
select
    content_hash,
    natural_id                                  as team_id,
    first_fetched_at                            as observed_at,
    payload ->> 'name'                          as team_name,
    (payload ->> 'target_hours')::int           as target_hours
from {{ source('raw_demo', 'teams') }}
