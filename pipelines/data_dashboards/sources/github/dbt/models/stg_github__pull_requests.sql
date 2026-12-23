-- One row per stored version of a GitHub pull request (the collector's field list: no title,
-- body or labels). updated_at alone changing isn't a new version.
select
    content_hash,
    natural_id::bigint                                          as pull_request_id,
    first_fetched_at                                            as observed_at,
    (payload ->> 'number')::integer                             as number,
    (payload ->> 'repository_id')::bigint                       as repository_id,
    payload ->> 'state'                                         as state,
    coalesce((payload ->> 'draft')::boolean, false)             as is_draft,
    (payload ->> 'merged_at') is not null                       as is_merged,
    (payload ->> 'created_at')::timestamptz                     as created_at,
    (payload ->> 'updated_at')::timestamptz                     as updated_at,
    (payload ->> 'closed_at')::timestamptz                      as closed_at,
    (payload ->> 'merged_at')::timestamptz                      as merged_at,
    payload ->> 'merge_commit_sha'                              as merge_commit_sha,
    payload ->> 'base_ref'                                      as base_ref,
    payload ->> 'head_ref'                                      as head_ref,
    payload ->> 'user_login'                                    as user_login,
    coalesce(payload ->> 'user_login' like '%[bot]', false)     as is_bot
from {{ source('raw_github', 'pull_requests') }}
