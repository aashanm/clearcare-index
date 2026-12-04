-- Insurer side, one row per hospital x network x code x rate class.
--
-- One network file can carry several rates for a hospital and code: per provider group
-- (TIN), modifier or place of service. A conflict (D-023) is two different rates for the
-- same provider group, modifier and service codes.
with r as (
    select t.*, g.group_hospitals
    from {{ ref('stg_tic_rates') }} t
    left join {{ ref('int_tic_group_sizes') }} g
        on g.file_url = t.source_url and g.provider_group_id = t.provider_group_id
),
sub as (
    select ccn, network_id, code_type, code, rate_class,
        count(distinct round(negotiated_rate / {{ var('distinct_tol') }})) as n_distinct
    from r
    group by ccn, network_id, code_type, code, rate_class,
        provider_group_id, tin_value, billing_code_modifier, service_code
),
c as (
    select ccn, network_id, code_type, code, rate_class,
        count(*) filter (where n_distinct > 1) as n_conflicting_groups
    from sub group by all
)
select
    ccn, insurer_id, network_id, code_type, code, rate_class,
    count(*) as n_rows,
    count(negotiated_rate) as n_values,
    count(distinct round(negotiated_rate / {{ var('distinct_tol') }})) as n_distinct,
    count(distinct provider_group_id) as n_provider_groups,
    median(negotiated_rate) as med_value,
    min(negotiated_rate) as min_value,
    max(negotiated_rate) as max_value,
    bool_or(match_basis = 'npi') as any_npi_match,
    max(group_hospitals) as max_group_hospitals,
    any_value(c.n_conflicting_groups) as n_conflicting
from r
left join c using (ccn, network_id, code_type, code, rate_class)
group by all
