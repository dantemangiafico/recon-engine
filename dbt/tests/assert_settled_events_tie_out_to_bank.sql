-- Ledger tie-out: for everything marked "settled", gateway net and bank amounts must agree
-- within the rounding tolerance per line. Returns a row (= failure) if they do not.
with settled as (

    select net_amount, bank_amount
    from {{ ref('fct_reconciliation') }}
    where settlement_status = 'settled'

)

select
    sum(net_amount)   as gateway_net,
    sum(bank_amount)  as bank_total,
    count(*)          as lines
from settled
having abs(sum(net_amount) - sum(bank_amount)) > {{ var('amount_tolerance_usd') }} * count(*)
