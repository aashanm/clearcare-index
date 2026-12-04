-- Codes a hospital's MRF lists at all (any payer, any rate type): used for ghost rates.
select distinct ccn, code_type, code from {{ ref('stg_hospital_rates') }}
