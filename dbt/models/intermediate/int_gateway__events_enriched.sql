-- Succeeded gateway events with the contractual fee they should have been charged
-- and, for refunds / chargebacks, the age of the original charge.
with events as (

    select * from {{ ref('stg_gateway__events') }}
    where status = 'succeeded'

),

contracts as (

    select * from {{ ref('fee_contracts') }}

),

charges as (

    select gateway_event_id, created_at_utc
    from events
    where event_type = 'charge'

)

select
    e.gateway_event_id,
    e.event_type,
    e.created_at_utc,
    e.customer_id,
    e.invoice_id                                                        as metadata_invoice_id,
    e.source_charge_id,
    e.currency,
    e.amount,
    e.fee,
    e.net_amount,
    c.tier                                                              as fee_tier,
    case when e.event_type = 'charge'
        then round(e.amount * c.pct_fee + c.fixed_fee_usd, 2) end      as expected_fee,
    e.fee - expected_fee                                                as fee_variance,
    src.created_at_utc                                                  as source_charge_created_at_utc,
    round((epoch(e.created_at_utc) - epoch(src.created_at_utc)) / 86400.0, 2)
                                                                        as days_since_source_charge
from events as e
left join contracts as c
    on e.event_type = 'charge'
    and cast(e.created_at_utc as date) between c.valid_from and c.valid_to
left join charges as src
    on e.source_charge_id = src.gateway_event_id
