-- One row per hospital x network x code x rate class seen on either side.
-- Values are medians over a side's rows (a hospital lists one rate per plan; an insurer one
-- per provider group). band (dollar classes, both sides present): exact (|diff| <= $exact), near (ratio in the
-- near band), divergent (ratio outside the divergent band), else apart.
with h as (select * from {{ ref('int_hospital_keys') }}),
t as (select * from {{ ref('int_tic_keys') }}),
p as (select * from {{ ref('int_pairs') }}),
hk as (
    select p.ccn, p.insurer_id, p.network_id, h.code_type, h.code, h.rate_class
    from p join h on h.ccn = p.ccn and h.insurer_id = p.insurer_id
),
tk as (
    select ccn, insurer_id, network_id, code_type, code, rate_class from t
),
k as (select * from hk union select * from tk)
select
    k.*,
    h.n_values as h_n_values, h.n_distinct as h_n_distinct, h.n_plans as h_n_plans,
    h.n_conflicting as h_n_conflicting,
    h.med_value as h_value, h.min_value as h_min, h.max_value as h_max,
    t.n_values as t_n_values, t.n_distinct as t_n_distinct,
    t.n_provider_groups as t_n_provider_groups, t.n_conflicting as t_n_conflicting,
    t.med_value as t_value, t.min_value as t_min, t.max_value as t_max,
    t.any_npi_match,
    -- report-only: does any hospital rate fall inside the insurer's range (or vice versa)
    case when h.min_value is not null and t.min_value is not null
         then h.min_value <= t.max_value + {{ var('exact_abs_usd') }}
              and t.min_value <= h.max_value + {{ var('exact_abs_usd') }} end as ranges_overlap,
    k.rate_class in ('fee_schedule', 'case_rate', 'per_diem') as dollar_class,
    h.med_value / nullif(t.med_value, 0) as ratio,
    case
        when h.med_value is null or t.med_value is null
             or k.rate_class not in ('fee_schedule', 'case_rate', 'per_diem') then null
        when abs(h.med_value - t.med_value) <= {{ var('exact_abs_usd') }} then 'exact'
        when h.med_value / nullif(t.med_value, 0) between {{ var('near_lo') }} and {{ var('near_hi') }} then 'near'
        when h.med_value / nullif(t.med_value, 0) < {{ var('div_lo') }}
             or h.med_value / nullif(t.med_value, 0) > {{ var('div_hi') }} then 'divergent'
        else 'apart'
    end as band
from k
left join h on h.ccn = k.ccn and h.insurer_id = k.insurer_id and h.code_type = k.code_type
    and h.code = k.code and h.rate_class = k.rate_class
left join t on t.ccn = k.ccn and t.network_id = k.network_id and t.code_type = k.code_type
    and t.code = k.code and t.rate_class = k.rate_class
