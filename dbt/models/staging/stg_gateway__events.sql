-- Payment-gateway export (newline-delimited JSON). Amounts arrive in integer cents, times in UTC.
with source as (

    select *
    from read_json(
        {{ raw_path('gateway_events.jsonl') }},
        format = 'newline_delimited',
        columns = {
            'id': 'VARCHAR',
            'object': 'VARCHAR',
            'status': 'VARCHAR',
            'created': 'VARCHAR',
            'amount': 'BIGINT',
            'currency': 'VARCHAR',
            'fee': 'BIGINT',
            'net': 'BIGINT',
            'customer': 'STRUCT(id VARCHAR, email VARCHAR)',
            'metadata': 'STRUCT(invoice_id VARCHAR)',
            'source_charge': 'VARCHAR',
            'failure_code': 'VARCHAR',
            'livemode': 'BOOLEAN'
        }
    )

)

select
    id                                                   as gateway_event_id,
    object                                               as event_type,
    status,
    strptime(created, '%Y-%m-%dT%H:%M:%SZ')              as created_at_utc,
    upper(currency)                                      as currency,
    cast(amount / 100.0 as decimal(14, 2))               as amount,
    cast(fee / 100.0 as decimal(14, 2))                  as fee,
    cast(net / 100.0 as decimal(14, 2))                  as net_amount,
    customer.id                                          as customer_id,
    nullif(trim(metadata.invoice_id), '')                as invoice_id,
    source_charge                                        as source_charge_id,
    failure_code
from source
where livemode
