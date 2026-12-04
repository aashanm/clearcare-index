select
    d.ccn,
    d.hospital_name,
    d.city,
    d.hospital_type,
    a.availability_status as hospital_mrf_status,
    a.identity_check
from {{ src('reference/dim_hospital.parquet') }} d
left join {{ src('hospitals/hospital_availability.parquet') }} a using (ccn)
