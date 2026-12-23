-- One row per stored version of a GitHub repository (the collector's field list). The id stays
-- through a rename or transfer; pushed_at moving is a new version, updated_at alone isn't.
select
    content_hash,
    natural_id::bigint                                          as repository_id,
    first_fetched_at                                            as observed_at,
    payload ->> 'name'                                          as name,
    payload ->> 'full_name'                                     as full_name,
    lower(payload ->> 'full_name')                              as repo_key,
    payload ->> 'default_branch'                                as default_branch,
    coalesce((payload ->> 'archived')::boolean, false)          as is_archived,
    coalesce((payload ->> 'disabled')::boolean, false)          as is_disabled,
    coalesce((payload ->> 'fork')::boolean, false)              as is_fork,
    payload ->> 'visibility'                                    as visibility,
    (payload ->> 'created_at')::timestamptz                     as created_at,
    (payload ->> 'pushed_at')::timestamptz                      as pushed_at,
    (payload ->> 'updated_at')::timestamptz                     as updated_at
from {{ source('raw_github', 'repositories') }}
