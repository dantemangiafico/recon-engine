-- Internal billing system. Timestamps are stored as naive local time: normalise to UTC.
select
    invoice_id,
    customer_id,
    {{ local_to_utc('issued_at') }}      as issued_at_utc,
    due_date,
    amount,
    upper(currency)                      as currency,
    status
from {{ source('billing', 'invoices') }}
