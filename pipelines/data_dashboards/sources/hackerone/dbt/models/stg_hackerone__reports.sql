-- One row per stored version of a report (a new version only when its content changed).
select
    content_hash,
    natural_id                                                          as report_id,
    scope_id                                                            as program_handle,
    first_fetched_at                                                    as observed_at,
    payload #>> '{attributes,title}'                                    as title,
    payload #>> '{attributes,state}'                                    as state,
    payload #>> '{attributes,main_state}'                               as main_state,
    (payload #>> '{attributes,created_at}')::timestamptz                as created_at,
    (payload #>> '{attributes,submitted_at}')::timestamptz              as submitted_at,
    (payload #>> '{attributes,triaged_at}')::timestamptz                as triaged_at,
    (payload #>> '{attributes,closed_at}')::timestamptz                 as closed_at,
    (payload #>> '{attributes,disclosed_at}')::timestamptz              as disclosed_at,
    (payload #>> '{attributes,bounty_awarded_at}')::timestamptz         as bounty_awarded_at,
    (payload #>> '{attributes,last_activity_at}')::timestamptz          as last_activity_at,
    payload #>> '{relationships,severity,data,attributes,rating}'       as severity,
    (payload #>> '{relationships,severity,data,attributes,score}')::numeric as severity_score,
    weakness_external_id,
    case when weakness_external_id like 'CWE-%' then weakness_external_id end as cwe,
    payload #>> '{relationships,weakness,data,attributes,name}'         as weakness_name,
    payload #>> '{relationships,structured_scope,data,attributes,asset_identifier}' as asset_identifier,
    lower(payload #>> '{relationships,structured_scope,data,attributes,asset_type}') as asset_type,
    -- The report's CVE ids, sorted and comma-separated; null when it names none.
    (select string_agg(upper(c), ',' order by upper(c))
     from jsonb_array_elements_text(case when jsonb_typeof(payload #> '{attributes,cve_ids}') = 'array'
                                         then payload #> '{attributes,cve_ids}' else '[]'::jsonb end) c)
                                                                        as cve_ids,
    -- The reporter's write-up (markdown). Data only: read by regex in
    -- stg_hackerone__report_signals, never sent anywhere.
    payload #>> '{attributes,vulnerability_information}'                as report_text
from {{ source('raw_hackerone', 'reports') }},
    -- Weakness IDs may be CWE, CAPEC or HackerOne-specific; only CWE-* fills `cwe`.
    lateral (select upper(payload #>> '{relationships,weakness,data,attributes,external_id}')
                 as weakness_external_id) w
