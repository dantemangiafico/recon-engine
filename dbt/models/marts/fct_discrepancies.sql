-- Deterministic leakage rules -> one prioritised review queue.
-- Every row carries its economic impact, a materiality flag and human-readable evidence,
-- so finance reviews the biggest money first and never drowns in noise.
{% set tol = var('amount_tolerance_usd') %}

with rec as (

    select * from {{ ref('fct_reconciliation') }}

),

duplicate_charge as (

    select
        'duplicate_charge'                                  as discrepancy_type,
        gateway_event_id,
        null::varchar                                       as bank_line_id,
        invoice_id,
        customer_id,
        created_at_utc                                      as occurred_at_utc,
        amount                                              as base_amount,
        amount                                              as impact_usd,
        'Invoice ' || invoice_id || ' already collected by ' || first_charge_for_invoice
                                                            as evidence
    from rec
    where event_type = 'charge' and charge_seq_for_invoice > 1

),

settlement_without_invoice as (

    select
        'settlement_without_invoice'                        as discrepancy_type,
        gateway_event_id,
        bank_line_id,
        invoice_id,
        customer_id,
        created_at_utc                                      as occurred_at_utc,
        amount                                              as base_amount,
        amount                                              as impact_usd,
        'No invoice for ' || customer_id || ' matching ' || amount || ' ' || currency
                                                            as evidence
    from rec
    where event_type = 'charge' and invoice_match_method = 'unmatched'

),

fee_overcharge as (

    select
        'fee_overcharge'                                    as discrepancy_type,
        gateway_event_id,
        bank_line_id,
        invoice_id,
        customer_id,
        created_at_utc                                      as occurred_at_utc,
        amount                                              as base_amount,
        fee_variance                                        as impact_usd,
        'Fee ' || fee || ' vs contract ' || expected_fee || ' (tier ' || fee_tier || ')'
                                                            as evidence
    from rec
    where event_type = 'charge' and fee_variance > {{ tol }}

),

missing_settlement as (

    select
        'missing_settlement'                                as discrepancy_type,
        gateway_event_id,
        bank_line_id,
        invoice_id,
        customer_id,
        created_at_utc                                      as occurred_at_utc,
        amount                                              as base_amount,
        net_amount                                          as impact_usd,
        'Net ' || net_amount || ' not in bank statement (cutoff '
            || strftime(statement_cutoff_utc, '%Y-%m-%d') || ')'
                                                            as evidence
    from rec
    where settlement_status = 'not_settled' and net_amount > 0

),

settlement_amount_mismatch as (

    select
        'settlement_amount_mismatch'                        as discrepancy_type,
        gateway_event_id,
        bank_line_id,
        invoice_id,
        customer_id,
        created_at_utc                                      as occurred_at_utc,
        amount                                              as base_amount,
        abs(amount_diff)                                    as impact_usd,
        'Bank ' || bank_amount || ' vs expected net ' || net_amount
                                                            as evidence
    from rec
    where settlement_status = 'amount_mismatch'

),

expired_chargeback as (

    select
        'expired_chargeback'                                as discrepancy_type,
        gateway_event_id,
        bank_line_id,
        invoice_id,
        customer_id,
        created_at_utc                                      as occurred_at_utc,
        amount                                              as base_amount,
        amount                                              as impact_usd,
        'Chargeback ' || days_since_source_charge || ' days after ' || source_charge_id
            || ' (window: {{ var("chargeback_window_days") }} days)'
                                                            as evidence
    from rec
    where event_type = 'chargeback'
      and days_since_source_charge > {{ var('chargeback_window_days') }}

),

unexplained_bank_movement as (

    select
        'unexplained_bank_movement'                         as discrepancy_type,
        null::varchar                                       as gateway_event_id,
        l.bank_line_id,
        null::varchar                                       as invoice_id,
        null::varchar                                       as customer_id,
        l.booked_at_utc                                     as occurred_at_utc,
        abs(l.amount)                                       as base_amount,
        abs(l.amount)                                       as impact_usd,
        'Gateway movement without counterpart: ' || l.description
                                                            as evidence
    from {{ ref('stg_bank__statement_lines') }} as l
    where l.is_gateway_movement
      and not exists (
          select 1 from {{ ref('int_gateway__bank_matches') }} as m
          where m.bank_line_id = l.bank_line_id
      )

),

unioned as (

    select * from duplicate_charge
    union all by name select * from settlement_without_invoice
    union all by name select * from fee_overcharge
    union all by name select * from missing_settlement
    union all by name select * from settlement_amount_mismatch
    union all by name select * from expired_chargeback
    union all by name select * from unexplained_bank_movement

),

scored as (

    select
        *,
        {{ is_material('impact_usd', 'base_amount') }}       as is_material
    from unioned

)

select
    md5(discrepancy_type || '|' || coalesce(gateway_event_id, bank_line_id))   as discrepancy_id,
    discrepancy_type,
    gateway_event_id,
    bank_line_id,
    invoice_id,
    customer_id,
    occurred_at_utc,
    cast(base_amount as decimal(14, 2))                                         as base_amount,
    cast(impact_usd as decimal(14, 2))                                          as impact_usd,
    round(impact_usd / nullif(base_amount, 0), 4)                              as impact_pct,
    is_material,
    row_number() over (
        order by is_material desc, impact_usd desc, discrepancy_type, gateway_event_id, bank_line_id
    )                                                                          as priority_rank,
    evidence
from scored
