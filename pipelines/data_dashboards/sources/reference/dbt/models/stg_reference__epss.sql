-- One row per stored EPSS version of a CVE in our data. A version is stored only when the
-- score or percentile moved by at least 0.001, or the model changed, so score_date is the day
-- of that change, not the latest daily file; the current score is the latest version.
select
    content_hash,
    natural_id                                          as cve_id,
    first_fetched_at                                    as observed_at,
    (payload ->> 'epss')::numeric                       as epss,
    (payload ->> 'percentile')::numeric                 as percentile,
    payload ->> 'model_version'                         as model_version,
    (payload ->> 'score_date')::timestamptz             as score_date
from {{ source('raw_reference', 'epss') }}
