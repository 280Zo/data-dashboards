{{ config(severity='warn') }}

-- A dataset collected without fields the owner accepted losing (a source setting). Not a
-- failure, but shown in every dbt build so the acceptance isn't forgotten.
select source, dataset, last_error_class, last_attempt_at
from {{ ref('source_freshness') }}
where has_accepted_drops
