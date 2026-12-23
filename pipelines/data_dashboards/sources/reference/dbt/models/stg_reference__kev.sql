-- One row per stored version of a CISA Known Exploited Vulnerabilities entry. The catalog is
-- read in full, so an entry CISA removes shows as disappeared in observations.presence_events.
select
    content_hash,
    natural_id                                          as cve_id,
    first_fetched_at                                    as observed_at,
    payload ->> 'vendorProject'                         as vendor_project,
    payload ->> 'product'                               as product,
    payload ->> 'vulnerabilityName'                     as vulnerability_name,
    (payload ->> 'dateAdded')::date                     as date_added,
    (payload ->> 'dueDate')::date                       as due_date,
    payload ->> 'knownRansomwareCampaignUse'            as known_ransomware_campaign_use,
    payload ->> 'shortDescription'                      as short_description,
    payload ->> 'requiredAction'                        as required_action,
    payload ->> 'notes'                                 as notes,
    {{ jsonb_text_list("payload -> 'cwes'") }}          as cwe_ids
from {{ source('raw_reference', 'kev') }}
