-- Gateway event -> bank line matching, in cascade. Each pass only sees what earlier passes left.
--   1. exact_reference     full gateway id found in the bank concept
--   2. partial_reference   truncated id + amount (± tolerance) + time window
--   3. amount_time         no usable reference: amount (± tolerance) + time window, mutual best
{% set tol = var('amount_tolerance_usd') %}
{% set window = var('match_window_hours') %}

with events as (

    select gateway_event_id, net_amount, created_at_utc
    from {{ ref('int_gateway__events_enriched') }}

),

lines as (

    select * from {{ ref('stg_bank__statement_lines') }}
    where is_gateway_movement

),

pass_1 as (

    select e.gateway_event_id, l.bank_line_id, 'exact_reference' as match_method
    from events as e
    inner join lines as l
        on l.reference_quality = 'full'
        and l.reference_token = e.gateway_event_id

),

pass_2_candidates as (

    select
        e.gateway_event_id,
        l.bank_line_id,
        abs(epoch(l.booked_at_utc) - epoch(e.created_at_utc)) as distance_s
    from events as e
    inner join lines as l
        on l.reference_quality = 'partial'
        and l.amount between e.net_amount - {{ tol }} and e.net_amount + {{ tol }}
        and l.booked_at_utc between e.created_at_utc - to_hours({{ window }})
                                and e.created_at_utc + to_hours({{ window }})
        and starts_with(e.gateway_event_id, l.reference_token)
    where not exists (select 1 from pass_1 as p where p.gateway_event_id = e.gateway_event_id)

),

pass_2 as (

    select gateway_event_id, bank_line_id, 'partial_reference' as match_method
    from ({{ mutual_best_match('pass_2_candidates', 'gateway_event_id', 'bank_line_id', 'distance_s') }})

),

matched_so_far as (

    select * from pass_1
    union all
    select * from pass_2

),

pass_3_candidates as (

    select
        e.gateway_event_id,
        l.bank_line_id,
        abs(epoch(l.booked_at_utc) - epoch(e.created_at_utc)) as distance_s
    from events as e
    inner join lines as l
        on l.amount between e.net_amount - {{ tol }} and e.net_amount + {{ tol }}
        and l.booked_at_utc between e.created_at_utc - to_hours({{ window }})
                                and e.created_at_utc + to_hours({{ window }})
    where not exists (select 1 from matched_so_far as m where m.gateway_event_id = e.gateway_event_id)
      and not exists (select 1 from matched_so_far as m where m.bank_line_id = l.bank_line_id)

),

{#- Without a reference, identical amounts in the same window compete for the same lines.
    Mutual-best is repeated over what is left, so a pair that lost round N can still pair in N+1. #}
{% for round in range(1, var('amount_time_match_rounds') + 1) %}
pass_3_round_{{ round }}_candidates as (

    {%- if round == 1 %}
    select * from pass_3_candidates
    {%- else %}
    select c.*
    from pass_3_round_{{ round - 1 }}_candidates as c
    where not exists (select 1 from pass_3_round_{{ round - 1 }} as p where p.gateway_event_id = c.gateway_event_id)
      and not exists (select 1 from pass_3_round_{{ round - 1 }} as p where p.bank_line_id = c.bank_line_id)
    {%- endif %}

),

pass_3_round_{{ round }} as (

    {{ mutual_best_match('pass_3_round_' ~ round ~ '_candidates', 'gateway_event_id', 'bank_line_id', 'distance_s') }}

),
{% endfor %}

all_matches as (

    select * from matched_so_far
    {%- for round in range(1, var('amount_time_match_rounds') + 1) %}
    union all
    select gateway_event_id, bank_line_id, 'amount_time' as match_method from pass_3_round_{{ round }}
    {%- endfor %}

)

select
    m.gateway_event_id,
    m.bank_line_id,
    m.match_method,
    l.amount                                                                   as bank_amount,
    l.booked_at_utc,
    l.amount - e.net_amount                                                    as amount_diff,
    round((epoch(l.booked_at_utc) - epoch(e.created_at_utc)) / 3600.0, 2)     as settlement_lag_hours
from all_matches as m
inner join events as e using (gateway_event_id)
inner join lines as l using (bank_line_id)
