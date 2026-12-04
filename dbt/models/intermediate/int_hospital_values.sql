-- Distinct hospital rate values per hospital x network x code x rate class (for matching).
-- product_specific: the value appears on a row naming the network's product family.
select ccn, insurer_id, network_id, code_type, code, rate_class, value,
    bool_or(product_specific) as product_specific
from (
    select *,
        case when rate_class in ('fee_schedule', 'case_rate', 'per_diem') then dollar
             when rate_class = 'percent_of_charges' then pct end as value
    from {{ ref('int_hospital_rates_by_network') }}
)
where value is not null
group by all
