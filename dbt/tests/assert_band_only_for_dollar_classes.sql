select * from {{ ref('mart_key_comparison') }}
where band is not null and (not dollar_class or h_value is null or t_value is null)
