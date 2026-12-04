-- Selected networks (config/insurers.yaml) with the product family used to pair them with
-- hospital rows (D-024): HMO networks with HMO rows, PPO/EPO/POS/OAP with PPO-family rows.
select *,
    case when product = 'hmo' then 'hmo'
         when product in ('ppo', 'epo', 'pos', 'oap') then 'ppo'
         else 'any' end as product_family
from {{ src('marts/_networks.parquet') }}
