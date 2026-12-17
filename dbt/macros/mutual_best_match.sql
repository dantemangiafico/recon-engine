{#
    Resolve a many-to-many candidate set into a strict 1:1 matching.
    A pair is kept only when each side is the other's best (lowest distance) candidate,
    so an ambiguous line can never be consumed twice. Ties are broken deterministically.
#}
{% macro mutual_best_match(candidates, left_key, right_key, distance) -%}
    select {{ left_key }}, {{ right_key }}, {{ distance }}
    from (
        select
            *,
            row_number() over (partition by {{ left_key }}  order by {{ distance }}, {{ right_key }}) as _rank_left,
            row_number() over (partition by {{ right_key }} order by {{ distance }}, {{ left_key }})  as _rank_right
        from {{ candidates }}
    )
    where _rank_left = 1 and _rank_right = 1
{%- endmacro %}
