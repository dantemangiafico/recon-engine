| Tipo de error | Detector | Inyectados | Detectados (TP) | Precisión | Recall | Impacto detectado (USD) |
|---|---|---:|---:|---:|---:|---:|
| `duplicate_charge` | rule | 625 | 625 | 100.0% | 100.0% | 129,275.15 |
| `settlement_without_invoice` | rule | 500 | 500 | 100.0% | 100.0% | 117,609.28 |
| `fee_overcharge` | rule | 625 | 625 | 100.0% | 100.0% | 1,530.59 |
| `missing_settlement` | rule | 375 | 371 | 95.9% | 98.9% | 84,305.77 |
| `expired_chargeback` | rule | 188 | 188 | 100.0% | 100.0% | 33,983.65 |
| `fragmented_refund` | isolation_forest | 188 | 188 | 37.1% | 100.0% | 40,607.98 |

- Impacto inyectado: **USD 407,565.78** · detectado: **USD 407,312.42** (99.9%)
- Cola de revisión: 2,337 hallazgos, 2,337 materiales · falsos positivos de reglas: 16
- Flags del Isolation Forest que son errores reales: 37.1%
