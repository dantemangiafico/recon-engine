-- Charge -> invoice matching, in cascade:
--   1. exact_id                  metadata.invoice_id points to an existing invoice
--   2. fuzzy_customer_amount     same customer, same amount, charge within the invoice window
-- Exact matches may hit the same invoice more than once: that is how duplicates surface.
with charges as (

    select gateway_event_id, customer_id, metadata_invoice_id, amount, created_at_utc
    from {{ ref('int_gateway__events_enriched') }}
    where event_type = 'charge'

),

invoices as (

    select * from {{ ref('stg_billing__invoices') }}

),

exact_matches as (

    select c.gateway_event_id, i.invoice_id
    from charges as c
    inner join invoices as i
        on c.metadata_invoice_id = i.invoice_id

),

fuzzy_candidates as (

    select
        c.gateway_event_id,
        i.invoice_id,
        abs(epoch(c.created_at_utc) - epoch(i.issued_at_utc)) as distance_s
    from charges as c
    inner join invoices as i
        on c.customer_id = i.customer_id
        and abs(c.amount - i.amount) <= {{ var('amount_tolerance_usd') }}
        and c.created_at_utc between i.issued_at_utc - interval 1 day
                                 and i.issued_at_utc + to_days({{ var('invoice_window_days') }})
    where not exists (select 1 from exact_matches as m where m.gateway_event_id = c.gateway_event_id)
      and not exists (select 1 from exact_matches as m where m.invoice_id = i.invoice_id)

),

fuzzy_matches as (

    {{ mutual_best_match('fuzzy_candidates', 'gateway_event_id', 'invoice_id', 'distance_s') }}

),

matches as (

    select gateway_event_id, invoice_id, 'exact_id' as match_method from exact_matches
    union all
    select gateway_event_id, invoice_id, 'fuzzy_customer_amount' as match_method from fuzzy_matches

)

select
    c.gateway_event_id,
    m.invoice_id,
    coalesce(m.match_method, 'unmatched')                               as match_method,
    case when m.invoice_id is not null then
        row_number() over (
            partition by m.invoice_id order by c.created_at_utc, c.gateway_event_id
        )
    end                                                                 as charge_seq_for_invoice,
    case when m.invoice_id is not null then
        first_value(c.gateway_event_id) over (
            partition by m.invoice_id order by c.created_at_utc, c.gateway_event_id
        )
    end                                                                 as first_charge_for_invoice
from charges as c
left join matches as m
    using (gateway_event_id)
