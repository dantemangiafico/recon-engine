-- Monthly leakage by discrepancy type: the view a controller brings to the month-end close.
select
    cast(date_trunc('month', occurred_at_utc) as date)          as month,
    discrepancy_type,
    count(*)                                                    as discrepancies,
    count(*) filter (where is_material)                         as material_discrepancies,
    sum(impact_usd)                                             as impact_usd,
    coalesce(sum(impact_usd) filter (where is_material), 0)     as material_impact_usd
from {{ ref('fct_discrepancies') }}
group by all
order by month, discrepancy_type
