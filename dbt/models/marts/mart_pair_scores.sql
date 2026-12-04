-- Scorecard: one row per hospital x selected network (D-006 weights, D-023 definitions).
-- Every component is published; the composite is the weighted mean of the components that
-- could be computed (n_components says how many). Pairs with relationship 'none' are kept
-- for reference but get no composite (scored = false).
with p as (select * from {{ ref('int_pairs') }}),
hosp as (select * from {{ ref('stg_hospitals') }}),
k as (select * from {{ ref('mart_key_comparison') }}),
bench as (select * from {{ ref('stg_benchmarks') }}),
n_panel as (select count(*) as n from {{ ref('stg_panel') }}),
kk as (
    select k.*,
        k.h_median is not null as h_has, k.t_median is not null as t_has,
        b.benchmark_usd
    from k left join bench b using (ccn, code_type, code)
),
agg as (
    select ccn, network_id,
        count(distinct case when h_has and dollar_class then code end) as h_codes_dollar,
        count(distinct case when t_has and dollar_class then code end) as t_codes_dollar,
        count(*) filter (where h_has or t_has) as keys_either,
        count(*) filter (where h_has and t_has) as keys_both,
        count(*) filter (where band is not null) as keys_compared,
        count(*) filter (where band in ('exact', 'near')) as keys_concordant,
        count(*) filter (where band = 'divergent') as keys_divergent,
        count(*) filter (where coalesce(h_n_conflicting, 0) > 0 or coalesce(t_n_conflicting, 0) > 0) as keys_conflict,
        -- plausibility over per-case / per-service dollar medians with a benchmark
        count(*) filter (where rate_class in ('fee_schedule', 'case_rate') and benchmark_usd > 0 and h_has)
          + count(*) filter (where rate_class in ('fee_schedule', 'case_rate') and benchmark_usd > 0 and t_has) as vals_benchmarked,
        count(*) filter (where rate_class in ('fee_schedule', 'case_rate') and benchmark_usd > 0 and h_has
            and h_median / benchmark_usd * 100 between {{ var('plaus_lo') }} and {{ var('plaus_hi') }})
          + count(*) filter (where rate_class in ('fee_schedule', 'case_rate') and benchmark_usd > 0 and t_has
            and t_median / benchmark_usd * 100 between {{ var('plaus_lo') }} and {{ var('plaus_hi') }}) as vals_plausible,
        count(*) filter (where t_has and dollar_class) as t_keys_dollar
    from kk group by all
),
ghost as (
    select k.ccn, k.network_id, count(*) as t_keys_unlisted
    from kk k
    left join {{ ref('int_hospital_codes_listed') }} l using (ccn, code_type, code)
    where k.t_has and k.dollar_class and l.code is null
    group by all
),
c as (
    select
        p.ccn, p.insurer_id, p.network_id, p.product, p.is_primary,
        hosp.hospital_name, hosp.city, hosp.hospital_type, hosp.hospital_mrf_status,
        coalesce(hosp.hospital_mrf_status = 'ok', false)::int as hospital_file_ok,
        (p.files_ok = p.files_total and p.files_total > 0)::int as insurer_file_ok,
        p.files_ok > 0 as insurer_any_file_ok,
        p.relationship, p.hospital_lists_insurer, p.insurer_lists_hospital,
        coalesce(a.h_codes_dollar, 0) as h_codes_dollar,
        coalesce(a.t_codes_dollar, 0) as t_codes_dollar,
        coalesce(a.keys_either, 0) as keys_either,
        coalesce(a.keys_both, 0) as keys_both,
        coalesce(a.keys_compared, 0) as keys_compared,
        coalesce(a.keys_concordant, 0) as keys_concordant,
        coalesce(a.keys_divergent, 0) as keys_divergent,
        coalesce(a.keys_conflict, 0) as keys_conflict,
        coalesce(g.t_keys_unlisted, 0) as t_keys_unlisted,
        a.t_keys_dollar, a.vals_benchmarked, a.vals_plausible,
        coalesce(hosp.hospital_mrf_status = 'ok', false) and p.files_ok > 0 as both_read
    from p
    join hosp using (ccn)
    left join agg a using (ccn, network_id)
    left join ghost g using (ccn, network_id)
),
s as (
    select c.*,
        (hospital_file_ok + insurer_file_ok) / 2.0 as availability,
        (h_codes_dollar + t_codes_dollar) / (2.0 * (select n from n_panel)) as completeness,
        -- Cross-source components need both files read; a missing file is scored once,
        -- under availability (and as zero coverage under completeness), not again here.
        case when both_read and keys_either > 0 then keys_both / keys_either::double end as overlap,
        case when both_read and keys_compared > 0 then keys_concordant / keys_compared::double end as concordance,
        case when vals_benchmarked > 0 then vals_plausible / vals_benchmarked::double end as plausibility,
        case when keys_either > 0 then 1 - keys_conflict / keys_either::double end as conflicts,
        case when both_read and t_keys_dollar > 0 then 1 - t_keys_unlisted / t_keys_dollar::double end as ghost_rates
    from c
)
select s.*,
    relationship != 'none' as scored,
    {% set comps = ['availability', 'completeness', 'overlap', 'concordance', 'plausibility', 'conflicts', 'ghost_rates'] %}
    case when relationship != 'none' then (
      {% for m in comps %}coalesce({{ var('w_' ~ m) }} * {{ m }}, 0){% if not loop.last %} + {% endif %}{% endfor %}
    ) / nullif(
      {% for m in comps %}(case when {{ m }} is not null then {{ var('w_' ~ m) }} else 0 end){% if not loop.last %} + {% endif %}{% endfor %}
    , 0) end as composite,
    (
      {% for m in comps %}({{ m }} is not null)::int{% if not loop.last %} + {% endif %}{% endfor %}
    ) as n_components
from s
