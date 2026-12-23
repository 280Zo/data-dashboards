-- One row per default-branch commit per repository (a commit never changes; a force push
-- leaves stored commits in place). Logins only: no message, names or email addresses.
select
    content_hash,
    (payload ->> 'repository_id')::bigint                       as repository_id,
    payload ->> 'sha'                                           as sha,
    first_fetched_at                                            as observed_at,
    (payload ->> 'author_date')::timestamptz                    as author_date,
    (payload ->> 'committer_date')::timestamptz                 as committer_date,
    payload ->> 'author_login'                                  as author_login,
    payload ->> 'committer_login'                               as committer_login,
    (payload ->> 'parent_count')::integer                       as parent_count,
    coalesce((payload ->> 'parent_count')::integer > 1, false)  as is_merge
from {{ source('raw_github', 'commits') }}
