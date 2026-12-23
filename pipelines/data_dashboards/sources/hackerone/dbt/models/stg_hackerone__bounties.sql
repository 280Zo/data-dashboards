-- One row per bounty award (activity-bounty-awarded), from the activity's latest stored version.
-- Amounts only: the award message (it names the reporter) and the actor are not read.
with awards as (
    select distinct on (natural_id)
        natural_id,
        scope_id,
        payload #>> '{attributes,report_id}'                    as report_id,
        (payload #>> '{attributes,created_at}')::timestamptz    as awarded_at,
        trim(payload #>> '{attributes,bounty_amount}')          as bounty_text,
        trim(payload #>> '{attributes,bonus_amount}')           as bonus_text
    from {{ source('raw_hackerone', 'activities') }}
    where payload ->> 'type' = 'activity-bounty-awarded'
    -- Versions stored in the same run share first_fetched_at; the later updated_at wins.
    order by natural_id, first_fetched_at desc,
             (payload #>> '{attributes,updated_at}')::timestamptz desc nulls last, content_hash desc
),

amounts as (
    select
        *,
        case when bounty_text ~ '^[0-9]+(\.[0-9]+)?$' then bounty_text::numeric(12, 2) end
                                                                as bounty_amount,
        case when bonus_text is null then 0::numeric(12, 2)
             when bonus_text ~ '^[0-9]+(\.[0-9]+)?$' then bonus_text::numeric(12, 2)
        end                                                     as bonus_amount
    from awards
)

select
    natural_id                                                  as activity_id,
    scope_id                                                    as program_handle,
    report_id,
    awarded_at,
    bounty_amount,
    bonus_amount,
    (bounty_amount + bonus_amount)::numeric(12, 2)              as total_amount
from amounts
