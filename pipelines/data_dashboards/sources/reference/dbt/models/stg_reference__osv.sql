-- One row per OSV advisory whose id or an alias is in our data (a shortened record; OSV data
-- is licensed per source). An advisory listed in several ecosystems is read from each one,
-- and copies read at different times can differ, so raw can hold versions under several
-- ecosystems: this keeps the one with the latest modified time (then the latest stored).
-- ecosystem is the ecosystem file that version was read from. Withdrawn advisories are kept.
with versions as (
    select
        content_hash,
        natural_id                                      as osv_id,
        scope_id                                        as ecosystem,
        first_fetched_at                                as observed_at,
        {{ jsonb_text_list("payload -> 'aliases'") }}   as aliases,
        (payload ->> 'modified')::timestamptz           as modified_at,
        (payload ->> 'published')::timestamptz          as published_at,
        (payload ->> 'withdrawn')::timestamptz          as withdrawn_at,
        payload ->> 'withdrawn' is not null             as is_withdrawn,
        payload ->> 'summary'                           as summary,
        payload -> 'severity'                           as severity,
        {{ jsonb_text_list("payload -> 'cwe_ids'") }}   as cwe_ids,
        (select string_agg(p ->> 'name', ',' order by o)
         from jsonb_array_elements(case when jsonb_typeof(payload -> 'packages') = 'array'
                                        then payload -> 'packages' else '[]'::jsonb end)
              with ordinality as t(p, o))               as package_names
    from {{ source('raw_reference', 'osv') }}
)

select distinct on (osv_id) *
from versions
order by osv_id, modified_at desc nulls last, observed_at desc, content_hash
