# Recon Engine: conciliación de pagos y detección de fugas de ingresos

[![ci](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11+-blue)
![dbt](https://img.shields.io/badge/dbt-duckdb-orange)

Pipeline de *revenue assurance* para una fintech B2B: cruza **pasarela de pagos ↔ extracto bancario ↔ facturación interna**,
detecta dinero que se pierde entre sistemas y entrega a Finanzas una **cola de revisión priorizada por impacto económico**.

> Sobre 100.000 cobros sintéticos con 2,5% de errores inyectados, el motor detecta **USD 407.312 de USD 407.565 (99,9%)**
> de la fuga, con **16 falsos positivos** en una cola de 2.337 hallazgos.

## El problema

Cada sistema dice una verdad distinta:

| Fuente | Formato | Trampas reales |
|---|---|---|
| Pasarela de pagos | JSON por líneas, centavos enteros, UTC | intentos rechazados, `invoice_id` faltante, reembolsos y contracargos |
| Banco | CSV `;` con coma decimal, hora local (UTC-3) | referencia completa, truncada o ausente; diferencias de redondeo de 1 centavo; movimientos ajenos a la pasarela |
| Facturación | Tablas SQL (DuckDB), hora local sin zona | facturas impagas legítimas |

Errores inyectados (ground truth en `data/raw/_ground_truth.csv`):

| Error | Qué pasa en la vida real |
|---|---|
| `duplicate_charge` | se cobró dos veces la misma factura con minutos de diferencia |
| `settlement_without_invoice` | entró plata sin documento de facturación detrás |
| `fee_overcharge` | la pasarela siguió aplicando la comisión del tier viejo después del cambio de contrato |
| `missing_settlement` | la pasarela dice "pagado" pero el dinero nunca llegó al banco |
| `expired_chargeback` | se aceptó un contracargo fuera de la ventana contractual de 120 días |
| `fragmented_refund` | un cobro devuelto en 4–8 partes chicas de madrugada (sin regla: lo detecta el ML) |

## Arquitectura

```mermaid
flowchart LR
    subgraph raw[Fuentes crudas]
        G[gateway_events.jsonl]
        B[bank_statement.csv]
        F[(billing.duckdb)]
    end
    subgraph dbt[dbt + DuckDB]
        S[staging<br/>tipos, UTC, parsing]
        I1[int_charges__invoice_matches<br/>exact_id → fuzzy]
        I2[int_gateway__bank_matches<br/>ref completa → ref parcial → monto+tiempo]
        M1[fct_reconciliation]
        M2[fct_discrepancies<br/>reglas + materialidad + prioridad]
    end
    ML[Isolation Forest<br/>ml_anomaly_scores]
    EV[Evaluación vs ground truth]
    UI[Streamlit<br/>cola de revisión]

    G & B & F --> S --> I1 & I2 --> M1 --> M2
    M1 --> ML
    M2 & ML --> EV
    M2 & ML --> UI
```

### Matching en cascada

Cada pase solo ve lo que dejaron libre los anteriores, y el resultado es **estrictamente 1:1**: una línea bancaria nunca liquida dos eventos (lo garantiza un test).

| Pase | Criterio | Eventos |
|---|---|---:|
| 1. `exact_reference` | ID completo de la pasarela en el concepto bancario | 67.546 |
| 2. `partial_reference` | ID truncado + monto (±0,01) + ventana ±48 h | 29.017 |
| 3. `amount_time` | sin referencia: monto + ventana, *mutual best match* en 3 rondas | 7.186 |

Cobro ↔ factura: primero por `metadata.invoice_id` y después por cliente + monto + ventana para el 3% de cobros que llegan sin metadata.

### Reglas, materialidad y priorización

`fct_discrepancies` une todas las reglas en una sola cola. Cada hallazgo tiene:

- `impact_usd`: dinero en juego.
- `is_material`: alerta solo si el impacto es ≥ USD 15 **o** ≥ 0,5% de la operación.
- `priority_rank`: lo material y más caro va primero.
- `evidence`: explicación legible, por ejemplo *"Fee 268.84 vs contract 201.54 (tier growth)"*.

Las diferencias de redondeo de 1 centavo (~0,4% de las líneas) y los cobros **en tránsito** al cierre del extracto no se alertan. Así el equipo de Finanzas no se satura de ruido.

### Capa de ML

Isolation Forest sobre features por cobro: monto, hora local cíclica, cantidad, ratio y horario de devoluciones, desvío de comisión y demora de liquidación. Cada anomalía incluye su `main_driver` (la feature con mayor z-score robusto) para que un analista entienda por qué se marcó.

## Resultados (100k cobros, seed 42)

| Tipo de error | Detector | Inyectados | Detectados | Precisión | Recall | Impacto detectado (USD) |
|---|---|---:|---:|---:|---:|---:|
| `duplicate_charge` | regla | 625 | 625 | 100,0% | 100,0% | 129.275,15 |
| `settlement_without_invoice` | regla | 500 | 500 | 100,0% | 100,0% | 117.609,28 |
| `fee_overcharge` | regla | 625 | 625 | 100,0% | 100,0% | 1.530,59 |
| `missing_settlement` | regla | 375 | 371 | 95,9% | 98,9% | 84.305,77 |
| `expired_chargeback` | regla | 188 | 188 | 100,0% | 100,0% | 33.983,65 |
| `fragmented_refund` | Isolation Forest | 188 | 188 | 37,1% | 100,0% | 40.607,98 |

**Lectura honesta de los números:**

- Las reglas aciertan casi siempre porque modelan patrones conocidos. Su valor está en la **cobertura con precisión**, no en la sofisticación.
- Los 16 falsos positivos de `missing_settlement` y las 4 omisiones vienen de **ambigüedad real**: líneas bancarias sin referencia con montos idénticos dentro de la misma ventana. Pasar de una ronda de *mutual best match* a tres los bajó de 32 a 16. El resto solo se resuelve con más información (por ejemplo, pedirle al banco la referencia completa).
- El Isolation Forest encuentra el 100% de las devoluciones fragmentadas, pero solo el 37% de sus alertas son errores inyectados. Funciona como **red de descubrimiento** que revisa un analista, no como regla automática. Ahí está la diferencia entre reglas (precisión) y ML (descubrimiento).

## Calidad y tests

- **Tests de datos (dbt):** `unique`, `not_null`, `accepted_values` y `relationships` en cada capa, además de tests propios:
  - `assert_settled_events_tie_out_to_bank`: lo marcado como liquidado cuadra contra el banco (*tie-out* contable).
  - `assert_no_gateway_event_lost`: ningún evento se pierde en el pipeline.
  - `assert_failed_attempts_never_settle`: un intento rechazado nunca cuenta como dinero cobrado.
  - Unicidad de `bank_line_id` en el matching (garantía 1:1).
- **Tests unitarios (pytest):** determinismo del generador, formatos de cada fuente, ventana de contracargos y render del dashboard.
- **CI (GitHub Actions):** lint, tests, pipeline completo con 20k cobros y un *quality gate* que falla si el recall de cualquier detector baja de 95%.

## Cómo correrlo

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt

python run_pipeline.py            # genera datos, dbt build, ML y evaluación (~2 min)
streamlit run app/streamlit_app.py
pytest -q
```

Opciones: `--n-charges 20000` para una corrida rápida, `--seed` para otro escenario y `--min-recall 0.95` como quality gate.

Todos los parámetros de negocio están en `dbt/dbt_project.yml` (`vars`): tolerancia, ventanas, gracia de liquidación, ventana de contracargos y materialidad.

## Estructura

```
recon-engine/
├── recon/
│   ├── generate.py        # datos sintéticos + inyección de errores + ground truth
│   ├── anomaly.py         # Isolation Forest + explicación por feature
│   └── evaluate.py        # precisión / recall / impacto vs ground truth
├── dbt/
│   ├── models/staging/        # parsing, tipos, normalización a UTC
│   ├── models/intermediate/   # matching en cascada
│   ├── models/marts/          # fct_reconciliation, fct_discrepancies, rpt_leakage_monthly
│   ├── macros/                # mutual_best_match, materialidad, zona horaria
│   ├── seeds/fee_contracts.csv
│   └── tests/                 # tests de datos de negocio
├── app/streamlit_app.py   # consola de revisión para Finanzas
├── tests/                 # pytest
├── run_pipeline.py        # orquestación end-to-end
└── .github/workflows/ci.yml
```

## Decisiones de diseño

- **¿Por qué dbt + DuckDB?** La lógica de conciliación es SQL auditable, versionado y testeado: cualquier analista puede leerlo. DuckDB lo corre en local sin infraestructura y el mismo código migra a Snowflake o BigQuery cambiando el adapter.
- **¿Por qué *mutual best match* y no "el candidato más cercano"?** Lo más cercano para un evento puede ser lo más cercano para otro también, y eso hace que una misma línea bancaria se use dos veces. Exigir que la elección sea mutua garantiza 1:1 y hace el resultado determinístico.
- **¿Cómo se evitan los falsos positivos?** Con tolerancia de redondeo, período de gracia para lo que está en tránsito, umbral de materialidad y cola priorizada por impacto. Se alerta sobre plata, no sobre filas.
- **¿Por qué un ground truth?** Sin etiquetas, "detecté 2.000 cosas" no dice nada. Inyectar errores conocidos permite medir precisión y recall en cada cambio, y el CI lo hace en cada push.

## Próximos pasos

- Liquidaciones agrupadas (un depósito bancario = N cobros) con matching por suma de subconjuntos.
- Multi-moneda (ARS/USD) con tabla de tipo de cambio diario.
- Ejecución incremental (`materialized: incremental`) para volúmenes diarios.
- Workflow de revisión: estado por hallazgo (abierto, reclamado, recuperado) y tasa de recupero.

---

*Datos 100% sintéticos. "PAGOFLUX" es una pasarela ficticia.*
