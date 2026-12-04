-- One row per hospital x network x code x rate class seen on either side.
--
-- Matched values (D-023): a hospital lists one rate per plan and an insurer file one per
-- provider group, and public data does not say which hospital plan is which network. The
-- compared pair (h_value, t_value) is therefore the closest pair of distinct rates, one
-- from each side (smallest relative difference): "does the hospital publish this network's
-- rate under some plan?". Each side's median, min and max are published for context.
--
-- band (dollar classes, both sides present): exact (|diff| <= $exact), near (ratio in the
-- near band), divergent (ratio outside the divergent band), else apart.
with h as (select * from {{ ref('int_hospital_keys') }}),
t as (select * from {{ ref('int_tic_keys') }}),
hv as (select * from {{ ref('int_hospital_values') }}),
tv as (select * from {{ ref('int_tic_values') }}),
hk as (
    select ccn, insurer_id, network_id, code_type, code, rate_class from h
),
tk as (
    select ccn, insurer_id, network_id, code_type, code, rate_class from t
),
k as (select * from hk union select * from tk),
best as (
    select tv.ccn, tv.network_id, tv.code_type, tv.code, tv.rate_class,
        -- smallest relative difference among compatible rows (D-024); on a tie, a
        -- product-specific hospital row, then by value, so the choice is deterministic
        arg_min(hv.product_specific, [coalesce(abs(hv.value - tv.value) / nullif(greatest(abs(hv.value), abs(tv.value)), 0), 0), (not hv.product_specific)::int, hv.value, tv.value]) as h_product_specific,
        arg_min(hv.value, [coalesce(abs(hv.value - tv.value) / nullif(greatest(abs(hv.value), abs(tv.value)), 0), 0), (not hv.product_specific)::int, hv.value, tv.value]) as h_value,
        arg_min(tv.value, [coalesce(abs(hv.value - tv.value) / nullif(greatest(abs(hv.value), abs(tv.value)), 0), 0), (not hv.product_specific)::int, hv.value, tv.value]) as t_value
    from tv
    join hv on hv.ccn = tv.ccn and hv.network_id = tv.network_id and hv.code_type = tv.code_type
        and hv.code = tv.code and hv.rate_class = tv.rate_class
    group by all
)
select
    k.*,
    b.h_value, b.t_value, b.h_product_specific,
    h.product_specific as h_any_product_specific,
    h.n_values as h_n_values, h.n_distinct as h_n_distinct, h.n_plans as h_n_plans,
    h.n_conflicting as h_n_conflicting,
    h.med_value as h_median, h.min_value as h_min, h.max_value as h_max,
    t.n_values as t_n_values, t.n_distinct as t_n_distinct,
    t.n_provider_groups as t_n_provider_groups, t.n_conflicting as t_n_conflicting,
    t.med_value as t_median, t.min_value as t_min, t.max_value as t_max,
    t.any_npi_match, t.max_group_hospitals as t_max_group_hospitals,
    k.rate_class in ('fee_schedule', 'case_rate', 'per_diem') as dollar_class,
    b.h_value / nullif(b.t_value, 0) as ratio,
    h.med_value / nullif(t.med_value, 0) as ratio_of_medians,
    case
        when b.h_value is null or b.t_value is null
             or k.rate_class not in ('fee_schedule', 'case_rate', 'per_diem') then null
        when abs(b.h_value - b.t_value) <= {{ var('exact_abs_usd') }} then 'exact'
        when b.h_value / nullif(b.t_value, 0) between {{ var('near_lo') }} and {{ var('near_hi') }} then 'near'
        when b.h_value / nullif(b.t_value, 0) < {{ var('div_lo') }}
             or b.h_value / nullif(b.t_value, 0) > {{ var('div_hi') }} then 'divergent'
        else 'apart'
    end as band
from k
left join h on h.ccn = k.ccn and h.network_id = k.network_id and h.code_type = k.code_type
    and h.code = k.code and h.rate_class = k.rate_class
left join t on t.ccn = k.ccn and t.network_id = k.network_id and t.code_type = k.code_type
    and t.code = k.code and t.rate_class = k.rate_class
left join best b on b.ccn = k.ccn and b.network_id = k.network_id and b.code_type = k.code_type
    and b.code = k.code and b.rate_class = k.rate_class
