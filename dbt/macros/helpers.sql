{# Absolute or relative path to a raw landing file, quoted for SQL. #}
{% macro raw_path(filename) -%}
'{{ env_var("RECON_RAW_DIR", "../data/raw") }}/{{ filename }}'
{%- endmacro %}

{# Local wall-clock timestamp -> UTC, using the configured fixed offset. #}
{% macro local_to_utc(column) -%}
({{ column }} - to_hours({{ var('bank_utc_offset_hours') }}))
{%- endmacro %}

{# Business materiality rule shared by every discrepancy type. #}
{% macro is_material(impact, base_amount) -%}
(abs({{ impact }}) >= {{ var('materiality_abs_usd') }}
 or abs({{ impact }}) >= {{ var('materiality_pct') }} * nullif(abs({{ base_amount }}), 0))
{%- endmacro %}
