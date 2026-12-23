-- One row per stored version of a CWE weakness or category. Parents and children of a
-- weakness follow the Research Concepts view (1000); a category's children are its members.
-- Lists are comma-separated CWE ids.
select
    content_hash,
    natural_id                                          as cwe_id,
    first_fetched_at                                    as observed_at,
    payload ->> 'kind'                                  as kind,
    payload ->> 'name'                                  as name,
    payload ->> 'abstraction'                           as abstraction,
    payload ->> 'status'                                as status,
    payload ->> 'description'                           as description,
    {{ jsonb_text_list("payload -> 'parent_ids'") }}    as parent_ids,
    {{ jsonb_text_list("payload -> 'child_ids'") }}     as child_ids
from {{ source('raw_reference', 'cwe') }}
