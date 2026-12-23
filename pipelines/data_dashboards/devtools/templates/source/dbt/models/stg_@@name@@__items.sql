-- One row per stored version of an item (add the fields fetch() returns).
select
    content_hash,
    natural_id                                  as item_id,
    first_fetched_at                            as observed_at,
    payload ->> 'name'                          as name,
    payload ->> 'status'                        as status
from {{ source('raw_@@name@@', 'items') }}
