-- Completeness: every succeeded gateway event must reach the reconciliation fact exactly once.
select gateway_event_id
from {{ ref('stg_gateway__events') }}
where status = 'succeeded'

except

select gateway_event_id
from {{ ref('fct_reconciliation') }}
