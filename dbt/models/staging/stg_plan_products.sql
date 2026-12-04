-- Product family of each commercial payer/plan name (D-024), from config/payer_rules.yaml.
select insurer_id, payer_name, plan_name, product_family
from {{ src('marts/_plan_products.parquet') }}
