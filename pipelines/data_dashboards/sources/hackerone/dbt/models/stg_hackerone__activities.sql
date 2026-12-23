-- Latest stored version of each activity.
select distinct on (natural_id)
    natural_id                                              as activity_id,
    scope_id                                                as program_handle,
    payload ->> 'type'                                      as activity_type,
    payload #>> '{attributes,report_id}'                    as report_id,
    (payload #>> '{attributes,created_at}')::timestamptz    as created_at,
    (payload #>> '{attributes,updated_at}')::timestamptz    as updated_at,
    (payload #>> '{attributes,internal}')::boolean          as internal,
    first_fetched_at                                        as observed_at
from {{ source('raw_hackerone', 'activities') }}
-- Versions stored in the same run share first_fetched_at; the later updated_at wins.
order by natural_id, first_fetched_at desc,
         (payload #>> '{attributes,updated_at}')::timestamptz desc nulls last, content_hash desc
