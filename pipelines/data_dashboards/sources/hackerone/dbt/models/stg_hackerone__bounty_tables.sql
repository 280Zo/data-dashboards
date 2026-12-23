-- The program's published bounty table, one row per table version x severity (floor and
-- ceiling). Only the default row (no name) is kept; a table without ranges gives one amount.
with versions as (
    select distinct on (scope_id, coalesce((payload #>> '{attributes,updated_at}')::timestamptz,
                                           first_fetched_at))
        scope_id,
        coalesce((payload #>> '{attributes,updated_at}')::timestamptz, first_fetched_at)
                                                                as valid_from,
        payload
    from {{ source('raw_hackerone', 'bounty_table') }}
    -- The same table version stored twice (an edit that kept updated_at): the later one wins.
    order by scope_id, coalesce((payload #>> '{attributes,updated_at}')::timestamptz,
                                first_fetched_at),
             first_fetched_at desc, content_hash desc
),

default_rows as (
    select v.scope_id, v.valid_from, r.value -> 'attributes' as row
    from versions v
    cross join lateral jsonb_array_elements(
        case when jsonb_typeof(v.payload #> '{relationships,bounty_table_rows,data}') = 'array'
             then v.payload #> '{relationships,bounty_table_rows,data}' else '[]'::jsonb end) r
    where r.value #>> '{attributes,name}' is null
)

select
    d.scope_id                                                  as program_handle,
    d.valid_from,
    s.severity,
    case when coalesce((d.row ->> 'use_range')::boolean, false)
         then (d.row ->> (s.severity || '_minimum'))::numeric
         else (d.row ->> s.severity)::numeric
    end                                                         as floor_amount,
    (d.row ->> s.severity)::numeric                             as ceiling_amount
from default_rows d
cross join (values ('low'), ('medium'), ('high'), ('critical')) s(severity)
where d.row ->> s.severity is not null
