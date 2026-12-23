{{ config(severity='warn') }}

-- A listing or pull that reached its source's record cap is incomplete (its cursor is kept and
-- nothing in it can be called gone). Shown in every dbt build while it lasts.
select source, dataset, last_error_class, last_attempt_at
from {{ ref('source_freshness') }}
where is_capped
