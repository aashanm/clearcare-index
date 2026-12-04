-- How many of our hospitals each provider group of a network file covers. A rate attached
-- to a group covering many hospitals is one blanket rate, not a hospital-specific one (F-027).
select file_url, provider_group_id, count(distinct ccn) as group_hospitals
from {{ src('tic/tic_hospital_groups.parquet') }}
group by all
