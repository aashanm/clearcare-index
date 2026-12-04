-- Networks selected per insurer (D-021) and whether each file was read in full.
select * from {{ src('marts/_networks.parquet') }}
