-- One Medicare benchmark per hospital x code: the hospital's own IPPS average when
-- present, else California, else national (DRGs); OPPS / CLFS national for the rest.
with b as (select * from {{ src('reference/benchmarks.parquet') }})
select h.ccn, p.code_type, p.code,
    coalesce(prov.amount_usd, st.amount_usd, nat.amount_usd) as benchmark_usd,
    case when prov.amount_usd is not null then prov.benchmark_source
         when st.amount_usd is not null then 'ipps_state'
         else nat.benchmark_source end as benchmark_source
from {{ ref('stg_hospitals') }} h
cross join {{ ref('stg_panel') }} p
left join b prov on prov.code_type = p.code_type and prov.code = p.code
    and prov.geo_level = 'ccn' and prov.geo_code = h.ccn
left join b st on st.code_type = p.code_type and st.code = p.code
    and st.geo_level = 'state' and st.geo_code = 'CA'
left join b nat on nat.code_type = p.code_type and nat.code = p.code and nat.geo_level = 'national'
