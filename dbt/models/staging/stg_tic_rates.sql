-- Insurer in-network rows (M3), facility (institutional) rates only: hospital standard
-- charges are facility charges (D-023). TiC negotiated_type -> rate class per D-023.
select
    ccn,
    insurer_id,
    network_id,
    product,
    panel_code_type as code_type,
    panel_code as code,
    billing_class,
    setting,
    negotiated_type,
    match_basis,
    billing_code_modifier,
    service_code,
    provider_group_id,
    tin_value,
    case
        when negotiated_type = 'per diem' then 'per_diem'
        when negotiated_type = 'percentage' then 'percent_of_charges'
        when negotiated_type in ('negotiated', 'derived', 'fee schedule')
            then case when panel_code_type = 'MS-DRG' then 'case_rate' else 'fee_schedule' end
        else 'other'
    end as rate_class,
    negotiated_rate,
    file_url as source_url,
    source_sha256
from {{ src('tic/fct_tic_rates.parquet') }}
where billing_class in ('institutional', 'both')
