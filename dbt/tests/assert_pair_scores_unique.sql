select ccn, network_id, count(*) from {{ ref('mart_pair_scores') }} group by all having count(*) > 1
