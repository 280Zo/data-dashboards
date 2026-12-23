-- One row per stored version of an OWASP Top 10 2025 category and its mapped CWEs, read from
-- OWASP's Markdown pages. commit_sha is the commit the list was last read from when it
-- changed. For grouping only: CWE marks the OWASP views "prohibited" for mapping.
select
    content_hash,
    natural_id                                          as category_key,
    first_fetched_at                                    as observed_at,
    payload ->> 'category_id'                           as category_id,
    payload ->> 'edition'                               as edition,
    (payload ->> 'rank')::integer                       as rank,
    payload ->> 'title'                                 as title,
    {{ jsonb_text_list("payload -> 'cwe_ids'") }}       as cwe_ids,
    payload ->> 'source_url'                            as source_url,
    payload ->> 'commit_sha'                            as commit_sha
from {{ source('raw_reference', 'owasp') }}
