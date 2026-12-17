select
    customer_id,
    legal_name,
    lower(email)                          as email,
    segment,
    country,
    {{ local_to_utc('created_at') }}      as created_at_utc
from {{ source('billing', 'customers') }}
