-- Every component and the composite is a share in [0, 1].
select * from {{ ref('mart_pair_scores') }}
where not (
    {% for m in ['availability', 'completeness', 'overlap', 'concordance', 'plausibility',
                 'conflicts', 'ghost_rates', 'composite'] %}
    coalesce({{ m }} between 0 and 1, true){% if not loop.last %} and{% endif %}
    {% endfor %}
)
