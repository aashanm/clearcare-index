-- Hospital MRF rows (M2). Rate class per D-023: a DRG dollar amount is a per-case payment
-- whether the hospital labels it "fee schedule" or "case rate"; a CPT one is a fee.
select
    ccn,
    insurer_id,
    line_of_business,
    code_type,
    code,
    setting,
    payer_name,
    plan_name,
    modifiers,
    case
        when rate_type in ('fee_schedule', 'case_rate') and code_type = 'MS-DRG' then 'case_rate'
        when rate_type in ('fee_schedule', 'case_rate') then 'fee_schedule'
        else rate_type
    end as rate_class,
    negotiated_dollar as dollar,
    negotiated_percentage as pct,
    mrf_url as source_url,
    source_sha256
from {{ src('hospitals/fct_hospital_rates.parquet') }}
where code is not null
