-- Bank statement CSV: local time, ';' delimiter, decimal comma, reference embedded in free text.
with source as (

    select *
    from read_csv(
        {{ raw_path('bank_statement.csv') }},
        delim = ';',
        header = true,
        decimal_separator = ',',
        columns = {
            'Fecha': 'VARCHAR',
            'Concepto': 'VARCHAR',
            'Importe': 'DECIMAL(14, 2)',
            'Nro. Comprobante': 'VARCHAR'
        }
    )

),

parsed as (

    select
        "Nro. Comprobante"                                               as bank_line_id,
        strptime("Fecha", '%d/%m/%Y %H:%M:%S')
            - to_hours({{ var('bank_utc_offset_hours') }})               as booked_at_utc,
        trim("Concepto")                                                 as description,
        "Importe"                                                        as amount,
        nullif(regexp_extract("Concepto", '\b(ch|re|cb)_[0-9a-f]+\b'), '') as reference_token
    from source

)

select
    *,
    case
        when reference_token is null then 'none'
        when length(reference_token) = 27 then 'full'   -- prefix (3) + 24 hex chars
        else 'partial'
    end                                                  as reference_quality,
    description ilike '%PAGOFLUX%'                       as is_gateway_movement
from parsed
