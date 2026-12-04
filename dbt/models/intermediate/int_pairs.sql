-- Every hospital x selected network. Insurers without a verified TOC are not scored (F-022).
--
-- relationship (D-023): is there public evidence the hospital and network contract?
--   both / hospital_only / insurer_only: which side shows it (the hospital lists commercial
--     rates for the insurer; the network file lists the hospital in a provider group);
--   none: both files were read and neither shows it; the pair is not scored;
--   unknown: a file could not be read, so absence proves nothing; the pair is scored
--     (availability carries the failure).
with h as (select * from {{ ref('stg_hospitals') }}),
n as (select * from {{ ref('stg_networks') }}),
h_lists as (
    select distinct ccn, insurer_id from {{ ref('stg_hospital_rates') }}
    where insurer_id is not null and line_of_business = 'commercial'
),
t_lists as (select distinct ccn, network_id from {{ ref('stg_tic_hospital_groups') }})
select h.ccn, n.insurer_id, n.network_id, n.product, n.is_primary, n.files_ok, n.files_total,
    hl.ccn is not null as hospital_lists_insurer,
    tl.ccn is not null as insurer_lists_hospital,
    case
        when hl.ccn is not null and tl.ccn is not null then 'both'
        when hl.ccn is not null and n.files_ok > 0 then 'hospital_only'
        when tl.ccn is not null and coalesce(h.hospital_mrf_status = 'ok', false) then 'insurer_only'
        when coalesce(h.hospital_mrf_status = 'ok', false) and n.files_ok > 0 then 'none'
        else 'unknown'
    end as relationship
from h
cross join n
left join h_lists hl on hl.ccn = h.ccn and hl.insurer_id = n.insurer_id
left join t_lists tl on tl.ccn = h.ccn and tl.network_id = n.network_id
