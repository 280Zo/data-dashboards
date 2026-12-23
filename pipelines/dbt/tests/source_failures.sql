{{ config(severity='warn') }}

-- A source failure is recorded instead of failing the refresh (so the other source's models
-- still rebuild). This warning makes it show in every dbt build until the source recovers.
select source, dataset, last_error_class, last_attempt_at, failures_since_success
from {{ ref('source_freshness') }}
where is_failing
