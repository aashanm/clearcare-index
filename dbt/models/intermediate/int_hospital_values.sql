-- Distinct hospital rate values per hospital x insurer x code x rate class (for matching).
select distinct * from (
select ccn, insurer_id, code_type, code, rate_class,
    case when rate_class in ('fee_schedule', 'case_rate', 'per_diem') then dollar
         when rate_class = 'percent_of_charges' then pct end as value
from {{ ref('stg_hospital_rates') }}
where insurer_id is not null and line_of_business = 'commercial'
) where value is not null
