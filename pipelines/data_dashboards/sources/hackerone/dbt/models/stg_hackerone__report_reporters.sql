-- The reporter's username per report, from its latest stored version. People data: only
-- core.h1_reports reads it, and marts only count it.
select distinct on (natural_id)
    natural_id                                                  as report_id,
    payload #>> '{relationships,reporter,data,attributes,username}' as reporter_username
from {{ source('raw_hackerone', 'reports') }}
-- The order of macro hackerone_version_order: same run, the later activity wins.
order by natural_id, first_fetched_at desc,
         (payload #>> '{attributes,last_activity_at}')::timestamptz desc nulls last,
         content_hash desc
