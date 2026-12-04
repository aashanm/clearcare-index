-- One score row per hospital x selected network, no more, no fewer.
select 1
where (select count(*) from {{ ref('mart_pair_scores') }})
   != (select count(*) from {{ ref('stg_hospitals') }}) * (select count(*) from {{ ref('stg_networks') }})
