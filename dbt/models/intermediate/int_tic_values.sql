-- Distinct insurer rate values per hospital x network x code x rate class (for matching).
select distinct ccn, insurer_id, network_id, code_type, code, rate_class, negotiated_rate as value
from {{ ref('stg_tic_rates') }}
where negotiated_rate is not null
