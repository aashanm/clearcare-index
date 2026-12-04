-- Hospitals each network file lists in a provider group (M3), with or without panel rates.
select distinct insurer_id, network_id, ccn, match_basis
from {{ src('tic/tic_hospital_groups.parquet') }}
