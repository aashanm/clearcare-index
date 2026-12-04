select code_type, code, "group" as code_group, benchmark from {{ src('marts/_panel.parquet') }}
