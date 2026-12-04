select ccn, network_id, code_type, code, rate_class, count(*)
from {{ ref('mart_key_comparison') }} group by all having count(*) > 1
