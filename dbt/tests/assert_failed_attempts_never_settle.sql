-- A declined card attempt must never be treated as collected money.
select e.gateway_event_id
from {{ ref('stg_gateway__events') }} as e
inner join {{ ref('fct_reconciliation') }} as r using (gateway_event_id)
where e.status = 'failed'
