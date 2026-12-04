-- Hospital side, one row per hospital x insurer x code x rate class (commercial rows of
-- the five insurers; M2 payer rules D-019). value = dollars for dollar classes, percent for
-- percent of charges, null for algorithms.
--
-- A hospital lists one rate per plan, so several distinct rates under one insurer are
-- normal. A conflict (D-023) is two different rates for the same plan, code, rate class,
-- setting and modifiers: the file cannot be read as one price.
with r as (
    select *,
        case when rate_class in ('fee_schedule', 'case_rate', 'per_diem') then dollar
             when rate_class = 'percent_of_charges' then pct end as value
    from {{ ref('stg_hospital_rates') }}
    where insurer_id is not null and line_of_business = 'commercial'
),
sub as (
    select ccn, insurer_id, code_type, code, rate_class,
        count(distinct round(value / {{ var('distinct_tol') }})) as n_distinct
    from r
    group by ccn, insurer_id, code_type, code, rate_class,
        payer_name, plan_name, setting, modifiers
),
c as (
    select ccn, insurer_id, code_type, code, rate_class,
        count(*) filter (where n_distinct > 1) as n_conflicting_plans
    from sub group by all
)
select
    ccn, insurer_id, code_type, code, rate_class,
    count(*) as n_rows,
    count(value) as n_values,
    count(distinct round(value / {{ var('distinct_tol') }})) as n_distinct,
    count(distinct coalesce(plan_name, '') || '|' || coalesce(payer_name, '')) as n_plans,
    median(value) as med_value,
    min(value) as min_value,
    max(value) as max_value,
    any_value(c.n_conflicting_plans) as n_conflicting
from r
left join c using (ccn, insurer_id, code_type, code, rate_class)
group by all
