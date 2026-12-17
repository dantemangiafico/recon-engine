-- One row per succeeded gateway event with its invoice and bank counterpart and a settlement status.
{% set tol = var('amount_tolerance_usd') %}

with events as (

    select * from {{ ref('int_gateway__events_enriched') }}

),

statement as (

    select max(booked_at_utc) as statement_cutoff_utc
    from {{ ref('stg_bank__statement_lines') }}

),

invoice_matches as (

    select * from {{ ref('int_charges__invoice_matches') }}

),

bank_matches as (

    select * from {{ ref('int_gateway__bank_matches') }}

)

select
    e.gateway_event_id,
    e.event_type,
    e.created_at_utc,
    e.customer_id,
    e.currency,
    e.amount,
    e.fee,
    e.expected_fee,
    e.fee_variance,
    e.fee_tier,
    e.net_amount,
    e.source_charge_id,
    e.days_since_source_charge,
    i.invoice_id,
    i.match_method                                         as invoice_match_method,
    i.charge_seq_for_invoice,
    i.first_charge_for_invoice,
    b.bank_line_id,
    b.match_method                                         as bank_match_method,
    b.bank_amount,
    b.amount_diff,
    b.booked_at_utc                                        as bank_booked_at_utc,
    b.settlement_lag_hours,
    s.statement_cutoff_utc,
    case
        when b.bank_line_id is null
         and e.created_at_utc > s.statement_cutoff_utc - to_hours({{ var('settlement_grace_hours') }})
            then 'in_transit'
        when b.bank_line_id is null              then 'not_settled'
        when abs(b.amount_diff) > {{ tol }}      then 'amount_mismatch'
        else 'settled'
    end                                                    as settlement_status
from events as e
cross join statement as s
left join invoice_matches as i using (gateway_event_id)
left join bank_matches as b using (gateway_event_id)
