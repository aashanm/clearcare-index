-- Hospital commercial rows paired with the insurer networks they can describe (D-024):
-- an HMO row with HMO networks, a PPO-family row with PPO/EPO/POS/OAP networks, and an
-- unspecified row ("All Commercial Plans", "Hmo/Ppo") with every network of its insurer.
select r.*, n.network_id,
    r.product_family = n.product_family as product_specific
from {{ ref('stg_hospital_rates') }} r
join {{ ref('stg_networks') }} n on n.insurer_id = r.insurer_id
where r.insurer_id is not null and r.line_of_business = 'commercial'
  and (r.product_family = 'unspecified' or n.product_family = 'any'
       or r.product_family = n.product_family)
